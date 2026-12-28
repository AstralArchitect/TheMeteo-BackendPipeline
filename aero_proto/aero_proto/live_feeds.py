"""Thread-safe TTL cache for live open aviation feeds (METAR, TAF, SIGMET, Pioupiou, RainViewer)."""

from datetime import datetime, timezone
import json
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

from .constants import KMH_TO_KT
from .physics import haversine_nm, initial_bearing_deg

_USER_AGENT = "TheMeteo-Aero-Proto/1.0 (+https://github.com/AstralArchitect)"

NOAA_METAR_URL = "https://aviationweather.gov/api/data/metar?bbox=41,-5.5,51.5,10&format=json"
NOAA_TAF_URL = "https://aviationweather.gov/api/data/taf?bbox=41,-5.5,51.5,10&format=json"
NOAA_ISIGMET_URL = "https://aviationweather.gov/api/data/isigmet?format=json"
PIOUPIOU_URL = "https://api.pioupiou.fr/v1/live-with-meta/all"
RAINVIEWER_URL = "https://api.rainviewer.com/public/weather-maps.json"


def _fetch_json(url: str, timeout: float = 12.0) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", errors="replace"))


class _TTLCache:
    def __init__(self, ttl_s: float, loader):
        self.ttl_s = ttl_s
        self.loader = loader
        self._lock = threading.Lock()
        self._value: Any = None
        self._fetched_at: float = 0.0
        self._last_error: Optional[str] = None

    def get(self, force: bool = False) -> Tuple[Any, Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            stale = (self._value is None) or (now - self._fetched_at >= self.ttl_s) or force
            if stale:
                try:
                    self._value = self.loader()
                    self._fetched_at = time.monotonic()
                    self._last_error = None
                except Exception as exc:
                    self._last_error = str(exc)
            age_s = round(time.monotonic() - self._fetched_at, 1) if self._fetched_at > 0 else None
            return self._value, {"age_s": age_s, "error": self._last_error, "ok": self._value is not None}


def _compute_flight_category(visib_val: Any, clouds: Optional[List[Dict[str, Any]]]) -> str:
    """Compute FAA/ICAO-inspired flight category from METAR visibility (SM) & BKN/OVC ceiling (ft)."""
    vis_sm = None
    if isinstance(visib_val, (int, float)):
        vis_sm = float(visib_val)
    elif isinstance(visib_val, str):
        cleaned = visib_val.strip().replace("+", "")
        try:
            vis_sm = float(cleaned)
        except ValueError:
            vis_sm = None

    ceil_ft = None
    for c in (clouds or []):
        cov = (c.get("cover") or "").upper()
        base = c.get("base")
        if cov in ("BKN", "OVC", "VV") and isinstance(base, (int, float)):
            ceil_ft = base if ceil_ft is None else min(ceil_ft, base)

    if (ceil_ft is not None and ceil_ft < 500) or (vis_sm is not None and vis_sm < 1.0):
        return "LIFR"
    if (ceil_ft is not None and ceil_ft < 1000) or (vis_sm is not None and vis_sm < 3.0):
        return "IFR"
    if (ceil_ft is not None and ceil_ft <= 3000) or (vis_sm is not None and vis_sm <= 5.0):
        return "MVFR"
    return "VFR"


def _parse_iso_age_min(ts_val: Any) -> Optional[int]:
    now_ts = time.time()
    if isinstance(ts_val, (int, float)):
        return max(0, int(round((now_ts - float(ts_val)) / 60.0)))
    if isinstance(ts_val, str) and ts_val:
        try:
            s = ts_val.replace("Z", "+00:00")
            dt = datetime.fromisoformat(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return max(0, int(round((now_ts - dt.timestamp()) / 60.0)))
        except ValueError:
            return None
    return None


_WX_DESCRIPTORS = {
    "MI": "mince",
    "BC": "bancs de",
    "PR": "partiel",
    "DR": "chasse basse",
    "BL": "chasse haute",
    "SH": "averse de",
    "TS": "orage",
    "FZ": "verglaçant",
}

_WX_PHENOMENA = {
    "DZ": "bruine",
    "RA": "pluie",
    "SN": "neige",
    "SG": "neige en grains",
    "IC": "cristaux de glace",
    "PL": "granules de glace",
    "GR": "grêle",
    "GS": "grésil",
    "UP": "précip. inconnue",
    "BR": "brume",
    "FG": "brouillard",
    "FU": "fumée",
    "VA": "cendres volcaniques",
    "DU": "poussière",
    "SA": "sable",
    "HZ": "brume sèche",
    "PO": "tourbillon",
    "SQ": "grain",
    "FC": "trombe / tornade",
    "SS": "tempête de sable",
    "DS": "tempête de poussière",
}


def _decode_wx_string_fr(wx_str: str) -> str:
    """Decode ICAO present weather tokens (e.g. '-RADZ', 'TSRA', 'FG') into clear French."""
    s = (wx_str or "").strip().upper()
    if not s:
        return ""
    parts: List[str] = []
    for raw_tok in s.split():
        tok = raw_tok
        prefix = ""
        if tok.startswith("+"):
            prefix = "forte "
            tok = tok[1:]
        elif tok.startswith("-"):
            prefix = "faible "
            tok = tok[1:]
        elif tok.startswith("VC"):
            prefix = "au voisinage : "
            tok = tok[2:]
        if tok == "NSW":
            parts.append("fin temps significatif")
            continue
        desc_list: List[str] = []
        phen_list: List[str] = []
        idx = 0
        while idx + 2 <= len(tok):
            code = tok[idx:idx + 2]
            if code in _WX_DESCRIPTORS and not phen_list:
                desc_list.append(_WX_DESCRIPTORS[code])
            elif code in _WX_PHENOMENA:
                phen_list.append(_WX_PHENOMENA[code])
            else:
                phen_list.append(code)
            idx += 2
        phrase = " ".join(desc_list + phen_list).strip()
        if phrase:
            parts.append(f"{prefix}{phrase}".strip())
        else:
            parts.append(raw_tok)
    return " · ".join(parts)


def _extract_metar_trend(raw: str) -> Optional[str]:
    """Extract NOSIG or final BECMG/TEMPO trend from raw METAR."""
    r = (raw or "").strip()
    if not r:
        return None
    for marker in (" NOSIG", " BECMG ", " TEMPO "):
        pos = r.find(marker)
        if pos >= 0:
            return r[pos:].strip()
    return None


def _vis_to_meters(vis_raw: Any) -> Tuple[Optional[int], str]:
    if vis_raw is None:
        return None, "—"
    vis_sm = None
    is_plus = False
    if isinstance(vis_raw, (int, float)):
        vis_sm = float(vis_raw)
    elif isinstance(vis_raw, str):
        s = vis_raw.strip()
        is_plus = "+" in s
        try:
            vis_sm = float(s.replace("+", ""))
        except ValueError:
            return None, s
    if vis_sm is None:
        return None, "—"
    if is_plus or vis_sm >= 6.0:
        return 9999, "≥ 10 km"
    vm = int(round(vis_sm * 1609.34))
    if vm >= 1000:
        return vm, f"{vm / 1000:.1f} km".replace(".0 km", " km")
    return vm, f"{vm} m"


def _fmt_wind_text(wdir: Any, wspd: Any, wgst: Any) -> str:
    if wspd is None:
        return "—"
    try:
        spd_i = int(round(float(wspd)))
    except (TypeError, ValueError):
        return "—"
    if spd_i == 0 and (wdir in (None, 0, "0")):
        return "Calme"
    if isinstance(wdir, str):
        d_txt = wdir.upper()
    elif isinstance(wdir, (int, float)):
        d_txt = f"{int(round(float(wdir))) % 360:03d}°"
    else:
        d_txt = "VRB"
    gst_txt = ""
    if wgst is not None:
        try:
            gst_txt = f" G{int(round(float(wgst)))}"
        except (TypeError, ValueError):
            gst_txt = ""
    return f"{d_txt} / {spd_i}{gst_txt} kt"


def _fmt_clouds_list(clouds: Optional[List[Dict[str, Any]]]) -> List[str]:
    out: List[str] = []
    for c in (clouds or []):
        cov = (c.get("cover") or "").upper()
        if not cov:
            continue
        base = c.get("base")
        ctype = (c.get("type") or "").upper()
        suf = f" {ctype}" if ctype else ""
        if isinstance(base, (int, float)):
            out.append(f"{cov} {int(base):,} ft{suf}".replace(",", " "))
        else:
            out.append(f"{cov}{suf}")
    return out


def _fmt_epoch_short_utc(ts_val: Any) -> str:
    if not isinstance(ts_val, (int, float)):
        return "—"
    dt = datetime.fromtimestamp(float(ts_val), tz=timezone.utc)
    return dt.strftime("%d/%H:%MZ")


def _decode_metar_structured(m: Dict[str, Any], vis_m: Optional[int], vis_text: str, age_min: Optional[int]) -> Dict[str, Any]:
    raw = m.get("rawOb") or ""
    if age_min is None:
        freshness = "unknown"
    elif age_min <= 35:
        freshness = "fresh"
    elif age_min <= 70:
        freshness = "aging"
    else:
        freshness = "stale"
    temp_c = m.get("temp")
    dewp_c = m.get("dewp")
    spread_c = None
    if isinstance(temp_c, (int, float)) and isinstance(dewp_c, (int, float)):
        spread_c = round(float(temp_c) - float(dewp_c), 1)
    is_cavok = "CAVOK" in raw.upper()
    clouds_text = _fmt_clouds_list(m.get("clouds"))
    if is_cavok and not clouds_text:
        clouds_text = ["CAVOK (pas de nuages < 5 000 ft / pas de CB)"]
    return {
        "freshness": freshness,
        "wind_text": _fmt_wind_text(m.get("wdir"), m.get("wspd"), m.get("wgst")),
        "vis_text": "CAVOK (≥ 10 km)" if is_cavok else vis_text,
        "is_cavok": is_cavok,
        "wx_fr": _decode_wx_string_fr(m.get("wxString") or ""),
        "clouds_text": clouds_text,
        "spread_c": spread_c,
        "trend": _extract_metar_trend(raw),
    }


def _decode_taf_periods(fcsts: Optional[List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    periods: List[Dict[str, Any]] = []
    for f in (fcsts or []):
        if not isinstance(f, dict):
            continue
        chg = (f.get("fcstChange") or "BASE").upper()
        prob = f.get("probability")
        if prob is not None:
            chg_label = f"PROB{prob}" if chg == "BASE" else f"PROB{prob} {chg}"
        else:
            chg_label = chg
        vis_m, vis_text = _vis_to_meters(f.get("visib"))
        ws_h = f.get("wshearHgt")
        ws_text = None
        if ws_h is not None:
            ws_text = f"WS {int(ws_h):,} ft {f.get('wshearDir') or ''}/{f.get('wshearSpd') or ''} kt".replace(",", " ")
        clouds = f.get("clouds") or []
        periods.append({
            "change_type": chg_label,
            "is_base": chg == "BASE" and prob is None,
            "from_ts": f.get("timeFrom"),
            "to_ts": f.get("timeTo"),
            "from_utc": _fmt_epoch_short_utc(f.get("timeFrom")),
            "to_utc": _fmt_epoch_short_utc(f.get("timeTo")),
            "wind_text": _fmt_wind_text(f.get("wdir"), f.get("wspd"), f.get("wgst")),
            "vis_m": vis_m,
            "vis_text": vis_text,
            "wx_raw": f.get("wxString") or "",
            "wx_fr": _decode_wx_string_fr(f.get("wxString") or ""),
            "clouds_text": _fmt_clouds_list(clouds),
            "wind_shear_text": ws_text,
            "flt_cat": _compute_flight_category(f.get("visib"), clouds),
        })
    return periods


def _load_metars() -> Dict[str, Dict[str, Any]]:
    raw = _fetch_json(NOAA_METAR_URL)
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(raw, list):
        return out
    for m in raw:
        icao = (m.get("icaoId") or "").upper()
        if not icao:
            continue
        flt_cat = m.get("fltCat") or _compute_flight_category(m.get("visib"), m.get("clouds"))
        obs_time = m.get("obsTime") or m.get("reportTime")
        age_min = _parse_iso_age_min(obs_time)
        vis_raw = m.get("visib")
        vis_m, vis_text = _vis_to_meters(vis_raw)

        ceil_ft = None
        for c in (m.get("clouds") or []):
            cov = (c.get("cover") or "").upper()
            base = c.get("base")
            if cov in ("BKN", "OVC", "VV") and isinstance(base, (int, float)):
                ceil_ft = int(base) if ceil_ft is None else min(ceil_ft, int(base))

        out[icao] = {
            "icao": icao,
            "name": m.get("name") or icao,
            "lat": m.get("lat"),
            "lon": m.get("lon"),
            "obs_time_utc": m.get("reportTime") or m.get("receiptTime"),
            "obs_ts": m.get("obsTime"),
            "age_min": age_min,
            "raw": m.get("rawOb") or "",
            "flt_cat": flt_cat,
            "temp_c": m.get("temp"),
            "dewp_c": m.get("dewp"),
            "wdir": m.get("wdir"),
            "wspd_kt": m.get("wspd"),
            "wgst_kt": m.get("wgst"),
            "qnh_hpa": m.get("altim"),
            "vis_m": vis_m,
            "vis_raw": str(vis_raw) if vis_raw is not None else None,
            "wx_string": m.get("wxString") or "",
            "clouds": m.get("clouds") or [],
            "ceiling_ft": ceil_ft,
            "decoded": _decode_metar_structured(m, vis_m, vis_text, age_min),
            "source": "OFFICIEL / OBSERVÉ (NOAA AviationWeather)",
        }
    return out


def _load_tafs() -> Dict[str, Dict[str, Any]]:
    raw = _fetch_json(NOAA_TAF_URL)
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(raw, list):
        return out
    for t in raw:
        icao = (t.get("icaoId") or "").upper()
        if not icao:
            continue
        fcsts = t.get("fcsts") or []
        out[icao] = {
            "icao": icao,
            "name": t.get("name") or icao,
            "lat": t.get("lat"),
            "lon": t.get("lon"),
            "issue_time_utc": t.get("issueTime") or t.get("bulletinTime"),
            "age_min": _parse_iso_age_min(t.get("issueTime")),
            "valid_from": t.get("validTimeFrom"),
            "valid_to": t.get("validTimeTo"),
            "raw": t.get("rawTAF") or "",
            "fcsts": fcsts,
            "decoded_periods": _decode_taf_periods(fcsts),
            "source": "OFFICIEL (TAF NOAA AviationWeather)",
        }
    return out


def _load_sigmets() -> List[Dict[str, Any]]:
    raw = _fetch_json(NOAA_ISIGMET_URL)
    out: List[Dict[str, Any]] = []
    if not isinstance(raw, list):
        return out
    for s in raw:
        fir_id = (s.get("firId") or "").upper()
        coords = s.get("coords") or []
        flat_coords: List[Dict[str, Any]] = []
        for c in coords:
            if isinstance(c, dict):
                flat_coords.append(c)
            elif isinstance(c, list):
                for sub in c:
                    if isinstance(sub, dict):
                        flat_coords.append(sub)
        # Keep French FIRs (LF*) and anything overlapping our FR+border bbox
        in_bbox = fir_id.startswith("LF")
        if not in_bbox and flat_coords:
            for c in flat_coords:
                lat, lon = c.get("lat"), c.get("lon")
                if lat is not None and lon is not None and 39.5 <= lat <= 53.0 and -7.0 <= lon <= 12.0:
                    in_bbox = True
                    break
        if not in_bbox:
            continue
        coords = flat_coords
        out.append({
            "fir_id": fir_id,
            "fir_name": s.get("firName") or fir_id,
            "hazard": s.get("hazard") or "SIGMET",
            "qualifier": s.get("qualifier") or "",
            "base_ft": s.get("base"),
            "top_ft": s.get("top"),
            "dir": s.get("dir"),
            "spd_kt": s.get("spd"),
            "change": s.get("chng"),
            "valid_from": s.get("validTimeFrom"),
            "valid_to": s.get("validTimeTo"),
            "coords": coords,
            "raw": s.get("rawSigmet") or "",
            "is_france": fir_id.startswith("LF"),
            "source": "OFFICIEL (ISIGMET NOAA)",
        })
    return out


def _load_pioupiou() -> List[Dict[str, Any]]:
    raw = _fetch_json(PIOUPIOU_URL)
    features = raw.get("features") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
    if isinstance(raw, dict) and "data" in raw and isinstance(raw["data"], list):
        items = raw["data"]
    else:
        items = features
    out: List[Dict[str, Any]] = []
    now_ts = time.time()
    for it in items:
        if not isinstance(it, dict):
            continue
        loc = it.get("location") or {}
        meas = it.get("measurements") or {}
        meta = it.get("meta") or {}
        lat = loc.get("latitude")
        lon = loc.get("longitude")
        if lat is None or lon is None:
            continue
        if not (41.0 <= lat <= 51.5 and -5.5 <= lon <= 10.0):
            continue
        ts_str = meas.get("date")
        age_min = _parse_iso_age_min(ts_str)
        if age_min is None or age_min > 180:
            continue  # only fresh (< 3h) beacons
        avg_kmh = meas.get("wind_speed_avg")
        max_kmh = meas.get("wind_speed_max")
        min_kmh = meas.get("wind_speed_min")
        hdg = meas.get("wind_heading")
        if avg_kmh is None and max_kmh is None:
            continue
        out.append({
            "id": it.get("id"),
            "name": meta.get("name") or f"Pioupiou #{it.get('id')}",
            "lat": round(float(lat), 5),
            "lon": round(float(lon), 5),
            "wind_avg_kt": round(float(avg_kmh) * KMH_TO_KT, 1) if avg_kmh is not None else None,
            "wind_max_kt": round(float(max_kmh) * KMH_TO_KT, 1) if max_kmh is not None else None,
            "wind_min_kt": round(float(min_kmh) * KMH_TO_KT, 1) if min_kmh is not None else None,
            "wind_avg_kmh": round(float(avg_kmh), 1) if avg_kmh is not None else None,
            "wind_max_kmh": round(float(max_kmh), 1) if max_kmh is not None else None,
            "wind_dir": round(float(hdg)) if hdg is not None else None,
            "pressure_hpa": meas.get("pressure"),
            "age_min": age_min,
            "measured_at": ts_str,
            "source": "OBSERVÉ (Balise Pioupiou)",
        })
    return out


def _load_rainviewer() -> Dict[str, Any]:
    raw = _fetch_json(RAINVIEWER_URL, timeout=10.0)
    if not isinstance(raw, dict):
        return {"host": "", "past": [], "nowcast": []}
    radar = raw.get("radar") or {}
    return {
        "host": raw.get("host") or "https://tilecache.rainviewer.com",
        "generated": raw.get("generated"),
        "past": radar.get("past") or [],
        "nowcast": radar.get("nowcast") or [],
    }


class LiveAviationFeeds:
    def __init__(self):
        self.metars = _TTLCache(180.0, _load_metars)
        self.tafs = _TTLCache(300.0, _load_tafs)
        self.sigmets = _TTLCache(300.0, _load_sigmets)
        self.pioupiou = _TTLCache(180.0, _load_pioupiou)
        self.rainviewer = _TTLCache(180.0, _load_rainviewer)

    def get_station_obs(self, ident: str, lat: float, lon: float) -> Dict[str, Any]:
        """Return direct METAR/TAF if available, plus nearest 3 METARs and nearest 3 Pioupiou beacons."""
        metar_map, m_meta = self.metars.get()
        taf_map, t_meta = self.tafs.get()
        beacons, p_meta = self.pioupiou.get()
        sigmets, s_meta = self.sigmets.get()

        ident_u = (ident or "").upper()
        metar_map = metar_map or {}
        taf_map = taf_map or {}
        beacons = beacons or []
        sigmets = sigmets or []

        direct_metar = metar_map.get(ident_u)
        direct_taf = taf_map.get(ident_u)

        # Nearest METARs (for interpolation/context on grass airfields)
        near_m: List[Tuple[float, Dict[str, Any]]] = []
        for icao, m in metar_map.items():
            if m.get("lat") is None or m.get("lon") is None or icao == ident_u:
                continue
            d = haversine_nm(lat, lon, float(m["lat"]), float(m["lon"]))
            if d <= 120.0:
                item = dict(m)
                item["dist_nm"] = round(d, 1)
                item["bearing_true"] = round(initial_bearing_deg(lat, lon, float(m["lat"]), float(m["lon"])))
                near_m.append((d, item))
        near_m.sort(key=lambda x: x[0])

        # Nearest TAF if no direct TAF
        near_t: List[Tuple[float, Dict[str, Any]]] = []
        for icao, t in taf_map.items():
            if t.get("lat") is None or t.get("lon") is None or icao == ident_u:
                continue
            d = haversine_nm(lat, lon, float(t["lat"]), float(t["lon"]))
            if d <= 120.0:
                item = dict(t)
                item["dist_nm"] = round(d, 1)
                item["bearing_true"] = round(initial_bearing_deg(lat, lon, float(t["lat"]), float(t["lon"])))
                near_t.append((d, item))
        near_t.sort(key=lambda x: x[0])

        # Nearest Pioupiou beacons
        near_b: List[Tuple[float, Dict[str, Any]]] = []
        for b in beacons:
            d = haversine_nm(lat, lon, b["lat"], b["lon"])
            if d <= 55.0:
                item = dict(b)
                item["dist_nm"] = round(d, 1)
                item["bearing_true"] = round(initial_bearing_deg(lat, lon, b["lat"], b["lon"]))
                near_b.append((d, item))
        near_b.sort(key=lambda x: x[0])

        return {
            "metar": direct_metar,
            "taf": direct_taf,
            "nearest_metars": [x for _, x in near_m[:4]],
            "nearest_taf": near_t[0][1] if (not direct_taf and near_t) else None,
            "nearest_beacons": [x for _, x in near_b[:4]],
            "sigmets": sigmets,
            "feed_status": {
                "metar": m_meta,
                "taf": t_meta,
                "pioupiou": p_meta,
                "sigmet": s_meta,
            },
        }

    def get_map_bundle(self) -> Dict[str, Any]:
        metar_map, m_meta = self.metars.get()
        sigmets, s_meta = self.sigmets.get()
        beacons, p_meta = self.pioupiou.get()
        rv, rv_meta = self.rainviewer.get()
        return {
            "metars": list((metar_map or {}).values()),
            "sigmets": sigmets or [],
            "beacons": beacons or [],
            "rainviewer": rv or {"host": "", "past": [], "nowcast": []},
            "satellite_wms": {
                "url": "https://view.eumetsat.int/geoserver/wms",
                "layers": "mtg_fd:rgb_geocolour",
                "format": "image/png",
                "transparent": True,
                "attribution": "EUMETSAT Meteosat MTG",
            },
            "status": {
                "metar": m_meta,
                "sigmet": s_meta,
                "pioupiou": p_meta,
                "rainviewer": rv_meta,
            },
        }
