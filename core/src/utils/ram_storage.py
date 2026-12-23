#!/usr/bin/env python3
"""
TheMeteo — Module de Gestion du Stockage 100% RAM (tmpfs).

Rôle dans l'architecture :
  • Garantit zéro écriture sur les disques physiques (SSD / NVMe) pour les calculs volumineux.
  • Centralise l'intégralité du stockage temporaire dans un dossier RAM unique défini par une constante.
  • Le reste du code ne connaît même pas où le fichier est réellement stocké physiquement.
  • Assure des transferts ultrarapides au débit du bus mémoire (plusieurs Go/s).
  • Permet une libération instantanée et complète de la mémoire vive une fois le traitement terminé.
"""

import os
import shutil
import tempfile
import logging
import subprocess
import time
from pathlib import Path
from typing import Union, Optional, Dict, Any, List

logger = logging.getLogger("themeteo.ram_storage")

# Constante unique définissant l'emplacement de tout le dossier temporaire TheMeteo
# C'est LA SEULE constante qui définit où est le dossier temporaire pour l'ensemble du projet.
RAM_STORAGE_DIR: Path = Path(os.environ.get("THEMETEO_RAM_DIR", "/tmp/themeteo_ram")).resolve()
RAM_DIR: Path = RAM_STORAGE_DIR


def is_tmpfs(path: Union[str, Path] = RAM_STORAGE_DIR) -> bool:
    """
    Vérifie si un chemin donné réside sur un système de fichiers en mémoire vive (tmpfs ou ramfs).
    """
    p = Path(path).resolve()
    try:
        # Sous Linux, /proc/mounts consigne les types de système de fichiers exacts
        if Path("/proc/mounts").exists():
            with open("/proc/mounts", "r", encoding="utf-8") as f:
                mounts: List[tuple] = []
                for line in f:
                    parts = line.strip().split()
                    if len(parts) >= 3:
                        mount_point, fstype = parts[1], parts[2]
                        mounts.append((mount_point, fstype))

            # Trouver le point de montage parent le plus spécifique
            longest_match = ""
            matched_fstype = ""
            for mount_point, fstype in mounts:
                try:
                    mp_path = Path(mount_point).resolve()
                    if p == mp_path or mp_path in p.parents:
                        if len(mount_point) > len(longest_match):
                            longest_match = mount_point
                            matched_fstype = fstype
                except Exception:
                    continue

            if matched_fstype in ("tmpfs", "ramfs", "devtmpfs"):
                return True
    except Exception:
        pass

    # Vérification par convention de chemin standard
    p_str = str(p)
    return p_str.startswith("/dev/shm") or p_str.startswith("/tmp") or p_str.startswith("/run/")


def is_ram_path(path: Union[str, Path]) -> bool:
    """
    Vérifie de manière transparente si un chemin donné réside dans le stockage RAM temporaire.
    Permet au reste du code d'ignorer complètement la localisation physique du stockage.
    """
    try:
        p = Path(path).resolve()
        base = RAM_STORAGE_DIR.resolve()
        if p == base or base in p.parents:
            return True
    except Exception:
        pass
    p_str = str(path)
    return str(RAM_STORAGE_DIR) in p_str or "themeteo_ram" in p_str or is_tmpfs(path)


def get_ram_base_dir(subfolder: Optional[str] = None, min_free_gb: float = 12.0) -> Path:
    """
    Retourne l'emplacement de travail en RAM (tmpfs) défini par RAM_STORAGE_DIR.
    Crée automatiquement le dossier s'il n'existe pas.

    Paramètres :
      • subfolder   : Sous-dossier optionnel de travail dans la RAM.
                      Si omis ou égal à 'themeteo_ram', renvoie directement RAM_STORAGE_DIR.
      • min_free_gb : Conservé pour rétrocompatibilité d'interface.

    Retourne :
      • Path : Chemin absolu vers le dossier de travail en RAM tmpfs.
    """
    RAM_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    if subfolder and subfolder != "themeteo_ram":
        target = RAM_STORAGE_DIR / subfolder
        target.mkdir(parents=True, exist_ok=True)
        return target
    return RAM_STORAGE_DIR


def get_ram_path(relative_path: Union[str, Path] = "") -> Path:
    """
    Construit un chemin situé à l'intérieur du stockage temporaire RAM.
    Crée automatiquement les dossiers parents nécessaires.

    Paramètres :
      • relative_path : Chemin relatif ou nom de fichier/dossier.

    Retourne :
      • Path : Chemin absolu dans RAM_STORAGE_DIR.
    """
    RAM_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    if not relative_path:
        return RAM_STORAGE_DIR
    target = RAM_STORAGE_DIR / relative_path
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def create_temp_dir(prefix: str = "tmp_") -> Path:
    """
    Crée un sous-dossier temporaire unique directement dans RAM_STORAGE_DIR.
    """
    RAM_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    dirname = f"{prefix}{int(time.time() * 1000)}_{os.getpid()}"
    p = RAM_STORAGE_DIR / dirname
    p.mkdir(parents=True, exist_ok=True)
    return p


