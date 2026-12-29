"""FastAPI web server for TheMeteo Aero prototype with true HTTP Range (206) binary serving."""

from datetime import datetime, timezone
import gzip
import math
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .airports import AirportCatalog
from .binary_io import AviationBinaryStore
from .constants import (
    AIRPORTS_CACHE_NAME,
    DATA_DIR,
    M_TO_FT,
    PROF_BIN_NAME,
    PROF_META_NAME,
    PROTO_ROOT,
    SFC_BIN_NAME,
    SFC_META_NAME,
    STATIC_DIR,
)
from .live_feeds import LiveAviationFeeds
from .physics import (
    FLIGHT_BANDS,
    analyze_ceiling_detail,
    carb_icing_risk,
    compute_comfort_info,
    compute_flyable_windows,
    compute_fog_and_trend_insight,
    density_altitude_info,
    detect_vertical_diagnostics,
    estimate_qfe_hpa,
    estimate_vis_from_sfc_step,
    haversine_nm,
    initial_bearing_deg,
    lcl_agl_ft,
    magnetic_declination_deg,
    recommend_flight_altitude,
    runway_sun_glare,
    runway_wind_components,
    semicircular_vfr_check,
    solar_ephemeris,
    solar_ephemeris_multi_days,
    takeoff_perf_estimate,
    true_to_magnetic_deg,
)
from .scoring import DEFAULT_PRESETS, SERA_REMINDERS, evaluate_hour, resolve_limits

app = FastAPI(title="TheMeteo Aero — Prototype", version="0.1.0")

STORE = AviationBinaryStore(DATA_DIR)
CATALOG = AirportCatalog(DATA_DIR)
LIVE = LiveAviationFeeds()

COMPOSE_PROD_DIR = PROTO_ROOT / "web_compose" / "build" / "dist" / "wasmJs" / "productionExecutable"
COMPOSE_DEV_DIR = PROTO_ROOT / "web_compose" / "build" / "dist" / "wasmJs" / "developmentExecutable"
COMPOSE_MIME_MAP = {
    ".wasm": "application/wasm",
    ".js": "application/javascript",
    ".mjs": "application/javascript",
    ".css": "text/css",
    ".html": "text/html",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}
COMPOSE_GZIP_EXTS = {".wasm", ".js", ".mjs", ".css", ".html", ".json", ".svg"}
_HASHED_WASM_RE = re.compile(r"[0-9a-f]{16,}\.wasm")
_GZIP_CACHE: Dict[str, Tuple[float, bytes]] = {}


def _compose_dist_dir() -> Optional[Path]:
    if (COMPOSE_PROD_DIR / "index.html").exists():
        return COMPOSE_PROD_DIR
    if (COMPOSE_DEV_DIR / "index.html").exists():
        return COMPOSE_DEV_DIR
    return None


def _get_gzipped_bytes(path: Path) -> bytes:
    key = str(path)
    mtime = path.stat().st_mtime
    cached = _GZIP_CACHE.get(key)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    gz = gzip.compress(path.read_bytes(), compresslevel=6)
    _GZIP_CACHE[key] = (mtime, gz)
    return gz


def _prewarm_compose_gzip_cache() -> None:
    dist = _compose_dist_dir()
    if dist is None:
        return
    for p in dist.iterdir():
        if p.is_file() and p.suffix.lower() in {".wasm", ".js", ".mjs", ".html"}:
            try:
                _get_gzipped_bytes(p)
            except OSError:
                pass


def _serve_compose_file(target: Path, request: Request) -> Response:
    suffix = target.suffix.lower()
    media_type = COMPOSE_MIME_MAP.get(suffix)
    if target.name == "index.html":
        cache_ctrl = "no-cache"
    elif _HASHED_WASM_RE.fullmatch(target.name):
        cache_ctrl = "public, max-age=31536000, immutable"
    else:
        cache_ctrl = "public, max-age=300"

    accepts_gzip = "gzip" in request.headers.get("accept-encoding", "").lower()
    headers = {"Cache-Control": cache_ctrl, "Vary": "Accept-Encoding"}
    if accepts_gzip and suffix in COMPOSE_GZIP_EXTS:
        headers["Content-Encoding"] = "gzip"
        return Response(content=_get_gzipped_bytes(target), media_type=media_type, headers=headers)
    return FileResponse(target, media_type=media_type, headers=headers)


@app.on_event("startup")
def _on_startup() -> None:
    _prewarm_compose_gzip_cache()


@app.middleware("http")
async def _gzip_api_middleware(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path
    # Never compress /bin/* so HTTP Range (206 Partial Content) stays exact
    if not (path.startswith("/api/") or path.startswith("/static/") or path == f"/data/{AIRPORTS_CACHE_NAME}"):
        return response
    if response.status_code != 200:
        return response
    if "content-encoding" in response.headers:
        return response
    if "gzip" not in request.headers.get("accept-encoding", "").lower():
        return response
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk)
    body = b"".join(chunks)
    if len(body) < 1024:
        return Response(
            content=body,
            status_code=response.status_code,
            headers=dict(response.headers),
            media_type=response.media_type,
        )
    gz = gzip.compress(body, compresslevel=6)
    hdrs = {k: v for k, v in response.headers.items() if k.lower() not in ("content-length", "content-encoding")}
    hdrs["Content-Encoding"] = "gzip"
    hdrs["Vary"] = "Accept-Encoding"
    hdrs["Content-Length"] = str(len(gz))
    return Response(content=gz, status_code=response.status_code, headers=hdrs, media_type=response.media_type)


if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

ALLOWED_BIN_FILES = {SFC_BIN_NAME, PROF_BIN_NAME, SFC_META_NAME, PROF_META_NAME}


def _interpolate_gc(lat1: float, lon1: float, lat2: float, lon2: float, n_points: int) -> List[Tuple[float, float, float]]:
    """Sample n_points along the great circle from (lat1, lon1) to (lat2, lon2). Returns (lat, lon, frac)."""
    p1, l1 = math.radians(lat1), math.radians(lon1)
    p2, l2 = math.radians(lat2), math.radians(lon2)
    cos_d = math.sin(p1) * math.sin(p2) + math.cos(p1) * math.cos(p2) * math.cos(l2 - l1)
    d = math.acos(max(-1.0, min(1.0, cos_d)))
    if d < 1e-7:
        return [(lat1, lon1, 0.0)] * n_points
    sin_d = math.sin(d)
    pts = []
    for i in range(n_points):
        f = i / max(1, n_points - 1)
        a = math.sin((1.0 - f) * d) / sin_d
        b = math.sin(f * d) / sin_d
        x = a * math.cos(p1) * math.cos(l1) + b * math.cos(p2) * math.cos(l2)
        y = a * math.cos(p1) * math.sin(l1) + b * math.cos(p2) * math.sin(l2)
        z = a * math.sin(p1) + b * math.sin(p2)
        lat = math.degrees(math.atan2(z, math.hypot(x, y)))
        lon = math.degrees(math.atan2(y, x))
        pts.append((round(lat, 5), round(lon, 5), f))
    return pts


