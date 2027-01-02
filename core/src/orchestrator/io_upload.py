"""Corps 3 — Téléversement Cloudflare R2, mise à jour d'état et purge RAM."""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.orchestrator.config import PipelineConfig
from src.orchestrator.state import StateStore
from src.utils.ram_storage import cleanup_ram_path


def _upload_and_finalize(
    products: List[Dict[str, Any]],
    state_updates: Dict[str, Any],
    cleanup_paths: List[Path],
    cfg: PipelineConfig,
    state: StateStore,
    error_label: str,
    only_products: Optional[List[str]] = None,
) -> None:
    """Exécute l'upload R2 (sauf --no-upload), met à jour .pipeline_state.json et purge la RAM."""
    for p in products:
        bin_p = Path(p["bin"])
        if not bin_p.exists():
            raise FileNotFoundError(f"Fichier binaire introuvable en RAM : {bin_p}")
        json_p = Path(p["json"])
        if not json_p.exists():
            raise FileNotFoundError(f"Fichier métadonnées introuvable en RAM : {json_p}")

    if not cfg.no_upload:
        from src.upload_scripts.upload_to_r2 import run_r2_upload

        kwargs: Dict[str, Any] = {
            "custom_products": products,
            "dry_run": cfg.dry_run_upload,
        }
        if only_products is not None:
            kwargs["only_products"] = only_products

        success = run_r2_upload(**kwargs)
        if not success and not cfg.dry_run_upload:
            raise RuntimeError(f"Échec du téléversement {error_label} vers Cloudflare R2.")

    if state_updates:
        from src.watcher.upstream_checker import is_strictly_newer_run

        current_state = state.get()
        filtered_updates: Dict[str, Any] = {}
        for key, val in state_updates.items():
            if key.endswith("_latest_run"):
                cur_val = current_state.get(key)
                if cur_val and not is_strictly_newer_run(val, cur_val):
                    continue
            filtered_updates[key] = val

        full_updates: Dict[str, Any] = {
            "last_success_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "last_status": "SUCCESS",
        }
        full_updates.update(filtered_updates)
        state.update(full_updates)

    if not cfg.keep_bin:
        for p in cleanup_paths:
            cleanup_ram_path(p)


def upload_ifs_short(cfg: PipelineConfig, state: StateStore, runtime: Optional[str]) -> None:
    products = [
        {
            "name": "ifs_short_term_0p1",
            "tag": "IFS Court Terme 0.1° (Maillage Variable)",
            "bin": cfg.ram_bin_ifs_0p1,
            "json": cfg.ram_meta_ifs_0p1,
            "bin_key": "ifs_short_term_0p1.bin",
            "json_key": "ifs_short_term_0p1_metadata.json",
        },
        {
            "name": "ifs_short_term",
            "tag": "IFS Court Terme 0.25° (Downscale depuis 0.1°)",
            "bin": cfg.ram_bin_ifs_short,
            "json": cfg.ram_meta_ifs_short,
            "bin_key": "ifs_short_term.bin",
            "json_key": "ifs_short_term_metadata.json",
        },
    ]
    updates: Dict[str, Any] = {}
    if runtime:
        updates["ifs_0p1_latest_run"] = runtime
        updates["ifs_short_latest_run"] = runtime
    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=[
            cfg.ram_bin_ifs_0p1,
            cfg.ram_meta_ifs_0p1,
            cfg.ram_bin_ifs_short,
            cfg.ram_meta_ifs_short,
            cfg.ram_ifs_0p1_dir,
            cfg.ram_ifs_short_dir,
        ],
        cfg=cfg,
        state=state,
        error_label="IFS Court Terme (0.1° + 0.25°)",
    )


def upload_arome(cfg: PipelineConfig, state: StateStore, runtime: Optional[str]) -> None:
    if not runtime and cfg.ram_arome_dir.exists():
        from src.AROME.create_final_arome import find_all_arome_runs

        runs = find_all_arome_runs(cfg.ram_arome_dir)
        if runs:
            runtime = runs[-1][0]

    products = [
        {
            "name": "arome_short_term",
            "tag": "AROME Court Terme (France 2.5 km)",
            "bin": cfg.ram_bin_arome,
            "json": cfg.ram_meta_arome,
            "bin_key": "arome_short_term.bin",
            "json_key": "arome_short_term_metadata.json",
        }
    ]
    updates: Dict[str, Any] = {"arome_latest_run": runtime} if runtime else {}
    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=[cfg.ram_bin_arome, cfg.ram_meta_arome, cfg.ram_arome_dir],
        cfg=cfg,
        state=state,
        error_label="AROME Court Terme",
        only_products=["arome_short_term"],
    )


