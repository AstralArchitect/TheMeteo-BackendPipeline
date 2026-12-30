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

En pratique, comme les modèles n'ont ni la même grille ni la même fréquence de mise à jour, le backend produit des fichiers binaires indépendants (chacun accompagné de son fichier `*_metadata.json`) selon les modèles activés :
- `arome_short_term.bin` : court terme haute résolution sur la France (grille 0,025°, soit ~2,5 km), fenêtre de 72 h (`-12 h` à `+60 h`)
- `arpege_short_term.bin` : court terme Europe (grille 0,1°, 100 % C, paquets Open Data SP1 + SP2)
- `ifs_short_term_0p1.bin` : court terme à maillage variable 0,1° (avec complément `ifs_short_term.bin` sur grille mondiale 0,25°)
- `ifs_medium_term_0p1.bin` : moyen terme à maillage variable 0,1° (50 membres, streaming C)
- `aifs_long_term.bin` : long terme standalone AIFS-ENS (J+8 à J+14)
- `global_extended_forecast.bin` : prévision étendue mondiale (grille 0,25°), regroupant moyen terme (J+2 à J+8) et long terme (J+8 à J+14)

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

Pour finir, il ne reste plus qu'à servir ces fichiers au téléphone. Pour cela, le home serveur envoie directement les fichiers binaires et leurs métadonnées JSON vers un bucket **Cloudflare R2** (fournisseur par défaut ; **Google Cloud Storage HMAC**, **AWS S3**, **Azure Blob Storage** et le mode local `none` sont également supportés).
J'ai choisi **Cloudflare R2** car il offre un quota gratuit généreux et aucun frais de bande passante sortante.

<img width="2635" height="666" alt="Quota Cloudflare R2" src="https://github.com/user-attachments/assets/636d87ea-c0a9-41b4-a890-850c1200af92" />

Côté téléphone, l'application lit le petit fichier JSON de métadonnées, applique la formule ci-dessus pour connaître l'offset exact de sa position GPS, puis envoie une simple requête **HTTP Range** (`Range: bytes=Offset-(Offset + Taille_Octets - 1)`). Le client ne télécharge ainsi que les quelques kilo-octets dont il a besoin, en temps constant $O(1)$, sans aucune API ni aucune VM à payer et à maintenir.

```text
  ┌──────────────────────────┐
  │ Météo-France / ECMWF     │  (GRIB Open Data + OVH S3 + API WCS)
  └────────────┬─────────────┘
               │ Sondage amont (démon hôte, 16 fenêtres UTC/jour)
               ▼
  ┌──────────────────────────┐
  │ Home Serveur (Linux)     │  daemon/host_daemon.py (100 % stdlib)
  │ Podman / Docker (OCI)    │  1) themeteo-short  (arpege, arome, ifs-short)
  │                          │  2) themeteo-long   (ifs-medium, aifs)
  │ core/ (tmpfs + C/Numba)  │  Sérialisation Protobuf binaire (mmap)
  └────────────┬─────────────┘
               │ Upload multipart (R2 par défaut, GCS / AWS / Azure / local)
               ▼
  ┌──────────────────────────┐
  │ Stockage objet / CDN     │  Fichiers .bin + *_metadata.json
  └────────────┬─────────────┘
               │ Requête HTTP Range O(1) (quelques Ko)
               ▼
  ┌──────────────────────────┐
  │ Application Android      │  Décodage Protobuf et affichage
  └──────────────────────────┘
```
*Vue d'ensemble du flux de données, des modèles bruts jusqu'au téléphone*

## Les modèles météo et les calculs effectués

Pour obtenir des prévisions fiables à chaque échéance sans compromis, le backend combine plusieurs modèles officiels, répartis dans **2 conteneurs OCI séquencés** (`short` → `long`) :

