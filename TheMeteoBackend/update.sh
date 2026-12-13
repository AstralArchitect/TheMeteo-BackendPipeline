#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script d'Update & Déploiement : TheMeteoBackend
# Met à jour le service utilisateur systemd, recharge la config et redémarre
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "=============================================================================="
echo "🌤️  THEMETEO — MISE À JOUR DU SERVICE BACKEND (TheMeteoBackend)"
echo "📁 Dossier source : $DIR"
echo "=============================================================================="

# 1. Rendre exécutables tous les scripts & compiler le cœur C
chmod +x "$DIR/scripts/"*.sh "$DIR/run_full_parse.sh" 2>/dev/null || true
if [ -d "$DIR/c_core" ]; then
    echo "⚙️ Compilation de libthemeteo.so (c_core)..."
    make -C "$DIR/c_core"
fi

# 2. Déploiement de l'unité systemd utilisateur
USER_SYSTEMD_DIR="$HOME/.config/systemd/user"
mkdir -p "$USER_SYSTEMD_DIR"

echo "⚙️ Synchronisation de themeteo.service vers $USER_SYSTEMD_DIR..."
cp "$DIR/scripts/themeteo.service" "$USER_SYSTEMD_DIR/themeteo.service"

# 3. Rechargement du démon systemd utilisateur
systemctl --user daemon-reload

# 4. Activation et redémarrage du service
echo "🚀 Redémarrage de themeteo.service..."
systemctl --user enable themeteo.service --quiet
systemctl --user restart themeteo.service

echo "=============================================================================="
echo "✅ SERVICE THEMETEO MIS À JOUR AVEC SUCCÈS !"
echo "=============================================================================="
systemctl --user status themeteo.service --no-pager -n 5 || true