def _extract_limit_overrides(request: Request) -> Dict[str, Any]:
    qp = request.query_params
    keys = (
        "max_wind_kt", "max_gust_kt", "max_xwind_kt",
        "min_ceiling_ft", "min_vis_m", "max_storm_pct", "max_turb_sev",
    )
    ov: Dict[str, Any] = {}
    for k in keys:
        if k in qp and qp[k] != "":
            ov[k] = qp[k]
    for bk in ("allow_icing", "allow_night"):
        if bk in qp and qp[bk] != "":
            ov[bk] = qp[bk].lower() in ("1", "true", "yes", "on")
    return ov


def _run_age_minutes() -> Optional[int]:
    if not STORE.sfc_meta:
        return None
    ts = STORE.sfc_meta.get("run_timestamp_utc")
    if not ts:
        return None
    return max(0, int(round((datetime.now(timezone.utc).timestamp() - ts) / 60.0)))


def _best_hour_index(hourly: List[Dict[str, Any]], requested_idx: Optional[int] = None) -> int:
    if not hourly:
        return 0
    if requested_idx is not None:
        return max(0, min(len(hourly) - 1, requested_idx))
    now_ts = datetime.now(timezone.utc).timestamp()
    return min(range(len(hourly)), key=lambda i: abs(hourly[i]["valid_ts_utc"] - now_ts))


# ==============================================================================
# ROUTES
# ==============================================================================

def _serve_html_gzip(idx: Path, request: Request) -> Response:
    headers = {"Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
    if "gzip" in request.headers.get("accept-encoding", "").lower():
        headers["Content-Encoding"] = "gzip"
        return Response(content=_get_gzipped_bytes(idx), media_type="text/html", headers=headers)
    return FileResponse(idx, media_type="text/html", headers=headers)


@app.get("/")
def index(request: Request):
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="Frontend static/index.html missing")
    return _serve_html_gzip(idx, request)


@app.get("/compose")
def compose_index(request: Request):
    dist = _compose_dist_dir()
    if dist is None:
        raise HTTPException(status_code=404, detail="Compose Web build absent")
    return _serve_compose_file(dist / "index.html", request)


@app.get("/legacy")
def legacy_index(request: Request):
    idx = STATIC_DIR / "index.html"
    if not idx.exists():
        raise HTTPException(status_code=404, detail="Frontend static/index.html missing")
    return _serve_html_gzip(idx, request)


@app.get("/api/health")
def health():
    if not STORE.is_ready:
        STORE.reload()
    if not CATALOG.airports:
        CATALOG.reload()
    return {
        "ok": True,
        "binaries_ready": STORE.is_ready,
        "airports_loaded": len(CATALOG.airports),
        "run_utc": STORE.sfc_meta.get("run_utc") if STORE.sfc_meta else None,
        "run_age_min": _run_age_minutes(),
        "n_hours": STORE.sfc_meta.get("n_hours") if STORE.sfc_meta else 0,
        "sfc_meta": STORE.sfc_meta,
        "prof_meta": STORE.prof_meta,
        "legal": SERA_REMINDERS["legal"],
    }


@app.get("/api/presets")
def presets():
    return {"presets": list(DEFAULT_PRESETS.values()), "sera": SERA_REMINDERS}


@app.get("/api/airports/search")
def search_airports(q: str = Query(""), limit: int = Query(20, ge=1, le=50), country: Optional[str] = Query(None)):
    if not CATALOG.airports:
        CATALOG.reload()
    items = CATALOG.search(q, limit=limit, country=country)
    return {"query": q, "count": len(items), "results": items}


