#!/usr/bin/env python3
"""
Moteur de sérialisation binaire haute performance (Niveau 2 : Numba JIT multithreadé).
Permet de sérialiser les flux Protobuf AROME et IFS Court Terme à la vitesse maximale du CPU
en exploitant le multithreading matériel (Intel TBB / OpenMP), les instructions AVX2 et une écriture
directe en mémoire projetée (mmap) sans aucun boxing d'objets Python ni struct.pack.
"""

import math
import numpy as np
from typing import Tuple

try:
    from src.utils.rounding import round_half_up_numba
except ImportError:
    try:
        from utils.rounding import round_half_up_numba
    except ImportError:
        from .rounding import round_half_up_numba

try:
    import numba as nb
    from numba.core import types
    from numba.extending import intrinsic
    HAS_NUMBA = True
except ImportError:
    HAS_NUMBA = False


if HAS_NUMBA:
    @intrinsic
    def _float32_to_uint32_bits(typingctx, val):
        """Bitcast LLVM float32 -> uint32 sans aucune allocation mémoire."""
        sig = types.uint32(types.float32)
        def codegen(context, builder, signature, args):
            return builder.bitcast(args[0], context.get_value_type(types.uint32))
        return sig, codegen


    @nb.njit(inline='always')
    def float32_to_fp16_bits(val: float) -> int:
        """
        Conversion ultra-rapide IEEE-754 float32 vers Float16 half-precision (uint16)
        avec arrondi au plus proche pair (Round to nearest even / Banker's rounding).
        """
        u = _float32_to_uint32_bits(np.float32(val))
        sign = (u >> 16) & 0x8000
        exp = int((u >> 23) & 0xFF) - 127 + 15
        mant = u & 0x7FFFFF

        if exp <= 0:
            if exp < -10:
                return sign
            return sign | (((mant | 0x800000) + (1 << (13 - exp))) >> (14 - exp))
        elif exp >= 31:
            if mant != 0 and exp == 143:
                return sign | 0x7E00  # NaN
            return sign | 0x7C00      # Inf

        mant = (mant + 0x0FFF + ((mant >> 13) & 1)) >> 13
        if mant > 0x3FF:
            mant = 0
            exp += 1
            if exp >= 31:
                return sign | 0x7C00
        return sign | (exp << 10) | mant


    @nb.njit(inline='always')
    def round_precip_numba(val: float) -> float:
        """Règle TheMeteo : Lorsque la précipitation est > 2mm, elle doit toujours être arrondie à l'unité."""
        if val > 2.0:
            return round_half_up_numba(val)
        return val


    @nb.njit(inline='always')
    def to_temp_i8(val: float, scale: float) -> int:
        """Convertit une température flottante en int8 signé stocké dans un uint8."""
        if math.isnan(val):
            return 128  # -128 signé = 0x80 (128)
        v = int(round_half_up_numba(val * scale))
        if v < -128:
            v = -128
        elif v > 127:
            v = 127
        return v & 0xFF


    @nb.njit(inline='always')
    def to_press_u8(val: float) -> int:
        """Convertit une pression (P - 850 hPa) en uint8 non signé."""
        if math.isnan(val):
            return 0
        v = int(round_half_up_numba(val - 850.0))
        if v < 0:
            return 0
        elif v > 255:
            return 255
        return v


    @nb.njit(inline='always')
    def to_i8(val: float) -> int:
        """Convertit un pourcentage [0..100] ou -1/NaN en uint8."""
        if math.isnan(val) or val < 0.0:
            return 255  # -1 signé = 0xFF (255)
        v = int(round_half_up_numba(val))
        if v > 100:
            return 100
        return v


    @nb.njit(parallel=True, fastmath=True)
    def serialize_arome_numba(
        grid,            # shape: (n_lat, n_lon, n_steps), dtype structuré
        out,             # shape: (n_lat, n_lon * pt_size), dtype uint8 (mmap)
        header_static,   # uint8[13]
        step_zigzag,     # uint8[72]
        pt_size: int,    # 2111
        header_len: int, # 23
        temp_scale: float = 2.0
    ):
        """
        Sérialise l'intégralité de la grille AROME (lat x lon x steps) directement
        dans un fichier binaire mmap en mémoire avec parallélisation multithreadée.
        """
        n_lat = grid.shape[0]
        n_lon = grid.shape[1]
        n_steps = grid.shape[2]
        static_len = len(header_static)

        for y in nb.prange(n_lat):
            for x in range(n_lon):
                pt_offset = x * pt_size
                sample_pt = grid[y, x, 0]
                lat = sample_pt.latitude
                lon = sample_pt.longitude

                # --- En-tête ShortTermPointPayload ---
                out[y, pt_offset + 0] = 0x0D
                u_lat = _float32_to_uint32_bits(np.float32(lat))
                out[y, pt_offset + 1] = u_lat & 0xFF
                out[y, pt_offset + 2] = (u_lat >> 8) & 0xFF
                out[y, pt_offset + 3] = (u_lat >> 16) & 0xFF
                out[y, pt_offset + 4] = (u_lat >> 24) & 0xFF

                out[y, pt_offset + 5] = 0x15
                u_lon = _float32_to_uint32_bits(np.float32(lon))
                out[y, pt_offset + 6] = u_lon & 0xFF
                out[y, pt_offset + 7] = (u_lon >> 8) & 0xFF
                out[y, pt_offset + 8] = (u_lon >> 16) & 0xFF
                out[y, pt_offset + 9] = (u_lon >> 24) & 0xFF

                for k in range(static_len):
                    out[y, pt_offset + 10 + k] = header_static[k]

                # --- Échéances ShortTermStep (72 pas) ---
                for s_idx in range(n_steps):
                    s = grid[y, x, s_idx]
                    step_offset = pt_offset + header_len + s_idx * 33

                    # Tag 5 (step envelope) + Tag 1 (hour_offset_from_00z sint32)
                    out[y, step_offset + 0] = 0x2A
                    out[y, step_offset + 1] = 0x1F
                    out[y, step_offset + 2] = 0x08
                    out[y, step_offset + 3] = step_zigzag[s_idx]

                    # Tag 2 (packed_floats_f16: 7 float16 = 14 octets)
                    out[y, step_offset + 4] = 0x12
                    out[y, step_offset + 5] = 0x0E

                    is_valid = s.valid_point
                    ws = s.wind_speed
                    wdir = s.wind_direction
                    wg = s.wind_gust_speed

                    if is_valid:
                        if math.isnan(ws) or ws < 0.0:
                            ws = 0.0
                        if math.isnan(wdir):
                            wdir = 0.0
                        else:
                            wdir = wdir % 360.0
                        if math.isnan(wg) or wg < ws:
                            wg = ws

                    fp16_ws = float32_to_fp16_bits(ws)
                    out[y, step_offset + 6] = fp16_ws & 0xFF
                    out[y, step_offset + 7] = (fp16_ws >> 8) & 0xFF

                    fp16_wdir = float32_to_fp16_bits(wdir)
                    out[y, step_offset + 8] = fp16_wdir & 0xFF
                    out[y, step_offset + 9] = (fp16_wdir >> 8) & 0xFF

                    fp16_wg = float32_to_fp16_bits(wg)
                    out[y, step_offset + 10] = fp16_wg & 0xFF
                    out[y, step_offset + 11] = (fp16_wg >> 8) & 0xFF

                    fp16_tp = float32_to_fp16_bits(round_precip_numba(s.total_precipitation))
                    out[y, step_offset + 12] = fp16_tp & 0xFF
                    out[y, step_offset + 13] = (fp16_tp >> 8) & 0xFF

                    fp16_sp = float32_to_fp16_bits(round_precip_numba(s.snow_precipitation))
                    out[y, step_offset + 14] = fp16_sp & 0xFF
                    out[y, step_offset + 15] = (fp16_sp >> 8) & 0xFF

                    fp16_q90 = float32_to_fp16_bits(round_precip_numba(s.precipitation_q90))
                    out[y, step_offset + 16] = fp16_q90 & 0xFF
                    out[y, step_offset + 17] = (fp16_q90 >> 8) & 0xFF

                    fp16_cond = float32_to_fp16_bits(round_precip_numba(s.precipitation_cond))
                    out[y, step_offset + 18] = fp16_cond & 0xFF
                    out[y, step_offset + 19] = (fp16_cond >> 8) & 0xFF

                    # Tag 3 (packed_bytes_i8: 11 octets)
                    out[y, step_offset + 20] = 0x1A
                    out[y, step_offset + 21] = 0x0B

                    wmo_raw = s.wmo_int
                    wmo_u8 = 255
                    if wmo_raw >= 0 and wmo_raw != 255:
                        if wmo_raw > 99:
                            wmo_u8 = 99
                        else:
                            wmo_u8 = wmo_raw

                    temp_u8 = to_temp_i8(s.temperature, temp_scale)
                    if (wmo_u8 == 45 or wmo_u8 == 48) and temp_u8 != 128:
                        wmo_u8 = 45 if (1 <= temp_u8 <= 127) else 48

                    out[y, step_offset + 22] = wmo_u8
                    out[y, step_offset + 23] = temp_u8
                    out[y, step_offset + 24] = to_temp_i8(s.apparent_temperature, temp_scale)
                    out[y, step_offset + 25] = to_press_u8(s.pressure)
                    out[y, step_offset + 26] = to_i8(s.probability_of_precip)
                    out[y, step_offset + 27] = to_i8(s.probability_of_thunderstorm)
                    out[y, step_offset + 28] = to_i8(s.relative_humidity)
                    out[y, step_offset + 29] = to_i8(s.low_cloud_cover)
                    out[y, step_offset + 30] = to_i8(s.medium_cloud_cover)
                    out[y, step_offset + 31] = to_i8(s.high_cloud_cover)
                    out[y, step_offset + 32] = to_i8(s.total_cloud_cover)


    @nb.njit(parallel=True, fastmath=True)
    def serialize_ifs_short_numba(
        grid,            # shape: (n_steps, n_lat, n_lon), dtype structuré
        out,             # shape: (n_lat, n_lon * pt_size), dtype uint8 (mmap)
        header_static,   # uint8[11]
        step_zigzag,     # uint8[72]
        pt_size: int,    # 2397
        header_len: int, # 21
        temp_scale: float = 1.0
    ):
        """
        Sérialise l'intégralité de la grille IFS Court Terme (steps x lat x lon) directement
        dans un fichier binaire mmap en mémoire avec parallélisation multithreadée.
        """
        n_steps = grid.shape[0]
        n_lat = grid.shape[1]
        n_lon = grid.shape[2]
        static_len = len(header_static)

        for y in nb.prange(n_lat):
            for x in range(n_lon):
                pt_offset = x * pt_size
                sample_pt = grid[0, y, x]
                lat = sample_pt.latitude
                lon = sample_pt.longitude

                # --- En-tête ShortTermPointPayload ---
                out[y, pt_offset + 0] = 0x0D
                u_lat = _float32_to_uint32_bits(np.float32(lat))
                out[y, pt_offset + 1] = u_lat & 0xFF
                out[y, pt_offset + 2] = (u_lat >> 8) & 0xFF
                out[y, pt_offset + 3] = (u_lat >> 16) & 0xFF
                out[y, pt_offset + 4] = (u_lat >> 24) & 0xFF

                out[y, pt_offset + 5] = 0x15
                u_lon = _float32_to_uint32_bits(np.float32(lon))
                out[y, pt_offset + 6] = u_lon & 0xFF
                out[y, pt_offset + 7] = (u_lon >> 8) & 0xFF
                out[y, pt_offset + 8] = (u_lon >> 16) & 0xFF
                out[y, pt_offset + 9] = (u_lon >> 24) & 0xFF

                for k in range(static_len):
                    out[y, pt_offset + 10 + k] = header_static[k]

                # --- Échéances ShortTermStep (72 pas) ---
                for s_idx in range(n_steps):
                    s = grid[s_idx, y, x]
                    step_offset = pt_offset + header_len + s_idx * 33

                    # Tag 5 (step envelope) + Tag 1 (hour_offset_from_00z sint32)
                    out[y, step_offset + 0] = 0x2A
                    out[y, step_offset + 1] = 0x1F
                    out[y, step_offset + 2] = 0x08
                    out[y, step_offset + 3] = step_zigzag[s_idx]

                    # Tag 2 (packed_floats_f16: 7 float16 = 14 octets)
                    out[y, step_offset + 4] = 0x12
                    out[y, step_offset + 5] = 0x0E

                    fp16_ws = float32_to_fp16_bits(s.wind_speed)
                    out[y, step_offset + 6] = fp16_ws & 0xFF
                    out[y, step_offset + 7] = (fp16_ws >> 8) & 0xFF

                    fp16_wdir = float32_to_fp16_bits(s.wind_direction)
                    out[y, step_offset + 8] = fp16_wdir & 0xFF
                    out[y, step_offset + 9] = (fp16_wdir >> 8) & 0xFF

                    fp16_wg = float32_to_fp16_bits(s.wind_gust_speed)
                    out[y, step_offset + 10] = fp16_wg & 0xFF
                    out[y, step_offset + 11] = (fp16_wg >> 8) & 0xFF

                    fp16_tp = float32_to_fp16_bits(round_precip_numba(s.total_precipitation))
                    out[y, step_offset + 12] = fp16_tp & 0xFF
                    out[y, step_offset + 13] = (fp16_tp >> 8) & 0xFF

                    fp16_sp = float32_to_fp16_bits(round_precip_numba(s.snow_precipitation))
                    out[y, step_offset + 14] = fp16_sp & 0xFF
                    out[y, step_offset + 15] = (fp16_sp >> 8) & 0xFF

                    fp16_q90 = float32_to_fp16_bits(round_precip_numba(s.precipitation_q90))
                    out[y, step_offset + 16] = fp16_q90 & 0xFF
                    out[y, step_offset + 17] = (fp16_q90 >> 8) & 0xFF

                    fp16_cond = float32_to_fp16_bits(round_precip_numba(s.precipitation_cond))
                    out[y, step_offset + 18] = fp16_cond & 0xFF
                    out[y, step_offset + 19] = (fp16_cond >> 8) & 0xFF

                    # Tag 3 (packed_bytes_i8: 11 octets)
                    out[y, step_offset + 20] = 0x1A
                    out[y, step_offset + 21] = 0x0B

                    wmo_raw = s.wmo_int
                    wmo_u8 = 255
                    if wmo_raw >= 0 and wmo_raw != 255:
                        if wmo_raw > 99:
                            wmo_u8 = 99
                        else:
                            wmo_u8 = wmo_raw

                    temp_u8 = to_temp_i8(s.temperature, temp_scale)
                    if (wmo_u8 == 45 or wmo_u8 == 48) and temp_u8 != 128:
                        wmo_u8 = 45 if (1 <= temp_u8 <= 127) else 48

                    out[y, step_offset + 22] = wmo_u8
                    out[y, step_offset + 23] = temp_u8
                    out[y, step_offset + 24] = to_temp_i8(s.apparent_temperature, temp_scale)
                    out[y, step_offset + 25] = to_press_u8(s.pressure)
                    out[y, step_offset + 26] = to_i8(s.probability_of_precip)
                    out[y, step_offset + 27] = to_i8(s.probability_of_thunderstorm)
                    out[y, step_offset + 28] = to_i8(s.relative_humidity)
                    out[y, step_offset + 29] = to_i8(s.low_cloud_cover)
                    out[y, step_offset + 30] = to_i8(s.medium_cloud_cover)
                    out[y, step_offset + 31] = to_i8(s.high_cloud_cover)
                    out[y, step_offset + 32] = to_i8(s.total_cloud_cover)


    @nb.njit(inline='always')
    def _write_u16_le(buf, y, off, val):
        buf[y, off] = val & 0xFF
        buf[y, off + 1] = (val >> 8) & 0xFF
        return off + 2


    @nb.njit(inline='always')
    def _write_u32_le(buf, y, off, val):
        buf[y, off] = val & 0xFF
        buf[y, off + 1] = (val >> 8) & 0xFF
        buf[y, off + 2] = (val >> 16) & 0xFF
        buf[y, off + 3] = (val >> 24) & 0xFF
        return off + 4


    @nb.njit(inline='always')
    def _write_f32_le(buf, y, off, val):
        u = _float32_to_uint32_bits(np.float32(val))
        return _write_u32_le(buf, y, off, u)


    @nb.njit(inline='always')
    def _write_f16_le(buf, y, off, val):
        u16 = float32_to_fp16_bits(val)
        return _write_u16_le(buf, y, off, u16)


    @nb.njit(inline='always')
    def _write_varint_u64_2d(buf, y, off, val):
        v = val
        while v >= 128:
            buf[y, off] = (v & 0x7F) | 0x80
            off += 1
            v >>= 7
        buf[y, off] = v & 0x7F
        return off + 1


    @nb.njit(inline='always')
    def _zigzag32(n: int) -> int:
        return (n << 1) ^ (n >> 31)


    @nb.njit(inline='always')
    def write_medium_step_numba(buf, y, off, s, hour_offset):
        zz = _zigzag32(hour_offset)
        zz_len = 1 if zz < 128 else 2
        step_body_len = 1 + zz_len + 20 + 20
        
        buf[y, off] = 0x22
        buf[y, off + 1] = step_body_len
        off += 2
        
        buf[y, off] = 0x08
        off += 1
        off = _write_varint_u64_2d(buf, y, off, zz)
        
        buf[y, off] = 0x12
        buf[y, off + 1] = 0x12
        off += 2
        off = _write_f16_le(buf, y, off, s.wind_speed_p10)
        off = _write_f16_le(buf, y, off, s.wind_speed)
        off = _write_f16_le(buf, y, off, s.wind_speed_p90)
        off = _write_f16_le(buf, y, off, s.wind_direction)
        off = _write_f16_le(buf, y, off, s.wind_gust_speed_p10)
        off = _write_f16_le(buf, y, off, s.wind_gust_speed)
        off = _write_f16_le(buf, y, off, s.wind_gust_speed_p90)
        off = _write_f16_le(buf, y, off, round_precip_numba(s.total_precipitation))
        off = _write_f16_le(buf, y, off, round_precip_numba(s.snow_precipitation))
        
        buf[y, off] = 0x1A
        buf[y, off + 1] = 0x12
        off += 2
        
        wmo_raw = int(s.wmo_int)
        wmo_u8 = 255
        if wmo_raw >= 0 and wmo_raw != 255:
            wmo_u8 = 99 if wmo_raw > 99 else wmo_raw
        buf[y, off] = wmo_u8
        buf[y, off + 1] = to_temp_i8(s.temperature_p10, 1.0)
        buf[y, off + 2] = to_temp_i8(s.temperature, 1.0)
        buf[y, off + 3] = to_temp_i8(s.temperature_p90, 1.0)
        buf[y, off + 4] = to_temp_i8(s.apparent_temperature_p10, 1.0)
        buf[y, off + 5] = to_temp_i8(s.apparent_temperature, 1.0)
        buf[y, off + 6] = to_temp_i8(s.apparent_temperature_p90, 1.0)
        buf[y, off + 7] = to_press_u8(s.pressure_p10)
        buf[y, off + 8] = to_press_u8(s.pressure)
        buf[y, off + 9] = to_press_u8(s.pressure_p90)
        buf[y, off + 10] = to_i8(s.probability_of_precip)
        buf[y, off + 11] = to_i8(s.probability_of_instability)
        buf[y, off + 12] = to_i8(s.relative_humidity_p10)
        buf[y, off + 13] = to_i8(s.relative_humidity)
        buf[y, off + 14] = to_i8(s.relative_humidity_p90)
        tcc_p50 = s.total_cloud_cover
        buf[y, off + 15] = to_i8(tcc_p50)
        buf[y, off + 16] = to_i8(s.total_cloud_cover_p10)
        buf[y, off + 17] = to_i8(s.total_cloud_cover_p90)
        off += 18
        return off


    @nb.njit(inline='always')
    def write_long_term_scenario_numba(buf, y, off, scen):
        buf[y, off] = 0x22
        buf[y, off + 1] = 0x80
        buf[y, off + 2] = 0x01
        off += 3
        
        prob = float(scen.probability)
        is_valid = bool(prob > 0.0)
        
        buf[y, off] = 0x0D
        off += 1
        off = _write_f32_le(buf, y, off, prob if is_valid else 0.0)
        
        buf[y, off] = 0x10
        buf[y, off + 1] = 0x01 if is_valid else 0x00
        off += 2
        
        buf[y, off] = 0x1A
        buf[y, off + 1] = 0x40
        off += 2
        
        if is_valid:
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_speed_p10[k])
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_speed[k])
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_speed_p90[k])
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_direction[k])
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_gust_speed_p10[k])
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_gust_speed[k])
            for k in range(4): off = _write_f16_le(buf, y, off, scen.wind_gust_speed_p90[k])
            for k in range(4): off = _write_f16_le(buf, y, off, round_precip_numba(scen.precipitation[k]))
        else:
            for _ in range(64):
                buf[y, off] = 0
                off += 1
                
        buf[y, off] = 0x22
        buf[y, off + 1] = 0x30
        off += 2
        
        if is_valid:
            for k in range(4):
                w = int(scen.wmo_code[k])
                buf[y, off + k] = max(0, min(99, w)) if (w >= 0 and w != 255) else 255
            off += 4
            for k in range(4): buf[y, off + k] = to_temp_i8(scen.temperature_p10[k], 1.0)
            off += 4
            for k in range(4): buf[y, off + k] = to_temp_i8(scen.temperature[k], 1.0)
            off += 4
            for k in range(4): buf[y, off + k] = to_temp_i8(scen.temperature_p90[k], 1.0)
            off += 4
            for k in range(4): buf[y, off + k] = to_temp_i8(scen.apparent_temperature_p10[k], 1.0)
            off += 4
            for k in range(4): buf[y, off + k] = to_temp_i8(scen.apparent_temperature[k], 1.0)
            off += 4
            for k in range(4): buf[y, off + k] = to_temp_i8(scen.apparent_temperature_p90[k], 1.0)
            off += 4
            for k in range(4): buf[y, off + k] = to_press_u8(scen.pressure_p10[k])
            off += 4
            for k in range(4): buf[y, off + k] = to_press_u8(scen.pressure[k])
            off += 4
            for k in range(4): buf[y, off + k] = to_press_u8(scen.pressure_p90[k])
            off += 4
            for k in range(4): buf[y, off + k] = to_i8(scen.precipitation_probability[k])
            off += 4
            for k in range(4): buf[y, off + k] = to_i8(scen.total_cloud_cover[k])
            off += 4
        else:
            for _ in range(48):
                buf[y, off] = 0
                off += 1

        buf[y, off] = 0x2D
        off += 1
        precip_s = float(scen.precipitation_sum) if is_valid else 0.0
        off = _write_f32_le(buf, y, off, precip_s)
                
        return off


    @nb.njit(parallel=True, fastmath=True)
    def serialize_extended_numba(
        med_arr,
        aifs_arr,
        out,
        reference_00z_ts: int,
        hour_offsets,
        run_hour: int,
        pt_size: int,
        has_aifs: bool
    ):
        """
        Sérialise l'intégralité du conteneur binaire Étendu (IFS Moyen Terme + AIFS Long Terme)
        directement en Protobuf 3 dans un fichier mmap en mémoire avec accélération multithreadée.
        """
        n_steps = med_arr.shape[0]
        n_lat = med_arr.shape[1]
        n_lon = med_arr.shape[2]
        
        for y in nb.prange(n_lat):
            lat = 90.0 - y * 0.25
            for x in range(n_lon):
                lon = -180.0 + x * 0.25
                pt_offset = x * pt_size
                off = pt_offset
                
                # Header ExtendedForecastPointPayload
                out[y, off] = 0x0D
                off = _write_f32_le(out, y, off + 1, lat)
                out[y, off] = 0x15
                off = _write_f32_le(out, y, off + 1, lon)
                out[y, off] = 0x18
                off = _write_varint_u64_2d(out, y, off + 1, reference_00z_ts)
                
                # Medium steps (Tag 4 repeated)
                for s_idx in range(n_steps):
                    s = med_arr[s_idx, y, x]
                    h_off = hour_offsets[s_idx]
                    off = write_medium_step_numba(out, y, off, s, h_off)

                # Tag 6: medium_term_daily_precipitation (repeated float, packed -> 30 octets)
                out[y, off] = 0x32
                out[y, off + 1] = 0x1C
                for b in range(28):
                    out[y, off + 2 + b] = 0
                off += 30
                    
                # Long term days (Tag 5 repeated)
                if has_aifs:
                    n_days = aifs_arr.shape[0]
                    shift = max(-2, min(2, int(round_half_up_numba(lon / 90.0))))
                    for d_idx in range(n_days):
                        day_num = 8 + d_idx
                        day_ts = reference_00z_ts + (day_num * 86400)
                        max_step = (day_num * 24 + 18 - 6 * shift) - run_hour
                        is_entire = bool(max_step <= 360)
                        
                        out[y, off] = 0x2A
                        out[y, off + 1] = 0x93
                        out[y, off + 2] = 0x03
                        off += 3
                        
                        out[y, off] = 0x08
                        off = _write_varint_u64_2d(out, y, off + 1, day_num)
                        out[y, off] = 0x10
                        off = _write_varint_u64_2d(out, y, off + 1, day_ts)
                        out[y, off] = 0x18
                        out[y, off + 1] = 0x01 if is_entire else 0x00
                        off += 2
                        
                        for sc_idx in range(3):
                            sc = aifs_arr[d_idx, y, x, sc_idx]
                            off = write_long_term_scenario_numba(out, y, off, sc)
