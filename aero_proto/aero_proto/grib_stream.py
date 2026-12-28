"""Streaming AROME 0.025 deg GRIB2 downloader & C-accelerated crop decoder."""

from concurrent.futures import ThreadPoolExecutor, as_completed
import ctypes
from datetime import datetime, timedelta, timezone
import http.client
import json
import os
from pathlib import Path
import struct
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import urlparse
import urllib.request

import numpy as np

from .binary_io import write_aviation_binaries
from .constants import (
    ALL_HP_LEVELS_M,
    AROME_BLOCKS,
    AROME_FULL_NI,
    AROME_FULL_NJ,
    AROME_S3_BASE,
    C_LIB_PATH,
    CROP_X0,
    CROP_X1,
    CROP_Y0,
    CROP_Y1,
    DATA_DIR,
    DATA_GOUV_AROME_URL,
    G0,
    ISO0_IP_LEVELS_HPA,
    MS_TO_KT,
    PROF_AGL_LEVELS_M,
    PROF_LEVEL_SPECS,
    PROF_N_LAT,
    PROF_N_LEVELS,
    PROF_N_LON,
    PROF_PL_LEVELS_HPA,
    PROF_STRIDE,
    SFC_N_LAT,
    SFC_N_LON,
    SFC_STEP_BYTES,
)
from .physics import (
    AGL_IDX_IN_ALL,
    IDX_500M_IN_ALL,
    pack_prof_level,
    pack_sfc_step,
)

# Exact packages required for full aviation surface + vertical profile cubes
REQUIRED_PACKAGES: List[str] = ["SP1", "SP2", "HP1", "HP2", "IP1", "IP2", "IP4"]

_ALL_HP_SET: Set[int] = set(ALL_HP_LEVELS_M)
_ISO0_PL_SET: Set[int] = set(ISO0_IP_LEVELS_HPA)
_PROF_PL_SET: Set[int] = set(PROF_PL_LEVELS_HPA)

_USER_AGENT = "TheMeteo-Aero-Proto/1.0 (+https://github.com/AstralArchitect)"


# ==============================================================================
# C DECODER WRAPPER
# ==============================================================================

_C_LIB = None


def _load_c_decoder() -> ctypes.CDLL:
    global _C_LIB
    if _C_LIB is not None:
        return _C_LIB
    if not C_LIB_PATH.exists():
        c_dir = C_LIB_PATH.parent
        print(f"[c_decoder] Compiling {C_LIB_PATH} ...")
        subprocess.run(["make", "-C", str(c_dir)], check=True)
    lib = ctypes.CDLL(str(C_LIB_PATH))
    lib.aero_decode_grib2_crop.argtypes = [
        ctypes.c_char_p,   # msg
        ctypes.c_size_t,   # msg_len
        ctypes.c_int32,    # full_ni
        ctypes.c_int32,    # full_nj
        ctypes.c_int32,    # y0
        ctypes.c_int32,    # y1
        ctypes.c_int32,    # y_step
        ctypes.c_int32,    # x0
        ctypes.c_int32,    # x1
        ctypes.c_int32,    # x_step
        ctypes.POINTER(ctypes.c_float),  # dst_crop
        ctypes.POINTER(ctypes.c_int32),  # out_bpv
    ]
    lib.aero_decode_grib2_crop.restype = ctypes.c_int
    _C_LIB = lib
    return lib


def decode_grib2_crop(
    msg: bytes,
    stride: int = 1,
) -> Tuple[np.ndarray, int]:
    """Decode one GRIB2 message directly onto the France crop via libaero_grib.so."""
    lib = _load_c_decoder()
    ny = (CROP_Y1 - CROP_Y0) // stride + 1
    nx = (CROP_X1 - CROP_X0) // stride + 1
    dst = np.empty((ny, nx), dtype=np.float32)
    out_bpv = ctypes.c_int32(0)
    rc = lib.aero_decode_grib2_crop(
        msg,
        len(msg),
        AROME_FULL_NI,
        AROME_FULL_NJ,
        CROP_Y0,
        CROP_Y1,
        stride,
        CROP_X0,
        CROP_X1,
        stride,
        dst.ctypes.data_as(ctypes.POINTER(ctypes.c_float)),
        ctypes.byref(out_bpv),
    )
    if rc != 0:
        raise RuntimeError(f"aero_decode_grib2_crop failed with rc={rc} (len={len(msg)})")
    return dst, int(out_bpv.value)


# ==============================================================================
# GRIB2 URL & RUN DISCOVERY
# ==============================================================================

def build_arome_s3_url(pkg: str, run_dt: datetime, block: str) -> str:
    # Example: https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt/2026-12-27T09:00:00Z/arome/0025/SP1/arome__0025__SP1__00H06H__2026-12-27T09:00:00Z.grib2
    run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
    fname = f"arome__0025__{pkg}__{block}__{run_iso}.grib2"
    return f"{AROME_S3_BASE}/{run_iso}/arome/0025/{pkg}/{fname}"


