"""Corps 2 — Téléchargement ECMWF (IFS Short 0.1°, IFS Medium 0.1° streaming, AIFS streaming)."""

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

from src.orchestrator.config import PipelineConfig
from src.orchestrator.memory_guard import get_fast_stream_tmp_dir, resolve_ifs_med_0p1_work_dir
from src.orchestrator.state import StateStore


@dataclass
class IfsShortDownloadResult:
    skipped: bool = False
    skip_reason: str = ""
    ymd: str = ""
    run_hour: int = 0
    detected_iso: str = ""
    dl_results: Optional[Dict[int, Dict[str, Any]]] = None
    dl_summary: Optional[Dict[str, Any]] = None


@dataclass
class IfsMedStreamResult:
    skipped: bool = False
    skip_reason: str = ""
    runtime: Optional[str] = None
    work_dir: Optional[Path] = None
    use_disk_bin: bool = False
    target_bin: Optional[Path] = None


@dataclass
class AifsStreamResult:
    skipped: bool = False
    skip_reason: str = ""
    runtime: Optional[str] = None


def parse_0p1_target_run(raw_val: Optional[Union[int, str]] = None) -> Tuple[Optional[str], Optional[int]]:
    """Résout (date_ymd, run_hour) pour IFS 0.1°."""
    if raw_val is None:
        return None, None
    s = str(raw_val).strip()
    if not s:
        return None, None
    if "T" in s:
        try:
            clean = s.replace(".", ":").replace("Z", "+00:00")
            dt = datetime.fromisoformat(clean)
            return dt.strftime("%Y%m%d"), int(dt.hour)
        except Exception:
            pass
    try:
        return None, int(s)
    except Exception:
        return None, None


def resolve_aifs_run(
    cfg: PipelineConfig,
    latest_ifs_med_runtime: Optional[str] = None,
    logger: Optional[logging.Logger] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """Résout l'échéance cible ECMWF AIFS sous forme (eff_time, eff_date)."""
    from src.download_scripts.download_ifs import detect_latest_complete_ifs_run
    from src.watcher.upstream_checker import parse_run_datetime

    if latest_ifs_med_runtime and cfg.ifs_run_time is None and cfg.run_time is None:
        try:
            med_dt = datetime.fromisoformat(latest_ifs_med_runtime.replace("Z", "+00:00"))
            return med_dt.hour, med_dt.strftime("%Y-%m-%d")
        except Exception:
            pass

    raw_val = cfg.ifs_run_time if cfg.ifs_run_time is not None else cfg.run_time
    eff_time: Optional[int] = None
    eff_date: Optional[str] = None

    if raw_val is not None:
        raw_str = str(raw_val).strip()
        if "T" in raw_str or "-" in raw_str:
            dt = parse_run_datetime(raw_str)
            if dt is not None:
                dt_utc = dt.astimezone(timezone.utc)
                eff_time = dt_utc.hour
                eff_date = dt_utc.strftime("%Y-%m-%d")

        if eff_time is None:
            cleaned = raw_str.lower().rstrip("z")
            if cleaned.isdigit():
                eff_time = int(cleaned) % 24
                now_utc = datetime.now(timezone.utc)
                cand_dt = now_utc.replace(hour=eff_time, minute=0, second=0, microsecond=0)
                if cand_dt > now_utc:
                    cand_dt -= timedelta(days=1)
                eff_date = cand_dt.strftime("%Y-%m-%d")

    if eff_time is None:
        eff_time, eff_date = detect_latest_complete_ifs_run(
            source=cfg.source,
            logger=logger,
            fallback_to_schedule=True,
        )

    if eff_time is not None and not eff_date:
        now_utc = datetime.now(timezone.utc)
        cand_dt = now_utc.replace(hour=eff_time, minute=0, second=0, microsecond=0)
        if cand_dt > now_utc:
            cand_dt -= timedelta(days=1)
        eff_date = cand_dt.strftime("%Y-%m-%d")

    return eff_time, eff_date


def download_ifs_short_0p1(
    cfg: PipelineConfig,
    state: StateStore,
    logger: Optional[logging.Logger] = None,
) -> IfsShortDownloadResult:
    """Sonde et télécharge les GRIB2 IFS Court Terme 0.1° en RAM tmpfs."""
    from src.download_scripts.download_ifs import FAST_STRIPED_MIRRORS
    from src.download_scripts.download_ifs_short_0p1 import (
        download_ifs_short_0p1_all,
        resolve_latest_complete_0p1_short_run,
    )
    from src.utils.ram_storage import get_ram_path
    from src.watcher.upstream_checker import is_strictly_newer_run

    target_short = cfg.ifs_0p1_run_time if cfg.ifs_0p1_run_time is not None else cfg.run_time
    eff_date, eff_time = parse_0p1_target_run(target_short)
    mirrors_pref = [cfg.source] + [m for m in FAST_STRIPED_MIRRORS if m != cfg.source]

    try:
        ymd, run_hour = resolve_latest_complete_0p1_short_run(
            date_arg=eff_date,
            time_arg=eff_time,
            mirrors=mirrors_pref,
        )
    except RuntimeError as e:
        return IfsShortDownloadResult(skipped=True, skip_reason=f"{e} Skip.")

    detected_iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}T{run_hour:02d}:00:00Z"
    latest_local = state.get().get("ifs_0p1_latest_run")
    if not cfg.force and latest_local and not is_strictly_newer_run(detected_iso, latest_local):
        return IfsShortDownloadResult(
            skipped=True,
            skip_reason=f"Le run détecté ({detected_iso}) a DÉJÀ été traité et validé localement ({latest_local}). Skip.",
        )

    print("\n" + "=" * 70, flush=True)
    print(f"⚡ [ECMWF] Téléchargement IFS Court Terme 0.1° ({detected_iso})...", flush=True)
    print("=" * 70, flush=True)

    grib_cache_root = get_ram_path("_tmp_ifs_0p1_grib")
    ymd, run_hour, dl_results, dl_summary = download_ifs_short_0p1_all(
        cache_root=grib_cache_root,
        source=cfg.source,
        date_arg=ymd,
        time_arg=run_hour,
        threads=cfg.threads,
    )
    return IfsShortDownloadResult(
        skipped=False,
        ymd=ymd,
        run_hour=run_hour,
        detected_iso=detected_iso,
        dl_results=dl_results,
        dl_summary=dl_summary,
    )