else:
    serialize_arome_numba = None
    serialize_extended_numba = None


def encode_varint_py(value: int) -> bytes:
    """Encode un entier selon la spécification Varint Protobuf (Base128)."""
    if value < 0:
        value = (1 << 64) + value
    bits = value & 0x7F
    value >>= 7
    out = bytearray()
    while value:
        out.append(0x80 | bits)
        bits = value & 0x7F
        value >>= 7
    out.append(bits)
    return bytes(out)


def encode_zigzag32_py(n: int) -> bytes:
    """Encode un entier signé sint32 selon la formule ZigZag Protobuf."""
    zigzag = ((n << 1) ^ (n >> 31)) & 0xFFFFFFFF
    return encode_varint_py(zigzag)


def prepare_numba_constants(model_name: str, reference_00z_ts: int, n_steps: int = 72) -> Tuple[np.ndarray, np.ndarray, int, int]:
    """
    Précalcule les tampons statiques constants (en-tête Protobuf et table de Zigzag horaire).
    Retourne (header_static, step_zigzag, header_len, pt_size).
    """
    model_bytes = model_name.encode("utf-8")
    varint_ts = encode_varint_py(int(reference_00z_ts))
    varint_model_len = encode_varint_py(len(model_bytes))

    header_static_list = [0x1A] + list(varint_model_len) + list(model_bytes) + [0x20] + list(varint_ts)
    header_static = np.array(header_static_list, dtype=np.uint8)

    header_len = 10 + len(header_static)
    step_size = 33
    pt_size = header_len + n_steps * step_size

    step_zigzag_list = [encode_zigzag32_py(s - 12)[0] for s in range(n_steps)]
    step_zigzag = np.array(step_zigzag_list, dtype=np.uint8)

    return header_static, step_zigzag, header_len, pt_size

