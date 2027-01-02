"""Corps 1 — Téléchargement Météo-France (AROME S3 OVH + PE-AROME WCS)."""

import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from src.orchestrator.config import PipelineConfig
from src.orchestrator.state import StateStore


@dataclass
class AromeDownloadResult:
    skipped: bool = False
    skip_reason: str = ""
    target_run: Optional[str] = None
    raw_dir: Optional[Path] = None


def download_arome(
    cfg: PipelineConfig,
    state: StateStore,
    stop_event: threading.Event,
    logger: Optional[logging.Logger] = None,
) -> AromeDownloadResult:
    """
    Sonde le dernier run AROME S3 complet, vérifie s'il est plus récent que l'état local,
    puis télécharge le déterministe SP1/SP2/HP2 [cc 10m] et l'ensemble PE-AROME en RAM tmpfs.
    """
    from src.download_scripts.download_arome import (
        PEARO_MAX_HOURS,
        detect_latest_deterministic_s3_run,
        download_deterministic_sp1,
        download_pearo_ensemble_precip,
        resolve_api_key,
    )
    from src.watcher.upstream_checker import is_strictly_newer_run

    if stop_event.is_set():
        return AromeDownloadResult(skipped=True, skip_reason="Arrêt demandé.")

    det_run, det_runs_list = detect_latest_deterministic_s3_run(logger=logger)
    target_run = det_run
    if cfg.run_time is not None:
        t_str = str(cfg.run_time).lower().strip().rstrip("z")
        if "t" in t_str:
            target_run = str(cfg.run_time).replace(".", ":")
        elif t_str.isdigit():
            run_h = int(t_str)
            matching = [r for r in det_runs_list if f"T{run_h:02d}:" in r]
            target_run = (
                matching[-1]
                if matching
                else f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}T{run_h:02d}:00:00Z"
            )
        else:
            matching = [r for r in det_runs_list if t_str in r.lower()]
            target_run = matching[-1] if matching else str(cfg.run_time)

    latest_arome_local = state.get().get("arome_latest_run")
    if not cfg.force and latest_arome_local and not is_strictly_newer_run(target_run, latest_arome_local):
        return AromeDownloadResult(
            skipped=True,
            skip_reason=f"Le run détecté ({target_run}) a DÉJÀ été traité et validé localement ({latest_arome_local}). Skip.",
        )

    run_dt = datetime.strptime(target_run.replace(".", ":"), "%Y-%m-%dT%H:%M:%SZ")
    run_hour = run_dt.hour
    if run_hour in (6, 18):
        arome_phys_max = 42
    elif run_hour == 12:
        arome_phys_max = 48
    else:
        arome_phys_max = 51

    eff_max_hours = min(arome_phys_max, max(1, 51 - run_hour))
    raw_dir = cfg.ram_arome_dir / "raw"

    t0 = time.time()
    print("\n" + "=" * 70, flush=True)
    print("⚡ [Météo-France] Téléchargement AROME S3 OVH + PE-AROME vers RAM...", flush=True)
    print("=" * 70, flush=True)

    download_deterministic_sp1(
        output_dir=str(raw_dir),
        target_run=target_run,
        max_hours=eff_max_hours,
        concurrency=cfg.threads,
        logger=logger,
    )
    if stop_event.is_set():
        return AromeDownloadResult(skipped=True, skip_reason="Arrêt demandé.")

    resolved_key = resolve_api_key()
    if resolved_key and not stop_event.is_set():
        try:
            wcs_delay = float(os.getenv("WCS_REQUEST_DELAY", "0.15"))
            download_pearo_ensemble_precip(
                output_dir=str(raw_dir),
                target_run=target_run,
                api_key=resolved_key,
                max_hours=min(eff_max_hours, PEARO_MAX_HOURS),
                concurrency=min(cfg.threads, 8),
                request_delay=wcs_delay,
                logger=logger,
            )
        except Exception as err:
            if logger:
                logger.warning(f"Avertissement téléchargement PE-AROME : {err}")

    print(f"✓ [AROME] Téléchargement terminé en {time.time() - t0:.1f}s ({target_run})", flush=True)
    return AromeDownloadResult(skipped=False, target_run=target_run, raw_dir=raw_dir)


@dataclass
class ArpegeDownloadResult:
    skipped: bool = False
    skip_reason: str = ""
    target_run: Optional[str] = None
    raw_dir: Optional[Path] = None


