#!/usr/bin/env python3
"""
TheMeteo — Script de nettoyage intelligent et optimisé des anciens runs météorologiques.

Règles de rétention ciblées par modèle :
1. AROME (data/arome/) :
   - Conserve au maximum 8 runs (dernières 24h / max 30h).
   - Suffisant à 100% pour l'assemblage 72h (recul max nécessaire : 12h à 21h dans le passé).
   - Purge agressive des fichiers bruts dans raw/ (conserve uniquement le dernier run).
2. IFS Short (data/ifs_short/) :
   - Conserve au maximum 8 runs (dernières 24h / max 30h).
3. IFS Medium (data/ifs_medium/) :
   - Conserve au maximum 1 run (le dernier). Aucun rembobinage vers le passé.
4. AIFS Ensemble (data/aifs/) :
   - Conserve au maximum 1 run (le dernier). Aucun rembobinage vers le passé.
5. Fichiers temporaires (.tmp, .norm, matrices assemblées temporaires).

Usage :
  python -m src.utils.cleanup_runs
  python cleanup.py
  python clean.py
"""

import sys
import shutil
import argparse
import re
from pathlib import Path
from datetime import datetime, timezone
from typing import List, Optional, Tuple, Dict, Any


# Règles par défaut optimales par modèle (100% RAM tmpfs, 0 rétention disque)
DEFAULT_MODEL_RETENTION: Dict[str, Dict[str, Any]] = {
    "arome": {
        "max_runs": 0,           # 0 run sur disque : 100% en RAM tmpfs, zéro rétention disque
        "max_age_hours": 0.0,
    },
    "arpege": {
        "max_runs": 0,           # 0 run sur disque : 100% en RAM tmpfs, zéro rétention disque
        "max_age_hours": 0.0,
    },
    "ifs_short": {
        "max_runs": 0,           # 0 run sur disque : 100% en RAM tmpfs, zéro rétention disque
        "max_age_hours": 0.0,
    },
    "ifs_medium": {
        "max_runs": 0,           # 0 run sur disque : 100% en RAM tmpfs, zéro rétention disque
        "max_age_hours": 0.0,
    },
    "aifs": {
        "max_runs": 0,           # 0 run sur disque : 100% en RAM tmpfs, zéro rétention disque
        "max_age_hours": 0.0,
    }
}


