"""Unit tests for TheMeteo Aero prototype (C decoder, physics, O(1) Protobuf, scoring)."""

from datetime import datetime, timezone
from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aero_proto.binary_io import (
    AviationBinaryStore,
    prof_wire_size,
    sfc_wire_size,
    write_aviation_binaries,
)
from aero_proto.constants import (
    ALL_HP_LEVELS_M,
    PROF_N_LAT,
    PROF_N_LEVELS,
    PROF_N_LON,
    SFC_LON_MIN,
    SFC_DELTA,
    SFC_N_LAT,
    SFC_N_LON,
    SFC_STEP_BYTES,
)
from aero_proto.grib_stream import (
    _fetch_package_block,
    detect_latest_complete_arome_run,
)
from aero_proto.live_feeds import (
    _decode_metar_structured,
    _decode_taf_periods,
    _decode_wx_string_fr,
)
from aero_proto.physics import (
    _compute_ceiling_and_clouds,
    _compute_iso0_amsl,
    _compute_vis_est_code,
    analyze_ceiling_detail,
    carb_icing_risk,
    compute_comfort_info,
    compute_flyable_windows,
    compute_fog_and_trend_insight,
    density_altitude_info,
    detect_vertical_diagnostics,
    estimate_qfe_hpa,
    estimate_vis_from_sfc_step,
    lcl_agl_ft,
    pack_prof_level,
    pack_sfc_step,
    recommend_flight_altitude,
    runway_sun_glare,
    runway_wind_components,
    semicircular_vfr_check,
    solar_ephemeris,
    solar_ephemeris_multi_days,
    takeoff_perf_estimate,
)
from aero_proto.scoring import evaluate_hour, resolve_limits


class TestPhysics(unittest.TestCase):
    def test_ceiling_overlap_and_flags(self):
        # Single tiny cell (1x1) across 25 levels
        cc = np.zeros((len(ALL_HP_LEVELS_M), 1, 1), dtype=np.float32)
        clwc = np.zeros_like(cc)
        orog = np.zeros((1, 1), dtype=np.float32)

        # Two separate 45% layers separated by clear gap -> random overlap = 1 - 0.55*0.55 = 0.6975 >= 0.625
        idx1 = ALL_HP_LEVELS_M.index(500)
        idx2 = ALL_HP_LEVELS_M.index(1000)
        cc[idx1, 0, 0] = 45.0
        clwc[idx1, 0, 0] = 0.05
        cc[idx2, 0, 0] = 45.0
        clwc[idx2, 0, 0] = 0.005  # thin

        res = _compute_ceiling_and_clouds(cc, clwc, None, None, None, orog)
        self.assertEqual(int(res["ceiling_high_m"][0, 0]), 1000)
        self.assertEqual(int(res["ceiling_low_m"][0, 0]), 875)
        meta = int(res["cloud_meta"][0, 0])
        self.assertTrue(meta & 0x40, "Expected overlap flag")
        self.assertTrue(meta & 0x20, "Expected thin cloud flag")
        self.assertEqual(int(res["sct_base_m"][0, 0]), 500)

    def test_ceiling_solid_bkn_and_layer2(self):
        cc = np.zeros((len(ALL_HP_LEVELS_M), 1, 1), dtype=np.float32)
        clwc = np.full_like(cc, 0.2)
        orog = np.zeros((1, 1), dtype=np.float32)
        cc[ALL_HP_LEVELS_M.index(750), 0, 0] = 80.0
        cc[ALL_HP_LEVELS_M.index(875), 0, 0] = 70.0
        cc[ALL_HP_LEVELS_M.index(1500), 0, 0] = 50.0  # distinct 2nd layer after clear gap

        res = _compute_ceiling_and_clouds(cc, clwc, None, None, None, orog)
        self.assertEqual(int(res["ceiling_low_m"][0, 0]), 625)
        self.assertEqual(int(res["ceiling_high_m"][0, 0]), 750)
        self.assertEqual(int(res["ceiling_top_m"][0, 0]), 875)
        self.assertEqual(int(res["layer2_base_m"][0, 0]), 1500)
        self.assertFalse(int(res["cloud_meta"][0, 0]) & 0x40)

    def test_iso0_interpolation(self):
        t2m = np.array([[10.0]], dtype=np.float32)
        t_agl = np.linspace(10.0, -10.0, len(ALL_HP_LEVELS_M), dtype=np.float32).reshape(-1, 1, 1)
        orog = np.array([[200.0]], dtype=np.float32)
        iso = _compute_iso0_amsl(t2m, t_agl, orog, [])
        val = int(iso[0, 0])
        self.assertGreater(val, 200)
        self.assertLess(val, 2000)

    def test_density_altitude_and_carb(self):
        da = density_altitude_info(elev_ft=1000, qnh_hpa=1000.0, temp_c=30.0)
        self.assertEqual(da["qnh_floor_hpa"], 1000)
        self.assertGreater(da["density_alt_ft"], 2500)
        carb = carb_icing_risk(12.0, 10.0)
        self.assertEqual(carb["level"], "SEVERE")

    def test_runway_wind_components(self):
        runways = [{
            "le_ident": "09",
            "he_ident": "27",
            "le_hdg_true": 90.0,
            "he_hdg_true": 270.0,
            "length_m": 1200,
            "surface": "ASP",
            "is_grass": False,
            "lighted": True,
        }]
        rw = runway_wind_components(120.0, 20.0, 28.0, runways, 48.7, 2.1)
        self.assertEqual(rw["best_qfu"]["qfu"], "09")
        self.assertAlmostEqual(rw["best_qfu"]["headwind_kt"], 17.3, delta=0.2)
        self.assertAlmostEqual(rw["best_qfu"]["crosswind_kt"], 10.0, delta=0.2)
        self.assertEqual(rw["best_qfu"]["crosswind_side"], "D")

    def test_solar_ephemeris_and_semicircular(self):
        dt_noon = datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc)
        eph_day = solar_ephemeris(48.8, 2.3, dt_noon)
        self.assertFalse(eph_day["is_aero_night"])
        dt_mid = datetime(2026, 12, 21, 23, 0, tzinfo=timezone.utc)
        eph_night = solar_ephemeris(48.8, 2.3, dt_mid)
        self.assertTrue(eph_night["is_aero_night"])

        sc_e = semicircular_vfr_check(90, 4500)
        self.assertFalse(sc_e["compliant"])
        self.assertIn(sc_e["suggested_ft"], (3500, 5500))
        sc_w = semicircular_vfr_check(270, 4500)
        self.assertTrue(sc_w["compliant"])


