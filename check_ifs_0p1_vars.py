#!/usr/bin/env python3
"""
Script de vérification des variables et volumes ECMWF IFS 0.1° (0p1) via les fichiers .index.

Interroge uniquement les fichiers .index (NDJSON de quelques Ko, aucun téléchargement GRIB2)
sur les miroirs directs ECMWF (google, ecmwf, aws) pour auditer :
  1. IFS Court Terme (0p1) : oper/fc (-sfc et -pl) + enfo/pf (-sfc pour pluie/neige)
  2. IFS Moyen Terme (0p1) : enfo/pf (-sfc de H+36 à H+204)
"""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import requests

DIRECT_MIRROR_BASES: Dict[str, str] = {
    "google": "https://storage.googleapis.com/ecmwf-open-data",
    "ecmwf": "https://data.ecmwf.int/forecasts",
    "aws": "https://ecmwf-forecasts.s3.eu-central-1.amazonaws.com",
}
DEFAULT_MIRROR_ORDER: List[str] = ["google", "ecmwf", "aws"]

# Variables attendues (identiques à TheMeteoBackend/src/download_scripts/download_ifs.py)
SHORT_OPER_SFC_PARAMS: List[str] = [
    "2t", "2d", "10u", "10v", "msl", "tp", "sf", "tcc", "10fg", "mucape"
]
ACCUMULATED_AT_STEP0: Set[str] = {"tp", "sf", "10fg", "10fg3"}

SHORT_OPER_PL_PARAMS: List[str] = ["t", "w"]
SHORT_OPER_PL_LEVELS: List[int] = [925, 850, 700, 500]

SHORT_ENFO_SFC_PARAMS: List[str] = ["tp"]
SHORT_ENFO_INFO_PARAMS: List[str] = ["sf"]

MED_ENFO_BASE_PARAMS: List[str] = [
    "2t", "2d", "10u", "10v", "msl", "tp", "sf", "tcc"
]


def build_index_url(
    mirror: str,
    ymd: str,
    run_time: int,
    stream: str,
    step: int,
    levtype: str,
) -> str:
    """Construit l'URL exacte du fichier .index IFS 0p1."""
    base = DIRECT_MIRROR_BASES[mirror]
    if stream == "oper":
        eff_stream = "scda" if run_time in (6, 18) else "oper"
        file_type = "fc"
    else:
        eff_stream = "enfo"
        file_type = "ef"
    return (
        f"{base}/{ymd}/{run_time:02d}z/ifs/0p1/{eff_stream}/"
        f"{ymd}{run_time:02d}0000-{step}h-{eff_stream}-{file_type}-{levtype}.index"
    )


def fetch_index(
    session: requests.Session,
    mirrors: List[str],
    ymd: str,
    run_time: int,
    stream: str,
    step: int,
    levtype: str,
    timeout: int = 15,
) -> Tuple[List[Dict[str, Any]], str, str]:
    """Télécharge et parse un fichier .index NDJSON avec fallback entre miroirs."""
    last_err = ""
    for mirror in mirrors:
        url = build_index_url(mirror, ymd, run_time, stream, step, levtype)
        try:
            resp = session.get(url, timeout=timeout)
            if resp.status_code == 200:
                records: List[Dict[str, Any]] = []
                for line in resp.text.splitlines():
                    line = line.strip()
                    if not line:
                        continue
                    records.append(json.loads(line))
                if records:
                    return records, mirror, url
                last_err = f"{mirror}: index vide ({url})"
            else:
                last_err = f"{mirror}: HTTP {resp.status_code} ({url})"
        except Exception as exc:
            last_err = f"{mirror}: {exc} ({url})"
    raise RuntimeError(f"Impossible de récupérer l'index ({stream}/{levtype} +{step}h) : {last_err}")


def check_url_exists(session: requests.Session, url: str, timeout: int = 8) -> bool:
    """Vérifie par requête HEAD si un fichier .index est disponible."""
    try:
        resp = session.head(url, timeout=timeout)
        return resp.status_code == 200
    except Exception:
        return False


