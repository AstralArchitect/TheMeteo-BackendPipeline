#!/usr/bin/env python3
"""Unit and live 1-block integration tests for AROME_ALT (arome_alt.bin)."""

from datetime import datetime, timezone
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import unittest

BACKEND_ROOT = Path(__file__).resolve().parents[1]
AERO_ROOT = BACKEND_ROOT.parent / "aero_proto"
for p in (str(BACKEND_ROOT), str(AERO_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from aero_proto.aviation_pb2 import AltProfileAeroPayload  # noqa: E402
from src.AROME_ALT.create_arome_alt import (  # noqa: E402
    _coords_to_yx,
    build_final_arome_alt_bin,
)
from src.c_bridge.short_term.arome_alt_c import (  # noqa: E402
    AROME_ALT_N_HOURS,
    AROME_ALT_TOTAL_BYTES,
    HIGH_AERO_BYTE_SIZE,
    HIGH_METEO_BYTE_SIZE,
    HIGH_N_LAT,
    HIGH_N_LON,
    HIGH_PL_LEVELS_HPA,
    HIGH_POINT_BYTE_SIZE,
    HIGH_SECTION_OFFSET,
    LOW_AERO_BYTE_SIZE,
    LOW_AGL_LEVELS_M,
    LOW_METEO_BYTE_SIZE,
    LOW_N_LAT,
    LOW_N_LON,
    LOW_POINT_BYTE_SIZE,
    LOW_SECTION_OFFSET,
)
from src.download_scripts.download_arome_alt import detect_latest_arome_alt_s3_run  # noqa: E402
from src.proto.themeteo_pb2 import AltProfileMeteoPayload  # noqa: E402


class TestAromeAlt(unittest.TestCase):
    def test_exact_wire_sizes(self) -> None:
        self.assertEqual(AROME_ALT_N_HOURS, 52)
        self.assertEqual(len(LOW_AGL_LEVELS_M), 12)
        self.assertEqual(len(HIGH_PL_LEVELS_HPA), 9)
        self.assertEqual(LOW_N_LAT, 717)
        self.assertEqual(LOW_N_LON, 1121)
        self.assertEqual(HIGH_N_LAT, 180)
        self.assertEqual(HIGH_N_LON, 281)

        self.assertEqual(LOW_METEO_BYTE_SIZE, 3141)
        self.assertEqual(LOW_AERO_BYTE_SIZE, 1875)
        self.assertEqual(LOW_POINT_BYTE_SIZE, 5016)
        self.assertEqual(LOW_SECTION_OFFSET, 0)

        self.assertEqual(HIGH_METEO_BYTE_SIZE, 2361)
        self.assertEqual(HIGH_AERO_BYTE_SIZE, 1407)
        self.assertEqual(HIGH_POINT_BYTE_SIZE, 3768)
        self.assertEqual(HIGH_SECTION_OFFSET, 4_031_645_112)
        self.assertEqual(AROME_ALT_TOTAL_BYTES, 4_222_230_552)

        # Verify generated protobuf encoders match fixed wire layout
        m_low = AltProfileMeteoPayload(header=b"\x00" * 16, profile_cube=b"\x00" * (52 * 12 * 5))
        a_low = AltProfileAeroPayload(aero_cube=b"\x00" * (52 * 12 * 3))
        self.assertEqual(len(m_low.SerializeToString()), LOW_METEO_BYTE_SIZE)
        self.assertEqual(len(a_low.SerializeToString()), LOW_AERO_BYTE_SIZE)

        m_high = AltProfileMeteoPayload(header=b"\x00" * 16, profile_cube=b"\x00" * (52 * 9 * 5))
        a_high = AltProfileAeroPayload(aero_cube=b"\x00" * (52 * 9 * 3))
        self.assertEqual(len(m_high.SerializeToString()), HIGH_METEO_BYTE_SIZE)
        self.assertEqual(len(a_high.SerializeToString()), HIGH_AERO_BYTE_SIZE)

    def test_live_one_block_end_to_end(self) -> None:
        tmpdir = Path(tempfile.mkdtemp(prefix="arome_alt_test_"))
        try:
            run_iso, _ = detect_latest_arome_alt_s3_run()
            run_dt = datetime.strptime(run_iso, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            run_hour = run_dt.hour

            out_bin = tmpdir / "arome_alt.bin"
            out_meta = tmpdir / "arome_alt_metadata.json"
            res = build_final_arome_alt_bin(
                output_bin=out_bin,
                output_meta=out_meta,
                target_run=run_iso,
                threads=6,
                max_blocks=1,
            )
            meta = res["meta"]
            self.assertEqual(out_bin.stat().st_size, 4_222_230_552)
            self.assertTrue(meta["has_orog"])

            # Verify expected message count for 1 block (00H06H):
            # SP2: 1 orog
            # HP1: 7 steps (0..6) * 12 lvls * 4 vars = 336
            # HP2: 6 steps (1..6) cc (or 7 if bpv!=0 at 0) + 7 steps * 12 lvls * 4 vars (clwc,tke,rain,snow)
            # IP1: 7 steps * 9 lvls * 4 vars = 252
            # IP2: >= 6 steps * 9 lvls * 4 vars
            # IP4: 7 steps * 9 lvls * 1 var = 63
            ingested = res["c_stats"]["n_messages_ingested"]
            self.assertGreaterEqual(ingested, 1100, f"Too few messages ingested ({ingested}) — check missing PL/AGL levels!")

            # Pick a populated forecast hour slot inside block 00H06H and an unpopulated slot
            pop_slot = run_hour + 1
            unpop_slot = (run_hour + 20) if (run_hour + 20) < 52 else 0
            if unpop_slot == run_hour:
                unpop_slot = max(0, run_hour - 1) if run_hour > 0 else 51

            with open(out_bin, "rb") as f:
                for sec_name in ("low", "high"):
                    sec = meta["sections"][sec_name]
                    sec_off = int(sec["offset_bytes"])
                    _, nx = sec["spatial_shape"]
                    m_sz = int(sec["meteo_byte_size"])
                    a_sz = int(sec["aero_byte_size"])
                    pt_sz = int(sec["point_byte_size"])
                    n_lvl = len(sec["levels"])

                    for label, lat, lon in [
                        ("NW", 55.4, -12.0),
                        ("Greenwich", 48.8, 0.0),
                        ("Paris", 48.85, 2.35),
                        ("Chamonix", 45.92, 6.87),
                        ("SE", 37.5, 16.0),
                    ]:
                        y, x = _coords_to_yx(sec, lat, lon)
                        f.seek(sec_off + (y * nx + x) * pt_sz)
                        raw_pt = f.read(pt_sz)
                        self.assertEqual(len(raw_pt), pt_sz)

                        msg1 = AltProfileMeteoPayload.FromString(raw_pt[:m_sz])
                        msg2 = AltProfileAeroPayload.FromString(raw_pt[m_sz : m_sz + a_sz])
                        plat, plon, rts, orog_u16, first_h, flags = struct.unpack("<ffIHBB", msg1.header)
                        self.assertEqual(first_h, 0)
                        self.assertEqual(rts, int(run_dt.timestamp()))
                        self.assertTrue(flags & 0x02)  # has_orog_m
                        self.assertTrue(flags & 0x08)  # has_aero_suffix
                        self.assertEqual(len(msg1.profile_cube), 52 * n_lvl * 5)
                        self.assertEqual(len(msg2.aero_cube), 52 * n_lvl * 3)

                        if label == "Chamonix" and sec_name == "low":
                            self.assertGreater(orog_u16, 1000, f"Expected Chamonix orog > 1000m, got {orog_u16}")
                            self.assertLess(orog_u16, 4810)

                        if label in ("Paris", "Greenwich", "Chamonix"):
                            # Check populated hour across ALL levels (especially high PL levels!)
                            if pop_slot < 52:
                                for li in range(n_lvl):
                                    base = (pop_slot * n_lvl + li) * 5
                                    u_i8 = struct.unpack_from("<b", msg1.profile_cube, base)[0]
                                    v_i8 = struct.unpack_from("<b", msg1.profile_cube, base + 1)[0]
                                    t_u8 = msg1.profile_cube[base + 2]
                                    rh_u8 = msg1.profile_cube[base + 3]
                                    self.assertNotEqual(u_i8, -128, f"NaN U at {sec_name}/{label} lvl={li} slot={pop_slot}")
                                    self.assertNotEqual(v_i8, -128, f"NaN V at {sec_name}/{label} lvl={li} slot={pop_slot}")
                                    self.assertNotEqual(t_u8, 255, f"NaN T at {sec_name}/{label} lvl={li} slot={pop_slot}")
                                    self.assertNotEqual(rh_u8, 255, f"NaN RH at {sec_name}/{label} lvl={li} slot={pop_slot}")
                                    t_c = -80.0 + t_u8 * 0.5
                                    self.assertGreaterEqual(t_c, -75.0, f"T too low: {t_c}")
                                    self.assertLessEqual(t_c, 45.0, f"T too high: {t_c}")
                                    self.assertLessEqual(rh_u8, 100)

                            # Check unpopulated hour stays at NaN sentinels
                            if unpop_slot < run_hour or unpop_slot > run_hour + 6:
                                base = (unpop_slot * n_lvl) * 5
                                u_i8 = struct.unpack_from("<b", msg1.profile_cube, base)[0]
                                t_u8 = msg1.profile_cube[base + 2]
                                rh_u8 = msg1.profile_cube[base + 3]
                                self.assertEqual(u_i8, -128)
                                self.assertEqual(t_u8, 255)
                                self.assertEqual(rh_u8, 255)
                                abase = (unpop_slot * n_lvl) * 3
                                self.assertEqual(msg2.aero_cube[abase], 255)
                                self.assertEqual(msg2.aero_cube[abase + 1], 255)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