def stream_download_and_parse_ifs_medium_0p1(
    cfg: PipelineConfig,
    state: StateStore,
) -> IfsMedStreamResult:
    """Télécharge et parse en streaming C direct IFS Moyen Terme 0.1° au fil de l'eau."""
    from src.download_scripts.download_ifs import FAST_STRIPED_MIRRORS
    from src.download_scripts.download_ifs_medium import resolve_latest_complete_medium_run
    from src.IFS.download_and_run_parse_ifs_medium_0p1 import download_and_parse_ifs_medium_0p1
    from src.watcher.upstream_checker import is_strictly_newer_run

    target_med_0p1 = (
        cfg.ifs_medium_0p1_run_time
        if cfg.ifs_medium_0p1_run_time is not None
        else (cfg.ifs_0p1_run_time if cfg.ifs_0p1_run_time is not None else cfg.run_time)
    )
    eff_date, eff_time = parse_0p1_target_run(target_med_0p1)
    mirrors_pref = [cfg.source] + [m for m in FAST_STRIPED_MIRRORS if m != cfg.source]

    try:
        ymd, run_hour = resolve_latest_complete_medium_run(
            date_arg=eff_date,
            time_arg=eff_time,
            resolution="0p1",
            mirrors=mirrors_pref,
        )
    except RuntimeError as e:
        return IfsMedStreamResult(skipped=True, skip_reason=f"{e} Skip.")

    detected_iso = f"{ymd[:4]}-{ymd[4:6]}-{ymd[6:8]}T{run_hour:02d}:00:00Z"
    latest_local = state.get().get("ifs_medium_0p1_latest_run")
    if not cfg.force and latest_local and not is_strictly_newer_run(detected_iso, latest_local):
        return IfsMedStreamResult(
            skipped=True,
            skip_reason=f"Le run détecté ({detected_iso}) a DÉJÀ été traité et validé localement ({latest_local}). Skip.",
        )

    work_dir, needed_gb, bin_gb = resolve_ifs_med_0p1_work_dir(cfg.ram_dir, cfg.output_dir)
    use_disk_bin = work_dir.parent == cfg.output_dir
    target_bin = (work_dir / "ifs_medium_term_0p1.bin") if use_disk_bin else cfg.ram_bin_ifs_med_0p1
    if use_disk_bin:
        print(
            f"💾 [IFS Moyen Terme 0.1°] tmpfs < {needed_gb:.1f} Go libres : streaming du .bin ({bin_gb:.2f} Go) sur disque ({target_bin}).",
            flush=True,
        )

    run_out_dir = download_and_parse_ifs_medium_0p1(
        output_root=work_dir,
        source=cfg.source,
        date_arg=ymd,
        time_arg=run_hour,
        dl_threads=min(6, cfg.threads),
        c_threads=cfg.threads,
        direct_bin_path=target_bin,
        stream_to_bin=True,
    )
    runtime: Optional[str] = None
    meta_path = run_out_dir / "metadata.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        runtime = meta.get("run_datetime_utc")
    state.record_parsed_run("ifs_medium_0p1", runtime)

    return IfsMedStreamResult(
        skipped=False,
        runtime=runtime,
        work_dir=work_dir,
        use_disk_bin=use_disk_bin,
        target_bin=target_bin,
    )


