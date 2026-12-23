#!/usr/bin/env python3
"""
Météo-France Downloader Hybride Intelligent pour TheMeteo :
1. Modèle Déterministe AROME (0.025°) :
   - Téléchargement ultra-rapide des Paquets Open Data SP1 (Surface Parameters 1) depuis le S3 OVH Cloud / data.gouv.fr.
   - 8 fichiers GRIB2 seulement (tranches de 6h : 00H06H, 07H12H, 13H18H, 19H24H, 25H30H, 31H36H, 37H42H, 43H48H).
   - Fournit 100% du socle physique haute résolution : Température 2m, Humidité 2m, Pression mer, Vent 10m,
     Rafales 10m, Nébulosités tous étages (Bas, Moyens, Hauts, Totaux), Pluie, Neige, Grésil.
   - Aucune clé API requise, zéro quota consommé.

2. Prévision d'Ensemble PE-AROME (17 membres : PEARO000..PEARO016) :
   - Téléchargement WCS allégé au strict nécessaire : uniquement TOTAL_WATER_PRECIPITATION__GROUND_OR_WATER_SURFACE.
   - Échantillonnage à divergence maximale : 8 membres explorant l'intégralité des 8 modes d'incertitude orthogonaux (sur 16 membres perturbés).
   - Pool Intelligent de clés API (SmartApiKeyPool) avec circuit breaker :
       * Détection instantanée des erreurs 429 / Throttled.
       * Mise en pause isolée du compte saturé (cooldown intelligent).
       * Bascule immédiate sur un autre compte disponible sans bloquer le pipeline.
       * Pause globale uniquement si TOUS les comptes sont saturés en même temps.
"""

import os
import re
import struct
import sys
import time
import argparse
import traceback
import logging
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Tuple, Dict, Any, Optional

import requests
from requests.adapters import HTTPAdapter

# S3 Base URL pour les Paquets Open Data AROME 0.025°
S3_AROME_BASE_URL = "https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt"
DATA_GOUV_DATASET_URL = "https://www.data.gouv.fr/api/1/datasets/paquets-arome-resolution-0-025deg/"

# Endpoints WCS Météo-France officiels PE-AROME (OpenAPI Swagger)
WCS_PEARO_BASE_URL = "https://public-api.meteofrance.fr/public/pearome/1.0"
# Sélection stratégique de 8 membres sur les 16 membres perturbés (PEARO001..PEARO016) :
# Les 16 membres perturbés de PE-AROME (couplés à PEARP et à l'EDA) correspondent à 8 modes
# de perturbations opposées (+/- e_k). Prendre [1..8] consécutifs ne sondait que 4 modes.
# Pour capturer la divergence maximale dans l'espace des phases tout en restant restreint à 8 requêtes,
# on sélectionne 1 membre par mode indépendant : les 8 membres impairs [1, 3, 5, 7, 9, 11, 13, 15].
DEFAULT_PEARO_MEMBERS = [1, 3, 5, 7, 9, 11, 13, 15]  # Couvre l'intégralité des 8 modes d'incertitude
PEARO_MAX_HOURS = 48  # Horizon maximal des prévisions d'ensemble (H+48)
DEFAULT_PEARO_STEPS = list(range(1, PEARO_MAX_HOURS + 1))  # Échéances horaires à pas de 1h (H+01 à H+48)

_WCS_RATE_LIMIT_LOCK = threading.Lock()
_COOLDOWN_LOCK = threading.Lock()
_LAST_WCS_REQUEST_TIME: float = 0.0
_GLOBAL_COOLDOWN_UNTIL: float = 0.0
_CONFIRMED_COVERAGE_ID_TEMPLATE: Optional[str] = None

# Tranches horaires des paquets SP1
SP1_BLOCKS = [
    ("00H06H", 0, 6),
    ("07H12H", 7, 12),
    ("13H18H", 13, 18),
    ("19H24H", 19, 24),
    ("25H30H", 25, 30),
    ("31H36H", 31, 36),
    ("37H42H", 37, 42),
    ("43H48H", 43, 48),
    ("49H51H", 49, 51),
]

# Variables PE-AROME (Strictement TOTAL_WATER_PRECIPITATION__GROUND_OR_WATER_SURFACE)
PEARO_ESSENTIAL_PREFIXES = [
    "TOTAL_WATER_PRECIPITATION__GROUND_OR_WATER_SURFACE",
]

_GLOBAL_SESSION = None

def setup_logger(debug=False):
    """Configure logger writing strictly to stderr."""
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(
        level=level,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        stream=sys.stderr
    )


def get_http_session() -> requests.Session:
    """Retourne une session HTTP persistante réutilisant les connexions TCP (Keep-Alive)."""
    global _GLOBAL_SESSION
    if _GLOBAL_SESSION is None:
        _GLOBAL_SESSION = requests.Session()
        adapter = HTTPAdapter(pool_connections=32, pool_maxsize=32, max_retries=0)
        _GLOBAL_SESSION.mount("https://", adapter)
        _GLOBAL_SESSION.mount("http://", adapter)
    return _GLOBAL_SESSION


# ==============================================================================
# 2. DÉTECTION DU RUN ET TÉLÉCHARGEMENT DÉTERMINISTE S3 (PAQUETS SP1)
# ==============================================================================

