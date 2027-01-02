#!/usr/bin/env python3
"""
Streaming OVH S3 downloader for AROME_ALT (AROME 0.025° vertical profiles).

Streams SP2 (orography step 0 only), HP1, HP2 (12 AGL levels @ 0.025°) and
IP1, IP2, IP4 (9 PL levels @ 0.1° stride-4) directly into AromeAltCWriter
without storing raw GRIB2 files on disk.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
import http.client
import logging
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse

import requests

from src.c_bridge.short_term.arome_alt_c import (
    AROME_ALT_N_HOURS,
    HIGH_PL_LEVELS_HPA,
    LOW_AGL_LEVELS_M,
    PKG_NAME_TO_ID,
    AromeAltCWriter,
)

S3_AROME_BASE_URL = "https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt"
_USER_AGENT = "TheMeteo-AromeAlt/1.0 (+https://github.com/AstralArchitect)"

AROME_ALT_BLOCKS: List[Tuple[str, int, int]] = [
    ("00H06H", 0, 6),
    ("07H12H", 7, 12),
    ("13H18H", 13, 18),
    ("19H24H", 19, 24),
    ("25H30H", 25, 30),
    ("31H36H", 31, 36),
    ("37H42H", 37, 42),
    ("43H48H", 43, 48),
    ("49H51H", 49, 51),
]

_LOW_AGL_SET: Set[int] = set(LOW_AGL_LEVELS_M)
_HIGH_PL_SET: Set[int] = set(HIGH_PL_LEVELS_HPA)


def eff_max_hours_for_run_hour(run_hour: int) -> int:
    """Compute effective forecast hours needed to cover up to H+51 relative to 00z."""
    h = int(run_hour)
    if h in (6, 18):
        arome_phys_max = 42
    elif h == 12:
        arome_phys_max = 48
    else:
        arome_phys_max = 51
    return min(arome_phys_max, max(1, 51 - h))


def target_block_for_max_hours(max_hours: int) -> str:
    for blk, start_h, end_h in AROME_ALT_BLOCKS:
        if start_h <= max_hours <= end_h:
            return blk
    return AROME_ALT_BLOCKS[-1][0]


def build_arome_s3_url(pkg: str, run_iso: str, block: str) -> str:
    fname = f"arome__0025__{pkg}__{block}__{run_iso}.grib2"
    return f"{S3_AROME_BASE_URL}/{run_iso}/arome/0025/{pkg}/{fname}"


def _head_status(session: requests.Session, url: str, retries: int = 2, timeout: float = 6.0) -> Optional[int]:
    for attempt in range(retries):
        try:
            resp = session.head(url, timeout=timeout, headers={"User-Agent": _USER_AGENT})
            return resp.status_code
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
    return None


def detect_latest_arome_alt_s3_run(
    logger: Optional[logging.Logger] = None,
    max_lookback_days: int = 2,
) -> Tuple[str, List[str]]:
    """
    Detect the latest complete AROME 0.025° run on OVH S3 carrying
    SP2, HP1, HP2, IP1, IP2, and IP4 for the required blocks.
    """
    session = requests.Session()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    candidates: List[str] = []
    for days_back in range(max_lookback_days):
        d = now - timedelta(days=days_back)
        for hour in (21, 18, 15, 12, 9, 6, 3, 0):
            cand_dt = datetime(d.year, d.month, d.day, hour, 0, 0)
            if cand_dt <= now + timedelta(hours=1):
                candidates.append(cand_dt.strftime("%Y-%m-%dT%H:00:00Z"))

    candidates = sorted(set(candidates), reverse=True)
    complete: List[str] = []

    for run_iso in candidates:
        cand_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ")
        eff_max = eff_max_hours_for_run_hour(cand_dt.hour)
        end_blk = target_block_for_max_hours(eff_max)

        checks = [
            build_arome_s3_url("SP2", run_iso, "00H06H"),
            build_arome_s3_url("HP1", run_iso, "00H06H"),
            build_arome_s3_url("HP2", run_iso, "00H06H"),
            build_arome_s3_url("IP1", run_iso, "00H06H"),
            build_arome_s3_url("IP2", run_iso, "00H06H"),
            build_arome_s3_url("IP4", run_iso, "00H06H"),
        ]
        if end_blk != "00H06H":
            for pkg in ("HP1", "HP2", "IP1", "IP2", "IP4"):
                checks.append(build_arome_s3_url(pkg, run_iso, end_blk))

        ok = True
        for url in checks:
            if _head_status(session, url, retries=2, timeout=6.0) != 200:
                ok = False
                break
        if ok:
            complete.append(run_iso)
            if len(complete) >= 2:
                break

    if complete:
        complete.sort()
        latest = complete[-1]
        if logger:
            logger.info(f"Dernier run AROME_ALT S3 complet sélectionné : {latest}")
        return latest, complete

    raise RuntimeError("Impossible de détecter un run AROME 0.025° complet (SP2/HP1/HP2/IP1/IP2/IP4) sur S3.")


def _signed_grib_i8(b: int) -> int:
    return -(b & 0x7F) if (b & 0x80) else b


def _signed_grib_i32(raw: bytes, off: int) -> int:
    u = struct.unpack_from(">I", raw, off)[0]
    return -(u & 0x7FFFFFFF) if (u & 0x80000000) else u


def _time_unit_to_hours(unit: int, val: int) -> float:
    if unit == 1:
        return float(val)
    if unit == 0:
        return float(val) / 60.0
    if unit == 2:
        return float(val) * 24.0
    if unit == 10:
        return float(val) * 3.0
    if unit == 11:
        return float(val) * 6.0
    if unit == 12:
        return float(val) * 12.0
    if unit == 13:
        return float(val) / 3600.0
    return float(val)


def _parse_grib2_header(msg_bytes: bytes) -> Optional[Dict[str, Any]]:
    if len(msg_bytes) < 16 or msg_bytes[:4] != b"GRIB" or msg_bytes[7] != 2:
        return None
    disc = msg_bytes[6]
    total_len = struct.unpack_from(">Q", msg_bytes, 8)[0]
    if total_len < 20:
        return None

    pos = 16
    limit = min(len(msg_bytes), total_len - 4)
    while pos + 5 <= limit:
        sec_len = struct.unpack_from(">I", msg_bytes, pos)[0]
        sec_num = msg_bytes[pos + 4]
        if sec_len < 5 or pos + sec_len > limit:
            break
        if sec_num == 4 and sec_len >= 28:
            pdt = struct.unpack_from(">H", msg_bytes, pos + 7)[0]
            cat = msg_bytes[pos + 9]
            num = msg_bytes[pos + 10]
            tu = msg_bytes[pos + 17]
            ft_raw = _signed_grib_i32(msg_bytes, pos + 18)
            step_h = int(round(_time_unit_to_hours(tu, ft_raw)))
            sfc_type = msg_bytes[pos + 22]
            sfc_scale = _signed_grib_i8(msg_bytes[pos + 23])
            sfc_raw = _signed_grib_i32(msg_bytes, pos + 24)
            lvl = float(sfc_raw) * (10.0 ** (-sfc_scale)) if sfc_scale != 0 else float(sfc_raw)
            level_val = int(round(lvl / 100.0)) if sfc_type == 100 else int(round(lvl))
            return {
                "disc": disc,
                "pdt": pdt,
                "cat": cat,
                "num": num,
                "sfc_type": sfc_type,
                "level": level_val,
                "step_h": step_h,
            }
        if sec_num >= 5:
            break
        pos += sec_len
    return None


def _is_wanted_message(pkg: str, m: Dict[str, Any], run_hour: int, max_step: int) -> bool:
    if m["disc"] != 0 or m["pdt"] != 0:
        return False

    c, n, sfc, lvl, step_h = m["cat"], m["num"], m["sfc_type"], m["level"], m["step_h"]

    if pkg == "SP2":
        return (c, n, sfc, step_h) == (3, 6, 1, 0)

    if step_h < 0 or step_h > max_step:
        return False
    slot_h = run_hour + step_h
    if slot_h < 0 or slot_h >= AROME_ALT_N_HOURS:
        return False

    if pkg == "HP1":
        return sfc == 103 and lvl in _LOW_AGL_SET and (c, n) in ((0, 0), (1, 1), (2, 2), (2, 3))
    if pkg == "HP2":
        return sfc == 103 and lvl in _LOW_AGL_SET and (c, n) in ((6, 32), (1, 83), (19, 11), (1, 85), (1, 86))
    if pkg == "IP1":
        return sfc == 100 and lvl in _HIGH_PL_SET and (c, n) in ((0, 0), (1, 1), (2, 2), (2, 3))
    if pkg == "IP2":
        return sfc == 100 and lvl in _HIGH_PL_SET and (c, n) in ((6, 32), (1, 83), (1, 85), (1, 86))
    if pkg == "IP4":
        return sfc == 100 and lvl in _HIGH_PL_SET and (c, n) == (19, 11)
    return False


def _stream_package_block(
    pkg: str,
    run_iso: str,
    block: str,
    run_hour: int,
    max_step: int,
    writer: AromeAltCWriter,
    stop_event: Optional[threading.Event] = None,
    chunk_size: int = 512 * 1024,
    retries: int = 4,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    url = build_arome_s3_url(pkg, run_iso, block)
    pkg_id = PKG_NAME_TO_ID[pkg]
    parsed = urlparse(url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    last_err: Optional[Exception] = None
    t0 = time.monotonic()

    for attempt in range(1, retries + 1):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Arrêt demandé pendant le streaming AROME_ALT.")
        conn = None
        try:
            conn = conn_cls(parsed.netloc, timeout=60.0)
            conn.request("GET", parsed.path, headers={"User-Agent": _USER_AGENT})
            resp = conn.getresponse()
            if resp.status != 200:
                body = resp.read(256)
                raise RuntimeError(f"HTTP {resp.status} pour {url}: {body!r}")

            bytes_read = 0
            msgs_total = 0
            msgs_kept = 0
            eof = False
            buf = bytearray()

            def _ensure(n_bytes: int) -> bool:
                nonlocal bytes_read, eof
                while len(buf) < n_bytes and not eof:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("Arrêt demandé pendant le streaming AROME_ALT.")
                    chunk = resp.read(chunk_size)
                    if not chunk:
                        eof = True
                        break
                    buf.extend(chunk)
                    bytes_read += len(chunk)
                return len(buf) >= n_bytes

            def _skip(n_bytes: int) -> bool:
                nonlocal bytes_read, eof
                if n_bytes <= len(buf):
                    del buf[:n_bytes]
                    return True
                rem = n_bytes - len(buf)
                buf.clear()
                while rem > 0 and not eof:
                    if stop_event is not None and stop_event.is_set():
                        raise InterruptedError("Arrêt demandé pendant le streaming AROME_ALT.")
                    chunk = resp.read(min(rem, chunk_size))
                    if not chunk:
                        eof = True
                        return False
                    rem -= len(chunk)
                    bytes_read += len(chunk)
                return rem == 0

            while True:
                if not _ensure(16):
                    break
                if buf[:4] != b"GRIB":
                    idx = buf.find(b"GRIB")
                    if idx < 0:
                        keep = buf[-3:]
                        buf.clear()
                        buf.extend(keep)
                        if not _ensure(16):
                            break
                        continue
                    del buf[:idx]
                    if not _ensure(16):
                        break

                edition = buf[7]
                total_len = struct.unpack_from(">Q", buf, 8)[0]
                if edition != 2 or total_len < 20 or total_len > 200_000_000:
                    del buf[:4]
                    continue

                msgs_total += 1
                hdr_need = min(int(total_len), 512)
                if not _ensure(hdr_need):
                    break
                meta = _parse_grib2_header(bytes(buf[:hdr_need]))
                if meta is None or not _is_wanted_message(pkg, meta, run_hour, max_step):
                    if not _skip(int(total_len)):
                        break
                    continue

                if not _ensure(int(total_len)):
                    break
                msg = bytes(buf[:total_len])
                del buf[:total_len]
                msgs_kept += 1
                writer.ingest_grib_msg(pkg_id, msg)

            elapsed = time.monotonic() - t0
            return {
                "pkg": pkg,
                "block": block,
                "bytes": bytes_read,
                "mb": round(bytes_read / (1024.0 * 1024.0), 1),
                "msgs_total": msgs_total,
                "msgs_kept": msgs_kept,
                "elapsed_s": round(elapsed, 2),
            }
        except InterruptedError:
            raise
        except Exception as exc:
            last_err = exc
            if logger:
                logger.warning(f"[AROME_ALT] Retry {attempt}/{retries} sur {pkg}/{block}: {exc}")
            if attempt < retries:
                time.sleep(1.5 * attempt)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    raise RuntimeError(f"Échec du streaming {pkg}/{block} ({url}) : {last_err}")


def stream_arome_alt_run_to_writer(
    target_run: str,
    writer: AromeAltCWriter,
    max_hours: Optional[int] = None,
    workers: int = 6,
    max_blocks: Optional[int] = None,
    stop_event: Optional[threading.Event] = None,
    logger: Optional[logging.Logger] = None,
) -> Dict[str, Any]:
    """Stream all required AROME 0.025° blocks sequentially (packages in parallel per block) into writer."""
    run_iso = str(target_run).replace(".", ":")
    run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    run_hour = run_dt.hour
    eff_max = eff_max_hours_for_run_hour(run_hour) if max_hours is None else min(int(max_hours), eff_max_hours_for_run_hour(run_hour))

    blocks = [b for b in AROME_ALT_BLOCKS if b[1] <= eff_max]
    if max_blocks is not None and max_blocks > 0:
        blocks = blocks[: int(max_blocks)]

    t0 = time.monotonic()
    total_bytes = 0
    total_kept = 0
    total_seen = 0
    block_reports: List[Dict[str, Any]] = []

    for blk_name, b_start, b_end in blocks:
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Arrêt demandé avant bloc AROME_ALT.")
        blk_max_step = min(b_end, eff_max)
        slot_start = run_hour + b_start
        slot_end = min(AROME_ALT_N_HOURS - 1, run_hour + blk_max_step)
        slot_count = slot_end - slot_start + 1
        use_low_stage = slot_count > 0 and slot_start < AROME_ALT_N_HOURS
        if use_low_stage:
            writer.begin_low_block(slot_start, slot_count)

        pkgs = ("SP2", "HP1", "HP2", "IP1", "IP2", "IP4") if blk_name == "00H06H" else ("HP1", "HP2", "IP1", "IP2", "IP4")
        print(f"  [AROME_ALT] Bloc {blk_name} ({b_start}..{blk_max_step}h) : streaming {len(pkgs)} paquets...", flush=True)

        blk_results: List[Dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=max(1, min(int(workers), len(pkgs)))) as ex:
            futs = {
                ex.submit(
                    _stream_package_block,
                    pkg,
                    run_iso,
                    blk_name,
                    run_hour,
                    blk_max_step,
                    writer,
                    stop_event,
                    512 * 1024,
                    4,
                    logger,
                ): pkg
                for pkg in pkgs
            }
            for fut in as_completed(futs):
                res = fut.result()
                blk_results.append(res)
                total_bytes += res["bytes"]
                total_kept += res["msgs_kept"]
                total_seen += res["msgs_total"]
                print(
                    f"    • {res['pkg']:<3} {blk_name}: {res['mb']:6.1f} Mo | "
                    f"{res['msgs_kept']:3d}/{res['msgs_total']:4d} msgs | {res['elapsed_s']:5.1f}s",
                    flush=True,
                )

        if use_low_stage:
            t_fl = time.monotonic()
            writer.flush_low_block()
            print(f"    ✓ Flush bloc LOW {blk_name} ({slot_count}h) en {time.monotonic() - t_fl:.2f}s", flush=True)

        block_reports.append({"block": blk_name, "packages": blk_results})

    elapsed = max(0.01, time.monotonic() - t0)
    streamed_mb = total_bytes / (1024.0 * 1024.0)
    return {
        "run_iso": run_iso,
        "eff_max_hours": eff_max,
        "blocks_processed": len(blocks),
        "streamed_mb": round(streamed_mb, 1),
        "msgs_kept": total_kept,
        "msgs_total": total_seen,
        "elapsed_s": round(elapsed, 2),
        "avg_mb_s": round(streamed_mb / elapsed, 2),
        "blocks": block_reports,
    }