def stream_download_and_parse_aifs(
    cfg: PipelineConfig,
    state: StateStore,
    latest_ifs_med_runtime: Optional[str],
    stop_event: threading.Event,
    logger: Optional[logging.Logger] = None,
) -> AifsStreamResult:
    """Télécharge et parse en streaming AIFS Long Terme (standalone aifs_long_term.bin)."""
    from src.AIFS.generate_aifs_global_forecast import parse_aifs_stream
    from src.download_scripts.download_ifs import download_aifs_worker
    from src.IFS.parse_ifs_utils import IFSStreamCoordinator
    from src.utils.ram_storage import get_ram_base_dir
    from src.watcher.upstream_checker import is_strictly_newer_run

    eff_time, eff_date = resolve_aifs_run(cfg, latest_ifs_med_runtime=latest_ifs_med_runtime, logger=logger)
    if eff_time is None:
        return AifsStreamResult(
            skipped=True,
            skip_reason="Aucun run AIFS complet confirmé disponible sur les serveurs ECMWF (en attente). Skip.",
        )

    detected_aifs_iso = f"{eff_date}T{eff_time:02d}:00:00Z"
    latest_aifs_local = state.get().get("aifs_latest_run")
    if (
        not cfg.force
        and latest_aifs_local
        and not is_strictly_newer_run(detected_aifs_iso, latest_aifs_local)
        and cfg.no_ifs_medium_0p1
    ):
        return AifsStreamResult(
            skipped=True,
            skip_reason=f"Le run AIFS détecté ({detected_aifs_iso}) a DÉJÀ été traité localement ({latest_aifs_local}). Skip.",
        )

    t0 = time.time()
    print("\n" + "=" * 70, flush=True)
    print("⚡ [ECMWF] Téléchargement & Parsing Streaming AIFS Standalone (Zéro .npy, 2858 o/pt)...", flush=True)
    print("=" * 70, flush=True)

    aifs_target_dir = str(get_ram_base_dir())
    aifs_tmp_dir = get_fast_stream_tmp_dir("themeteo_aifs_stream")
    aifs_coordinator = IFSStreamCoordinator(tmp_dir=aifs_tmp_dir)

    parser_error: list = []
    aifs_runtime_box: list = [None]

    def _on_aifs_done(_path: Path, meta: Dict[str, Any]):
        rt = meta.get("runtime") if meta else None
        aifs_runtime_box[0] = rt
        state.record_parsed_run("aifs", rt)

    def _run_aifs_stream_parser():
        try:
            parse_aifs_stream(
                coordinator=aifs_coordinator,
                output_bin_path=cfg.ram_bin_aifs,
                aifs_dir=cfg.ram_aifs_dir,
                stop_event=stop_event,
                on_aifs_done=_on_aifs_done,
                logger=logger,
                point_byte_size=2858,
                aifs_rel_offset=16,
                output_meta_path=cfg.ram_meta_aifs,
                force_reinit=True,
            )
        except Exception as ex:
            parser_error.append(ex)
            stop_event.set()

    parser_thread = threading.Thread(target=_run_aifs_stream_parser, name="AIFSStreamParserThread", daemon=True)
    parser_thread.start()

    try:
        download_aifs_worker(
            output_dir=aifs_target_dir,
            run_time=eff_time,
            source=cfg.source,
            threads=cfg.threads,
            debug=cfg.debug,
            coordinator=aifs_coordinator,
        )
        if stop_event.is_set() and not parser_error:
            return AifsStreamResult(skipped=True, skip_reason="Arrêt demandé.")
        print(f"✓ [AIFS] Téléchargement terminé en {time.time() - t0:.1f}s !", flush=True)
        parser_thread.join(timeout=300)
        if parser_error:
            raise parser_error[0]
        if parser_thread.is_alive():
            raise TimeoutError("AIFSStreamParserThread n'a pas terminé dans le délai imparti.")
    finally:
        aifs_coordinator.cleanup()

    return AifsStreamResult(skipped=False, runtime=aifs_runtime_box[0] or detected_aifs_iso)
