# TheMeteo — Backend

## Présentation de l'application
TheMeteo est un projet développé et maintenu par **AstralArchitect**. C'est une application météo pour téléphone Android qui a comme philosophie : *« La météo détaillée mais compréhensible par tous. »*

### Pourquoi avoir développé cette application
Aujourd'hui, il existe plein d'applications de prévision météorologique. Étant un ancien utilisateur de celles-ci mais passionné de météo, j'ai fait un constat : il existe peu, voire pas, d'applications de météo qui soient simples d'utilisation, détaillées, fidèles et **SANS PUB**.

J'ai donc décidé de programmer ma propre [application Android](https://github.com/AstralArchitect/TheMeteo) — ainsi que ce backend dédié pour traiter directement les données des modèles officiels sans dépendre d'un serveur coûteux.

### Quels en sont les principes
Aucun modèle météorologique ne peut fournir des prévisions fiables à l'heure près à 15 jours d'échéance. Beaucoup d'applications font le choix de les afficher quand même ; pas TheMeteo.

L'application découpe la prévision en **3 horizons**, chacun présenté de la manière la plus honnête et lisible possible :
- **Court terme (J+0 à J+1)** : prévisions heure par heure haute résolution (AROME 0,025° + PE-AROME sur la France, IFS 0,25° dans le reste du monde), sur une fenêtre universelle de `-12 h` à `+60 h` autour de 00:00 UTC afin de couvrir tous les fuseaux horaires.
- **Moyen terme (J+2 à J+8)** : prévisions issues des 50 membres d'IFS Ensemble (pas de 3 h), avec visualisation de la tendance médiane et de l'incertitude (**centiles P10 / P50 / P90**).
- **Long terme (J+8 à J+14)** : prévisions issues d'AIFS-ENS regroupées par clustering en **scénarios** probabilisés (jusqu'à 3 scénarios distincts affichés par jour).

Pour rester accessible à tous sans brider les passionnés, l'interface de l'application propose un **Mode Expert** activable dans les paramètres : désactivé par défaut pour garder des courbes épurées, il révèle lorsqu'il est activé les centiles P10/P90, le 90e centile de précipitations (Q90), la couverture nuageuse détaillée par étage (bas / moyen / haut) ainsi que le détail avancé des scénarios long terme.

