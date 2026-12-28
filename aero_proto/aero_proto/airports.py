"""OurAirports France + border airfields & runways catalog with fast search."""

import csv
import io
import json
import math
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import urllib.request

from .constants import (
    AIRPORTS_CACHE_NAME,
    DATA_DIR,
    M_TO_FT,
    SFC_LAT_MAX,
    SFC_LAT_MIN,
    SFC_LON_MAX,
    SFC_LON_MIN,
)
from .physics import haversine_nm, initial_bearing_deg, magnetic_declination_deg

AIRPORTS_CSV_URL = "https://ourairports.com/data/airports.csv"
RUNWAYS_CSV_URL = "https://ourairports.com/data/runways.csv"
_USER_AGENT = "TheMeteo-Aero-Proto/1.0 (+https://github.com/AstralArchitect)"

_GRASS_TOKENS = ("GRS", "GRASS", "TURF", "HERBE", "SOIL", "DIRT", "EARTH", "CLAY", "SAND", "GRAVEL", "UNPAVED", "TERRE")
_RWY_NUM_RE = re.compile(r"^(\d{1,2})")


def _is_grass_surface(surface: str) -> bool:
    s = (surface or "").upper()
    return any(tok in s for tok in _GRASS_TOKENS)


def _heading_from_ident(ident: str, lat: float, lon: float) -> Optional[float]:
    """Fallback heading from runway designator (mag * 10 -> approx true) when CSV heading is empty."""
    m = _RWY_NUM_RE.match((ident or "").strip())
    if not m:
        return None
    num = int(m.group(1))
    if not (1 <= num <= 36):
        return None
    mag = (num * 10.0) % 360.0
    # True = Mag + Declination (East positive)
    return (mag + magnetic_declination_deg(lat, lon)) % 360.0


def _to_float(val: str) -> Optional[float]:
    if not val:
        return None
    try:
        return float(val)
    except ValueError:
        return None


