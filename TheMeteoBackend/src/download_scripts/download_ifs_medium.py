#!/usr/bin/env python3
"""
ECMWF IFS Moyen Terme (0.25° enfo/pf, H+36..H+204) Downloader optimisé.
Reutilise AdaptiveBandwidthController, le striping multi-miroirs,
les sessions HTTP Keep-Alive et la fusion de plages HTTP Range (_coalesce_grib_ranges)
avec decoupage exact des messages GRIB (zero octet de gap ecrit en RAM).
"""

import json
import logging
import os
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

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

MEDIUM_0P25_ENFO_PARAMS: List[str] = [
    "2t", "2d", "10u", "10v", "msl", "10fg", "10fg3", "10fg6", "tcc", "tp", "sf"
]
MEDIUM_ENFO_PARAMS: List[str] = MEDIUM_0P25_ENFO_PARAMS


def compute_medium_steps(run_hour: int) -> Tuple[List[int], List[int]]:
    """
    Retourne (expected_grib_steps, target_3h_steps) pour H+36..H+204 relatif a 00z.
    """
    min_med_step = max(0, 36 - run_hour)
    max_med_step = max(min_med_step, 204 - run_hour)

    expected_steps = [s for s in range(min_med_step, min(144, max_med_step) + 1, 3)]
    if max_med_step > 144:
        start_6h = max(150, ((min_med_step + 5) // 6) * 6 if min_med_step > 144 else 150)
        expected_steps += [s for s in range(start_6h, max_med_step + 1, 6)]

    target_steps = [s for s in range(min_med_step, max_med_step + 1, 3)]
    return expected_steps, target_steps


def _build_direct_grib_base_url_medium(
    mirror: str,
    ymd: str,
    run_time: int,
    step: int,
    resolution: str = "0p25",
) -> Optional[str]:
    base = DIRECT_MIRROR_BASES.get(mirror)
    if not base:
        return None
    suffix = "-enfo-ef-sfc" if resolution == "0p1" else "-enfo-ef"
    return (
        f"{base}/{ymd}/{run_time:02d}z/ifs/{resolution}/enfo/"
        f"{ymd}{run_time:02d}0000-{step}h{suffix}"
    )


def resolve_latest_complete_medium_run(
    date_arg: Optional[str] = None,
    time_arg: Optional[int] = None,
    probe_step: Optional[int] = None,
    resolution: str = "0p25",
    mirrors: Optional[List[str]] = None,
) -> Tuple[str, int]:
    """Resout le dernier run 00z/06z/12z/18z complet disponible pour IFS Moyen Terme."""
    if date_arg and time_arg is not None:
        return date_arg, time_arg

    check_mirrors = [m for m in (mirrors or list(FAST_STRIPED_MIRRORS)) if m in DIRECT_MIRROR_BASES]
    now_utc = datetime.now(timezone.utc)

    for d in range(0, 3):
        dt = now_utc - timedelta(days=d)
        ymd = dt.strftime("%Y%m%d")
        for rt in (18, 12, 6, 0):
            if date_arg and ymd != date_arg:
                continue
            if time_arg is not None and rt != time_arg:
                continue
            if datetime(dt.year, dt.month, dt.day, rt, 0, tzinfo=timezone.utc) > now_utc:
                continue
            is_interm = rt in (6, 18)
            if is_interm:
                eff_probe = min(144, probe_step) if (probe_step is not None and probe_step > 0) else 144
            else:
                eff_probe = probe_step if (probe_step is not None and probe_step > 0) else max(48, 204 - rt)
            for m in check_mirrors:
                u_enfo = _build_direct_grib_base_url_medium(m, ymd, rt, eff_probe, resolution=resolution)
                if not u_enfo:
                    continue
                try:
                    s = _get_mirror_session(m)
                    if s.head(u_enfo + ".index", timeout=6.0).status_code == 200:
                        if not is_interm or (probe_step is not None and probe_step <= 144):
                            return ymd, rt
                        parent_rt = rt - 6
                        parent_probe = (probe_step + 6) if (probe_step is not None and probe_step > 144) else max(48, 204 - parent_rt)
                        parent_ok = False
                        for pm in check_mirrors:
                            u_parent = _build_direct_grib_base_url_medium(pm, ymd, parent_rt, parent_probe, resolution=resolution)
                            if not u_parent:
                                continue
                            try:
                                if _get_mirror_session(pm).head(u_parent + ".index", timeout=6.0).status_code == 200:
                                    parent_ok = True
                                    break
                            except Exception:
                                continue
                        if parent_ok:
                            return ymd, rt
                except Exception:
                    continue

    raise RuntimeError(f"Aucun run 00z/06z/12z/18z IFS {resolution} enfo complet trouve sur les miroirs.")


def _fast_download_grib_subset_medium(
    mirror: str,
    ymd: str,
    run_time: int,
    step: int,
    params: Sequence[str],
    target_path: Optional[str],
    resolution: str = "0p25",
    span_workers: int = 20,
    extra_mirrors: Optional[Sequence[str]] = None,
    abort_event: Optional[threading.Event] = None,
) -> Tuple[int, int, int, Optional[bytes]]:
    """
    Telecharge directement un sous-ensemble GRIB2 enfo/pf depuis un ou plusieurs miroirs publics
    (striping dynamique intra-pas par file de spans) et ecrit sur disque ou retourne le buffer RAM.
    Retourne (n_bytes, n_spans, n_messages, data_bytes_or_none).
    """
    url_base = _build_direct_grib_base_url_medium(mirror, ymd, run_time, step, resolution=resolution)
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
        if rec.get("type") != "pf":
            continue
        if rec.get("levtype") == "pl":
            continue
        off = rec.get("_offset")
        length = rec.get("_length")
        if off is not None and length is not None and int(length) > 0:
            matched_ranges.append((int(off), int(length)))

    if not matched_ranges:
        raise RuntimeError(f"Aucun message GRIB pf trouve dans {idx_url} pour params={list(params)}")
    if len(matched_ranges) < 400:
        raise RuntimeError(
            f"Index enfo incomplet dans {idx_url} : {len(matched_ranges)} messages pf (attendu >= 400)"
        )

    spans = _coalesce_grib_ranges(matched_ranges, gap_bytes=1024 * 1024)

    # Verification rapide d'un miroir secondaire pour le striping intra-pas (work-stealing)
    active_mirrors: List[Tuple[str, Any, str]] = [(mirror, sess, grib_url)]
    if extra_mirrors and len(spans) >= 16:
        for sec_m in extra_mirrors:
            if sec_m == mirror or sec_m == "aws" or sec_m not in DIRECT_MIRROR_BASES:
                continue
            sec_base = _build_direct_grib_base_url_medium(sec_m, ymd, run_time, step, resolution=resolution)
            if not sec_base:
                continue
            try:
                sec_sess = _get_mirror_session(sec_m)
                sec_grib = sec_base + ".grib2"
                if sec_sess.head(sec_grib, timeout=2.5).status_code == 200:
                    active_mirrors.append((sec_m, sec_sess, sec_grib))
                    if len(active_mirrors) >= 2:
                        break
            except Exception:
                continue

    def _fetch_one_span_on(
        m_name: str,
        m_sess: Any,
        m_url: str,
        span_start: int,
        span_end: int,
        msgs: List[Tuple[int, int]],
    ) -> bytes:
        if abort_event is not None and abort_event.is_set():
            raise RuntimeError("Telechargement annule (abort_event)")
        expected_len = span_end - span_start
        headers = {"Range": f"bytes={span_start}-{span_end - 1}"}
        resp = m_sess.get(m_url, headers=headers, timeout=(8.0, 60.0))
        if resp.status_code not in (200, 206):
            resp.raise_for_status()
        data = resp.content
        if resp.status_code == 206:
            if len(data) != expected_len:
                raise IOError(f"Longueur Range inattendue sur {m_name} ({len(data)} != {expected_len})")
            base_buf = data
        else:
            if len(data) < span_end:
                raise IOError(f"Reponse 200 tronquee sur {m_name} ({len(data)} < {span_end})")
            base_buf = data[span_start:span_end]

        if len(msgs) == 1 and msgs[0][0] == 0 and msgs[0][1] == expected_len:
            return base_buf
        mv = memoryview(base_buf)
        return b"".join(mv[rel_off:rel_off + msg_len] for rel_off, msg_len in msgs)

    intra_workers = min(2 if (mirror == "aws" and len(active_mirrors) == 1) else max(1, span_workers), len(spans))
    ordered_chunks: List[Optional[bytes]] = [None] * len(spans)

    if intra_workers <= 1:
        for idx_i, (s_start, s_end, s_msgs) in enumerate(spans):
            ordered_chunks[idx_i] = _fetch_one_span_on(mirror, sess, grib_url, s_start, s_end, s_msgs)
    else:
        cursor_lock = threading.Lock()
        next_idx = 0
        n_spans = len(spans)

        def _worker_loop(w_id: int) -> None:
            nonlocal next_idx
            # Repartition dynamique: le miroir secondaire prend ~40% des workers,
            # mais comme chaque worker tire a la demande, le plus rapide absorbe plus de spans.
            if len(active_mirrors) > 1 and (w_id % 5) in (1, 3):
                pref_m, pref_sess, pref_url = active_mirrors[1]
            else:
                pref_m, pref_sess, pref_url = active_mirrors[0]

            while True:
                if abort_event is not None and abort_event.is_set():
                    raise RuntimeError("Telechargement annule (abort_event)")
                with cursor_lock:
                    if next_idx >= n_spans:
                        return
                    idx_i = next_idx
                    next_idx += 1

                s_start, s_end, s_msgs = spans[idx_i]
                try:
                    chunk_bytes = _fetch_one_span_on(pref_m, pref_sess, pref_url, s_start, s_end, s_msgs)
                except Exception:
                    if pref_m != mirror:
                        chunk_bytes = _fetch_one_span_on(mirror, sess, grib_url, s_start, s_end, s_msgs)
                    else:
                        raise
                ordered_chunks[idx_i] = chunk_bytes

        with ThreadPoolExecutor(max_workers=intra_workers, thread_name_prefix=f"RangeMid-{mirror}") as pool:
            futs = [pool.submit(_worker_loop, w_id) for w_id in range(intra_workers)]
            for fut in futs:
                fut.result()

    if target_path is None:
        buf = b"".join(c for c in ordered_chunks if c)
        return len(buf), len(spans), len(matched_ranges), buf

    total_written = 0
    with open(target_path, "wb") as out_f:
        for chunk_bytes in ordered_chunks:
            if chunk_bytes:
                out_f.write(chunk_bytes)
                total_written += len(chunk_bytes)

    return total_written, len(spans), len(matched_ranges), None


def download_ifs_medium_step(
    step: int,
    ymd: str,
    run_time: int,
    cache_dir: Path,
    source: str = "ecmwf",
    max_retries: int = DEFAULT_MAX_RETRIES,
    force_download: bool = False,
    resolution: str = "0p25",
    span_workers: int = 20,
    controller: Optional[AdaptiveBandwidthController] = None,
    abort_event: Optional[threading.Event] = None,
    return_bytes: bool = False,
) -> Dict[str, Any]:
    """
    Telecharge une echeance IFS Moyen Terme (enfo/pf 50 membres)
    avec bascule multi-miroirs, striping intra-pas et mode buffer RAM direct.
    """
    t_step_start = time.perf_counter()
    enfo_path = cache_dir / f"enfo_step_{step:03d}.grib2"

    if (not force_download) and enfo_path.exists() and enfo_path.stat().st_size > 100_000:
        enfo_bytes = enfo_path.stat().st_size
        return {
            "step": step,
            "mirror": "cache",
            "enfo_path": enfo_path,
            "enfo_bytes_data": None,
            "enfo_bytes": enfo_bytes,
            "total_bytes": enfo_bytes,
            "enfo_s": 0.0,
            "total_s": time.perf_counter() - t_step_start,
            "spans": 0,
            "messages": 0,
            "from_cache": True,
            "mbps": 0.0,
        }

    n_mirrors = len(ECMWF_MIRRORS)
    effective_retries = max(int(max_retries), n_mirrors)
    total_rounds = (effective_retries + n_mirrors - 1) // n_mirrors
    tmp_enfo = str(enfo_path) + ".tmp"

    attempt = 0
    errors_by_mirror: Dict[str, str] = {}

    for _round in range(total_rounds):
        mirror_plan = [
            m for m in _build_mirror_plan(controller, source, step + _round)
            if m in DIRECT_MIRROR_BASES
        ]
        for curr_source in mirror_plan:
            if attempt >= effective_retries:
                break
            if abort_event is not None and abort_event.is_set():
                raise RuntimeError("Telechargement annule (abort_event)")
            attempt += 1
            try:
                t0 = time.perf_counter()
                extra_m = [m for m in mirror_plan if m != curr_source]
                n_bytes, n_spans, n_msgs, mem_buf = _fast_download_grib_subset_medium(
                    mirror=curr_source,
                    ymd=ymd,
                    run_time=run_time,
                    step=step,
                    params=MEDIUM_0P25_ENFO_PARAMS,
                    target_path=None if return_bytes else tmp_enfo,
                    resolution=resolution,
                    span_workers=span_workers,
                    extra_mirrors=extra_m,
                    abort_event=abort_event,
                )
                enfo_s = time.perf_counter() - t0
                if not return_bytes:
                    os.replace(tmp_enfo, enfo_path)

                total_s = time.perf_counter() - t_step_start
                mb = n_bytes / (1024.0 * 1024.0)
                mbps = mb / max(0.01, total_s)
                if controller is not None:
                    controller.record_mirror_success(
                        curr_source,
                        mb=mb,
                        duration=total_s,
                        step=step,
                    )

                return {
                    "step": step,
                    "mirror": curr_source,
                    "enfo_path": None if return_bytes else enfo_path,
                    "enfo_bytes_data": mem_buf,
                    "enfo_bytes": n_bytes,
                    "total_bytes": n_bytes,
                    "enfo_s": enfo_s,
                    "total_s": total_s,
                    "spans": n_spans,
                    "messages": n_msgs,
                    "from_cache": False,
                    "mbps": mbps,
                }
            except Exception as exc:
                errors_by_mirror[curr_source] = str(exc)
                if os.path.exists(tmp_enfo):
                    try:
                        os.remove(tmp_enfo)
                    except Exception:
                        pass
                if controller is not None:
                    controller.record_error(failed_source=curr_source, error=exc)

    raise RuntimeError(f"Echec telechargement H+{step:03d}h apres {attempt} tentatives : {errors_by_mirror}")


def download_ifs_medium_all(
    cache_root: Path,
    steps: Optional[Sequence[int]] = None,
    source: str = "ecmwf",
    date_arg: Optional[str] = None,
    time_arg: Optional[int] = None,
    threads: int = 6,
    span_workers: int = 8,
    resolution: str = "0p25",
    force_download: bool = False,
    on_step_ready: Optional[Callable[[int, Dict[str, Any]], None]] = None,
) -> Tuple[str, int, Dict[int, Dict[str, Any]], Dict[str, Any]]:
    """
    Orchestre le telechargement IFS Moyen Terme avec AdaptiveBandwidthController.
    """
    t_resolve_0 = time.perf_counter()
    mirrors_pref = [source] + [m for m in FAST_STRIPED_MIRRORS if m != source]
    probe = max(steps) if steps else None
    ymd, run_time = resolve_latest_complete_medium_run(
        date_arg=date_arg,
        time_arg=time_arg,
        probe_step=probe,
        resolution=resolution,
        mirrors=mirrors_pref,
    )
    resolve_s = time.perf_counter() - t_resolve_0

    if steps is not None and len(steps) > 0:
        eff_steps = sorted({int(s) for s in steps})
    else:
        eff_steps, _ = compute_medium_steps(run_time)

    cache_dir = Path(cache_root) / f"{ymd}_{run_time:02d}z"
    cache_dir.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger("ifs_medium_dl")
    controller = AdaptiveBandwidthController(
        model_label=f"IFS-{resolution}-Medium",
        initial_source=source,
        min_threads=2,
        max_threads=max(2, min(16, threads)),
        reuse_calibration=False,
        logger=logger,
    )

    t_dl_0 = time.perf_counter()
    results: Dict[int, Dict[str, Any]] = {}
    abort_event = threading.Event()

    with ThreadPoolExecutor(max_workers=controller.max_threads, thread_name_prefix="IFSMidDL") as executor:
        pending: Dict[Any, int] = {}
        cursor = 0
        try:
            while cursor < len(eff_steps) or pending:
                while cursor < len(eff_steps) and len(pending) < controller.current_threads:
                    s = eff_steps[cursor]
                    cursor += 1
                    fut = executor.submit(
                        download_ifs_medium_step,
                        s,
                        ymd,
                        run_time,
                        cache_dir,
                        controller.preferred_source,
                        DEFAULT_MAX_RETRIES,
                        force_download,
                        resolution,
                        span_workers,
                        controller,
                        abort_event,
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
                            s,
                            res["total_bytes"] / (1024.0 * 1024.0),
                            res["total_s"],
                            str(cache_dir),
                            0,
                        )
                    if on_step_ready is not None:
                        on_step_ready(s, res)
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
        "steps": eff_steps,
    }
    return ymd, run_time, results, summary
