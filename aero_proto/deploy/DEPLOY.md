# Déploiement TheMeteo Aero (Cloudflare Pages + Google Cloud Run Jobs)

Architecture **zéro serveur permanent** :
- **Frontend (Cloudflare Pages)** : HTML/CSS/JS 100 % statique + moteur [`aero_client_engine.js`](../static/aero_client_engine.js) qui fait des requêtes `HTTP Range (206)` directes (~7,6 Ko par terrain), décode le Protobuf et calcule localement toute la physique (plafond, vent travers QFU, visibilité Koschmieder, givrage carbu, sondage vertical, score GO/VIGILANCE/NO-GO).
- **Flux temps réel (Cloudflare Pages Function)** : [`functions/api/live.js`](./cloudflare/functions/api/live.js) proxifie et met en cache edge (180 s) NOAA METAR / TAF / ISIGMET et les balises Pioupiou.
- **Calcul 4×/jour (Google Cloud Run Jobs + GCS)** : [`run_batch_job.py`](./gcp/run_batch_job.py) télécharge AROME 0,025° (48 h) depuis OVH S3, compile les binaires `arome_aviation_sfc.bin` (~463 Mo) et `arome_aviation_prof.bin` (~362 Mo) avec le décodeur C natif (`libaero_grib.so`), puis publie **d'abord les `.bin`**, ensuite les `*_metadata.json` (bascule atomique).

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

### Lecture des binaires depuis le navigateur (2 options)
1. **Option A — Bucket GCS public dédié** *(défaut dans `aero_config.pages.js`)* :
   Décommenter la commande `gcloud storage buckets add-iam-policy-binding ... allUsers` dans `deploy_gcp_batch.sh`. Simple et rapide; attention à la facturation egress si gros trafic (chaque briefing ne pèse que **~7,6 Ko**).
2. **Option B — Bucket privé + Cloudflare Worker / R2** *(egress quasi nul)* :
   Garder le bucket privé et exposer le préfixe `/aero/*` via [`TheMeteo-GCS-Gateway-Worker`](../../TheMeteo-GCS-Gateway-Worker/) (ex. `https://weatherdata.19374629.xyz/aero`) ou Cloudflare R2, puis mettre à jour `dataBaseUrl` dans [`deploy/cloudflare/aero_config.pages.js`](./cloudflare/aero_config.pages.js).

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
| Cloud Run Jobs (`2 vCPU / 4 Go`, ~2 min × 4/jour) | ~4 h/mois | **0 €** (dans le free tier Cloud Run) |
| Cloud Scheduler (`4×/jour`) | 1 job | **0 €** (3 jobs gratuits/mois) |
| Cloud Storage (`~830 Mo` en `europe-west1`) | < 1 Go stocké + lectures Range ~7,6 Ko/briefing | **~0,02 € à 1 € / mois** |
