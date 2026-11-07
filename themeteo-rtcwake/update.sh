#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script d'Update & Déploiement : themeteo-rtcwake
# Configure la règle sudoers pour rtcwake, déploie le service user et redémarre
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "=============================================================================="
echo "🌙 THEMETEO — MISE À JOUR DU SERVICE RTCWAKE (themeteo-rtcwake)"
echo "📁 Dossier source : $DIR"
echo "=============================================================================="

# 1. Rendre exécutables les scripts du dossier
chmod +x "$DIR/rtcwake_daemon.py" "$DIR/themeteo-rtcwake"

# 2. Lien symbolique vers le CLI pour accès terminal universel
if [ -d "/usr/local/bin" ]; then
    sudo ln -sf "$DIR/themeteo-rtcwake" /usr/local/bin/themeteo-rtcwake
    echo "✓ CLI 'themeteo-rtcwake' synchronisé dans /usr/local/bin/themeteo-rtcwake"
fi

# 3. Configuration de la règle sudoers pour rtcwake sans mot de passe
SUDOERS_FILE="/etc/sudoers.d/themeteo-rtcwake"
if [ ! -f "$SUDOERS_FILE" ]; then
    echo "⚙️ Configuration de la permission rtcwake sans mot de passe dans $SUDOERS_FILE..."
    echo "$USER ALL=(ALL) NOPASSWD: /usr/sbin/rtcwake, /usr/bin/rtcwake" | sudo tee "$SUDOERS_FILE" > /dev/null
    sudo chmod 0440 "$SUDOERS_FILE"
    echo "✓ Règle sudoers configurée avec succès."
fi

# 3b. Activation du linger systemd (indispensable sur un serveur dédié sans session graphique ouverte)
if command -v loginctl >/dev/null 2>&1; then
    sudo loginctl enable-linger "$USER" 2>/dev/null || true
    echo "✓ Linger systemd activé pour $USER (autonomie serveur headless au boot)."
fi

# 4. Déploiement de l'unité systemd utilisateur
USER_SYSTEMD_DIR="$HOME/.config/systemd/user"
mkdir -p "$USER_SYSTEMD_DIR"

echo "⚙️ Synchronisation de themeteo-rtcwake.service vers $USER_SYSTEMD_DIR..."
cp "$DIR/themeteo-rtcwake.service" "$USER_SYSTEMD_DIR/themeteo-rtcwake.service"

# 5. Rechargement et démarrage du service
systemctl --user daemon-reload
echo "🚀 Redémarrage de themeteo-rtcwake.service..."
systemctl --user enable themeteo-rtcwake.service --quiet
systemctl --user restart themeteo-rtcwake.service

echo "=============================================================================="
echo "✅ SERVICE THEMETEO-RTCWAKE DÉPLOYÉ AVEC SUCCÈS !"
echo "=============================================================================="
systemctl --user status themeteo-rtcwake.service --no-pager -n 5 || true
