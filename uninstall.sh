#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script Global de Désinstallation
# Arrête et supprime tous les composants TheMeteo du système :
# 1. TheMeteo backend (Service utilisateur du backend météorologique)
# 2. themeteo-rtcwake (Service utilisateur & permissions sudoers de veille)
# 3. frequencyconf    (Service système root & débridage CPU)
# 4. themeteo-telemetry (Service utilisateur de télémétrie)
# ==============================================================================

set -e

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

_UID="$(id -u)"
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$_UID" ]; then
    export XDG_RUNTIME_DIR="/run/user/$_UID"
fi
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/$_UID/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$_UID/bus"
fi

echo "=============================================================================="
echo "🧹 THEMETEO — DÉSINSTALLATION GLOBALE DES SERVICES"
echo "📁 Racine : $ROOT_DIR"
echo "=============================================================================="

# 1. Désinstallation du service backend météo (themeteo.service / .timer)
echo ""
echo "------------------------------------------------------------------------------"
echo "🌤️  1/4 Désinstallation de themeteo.service..."
echo "------------------------------------------------------------------------------"
systemctl --user stop themeteo.timer themeteo.service 2>/dev/null || true
systemctl --user disable themeteo.timer themeteo.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/themeteo.service" "$HOME/.config/systemd/user/themeteo.timer" \
    "$HOME/.config/systemd/user/default.target.wants/themeteo.service" \
    "$HOME/.config/systemd/user/timers.target.wants/themeteo.timer"
systemctl --user daemon-reload 2>/dev/null || true
systemctl --user reset-failed 2>/dev/null || true

# 2. Désinstallation du service de veille et réveil matériel (themeteo-rtcwake)
if [ -f "$ROOT_DIR/extensions/themeteo-rtcwake/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "🌙 2/4 Désinstallation de themeteo-rtcwake..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/extensions/themeteo-rtcwake/uninstall.sh"
elif [ -f "$ROOT_DIR/themeteo-rtcwake/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "🌙 2/4 Désinstallation de themeteo-rtcwake..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/themeteo-rtcwake/uninstall.sh"
else
    echo "⚠️  extensions/themeteo-rtcwake/uninstall.sh introuvable, tentative d'arrêt manuel..."
    systemctl --user stop themeteo-rtcwake.service 2>/dev/null || true
    systemctl --user disable themeteo-rtcwake.service 2>/dev/null || true
    rm -f "$HOME/.config/systemd/user/themeteo-rtcwake.service"
    sudo rm -f /usr/local/bin/themeteo-rtcwake /etc/sudoers.d/themeteo-rtcwake
    systemctl --user daemon-reload 2>/dev/null || true
fi

# 3. Désinstallation du service CPU (frequencyconf)
if [ -f "$ROOT_DIR/extensions/frequencyconf/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "⚡ 3/4 Désinstallation de frequencyconf..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/extensions/frequencyconf/uninstall.sh"
elif [ -f "$ROOT_DIR/frequencyconf/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "⚡ 3/4 Désinstallation de frequencyconf..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/frequencyconf/uninstall.sh"
else
    echo "⚠️  extensions/frequencyconf/uninstall.sh introuvable, tentative d'arrêt manuel..."
    sudo systemctl stop cpu-frequency.service 2>/dev/null || true
    sudo systemctl disable cpu-frequency.service 2>/dev/null || true
    sudo rm -f /etc/systemd/system/cpu-frequency.service /usr/local/bin/frequencyconf
    sudo systemctl daemon-reload 2>/dev/null || true
fi

# 4. Désinstallation de themeteo-telemetry
if [ -f "$ROOT_DIR/extensions/themeteo-telemetry/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "📡 4/4 Désinstallation de themeteo-telemetry..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/extensions/themeteo-telemetry/uninstall.sh"
elif [ -f "$ROOT_DIR/themeteo-telemetry/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "📡 4/4 Désinstallation de themeteo-telemetry..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/themeteo-telemetry/uninstall.sh"
fi

echo ""
echo "=============================================================================="
echo "✅ TOUS LES SERVICES THEMETEO ONT ÉTÉ DÉSINSTALLÉS AVEC SUCCÈS !"
echo "=============================================================================="
echo "Les dépôts de code et vos données ont été conservés intacts dans :"
echo "  $ROOT_DIR"
echo "Pour réinstaller ultérieurement à tout moment :"
echo "  python3 $ROOT_DIR/install.py"
echo "=============================================================================="
