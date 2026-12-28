# TheMeteo Aero — Prototype Python & Web

Prototype complet d’aide à la décision météo pour l’aviation légère (aéroclub, ULM multiaxe, VFR voyage & nuit). Il télécharge un vrai run **AROME 0.025° (48 h)** depuis OVH S3, compile deux binaires **Protobuf 3 à taille strictement fixe** interrogeables en **O(1) via HTTP Range (`206 Partial Content`)**, croise avec les flux aéronautiques ouverts temps réel et expose une interface web à divulgation progressive en 3 niveaux.

> **Avertissement réglementaire** : outil complémentaire d’aide à la décision. Ne remplace pas le briefing officiel **Météo-France AéroWeb** ni le **SIA** (NOTAM, SUP AIP, cartes TEMSI/WINTEM).

## Ce qui est embarqué

- **Décodeur C autonome (`c_decoder/aero_grib.c` → `libaero_grib.so`)** : décodage GRIB2 DRT 42 (CCSDS/`libaec`) et DRT 0 (simple packing) directement sur le crop France (`421×621` à `0.025°`, `211×311` à `0.05°`), sans dépendance `libeccodes`.
- **Schéma Protobuf 3 fixe (`proto/aviation.proto`)** :
  - `data/arome_aviation_sfc.bin` : **1 853 octets/point** (`48 h × 38 B + header 16 B + pluie pistes J-1/J-2/J-3 6 B`).
  - `data/arome_aviation_prof.bin` : **5 781 octets/point** (`48 h × 15 niveaux [12 AGL + 700/600/500 hPa] × 8 B + header 16 B`).
- **Physique aéro vectorisée (`aero_proto/physics.py`)** : fourchette de plafond `[bas, haut]` BKN/OVC par *maximum-random overlap* sur les **25 niveaux AGL natifs AROME**, iso 0 °C AMSL (HP1 + IP1 850/700/600/500 hPa), givrage cellule + inversion FZRA, virga, turbulence TKE, cisaillement 10 m→500 m, visibilité estimée, risque orageux, altitude densité / pression, givrage carbu, composantes vent QFU (magnétique), éphémérides aéro (LS-30 / CS+30) et règle semi-circulaire.
- **Flux temps réel (`aero_proto/live_feeds.py`)** : OurAirports (terrains + pistes/QFU), NOAA AviationWeather (METAR, TAF, ISIGMET), Pioupiou (balises vent fraîches < 3 h), RainViewer (radar), EUMETSAT Meteosat MTG (satellite WMS).
- **Interface web principale HTML/CSS/JS au style TheMeteo (`static/`, sans dépendance CDN ni Wasm)** : reprend le design system exact de **TheMeteo** (`BlurredBackground` dynamique, `BentoCard` 28 px, Hero centré blanc, `ModalBottomSheet` terrains et réglages, barre de navigation Material 3 en bas, thèmes *Météo dynamique*, *Clair*, *Sombre*, *Cockpit Nuit*) sur 3 niveaux (sans onglet Carte) — chargement instantané (~30–40 Ko gzip) compatible WebView mobile/sandbox.
  1. **Terrain** : verdict Go / Vigilance / No-Go, frise 48 h et créneaux volables, METAR/TAF décodés en français (badge fraîcheur), Pioupiou, SIGMET France, boussole vent / QFU (AROME ou METAR), CTA *Route & GRAMET*, cartes thématiques opérationnelles, météogramme vertical 48 h et dégagements proches.
  2. **Route & GRAMET** : autocomplétion A/B, alerte dégradation Aller/Retour, cartes Départ/Arrivée, comparateur d’altitudes cliquable, coupes verticales interactives Aller et Retour, log de navigation point par point et déroutements (±20 NM).
  3. **Analyse Détaillée** : validation Modèle AROME vs METAR, sondage vertical 15 niveaux, diagnostic nuages/plafond/*on-top*, diagramme givrage carburateur, perfo/pluie pistes/éphémérides J..J+2, tableau horaire 48 h filtrable et infos techniques O(1) + rappels SERA.
- **Interface Kotlin Compose Multiplatform expérimentale (`web_compose/`, cible `wasmJs`)** : conservée et accessible sur `/compose` si compilée.

## Installation rapide (Linux / Debian / Ubuntu)

```bash
sudo apt-get update && sudo apt-get install -y gcc make libaec-dev protobuf-compiler
pip install numpy protobuf fastapi uvicorn
```

Compiler le décodeur C et les stubs Protobuf (si nécessaire) :

```bash
cd aero_proto
make -C c_decoder
protoc -I proto --python_out=aero_proto proto/aviation.proto
```

*(Optionnel)* Compiler l’interface expérimentale Kotlin Compose (`wasmJs`, servie sur `/compose`) :

```bash
# Nécessite Java 21 + Gradle 8.8+
gradle -p web_compose wasmJsBrowserDevelopmentExecutableDistribution --no-daemon
```

## Utilisation

### 1. Télécharger le dernier run AROME 0.025° (48 h) + OurAirports

```bash
python3 download_aviation.py --hours 48
```

Options utiles :
- `--hours 6` : test rapide sur le premier bloc `00H06H`.
- `--skip-past-rain` : ignore l’historique pluie J-1/J-2/J-3.
- `--airports-only` : rafraîchit uniquement `data/airports_fr.json`.

### 2. Lancer le serveur web local

```bash
python3 serve.py --port 8090
```

Ouvrir `http://localhost:8090` (interface HTML/CSS/JS style TheMeteo) ou `http://localhost:8090/compose` (build expérimental Compose Web si compilé). Utilisez `--no-browser` en environnement distant.

### 3. Tester l’accès HTTP Range O(1) (`206 Partial Content`)

```bash
curl -i -H "Range: bytes=0-1852" http://localhost:8090/bin/arome_aviation_sfc.bin | head -n 15
```

La réponse doit renvoyer `HTTP/1.1 206 Partial Content`, `Content-Range: bytes 0-1852/484450173` et `Content-Length: 1853`.

## Tests unitaires

```bash
python3 -m unittest discover -s tests -v
```