class TestBinaryIO(unittest.TestCase):
    def test_fixed_size_roundtrip_including_greenwich(self):
        n_hours = 48
        self.assertEqual(sfc_wire_size(n_hours), 1853)
        self.assertEqual(prof_wire_size(n_hours, PROF_N_LEVELS), 5781)

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            orog = np.full((SFC_N_LAT, SFC_N_LON), 150.0, dtype=np.float32)
            r24 = np.full((SFC_N_LAT, SFC_N_LON), 3.5, dtype=np.float32)
            r48 = np.full((SFC_N_LAT, SFC_N_LON), 1.0, dtype=np.float32)
            r72 = np.full((SFC_N_LAT, SFC_N_LON), 0.0, dtype=np.float32)
            sfc = np.zeros((SFC_N_LAT, SFC_N_LON, n_hours, SFC_STEP_BYTES), dtype=np.uint8)
            prof = np.zeros((PROF_N_LAT, PROF_N_LON, n_hours, PROF_N_LEVELS, 8), dtype=np.uint8)

            # Set a recognizable value on Greenwich meridian lon=0.0
            gx = int(round((0.0 - SFC_LON_MIN) / SFC_DELTA))
            sfc[100, gx, 0, 17:19] = np.frombuffer((10132).to_bytes(2, "little"), dtype=np.uint8)

            meta = write_aviation_binaries(
                run_iso="2026-12-27T09:00:00Z",
                run_ts_utc=1798362000,
                first_step_hour=1,
                n_hours=n_hours,
                orog_sfc_m=orog,
                rain_24h=r24,
                rain_48h=r48,
                rain_72h=r72,
                sfc_hourly=sfc,
                prof_cube=prof,
                out_dir=out_dir,
            )
            self.assertEqual(meta["sfc"]["file_size_bytes"], SFC_N_LAT * SFC_N_LON * 1853)
            self.assertEqual(meta["prof"]["file_size_bytes"], PROF_N_LAT * PROF_N_LON * 5781)

            store = AviationBinaryStore(data_dir=out_dir)
            pt = store.read_sfc_point(49.0, 0.0)
            self.assertEqual(pt["grid_lon"], 0.0)
            self.assertEqual(pt["byte_range"]["bytes"], 1853)
            self.assertEqual(pt["runway_precip_history"]["rain_24h_mm"], 3.5)
            self.assertAlmostEqual(pt["hourly"][0]["qnh_hpa"], 1013.2, delta=0.1)


