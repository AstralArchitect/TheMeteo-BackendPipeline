// Cloudflare Pages Function: GET /api/live
// CORS + Edge Cache proxy (180 s) for official NOAA METAR / TAF / ISIGMET
// and fresh Pioupiou wind beacons (exact schema parity with server.py /api/live).

const USER_AGENT = "TheMeteo-Aero-Pages/1.0 (+https://aero.19374629.xyz)";
const NOAA_METAR_URL = "https://aviationweather.gov/api/data/metar?bbox=41,-6,52,10&format=json";
const NOAA_TAF_URL = "https://aviationweather.gov/api/data/taf?bbox=41,-6,52,10&format=json";
const NOAA_ISIGMET_URL = "https://aviationweather.gov/api/data/isigmet?format=json";
const PIOUPIOU_URL = "https://api.pioupiou.fr/v1/live-with-meta/all";
const KMH_TO_KT = 1.0 / 1.852;
const CACHE_TTL_S = 180;

const WX_DESCRIPTORS = {
  MI: "mince",
  BC: "bancs de",
  PR: "partiel",
  DR: "chasse basse",
  BL: "chasse haute",
  SH: "averse de",
  TS: "orage",
  FZ: "verglaçant",
};

const WX_PHENOMENA = {
  DZ: "bruine",
  RA: "pluie",
  SN: "neige",
  SG: "neige en grains",
  IC: "cristaux de glace",
  PL: "granules de glace",
  GR: "grêle",
  GS: "grésil",
  UP: "précip. inconnue",
  BR: "brume",
  FG: "brouillard",
  FU: "fumée",
  VA: "cendres volcaniques",
  DU: "poussière",
  SA: "sable",
  HZ: "brume sèche",
  PO: "tourbillon",
  SQ: "grain",
  FC: "trombe / tornade",
  SS: "tempête de sable",
  DS: "tempête de poussière",
};

