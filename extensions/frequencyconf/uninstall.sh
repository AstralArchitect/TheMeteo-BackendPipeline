#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script de Désinstallation : frequencyconf
# Arrête le service système, supprime l'unité systemd et le lien CLI
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

echo "=============================================================================="
echo "⚡ DÉSINSTALLATION DU SERVICE CPU FREQUENCY (frequencyconf)"
echo "📁 Dossier : $DIR"
echo "=============================================================================="

# 1. Arrêt et désactivation du service systemd root
if systemctl is-active --quiet cpu-frequency.service 2>/dev/null; then
    echo "🛑 Arrêt de cpu-frequency.service (restauration automatique de la puissance stock)..."
    sudo systemctl stop cpu-frequency.service || true
else
    echo "ℹ️  cpu-frequency.service n'est pas actif."
fi

if systemctl is-enabled --quiet cpu-frequency.service 2>/dev/null; then
    echo "🔒 Désactivation de cpu-frequency.service..."
    sudo systemctl disable cpu-frequency.service || true
fi

# 2. Suppression de l'unité systemd
if [ -f "/etc/systemd/system/cpu-frequency.service" ]; then
    echo "🗑️ Suppression de /etc/systemd/system/cpu-frequency.service..."
    sudo rm -f /etc/systemd/system/cpu-frequency.service
    sudo systemctl daemon-reload
    sudo systemctl reset-failed 2>/dev/null || true
    echo "✓ Unité systemd supprimée et démon rechargé."
fi

# 3. Suppression du lien symbolique CLI
if [ -L "/usr/local/bin/frequencyconf" ] || [ -f "/usr/local/bin/frequencyconf" ]; then
    echo "🗑️ Suppression de /usr/local/bin/frequencyconf..."
    sudo rm -f /usr/local/bin/frequencyconf
    echo "✓ CLI frequencyconf supprimé."
fi

# 4. Nettoyage des fichiers d'état temporaires (isolé + legacy)
for f in \
    "$DIR/status.json" \
    "$DIR/override.json" \
    "/run/themeteo/freq/status.json" \
    "/run/themeteo/freq-override/override.json"; do
    if [ -f "$f" ]; then
        sudo rm -f "$f" 2>/dev/null || true
        echo "✓ Fichier nettoyé : $f"
    fi
done

echo "=============================================================================="
echo "✅ DÉSINSTALLATION DE FREQUENCYCONF TERMINÉE AVEC SUCCÈS !"
echo "=============================================================================="
