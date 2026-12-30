#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script de Désinstallation : themeteo-rtcwake
# Arrête le service utilisateur, supprime l'unité, le lien CLI et la règle sudoers
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_SYSTEMD_DIR="$HOME/.config/systemd/user"
SUDOERS_FILE="/etc/sudoers.d/themeteo-rtcwake"

_UID="$(id -u)"
if [ -z "${XDG_RUNTIME_DIR:-}" ] && [ -d "/run/user/$_UID" ]; then
    export XDG_RUNTIME_DIR="/run/user/$_UID"
fi
if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ] && [ -S "/run/user/$_UID/bus" ]; then
    export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$_UID/bus"
fi

echo "=============================================================================="
echo "🌙 DÉSINSTALLATION DU SERVICE RTCWAKE (themeteo-rtcwake)"
echo "📁 Dossier : $DIR"
echo "=============================================================================="

# 1. Arrêt et désactivation du service système (isolé) et utilisateur (legacy)
if systemctl is-active --quiet themeteo-rtcwake.service 2>/dev/null; then
    echo "🛑 Arrêt du service système themeteo-rtcwake.service..."
    sudo systemctl stop themeteo-rtcwake.service || true
fi
if systemctl is-enabled --quiet themeteo-rtcwake.service 2>/dev/null; then
    sudo systemctl disable themeteo-rtcwake.service || true
fi
if [ -f "/etc/systemd/system/themeteo-rtcwake.service" ]; then
    sudo rm -f /etc/systemd/system/themeteo-rtcwake.service
    sudo systemctl daemon-reload 2>/dev/null || true
    echo "✓ Unité système supprimée."
fi

if systemctl --user is-active --quiet themeteo-rtcwake.service 2>/dev/null; then
    echo "🛑 Arrêt de themeteo-rtcwake.service (user legacy)..."
    systemctl --user stop themeteo-rtcwake.service || true
fi
if systemctl --user is-enabled --quiet themeteo-rtcwake.service 2>/dev/null; then
    systemctl --user disable themeteo-rtcwake.service || true
fi

# 2. Suppression de l'unité systemd utilisateur legacy et liens orphelins
if [ -f "$USER_SYSTEMD_DIR/themeteo-rtcwake.service" ] || [ -L "$USER_SYSTEMD_DIR/default.target.wants/themeteo-rtcwake.service" ]; then
    echo "🗑️ Suppression de $USER_SYSTEMD_DIR/themeteo-rtcwake.service..."
    rm -f "$USER_SYSTEMD_DIR/themeteo-rtcwake.service" "$USER_SYSTEMD_DIR/default.target.wants/themeteo-rtcwake.service"
    systemctl --user daemon-reload 2>/dev/null || true
    echo "✓ Unité utilisateur supprimée et démon rechargé."
fi
systemctl --user reset-failed 2>/dev/null || true

# 3. Suppression du lien symbolique CLI
if [ -L "/usr/local/bin/themeteo-rtcwake" ] || [ -f "/usr/local/bin/themeteo-rtcwake" ]; then
    echo "🗑️ Suppression de /usr/local/bin/themeteo-rtcwake..."
    sudo rm -f /usr/local/bin/themeteo-rtcwake
    echo "✓ CLI themeteo-rtcwake supprimé."
fi

# 4. Suppression de la règle sudoers legacy
if [ -f "$SUDOERS_FILE" ]; then
    echo "🗑️ Suppression de la règle sudoers $SUDOERS_FILE..."
    sudo rm -f "$SUDOERS_FILE"
    echo "✓ Règle sudoers supprimée."
fi

# 5. Nettoyage des fichiers d'état (isolé + legacy)
for f in "$DIR/status.json" "/run/themeteo/rtcwake/status.json"; do
    if [ -f "$f" ]; then
        sudo rm -f "$f" 2>/dev/null || rm -f "$f" 2>/dev/null || true
        echo "✓ Fichier d'état nettoyé : $f"
    fi
done

echo "=============================================================================="
echo "✅ DÉSINSTALLATION DE THEMETEO-RTCWAKE TERMINÉE AVEC SUCCÈS !"
echo "=============================================================================="