def parse_run_dir_datetime(dir_name: str) -> Optional[datetime]:
    """Parse la date et l'heure d'un nom de dossier de run (ex: 2026-08-27T06:00:00Z)."""
    cleaned = str(dir_name).replace("Z", "").replace(" UTC", "").replace(" ", "T").strip().split(".")[0]
    for fmt in [
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d_%H-%M-%S",
        "%Y-%m-%d_%H-%M",
        "%Y-%m-%d_%H",
        "%Y-%m-%d"
    ]:
        try:
            return datetime.strptime(cleaned, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    try:
        return datetime.fromisoformat(cleaned).replace(tzinfo=timezone.utc)
    except Exception:
        return None


def extract_datetime_from_filename(filename: str) -> Optional[datetime]:
    """Extrait une date/heure ISO d'un nom de fichier brut AROME (ex: arome__0025__SP1__00H06H__2026-08-28T15:00:00Z.grib2)."""
    parts = filename.split("__")
    if len(parts) >= 5:
        ts_str = parts[4].split(".grib2")[0].split(".idx")[0]
        dt = parse_run_dir_datetime(ts_str)
        if dt is not None:
            return dt

    # Motif générique ISO 8601
    match = re.search(r"(\d{4}-\d{2}-\d{2}[T_]\d{2}(?:[:\-_]\d{2}(?:[:\-_]\d{2})?)?Z?)", filename)
    if match:
        return parse_run_dir_datetime(match.group(1))

    return None


def get_dir_size_bytes(path: Path) -> int:
    """Calcule la taille totale d'un fichier ou d'un dossier en octets."""
    total = 0
    try:
        if path.is_file():
            return path.stat().st_size
        for f in path.rglob("*"):
            if f.is_file():
                try:
                    total += f.stat().st_size
                except Exception:
                    pass
    except Exception:
        pass
    return total


def purge_old_arome_raw_files(
    arome_dir: Path,
    max_age_hours: float = 30.0,
    reference_dt: Optional[datetime] = None,
    keep_latest_only: bool = True
) -> Tuple[List[Path], int]:
    """
    Supprime les fichiers bruts AROME obsolètes (.grib2, .idx) dans arome_dir/raw.
    Par défaut (keep_latest_only=True), conserve UNIQUEMENT les fichiers bruts du tout dernier run téléchargé
    et supprime immédiatement tous les fichiers bruts des runs antérieurs (car déjà parsés).
    """
    raw_dir = arome_dir / "raw" if arome_dir.name != "raw" else arome_dir
    if not raw_dir.exists() or not raw_dir.is_dir():
        return [], 0

    raw_entries: List[Tuple[datetime, Path]] = []
    all_files = [p for p in raw_dir.rglob("*") if p.is_file()]
    all_dirs = [p for p in raw_dir.rglob("*") if p.is_dir()]

    for f in all_files:
        dt = extract_datetime_from_filename(f.name)
        if dt is None:
            dt = parse_run_dir_datetime(f.parent.name)
        if dt is None:
            try:
                dt = datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc)
            except Exception:
                dt = None
        if dt is not None:
            raw_entries.append((dt, f))

    for d in all_dirs:
        dt = parse_run_dir_datetime(d.name)
        if dt is not None:
            raw_entries.append((dt, d))

    if not raw_entries:
        return [], 0

    raw_entries.sort(key=lambda x: x[0])
    latest_raw_dt = raw_entries[-1][0]
    ref = reference_dt or latest_raw_dt

    deleted: List[Path] = []
    bytes_freed = 0

    for dt, entry in raw_entries:
        if not entry.exists():
            continue

        if keep_latest_only:
            should_delete = (dt < latest_raw_dt)
            reason = f"run brut antérieur au dernier ({dt.strftime('%Y-%m-%dT%H:%M:%SZ')} < {latest_raw_dt.strftime('%Y-%m-%dT%H:%M:%SZ')})"
        else:
            age_hours = (ref - dt).total_seconds() / 3600.0
            should_delete = (age_hours > max_age_hours)
            reason = f"{age_hours:.1f}h > {max_age_hours}h"

        if should_delete:
            entry_sz = get_dir_size_bytes(entry)
            try:
                if entry.is_dir():
                    print(f"🧹 [Nettoyage AROME Raw] Dossier brut obsolète ({reason}) : {entry.name} ({entry_sz / (1024**2):.1f} Mo)")
                    shutil.rmtree(entry)
                else:
                    print(f"🧹 [Nettoyage AROME Raw] Fichier brut obsolète ({reason}) : {entry.name} ({entry_sz / (1024**2):.1f} Mo)")
                    entry.unlink()
                deleted.append(entry)
                bytes_freed += entry_sz
            except Exception as e:
                print(f"⚠️ [Nettoyage AROME Raw] Impossible de supprimer {entry} : {e}")

    # Nettoyage des index orphelins
    for f in [p for p in raw_dir.rglob("*.idx") if p.is_file()]:
        orig_name = f.name.split(".grib2")[0] + ".grib2"
        orig_path = f.parent / orig_name
        if not orig_path.exists():
            try:
                bytes_freed += f.stat().st_size
                f.unlink()
                deleted.append(f)
            except Exception:
                pass

    # Nettoyage des sous-dossiers vides
    for d in sorted([p for p in raw_dir.rglob("*") if p.is_dir()], key=lambda p: len(p.parts), reverse=True):
        try:
            if not any(d.iterdir()):
                d.rmdir()
        except Exception:
            pass

    return deleted, bytes_freed