@app.get("/api/airport/{ident}")
def airport_briefing(
    ident: str,
    request: Request,
    preset: str = Query("ulm_multiaxe"),
    hour_idx: Optional[int] = Query(None),
    flight_band: str = Query("nav"),
):
    if not STORE.is_ready:
        STORE.reload()
    if not STORE.is_ready:
        raise HTTPException(status_code=503, detail="Binaires AROME absents. Lancez download_aviation.py.")
    if not CATALOG.airports:
        CATALOG.reload()

    ap = CATALOG.get(ident)
    if ap is None:
        raise HTTPException(status_code=404, detail=f"Terrain '{ident}' introuvable dans OurAirports (France+frontières).")

    band_key = flight_band if flight_band in FLIGHT_BANDS else "nav"
    max_flight_alt_ft = FLIGHT_BANDS[band_key]

    lat, lon = float(ap["lat"]), float(ap["lon"])
    sfc = STORE.read_sfc_point(lat, lon)
    prof = STORE.read_prof_point(lat, lon)
    live = LIVE.get_station_obs(ap["ident"], lat, lon)

    hourly = sfc["hourly"]
    sel_i = _best_hour_index(hourly, hour_idx)
    limits = resolve_limits(preset, _extract_limit_overrides(request))
    has_lighted = any(r.get("lighted") for r in ap.get("runways", []))
    has_grass = any(r.get("is_grass") for r in ap.get("runways", []))
    all_grass = bool(ap.get("runways")) and all(r.get("is_grass") for r in ap.get("runways", []))

    elev_ft = ap["elev_ft"] if ap.get("elev_ft") is not None else (sfc.get("model_orog_ft") or 0)
    orog_m = sfc.get("model_orog_m") or (ap.get("elev_m") or 0)
    orog_ft = sfc.get("model_orog_ft") or round(orog_m * M_TO_FT)
    elev_diff_m = None
    if ap.get("elev_m") is not None and sfc.get("model_orog_m") is not None:
        elev_diff_m = int(ap["elev_m"] - sfc["model_orog_m"])

    # Runway saturation alert for grass/unpaved runways (computed BEFORE scoring)
    def _grass_warning_for(rh_obj: Dict[str, Any], has_g: bool) -> Optional[Dict[str, Any]]:
        r24_v = rh_obj.get("rain_24h_mm")
        r48_v = rh_obj.get("rain_48h_mm")
        r72_v = rh_obj.get("rain_72h_mm")
        r_sum = sum(x for x in (r24_v, r48_v, r72_v) if x is not None) if any(x is not None for x in (r24_v, r48_v, r72_v)) else None
        if not has_g or r_sum is None:
            return None
        if r_sum >= 30.0 or (r24_v is not None and r24_v >= 15.0):
            return {"level": "NOGO", "label": "Piste herbe probablement détrempée", "total_72h_mm": round(r_sum, 1)}
        if r_sum >= 15.0 or (r24_v is not None and r24_v >= 7.0):
            return {"level": "CAUTION", "label": "Piste herbe possiblement humide / grasse", "total_72h_mm": round(r_sum, 1)}
        return {"level": "GO", "label": "Cumul récent modéré / faible", "total_72h_mm": round(r_sum, 1)}

    rh = sfc["runway_precip_history"]
    grass_warning = _grass_warning_for(rh, has_grass)

    # Compute per-hour vertical diagnostics BEFORE scoring so turbulence filters by flight_band
    enriched_hours = []
    profiles_diag = []
    raw_profiles = prof["hourly_profiles"]
    for i, step in enumerate(hourly):
        step = {**step, "vis_est_raw_m": step.get("vis_est_m")}
        step["vis_est_m"] = estimate_vis_from_sfc_step(step)
        if i < len(raw_profiles):
            diag = detect_vertical_diagnostics(
                raw_profiles[i],
                step.get("t2m_c"),
                step.get("td2m_c"),
                orog_m,
                lat,
                lon,
            )
        else:
            diag = {"levels": [], "inversions": [], "max_wind": None, "max_tke": None}
        profiles_diag.append(diag)

        rw = runway_wind_components(
            step.get("wind_dir_true"), step.get("wind_kt"), step.get("gust_kt"),
            ap.get("runways", []), lat, lon,
        )
        best = rw.get("best_qfu")
        best_xw = best["crosswind_kt"] if best else None
        best_gxw = best["gust_crosswind_kt"] if best else None
        best_hw = best["headwind_kt"] if best else None
        best_is_grass = bool(best.get("is_grass")) if best else has_grass
        ev = evaluate_hour(
            step, limits, lat, lon,
            best_xwind_kt=best_xw,
            best_gust_xwind_kt=best_gxw,
            has_lighted_runway=has_lighted,
            grass_warning=grass_warning,
            all_runways_grass=all_grass,
            max_flight_alt_ft=max_flight_alt_ft,
            profile_levels=diag["levels"],
        )
        da = density_altitude_info(elev_ft, step.get("qnh_hpa"), step.get("t2m_c"))
        qfe = estimate_qfe_hpa(step.get("qnh_hpa"), elev_ft, step.get("t2m_c"))
        lcl_ft = lcl_agl_ft(step.get("t2m_c"), step.get("td2m_c"))
        carb = carb_icing_risk(step.get("t2m_c"), step.get("td2m_c"))
        perf = takeoff_perf_estimate(
            elev_ft=elev_ft,
            da_ft=da.get("density_alt_ft"),
            is_grass=best_is_grass,
            grass_level=grass_warning["level"] if (best_is_grass and grass_warning) else None,
            headwind_kt=best_hw,
        )
        ceil_det = analyze_ceiling_detail(step, orog_ft)
        eph_h = solar_ephemeris(lat, lon, datetime.fromtimestamp(step["valid_ts_utc"], tz=timezone.utc))
        alt_advice = recommend_flight_altitude(step, diag["levels"], max_flight_alt_ft)
        comfort = compute_comfort_info(step, diag["levels"], eph_h, max_flight_alt_ft)
        enriched_hours.append({
            **step,
            "verdict": ev["status"],
            "reasons": ev["reasons"],
            "is_aero_night": ev["is_aero_night"],
            "best_qfu": best,
            "runway_wind": rw,
            "density_alt": da,
            "qfe_hpa": qfe,
            "lcl_ft": lcl_ft,
            "carb_icing": carb,
            "perf_estimate": perf,
            "ceiling_detail": ceil_det,
            "alt_advice": alt_advice,
            "comfort": comfort,
        })

    # If a live direct METAR exists, compute derived operational parameters from OBSERVED values
    metar_derived = None
    if live["metar"]:
        m = live["metar"]
        wd = m.get("wdir")
        wd_num = float(wd) if isinstance(wd, (int, float)) else None
        metar_qfu = runway_wind_components(
            wd_num,
            float(m["wspd_kt"]) if isinstance(m.get("wspd_kt"), (int, float)) else None,
            float(m["wgst_kt"]) if isinstance(m.get("wgst_kt"), (int, float)) else None,
            ap.get("runways", []), lat, lon,
        )
        m_qnh = float(m["qnh_hpa"]) if isinstance(m.get("qnh_hpa"), (int, float)) else None
        m_t = float(m["temp_c"]) if isinstance(m.get("temp_c"), (int, float)) else None
        m_td = float(m["dewp_c"]) if isinstance(m.get("dewp_c"), (int, float)) else None
        metar_da = density_altitude_info(elev_ft, m_qnh, m_t)
        metar_carb = carb_icing_risk(m_t, m_td)
        m_best = metar_qfu.get("best_qfu")
        m_is_grass = bool(m_best.get("is_grass")) if m_best else has_grass
        metar_derived = {
            "runway_wind": metar_qfu,
            "density_alt": metar_da,
            "carb_icing": metar_carb,
            "qfe_hpa": estimate_qfe_hpa(m_qnh, elev_ft, m_t),
            "lcl_ft": lcl_agl_ft(m_t, m_td),
            "perf_estimate": takeoff_perf_estimate(
                elev_ft=elev_ft,
                da_ft=metar_da.get("density_alt_ft"),
                is_grass=m_is_grass,
                grass_level=grass_warning["level"] if (m_is_grass and grass_warning) else None,
                headwind_kt=m_best["headwind_kt"] if m_best else None,
            ),
        }

    # Model vs METAR comparison (uses direct METAR, or closest neighbor clearly flagged)
    model_vs_metar = _build_model_vs_metar(live, enriched_hours)

    # Solar ephemeris for today + next 2 days, and low-sun runway glare alerts
    now_dt = datetime.now(timezone.utc)
    eph_days = solar_ephemeris_multi_days(lat, lon, now_dt, n_days=3)
    eph_today = eph_days[0]
    sel_step = enriched_hours[sel_i] if enriched_hours else None
    sel_dt = datetime.fromtimestamp(sel_step["valid_ts_utc"], tz=timezone.utc) if sel_step else now_dt
    eph_sel = solar_ephemeris(lat, lon, sel_dt)
    glare_ends = sel_step["runway_wind"]["ends"] if sel_step else []
    sun_glare = runway_sun_glare(eph_sel["sun_azimuth_deg"], eph_sel["sun_elevation_deg"], glare_ends)

    # Flyable windows across 48h + fog/stratus evolution insight
    flyable_windows = compute_flyable_windows(enriched_hours, allow_night=bool(limits.get("allow_night")))
    fog_insight = compute_fog_and_trend_insight(enriched_hours, sel_i)

    # Nearest alternates with full 48h AROME verdict evaluation
    alternates = CATALOG.find_nearest(lat, lon, limit=6, min_runway_m=450, exclude_idents={ap["ident"]}, max_dist_nm=50.0)
    metar_map, _ = LIVE.metars.get()
    for alt in alternates:
        mm = (metar_map or {}).get(alt["ident"])
        alt["flt_cat"] = mm["flt_cat"] if mm else None
        alt["metar_age_min"] = mm["age_min"] if mm else None
        alt_lat, alt_lon = float(alt["lat"]), float(alt["lon"])
        alt_rwys = alt.get("runways", [])
        alt_has_lighted = any(r.get("lighted") for r in alt_rwys)
        alt_has_grass = any(r.get("is_grass") for r in alt_rwys)
        alt_all_grass = bool(alt_rwys) and all(r.get("is_grass") for r in alt_rwys)
        alt_sfc = STORE.read_sfc_point(alt_lat, alt_lon)
        alt_gw = _grass_warning_for(alt_sfc["runway_precip_history"], alt_has_grass)
        verdicts = []
        for st_raw in alt_sfc["hourly"]:
            st = {**st_raw, "vis_est_m": estimate_vis_from_sfc_step(st_raw)}
            arw = runway_wind_components(st.get("wind_dir_true"), st.get("wind_kt"), st.get("gust_kt"), alt_rwys, alt_lat, alt_lon)
            ab = arw.get("best_qfu")
            aev = evaluate_hour(
                st, limits, alt_lat, alt_lon,
                best_xwind_kt=ab["crosswind_kt"] if ab else None,
                best_gust_xwind_kt=ab["gust_crosswind_kt"] if ab else None,
                has_lighted_runway=alt_has_lighted,
                grass_warning=alt_gw,
                all_runways_grass=alt_all_grass,
                max_flight_alt_ft=max_flight_alt_ft,
            )
            verdicts.append({
                "v": aev["status"],
                "cl": st.get("ceiling_low_ft"),
                "ch": st.get("ceiling_high_ft"),
                "vis": st.get("vis_est_m"),
                "w": st.get("wind_kt"),
                "g": st.get("gust_kt"),
                "xw": ab["crosswind_kt"] if ab else None,
                "qfu": ab["qfu"] if ab else None,
            })
        alt["hourly_verdicts"] = verdicts

    prof_sel = profiles_diag[sel_i]["levels"] if sel_i < len(profiles_diag) else []

    return {
        "airport": ap,
        "declination_deg": magnetic_declination_deg(lat, lon),
        "all_runways_grass": all_grass,
        "flight_band": band_key,
        "max_flight_alt_ft": max_flight_alt_ft,
        "model": {
            "name": "AROME 0.025° (Météo-France)",
            "run_utc": sfc["run_utc"],
            "run_age_min": _run_age_minutes(),
            "model_orog_m": orog_m,
            "model_orog_ft": orog_ft,
            "elev_diff_m": elev_diff_m,
            "grid_lat": sfc["grid_lat"],
            "grid_lon": sfc["grid_lon"],
            "grid_y": sfc["grid_y"],
            "grid_x": sfc["grid_x"],
            "byte_ranges": {
                "sfc": sfc["byte_range"],
                "prof": prof["byte_range"],
                "total_bytes": sfc["byte_range"]["bytes"] + prof["byte_range"]["bytes"],
            },
        },
        "limits": limits,
        "selected_hour_idx": sel_i,
        "ephemeris": eph_today,
        "ephemeris_days": eph_days,
        "sun_glare": sun_glare,
        "flyable_windows": flyable_windows,
        "fog_insight": fog_insight,
        "runway_precip_history": rh,
        "grass_warning": grass_warning,
        "live": live,
        "metar_derived": metar_derived,
        "model_vs_metar": model_vs_metar,
        "hourly": enriched_hours,
        "profiles": raw_profiles,
        "profiles_diag": profiles_diag,
        "selected_profile": prof_sel,
        "alternates": alternates,
        "sera": SERA_REMINDERS,
    }