class TestScoring(unittest.TestCase):
    def test_go_caution_nogo(self):
        lim = resolve_limits("ulm_multiaxe")
        day_ts = int(datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc).timestamp())
        base = {
            "valid_ts_utc": day_ts,
            "wind_kt": 8.0,
            "gust_kt": 12.0,
            "ceiling_low_ft": 4000,
            "ceiling_high_ft": 5000,
            "fog_10m": False,
            "vis_est_m": 10000,
            "storm_prob_pct": 0,
            "icing_sev": 0,
            "fzra_inversion": False,
            "turb_sev": 0,
            "shear_sev": 0,
        }
        res_go = evaluate_hour(base, lim, 48.7, 2.1, best_xwind_kt=4.0)
        self.assertEqual(res_go["status"], "GO")

        caution_step = dict(base, ceiling_low_ft=1800, ceiling_high_ft=2200)
        res_ca = evaluate_hour(caution_step, lim, 48.7, 2.1, best_xwind_kt=4.0)
        self.assertEqual(res_ca["status"], "CAUTION")

        nogo_step = dict(base, wind_kt=24.0, fzra_inversion=True)
        res_ng = evaluate_hour(nogo_step, lim, 48.7, 2.1, best_xwind_kt=15.0)
        self.assertEqual(res_ng["status"], "NOGO")
        codes = {r["code"] for r in res_ng["reasons"]}
        self.assertTrue({"WIND", "XWIND", "FZRA"}.issubset(codes))


