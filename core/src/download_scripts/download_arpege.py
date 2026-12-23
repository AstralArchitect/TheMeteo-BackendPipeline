#!/usr/bin/env python3
"""
Météo-France ARPEGE Europe 0.1° (EURAT01) Downloader — Open Data S3 OVH.
Télécharge uniquement les paquets déterministes SP1 et SP2 (zéro clé API, zéro quota).
"""

import argparse
import logging
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional, Tuple

import requests
from requests.adapters import HTTPAdapter

S3_BASE_URL = "https://meteofrance-pnt.s3.rbx.io.cloud.ovh.net/pnt"
DATA_GOUV_ARPEGE_URL = "https://www.data.gouv.fr/api/1/datasets/paquets-arpege-resolution-0-1deg/"

ARPEGE_TIME_BLOCKS: List[Tuple[str, int, int]] = [
    ("000H012H", 0, 12),
    ("013H024H", 13, 24),
    ("025H036H", 25, 36),
    ("037H048H", 37, 48),
    ("049H060H", 49, 60),
]

ARPEGE_PACKAGES: List[str] = ["SP1", "SP2"]

_GLOBAL_SESSION: Optional[requests.Session] = None
_SESSION_LOCK = threading.Lock()


def get_http_session() -> requests.Session:
    """Retourne une session HTTP persistante réutilisant les connexions TCP (Keep-Alive)."""
    global _GLOBAL_SESSION
    with _SESSION_LOCK:
        if _GLOBAL_SESSION is None:
            sess = requests.Session()
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16, max_retries=0)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            _GLOBAL_SESSION = sess
        return _GLOBAL_SESSION


def required_block_for_run_hour(run_hour: int) -> str:
    """Dernier bloc 12h requis pour couvrir +59h UTC avec désaccumulation anticipative (60 - run_hour)."""
    max_step = max(1, 60 - int(run_hour))
    for label, start_h, end_h in ARPEGE_TIME_BLOCKS:
        if start_h <= max_step <= end_h:
            return label
    return "049H060H"


def get_arpege_s3_url(run_iso: str, pkg: str, block: str) -> str:
    return f"{S3_BASE_URL}/{run_iso}/arpege/01/{pkg}/arpege__01__{pkg}__{block}__{run_iso}.grib2"


def _head_status(session: requests.Session, url: str, retries: int = 3, timeout: float = 6.0) -> Optional[int]:
    for attempt in range(retries):
        try:
            resp = session.head(url, timeout=timeout)
            return resp.status_code
        except Exception:
            if attempt < retries - 1:
                time.sleep(0.5 * (attempt + 1))
    return None


def detect_latest_arpege_s3_run(logger: Optional[logging.Logger] = None) -> Tuple[str, List[str]]:
    """
    Détecte le dernier run ARPEGE 0.1° (00z, 06z, 12z, 18z) 100% complet sur S3 OVH.
    Vérifie SP1 et SP2 sur 000H012H ainsi que sur le dernier bloc requis (037H048H ou 049H060H).
    """
    session = get_http_session()
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    candidates = set()
    try:
        resp = session.get(DATA_GOUV_ARPEGE_URL, timeout=10)
        if resp.status_code == 200:
            payload = resp.json()
            for res in payload.get("resources", []):
                text = f"{res.get('url', '')} {res.get('title', '')}"
                for m in re.findall(r"(\d{4}-\d{2}-\d{2}T(?:00|06|12|18):00:00Z)", text):
                    candidates.add(m)
    except Exception as exc:
        if logger:
            logger.debug(f"API data.gouv.fr ARPEGE indisponible ({exc}), repli direct S3.")

    for days_back in range(2):
        d = now - timedelta(days=days_back)
        for hour in (18, 12, 6, 0):
            cand = datetime(d.year, d.month, d.day, hour, 0, 0)
            if cand <= now + timedelta(hours=1):
                candidates.add(cand.strftime("%Y-%m-%dT%H:00:00Z"))

    sorted_candidates = sorted(candidates, reverse=True)
    complete_runs: List[str] = []

    for run_iso in sorted_candidates:
        try:
            run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
        end_block = required_block_for_run_hour(run_dt.hour)
        all_ok = True
        for pkg in ARPEGE_PACKAGES:
            for blk in ("000H012H", end_block):
                url = get_arpege_s3_url(run_iso, pkg, blk)
                if _head_status(session, url, retries=2, timeout=6.0) != 200:
                    all_ok = False
                    break
            if not all_ok:
                break
        if all_ok:
            complete_runs.append(run_iso)
            if logger:
                logger.info(f"ARPEGE 0.1° run complet confirmé : {run_iso} (000H012H..{end_block})")
            break

    if not complete_runs:
        raise RuntimeError("Aucun run ARPEGE 0.1° complet détecté sur le S3 OVH.")

    return complete_runs[0], sorted(complete_runs + [r for r in sorted_candidates if r not in complete_runs])


