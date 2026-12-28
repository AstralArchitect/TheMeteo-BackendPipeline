# Déploiement TheMeteo Aero (Cloudflare Pages + Google Cloud Run Jobs)

Architecture **zéro serveur permanent** :
- **Frontend (Cloudflare Pages)** : HTML/CSS/JS 100 % statique + moteur [`aero_client_engine.js`](../static/aero_client_engine.js) qui fait des requêtes `HTTP Range (206)` directes (~7,6 Ko par terrain), décode le Protobuf et calcule localement toute la physique (plafond, vent travers QFU, visibilité Koschmieder, givrage carbu, sondage vertical, score GO/VIGILANCE/NO-GO).
- **Flux temps réel (Cloudflare Pages Function)** : [`functions/api/live.js`](./cloudflare/functions/api/live.js) proxifie et met en cache edge (180 s) NOAA METAR / TAF / ISIGMET et les balises Pioupiou.
- **Calcul 2×/jour (Google Cloud Run Jobs + GCS)** : [`run_batch_job.py`](./gcp/run_batch_job.py) télécharge automatiquement le dernier run complet AROME 0,025° (48 h) disponible à `05:30Z` et `17:30Z` depuis OVH S3, compile les binaires `arome_aviation_sfc.bin` (~463 Mo) et `arome_aviation_prof.bin` (~362 Mo) avec le décodeur C natif (`libaero_grib.so`), puis publie **d'abord les `.bin`**, ensuite les `*_metadata.json` (bascule atomique).

---

## 1. Google Cloud : Job batch 4×/jour + Bucket GCS

Le script [`deploy/gcp/deploy_gcp_batch.sh`](./gcp/deploy_gcp_batch.sh) utilise le projet TheMeteo existant (`project-779c395f-5c33-4cbc-a31`, région `europe-west1`).

> **APIs requises** (à activer une seule fois si nécessaire) :
> `run.googleapis.com`, `cloudbuild.googleapis.com`, `artifactregistry.googleapis.com`, `cloudscheduler.googleapis.com`, `storage.googleapis.com`.

```bash
cd aero_proto
# Vérifier / ajuster les variables en tête de script si besoin (ex. BUCKET_NAME)
bash deploy/gcp/deploy_gcp_batch.sh

# Lancer un premier calcul immédiatement pour peupler le bucket
gcloud run jobs execute themeteo-aero-batch \
  --region=europe-west1 \
  --project=project-779c395f-5c33-4cbc-a31 \
  --wait --quiet
```

### Lecture des binaires depuis le navigateur (bucket privé + passerelle Cloudflare)
Le bucket `gs://themeteo-aero-723485906637` est **strictement privé** (`--public-access-prevention`) :
- Seul `themeteo-aero-runner` écrit (`roles/storage.objectAdmin`).
- Seul `worker-gcs-reader` lit (`roles/storage.objectViewer`).
- La passerelle [`TheMeteo-GCS-Gateway-Worker`](../../TheMeteo-GCS-Gateway-Worker/) expose les 4 objets exacts sur `https://weatherdata.19374629.xyz/aero/*` (streaming `HTTP Range 206` strict borné à 1 MiB, `416` sans `Range`, cache edge 60 s uniquement sur `*_metadata.json`).
- [`deploy/cloudflare/aero_config.pages.js`](./cloudflare/aero_config.pages.js) pointe déjà sur `https://weatherdata.19374629.xyz/aero`.

---

## 2. Cloudflare Pages : Frontend statique + `/api/live`

```bash
cd aero_proto
# 1. Assembler dist/ (frontend + config prod + catalogue OurAirports + _headers)
bash deploy/cloudflare/build_pages_dist.sh

# 2. Déployer sur Cloudflare Pages (avec functions/api/live.js détectée automatiquement)
cd deploy/cloudflare
npx wrangler pages deploy dist --project-name=themeteo-aero
```

### Domaine personnalisé (`aero.19374629.xyz`)
Dans le tableau de bord Cloudflare → **Workers & Pages → themeteo-aero → Custom domains** :
1. Ajouter `aero.19374629.xyz`.
2. Cloudflare crée automatiquement l'enregistrement CNAME et le certificat TLS sur la zone `19374629.xyz`.

---

## 3. Tester le mode client en local (sans déployer)

Avec le serveur Python local lancé (`python3 serve.py --port 8090`) :
- Mode serveur classique : `http://localhost:8090/`
- **Mode 100 % client-side JS (HTTP Range 206)** : `http://localhost:8090/?client=1`

---

## 4. Estimation des coûts

| Composant | Usage estimé | Coût mensuel |
|---|---|---|
| Cloudflare Pages + Functions (`/api/live` caché 180 s) | Illimité statique, < 100k req/j | **0 €** (Free tier) |
| Cloud Run Jobs (`2 vCPU / 8 Go`, ~5 min 30 × 2/jour) | ~5,5 h/mois (22 % CPU / 44 % RAM du free tier) | **0 €** (dans le free tier Cloud Run) |
| Cloud Scheduler (`2×/jour` — `00Z` & `12Z`) | 1 job | **0 €** (3 jobs gratuits/mois) |
| Cloud Storage (`~0,86 Go` en `europe-west1`) | < 1 Go stocké + lectures Range ~7,6 Ko via Worker | **~0,02 € / mois** |