## Présentation du fonctionnement
Les prévisions officielles fournies par [Météo-France](https://meteofrance.com/) et l'[ECMWF](https://www.ecmwf.int/) sont distribuées dans des formats complexes (GRIB) impossibles à analyser et à afficher directement sur téléphone. L'application utilise donc une architecture spéciale pour son fonctionnement.

### 1. Le problème
Tout d'abord, partons du problème : un serveur, ça a un prix.
Ce projet étant open-source, sans pub et donc sans rémunération, il m'est impossible d'assumer les coûts mensuels élevés d'une VM.
Alors, après maintes réflexions, j'ai trouvé une astuce qui résolvait mon problème.

### 2. Mon raisonnement

Tout d'abord, le client n'a besoin de récupérer les prévisions que pour un seul point. De plus, il a des contraintes notamment au niveau du réseau — en effet, il peut se trouver dans une zone où la connexion est mauvaise — mais aussi au niveau du processeur : les appareils mobiles ont des capacités de calcul limitées et le développeur se doit de minimiser l'utilisation de la batterie.

Nous sommes donc obligés de parser les fichiers bruts afin de les optimiser pour la lecture d'un seul point.

#### Le format
J'ai donc créé mon propre format de fichier. Chaque point est encodé séquentiellement dans le fichier. Le point est une structure Protobuf 3 qui contient la prévision à chaque pas de temps ainsi que les métadonnées nécessaires au fonctionnement de l'application (les flottants sont packés en Float16 et les autres valeurs en entiers 8 bits, sans aucun octet de padding).

```text
  ┌──────────────┬──────────────┬──────────────┬───────────┬──────────────┐
  │   Point 0    │   Point 1    │   Point 2    │    ...    │   Point N    │
  └──────────────┴──────────────┴──────────────┴───────────┴──────────────┘
  ◄─ Taille fixe ►
                                │
                                ▼
                ┌───────────────────────────────┐
                │ Métadonnées du point          │
                ├───────────────────────────────┤
                │ Prévisions (pas de temps ou   │
                │ scénarios selon le fichier)   │
                └───────────────────────────────┘
```
*Schéma de la structure d'un fichier binaire optimisé*

En pratique, comme les modèles n'ont ni la même grille ni la même fréquence de mise à jour, le backend produit 3 fichiers binaires indépendants (chacun accompagné de son fichier `*_metadata.json`) :
- `arome_short_term.bin` : court terme haute résolution sur la France (grille 0,025°, soit ~2,5 km), fenêtre de 72 h (`-12 h` à `+60 h`)
- `ifs_short_term.bin` : court terme mondial (grille 0,25°, soit ~25 km, 721 × 1440 = 1 038 240 points), fenêtre de 72 h (`-12 h` à `+60 h`)
- `global_extended_forecast.bin` : prévision étendue mondiale (grille 0,25°), regroupant le moyen terme (J+2 à J+8) et le long terme (J+8 à J+14)

Grâce à ce système, il est extrêmement simple d'accéder à la prévision d'un point ; voici pourquoi :
- D'abord, chaque point fait exactement la même taille en octets (`Taille_Octets`).
- Ensuite, la maille des points est déjà connue à l'avance ($\Delta = 0.25^\circ$ ou $0.025^\circ$).

On connaît donc la position du point dans le fichier grâce à la formule :
$$\text{Index} = (y \times N_{\text{lon}}) + x \quad \text{avec} \quad y = \frac{\text{Lat}_{\max} - \text{Lat}}{\Delta} \quad \text{et} \quad x = \frac{\text{Lon} - \text{Lon}_{\min}}{\Delta}$$

Et on connaît donc sa position en octets dans le fichier :
$$\text{Offset} = \text{Index} \times \text{Taille\_Octets}$$

#### Quelques avantages et ce dont j'ai besoin
Restent donc le parsing et la mise à disposition des fichiers au client. Comme le parsing s'effectue à chaque fois que les modèles mettent à jour leurs prévisions, c'est une tâche périodique qui ne doit traiter aucune requête entrante et dont les heures d'exécution sont connues. Quoi de mieux que de l'exécuter sur un home serveur ?

> [!NOTE]
> Celui-ci nécessite une grande puissance de calcul (24 Go de RAM recommandés pour le traitement en mémoire vive, CPU équivalent à un Ryzen 7 H255).

Pour finir, il ne reste plus qu'à servir ces fichiers au téléphone. Pour cela, le home serveur envoie directement les 3 fichiers binaires et leurs métadonnées JSON vers un bucket **Cloudflare R2**.
J'ai choisi **Cloudflare R2** car il offre un quota gratuit généreux et aucun frais de bande passante sortante.

<img width="2635" height="666" alt="Quota Cloudflare R2" src="https://github.com/user-attachments/assets/636d87ea-c0a9-41b4-a890-850c1200af92" />

Côté téléphone, l'application lit le petit fichier JSON de métadonnées, applique la formule ci-dessus pour connaître l'offset exact de sa position GPS, puis envoie une simple requête **HTTP Range** (`Range: bytes=Offset-(Offset + Taille_Octets - 1)`). Le client ne télécharge ainsi que les quelques kilo-octets dont il a besoin, en temps constant $O(1)$, sans aucune API ni aucune VM à payer et à maintenir.

```text
  ┌─────────────────────────┐
  │ Météo-France / ECMWF    │  (GRIB Open Data + API WCS)
  └───────────┬─────────────┘
              │ Téléchargement séquentiel / multi-miroirs
              ▼
  ┌─────────────────────────┐
  │ Home Serveur (Linux)    │  Parsing 100 % RAM (tmpfs) + Numba JIT
  │ TheMeteoBackend         │  Sérialisation Protobuf binaire (mmap)
  └───────────┬─────────────┘
              │ Upload multipart S3
              ▼
  ┌─────────────────────────┐
  │ Cloudflare R2 (CDN)     │  3 fichiers .bin + 3 *_metadata.json
  └───────────┬─────────────┘
              │ Requête HTTP Range O(1) (quelques Ko)
              ▼
  ┌─────────────────────────┐
  │ Application Android     │  Décodage Protobuf et affichage
  └─────────────────────────┘
```
*Vue d'ensemble du flux de données, des modèles bruts jusqu'au téléphone*

## Les modèles météo et les calculs effectués

Pour obtenir des prévisions fiables à chaque échéance sans compromis, le backend combine plusieurs modèles officiels :

- **Court terme France — AROME 0,025° & PE-AROME (Météo-France)** : le socle physique haute résolution (température, humidité, pression, vent, rafales, nébulosité par étage, pluie, neige, grésil) provient des paquets Open Data SP1 (8 runs par jour, toutes les 3 h). Il est complété par 8 membres perturbés orthogonaux de l'ensemble **PE-AROME** via l'API WCS pour estimer la probabilité de pluie, ainsi que par un moteur spatio-temporel dédié au risque d'orage. Les heures passées (`-12 h` jusqu'à l'heure du run) sont reconstituées depuis une archive d'historique compressée en `zstd`, et la fin de la fenêtre de 72 h est complétée par IFS.
- **Court terme Monde & Moyen terme — IFS Ensemble (ECMWF Open Data)** : téléchargé en parallèle sur les miroirs officiels (`ecmwf`, `azure`, `aws`, `google`, 4 runs par jour à 00z, 06z, 12z et 18z). Les premières échéances alimentent le court terme mondial (`ifs_short_term.bin`), tandis que les 50 membres de l'ensemble servent à calculer les centiles **P10 / P50 / P90** et les probabilités de pluie de J+2 à J+8.
- **Long terme Monde — AIFS-ENS (ECMWF)** : le modèle ensembliste IA à 50 membres, décodé en streaming échéance par échéance pour limiter l'empreinte mémoire. Pour chaque point GPS et chaque journée de J+8 à J+14, les membres pluvieux sont isolés et les membres secs sont regroupés via un clustering hiérarchique de Ward afin de dégager jusqu'à 3 scénarios probabilisés par jour.

## Architecture du dépôt

Faire tourner un backend de calcul météo sur un PC personnel ou un home serveur pose rapidement deux questions : le bruit des ventilateurs et la consommation électrique. Le dépôt est donc découpé en 4 composants qui fonctionnent ensemble :

- **[`TheMeteoBackend/`](TheMeteoBackend/)** : le cœur du pipeline météo (service utilisateur `themeteo.service`).
  - Un orchestrateur DAG découplé (`src/pipeline_orchestrator.py`) qui sépare le téléchargement, le calcul et l'upload R2 afin de ne jamais bloquer le CPU en attendant le réseau.
  - Un démon silencieux (`src/pipeline_daemon.py`) qui sonde Météo-France et ECMWF toutes les 5 minutes par de simples requêtes HTTP `HEAD`, et qui s'exécute en priorité Linux minimale (`SCHED_IDLE`, `nice 19`, `ionice -c 3`) pour avoir zéro impact sur l'utilisation du PC.
  - Un travail 100 % en RAM (`tmpfs`, via `src/utils/ram_storage.py`) pour éviter toute usure inutile du SSD, et une sérialisation accélérée avec **Numba JIT** directement dans des fichiers projetés en mémoire (`mmap`).
- **[`frequencyconf/`](frequencyconf/)** : un service système (`cpu-frequency.service`) accompagné de la commande `frequencyconf` pour réguler la puissance CPU (Intel RAPL et AMD RyzenAdj / pstate). Dès que quelqu'un utilise le PC, le processeur est débridé au maximum ; en cas d'absence, il applique le planning défini dans `frequencyconf/freq.conf` (par exemple 45 W le jour et 30 W la nuit pour rester silencieux).
- **[`themeteo-rtcwake/`](themeteo-rtcwake/)** : un service utilisateur (`themeteo-rtcwake.service`) accompagné de la commande `themeteo-rtcwake` qui gère la **veille profonde (S3 / S0ix)** et le **réveil matériel RTC**. Il se synchronise avec le backend via le verrou `/tmp/themeteo_busy.lock` et l'état des runs : dès qu'un cycle est terminé et que la machine est inactive, il la met en veille et programme son réveil automatique quelques minutes avant le prochain run (avec gestion du *snooze* si un modèle amont a du retard).
- **[`globe_web/`](globe_web/)** : un visualiseur web 3D interactif (Three.js, shaders GLSL, cartes NASA 8K jour/nuit et données ECMWF IFS en temps réel). Voir le [README dédié](globe_web/README.md) pour plus de détails.

## Installation et utilisation

### Prérequis
- Un système **Linux** avec `systemd` (et `rtcwake` si vous activez la mise en veille automatique)
- Un environnement **Conda** nommé `weather` disposant des dépendances Python du backend (`eccodes`, `xarray`, `numpy`, `numba`, `ecmwf-opendata`, `boto3`, `requests`, `zstandard`)
- Au moins **24 Go de RAM** recommandés (les fichiers GRIB et les tampons de calcul résident en `tmpfs`)

### Configuration
Copiez le modèle d'environnement dans `TheMeteoBackend/` puis renseignez vos identifiants :

```bash
cp TheMeteoBackend/.env.example TheMeteoBackend/.env
```

Les variables principales à configurer dans `TheMeteoBackend/.env` sont :
- **Cloudflare R2** : `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME` et `R2_PUBLIC_DOMAIN`
- **Météo-France (PE-AROME)** : `METEOFRANCE_API_KEY` (clé JWT issue du portail API Météo-France)

### Déploiement des services
Un script global à la racine permet d'installer et de mettre à jour les 3 services (`frequencyconf`, `themeteo-rtcwake` et `TheMeteoBackend`) en une seule commande :

```bash
./update.sh
```

Pour tout arrêter et désinstaller proprement :

```bash
./uninstall.sh
```

Pour lancer manuellement un cycle complet de téléchargement, parsing et upload à la demande :

```bash
cd TheMeteoBackend
./run_full_parse.sh
```

### Commandes utiles au quotidien
- `systemctl --user status themeteo.service` : voir l'état du démon météo (et `journalctl --user -u themeteo.service -f` pour suivre les logs)
- `frequencyconf status` : afficher la puissance CPU actuelle et le profil actif
- `frequencyconf boost [1h]` : débrider le CPU au maximum et interdire la mise en veille temporairement
- `themeteo-rtcwake` : afficher le statut de veille et l'heure du prochain réveil programmé

## Contrat binaire

Le contrat exact entre le backend et l'application Android est défini dans [`TheMeteoBackend/proto/themeteo.proto`](TheMeteoBackend/proto/themeteo.proto).

## Licence et sources de données

Ce projet est distribué sous licence [MIT](LICENSE) — Copyright (c) 2026 AstralArchitect.

Les données météorologiques proviennent des portails Open Data de [Météo-France](https://meteofrance.com/) et de l'[ECMWF](https://www.ecmwf.int/), et les fonds de carte 8K de `globe_web` proviennent de la NASA (GIBS / Blue Marble & Black Marble).