def resolve_latest_complete_run(
    session: requests.Session,
    mirrors: List[str],
    date_arg: Optional[str],
    time_arg: Optional[int],
) -> Tuple[str, int]:
    """
    Résout le run 00z ou 12z complet le plus récent (couvrant H+60 oper et H+204 enfo).
    """
    if date_arg and time_arg is not None:
        return date_arg, time_arg

    now_utc = datetime.now(timezone.utc)
    candidates: List[Tuple[str, int]] = []
    for day_offset in range(0, 3):
        dt = now_utc - timedelta(days=day_offset)
        ymd = dt.strftime("%Y%m%d")
        for rt in (12, 0):
            if time_arg is not None and rt != time_arg:
                continue
            if date_arg is not None and ymd != date_arg:
                continue
            run_dt = datetime(dt.year, dt.month, dt.day, rt, 0, tzinfo=timezone.utc)
            if run_dt <= now_utc:
                candidates.append((ymd, rt))

    for ymd, rt in candidates:
        for mirror in mirrors:
            url_oper = build_index_url(mirror, ymd, rt, "oper", 60, "sfc")
            url_enfo = build_index_url(mirror, ymd, rt, "enfo", 204, "sfc")
            if check_url_exists(session, url_oper) and check_url_exists(session, url_enfo):
                return ymd, rt

    raise RuntimeError(
        "Aucun run 00z/12z complet (oper +60h et enfo +204h) trouvé sur les miroirs dans les dernières 72h."
    )


def format_mb(total_bytes: int) -> str:
    return f"{total_bytes / (1024 * 1024):.2f} Mo"


def audit_oper_sfc(
    session: requests.Session,
    mirrors: List[str],
    ymd: str,
    run_time: int,
    steps: List[int],
) -> Tuple[bool, Dict[int, int], List[Dict[str, Any]]]:
    """Vérifie oper/fc -sfc sur les échéances demandées."""
    print("\n" + "=" * 80)
    print("1A. IFS COURT TERME (0p1) — Déterministe oper/fc Surface (-sfc)")
    print("=" * 80)
    all_ok = True
    bytes_by_step: Dict[int, int] = {}
    sample_records: List[Dict[str, Any]] = []

    for step in steps:
        records, mirror, _ = fetch_index(session, mirrors, ymd, run_time, "oper", step, "sfc")
        if step == 3:
            sample_records = records

        fc_records = [r for r in records if r.get("type") == "fc" and r.get("levtype") == "sfc"]
        by_param: Dict[str, List[Dict[str, Any]]] = {}
        for r in fc_records:
            p = r.get("param", "")
            by_param.setdefault(p, []).append(r)

        missing_req: List[str] = []
        absent_step0: List[str] = []
        step_bytes = 0

        for p in SHORT_OPER_SFC_PARAMS:
            recs = by_param.get(p, [])
            if not recs:
                if step == 0 and p in ACCUMULATED_AT_STEP0:
                    absent_step0.append(p)
                else:
                    missing_req.append(p)
            else:
                step_bytes += sum(int(r.get("_length", 0)) for r in recs)

        bytes_by_step[step] = step_bytes
        ok = len(missing_req) == 0
        all_ok = all_ok and ok
        icon = "✅" if ok else "❌"
        note_s0 = f" | absents attendus à +0h: {absent_step0}" if absent_step0 else ""
        miss_txt = f" | MANQUANTS: {missing_req}" if missing_req else ""
        print(
            f"  {icon} H+{step:03d}h [{mirror:6s}] : "
            f"{len(SHORT_OPER_SFC_PARAMS) - len(missing_req) - len(absent_step0)}/{len(SHORT_OPER_SFC_PARAMS)} params "
            f"({format_mb(step_bytes)}){note_s0}{miss_txt}"
        )

    return all_ok, bytes_by_step, sample_records