def purge_old_runs(
    model_dir: Path,
    max_age_hours: Optional[float] = None,
    reference_dt: Optional[datetime] = None,
    max_runs: Optional[int] = None,
    keep_latest_arome_raw_only: bool = True
) -> Tuple[List[Path], int]:
    """
    Supprime les anciens dossiers de runs dans model_dir selon les règles configurées :
      - Utilise les règles de rétention spécifiques du modèle si non surchargées.
      - arome : 8 runs max, max 30h.
      - ifs_short : 8 runs max, max 30h.
      - ifs_medium : 1 run max (dernier run seul).
      - aifs : 1 run max (dernier run seul).
    """
    if not model_dir.exists() or not model_dir.is_dir():
        return [], 0

    deleted: List[Path] = []
    total_bytes_freed = 0
    model_name = model_dir.name.lower()

    # Rétention par défaut ciblée
    retention_rule = DEFAULT_MODEL_RETENTION.get(model_name, {"max_runs": 8, "max_age_hours": 30.0})
    effective_max_runs = max_runs if max_runs is not None else retention_rule["max_runs"]
    effective_max_age = max_age_hours if max_age_hours is not None else retention_rule["max_age_hours"]

    # Purge des données brutes AROME dans raw/
    if model_name == "arome" or (model_dir / "raw").exists():
        raw_deleted, raw_bytes = purge_old_arome_raw_files(
            model_dir,
            max_age_hours=effective_max_age,
            reference_dt=reference_dt,
            keep_latest_only=keep_latest_arome_raw_only
        )
        deleted.extend(raw_deleted)
        total_bytes_freed += raw_bytes

    # Inventaire des dossiers de runs parsés
    run_folders: List[Tuple[datetime, Path]] = []
    for d in model_dir.iterdir():
        if d.is_dir() and d.name not in ["raw", "PEARO000"]:
            dt = parse_run_dir_datetime(d.name)
            if dt is not None:
                run_folders.append((dt, d))

    if not run_folders:
        return deleted, total_bytes_freed

    run_folders.sort(key=lambda x: x[0])
    ref = reference_dt or run_folders[-1][0]

    # Identifier les runs en surplus par rapport à max_runs
    surplus_to_delete = set()
    if effective_max_runs is not None and len(run_folders) > effective_max_runs:
        excess_count = len(run_folders) - effective_max_runs
        for dt, folder in run_folders[:excess_count]:
            surplus_to_delete.add(folder)

    for dt, folder in run_folders:
        age_hours = (ref - dt).total_seconds() / 3600.0
        is_surplus = (folder in surplus_to_delete)
        is_too_old = (age_hours > effective_max_age)

        if (is_surplus or is_too_old) and folder.exists():
            folder_sz = get_dir_size_bytes(folder)
            if is_surplus:
                reason = f"limite max {effective_max_runs} run(s) pour {model_name} dépassée"
            else:
                reason = f"âge {age_hours:.1f}h > {effective_max_age:.1f}h"

            try:
                print(f"🧹 [Nettoyage {model_name.upper()}] Suppression : {folder.name} ({reason}) -> {folder_sz / (1024**3):.2f} Go libérés")
                shutil.rmtree(folder)
                deleted.append(folder)
                total_bytes_freed += folder_sz
            except Exception as e:
                print(f"⚠️ [Nettoyage {model_name.upper()}] Impossible de supprimer {folder} : {e}")

    return deleted, total_bytes_freed


