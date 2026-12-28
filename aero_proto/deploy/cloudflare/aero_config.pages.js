// Production configuration for Cloudflare Pages (100% client-side JS, HTTP Range 206).
// Points to TheMeteo-GCS-Gateway-Worker serving the strictly private GCS bucket
// gs://themeteo-aero-723485906637/aero via strict bounded Range 206 streaming.
window.AERO_CONFIG = {
  mode: "client",
  dataBaseUrl: "https://weatherdata.19374629.xyz/aero",
  airportsUrl: "/data/airports_fr.json",
  liveApiUrl: "/api/live",
};
