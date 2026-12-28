// Production configuration for Cloudflare Pages (100% client-side JS, HTTP Range 206).
// Option A (default below): public GCS bucket updated 4x/day by Cloud Run Job.
// Option B (zero egress / private bucket): Cloudflare R2 or TheMeteo-GCS-Gateway-Worker,
// e.g. dataBaseUrl: "https://weatherdata.19374629.xyz/aero"
window.AERO_CONFIG = {
  mode: "client",
  dataBaseUrl: "https://storage.googleapis.com/themeteo-aero-723485906637/aero",
  airportsUrl: "/data/airports_fr.json",
  liveApiUrl: "/api/live",
};
