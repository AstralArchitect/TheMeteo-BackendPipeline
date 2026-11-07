#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script de Lancement Silencieux du Démon en Arrière-Plan
# Applique strictement la priorité CPU minimale (nice 19) et I/O minimale (ionice Idle)
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

echo "=============================================================================="
echo "🌤️  THEMETEO — DÉMARRAGE DU DÉMON EN MODE SILENCIEUX / CHAMBRE"
echo "📁 Répertoire de travail : $DIR"
echo "🛡️ Priorités système     : nice -n 19 (CPU le plus bas) & ionice -c 3 (I/O Idle)"
echo "=============================================================================="

# Lancement sous basse priorité absolue (SCHED_IDLE, nice 19, ionice Idle)
if command -v chrt &> /dev/null; then
    exec chrt --idle 0 nice -n 19 ionice -c 3 python3 -m src.pipeline_daemon "$@"
else
    exec nice -n 19 ionice -c 3 python3 -m src.pipeline_daemon "$@"
fi

