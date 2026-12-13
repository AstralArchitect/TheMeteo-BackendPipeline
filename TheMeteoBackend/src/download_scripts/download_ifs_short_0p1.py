#!/usr/bin/env python3
"""
ECMWF IFS 0.1° (0p1) Short-Term Downloader.
Adapte de download_ifs.py en reutilisant AdaptiveBandwidthController, le striping multi-miroirs,
les sessions HTTP Keep-Alive et la fusion de plages HTTP Range (_coalesce_grib_ranges).
"""

import json
import logging
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ecmwf.opendata import Client

from src.download_scripts.download_ifs import (
    DEFAULT_MAX_RETRIES,
    DIRECT_MIRROR_BASES,
    ECMWF_MIRRORS,
    FAST_STRIPED_MIRRORS,
    AdaptiveBandwidthController,
    _build_mirror_plan,
    _coalesce_grib_ranges,
    _get_mirror_session,
)

SHORT_0P1_OPER_SFC_BASE: List[str] = [
    "2t", "2d", "10u", "10v", "msl", "tcc", "lcc", "mcc", "hcc", "mucape"
]
SHORT_0P1_OPER_SFC_STEPN: List[str] = SHORT_0P1_OPER_SFC_BASE + ["tp", "sf", "10fg"]
SHORT_0P1_OPER_PL_PARAMS: List[str] = ["t", "w"]
SHORT_0P1_OPER_PL_LEVELS: List[int] = [850, 500, 700]
SHORT_0P1_ENFO_SFC_PARAMS: List[str] = ["tp"]

_RUN_YMD_0P1_CACHE_LOCK = threading.Lock()
_RUN_YMD_0P1_CACHE: Dict[Tuple[int, str, str], Tuple[str, float]] = {}


def _build_direct_grib_base_url_0p1(
    mirror: str,
    ymd: str,
    run_time: int,
    stream: str,
    step: int,
    levtype: str,
) -> Optional[str]:
    base = DIRECT_MIRROR_BASES.get(mirror)
    if not base:
        return None
    if stream == "oper":
        eff_stream = "scda" if run_time in (6, 18) else "oper"
        file_type = "fc"
    else:
        eff_stream = "enfo"
        file_type = "ef"
    return (
        f"{base}/{ymd}/{run_time:02d}z/ifs/0p1/{eff_stream}/"
        f"{ymd}{run_time:02d}0000-{step}h-{eff_stream}-{file_type}-{levtype}"
    )


def _resolve_run_ymd_0p1(
    run_time: int,
    stream: str,
    probe_step: int,
    levtype: str = "sfc",
    preferred_mirrors: Optional[List[str]] = None,
) -> Optional[str]:
    eff_stream = "enfo" if stream != "oper" else ("scda" if run_time in (6, 18) else "oper")
    cache_key = (run_time, eff_stream, levtype)
    now_ts = time.time()
    with _RUN_YMD_0P1_CACHE_LOCK:
        cached = _RUN_YMD_0P1_CACHE.get(cache_key)
        if cached and (now_ts - cached[1]) < 300.0:
            return cached[0]

    now_utc = datetime.now(timezone.utc)
    candidate_ymds = [(now_utc - timedelta(days=d)).strftime("%Y%m%d") for d in range(0, 3)]
    mirrors = [m for m in (preferred_mirrors or list(FAST_STRIPED_MIRRORS)) if m in DIRECT_MIRROR_BASES]

    for ymd in candidate_ymds:
        run_dt = datetime.strptime(ymd, "%Y%m%d").replace(hour=run_time, tzinfo=timezone.utc)
        if run_dt > now_utc + timedelta(minutes=15):
            continue
        for m in mirrors:
            url_base = _build_direct_grib_base_url_0p1(m, ymd, run_time, stream, probe_step, levtype)
            if not url_base:
                continue
            try:
                resp = _get_mirror_session(m).head(url_base + ".index", timeout=(4.0, 8.0))
                if resp.status_code == 200:
                    with _RUN_YMD_0P1_CACHE_LOCK:
                        _RUN_YMD_0P1_CACHE[cache_key] = (ymd, time.time())
                    return ymd
            except Exception:
                continue
    return None