def _download_one_file(
    url: str,
    dest_path: Path,
    stop_event: Optional[threading.Event] = None,
    max_retries: int = 3,
    logger: Optional[logging.Logger] = None,
) -> Tuple[Path, int]:
    session = get_http_session()
    tmp_path = dest_path.with_name(f".{dest_path.name}.tmp.{threading.get_ident()}")

    for attempt in range(max_retries):
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Téléchargement ARPEGE annulé.")
        try:
            with session.get(url, stream=True, timeout=(10, 120)) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code} pour {url}")
                expected_len = int(resp.headers.get("Content-Length", "0") or 0)

                if dest_path.exists() and expected_len > 0 and dest_path.stat().st_size == expected_len:
                    return dest_path, expected_len

                written = 0
                with open(tmp_path, "wb") as f_out:
                    for chunk in resp.iter_content(chunk_size=1024 * 1024):
                        if stop_event is not None and stop_event.is_set():
                            raise InterruptedError("Téléchargement ARPEGE annulé.")
                        if chunk:
                            f_out.write(chunk)
                            written += len(chunk)

                if expected_len > 0 and written != expected_len:
                    raise IOError(f"Taille incomplète ({written} != {expected_len}) pour {dest_path.name}")
                if written < 1024:
                    raise IOError(f"Fichier trop petit ({written} octets) pour {dest_path.name}")

                tmp_path.replace(dest_path)
                if logger:
                    logger.info(f"Téléchargé {dest_path.name} ({written / (1024 * 1024):.1f} Mo)")
                return dest_path, written
        except InterruptedError:
            tmp_path.unlink(missing_ok=True)
            raise
        except Exception as exc:
            tmp_path.unlink(missing_ok=True)
            if attempt >= max_retries - 1:
                raise RuntimeError(f"Échec téléchargement {url} : {exc}") from exc
            time.sleep(1.5 * (attempt + 1))

    raise RuntimeError(f"Échec téléchargement {url}")


def download_arpege_deterministic(
    output_dir: str,
    target_run: Optional[str] = None,
    max_hours: Optional[int] = None,
    concurrency: int = 8,
    stop_event: Optional[threading.Event] = None,
    logger: Optional[logging.Logger] = None,
) -> List[Path]:
    """
    Télécharge en parallèle les paquets ARPEGE 0.1° SP1 + SP2 nécessaires pour couvrir [0 .. max_hours].
    Par défaut max_hours = 60 - run_hour (4 blocs pour 12z/18z, 5 blocs pour 00z/06z).
    """
    if target_run is None:
        target_run, _ = detect_latest_arpege_s3_run(logger=logger)

    run_iso = str(target_run).replace(".", ":")
    run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ")
    eff_max_hours = int(max_hours) if max_hours is not None else max(1, 60 - run_dt.hour)

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    selected_blocks = [
        (lbl, start_h, end_h)
        for lbl, start_h, end_h in ARPEGE_TIME_BLOCKS
        if start_h <= eff_max_hours
    ]
    if not selected_blocks:
        selected_blocks = [ARPEGE_TIME_BLOCKS[0]]

    jobs: List[Tuple[str, Path]] = []
    for pkg in ARPEGE_PACKAGES:
        for lbl, _, _ in selected_blocks:
            url = get_arpege_s3_url(run_iso, pkg, lbl)
            fname = f"arpege__01__{pkg}__{lbl}__{run_iso}.grib2"
            jobs.append((url, out_dir / fname))

    t0 = time.time()
    downloaded: List[Path] = []
    total_bytes = 0
    max_workers = max(1, min(int(concurrency), len(jobs)))

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [
            pool.submit(_download_one_file, url, dst, stop_event, 3, logger)
            for url, dst in jobs
        ]
        for fut in as_completed(futures):
            path, nbytes = fut.result()
            downloaded.append(path)
            total_bytes += nbytes

    downloaded.sort(key=lambda p: p.name)
    dt = max(0.01, time.time() - t0)
    print(
        f"✓ [ARPEGE 0.1°] {len(downloaded)} paquets ({total_bytes / (1024 * 1024):.1f} Mo) "
        f"téléchargés en {dt:.1f}s ({(total_bytes / (1024 * 1024)) / dt:.1f} Mo/s) — Run {run_iso}",
        flush=True,
    )
    return downloaded


def main():
    parser = argparse.ArgumentParser(description="Téléchargement ARPEGE Europe 0.1° (SP1 + SP2) depuis OVH S3")
    parser.add_argument("--output-dir", type=str, default="/tmp/themeteo_ram/arpege/raw")
    parser.add_argument("--run", type=str, default=None, help="Run ISO 8601 (ex: 2026-12-22T06:00:00Z)")
    parser.add_argument("--max-hours", type=int, default=None)
    parser.add_argument("--concurrency", type=int, default=8)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(message)s", stream=sys.stderr)
    download_arpege_deterministic(
        output_dir=args.output_dir,
        target_run=args.run,
        max_hours=args.max_hours,
        concurrency=args.concurrency,
        logger=logging.getLogger("arpege_downloader"),
    )


if __name__ == "__main__":
    main()
