#!/usr/bin/env python3
"""
TheMeteo — Serveur Web Local pour le Globe Terrestre Interactif 3D.
Lance un serveur HTTP léger et ouvre l'interface dans le navigateur par défaut.
"""

import os
import sys
import argparse
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

DIR = Path(__file__).resolve().parent

class CustomHandler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(DIR), **kwargs)

    def end_headers(self):
        # En-têtes pour éviter la mise en cache pendant le développement
        self.send_header('Cache-Control', 'no-cache, no-store, must-revalidate')
        self.send_header('Access-Control-Allow-Origin', '*')
        super().end_headers()

    def log_message(self, format, *args):
        # Filtre les logs verbeux
        if "200" not in args[1]:
            super().log_message(format, *args)


def run_server(port: int = 8085, open_browser: bool = True):
    server_address = ('', port)
    httpd = HTTPServer(server_address, CustomHandler)
    url = f"http://localhost:{port}"
    print(f"🌍 ========================================================")
    print(f"🌍 TheMeteo — Globe Terrestre 3D Interactif en Ligne")
    print(f"🌍 URL locale : {url}")
    print(f"🌍 Appuyez sur Ctrl+C pour arrêter le serveur.")
    print(f"🌍 ========================================================")

    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nArrêt du serveur web.")
        httpd.server_close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description="Serveur web local pour TheMeteo Globe 3D")
    parser.add_argument('--port', type=int, default=8085, help="Port HTTP (défaut: 8085)")
    parser.add_argument('--no-browser', action='store_true', help="Ne pas ouvrir automatiquement le navigateur")
    args = parser.parse_args()

    run_server(port=args.port, open_browser=not args.no_browser)