def resolve_latest_complete_0p1_short_run(
    max_step_override: int = 0,
    date_arg: Optional[str] = None,
    time_arg: Optional[int] = None,
    mirrors: Optional[List[str]] = None,
) -> Tuple[str, int]:
    """Resout le dernier run 00z/12z complet en IFS 0.1° pour le court terme."""
    if date_arg and time_arg is not None:
        return date_arg, time_arg

    check_mirrors = [m for m in (mirrors or list(FAST_STRIPED_MIRRORS)) if m in DIRECT_MIRROR_BASES]
    now_utc = datetime.now(timezone.utc)

    for d in range(0, 3):
        dt = now_utc - timedelta(days=d)
        ymd = dt.strftime("%Y%m%d")
        for rt in (12, 0):
            if date_arg and ymd != date_arg:
                continue
            if time_arg is not None and rt != time_arg:
                continue
            if datetime(dt.year, dt.month, dt.day, rt, 0, tzinfo=timezone.utc) > now_utc:
                continue
            probe_step = max_step_override if max_step_override > 0 else max(3, 60 - rt)
            for m in check_mirrors:
                u_oper = _build_direct_grib_base_url_0p1(m, ymd, rt, "oper", probe_step, "sfc")
                u_enfo = _build_direct_grib_base_url_0p1(m, ymd, rt, "enfo", probe_step, "sfc")
                if not u_oper or not u_enfo:
                    continue
                try:
                    s = _get_mirror_session(m)
                    if s.head(u_oper + ".index", timeout=6.0).status_code == 200 and \
                       s.head(u_enfo + ".index", timeout=6.0).status_code == 200:
                        return ymd, rt
                except Exception:
                    continue

    raise RuntimeError("Aucun run 00z/12z IFS 0.1° complet trouve sur les miroirs.")


def _fast_download_grib_subset_0p1(
    mirror: str,
    ymd: str,
    run_time: int,
    step: int,
    stream: str,
    req_type: str,
    params: List[str],
    target_path: str,
    levtype: str = "sfc",
    levelist: Optional[List[int]] = None,
    abort_event: Optional[threading.Event] = None,
) -> Tuple[int, int, int]:
    """
    Telecharge directement un sous-ensemble GRIB2 0p1 depuis un miroir public.
    Retourne (n_bytes, n_spans, n_messages).
    """
    url_base = _build_direct_grib_base_url_0p1(mirror, ymd, run_time, stream, step, levtype)
    if not url_base:
        raise ValueError(f"Miroir '{mirror}' non supporte en mode Range direct")
    if abort_event is not None and abort_event.is_set():
        raise RuntimeError("Telechargement annule (abort_event)")

    sess = _get_mirror_session(mirror)
    idx_url = url_base + ".index"
    grib_url = url_base + ".grib2"

    idx_resp = sess.get(idx_url, timeout=(6.0, 15.0))
    idx_resp.raise_for_status()

    param_set = set(params)
    level_set = {str(lv) for lv in levelist} if levelist else None
    matched_ranges: List[Tuple[int, int]] = []

    for raw_line in idx_resp.text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("param") not in param_set:
            continue
        if rec.get("type") != req_type:
            continue
        if levtype == "pl":
            if rec.get("levtype") != "pl":
                continue
            if level_set is not None and str(rec.get("levelist")) not in level_set:
                continue
        else:
            if rec.get("levtype") == "pl":
                continue
        off = rec.get("_offset")
        length = rec.get("_length")
        if off is not None and length is not None and int(length) > 0:
            matched_ranges.append((int(off), int(length)))

    if not matched_ranges:
        raise RuntimeError(f"Aucun message GRIB trouve dans {idx_url} pour params={params}, type={req_type}")
    if req_type == "pf" and len(matched_ranges) < 50:
        raise RuntimeError(
            f"Index incomplet dans {idx_url} : {len(matched_ranges)} messages pf (attendu >= 50)"
        )

    spans = _coalesce_grib_ranges(matched_ranges)

    def _fetch_one_span(span_idx: int, span_start: int, span_end: int, msgs: List[Tuple[int, int]]) -> Tuple[int, bytes]:
        if abort_event is not None and abort_event.is_set():
            raise RuntimeError("Telechargement annule (abort_event)")
        expected_len = span_end - span_start
        headers = {"Range": f"bytes={span_start}-{span_end - 1}"}
        resp = sess.get(grib_url, headers=headers, timeout=(8.0, 45.0))
        if resp.status_code not in (200, 206):
            resp.raise_for_status()
        data = resp.content
        if resp.status_code == 206:
            if len(data) != expected_len:
                raise IOError(f"Longueur Range inattendue sur {mirror} ({len(data)} != {expected_len})")
            base_buf = data
        else:
            if len(data) < span_end:
                raise IOError(f"Reponse 200 tronquee sur {mirror} ({len(data)} < {span_end})")
            base_buf = data[span_start:span_end]

        if len(msgs) == 1 and msgs[0][0] == 0 and msgs[0][1] == expected_len:
            return span_idx, base_buf
        mv = memoryview(base_buf)
        return span_idx, b"".join(mv[rel_off:rel_off + msg_len] for rel_off, msg_len in msgs)

    intra_workers = min(2 if mirror == "aws" else 4, len(spans))
    ordered_chunks: List[Optional[bytes]] = [None] * len(spans)

    if intra_workers <= 1:
        for idx_i, (s_start, s_end, s_msgs) in enumerate(spans):
            _, chunk_bytes = _fetch_one_span(idx_i, s_start, s_end, s_msgs)
            ordered_chunks[idx_i] = chunk_bytes
    else:
        with ThreadPoolExecutor(max_workers=intra_workers, thread_name_prefix=f"Range0p1-{mirror}") as pool:
            futs = [
                pool.submit(_fetch_one_span, idx_i, s_start, s_end, s_msgs)
                for idx_i, (s_start, s_end, s_msgs) in enumerate(spans)
            ]
            for fut in futs:
                idx_i, chunk_bytes = fut.result()
                ordered_chunks[idx_i] = chunk_bytes

    total_written = 0
    with open(target_path, "wb") as out_f:
        for chunk_bytes in ordered_chunks:
            if chunk_bytes:
                out_f.write(chunk_bytes)
                total_written += len(chunk_bytes)

    return total_written, len(spans), len(matched_ranges)