def _build_model_vs_metar(live: Dict[str, Any], enriched_hours: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Compare direct (or nearest) METAR against closest AROME forecast hour."""
    m = live.get("metar")
    is_direct = True
    dist_nm = 0.0
    if m is None:
        nlist = live.get("nearest_metars") or []
        if not nlist:
            return None
        m = nlist[0]
        is_direct = False
        dist_nm = float(m.get("dist_nm") or 0.0)
    if not enriched_hours:
        return None

    obs_ts = m.get("obs_ts")
    if isinstance(obs_ts, (int, float)):
        cmp_i = min(range(len(enriched_hours)), key=lambda i: abs(enriched_hours[i]["valid_ts_utc"] - float(obs_ts)))
    else:
        cmp_i = _best_hour_index(enriched_hours)
    h = enriched_hours[cmp_i]

    def _num(v: Any) -> Optional[float]:
        return float(v) if isinstance(v, (int, float)) else None

    def _ang_delta(a: Optional[float], b: Optional[float]) -> Optional[int]:
        if a is None or b is None:
            return None
        return int(round(((b - a + 540.0) % 360.0) - 180.0))

    m_wdir = _num(m.get("wdir"))
    m_wspd = _num(m.get("wspd_kt"))
    m_wgst = _num(m.get("wgst_kt"))
    m_qnh = _num(m.get("qnh_hpa"))
    m_t = _num(m.get("temp_c"))
    m_td = _num(m.get("dewp_c"))
    m_ceil = _num(m.get("ceiling_ft"))
    m_vis = _num(m.get("vis_m"))

    a_wdir = _num(h.get("wind_dir_true"))
    a_wspd = _num(h.get("wind_kt"))
    a_wgst = _num(h.get("gust_kt"))
    a_qnh = _num(h.get("qnh_hpa"))
    a_t = _num(h.get("t2m_c"))
    a_td = _num(h.get("td2m_c"))
    a_ceil_lo = _num(h.get("ceiling_low_ft"))
    a_ceil_hi = _num(h.get("ceiling_high_ft"))
    a_vis = _num(h.get("vis_est_m"))

    # Consistency score
    issues = 0
    severe = 0
    if m_qnh is not None and a_qnh is not None:
        dq = abs(a_qnh - m_qnh)
        if dq >= 3.0:
            severe += 1
        elif dq >= 1.5:
            issues += 1
    if m_wspd is not None and a_wspd is not None:
        dw = abs(a_wspd - m_wspd)
        if dw >= 10.0:
            severe += 1
        elif dw >= 5.0:
            issues += 1
    if m_t is not None and a_t is not None:
        dt = abs(a_t - m_t)
        if dt >= 4.0:
            severe += 1
        elif dt >= 2.0:
            issues += 1
    if m_ceil is not None and a_ceil_hi is not None:
        dc = min(abs(a_ceil_hi - m_ceil), abs((a_ceil_lo or a_ceil_hi) - m_ceil))
        if dc >= 1500:
            severe += 1
        elif dc >= 700:
            issues += 1

    if severe > 0:
        verdict = "DIVERGENCE"
        verdict_label = "Écart notable modèle vs observation — privilégier le METAR/TAF et re-vérifier l’évolution."
    elif issues > 0:
        verdict = "MODERATE"
        verdict_label = "Écart modéré entre l’observation et la maille AROME la plus proche."
    else:
        verdict = "COHERENT"
        verdict_label = "Modèle AROME cohérent avec la dernière observation METAR."

    def _row(key: str, label: str, unit: str, obs_v: Any, mod_v: Any, delta: Any, status: str) -> Dict[str, Any]:
        return {"key": key, "label": label, "unit": unit, "obs": obs_v, "model": mod_v, "delta": delta, "status": status}

    def _st(diff: Optional[float], warn: float, bad: float) -> str:
        if diff is None:
            return "neutral"
        ad = abs(diff)
        return "bad" if ad >= bad else ("warn" if ad >= warn else "ok")

    d_qnh = round(a_qnh - m_qnh, 1) if (m_qnh is not None and a_qnh is not None) else None
    d_wspd = round(a_wspd - m_wspd, 1) if (m_wspd is not None and a_wspd is not None) else None
    d_wgst = round(a_wgst - m_wgst, 1) if (m_wgst is not None and a_wgst is not None) else None
    d_wdir = _ang_delta(m_wdir, a_wdir)
    d_t = round(a_t - m_t, 1) if (m_t is not None and a_t is not None) else None
    d_td = round(a_td - m_td, 1) if (m_td is not None and a_td is not None) else None
    d_vis = int(round(a_vis - m_vis)) if (m_vis is not None and a_vis is not None) else None

    ceil_obs_txt = f"{int(m_ceil)} ft" if m_ceil is not None else "Pas de BKN/OVC"
    ceil_mod_txt = f"{int(a_ceil_lo or 0)}–{int(a_ceil_hi)} ft" if a_ceil_hi is not None else "> 10 000 ft"
    d_ceil = None
    if m_ceil is not None and a_ceil_hi is not None:
        mid_m = ((a_ceil_lo or a_ceil_hi) + a_ceil_hi) / 2.0
        d_ceil = int(round(mid_m - m_ceil))

    rows = [
        _row("qnh", "QNH", "hPa", m_qnh, a_qnh, d_qnh, _st(d_qnh, 1.5, 3.0)),
        _row("wdir", "Dir. vent (vrai)", "°", m.get("wdir"), int(a_wdir) if a_wdir is not None else None, d_wdir, _st(d_wdir, 30, 60)),
        _row("wspd", "Vent moyen", "kt", m_wspd, a_wspd, d_wspd, _st(d_wspd, 5.0, 10.0)),
        _row("wgst", "Rafales", "kt", m_wgst, a_wgst, d_wgst, _st(d_wgst, 6.0, 12.0)),
        _row("t2m", "Température", "°C", m_t, a_t, d_t, _st(d_t, 2.0, 4.0)),
        _row("td2m", "Point de rosée", "°C", m_td, a_td, d_td, _st(d_td, 2.0, 4.0)),
        _row("ceil", "Plafond BKN/OVC", "ft", ceil_obs_txt, ceil_mod_txt, d_ceil, _st(d_ceil, 700, 1500)),
        _row("vis", "Visibilité", "m", int(m_vis) if m_vis is not None else None, int(a_vis) if a_vis is not None else None, d_vis, _st(d_vis, 2500, 5000)),
    ]

    return {
        "icao": m["icao"],
        "is_direct": is_direct,
        "dist_nm": round(dist_nm, 1),
        "obs_time_utc": m.get("obs_time_utc"),
        "obs_age_min": m.get("age_min"),
        "model_hour_idx": cmp_i,
        "model_hhmm_utc": h["valid_hhmm_utc"],
        "model_step_hour": h["step_hour"],
        "verdict": verdict,
        "verdict_label": verdict_label,
        "rows": rows,
    }


def _compute_route_leg(
    ap_from: Dict[str, Any],
    ap_to: Dict[str, Any],
    dep_idx: int,
    tas_kt: float,
    alt_ft: float,
    n_points: int,
    limits: Dict[str, Any],
) -> Dict[str, Any]:
    lat1, lon1 = float(ap_from["lat"]), float(ap_from["lon"])
    lat2, lon2 = float(ap_to["lat"]), float(ap_to["lon"])
    dist_nm = haversine_nm(lat1, lon1, lat2, lon2)
    track_true = initial_bearing_deg(lat1, lon1, lat2, lon2)
    mid_lat, mid_lon = (lat1 + lat2) / 2.0, (lon1 + lon2) / 2.0
    track_mag = true_to_magnetic_deg(track_true, mid_lat, mid_lon)
    semi = semicircular_vfr_check(track_mag, alt_ft)

    samples = _interpolate_gc(lat1, lon1, lat2, lon2, n_points)
    n_hours = STORE.sfc_meta["n_hours"]
    dep_i = max(0, min(n_hours - 1, dep_idx))
    est_ete_h = dist_nm / max(40.0, tas_kt)

    points_out = []
    total_bytes = 0
    seen_sfc = set()
    seen_prof = set()
    gs_samples = []
    worst_status = "GO"
    max_terrain_ft = 0
    min_ceil_low_ft = None
    has_icing = False
    has_storm = False

    order = {"GO": 0, "CAUTION": 1, "NOGO": 2}
    raw_lvl_slices: List[List[Dict[str, Any]]] = []

    for i, (plat, plon, frac) in enumerate(samples):
        # Time-shifted hour index along the route
        h_i = max(0, min(n_hours - 1, int(round(dep_i + frac * est_ete_h))))
        sfc = STORE.read_sfc_point(plat, plon)
        prof = STORE.read_prof_point(plat, plon)
        skey = (sfc["grid_y"], sfc["grid_x"])
        pkey = (prof["grid_y"], prof["grid_x"])
        if skey not in seen_sfc:
            seen_sfc.add(skey)
            total_bytes += sfc["byte_range"]["bytes"]
        if pkey not in seen_prof:
            seen_prof.add(pkey)
            total_bytes += prof["byte_range"]["bytes"]

        step = sfc["hourly"][h_i]
        lvl_slice = prof["hourly_profiles"][h_i]
        raw_lvl_slices.append(lvl_slice)
        orog_ft = sfc.get("model_orog_ft") or 0
        max_terrain_ft = max(max_terrain_ft, orog_ft)

        # Interpolate wind at cruise altitude (AMSL) from profile levels
        nearest_lvl = min(lvl_slice, key=lambda l: abs(l["alt_amsl_ft"] - alt_ft))
        w_u = nearest_lvl.get("u_kt")
        w_v = nearest_lvl.get("v_kt")
        w_kt = nearest_lvl.get("wind_kt")
        w_dir = nearest_lvl.get("wind_dir_true")
        hw_kt = 0.0
        xw_kt = 0.0
        gs_kt = tas_kt
        wca_deg = 0.0
        if w_u is not None and w_v is not None and w_kt is not None and w_dir is not None:
            # Wind vector blows TOWARDS (w_u, w_v); track vector is (sin trk, cos trk)
            trk_r = math.radians(track_true)
            tx, ty = math.sin(trk_r), math.cos(trk_r)
            along = w_u * tx + w_v * ty  # tailwind positive
            cross = w_u * ty - w_v * tx  # push right positive
            hw_kt = -along
            xw_kt = cross
            gs_kt = max(25.0, tas_kt + along)
            ratio = max(-0.95, min(0.95, -cross / max(40.0, tas_kt)))
            wca_deg = math.degrees(math.asin(ratio))
        gs_samples.append(gs_kt)

        ev = evaluate_hour(step, limits, plat, plon)
        if order[ev["status"]] > order[worst_status]:
            worst_status = ev["status"]

        c_low_agl = step.get("ceiling_low_ft")
        c_high_agl = step.get("ceiling_high_ft")
        if c_low_agl is not None:
            min_ceil_low_ft = c_low_agl if min_ceil_low_ft is None else min(min_ceil_low_ft, c_low_agl)
        if step.get("icing_sev", 0) >= 1 or step.get("fzra_inversion"):
            has_icing = True
        if (step.get("storm_prob_pct") or 0) >= 20:
            has_storm = True

        # Compact vertical column for GRAMET canvas
        cols = [
            {
                "alt_amsl_ft": lv["alt_amsl_ft"],
                "alt_agl_ft": lv["alt_agl_ft"],
                "cc_pct": lv["cc_pct"],
                "clwc_gkg": lv["clwc_gkg"],
                "tke_m2s2": lv["tke_m2s2"],
                "t_c": lv["t_c"],
                "wind_kt": lv["wind_kt"],
                "wind_dir_true": lv["wind_dir_true"],
                "rain_mr_gkg": lv["rain_mr_gkg"],
                "snow_mr_gkg": lv["snow_mr_gkg"],
            }
            for lv in lvl_slice
        ]

        points_out.append({
            "idx": i,
            "frac": round(frac, 4),
            "dist_nm": round(frac * dist_nm, 1),
            "lat": plat,
            "lon": plon,
            "hour_idx": h_i,
            "valid_hhmm_utc": step["valid_hhmm_utc"],
            "valid_iso_utc": step["valid_iso_utc"],
            "orog_ft": orog_ft,
            "orog_m": sfc.get("model_orog_m") or 0,
            "ceiling_low_ft": c_low_agl,
            "ceiling_high_ft": c_high_agl,
            "ceiling_top_ft": step.get("ceiling_top_ft"),
            "ceiling_low_amsl_ft": (orog_ft + c_low_agl) if c_low_agl is not None else None,
            "ceiling_high_amsl_ft": (orog_ft + c_high_agl) if c_high_agl is not None else None,
            "ceiling_top_amsl_ft": (orog_ft + step["ceiling_top_ft"]) if step.get("ceiling_top_ft") is not None else None,
            "sct_base_amsl_ft": (orog_ft + step["sct_base_ft"]) if step.get("sct_base_ft") is not None else None,
            "iso0_ft": step.get("iso0_ft"),
            "blh_amsl_ft": (orog_ft + step["blh_ft"]) if step.get("blh_ft") is not None else None,
            "icing_sev": step.get("icing_sev", 0),
            "icing_base_amsl_ft": (orog_ft + step["icing_base_ft"]) if step.get("icing_base_ft") is not None else None,
            "icing_top_amsl_ft": (orog_ft + step["icing_top_ft"]) if step.get("icing_top_ft") is not None else None,
            "fzra_inversion": step.get("fzra_inversion", False),
            "virga": step.get("virga", False),
            "turb_sev": step.get("turb_sev", 0),
            "shear_sev": step.get("shear_sev", 0),
            "storm_prob_pct": step.get("storm_prob_pct", 0),
            "precip_mmh": step.get("precip_mmh", 0.0),
            "qnh_hpa": step.get("qnh_hpa"),
            "vis_est_m": step.get("vis_est_m"),
            "sfc_wind_kt": step.get("wind_kt"),
            "sfc_wind_dir": step.get("wind_dir_true"),
            "cruise_wind_kt": w_kt,
            "cruise_wind_dir": w_dir,
            "headwind_kt": round(hw_kt, 1),
            "crosswind_kt": round(xw_kt, 1),
            "wca_deg": round(wca_deg, 1),
            "gs_kt": round(gs_kt, 1),
            "verdict": ev["status"],
            "reasons": ev["reasons"],
            "is_aero_night": ev["is_aero_night"],
            "levels": cols,
        })

    avg_gs = sum(gs_samples) / max(1, len(gs_samples))
    ete_min = round((dist_nm / max(25.0, avg_gs)) * 60.0)
    mean_hw = round(sum(p["headwind_kt"] for p in points_out) / max(1, len(points_out)), 1)
    alternates = CATALOG.find_route_alternates(lat1, lon1, lat2, lon2, corridor_nm=20.0, limit=8)

    # Zero-extra-I/O cruise altitude comparator across standard VFR altitudes
    cand_alts = [2500, 3500, 4500, 5500, 6500, 7500, 8500, 9500]
    sel_alt_i = int(round(alt_ft))
    if sel_alt_i not in cand_alts:
        cand_alts.append(sel_alt_i)
        cand_alts.sort()
    alt_comp: List[Dict[str, Any]] = []
    trk_r = math.radians(track_true)
    tx, ty = math.sin(trk_r), math.cos(trk_r)
    for c_alt in cand_alts:
        if c_alt < max_terrain_ft + 500 and c_alt != sel_alt_i:
            continue
        gs_c = []
        hw_c = []
        cloudy_pts = 0
        ice_pts = 0
        worst_tke = 0.0
        for p_idx, p_obj in enumerate(points_out):
            lv_s = raw_lvl_slices[p_idx]
            nl = min(lv_s, key=lambda l: abs(l["alt_amsl_ft"] - c_alt))
            wu, wv = nl.get("u_kt"), nl.get("v_kt")
            if wu is not None and wv is not None:
                along = wu * tx + wv * ty
                gs_c.append(max(25.0, tas_kt + along))
                hw_c.append(-along)
            else:
                gs_c.append(tas_kt)
                hw_c.append(0.0)
            if (nl.get("cc_pct") or 0) >= 62:
                cloudy_pts += 1
            tc = nl.get("t_c")
            clwc = nl.get("clwc_gkg") or 0.0
            if tc is not None and -20.0 <= tc <= 0.0 and clwc >= 0.01:
                ice_pts += 1
            worst_tke = max(worst_tke, float(nl.get("tke_m2s2") or 0.0))

        mean_gs_c = sum(gs_c) / max(1, len(gs_c))
        mean_hw_c = sum(hw_c) / max(1, len(hw_c))
        min_clear = int(round(c_alt - max_terrain_ft))
        sc = semicircular_vfr_check(track_mag, c_alt)
        turb_lvl = 3 if worst_tke >= 3.5 else (2 if worst_tke >= 1.5 else (1 if worst_tke >= 0.5 else 0))
        cloud_pct = int(round((cloudy_pts / max(1, len(points_out))) * 100))
        st = "GO"
        if min_clear < 1000 or ice_pts >= 3 or turb_lvl >= 3 or cloud_pct >= 50:
            st = "NOGO"
        elif (sc["applies"] and not sc["compliant"]) or ice_pts >= 1 or turb_lvl >= 2 or cloud_pct >= 20:
            st = "CAUTION"
        alt_comp.append({
            "alt_ft": c_alt,
            "is_selected": c_alt == sel_alt_i,
            "semicircular_ok": (not sc["applies"]) or bool(sc["compliant"]),
            "avg_gs_kt": round(mean_gs_c, 1),
            "mean_headwind_kt": round(mean_hw_c, 1),
            "ete_min": round((dist_nm / max(25.0, mean_gs_c)) * 60.0),
            "min_clearance_ft": min_clear,
            "cloud_pct_route": cloud_pct,
            "icing_points": ice_pts,
            "worst_turb": turb_lvl,
            "status": st,
        })

    dep_step = points_out[0]
    arr_step = points_out[-1]
    return {
        "from": ap_from,
        "to": ap_to,
        "distance_nm": round(dist_nm, 1),
        "track_true_deg": round(track_true),
        "track_mag_deg": round(track_mag),
        "declination_deg": magnetic_declination_deg(mid_lat, mid_lon),
        "tas_kt": round(tas_kt),
        "cruise_alt_ft": round(alt_ft),
        "avg_gs_kt": round(avg_gs, 1),
        "mean_headwind_kt": mean_hw,
        "ete_min": ete_min,
        "dep_hour_idx": dep_i,
        "dep_hhmm_utc": dep_step["valid_hhmm_utc"],
        "arr_hhmm_utc": arr_step["valid_hhmm_utc"],
        "semicircular": semi,
        "worst_status": worst_status,
        "max_terrain_ft": max_terrain_ft,
        "min_ceiling_low_ft": min_ceil_low_ft,
        "has_icing": has_icing,
        "has_storm": has_storm,
        "byte_stats": {
            "unique_sfc_pts": len(seen_sfc),
            "unique_prof_pts": len(seen_prof),
            "total_bytes": total_bytes,
            "total_kb": round(total_bytes / 1024.0, 1),
        },
        "points": points_out,
        "alternates": alternates,
        "altitude_comparison": alt_comp,
    }


def _compact_station_obs(ident: str, lat: float, lon: float) -> Dict[str, Any]:
    obs = LIVE.get_station_obs(ident, lat, lon)
    return {
        "ident": ident,
        "metar": obs.get("metar"),
        "taf": obs.get("taf"),
        "nearest_metar": obs["nearest_metars"][0] if obs.get("nearest_metars") else None,
        "nearest_taf": obs.get("nearest_taf"),
    }


@app.get("/api/route")
def route_briefing(
    request: Request,
    from_id: str = Query(..., alias="from"),
    to_id: str = Query(..., alias="to"),
    tas_kt: float = Query(100.0, ge=40.0, le=300.0),
    alt_ft: float = Query(4500.0, ge=500.0, le=18000.0),
    dep_hour_idx: Optional[int] = Query(None),
    stay_hours: float = Query(3.0, ge=0.0, le=36.0),
    n_points: int = Query(25, ge=5, le=41),
    preset: str = Query("ulm_multiaxe"),
):
    if not STORE.is_ready:
        STORE.reload()
    if not STORE.is_ready:
        raise HTTPException(status_code=503, detail="Binaires AROME absents.")
    if not CATALOG.airports:
        CATALOG.reload()

    ap_a = CATALOG.get(from_id)
    ap_b = CATALOG.get(to_id)
    if ap_a is None:
        raise HTTPException(status_code=404, detail=f"Départ '{from_id}' introuvable.")
    if ap_b is None:
        raise HTTPException(status_code=404, detail=f"Arrivée '{to_id}' introuvable.")

    n_hours = STORE.sfc_meta["n_hours"]
    if dep_hour_idx is None:
        sfc_a = STORE.read_sfc_point(ap_a["lat"], ap_a["lon"])
        dep_hour_idx = _best_hour_index(sfc_a["hourly"])

    limits = resolve_limits(preset, _extract_limit_overrides(request))
    outbound = _compute_route_leg(ap_a, ap_b, dep_hour_idx, tas_kt, alt_ft, n_points, limits)

    ret_dep_idx = min(n_hours - 1, dep_hour_idx + int(math.ceil(outbound["ete_min"] / 60.0 + stay_hours)))
    inbound = _compute_route_leg(ap_b, ap_a, ret_dep_idx, tas_kt, alt_ft, n_points, limits)

    # Round-trip degradation & night alert
    rank = {"GO": 0, "CAUTION": 1, "NOGO": 2}
    ret_has_night = any(p.get("is_aero_night") for p in inbound["points"])
    out_has_night = any(p.get("is_aero_night") for p in outbound["points"])
    if not limits.get("allow_night") and ret_has_night and not out_has_night:
        roundtrip_alert = {
            "level": "NOGO",
            "message": f"Attention retour de nuit : le trajet {ap_b['ident']} -> {ap_a['ident']} ({inbound['dep_hhmm_utc']}–{inbound['arr_hhmm_utc']}) entre en nuit aéronautique.",
        }
    elif rank[inbound["worst_status"]] > rank[outbound["worst_status"]]:
        roundtrip_alert = {
            "level": inbound["worst_status"],
            "message": f"Dégradation prévue au retour ({inbound['dep_hhmm_utc']}–{inbound['arr_hhmm_utc']}) : {outbound['worst_status']} à l’aller -> {inbound['worst_status']} au retour.",
        }
    elif inbound["worst_status"] == "NOGO" and outbound["worst_status"] == "NOGO":
        roundtrip_alert = {
            "level": "NOGO",
            "message": "Conditions défavorables signalées sur l’aller comme sur le retour selon vos limites.",
        }
    elif inbound["worst_status"] == "CAUTION":
        roundtrip_alert = {
            "level": "CAUTION",
            "message": f"Vigilance recommandée sur le retour ({inbound['dep_hhmm_utc']}–{inbound['arr_hhmm_utc']}).",
        }
    else:
        roundtrip_alert = {
            "level": "OK",
            "message": "Pas de dégradation majeure détectée entre l’aller et le retour.",
        }

    dep_obs = _compact_station_obs(ap_a["ident"], float(ap_a["lat"]), float(ap_a["lon"]))
    arr_obs = _compact_station_obs(ap_b["ident"], float(ap_b["lat"]), float(ap_b["lon"]))

    sigmets, _ = LIVE.sigmets.get()
    return {
        "model": {
            "name": "AROME 0.025° (Météo-France)",
            "run_utc": STORE.sfc_meta["run_utc"],
            "run_age_min": _run_age_minutes(),
        },
        "limits": limits,
        "stay_hours": stay_hours,
        "outbound": outbound,
        "return": inbound,
        "roundtrip_alert": roundtrip_alert,
        "departure_obs": dep_obs,
        "arrival_obs": arr_obs,
        "sigmets": sigmets or [],
        "sera": SERA_REMINDERS,
    }


@app.get("/api/live")
def live_raw():
    metar_map, m_meta = LIVE.metars.get()
    taf_map, t_meta = LIVE.tafs.get()
    beacons, p_meta = LIVE.pioupiou.get()
    sigmets, s_meta = LIVE.sigmets.get()
    return {
        "fetched_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "metars": metar_map or {},
        "tafs": taf_map or {},
        "sigmets": sigmets or [],
        "pioupiou": beacons or [],
        "feed_status": {
            "metar": m_meta,
            "taf": t_meta,
            "pioupiou": p_meta,
            "sigmet": s_meta,
        },
    }


@app.get("/data/airports_fr.json")
def serve_airports_catalog():
    fpath = DATA_DIR / AIRPORTS_CACHE_NAME
    if not fpath.exists():
        raise HTTPException(status_code=404, detail=f"{AIRPORTS_CACHE_NAME} not found")
    return FileResponse(
        fpath,
        media_type="application/json",
        headers={
            "Cache-Control": "public, max-age=3600",
            "Access-Control-Allow-Origin": "*",
        },
    )


@app.get("/api/live/map")
def live_map():
    return LIVE.get_map_bundle()


# ==============================================================================
# TRUE HTTP RANGE (206 PARTIAL CONTENT) BINARY ENDPOINT
# ==============================================================================

_BIN_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, HEAD, OPTIONS",
    "Access-Control-Allow-Headers": "Range, Content-Type",
    "Access-Control-Expose-Headers": "Content-Range, Content-Length, Accept-Ranges, ETag",
}


@app.options("/bin/{filename}")
def options_binary_range(filename: str):
    if filename not in ALLOWED_BIN_FILES:
        raise HTTPException(status_code=404, detail="Unknown binary asset")
    return Response(status_code=204, headers=_BIN_CORS_HEADERS)


def _parse_range_header(range_header: str, file_size: int) -> Tuple[int, int]:
    if not range_header.startswith("bytes="):
        raise ValueError("Invalid range unit")
    spec = range_header[6:].split(",")[0].strip()
    start_s, end_s = spec.split("-", 1)
    if start_s == "":
        length = int(end_s)
        start = max(0, file_size - length)
        end = file_size - 1
    else:
        start = int(start_s)
        end = int(end_s) if end_s else file_size - 1
    if start < 0 or end >= file_size or start > end:
        raise IndexError("Range not satisfiable")
    return start, end


@app.get("/bin/{filename}")
def serve_binary_range(filename: str, request: Request):
    if filename not in ALLOWED_BIN_FILES:
        raise HTTPException(status_code=404, detail="Unknown binary asset")
    fpath = DATA_DIR / filename
    if not fpath.exists():
        raise HTTPException(status_code=404, detail=f"{filename} not found")

    file_size = fpath.stat().st_size
    range_header = request.headers.get("range")
    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "no-cache",
        **_BIN_CORS_HEADERS,
    }

    if not range_header:
        return FileResponse(fpath, headers=headers)

    try:
        start, end = _parse_range_header(range_header, file_size)
    except ValueError:
        raise HTTPException(status_code=400, detail="Malformed Range header")
    except IndexError:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{file_size}", "Accept-Ranges": "bytes", **_BIN_CORS_HEADERS},
        )

    length = end - start + 1

    def _iter_slice():
        chunk_sz = 64 * 1024
        with open(fpath, "rb") as f:
            f.seek(start)
            rem = length
            while rem > 0:
                data = f.read(min(chunk_sz, rem))
                if not data:
                    break
                rem -= len(data)
                yield data

    headers.update({
        "Content-Range": f"bytes {start}-{end}/{file_size}",
        "Content-Length": str(length),
    })
    media_type = "application/json" if filename.endswith(".json") else "application/octet-stream"
    return StreamingResponse(_iter_slice(), status_code=206, headers=headers, media_type=media_type)


# ==============================================================================
# COMPOSE WEB (WASMJS) STATIC ASSETS CATCH-ALL
# ==============================================================================

@app.get("/{asset_path:path}")
def serve_compose_asset(asset_path: str, request: Request):
    if asset_path.startswith(("api/", "bin/", "static/")):
        raise HTTPException(status_code=404, detail="Not found")
    dist = _compose_dist_dir()
    if dist is None:
        raise HTTPException(status_code=404, detail="Compose Web build absent")
    base = dist.resolve()
    target = (base / asset_path).resolve()
    if not str(target).startswith(str(base) + os.sep) or not target.is_file():
        raise HTTPException(status_code=404, detail="Asset not found")
    return _serve_compose_file(target, request)
