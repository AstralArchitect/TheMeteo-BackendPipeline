"""Fixed-size Protobuf 3 binary writer and O(1) seek reader for TheMeteo Aero."""

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import struct
import sys
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .constants import (
    CAPE_QUAD_SCALE,
    CLWC_QUAD_SCALE,
    DATA_DIR,
    HEADER_BYTES,
    HYDRO_4BIT_THRESHOLDS_GKG,
    M_TO_FT,
    PRECIP_4BIT_THRESHOLDS_MMH,
    PRECIP_QUAD_SCALE,
    PROF_BIN_NAME,
    PROF_DELTA,
    PROF_LAT_MAX,
    PROF_LAT_MIN,
    PROF_LEVEL_BYTES,
    PROF_LEVEL_SPECS,
    PROF_LON_MAX,
    PROF_LON_MIN,
    PROF_META_NAME,
    PROF_N_LAT,
    PROF_N_LON,
    PROF_N_LEVELS,
    RUNWAY_PRECIP_BYTES,
    SCHEMA_VERSION,
    SFC_BIN_NAME,
    SFC_DELTA,
    SFC_LAT_MAX,
    SFC_LAT_MIN,
    SFC_LON_MAX,
    SFC_LON_MIN,
    SFC_META_NAME,
    SFC_N_LAT,
    SFC_N_LON,
    SFC_STEP_BYTES,
    TKE_QUAD_SCALE,
    VIS_CLASSES_M,
)
from .physics import dequant_4bit_center, dequant_quad, dewpoint_from_t_rh, vis_label

# Ensure compiled aviation_pb2 is importable
_PROTO_MOD_DIR = Path(__file__).resolve().parent.parent
if str(_PROTO_MOD_DIR) not in sys.path:
    sys.path.insert(0, str(_PROTO_MOD_DIR))
from aero_proto import aviation_pb2  # noqa: E402


def _varint(val: int) -> bytes:
    out = bytearray()
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pb_bytes_prefix(field_num: int, length: int) -> bytes:
    tag = (field_num << 3) | 2  # wire type 2 = length-delimited
    return _varint(tag) + _varint(length)


def sfc_wire_size(n_hours: int) -> int:
    hourly_len = n_hours * SFC_STEP_BYTES
    return (
        len(_pb_bytes_prefix(1, HEADER_BYTES)) + HEADER_BYTES
        + len(_pb_bytes_prefix(2, RUNWAY_PRECIP_BYTES)) + RUNWAY_PRECIP_BYTES
        + len(_pb_bytes_prefix(3, hourly_len)) + hourly_len
    )


def prof_wire_size(n_hours: int, n_levels: int = PROF_N_LEVELS) -> int:
    cube_len = n_hours * n_levels * PROF_LEVEL_BYTES
    return (
        len(_pb_bytes_prefix(1, HEADER_BYTES)) + HEADER_BYTES
        + len(_pb_bytes_prefix(2, cube_len)) + cube_len
    )


