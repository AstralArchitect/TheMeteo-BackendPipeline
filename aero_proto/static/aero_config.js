// Local development default: uses FastAPI server endpoints.
// In Cloudflare Pages builds, deploy/cloudflare/build_pages_dist.sh replaces
// this file with aero_config.pages.js (mode: "client").
// You can also force client mode locally with ?client=1 in the URL.
window.AERO_CONFIG = {
  mode: "server",
  dataBaseUrl: "/bin",
  airportsUrl: "/data/airports_fr.json",
  liveApiUrl: "/api/live",
};
