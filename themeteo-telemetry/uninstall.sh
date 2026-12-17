#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script de Désinstallation : themeteo-telemetry
# ==============================================================================

set -e

echo "=============================================================================="
echo "🧹 THEMETEO — DÉSINSTALLATION DE THEMETEO-TELEMETRY"
echo "=============================================================================="

systemctl --user stop themeteo-telemetry.service 2>/dev/null || true
systemctl --user disable themeteo-telemetry.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/themeteo-telemetry.service"
systemctl --user daemon-reload 2>/dev/null || true

if [ -L "/usr/local/bin/themeteo-telemetry" ]; then
    sudo rm -f /usr/local/bin/themeteo-telemetry
fi

if [ -f "/etc/sudoers.d/themeteo-telemetry" ]; then
    sudo rm -f /etc/sudoers.d/themeteo-telemetry
fi

echo "✅ Service themeteo-telemetry désinstallé (telemetry.conf conservé)."