def write_aviation_binaries(
    run_iso: str,
    run_ts_utc: int,
    first_step_hour: int,
    n_hours: int,
    orog_sfc_m: np.ndarray,       # (SFC_N_LAT, SFC_N_LON) float32
    rain_24h: np.ndarray,         # (SFC_N_LAT, SFC_N_LON) float32
    rain_48h: np.ndarray,
    rain_72h: np.ndarray,
    sfc_hourly: np.ndarray,       # (SFC_N_LAT, SFC_N_LON, n_hours, 38) uint8
    prof_cube: np.ndarray,        # (PROF_N_LAT, PROF_N_LON, n_hours, n_levels, 8) uint8
    flags_sfc: int = 0b00001110,  # has_sp2_blh | has_hp2 | has_ip_upper
    out_dir: Path = DATA_DIR,
) -> Dict[str, Any]:
    """Write strictly fixed-size O(1) Protobuf 3 binaries and metadata JSON files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    sfc_bin = out_dir / SFC_BIN_NAME
    sfc_meta_p = out_dir / SFC_META_NAME
    prof_bin = out_dir / PROF_BIN_NAME
    prof_meta_p = out_dir / PROF_META_NAME

    has_hist = bool(np.any(np.isfinite(rain_24h)) or np.any(np.isfinite(rain_48h)) or np.any(np.isfinite(rain_72h)))
    if has_hist:
        flags_sfc |= (1 << 4)

    # ---- Write SFC binary (vectorized row-by-row for low RAM and high speed) ----
    ny, nx, nh, sb = sfc_hourly.shape
    assert (ny, nx, nh, sb) == (SFC_N_LAT, SFC_N_LON, n_hours, SFC_STEP_BYTES)
    p1 = _pb_bytes_prefix(1, HEADER_BYTES)
    p2 = _pb_bytes_prefix(2, RUNWAY_PRECIP_BYTES)
    p3 = _pb_bytes_prefix(3, nh * sb)
    sfc_pt_size = sfc_wire_size(nh)
    sfc_hourly_flat = sfc_hourly.reshape(ny, nx, nh * sb)

    sfc_tmp = sfc_bin.with_suffix(".bin.tmp")
    with open(sfc_tmp, "wb") as f:
        for y in range(ny):
            lat = SFC_LAT_MAX - y * SFC_DELTA
            row_buf = bytearray(nx * sfc_pt_size)
            mv = memoryview(row_buf)
            off = 0
            orog_row = orog_sfc_m[y]
            r24_row = rain_24h[y]
            r48_row = rain_48h[y]
            r72_row = rain_72h[y]
            h_row = sfc_hourly_flat[y]
            for x in range(nx):
                lon = SFC_LON_MIN + x * SFC_DELTA
                om = orog_row[x]
                om_u16 = 65535 if not np.isfinite(om) else int(max(0, min(65534, round(float(om)))))
                hdr = struct.pack("<ffIHBB", float(lat), float(lon), int(run_ts_utc), om_u16, int(first_step_hour), int(flags_sfc))
                rhist = struct.pack("<eee", float(r24_row[x]), float(r48_row[x]), float(r72_row[x]))
                mv[off:off + len(p1)] = p1; off += len(p1)
                mv[off:off + HEADER_BYTES] = hdr; off += HEADER_BYTES
                mv[off:off + len(p2)] = p2; off += len(p2)
                mv[off:off + RUNWAY_PRECIP_BYTES] = rhist; off += RUNWAY_PRECIP_BYTES
                mv[off:off + len(p3)] = p3; off += len(p3)
                mv[off:off + nh * sb] = h_row[x].tobytes(); off += nh * sb
            f.write(row_buf)
    sfc_tmp.replace(sfc_bin)

    # ---- Write PROF binary ----
    pny, pnx, pnh, pnl, pb = prof_cube.shape
    assert (pny, pnx, pnh, pnl, pb) == (PROF_N_LAT, PROF_N_LON, n_hours, PROF_N_LEVELS, PROF_LEVEL_BYTES)
    pp1 = _pb_bytes_prefix(1, HEADER_BYTES)
    pp2 = _pb_bytes_prefix(2, pnh * pnl * pb)
    prof_pt_size = prof_wire_size(pnh, pnl)
    prof_flat = prof_cube.reshape(pny, pnx, pnh * pnl * pb)
    orog_prof = orog_sfc_m[::2, ::2]

    prof_tmp = prof_bin.with_suffix(".bin.tmp")
    with open(prof_tmp, "wb") as f:
        for y in range(pny):
            lat = PROF_LAT_MAX - y * PROF_DELTA
            row_buf = bytearray(pnx * prof_pt_size)
            mv = memoryview(row_buf)
            off = 0
            orog_row = orog_prof[y]
            p_row = prof_flat[y]
            for x in range(pnx):
                lon = PROF_LON_MIN + x * PROF_DELTA
                om = orog_row[x]
                om_u16 = 65535 if not np.isfinite(om) else int(max(0, min(65534, round(float(om)))))
                hdr = struct.pack("<ffIHBB", float(lat), float(lon), int(run_ts_utc), om_u16, int(first_step_hour), int(flags_sfc))
                mv[off:off + len(pp1)] = pp1; off += len(pp1)
                mv[off:off + HEADER_BYTES] = hdr; off += HEADER_BYTES
                mv[off:off + len(pp2)] = pp2; off += len(pp2)
                mv[off:off + pnh * pnl * pb] = p_row[x].tobytes(); off += pnh * pnl * pb
            f.write(row_buf)
    prof_tmp.replace(prof_bin)

    # Verify exact file sizes
    expected_sfc_size = ny * nx * sfc_pt_size
    expected_prof_size = pny * pnx * prof_pt_size
    actual_sfc_size = sfc_bin.stat().st_size
    actual_prof_size = prof_bin.stat().st_size
    assert actual_sfc_size == expected_sfc_size, f"SFC size mismatch {actual_sfc_size} != {expected_sfc_size}"
    assert actual_prof_size == expected_prof_size, f"PROF size mismatch {actual_prof_size} != {expected_prof_size}"

    # Self-check via protobuf parser on (0,0), Greenwich meridian (lon=0.0), and (-1,-1)
    gx_sfc = int(round((0.0 - SFC_LON_MIN) / SFC_DELTA))
    gx_prof = int(round((0.0 - PROF_LON_MIN) / PROF_DELTA))
    with open(sfc_bin, "rb") as f:
        for (sy, sx) in [(0, 0), (ny // 2, gx_sfc), (ny - 1, nx - 1)]:
            f.seek((sy * nx + sx) * sfc_pt_size)
            raw = f.read(sfc_pt_size)
            msg = aviation_pb2.AviationSurfacePointPayload.FromString(raw)
            assert len(msg.header) == HEADER_BYTES
            assert len(msg.runway_precip_history) == RUNWAY_PRECIP_BYTES
            assert len(msg.hourly_sfc) == nh * sb
    with open(prof_bin, "rb") as f:
        for (sy, sx) in [(0, 0), (pny // 2, gx_prof), (pny - 1, pnx - 1)]:
            f.seek((sy * pnx + sx) * prof_pt_size)
            raw = f.read(prof_pt_size)
            msg = aviation_pb2.AviationProfilePointPayload.FromString(raw)
            assert len(msg.header) == HEADER_BYTES
            assert len(msg.profile_cube) == pnh * pnl * pb

    sfc_meta = {
        "schema_version": SCHEMA_VERSION,
        "model": "AROME_0025",
        "kind": "aviation_sfc",
        "run_utc": run_iso,
        "run_timestamp_utc": int(run_ts_utc),
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "first_step_hour": int(first_step_hour),
        "n_hours": int(n_hours),
        "step_bytes": SFC_STEP_BYTES,
        "point_byte_size": sfc_pt_size,
        "spatial_shape": [ny, nx],
        "total_points": ny * nx,
        "delta": SFC_DELTA,
        "bbox": {"lat_max": SFC_LAT_MAX, "lat_min": SFC_LAT_MIN, "lon_min": SFC_LON_MIN, "lon_max": SFC_LON_MAX},
        "file_size_bytes": actual_sfc_size,
        "has_runway_precip_history": has_hist,
        "scales": {
            "cape_quad": CAPE_QUAD_SCALE,
            "precip_quad": PRECIP_QUAD_SCALE,
            "vis_classes_m": VIS_CLASSES_M,
            "precip_4bit_thresholds_mmh": PRECIP_4BIT_THRESHOLDS_MMH,
        },
    }
    prof_meta = {
        "schema_version": SCHEMA_VERSION,
        "model": "AROME_0025",
        "kind": "aviation_prof",
        "run_utc": run_iso,
        "run_timestamp_utc": int(run_ts_utc),
        "generated_utc": sfc_meta["generated_utc"],
        "first_step_hour": int(first_step_hour),
        "n_hours": int(n_hours),
        "n_levels": pnl,
        "level_bytes": PROF_LEVEL_BYTES,
        "point_byte_size": prof_pt_size,
        "spatial_shape": [pny, pnx],
        "total_points": pny * pnx,
        "delta": PROF_DELTA,
        "bbox": {"lat_max": PROF_LAT_MAX, "lat_min": PROF_LAT_MIN, "lon_min": PROF_LON_MIN, "lon_max": PROF_LON_MAX},
        "file_size_bytes": actual_prof_size,
        "levels": PROF_LEVEL_SPECS,
        "scales": {
            "clwc_quad": CLWC_QUAD_SCALE,
            "tke_quad": TKE_QUAD_SCALE,
            "hydro_4bit_thresholds_gkg": HYDRO_4BIT_THRESHOLDS_GKG,
        },
    }
    sfc_meta_p.write_text(json.dumps(sfc_meta, indent=2, ensure_ascii=False))
    prof_meta_p.write_text(json.dumps(prof_meta, indent=2, ensure_ascii=False))
    return {"sfc": sfc_meta, "prof": prof_meta}


# ==============================================================================
# O(1) BINARY READER (mirrors mobile HTTP Range reads)
# ==============================================================================

def _u16(buf: bytes, off: int) -> Optional[int]:
    v = struct.unpack_from("<H", buf, off)[0]
    return None if v == 65535 else int(v)


def _i8_half(buf: bytes, off: int) -> Optional[float]:
    v = struct.unpack_from("<b", buf, off)[0]
    return None if v == -128 else round(v * 0.5, 1)


def _i8_scale(buf: bytes, off: int, scale: float) -> Optional[float]:
    v = struct.unpack_from("<b", buf, off)[0]
    return None if v == -128 else round(v * scale, 1)


def _decode_sfc_step(buf: bytes, base: int, valid_ts: int, step_h: int) -> Dict[str, Any]:
    c_low = _u16(buf, base)
    c_high = _u16(buf, base + 2)
    c_top = _u16(buf, base + 4)
    sct_m = _u16(buf, base + 6)
    l2_m = _u16(buf, base + 8)
    cmeta = buf[base + 10]
    l2_oct = None if buf[base + 11] == 255 else int(buf[base + 11])
    blh_m = _u16(buf, base + 12)
    cape = dequant_quad(buf[base + 14], CAPE_QUAD_SCALE)
    iso0_m = _u16(buf, base + 15)
    qnh_raw = _u16(buf, base + 17)
    vis_c = None if buf[base + 19] == 255 else int(buf[base + 19])
    ice_b = _u16(buf, base + 20)
    ice_t = _u16(buf, base + 22)
    hf = buf[base + 24]
    w500_kt = None if buf[base + 25] == 255 else int(buf[base + 25])
    w500_dir = None if buf[base + 26] == 255 else int(buf[base + 26] * 2)
    t2m = _i8_half(buf, base + 27)
    td2m = _i8_half(buf, base + 28)
    w_sfc = None if buf[base + 29] == 255 else round(buf[base + 29] * 0.5, 1)
    g_sfc = None if buf[base + 30] == 255 else round(buf[base + 30] * 0.5, 1)
    d_sfc = None if buf[base + 31] == 255 else int(buf[base + 31] * 2)
    precip = dequant_quad(buf[base + 32], PRECIP_QUAD_SCALE)
    sg = buf[base + 33]
    storm = None if buf[base + 34] == 255 else int(buf[base + 34])
    lcc = None if buf[base + 35] == 255 else int(buf[base + 35])
    mcc = None if buf[base + 36] == 255 else int(buf[base + 36])
    hcc = None if buf[base + 37] == 255 else int(buf[base + 37])

    spread = round(t2m - td2m, 1) if (t2m is not None and td2m is not None) else None
    dt = datetime.fromtimestamp(valid_ts, tz=timezone.utc)
    fr_days = ("Lun", "Mar", "Mer", "Jeu", "Ven", "Sam", "Dim")

    return {
        "step_hour": step_h,
        "valid_ts_utc": valid_ts,
        "valid_iso_utc": dt.strftime("%Y-%m-%dT%H:%MZ"),
        "valid_hhmm_utc": dt.strftime("%H:%MZ"),
        "day_label": f"{fr_days[dt.weekday()]} {dt.strftime('%d/%m')}",
        "ceiling_low_m": c_low,
        "ceiling_high_m": c_high,
        "ceiling_low_ft": round(c_low * M_TO_FT) if c_low is not None else None,
        "ceiling_high_ft": round(c_high * M_TO_FT) if c_high is not None else None,
        "ceiling_top_m": c_top,
        "ceiling_top_ft": round(c_top * M_TO_FT) if c_top is not None else None,
        "sct_base_m": sct_m,
        "sct_base_ft": round(sct_m * M_TO_FT) if sct_m is not None else None,
        "layer2_base_m": l2_m,
        "layer2_base_ft": round(l2_m * M_TO_FT) if l2_m is not None else None,
        "layer2_octas": l2_oct,
        "max_octas_3km": cmeta & 0x0F,
        "ceiling_soft_grad": bool(cmeta & 0x10),
        "ceiling_thin_cloud": bool(cmeta & 0x20),
        "ceiling_is_overlap": bool(cmeta & 0x40),
        "fog_10m": bool(cmeta & 0x80),
        "blh_m": blh_m,
        "blh_ft": round(blh_m * M_TO_FT) if blh_m is not None else None,
        "cape_jkg": round(cape) if cape is not None else None,
        "iso0_m": iso0_m,
        "iso0_ft": round(iso0_m * M_TO_FT) if iso0_m is not None else None,
        "qnh_hpa": round(qnh_raw * 0.1, 1) if qnh_raw is not None else None,
        "qnh_floor_hpa": int(qnh_raw // 10) if qnh_raw is not None else None,
        "vis_est_code": vis_c,
        "vis_est_m": vis_label(vis_c),
        "icing_base_m": ice_b,
        "icing_top_m": ice_t,
        "icing_base_ft": round(ice_b * M_TO_FT) if ice_b is not None else None,
        "icing_top_ft": round(ice_t * M_TO_FT) if ice_t is not None else None,
        "icing_sev": hf & 0x03,
        "turb_sev": (hf >> 2) & 0x03,
        "shear_sev": (hf >> 4) & 0x03,
        "fzra_inversion": bool(hf & 0x40),
        "virga": bool(hf & 0x80),
        "wind_500m_kt": w500_kt,
        "wind_500m_dir_true": w500_dir,
        "t2m_c": t2m,
        "td2m_c": td2m,
        "spread_c": spread,
        "wind_kt": w_sfc,
        "gust_kt": g_sfc,
        "wind_dir_true": d_sfc,
        "precip_mmh": round(precip, 2) if precip is not None else None,
        "snow_mmh": dequant_4bit_center(sg & 0x0F, PRECIP_4BIT_THRESHOLDS_MMH),
        "graupel_mmh": dequant_4bit_center((sg >> 4) & 0x0F, PRECIP_4BIT_THRESHOLDS_MMH),
        "storm_prob_pct": storm,
        "lcc_pct": lcc,
        "mcc_pct": mcc,
        "hcc_pct": hcc,
    }


class AviationBinaryStore:
    """Thread-safe O(1) seek reader mirroring mobile HTTP Range requests."""

    def __init__(self, data_dir: Path = DATA_DIR):
        self.data_dir = Path(data_dir)
        self.sfc_bin = self.data_dir / SFC_BIN_NAME
        self.sfc_meta_p = self.data_dir / SFC_META_NAME
        self.prof_bin = self.data_dir / PROF_BIN_NAME
        self.prof_meta_p = self.data_dir / PROF_META_NAME
        self.sfc_meta: Optional[Dict[str, Any]] = None
        self.prof_meta: Optional[Dict[str, Any]] = None
        self.reload()

    def reload(self) -> bool:
        if self.sfc_bin.exists() and self.sfc_meta_p.exists() and self.prof_bin.exists() and self.prof_meta_p.exists():
            self.sfc_meta = json.loads(self.sfc_meta_p.read_text())
            self.prof_meta = json.loads(self.prof_meta_p.read_text())
            return True
        self.sfc_meta = None
        self.prof_meta = None
        return False

    @property
    def is_ready(self) -> bool:
        return self.sfc_meta is not None and self.prof_meta is not None

    def _coords_to_yx(self, meta: Dict[str, Any], lat: float, lon: float) -> Tuple[int, int]:
        ny, nx = meta["spatial_shape"]
        bb = meta["bbox"]
        d = meta["delta"]
        y = int(round((bb["lat_max"] - lat) / d))
        x = int(round((lon - bb["lon_min"]) / d))
        return max(0, min(ny - 1, y)), max(0, min(nx - 1, x))

    def read_sfc_point(self, lat: float, lon: float) -> Dict[str, Any]:
        if not self.sfc_meta:
            raise RuntimeError("AROME aviation binaries not generated yet.")
        meta = self.sfc_meta
        y, x = self._coords_to_yx(meta, lat, lon)
        ny, nx = meta["spatial_shape"]
        pt_size = meta["point_byte_size"]
        offset = (y * nx + x) * pt_size

        with open(self.sfc_bin, "rb") as f:
            f.seek(offset)
            raw = f.read(pt_size)
        if len(raw) != pt_size:
            raise IOError(f"Short read on sfc bin at offset {offset}")

        msg = aviation_pb2.AviationSurfacePointPayload.FromString(raw)
        plat, plon, run_ts, orog_u16, first_h, flags = struct.unpack("<ffIHBB", msg.header)
        r24, r48, r72 = struct.unpack("<eee", msg.runway_precip_history)

        nh = meta["n_hours"]
        sb = meta["step_bytes"]
        steps = []
        for i in range(nh):
            step_h = first_h + i
            vts = run_ts + step_h * 3600
            steps.append(_decode_sfc_step(msg.hourly_sfc, i * sb, vts, step_h))

        return {
            "grid_y": y,
            "grid_x": x,
            "grid_lat": round(plat, 4),
            "grid_lon": round(plon, 4),
            "run_timestamp_utc": run_ts,
            "run_utc": meta["run_utc"],
            "model_orog_m": None if orog_u16 == 65535 else int(orog_u16),
            "model_orog_ft": None if orog_u16 == 65535 else round(orog_u16 * M_TO_FT),
            "first_step_hour": first_h,
            "flags": flags,
            "runway_precip_history": {
                "rain_24h_mm": None if not math.isfinite(r24) else round(float(r24), 1),
                "rain_48h_mm": None if not math.isfinite(r48) else round(float(r48), 1),
                "rain_72h_mm": None if not math.isfinite(r72) else round(float(r72), 1),
            },
            "byte_range": {
                "file": SFC_BIN_NAME,
                "offset": offset,
                "end": offset + pt_size - 1,
                "bytes": pt_size,
            },
            "hourly": steps,
        }

    def read_prof_point(self, lat: float, lon: float) -> Dict[str, Any]:
        if not self.prof_meta:
            raise RuntimeError("AROME aviation profile binary not generated yet.")
        meta = self.prof_meta
        y, x = self._coords_to_yx(meta, lat, lon)
        ny, nx = meta["spatial_shape"]
        pt_size = meta["point_byte_size"]
        offset = (y * nx + x) * pt_size

        with open(self.prof_bin, "rb") as f:
            f.seek(offset)
            raw = f.read(pt_size)
        if len(raw) != pt_size:
            raise IOError(f"Short read on prof bin at offset {offset}")

        msg = aviation_pb2.AviationProfilePointPayload.FromString(raw)
        plat, plon, run_ts, orog_u16, first_h, flags = struct.unpack("<ffIHBB", msg.header)
        orog_m = 0 if orog_u16 == 65535 else int(orog_u16)

        nh = meta["n_hours"]
        nl = meta["n_levels"]
        lb = meta["level_bytes"]
        levels_meta = meta["levels"]
        cube = msg.profile_cube

        hourly_prof: List[List[Dict[str, Any]]] = []
        for h in range(nh):
            lvl_list: List[Dict[str, Any]] = []
            h_base = h * nl * lb
            for li in range(nl):
                off = h_base + li * lb
                lm = levels_meta[li]
                ws = float(lm.get("wind_scale_kt", 1.0))
                u_kt = _i8_scale(cube, off, ws)
                v_kt = _i8_scale(cube, off + 1, ws)
                t_c = _i8_half(cube, off + 2)
                rh = None if cube[off + 3] == 255 else int(cube[off + 3])
                cc = None if cube[off + 4] == 255 else int(cube[off + 4])
                clwc = dequant_quad(cube[off + 5], CLWC_QUAD_SCALE)
                tke = dequant_quad(cube[off + 6], TKE_QUAD_SCALE)
                hy = cube[off + 7]
                rain_mr = dequant_4bit_center(hy & 0x0F, HYDRO_4BIT_THRESHOLDS_GKG)
                snow_mr = dequant_4bit_center((hy >> 4) & 0x0F, HYDRO_4BIT_THRESHOLDS_GKG)

                spd_kt = round(math.hypot(u_kt, v_kt), 1) if (u_kt is not None and v_kt is not None) else None
                dir_t = round((270.0 - math.degrees(math.atan2(v_kt, u_kt))) % 360.0) if (u_kt is not None and v_kt is not None) else None
                td_c = round(dewpoint_from_t_rh(t_c, rh), 1) if (t_c is not None and rh is not None and rh > 0) else None

                # Compute altitude AMSL (approx for PL levels)
                if lm["type"] == "AGL":
                    alt_agl_m = int(lm["value"])
                    alt_amsl_m = orog_m + alt_agl_m
                else:
                    std_m = {850: 1457, 700: 3012, 600: 4206, 500: 5574}.get(int(lm["value"]), 3000)
                    alt_amsl_m = std_m
                    alt_agl_m = max(0, std_m - orog_m)

                lvl_list.append({
                    "type": lm["type"],
                    "value": lm["value"],
                    "label": lm["label"],
                    "alt_agl_m": alt_agl_m,
                    "alt_agl_ft": round(alt_agl_m * M_TO_FT),
                    "alt_amsl_m": alt_amsl_m,
                    "alt_amsl_ft": round(alt_amsl_m * M_TO_FT),
                    "u_kt": u_kt,
                    "v_kt": v_kt,
                    "wind_kt": spd_kt,
                    "wind_dir_true": dir_t,
                    "t_c": t_c,
                    "td_c": td_c,
                    "rh_pct": rh,
                    "cc_pct": cc,
                    "clwc_gkg": round(clwc, 3) if clwc is not None else None,
                    "tke_m2s2": round(tke, 2) if tke is not None else None,
                    "rain_mr_gkg": rain_mr,
                    "snow_mr_gkg": snow_mr,
                })
            hourly_prof.append(lvl_list)

        return {
            "grid_y": y,
            "grid_x": x,
            "grid_lat": round(plat, 4),
            "grid_lon": round(plon, 4),
            "run_timestamp_utc": run_ts,
            "model_orog_m": None if orog_u16 == 65535 else orog_m,
            "levels": levels_meta,
            "byte_range": {
                "file": PROF_BIN_NAME,
                "offset": offset,
                "end": offset + pt_size - 1,
                "bytes": pt_size,
            },
            "hourly_profiles": hourly_prof,
        }
