#!/bin/bash
set -euo pipefail

systemctl stop --user themeteo.service

# Exécution du pipeline dynamique découplé (Téléchargement séquentiel optimisé + Traitement réactif DAG)
exec python run_full_parse.py "$@"

systemctl start --user themeteo.service