def purge_stray_temp_files(data_dir: Path = Path("data")) -> Tuple[List[Path], int]:
    """Nettoie les fichiers temporaires orphelins (.tmp, .norm, matrices assemblées résiduelles, anciens .bin disque)."""
    deleted = []
    freed = 0

    stray_patterns = [
        "*.norm",
        "arome_72h_assembled_temp.npy",
        "ifs_short_72h_assembled_temp.npy",
        "arome_short_term.bin",
        "arome_short_term_metadata.json",
        "arpege_short_term.bin",
        "arpege_short_term_metadata.json",
        "ifs_short_term.bin",
        "ifs_short_term_metadata.json",
        "ifs_short_term_final.npy",
        "arome_past_history.npy",
        "arome_past_history.json",
        "ifs_short_past_history.npy",
        "ifs_short_past_history.json"
    ]

    for pat in stray_patterns:
        for f in data_dir.glob(pat):
            if f.is_file() or f.is_symlink():
                sz = f.stat().st_size if f.exists() else 0
                try:
                    f.unlink()
                    deleted.append(f)
                    freed += sz
                    print(f"🧹 [Nettoyage Disque] Fichier supprimé (obsolète/100% RAM) : {f.name} ({sz / (1024**2):.1f} Mo)")
                except Exception:
                    pass

    # Nettoyage des dossiers obsolètes sur SSD (100% en RAM tmpfs, zéro stockage disque)
    for legacy_dir_name in ["ifs_medium", "aifs", "arome", "arpege", "ifs_short"]:
        ld = data_dir / legacy_dir_name
        if ld.exists():
            sz = get_dir_size_bytes(ld)
            try:
                shutil.rmtree(ld, ignore_errors=True)
                deleted.append(ld)
                freed += sz
                print(f"🧹 [Nettoyage SSD] Dossier supprimé (100% RAM) : {ld.name}/ ({sz / (1024**3):.2f} Go libérés sur SSD)")
            except Exception as e:
                print(f"⚠️ Impossible de supprimer {ld} : {e}")

    # Nettoyage des fichiers et symlinks résiduels sur SSD
    for legacy_f_name in ["ifs_medium_term_final.npy", "global_extended_forecast.bin", "global_extended_forecast_metadata.json"]:
        lf = data_dir / legacy_f_name
        if lf.is_symlink() or lf.exists():
            sz = lf.stat().st_size if (lf.exists() and lf.is_file()) else 0
            try:
                lf.unlink(missing_ok=True)
                deleted.append(lf)
                freed += sz
                print(f"🧹 [Nettoyage SSD] Fichier résiduel supprimé : {lf.name} ({sz / (1024**3):.2f} Go libérés)")
            except Exception:
                pass

    # Nettoyage des anciens gros fichiers GRIB monolithiques (remplacés par le streaming et tmpfs)
    legacy_gribs = [
        "ifs_medium_term.grib",
        "ifs_medium_term.grib.idx.json",
        "aifs_ensemble.grib",
        "aifs_ensemble.grib.idx.json"
    ]
    for lg in legacy_gribs:
        lg_path = data_dir / lg
        if lg_path.exists() and lg_path.is_file():
            sz = lg_path.stat().st_size
            try:
                lg_path.unlink()
                deleted.append(lg_path)
                freed += sz
                print(f"🧹 [Nettoyage GRIB] Ancien GRIB monolithique supprimé : {lg} ({sz / (1024**3):.2f} Go libérés sur SSD)")
            except Exception as e:
                print(f"⚠️ [Nettoyage GRIB] Impossible de supprimer {lg} : {e}")

    # Nettoyage d'éventuels résidus AIFS ou RAM tmpfs orphelins
    from src.utils.ram_storage import get_ram_base_dir
    tmp_ram_dir = get_ram_base_dir()
    for tmp_file_name in ["aifs_ensemble.grib", "aifs_ensemble.grib.idx.json", "_tmp_aifs_daily_cube.npy"]:
        tf = tmp_ram_dir / tmp_file_name
        if tf.exists() and tf.is_file():
            try:
                sz = tf.stat().st_size
                tf.unlink()
                deleted.append(tf)
                freed += sz
                print(f"🧹 [Nettoyage RAM] Fichier résiduel supprimé : {tf.name} ({sz / (1024**3):.2f} Go libérés en RAM)")
            except Exception as e:
                print(f"⚠️ [Nettoyage RAM] Impossible de supprimer {tf} : {e}")

    # Purge d'anciens fichiers résiduels du dossier RAM de travail
    ram_base = get_ram_base_dir()
    if ram_base.exists():
        for r_item in ram_base.iterdir():
            try:
                sz = get_dir_size_bytes(r_item)
                if r_item.is_file() or r_item.is_symlink():
                    r_item.unlink(missing_ok=True)
                elif r_item.is_dir():
                    shutil.rmtree(r_item, ignore_errors=True)
                freed += sz
            except Exception:
                pass

    return deleted, freed