class TestDiagnosticsAndDecoders(unittest.TestCase):
    def test_qfe_lcl_and_takeoff_perf(self):
        qfe = estimate_qfe_hpa(1013.25, 1000.0, 15.0)
        self.assertIsNotNone(qfe)
        self.assertLess(qfe, 1013.25)
        self.assertGreater(qfe, 965.0)
        self.assertEqual(lcl_agl_ft(18.0, 13.0), 2000)

        perf = takeoff_perf_estimate(elev_ft=1000, da_ft=3000, is_grass=True, grass_level="NOGO", headwind_kt=-5.0)
        self.assertGreater(perf["roll_factor"], 1.8)
        self.assertLess(perf["climb_pct_delta"], -15)

    def test_sun_glare_and_multiday_ephemeris(self):
        ends = [{"qfu": "09", "rwy_id": "09/27", "hdg_true": 90.0}]
        glare = runway_sun_glare(sun_az_deg=95.0, sun_el_deg=8.0, runway_ends=ends)
        self.assertEqual(len(glare), 1)
        self.assertEqual(glare[0]["severity"], "HIGH")
        self.assertEqual(runway_sun_glare(sun_az_deg=270.0, sun_el_deg=8.0, runway_ends=ends), [])
        days = solar_ephemeris_multi_days(48.8, 2.3, datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc), n_days=3)
        self.assertEqual(len(days), 3)
        self.assertEqual(days[0]["label"], "Aujourd’hui")
        self.assertEqual(days[1]["label"], "Demain")

    def test_vertical_diagnostics_and_inversion(self):
        prof = [
            {"label": "35 m AGL", "alt_agl_ft": 115, "alt_amsl_ft": 615, "t_c": 4.0, "td_c": 3.0, "wind_kt": 8.0, "wind_dir_true": 180, "cc_pct": 20, "clwc_gkg": 0.0, "tke_m2s2": 0.2},
            {"label": "250 m AGL", "alt_agl_ft": 820, "alt_amsl_ft": 1320, "t_c": 7.5, "td_c": 4.0, "wind_kt": 22.0, "wind_dir_true": 210, "cc_pct": 80, "clwc_gkg": 0.0, "tke_m2s2": 0.8},
            {"label": "500 m AGL", "alt_agl_ft": 1640, "alt_amsl_ft": 2140, "t_c": -2.0, "td_c": -2.5, "wind_kt": 18.0, "wind_dir_true": 220, "cc_pct": 95, "clwc_gkg": 0.15, "tke_m2s2": 1.1},
        ]
        diag = detect_vertical_diagnostics(prof, t2m_c=3.0, td2m_c=2.5, orog_m=150.0, lat=46.0, lon=5.0)
        self.assertGreaterEqual(len(diag["inversions"]), 1)
        self.assertEqual(diag["max_wind"]["label"], "250 m AGL")
        self.assertEqual(diag["levels"][2]["icing_level_sev"], 2)
        self.assertIsNotNone(diag["levels"][0]["wind_dir_mag"])

    def test_ceiling_detail_and_flyable_windows(self):
        step = {
            "ceiling_low_ft": 2000,
            "ceiling_high_ft": 2500,
            "ceiling_top_ft": 4000,
            "ceiling_is_overlap": True,
            "ceiling_soft_grad": True,
            "ceiling_thin_cloud": False,
            "fog_10m": False,
            "icing_sev": 0,
            "fzra_inversion": False,
            "storm_prob_pct": 0,
        }
        cd = analyze_ceiling_detail(step, orog_ft=500)
        self.assertTrue(cd["has_ceiling"])
        self.assertEqual(cd["low_amsl_ft"], 2500)
        self.assertTrue(cd["on_top_possible"])
        self.assertEqual(len(cd["flags_explained"]), 2)

        hrs = [
            {"verdict": "GO", "is_aero_night": False, "valid_iso_utc": "2026-12-27T10:00Z", "valid_hhmm_utc": "10:00Z", "day_label": "Sun 27/12", "ceiling_low_ft": 4000, "wind_kt": 8},
            {"verdict": "GO", "is_aero_night": False, "valid_iso_utc": "2026-12-27T11:00Z", "valid_hhmm_utc": "11:00Z", "day_label": "Sun 27/12", "ceiling_low_ft": 3500, "wind_kt": 10},
            {"verdict": "NOGO", "is_aero_night": False, "valid_iso_utc": "2026-12-27T12:00Z", "valid_hhmm_utc": "12:00Z", "day_label": "Sun 27/12", "ceiling_low_ft": 800, "wind_kt": 24},
        ]
        wins = compute_flyable_windows(hrs, allow_night=False)
        self.assertEqual(len(wins), 1)
        self.assertEqual(wins[0]["duration_h"], 2)
        self.assertEqual(wins[0]["status"], "GO")

    def test_wx_metar_and_taf_decoders(self):
        self.assertIn("faible", _decode_wx_string_fr("-RADZ"))
        self.assertIn("pluie", _decode_wx_string_fr("-RADZ"))
        self.assertIn("bruine", _decode_wx_string_fr("-RADZ"))
        self.assertIn("brouillard", _decode_wx_string_fr("FZFG"))

        raw_m = {
            "rawOb": "METAR LFLL 271630Z VRB03KT 9999 SCT018 BKN030 08/05 Q1024 TEMPO 5000 -RADZ BKN012",
            "wdir": "VRB",
            "wspd": 3,
            "wgst": None,
            "temp": 8,
            "dewp": 5,
            "wxString": "",
            "clouds": [{"cover": "SCT", "base": 1800}, {"cover": "BKN", "base": 3000}],
        }
        dec = _decode_metar_structured(raw_m, 9999, "≥ 10 km", age_min=20)
        self.assertEqual(dec["freshness"], "fresh")
        self.assertEqual(dec["wind_text"], "VRB / 3 kt")
        self.assertEqual(dec["spread_c"], 3.0)
        self.assertTrue(dec["trend"].startswith("TEMPO"))

        periods = _decode_taf_periods([
            {
                "timeFrom": 1798380000,
                "timeTo": 1798401600,
                "fcstChange": "TEMPO",
                "probability": 30,
                "wdir": 240,
                "wspd": 12,
                "wgst": 22,
                "visib": 3.11,
                "wxString": "-RA",
                "clouds": [{"cover": "BKN", "base": 2000}],
            }
        ])
        self.assertEqual(len(periods), 1)
        self.assertEqual(periods[0]["change_type"], "PROB30 TEMPO")
        self.assertEqual(periods[0]["wind_text"], "240° / 12 G22 kt")
        self.assertEqual(periods[0]["flt_cat"], "MVFR")

    def test_grass_scoring(self):
        lim = resolve_limits("ulm_multiaxe")
        day_ts = int(datetime(2026, 6, 21, 12, 0, tzinfo=timezone.utc).timestamp())
        base = {
            "valid_ts_utc": day_ts,
            "wind_kt": 6.0, "gust_kt": 10.0,
            "ceiling_low_ft": 4000, "ceiling_high_ft": 5000,
            "fog_10m": False, "vis_est_m": 10000,
            "storm_prob_pct": 0, "icing_sev": 0,
            "fzra_inversion": False, "turb_sev": 0, "shear_sev": 0,
        }
        gw = {"level": "NOGO", "label": "Piste détrempée", "total_72h_mm": 38.0}
        res_grass = evaluate_hour(base, lim, 48.7, 2.1, grass_warning=gw, all_runways_grass=True)
        self.assertEqual(res_grass["status"], "NOGO")
        self.assertIn("GRASS", {r["code"] for r in res_grass["reasons"]})
        # Paved alternative avoids grass NOGO
        res_mixed = evaluate_hour(base, lim, 48.7, 2.1, grass_warning=gw, all_runways_grass=False)
        self.assertEqual(res_mixed["status"], "GO")