### Conteneur `themeteo-short:latest` (court terme)
- **ARPEGE Europe 0,1° (Météo-France)** : pipeline déterministe **100 % C** (paquets Open Data SP1 + SP2 sur OVH S3), à haute efficacité mémoire et CPU.
- **AROME 0,025° & PE-AROME (Météo-France)** : le socle physique haute résolution sur la France (température, humidité, pression, vent, rafales, nébulosité par étage, pluie, neige, grésil) provient des paquets Open Data SP1 (8 runs par jour, toutes les 3 h). Il est complété par 8 membres perturbés orthogonaux de l'ensemble **PE-AROME** via l'API WCS pour estimer la probabilité de pluie, ainsi que par un moteur spatio-temporel dédié au risque d'orage. Les heures passées (`-12 h` jusqu'à l'heure du run) sont reconstituées depuis une archive d'historique compressée en `zstd`, et la fin de la fenêtre de 72 h est complétée par IFS.
- **IFS Short 0,1° / 0,25° (ECMWF Open Data)** : maillage variable 0,1° et downscale mondial 0,25° téléchargés en parallèle sur les miroirs officiels (`ecmwf`, `azure`, `aws`, `google`, 4 runs par jour à 00z, 06z, 12z et 18z).

### Conteneur `themeteo-long:latest` (moyen et long terme)
- **IFS Medium 0,1° (ECMWF Ensemble)** : les 50 membres de l'ensemble décodés en streaming C pour calculer les centiles **P10 / P50 / P90** et les probabilités de pluie de J+2 à J+8.
- **AIFS-ENS (ECMWF)** : le modèle ensembliste IA à 50 membres, décodé en streaming échéance par échéance pour limiter l'empreinte mémoire. Pour chaque point GPS et chaque journée de J+8 à J+14, les membres pluvieux sont isolés et les membres secs sont regroupés via un clustering hiérarchique de Ward afin de dégager jusqu'à 3 scénarios probabilisés par jour.

## Architecture du dépôt

Le dépôt est découpé par responsabilité afin de séparer le moteur de calcul conteneurisé, le démon hôte, la construction/installation d'images et les extensions matérielles optionnelles :

```text
TheMeteo-BackendPipeline/
├── install.py                  # Installeur principal (délègue à buildconfig/installer.py)
├── uninstall.sh                # Ancien script global de désinstallation (legacy)
├── buildconfig/                # Génération OCI, catalogue modèles & installeur hôte (100 % stdlib)
│   ├── catalog.py              # Registre des modèles, presets (short/long/all), sizing & uploads
│   ├── generator.py            # Génération Containerfile, manifeste, run_local.sh & Cloud Batch
│   ├── installer.py            # Garde-fou prérequis, assistant interactif/scriptable & déploiement
│   ├── cli.py                  # CLI de génération à la volée
│   └── create_container.py     # Point d'entrée CLI pour bundles Podman/Docker & GCP Cloud Batch
├── daemon/                     # Pilotage côté hôte (100 % stdlib Python)
│   ├── host_daemon.py          # Orchestrateur hôte séquentiel (short -> long), verrous & ressources
│   └── themeteoctl.py          # CLI unifiée installée en mode fixe
├── core/                       # Moteur de calcul météo embarqué dans les conteneurs
│   ├── c_core/                 # Bibliothèque C partagée (libthemeteo.so, OpenMP/SIMD, eccodes/libaec)
│   ├── proto/themeteo.proto    # Contrat binaire Protobuf 3
│   ├── .env.example            # Modèle d'environnement pour exécution hors conteneur
│   ├── run_full_parse.py       # Exécution directe hors conteneur
│   └── src/
│       ├── container_entrypoint.py  # Entrypoint OCI (--info, --probe-only, synchro d'état S3/R2)
│       ├── pipeline_orchestrator.py # Point d'entrée orchestrateur DAG
│       ├── orchestrator/       # Découpage download / compute / upload / memory_guard / state
│       ├── c_bridge/           # Interface Python ↔ libthemeteo.so (court & moyen terme)
│       ├── ARPEGE/, AROME/, IFS/, AIFS/  # Pipelines de parsing & agrégation par modèle
│       ├── download_scripts/   # Téléchargement Météo-France / OVH S3 / ECMWF multi-miroirs
│       ├── upload_scripts/     # Upload multipart multi-cloud (R2, GCS HMAC, AWS S3, Azure, none)
│       ├── watcher/            # Sondes amont (upstream_checker.py)
│       ├── proto/              # Code généré Protobuf Python
│       └── utils/              # tmpfs RAM, arrondis, historique court terme, nettoyage, maillage
├── extensions/                 # Extensions optionnelles (mode fixe + systemd/cron uniquement)
│   ├── frequencyconf/          # Service système root cpu-frequency.service (RAPL / RyzenAdj / pstate)
│   ├── themeteo-rtcwake/       # Service utilisateur veille S3/S0ix & réveil RTC prédictif
│   └── themeteo-telemetry/     # Agent télémétrie + Cloudflare Worker/D1 + dashboard Pages
└── globe_web/                  # Visualiseur web 3D interactif (Three.js, NASA 8K, IFS temps réel)
```

