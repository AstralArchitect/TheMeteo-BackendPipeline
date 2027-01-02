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
import threading
from pathlib import Path
from datetime import datetime, timedelta, timezone
from typing import Dict, Any, Tuple, Optional, List

import requests

S3_AROME_BASE_URL = "https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt"
DATA_GOUV_DATASET_URL = "https://www.data.gouv.fr/api/1/datasets/paquets-arome-resolution-0-025deg/"

# Horaires opérationnels de publication des modèles (en UTC)
# Format : (heure_run, délai_moyen_disponibilité_heures)
# Calibrés d'après les timestamps réels Last-Modified S3 OVH Météo-France (27-28 déc. 2026)
AROME_SCHEDULE = [
    (0, 3 + 15 / 60),   # 00z -> S3 complet vers 03h15 UTC (SP1 02:59, HP2 03:08, SP2 03:16)
    (3, 2 + 45 / 60),   # 03z -> S3 complet vers 05h45 UTC (SP1/SP2 05:45, HP2 05:41)
    (6, 5 + 40 / 60),   # 06z -> S3 complet vers 11h40 UTC (SP1/SP2 11:37, HP2 11:28)
    (9, 4 + 15 / 60),   # 09z -> S3 complet vers 13h15 UTC (SP1 13:09, SP2 13:10, HP2 13:11)
    (12, 4 + 45 / 60),  # 12z -> S3 complet vers 16h45 UTC (SP1/SP2 16:38, HP2 16:43)
    (15, 4 + 0 / 60),   # 15z -> S3 complet vers 19h00 UTC (SP1/SP2 18:57, HP2 18:51)
    (18, 5 + 35 / 60),  # 18z -> S3 complet vers 23h35 UTC (SP1 23:26, SP2 23:27, HP2 23:33)
    (21, 4 + 15 / 60),  # 21z -> S3 complet vers 01h15 UTC (SP1 01:11, SP2 01:12, HP2 01:10)
]

ARPEGE_SCHEDULE = [
    (0, 4.25),   # 00z -> disponible vers 04h15 UTC
    (6, 4.25),   # 06z -> disponible vers 10h15 UTC
    (12, 4.25),  # 12z -> disponible vers 16h15 UTC
    (18, 4.25),  # 18z -> disponible vers 22h15 UTC
]

AIFS_SCHEDULE = [
    (0, 6 + 40 / 60),   # 00z -> disponible vers 06h40 UTC (déjà prêt à 06:36..06:44)
    (6, 7 + 40 / 60),   # 06z -> disponible vers 13h40 UTC (observé 13:28..14:03, méd. 13:40)
    (12, 6 + 25 / 60),  # 12z -> disponible vers 18h25 UTC (déjà prêt à 18:24..18:44, groupé avec AROME 12z)
    (18, 6 + 30 / 60),  # 18z -> disponible vers 00h30 UTC (déjà prêt à 00:00..00:44, groupé avec AROME 18z)
]
ECMWF_SCHEDULE = AIFS_SCHEDULE

# Horaires réels de diffusion IFS 0.1° (0p1, runs 00z, 06z, 12z, 18z) sur data.ecmwf.int / aws
ECMWF_0P1_SHORT_SCHEDULE = [
    (0, 9 + 45 / 60),   # 00z -> oper 09h34 + enfo 09h40/09h44 -> disponible vers 09h45 UTC
    (6, 9 + 10 / 60),   # 06z -> oper 14h27 + enfo 15h04/15h08 -> disponible vers 15h10 UTC
    (12, 9 + 45 / 60),  # 12z -> oper 21h34 + enfo 21h40/21h44 -> disponible vers 21h45 UTC
    (18, 9 + 10 / 60),  # 18z -> oper 02h27 + enfo 03h04/03h07 -> disponible vers 03h10 UTC
]

ECMWF_0P1_MEDIUM_SCHEDULE = [
    (0, 9 + 55 / 60),   # 00z -> enfo 204h 09h40/09h55 -> disponible vers 09h55 UTC
    (6, 9 + 20 / 60),   # 06z -> enfo 144h 15h04/15h15 -> disponible vers 15h20 UTC
    (12, 9 + 55 / 60),  # 12z -> enfo 192h 21h40/21h54 -> disponible vers 21h55 UTC
    (18, 9 + 20 / 60),  # 18z -> enfo 144h 03h04/03h16 -> disponible vers 03h20 UTC
]