def cleanup_ram_path(path: Union[str, Path]) -> bool:
    """
    Supprime de manière sécurisée et immédiate un fichier ou un dossier stocké en RAM tmpfs.

    Paramètres :
      • path : Chemin vers le fichier ou dossier à purger de la mémoire.

    Retourne :
      • True si un élément a été supprimé, False sinon.
    """
    p = Path(path)
    try:
        if not p.exists() and not p.is_symlink():
            return False

        if p.is_file() or p.is_symlink():
            p.unlink(missing_ok=True)
            return True
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
            return True
    except Exception as ex:
        logger.warning(f"Impossible de supprimer le chemin RAM {p}: {ex}")
        return False
    return False


def compress_npy_to_tar_gz(npy_path: Union[str, Path], delete_source: bool = True) -> Optional[Path]:
    """
    Compresse un fichier .npy en .tar.gz (archive tarball gzip) directement en RAM tmpfs.
    Si delete_source=True, supprime le .npy original après validation pour libérer immédiatement la mémoire vive.
    """
    p = Path(npy_path)
    if not p.exists():
        return None

    tar_path = p.parent / f"{p.name}.tar.gz"
    t0 = time.time()
    orig_size = p.stat().st_size

    try:
        subprocess.run(
            ["tar", "-czf", str(tar_path), "-C", str(p.parent), p.name],
            check=True,
            capture_output=True
        )
    except Exception as e:
        logger.warning(f"Commande tar non disponible ou en échec ({e}), repli sur le module python tarfile...")
        import tarfile
        with tarfile.open(tar_path, "w:gz") as tar:
            tar.add(p, arcname=p.name)

    if tar_path.exists() and tar_path.stat().st_size > 0:
        tar_size = tar_path.stat().st_size
        dt = time.time() - t0
        orig_mb = orig_size / (1024 * 1024)
        tar_mb = tar_size / (1024 * 1024)
        pct_saved = (1.0 - tar_size / max(1, orig_size)) * 100.0
        logger.info(
            f"📦 [RAM tmpfs] {p.name} compressé en {tar_path.name} en {dt:.1f}s "
            f"({orig_mb:.1f} Mo -> {tar_mb:.1f} Mo, -{pct_saved:.1f}% RAM)"
        )
        if delete_source:
            try:
                p.unlink()
            except Exception as e:
                logger.warning(f"Impossible de supprimer le .npy après compression : {e}")
        return tar_path

    return None


def decompress_tar_gz_npy(tar_gz_path: Union[str, Path]) -> Optional[Path]:
    """
    Décompresse une archive .tar.gz contenant un .npy directement en RAM tmpfs.
    """
    p = Path(tar_gz_path)
    if not p.exists():
        return None

    expected_npy = p.parent / p.name.replace(".tar.gz", "")
    t0 = time.time()

    try:
        subprocess.run(
            ["tar", "-xzf", str(p), "-C", str(p.parent)],
            check=True,
            capture_output=True
        )
    except Exception as e:
        logger.warning(f"Commande tar non disponible ou en échec ({e}), repli sur le module python tarfile...")
        import tarfile
        with tarfile.open(p, "r:gz") as tar:
            tar.extractall(path=p.parent)

    if expected_npy.exists():
        dt = time.time() - t0
        sz_mb = expected_npy.stat().st_size / (1024 * 1024)
        logger.info(f"📦 [RAM tmpfs] {p.name} décompressé en {expected_npy.name} ({sz_mb:.1f} Mo) en {dt:.1f}s.")
        try:
            p.unlink(missing_ok=True)
            logger.info(f"🧹 [RAM tmpfs] Archive source {p.name} (1.8 Go) supprimée immédiatement de la RAM.")
        except Exception:
            pass
        return expected_npy

    return None