async function fetchJsonWithTimeout(url, timeoutMs = 8000) {
  const res = await fetch(url, {
    headers: { "User-Agent": USER_AGENT, Accept: "application/json" },
    signal: AbortSignal.timeout(timeoutMs),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function parseAgeMin(tsVal) {
  const nowSec = Date.now() / 1000;
  if (typeof tsVal === "number" && Number.isFinite(tsVal)) {
    return Math.max(0, Math.round((nowSec - tsVal) / 60));
  }
  if (typeof tsVal === "string" && tsVal) {
    const ms = Date.parse(tsVal);
    if (!Number.isNaN(ms)) {
      return Math.max(0, Math.round((nowSec - ms / 1000) / 60));
    }
  }
  return null;
}

function computeFlightCategory(visibVal, clouds) {
  let visSm = null;
  if (typeof visibVal === "number") visSm = visibVal;
  else if (typeof visibVal === "string") {
    const n = Number(visibVal.trim().replace("+", ""));
    if (Number.isFinite(n)) visSm = n;
  }
  let ceilFt = null;
  for (const c of clouds || []) {
    const cov = String(c.cover || "").toUpperCase();
    const base = c.base;
    if ((cov === "BKN" || cov === "OVC" || cov === "VV") && typeof base === "number") {
      ceilFt = ceilFt === null ? base : Math.min(ceilFt, base);
    }
  }
  if ((ceilFt !== null && ceilFt < 500) || (visSm !== null && visSm < 1.0)) return "LIFR";
  if ((ceilFt !== null && ceilFt < 1000) || (visSm !== null && visSm < 3.0)) return "IFR";
  if ((ceilFt !== null && ceilFt <= 3000) || (visSm !== null && visSm <= 5.0)) return "MVFR";
  return "VFR";
}

function decodeWxStringFr(wxStr) {
  const s = String(wxStr || "").trim().toUpperCase();
  if (!s) return "";
  const parts = [];
  for (const rawTok of s.split(/\s+/)) {
    let tok = rawTok;
    let prefix = "";
    if (tok.startsWith("+")) { prefix = "forte "; tok = tok.slice(1); }
    else if (tok.startsWith("-")) { prefix = "faible "; tok = tok.slice(1); }
    else if (tok.startsWith("VC")) { prefix = "au voisinage : "; tok = tok.slice(2); }
    if (tok === "NSW") { parts.push("fin temps significatif"); continue; }
    const desc = [];
    const phen = [];
    for (let i = 0; i + 2 <= tok.length; i += 2) {
      const code = tok.slice(i, i + 2);
      if (WX_DESCRIPTORS[code] && phen.length === 0) desc.push(WX_DESCRIPTORS[code]);
      else if (WX_PHENOMENA[code]) phen.push(WX_PHENOMENA[code]);
      else phen.push(code);
    }
    const phrase = desc.concat(phen).join(" ").trim();
    parts.push(phrase ? `${prefix}${phrase}`.trim() : rawTok);
  }
  return parts.join(" · ");
}

function extractMetarTrend(raw) {
  const r = String(raw || "").trim();
  if (!r) return null;
  for (const marker of [" NOSIG", " BECMG ", " TEMPO "]) {
    const pos = r.indexOf(marker);
    if (pos >= 0) return r.slice(pos).trim();
  }
  return null;
}

function visToMeters(visRaw) {
  if (visRaw === null || visRaw === undefined) return [null, "—"];
  let visSm = null;
  let isPlus = false;
  if (typeof visRaw === "number") visSm = visRaw;
  else if (typeof visRaw === "string") {
    const s = visRaw.trim();
    isPlus = s.includes("+");
    const n = Number(s.replace("+", ""));
    if (!Number.isFinite(n)) return [null, s];
    visSm = n;
  }
  if (visSm === null) return [null, "—"];
  if (isPlus || visSm >= 6.0) return [9999, "≥ 10 km"];
  const vm = Math.round(visSm * 1609.34);
  if (vm >= 1000) return [vm, `${(vm / 1000).toFixed(1)} km`.replace(".0 km", " km")];
  return [vm, `${vm} m`];
}

function fmtWindText(wdir, wspd, wgst) {
  if (wspd === null || wspd === undefined) return "—";
  const spdI = Math.round(Number(wspd));
  if (!Number.isFinite(spdI)) return "—";
  if (spdI === 0 && (wdir === null || wdir === undefined || wdir === 0 || wdir === "0")) return "Calme";
  let dTxt = "VRB";
  if (typeof wdir === "string") dTxt = wdir.toUpperCase();
  else if (typeof wdir === "number" && Number.isFinite(wdir)) {
    dTxt = `${String(((Math.round(wdir) % 360) + 360) % 360).padStart(3, "0")}°`;
  }
  const gTxt = wgst !== null && wgst !== undefined && Number.isFinite(Number(wgst))
    ? ` G${Math.round(Number(wgst))}`
    : "";
  return `${dTxt} / ${spdI}${gTxt} kt`;
}

function fmtCloudsList(clouds) {
  const out = [];
  for (const c of clouds || []) {
    const cov = String(c.cover || "").toUpperCase();
    if (!cov) continue;
    const ctype = String(c.type || "").toUpperCase();
    const suf = ctype ? ` ${ctype}` : "";
    if (typeof c.base === "number") {
      out.push(`${cov} ${Math.trunc(c.base).toLocaleString("en-US").replace(/,/g, " ")} ft${suf}`);
    } else {
      out.push(`${cov}${suf}`);
    }
  }
  return out;
}

function fmtEpochShortUtc(tsVal) {
  if (typeof tsVal !== "number" || !Number.isFinite(tsVal)) return "—";
  const dt = new Date(tsVal * 1000);
  const dd = String(dt.getUTCDate()).padStart(2, "0");
  const hh = String(dt.getUTCHours()).padStart(2, "0");
  const mm = String(dt.getUTCMinutes()).padStart(2, "0");
  return `${dd}/${hh}:${mm}Z`;
}

function normalizeMetars(raw) {
  const out = {};
  if (!Array.isArray(raw)) return out;
  for (const m of raw) {
    const icao = String(m.icaoId || "").toUpperCase();
    if (!icao) continue;
    const clouds = m.clouds || [];
    const fltCat = m.fltCat || computeFlightCategory(m.visib, clouds);
    const obsTime = m.obsTime ?? m.reportTime;
    const ageMin = parseAgeMin(obsTime);
    const [visM, visText] = visToMeters(m.visib);

    let ceilFt = null;
    for (const c of clouds) {
      const cov = String(c.cover || "").toUpperCase();
      if ((cov === "BKN" || cov === "OVC" || cov === "VV") && typeof c.base === "number") {
        ceilFt = ceilFt === null ? Math.trunc(c.base) : Math.min(ceilFt, Math.trunc(c.base));
      }
    }

    const rawOb = m.rawOb || "";
    const isCavok = rawOb.toUpperCase().includes("CAVOK");
    let cloudsText = fmtCloudsList(clouds);
    if (isCavok && !cloudsText.length) cloudsText = ["CAVOK (pas de nuages < 5 000 ft / pas de CB)"];
    const spreadC = typeof m.temp === "number" && typeof m.dewp === "number"
      ? Math.round((m.temp - m.dewp) * 10) / 10
      : null;
    const freshness = ageMin === null ? "unknown" : (ageMin <= 35 ? "fresh" : (ageMin <= 70 ? "aging" : "stale"));

    out[icao] = {
      icao,
      name: m.name || icao,
      lat: m.lat ?? null,
      lon: m.lon ?? null,
      obs_time_utc: m.reportTime || m.receiptTime || null,
      obs_ts: m.obsTime ?? null,
      age_min: ageMin,
      raw: rawOb,
      flt_cat: fltCat,
      temp_c: m.temp ?? null,
      dewp_c: m.dewp ?? null,
      wdir: m.wdir ?? null,
      wspd_kt: m.wspd ?? null,
      wgst_kt: m.wgst ?? null,
      qnh_hpa: m.altim ?? null,
      vis_m: visM,
      vis_raw: m.visib !== undefined && m.visib !== null ? String(m.visib) : null,
      wx_string: m.wxString || "",
      clouds,
      ceiling_ft: ceilFt,
      decoded: {
        freshness,
        wind_text: fmtWindText(m.wdir, m.wspd, m.wgst),
        vis_text: isCavok ? "CAVOK (≥ 10 km)" : visText,
        is_cavok: isCavok,
        wx_fr: decodeWxStringFr(m.wxString || ""),
        clouds_text: cloudsText,
        spread_c: spreadC,
        trend: extractMetarTrend(rawOb),
      },
      source: "OFFICIEL / OBSERVÉ (NOAA AviationWeather)",
    };
  }
  return out;
}

function normalizeTafs(raw) {
  const out = {};
  if (!Array.isArray(raw)) return out;
  for (const t of raw) {
    const icao = String(t.icaoId || "").toUpperCase();
    if (!icao) continue;
    const fcsts = t.fcsts || [];
    const decodedPeriods = fcsts.filter((f) => f && typeof f === "object").map((f) => {
      const chg = String(f.fcstChange || "BASE").toUpperCase();
      const prob = f.probability ?? null;
      const chgLabel = prob !== null ? (chg === "BASE" ? `PROB${prob}` : `PROB${prob} ${chg}`) : chg;
      const [visM, visText] = visToMeters(f.visib);
      const wsText = f.wshearHgt !== undefined && f.wshearHgt !== null
        ? `WS ${Math.trunc(f.wshearHgt).toLocaleString("en-US").replace(/,/g, " ")} ft ${f.wshearDir || ""}/${f.wshearSpd || ""} kt`
        : null;
      const clouds = f.clouds || [];
      return {
        change_type: chgLabel,
        is_base: chg === "BASE" && prob === null,
        from_ts: f.timeFrom ?? null,
        to_ts: f.timeTo ?? null,
        from_utc: fmtEpochShortUtc(f.timeFrom),
        to_utc: fmtEpochShortUtc(f.timeTo),
        wind_text: fmtWindText(f.wdir, f.wspd, f.wgst),
        vis_m: visM,
        vis_text: visText,
        wx_raw: f.wxString || "",
        wx_fr: decodeWxStringFr(f.wxString || ""),
        clouds_text: fmtCloudsList(clouds),
        wind_shear_text: wsText,
        flt_cat: computeFlightCategory(f.visib, clouds),
      };
    });

    out[icao] = {
      icao,
      name: t.name || icao,
      lat: t.lat ?? null,
      lon: t.lon ?? null,
      issue_time_utc: t.issueTime || t.bulletinTime || null,
      age_min: parseAgeMin(t.issueTime),
      valid_from: t.validTimeFrom ?? null,
      valid_to: t.validTimeTo ?? null,
      raw: t.rawTAF || "",
      fcsts,
      decoded_periods: decodedPeriods,
      source: "OFFICIEL (TAF NOAA AviationWeather)",
    };
  }
  return out;
}

function normalizeSigmets(raw) {
  const out = [];
  if (!Array.isArray(raw)) return out;
  for (const s of raw) {
    const firId = String(s.firId || "").toUpperCase();
    const flatCoords = [];
    for (const c of s.coords || []) {
      if (Array.isArray(c)) {
        for (const sub of c) if (sub && typeof sub === "object") flatCoords.push(sub);
      } else if (c && typeof c === "object") {
        flatCoords.push(c);
      }
    }
    let inBbox = firId.startsWith("LF");
    if (!inBbox) {
      for (const c of flatCoords) {
        if (typeof c.lat === "number" && typeof c.lon === "number" && c.lat >= 39.5 && c.lat <= 53.0 && c.lon >= -7.0 && c.lon <= 12.0) {
          inBbox = true;
          break;
        }
      }
    }
    if (!inBbox) continue;
    out.push({
      fir_id: firId,
      fir_name: s.firName || firId,
      hazard: s.hazard || "SIGMET",
      qualifier: s.qualifier || "",
      base_ft: s.base ?? null,
      top_ft: s.top ?? null,
      dir: s.dir ?? null,
      spd_kt: s.spd ?? null,
      change: s.chng ?? null,
      valid_from: s.validTimeFrom ?? null,
      valid_to: s.validTimeTo ?? null,
      coords: flatCoords,
      raw: s.rawSigmet || "",
      is_france: firId.startsWith("LF"),
      source: "OFFICIEL (ISIGMET NOAA)",
    });
  }
  return out;
}

function normalizePioupiou(raw) {
  const items = raw && Array.isArray(raw.data) ? raw.data : (raw && Array.isArray(raw.features) ? raw.features : (Array.isArray(raw) ? raw : []));
  const out = [];
  for (const it of items) {
    if (!it || typeof it !== "object") continue;
    const loc = it.location || {};
    const meas = it.measurements || {};
    const meta = it.meta || {};
    const lat = loc.latitude;
    const lon = loc.longitude;
    if (typeof lat !== "number" || typeof lon !== "number") continue;
    if (lat < 41.0 || lat > 51.5 || lon < -5.5 || lon > 10.0) continue;
    const ageMin = parseAgeMin(meas.date);
    if (ageMin === null || ageMin > 180) continue;
    const avgKmh = meas.wind_speed_avg;
    const maxKmh = meas.wind_speed_max;
    const minKmh = meas.wind_speed_min;
    if (avgKmh === null || avgKmh === undefined) {
      if (maxKmh === null || maxKmh === undefined) continue;
    }
    out.push({
      id: it.id,
      name: meta.name || `Pioupiou #${it.id}`,
      lat: Math.round(lat * 100000) / 100000,
      lon: Math.round(lon * 100000) / 100000,
      wind_avg_kt: typeof avgKmh === "number" ? Math.round(avgKmh * KMH_TO_KT * 10) / 10 : null,
      wind_max_kt: typeof maxKmh === "number" ? Math.round(maxKmh * KMH_TO_KT * 10) / 10 : null,
      wind_min_kt: typeof minKmh === "number" ? Math.round(minKmh * KMH_TO_KT * 10) / 10 : null,
      wind_avg_kmh: typeof avgKmh === "number" ? Math.round(avgKmh * 10) / 10 : null,
      wind_max_kmh: typeof maxKmh === "number" ? Math.round(maxKmh * 10) / 10 : null,
      wind_dir: typeof meas.wind_heading === "number" ? Math.round(meas.wind_heading) : null,
      pressure_hpa: meas.pressure ?? null,
      age_min: ageMin,
      measured_at: meas.date || null,
      source: "OBSERVÉ (Balise Pioupiou)",
    });
  }
  return out;
}

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS_HEADERS });
}