ECMWF_0P1_SCHEDULE = ECMWF_0P1_SHORT_SCHEDULE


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
        "arome_alt_latest_run": None,
        "arpege_latest_run": None,
        "ifs_latest_run": None,
        "ifs_0p1_latest_run": None,
        "ifs_medium_0p1_latest_run": None,
        "aifs_latest_run": None,
        "last_success_utc": None
    }


def save_local_state(state: Dict[str, Any], state_file: Path = Path("data/.pipeline_state.json")):
    """Sauvegarde atomiquement l'état du dernier run traité."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = state_file.with_name(f".{state_file.name}.tmp.{os.getpid()}.{threading.get_ident()}")
    with open(tmp_file, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        try:
            os.fsync(f.fileno())
        except Exception:
            pass
    tmp_file.replace(state_file)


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
        sp2_end_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/SP2/arome__0025__SP2__{target_block}__{run_str}.grib2"
        hp2_start_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/HP2/arome__0025__HP2__00H06H__{run_str}.grib2"
        hp2_end_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/HP2/arome__0025__HP2__{target_block}__{run_str}.grib2"

        status_start = _probe_head_with_retries(session, start_url, max_retries=3, timeout=timeout)
        if status_start == 200:
            status_end = _probe_head_with_retries(session, end_url, max_retries=3, timeout=timeout)
            status_sp2_end = _probe_head_with_retries(session, sp2_end_url, max_retries=3, timeout=timeout) if status_end == 200 else None
            status_hp2_start = _probe_head_with_retries(session, hp2_start_url, max_retries=3, timeout=timeout) if status_sp2_end == 200 else None
            status_hp2_end = _probe_head_with_retries(session, hp2_end_url, max_retries=3, timeout=timeout) if status_hp2_start == 200 else None
            if (
                status_end == 200
                and status_sp2_end == 200
                and status_hp2_start == 200
                and status_hp2_end == 200
            ):
                return run_str, True, f"AROME {run_str} complet (SP1/SP2/HP2 00H06H..{target_block})"
            else:
                # Run en cours de téléversement chez Météo-France
                continue

    return None, False, "Aucun run AROME complet détecté sur S3"


def check_arpege_upstream(timeout: float = 6.0) -> Tuple[Optional[str], bool, str]:
    """
    Sonde Météo-France S3 pour trouver le run ARPEGE 0.1° le plus récent et 100% COMPLET (SP1 + SP2).
    Retourne : (latest_complete_run_str, is_complete, status_message)
    """
    session = requests.Session()
    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)

    candidate_runs = []
    for days_back in range(2):
        d = now_utc - timedelta(days=days_back)
        for hour in (18, 12, 6, 0):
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

        end_block = "049H060H" if cand_hour in (0, 6) else "037H048H"
        all_ok = True
        for pkg in ("SP1", "SP2"):
            for blk in ("000H012H", end_block):
                url = f"{S3_AROME_BASE_URL}/{run_str}/arpege/01/{pkg}/arpege__01__{pkg}__{blk}__{run_str}.grib2"
                if _probe_head_with_retries(session, url, max_retries=2, timeout=timeout) != 200:
                    all_ok = False
                    break
            if not all_ok:
                break
        if all_ok:
            return run_str, True, f"ARPEGE 0.1° {run_str} complet (000H012H..{end_block})"

    return None, False, "Aucun run ARPEGE 0.1° complet détecté sur S3"


def check_ecmwf_upstream(timeout: float = 18.0) -> Tuple[Optional[str], Optional[str], str]:
    """
    Sonde ECMWF Open Data pour détecter le dernier run complet disponible pour IFS et AIFS.
    Retourne : (latest_ifs_iso_str, latest_aifs_iso_str, status_message)
    au format ISO 8601 universel 'YYYY-MM-DDTHH:00:00Z'.
    Protégé par une priorité aux miroirs Cloud (Azure/AWS/Google) et un timeout strict anti-blocage.
    Ne renvoie JAMAIS de faux positif basé sur l'horloge : si les données réelles ne sont pas
    physiquement publiées et validées sur les serveurs, le pipeline ne doit pas se déclencher.
    """
    try:
        from src.download_scripts.download_ifs import detect_latest_complete_ifs_run
        run_h, run_d = detect_latest_complete_ifs_run(
            source="aws",
            timeout_per_probe=4.0,
            max_total_sec=timeout,
            fallback_to_schedule=False
        )
        if run_h is None or run_d is None:
            return None, None, "Sonde ECMWF : aucun run complet confirmé sur les miroirs Cloud (en attente)"
        run_iso = f"{run_d}T{run_h:02d}:00:00Z"
        return run_iso, run_iso, f"ECMWF IFS/AIFS {run_h:02d}z ({run_d}) disponible"
    except Exception as e:
        return None, None, f"Sonde ECMWF en attente ou indisponible ({e})"


def check_aifs_upstream(timeout: float = 20.0) -> Tuple[Optional[str], str]:
    """
    Sonde ECMWF Open Data (AIFS-ENS 0.25°) par requetes HEAD legeres pour detecter
    le dernier run complet (step initial + step 360h) disponible.
    """
    session = requests.Session()
    now_utc = datetime.now(timezone.utc)
    t_start = time.monotonic()
    mirrors = (
        "https://data.ecmwf.int/forecasts",
        "https://storage.googleapis.com/ecmwf-open-data",
        "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
    )

    for day_offset in range(0, 3):
        dt = now_utc - timedelta(days=day_offset)
        ymd = dt.strftime("%Y%m%d")
        for rt in (18, 12, 6, 0):
            if time.monotonic() - t_start > timeout:
                break
            cand_dt = datetime(dt.year, dt.month, dt.day, rt, 0, tzinfo=timezone.utc)
            if cand_dt > now_utc:
                continue
            run_iso = cand_dt.strftime("%Y-%m-%dT%H:00:00Z")
            min_step = max(0, 180 - rt)
            for base in mirrors:
                if time.monotonic() - t_start > timeout:
                    break
                u_end = f"{base}/{ymd}/{rt:02d}z/aifs-ens/0p25/enfo/{ymd}{rt:02d}0000-360h-enfo-pf.index"
                u_start = f"{base}/{ymd}/{rt:02d}z/aifs-ens/0p25/enfo/{ymd}{rt:02d}0000-{min_step}h-enfo-pf.index"
                if (
                    _probe_head_with_retries(session, u_end, max_retries=1, timeout=3.5) == 200
                    and _probe_head_with_retries(session, u_start, max_retries=1, timeout=3.5) == 200
                ):
                    return run_iso, f"ECMWF AIFS {rt:02d}z ({ymd}) disponible"

    return None, "Sonde AIFS : aucun run complet confirme (en attente)"


def check_ecmwf_0p1_upstream(timeout: float = 18.0) -> Tuple[Optional[str], Optional[str], str]:
    """
    Sonde ECMWF Open Data (0p1) par requetes HEAD legeres pour detecter les derniers
    runs complets disponibles pour IFS Short 0.1° et IFS Medium 0.1° (00z, 06z, 12z, 18z).
    """
    session = requests.Session()
    now_utc = datetime.now(timezone.utc)
    t_start = time.monotonic()

    mirrors = (
        ("ecmwf", "https://data.ecmwf.int/forecasts"),
        ("aws", "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com"),
        ("google", "https://storage.googleapis.com/ecmwf-open-data"),
    )

    short_iso: Optional[str] = None
    med_iso: Optional[str] = None

    for day_offset in range(0, 3):
        dt = now_utc - timedelta(days=day_offset)
        ymd = dt.strftime("%Y%m%d")
        for rt in (18, 12, 6, 0):
            if time.monotonic() - t_start > timeout:
                break
            cand_dt = datetime(dt.year, dt.month, dt.day, rt, 0, tzinfo=timezone.utc)
            if cand_dt > now_utc:
                continue
            run_iso = cand_dt.strftime("%Y-%m-%dT%H:00:00Z")
            short_step = max(3, 60 - rt)
            is_interm = rt in (6, 18)
            med_step = 144 if is_interm else max(48, 204 - rt)

            for _, base in mirrors:
                if time.monotonic() - t_start > timeout:
                    break
                if short_iso is None:
                    u_oper = f"{base}/{ymd}/{rt:02d}z/ifs/0p1/oper/{ymd}{rt:02d}0000-{short_step}h-oper-fc-sfc.index"
                    u_enfo_s = f"{base}/{ymd}/{rt:02d}z/ifs/0p1/enfo/{ymd}{rt:02d}0000-{short_step}h-enfo-ef-sfc.index"
                    if _probe_head_with_retries(session, u_oper, max_retries=1, timeout=3.5) == 200 and \
                       _probe_head_with_retries(session, u_enfo_s, max_retries=1, timeout=3.5) == 200:
                        short_iso = run_iso

                if med_iso is None:
                    u_enfo_m = f"{base}/{ymd}/{rt:02d}z/ifs/0p1/enfo/{ymd}{rt:02d}0000-{med_step}h-enfo-ef-sfc.index"
                    if _probe_head_with_retries(session, u_enfo_m, max_retries=1, timeout=3.5) == 200:
                        if not is_interm:
                            med_iso = run_iso
                        else:
                            parent_rt = rt - 6
                            parent_step = max(48, 204 - parent_rt)
                            for _, p_base in mirrors:
                                u_parent = f"{p_base}/{ymd}/{parent_rt:02d}z/ifs/0p1/enfo/{ymd}{parent_rt:02d}0000-{parent_step}h-enfo-ef-sfc.index"
                                if _probe_head_with_retries(session, u_parent, max_retries=1, timeout=3.5) == 200:
                                    med_iso = run_iso
                                    break

                if short_iso is not None and med_iso is not None:
                    break

            if short_iso is not None and med_iso is not None:
                break
        if short_iso is not None and med_iso is not None:
            break

    msg = f"ECMWF 0.1° : Short={short_iso or 'En attente'} | Medium={med_iso or 'En attente'}"
    return short_iso, med_iso, msg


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
        for day_offset in [-1, 0, 1]:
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

    # 1b. Prochain ARPEGE 0.1° attendu
    next_arpege = None
    min_arpege_wait = timedelta(days=99)
    for hour, delay in ARPEGE_SCHEDULE:
        for day_offset in [-1, 0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                wait_time = avail_dt - now_utc
                if wait_time < min_arpege_wait:
                    min_arpege_wait = wait_time
                    avail_local = avail_dt.replace(tzinfo=timezone.utc).astimezone()
                    eta_mins = int(wait_time.total_seconds() / 60)
                    next_arpege = {
                        "run": run_dt.strftime("%Y-%m-%dT%H:00:00Z"),
                        "expected_local": avail_local.strftime("%H:%M"),
                        "expected_utc": avail_dt.strftime("%H:%M UTC"),
                        "expected_display": f"{avail_local.strftime('%H:%M')} locale ({avail_dt.strftime('%H:%M')} UTC)",
                        "eta_minutes": eta_mins,
                        "eta_str": _format_eta(eta_mins)
                    }

    # 2. Prochain AIFS 0.25° attendu
    next_ecmwf = None
    min_ecmwf_wait = timedelta(days=99)
    for hour, delay in AIFS_SCHEDULE:
        for day_offset in [-1, 0, 1]:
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

    # 3. Prochain ECMWF 0.1° Court Terme attendu
    next_ecmwf_0p1 = None
    min_ecmwf_0p1_wait = timedelta(days=99)
    for hour, delay in ECMWF_0P1_SHORT_SCHEDULE:
        for day_offset in [-1, 0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                wait_time = avail_dt - now_utc
                if wait_time < min_ecmwf_0p1_wait:
                    min_ecmwf_0p1_wait = wait_time
                    avail_local = avail_dt.replace(tzinfo=timezone.utc).astimezone()
                    eta_mins = int(wait_time.total_seconds() / 60)
                    next_ecmwf_0p1 = {
                        "run": f"{hour:02d}z",
                        "expected_local": avail_local.strftime("%H:%M"),
                        "expected_utc": avail_dt.strftime("%H:%M UTC"),
                        "expected_display": f"{avail_local.strftime('%H:%M')} locale ({avail_dt.strftime('%H:%M')} UTC)",
                        "eta_minutes": eta_mins,
                        "eta_str": _format_eta(eta_mins)
                    }

    # 4. Prochain ECMWF 0.1° Moyen Terme attendu
    next_ecmwf_medium_0p1 = None
    min_ecmwf_med_0p1_wait = timedelta(days=99)
    for hour, delay in ECMWF_0P1_MEDIUM_SCHEDULE:
        for day_offset in [-1, 0, 1]:
            run_dt = (now_utc + timedelta(days=day_offset)).replace(hour=hour, minute=0, second=0, microsecond=0)
            avail_dt = run_dt + timedelta(hours=delay)
            if avail_dt > now_utc:
                wait_time = avail_dt - now_utc
                if wait_time < min_ecmwf_med_0p1_wait:
                    min_ecmwf_med_0p1_wait = wait_time
                    avail_local = avail_dt.replace(tzinfo=timezone.utc).astimezone()
                    eta_mins = int(wait_time.total_seconds() / 60)
                    next_ecmwf_medium_0p1 = {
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
        "next_arpege": next_arpege,
        "next_ecmwf": next_ecmwf,
        "next_ecmwf_0p1": next_ecmwf_0p1,
        "next_ecmwf_medium_0p1": next_ecmwf_medium_0p1,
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


def check_arome_alt_upstream(timeout: float = 6.0) -> Tuple[Optional[str], bool, str]:
    """Sonde Météo-France S3 pour le dernier run AROME 0.025° complet pour AROME_ALT."""
    try:
        from src.download_scripts.download_arome_alt import detect_latest_arome_alt_s3_run
        run_iso, _ = detect_latest_arome_alt_s3_run()
        return run_iso, True, f"Run AROME_ALT complet détecté : {run_iso}"
    except Exception as exc:
        return None, False, f"AROME_ALT S3 indisponible : {exc}"


def should_trigger_pipeline(
    state_file: Path = Path("data/.pipeline_state.json"),
    check_arome: bool = True,
    check_arome_alt: bool = True,
    check_arpege: bool = True,
) -> Tuple[bool, Dict[str, Any]]:
    """
    Fonction pivot appelée par le Daemon :
    Compare l'état amont (S3 AROME, S3 AROME_ALT, S3 ARPEGE 0.1°, ECMWF IFS 0.1° Short/Medium, AIFS) avec le dernier run traité localement.
    Retourne : (do_trigger, report_dict)
    """
    local_state = get_latest_local_state(state_file)
    arome_latest, arome_ok, arome_msg = check_arome_upstream() if check_arome else (None, False, "AROME désactivé")
    arome_alt_latest, arome_alt_ok, arome_alt_msg = check_arome_alt_upstream() if check_arome_alt else (None, False, "AROME_ALT désactivé")
    arpege_latest, arpege_ok, arpege_msg = check_arpege_upstream() if check_arpege else (None, False, "ARPEGE désactivé")
    ifs_0p1_short_latest, ifs_0p1_med_latest, ecmwf_0p1_msg = check_ecmwf_0p1_upstream()
    aifs_latest, aifs_msg = check_aifs_upstream()

    arome_is_new = (check_arome and arome_ok and is_strictly_newer_run(arome_latest, local_state.get("arome_latest_run")))
    arome_alt_is_new = (check_arome_alt and arome_alt_ok and is_strictly_newer_run(arome_alt_latest, local_state.get("arome_alt_latest_run")))
    arpege_is_new = (check_arpege and arpege_ok and is_strictly_newer_run(arpege_latest, local_state.get("arpege_latest_run")))
    ifs_0p1_is_new = is_strictly_newer_run(ifs_0p1_short_latest, local_state.get("ifs_0p1_latest_run"))
    ifs_medium_0p1_is_new = is_strictly_newer_run(ifs_0p1_med_latest, local_state.get("ifs_medium_0p1_latest_run"))
    aifs_is_new = is_strictly_newer_run(aifs_latest, local_state.get("aifs_latest_run"))

    needs_trigger = arome_is_new or arome_alt_is_new or arpege_is_new or ifs_0p1_is_new or ifs_medium_0p1_is_new or aifs_is_new

    report = {
        "needs_trigger": needs_trigger,
        "arome_upstream": arome_latest,
        "arome_local": local_state.get("arome_latest_run"),
        "arome_is_new": arome_is_new,
        "arome_status": arome_msg,
        "arome_alt_upstream": arome_alt_latest,
        "arome_alt_local": local_state.get("arome_alt_latest_run"),
        "arome_alt_is_new": arome_alt_is_new,
        "arome_alt_status": arome_alt_msg,
        "arpege_upstream": arpege_latest,
        "arpege_local": local_state.get("arpege_latest_run"),
        "arpege_is_new": arpege_is_new,
        "arpege_status": arpege_msg,
        "ifs_upstream": ifs_0p1_med_latest,
        "ifs_local": local_state.get("ifs_latest_run"),
        "ifs_is_new": ifs_medium_0p1_is_new,
        "aifs_upstream": aifs_latest,
        "aifs_local": local_state.get("aifs_latest_run"),
        "aifs_is_new": aifs_is_new,
        "ifs_0p1_upstream": ifs_0p1_short_latest,
        "ifs_0p1_local": local_state.get("ifs_0p1_latest_run"),
        "ifs_0p1_is_new": ifs_0p1_is_new,
        "ifs_medium_0p1_upstream": ifs_0p1_med_latest,
        "ifs_medium_0p1_local": local_state.get("ifs_medium_0p1_latest_run"),
        "ifs_medium_0p1_is_new": ifs_medium_0p1_is_new,
        "ecmwf_status": aifs_msg,
        "ecmwf_0p1_status": ecmwf_0p1_msg,
        "last_success_utc": local_state.get("last_success_utc"),
        "schedule": get_operational_schedule_status()
    }

    return needs_trigger, report

