"""Editable pilot/aircraft profiles and transparent GO / CAUTION / NOGO evaluation."""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .physics import solar_ephemeris

DEFAULT_PRESETS: Dict[str, Dict[str, Any]] = {
    "ulm_multiaxe": {
        "id": "ulm_multiaxe",
        "label": "ULM Multiaxe",
        "description": "Sensible au vent travers, rafales, turbulence basse couche et piste herbe.",
        "max_wind_kt": 18,
        "max_gust_kt": 24,
        "max_xwind_kt": 12,
        "min_ceiling_ft": 2000,
        "min_vis_m": 5000,
        "max_storm_pct": 20,
        "max_turb_sev": 1,
        "allow_icing": False,
        "allow_night": False,
        "default_tas_kt": 85,
        "default_alt_ft": 2500,
    },
    "avion_ecole": {
        "id": "avion_ecole",
        "label": "Avion école (DR400 / C152)",
        "description": "Marges élève / solo prudentes sur plafond, visibilité et vent de travers.",
        "max_wind_kt": 20,
        "max_gust_kt": 28,
        "max_xwind_kt": 12,
        "min_ceiling_ft": 2500,
        "min_vis_m": 8000,
        "max_storm_pct": 20,
        "max_turb_sev": 1,
        "allow_icing": False,
        "allow_night": False,
        "default_tas_kt": 100,
        "default_alt_ft": 3500,
    },
    "avion_voyage": {
        "id": "avion_voyage",
        "label": "Avion voyage (180 ch / IFR léger)",
        "description": "Enveloppe croisière standard, vigilance givrage et orage.",
        "max_wind_kt": 28,
        "max_gust_kt": 36,
        "max_xwind_kt": 18,
        "min_ceiling_ft": 1500,
        "min_vis_m": 5000,
        "max_storm_pct": 30,
        "max_turb_sev": 2,
        "allow_icing": False,
        "allow_night": False,
        "default_tas_kt": 125,
        "default_alt_ft": 5500,
    },
    "vfr_nuit": {
        "id": "vfr_nuit",
        "label": "VFR Nuit",
        "description": "Vol de nuit autorisé — minima SERA relevés (plafond 1500 ft / visi 5–8 km).",
        "max_wind_kt": 22,
        "max_gust_kt": 30,
        "max_xwind_kt": 14,
        "min_ceiling_ft": 1500,
        "min_vis_m": 8000,
        "max_storm_pct": 15,
        "max_turb_sev": 2,
        "allow_icing": False,
        "allow_night": True,
        "default_tas_kt": 110,
        "default_alt_ft": 4500,
    },
}

SERA_REMINDERS = {
    "vfr_day_below_fl100": "VFR Jour (< FL100) : visi ≥ 5 km, 1 500 m horiz. / 1 000 ft vert. des nuages.",
    "vfr_day_below_3000": "VFR Jour (≤ 3 000 ft AMSL ou 1 000 ft ASFC, espace G) : visi ≥ 1 500 m (avion) / vue surface.",
    "vfr_night": "VFR Nuit (France) : visi ≥ 5 km (8 km au-dessus du FL100), plafond ≥ 1 500 ft AAL, piste balisée.",
    "semicircular": "Règle semi-circulaire (> 3 000 ft ASFC) : cap magnétique 000–179° -> impair + 500 ft ; 180–359° -> pair + 500 ft.",
    "min_height": "Hauteurs minimales de survol (SERA.5005) : 500 ft ASFC hors agglomération ; 1 000 ft (ou plus selon taille) au-dessus des zones peuplées / rassemblements.",
    "legal": "Outil d’aide à la décision complémentaire — ne remplace pas le briefing officiel Météo-France AéroWeb / SIA (NOTAM, SUP AIP, cartes TEMSI/WINTEM).",
}


