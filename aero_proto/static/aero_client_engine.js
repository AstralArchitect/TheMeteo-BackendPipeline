(function (root, factory) {
  "use strict";
  if (typeof module === "object" && module.exports) {
    module.exports = factory();
  } else {
    root.AeroClientEngine = factory();
  }
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  // ============================================================================
  // CONSTANTS & PRESETS (exact mirror of aero_proto/constants.py & scoring.py)
  // ============================================================================

  const SFC_BIN_NAME = "arome_aviation_sfc.bin";
  const SFC_META_NAME = "arome_aviation_sfc_metadata.json";
  const PROF_BIN_NAME = "arome_aviation_prof.bin";
  const PROF_META_NAME = "arome_aviation_prof_metadata.json";

  const M_TO_FT = 3.280839895013123;
  const CAPE_QUAD_SCALE = 0.1;
  const PRECIP_QUAD_SCALE = 0.02;
  const CLWC_QUAD_SCALE = 0.0001;
  const TKE_QUAD_SCALE = 0.0005;

  const VIS_CLASSES_M = [100, 200, 400, 800, 1500, 3000, 5000, 8000, 10000];
  const PRECIP_4BIT_THRESHOLDS_MMH = [
    0.0, 0.05, 0.1, 0.25, 0.5, 0.8, 1.2, 2.0,
    3.0, 4.5, 6.5, 10.0, 15.0, 22.0, 35.0, 50.0,
  ];
  const HYDRO_4BIT_THRESHOLDS_GKG = [
    0.0, 0.005, 0.015, 0.03, 0.06, 0.1, 0.2, 0.35,
    0.55, 0.85, 1.2, 1.8, 2.5, 3.5, 5.0, 7.0,
  ];
  const PL_STD_ALT_M = { 850: 1457, 700: 3012, 600: 4206, 500: 5574 };
  const SHORT_DAYS = ["Dim", "Lun", "Mar", "Mer", "Jeu", "Ven", "Sam"];
  const FLIGHT_BANDS = { tpd: 1500, local: 3000, nav: null };

  const DEFAULT_PRESETS = {
    ulm_multiaxe: {
      id: "ulm_multiaxe",
      label: "ULM Multiaxe",
      description: "Sensible au vent travers, rafales, turbulence basse couche et piste herbe.",
      max_wind_kt: 18,
      max_gust_kt: 24,
      max_xwind_kt: 12,
      min_ceiling_ft: 2000,
      min_vis_m: 5000,
      max_storm_pct: 20,
      max_turb_sev: 1,
      allow_icing: false,
      allow_night: false,
      default_tas_kt: 85,
      default_alt_ft: 2500,
    },
    avion_ecole: {
      id: "avion_ecole",
      label: "Avion école (DR400 / C152)",
      description: "Marges élève / solo prudentes sur plafond, visibilité et vent de travers.",
      max_wind_kt: 20,
      max_gust_kt: 28,
      max_xwind_kt: 12,
      min_ceiling_ft: 2500,
      min_vis_m: 8000,
      max_storm_pct: 20,
      max_turb_sev: 1,
      allow_icing: false,
      allow_night: false,
      default_tas_kt: 100,
      default_alt_ft: 3500,
    },
    avion_voyage: {
      id: "avion_voyage",
      label: "Avion voyage (180 ch / IFR léger)",
      description: "Enveloppe croisière standard, vigilance givrage et orage.",
      max_wind_kt: 28,
      max_gust_kt: 36,
      max_xwind_kt: 18,
      min_ceiling_ft: 1500,
      min_vis_m: 5000,
      max_storm_pct: 30,
      max_turb_sev: 2,
      allow_icing: false,
      allow_night: false,
      default_tas_kt: 125,
      default_alt_ft: 5500,
    },
    vfr_nuit: {
      id: "vfr_nuit",
      label: "VFR Nuit",
      description: "Vol de nuit autorisé — minima SERA relevés (plafond 1500 ft / visi 5–8 km).",
      max_wind_kt: 22,
      max_gust_kt: 30,
      max_xwind_kt: 14,
      min_ceiling_ft: 1500,
      min_vis_m: 8000,
      max_storm_pct: 15,
      max_turb_sev: 2,
      allow_icing: false,
      allow_night: true,
      default_tas_kt: 110,
      default_alt_ft: 4500,
    },
  };

  const SERA_REMINDERS = {
    vfr_day_below_fl100: "VFR Jour (< FL100) : visi ≥ 5 km, 1 500 m horiz. / 1 000 ft vert. des nuages.",
    vfr_day_below_3000: "VFR Jour (≤ 3 000 ft AMSL ou 1 000 ft ASFC, espace G) : visi ≥ 1 500 m (avion) / vue surface.",
    vfr_night: "VFR Nuit (France) : visi ≥ 5 km (8 km au-dessus du FL100), plafond ≥ 1 500 ft AAL, piste balisée.",
    semicircular: "Règle semi-circulaire (> 3 000 ft ASFC) : cap magnétique 000–179° -> impair + 500 ft ; 180–359° -> pair + 500 ft.",
    min_height: "Hauteurs minimales de survol (SERA.5005) : 500 ft ASFC hors agglomération ; 1 000 ft (ou plus selon taille) au-dessus des zones peuplées / rassemblements.",
    legal: "Outil d’aide à la décision complémentaire — ne remplace pas le briefing officiel Météo-France AéroWeb / SIA (NOTAM, SUP AIP, cartes TEMSI/WINTEM).",
  };

  // ============================================================================
  // ENGINE STATE & CONFIGURATION
  // ============================================================================

  const cfg = {
    dataBaseUrl: "/bin",
    airportsUrl: "/data/airports_fr.json",
    liveApiUrl: "/api/live",
    metaCacheTtlMs: 5 * 60 * 1000,
    liveCacheTtlMs: 120 * 1000,
  };

  let _metaCache = { sfc: null, prof: null, fetchedAt: 0 };
  let _catalogCache = { airports: null, byIdent: null };
  let _liveCache = { data: null, fetchedAt: 0 };
  const _pointCache = new Map(); // key: `${runTs}|${kind}|${offset}` -> Uint8Array

  function configure(options) {
    if (!options || typeof options !== "object") return;
    if (typeof options.dataBaseUrl === "string") cfg.dataBaseUrl = options.dataBaseUrl.replace(/\/+$/, "");
    if (typeof options.airportsUrl === "string") cfg.airportsUrl = options.airportsUrl;
    if (typeof options.liveApiUrl === "string") cfg.liveApiUrl = options.liveApiUrl;
    if (typeof options.metaCacheTtlMs === "number") cfg.metaCacheTtlMs = options.metaCacheTtlMs;
    if (typeof options.liveCacheTtlMs === "number") cfg.liveCacheTtlMs = options.liveCacheTtlMs;
    if (options.clearCache) {
      _metaCache = { sfc: null, prof: null, fetchedAt: 0 };
      _liveCache = { data: null, fetchedAt: 0 };
      _pointCache.clear();
    }
  }

  // ============================================================================
  // NUMERIC & DATE HELPERS
  // ============================================================================

  function roundTo(val, dec) {
    const f = Math.pow(10, dec);
    return Math.round((val + Number.EPSILON * (val >= 0 ? 1 : -1)) * f) / f;
  }

  function pyRound(val) {
    // Banker's rounding (round half to even) to match Python round()
    const r = Math.floor(val);
    const diff = val - r;
    if (diff < 0.5) return r;
    if (diff > 0.5) return r + 1;
    return r % 2 === 0 ? r : r + 1;
  }

  function rad(d) { return (d * Math.PI) / 180.0; }
  function deg(r) { return (r * 180.0) / Math.PI; }

  function pyMod(a, m) {
    return ((a % m) + m) % m;
  }

  function pad2(n) {
    return String(Math.floor(n)).padStart(2, "0");
  }

  function fmtIsoUtc(dt) {
    return `${dt.getUTCFullYear()}-${pad2(dt.getUTCMonth() + 1)}-${pad2(dt.getUTCDate())}T${pad2(dt.getUTCHours())}:${pad2(dt.getUTCMinutes())}Z`;
  }

  function fmtHhmmUtc(dt) {
    return `${pad2(dt.getUTCHours())}:${pad2(dt.getUTCMinutes())}Z`;
  }

  function fmtDayLabel(dt) {
    return `${SHORT_DAYS[dt.getUTCDay()]} ${pad2(dt.getUTCDate())}/${pad2(dt.getUTCMonth() + 1)}`;
  }

  function fmtDateShort(dt) {
    return `${pad2(dt.getUTCDate())}/${pad2(dt.getUTCMonth() + 1)}`;
  }

  function fmtDateIso(dt) {
    return `${dt.getUTCFullYear()}-${pad2(dt.getUTCMonth() + 1)}-${pad2(dt.getUTCDate())}`;
  }

  function dayOfYearUtc(dt) {
    const start = Date.UTC(dt.getUTCFullYear(), 0, 1);
    const curr = Date.UTC(dt.getUTCFullYear(), dt.getUTCMonth(), dt.getUTCDate());
    return Math.floor((curr - start) / 86400000) + 1;
  }

  function decodeFloat16LE(bytes, off) {
    const h = bytes[off] | (bytes[off + 1] << 8);
    const s = (h & 0x8000) >> 15;
    const e = (h & 0x7c00) >> 10;
    const f = h & 0x03ff;
    if (e === 0) {
      return (s ? -1 : 1) * Math.pow(2, -14) * (f / 1024);
    }
    if (e === 0x1f) {
      return f ? NaN : (s ? -Infinity : Infinity);
    }
    return (s ? -1 : 1) * Math.pow(2, e - 15) * (1 + f / 1024);
  }

  function dequantQuad(q, scale) {
    return q === 255 ? null : scale * (q * q);
  }

  function dequant4bitCenter(cls, thresholds) {
    if (cls <= 0) return 0.0;
    if (cls >= thresholds.length - 1) return thresholds[thresholds.length - 1];
    return thresholds[cls];
  }

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  // ============================================================================
  // MINIMAL PROTOBUF WIRE DECODER (bytes length-delimited fields only)
  // ============================================================================

  function decodeProtoFields(u8) {
    const out = {};
    let pos = 0;
    const len = u8.length;
    while (pos < len) {
      // Read varint tag
      let tag = 0;
      let shift = 0;
      while (pos < len) {
        const b = u8[pos++];
        tag |= (b & 0x7f) << shift;
        if ((b & 0x80) === 0) break;
        shift += 7;
      }
      const fieldNum = tag >>> 3;
      const wireType = tag & 0x07;
      if (wireType === 2) {
        // Length-delimited bytes
        let flen = 0;
        shift = 0;
        while (pos < len) {
          const b = u8[pos++];
          flen |= (b & 0x7f) << shift;
          if ((b & 0x80) === 0) break;
          shift += 7;
        }
        out[fieldNum] = u8.subarray(pos, pos + flen);
        pos += flen;
      } else if (wireType === 0) {
        // Skip varint
        while (pos < len && (u8[pos++] & 0x80) !== 0) {}
      } else if (wireType === 1) {
        pos += 8;
      } else if (wireType === 5) {
        pos += 4;
      } else {
        throw new Error(`Unsupported protobuf wire type ${wireType} at byte ${pos}`);
      }
    }
    return out;
  }

  // ============================================================================
  // BINARY PAYLOAD DECODERS (exact mirror of binary_io.py)
  // ============================================================================

  function u16LE(dv, off) {
    const v = dv.getUint16(off, true);
    return v === 65535 ? null : v;
  }

  function i8Half(dv, off) {
    const v = dv.getInt8(off);
    return v === -128 ? null : roundTo(v * 0.5, 1);
  }

  function i8Scale(dv, off, scale) {
    const v = dv.getInt8(off);
    return v === -128 ? null : roundTo(v * scale, 1);
  }

  function decodeHeader(bytes) {
    if (!bytes || bytes.length < 16) {
      throw new Error("Invalid point header (< 16 bytes)");
    }
    const dv = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
    return {
      plat: dv.getFloat32(0, true),
      plon: dv.getFloat32(4, true),
      run_ts: dv.getUint32(8, true),
      orog_u16: dv.getUint16(12, true),
      first_h: dv.getUint8(14),
      flags: dv.getUint8(15),
    };
  }

  function dewpointFromTRh(tC, rhPct) {
    const rh = Math.max(1.0, Math.min(100.0, rhPct));
    const a = 17.625;
    const b = 243.04;
    const gamma = Math.log(rh / 100.0) + (a * tC) / (b + tC);
    return (b * gamma) / (a - gamma);
  }

  function visLabel(visCode) {
    if (visCode === null || visCode < 0 || visCode >= VIS_CLASSES_M.length) return null;
    return VIS_CLASSES_M[visCode];
  }

  function decodeSfcStep(u8, dv, base, validTs, stepH) {
    const cLow = u16LE(dv, base);
    const cHigh = u16LE(dv, base + 2);
    const cTop = u16LE(dv, base + 4);
    const sctM = u16LE(dv, base + 6);
    const l2M = u16LE(dv, base + 8);
    const cmeta = u8[base + 10];
    const l2Oct = u8[base + 11] === 255 ? null : u8[base + 11];
    const blhM = u16LE(dv, base + 12);
    const cape = dequantQuad(u8[base + 14], CAPE_QUAD_SCALE);
    const iso0M = u16LE(dv, base + 15);
    const qnhRaw = u16LE(dv, base + 17);
    const visC = u8[base + 19] === 255 ? null : u8[base + 19];
    const iceB = u16LE(dv, base + 20);
    const iceT = u16LE(dv, base + 22);
    const hf = u8[base + 24];
    const w500Kt = u8[base + 25] === 255 ? null : u8[base + 25];
    const w500Dir = u8[base + 26] === 255 ? null : u8[base + 26] * 2;
    const t2m = i8Half(dv, base + 27);
    const td2m = i8Half(dv, base + 28);
    const wSfc = u8[base + 29] === 255 ? null : roundTo(u8[base + 29] * 0.5, 1);
    const gSfc = u8[base + 30] === 255 ? null : roundTo(u8[base + 30] * 0.5, 1);
    const dSfc = u8[base + 31] === 255 ? null : u8[base + 31] * 2;
    const precip = dequantQuad(u8[base + 32], PRECIP_QUAD_SCALE);
    const sg = u8[base + 33];
    const storm = u8[base + 34] === 255 ? null : u8[base + 34];
    const lcc = u8[base + 35] === 255 ? null : u8[base + 35];
    const mcc = u8[base + 36] === 255 ? null : u8[base + 36];
    const hcc = u8[base + 37] === 255 ? null : u8[base + 37];

    const spread = t2m !== null && td2m !== null ? roundTo(t2m - td2m, 1) : null;
    const dt = new Date(validTs * 1000);

    return {
      step_hour: stepH,
      valid_ts_utc: validTs,
      valid_iso_utc: fmtIsoUtc(dt),
      valid_hhmm_utc: fmtHhmmUtc(dt),
      day_label: fmtDayLabel(dt),
      ceiling_low_m: cLow,
      ceiling_high_m: cHigh,
      ceiling_low_ft: cLow !== null ? pyRound(cLow * M_TO_FT) : null,
      ceiling_high_ft: cHigh !== null ? pyRound(cHigh * M_TO_FT) : null,
      ceiling_top_m: cTop,
      ceiling_top_ft: cTop !== null ? pyRound(cTop * M_TO_FT) : null,
      sct_base_m: sctM,
      sct_base_ft: sctM !== null ? pyRound(sctM * M_TO_FT) : null,
      layer2_base_m: l2M,
      layer2_base_ft: l2M !== null ? pyRound(l2M * M_TO_FT) : null,
      layer2_octas: l2Oct,
      max_octas_3km: cmeta & 0x0f,
      ceiling_soft_grad: Boolean(cmeta & 0x10),
      ceiling_thin_cloud: Boolean(cmeta & 0x20),
      ceiling_is_overlap: Boolean(cmeta & 0x40),
      fog_10m: Boolean(cmeta & 0x80),
      blh_m: blhM,
      blh_ft: blhM !== null ? pyRound(blhM * M_TO_FT) : null,
      cape_jkg: cape !== null ? pyRound(cape) : null,
      iso0_m: iso0M,
      iso0_ft: iso0M !== null ? pyRound(iso0M * M_TO_FT) : null,
      qnh_hpa: qnhRaw !== null ? roundTo(qnhRaw * 0.1, 1) : null,
      qnh_floor_hpa: qnhRaw !== null ? Math.floor(qnhRaw / 10) : null,
      vis_est_code: visC,
      vis_est_m: visLabel(visC),
      icing_base_m: iceB,
      icing_top_m: iceT,
      icing_base_ft: iceB !== null ? pyRound(iceB * M_TO_FT) : null,
      icing_top_ft: iceT !== null ? pyRound(iceT * M_TO_FT) : null,
      icing_sev: hf & 0x03,
      turb_sev: (hf >> 2) & 0x03,
      shear_sev: (hf >> 4) & 0x03,
      fzra_inversion: Boolean(hf & 0x40),
      virga: Boolean(hf & 0x80),
      wind_500m_kt: w500Kt,
      wind_500m_dir_true: w500Dir,
      t2m_c: t2m,
      td2m_c: td2m,
      spread_c: spread,
      wind_kt: wSfc,
      gust_kt: gSfc,
      wind_dir_true: dSfc,
      precip_mmh: precip !== null ? roundTo(precip, 2) : null,
      snow_mmh: dequant4bitCenter(sg & 0x0f, PRECIP_4BIT_THRESHOLDS_MMH),
      graupel_mmh: dequant4bitCenter((sg >> 4) & 0x0f, PRECIP_4BIT_THRESHOLDS_MMH),
      storm_prob_pct: storm,
      lcc_pct: lcc,
      mcc_pct: mcc,
      hcc_pct: hcc,
    };
  }

  function decodeSfcPayload(rawU8, meta, y, x, offset) {
    const fields = decodeProtoFields(rawU8);
    const hdr = decodeHeader(fields[1]);
    const rhBytes = fields[2] || new Uint8Array(6);
    const hourlyBytes = fields[3] || new Uint8Array(0);
    const dvHourly = new DataView(hourlyBytes.buffer, hourlyBytes.byteOffset, hourlyBytes.byteLength);

    const r24 = rhBytes.length >= 2 ? decodeFloat16LE(rhBytes, 0) : NaN;
    const r48 = rhBytes.length >= 4 ? decodeFloat16LE(rhBytes, 2) : NaN;
    const r72 = rhBytes.length >= 6 ? decodeFloat16LE(rhBytes, 4) : NaN;

    const nh = meta.n_hours;
    const sb = meta.step_bytes;
    const steps = [];
    for (let i = 0; i < nh; i++) {
      const stepH = hdr.first_h + i;
      const vts = hdr.run_ts + stepH * 3600;
      steps.push(decodeSfcStep(hourlyBytes, dvHourly, i * sb, vts, stepH));
    }

    return {
      grid_y: y,
      grid_x: x,
      grid_lat: roundTo(hdr.plat, 4),
      grid_lon: roundTo(hdr.plon, 4),
      run_timestamp_utc: hdr.run_ts,
      run_utc: meta.run_utc,
      model_orog_m: hdr.orog_u16 === 65535 ? null : hdr.orog_u16,
      model_orog_ft: hdr.orog_u16 === 65535 ? null : pyRound(hdr.orog_u16 * M_TO_FT),
      first_step_hour: hdr.first_h,
      flags: hdr.flags,
      runway_precip_history: {
        rain_24h_mm: Number.isFinite(r24) ? roundTo(r24, 1) : null,
        rain_48h_mm: Number.isFinite(r48) ? roundTo(r48, 1) : null,
        rain_72h_mm: Number.isFinite(r72) ? roundTo(r72, 1) : null,
      },
      byte_range: {
        file: SFC_BIN_NAME,
        offset: offset,
        end: offset + meta.point_byte_size - 1,
        bytes: meta.point_byte_size,
      },
      hourly: steps,
    };
  }

  function decodeProfPayload(rawU8, meta, y, x, offset) {
    const fields = decodeProtoFields(rawU8);
    const hdr = decodeHeader(fields[1]);
    const orogM = hdr.orog_u16 === 65535 ? 0 : hdr.orog_u16;
    const cube = fields[2] || new Uint8Array(0);
    const dvCube = new DataView(cube.buffer, cube.byteOffset, cube.byteLength);

    const nh = meta.n_hours;
    const nl = meta.n_levels;
    const lb = meta.level_bytes;
    const levelsMeta = meta.levels;

    const hourlyProf = [];
    for (let h = 0; h < nh; h++) {
      const lvlList = [];
      const hBase = h * nl * lb;
      for (let li = 0; li < nl; li++) {
        const off = hBase + li * lb;
        const lm = levelsMeta[li];
        const ws = Number(lm.wind_scale_kt || 1.0);
        const uKt = i8Scale(dvCube, off, ws);
        const vKt = i8Scale(dvCube, off + 1, ws);
        const tC = i8Half(dvCube, off + 2);
        const rh = cube[off + 3] === 255 ? null : cube[off + 3];
        const cc = cube[off + 4] === 255 ? null : cube[off + 4];
        const clwc = dequantQuad(cube[off + 5], CLWC_QUAD_SCALE);
        const tke = dequantQuad(cube[off + 6], TKE_QUAD_SCALE);
        const hy = cube[off + 7];
        const rainMr = dequant4bitCenter(hy & 0x0f, HYDRO_4BIT_THRESHOLDS_GKG);
        const snowMr = dequant4bitCenter((hy >> 4) & 0x0f, HYDRO_4BIT_THRESHOLDS_GKG);

        const spdKt = uKt !== null && vKt !== null ? roundTo(Math.hypot(uKt, vKt), 1) : null;
        const dirT = uKt !== null && vKt !== null ? pyRound(pyMod(270.0 - deg(Math.atan2(vKt, uKt)), 360.0)) : null;
        const tdC = tC !== null && rh !== null && rh > 0 ? roundTo(dewpointFromTRh(tC, rh), 1) : null;

        let altAglM, altAmslM;
        if (lm.type === "AGL") {
          altAglM = parseInt(lm.value, 10);
          altAmslM = orogM + altAglM;
        } else {
          const stdM = PL_STD_ALT_M[parseInt(lm.value, 10)] || 3000;
          altAmslM = stdM;
          altAglM = Math.max(0, stdM - orogM);
        }

        lvlList.push({
          type: lm.type,
          value: lm.value,
          label: lm.label,
          alt_agl_m: altAglM,
          alt_agl_ft: pyRound(altAglM * M_TO_FT),
          alt_amsl_m: altAmslM,
          alt_amsl_ft: pyRound(altAmslM * M_TO_FT),
          u_kt: uKt,
          v_kt: vKt,
          wind_kt: spdKt,
          wind_dir_true: dirT,
          t_c: tC,
          td_c: tdC,
          rh_pct: rh,
          cc_pct: cc,
          clwc_gkg: clwc !== null ? roundTo(clwc, 3) : null,
          tke_m2s2: tke !== null ? roundTo(tke, 2) : null,
          rain_mr_gkg: rainMr,
          snow_mr_gkg: snowMr,
        });
      }
      hourlyProf.push(lvlList);
    }

    return {
      grid_y: y,
      grid_x: x,
      grid_lat: roundTo(hdr.plat, 4),
      grid_lon: roundTo(hdr.plon, 4),
      run_timestamp_utc: hdr.run_ts,
      model_orog_m: hdr.orog_u16 === 65535 ? null : orogM,
      levels: levelsMeta,
      byte_range: {
        file: PROF_BIN_NAME,
        offset: offset,
        end: offset + meta.point_byte_size - 1,
        bytes: meta.point_byte_size,
      },
      hourly_profiles: hourlyProf,
    };
  }

  // ============================================================================
  // HTTP RANGE FETCHING & METADATA
  // ============================================================================

  function coordsToYX(meta, lat, lon) {
    const ny = meta.spatial_shape[0];
    const nx = meta.spatial_shape[1];
    const bb = meta.bbox;
    const d = meta.delta;
    const y = pyRound((bb.lat_max - lat) / d);
    const x = pyRound((lon - bb.lon_min) / d);
    return [Math.max(0, Math.min(ny - 1, y)), Math.max(0, Math.min(nx - 1, x))];
  }

  async function fetchMetadata(force) {
    const now = Date.now();
    if (!force && _metaCache.sfc && _metaCache.prof && now - _metaCache.fetchedAt < cfg.metaCacheTtlMs) {
      return { sfc: _metaCache.sfc, prof: _metaCache.prof };
    }
    const base = cfg.dataBaseUrl;
    const [sfcRes, profRes] = await Promise.all([
      fetch(`${base}/${SFC_META_NAME}`, { cache: "no-cache" }),
      fetch(`${base}/${PROF_META_NAME}`, { cache: "no-cache" }),
    ]);
    if (!sfcRes.ok || !profRes.ok) {
      throw new Error(`Métadonnées AROME inaccessibles (${sfcRes.status}/${profRes.status})`);
    }
    const [sfc, prof] = await Promise.all([sfcRes.json(), profRes.json()]);
    // Clear point cache if a new model run arrived
    if (_metaCache.sfc && _metaCache.sfc.run_timestamp_utc !== sfc.run_timestamp_utc) {
      _pointCache.clear();
    }
    _metaCache = { sfc, prof, fetchedAt: now };
    return { sfc, prof };
  }

  async function fetchRange(url, offset, length) {
    const end = offset + length - 1;
    const res = await fetch(url, {
      headers: { Range: `bytes=${offset}-${end}` },
    });
    if (res.status === 206) {
      const buf = await res.arrayBuffer();
      if (buf.byteLength !== length) {
        throw new Error(`Réponse Range tronquée : ${buf.byteLength}/${length} octets`);
      }
      return new Uint8Array(buf);
    }
    if (res.status === 200) {
      const buf = await res.arrayBuffer();
      if (offset + length > buf.byteLength) {
        throw new Error(`Réponse 200 trop courte pour slice ${offset}..${end}`);
      }
      return new Uint8Array(buf.slice(offset, offset + length));
    }
    throw new Error(`HTTP Range échoué (${res.status}) sur ${url}`);
  }

  async function readSfcPoint(meta, lat, lon) {
    const [y, x] = coordsToYX(meta, lat, lon);
    const nx = meta.spatial_shape[1];
    const ptSize = meta.point_byte_size;
    const offset = (y * nx + x) * ptSize;
    const cacheKey = `${meta.run_timestamp_utc}|sfc|${offset}`;
    let raw = _pointCache.get(cacheKey);
    if (!raw) {
      raw = await fetchRange(`${cfg.dataBaseUrl}/${SFC_BIN_NAME}`, offset, ptSize);
      _pointCache.set(cacheKey, raw);
    }
    return decodeSfcPayload(raw, meta, y, x, offset);
  }

  async function readProfPoint(meta, lat, lon) {
    const [y, x] = coordsToYX(meta, lat, lon);
    const nx = meta.spatial_shape[1];
    const ptSize = meta.point_byte_size;
    const offset = (y * nx + x) * ptSize;
    const cacheKey = `${meta.run_timestamp_utc}|prof|${offset}`;
    let raw = _pointCache.get(cacheKey);
    if (!raw) {
      raw = await fetchRange(`${cfg.dataBaseUrl}/${PROF_BIN_NAME}`, offset, ptSize);
      _pointCache.set(cacheKey, raw);
    }
    return decodeProfPayload(raw, meta, y, x, offset);
  }

  // ============================================================================
  // AIRPORT CATALOG (OurAirports JSON)
  // ============================================================================

  async function ensureCatalog() {
    if (_catalogCache.airports) return _catalogCache;
    const res = await fetch(cfg.airportsUrl);
    if (!res.ok) throw new Error(`Catalogue aérodromes inaccessible (${res.status})`);
    const raw = await res.json();
    const list = Array.isArray(raw) ? raw : (raw.airports || []);
    const byIdent = new Map();
    for (const ap of list) {
      const id = (ap.ident || "").toUpperCase();
      if (id) byIdent.set(id, ap);
      if (ap.gps_code && !byIdent.has(ap.gps_code.toUpperCase())) byIdent.set(ap.gps_code.toUpperCase(), ap);
      if (ap.local_code && !byIdent.has(ap.local_code.toUpperCase())) byIdent.set(ap.local_code.toUpperCase(), ap);
    }
    _catalogCache = { airports: list, byIdent };
    return _catalogCache;
  }

  async function searchAirports(query, limit = 20, country = null) {
    const cat = await ensureCatalog();
    const q = (query || "").trim().toLowerCase();
    if (!q) {
      const defaults = ["LFPN", "LFLL", "LFBI", "LFMN", "LFKJ", "LFST", "LFRB", "LFBO", "LFOT", "LFNG", "LF3751"];
      const res = [];
      for (const d of defaults) {
        if (cat.byIdent.has(d)) res.push(cat.byIdent.get(d));
      }
      if (res.length < limit) {
        for (const ap of cat.airports) {
          if (!res.includes(ap)) res.push(ap);
          if (res.length >= limit) break;
        }
      }
      return { query: query || "", count: Math.min(res.length, limit), results: res.slice(0, limit) };
    }

    const cUpper = country ? country.toUpperCase() : null;
    const scored = [];
    for (const ap of cat.airports) {
      if (cUpper && ap.country !== cUpper) continue;
      const ident = (ap.ident || "").toLowerCase();
      const local = (ap.local_code || "").toLowerCase();
      const name = (ap.name || "").toLowerCase();
      const city = (ap.municipality || "").toLowerCase();
      const iata = (ap.iata || "").toLowerCase();
      let score = -1;
      if (ident === q || local === q || (iata && iata === q)) score = 100;
      else if (ident.startsWith(q) || local.startsWith(q)) score = 80;
      else if (city.startsWith(q)) score = 65;
      else if (name.startsWith(q)) score = 60;
      else if (ident.includes(q) || local.includes(q)) score = 50;
      else if (city.includes(q) || name.includes(q)) score = 35;
      if (score < 0) continue;
      if (ap.country === "FR") score += 8;
      if (ap.type === "large_airport") score += 4;
      else if (ap.type === "medium_airport") score += 3;
      else if (ap.type === "small_airport") score += 2;
      else if (ap.type === "heliport") score -= 6;
      if (ap.runways && ap.runways.length > 0) score += 2;
      scored.push([score, ap]);
    }
    scored.sort((a, b) => (b[0] !== a[0] ? b[0] - a[0] : (a[1].ident || "").localeCompare(b[1].ident || "")));
    const results = scored.slice(0, limit).map((pair) => pair[1]);
    return { query: query || "", count: results.length, results };
  }

  function findNearestAirports(catalog, lat, lon, opts) {
    const limit = (opts && opts.limit) || 6;
    const minRunwayM = (opts && opts.minRunwayM) || 450;
    const excl = new Set(((opts && opts.excludeIdents) || []).map((x) => x.toUpperCase()));
    const maxDistNm = (opts && opts.maxDistNm) || 50.0;
    const includeHeli = Boolean(opts && opts.includeHeliports);
    const out = [];
    for (const ap of catalog.airports) {
      if (excl.has((ap.ident || "").toUpperCase())) continue;
      if (!includeHeli && ap.type === "heliport") continue;
      if (Math.abs(ap.lat - lat) > maxDistNm / 45.0 || Math.abs(ap.lon - lon) > maxDistNm / 30.0) continue;
      const rwys = ap.runways || [];
      let maxLen = 0;
      let hasPaved = false;
      for (const r of rwys) {
        if ((r.length_m || 0) > maxLen) maxLen = r.length_m || 0;
        if (!r.is_grass) hasPaved = true;
      }
      if (minRunwayM > 0 && maxLen < minRunwayM) continue;
      const d = haversineNm(lat, lon, ap.lat, ap.lon);
      if (d <= maxDistNm) {
        const brg = initialBearingDeg(lat, lon, ap.lat, ap.lon);
        out.push([
          d,
          Object.assign({}, ap, {
            dist_nm: roundTo(d, 1),
            bearing_true: pyRound(brg),
            max_runway_m: maxLen,
            has_paved: hasPaved,
          }),
        ]);
      }
    }
    out.sort((a, b) => a[0] - b[0]);
    return out.slice(0, limit).map((x) => x[1]);
  }

  // ============================================================================
  // AERONAUTICAL PHYSICS (exact mirror of aero_proto/physics.py)
  // ============================================================================

  function haversineNm(lat1, lon1, lat2, lon2) {
    const rNm = 3440.065;
    const p1 = rad(lat1);
    const p2 = rad(lat2);
    const dp = rad(lat2 - lat1);
    const dl = rad(lon2 - lon1);
    const a = Math.pow(Math.sin(dp / 2.0), 2) + Math.cos(p1) * Math.cos(p2) * Math.pow(Math.sin(dl / 2.0), 2);
    return 2.0 * rNm * Math.asin(Math.min(1.0, Math.sqrt(a)));
  }

  function initialBearingDeg(lat1, lon1, lat2, lon2) {
    const p1 = rad(lat1);
    const p2 = rad(lat2);
    const dl = rad(lon2 - lon1);
    const y = Math.sin(dl) * Math.cos(p2);
    const x = Math.cos(p1) * Math.sin(p2) - Math.sin(p1) * Math.cos(p2) * Math.cos(dl);
    return pyMod(deg(Math.atan2(y, x)) + 360.0, 360.0);
  }

  function magneticDeclinationDeg(lat, lon) {
    return roundTo(2.0 + 0.34 * (lon - 2.3) + 0.04 * (lat - 46.5), 1);
  }

  function trueToMagneticDeg(trueDeg, lat, lon) {
    return pyMod(trueDeg - magneticDeclinationDeg(lat, lon), 360.0);
  }

  function densityAltitudeInfo(elevFt, qnhHpa, tempC) {
    if (qnhHpa === null || qnhHpa === undefined || tempC === null || tempC === undefined) {
      return { qnh_floor_hpa: null, pressure_alt_ft: null, density_alt_ft: null, isa_temp_c: null, delta_isa_c: null };
    }
    const qnhFloor = Math.floor(qnhHpa);
    const paFt = elevFt + (1013.25 - qnhHpa) * 27.3;
    const isaT = 15.0 - 0.0019812 * paFt;
    const deltaIsa = tempC - isaT;
    const daFt = paFt + 118.8 * deltaIsa;
    return {
      qnh_floor_hpa: qnhFloor,
      pressure_alt_ft: pyRound(paFt),
      density_alt_ft: pyRound(daFt),
      isa_temp_c: roundTo(isaT, 1),
      delta_isa_c: roundTo(deltaIsa, 1),
    };
  }

  function carbIcingRisk(tempC, tdC) {
    if (tempC === null || tempC === undefined || tdC === null || tdC === undefined) {
      return { level: "UNKNOWN", code: -1, label: "Indisponible", detail: "" };
    }
    const spread = Math.max(0.0, tempC - tdC);
    if (tempC < -12.0 || tempC > 32.0) {
      return { level: "NONE", code: 0, label: "Nul / Très faible", detail: "Hors enveloppe thermique carbu" };
    }
    if (-5.0 <= tempC && tempC <= 22.0 && spread <= 3.0) {
      return {
        level: "SEVERE",
        code: 3,
        label: "Sévère (tous régimes)",
        detail: `T=${tempC.toFixed(1)}°C, T−Td=${spread.toFixed(1)}°C — réchauffe carbu préventive indispensable`,
      };
    }
    if ((-8.0 <= tempC && tempC <= 26.0 && spread <= 6.5) || (-2.0 <= tempC && tempC <= 15.0 && spread <= 9.0)) {
      if (0.0 <= tempC && tempC <= 18.0 && spread <= 6.0) {
        return {
          level: "MOD_CRUISE_SEV_DESCENT",
          code: 2,
          label: "Modéré croisière / Sévère descente",
          detail: `T=${tempC.toFixed(1)}°C, T−Td=${spread.toFixed(1)}°C — surveiller RPM/PA, réchauffe avant réduction`,
        };
      }
      return {
        level: "MOD_DESCENT",
        code: 1,
        label: "Modéré gaz réduits / Descente",
        detail: `T=${tempC.toFixed(1)}°C, T−Td=${spread.toFixed(1)}°C — risque en finale / descente`,
      };
    }
    if (-5.0 <= tempC && tempC <= 30.0 && spread <= 14.0) {
      return {
        level: "LIGHT_DESCENT",
        code: 1,
        label: "Léger gaz réduits",
        detail: `T=${tempC.toFixed(1)}°C, T−Td=${spread.toFixed(1)}°C — vigilance en longue descente`,
      };
    }
    return { level: "NONE", code: 0, label: "Nul / Faible", detail: `Air sec (T−Td=${spread.toFixed(1)}°C)` };
  }

  function runwayWindComponents(windDirTrue, windKt, gustKt, runways, lat, lon) {
    const decl = magneticDeclinationDeg(lat, lon);
    if (windDirTrue === null || windDirTrue === undefined || windKt === null || windKt === undefined) {
      return { declination_deg: decl, wind_dir_mag: null, best_qfu: null, ends: [] };
    }
    const windMag = pyMod(windDirTrue - decl, 360.0);
    const gKt = gustKt !== null && gustKt !== undefined ? Math.max(windKt, gustKt) : windKt;
    const ends = [];

    for (const rwy of (runways || [])) {
      for (const side of ["le", "he"]) {
        const ident = rwy[`${side}_ident`];
        const hdgT = rwy[`${side}_hdg_true`];
        if (!ident || hdgT === null || hdgT === undefined) continue;
        const hdgM = pyMod(hdgT - decl, 360.0);
        const ang = rad(windDirTrue - hdgT);
        const hw = windKt * Math.cos(ang);
        const xw = windKt * Math.sin(ang);
        const hwG = gKt * Math.cos(ang);
        const xwG = gKt * Math.sin(ang);
        ends.push({
          rwy_id: `${rwy.le_ident || ""}/${rwy.he_ident || ""}`,
          qfu: ident,
          hdg_true: roundTo(hdgT, 1),
          hdg_mag: roundTo(hdgM, 1),
          length_m: rwy.length_m ?? null,
          length_ft: rwy.length_ft ?? null,
          surface: rwy.surface || "UNK",
          is_grass: Boolean(rwy.is_grass),
          lighted: Boolean(rwy.lighted),
          headwind_kt: roundTo(hw, 1),
          crosswind_kt: roundTo(Math.abs(xw), 1),
          crosswind_side: xw > 0.2 ? "D" : (xw < -0.2 ? "G" : "-"),
          gust_headwind_kt: roundTo(hwG, 1),
          gust_crosswind_kt: roundTo(Math.abs(xwG), 1),
          rel_angle_deg: roundTo(pyMod(windDirTrue - hdgT + 540.0, 360.0) - 180.0, 1),
        });
      }
    }

    let best = null;
    if (ends.length > 0) {
      best = ends[0];
      for (let i = 1; i < ends.length; i++) {
        const e = ends[i];
        if (
          e.headwind_kt > best.headwind_kt ||
          (e.headwind_kt === best.headwind_kt && e.crosswind_kt < best.crosswind_kt) ||
          (e.headwind_kt === best.headwind_kt && e.crosswind_kt === best.crosswind_kt && (e.length_m || 0) > (best.length_m || 0))
        ) {
          best = e;
        }
      }
    }

    return {
      declination_deg: decl,
      wind_dir_true: roundTo(windDirTrue, 1),
      wind_dir_mag: roundTo(windMag, 1),
      best_qfu: best,
      ends,
    };
  }

  function solarEphemeris(lat, lon, dateObj) {
    const doy = dayOfYearUtc(dateObj);
    const hourUtc = dateObj.getUTCHours() + dateObj.getUTCMinutes() / 60.0 + dateObj.getUTCSeconds() / 3600.0;
    const gamma = (2.0 * Math.PI / 365.0) * (doy - 1 + (hourUtc - 12.0) / 24.0);

    const eqtime = 229.18 * (
      0.000075 +
      0.001868 * Math.cos(gamma) -
      0.032077 * Math.sin(gamma) -
      0.014615 * Math.cos(2 * gamma) -
      0.040849 * Math.sin(2 * gamma)
    );
    const decl =
      0.006918 -
      0.399912 * Math.cos(gamma) +
      0.070257 * Math.sin(gamma) -
      0.006758 * Math.cos(2 * gamma) +
      0.000907 * Math.sin(2 * gamma) -
      0.002697 * Math.cos(3 * gamma) +
      0.00148 * Math.sin(3 * gamma);

    const latR = rad(lat);
    let cosHa = Math.cos(rad(90.833)) / (Math.cos(latR) * Math.cos(decl)) - Math.tan(latR) * Math.tan(decl);
    cosHa = Math.max(-1.0, Math.min(1.0, cosHa));
    const haDeg = deg(Math.acos(cosHa));

    const sunriseMin = 720.0 - 4.0 * (lon + haDeg) - eqtime;
    const sunsetMin = 720.0 - 4.0 * (lon - haDeg) - eqtime;
    const midnightMs = Date.UTC(dateObj.getUTCFullYear(), dateObj.getUTCMonth(), dateObj.getUTCDate());
    const srMs = midnightMs + sunriseMin * 60000;
    const ssMs = midnightMs + sunsetMin * 60000;

    const marginMin = Math.abs(lat) >= 30.0 ? 30 : 15;
    const aeroDayStartMs = srMs - marginMin * 60000;
    const aeroNightStartMs = ssMs + marginMin * 60000;

    const tst = hourUtc * 60.0 + eqtime + 4.0 * lon;
    const haNow = rad(tst / 4.0 - 180.0);
    const sinEl = Math.max(-1.0, Math.min(1.0, Math.sin(latR) * Math.sin(decl) + Math.cos(latR) * Math.cos(decl) * Math.cos(haNow)));
    const elDeg = deg(Math.asin(sinEl));
    const cosAz = (Math.sin(decl) - Math.sin(latR) * sinEl) / Math.max(1e-6, Math.cos(latR) * Math.cos(Math.asin(sinEl)));
    let azDeg = deg(Math.acos(Math.max(-1.0, Math.min(1.0, cosAz))));
    if (Math.sin(haNow) > 0) azDeg = 360.0 - azDeg;

    const nowMs = dateObj.getTime();
    return {
      sunrise_utc: fmtHhmmUtc(new Date(srMs)),
      sunset_utc: fmtHhmmUtc(new Date(ssMs)),
      aero_day_start_utc: fmtHhmmUtc(new Date(aeroDayStartMs)),
      aero_night_start_utc: fmtHhmmUtc(new Date(aeroNightStartMs)),
      aero_day_start_ts: Math.trunc(aeroDayStartMs / 1000),
      aero_night_start_ts: Math.trunc(aeroNightStartMs / 1000),
      margin_min: marginMin,
      sun_azimuth_deg: roundTo(azDeg, 1),
      sun_elevation_deg: roundTo(elDeg, 1),
      is_aero_night: nowMs < aeroDayStartMs || nowMs >= aeroNightStartMs,
    };
  }

  function solarEphemerisMultiDays(lat, lon, startDate, nDays = 3) {
    const out = [];
    const baseMs = startDate.getTime();
    for (let d = 0; d < Math.max(1, nDays); d++) {
      const dt = new Date(baseMs + d * 86400000);
      const eph = solarEphemeris(lat, lon, dt);
      out.push(Object.assign({
        day_offset: d,
        date_iso: fmtDateIso(dt),
        label: d === 0 ? "Aujourd’hui" : (d === 1 ? "Demain" : fmtDayLabel(dt)),
        date_short: fmtDateShort(dt),
      }, eph));
    }
    return out;
  }

  function estimateVisFromSfcStep(step) {
    const t2m = step.t2m_c;
    if (t2m === null || t2m === undefined) return step.vis_est_m;
    const td2m = step.td2m_c;
    let rh;
    if (td2m !== null && td2m !== undefined) {
      const a = 17.625;
      const b = 243.04;
      rh = Math.max(0.0, Math.min(100.0, 100.0 * Math.exp((a * td2m) / (b + td2m)) / Math.exp((a * t2m) / (b + t2m))));
    } else {
      rh = 65.0;
    }

    const w = step.wind_kt !== null && step.wind_kt !== undefined ? Number(step.wind_kt) : 5.0;
    const tp = Math.max(0.0, Number(step.precip_mmh || 0.0));
    const sn = Math.max(0.0, Number(step.snow_mmh || 0.0));
    const fog10 = Boolean(step.fog_10m);
    const oldVisM = step.vis_est_m;

    let beta = 0.12;
    const calmFactor = 1.0 - 0.70 * Math.max(0.0, Math.min(1.0, (w - 2.5) / 5.5));
    if (rh > 82.0) {
      const rhNorm = (rh - 82.0) / 18.0;
      beta += (0.55 * Math.pow(rhNorm, 3.5) + (rh > 97.0 ? 0.28 * Math.pow((rh - 97.0) / 3.0, 2.0) : 0.0)) * calmFactor;
    }
    if (tp > 0.05) beta += 0.16 * Math.pow(tp, 0.72);
    if (sn > 0.02) beta += 2.2 * Math.pow(sn, 0.78);
    if (fog10) beta += (w < 4.0 ? 2.8 : 1.8) * (oldVisM !== null && oldVisM <= 200 ? 1.2 : 1.0);

    const visM = Math.max(100.0, Math.min(10000.0, (2.996 / beta) * 1000.0));
    if (visM < 1000.0) return pyRound(visM / 100.0) * 100;
    if (visM < 5000.0) return pyRound(visM / 500.0) * 500;
    return pyRound(visM / 1000.0) * 1000;
  }

  function estimateQfeHpa(qnhHpa, elevFt, tempC) {
    if (qnhHpa === null || qnhHpa === undefined || elevFt === null || elevFt === undefined) return null;
    const elevM = Number(elevFt) / M_TO_FT;
    if (Math.abs(elevM) < 0.5) return roundTo(Number(qnhHpa), 1);
    let factor = Math.pow(Math.max(0.2, 1.0 - 2.25577e-5 * elevM), 5.25588);
    if (tempC !== null && tempC !== undefined && elevM > 0) {
      const isaT = 15.0 - 0.0065 * elevM;
      const tCorr = Math.max(-0.04, Math.min(0.04, (isaT - Number(tempC)) * 0.0004));
      factor *= 1.0 + tCorr;
    }
    return roundTo(Number(qnhHpa) * factor, 1);
  }

  function lclAglFt(tC, tdC) {
    if (tC === null || tC === undefined || tdC === null || tdC === undefined) return null;
    const spread = Math.max(0.0, Number(tC) - Number(tdC));
    return pyRound(400.0 * spread);
  }

  function takeoffPerfEstimate(elevFt, daFt, isGrass, grassLevel, headwindKt) {
    const notes = [];
    let factor = 1.0;
    let climbDelta = 0.0;
    if (daFt !== null && daFt !== undefined) {
      const daK = Number(daFt) / 1000.0;
      factor *= Math.max(0.75, 1.0 + 0.12 * daK);
      climbDelta = pyRound(-7.0 * daK);
      if (daFt > elevFt + 1000) {
        notes.push(`Alt. densité élevée (${pyRound(daFt)} ft) : roulage allongé, montée réduite`);
      }
    }
    if (isGrass) {
      if (grassLevel === "NOGO") {
        factor *= 1.40;
        notes.push("Piste herbe détrempée : majoration indicative +40 %");
      } else if (grassLevel === "CAUTION") {
        factor *= 1.25;
        notes.push("Piste herbe humide/grasse : majoration indicative +25 %");
      } else {
        factor *= 1.15;
        notes.push("Piste herbe sèche : majoration indicative +15 %");
      }
    }
    if (headwindKt !== null && headwindKt !== undefined) {
      if (headwindKt >= 0) {
        factor *= Math.max(0.70, 1.0 - 0.01 * headwindKt);
        if (headwindKt >= 8) notes.push(`Vent de face ${headwindKt.toFixed(0)} kt : gain roulage`);
      } else {
        const tw = Math.abs(headwindKt);
        factor *= 1.0 + 0.025 * tw;
        if (tw >= 3) notes.push(`Vent arrière ${tw.toFixed(0)} kt : forte pénalité décollage`);
      }
    }
    factor = roundTo(factor, 2);
    return {
      roll_factor: factor,
      roll_pct_delta: pyRound((factor - 1.0) * 100),
      climb_pct_delta: climbDelta,
      notes,
      disclaimer: "Estimation générique — se référer impérativement au manuel de vol",
    };
  }

  function runwaySunGlare(sunAzDeg, sunElDeg, runwayEnds) {
    if (sunElDeg < 0.0 || sunElDeg > 22.0) return [];
    const alerts = [];
    for (const end of (runwayEnds || [])) {
      if (end.hdg_true === null || end.hdg_true === undefined) continue;
      const delta = Math.abs(pyMod(Number(end.hdg_true) - Number(sunAzDeg) + 540.0, 360.0) - 180.0);
      if (delta <= 20.0) {
        alerts.push({
          qfu: end.qfu,
          rwy_id: end.rwy_id,
          delta_deg: roundTo(delta, 1),
          sun_el_deg: roundTo(sunElDeg, 1),
          sun_az_deg: roundTo(sunAzDeg, 1),
          severity: sunElDeg <= 12.0 && delta <= 12.0 ? "HIGH" : "MODERATE",
          label: `Soleil bas dans l'axe QFU ${end.qfu} (él. ${sunElDeg.toFixed(0)}°, Δ ${delta.toFixed(0)}°)`,
        });
      }
    }
    return alerts;
  }

  function detectVerticalDiagnostics(profileLevels, t2mC, td2mC, orogM, lat, lon) {
    const enriched = [];
    const inversions = [];

    let prevT = t2mC;
    let prevAltFt = pyRound(2.0 * M_TO_FT);
    let prevAmslFt = pyRound((orogM + 2.0) * M_TO_FT);

    let invActive = false;
    let invStartAgl = prevAltFt;
    let invStartAmsl = prevAmslFt;
    let invStartT = prevT;
    let maxWind = null;
    let maxTke = null;

    const orderedLevels = profileLevels.slice().sort((a, b) => (a.alt_agl_ft || 0) - (b.alt_agl_ft || 0));
    for (const lv of orderedLevels) {
      const item = Object.assign({}, lv);
      item.wind_dir_mag = lv.wind_dir_true !== null ? pyRound(trueToMagneticDeg(Number(lv.wind_dir_true), lat, lon)) : null;
      item.spread_c = lv.t_c !== null && lv.td_c !== null ? roundTo(Number(lv.t_c) - Number(lv.td_c), 1) : null;
      item.cloud_octas = lv.cc_pct !== null ? pyRound((lv.cc_pct * 8.0) / 100.0) : null;

      const clwc = lv.clwc_gkg || 0.0;
      let iceSev = 0;
      if (lv.t_c !== null && lv.t_c >= -20.0 && lv.t_c <= 0.0 && clwc >= 0.01) {
        iceSev = 1;
        if (clwc >= 0.10) iceSev = 2;
        if (clwc >= 0.40) iceSev = 3;
      }
      item.icing_level_sev = iceSev;

      const altAglFt = lv.alt_agl_ft || 0;
      const altAmslFt = lv.alt_amsl_ft || 0;
      const dzKft = (altAglFt - prevAltFt) / 1000.0;
      let lapse = null;
      let isInv = false;
      if (lv.t_c !== null && prevT !== null && dzKft > 0.02) {
        lapse = roundTo((Number(lv.t_c) - Number(prevT)) / dzKft, 1);
        isInv = Number(lv.t_c) - Number(prevT) > 0.1;
      }
      item.lapse_rate_c_per_1000ft = lapse;
      item.is_inversion = isInv;

      if (isInv && !invActive) {
        invActive = true;
        invStartAgl = prevAltFt;
        invStartAmsl = prevAmslFt;
        invStartT = prevT;
      } else if (!isInv && invActive) {
        if (invStartT !== null && prevT !== null) {
          inversions.push({
            base_agl_ft: invStartAgl,
            top_agl_ft: prevAltFt,
            base_amsl_ft: invStartAmsl,
            top_amsl_ft: prevAmslFt,
            delta_t_c: roundTo(Number(prevT) - Number(invStartT), 1),
          });
        }
        invActive = false;
      }

      if (lv.wind_kt !== null) {
        if (!maxWind || lv.wind_kt > maxWind.wind_kt) {
          maxWind = { label: lv.label, alt_amsl_ft: altAmslFt, wind_kt: lv.wind_kt, wind_dir_mag: item.wind_dir_mag };
        }
      }
      if (lv.tke_m2s2 !== null) {
        if (!maxTke || lv.tke_m2s2 > maxTke.tke_m2s2) {
          maxTke = { label: lv.label, alt_amsl_ft: altAmslFt, tke_m2s2: lv.tke_m2s2 };
        }
      }

      enriched.push(item);
      if (lv.t_c !== null) {
        prevT = lv.t_c;
        prevAltFt = altAglFt;
        prevAmslFt = altAmslFt;
      }
    }

    if (invActive && invStartT !== null && prevT !== null) {
      inversions.push({
        base_agl_ft: invStartAgl,
        top_agl_ft: prevAltFt,
        base_amsl_ft: invStartAmsl,
        top_amsl_ft: prevAmslFt,
        delta_t_c: roundTo(Number(prevT) - Number(invStartT), 1),
      });
    }

    return { levels: enriched, inversions, max_wind: maxWind, max_tke: maxTke };
  }

  function analyzeCeilingDetail(step, orogFt) {
    const loAgl = step.ceiling_low_ft;
    const hiAgl = step.ceiling_high_ft;
    const topAgl = step.ceiling_top_ft;
    const hasCeil = hiAgl !== null && hiAgl !== undefined;
    const orogI = pyRound(orogFt || 0);

    const flags = [];
    if (step.fog_10m) {
      flags.push({ code: "FOG10", label: "Brouillard 10 m", detail: "Nébulosité ≥ 50 % dès 10 m AGL (risque IMC au sol)." });
    }
    if (step.ceiling_is_overlap) {
      flags.push({ code: "OVERLAP", label: "Overlap multi-couches", detail: "Le seuil BKN (5/8) est atteint par cumul aléatoire de plusieurs couches partielles superposées." });
    }
    if (step.ceiling_soft_grad) {
      flags.push({ code: "SOFT", label: "Transition douce", detail: "La fraction nuageuse monte progressivement entre les deux bornes ; base réelle plus incertaine." });
    }
    if (step.ceiling_thin_cloud) {
      flags.push({ code: "THIN", label: "Couche mince / faible LWC", detail: "Eau liquide nuageuse < 0,015 g/kg : couche potentiellement transparente ou brume d’altitude." });
    }

    let thickness = null;
    if (hasCeil && topAgl !== null && topAgl !== undefined) {
      const midBase = ((loAgl || 0) + hiAgl) / 2.0;
      thickness = Math.max(0, pyRound(topAgl - midBase));
    }

    let onTopPossible = false;
    let onTopReason = "Pas de plafond BKN/OVC sous 10 000 ft AGL.";
    if (hasCeil) {
      const iceSev = step.icing_sev || 0;
      const storm = step.storm_prob_pct || 0;
      if (storm >= 25) {
        onTopReason = "Déconseillé : activité convective / risque orageux significatif.";
      } else if (step.fzra_inversion || iceSev >= 2) {
        onTopReason = "Déconseillé : givrage modéré/fort ou inversion FZRA en traversée.";
      } else if (topAgl === null || topAgl === undefined || topAgl > 12000) {
        onTopReason = "Incertain : sommet nuageux très élevé (> 12 000 ft AGL ou étendu).";
      } else if (thickness !== null && thickness <= 4000 && hiAgl <= 6000) {
        onTopPossible = true;
        onTopReason = `Envisageable (couche ~${thickness} ft d’épaisseur, sommet ~${topAgl} ft AGL) — vérifier destination dégagée et équipements.`;
      } else {
        onTopReason = `Couche épaisse (~${thickness || "?"} ft) ou sommet élevé (~${topAgl || "?"} ft AGL).`;
      }
    }

    return {
      has_ceiling: hasCeil,
      low_agl_ft: loAgl,
      high_agl_ft: hiAgl,
      low_amsl_ft: loAgl !== null && loAgl !== undefined ? orogI + loAgl : null,
      high_amsl_ft: hiAgl !== null && hiAgl !== undefined ? orogI + hiAgl : null,
      top_agl_ft: topAgl,
      top_amsl_ft: topAgl !== null && topAgl !== undefined ? orogI + topAgl : null,
      thickness_ft: thickness,
      on_top_possible: onTopPossible,
      on_top_reason: onTopReason,
      flags_explained: flags,
    };
  }

  function round50(val) {
    return pyRound(val / 50.0) * 50;
  }

  function fmtAltSpanFt(baseFt, topFt) {
    if (baseFt === null || baseFt === undefined) return "altitude";
    const b50 = round50(Number(baseFt));
    if (topFt === null || topFt === undefined || Math.abs(Number(topFt) - Number(baseFt)) < 100.0) {
      return `~${b50} ft AGL`;
    }
    return `${b50}–${round50(Number(topFt))} ft AGL`;
  }

  function computeFlyableWindows(enrichedHours, allowNight) {
    function group(targets) {
      const wins = [];
      let run = [];
      const flush = () => {
        if (!run.length) return;
        const [i0, h0] = run[0];
        const [i1, h1] = run[run.length - 1];
        const ceils = run.map((p) => p[1].ceiling_low_ft).filter((v) => v !== null && v !== undefined);
        const winds = run.map((p) => p[1].gust_kt || p[1].wind_kt || 0.0);
        const allGo = run.every((p) => p[1].verdict === "GO");
        let endIso = h1.valid_iso_utc;
        let endHhmm = h1.valid_hhmm_utc;
        let startTsOut = null;
        let endTsOut = null;
        if (h0.valid_ts_utc !== null && h0.valid_ts_utc !== undefined && h1.valid_ts_utc !== null && h1.valid_ts_utc !== undefined) {
          startTsOut = Math.trunc(h0.valid_ts_utc);
          endTsOut = Math.trunc(h1.valid_ts_utc) + 3600;
          const endDt = new Date(endTsOut * 1000);
          endIso = fmtIsoUtc(endDt);
          endHhmm = fmtHhmmUtc(endDt);
        }
        wins.push({
          status: allGo ? "GO" : "CAUTION",
          start_idx: i0,
          end_idx: i1,
          duration_h: run.length,
          start_iso: h0.valid_iso_utc,
          end_iso: endIso,
          start_hhmm: h0.valid_hhmm_utc,
          end_hhmm: endHhmm,
          start_ts_utc: startTsOut,
          end_ts_utc: endTsOut,
          day_label: h0.day_label,
          min_ceil_ft: ceils.length ? Math.min(...ceils) : null,
          max_wind_kt: winds.length ? roundTo(Math.max(...winds), 1) : null,
        });
        run = [];
      };
      for (let i = 0; i < enrichedHours.length; i++) {
        const h = enrichedHours[i];
        const okDay = allowNight || !h.is_aero_night;
        if (okDay && targets.includes(h.verdict)) run.push([i, h]);
        else flush();
      }
      flush();
      return wins;
    }
    const goWins = group(["GO"]);
    return goWins.length ? goWins : group(["GO", "CAUTION"]);
  }

  function recommendFlightAltitude(step, profileLevels, maxFlightAltFt) {
    const capFt = maxFlightAltFt !== null && maxFlightAltFt !== undefined ? maxFlightAltFt : 8500;
    const cLow = step.ceiling_low_ft;
    if (cLow !== null && cLow !== undefined && cLow < 1500) {
      const safeCap = round50(Math.max(0, cLow));
      return {
        recommended_agl_ft: null,
        status: "LOW_CEIL",
        label: `Plafond bas — rester sous ${safeCap} ft AGL (si VMC)`,
        wind_kt: step.wind_kt ?? null,
        wind_dir_mag: null,
        tke_m2s2: null,
      };
    }

    const minAlt = capFt >= 2000 ? 1000 : 500;
    const maxAlt = cLow === null || cLow === undefined ? capFt : Math.min(capFt, Math.max(500, cLow - 500));
    let cands = (profileLevels || []).filter((lv) => lv.alt_agl_ft !== null && lv.alt_agl_ft !== undefined && lv.alt_agl_ft >= minAlt && lv.alt_agl_ft <= maxAlt);
    if (!cands.length) {
      cands = (profileLevels || []).filter((lv) => lv.alt_agl_ft !== null && lv.alt_agl_ft !== undefined && lv.alt_agl_ft >= 500 && lv.alt_agl_ft <= Math.max(500, maxAlt));
    }
    if (!cands.length) {
      return {
        recommended_agl_ft: null,
        status: "UNAVAILABLE",
        label: "Tranche conseillée indisponible",
        wind_kt: step.wind_kt ?? null,
        wind_dir_mag: null,
        tke_m2s2: null,
      };
    }

    const targetPref = Math.min(capFt, capFt <= 3500 ? 2500 : 4500);
    const score = (lv) => {
      const ice = lv.icing_level_sev || 0;
      const cc = lv.cc_pct || 0;
      const tke = lv.tke_m2s2 || 0.0;
      const wkt = lv.wind_kt || 0.0;
      const alt = lv.alt_agl_ft || 0;
      let pen = 0.0;
      if (ice > 0) pen += 100.0 * ice;
      if (cc >= 50) pen += 40.0 + (cc - 50) * 0.4;
      pen += tke * 18.0 + wkt * 0.35 + (Math.abs(alt - targetPref) / 1000.0) * 1.5;
      return pen;
    };

    let best = cands[0];
    let bestScore = score(best);
    for (let i = 1; i < cands.length; i++) {
      const sc = score(cands[i]);
      if (sc < bestScore) { bestScore = sc; best = cands[i]; }
    }

    const bestFt = round50(Number(best.alt_agl_ft || 0));
    const tkeB = Number(best.tke_m2s2 || 0.0);
    const ccB = Math.trunc(best.cc_pct || 0);
    const iceB = Math.trunc(best.icing_level_sev || 0);
    const wktB = best.wind_kt;
    const wdirM = best.wind_dir_mag;
    const status = iceB > 0 || ccB >= 60 || tkeB >= 1.5 ? "CAUTION" : "OK";
    let airTxt = tkeB < 0.5 ? "air calme" : (tkeB < 1.5 ? "léger brassage" : "turbulence");
    if (ccB >= 50) airTxt += `, nuages ${ccB}%`;
    let windPart = "";
    if (wktB !== null && wktB !== undefined && wdirM !== null && wdirM !== undefined) {
      windPart = ` · ${String(pyMod(pyRound(wdirM), 360)).padStart(3, "0")}°M / ${pyRound(wktB)} kt`;
    } else if (wktB !== null && wktB !== undefined) {
      windPart = ` · ${pyRound(wktB)} kt`;
    }
    return {
      recommended_agl_ft: bestFt,
      status,
      label: `Tranche conseillée : ${bestFt} ft AGL (${airTxt}${windPart})`,
      wind_kt: wktB ?? null,
      wind_dir_mag: wdirM ?? null,
      tke_m2s2: roundTo(tkeB, 2),
    };
  }

  function computeComfortInfo(step, profileLevels, eph, maxFlightAltFt) {
    const altCap = maxFlightAltFt ? Math.min(3500, maxFlightAltFt) : 3500;
    let tkeLow = 0.0;
    for (const lv of (profileLevels || [])) {
      if (lv.tke_m2s2 !== null && lv.tke_m2s2 !== undefined && (lv.alt_agl_ft || 0) <= altCap + 500) {
        if (Number(lv.tke_m2s2) > tkeLow) tkeLow = Number(lv.tke_m2s2);
      }
    }
    const wKt = Number(step.wind_kt || 0.0);
    const gKt = Number(step.gust_kt || wKt);
    const gustDelta = Math.max(0.0, gKt - wKt);
    const blhFt = step.blh_ft ?? null;
    const cape = Number(step.cape_jkg || 0.0);
    const shearSev = Math.trunc(step.shear_sev || 0);
    const isDay = !Boolean(eph.is_aero_night) && Number(eph.sun_elevation_deg || 0.0) > 10.0;

    const blh50 = blhFt !== null ? round50(Number(blhFt)) : null;
    const above50 = blhFt !== null ? round50(Number(blhFt) + 500.0) : null;

    let code, level, summary;
    if (tkeLow >= 1.5 || gustDelta >= 12.0 || shearSev >= 2) {
      code = 2;
      level = "AGITÉ";
      summary = isDay && blh50 !== null && blh50 >= 2000
        ? `Air agité sous ${blh50} ft (rafales/cisaillement) — inconfortable pour un passager novice.`
        : `Turbulence marquée en basse couche (TKE ${tkeLow.toFixed(1)}, Δraf +${gustDelta.toFixed(0)} kt).`;
    } else if (tkeLow >= 0.5 || gustDelta >= 6.0 || (isDay && blhFt !== null && blhFt >= 2500 && (cape >= 120 || tkeLow >= 0.35))) {
      code = 1;
      level = "BRASSÉ";
      summary = isDay && blh50 !== null && blh50 >= 2000
        ? `Brassage thermique sous ${blh50} ft — plus calme au-dessus de ${above50} ft.`
        : `Légères secousses en basse couche (TKE ${tkeLow.toFixed(1)}, Δraf +${gustDelta.toFixed(0)} kt).`;
    } else {
      code = 0;
      level = "CALME";
      summary = "Air calme attendu pour un vol confortable.";
    }

    return {
      code,
      level,
      tke_low: roundTo(tkeLow, 2),
      gust_delta_kt: roundTo(gustDelta, 1),
      blh_ft: blhFt,
      summary,
    };
  }

  function computeFogAndTrendInsight(enrichedHours, startIdx = 0) {
    if (!enrichedHours || !enrichedHours.length) return null;
    const sI = Math.max(0, Math.min(enrichedHours.length - 1, Math.trunc(startIdx)));
    const isLowImc = (h) => {
      if (h.fog_10m) return true;
      if (h.vis_est_m !== null && h.vis_est_m !== undefined && h.vis_est_m < 5000) return true;
      if (h.ceiling_high_ft !== null && h.ceiling_high_ft !== undefined && h.ceiling_high_ft < 1500) return true;
      return false;
    };

    const cur = enrichedHours[sI];
    const endScan = Math.min(enrichedHours.length, sI + 19);
    if (isLowImc(cur)) {
      const hasFog = Boolean(cur.fog_10m || (cur.vis_est_m !== null && cur.vis_est_m !== undefined && cur.vis_est_m < 3000));
      for (let j = sI + 1; j < endScan; j++) {
        if (!isLowImc(enrichedHours[j])) {
          return { kind: "CLEARING", ts_utc: enrichedHours[j].valid_ts_utc ?? null, hour_idx: j, has_fog: hasFog };
        }
      }
      return { kind: "PERSISTENT", ts_utc: null, hour_idx: null, has_fog: hasFog };
    }

    for (let j = sI + 1; j < endScan; j++) {
      const hj = enrichedHours[j];
      if (isLowImc(hj)) {
        const hasFog = Boolean(hj.fog_10m || (hj.vis_est_m !== null && hj.vis_est_m !== undefined && hj.vis_est_m < 3000));
        let endIdx = null;
        let endTs = null;
        for (let k = j + 1; k < Math.min(enrichedHours.length, j + 15); k++) {
          if (!isLowImc(enrichedHours[k])) {
            endIdx = k;
            endTs = enrichedHours[k].valid_ts_utc ?? null;
            break;
          }
        }
        return { kind: "DEGRADING", start_ts_utc: hj.valid_ts_utc ?? null, start_idx: j, end_ts_utc: endTs, end_idx: endIdx, has_fog: hasFog };
      }
    }
    return null;
  }

  // ============================================================================
  // SCORING (exact mirror of aero_proto/scoring.py)
  // ============================================================================

  function resolveLimits(presetId, overrides) {
    const base = Object.assign({}, DEFAULT_PRESETS[presetId] || DEFAULT_PRESETS.ulm_multiaxe);
    if (overrides && typeof overrides === "object") {
      for (const k of ["max_wind_kt", "max_gust_kt", "max_xwind_kt", "min_ceiling_ft", "min_vis_m", "max_storm_pct", "max_turb_sev"]) {
        const v = overrides[k];
        if (v !== null && v !== undefined && v !== "") {
          const n = Number(v);
          if (Number.isFinite(n)) base[k] = n;
        }
      }
      for (const bk of ["allow_icing", "allow_night"]) {
        if (bk in overrides && overrides[bk] !== null && overrides[bk] !== undefined && overrides[bk] !== "") {
          base[bk] = typeof overrides[bk] === "string"
            ? ["1", "true", "yes", "on"].includes(overrides[bk].toLowerCase())
            : Boolean(overrides[bk]);
        }
      }
    }
    return base;
  }

  function evaluateHour(step, limits, lat, lon, opts) {
    const o = opts || {};
    const bestXw = o.bestXwindKt;
    const bestGxw = o.bestGustXwindKt;
    const hasLighted = Boolean(o.hasLightedRunway);
    const grassWarning = o.grassWarning;
    const allGrass = Boolean(o.allRunwaysGrass);
    const maxFlightAltFt = o.maxFlightAltFt !== undefined ? o.maxFlightAltFt : null;
    const profileLevels = o.profileLevels || null;

    const order = { GO: 0, CAUTION: 1, NOGO: 2 };
    let status = "GO";
    const reasons = [];
    const add = (sev, code, text) => {
      if (order[sev] > order[status]) status = sev;
      reasons.push({ severity: sev, code, text });
    };

    const wKt = step.wind_kt;
    const gKt = step.gust_kt;
    if (wKt !== null && wKt !== undefined) {
      if (wKt > limits.max_wind_kt) add("NOGO", "WIND", `Vent moyen ${wKt.toFixed(0)} kt > limite ${limits.max_wind_kt.toFixed(0)} kt`);
      else if (wKt > limits.max_wind_kt * 0.8) add("CAUTION", "WIND", `Vent moyen soutenu ${wKt.toFixed(0)} kt (marge < 20 %)`);
    }
    if (gKt !== null && gKt !== undefined) {
      if (gKt > limits.max_gust_kt) add("NOGO", "GUST", `Rafales ${gKt.toFixed(0)} kt > limite ${limits.max_gust_kt.toFixed(0)} kt`);
      else if (gKt > limits.max_gust_kt * 0.82) add("CAUTION", "GUST", `Rafales proches de la limite (${gKt.toFixed(0)} kt)`);
    }
    if (bestXw !== null && bestXw !== undefined) {
      if (bestXw > limits.max_xwind_kt) add("NOGO", "XWIND", `Vent travers ${bestXw.toFixed(0)} kt > limite ${limits.max_xwind_kt.toFixed(0)} kt`);
      else if (bestXw > limits.max_xwind_kt * 0.8) add("CAUTION", "XWIND", `Vent travers marqué (${bestXw.toFixed(0)} kt)`);
    }
    if (bestGxw !== null && bestGxw !== undefined && bestGxw > limits.max_xwind_kt * 1.15) {
      add("CAUTION", "XWIND_GUST", `Travers rafale ${bestGxw.toFixed(0)} kt`);
    }

    const cLow = step.ceiling_low_ft;
    const cHigh = step.ceiling_high_ft;
    const minC = limits.min_ceiling_ft;
    if (cHigh !== null && cHigh !== undefined) {
      const lo50 = round50(Number(cLow || 0));
      const hi50 = round50(Number(cHigh));
      if (cHigh < minC) add("NOGO", "CEIL", `Plafond estimé ${lo50}–${hi50} ft < limite ${minC.toFixed(0)} ft`);
      else if (cLow !== null && cLow !== undefined && cLow < minC && minC <= cHigh) add("CAUTION", "CEIL", `Fourchette plafond à cheval sur la limite (${lo50}–${hi50} ft)`);
      else if (cHigh < minC + 500) add("CAUTION", "CEIL", `Plafond proche du minimum (${lo50}–${hi50} ft)`);
    }

    if (step.fog_10m) add("NOGO", "FOG", "Brouillard modélisé à 10 m AGL (nébulosité ≥ 50 %)");
    const visM = step.vis_est_m;
    if (visM !== null && visM !== undefined) {
      if (visM < limits.min_vis_m) add("NOGO", "VIS", `Visi estimée ~${visM} m < limite ${limits.min_vis_m.toFixed(0)} m`);
      else if (visM < limits.min_vis_m * 1.3 && visM < 10000) add("CAUTION", "VIS", `Visi estimée modérée (~${visM} m)`);
    }

    const storm = step.storm_prob_pct;
    if (storm !== null && storm !== undefined) {
      if (storm >= limits.max_storm_pct + 15) add("NOGO", "STORM", `Risque orageux élevé (${storm} %)`);
      else if (storm >= limits.max_storm_pct) add("CAUTION", "STORM", `Risque convectif / orage (${storm} %)`);
    }

    const iceSev = step.icing_sev || 0;
    const iceBase = step.icing_base_ft;
    const iceRelevant = maxFlightAltFt === null || iceBase === null || iceBase === undefined || Number(iceBase) <= Number(maxFlightAltFt) + 500.0;
    if (step.fzra_inversion) add("NOGO", "FZRA", "Inversion positive en altitude (risque pluie verglaçante FZRA)");
    else if (iceRelevant && iceSev >= 2 && !limits.allow_icing) add("CAUTION", "ICE", `Givrage estimé modéré/fort (${fmtAltSpanFt(iceBase, step.icing_top_ft)})`);
    else if (iceRelevant && iceSev === 1 && !limits.allow_icing) add("CAUTION", "ICE", `Givrage léger possible (${fmtAltSpanFt(iceBase, step.icing_top_ft)})`);

    let turb = step.turb_sev || 0;
    if (maxFlightAltFt !== null && profileLevels && profileLevels.length) {
      let maxTke = 0.0;
      for (const lv of profileLevels) {
        if ((lv.alt_agl_ft || 0) <= Number(maxFlightAltFt) + 500.0) {
          const t = Number(lv.tke_m2s2 || 0.0);
          if (t > maxTke) maxTke = t;
        }
      }
      turb = maxTke >= 3.5 ? 3 : (maxTke >= 1.5 ? 2 : (maxTke >= 0.5 ? 1 : 0));
    }
    if (turb >= 3 || turb > limits.max_turb_sev + 1) add("NOGO", "TURB", `Turbulence TKE forte (niveau ${turb}/3)`);
    else if (turb > limits.max_turb_sev) add("CAUTION", "TURB", `Turbulence TKE marquée (niveau ${turb}/3)`);

    const shear = step.shear_sev || 0;
    if (shear >= 3) add("NOGO", "SHEAR", "Cisaillement 10 m->500 m sévère (≥ 30 kt)");
    else if (shear === 2) add("CAUTION", "SHEAR", "Cisaillement 10 m->500 m modéré (20–30 kt)");

    if (allGrass && grassWarning) {
      if (grassWarning.level === "NOGO") add("NOGO", "GRASS", `Terrain 100 % herbe : piste probablement détrempée (${grassWarning.total_72h_mm} mm / 72 h)`);
      else if (grassWarning.level === "CAUTION") add("CAUTION", "GRASS", `Terrain 100 % herbe : piste humide / grasse (${grassWarning.total_72h_mm} mm / 72 h)`);
    }

    const eph = solarEphemeris(lat, lon, new Date(step.valid_ts_utc * 1000));
    if (eph.is_aero_night) {
      if (!limits.allow_night) add("NOGO", "NIGHT", `Nuit aéronautique (jour ${eph.aero_day_start_utc}–${eph.aero_night_start_utc} UTC)`);
      else if (!hasLighted) add("CAUTION", "NIGHT_NOLIGHT", "Nuit aéro — piste non balisée dans OurAirports");
    }

    if (!reasons.length) reasons.push({ severity: "GO", code: "OK", text: "Tous les paramètres respectent les limites du profil." });
    return { status, reasons, is_aero_night: eph.is_aero_night };
  }

  // ============================================================================
  // LIVE FEEDS & MODEL VS METAR
  // ============================================================================

  async function fetchLiveFeeds() {
    const now = Date.now();
    if (_liveCache.data && now - _liveCache.fetchedAt < cfg.liveCacheTtlMs) {
      return _liveCache.data;
    }
    try {
      const res = await fetch(cfg.liveApiUrl);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      _liveCache = { data, fetchedAt: now };
      return data;
    } catch (err) {
      return _liveCache.data || {
        metars: {},
        tafs: {},
        sigmets: [],
        pioupiou: [],
        feed_status: {
          metar: { ok: false, error: err.message, age_s: null },
          taf: { ok: false, error: err.message, age_s: null },
          pioupiou: { ok: false, error: err.message, age_s: null },
          sigmet: { ok: false, error: err.message, age_s: null },
        },
      };
    }
  }

  function matchLiveForPoint(liveAll, ident, lat, lon) {
    const identU = (ident || "").toUpperCase();
    const metarMap = (liveAll && liveAll.metars) || {};
    const tafMap = (liveAll && liveAll.tafs) || {};
    const beacons = (liveAll && liveAll.pioupiou) || [];
    const sigmets = (liveAll && liveAll.sigmets) || [];

    const directMetar = metarMap[identU] || null;
    const directTaf = tafMap[identU] || null;

    const nearM = [];
    for (const [icao, m] of Object.entries(metarMap)) {
      if (icao === identU || m.lat === null || m.lat === undefined || m.lon === null || m.lon === undefined) continue;
      const d = haversineNm(lat, lon, Number(m.lat), Number(m.lon));
      if (d <= 120.0) {
        nearM.push([d, Object.assign({}, m, { dist_nm: roundTo(d, 1), bearing_true: pyRound(initialBearingDeg(lat, lon, Number(m.lat), Number(m.lon))) })]);
      }
    }
    nearM.sort((a, b) => a[0] - b[0]);

    const nearT = [];
    for (const [icao, t] of Object.entries(tafMap)) {
      if (icao === identU || t.lat === null || t.lat === undefined || t.lon === null || t.lon === undefined) continue;
      const d = haversineNm(lat, lon, Number(t.lat), Number(t.lon));
      if (d <= 120.0) {
        nearT.push([d, Object.assign({}, t, { dist_nm: roundTo(d, 1), bearing_true: pyRound(initialBearingDeg(lat, lon, Number(t.lat), Number(t.lon))) })]);
      }
    }
    nearT.sort((a, b) => a[0] - b[0]);

    const nearB = [];
    for (const b of beacons) {
      if (b.lat === null || b.lat === undefined || b.lon === null || b.lon === undefined) continue;
      const d = haversineNm(lat, lon, Number(b.lat), Number(b.lon));
      if (d <= 55.0) {
        nearB.push([d, Object.assign({}, b, { dist_nm: roundTo(d, 1), bearing_true: pyRound(initialBearingDeg(lat, lon, Number(b.lat), Number(b.lon))) })]);
      }
    }
    nearB.sort((a, b) => a[0] - b[0]);

    return {
      metar: directMetar,
      taf: directTaf,
      nearest_metars: nearM.slice(0, 4).map((x) => x[1]),
      nearest_taf: !directTaf && nearT.length ? nearT[0][1] : null,
      nearest_beacons: nearB.slice(0, 4).map((x) => x[1]),
      sigmets,
      feed_status: (liveAll && liveAll.feed_status) || {},
    };
  }

  function bestHourIndex(hourly, requestedIdx) {
    if (!hourly || !hourly.length) return 0;
    if (requestedIdx !== null && requestedIdx !== undefined && !Number.isNaN(Number(requestedIdx))) {
      return Math.max(0, Math.min(hourly.length - 1, Number(requestedIdx)));
    }
    const nowSec = Date.now() / 1000;
    let bestI = 0;
    let bestD = Infinity;
    for (let i = 0; i < hourly.length; i++) {
      const d = Math.abs(hourly[i].valid_ts_utc - nowSec);
      if (d < bestD) { bestD = d; bestI = i; }
    }
    return bestI;
  }

  function buildModelVsMetar(live, enrichedHours) {
    let m = live.metar;
    let isDirect = true;
    let distNm = 0.0;
    if (!m) {
      const nlist = live.nearest_metars || [];
      if (!nlist.length) return null;
      m = nlist[0];
      isDirect = false;
      distNm = Number(m.dist_nm || 0.0);
    }
    if (!enrichedHours.length) return null;

    let cmpI;
    if (isFiniteNum(m.obs_ts)) {
      cmpI = 0;
      let bd = Infinity;
      for (let i = 0; i < enrichedHours.length; i++) {
        const d = Math.abs(enrichedHours[i].valid_ts_utc - Number(m.obs_ts));
        if (d < bd) { bd = d; cmpI = i; }
      }
    } else {
      cmpI = bestHourIndex(enrichedHours, null);
    }
    const h = enrichedHours[cmpI];

    const num = (v) => (isFiniteNum(v) ? Number(v) : null);
    const angDelta = (a, b) => (a === null || b === null ? null : pyRound(pyMod(b - a + 540.0, 360.0) - 180.0));
    const st = (diff, warn, bad) => {
      if (diff === null || diff === undefined) return "neutral";
      const ad = Math.abs(diff);
      return ad >= bad ? "bad" : (ad >= warn ? "warn" : "ok");
    };

    const mWdir = num(m.wdir);
    const mWspd = num(m.wspd_kt);
    const mWgst = num(m.wgst_kt);
    const mQnh = num(m.qnh_hpa);
    const mT = num(m.temp_c);
    const mTd = num(m.dewp_c);
    const mCeil = num(m.ceiling_ft);
    const mVis = num(m.vis_m);

    const aWdir = num(h.wind_dir_true);
    const aWspd = num(h.wind_kt);
    const aWgst = num(h.gust_kt);
    const aQnh = num(h.qnh_hpa);
    const aT = num(h.t2m_c);
    const aTd = num(h.td2m_c);
    const aCeilLo = num(h.ceiling_low_ft);
    const aCeilHi = num(h.ceiling_high_ft);
    const aVis = num(h.vis_est_m);

    let issues = 0;
    let severe = 0;
    if (mQnh !== null && aQnh !== null) {
      const dq = Math.abs(aQnh - mQnh);
      if (dq >= 3.0) severe += 1;
      else if (dq >= 1.5) issues += 1;
    }
    if (mWspd !== null && aWspd !== null) {
      const dw = Math.abs(aWspd - mWspd);
      if (dw >= 10.0) severe += 1;
      else if (dw >= 5.0) issues += 1;
    }
    if (mT !== null && aT !== null) {
      const dt = Math.abs(aT - mT);
      if (dt >= 4.0) severe += 1;
      else if (dt >= 2.0) issues += 1;
    }
    if (mCeil !== null && aCeilHi !== null) {
      const dc = Math.min(Math.abs(aCeilHi - mCeil), Math.abs((aCeilLo || aCeilHi) - mCeil));
      if (dc >= 1500) severe += 1;
      else if (dc >= 700) issues += 1;
    }

    let verdict, verdictLabel;
    if (severe > 0) {
      verdict = "DIVERGENCE";
      verdictLabel = "Écart notable modèle vs observation — privilégier le METAR/TAF et re-vérifier l’évolution.";
    } else if (issues > 0) {
      verdict = "MODERATE";
      verdictLabel = "Écart modéré entre l’observation et la maille AROME la plus proche.";
    } else {
      verdict = "COHERENT";
      verdictLabel = "Modèle AROME cohérent avec la dernière observation METAR.";
    }

    const dQnh = mQnh !== null && aQnh !== null ? roundTo(aQnh - mQnh, 1) : null;
    const dWspd = mWspd !== null && aWspd !== null ? roundTo(aWspd - mWspd, 1) : null;
    const dWgst = mWgst !== null && aWgst !== null ? roundTo(aWgst - mWgst, 1) : null;
    const dWdir = angDelta(mWdir, aWdir);
    const dT = mT !== null && aT !== null ? roundTo(aT - mT, 1) : null;
    const dTd = mTd !== null && aTd !== null ? roundTo(aTd - mTd, 1) : null;
    const dVis = mVis !== null && aVis !== null ? pyRound(aVis - mVis) : null;

    const ceilObsTxt = mCeil !== null ? `${Math.trunc(mCeil)} ft` : "Pas de BKN/OVC";
    const ceilModTxt = aCeilHi !== null ? `${Math.trunc(aCeilLo || 0)}–${Math.trunc(aCeilHi)} ft` : "> 10 000 ft";
    const dCeil = mCeil !== null && aCeilHi !== null ? pyRound(((aCeilLo || aCeilHi) + aCeilHi) / 2.0 - mCeil) : null;

    const rows = [
      { key: "qnh", label: "QNH", unit: "hPa", obs: mQnh, model: aQnh, delta: dQnh, status: st(dQnh, 1.5, 3.0) },
      { key: "wdir", label: "Dir. vent (vrai)", unit: "°", obs: m.wdir ?? null, model: aWdir !== null ? Math.trunc(aWdir) : null, delta: dWdir, status: st(dWdir, 30, 60) },
      { key: "wspd", label: "Vent moyen", unit: "kt", obs: mWspd, model: aWspd, delta: dWspd, status: st(dWspd, 5.0, 10.0) },
      { key: "wgst", label: "Rafales", unit: "kt", obs: mWgst, model: aWgst, delta: dWgst, status: st(dWgst, 6.0, 12.0) },
      { key: "t2m", label: "Température", unit: "°C", obs: mT, model: aT, delta: dT, status: st(dT, 2.0, 4.0) },
      { key: "td2m", label: "Point de rosée", unit: "°C", obs: mTd, model: aTd, delta: dTd, status: st(dTd, 2.0, 4.0) },
      { key: "ceil", label: "Plafond BKN/OVC", unit: "ft", obs: ceilObsTxt, model: ceilModTxt, delta: dCeil, status: st(dCeil, 700, 1500) },
      { key: "vis", label: "Visibilité", unit: "m", obs: mVis !== null ? Math.trunc(mVis) : null, model: aVis !== null ? Math.trunc(aVis) : null, delta: dVis, status: st(dVis, 2500, 5000) },
    ];

    return {
      icao: m.icao,
      is_direct: isDirect,
      dist_nm: roundTo(distNm, 1),
      obs_time_utc: m.obs_time_utc ?? null,
      obs_age_min: m.age_min ?? null,
      model_hour_idx: cmpI,
      model_hhmm_utc: h.valid_hhmm_utc,
      model_step_hour: h.step_hour,
      verdict,
      verdict_label: verdictLabel,
      rows,
    };
  }

  // ============================================================================
  // PUBLIC API (mirrors /api/health, /api/presets, /api/airports/search, /api/airport/{ident})
  // ============================================================================

  async function getHealth() {
    const [{ sfc, prof }, cat] = await Promise.all([fetchMetadata(false), ensureCatalog()]);
    const runAgeMin = sfc.run_timestamp_utc
      ? Math.max(0, pyRound((Date.now() / 1000 - sfc.run_timestamp_utc) / 60.0))
      : null;
    return {
      ok: true,
      mode: "client",
      binaries_ready: Boolean(sfc && prof),
      airports_loaded: cat.airports.length,
      run_utc: sfc.run_utc || null,
      run_age_min: runAgeMin,
      n_hours: sfc.n_hours || 0,
      sfc_meta: sfc,
      prof_meta: prof,
      legal: SERA_REMINDERS.legal,
    };
  }

  async function getPresets() {
    return {
      presets: Object.values(DEFAULT_PRESETS),
      sera: SERA_REMINDERS,
    };
  }

  async function getAirportBriefing(ident, opts) {
    const preset = (opts && opts.preset) || "ulm_multiaxe";
    const overrides = (opts && opts.overrides) || {};
    const requestedHourIdx = opts && opts.hourIdx !== undefined ? opts.hourIdx : null;
    const rawBand = (opts && opts.flightBand) || "nav";
    const bandKey = rawBand in FLIGHT_BANDS ? rawBand : "nav";
    const maxFlightAltFt = FLIGHT_BANDS[bandKey];

    const [{ sfc: sfcMeta, prof: profMeta }, cat, liveAll] = await Promise.all([
      fetchMetadata(false),
      ensureCatalog(),
      fetchLiveFeeds(),
    ]);

    const ap = cat.byIdent.get((ident || "").trim().toUpperCase());
    if (!ap) {
      throw new Error(`Terrain '${ident}' introuvable dans OurAirports (France+frontières).`);
    }

    const lat = Number(ap.lat);
    const lon = Number(ap.lon);
    const [sfc, prof] = await Promise.all([
      readSfcPoint(sfcMeta, lat, lon),
      readProfPoint(profMeta, lat, lon),
    ]);
    const live = matchLiveForPoint(liveAll, ap.ident, lat, lon);

    const hourly = sfc.hourly;
    const selI = bestHourIndex(hourly, requestedHourIdx);
    const limits = resolveLimits(preset, overrides);
    const rwys = ap.runways || [];
    const hasLighted = rwys.some((r) => Boolean(r.lighted));
    const hasGrass = rwys.some((r) => Boolean(r.is_grass));
    const allGrass = rwys.length > 0 && rwys.every((r) => Boolean(r.is_grass));

    const elevFt = ap.elev_ft !== null && ap.elev_ft !== undefined ? ap.elev_ft : (sfc.model_orog_ft || 0);
    const orogM = sfc.model_orog_m !== null && sfc.model_orog_m !== undefined ? sfc.model_orog_m : (ap.elev_m || 0);
    const orogFt = sfc.model_orog_ft !== null && sfc.model_orog_ft !== undefined ? sfc.model_orog_ft : pyRound(orogM * M_TO_FT);
    const elevDiffM = ap.elev_m !== null && ap.elev_m !== undefined && sfc.model_orog_m !== null ? Math.trunc(ap.elev_m - sfc.model_orog_m) : null;

    const grassWarningFor = (rhObj, hasG) => {
      const vals = [rhObj.rain_24h_mm, rhObj.rain_48h_mm, rhObj.rain_72h_mm].filter((x) => x !== null && x !== undefined);
      const rTot = vals.length ? vals.reduce((a, b) => a + b, 0) : null;
      if (!hasG || rTot === null) return null;
      if (rTot >= 30.0 || (rhObj.rain_24h_mm !== null && rhObj.rain_24h_mm >= 15.0)) {
        return { level: "NOGO", label: "Piste herbe probablement détrempée", total_72h_mm: roundTo(rTot, 1) };
      }
      if (rTot >= 15.0 || (rhObj.rain_24h_mm !== null && rhObj.rain_24h_mm >= 7.0)) {
        return { level: "CAUTION", label: "Piste herbe possiblement humide / grasse", total_72h_mm: roundTo(rTot, 1) };
      }
      return { level: "GO", label: "Cumul récent modéré / faible", total_72h_mm: roundTo(rTot, 1) };
    };

    const rh = sfc.runway_precip_history;
    const grassWarning = grassWarningFor(rh, hasGrass);

    const enrichedHours = [];
    const profilesDiag = [];
    const rawProfiles = prof.hourly_profiles;
    for (let i = 0; i < hourly.length; i++) {
      const step = Object.assign({}, hourly[i], { vis_est_raw_m: hourly[i].vis_est_m });
      step.vis_est_m = estimateVisFromSfcStep(step);
      const diag = i < rawProfiles.length
        ? detectVerticalDiagnostics(rawProfiles[i], step.t2m_c, step.td2m_c, orogM, lat, lon)
        : { levels: [], inversions: [], max_wind: null, max_tke: null };
      profilesDiag.push(diag);

      const rw = runwayWindComponents(step.wind_dir_true, step.wind_kt, step.gust_kt, rwys, lat, lon);
      const best = rw.best_qfu;
      const bestIsGrass = best ? Boolean(best.is_grass) : hasGrass;
      const ev = evaluateHour(step, limits, lat, lon, {
        bestXwindKt: best ? best.crosswind_kt : null,
        bestGustXwindKt: best ? best.gust_crosswind_kt : null,
        hasLightedRunway: hasLighted,
        grassWarning,
        allRunwaysGrass: allGrass,
        maxFlightAltFt,
        profileLevels: diag.levels,
      });
      const da = densityAltitudeInfo(elevFt, step.qnh_hpa, step.t2m_c);
      const qfe = estimateQfeHpa(step.qnh_hpa, elevFt, step.t2m_c);
      const lclFt = lclAglFt(step.t2m_c, step.td2m_c);
      const carb = carbIcingRisk(step.t2m_c, step.td2m_c);
      const perf = takeoffPerfEstimate(
        elevFt,
        da.density_alt_ft,
        bestIsGrass,
        bestIsGrass && grassWarning ? grassWarning.level : null,
        best ? best.headwind_kt : null
      );
      const ceilDet = analyzeCeilingDetail(step, orogFt);
      const ephH = solarEphemeris(lat, lon, new Date(step.valid_ts_utc * 1000));
      const altAdvice = recommendFlightAltitude(step, diag.levels, maxFlightAltFt);
      const comfort = computeComfortInfo(step, diag.levels, ephH, maxFlightAltFt);
      enrichedHours.push(Object.assign({}, step, {
        verdict: ev.status,
        reasons: ev.reasons,
        is_aero_night: ev.is_aero_night,
        best_qfu: best,
        runway_wind: rw,
        density_alt: da,
        qfe_hpa: qfe,
        lcl_ft: lclFt,
        carb_icing: carb,
        perf_estimate: perf,
        ceiling_detail: ceilDet,
        alt_advice: altAdvice,
        comfort,
      }));
    }

    let metarDerived = null;
    if (live.metar) {
      const m = live.metar;
      const metarQfu = runwayWindComponents(
        isFiniteNum(m.wdir) ? Number(m.wdir) : null,
        isFiniteNum(m.wspd_kt) ? Number(m.wspd_kt) : null,
        isFiniteNum(m.wgst_kt) ? Number(m.wgst_kt) : null,
        rwys, lat, lon
      );
      const mQnh = isFiniteNum(m.qnh_hpa) ? Number(m.qnh_hpa) : null;
      const mT = isFiniteNum(m.temp_c) ? Number(m.temp_c) : null;
      const mTd = isFiniteNum(m.dewp_c) ? Number(m.dewp_c) : null;
      const metarDa = densityAltitudeInfo(elevFt, mQnh, mT);
      const mBest = metarQfu.best_qfu;
      const mIsGrass = mBest ? Boolean(mBest.is_grass) : hasGrass;
      metarDerived = {
        runway_wind: metarQfu,
        density_alt: metarDa,
        carb_icing: carbIcingRisk(mT, mTd),
        qfe_hpa: estimateQfeHpa(mQnh, elevFt, mT),
        lcl_ft: lclAglFt(mT, mTd),
        perf_estimate: takeoffPerfEstimate(
          elevFt,
          metarDa.density_alt_ft,
          mIsGrass,
          mIsGrass && grassWarning ? grassWarning.level : null,
          mBest ? mBest.headwind_kt : null
        ),
      };
    }

    const modelVsMetar = buildModelVsMetar(live, enrichedHours);
    const nowDt = new Date();
    const ephDays = solarEphemerisMultiDays(lat, lon, nowDt, 3);
    const selStep = enrichedHours[selI] || null;
    const ephSel = solarEphemeris(lat, lon, selStep ? new Date(selStep.valid_ts_utc * 1000) : nowDt);
    const sunGlare = runwaySunGlare(ephSel.sun_azimuth_deg, ephSel.sun_elevation_deg, selStep ? selStep.runway_wind.ends : []);
    const flyableWindows = computeFlyableWindows(enrichedHours, Boolean(limits.allow_night));
    const fogInsight = computeFogAndTrendInsight(enrichedHours, selI);

    const alternates = findNearestAirports(cat, lat, lon, {
      limit: 6,
      minRunwayM: 450,
      excludeIdents: [ap.ident],
      maxDistNm: 50.0,
    });
    const metarMap = (liveAll && liveAll.metars) || {};
    const altSfcList = await Promise.all(
      alternates.map((alt) => readSfcPoint(sfcMeta, Number(alt.lat), Number(alt.lon)).catch(() => null))
    );
    for (let ai = 0; ai < alternates.length; ai++) {
      const alt = alternates[ai];
      const mm = metarMap[alt.ident];
      alt.flt_cat = mm ? mm.flt_cat : null;
      alt.metar_age_min = mm ? mm.age_min : null;
      const altSfc = altSfcList[ai];
      if (!altSfc) {
        alt.hourly_verdicts = [];
        continue;
      }
      const altLat = Number(alt.lat);
      const altLon = Number(alt.lon);
      const altRwys = alt.runways || [];
      const altHasLighted = altRwys.some((r) => Boolean(r.lighted));
      const altHasGrass = altRwys.some((r) => Boolean(r.is_grass));
      const altAllGrass = altRwys.length > 0 && altRwys.every((r) => Boolean(r.is_grass));
      const altGw = grassWarningFor(altSfc.runway_precip_history, altHasGrass);
      alt.hourly_verdicts = altSfc.hourly.map((stRaw) => {
        const st = Object.assign({}, stRaw, { vis_est_m: estimateVisFromSfcStep(stRaw) });
        const arw = runwayWindComponents(st.wind_dir_true, st.wind_kt, st.gust_kt, altRwys, altLat, altLon);
        const ab = arw.best_qfu;
        const aev = evaluateHour(st, limits, altLat, altLon, {
          bestXwindKt: ab ? ab.crosswind_kt : null,
          bestGustXwindKt: ab ? ab.gust_crosswind_kt : null,
          hasLightedRunway: altHasLighted,
          grassWarning: altGw,
          allRunwaysGrass: altAllGrass,
          maxFlightAltFt,
        });
        return {
          v: aev.status,
          cl: st.ceiling_low_ft ?? null,
          ch: st.ceiling_high_ft ?? null,
          vis: st.vis_est_m ?? null,
          w: st.wind_kt ?? null,
          g: st.gust_kt ?? null,
          xw: ab ? ab.crosswind_kt : null,
          qfu: ab ? ab.qfu : null,
        };
      });
    }

    const runAgeMin = sfcMeta.run_timestamp_utc
      ? Math.max(0, pyRound((Date.now() / 1000 - sfcMeta.run_timestamp_utc) / 60.0))
      : null;

    return {
      airport: ap,
      declination_deg: magneticDeclinationDeg(lat, lon),
      all_runways_grass: allGrass,
      flight_band: bandKey,
      max_flight_alt_ft: maxFlightAltFt,
      model: {
        name: "AROME 0.025° (Météo-France)",
        run_utc: sfc.run_utc,
        run_age_min: runAgeMin,
        model_orog_m: orogM,
        model_orog_ft: orogFt,
        elev_diff_m: elevDiffM,
        grid_lat: sfc.grid_lat,
        grid_lon: sfc.grid_lon,
        grid_y: sfc.grid_y,
        grid_x: sfc.grid_x,
        byte_ranges: {
          sfc: sfc.byte_range,
          prof: prof.byte_range,
          total_bytes: sfc.byte_range.bytes + prof.byte_range.bytes,
        },
      },
      limits,
      selected_hour_idx: selI,
      ephemeris: ephDays[0],
      ephemeris_days: ephDays,
      sun_glare: sunGlare,
      flyable_windows: flyableWindows,
      fog_insight: fogInsight,
      runway_precip_history: rh,
      grass_warning: grassWarning,
      live,
      metar_derived: metarDerived,
      model_vs_metar: modelVsMetar,
      hourly: enrichedHours,
      profiles: rawProfiles,
      profiles_diag: profilesDiag,
      selected_profile: selI < profilesDiag.length ? profilesDiag[selI].levels : [],
      alternates,
      sera: SERA_REMINDERS,
    };
  }

  return {
    configure,
    getHealth,
    getPresets,
    searchAirports,
    getAirportBriefing,
    // Low-level exports for tests / parity scripts
    decodeProtoFields,
    decodeSfcPayload,
    decodeProfPayload,
    estimateVisFromSfcStep,
    solarEphemeris,
    recommendFlightAltitude,
    computeComfortInfo,
    computeFogAndTrendInsight,
    evaluateHour,
  };
});
