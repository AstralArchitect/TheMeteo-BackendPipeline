#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script de Désinstallation : themeteo-telemetry
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_UID="$(id -u)"
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$_UID" ]; then
    export XDG_RUNTIME_DIR="/run/user/$_UID"
fi
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/$_UID/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$_UID/bus"
fi

echo "=============================================================================="
echo "🧹 THEMETEO — DÉSINSTALLATION DE THEMETEO-TELEMETRY"
echo "=============================================================================="

systemctl --user stop themeteo-telemetry.service 2>/dev/null || true
systemctl --user disable themeteo-telemetry.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/themeteo-telemetry.service" "$HOME/.config/systemd/user/default.target.wants/themeteo-telemetry.service"
systemctl --user daemon-reload 2>/dev/null || true
systemctl --user reset-failed 2>/dev/null || true

if [ -L "/usr/local/bin/themeteo-telemetry" ]; then
    sudo rm -f /usr/local/bin/themeteo-telemetry
fi

if [ -f "/etc/sudoers.d/themeteo-telemetry" ]; then
    sudo rm -f /etc/sudoers.d/themeteo-telemetry
fi

if [ -f "$DIR/status.json" ]; then
    rm -f "$DIR/status.json" 2>/dev/null || true
    echo "✓ Fichier d'état status.json nettoyé."
fi

echo "✅ Service themeteo-telemetry désinstallé (telemetry.conf conservé)."