def _http_head_ok(url: str, timeout: float = 12.0) -> bool:
    parsed = urlparse(url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    conn = None
    try:
        conn = conn_cls(parsed.netloc, timeout=timeout)
        conn.request("HEAD", parsed.path, headers={"User-Agent": _USER_AGENT})
        resp = conn.getresponse()
        resp.read()
        return resp.status == 200
    except Exception:
        return False
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def detect_latest_complete_arome_run(
    target_hours: int = 48,
    max_lookback_hours: int = 24,
) -> datetime:
    """Find the most recent 3-hourly AROME 0.025 deg run complete up to target_hours."""
    needed_blocks = [b[0] for b in AROME_BLOCKS if b[1] <= target_hours]
    last_block = needed_blocks[-1]

    # Try data.gouv.fr first for an immediate hint, then probe OVH S3 directly
    candidates: List[datetime] = []
    now = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    # Round down to 3h cycle (00, 03, 06, 09, 12, 15, 18, 21)
    cycle_h = (now.hour // 3) * 3
    base_dt = now.replace(hour=cycle_h)
    for back in range(0, max_lookback_hours + 1, 3):
        candidates.append(base_dt - timedelta(hours=back))

    # Optional hint from data.gouv metadata (never fatal)
    try:
        req = urllib.request.Request(DATA_GOUV_AROME_URL, headers={"User-Agent": _USER_AGENT})
        with urllib.request.urlopen(req, timeout=8.0) as r:
            json.loads(r.read())
    except Exception:
        pass

    for dt in candidates:
        # Check last required block on heaviest packages (IP4, HP2, SP1) and first block
        checks = [
            build_arome_s3_url("SP1", dt, "00H06H"),
            build_arome_s3_url("HP2", dt, last_block),
            build_arome_s3_url("IP4", dt, last_block),
        ]
        if all(_http_head_ok(u) for u in checks):
            return dt
    raise RuntimeError(f"No complete AROME 0.025 run found for {target_hours}h in last {max_lookback_hours}h.")


# ==============================================================================
# GRIB2 HEADER PARSING & STREAMING FILTER
# ==============================================================================

def _time_unit_to_hours(unit: int, val: int) -> float:
    if unit == 1:  # hour
        return float(val)
    if unit == 0:  # minute
        return float(val) / 60.0
    if unit == 2:  # day
        return float(val) * 24.0
    if unit == 10:  # 3 hours
        return float(val) * 3.0
    if unit == 11:  # 6 hours
        return float(val) * 6.0
    if unit == 12:  # 12 hours
        return float(val) * 12.0
    if unit == 13:  # second
        return float(val) / 3600.0
    return float(val)


def _signed_grib_i8(b: int) -> int:
    return -(b & 0x7F) if (b & 0x80) else b


def _signed_grib_i32(raw: bytes, off: int) -> int:
    u = struct.unpack_from(">I", raw, off)[0]
    return -(u & 0x7FFFFFFF) if (u & 0x80000000) else u


def parse_grib2_metadata(msg_bytes: bytes) -> Optional[Dict[str, Any]]:
    """Parse GRIB2 Section 0/1/4 headers without decoding data."""
    if len(msg_bytes) < 16 or msg_bytes[:4] != b"GRIB" or msg_bytes[7] != 2:
        return None
    disc = msg_bytes[6]
    total_len = struct.unpack_from(">Q", msg_bytes, 8)[0]
    if total_len < 20:
        return None

    pos = 16
    limit = min(len(msg_bytes), total_len - 4)
    meta: Dict[str, Any] = {"disc": disc, "total_len": total_len}

    while pos + 5 <= limit:
        sec_len = struct.unpack_from(">I", msg_bytes, pos)[0]
        sec_num = msg_bytes[pos + 4]
        if sec_len < 5 or pos + sec_len > limit:
            break
        if sec_num == 4 and sec_len >= 34:
            pdt = struct.unpack_from(">H", msg_bytes, pos + 7)[0]
            cat = msg_bytes[pos + 9]
            num = msg_bytes[pos + 10]
            tu = msg_bytes[pos + 17]
            ft_raw = _signed_grib_i32(msg_bytes, pos + 18)
            ft_h = _time_unit_to_hours(tu, ft_raw)

            sfc_type = msg_bytes[pos + 22]
            sfc_scale = _signed_grib_i8(msg_bytes[pos + 23])
            sfc_val_raw = _signed_grib_i32(msg_bytes, pos + 24)
            level = float(sfc_val_raw) * (10.0 ** (-sfc_scale)) if sfc_scale != 0 else float(sfc_val_raw)
            if sfc_type == 100:
                # Isobaric surface is encoded in Pa -> convert to hPa
                level_val = int(round(level / 100.0))
            else:
                level_val = int(round(level))

            stat_type = -1
            range_h = 0.0
            valid_h = ft_h
            if pdt == 8 and sec_len >= 53:
                stat_type = msg_bytes[pos + 46]
                ru = msg_bytes[pos + 48]
                rlen = struct.unpack_from(">I", msg_bytes, pos + 49)[0]
                range_h = _time_unit_to_hours(ru, rlen)
                valid_h = ft_h + range_h

            meta.update({
                "pdt": pdt,
                "cat": cat,
                "num": num,
                "sfc_type": sfc_type,
                "level": level_val,
                "forecast_h": int(round(ft_h)),
                "range_h": int(round(range_h)),
                "stat_type": stat_type,
                "step": int(round(valid_h)),
            })
            return meta
        elif sec_num >= 5:
            break
        pos += sec_len
    return None


def _match_field_key(pkg: str, m: Dict[str, Any], max_step: int) -> Optional[Tuple[Any, ...]]:
    """Return a storage key if this GRIB2 message is needed, else None."""
    step = m["step"]
    if step < 0 or step > max_step:
        return None
    d, c, n, pdt, sfc, lvl = m["disc"], m["cat"], m["num"], m["pdt"], m["sfc_type"], m["level"]

    if pkg == "SP1":
        if (d, c, n, pdt, sfc) == (0, 0, 0, 0, 103) and lvl == 2:
            return ("t2m", step, 0)
        if (d, c, n, pdt, sfc) == (0, 1, 1, 0, 103) and lvl == 2:
            return ("r2m", step, 0)
        if (d, c, n, pdt, sfc) == (0, 2, 2, 0, 103) and lvl == 10:
            return ("u10", step, 0)
        if (d, c, n, pdt, sfc) == (0, 2, 3, 0, 103) and lvl == 10:
            return ("v10", step, 0)
        if (d, c, n, pdt, sfc) == (0, 2, 22, 8, 103) and lvl == 10:
            return ("fg10", step, 0)
        if (d, c, n, pdt, sfc) == (0, 3, 1, 0, 101):
            return ("prmsl", step, 0)
        if (d, c, n, pdt, sfc) == (0, 1, 52, 8, 1):
            return ("tp_cum" if m["forecast_h"] == 0 else "tp_hr", step, 0)
        if (d, c, n, pdt, sfc) == (0, 1, 66, 8, 1):
            return ("snow_cum" if m["forecast_h"] == 0 else "snow_hr", step, 0)
        if (d, c, n, pdt, sfc) == (0, 1, 75, 8, 1):
            return ("graupel_cum" if m["forecast_h"] == 0 else "graupel_hr", step, 0)
        return None

    if pkg == "SP2":
        if (d, c, n, pdt, sfc) == (0, 0, 6, 0, 103) and lvl == 2:
            return ("td2m", step, 0)
        if (d, c, n, pdt, sfc) == (0, 3, 6, 0, 1) and step == 0:
            return ("orog", 0, 0)
        if (d, c, n, pdt, sfc) == (0, 3, 18, 0, 1):
            return ("blh", step, 0)
        if (d, c, n, pdt, sfc) == (0, 6, 3, 0, 1):
            return ("lcc", step, 0)
        if (d, c, n, pdt, sfc) == (0, 6, 4, 0, 1):
            return ("mcc", step, 0)
        if (d, c, n, pdt, sfc) == (0, 6, 5, 0, 1):
            return ("hcc", step, 0)
        if (d, c, n, pdt, sfc) == (0, 7, 6, 0, 1):
            return ("cape", step, 0)
        return None

    if pkg == "HP1":
        if sfc != 103 or lvl not in _ALL_HP_SET or pdt != 0:
            return None
        if (d, c, n) == (0, 0, 0):
            return ("t", step, lvl)
        if (d, c, n) == (0, 1, 1):
            return ("r", step, lvl)
        if (d, c, n) == (0, 2, 2):
            return ("u", step, lvl)
        if (d, c, n) == (0, 2, 3):
            return ("v", step, lvl)
        return None

    if pkg == "HP2":
        if sfc != 103 or lvl not in _ALL_HP_SET or pdt != 0:
            return None
        if (d, c, n) == (0, 1, 83):
            return ("clwc", step, lvl)
        if (d, c, n) == (0, 1, 85):
            return ("rain_mr", step, lvl)
        if (d, c, n) == (0, 1, 86):
            return ("snow_mr", step, lvl)
        if (d, c, n) == (0, 6, 32):
            return ("cc", step, lvl)
        if (d, c, n) == (0, 19, 11):
            return ("tke", step, lvl)
        return None

    if pkg == "IP1":
        if sfc != 100 or lvl not in _ISO0_PL_SET or pdt != 0:
            return None
        if (d, c, n) == (0, 0, 0):
            return ("t", step, lvl)
        if (d, c, n) == (0, 1, 1):
            return ("r", step, lvl)
        if (d, c, n) == (0, 2, 2):
            return ("u", step, lvl)
        if (d, c, n) == (0, 2, 3):
            return ("v", step, lvl)
        if (d, c, n) == (0, 3, 4):
            return ("z", step, lvl)
        return None

    if pkg == "IP2":
        if sfc != 100 or lvl not in _PROF_PL_SET or pdt != 0:
            return None
        if (d, c, n) == (0, 1, 83):
            return ("clwc", step, lvl)
        if (d, c, n) == (0, 1, 85):
            return ("rain_mr", step, lvl)
        if (d, c, n) == (0, 1, 86):
            return ("snow_mr", step, lvl)
        if (d, c, n) == (0, 6, 32):
            return ("cc", step, lvl)
        return None

    if pkg == "IP4":
        if sfc != 100 or lvl not in _PROF_PL_SET or pdt != 0:
            return None
        if (d, c, n) == (0, 19, 11):
            return ("tke", step, lvl)
        return None

    return None


def _stream_grib2_messages(
    url: str,
    pkg: str,
    max_step: int,
    on_match: Callable[[Tuple[Any, ...], Dict[str, Any], bytes], None],
    chunk_size: int = 512 * 1024,
    retries: int = 4,
) -> Dict[str, int]:
    """
    Sequentially stream one GRIB2 file from OVH S3, inspect Section 0/4 headers,
    skip unwanted message bodies in-memory without decoding, and invoke on_match
    for wanted messages only.
    """
    parsed = urlparse(url)
    conn_cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
    last_err: Optional[Exception] = None

    for attempt in range(1, retries + 1):
        conn = None
        try:
            conn = conn_cls(parsed.netloc, timeout=45.0)
            conn.request("GET", parsed.path, headers={"User-Agent": _USER_AGENT})
            resp = conn.getresponse()
            if resp.status != 200:
                body = resp.read(256)
                raise RuntimeError(f"HTTP {resp.status} for {url}: {body!r}")

            bytes_read = 0
            msgs_total = 0
            msgs_kept = 0
            eof = False

            # Leftover buffer holding unread bytes of the current/next message
            buf = bytearray()

            def _ensure(n_bytes: int) -> bool:
                nonlocal bytes_read, eof
                while len(buf) < n_bytes and not eof:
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
                    to_read = min(rem, chunk_size)
                    chunk = resp.read(to_read)
                    if not chunk:
                        eof = True
                        return False
                    rem -= len(chunk)
                    bytes_read += len(chunk)
                return rem == 0

            while True:
                # Find GRIB magic
                if not _ensure(16):
                    break
                if buf[:4] != b"GRIB":
                    idx = buf.find(b"GRIB")
                    if idx < 0:
                        # Retain tail 3 bytes in case magic spans boundary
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
                # Read up to 256 bytes to parse Sections 0..4 header cheaply
                hdr_need = min(int(total_len), 512)
                if not _ensure(hdr_need):
                    break
                meta = parse_grib2_metadata(bytes(buf[:hdr_need]))
                key = _match_field_key(pkg, meta, max_step) if meta is not None else None
                if key is None:
                    if not _skip(int(total_len)):
                        break
                    continue

                # Read entire wanted message
                if not _ensure(int(total_len)):
                    break
                msg = bytes(buf[:total_len])
                del buf[:total_len]
                msgs_kept += 1
                on_match(key, meta, msg)

            return {"bytes": bytes_read, "msgs_total": msgs_total, "msgs_kept": msgs_kept}
        except Exception as exc:
            last_err = exc
            if attempt < retries:
                sleep_s = 1.5 * attempt
                print(f"[stream] Retry {attempt}/{retries} for {pkg} ({url.rsplit('/', 1)[-1]}): {exc} -> sleep {sleep_s:.1f}s")
                time.sleep(sleep_s)
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
    raise RuntimeError(f"Failed streaming {url} after {retries} attempts: {last_err}")


def _fetch_package_block(
    pkg: str,
    run_dt: datetime,
    block: str,
    max_step: int,
) -> Tuple[str, Dict[Tuple[Any, ...], np.ndarray], Dict[str, Any]]:
    """Download, filter, and C-decode one (pkg, block) into cropped float32 arrays."""
    t0 = time.monotonic()
    url = build_arome_s3_url(pkg, run_dt, block)
    arrays: Dict[Tuple[Any, ...], np.ndarray] = {}
    stride = PROF_STRIDE if pkg in ("IP1", "IP2", "IP4") else 1

    def _on_match(key: Tuple[Any, ...], meta: Dict[str, Any], msg: bytes) -> None:
        arr, bpv = decode_grib2_crop(msg, stride=stride)
        field_name, step, _lvl = key
        # Match existing pipeline convention: ignore constant cc at step 0
        if field_name == "cc" and step == 0 and bpv == 0:
            return
        # Unit conversions to aviation pipeline canonical units
        if field_name in ("t2m", "td2m", "t"):
            arr -= 273.15
        elif field_name == "prmsl":
            arr *= 0.01  # Pa -> hPa
        elif field_name in ("u10", "v10", "fg10", "u", "v"):
            arr *= MS_TO_KT  # m/s -> kt
        elif field_name in ("clwc", "rain_mr", "snow_mr"):
            arr *= 1000.0  # kg/kg -> g/kg
        elif field_name == "z":
            arr /= G0  # m^2/s^2 -> geopotential m
        elif field_name in ("lcc", "mcc", "hcc", "cc"):
            # AROME cloud fractions are usually 0..1; safeguard if already 0..100
            finite = arr[np.isfinite(arr)]
            if finite.size and float(np.nanmax(finite)) <= 1.5:
                arr *= 100.0
        arrays[key] = arr

    stats = _stream_grib2_messages(url, pkg, max_step, _on_match)
    elapsed = time.monotonic() - t0
    stats["elapsed_s"] = round(elapsed, 2)
    stats["mb"] = round(stats["bytes"] / (1024 * 1024), 1)
    return pkg, arrays, stats


# ==============================================================================
# PAST RUNWAY PRECIPITATION (J-1 / J-2 / J-3)
# ==============================================================================

def fetch_past_runway_precip(run_dt: datetime) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Fetch 24h cumulative precipitation (step 24) from SP1__19H24H of run-24h, -48h, -72h
    to estimate grass/unpaved runway saturation. Returns NaN arrays on unavailability.
    """
    r24 = np.full((SFC_N_LAT, SFC_N_LON), np.nan, dtype=np.float32)
    r48 = np.full((SFC_N_LAT, SFC_N_LON), np.nan, dtype=np.float32)
    r72 = np.full((SFC_N_LAT, SFC_N_LON), np.nan, dtype=np.float32)
    targets = [(24, r24), (48, r48), (72, r72)]

    for hours_back, dst in targets:
        past_dt = run_dt - timedelta(hours=hours_back)
        url = build_arome_s3_url("SP1", past_dt, "19H24H")
        found = [False]

        def _on_match(key: Tuple[Any, ...], meta: Dict[str, Any], msg: bytes) -> None:
            fname, step, _ = key
            if fname in ("tp_cum", "tp_hr") and step == 24:
                arr, _ = decode_grib2_crop(msg, stride=1)
                dst[:, :] = np.maximum(0.0, arr)
                found[0] = True

        try:
            _stream_grib2_messages(url, "SP1", 24, _on_match, retries=2)
            print(f"[past_rain] -{hours_back}h ({past_dt.strftime('%Y-%m-%dT%H:00Z')}): {'OK' if found[0] else 'missing step 24'}")
        except Exception as exc:
            print(f"[past_rain] -{hours_back}h unavailable ({exc})")
    return r24, r48, r72


# ==============================================================================
# FULL 48H BUILD ORCHESTRATOR
# ==============================================================================

def _get_or_nan(store: Dict[Tuple[Any, ...], np.ndarray], key: Tuple[Any, ...], shape: Tuple[int, int]) -> np.ndarray:
    arr = store.get(key)
    if arr is None:
        return np.full(shape, np.nan, dtype=np.float32)
    return arr


def download_and_build_aviation_binaries(
    target_hours: int = 48,
    run_dt: Optional[datetime] = None,
    workers: int = 7,
    skip_past_rain: bool = False,
    out_dir: Path = DATA_DIR,
    use_cache: bool = True,
    max_new_blocks: Optional[int] = None,
    finalize_only: bool = False,
) -> Dict[str, Any]:
    """Download AROME 0.025 deg blocks sequentially (with per-block resume cache) and emit fixed-size O(1) binaries."""
    t_start = time.monotonic()
    _load_c_decoder()

    if run_dt is None:
        print(f"[arome] Detecting latest complete AROME 0.025° run for {target_hours}h ...")
        run_dt = detect_latest_complete_arome_run(target_hours=target_hours)
    run_dt = run_dt.replace(minute=0, second=0, microsecond=0, tzinfo=timezone.utc)
    run_iso = run_dt.strftime("%Y-%m-%dT%H:00:00Z")
    run_tag = run_dt.strftime("%Y%m%dT%HZ")
    run_ts_utc = int(run_dt.timestamp())
    print(f"[arome] Using run {run_iso} (target={target_hours}h, workers={workers})")

    # Fetch steps 1..target_hours so every hour has full precip/gust/cloud/TKE coverage
    first_step_hour = 1
    n_hours = int(target_hours)
    blocks = [b for b in AROME_BLOCKS if b[1] <= target_hours]

    cache_dir = out_dir / ".block_cache" / run_tag
    if use_cache:
        cache_dir.mkdir(parents=True, exist_ok=True)
    orog_cache_p = cache_dir / "orog_sfc.npy"

    # Allocate final compact uint8 cubes (~1.1 GB total for 48h — fits easily in RAM)
    sfc_hourly = np.zeros((SFC_N_LAT, SFC_N_LON, n_hours, SFC_STEP_BYTES), dtype=np.uint8)
    prof_cube = np.zeros((PROF_N_LAT, PROF_N_LON, n_hours, PROF_N_LEVELS, 8), dtype=np.uint8)
    orog_sfc_m = np.full((SFC_N_LAT, SFC_N_LON), np.nan, dtype=np.float32)
    if use_cache and orog_cache_p.exists():
        orog_sfc_m = np.load(orog_cache_p)

    # Carry-over cumulative precipitation across block boundaries
    prev_cum: Dict[str, np.ndarray] = {
        "tp": np.zeros((SFC_N_LAT, SFC_N_LON), dtype=np.float32),
        "snow": np.zeros((SFC_N_LAT, SFC_N_LON), dtype=np.float32),
        "graupel": np.zeros((SFC_N_LAT, SFC_N_LON), dtype=np.float32),
    }

    sfc_shape = (SFC_N_LAT, SFC_N_LON)
    prof_shape = (PROF_N_LAT, PROF_N_LON)
    total_mb = 0.0
    fetched_blocks = 0

    for block_name, b_start, b_end in blocks:
        blk_end_clamped = min(b_end, target_hours)
        step_start = max(first_step_hour, b_start)
        h0 = step_start - first_step_hour
        h1 = blk_end_clamped - first_step_hour + 1
        sfc_blk_p = cache_dir / f"{block_name}_sfc.npy"
        prof_blk_p = cache_dir / f"{block_name}_prof.npy"
        cum_blk_p = cache_dir / f"{block_name}_cum.npz"

        if use_cache and sfc_blk_p.exists() and prof_blk_p.exists() and cum_blk_p.exists():
            print(f"\n[block {block_name}] Loaded from cache ({step_start}h..{blk_end_clamped}h)")
            sfc_hourly[:, :, h0:h1, :] = np.load(sfc_blk_p)
            prof_cube[:, :, h0:h1, :, :] = np.load(prof_blk_p)
            with np.load(cum_blk_p) as cz:
                for k in ("tp", "snow", "graupel"):
                    prev_cum[k] = cz[k]
            continue

        if finalize_only or (max_new_blocks is not None and fetched_blocks >= max_new_blocks):
            elapsed = time.monotonic() - t_start
            print(f"\n[pause] Cached batch complete after {fetched_blocks} new block(s) in {elapsed:.1f}s. Re-run to continue.")
            return {"partial": True, "run_utc": run_iso, "fetched_blocks": fetched_blocks, "next_block": block_name}

        blk_t0 = time.monotonic()
        print(f"\n[block {block_name}] Streaming {len(REQUIRED_PACKAGES)} packages ({b_start}h..{blk_end_clamped}h) ...")
        pkg_data: Dict[str, Dict[Tuple[Any, ...], np.ndarray]] = {}
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(REQUIRED_PACKAGES)))) as ex:
            futs = {
                ex.submit(_fetch_package_block, pkg, run_dt, block_name, blk_end_clamped): pkg
                for pkg in REQUIRED_PACKAGES
            }
            for fut in as_completed(futs):
                pkg, arrs, stats = fut.result()
                pkg_data[pkg] = arrs
                total_mb += stats["mb"]
                print(
                    f"  - {pkg:<3}: {stats['mb']:6.1f} MB | "
                    f"{stats['msgs_kept']:3d}/{stats['msgs_total']:4d} msgs | {stats['elapsed_s']:5.1f}s"
                )

        sp1 = pkg_data["SP1"]
        sp2 = pkg_data["SP2"]
        hp1 = pkg_data["HP1"]
        hp2 = pkg_data["HP2"]
        ip1 = pkg_data["IP1"]
        ip2 = pkg_data["IP2"]
        ip4 = pkg_data["IP4"]

        if ("orog", 0, 0) in sp2:
            orog_sfc_m = sp2[("orog", 0, 0)]
            if use_cache:
                np.save(orog_cache_p, orog_sfc_m)

        # Pack each step in this block
        for step_h in range(step_start, blk_end_clamped + 1):
            h_idx = step_h - first_step_hour

            # De-accumulate tp, snow, graupel cleanly across block boundaries
            def _hourly_precip(base_name: str) -> np.ndarray:
                hr_key = (f"{base_name}_hr", step_h, 0)
                cum_key = (f"{base_name}_cum", step_h, 0)
                if hr_key in sp1:
                    return np.maximum(0.0, sp1[hr_key])
                if cum_key in sp1:
                    cum = np.maximum(0.0, sp1[cum_key])
                    diff = np.maximum(0.0, cum - prev_cum[base_name])
                    prev_cum[base_name] = cum
                    return diff
                return np.full(sfc_shape, np.nan, dtype=np.float32)

            hourly_tp = _hourly_precip("tp")
            hourly_snow = _hourly_precip("snow")
            hourly_graupel = _hourly_precip("graupel")

            sp1_step = {
                "t2m": _get_or_nan(sp1, ("t2m", step_h, 0), sfc_shape),
                "r2m": _get_or_nan(sp1, ("r2m", step_h, 0), sfc_shape),
                "u10": _get_or_nan(sp1, ("u10", step_h, 0), sfc_shape),
                "v10": _get_or_nan(sp1, ("v10", step_h, 0), sfc_shape),
                "fg10": _get_or_nan(sp1, ("fg10", step_h, 0), sfc_shape),
                "prmsl": _get_or_nan(sp1, ("prmsl", step_h, 0), sfc_shape),
            }
            sp2_step = {
                "td2m": _get_or_nan(sp2, ("td2m", step_h, 0), sfc_shape),
                "blh": _get_or_nan(sp2, ("blh", step_h, 0), sfc_shape),
                "cape": _get_or_nan(sp2, ("cape", step_h, 0), sfc_shape),
                "lcc": _get_or_nan(sp2, ("lcc", step_h, 0), sfc_shape),
                "mcc": _get_or_nan(sp2, ("mcc", step_h, 0), sfc_shape),
                "hcc": _get_or_nan(sp2, ("hcc", step_h, 0), sfc_shape),
            }

            n_all = len(ALL_HP_LEVELS_M)
            t_agl = np.empty((n_all, SFC_N_LAT, SFC_N_LON), dtype=np.float32)
            cc_agl = np.empty((n_all, SFC_N_LAT, SFC_N_LON), dtype=np.float32)
            clwc_agl = np.empty((n_all, SFC_N_LAT, SFC_N_LON), dtype=np.float32)
            tke_max_agl = np.full(sfc_shape, -np.inf, dtype=np.float32)
            rain_max_agl = np.full(sfc_shape, -np.inf, dtype=np.float32)
            snow_max_agl = np.full(sfc_shape, -np.inf, dtype=np.float32)

            for k, lvl in enumerate(ALL_HP_LEVELS_M):
                t_agl[k] = _get_or_nan(hp1, ("t", step_h, lvl), sfc_shape)
                cc_agl[k] = _get_or_nan(hp2, ("cc", step_h, lvl), sfc_shape)
                clwc_agl[k] = _get_or_nan(hp2, ("clwc", step_h, lvl), sfc_shape)

                tke_k = hp2.get(("tke", step_h, lvl))
                if tke_k is not None:
                    tke_max_agl = np.fmax(tke_max_agl, tke_k)
                rm_k = hp2.get(("rain_mr", step_h, lvl))
                if rm_k is not None:
                    rain_max_agl = np.fmax(rain_max_agl, rm_k)
                sm_k = hp2.get(("snow_mr", step_h, lvl))
                if sm_k is not None:
                    snow_max_agl = np.fmax(snow_max_agl, sm_k)

            tke_max_agl = np.where(np.isneginf(tke_max_agl), np.nan, tke_max_agl)
            rain_max_agl = np.where(np.isneginf(rain_max_agl), np.nan, rain_max_agl)
            snow_max_agl = np.where(np.isneginf(snow_max_agl), np.nan, snow_max_agl)

            lvl_500 = ALL_HP_LEVELS_M[IDX_500M_IN_ALL]
            u_500_kt = _get_or_nan(hp1, ("u", step_h, lvl_500), sfc_shape)
            v_500_kt = _get_or_nan(hp1, ("v", step_h, lvl_500), sfc_shape)

            ip_iso_list = [
                (
                    ip1.get(("t", step_h, p_hpa)),
                    ip1.get(("z", step_h, p_hpa)),
                )
                for p_hpa in ISO0_IP_LEVELS_HPA
            ]
            cc_pl_dict = {
                p_hpa: ip2.get(("cc", step_h, p_hpa))
                for p_hpa in PROF_PL_LEVELS_HPA
            }

            sfc_hourly[:, :, h_idx, :] = pack_sfc_step(
                sp1=sp1_step,
                sp2=sp2_step,
                t_agl=t_agl,
                u_500m_kt=u_500_kt,
                v_500m_kt=v_500_kt,
                cc_agl=cc_agl,
                clwc_agl=clwc_agl,
                tke_max_agl=tke_max_agl,
                rain_mr_max_agl=rain_max_agl,
                snow_mr_max_agl=snow_max_agl,
                ip_iso_list=ip_iso_list,
                cc_pl_dict=cc_pl_dict,
                orog_m=orog_sfc_m,
                hourly_tp=hourly_tp,
                hourly_snow=hourly_snow,
                hourly_graupel=hourly_graupel,
            )

            # Pack 12 selected AGL levels (strided by PROF_STRIDE=2)
            for li, lvl in enumerate(PROF_AGL_LEVELS_M):
                spec = PROF_LEVEL_SPECS[li]
                idx_all = AGL_IDX_IN_ALL[li]
                prof_cube[:, :, h_idx, li, :] = pack_prof_level(
                    u_kt=_get_or_nan(hp1, ("u", step_h, lvl), sfc_shape)[::PROF_STRIDE, ::PROF_STRIDE],
                    v_kt=_get_or_nan(hp1, ("v", step_h, lvl), sfc_shape)[::PROF_STRIDE, ::PROF_STRIDE],
                    t_c=t_agl[idx_all, ::PROF_STRIDE, ::PROF_STRIDE],
                    rh_pct=_get_or_nan(hp1, ("r", step_h, lvl), sfc_shape)[::PROF_STRIDE, ::PROF_STRIDE],
                    cc_pct=cc_agl[idx_all, ::PROF_STRIDE, ::PROF_STRIDE],
                    clwc_gkg=clwc_agl[idx_all, ::PROF_STRIDE, ::PROF_STRIDE],
                    tke_m2s2=_get_or_nan(hp2, ("tke", step_h, lvl), sfc_shape)[::PROF_STRIDE, ::PROF_STRIDE],
                    rain_mr_gkg=_get_or_nan(hp2, ("rain_mr", step_h, lvl), sfc_shape)[::PROF_STRIDE, ::PROF_STRIDE],
                    snow_mr_gkg=_get_or_nan(hp2, ("snow_mr", step_h, lvl), sfc_shape)[::PROF_STRIDE, ::PROF_STRIDE],
                    wind_scale_kt=float(spec["wind_scale_kt"]),
                )

            # Pack 3 PL levels (700, 600, 500 hPa)
            for pi, p_hpa in enumerate(PROF_PL_LEVELS_HPA):
                li = len(PROF_AGL_LEVELS_M) + pi
                spec = PROF_LEVEL_SPECS[li]
                prof_cube[:, :, h_idx, li, :] = pack_prof_level(
                    u_kt=_get_or_nan(ip1, ("u", step_h, p_hpa), prof_shape),
                    v_kt=_get_or_nan(ip1, ("v", step_h, p_hpa), prof_shape),
                    t_c=_get_or_nan(ip1, ("t", step_h, p_hpa), prof_shape),
                    rh_pct=_get_or_nan(ip1, ("r", step_h, p_hpa), prof_shape),
                    cc_pct=_get_or_nan(ip2, ("cc", step_h, p_hpa), prof_shape),
                    clwc_gkg=_get_or_nan(ip2, ("clwc", step_h, p_hpa), prof_shape),
                    tke_m2s2=_get_or_nan(ip4, ("tke", step_h, p_hpa), prof_shape),
                    rain_mr_gkg=_get_or_nan(ip2, ("rain_mr", step_h, p_hpa), prof_shape),
                    snow_mr_gkg=_get_or_nan(ip2, ("snow_mr", step_h, p_hpa), prof_shape),
                    wind_scale_kt=float(spec["wind_scale_kt"]),
                )

        if use_cache:
            np.save(sfc_blk_p, sfc_hourly[:, :, h0:h1, :])
            np.save(prof_blk_p, prof_cube[:, :, h0:h1, :, :])
            np.savez(cum_blk_p, tp=prev_cum["tp"], snow=prev_cum["snow"], graupel=prev_cum["graupel"])

        # Free block dicts immediately before moving to the next block
        pkg_data.clear()
        fetched_blocks += 1
        print(f"[block {block_name}] Packed & cached in {time.monotonic() - blk_t0:.1f}s")

    # Fetch J-1/J-2/J-3 cumulative precipitation for runway saturation warning
    if skip_past_rain:
        nan_grid = np.full(sfc_shape, np.nan, dtype=np.float32)
        rain_24h, rain_48h, rain_72h = nan_grid, nan_grid, nan_grid
    else:
        print("\n[past_rain] Fetching J-1 / J-2 / J-3 runway precipitation history ...")
        rain_24h, rain_48h, rain_72h = fetch_past_runway_precip(run_dt)

    print("\n[writer] Writing fixed-size O(1) Protobuf 3 binaries ...")
    meta = write_aviation_binaries(
        run_iso=run_iso,
        run_ts_utc=run_ts_utc,
        first_step_hour=first_step_hour,
        n_hours=n_hours,
        orog_sfc_m=orog_sfc_m,
        rain_24h=rain_24h,
        rain_48h=rain_48h,
        rain_72h=rain_72h,
        sfc_hourly=sfc_hourly,
        prof_cube=prof_cube,
        out_dir=out_dir,
    )
    elapsed_total = time.monotonic() - t_start
    meta["stats"] = {
        "streamed_mb": round(total_mb, 1),
        "elapsed_s": round(elapsed_total, 1),
        "avg_mb_s": round(total_mb / max(0.1, elapsed_total), 1),
    }
    print(
        f"[done] Run {run_iso} compiled in {elapsed_total:.1f}s "
        f"({total_mb:.1f} MB streamed, {meta['stats']['avg_mb_s']:.1f} MB/s). "
        f"SFC={meta['sfc']['file_size_bytes']:,} B, PROF={meta['prof']['file_size_bytes']:,} B"
    )
    return meta