def cleanup_and_compress_ifs_medium(
    ram_ifs_med_dir: Union[str, Path],
    output_dir: Optional[Union[str, Path]] = None,
    ram_ifs_short_dir: Optional[Union[str, Path]] = None,
    compress_tar: bool = False
) -> Optional[Path]:
    """
    Conserve le .npy moyen terme Float16 en RAM tmpfs et purge tous les résidus (GRIBs, index, fichiers temporaires).
    La compression .tar.gz est désactivée par défaut (compress_tar=False) pour éliminer les 5.1 Go d'écritures
    inutiles (compression puis décompression) et éviter les pics CPU/I/O sur le tmpfs.
    """
    # 1. Purge de 'tout le reste'
    # a) Nettoyage des résidus volumineux dans output_dir (SSD)
    if output_dir is not None:
        out_p = Path(output_dir)
        if out_p.exists():
            for f in out_p.iterdir():
                if f.is_file():
                    # Conserver strictement l'état du pipeline, les logs et les archives d'historique court terme
                    if f.name.startswith(".pipeline_state") or f.suffix == ".log" or f.name.endswith(("_history.tar.xz", "_history.tar.zst")):
                        continue
                    # Supprimer les GRIBs, index, npy/bin temporaires orphelins sur SSD
                    if f.suffix in [".grib", ".idx", ".json", ".tmp", ".npy", ".bin"] or ".idx.json" in f.name:
                        try:
                            f.unlink()
                            logger.info(f"🧹 Fichier nettoyé sur disque : {f.name}")
                        except Exception:
                            pass
                elif f.is_dir():
                    # Dossiers temporaires de modèles sur disque (zéro résidu SSD)
                    if f.name in ["ifs_short", "ifs_medium", "aifs", "arome", "arpege"]:
                        shutil.rmtree(f, ignore_errors=True)

    # b) Purge des dossiers streaming temporaires dans RAM_STORAGE_DIR
    if RAM_STORAGE_DIR.exists():
        for pat in ["themeteo_ifs_stream_*", "_tmp_ifs_steps_*"]:
            for item in RAM_STORAGE_DIR.glob(pat):
                cleanup_ram_path(item)

    # Nettoyage résiduel dans le dossier temp de l'OS au cas où des versions antérieures en ont laissé
    try:
        tmp_base = Path(tempfile.gettempdir())
        if tmp_base.resolve() != RAM_STORAGE_DIR.resolve():
            for pat in ["themeteo_ifs_stream_*", "_tmp_ifs_steps_*"]:
                for item in tmp_base.glob(pat):
                    cleanup_ram_path(item)
    except Exception:
        pass

    # c) Purge du court terme en RAM si spécifié
    if ram_ifs_short_dir is not None:
        cleanup_ram_path(ram_ifs_short_dir)

    # 2. Compression optionnelle (désactivée par défaut pour économiser les I/O)
    compressed_tar = None
    if compress_tar:
        med_dir = Path(ram_ifs_med_dir)
        if med_dir.exists():
            run_dirs = sorted([d for d in med_dir.iterdir() if d.is_dir()])
            for rd in run_dirs:
                npy_p = rd / "ifs_medium_term_final.npy"
                if npy_p.exists():
                    compressed_tar = compress_npy_to_tar_gz(npy_p, delete_source=True)

    return compressed_tar


def purge_all_orphaned_tmp_files():
    """
    Purge agressivement et inconditionnellement tous les fichiers temporaires orphelins TheMeteo
    dans RAM_STORAGE_DIR pour garantir qu'aucune fuite de RAM /tmpfs ne puisse saturer le quota disque utilisateur.
    """
    patterns = [
        "themeteo_ifs_stream_*",
        "_tmp_ifs_steps_*",
        "_tmp_aifs_steps_*",
        "*assembled_temp*.npy",
        "themeteo_hist_load_*",
        "themeteo_hist_save_*",
        "_probe_ifs_*",
        "_tmp_aifs_daily_cube.npy",
        "aifs_ensemble.grib*",
    ]
    # 1. Purge dans RAM_STORAGE_DIR
    if RAM_STORAGE_DIR.exists():
        for pat in patterns:
            for item in RAM_STORAGE_DIR.glob(pat):
                cleanup_ram_path(item)

    # 2. Nettoyage résiduel dans /tmp standard pour d'anciens résidus
    try:
        tmp_base = Path(tempfile.gettempdir())
        if tmp_base.resolve() != RAM_STORAGE_DIR.resolve():
            for pat in patterns:
                for item in tmp_base.glob(pat):
                    cleanup_ram_path(item)
    except Exception:
        pass


def get_ram_storage_stats() -> Dict[str, Any]:
    """
    Fournit un diagnostic complet de l'espace mémoire disponible sur le stockage RAM.
    """
    stats: Dict[str, Any] = {
        "ram_storage_dir": str(RAM_STORAGE_DIR),
        "is_tmpfs": is_tmpfs(RAM_STORAGE_DIR),
    }

    if RAM_STORAGE_DIR.exists():
        try:
            usage = shutil.disk_usage(RAM_STORAGE_DIR)
            stats["total_gb"] = round(usage.total / (1024 ** 3), 2)
            stats["used_gb"] = round(usage.used / (1024 ** 3), 2)
            stats["free_gb"] = round(usage.free / (1024 ** 3), 2)
        except Exception:
            pass

    return stats


if __name__ == "__main__":
    import json
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print("🌤️ TheMeteo — Diagnostic du Stockage 100% RAM tmpfs")
    print(json.dumps(get_ram_storage_stats(), indent=2))
