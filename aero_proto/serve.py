#!/usr/bin/env python3
"""Serve TheMeteo Aero prototype web UI, REST API, and HTTP Range 206 binaries."""

import argparse
from pathlib import Path
import sys
import webbrowser

import uvicorn

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aero_proto.airports import download_and_build_airports
from aero_proto.constants import AIRPORTS_CACHE_NAME, DATA_DIR, PROF_BIN_NAME, SFC_BIN_NAME
from aero_proto.grib_stream import download_and_build_aviation_binaries


def main() -> None:
    parser = argparse.ArgumentParser(description="Lance le serveur web TheMeteo Aero Prototype.")
    parser.add_argument("--host", default="0.0.0.0", help="Adresse d'écoute (défaut: 0.0.0.0).")
    parser.add_argument("--port", type=int, default=8090, help="Port HTTP (défaut: 8090).")
    parser.add_argument("--no-browser", action="store_true", help="Ne pas ouvrir automatiquement le navigateur.")
    parser.add_argument(
        "--auto-download",
        action="store_true",
        help="Télécharger automatiquement AROME 48h et OurAirports si absents.",
    )
    args = parser.parse_args()

    if args.auto_download:
        if not (DATA_DIR / AIRPORTS_CACHE_NAME).exists():
            download_and_build_airports(out_dir=DATA_DIR)
        if not (DATA_DIR / SFC_BIN_NAME).exists() or not (DATA_DIR / PROF_BIN_NAME).exists():
            download_and_build_aviation_binaries(target_hours=48, out_dir=DATA_DIR)

    url = f"http://localhost:{args.port}"
    print(f"[TheMeteo Aero] Serveur prêt sur {url} (bind {args.host}:{args.port})")
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    uvicorn.run("aero_proto.server:app", host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