def audit_oper_pl(
    session: requests.Session,
    mirrors: List[str],
    ymd: str,
    run_time: int,
    steps: List[int],
) -> Tuple[bool, Dict[int, int], List[Dict[str, Any]]]:
    """Vérifie oper/fc -pl (niveaux de pression) sur les échéances demandées."""
    print("\n" + "=" * 80)
    print("1B. IFS COURT TERME (0p1) — Déterministe oper/fc Altitude (-pl)")
    print("=" * 80)
    all_ok = True
    bytes_by_step: Dict[int, int] = {}
    sample_records: List[Dict[str, Any]] = []
    expected_levels = {str(lv) for lv in SHORT_OPER_PL_LEVELS}

    for step in steps:
        records, mirror, _ = fetch_index(session, mirrors, ymd, run_time, "oper", step, "pl")
        if step == 3:
            sample_records = records

        pl_records = [r for r in records if r.get("type") == "fc" and r.get("levtype") == "pl"]
        found_pairs: Dict[Tuple[str, str], int] = {}
        for r in pl_records:
            key = (str(r.get("param", "")), str(r.get("levelist", "")))
            found_pairs[key] = found_pairs.get(key, 0) + int(r.get("_length", 0))

        missing_pairs: List[str] = []
        step_bytes = 0
        for p in SHORT_OPER_PL_PARAMS:
            for lv in sorted(expected_levels, key=int, reverse=True):
                if (p, lv) in found_pairs:
                    step_bytes += found_pairs[(p, lv)]
                else:
                    missing_pairs.append(f"{p}@{lv}")

        bytes_by_step[step] = step_bytes
        ok = len(missing_pairs) == 0
        all_ok = all_ok and ok
        icon = "✅" if ok else "❌"
        total_pairs = len(SHORT_OPER_PL_PARAMS) * len(SHORT_OPER_PL_LEVELS)
        miss_txt = f" | MANQUANTS: {missing_pairs}" if missing_pairs else ""
        print(
            f"  {icon} H+{step:03d}h [{mirror:6s}] : "
            f"{total_pairs - len(missing_pairs)}/{total_pairs} couples param@niveau "
            f"({format_mb(step_bytes)}){miss_txt}"
        )

    return all_ok, bytes_by_step, sample_records


def audit_enfo_sfc(
    session: requests.Session,
    mirrors: List[str],
    ymd: str,
    run_time: int,
    steps: List[int],
    title: str,
    required_params_fn,
    info_params: Optional[List[str]] = None,
    check_also_10fg_at_93_144: bool = False,
) -> Tuple[bool, Dict[int, int], Dict[int, List[Dict[str, Any]]]]:
    """Vérifie enfo/pf -sfc sur une liste d'échéances."""
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)
    all_ok = True
    bytes_by_step: Dict[int, int] = {}
    samples: Dict[int, List[Dict[str, Any]]] = {}

    for step in steps:
        records, mirror, _ = fetch_index(session, mirrors, ymd, run_time, "enfo", step, "sfc")
        if step in (3, 93):
            samples[step] = records

        pf_records = [r for r in records if r.get("type") == "pf" and r.get("levtype") == "sfc"]
        req_params = required_params_fn(step)

        param_members: Dict[str, Set[str]] = {}
        param_bytes: Dict[str, int] = {}
        for r in pf_records:
            p = str(r.get("param", ""))
            num = str(r.get("number", ""))
            param_members.setdefault(p, set()).add(num)
            param_bytes[p] = param_bytes.get(p, 0) + int(r.get("_length", 0))

        missing_or_incomplete: List[str] = []
        step_bytes = 0
        min_members = 50
        for p in req_params:
            members = param_members.get(p, set())
            if len(members) < 50:
                missing_or_incomplete.append(f"{p}({len(members)}/50)")
            min_members = min(min_members, len(members))
            step_bytes += param_bytes.get(p, 0)

        bytes_by_step[step] = step_bytes
        ok = len(missing_or_incomplete) == 0
        all_ok = all_ok and ok
        icon = "✅" if ok else "❌"

        extras: List[str] = []
        if info_params:
            for ip in info_params:
                im = len(param_members.get(ip, set()))
                ib = param_bytes.get(ip, 0)
                extras.append(f"info {ip}: {im}/50 ({format_mb(ib)})")

        if check_also_10fg_at_93_144 and 93 <= step <= 144:
            m_10fg = len(param_members.get("10fg", set()))
            m_10fg3 = len(param_members.get("10fg3", set()))
            extras.append(f"rafales 10fg3={m_10fg3}/50, 10fg={m_10fg}/50")

        extra_txt = f" | {'; '.join(extras)}" if extras else ""
        miss_txt = f" | INCOMPLETS: {missing_or_incomplete}" if missing_or_incomplete else ""
        print(
            f"  {icon} H+{step:03d}h [{mirror:6s}] : "
            f"membres min={min_members}/50 | {len(req_params)} params "
            f"({format_mb(step_bytes)}){extra_txt}{miss_txt}"
        )

    return all_ok, bytes_by_step, samples


