"""Fonctions de calcul CPU pur (parsing C/Numba, génération des binaires, downscale et splice)."""

import gc
import json
from pathlib import Path
from typing import Optional

from src.orchestrator.config import PipelineConfig
from src.orchestrator.io_ecmwf import IfsShortDownloadResult
from src.orchestrator.state import StateStore
from src.utils.ram_storage import cleanup_ram_path


def compute_ifs_short_0p1(dl: IfsShortDownloadResult, cfg: PipelineConfig, state: StateStore) -> Optional[str]:
    """Parse en C les GRIB2 IFS 0.1° téléchargés, génère le .bin 0.1° et le downscale 0.25°."""
    from src.IFS.download_and_run_parse_ifs_0p1 import parse_ifs_0p1_downloaded
    from src.IFS.final_ifs_0p1 import create_final_ifs_0p1_bin

    run_out_dir = parse_ifs_0p1_downloaded(
        ymd=dl.ymd,
        run_hour=dl.run_hour,
        dl_results=dl.dl_results or {},
        dl_summary=dl.dl_summary or {},
        output_root=cfg.ram_ifs_0p1_dir,
        c_threads=cfg.threads,
        use_variable_mesh=True,
    )

    runtime: Optional[str] = dl.detected_iso or None
    meta_path = run_out_dir / "metadata.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        runtime = meta.get("run_datetime_utc") or runtime
    state.record_parsed_run("ifs_0p1", runtime)

    create_final_ifs_0p1_bin(
        parsed_root=cfg.ram_ifs_0p1_dir,
        output_bin=cfg.ram_bin_ifs_0p1,
        output_meta=cfg.ram_meta_ifs_0p1,
        data_dir=cfg.output_dir,
        n_threads=cfg.threads,
        output_bin_0p25=cfg.ram_bin_ifs_short,
        output_meta_0p25=cfg.ram_meta_ifs_short,
    )
    cleanup_ram_path(cfg.ram_ifs_0p1_dir)
    print("🧹 [RAM tmpfs] Matrice brute IFS 0.1° purgée (binaires 0.1° & 0.25° prêts).", flush=True)
    return runtime


def compute_arome(cfg: PipelineConfig, state: StateStore) -> Optional[str]:
    """Parse AROME 100% en RAM, génère arome_short_term.bin et libère immédiatement toute la RAM."""
    from src.AROME.create_final_arome import create_final_arome_bin
    from src.AROME.parse_arome import parse_arome_full

    final_data, meta = parse_arome_full(arome_dir=cfg.ram_arome_dir, save_to_disk=False)
    runtime = meta.get("runtime") if meta else None
    state.record_parsed_run("arome", runtime)

    cleanup_ram_path(cfg.ram_arome_dir / "raw")
    print("🧹 [RAM tmpfs] GRIB bruts AROME purgés de la RAM.", flush=True)

    try:
        create_final_arome_bin(
            arome_dir=cfg.ram_arome_dir,
            ifs_short_npy=cfg.ram_ifs_short_dir,
            output_bin=cfg.ram_bin_arome,
            output_meta=cfg.ram_meta_arome,
            in_memory_data=final_data,
            in_memory_meta=meta,
            data_dir=cfg.output_dir,
        )
    finally:
        del final_data, meta
        gc.collect()
        cleanup_ram_path(cfg.ram_arome_dir)

    print("🧹 [RAM tmpfs] Matrice AROME libérée de la mémoire (binaire prêt).", flush=True)
    return runtime


def compute_arpege(cfg: PipelineConfig, state: StateStore, target_run: Optional[str] = None) -> Optional[str]:
    """Traite ARPEGE 0.1° 100% en C, génère arpege_short_term.bin et libère immédiatement la RAM."""
    from src.ARPEGE.create_final_arpege import build_final_arpege_bin

    raw_dir = cfg.ram_arpege_dir / "raw"
    try:
        res = build_final_arpege_bin(
            raw_dir=raw_dir,
            output_bin=cfg.ram_bin_arpege,
            output_meta=cfg.ram_meta_arpege,
            data_dir=cfg.output_dir,
            target_run=target_run,
            unlink_raw=True,
        )
        runtime = res.get("runtime")
        state.record_parsed_run("arpege", runtime)
    finally:
        gc.collect()
        cleanup_ram_path(cfg.ram_arpege_dir)

    print("🧹 [RAM tmpfs] GRIB bruts & zone de travail ARPEGE purgés (binaire prêt).", flush=True)
    return runtime


def finalize_ifs_medium_0p1(cfg: PipelineConfig, work_dir: Path, build_0p25_cache: bool) -> None:
    """Finalise les métadonnées IFS Medium 0.1° et génère le cache 0.25° pour le splice si AIFS actif."""
    from src.IFS.final_ifs_medium_0p1 import (
        create_final_ifs_medium_0p1_bin,
        downscale_ifs_medium_0p1_to_0p25,
    )

    create_final_ifs_medium_0p1_bin(
        parsed_root=work_dir,
        output_bin=cfg.ram_bin_ifs_med_0p1,
        output_meta=cfg.ram_meta_ifs_med_0p1,
        n_threads=cfg.threads,
    )
    cleanup_ram_path(work_dir)

    if build_0p25_cache:
        downscale_ifs_medium_0p1_to_0p25(
            src_bin_0p1=cfg.ram_bin_ifs_med_0p1,
            src_meta_0p1=cfg.ram_meta_ifs_med_0p1,
            dst_bin_0p25=cfg.ram_bin_ifs_med_0p25,
            dst_meta_0p25=cfg.ram_meta_ifs_med_0p25,
            n_threads=cfg.threads,
        )
    print("🧹 [RAM tmpfs] Dossier temporaire IFS Moyen Terme 0.1° purgé (binaire prêt).", flush=True)


def compute_extended_splice(cfg: PipelineConfig) -> None:
    """Assemble global_extended_forecast.bin en C (IFS 0.25° cache + AIFS standalone)."""
    from src.IFS.final_ifs_medium_0p1 import assemble_spliced_extended_bin

    assemble_spliced_extended_bin(
        med_0p25_bin=cfg.ram_bin_ifs_med_0p25,
        med_0p25_meta=cfg.ram_meta_ifs_med_0p25,
        aifs_bin=cfg.ram_bin_aifs,
        aifs_meta=cfg.ram_meta_aifs,
        output_bin=cfg.ram_bin_extended,
        output_meta=cfg.ram_meta_extended,
        consume_inputs=not cfg.keep_bin,
        n_threads=cfg.threads,
    )
    if not cfg.keep_bin:
        cleanup_ram_path(cfg.ram_bin_ifs_med_0p25)
        cleanup_ram_path(cfg.ram_meta_ifs_med_0p25)
        cleanup_ram_path(cfg.ram_bin_aifs)
        cleanup_ram_path(cfg.ram_meta_aifs)
    cleanup_ram_path(cfg.ram_aifs_dir)
    print("🧹 [RAM tmpfs] Caches IFS 0.25° & AIFS purgés après splice C (binaire étendu prêt).", flush=True)