class TestVisibilityModel(unittest.TestCase):
    def test_runtime_koschmieder_wind_fog_and_snow(self):
        # Breezy near-saturated without fog should stay VFR (>= 8 km)
        v_breezy = estimate_vis_from_sfc_step({
            "t2m_c": 7.0, "td2m_c": 6.5, "wind_kt": 8.0, "fog_10m": False,
            "precip_mmh": 0.0, "snow_mmh": 0.0, "vis_est_m": 3000,
        })
        self.assertGreaterEqual(v_breezy, 8000)

        # Fog at 10m drops visibility sharply
        v_fog = estimate_vis_from_sfc_step({
            "t2m_c": 5.0, "td2m_c": 5.0, "wind_kt": 2.0, "fog_10m": True,
            "precip_mmh": 0.0, "snow_mmh": 0.0, "vis_est_m": 200,
        })
        self.assertLessEqual(v_fog, 1200)

        # Snow reduces visibility far more than equal rain rate
        v_rain = estimate_vis_from_sfc_step({
            "t2m_c": 10.0, "td2m_c": 7.0, "wind_kt": 5.0, "fog_10m": False,
            "precip_mmh": 2.0, "snow_mmh": 0.0, "vis_est_m": 10000,
        })
        v_snow = estimate_vis_from_sfc_step({
            "t2m_c": 0.0, "td2m_c": -1.0, "wind_kt": 5.0, "fog_10m": False,
            "precip_mmh": 0.0, "snow_mmh": 2.0, "vis_est_m": 10000,
        })
        self.assertLess(v_snow, v_rain)
        self.assertLess(v_snow, 1500)

    def test_grid_koschmieder_continuous(self):
        cc = np.array([[0.0, 90.0]], dtype=np.float32)
        clwc = np.array([[0.0, 0.15]], dtype=np.float32)
        t = np.array([[8.0, 5.0]], dtype=np.float32)
        td = np.array([[7.5, 5.0]], dtype=np.float32)
        rh = np.array([[96.0, 100.0]], dtype=np.float32)
        tp = np.array([[0.0, 0.0]], dtype=np.float32)
        sn = np.array([[0.0, 0.0]], dtype=np.float32)
        w_breezy = np.array([[8.0, 2.0]], dtype=np.float32)
        cls = _compute_vis_est_code(cc, clwc, t, td, rh, tp, sn, wind_10m_kt=w_breezy)
        # Breezy non-fog cell stays high class (>=6 -> >=5000m); dense fog cell drops low (<=3 -> <=800m)
        self.assertGreaterEqual(int(cls[0, 0]), 6)
        self.assertLessEqual(int(cls[0, 1]), 3)


class TestLiveCDecoder(unittest.TestCase):
    def test_decode_real_sp2_block(self):
        run_dt = detect_latest_complete_arome_run(target_hours=6)
        pkg, arrays, stats = _fetch_package_block("SP2", run_dt, "00H06H", max_step=6)
        self.assertEqual(pkg, "SP2")
        self.assertIn(("orog", 0, 0), arrays)
        self.assertIn(("td2m", 1, 0), arrays)
        self.assertIn(("blh", 1, 0), arrays)
        self.assertIn(("cape", 1, 0), arrays)
        orog = arrays[("orog", 0, 0)]
        self.assertEqual(orog.shape, (SFC_N_LAT, SFC_N_LON))
        # Mont Blanc region should be > 2500 m, Atlantic Ocean near 0 m
        self.assertGreater(float(np.nanmax(orog)), 2500.0)
        self.assertLess(float(np.nanmin(orog)), 50.0)
        # Sanity check td2m in realistic Celsius range
        td1 = arrays[("td2m", 1, 0)]
        self.assertGreater(float(np.nanmedian(td1)), -25.0)
        self.assertLess(float(np.nanmedian(td1)), 35.0)
        self.assertGreater(stats["msgs_kept"], 20)