- **[`core/`](core/)** : le moteur de calcul météo destiné à exécuter **1 parsage complet** (via [`core/src/container_entrypoint.py`](core/src/container_entrypoint.py) en conteneur ou [`core/run_full_parse.py`](core/run_full_parse.py) hors conteneur).
  - Un orchestrateur DAG découplé (`core/src/pipeline_orchestrator.py` & `core/src/orchestrator/`) qui sépare le téléchargement, le calcul et l'upload afin de ne jamais bloquer le CPU en attendant le réseau.
  - Un travail 100 % en RAM (`tmpfs`, via `core/src/utils/ram_storage.py`), un cœur C / **Numba JIT** (`core/c_core/`) avec sérialisation Protobuf projetée en mémoire (`mmap`), et la synchronisation d'état sans verrou par modèle sur S3/R2 pour les exécutions éphémères (ex. Google Cloud Batch).
- **[`daemon/`](daemon/)** : le pilotage côté hôte (100 % bibliothèque standard Python).
  - [`daemon/host_daemon.py`](daemon/host_daemon.py) : démon silencieux qui gère un verrou d'instance unique (`flock`) et `/tmp/themeteo_busy.lock` (compatible avec `themeteo-rtcwake` et `themeteo-telemetry`), sonde Météo-France et ECMWF toutes les 5 minutes pendant les fenêtres UTC, alloue **toute la machine locale** (CPU/RAM) dès la création des conteneurs (avec `short` toujours en `tmpfs` RAM et `long` en `tmpfs` RAM si ≥ 22 Go de RAM libre, sinon sur disque), applique la priorité d'ordonnancement selon le mode dédié/partagé (`nice 19`, `ionice idle`, `SCHED_IDLE`), et enchaîne séquentiellement `short` → `long`.
  - [`daemon/themeteoctl.py`](daemon/themeteoctl.py) : CLI unifiée installée uniquement en mode fixe (`<install_dir>/themeteoctl` + lien `~/.local/bin/themeteoctl`).
- **[`buildconfig/`](buildconfig/)** : la génération des bundles OCI (`Containerfile` multi-stage avec `uv`, `container_manifest.json`, `run_local.sh`, `cloud_batch_job.json`, `deploy_cloud_batch.sh`) et l'installeur hôte (`installer.py`).
  - L'installeur embarque un **garde-fou de prérequis** exécuté dès le démarrage (avant les prompts et toute écriture) qui vérifie en une fois l'OS, Python, la stdlib, le moteur OCI, les outils système requis selon le mode/les extensions et la présence des fichiers sources du dépôt, ainsi qu'une **validation des clés d'upload** (présence, format, et test `HEAD` signé SigV4 pour R2/GCS/S3) avec choix de ressaisir, annuler ou passer en mode `none` (sans upload).
  - Il supporte aussi la création de conteneurs/VMs à la volée via [`buildconfig/create_container.py`](buildconfig/create_container.py) (Podman/Docker en local et **Google Cloud Batch** avec état sur GCS).