def download_ifs_short_0p1_step(
    step: int,
    ymd: str,
    run_time: int,
    cache_dir: Path,
    source: str = "google",
    max_retries: int = DEFAULT_MAX_RETRIES,
    force_download: bool = False,
    controller: Optional[AdaptiveBandwidthController] = None,
    abort_event: Optional[threading.Event] = None,
) -> Dict[str, Any]:
    """
    Telecharge une echeance IFS 0.1° Court Terme (oper sfc+pl et enfo tp pour step > 0)
    avec bascule multi-miroirs et telemetrie detaillee.
    """
    t_step_start = time.perf_counter()
    oper_path = cache_dir / f"step_{step:03d}_oper.grib2"
    enfo_path = (cache_dir / f"step_{step:03d}_enfo.grib2") if step > 0 else None

    oper_cached = (not force_download) and oper_path.exists() and oper_path.stat().st_size > 50_000
    enfo_cached = (enfo_path is None) or (
        (not force_download) and enfo_path.exists() and enfo_path.stat().st_size > 50_000
    )

    if oper_cached and enfo_cached:
        oper_bytes = oper_path.stat().st_size
        enfo_bytes = enfo_path.stat().st_size if enfo_path else 0
        return {
            "step": step,
            "mirror": "cache",
            "oper_path": oper_path,
            "enfo_path": enfo_path,
            "oper_bytes": oper_bytes,
            "enfo_bytes": enfo_bytes,
            "total_bytes": oper_bytes + enfo_bytes,
            "oper_s": 0.0,
            "enfo_s": 0.0,
            "total_s": time.perf_counter() - t_step_start,
            "from_cache": True,
            "mbps": 0.0,
        }

    oper_sfc_params = SHORT_0P1_OPER_SFC_BASE if step == 0 else SHORT_0P1_OPER_SFC_STEPN
    n_mirrors = len(ECMWF_MIRRORS)
    effective_retries = max(int(max_retries), n_mirrors)
    total_rounds = (effective_retries + n_mirrors - 1) // n_mirrors

    tmp_oper_sfc = str(oper_path) + ".sfc.tmp"
    tmp_oper_pl = str(oper_path) + ".pl.tmp"
    tmp_enfo = (str(enfo_path) + ".tmp") if enfo_path else None

    attempt = 0
    errors_by_mirror: Dict[str, str] = {}

    for round_idx in range(total_rounds):
        round_mirrors = _build_mirror_plan(controller, source, step + round_idx)
        for curr_source in round_mirrors:
            if attempt >= effective_retries:
                break
            if abort_event is not None and abort_event.is_set():
                raise RuntimeError(f"Telechargement annule pour H+{step:03d}h")
            attempt += 1

            try:
                t_oper_0 = time.perf_counter()
                if curr_source in DIRECT_MIRROR_BASES:
                    _fast_download_grib_subset_0p1(
                        mirror=curr_source,
                        ymd=ymd,
                        run_time=run_time,
                        step=step,
                        stream="oper",
                        req_type="fc",
                        params=oper_sfc_params,
                        target_path=tmp_oper_sfc,
                        levtype="sfc",
                        abort_event=abort_event,
                    )
                    _fast_download_grib_subset_0p1(
                        mirror=curr_source,
                        ymd=ymd,
                        run_time=run_time,
                        step=step,
                        stream="oper",
                        req_type="fc",
                        params=SHORT_0P1_OPER_PL_PARAMS,
                        target_path=tmp_oper_pl,
                        levtype="pl",
                        levelist=SHORT_0P1_OPER_PL_LEVELS,
                        abort_event=abort_event,
                    )
                else:
                    client = Client(source=curr_source, model="ifs", resol="0p1", maximum_retries=2, retry_after=2)
                    client.retrieve(
                        date=ymd, time=run_time, step=step, stream="oper", type="fc",
                        levtype="sfc", param=oper_sfc_params, target=tmp_oper_sfc
                    )
                    client.retrieve(
                        date=ymd, time=run_time, step=step, stream="oper", type="fc",
                        levtype="pl", levelist=SHORT_0P1_OPER_PL_LEVELS,
                        param=SHORT_0P1_OPER_PL_PARAMS, target=tmp_oper_pl
                    )

                with open(tmp_oper_sfc, "ab") as out_f, open(tmp_oper_pl, "rb") as in_f:
                    out_f.write(in_f.read())
                os.remove(tmp_oper_pl)
                os.replace(tmp_oper_sfc, oper_path)
                oper_s = time.perf_counter() - t_oper_0

                enfo_s = 0.0
                if enfo_path is not None and tmp_enfo is not None:
                    t_enfo_0 = time.perf_counter()
                    if curr_source in DIRECT_MIRROR_BASES:
                        _fast_download_grib_subset_0p1(
                            mirror=curr_source,
                            ymd=ymd,
                            run_time=run_time,
                            step=step,
                            stream="enfo",
                            req_type="pf",
                            params=SHORT_0P1_ENFO_SFC_PARAMS,
                            target_path=tmp_enfo,
                            levtype="sfc",
                            abort_event=abort_event,
                        )
                    else:
                        client = Client(source=curr_source, model="ifs", resol="0p1", maximum_retries=2, retry_after=2)
                        client.retrieve(
                            date=ymd, time=run_time, step=step, stream="enfo", type="pf",
                            levtype="sfc", param=SHORT_0P1_ENFO_SFC_PARAMS, target=tmp_enfo
                        )
                    os.replace(tmp_enfo, enfo_path)
                    enfo_s = time.perf_counter() - t_enfo_0

                total_s = time.perf_counter() - t_step_start
                oper_bytes = oper_path.stat().st_size
                enfo_bytes = enfo_path.stat().st_size if enfo_path else 0
                total_bytes = oper_bytes + enfo_bytes
                mb = total_bytes / (1024.0 * 1024.0)
                mbps = mb / max(0.01, total_s)

                if controller is not None:
                    controller.record_mirror_success(curr_source, mb=mb, duration=total_s, step=step)

                return {
                    "step": step,
                    "mirror": curr_source,
                    "oper_path": oper_path,
                    "enfo_path": enfo_path,
                    "oper_bytes": oper_bytes,
                    "enfo_bytes": enfo_bytes,
                    "total_bytes": total_bytes,
                    "oper_s": oper_s,
                    "enfo_s": enfo_s,
                    "total_s": total_s,
                    "from_cache": False,
                    "mbps": mbps,
                }
            except Exception as exc:
                errors_by_mirror[curr_source] = str(exc)
                for tmp_f in (tmp_oper_sfc, tmp_oper_pl, tmp_enfo):
                    if tmp_f and os.path.exists(tmp_f):
                        try:
                            os.remove(tmp_f)
                        except Exception:
                            pass
                if controller is not None:
                    controller.record_error(failed_source=curr_source, error=exc)

    raise RuntimeError(f"Echec telechargement H+{step:03d}h apres {attempt} tentatives : {errors_by_mirror}")