class TestPilotInsightsAndFlightBands(unittest.TestCase):
    def test_evaluate_hour_flight_band_icing_fzra_tke_and_rounding(self):
        lim = resolve_limits("ulm_multiaxe")
        # Noon UTC in late December -> aero day in France (LFPN)
        noon_ts = int(datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc).timestamp())
        base = {
            "valid_ts_utc": noon_ts,
            "wind_kt": 6.0, "gust_kt": 8.0,
            "ceiling_low_ft": 3100, "ceiling_high_ft": 3500,
            "fog_10m": False, "vis_est_m": 10000,
            "storm_prob_pct": 0,
            "icing_sev": 2, "icing_base_ft": 5500, "icing_top_ft": 5500,
            "fzra_inversion": False, "turb_sev": 3, "shear_sev": 0,
        }
        profile_levels = [
            {"alt_agl_ft": 1000, "tke_m2s2": 0.2, "icing_level_sev": 0, "cc_pct": 10, "wind_kt": 8.0, "wind_dir_mag": 240},
            {"alt_agl_ft": 6000, "tke_m2s2": 4.0, "icing_level_sev": 2, "cc_pct": 80, "wind_kt": 25.0, "wind_dir_mag": 260},
        ]

        # TdP cap (1500 ft + 500 = 2000 ft): high icing & high TKE ignored
        res_tpd = evaluate_hour(base, lim, 48.7, 2.1, max_flight_alt_ft=1500, profile_levels=profile_levels)
        codes_tpd = {r["code"] for r in res_tpd["reasons"]}
        self.assertNotIn("ICE", codes_tpd)
        self.assertNotIn("TURB", codes_tpd)
        self.assertEqual(res_tpd["status"], "GO")

        # FZRA must always trigger NOGO regardless of cap
        fzra_step = {**base, "fzra_inversion": True}
        res_fzra = evaluate_hour(fzra_step, lim, 48.7, 2.1, max_flight_alt_ft=1500, profile_levels=profile_levels)
        self.assertEqual(res_fzra["status"], "NOGO")
        self.assertIn("FZRA", {r["code"] for r in res_fzra["reasons"]})

        # Uncapped nav: single-level icing formatted as ~5500 ft AGL & ceiling rounded to 50 ft
        nav_step = {**base, "ceiling_low_ft": 1420, "ceiling_high_ft": 1830}
        res_nav = evaluate_hour(nav_step, lim, 48.7, 2.1, max_flight_alt_ft=None, profile_levels=profile_levels)
        reason_texts = {r["code"]: r["text"] for r in res_nav["reasons"]}
        self.assertIn("ICE", reason_texts)
        self.assertIn("~5500 ft AGL", reason_texts["ICE"])
        self.assertIn("1400–1850 ft", reason_texts["CEIL"])

    def test_recommend_flight_altitude(self):
        levels = [
            {"alt_agl_ft": 1000, "icing_level_sev": 0, "cc_pct": 10, "tke_m2s2": 0.4, "wind_kt": 12, "wind_dir_mag": 240},
            {"alt_agl_ft": 2500, "icing_level_sev": 0, "cc_pct": 20, "tke_m2s2": 0.2, "wind_kt": 9, "wind_dir_mag": 250},
            {"alt_agl_ft": 4500, "icing_level_sev": 2, "cc_pct": 90, "tke_m2s2": 2.1, "wind_kt": 30, "wind_dir_mag": 270},
        ]
        adv_ok = recommend_flight_altitude({"ceiling_low_ft": 6000, "wind_kt": 8}, levels, max_flight_alt_ft=5500)
        self.assertEqual(adv_ok["status"], "OK")
        self.assertEqual(adv_ok["recommended_agl_ft"], 2500)

        adv_low = recommend_flight_altitude({"ceiling_low_ft": 1020, "wind_kt": 8}, levels, max_flight_alt_ft=5500)
        self.assertEqual(adv_low["status"], "LOW_CEIL")
        self.assertIsNone(adv_low["recommended_agl_ft"])
        self.assertIn("1000 ft AGL", adv_low["label"])

    def test_compute_comfort_info_levels(self):
        eph_day = {"is_aero_night": False, "sun_elevation_deg": 25.0}
        calm = compute_comfort_info(
            {"wind_kt": 6, "gust_kt": 8, "blh_ft": 1500, "cape_jkg": 0, "shear_sev": 0},
            [{"alt_agl_ft": 1000, "tke_m2s2": 0.2}],
            eph_day,
        )
        self.assertEqual((calm["code"], calm["level"]), (0, "CALME"))

        brasse = compute_comfort_info(
            {"wind_kt": 10, "gust_kt": 18, "blh_ft": 3200, "cape_jkg": 150, "shear_sev": 0},
            [{"alt_agl_ft": 1500, "tke_m2s2": 0.7}],
            eph_day,
        )
        self.assertEqual((brasse["code"], brasse["level"]), (1, "BRASSÉ"))

        agite = compute_comfort_info(
            {"wind_kt": 14, "gust_kt": 29, "blh_ft": 3500, "cape_jkg": 300, "shear_sev": 2},
            [{"alt_agl_ft": 1500, "tke_m2s2": 2.0}],
            eph_day,
        )
        self.assertEqual((agite["code"], agite["level"]), (2, "AGITÉ"))

    def test_compute_fog_and_trend_insight(self):
        t0 = 1767000000
        clearing_hrs = [
            {"valid_ts_utc": t0, "fog_10m": True, "vis_est_m": 800, "ceiling_high_ft": 400},
            {"valid_ts_utc": t0 + 3600, "fog_10m": False, "vis_est_m": 4000, "ceiling_high_ft": 900},
            {"valid_ts_utc": t0 + 7200, "fog_10m": False, "vis_est_m": 10000, "ceiling_high_ft": 4000},
        ]
        cl = compute_fog_and_trend_insight(clearing_hrs, 0)
        self.assertEqual(cl["kind"], "CLEARING")
        self.assertEqual(cl["hour_idx"], 2)
        self.assertEqual(cl["ts_utc"], t0 + 7200)

        degrading_hrs = [
            {"valid_ts_utc": t0, "fog_10m": False, "vis_est_m": 10000, "ceiling_high_ft": 5000},
            {"valid_ts_utc": t0 + 3600, "fog_10m": True, "vis_est_m": 1200, "ceiling_high_ft": 500},
            {"valid_ts_utc": t0 + 7200, "fog_10m": False, "vis_est_m": 10000, "ceiling_high_ft": 4500},
        ]
        dg = compute_fog_and_trend_insight(degrading_hrs, 0)
        self.assertEqual(dg["kind"], "DEGRADING")
        self.assertEqual(dg["start_idx"], 1)
        self.assertEqual(dg["end_idx"], 2)

    def test_flyable_windows_plus_one_hour_end_ts(self):
        t_11 = int(datetime(2026, 12, 29, 11, 0, tzinfo=timezone.utc).timestamp())
        hrs = [
            {"step_hour": 10, "verdict": "NOGO", "is_aero_night": False, "day_label": "Mar 29/12", "valid_hhmm_utc": "10:00Z", "valid_iso_utc": "2026-12-29T10:00:00Z", "valid_ts_utc": t_11 - 3600},
            {"step_hour": 11, "verdict": "GO", "is_aero_night": False, "day_label": "Mar 29/12", "valid_hhmm_utc": "11:00Z", "valid_iso_utc": "2026-12-29T11:00:00Z", "valid_ts_utc": t_11},
            {"step_hour": 12, "verdict": "NOGO", "is_aero_night": False, "day_label": "Mar 29/12", "valid_hhmm_utc": "12:00Z", "valid_iso_utc": "2026-12-29T12:00:00Z", "valid_ts_utc": t_11 + 3600},
        ]
        wins = compute_flyable_windows(hrs)
        self.assertEqual(len(wins), 1)
        w = wins[0]
        self.assertEqual(w["duration_h"], 1)
        self.assertEqual(w["start_hhmm"], "11:00Z")
        self.assertEqual(w["end_hhmm"], "12:00Z")
        self.assertEqual(w["end_ts_utc"], t_11 + 3600)


if __name__ == "__main__":
    unittest.main()
