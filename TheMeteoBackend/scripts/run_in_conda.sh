#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Wrapper Conda Automatique pour le Démon
# Active l'environnement conda 'weather' et lance le démon sous basse priorité
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$DIR"

# 1. Recherche du binaire Python direct de l'environnement 'weather'
PYTHON_BIN=""
for candidate in \
    "$CONDA_PREFIX/bin/python" \
    "$HOME/miniconda3/envs/weather/bin/python" \
    "$HOME/anaconda3/envs/weather/bin/python" \
    "$HOME/.conda/envs/weather/bin/python" \
    "/opt/conda/envs/weather/bin/python" \
    "$(which python3 2>/dev/null || true)"; do
    if [ -x "$candidate" ] && "$candidate" -c "import eccodes, xarray" 2>/dev/null; then
        PYTHON_BIN="$candidate"
        break
    fi
done

# 2. Si le binaire direct est trouvé, on l'utilise directement (zéro overhead)
if [ -n "$PYTHON_BIN" ]; then
    if command -v chrt &> /dev/null; then
        exec chrt --idle 0 nice -n 19 ionice -c 3 "$PYTHON_BIN" -m src.pipeline_daemon "$@"
    else
        exec nice -n 19 ionice -c 3 "$PYTHON_BIN" -m src.pipeline_daemon "$@"
    fi
fi

# 3. Fallback : initialisation via hook conda
if [ -f "$HOME/miniconda3/etc/profile.d/conda.sh" ]; then
    source "$HOME/miniconda3/etc/profile.d/conda.sh"
elif [ -f "$HOME/anaconda3/etc/profile.d/conda.sh" ]; then
    source "$HOME/anaconda3/etc/profile.d/conda.sh"
elif [ -f "/opt/conda/etc/profile.d/conda.sh" ]; then
    source "/opt/conda/etc/profile.d/conda.sh"
elif [ -f "$HOME/.conda/etc/profile.d/conda.sh" ]; then
    source "$HOME/.conda/etc/profile.d/conda.sh"
elif command -v conda &> /dev/null; then
    eval "$(conda shell.bash hook)"
fi

if command -v conda &> /dev/null; then
    conda activate weather 2>/dev/null || true
fi

if command -v chrt &> /dev/null; then
    exec chrt --idle 0 nice -n 19 ionice -c 3 python3 -m src.pipeline_daemon "$@"
else
    exec nice -n 19 ionice -c 3 python3 -m src.pipeline_daemon "$@"
fi

