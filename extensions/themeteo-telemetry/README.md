# TheMeteo Telemetry — Supervision Distante (Worker + D1 + Pages + Access)

Architecture de supervision adaptée à un serveur qui dort souvent (`themeteo-rtcwake`) :
- **Cadence éveillée** : 1 push toutes les **5 minutes (`300s`)** (configurable entre `300s` et `600s`).
- **Transitions critiques** : push immédiat au `boot`, avant la mise en veille (`pre_sleep` avec `planned_wake_ts`), au réveil (`post_wake`) et en cas d'annulation de veille (`sleep_aborted`).
- **Détection d'anomalies côté Cloud** :
  - `SLEEPING` / `SLEEPING_SNOOZE` : état normal tant que `now <= planned_wake_ts + 15 min`.
  - `MISSED_WAKE` : le serveur ne s'est pas réveillé dans la fenêtre RTC + 15 min.
  - `OFFLINE_UNEXPECTED` : pas de heartbeat depuis > 15 min sans mise en veille annoncée.

---

## Déploiement en 5 étapes

### 1. Créer la base Cloudflare D1 et appliquer le schéma
Dans `themeteo-telemetry/worker/` :
```bash
cd /home/matth/Documents/TheMeteo/themeteo-telemetry/worker
npx wrangler login
npx wrangler d1 create themeteo-telemetry-db
```
Copiez le `database_id` affiché dans `themeteo-telemetry/worker/wrangler.toml`, puis initialisez les tables :
```bash
npx wrangler d1 execute themeteo-telemetry-db --remote --file=./schema.sql
```

### 2. Configurer les secrets et déployer le Worker API
Générez deux jetons aléatoires (ex. `openssl rand -hex 32`) :
```bash
npx wrangler secret put INGEST_API_TOKEN
npx wrangler secret put READ_API_TOKEN
npx wrangler deploy
```
Notez l'URL du Worker déployé (ex. `https://themeteo-telemetry-api.<compte>.workers.dev`).

### 3. Déployer le Dashboard sur Cloudflare Pages
```bash
cd /home/matth/Documents/TheMeteo/themeteo-telemetry/pages
npx wrangler pages project create themeteo-dashboard --production-branch=main
npx wrangler pages deploy public --project-name=themeteo-dashboard
```
Dans le tableau de bord **Cloudflare Dashboard → Workers & Pages → themeteo-dashboard → Settings → Environment variables** (Production), ajoutez :
- `WORKER_API_URL` = `https://themeteo-telemetry-api.<compte>.workers.dev`
- `READ_API_TOKEN` = *(même jeton secret que sur le Worker, en type Secret)*

*(Optionnel mais recommandé : liez `CF_ACCESS_TEAM_DOMAIN` et `CF_ACCESS_AUD` après l'étape 4 pour une double validation JWT dans la Pages Function et le Worker).*

### 4. Activer Cloudflare Access (Zero Trust)
1. Ouvrez **Cloudflare Zero Trust → Access → Applications → Add an application → Self-hosted**.
2. Renseignez votre domaine Pages (`themeteo-dashboard.pages.dev` ou votre domaine personnalisé).
3. Ajoutez une règle **Allow** avec votre email (ou GitHub/Google).
4. *(Optionnel)* Copiez le **Team Domain** (`xxx.cloudflareaccess.com`) et l'**Application Audience (AUD) Tag** dans les variables `CF_ACCESS_TEAM_DOMAIN` et `CF_ACCESS_AUD` de Pages et du Worker.

### 5. Activer l'agent sur le serveur Linux et tester
Éditez `/home/matth/Documents/TheMeteo/themeteo-telemetry/telemetry.conf` (créé automatiquement par `python3 install.py` / `themeteoctl update`) avec votre `api_url` et `ingest_api_token`, puis lancez :
```bash
cd /home/matth/Documents/TheMeteo
python3 install.py
# ou pour mettre à jour une installation existante :
themeteoctl update
themeteo-telemetry push
```

---

## Commandes utiles
- `themeteo-telemetry` : affiche le résumé local en direct.
- `themeteo-telemetry status --json` : affiche le payload JSON exact collecté.
- `themeteo-telemetry push` : force un envoi immédiat vers le Worker.
- `systemctl --user status themeteo-telemetry.service` : état du service.
