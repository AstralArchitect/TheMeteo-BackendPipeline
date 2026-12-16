#!/usr/bin/env bash
# ==============================================================================
# TheMeteo — Script Global d'Installation & Mise à Jour
# Déploie l'ensemble des composants TheMeteo :
# 1. frequencyconf   (Service système root de régulation de puissance CPU)
# 2. themeteo-rtcwake (Service utilisateur & alarme matérielle de mise en veille)
# 3. TheMeteoBackend  (Service utilisateur du backend météorologique)
# ==============================================================================

set -e

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT_DIR"

echo "=============================================================================="
echo "🌦️  THEMETEO — INSTALLATION & MISE À JOUR GLOBALE"
echo "📁 Racine : $ROOT_DIR"
echo "=============================================================================="

# 1. Rendre exécutables tous les scripts
echo "⚙️  Rendre exécutables tous les scripts..."
chmod +x "$ROOT_DIR/"*.sh 2>/dev/null || true
[ -d "$ROOT_DIR/TheMeteoBackend" ] && chmod +x "$ROOT_DIR/TheMeteoBackend/update.sh" "$ROOT_DIR/TheMeteoBackend/scripts/"*.sh 2>/dev/null || true
[ -d "$ROOT_DIR/frequencyconf" ] && chmod +x "$ROOT_DIR/frequencyconf/update.sh" "$ROOT_DIR/frequencyconf/cpu_freq_daemon.py" "$ROOT_DIR/frequencyconf/frequencyconf" 2>/dev/null || true
[ -d "$ROOT_DIR/themeteo-rtcwake" ] && chmod +x "$ROOT_DIR/themeteo-rtcwake/update.sh" "$ROOT_DIR/themeteo-rtcwake/rtcwake_daemon.py" "$ROOT_DIR/themeteo-rtcwake/themeteo-rtcwake" 2>/dev/null || true
[ -d "$ROOT_DIR/themeteo-telemetry" ] && chmod +x "$ROOT_DIR/themeteo-telemetry/update.sh" "$ROOT_DIR/themeteo-telemetry/uninstall.sh" "$ROOT_DIR/themeteo-telemetry/telemetry_daemon.py" "$ROOT_DIR/themeteo-telemetry/themeteo-telemetry" 2>/dev/null || true

# 2. Déploiement du service CPU (frequencyconf)
if [ -f "$ROOT_DIR/frequencyconf/update.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "⚡ 1/3 Déploiement de frequencyconf (Service root CPU)..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/frequencyconf/update.sh"
fi

# 3. Déploiement du service de veille et réveil matériel (themeteo-rtcwake)
if [ -f "$ROOT_DIR/themeteo-rtcwake/update.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "🌙 2/3 Déploiement de themeteo-rtcwake (Service utilisateur & RTC)..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/themeteo-rtcwake/update.sh"
fi

# 4. Déploiement du backend météo (TheMeteoBackend)
if [ -f "$ROOT_DIR/TheMeteoBackend/update.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "🌤️  3/3 Déploiement de TheMeteoBackend (Pipeline Météo)..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/TheMeteoBackend/update.sh"
fi

# 5. Déploiement de la supervision distante (themeteo-telemetry)
if [ -f "$ROOT_DIR/themeteo-telemetry/update.sh" ]; then
    echo ""
    echo "------------------------------------------------------------------------------"
    echo "📡 4/4 Déploiement de themeteo-telemetry (Supervision Cloudflare D1)..."
    echo "------------------------------------------------------------------------------"
    bash "$ROOT_DIR/themeteo-telemetry/update.sh"
fi

echo ""
echo "=============================================================================="
echo "✅ TOUS LES COMPOSANTS THEMETEO ONT ÉTÉ DÉPLOYÉS AVEC SUCCÈS !"
echo "=============================================================================="
echo "Commandes utiles disponibles partout dans votre terminal :"
echo "  • frequencyconf status      -> Affiche la puissance CPU et le profil"
echo "  • frequencyconf boost [1h]  -> Débride le CPU à fond et interdit la veille"
echo "  • themeteo-rtcwake          -> Affiche le profil système et le statut de veille"
echo "  • themeteo-telemetry        -> Affiche le statut de supervision et pousse un test"
echo "  • systemctl --user status themeteo.service"
echo "=============================================================================="