def purge_all_model_runs(
    data_dir: Path = Path("data"),
    max_age_hours: Optional[float] = None,
    keep_latest_arome_raw_only: bool = True,
    target_model: str = "all"
) -> Dict[str, Any]:
    """Nettoie tous les sous-dossiers de modèles et temporaires dans data/."""
    results: Dict[str, List[Path]] = {}
    total_bytes = 0
    models_to_check = ["arome", "arpege", "ifs_short", "ifs_medium", "aifs"] if target_model == "all" else [target_model]

    for sub in models_to_check:
        model_path = data_dir / sub
        if model_path.exists():
            deleted, freed = purge_old_runs(
                model_path,
                max_age_hours=max_age_hours,
                keep_latest_arome_raw_only=keep_latest_arome_raw_only
            )
            if deleted:
                results[sub] = deleted
                total_bytes += freed

    # Nettoyage des fichiers temporaires
    stray_del, stray_bytes = purge_stray_temp_files(data_dir)
    if stray_del:
        results["temp"] = stray_del
        total_bytes += stray_bytes

    return {
        "deleted_by_model": results,
        "total_deleted_count": sum(len(v) for v in results.values()),
        "total_bytes_freed": total_bytes
    }


def parse_args():
    parser = argparse.ArgumentParser(
        description="TheMeteo — Nettoyage optimisé des anciens runs (1 run max pour AIFS/IFS-Medium, 8 runs max pour AROME/IFS-Short)"
    )
    parser.add_argument("--data-dir", type=str, default="data", help="Répertoire racine des données (défaut: data)")
    parser.add_argument("--max-age-hours", type=float, default=None, help="Surcharger l'âge maximal en heures (défaut: politique par modèle)")
    parser.add_argument("--model", type=str, default="all", choices=["all", "arome", "arpege", "ifs_short", "ifs_medium", "aifs"], help="Modèle spécifique à nettoyer (défaut: all)")
    parser.add_argument("--keep-all-arome-raw", action="store_true", help="Désactiver la purge agressive des données brutes AROME")
    return parser.parse_args()


def main():
    args = parse_args()
    data_dir = Path(args.data_dir)
    print("=" * 88)
    print("🧹 THEMETEO — NETTOYAGE INTELLIGENT DE L'ESPACE DISQUE")
    print(f"📁 Dossier racine   : {data_dir.resolve()}")
    print("📋 Politiques appliquées (100% RAM tmpfs, zéro rétention disque) :")
    print("   • AROME       : 100% en RAM tmpfs (zéro stockage disque, zéro écriture SSD)")
    print("   • ARPEGE 0.1° : 100% en RAM tmpfs (zéro stockage disque, zéro écriture SSD)")
    print("   • IFS Short   : 100% en RAM tmpfs (zéro stockage disque, 0 historique)")
    print("   • IFS Medium  : 100% en RAM tmpfs (zéro stockage disque)")
    print("   • AIFS        : 100% en RAM tmpfs (zéro stockage disque)")
    print("=" * 88)

    summary = purge_all_model_runs(
        data_dir=data_dir,
        max_age_hours=args.max_age_hours,
        keep_latest_arome_raw_only=not args.keep_all_arome_raw,
        target_model=args.model
    )

    freed_gb = summary["total_bytes_freed"] / (1024 ** 3)
    count = summary["total_deleted_count"]

    print("=" * 88)
    if count > 0:
        print(f"✅ NETTOYAGE RÉUSSI : {count} élément(s) supprimé(s) | Espace disque libéré : {freed_gb:.2f} Go !")
    else:
        print("✓ Aucun run expiré à supprimer. L'espace disque est déjà parfaitement optimisé !")
    print("=" * 88)


if __name__ == "__main__":
    main()
