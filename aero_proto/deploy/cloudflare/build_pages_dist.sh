#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROTO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
DIST_DIR="${SCRIPT_DIR}/dist"

echo "==> Building Cloudflare Pages dist in ${DIST_DIR}"
rm -rf "${DIST_DIR}"
mkdir -p "${DIST_DIR}/static" "${DIST_DIR}/data"

cp "${PROTO_ROOT}/static/index.html" "${DIST_DIR}/index.html"
cp "${PROTO_ROOT}/static/style.css" "${DIST_DIR}/static/style.css"
cp "${PROTO_ROOT}/static/app.js" "${DIST_DIR}/static/app.js"
cp "${PROTO_ROOT}/static/aero_client_engine.js" "${DIST_DIR}/static/aero_client_engine.js"
cp "${SCRIPT_DIR}/aero_config.pages.js" "${DIST_DIR}/static/aero_config.js"
cp "${PROTO_ROOT}/data/airports_fr.json" "${DIST_DIR}/data/airports_fr.json"

cat > "${DIST_DIR}/_headers" <<'EOF'
/*
  X-Content-Type-Options: nosniff
  Referrer-Policy: strict-origin-when-cross-origin

/index.html
  Cache-Control: no-cache

/static/aero_config.js
  Cache-Control: no-cache

/static/*
  Cache-Control: public, max-age=300

/data/airports_fr.json
  Cache-Control: public, max-age=86400
  Access-Control-Allow-Origin: *
EOF

echo "==> Done. Contents:"
find "${DIST_DIR}" -maxdepth 3 -type f | sort