export async function onRequestGet(context) {
  const cache = caches.default;
  const cacheKey = new Request(context.request.url, { method: "GET" });
  const cached = await cache.match(cacheKey);
  if (cached) return cached;

  const [mRes, tRes, sRes, pRes] = await Promise.allSettled([
    fetchJsonWithTimeout(NOAA_METAR_URL),
    fetchJsonWithTimeout(NOAA_TAF_URL),
    fetchJsonWithTimeout(NOAA_ISIGMET_URL),
    fetchJsonWithTimeout(PIOUPIOU_URL),
  ]);

  const metars = mRes.status === "fulfilled" ? normalizeMetars(mRes.value) : {};
  const tafs = tRes.status === "fulfilled" ? normalizeTafs(tRes.value) : {};
  const sigmets = sRes.status === "fulfilled" ? normalizeSigmets(sRes.value) : [];
  const pioupiou = pRes.status === "fulfilled" ? normalizePioupiou(pRes.value) : [];

  const statusOf = (res) => (res.status === "fulfilled"
    ? { ok: true, error: null, age_s: 0 }
    : { ok: false, error: String(res.reason && res.reason.message || res.reason), age_s: null });

  const payload = {
    fetched_utc: new Date().toISOString().replace(/\.\d{3}Z$/, "Z"),
    metars,
    tafs,
    sigmets,
    pioupiou,
    feed_status: {
      metar: statusOf(mRes),
      taf: statusOf(tRes),
      pioupiou: statusOf(pRes),
      sigmet: statusOf(sRes),
    },
  };

  const response = new Response(JSON.stringify(payload), {
    status: 200,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": `public, max-age=60, s-maxage=${CACHE_TTL_S}`,
      ...CORS_HEADERS,
    },
  });

  if (mRes.status === "fulfilled" || tRes.status === "fulfilled") {
    context.waitUntil(cache.put(cacheKey, response.clone()));
  }
  return response;
}
