#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script de Désinstallation : TheMeteoBackend
# Arrête le service utilisateur themeteo.service et supprime l'unité systemd
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
USER_SYSTEMD_DIR="$HOME/.config/systemd/user"

echo "=============================================================================="
echo "🌤️  DÉSINSTALLATION DU SERVICE BACKEND (TheMeteoBackend)"
echo "📁 Dossier : $DIR"
echo "=============================================================================="

# 1. Arrêt et désactivation du service utilisateur
if systemctl --user is-active --quiet themeteo.service 2>/dev/null; then
    echo "🛑 Arrêt de themeteo.service..."
    systemctl --user stop themeteo.service || true
else
    echo "ℹ️  themeteo.service n'est pas actif."
fi

if systemctl --user is-enabled --quiet themeteo.service 2>/dev/null; then
    echo "🔒 Désactivation de themeteo.service..."
    systemctl --user disable themeteo.service || true
fi

# 2. Suppression de l'unité systemd utilisateur
if [ -f "$USER_SYSTEMD_DIR/themeteo.service" ]; then
    echo "🗑️ Suppression de $USER_SYSTEMD_DIR/themeteo.service..."
    rm -f "$USER_SYSTEMD_DIR/themeteo.service"
    systemctl --user daemon-reload
    systemctl --user reset-failed 2>/dev/null || true
    echo "✓ Unité utilisateur supprimée et démon rechargé."
fi

echo "=============================================================================="
echo "✅ DÉSINSTALLATION DE THEMETEOBACKEND TERMINÉE AVEC SUCCÈS !"
echo "=============================================================================="