def print_inventory(label: str, records: List[Dict[str, Any]], is_pl: bool = False) -> None:
    """Affiche l'inventaire complet des paramètres présents dans un .index."""
    if not records:
        print(f"\n  [Inventaire {label}] Aucune donnée disponible.")
        return

    if is_pl:
        by_param: Dict[str, Set[str]] = {}
        for r in records:
            by_param.setdefault(str(r.get("param", "")), set()).add(str(r.get("levelist", "")))
        print(f"\n  [Inventaire {label}] ({len(by_param)} paramètres) :")
        for p in sorted(by_param):
            levels = sorted(by_param[p], key=lambda x: int(x) if x.isdigit() else 0, reverse=True)
            print(f"    - {p:8s} : niveaux {levels}")
    else:
        types = sorted({str(r.get("type", "")) for r in records})
        params = sorted({str(r.get("param", "")) for r in records})
        print(f"\n  [Inventaire {label}] types={types}, {len(params)} paramètres :")
        print(f"    {', '.join(params)}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Audit des variables et tailles ECMWF IFS 0.1° (0p1) via fichiers .index."
    )
    parser.add_argument("--source", choices=["google", "ecmwf", "aws"], default="google",
                        help="Miroir prioritaire (défaut: google)")
    parser.add_argument("--date", type=str, default=None,
                        help="Date du run YYYYMMDD (défaut: dernier run 00z/12z complet)")
    parser.add_argument("--time", type=int, choices=[0, 6, 12, 18], default=None,
                        help="Heure du run UTC (défaut: 00 ou 12)")
    args = parser.parse_args()

    mirrors = [args.source] + [m for m in DEFAULT_MIRROR_ORDER if m != args.source]

    session = requests.Session()
    session.headers.update({"User-Agent": "TheMeteoBackend-Audit-0p1/1.0"})

    try:
        ymd, run_time = resolve_latest_complete_run(session, mirrors, args.date, args.time)
    except Exception as exc:
        print(f"❌ ERREUR : {exc}", file=sys.stderr)
        return 1

    print("=" * 80)
    print(f"AUDIT ECMWF IFS 0.1° (0p1) — Run {ymd} {run_time:02d}z (miroirs: {', '.join(mirrors)})")
    print("=" * 80)

    short_oper_steps = [0, 3, 24, 48, 60]
    short_enfo_steps = [3, 24, 48, 60]
    med_enfo_steps = [36, 48, 72, 93, 120, 144, 150, 168, 204]

    ok_1a, bytes_1a, sample_oper_sfc = audit_oper_sfc(session, mirrors, ymd, run_time, short_oper_steps)
    ok_1b, bytes_1b, sample_oper_pl = audit_oper_pl(session, mirrors, ymd, run_time, short_oper_steps)
    ok_1c, bytes_1c, samples_enfo_short = audit_enfo_sfc(
        session,
        mirrors,
        ymd,
        run_time,
        short_enfo_steps,
        "1C. IFS COURT TERME (0p1) — Ensemble enfo/pf Surface (-sfc, pluie 1 point)",
        lambda _s: SHORT_ENFO_SFC_PARAMS,
        info_params=SHORT_ENFO_INFO_PARAMS,
    )

    def med_params_for_step(step: int) -> List[str]:
        gust = "10fg3" if (93 <= step <= 144) else "10fg"
        return MED_ENFO_BASE_PARAMS + [gust]

    ok_2, bytes_2, samples_enfo_med = audit_enfo_sfc(
        session,
        mirrors,
        ymd,
        run_time,
        med_enfo_steps,
        "2. IFS MOYEN TERME (0p1) — Ensemble enfo/pf Surface (-sfc, H+36 à H+204)",
        med_params_for_step,
        check_also_10fg_at_93_144=True,
    )

    print("\n" + "=" * 80)
    print("3. INVENTAIRE COMPLET DES PARAMÈTRES DISPONIBLES EN 0p1")
    print("=" * 80)
    print_inventory("oper-fc-sfc (+3h)", sample_oper_sfc, is_pl=False)
    print_inventory("oper-fc-pl (+3h)", sample_oper_pl, is_pl=True)
    print_inventory("enfo-ef-sfc (+3h)", samples_enfo_short.get(3, []), is_pl=False)
    print_inventory("enfo-ef-sfc (+93h)", samples_enfo_med.get(93, []), is_pl=False)

    # Estimation des volumes par run complet (00z/12z)
    # Court terme : 0h..60h par pas de 3h -> 1 pas à +0h, 20 pas de +3h à +60h
    avg_oper_sfc_nonzero = sum(v for k, v in bytes_1a.items() if k > 0) / max(1, len([k for k in bytes_1a if k > 0]))
    avg_oper_pl = sum(bytes_1b.values()) / max(1, len(bytes_1b))
    avg_enfo_tp = sum(bytes_1c.values()) / max(1, len(bytes_1c))

    est_short_oper_bytes = bytes_1a.get(0, 0) + 20 * avg_oper_sfc_nonzero + 21 * avg_oper_pl
    est_short_enfo_bytes = 20 * avg_enfo_tp
    est_short_total_bytes = est_short_oper_bytes + est_short_enfo_bytes

    # Moyen terme : 36h..144h par pas de 3h (37 pas) + 150h..204h par pas de 6h (10 pas) = 47 pas
    avg_med_step_bytes = sum(bytes_2.values()) / max(1, len(bytes_2))
    est_med_total_bytes = 47 * avg_med_step_bytes

    print("\n" + "=" * 80)
    print("4. ESTIMATION DES VOLUMES À TÉLÉCHARGER PAR RUN COMPLET (00z / 12z)")
    print("=" * 80)
    print(f"  • Court Terme (H+00..H+60, 21 pas oper sfc+pl) : ~{est_short_oper_bytes / (1024**3):.2f} Go")
    print(f"  • Court Terme (H+03..H+60, 20 pas enfo tp 50m)  : ~{est_short_enfo_bytes / (1024**3):.2f} Go")
    print(f"    => TOTAL COURT TERME                          : ~{est_short_total_bytes / (1024**3):.2f} Go / run")
    print(f"  • Moyen Terme (H+36..H+204, 47 pas enfo 50m)    : ~{est_med_total_bytes / (1024**3):.2f} Go / run")
    print(f"    => TOTAL COMBINÉ (Court + Moyen Terme)        : ~{(est_short_total_bytes + est_med_total_bytes) / (1024**3):.2f} Go / run")

    print("\n" + "=" * 80)
    print("RÉSUMÉ GLOBAL")
    print("=" * 80)
    print(f"  • 1A Court Terme oper-sfc : {'✅ OK' if ok_1a else '❌ MANQUANTS'}")
    print(f"  • 1B Court Terme oper-pl  : {'✅ OK' if ok_1b else '❌ MANQUANTS'}")
    print(f"  • 1C Court Terme enfo-tp  : {'✅ OK' if ok_1c else '❌ MANQUANTS'}")
    print(f"  • 2  Moyen Terme enfo-sfc : {'✅ OK' if ok_2 else '❌ MANQUANTS'}")

    return 0 if (ok_1a and ok_1b and ok_1c and ok_2) else 2


if __name__ == "__main__":
    sys.exit(main())
