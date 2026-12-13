#!/bin/bash
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

for arg in "$@"; do
    if [ "$arg" = "-h" ] || [ "$arg" = "--help" ]; then
        exec python run_full_parse.py "$@"
    fi
done

WAS_ACTIVE=0
if systemctl is-active --quiet --user themeteo.service 2>/dev/null; then
    WAS_ACTIVE=1
    systemctl stop --user themeteo.service 2>/dev/null || true
fi

cleanup() {
    if [ "$WAS_ACTIVE" -eq 1 ]; then
        systemctl start --user themeteo.service 2>/dev/null || true
    fi
}
trap cleanup EXIT

# Exécution du pipeline unifié (AROME + IFS 0.1° C core / downscale 0.25° + AIFS standalone + splice Étendu)
python run_full_parse.py "$@"