def download_arpege(
    cfg: PipelineConfig,
    state: StateStore,
    stop_event: threading.Event,
    logger: Optional[logging.Logger] = None,
) -> ArpegeDownloadResult:
    """
    Sonde le dernier run ARPEGE 0.1° S3 complet, vérifie s'il est plus récent que l'état local,
    puis télécharge SP1 + SP2 en RAM tmpfs.
    """
    from src.download_scripts.download_arpege import (
        detect_latest_arpege_s3_run,
        download_arpege_deterministic,
    )
    from src.watcher.upstream_checker import is_strictly_newer_run

    if stop_event.is_set():
        return ArpegeDownloadResult(skipped=True, skip_reason="Arrêt demandé.")

    det_run, det_runs_list = detect_latest_arpege_s3_run(logger=logger)
    target_run = det_run
    requested = cfg.arpege_run_time if cfg.arpege_run_time is not None else cfg.run_time
    if requested is not None:
        t_str = str(requested).lower().strip().rstrip("z")
        if "t" in t_str:
            target_run = str(requested).replace(".", ":")
        elif t_str.isdigit():
            run_h = int(t_str)
            matching = [r for r in det_runs_list if f"T{run_h:02d}:" in r]
            target_run = (
                matching[-1]
                if matching
                else f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}T{run_h:02d}:00:00Z"
            )
        else:
            matching = [r for r in det_runs_list if t_str in r.lower()]
            target_run = matching[-1] if matching else str(requested)

    latest_arpege_local = state.get().get("arpege_latest_run")
    if not cfg.force and latest_arpege_local and not is_strictly_newer_run(target_run, latest_arpege_local):
        return ArpegeDownloadResult(
            skipped=True,
            skip_reason=f"Le run détecté ({target_run}) a DÉJÀ été traité et validé localement ({latest_arpege_local}). Skip.",
        )

    run_dt = datetime.strptime(target_run.replace(".", ":"), "%Y-%m-%dT%H:%M:%SZ")
    eff_max_hours = max(1, 60 - run_dt.hour)
    raw_dir = cfg.ram_arpege_dir / "raw"

    t0 = time.time()
    print("\n" + "=" * 70, flush=True)
    print("⚡ [Météo-France] Téléchargement ARPEGE 0.1° (SP1 + SP2) vers RAM...", flush=True)
    print("=" * 70, flush=True)

    download_arpege_deterministic(
        output_dir=str(raw_dir),
        target_run=target_run,
        max_hours=eff_max_hours,
        concurrency=cfg.threads,
        stop_event=stop_event,
        logger=logger,
    )
    if stop_event.is_set():
        return ArpegeDownloadResult(skipped=True, skip_reason="Arrêt demandé.")

    print(f"✓ [ARPEGE 0.1°] Téléchargement terminé en {time.time() - t0:.1f}s ({target_run})", flush=True)
    return ArpegeDownloadResult(skipped=False, target_run=target_run, raw_dir=raw_dir)


@dataclass
class AromeAltBuildResult:
    skipped: bool = False
    skip_reason: str = ""
    target_run: Optional[str] = None
    target_bin: Optional[Path] = None
    target_meta: Optional[Path] = None
    use_disk_bin: bool = False


def stream_download_and_build_arome_alt(
    cfg: PipelineConfig,
    state: StateStore,
    stop_event: threading.Event,
    logger: Optional[logging.Logger] = None,
) -> AromeAltBuildResult:
    """
    Sonde le dernier run AROME 0.025° complet (SP2/HP1/HP2/IP1/IP2/IP4), vérifie s'il est
    plus récent que l'état local, puis streame directement vers arome_alt.bin (RAM tmpfs si
    >= 6 Go libres, sinon repli disque data/.tmp_arome_alt/).
    """
    from src.AROME_ALT.create_arome_alt import build_final_arome_alt_bin
    from src.download_scripts.download_arome_alt import detect_latest_arome_alt_s3_run
    from src.orchestrator.memory_guard import can_overlap_arome_download
    from src.watcher.upstream_checker import is_strictly_newer_run

    if stop_event.is_set():
        return AromeAltBuildResult(skipped=True, skip_reason="Arrêt demandé.")

    det_run, det_runs_list = detect_latest_arome_alt_s3_run(logger=logger)
    target_run = det_run
    requested = cfg.arome_alt_run_time if cfg.arome_alt_run_time is not None else cfg.run_time
    if requested is not None:
        t_str = str(requested).lower().strip().rstrip("z")
        if "t" in t_str:
            target_run = str(requested).replace(".", ":")
        elif t_str.isdigit():
            run_h = int(t_str)
            matching = [r for r in det_runs_list if f"T{run_h:02d}:" in r]
            target_run = (
                matching[-1]
                if matching
                else f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}T{run_h:02d}:00:00Z"
            )
        else:
            matching = [r for r in det_runs_list if t_str in r.lower()]
            target_run = matching[-1] if matching else str(requested)

    latest_local = state.get().get("arome_alt_latest_run")
    if not cfg.force and latest_local and not is_strictly_newer_run(target_run, latest_local):
        return AromeAltBuildResult(
            skipped=True,
            skip_reason=f"Le run détecté ({target_run}) a DÉJÀ été traité et validé localement ({latest_local}). Skip.",
        )

    ram_ok, free_gb = can_overlap_arome_download(cfg.ram_dir, required_gb=6.0)
    if ram_ok:
        target_bin = cfg.ram_bin_arome_alt
        target_meta = cfg.ram_meta_arome_alt
        use_disk = False
    else:
        tmp_dir = cfg.output_dir / ".tmp_arome_alt"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        target_bin = tmp_dir / "arome_alt.bin"
        target_meta = tmp_dir / "arome_alt_metadata.json"
        use_disk = True
        print(
            f"💾 [AROME_ALT] tmpfs libre={free_gb:.1f} Go (< 6.0 Go) : streaming vers disque ({target_bin}).",
            flush=True,
        )

    res = build_final_arome_alt_bin(
        output_bin=target_bin,
        output_meta=target_meta,
        target_run=target_run,
        threads=min(max(1, cfg.threads), 6),
        stop_event=stop_event,
        logger=logger,
    )
    runtime = res.get("runtime") or target_run
    state.record_parsed_run("arome_alt", runtime)
    return AromeAltBuildResult(
        skipped=False,
        target_run=runtime,
        target_bin=target_bin,
        target_meta=target_meta,
        use_disk_bin=use_disk,
    )