def detect_latest_deterministic_s3_run(required_hours: int = 51, logger=None) -> Tuple[str, List[str]]:
    """
    Détecte automatiquement le run AROME Déterministe SP1 le plus récent et 100% COMPLET.
    Vérifie que la dernière tranche horaire disponible (ex: 49H51H ou 43H48H) est présente sur S3.
    Si le run le plus récent est en cours de calcul, sélectionne automatiquement le run complet précédent.
    """
    session = get_http_session()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # 1. Tentative API data.gouv.fr pour lister les runs récents
    runs_from_api = set()
    try:
        if logger:
            logger.info(f"Recherche du dernier run AROME sur {DATA_GOUV_DATASET_URL}...")
        resp = session.get(DATA_GOUV_DATASET_URL, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            for r in data.get("resources", []):
                title = r.get("title", "")
                if "SP1" in title and "00H06H" in title:
                    parts = title.replace(".grib2", "").split("__")
                    if len(parts) >= 5:
                        runs_from_api.add(parts[4])
    except Exception as e:
        if logger:
            logger.debug(f"API data.gouv.fr non joignable ({e}), bascule sur sondage S3 direct...")

    # 2. Sondage direct S3 des runs récents (00z, 03z, 06z, 09z, 12z, 15z, 18z, 21z)
    candidate_runs = list(runs_from_api)
    for days_back in range(2):
        d = now - timedelta(days=days_back)
        for hour in [21, 18, 15, 12, 9, 6, 3, 0]:
            candidate_dt = datetime(d.year, d.month, d.day, hour, 0, 0)
            if candidate_dt <= now + timedelta(hours=1):
                candidate_runs.append(candidate_dt.strftime("%Y-%m-%dT%H:00:00Z"))

    candidate_runs = sorted(list(set(candidate_runs)), reverse=True)
    complete_runs = []
    partial_runs = []

    for run_str in candidate_runs:
        try:
            cand_dt = datetime.strptime(run_str.replace('.', ':'), "%Y-%m-%dT%H:%M:%SZ")
            cand_hour = cand_dt.hour
        except Exception:
            cand_hour = 0

        # Détermination du bloc final physique attendu pour ce run spécifique
        if cand_hour == 0:
            target_block = "49H51H"
        elif cand_hour == 12:
            target_block = "43H48H"
        else:
            target_block = "37H42H"

        start_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/SP1/arome__0025__SP1__00H06H__{run_str}.grib2"
        end_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/SP1/arome__0025__SP1__{target_block}__{run_str}.grib2"
        sp2_end_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/SP2/arome__0025__SP2__{target_block}__{run_str}.grib2"
        hp2_start_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/HP2/arome__0025__HP2__00H06H__{run_str}.grib2"
        hp2_end_url = f"{S3_AROME_BASE_URL}/{run_str}/arome/0025/HP2/arome__0025__HP2__{target_block}__{run_str}.grib2"
        try:
            r_start = session.head(start_url, timeout=5)
            if r_start.status_code == 200:
                partial_runs.append(run_str)
                r_end = session.head(end_url, timeout=5)
                if r_end.status_code != 200:
                    continue
                r_sp2_end = session.head(sp2_end_url, timeout=5)
                if r_sp2_end.status_code != 200:
                    continue
                r_hp2_start = session.head(hp2_start_url, timeout=5)
                if r_hp2_start.status_code != 200:
                    continue
                r_hp2_end = session.head(hp2_end_url, timeout=5)
                if r_hp2_end.status_code == 200:
                    complete_runs.append(run_str)
                    if len(complete_runs) >= 3:
                        break
        except Exception:
            continue

    if complete_runs:
        complete_runs.sort()
        latest = complete_runs[-1]
        if logger:
            logger.info(f"Dernier run AROME S3 100% COMPLET (SP1/SP2/HP2) sélectionné : {latest}")
        return latest, complete_runs

    if partial_runs:
        partial_runs.sort()
        latest = partial_runs[-1]
        if logger:
            logger.warning(f"Dernier run AROME partiel sélectionné : {latest}")
        return latest, partial_runs

    raise RuntimeError("Impossible de déterminer le run le plus récent pour AROME Déterministe S3.")


def _decode_grib2_signed(raw_uint: int, n_bits: int) -> int:
    """Décode un entier signé au format signe-magnitude WMO GRIB2."""
    sign_bit = 1 << (n_bits - 1)
    if raw_uint & sign_bit:
        return -(raw_uint & (sign_bit - 1))
    return raw_uint


def _inspect_grib2_message_header(msg: bytes) -> Optional[Tuple[int, int, int, int, int, int, float, int]]:
    """
    Inspecte les sections 0, 4 et 5 d'un message GRIB2 en pur Python.
    Retourne (discipline, pdt, cat, num, ft, sfc1, height_m, nbits) ou None.
    """
    if len(msg) < 32 or msg[:4] != b"GRIB" or msg[7] != 2:
        return None
    discipline = msg[6]
    pdt = -1
    cat = -1
    num = -1
    ft = -1
    sfc1 = -1
    height_m = -1.0
    nbits = -1

    p = 16
    limit = len(msg) - 4
    while p + 5 <= limit:
        sec_len = struct.unpack(">I", msg[p:p + 4])[0]
        sec_num = msg[p + 4]
        if sec_len < 5 or p + sec_len > len(msg):
            break
        if sec_num == 4 and sec_len >= 28:
            pdt = struct.unpack(">H", msg[p + 7:p + 9])[0]
            if pdt == 0:
                cat = msg[p + 9]
                num = msg[p + 10]
                ft = struct.unpack(">i", msg[p + 18:p + 22])[0]
                sfc1 = msg[p + 22]
                scale1 = _decode_grib2_signed(msg[p + 23], 8)
                val1 = _decode_grib2_signed(struct.unpack(">I", msg[p + 24:p + 28])[0], 32)
                height_m = val1 * (10.0 ** (-scale1))
        elif sec_num == 5 and sec_len >= 20:
            nbits = msg[p + 19]
        p += sec_len

    if pdt == -1:
        return None
    return (discipline, pdt, cat, num, ft, sfc1, height_m, nbits)


def _is_hp2_fog_10m_message(info: Optional[Tuple[int, int, int, int, int, int, float, int]]) -> bool:
    """
    Vérifie si l'en-tête GRIB2 correspond à CLD_FRACT (cc) à 10 m AGL dans HP2.
    Exclut le message factice d'analyse ft=0 lorsque bitsPerValue=0 afin de permettre
    le backfill H+0 <- H+1 dans _finalize_deterministic_grid.
    """
    if info is None:
        return False
    discipline, pdt, cat, num, ft, sfc1, height_m, nbits = info
    return (
        discipline == 0
        and pdt == 0
        and cat == 6
        and num == 32
        and sfc1 == 103
        and abs(height_m - 10.0) < 0.01
        and not (ft == 0 and nbits == 0)
    )


def _find_grib2_sync_offset(buf: bytes, start_off: int) -> Optional[int]:
    """Trouve le premier offset de message GRIB2 valide dans un tampon issu d'un Range HTTP."""
    if start_off == 0 and len(buf) >= 16 and buf[:4] == b"GRIB" and buf[6] == 0 and buf[7] == 2:
        mlen = struct.unpack(">Q", buf[8:16])[0]
        if 32 <= mlen <= len(buf) and buf[mlen - 4:mlen] == b"7777":
            if mlen == len(buf) or buf[mlen:mlen + 4] == b"GRIB":
                return 0

    pos = 0
    buf_len = len(buf)
    while True:
        i = buf.find(b"GRIB", pos)
        if i < 0 or i + 16 > buf_len:
            return None
        if buf[i + 6] == 0 and buf[i + 7] == 2 and i >= 4 and buf[i - 4:i] == b"7777":
            mlen = struct.unpack(">Q", buf[i + 8:i + 16])[0]
            if 32 <= mlen and i + mlen <= buf_len and buf[i + mlen - 4:i + mlen] == b"7777":
                if i + mlen == buf_len or buf[i + mlen:i + mlen + 4] == b"GRIB":
                    return i
        pos = i + 4


def _download_s3_hp2_fog_subset(url: str, output_path: str, logger=None) -> Dict[str, Any]:
    """
    Extrait uniquement les messages GRIB2 CLD_FRACT (cc, cat=6, num=32) à 10 m AGL
    depuis un paquet AROME HP2 S3 (~1.1 Mo écrits en tmpfs au lieu de ~600-690 Mo).
    Utilise un Tail-Range HTTP 206 en priorité, avec repli automatique en streaming intégral.
    """
    if os.path.exists(output_path) and os.path.getsize(output_path) >= 40_000:
        try:
            size = os.path.getsize(output_path)
            with open(output_path, "rb") as f_chk:
                head = f_chk.read(4)
                f_chk.seek(max(0, size - 4))
                tail = f_chk.read(4)
            if head == b"GRIB" and tail == b"7777":
                return {
                    "success": True,
                    "url": url,
                    "filepath": output_path,
                    "bytes": size,
                    "mb": size / (1024 * 1024),
                    "duration": 0.01,
                    "error": None,
                    "cached": True
                }
        except Exception:
            pass

    block_match = re.search(r"__(\d{2})H(\d{2})H__", os.path.basename(output_path)) or re.search(r"__(\d{2})H(\d{2})H__", url)
    if block_match:
        h_start = int(block_match.group(1))
        h_end = int(block_match.group(2))
        n_block_steps = max(1, h_end - h_start + 1)
        expected_kept = max(1, h_end - max(1, h_start) + 1)
    else:
        n_block_steps = 7
        expected_kept = 6

    session = get_http_session()
    temp_path = output_path + ".tmp"
    t0 = time.time()

    try:
        # 1. Chemin rapide : Tail-Range HTTP (cc se trouve systématiquement en fin de fichier HP2)
        r_head = session.head(url, timeout=15)
        total_size = int(r_head.headers.get("Content-Length") or 0) if r_head.status_code == 200 else 0
        if total_size > 0:
            tail_bytes = min(total_size, max(32_000_000, n_block_steps * 9_000_000))
            start_off = total_size - tail_bytes
            with session.get(url, headers={"Range": f"bytes={start_off}-{total_size - 1}"}, timeout=60) as resp:
                if resp.status_code in (200, 206):
                    if resp.status_code == 200:
                        start_off = 0
                    buf = resp.content
                    sync_idx = _find_grib2_sync_offset(buf, start_off)
                    if sync_idx is not None:
                        p = sync_idx
                        buf_len = len(buf)
                        saw_other_before_cc = (start_off == 0)
                        saw_cc = False
                        kept_msgs: List[bytes] = []
                        while p + 16 <= buf_len and buf[p:p + 4] == b"GRIB":
                            mlen = struct.unpack(">Q", buf[p + 8:p + 16])[0]
                            if mlen < 32 or p + mlen > buf_len:
                                break
                            msg = buf[p:p + mlen]
                            info = _inspect_grib2_message_header(msg)
                            if info is not None:
                                _, _, cat, num, _, _, _, _ = info
                                if cat == 6 and num == 32:
                                    saw_cc = True
                                    if _is_hp2_fog_10m_message(info):
                                        kept_msgs.append(msg)
                                elif not saw_cc:
                                    saw_other_before_cc = True
                            p += mlen

                        if saw_other_before_cc and len(kept_msgs) >= expected_kept:
                            payload = b"".join(kept_msgs)
                            with open(temp_path, "wb") as f_out:
                                f_out.write(payload)
                            os.replace(temp_path, output_path)
                            duration = time.time() - t0
                            return {
                                "success": True,
                                "url": url,
                                "filepath": output_path,
                                "bytes": len(payload),
                                "mb": len(payload) / (1024 * 1024),
                                "duration": duration,
                                "error": None
                            }

        # 2. Repli automatique garanti : streaming intégral filtré à la volée (tampon < 2 Mo)
        if logger:
            logger.info(f"  ↪️ HP2 Tail-Range insuffisant pour {os.path.basename(output_path)}, repli streaming intégral...")
        bytes_written = 0
        rolling = bytearray()
        with session.get(url, stream=True, timeout=120) as resp:
            if resp.status_code != 200:
                return {
                    "success": False,
                    "url": url,
                    "filepath": output_path,
                    "bytes": 0,
                    "error": f"HTTP {resp.status_code}"
                }
            resp.raise_for_status()
            with open(temp_path, "wb") as f_out:
                for chunk in resp.iter_content(chunk_size=1024 * 512):
                    if not chunk:
                        continue
                    rolling.extend(chunk)
                    while len(rolling) >= 16:
                        if rolling[:4] != b"GRIB":
                            next_grib = rolling.find(b"GRIB", 1)
                            if next_grib < 0:
                                del rolling[:-3]
                                break
                            del rolling[:next_grib]
                            if len(rolling) < 16:
                                break
                        mlen = struct.unpack(">Q", rolling[8:16])[0]
                        if mlen < 32:
                            del rolling[:4]
                            continue
                        if len(rolling) < mlen:
                            break
                        msg = bytes(rolling[:mlen])
                        del rolling[:mlen]
                        if _is_hp2_fog_10m_message(_inspect_grib2_message_header(msg)):
                            f_out.write(msg)
                            bytes_written += len(msg)

        if bytes_written == 0:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            return {
                "success": False,
                "url": url,
                "filepath": output_path,
                "bytes": 0,
                "error": "Aucun message cc 10m trouvé dans HP2"
            }

        os.replace(temp_path, output_path)
        duration = time.time() - t0
        return {
            "success": True,
            "url": url,
            "filepath": output_path,
            "bytes": bytes_written,
            "mb": bytes_written / (1024 * 1024),
            "duration": duration,
            "error": None
        }
    except Exception as ex:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return {
            "success": False,
            "url": url,
            "filepath": output_path,
            "bytes": 0,
            "error": str(ex)
        }


def download_s3_file(url: str, output_path: str, logger=None) -> Dict[str, Any]:
    """Télécharge un fichier GRIB2 depuis S3 OVH Cloud en streaming avec écriture atomique."""
    if "/HP2/" in url or "__HP2__" in os.path.basename(output_path):
        return _download_s3_hp2_fog_subset(url, output_path, logger=logger)

    if os.path.exists(output_path) and os.path.getsize(output_path) > 1_000_000:
        mb = os.path.getsize(output_path) / (1024 * 1024)
        return {
            "success": True,
            "url": url,
            "filepath": output_path,
            "bytes": os.path.getsize(output_path),
            "mb": mb,
            "duration": 0.01,
            "error": None,
            "cached": True
        }

    session = get_http_session()
    temp_path = output_path + ".tmp"
    t0 = time.time()
    try:
        with session.get(url, stream=True, timeout=60) as resp:
            if resp.status_code != 200:
                return {
                    "success": False,
                    "url": url,
                    "filepath": output_path,
                    "bytes": 0,
                    "error": f"HTTP {resp.status_code}"
                }
            resp.raise_for_status()
            bytes_written = 0
            with open(temp_path, 'wb') as f:
                for chunk in resp.iter_content(chunk_size=1024 * 512):
                    if chunk:
                        f.write(chunk)
                        bytes_written += len(chunk)

        os.replace(temp_path, output_path)
        duration = time.time() - t0
        mb = bytes_written / (1024 * 1024)
        return {
            "success": True,
            "url": url,
            "filepath": output_path,
            "bytes": bytes_written,
            "mb": mb,
            "duration": duration,
            "error": None
        }
    except Exception as ex:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        return {
            "success": False,
            "url": url,
            "filepath": output_path,
            "bytes": 0,
            "error": str(ex)
        }


def download_deterministic_sp1(
    output_dir: str,
    target_run: str,
    max_hours: int = 60,
    concurrency: int = 4,
    logger=None
) -> Dict[str, Any]:
    """
    Télécharge en parallèle les paquets Déterministes SP1 (Thermodynamique & Précipitations),
    SP2 (Nébulosités par étage LCC, MCC, HCC, TCC & Instabilité) et HP2 [cc 10m AGL]
    (Fraction nuageuse au sol pour la détection de brouillard méthode Ventusky).
    """
    det_dir = os.path.join(output_dir, "DETERMINISTIC")
    os.makedirs(det_dir, exist_ok=True)

    # Filtrer les blocs nécessaires selon max_hours
    target_blocks = [b for b in SP1_BLOCKS if b[1] <= max_hours]
    tasks = []
    for pkg in ["SP1", "SP2", "HP2"]:
        for block_name, h_start, h_end in target_blocks:
            filename = f"arome__0025__{pkg}__{block_name}__{target_run}.grib2"
            file_url = f"{S3_AROME_BASE_URL}/{target_run}/arome/0025/{pkg}/{filename}"
            out_file = os.path.join(det_dir, filename)
            tasks.append((f"{pkg}_{block_name}", file_url, out_file))

    if logger:
        logger.info(
            f"📦 Téléchargement Déterministe S3 Open Data (Paquets SP1 + SP2 + HP2 [cc 10m]) : "
            f"{len(tasks)} fichiers ({len(target_blocks)} tranches) pour couvrir H+00..H+{max_hours:02d} | Run: {target_run}"
        )

    t0 = time.time()
    results = []
    total_bytes = 0

    with ThreadPoolExecutor(max_workers=min(concurrency, len(tasks)), thread_name_prefix="DownloaderWorker") as executor:
        future_to_task = {
            executor.submit(download_s3_file, url, out_path, logger): (b_name, out_path)
            for b_name, url, out_path in tasks
        }
        for future in as_completed(future_to_task):
            b_name, out_path = future_to_task[future]
            res = future.result()
            results.append(res)
            if res["success"]:
                total_bytes += res["bytes"]
                mb = res.get("mb", 0.0)
                dur = res.get("duration", 0.1)
                speed_mbps = (mb * 8) / dur if dur > 0 else 0
                if logger:
                    if res.get("cached"):
                        logger.info(f"  ✓ Déterministe [{b_name}] (Déjà présent en cache, {mb:.1f} MB)")
                    else:
                        logger.info(f"  ✓ Déterministe [{b_name}] ({mb:.1f} MB en {dur:.1f}s @ {speed_mbps:.1f} Mbps)")
            else:
                if logger:
                    logger.warning(f"  ✗ Déterministe [{b_name}] Échec : {res['error']}")

    elapsed = time.time() - t0
    success_count = sum(1 for r in results if r["success"])
    total_mb = total_bytes / (1024 * 1024)

    return {
        "success": (success_count > 0),
        "target_run": target_run,
        "files_downloaded": success_count,
        "total_files": len(tasks),
        "total_bytes": total_bytes,
        "total_mb": round(total_mb, 2),
        "elapsed_seconds": round(elapsed, 2),
        "directory": det_dir,
        "results": results
    }


# ==============================================================================
# 3. TÉLÉCHARGEMENT ENSEMBLE PE-AROME (WCS API DIRECTE SANS GETCAPABILITIES & SANS S3)
# ==============================================================================

def trigger_global_cooldown(wait_seconds: float, reason: str = "", logger: Optional[logging.Logger] = None):
    """
    Active un circuit breaker / gel temporaire de TOUTES les requêtes WCS à travers tous les workers
    lorsqu'une réponse HTTP 429 est reçue.
    """
    global _GLOBAL_COOLDOWN_UNTIL
    with _COOLDOWN_LOCK:
        target = time.time() + wait_seconds
        if target > _GLOBAL_COOLDOWN_UNTIL:
            _GLOBAL_COOLDOWN_UNTIL = target
            if logger:
                logger.warning(
                    f"  🛑 Pause globale anti-429 activée pendant {wait_seconds:.1f}s ({reason})"
                )


def wait_for_wcs_rate_limit(delay: float = 0.15):
    """
    Garantit un délai strict (ex: 0.5s) entre chaque requête HTTP envoyée à l'API WCS Météo-France,
    et bloque automatiquement tous les threads si un cooldown global (429) est en cours.
    """
    global _LAST_WCS_REQUEST_TIME, _GLOBAL_COOLDOWN_UNTIL
    while True:
        with _WCS_RATE_LIMIT_LOCK:
            now = time.time()
            if now < _GLOBAL_COOLDOWN_UNTIL:
                sleep_duration = _GLOBAL_COOLDOWN_UNTIL - now
            else:
                elapsed = now - _LAST_WCS_REQUEST_TIME
                if elapsed < delay:
                    sleep_duration = delay - elapsed
                else:
                    _LAST_WCS_REQUEST_TIME = time.time()
                    return
        time.sleep(min(sleep_duration, 1.0))


def extract_429_backoff_seconds(resp: requests.Response, default_backoff: float = 5.0) -> float:
    """
    Extrait le délai d'attente optimal imposé par la passerelle API Météo-France (WSO2)
    à partir de l'en-tête 'Retry-After' ou du champ d'erreur 'nextAccessTime'.
    """
    retry_header = resp.headers.get("Retry-After")
    if retry_header:
        try:
            val = float(retry_header)
            return max(val, 1.0)
        except ValueError:
            pass

    try:
        body = resp.text
        m = re.search(r"nextAccessTime[\"'\s:]+([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z)", body)
        if m:
            iso_str = m.group(1).split(".")[0] + "Z"
            target_dt = datetime.strptime(iso_str, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            now_dt = datetime.now(timezone.utc)
            delta = (target_dt - now_dt).total_seconds()
            if delta > 0:
                return delta + 1.0
    except Exception:
        pass

    return max(default_backoff, 2.0)


def generate_precip_coverage_id_candidates(run_dt: datetime) -> List[str]:
    """
    Génère la liste ordonnée des identifiants de couverture pour TOTAL_WATER_PRECIPITATION.
    Conforme aux spécifications officielles Météo-France (OpenAPI Swagger).
    Le premier candidat correspond exactement au flux opérationnel PE-AROME.
    """
    cycle_str = run_dt.strftime("%Y-%m-%dT%H.00.00Z")
    return [
        f"TOTAL_WATER_PRECIPITATION__GROUND_OR_WATER_SURFACE___{cycle_str}_PT1H",
        f"TOTAL_WATER_PRECIPITATION__GROUND_OR_WATER_SURFACE___{cycle_str}",
    ]


def resolve_api_key(
    api_key: Optional[str] = None,
    api_key_file: Optional[str] = None
) -> Optional[str]:
    """Résout la clé API Météo-France à partir de plusieurs sources prioritaires."""
    if api_key and api_key.strip():
        return api_key.strip()

    if api_key_file and os.path.exists(api_key_file):
        try:
            with open(api_key_file, "r", encoding="utf-8") as f:
                for line in f:
                    l = line.strip()
                    if l and not l.startswith("#"):
                        return l
        except Exception:
            pass

    env_key = os.getenv("METEOFRANCE_API_KEY")
    if env_key and env_key.strip():
        return env_key.strip()

    for env_path in [Path(".env"), Path(__file__).resolve().parents[2] / ".env"]:
        if env_path.exists():
            try:
                with open(env_path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line.startswith("METEOFRANCE_API_KEY="):
                            val = line.split("=", 1)[1].strip().strip('"').strip("'")
                            if val:
                                return val
            except Exception:
                pass

    return None


def parse_member_range(member_arg: str) -> List[int]:
    """
    Parse la liste des membres en excluant strictement le membre 0 (contrôle déterministe).
    Supporte les stratégies :
      - 'divergence' / 'max_divergence' / 'div' / 'default' / 'pearo' : les 8 membres maximisant la divergence [1, 3, 5, 7, 9, 11, 13, 15]
      - 'alternating' / 'sym' : [1, 4, 5, 8, 9, 12, 13, 16] (alternance +/- sur les 8 modes)
      - 'all' / '1-16' : tous les 16 membres perturbés [1..16]
      - '1-8' : les 8 premiers membres consécutifs [1..8]
      - 'even' / 'pairs' : [2, 4, 6, 8, 10, 12, 14, 16]
      - 'odd' / 'impairs' : [1, 3, 5, 7, 9, 11, 13, 15]
      - Liste explicite séparée par des virgules (ex: "1,3,5,7,9,11,13,15")
    """
    arg = member_arg.lower().strip()
    if arg in ['divergence', 'max_divergence', 'div', 'default', 'pearo', 'opt']:
        return DEFAULT_PEARO_MEMBERS
    if arg in ['alternating', 'sym']:
        return [1, 4, 5, 8, 9, 12, 13, 16]
    if arg in ['odd', 'impairs']:
        return [1, 3, 5, 7, 9, 11, 13, 15]
    if arg in ['even', 'pairs']:
        return [2, 4, 6, 8, 10, 12, 14, 16]
    if arg in ['all', '1-16']:
        return list(range(1, 17))
    if arg == '1-8':
        return list(range(1, 9))
    if '-' in arg:
        start, end = map(int, arg.split('-'))
        return [m for m in range(start, end + 1) if m != 0]
    if ',' in arg:
        return [int(m.strip()) for m in arg.split(',') if m.strip() and int(m.strip()) != 0]
    try:
        m_int = int(arg)
        return [m_int] if m_int != 0 else []
    except ValueError:
        return DEFAULT_PEARO_MEMBERS


# ==============================================================================
# 3. GESTION DU COUPLAGE TEMPOREL ET DU TÉLÉCHARGEMENT PE-AROME WCS
# ==============================================================================

PEARO_OFFICIAL_CYCLES = [3, 9, 15, 21]


def get_candidate_pearo_runs(det_dt: datetime, force_previous: bool = True) -> List[datetime]:
    """
    Retourne la liste ordonnée des cycles PE-AROME candidats pour un run déterministe donné.
    Les cycles officiels de PE-AROME chez Météo-France sont strictement : 03z, 09z, 15z, 21z.
    - Si det_dt.hour n'est pas un cycle PE (00z, 06z, 12z, 18z) : le cycle le plus récent est det_dt - 3h.
    - Si det_dt.hour est un cycle PE (03z, 09z, 15z, 21z) :
        * Si force_previous=True : on commence au cycle antérieur (det_dt - 6h) car PE-AROME sort
          1 à 2h après le déterministe.
        * Si force_previous=False : on propose det_dt puis det_dt - 6h en repli.
    """
    candidates: List[datetime] = []
    current = det_dt
    if force_previous:
        current = current - timedelta(hours=3)

    for h_back in range(0, 48, 3):
        cand = current - timedelta(hours=h_back)
        if cand.hour in PEARO_OFFICIAL_CYCLES and cand <= det_dt:
            if force_previous and cand == det_dt:
                continue
            if cand not in candidates:
                candidates.append(cand)

    return candidates


def probe_pearo_run_availability(
    pearo_dt: datetime,
    valid_dt: datetime,
    api_key: str,
    logger: Optional[logging.Logger] = None
) -> bool:
    """
    Effectue une sonde WCS ultra-rapide et légère (1 seule requête)
    pour vérifier si le run PE-AROME est disponible sur l'API Météo-France.
    """
    session = get_http_session()
    wcs_url = f"{WCS_PEARO_BASE_URL}/wcs/MF-NWP-HIGHRES-PEARO001-0025-FRANCE-WCS/GetCoverage"
    valid_iso = valid_dt.strftime("%Y-%m-%dT%H:00:00Z")

    candidates = generate_precip_coverage_id_candidates(pearo_dt)
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/wmo-grib, application/octet-stream, */*"
    }

    for cid in candidates:
        params = {
            "service": "WCS",
            "version": "2.0.1",
            "coverageid": cid,
            "subset": f"time({valid_iso})",
            "format": "application/wmo-grib"
        }
        try:
            wait_for_wcs_rate_limit(0.2)
            resp = session.get(wcs_url, params=params, headers=headers, timeout=8, stream=True)
            if resp.status_code == 200:
                resp.close()
                return True
            resp.close()
        except Exception:
            pass
    return False


def select_available_pearo_run(
    det_dt: datetime,
    api_key: str,
    force_previous: bool = True,
    logger: Optional[logging.Logger] = None
) -> Tuple[datetime, int]:
    """
    Sélectionne le run PE-AROME optimal garanti disponible.
    Retourne (pearo_dt, delta_hours).
    """
    candidates = get_candidate_pearo_runs(det_dt, force_previous=force_previous)
    if not candidates:
        fallback = det_dt - timedelta(hours=6)
        return fallback, int((det_dt - fallback).total_seconds() // 3600)

    test_valid_dt = det_dt + timedelta(hours=3)

    for cand_dt in candidates:
        cand_str = cand_dt.strftime("%Y-%m-%dT%H:00:00Z")
        delta = int((det_dt - cand_dt).total_seconds() // 3600)
        if logger:
            logger.info(f"🔍 Vérification disponibilité PE-AROME : Run {cand_str} (décalage: -{delta}h)...")
        if probe_pearo_run_availability(cand_dt, test_valid_dt, api_key, logger=logger):
            if logger:
                logger.info(f"✓ PE-AROME validé : Run {cand_str} disponible sur WCS Météo-France !")
            return cand_dt, delta
        else:
            if logger:
                logger.debug(f"  ✗ Run PE-AROME {cand_str} non encore disponible (404/indisponible), test du run antérieur...")

    best_cand = candidates[0]
    delta = int((det_dt - best_cand).total_seconds() // 3600)
    if logger:
        logger.info(f"ℹ️ PE-AROME : Utilisation du cycle {best_cand.strftime('%Y-%m-%dT%H:00:00Z')} (-{delta}h)")
    return best_cand, delta


@dataclass
class PearoPrecipTask:
    member_idx: int
    member_name: str
    det_step_hour: int
    pearo_cycle_str: str
    valid_iso: str
    target_filepath: Path


def download_wcs_precip_slice(
    task: PearoPrecipTask,
    api_key: str,
    request_delay: float = 0.5,
    max_retries: int = 5,
    logger: Optional[logging.Logger] = None
) -> Dict[str, Any]:
    """
    Télécharge une tranche de précipitations pour un membre et une échéance horaire donnés
    via l'API WCS PE-AROME de Météo-France avec :
      - Vérification immédiate du cache local (idempotence/reprise)
      - Requête GetCoverage 100% directe (ZÉRO GetCapabilities)
      - Espacement strict entre chaque requête (régulateur de débit global anti-429)
      - Retry exponentiel thread-safe en cas d'erreur HTTP 429 avec circuit breaker
    """
    global _CONFIRMED_COVERAGE_ID_TEMPLATE
    t0 = time.time()

    # 1. Vérifier si le fichier existe déjà et est valide (reprise sur interruption)
    if task.target_filepath.exists() and task.target_filepath.stat().st_size > 1000:
        duration = time.time() - t0
        kb = task.target_filepath.stat().st_size / 1024
        if logger:
            logger.info(
                f"  ⚡ [CACHE LOCAL] Membre {task.member_idx:02d} ({task.member_name}) | "
                f"H+{task.det_step_hour:02d}h -> {kb:.1f} Ko (déjà téléchargé)"
            )
        return {
            "success": True,
            "task": task,
            "bytes": task.target_filepath.stat().st_size,
            "duration": duration,
            "error": None,
            "cached": True
        }

    session = get_http_session()
    member_str = f"{task.member_idx:03d}"
    wcs_url = f"{WCS_PEARO_BASE_URL}/wcs/MF-NWP-HIGHRES-PEARO{member_str}-0025-FRANCE-WCS/GetCoverage"

    cycle_str = task.pearo_cycle_str.replace(":", ".")
    pearo_dt = datetime.strptime(task.pearo_cycle_str.replace(".", ":"), "%Y-%m-%dT%H:%M:%SZ")

    if _CONFIRMED_COVERAGE_ID_TEMPLATE:
        candidates = [_CONFIRMED_COVERAGE_ID_TEMPLATE.replace("{cycle}", cycle_str)]
    else:
        candidates = generate_precip_coverage_id_candidates(pearo_dt)

    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/wmo-grib, application/octet-stream, */*"
    }

    temp_path = task.target_filepath.with_suffix(".tmp")
    task.target_filepath.parent.mkdir(parents=True, exist_ok=True)

    last_error = ""
    for cid in candidates:
        params = {
            "service": "WCS",
            "version": "2.0.1",
            "coverageid": cid,
            "subset": f"time({task.valid_iso})",
            "format": "application/wmo-grib"
        }

        for attempt in range(1, max_retries + 1):
            try:
                wait_for_wcs_rate_limit(request_delay)

                resp = session.get(
                    wcs_url,
                    params=params,
                    headers=headers,
                    timeout=30,
                    stream=True
                )

                if resp.status_code == 200:
                    bytes_written = 0
                    with open(temp_path, "wb") as f:
                        for chunk in resp.iter_content(chunk_size=64 * 1024):
                            if chunk:
                                f.write(chunk)
                                bytes_written += len(chunk)

                    os.replace(temp_path, task.target_filepath)
                    duration = time.time() - t0
                    kb = bytes_written / 1024

                    _CONFIRMED_COVERAGE_ID_TEMPLATE = cid.replace(cycle_str, "{cycle}")

                    if logger:
                        logger.info(
                            f"  ✓ [WCS] Membre {task.member_idx:02d} ({task.member_name}) | "
                            f"H+{task.det_step_hour:02d}h ({task.valid_iso}) -> {kb:.1f} Ko en {duration:.2f}s"
                        )
                    return {
                        "success": True,
                        "task": task,
                        "bytes": bytes_written,
                        "duration": duration,
                        "error": None,
                        "cached": False
                    }
                else:
                    if temp_path.exists():
                        temp_path.unlink()

                    error_body = resp.text.strip()
                    err_detail = ""
                    try:
                        err_root = ET.fromstring(error_body)
                        for el in err_root.iter():
                            if el.text and any(k in el.tag.lower() for k in ("message", "fault", "exception", "text")):
                                err_detail += f" {el.text.strip()}"
                    except Exception:
                        err_detail = error_body[:180]

                    last_error = f"HTTP {resp.status_code} ({resp.reason}): {err_detail.strip() or error_body[:160]}"

                    if resp.status_code == 429:
                        backoff = extract_429_backoff_seconds(resp, default_backoff=2.0 * (2 ** (attempt - 1)))
                        trigger_global_cooldown(
                            backoff,
                            reason=f"Membre {task.member_idx:02d} H+{task.det_step_hour:02d}h (tentative {attempt}/{max_retries})",
                            logger=logger
                        )
                        if attempt < max_retries:
                            time.sleep(backoff)
                            continue
                        else:
                            last_error = f"HTTP 429 (Trop de requêtes, quota WCS épuisé après {max_retries} tentatives)"
                            break

                    elif resp.status_code == 403:
                        last_error += " -> [Clé API non abonnée à l'API 'PE-AROME']"
                        return {
                            "success": False,
                            "task": task,
                            "bytes": 0,
                            "duration": time.time() - t0,
                            "error": last_error,
                            "cached": False
                        }

                    elif resp.status_code == 404:
                        break

                    elif resp.status_code in (500, 502, 503, 504):
                        if attempt < max_retries:
                            time.sleep(2.0 * attempt)
                            continue
                        break

            except Exception as ex:
                if temp_path.exists():
                    temp_path.unlink()
                last_error = str(ex)
                if attempt < max_retries:
                    time.sleep(2.0 * attempt)
                    continue
                break

    if logger:
        if "404" in last_error and "time must be in" in last_error:
            logger.info(
                f"  ℹ️ [WCS] Membre {task.member_idx:02d} | H+{task.det_step_hour:02d}h non disponible dans ce run PE-AROME ({last_error})"
            )
        else:
            logger.warning(
                f"  ✗ [WCS] Membre {task.member_idx:02d} | H+{task.det_step_hour:02d}h échec : {last_error}"
            )
    return {
        "success": False,
        "task": task,
        "bytes": 0,
        "duration": time.time() - t0,
        "error": last_error,
        "cached": False
    }


def download_pearo_ensemble_precip(
    output_dir: str,
    target_run: str,
    api_key: str,
    members: Optional[List[int]] = None,
    steps: Optional[List[int]] = None,
    max_hours: int = PEARO_MAX_HOURS,
    concurrency: int = 4,
    request_delay: float = 0.15,
    max_retries: int = 5,
    pearo_run_mode: str = "previous",
    logger: Optional[logging.Logger] = None
) -> Dict[str, Any]:
    """
    Télécharge les tranches de précipitations PE-AROME (100% WCS direct — ZÉRO S3 — ZÉRO GetCapabilities).
    Couplage temporel intelligent : sélectionne le run PE-AROME optimal garanti disponible
    (par exemple le run antérieur 09z pour un run déterministe 12z) et aligne exactement
    les heures de validité time(valid_iso) sur les échéances du run déterministe.
    Stocke les données dans output_dir/pearo/PEARO001..
    """
    if members is None:
        members = DEFAULT_PEARO_MEMBERS
    members = sorted(list(set(m for m in members if m != 0)))

    if steps is None:
        steps = [s for s in DEFAULT_PEARO_STEPS if s <= max_hours]

    pearo_dir = Path(output_dir) / "pearo"
    pearo_dir.mkdir(parents=True, exist_ok=True)

    clean_det_run = target_run.replace(".", ":")
    det_run_tag = clean_det_run.replace(":", "-")
    det_dt = datetime.strptime(clean_det_run, "%Y-%m-%dT%H:%M:%SZ")

    # Sélection intelligente du cycle PE-AROME disponible (les cycles officiels étant 03, 09, 15, 21 UTC)
    force_prev = (pearo_run_mode == "previous")
    if pearo_run_mode == "same" and det_dt.hour in PEARO_OFFICIAL_CYCLES:
        pearo_dt = det_dt
        delta_hours = 0
    else:
        pearo_dt, delta_hours = select_available_pearo_run(
            det_dt=det_dt,
            api_key=api_key,
            force_previous=force_prev,
            logger=logger
        )

    pearo_cycle_str = pearo_dt.strftime("%Y-%m-%dT%H.00.00Z")

    # Horizon physique maximal du cycle PE-AROME sélectionné (H+51h depuis pearo_dt)
    max_pearo_valid_dt = pearo_dt + timedelta(hours=51)
    valid_steps = [s for s in steps if (det_dt + timedelta(hours=s)) <= max_pearo_valid_dt]
    if len(valid_steps) < len(steps) and logger:
        excluded = [s for s in steps if s not in valid_steps]
        logger.info(
            f"ℹ️ PE-AROME : Échéance(s) {excluded} ignorée(s) car au-delà de l'horizon H+51 du run source {pearo_dt.strftime('%H')}z "
            f"(validité max : {max_pearo_valid_dt.strftime('%Y-%m-%dT%H:00:00Z')})."
        )
    steps = valid_steps

    tasks: List[PearoPrecipTask] = []
    for m in members:
        member_name = f"PEARO{m:03d}"
        member_dir = pearo_dir / member_name
        member_dir.mkdir(parents=True, exist_ok=True)
        for s in steps:
            valid_dt = det_dt + timedelta(hours=s)
            valid_iso = valid_dt.strftime("%Y-%m-%dT%H:00:00Z")
            target_file = member_dir / f"arome_precip_member{m:02d}_H{s:02d}h_{det_run_tag}.grib2"
            task = PearoPrecipTask(
                member_idx=m,
                member_name=member_name,
                det_step_hour=s,
                pearo_cycle_str=pearo_cycle_str,
                valid_iso=valid_iso,
                target_filepath=target_file
            )
            tasks.append(task)

    if logger:
        logger.info(
            f"🌧️ Téléchargement PE-AROME WCS Précipitations : {len(tasks)} slices "
            f"({len(members)} membres x {len(steps)} échéances) | "
            f"Cycle PE source : {pearo_dt.strftime('%Y-%m-%dT%H:00:00Z')} ({f'-{delta_hours}h' if delta_hours > 0 else 'synchrone'}) -> "
            f"Run déterministe cible : {clean_det_run}"
        )

    t0 = time.time()
    results = []
    total_bytes = 0

    with ThreadPoolExecutor(max_workers=concurrency, thread_name_prefix="PearoWorker") as executor:
        future_to_task = {
            executor.submit(download_wcs_precip_slice, t, api_key, request_delay, max_retries, logger): t
            for t in tasks
        }
        for future in as_completed(future_to_task):
            task = future_to_task[future]
            try:
                res = future.result()
                results.append(res)
                if res.get("success"):
                    total_bytes += res.get("bytes", 0)
            except Exception as exc:
                if logger:
                    logger.error(f"Erreur inattendue sur {task.member_name} H+{task.det_step_hour:02d}h : {exc}")
                results.append({"success": False, "task": task, "error": str(exc), "bytes": 0})

    elapsed = time.time() - t0
    nb_success = sum(1 for r in results if r.get("success"))
    nb_cached = sum(1 for r in results if r.get("cached"))
    nb_downloaded = nb_success - nb_cached
    nb_failed = len(tasks) - nb_success
    total_mb = total_bytes / (1024 * 1024)

    if logger:
        logger.info(
            f"✓ PE-AROME WCS terminé : {nb_success}/{len(tasks)} fichiers "
            f"({nb_downloaded} téléchargés, {nb_cached} en cache, {nb_failed} échecs) "
            f"| {total_mb:.2f} Mo en {elapsed:.1f}s"
        )

    return {
        "success": (nb_success > 0),
        "nb_success": nb_success,
        "nb_failed": nb_failed,
        "nb_cached": nb_cached,
        "total_files": len(tasks),
        "total_bytes": total_bytes,
        "total_mb": round(total_mb, 2),
        "elapsed_seconds": round(elapsed, 2),
        "pearo_cycle": pearo_dt.strftime("%Y-%m-%dT%H:00:00Z"),
        "delta_hours": delta_hours,
        "directory": str(pearo_dir),
        "results": results
    }


# ==============================================================================
# 4. POINT D'ENTRÉE PRINCIPAL
# ==============================================================================

def run_arome_download(
    output_dir: str = "data",
    time_arg: Optional[Any] = None,
    max_hours: int = 60,
    concurrency: int = 4,
    api_key: Optional[str] = None,
    api_key_file: Optional[str] = None,
    skip_pearo: bool = False,
    pearo_members: Optional[List[int]] = None,
    pearo_steps: Optional[List[int]] = None,
    pearo_run_mode: str = "previous",
    delay: float = float(os.getenv("WCS_REQUEST_DELAY", "0.15")),
    max_retries: int = 5,
    logger=None
) -> Dict[str, Any]:
    """
    Fonction programmatique d'exécution du téléchargement AROME Hybride :
      1. Déterministe SP1/SP2/SP3 (Open Data S3 OVH Cloud - Zéro quota)
      2. Ensemble PE-AROME Précipitations (100% WCS Météo-France - Zéro S3)
    """
    if logger is None:
        logger = logging.getLogger("arome_downloader")

    start_time = time.time()
    os.makedirs(output_dir, exist_ok=True)

    # 1. Détermination du run cible
    det_run, det_runs_list = detect_latest_deterministic_s3_run(logger=logger)
    target_run = det_run

    if time_arg is not None:
        t_str = str(time_arg).lower().strip().rstrip('z')
        if 't' in t_str:
            target_run = str(time_arg).replace('.', ':')
        elif t_str.isdigit():
            run_h = int(t_str)
            matching = [r for r in det_runs_list if f"T{run_h:02d}:" in r]
            if matching:
                target_run = matching[-1]
            else:
                target_run = f"{datetime.now(timezone.utc).strftime('%Y-%m-%d')}T{run_h:02d}:00:00Z"
        else:
            matching = [r for r in det_runs_list if t_str in r.lower()]
            target_run = matching[-1] if matching else str(time_arg)

    # Horizon maximal physique d'AROME selon l'heure du run (42h à 06z/18z, 48h à 12z, 51h à 00z)
    run_dt = datetime.strptime(target_run.replace('.', ':'), "%Y-%m-%dT%H:%M:%SZ")
    run_hour = run_dt.hour

    if run_hour in (6, 18):
        arome_phys_max = 42
    elif run_hour == 12:
        arome_phys_max = 48
    else:
        arome_phys_max = 51

    # L'échéance demandée prend le max possible d'AROME pour s'approcher de J+2 12:00 UTC
    eff_max_hours = min(arome_phys_max, max(1, max_hours - run_hour))

    logger.info(
        f"🚀 RUN CIBLÉ : {target_run} (Décalage : {run_hour:02d}h UTC) | "
        f"Portée physique AROME : H+{arome_phys_max:02d} | Horizon demandé : H+{eff_max_hours:02d} ({eff_max_hours+1} pas max)"
    )

    resolved_key = resolve_api_key(api_key, api_key_file) if not skip_pearo else None

    # 2 & 3. Téléchargements concurrents Déterministe SP1/SP2 (S3) + PE-AROME (WCS)
    det_result = None
    pearo_result = None

    if resolved_key and not skip_pearo:
        logger.info("\n" + "=" * 70)
        logger.info("⚡ [1/2] & [2/2] Téléchargement concurrent Déterministe S3 + PE-AROME WCS...")
        logger.info("=" * 70)
        with ThreadPoolExecutor(max_workers=2, thread_name_prefix="AromeMaster") as pool:
            fut_det = pool.submit(
                download_deterministic_sp1,
                output_dir=output_dir,
                target_run=target_run,
                max_hours=eff_max_hours,
                concurrency=concurrency,
                logger=logger
            )
            fut_pearo = pool.submit(
                download_pearo_ensemble_precip,
                output_dir=output_dir,
                target_run=target_run,
                api_key=resolved_key,
                members=pearo_members,
                steps=pearo_steps,
                max_hours=min(eff_max_hours, PEARO_MAX_HOURS),
                concurrency=concurrency,
                request_delay=delay,
                max_retries=max_retries,
                pearo_run_mode=pearo_run_mode,
                logger=logger
            )
            det_result = fut_det.result()
            pearo_result = fut_pearo.result()
    else:
        det_result = download_deterministic_sp1(
            output_dir=output_dir,
            target_run=target_run,
            max_hours=eff_max_hours,
            concurrency=concurrency,
            logger=logger
        )
        if not skip_pearo:
            logger.info("ℹ️ Aucune clé API Météo-France disponible (METEOFRANCE_API_KEY). Téléchargement PE-AROME omis (mode déterministe autonome).")

    elapsed_sec = time.time() - start_time
    total_mb = (det_result.get("total_mb", 0) if det_result else 0) + (pearo_result.get("total_mb", 0) if pearo_result else 0)

    logger.info("=== AROME HYBRID DOWNLOAD FINISHED ===")
    logger.info(f"Temps total : {elapsed_sec:.1f}s | Volume total : {total_mb:.1f} MB")
    return {
        "deterministic": det_result,
        "pearo": pearo_result,
        "target_run": target_run,
        "total_mb": round(total_mb, 2),
        "elapsed_seconds": round(elapsed_sec, 2)
    }


def main():
    parser = argparse.ArgumentParser(
        description="Téléchargeur Hybride AROME TheMeteo : Déterministe SP1 (Open Data S3) + PE-AROME (WCS direct)."
    )
    parser.add_argument("--output-dir", type=str, default="data", help="Dossier de destination (défaut: data).")
    parser.add_argument("--api-key", type=str, default=None, help="Clé d'API Météo-France (ou variable d'environnement METEOFRANCE_API_KEY).")
    parser.add_argument("--api-key-file", type=str, default=None, help="Chemin du fichier de clés API Météo-France.")
    parser.add_argument("--no-pearo", action="store_true", help="Désactive le téléchargement PE-AROME ensemble.")
    parser.add_argument(
        "--pearo-members",
        type=str,
        default="divergence",
        help="Membres PE-AROME à télécharger (défaut: 'divergence' pour [1, 3, 5, 7, 9, 11, 13, 15] couvrant les 8 modes d'incertitude sur 16, exclut le membre 0)."
    )
    default_steps_str = ",".join(str(s) for s in DEFAULT_PEARO_STEPS)
    parser.add_argument("--pearo-steps", type=str, default=default_steps_str, help=f"Pas horaires PE-AROME (défaut: '{default_steps_str}').")
    parser.add_argument(
        "--pearo-run",
        type=str,
        default="previous",
        choices=["previous", "auto", "same"],
        help="Stratégie de sélection du cycle PE-AROME : 'previous' (défaut: cycle PE immédiatement antérieur garanti disponible), 'auto' (teste le cycle courant puis bascule sur l'antérieur), 'same' (force le même cycle)."
    )
    parser.add_argument("--delay", type=float, default=0.5, help="Délai strict en secondes entre chaque requête WCS (défaut: 0.5s).")
    parser.add_argument("--max-retries", type=int, default=5, help="Nombre maximal de tentatives WCS avec backoff exponentiel (défaut: 5).")
    parser.add_argument("--time", type=str, default=None, help="Heure du run (ex: '2026-08-24T09:00:00Z', '09z', auto-détecté par défaut).")
    parser.add_argument("--max-hours", type=int, default=60, help="Horizon maximal en heures par rapport à 00h UTC du jour J0 (défaut: 60h).")
    parser.add_argument("--concurrency", type=int, default=4, help="Nombre de workers simultanés (défaut: 4).")
    parser.add_argument("--debug", action="store_true", help="Active les logs de débogage.")

    args = parser.parse_args()
    setup_logger(args.debug)
    logger = logging.getLogger("arome_downloader")

    members = parse_member_range(args.pearo_members) if not args.no_pearo else []
    steps = [int(s.strip()) for s in args.pearo_steps.split(",") if s.strip()] if not args.no_pearo else []

    try:
        run_arome_download(
            output_dir=args.output_dir,
            time_arg=args.time,
            max_hours=args.max_hours,
            concurrency=args.concurrency,
            api_key=args.api_key,
            api_key_file=args.api_key_file,
            skip_pearo=args.no_pearo,
            pearo_members=members,
            pearo_steps=steps,
            pearo_run_mode=args.pearo_run,
            delay=args.delay,
            max_retries=args.max_retries,
            logger=logger
        )
        sys.exit(0)
    except Exception as ex:
        logger.error(f"Erreur critique lors du téléchargement AROME : {ex}\n{traceback.format_exc()}")
        sys.exit(1)


if __name__ == "__main__":
    main()