def resolve_limits(preset_id: str, overrides: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    base = dict(DEFAULT_PRESETS.get(preset_id) or DEFAULT_PRESETS["ulm_multiaxe"])
    if overrides:
        for k in (
            "max_wind_kt",
            "max_gust_kt",
            "max_xwind_kt",
            "min_ceiling_ft",
            "min_vis_m",
            "max_storm_pct",
            "max_turb_sev",
        ):
            v = overrides.get(k)
            if v is not None:
                try:
                    base[k] = float(v)
                except (TypeError, ValueError):
                    pass
        for bk in ("allow_icing", "allow_night"):
            if bk in overrides and overrides[bk] is not None:
                base[bk] = bool(overrides[bk])
    return base


def _escalate(curr: str, level: str) -> str:
    order = {"GO": 0, "CAUTION": 1, "NOGO": 2}
    return level if order[level] > order[curr] else curr


def _round50(val: float) -> int:
    return int(round(val / 50.0) * 50)


def _fmt_alt_span_ft(base_ft: Optional[float], top_ft: Optional[float]) -> str:
    if base_ft is None:
        return "altitude"
    b50 = _round50(float(base_ft))
    if top_ft is None or abs(float(top_ft) - float(base_ft)) < 100.0:
        return f"~{b50} ft AGL"
    return f"{b50}–{_round50(float(top_ft))} ft AGL"


def evaluate_hour(
    step: Dict[str, Any],
    limits: Dict[str, Any],
    lat: float,
    lon: float,
    best_xwind_kt: Optional[float] = None,
    best_gust_xwind_kt: Optional[float] = None,
    has_lighted_runway: bool = False,
    grass_warning: Optional[Dict[str, Any]] = None,
    all_runways_grass: bool = False,
    max_flight_alt_ft: Optional[int] = None,
    profile_levels: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Evaluate one hourly AROME step against personal limits with transparent reasons."""
    status = "GO"
    reasons: List[Dict[str, str]] = []

    def add(sev: str, code: str, text: str) -> None:
        nonlocal status
        status = _escalate(status, sev)
        reasons.append({"severity": sev, "code": code, "text": text})

    # Wind & gusts
    w_kt = step.get("wind_kt")
    g_kt = step.get("gust_kt")
    if w_kt is not None:
        if w_kt > limits["max_wind_kt"]:
            add("NOGO", "WIND", f"Vent moyen {w_kt:.0f} kt > limite {limits['max_wind_kt']:.0f} kt")
        elif w_kt > limits["max_wind_kt"] * 0.8:
            add("CAUTION", "WIND", f"Vent moyen soutenu {w_kt:.0f} kt (marge < 20 %)")
    if g_kt is not None:
        if g_kt > limits["max_gust_kt"]:
            add("NOGO", "GUST", f"Rafales {g_kt:.0f} kt > limite {limits['max_gust_kt']:.0f} kt")
        elif g_kt > limits["max_gust_kt"] * 0.82:
            add("CAUTION", "GUST", f"Rafales proches de la limite ({g_kt:.0f} kt)")

    # Crosswind on best QFU
    if best_xwind_kt is not None:
        if best_xwind_kt > limits["max_xwind_kt"]:
            add("NOGO", "XWIND", f"Vent travers {best_xwind_kt:.0f} kt > limite {limits['max_xwind_kt']:.0f} kt")
        elif best_xwind_kt > limits["max_xwind_kt"] * 0.8:
            add("CAUTION", "XWIND", f"Vent travers marqué ({best_xwind_kt:.0f} kt)")
    if best_gust_xwind_kt is not None and best_gust_xwind_kt > limits["max_xwind_kt"] * 1.15:
        add("CAUTION", "XWIND_GUST", f"Travers rafale {best_gust_xwind_kt:.0f} kt")

    # Ceiling bracket [low_ft, high_ft] (rounded consistently to 50 ft)
    c_low = step.get("ceiling_low_ft")
    c_high = step.get("ceiling_high_ft")
    min_c = limits["min_ceiling_ft"]
    if c_high is not None:
        lo50 = _round50(float(c_low or 0))
        hi50 = _round50(float(c_high))
        if c_high < min_c:
            add("NOGO", "CEIL", f"Plafond estimé {lo50}–{hi50} ft < limite {min_c:.0f} ft")
        elif c_low is not None and c_low < min_c <= c_high:
            add("CAUTION", "CEIL", f"Fourchette plafond à cheval sur la limite ({lo50}–{hi50} ft)")
        elif c_high < min_c + 500:
            add("CAUTION", "CEIL", f"Plafond proche du minimum ({lo50}–{hi50} ft)")

    # Fog 10 m & estimated visibility
    if step.get("fog_10m"):
        add("NOGO", "FOG", "Brouillard modélisé à 10 m AGL (nébulosité ≥ 50 %)")
    vis_m = step.get("vis_est_m")
    if vis_m is not None:
        if vis_m < limits["min_vis_m"]:
            add("NOGO", "VIS", f"Visi estimée ~{vis_m} m < limite {limits['min_vis_m']:.0f} m")
        elif vis_m < limits["min_vis_m"] * 1.3 and vis_m < 10000:
            add("CAUTION", "VIS", f"Visi estimée modérée (~{vis_m} m)")

    # Storm / Convective
    storm = step.get("storm_prob_pct")
    if storm is not None:
        if storm >= limits["max_storm_pct"] + 15:
            add("NOGO", "STORM", f"Risque orageux élevé ({storm} %)")
        elif storm >= limits["max_storm_pct"]:
            add("CAUTION", "STORM", f"Risque convectif / orage ({storm} %)")

    # Icing & Freezing rain (FZRA always NOGO; SLW filtered by max_flight_alt_ft + 500 ft buffer)
    ice_sev = step.get("icing_sev", 0)
    ice_base = step.get("icing_base_ft")
    ice_relevant = (
        max_flight_alt_ft is None
        or ice_base is None
        or float(ice_base) <= float(max_flight_alt_ft) + 500.0
    )
    if step.get("fzra_inversion"):
        add("NOGO", "FZRA", "Inversion positive en altitude (risque pluie verglaçante FZRA)")
    elif ice_relevant and ice_sev >= 2 and not limits["allow_icing"]:
        add("CAUTION", "ICE", f"Givrage estimé modéré/fort ({_fmt_alt_span_ft(ice_base, step.get('icing_top_ft'))})")
    elif ice_relevant and ice_sev == 1 and not limits["allow_icing"]:
        add("CAUTION", "ICE", f"Givrage léger possible ({_fmt_alt_span_ft(ice_base, step.get('icing_top_ft'))})")

    # Turbulence (filtered by planned altitude band when profile levels are supplied) & Shear
    if max_flight_alt_ft is not None and profile_levels:
        band_tkes = [
            float(lv.get("tke_m2s2") or 0.0)
            for lv in profile_levels
            if (lv.get("alt_agl_ft") or 0) <= float(max_flight_alt_ft) + 500.0
        ]
        max_tke = max(band_tkes) if band_tkes else 0.0
        if max_tke >= 3.5:
            turb = 3
        elif max_tke >= 1.5:
            turb = 2
        elif max_tke >= 0.5:
            turb = 1
        else:
            turb = 0
    else:
        turb = step.get("turb_sev", 0)

    if turb >= 3 or turb > limits["max_turb_sev"] + 1:
        add("NOGO", "TURB", f"Turbulence TKE forte (niveau {turb}/3)")
    elif turb > limits["max_turb_sev"]:
        add("CAUTION", "TURB", f"Turbulence TKE marquée (niveau {turb}/3)")

    shear = step.get("shear_sev", 0)
    if shear >= 3:
        add("NOGO", "SHEAR", "Cisaillement 10 m->500 m sévère (≥ 30 kt)")
    elif shear == 2:
        add("CAUTION", "SHEAR", "Cisaillement 10 m->500 m modéré (20–30 kt)")

    # Grass-only airfield runway saturation
    if all_runways_grass and grass_warning:
        gl = grass_warning.get("level")
        tot = grass_warning.get("total_72h_mm")
        if gl == "NOGO":
            add("NOGO", "GRASS", f"Terrain 100 % herbe : piste probablement détrempée ({tot} mm / 72 h)")
        elif gl == "CAUTION":
            add("CAUTION", "GRASS", f"Terrain 100 % herbe : piste humide / grasse ({tot} mm / 72 h)")

    # Aeronautical night
    dt = datetime.fromtimestamp(step["valid_ts_utc"], tz=timezone.utc)
    eph = solar_ephemeris(lat, lon, dt)
    if eph["is_aero_night"]:
        if not limits["allow_night"]:
            add("NOGO", "NIGHT", f"Nuit aéronautique (jour {eph['aero_day_start_utc']}–{eph['aero_night_start_utc']} UTC)")
        elif not has_lighted_runway:
            add("CAUTION", "NIGHT_NOLIGHT", "Nuit aéro — piste non balisée dans OurAirports")

    if not reasons:
        reasons.append({"severity": "GO", "code": "OK", "text": "Tous les paramètres respectent les limites du profil."})

    return {
        "status": status,
        "reasons": reasons,
        "is_aero_night": eph["is_aero_night"],
    }
