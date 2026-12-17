#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script d'Update & Déploiement : themeteo-telemetry
# Installe le CLI, initialise telemetry.conf si absent, déploie le service user
# ==============================================================================

set -e

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$DIR"

echo "=============================================================================="
echo "📡 THEMETEO — MISE À JOUR DU SERVICE TELEMETRY (themeteo-telemetry)"
echo "📁 Dossier source : $DIR"
echo "=============================================================================="

# 1. Rendre exécutables les scripts Python
chmod +x "$DIR/telemetry_daemon.py" "$DIR/command_executor.py" "$DIR/themeteo-telemetry"

# 2. Initialiser telemetry.conf depuis l'exemple si absent
if [ ! -f "$DIR/telemetry.conf" ] && [ -f "$DIR/telemetry.conf.example" ]; then
    cp "$DIR/telemetry.conf.example" "$DIR/telemetry.conf"
    chmod 600 "$DIR/telemetry.conf"
    echo "⚙️  Fichier telemetry.conf créé (pensez à renseigner api_url et ingest_api_token)."
fi

# 3. Lien symbolique CLI dans /usr/local/bin
if [ -d "/usr/local/bin" ]; then
    sudo ln -sf "$DIR/themeteo-telemetry" /usr/local/bin/themeteo-telemetry
    echo "✓ CLI 'themeteo-telemetry' synchronisé dans /usr/local/bin/themeteo-telemetry"
fi

# 3b. Règle sudoers sécurisée (validée via visudo -cf) pour reboot & restart cpu-frequency
SUDOERS_FILE="/etc/sudoers.d/themeteo-telemetry"
TMP_SUDOERS="$(mktemp /tmp/themeteo-telemetry-sudoers.XXXXXX)"
echo "$USER ALL=(ALL) NOPASSWD: /usr/bin/systemctl reboot, /bin/systemctl reboot, /usr/sbin/reboot, /sbin/reboot, /usr/bin/systemctl restart cpu-frequency.service" > "$TMP_SUDOERS"
if sudo visudo -cf "$TMP_SUDOERS" >/dev/null 2>&1; then
    sudo install -m 0440 -o root -g root "$TMP_SUDOERS" "$SUDOERS_FILE"
    echo "✓ Règle sudoers validée et installée dans $SUDOERS_FILE"
else
    echo "⚠️  Échec validation visudo : règle sudoers non installée."
fi
rm -f "$TMP_SUDOERS"

# 3c. Activation du linger systemd (autonomie headless au boot)
if command -v loginctl >/dev/null 2>&1; then
    sudo loginctl enable-linger "$USER" 2>/dev/null || true
    echo "✓ Linger systemd activé pour $USER."
fi

# 4. Déploiement de l'unité systemd utilisateur
USER_SYSTEMD_DIR="$HOME/.config/systemd/user"
mkdir -p "$USER_SYSTEMD_DIR"

echo "⚙️  Synchronisation de themeteo-telemetry.service vers $USER_SYSTEMD_DIR..."
cp "$DIR/themeteo-telemetry.service" "$USER_SYSTEMD_DIR/themeteo-telemetry.service"

# 5. Rechargement et démarrage du service
systemctl --user daemon-reload
echo "🚀 Redémarrage de themeteo-telemetry.service..."
systemctl --user enable themeteo-telemetry.service --quiet
systemctl --user restart themeteo-telemetry.service

echo "=============================================================================="
echo "✅ SERVICE THEMETEO-TELEMETRY DÉPLOYÉ AVEC SUCCÈS !"
echo "=============================================================================="
systemctl --user status themeteo-telemetry.service --no-pager -n 5 || true
