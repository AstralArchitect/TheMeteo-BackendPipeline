# 🌍 TheMeteo 3D — NASA 8K Day/Night & Live ECMWF IFS Volumetric Globe

Une application web interactive 3D ultra-stylée combinant les cartes satellitaires **NASA GIBS 8K sans nuages** (*Blue Marble Next Generation* + *VIIRS Black Marble City Lights 8K*) avec le premier pas de temps horaire (`step=3`) du modèle global **ECMWF IFS 0.25°** en temps réel (vent 10m, nuages volumétriques 3D, pluie radar & rideaux d'averses 3D tombants, température 2m et pression MSL).

## ✨ Nouveautés & Fonctionnalités Phares

1. **Cartes NASA Ultra-HD 8K (`8192×4096`) & Relief 4K** :
   - **Jour 8K** ([earth-day-8k.jpg](file:///home/matth/Documents/TheMeteo/globe_web/static/earth-day-8k.jpg)) : Mosaïque 8K *NASA Blue Marble Next Generation* fusionnée avec la bathymétrie océanique.
   - **Nuit 8K** ([earth-night-8k.jpg](file:///home/matth/Documents/TheMeteo/globe_web/static/earth-night-8k.jpg)) : Mosaïque 8K *NASA VIIRS City Lights (Black Marble)* illuminant les métropoles et réseaux routiers du côté nuit.
   - **Normal Map 4K & Reflet Solaire Océanique** ([earth-normal.jpg](file:///home/matth/Documents/TheMeteo/globe_web/static/earth-normal.jpg), [earth-water.png](file:///home/matth/Documents/TheMeteo/globe_web/static/earth-water.png)) : Relief montagneux 3D et reflets spéculaires dorés du soleil sur les océans.

2. **Gestion Complète du Cycle Jour / Crépuscule / Nuit (Shaders GLSL sur-mesure)** :
   - **Terminateur Solaire & Crépuscule** : Bande crépusculaire ambrée/orangée le long de la ligne jour/nuit sur la surface terrestre et dans le halo atmosphérique.
   - **Nuages 3D teintés au coucher du soleil & éclairés par les villes la nuit** : Les nuages volumétriques ([clouds.png](file:///home/matth/Documents/TheMeteo/globe_web/static/clouds.png) + [cloud_normal.png](file:///home/matth/Documents/TheMeteo/globe_web/static/cloud_normal.png)) prennent des teintes dorées/pourpres sur le terminateur solaire, projettent une ombre dynamique au sol selon l'angle du Soleil, et sont éclairés par en dessous par les lumières des villes la nuit.
   - **Mode Time-Lapse Solaire (`☀️ Cycle Solaire`) & Curseur Heure UTC** : Permet de faire tourner le Soleil autour de la Terre en accéléré ou de choisir manuellement l'heure UTC (`00:00` à `24:00`).

3. **Animations Météo 3D Volumétriques verrouillées sur la rotation terrestre** :
   - **Nuages 3D HD synchronisés** : Double couche nuageuse 3D (cumulus/stratus + voile de cirrus) strictement solidaire de la rotation de la Terre (`earthGroup`).
   - **Rideaux de Pluie 3D Tombants** : Plus de 7 600 rideaux verticaux ([rain_shafts.json](file:///home/matth/Documents/TheMeteo/globe_web/static/rain_shafts.json)) animés par un shader GLSL qui fait tomber les averses en continu de la base des nuages jusqu'au sol, couplés à l'écho radar Doppler HD ([rain.png](file:///home/matth/Documents/TheMeteo/globe_web/static/rain.png)).
   - **Flux de Vent "Comètes" Haute Visibilité** : 4 000 à 6 500 particules avec têtes lumineuses auréolées et traînées courbes multi-segments colorées selon la vitesse du vent.

4. **Balises Holographiques 3D & Vol Caméra ("Fly-To") vers les Tempêtes en Direct** :
   - Détection automatique des **8 phénomènes météo extrêmes** en cours sur Terre (tempêtes de vent maximales et déluges de pluie) dans [weather_meta.json](file:///home/matth/Documents/TheMeteo/globe_web/static/weather_meta.json).
   - Balises 3D pulsantes sur le globe et dock interactif en bas de l'écran : cliquez sur une tempête pour y **voler automatiquement avec la caméra**.

## 🚀 Lancement Rapide

Depuis le dossier [globe_web](file:///home/matth/Documents/TheMeteo/globe_web) :

```bash
cd /home/matth/Documents/TheMeteo/globe_web
./run_globe.sh
```

Puis ouvrez **http://localhost:8080** dans votre navigateur.

Pour rafraîchir uniquement le dernier pas de temps horaire ECMWF IFS :
```bash
./run_globe.sh --refresh
```
