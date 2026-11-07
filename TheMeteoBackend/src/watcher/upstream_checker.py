#!/usr/bin/env python3
"""
TheMeteo — Upstream Run Availability Checker & Operational Timeline.
Vérifie avec une empreinte réseau et CPU minimale (requêtes HTTP HEAD légères)
la disponibilité réelle des nouveaux runs sur Météo-France S3 et ECMWF Open Data.
"""

import os
import sys
import time
import json
import logging
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Tuple, Optional, List

import requests

S3_AROME_BASE_URL = "https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt"
DATA_GOUV_DATASET_URL = "https://www.data.gouv.fr/api/1/datasets/paquets-arome-resolution-0-025deg/"

# Horaires opérationnels de publication des modèles (en UTC)
# Format : (heure_run, délai_moyen_disponibilité_heures)
AROME_SCHEDULE = [
    (0, 3.75),   # 00z -> disponible vers 03h45 UTC
    (3, 3.75),   # 03z -> disponible vers 06h45 UTC
    (6, 3.75),   # 06z -> disponible vers 09h45 UTC
    (9, 3.75),   # 09z -> disponible vers 12h45 UTC
    (12, 3.75),  # 12z -> disponible vers 15h45 UTC
    (15, 3.75),  # 15z -> disponible vers 18h45 UTC
    (18, 3.75),  # 18z -> disponible vers 21h45 UTC
    (21, 3.75),  # 21z -> disponible vers 00h45 UTC
]

ECMWF_SCHEDULE = [
    (0, 7 + 35 / 60),   # 00z -> fin diffusion 07h34 UTC, disponible vers 07h35 UTC
    (6, 6 + 32 / 60),   # 06z -> fin diffusion 12h27 UTC (pas 0-144h), disponible vers 12h32 UTC
    (12, 7 + 35 / 60),  # 12z -> fin diffusion 19h34 UTC, disponible vers 19h35 UTC
    (18, 6 + 32 / 60),  # 18z -> fin diffusion 00h27 UTC (pas 0-144h), disponible vers 00h32 UTC
]


def get_latest_local_state(state_file: Path = Path("data/.pipeline_state.json")) -> Dict[str, Any]:
    """Charge l'état du dernier run traité localement."""
    if state_file.exists():
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {
        "arome_latest_run": None,
        "ifs_latest_run": None,
        "aifs_latest_run": None,
        "last_success_utc": None
    }