def download_and_build_airports(out_dir: Path = DATA_DIR) -> Dict[str, Any]:
    """Download OurAirports airports.csv + runways.csv and cache filtered France+border JSON."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cache_path = out_dir / AIRPORTS_CACHE_NAME

    print("[airports] Downloading OurAirports airports.csv ...")
    req_a = urllib.request.Request(AIRPORTS_CSV_URL, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req_a, timeout=45.0) as r:
        airports_raw = r.read().decode("utf-8", errors="replace")

    print("[airports] Downloading OurAirports runways.csv ...")
    req_r = urllib.request.Request(RUNWAYS_CSV_URL, headers={"User-Agent": _USER_AGENT})
    with urllib.request.urlopen(req_r, timeout=45.0) as r:
        runways_raw = r.read().decode("utf-8", errors="replace")

    airports_by_id: Dict[str, Dict[str, Any]] = {}
    for row in csv.DictReader(io.StringIO(airports_raw)):
        atype = row.get("type", "")
        if atype == "closed":
            continue
        lat = _to_float(row.get("latitude_deg", ""))
        lon = _to_float(row.get("longitude_deg", ""))
        if lat is None or lon is None:
            continue
        if not (SFC_LAT_MIN <= lat <= SFC_LAT_MAX and SFC_LON_MIN <= lon <= SFC_LON_MAX):
            continue
        ident = (row.get("icao_code") or row.get("ident") or "").strip().upper()
        if not ident:
            continue
        elev_ft = _to_float(row.get("elevation_ft", ""))
        elev_m = round(elev_ft / M_TO_FT) if elev_ft is not None else None
        airports_by_id[row["id"]] = {
            "id": row["id"],
            "ident": ident,
            "gps_code": (row.get("gps_code") or "").strip().upper(),
            "local_code": (row.get("local_code") or "").strip().upper(),
            "iata": (row.get("iata_code") or "").strip().upper(),
            "name": (row.get("name") or "").strip(),
            "municipality": (row.get("municipality") or "").strip(),
            "country": (row.get("iso_country") or "").strip().upper(),
            "type": atype,
            "lat": round(lat, 5),
            "lon": round(lon, 5),
            "elev_ft": round(elev_ft) if elev_ft is not None else None,
            "elev_m": elev_m,
            "runways": [],
        }

    rwy_count = 0
    for row in csv.DictReader(io.StringIO(runways_raw)):
        if row.get("closed") == "1":
            continue
        ap = airports_by_id.get(row.get("airport_ref", ""))
        if ap is None:
            continue
        len_ft = _to_float(row.get("length_ft", ""))
        wid_ft = _to_float(row.get("width_ft", ""))
        surf = (row.get("surface") or "").strip()
        le_id = (row.get("le_ident") or "").strip().upper()
        he_id = (row.get("he_ident") or "").strip().upper()
        le_hdg = _to_float(row.get("le_heading_degT", ""))
        he_hdg = _to_float(row.get("he_heading_degT", ""))
        hdg_estimated = False
        if le_hdg is None and le_id:
            le_hdg = _heading_from_ident(le_id, ap["lat"], ap["lon"])
            hdg_estimated = le_hdg is not None
        if he_hdg is None and he_id:
            if le_hdg is not None and hdg_estimated:
                he_hdg = (le_hdg + 180.0) % 360.0
            else:
                he_hdg = _heading_from_ident(he_id, ap["lat"], ap["lon"])
                hdg_estimated = hdg_estimated or (he_hdg is not None)
        if le_hdg is None and he_hdg is not None:
            le_hdg = (he_hdg + 180.0) % 360.0
        if he_hdg is None and le_hdg is not None:
            he_hdg = (le_hdg + 180.0) % 360.0

        ap["runways"].append({
            "le_ident": le_id,
            "he_ident": he_id,
            "le_hdg_true": round(le_hdg, 1) if le_hdg is not None else None,
            "he_hdg_true": round(he_hdg, 1) if he_hdg is not None else None,
            "hdg_estimated": hdg_estimated,
            "length_ft": round(len_ft) if len_ft is not None else None,
            "length_m": round(len_ft / M_TO_FT) if len_ft is not None else None,
            "width_m": round(wid_ft / M_TO_FT) if wid_ft is not None else None,
            "surface": surf or "UNK",
            "is_grass": _is_grass_surface(surf),
            "lighted": row.get("lighted") == "1",
        })
        rwy_count += 1

    # Prioritize France first, then larger airfields
    type_rank = {
        "large_airport": 0,
        "medium_airport": 1,
        "small_airport": 2,
        "seaplane_base": 3,
        "heliport": 4,
        "balloonport": 5,
    }
    airports_list = list(airports_by_id.values())
    airports_list.sort(
        key=lambda a: (
            0 if a["country"] == "FR" else 1,
            type_rank.get(a["type"], 9),
            a["ident"],
        )
    )

    payload = {
        "source": "OurAirports (Public Domain)",
        "count": len(airports_list),
        "runway_count": rwy_count,
        "airports": airports_list,
    }
    cache_path.write_text(json.dumps(payload, ensure_ascii=False))
    print(f"[airports] Cached {len(airports_list)} airfields ({rwy_count} runways) -> {cache_path}")
    return payload


class AirportCatalog:
    """In-memory fast lookup and spatial queries for airports/ULM strips."""

    def __init__(self, data_dir: Path = DATA_DIR):
        self.cache_path = Path(data_dir) / AIRPORTS_CACHE_NAME
        self.airports: List[Dict[str, Any]] = []
        self.by_ident: Dict[str, Dict[str, Any]] = {}
        self.reload()

    def reload(self) -> bool:
        if not self.cache_path.exists():
            return False
        data = json.loads(self.cache_path.read_text())
        self.airports = data.get("airports", [])
        self.by_ident = {}
        for ap in self.airports:
            self.by_ident[ap["ident"].upper()] = ap
            if ap.get("gps_code"):
                self.by_ident.setdefault(ap["gps_code"].upper(), ap)
            if ap.get("local_code"):
                self.by_ident.setdefault(ap["local_code"].upper(), ap)
        return True

    def get(self, ident: str) -> Optional[Dict[str, Any]]:
        if not ident:
            return None
        return self.by_ident.get(ident.strip().upper())

    def search(self, query: str, limit: int = 20, country: Optional[str] = None) -> List[Dict[str, Any]]:
        q = (query or "").strip().lower()
        if not q:
            defaults = ["LFPN", "LFLL", "LFBI", "LFMN", "LFKJ", "LFST", "LFRB", "LFBO", "LFOT", "LFNG", "LF3751"]
            res = [self.by_ident[d] for d in defaults if d in self.by_ident]
            if len(res) < limit:
                for ap in self.airports:
                    if ap not in res:
                        res.append(ap)
                    if len(res) >= limit:
                        break
            return res[:limit]

        scored: List[Tuple[int, Dict[str, Any]]] = []
        for ap in self.airports:
            if country and ap["country"] != country.upper():
                continue
            ident = ap["ident"].lower()
            local = ap.get("local_code", "").lower()
            name = ap["name"].lower()
            city = ap["municipality"].lower()
            iata = ap.get("iata", "").lower()
            score = -1
            if ident == q or local == q or (iata and iata == q):
                score = 100
            elif ident.startswith(q) or local.startswith(q):
                score = 80
            elif city.startswith(q):
                score = 65
            elif name.startswith(q):
                score = 60
            elif q in ident or q in local:
                score = 50
            elif q in city or q in name:
                score = 35
            if score < 0:
                continue
            if ap["country"] == "FR":
                score += 8
            if ap["type"] == "large_airport":
                score += 4
            elif ap["type"] == "medium_airport":
                score += 3
            elif ap["type"] == "small_airport":
                score += 2
            elif ap["type"] == "heliport":
                score -= 6
            if ap["runways"]:
                score += 2
            scored.append((score, ap))

        scored.sort(key=lambda pair: (-pair[0], pair[1]["ident"]))
        return [ap for _, ap in scored[:limit]]

    def find_nearest(
        self,
        lat: float,
        lon: float,
        limit: int = 5,
        min_runway_m: int = 0,
        exclude_idents: Optional[set] = None,
        max_dist_nm: float = 80.0,
        include_heliports: bool = False,
    ) -> List[Dict[str, Any]]:
        excl = {x.upper() for x in (exclude_idents or set())}
        out: List[Tuple[float, Dict[str, Any]]] = []
        for ap in self.airports:
            if ap["ident"] in excl:
                continue
            if not include_heliports and ap["type"] == "heliport":
                continue
            # Fast bounding filter
            if abs(ap["lat"] - lat) > max_dist_nm / 45.0 or abs(ap["lon"] - lon) > max_dist_nm / 30.0:
                continue
            if min_runway_m > 0:
                max_len = max((r.get("length_m") or 0 for r in ap["runways"]), default=0)
                if max_len < min_runway_m:
                    continue
            d = haversine_nm(lat, lon, ap["lat"], ap["lon"])
            if d <= max_dist_nm:
                brg = initial_bearing_deg(lat, lon, ap["lat"], ap["lon"])
                item = dict(ap)
                item["dist_nm"] = round(d, 1)
                item["bearing_true"] = round(brg)
                item["max_runway_m"] = max((r.get("length_m") or 0 for r in ap["runways"]), default=0)
                item["has_paved"] = any(not r.get("is_grass") for r in ap["runways"])
                out.append((d, item))
        out.sort(key=lambda x: x[0])
        return [item for _, item in out[:limit]]

    def find_route_alternates(
        self,
        lat1: float,
        lon1: float,
        lat2: float,
        lon2: float,
        corridor_nm: float = 20.0,
        limit: int = 8,
        min_runway_m: int = 400,
    ) -> List[Dict[str, Any]]:
        """Find suitable airfields near the great-circle track A -> B."""
        total_nm = max(1.0, haversine_nm(lat1, lon1, lat2, lon2))
        mid_lat = math.radians((lat1 + lat2) / 2.0)
        cos_l = max(0.3, math.cos(mid_lat))
        ax, ay = lon1 * cos_l * 60.0, lat1 * 60.0
        bx, by = lon2 * cos_l * 60.0, lat2 * 60.0
        dx, dy = bx - ax, by - ay
        seg_len2 = dx * dx + dy * dy
        if seg_len2 < 1e-6:
            return []

        found: List[Tuple[float, Dict[str, Any]]] = []
        for ap in self.airports:
            if ap["type"] == "heliport":
                continue
            max_len = max((r.get("length_m") or 0 for r in ap["runways"]), default=0)
            if max_len < min_runway_m:
                continue
            px, py = ap["lon"] * cos_l * 60.0, ap["lat"] * 60.0
            t = ((px - ax) * dx + (py - ay) * dy) / seg_len2
            if t < 0.08 or t > 0.92:
                continue
            proj_x, proj_y = ax + t * dx, ay + t * dy
            xtrack = math.hypot(px - proj_x, py - proj_y)
            if xtrack <= corridor_nm:
                item = dict(ap)
                item["along_track_nm"] = round(t * total_nm, 1)
                item["along_track_frac"] = round(t, 3)
                item["xtrack_nm"] = round(xtrack, 1)
                item["max_runway_m"] = max_len
                item["has_paved"] = any(not r.get("is_grass") for r in ap["runways"])
                found.append((t, item))

        # Keep best/longest evenly spaced along the route
        found.sort(key=lambda p: (round(p[0] * 5), -p[1]["max_runway_m"], p[1]["xtrack_nm"]))
        dedup: List[Dict[str, Any]] = []
        last_t = -1.0
        for t, item in found:
            if t - last_t >= 0.08 or len(dedup) < 3:
                dedup.append(item)
                last_t = t
            if len(dedup) >= limit:
                break
        dedup.sort(key=lambda x: x["along_track_nm"])
        return dedup