def download_ifs_short_0p1_all(
    cache_root: Path,
    source: str = "google",
    date_arg: Optional[str] = None,
    time_arg: Optional[int] = None,
    max_step_override: int = 0,
    threads: int = 8,
    force_download: bool = False,
) -> Tuple[str, int, Dict[int, Dict[str, Any]], Dict[str, Any]]:
    """
    Orchestre le telechargement complet IFS 0.1° Court Terme avec AdaptiveBandwidthController.
    """
    t_resolve_0 = time.perf_counter()
    mirrors_pref = [source] + [m for m in FAST_STRIPED_MIRRORS if m != source]
    ymd, run_time = resolve_latest_complete_0p1_short_run(
        max_step_override=max_step_override,
        date_arg=date_arg,
        time_arg=time_arg,
        mirrors=mirrors_pref,
    )
    resolve_s = time.perf_counter() - t_resolve_0

    eff_max_step = max_step_override if max_step_override > 0 else max(0, 60 - run_time)
    steps = list(range(0, eff_max_step + 1, 3))

    cache_dir = Path(cache_root) / f"{ymd}_{run_time:02d}z"
    cache_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("ifs_short_0p1_dl")
    controller = AdaptiveBandwidthController(
        model_label="IFS-0p1-Short",
        initial_source=source,
        min_threads=2,
        max_threads=max(4, min(20, threads)),
        reuse_calibration=False,
        logger=logger,
    )

    t_dl_0 = time.perf_counter()
    results: Dict[int, Dict[str, Any]] = {}
    abort_event = threading.Event()

    with ThreadPoolExecutor(max_workers=controller.max_threads, thread_name_prefix="IFS0p1DL") as executor:
        pending: Dict[Any, int] = {}
        cursor = 0
        try:
            while cursor < len(steps) or pending:
                while cursor < len(steps) and len(pending) < controller.current_threads:
                    s = steps[cursor]
                    cursor += 1
                    fut = executor.submit(
                        download_ifs_short_0p1_step,
                        s, ymd, run_time, cache_dir, controller.preferred_source,
                        DEFAULT_MAX_RETRIES, force_download, controller, abort_event,
                    )
                    pending[fut] = s

                if not pending:
                    break

                done, _ = wait(pending.keys(), return_when=FIRST_COMPLETED)
                for fut in done:
                    s = pending.pop(fut)
                    res = fut.result()
                    results[s] = res
                    if not res["from_cache"]:
                        controller.on_step_completed(
                            s, res["total_bytes"] / (1024.0 * 1024.0), res["total_s"],
                            str(cache_dir), 0,
                        )
        except Exception:
            abort_event.set()
            raise

    dl_wall_s = time.perf_counter() - t_dl_0
    total_bytes = sum(r["total_bytes"] for r in results.values())
    net_bytes = sum(r["total_bytes"] for r in results.values() if not r["from_cache"])
    sum_thread_s = sum(r["total_s"] for r in results.values())

    mirror_counts: Dict[str, int] = {}
    for r in results.values():
        mirror_counts[r["mirror"]] = mirror_counts.get(r["mirror"], 0) + 1

    summary = {
        "resolve_s": resolve_s,
        "dl_wall_s": dl_wall_s,
        "sum_thread_s": sum_thread_s,
        "total_bytes": total_bytes,
        "net_bytes": net_bytes,
        "agg_mbps": (net_bytes / (1024.0 * 1024.0)) / max(0.01, dl_wall_s) if net_bytes > 0 else 0.0,
        "mirror_counts": mirror_counts,
        "cache_dir": cache_dir,
        "steps": steps,
    }
    return ymd, run_time, results, summary