- **[`extensions/`](extensions/)** : trois modules optionnels activables uniquement en installation fixe avec planification automatique (`systemd` ou `cron`) :
  - [`extensions/frequencyconf/`](extensions/frequencyconf/) : service système (`cpu-frequency.service`) de régulation de puissance CPU (Intel RAPL / AMD RyzenAdj / pstate), piloté via `themeteoctl`.
  - [`extensions/themeteo-rtcwake/`](extensions/themeteo-rtcwake/) : service utilisateur (`themeteo-rtcwake.service`) de veille profonde (S3 / S0ix) et réveil matériel RTC, piloté via `themeteoctl`.
  - [`extensions/themeteo-telemetry/`](extensions/themeteo-telemetry/) : service utilisateur (`themeteo-telemetry.service`) de télémétrie et commandes distantes vers Cloudflare Worker + D1 + Pages (réservé au fournisseur d'upload `cloudflare`).
- **[`install.py`](install.py)** et **[`uninstall.sh`](uninstall.sh)** : l'assistant d'installation principal et l'ancien script global de désinstallation conservé pour nettoyer une ancienne configuration.
- **[`globe_web/`](globe_web/)** : un visualiseur web 3D interactif (Three.js, shaders GLSL, cartes NASA 8K jour/nuit et données ECMWF IFS en temps réel). Voir le [README dédié](globe_web/README.md) pour plus de détails.

## Installation et utilisation

### Prérequis
Le garde-fou intégré à [`install.py`](install.py) vérifie automatiquement ces éléments dès le lancement :
- **Système** : **Linux / POSIX** (au moins **24 Go de RAM** recommandés ; les fichiers GRIB et tampons résident en `tmpfs`).
- **Python hôte** : **Python ≥ 3.8** avec sa bibliothèque standard complète (notamment `fcntl`, `ssl`, `ctypes`, `urllib`) et `python3` dans `PATH`.
- **Moteur OCI** : **Podman** (recommandé) ou **Docker**, accessible et fonctionnel (`--version` et `info`).
- **Utilitaires système de base** : `bash`, `sh`, `id`, `mktemp`, `rm`, `ln`, `readlink`, `sed` (ainsi que `nice`, `ionice`, `chrt` en mode machine partagée).
- **Selon le mode et les extensions** :
  - `systemd` : `systemctl` (+ `loginctl` si `--enable-linger` est activé)
  - `cron` : `crontab`
  - `frequencyconf` : `sudo`, `install`, `systemctl`
  - `themeteo-rtcwake` : `sudo`, `visudo`, `install`, `systemctl`, `rtcwake`, `pgrep`
  - `themeteo-telemetry` : `sudo`, `visudo`, `install`, `ln`, `systemctl`, `journalctl`, `sh` et magasin de certificats CA TLS
- **Outils recommandés** (non bloquants) : `git` (`themeteoctl update`), `tail` et `journalctl` (`themeteoctl logs`).

> [!NOTE]
> Les bibliothèques métier (`gcc`, `make`, `pkg-config`, `libeccodes-dev`, `libaec-dev`, `numpy`, `numba`, `scipy`, `eccodes`, `cfgrib`, `xarray`, `ecmwf-opendata`, `boto3`, `zstandard`, `protobuf`, etc.) sont installées automatiquement **à l'intérieur des conteneurs OCI** lors du build. Un environnement **Conda** nommé `weather` n'est nécessaire que pour exécuter les scripts locaux hors conteneur.

### Configuration
En mode conteneurisé (recommandé), l'installeur génère automatiquement `.env` en permissions `0600` dans le dossier choisi ainsi que `config.json` (sans aucun secret).
Pour un usage direct hors conteneur, copiez le modèle d'environnement dans `core/` puis renseignez vos identifiants :

```bash
cp core/.env.example core/.env
```

Les fournisseurs d'upload supportés (`UPLOAD_PROVIDER`) sont :
- **`cloudflare`** (défaut) : `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET_NAME`, `R2_PUBLIC_DOMAIN`
- **`gcp`** (GCS HMAC S3) : `GCS_HMAC_ACCESS_KEY_ID`, `GCS_HMAC_SECRET_ACCESS_KEY`, `GCS_BUCKET_NAME`, `GCS_ENDPOINT_URL`, `GCS_REGION`, `GCS_PUBLIC_DOMAIN`
- **`aws`** (AWS S3) : `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_S3_BUCKET_NAME`, `AWS_DEFAULT_REGION`, `AWS_PUBLIC_DOMAIN`
- **`azure`** (Azure Blob) : `AZURE_STORAGE_CONNECTION_STRING`, `AZURE_STORAGE_CONTAINER_NAME`, `AZURE_PUBLIC_DOMAIN`
- **`none`** : local uniquement (upload désactivé)

Pour **Météo-France (PE-AROME WCS)** : `METEOFRANCE_API_KEY` (clé JWT issue du portail API Météo-France).

### Installation et déploiement
L'installeur interactif à la racine configure les 2 conteneurs (`short` → `long`), le démon hôte, `themeteoctl` (en installation fixe), la planification (`systemd --user`, `cron` ou `manual`) et les extensions optionnelles :

```bash
# Assistant interactif (mode fixe ou portable)
python3 install.py

# Exemple scriptable non interactif
python3 install.py --non-interactive --mode fixed --exec systemd --enable-linger \
    --upload cloudflare --env-file core/.env --shared \
    --extensions frequencyconf,themeteo-rtcwake
```

Deux modes d'installation sont proposés :
- **`fixed`** : chemins absolus, installation de `themeteoctl` (+ lien `~/.local/bin/themeteoctl`), planification `systemd --user` / `cron` / `manual`, extensions optionnelles.
- **`portable`** : dossier autonome à chemins relatifs, pilotage manuel uniquement via `./run.sh`.

### Génération de conteneurs sur mesure (local ou Google Cloud Batch)
Pour générer un bundle OCI personnalisé (un modèle précis, un preset `short` / `long` / `meteofrance` / `ecmwf` / `all`, ou un job **Google Cloud Batch** avec état sur GCS) :

```bash
# Lister les modèles, presets et dimensionnements
python3 buildconfig/create_container.py --list

# Générer et construire un bundle personnalisé
python3 buildconfig/create_container.py -m arpege,arome --arch portable
```

### Isolation multi-utilisateurs et moindre privilège (mode par défaut)
En installation fixe avec `systemd`, [`install.py`](install.py) active automatiquement l'isolation stricte par compte système dédié (désactivable via `--no-system-isolation`) :

| Compte / Groupe | Rôle | Droits RW principaux |
| --- | --- | --- |
| `themeteo-core` | Démon principal (`themeteo.service` / `host_daemon.py`) et conteneurs OCI rootless | `/var/lib/themeteo/core`, `/run/themeteo/core`, `/run/themeteo-core-runtime` |
| `themeteo-freq` | Extension `cpu-frequency.service` (régulation CPUFreq/RAPL/ACPI) | `/run/themeteo/freq` + nœuds sysfs autorisés (`themeteo-power`) |
| `themeteo-rtcwake` | Extension `themeteo-rtcwake.service` (veille S3/S0ix & réveil RTC) | `/run/themeteo/rtcwake`, `/sys/class/rtc/rtc0/wakealarm`, `/sys/power/state` |
| `themeteo-telemetry` | Extension `themeteo-telemetry.service` (agent distant internet-facing) | `/var/lib/themeteo/telemetry`, `/run/themeteo/telemetry`, `/run/themeteo/telemetry-ipc` |
| `themeteo-updater` | Service `oneshot` découplé `themeteo-updater.service` (`GIT_PULL` / `GIT_ROLLBACK`) | `/var/lib/themeteo/updater`, `/run/themeteo/updater` |

- **Groupes** : `themeteo` (lecture partagée + l'utilisateur installateur), `themeteo-power` (écriture ciblée sysfs CPUFreq/RAPL) et `themeteo-rapl` (lecture ciblée `energy_uj`).
- **Arborescence FHS** : code immuable en lecture seule `root:root` dans `/usr/local/lib/themeteo/`, configurations dans `/etc/themeteo/` (`core.env` en `0600 themeteo-core:themeteo-core`), données persistantes dans `/var/lib/themeteo/`, fichiers d'exécution/verrous/sockets dans `/run/themeteo/` (`tmpfiles.d`).
- **Contrôle sans `sudo NOPASSWD`** : règle Polkit `/etc/polkit-1/rules.d/50-themeteo.rules` limitant le pilotage du démon principal et des extensions à `root` et à l'utilisateur installateur uniquement. Les extensions disposent de `NoNewPrivileges=yes`, `CapabilityBoundingSet=`, `ProtectSystem=strict`, `ProtectHome=yes`, `PrivateTmp=yes`, `PrivateDevices=yes` et `NoExecPaths=/` + `ExecPaths=` (systemd ≥ 248).
- **Mises à jour à distance sécurisées** : `themeteo-telemetry` n'a ni `git`, ni `sudo`, ni accès en écriture au code. Il écrit un JSON minimal `/run/themeteo/telemetry/update-request.json` puis déclenche `themeteo-updater.service` via Polkit. La phase 1 (`themeteo-updater`) récupère uniquement l'URL figée dans `/etc/themeteo/updater.conf`, vérifie la signature SSH/GPG si `--require-signed-commits` est activé, et contrôle `py_compile` ; la phase 2 (`ExecStartPost=+themeteo_updater_apply.py`) reconstruit les images OCI sous `themeteo-core`, met à jour `/usr/local/lib/themeteo/` en lecture seule et redémarre les services sans interrompre l'acquittement télémétrie (rollback automatique en cas d'échec).

> [!TIP]
> Après une installation isolée, reconnectez votre session shell (ou exécutez `newgrp themeteo`) pour que votre appartenance au groupe `themeteo` soit immédiatement prise en compte.

### Désinstallation
```bash
themeteoctl uninstall --with-extensions --purge
# ou (mode portable) :
./uninstall.sh --purge
# ou (ancienne configuration / nettoyage complet) :
./uninstall.sh
```

### Commandes utiles au quotidien (`themeteoctl`, installation fixe)
- `themeteoctl status [--json]` : tableau de bord complet (service, conteneurs, runs météo, extensions présentes)
- `themeteoctl info [--json]` : paramètres, ressources effectives et extensions installées
- `themeteoctl logs -f [--source all|systemd|rtcwake|frequencyconf|telemetry|updater]` : suivre les journaux
- `themeteoctl run --force [--only short|long] [--models arome|arpege,arome,...] [--no-upload]` : lancer manuellement un cycle complet, partiel ou ciblé sur un modèle
- `themeteoctl probe [--only short|long] [--models arome|...]` : sonder l'amont pour vérifier la disponibilité de nouveaux runs
- `themeteoctl boost [durée]` / `themeteoctl power set <W> [durée]` / `themeteoctl power restore` : piloter la puissance CPU et l'interdiction de veille (`frequencyconf`)
- `themeteoctl telemetry push` : envoyer un snapshot immédiat vers Cloudflare (`themeteo-telemetry`)
- `themeteoctl config show|get|set|env` : consulter et modifier `config.json` et `.env` (valeurs secrètes masquées)
- `themeteoctl rebuild` : régénérer les bundles et reconstruire les images OCI
- `themeteoctl update [--check]` : mettre à jour depuis GitHub (via `themeteo-updater` en mode isolé ou fast-forward en mode legacy) et reconstruire
- `themeteoctl uninstall [--with-extensions] [--purge]` : désinstaller proprement

## Contrat binaire

Le contrat exact entre le backend et l'application Android est défini dans [`core/proto/themeteo.proto`](core/proto/themeteo.proto).

## Licence et sources de données

Ce projet est distribué sous licence [MIT](LICENSE) — Copyright (c) 2026 AstralArchitect.

Les données météorologiques proviennent des portails Open Data de [Météo-France](https://meteofrance.com/) et de l'[ECMWF](https://www.ecmwf.int/), et les fonds de carte 8K de `globe_web` proviennent de la NASA (GIBS / Blue Marble & Black Marble).