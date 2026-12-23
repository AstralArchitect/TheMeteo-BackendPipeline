"""Détection automatique de la RAM / tmpfs disponible pour l'ordonnancement mémoire."""

import os
import shutil
import time
from pathlib import Path
from typing import Optional, Tuple

from src.utils.ram_storage import get_ram_path


def get_mem_available_bytes() -> Optional[int]:
    """Lit MemAvailable depuis /proc/meminfo (Linux)."""
    try:
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            for line in meminfo.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) * 1024
    except Exception:
        pass
    return None


def get_tmpfs_free_bytes(path: Path) -> Optional[int]:
    """Retourne l'espace libre (en octets) sur le système de fichiers contenant `path`."""
    try:
        path.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(path).free
    except Exception:
        return None


def get_effective_free_ram_bytes(ram_dir: Path) -> int:
    """
    Retourne le minimum entre MemAvailable et l'espace libre du tmpfs RAM.
    Permet d'éviter à la fois l'OOM processus et la saturation tmpfs.
    """
    candidates = [v for v in (get_mem_available_bytes(), get_tmpfs_free_bytes(ram_dir)) if v is not None]
    if not candidates:
        return 0
    return min(candidates)


def can_overlap_arome_download(ram_dir: Path, required_gb: float = 12.0) -> Tuple[bool, float]:
    """
    Détermine si la RAM disponible permet de télécharger AROME pendant le parsing IFS Short 0.1°.
    Retourne (autorisé, ram_libre_en_Go).
    """
    free_bytes = get_effective_free_ram_bytes(ram_dir)
    free_gb = free_bytes / (1024 ** 3)
    return (free_gb >= required_gb), free_gb


def resolve_ifs_med_0p1_work_dir(ram_dir: Path, output_dir: Path) -> Tuple[Path, float, float]:
    """
    En mode streaming direct vers .bin, data_mid_raw.npy n'existe plus :
    seul ifs_medium_term_0p1.bin (~3.73 Go) + ~2.5 Go de marge prefetch/tampons sont requis en tmpfs.
    """
    from src.utils.variable_mesh_0p1 import load_or_build_variable_mesh_0p1

    needed_bytes = int(6.5 * (1024 ** 3))
    bin_gb = 3.8
    try:
        mesh = load_or_build_variable_mesh_0p1()
        n_points = int(mesh["active_indices"].size)
        bin_bytes = n_points * 2601
        needed_bytes = bin_bytes + int(2.5 * (1024 ** 3))
        bin_gb = bin_bytes / (1024 ** 3)
    except Exception:
        pass

    needed_gb = needed_bytes / (1024 ** 3)
    try:
        free_bytes = shutil.disk_usage(ram_dir).free
        if free_bytes >= needed_bytes:
            return ram_dir / "ifs_medium_0p1", needed_gb, bin_gb
    except Exception:
        pass
    disk_tmp = output_dir / ".tmp_ifs_medium_0p1"
    disk_tmp.mkdir(parents=True, exist_ok=True)
    return disk_tmp, needed_gb, bin_gb


def get_fast_stream_tmp_dir(prefix: str) -> Path:
    """Alloue le dossier de streaming GRIB éphémère sur /dev/shm si >= 1.5 Go libres."""
    shm_root = Path("/dev/shm")
    try:
        if shm_root.exists() and shm_root.is_dir() and os.access(shm_root, os.W_OK):
            if shutil.disk_usage(shm_root).free >= int(1.5 * (1024 ** 3)):
                p = shm_root / f"{prefix}_{int(time.time())}"
                p.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return get_ram_path(f"{prefix}_{int(time.time())}")