def upload_arome_alt(
    cfg: PipelineConfig,
    state: StateStore,
    runtime: Optional[str],
    bin_path: Optional[Path] = None,
    meta_path: Optional[Path] = None,
) -> None:
    target_bin = Path(bin_path) if bin_path is not None else cfg.ram_bin_arome_alt
    target_meta = Path(meta_path) if meta_path is not None else cfg.ram_meta_arome_alt
    products = [
        {
            "name": "arome_alt",
            "tag": "AROME Altitude (LOW 0.025° + HIGH 0.1°, Émagramme + Aero)",
            "bin": target_bin,
            "json": target_meta,
            "bin_key": "arome_alt.bin",
            "json_key": "arome_alt_metadata.json",
        }
    ]
    updates: Dict[str, Any] = {"arome_alt_latest_run": runtime} if runtime else {}
    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=[target_bin, target_meta, cfg.output_dir / ".tmp_arome_alt"],
        cfg=cfg,
        state=state,
        error_label="AROME Altitude",
        only_products=["arome_alt"],
    )


def upload_arpege(cfg: PipelineConfig, state: StateStore, runtime: Optional[str]) -> None:
    products = [
        {
            "name": "arpege_short_term",
            "tag": "ARPEGE Court Terme (Europe 0.1°)",
            "bin": cfg.ram_bin_arpege,
            "json": cfg.ram_meta_arpege,
            "bin_key": "arpege_short_term.bin",
            "json_key": "arpege_short_term_metadata.json",
        }
    ]
    updates: Dict[str, Any] = {"arpege_latest_run": runtime} if runtime else {}
    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=[cfg.ram_bin_arpege, cfg.ram_meta_arpege, cfg.ram_arpege_dir],
        cfg=cfg,
        state=state,
        error_label="ARPEGE Court Terme (Europe 0.1°)",
        only_products=["arpege_short_term"],
    )


def upload_ifs_medium_0p1(cfg: PipelineConfig, state: StateStore, runtime: Optional[str]) -> None:
    products = [
        {
            "name": "ifs_medium_term_0p1",
            "tag": "IFS Moyen Terme 0.1° (Maillage Variable)",
            "bin": cfg.ram_bin_ifs_med_0p1,
            "json": cfg.ram_meta_ifs_med_0p1,
            "bin_key": "ifs_medium_term_0p1.bin",
            "json_key": "ifs_medium_term_0p1_metadata.json",
        }
    ]
    updates: Dict[str, Any] = {"ifs_medium_0p1_latest_run": runtime} if runtime else {}
    # Purge immédiate du 0.1° (3.73 Go) ; ifs_med_0p25_cache.bin reste en RAM jusqu'au splice Extended
    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=[
            cfg.ram_bin_ifs_med_0p1,
            cfg.ram_meta_ifs_med_0p1,
            cfg.ram_ifs_med_0p1_dir,
            cfg.output_dir / ".tmp_ifs_medium_0p1",
        ],
        cfg=cfg,
        state=state,
        error_label="IFS Moyen Terme 0.1°",
        only_products=["ifs_medium_term_0p1"],
    )


def upload_aifs_standalone(
    cfg: PipelineConfig,
    state: StateStore,
    runtime: Optional[str],
    keep_bin_for_splice: bool,
) -> None:
    products = [
        {
            "name": "aifs_long_term",
            "tag": "AIFS Long Terme (Standalone J+8..J+14)",
            "bin": cfg.ram_bin_aifs,
            "json": cfg.ram_meta_aifs,
            "bin_key": "aifs_long_term.bin",
            "json_key": "aifs_long_term_metadata.json",
        }
    ]
    updates: Dict[str, Any] = {"aifs_latest_run": runtime} if runtime else {}
    cleanup_paths = [] if keep_bin_for_splice else [cfg.ram_bin_aifs, cfg.ram_meta_aifs, cfg.ram_aifs_dir]
    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=cleanup_paths,
        cfg=cfg,
        state=state,
        error_label="AIFS Long Terme standalone",
        only_products=["aifs_long_term"],
    )


def upload_extended(
    cfg: PipelineConfig,
    state: StateStore,
    ifs_med_runtime: Optional[str],
    aifs_runtime: Optional[str],
) -> None:
    products = [
        {
            "name": "global_extended_forecast",
            "tag": "Prévision Étendue Mondiale (Moyen + Long Terme)",
            "bin": cfg.ram_bin_extended,
            "json": cfg.ram_meta_extended,
            "bin_key": "global_extended_forecast.bin",
            "json_key": "global_extended_forecast_metadata.json",
        }
    ]
    latest_run = ifs_med_runtime or aifs_runtime
    updates: Dict[str, Any] = {}
    if latest_run:
        updates["ifs_latest_run"] = latest_run
    if aifs_runtime:
        updates["aifs_latest_run"] = aifs_runtime

    _upload_and_finalize(
        products=products,
        state_updates=updates,
        cleanup_paths=[
            cfg.ram_bin_extended,
            cfg.ram_meta_extended,
            cfg.ram_bin_aifs,
            cfg.ram_meta_aifs,
            cfg.ram_bin_ifs_med_0p25,
            cfg.ram_meta_ifs_med_0p25,
            cfg.ram_aifs_dir,
        ],
        cfg=cfg,
        state=state,
        error_label="Prévision Étendue Mondiale",
    )
