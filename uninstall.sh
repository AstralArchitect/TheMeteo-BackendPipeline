#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script Global de Désinstallation
# Arrête et supprime tous les composants TheMeteo du système :
# 1. Unités système isolées (themeteo, cpu-frequency, rtcwake, telemetry, updater)
# 2. Règles Polkit, tmpfiles.d, udev, liens /usr/local/bin et code lecture seule
# 3. Anciennes unités systemd --user (bridge idle & installations legacy)
# 4. Anciennes règles sudoers (themeteo-rtcwake, themeteo-telemetry)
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

SUDO="sudo"
if [ "$_UID" -eq 0 ]; then
    SUDO=""
fi

echo "=============================================================================="
echo "🧹 THEMETEO — DÉSINSTALLATION GLOBALE DES SERVICES"
echo "📁 Racine : $ROOT_DIR"
echo "=============================================================================="

# 1. Nettoyage des services système isolés (architecture multi-utilisateurs)
echo ""
echo "------------------------------------------------------------------------------"
echo "🛡️  1/5 Désinstallation des services système isolés (si présents)..."
echo "------------------------------------------------------------------------------"
ISO_UNITS="themeteo.timer themeteo.service cpu-frequency.service themeteo-rtcwake.service themeteo-telemetry.service themeteo-updater.service"
for unit in $ISO_UNITS; do
    $SUDO systemctl disable --now "$unit" 2>/dev/null || true
    $SUDO rm -f "/etc/systemd/system/$unit"
done
$SUDO rm -f \
    /etc/polkit-1/rules.d/50-themeteo.rules \
    /etc/tmpfiles.d/themeteo.conf \
    /etc/udev/rules.d/90-themeteo-power.rules \
    /usr/local/bin/themeteoctl \
    /usr/local/bin/themeteo-telemetry \
    /etc/sudoers.d/themeteo-rtcwake \
    /etc/sudoers.d/themeteo-telemetry
$SUDO rm -rf /usr/local/lib/themeteo
$SUDO systemctl daemon-reload 2>/dev/null || true
$SUDO systemctl reset-failed 2>/dev/null || true
if command -v udevadm >/dev/null 2>&1; then
    $SUDO udevadm control --reload-rules 2>/dev/null || true
fi

# 2. Désinstallation du service backend météo legacy (systemd --user) et du bridge idle
echo ""
echo "------------------------------------------------------------------------------"
echo "🌤️  2/5 Désinstallation de themeteo.service (systemd --user) & bridge idle..."
echo "------------------------------------------------------------------------------"
systemctl --user stop themeteo.timer themeteo.service themeteo-desktop-idle.service 2>/dev/null || true
systemctl --user disable themeteo.timer themeteo.service themeteo-desktop-idle.service 2>/dev/null || true
rm -f "$HOME/.config/systemd/user/themeteo.service" "$HOME/.config/systemd/user/themeteo.timer" \
    "$HOME/.config/systemd/user/themeteo-desktop-idle.service" \
    "$HOME/.config/systemd/user/default.target.wants/themeteo.service" \
    "$HOME/.config/systemd/user/default.target.wants/themeteo-desktop-idle.service" \
    "$HOME/.config/systemd/user/timers.target.wants/themeteo.timer"
systemctl --user daemon-reload 2>/dev/null || true
systemctl --user reset-failed 2>/dev/null || true

# 3. Désinstallation du service de veille et réveil matériel (themeteo-rtcwake)
if [ -f "$ROOT_DIR/extensions/themeteo-rtcwake/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "🌙 3/5 Désinstallation de themeteo-rtcwake..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/extensions/themeteo-rtcwake/uninstall.sh"
elif [ -f "$ROOT_DIR/themeteo-rtcwake/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "🌙 3/5 Désinstallation de themeteo-rtcwake..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/themeteo-rtcwake/uninstall.sh"
else
    echo "⚠️  extensions/themeteo-rtcwake/uninstall.sh introuvable, tentative d'arrêt manuel..."
    systemctl --user stop themeteo-rtcwake.service 2>/dev/null || true
    systemctl --user disable themeteo-rtcwake.service 2>/dev/null || true
    rm -f "$HOME/.config/systemd/user/themeteo-rtcwake.service"
    $SUDO rm -f /usr/local/bin/themeteo-rtcwake /etc/sudoers.d/themeteo-rtcwake
    systemctl --user daemon-reload 2>/dev/null || true
fi

# 4. Désinstallation du service CPU (frequencyconf)
if [ -f "$ROOT_DIR/extensions/frequencyconf/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "⚡ 4/5 Désinstallation de frequencyconf..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/extensions/frequencyconf/uninstall.sh"
elif [ -f "$ROOT_DIR/frequencyconf/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "⚡ 4/5 Désinstallation de frequencyconf..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/frequencyconf/uninstall.sh"
else
    echo "⚠️  extensions/frequencyconf/uninstall.sh introuvable, tentative d'arrêt manuel..."
    $SUDO systemctl stop cpu-frequency.service 2>/dev/null || true
    $SUDO systemctl disable cpu-frequency.service 2>/dev/null || true
    $SUDO rm -f /etc/systemd/system/cpu-frequency.service /usr/local/bin/frequencyconf
    $SUDO systemctl daemon-reload 2>/dev/null || true
fi

# 5. Désinstallation de themeteo-telemetry
if [ -f "$ROOT_DIR/extensions/themeteo-telemetry/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "📡 5/5 Désinstallation de themeteo-telemetry..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/extensions/themeteo-telemetry/uninstall.sh"
elif [ -f "$ROOT_DIR/themeteo-telemetry/uninstall.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "📡 5/5 Désinstallation de themeteo-telemetry..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/themeteo-telemetry/uninstall.sh"
fi

echo ""
echo "=============================================================================="
echo "✅ TOUS LES SERVICES THEMETEO ONT ÉTÉ DÉSINSTALLÉS AVEC SUCCÈS !"
echo "=============================================================================="
echo "Les dépôts de code et vos données ont été conservés intacts dans :"
echo "  $ROOT_DIR"
echo "Pour une installation isolée, /etc/themeteo et /var/lib/themeteo ainsi que les"
echo "comptes système dédiés ont été conservés (supprimez-les avec"
echo "'themeteoctl uninstall --purge' avant ce script si vous souhaitez tout effacer)."
echo "Pour réinstaller ultérieurement à tout moment :"
echo "  python3 $ROOT_DIR/install.py"
echo "=============================================================================="
