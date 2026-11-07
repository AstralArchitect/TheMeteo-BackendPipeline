#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script d'Update & Déploiement : frequencyconf
# Déploie le service système, configure le CLI et redémarre le daemon
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "=============================================================================="
echo "⚡ THEMETEO — MISE À JOUR DU SERVICE CPU FREQUENCY (frequencyconf)"
echo "📁 Dossier source : $DIR"
echo "=============================================================================="

# 1. Rendre exécutables les scripts du dossier
chmod +x "$DIR/cpu_freq_daemon.py" "$DIR/frequencyconf"

# 2. Lien symbolique vers le CLI pour l'accès terminal universel
if [ -d "/usr/local/bin" ]; then
    sudo ln -sf "$DIR/frequencyconf" /usr/local/bin/frequencyconf
    echo "✓ CLI 'frequencyconf' synchronisé dans /usr/local/bin/frequencyconf"
fi

# 3. Déploiement du service systemd root
echo "⚙️ Installation de l'unité systemd dans /etc/systemd/system/..."
sudo cp "$DIR/cpu-frequency.service" /etc/systemd/system/cpu-frequency.service
sudo systemctl daemon-reload

# 4. Activation et redémarrage du service
echo "🚀 Redémarrage de cpu-frequency.service..."
sudo systemctl enable cpu-frequency.service --quiet
sudo systemctl restart cpu-frequency.service

echo "=============================================================================="
echo "✅ SERVICE CPU-FREQUENCY MIS À JOUR AVEC SUCCÈS !"
echo "=============================================================================="
sudo systemctl status cpu-frequency.service --no-pager -n 5 || true