def save_local_state(state: Dict[str, Any], state_file: Path = Path("data/.pipeline_state.json")):
    """Sauvegarde l'état du dernier run traité."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    with open(state_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)


def _probe_head_with_retries(
    session: requests.Session,
    url: str,
    max_retries: int = 2,
    timeout: float = 4.0,
    backoff_factor: float = 0.5
) -> Optional[int]:
    """
    Effectue une requête HTTP HEAD avec retries en cas d'erreur de connexion ou timeout.
    Évite qu'une micro-coupure réseau ou un timeout passager ne fasse régresser
    la détection vers un run antérieur.
    """
    for attempt in range(max_retries):
        try:
            resp = session.head(url, timeout=timeout)
            return resp.status_code
        except (requests.RequestException, Exception):
            if attempt < max_retries - 1:
                time.sleep(backoff_factor * (attempt + 1))
    return None


def check_arome_upstream(timeout: float = 6.0) -> Tuple[Optional[str], bool, str]:
    """
    Sonde Météo-France S3 pour trouver le run AROME 0.025° le plus récent et 100% COMPLET.
    Retourne : (latest_complete_run_str, is_complete, status_message)
    """
    session = requests.Session()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    candidate_runs = []
    for days_back in range(2):
        d = now_utc - timedelta(days=days_back)
        for hour in [21, 18, 15, 12, 9, 6, 3, 0]:
            candidate_dt = datetime(d.year, d.month, d.day, hour, 0, 0)
            if candidate_dt <= now_utc + timedelta(hours=1):
                candidate_runs.append(candidate_dt.strftime("%Y-%m-%dT%H:00:00Z"))

    candidate_runs = sorted(list(set(candidate_runs)), reverse=True)

    for run_str in candidate_runs:
        try:
            cand_dt = datetime.strptime(run_str.replace('.', ':'), "%Y-%m-%dT%H:%M:%SZ")
            cand_hour = cand_dt.hour
        except Exception:
            cand_hour = 0

        target_block = "49H51H" if cand_hour == 0 else ("43H48H" if cand_hour == 12 else "37H42H")
        start_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/SP1/arome__0025__SP1__00H06H__{run_str}.grib2"
        end_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/SP1/arome__0025__SP1__{target_block}__{run_str}.grib2"

        status_start = _probe_head_with_retries(session, start_url, max_retries=3, timeout=timeout)
        if status_start == 200:
            status_end = _probe_head_with_retries(session, end_url, max_retries=3, timeout=timeout)
            if status_end == 200:
                return run_str, True, f"AROME {run_str} complet (00H06H..{target_block})"
            else:
                # Run en cours de téléversement chez Météo-France
                continue

    return None, False, "Aucun run AROME complet détecté sur S3"


def check_ecmwf_upstream(timeout: float = 18.0) -> Tuple[Optional[str], Optional[str], str]:
    """
    Sonde ECMWF Open Data pour détecter le dernier run complet disponible pour IFS et AIFS.
    Retourne : (latest_ifs_iso_str, latest_aifs_iso_str, status_message)
    au format ISO 8601 universel 'YYYY-MM-DDTHH:00:00Z'.
    Protégé par une priorité aux miroirs Cloud (Azure/AWS) et un timeout strict anti-blocage.
    """
    try:
        from src.download_scripts.download_ifs import detect_latest_complete_ifs_run
        run_h, run_d = detect_latest_complete_ifs_run(
            source="azure",
            timeout_per_probe=6.0,
            max_total_sec=timeout
        )
        run_iso = f"{run_d}T{run_h:02d}:00:00Z"
        return run_iso, run_iso, f"ECMWF IFS/AIFS {run_h:02d}z ({run_d}) disponible"
    except Exception:
        # Horaires réels ECMWF Open Data (fin de diffusion officielle + 5 min marge réseau)
        # 12z (0-360h) : fin 19h34 UTC -> disponible ~19h38 UTC
        # 06z (0-144h) : fin 12h27 UTC -> disponible ~12h32 UTC
        # 00z (0-360h) : fin 07h34 UTC -> disponible ~07h38 UTC
        # 18z (0-144h) : fin 00h27 UTC -> disponible ~00h32 UTC
        now_utc = datetime.now(timezone.utc)
        utc_hm = (now_utc.hour, now_utc.minute)
        if utc_hm >= (19, 38):
            run_h, run_d = 12, now_utc.strftime("%Y-%m-%d")
        elif utc_hm >= (12, 32):
            run_h, run_d = 6, now_utc.strftime("%Y-%m-%d")
        elif utc_hm >= (7, 38):
            run_h, run_d = 0, now_utc.strftime("%Y-%m-%d")
        elif utc_hm >= (0, 32):
            run_h, run_d = 18, (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            run_h, run_d = 12, (now_utc - timedelta(days=1)).strftime("%Y-%m-%d")

        run_iso = f"{run_d}T{run_h:02d}:00:00Z"
        return run_iso, run_iso, f"ECMWF (estimation horaire: {run_h:02d}z le {run_d})"


def get_operational_schedule_status() -> Dict[str, Any]:
    """
    Calcule l'état précis du calendrier opérationnel des modèles météo
    avec les délais estimés de disponibilité du prochain run en heure locale et UTC.
    """
    now_utc_dt = datetime.now(timezone.utc)
    now_utc = now_utc_dt.replace(tzinfo=None)
    now_local = now_utc_dt.astimezone()

    def _format_eta(minutes: int) -> str:
        if minutes >= 60:
            return f"{minutes // 60}h{minutes % 60:02d} ({minutes}m)"
        return f"{minutes}m"

    # 1. Prochain AROME attendu
    next_arome = None
    min_arome_wait = timedelta(days=99)
    for hour, delay in AROME_SCHEDULE:
        for day_offset in [0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                wait_time = avail_dt - now_utc
                if wait_time < min_arome_wait:
                    min_arome_wait = wait_time
                    avail_local = avail_dt.replace(tzinfo=timezone.utc).astimezone()
                    eta_mins = int(wait_time.total_seconds() / 60)
                    next_arome = {
                        "run": run_dt.strftime("%Y-%m-%dT%H:00:00Z"),
                        "expected_local": avail_local.strftime("%H:%M"),
                        "expected_utc": avail_dt.strftime("%H:%M UTC"),
                        "expected_display": f"{avail_local.strftime('%H:%M')} locale ({avail_dt.strftime('%H:%M')} UTC)",
                        "eta_minutes": eta_mins,
                        "eta_str": _format_eta(eta_mins)
                    }

    # 2. Prochain ECMWF attendu
    next_ecmwf = None
    min_ecmwf_wait = timedelta(days=99)
    for hour, delay in ECMWF_SCHEDULE:
        for day_offset in [0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                wait_time = avail_dt - now_utc
                if wait_time < min_ecmwf_wait:
                    min_ecmwf_wait = wait_time
                    avail_local = avail_dt.replace(tzinfo=timezone.utc).astimezone()
                    eta_mins = int(wait_time.total_seconds() / 60)
                    next_ecmwf = {
                        "run": f"{hour:02d}z",
                        "expected_local": avail_local.strftime("%H:%M"),
                        "expected_utc": avail_dt.strftime("%H:%M UTC"),
                        "expected_display": f"{avail_local.strftime('%H:%M')} locale ({avail_dt.strftime('%H:%M')} UTC)",
                        "eta_minutes": eta_mins,
                        "eta_str": _format_eta(eta_mins)
                    }

    return {
        "current_time_local": now_local.strftime("%Y-%m-%d %H:%M:%S %Z"),
        "current_time_utc": now_utc.strftime("%Y-%m-%d %H:%M:%S UTC"),
        "next_arome": next_arome,
        "next_ecmwf": next_ecmwf
    }


def parse_run_datetime(run_val: Any) -> Optional[datetime]:
    """Parse une date de run (format ISO 8601 universel ou ancien format '06z')."""
    if not run_val:
        return None
    if isinstance(run_val, datetime):
        return run_val if run_val.tzinfo else run_val.replace(tzinfo=timezone.utc)

    val_str = str(run_val).strip()
    try:
        clean = val_str.replace('.', ':')
        if 'T' in clean:
            if clean.endswith('Z'):
                clean = clean[:-1] + '+00:00'
            return datetime.fromisoformat(clean)
        # Gestion rétrocompatible de l'ancien format type "06z" ou "12z"
        if clean.lower().endswith('z'):
            h = int(clean[:-1])
            now = datetime.now(timezone.utc)
            return datetime(now.year, now.month, now.day, h, 0, 0, tzinfo=timezone.utc)
    except Exception:
        pass
    return None


def is_strictly_newer_run(upstream_run: Optional[str], local_run: Optional[str]) -> bool:
    """
    Vérifie avec certitude si le run amont est chronologiquement STRICTEMENT POSTÉRIEUR
    au run déjà traité localement (upstream > local).
    Empêche tout redéclenchement en cas de régression, latence ou égalité.
    """
    if not upstream_run:
        return False
    if not local_run:
        return True

    up_dt = parse_run_datetime(upstream_run)
    loc_dt = parse_run_datetime(local_run)

    if up_dt and loc_dt:
        return up_dt > loc_dt

    # Fallback si l'un n'est pas parsable en datetime
    return upstream_run != local_run


def should_trigger_pipeline(state_file: Path = Path("data/.pipeline_state.json"), check_arome: bool = True) -> Tuple[bool, Dict[str, Any]]:
    """
    Fonction pivot appelée par le Daemon :
    Compare l'état amont (S3 AROME & ECMWF) avec le dernier run traité localement.
    Retourne : (do_trigger, report_dict)
    """
    local_state = get_latest_local_state(state_file)
    arome_latest, arome_ok, arome_msg = check_arome_upstream() if check_arome else (None, False, "AROME désactivé")
    ifs_latest, aifs_latest, ecmwf_msg = check_ecmwf_upstream()

    arome_is_new = (check_arome and arome_ok and is_strictly_newer_run(arome_latest, local_state.get("arome_latest_run")))
    ifs_is_new = is_strictly_newer_run(ifs_latest, local_state.get("ifs_latest_run"))

    needs_trigger = arome_is_new or ifs_is_new

    report = {
        "needs_trigger": needs_trigger,
        "arome_upstream": arome_latest,
        "arome_local": local_state.get("arome_latest_run"),
        "arome_is_new": arome_is_new,
        "arome_status": arome_msg,
        "ifs_upstream": ifs_latest,
        "ifs_local": local_state.get("ifs_latest_run"),
        "ifs_is_new": ifs_is_new,
        "ecmwf_status": ecmwf_msg,
        "last_success_utc": local_state.get("last_success_utc"),
        "schedule": get_operational_schedule_status()
    }

    return needs_trigger, report

