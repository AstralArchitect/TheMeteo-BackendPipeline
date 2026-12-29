(() => {
  "use strict";

  const FR_DAYS = ["Dim", "Lun", "Mar", "Mer", "Jeu", "Ven", "Sam"];
  const AIRAC_MONTHS = ["JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"];
  const VALID_PRESETS = new Set(["ulm_multiaxe", "avion_ecole", "avion_voyage", "vfr_nuit"]);
  const VALID_BANDS = new Set(["tpd", "local", "nav"]);

  function readStoredTzMode() {
    try {
      const v = localStorage.getItem("aero_tz_mode");
      return v === "utc" ? "utc" : "local";
    } catch (_) {
      return "local";
    }
  }

  const state = {
    currentIcao: "LFPN",
    preset: "ulm_multiaxe",
    flightBand: "nav",
    userPickedBand: false,
    tzMode: readStoredTzMode(), // "local" | "utc"
    altFilter: "all",           // "all" | "go" | "paved"
    autoJumpedFromNight: false,
    initialHashTarget: null,
    presets: [],
    overrides: {},
    hourIdx: null,
    nowHourIdx: 0,
    slotDetailOpen: false,
    qfuSource: "model", // "model" | "metar"
    hourlyVar: "wind",  // "wind" | "ceiling" | "vis" | "precip" | "temp"
    t48Filter: "all",   // "all" | "day" | "alerts"
    theme: "day",
    themeMode: "weather", // "weather" | "light" | "dark" | "cockpit"
    briefing: null,
    routeData: null,
    activeTab: "terrain",
  };

  const $ = (id) => document.getElementById(id);

  // ============================================================================
  // HELPERS
  // ============================================================================

  function round50(v) {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return null;
    return Math.round(Number(v) / 50) * 50;
  }

  function fmtNum(v, dec = 0, unit = "") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    return `${Number(v).toFixed(dec)}${unit}`;
  }

  function fmtSigned(v, dec = 1, unit = "") {
    if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
    const n = Number(v);
    return `${n > 0 ? "+" : ""}${n.toFixed(dec)}${unit}`;
  }

  function fmtDir(deg) {
    if (deg === null || deg === undefined || Number.isNaN(Number(deg))) return "VRB";
    return `${String(Math.round(((Number(deg) % 360) + 360) % 360)).padStart(3, "0")}°`;
  }

  function fmtAge(min) {
    if (min === null || min === undefined) return "—";
    if (min < 60) return `${min} min`;
    const h = Math.floor(min / 60);
    const m = min % 60;
    return `${h}h${String(m).padStart(2, "0")}`;
  }

  function fmtCeilingBracket(step) {
    if (!step || step.ceiling_high_ft === null || step.ceiling_high_ft === undefined) {
      return "CAVOK / > 10 000 ft";
    }
    const lo = round50(step.ceiling_low_ft ?? 0);
    const hi = round50(step.ceiling_high_ft);
    return `${lo}–${hi} ft`;
  }

  function fmtIcingSpan(step) {
    if (!step) return "—";
    const b = round50(step.icing_base_ft);
    const t = round50(step.icing_top_ft);
    if (b === null && t === null) return "—";
    if (b === null || t === null || b === t) return `~${b ?? t} ft AGL`;
    return `${b}–${t} ft AGL`;
  }

  function fmtVis(m) {
    if (m === null || m === undefined) return "—";
    if (m >= 10000) return "≥ 10 km";
    if (m >= 1000) return `${(m / 1000).toFixed(1).replace(".0", "")} km`;
    return `${m} m`;
  }

  function fmtSlotParts(tsUtc, fallbackStep = null) {
    if (tsUtc !== null && tsUtc !== undefined && !Number.isNaN(Number(tsUtc))) {
      const dt = new Date(Number(tsUtc) * 1000);
      const isUtc = state.tzMode === "utc";
      const dow = FR_DAYS[isUtc ? dt.getUTCDay() : dt.getDay()];
      const dd = String(isUtc ? dt.getUTCDate() : dt.getDate()).padStart(2, "0");
      const mm = String((isUtc ? dt.getUTCMonth() : dt.getMonth()) + 1).padStart(2, "0");
      const hh = String(isUtc ? dt.getUTCHours() : dt.getHours()).padStart(2, "0");
      const mi = String(isUtc ? dt.getUTCMinutes() : dt.getMinutes()).padStart(2, "0");
      const suffix = isUtc ? "Z" : "";
      return {
        dayName: dow,
        dateShort: `${dd}/${mm}`,
        dayLabel: `${dow} ${dd}/${mm}`,
        hh,
        hhmm: `${hh}:${mi}${suffix}`,
        hourTick: `${hh}${isUtc ? "Z" : "h"}`,
        isMidnight: hh === "00" && mi === "00",
      };
    }
    const dl = (fallbackStep && fallbackStep.day_label) || "";
    const u = (fallbackStep && fallbackStep.valid_hhmm_utc) || "—";
    return {
      dayName: dl.slice(0, 3),
      dateShort: dl.slice(4, 9),
      dayLabel: dl,
      hh: u.slice(0, 2),
      hhmm: u,
      hourTick: u.slice(0, 2) + "Z",
      isMidnight: u === "00:00Z",
    };
  }

  function fmtSlotTime(step, opts = {}) {
    if (!step) return "—";
    const p = fmtSlotParts(step.valid_ts_utc, step);
    const tz = state.tzMode === "utc" ? "" : " loc.";
    if (opts.compact) return `${p.dayLabel} ${p.hhmm}`;
    if (opts.withStep) return `${p.dayLabel} · ${p.hhmm}${tz} (H+${step.step_hour})`;
    return `${p.dayLabel} · ${p.hhmm}${opts.withTz ? tz : ""}`;
  }

  function fmtClockShort(tsUtc) {
    return fmtSlotParts(tsUtc).hhmm;
  }

  function fmtUtcHhmmForTz(hhmmUtc, refTsSec = null) {
    if (!hhmmUtc || typeof hhmmUtc !== "string") return "—";
    const m = hhmmUtc.match(/(\d{1,2}):(\d{2})/);
    if (!m) return hhmmUtc;
    if (state.tzMode === "utc") return `${m[1].padStart(2, "0")}:${m[2]}Z`;
    const base = refTsSec ? new Date(Number(refTsSec) * 1000) : new Date();
    const dt = new Date(Date.UTC(base.getUTCFullYear(), base.getUTCMonth(), base.getUTCDate(), Number(m[1]), Number(m[2]), 0));
    return `${String(dt.getHours()).padStart(2, "0")}:${String(dt.getMinutes()).padStart(2, "0")}`;
  }

  function fmtWindowRange(win) {
    if (win && win.start_ts_utc !== undefined && win.end_ts_utc !== undefined && win.start_ts_utc !== null && win.end_ts_utc !== null) {
      const p1 = fmtSlotParts(win.start_ts_utc);
      const p2 = fmtSlotParts(win.end_ts_utc);
      return `${p1.dayName} ${p1.dateShort} ${p1.hhmm.replace("Z", "")}–${p2.hhmm}`;
    }
    return `${win.day_label || ""} ${String(win.start_hhmm || "").slice(0, 5)}–${String(win.end_hhmm || "").slice(0, 5)}Z`;
  }

  function currentAiracSlug(nowDate = new Date()) {
    const anchor = Date.UTC(2026, 11, 24);
    const cycleMs = 28 * 86400 * 1000;
    const cycles = Math.floor((nowDate.getTime() - anchor) / cycleMs);
    const eff = new Date(anchor + cycles * cycleMs);
    const dd = String(eff.getUTCDate()).padStart(2, "0");
    return `eAIP_${dd}_${AIRAC_MONTHS[eff.getUTCMonth()]}_${eff.getUTCFullYear()}`;
  }

  function buildVacLink(ap) {
    const ident = String((ap && ap.ident) || "").toUpperCase();
    if (/^LF[A-Z]{2}$/.test(ident)) {
      const slug = currentAiracSlug();
      return {
        url: `https://www.sia.aviation-civile.gouv.fr/media/dvd/${slug}/Atlas-VAC/PDF_AIPparSSection/VAC/AD/AD-2.${ident}.pdf`,
        label: `VAC ${ident} (PDF) ↗`,
      };
    }
    if (/^LF\d{4}$/.test(ident)) {
      return {
        url: `https://basulm.ffplum.fr/PDF/${ident}.pdf`,
        label: `Fiche BasULM ${ident} ↗`,
      };
    }
    return {
      url: "https://www.sia.aviation-civile.gouv.fr/",
      label: "SIA · VAC & AIP ↗",
    };
  }

  function svgMiniRunwayCompass(bestQfu, windDirTrue, maxXwindKt = 12) {
    const size = 42;
    const cx = 21;
    const cy = 21;
    const r = 17;
    const qfuHdg = bestQfu && bestQfu.hdg_true !== undefined && bestQfu.hdg_true !== null
      ? Number(bestQfu.hdg_true)
      : null;
    const rwySvg = qfuHdg !== null
      ? `<g transform="rotate(${Math.round(qfuHdg)} ${cx} ${cy})"><rect x="${cx - 2.6}" y="6" width="5.2" height="30" rx="1.8" fill="rgba(100,116,139,0.55)"/><line x1="${cx}" y1="8.5" x2="${cx}" y2="33.5" stroke="#FFFFFF" stroke-width="0.9" stroke-dasharray="2.5 2.5"/></g>`
      : `<circle cx="${cx}" cy="${cy}" r="3" fill="var(--muted)"/>`;

    let windSvg = "";
    if (windDirTrue !== null && windDirTrue !== undefined && !Number.isNaN(Number(windDirTrue))) {
      const xw = bestQfu ? Number(bestQfu.crosswind_kt || 0) : 0;
      const wCol = bestQfu
        ? (xw > maxXwindKt ? "var(--nogo)" : xw > maxXwindKt * 0.75 ? "var(--caution)" : "var(--go)")
        : "var(--primary)";
      // Arrow shows wind blowing FROM windDirTrue toward center (at 0 deg, points from top downward)
      const rot = ((Math.round(Number(windDirTrue)) % 360) + 360) % 360;
      windSvg = `<g transform="rotate(${rot} ${cx} ${cy})"><line x1="${cx}" y1="3" x2="${cx}" y2="17" stroke="${wCol}" stroke-width="2.2" stroke-linecap="round"/><polygon points="${cx},20 ${cx - 3.6},13.5 ${cx + 3.6},13.5" fill="${wCol}"/></g>`;
    }
    return `<svg width="${size}" height="${size}" viewBox="0 0 ${size} ${size}" aria-hidden="true">
      <circle cx="${cx}" cy="${cy}" r="${r}" fill="var(--surface-soft)" stroke="var(--card-border)" stroke-width="1"/>
      <text x="${cx}" y="5.5" text-anchor="middle" font-size="4.8" font-weight="800" fill="var(--muted)" font-family="ui-monospace, monospace">N</text>
      ${rwySvg}
      ${windSvg}
    </svg>`;
  }

  function computeDynamicFogInsight(hourly, startIdx) {
    if (!hourly || !hourly.length) return null;
    const sIdx = Math.max(0, Math.min(hourly.length - 1, Number(startIdx) || 0));
    const isLowImc = (st) => {
      if (st.fog_10m) return true;
      if (st.vis_est_m !== null && st.vis_est_m !== undefined && st.vis_est_m < 5000) return true;
      if (st.ceiling_high_ft !== null && st.ceiling_high_ft !== undefined && st.ceiling_high_ft < 1500) return true;
      return false;
    };
    const cur = hourly[sIdx];
    const endScan = Math.min(hourly.length, sIdx + 19);
    if (isLowImc(cur)) {
      const hasFog = Boolean(cur.fog_10m || (cur.vis_est_m !== null && cur.vis_est_m < 3000));
      for (let j = sIdx + 1; j < endScan; j++) {
        if (!isLowImc(hourly[j])) {
          return { kind: "CLEARING", ts_utc: hourly[j].valid_ts_utc, hour_idx: j, has_fog: hasFog };
        }
      }
      return { kind: "PERSISTENT", ts_utc: null, hour_idx: null, has_fog: hasFog };
    }
    for (let j = sIdx + 1; j < endScan; j++) {
      const hj = hourly[j];
      if (isLowImc(hj)) {
        const hasFog = Boolean(hj.fog_10m || (hj.vis_est_m !== null && hj.vis_est_m < 3000));
        let endIdx = null;
        let endTs = null;
        for (let k = j + 1; k < Math.min(hourly.length, j + 15); k++) {
          if (!isLowImc(hourly[k])) {
            endIdx = k;
            endTs = hourly[k].valid_ts_utc;
            break;
          }
        }
        return { kind: "DEGRADING", start_ts_utc: hj.valid_ts_utc, start_idx: j, end_ts_utc: endTs, end_idx: endIdx, has_fog: hasFog };
      }
    }
    return null;
  }

  function parseUrlHash() {
    const raw = (window.location.hash || "").replace(/^#/, "");
    if (!raw) return;
    const hp = new URLSearchParams(raw);
    const icao = hp.get("icao");
    if (icao && /^[A-Z0-9]{3,7}$/i.test(icao.trim())) {
      state.currentIcao = icao.trim().toUpperCase();
    }
    const preset = hp.get("preset");
    if (preset && VALID_PRESETS.has(preset)) {
      state.preset = preset;
    }
    const alt = hp.get("alt");
    if (alt && VALID_BANDS.has(alt)) {
      state.flightBand = alt;
      state.userPickedBand = true;
    }
    const tz = hp.get("tz");
    if (tz === "utc" || tz === "local") {
      state.tzMode = tz;
    }
    const t = hp.get("t");
    if (t && /^\d{9,12}$/.test(t)) {
      state.initialHashTarget = Number(t);
    }
  }

  function syncUrlHash() {
    const hp = new URLSearchParams();
    hp.set("icao", state.currentIcao);
    const h = state.briefing && state.briefing.hourly && state.briefing.hourly[state.hourIdx];
    if (h && h.valid_ts_utc) hp.set("t", String(Math.round(h.valid_ts_utc)));
    hp.set("preset", state.preset);
    hp.set("alt", state.flightBand);
    hp.set("tz", state.tzMode);
    const nextHash = `#${hp.toString()}`;
    if (window.location.hash !== nextHash) {
      window.history.replaceState(null, "", nextHash);
    }
  }

  async function shareBriefingToFi() {
    const d = state.briefing;
    if (!d) return;
    const h = d.hourly[state.hourIdx] || d.hourly[0];
    if (!h) return;
    syncUrlHash();
    const tzTag = state.tzMode === "utc" ? " UTC" : " loc.";
    const p = fmtSlotParts(h.valid_ts_utc, h);
    const bandLbl = state.flightBand === "tpd" ? "TdP 1500 ft" : state.flightBand === "local" ? "Local 3000 ft" : "Nav 5500+ ft";
    const best = h.best_qfu || (h.runway_wind && h.runway_wind.best_qfu);
    const gustTxt = h.gust_kt && h.gust_kt > (h.wind_kt ?? 0) + 1 ? `G${Math.round(h.gust_kt)}` : "";
    const qfuTxt = best ? ` · QFU ${best.qfu} (trav ${best.crosswind_kt.toFixed(0)} kt)` : "";
    const lines = [
      `Briefing ${d.airport.ident} (${d.airport.municipality || d.airport.name}) — ${p.dayLabel} ${p.hhmm}${tzTag}`,
      `Profil : ${(d.limits && d.limits.label) || state.preset} · ${bandLbl}`,
      `Statut : ${statusFr(h.verdict)}`,
      `Plafond : ${fmtCeilingBracket(h)} AGL · Visi : ${fmtVis(h.vis_est_m)}`,
      `Vent 10 m : ${fmtDir(h.wind_dir_true)} / ${Math.round(h.wind_kt ?? 0)}${gustTxt} kt${qfuTxt}`,
      `QNH : ${h.qnh_hpa != null ? Math.round(h.qnh_hpa) : "—"} hPa · T/Td : ${fmtNum(h.t2m_c, 0)}°/${fmtNum(h.td2m_c, 0)}°C · Orage ${h.storm_prob_pct ?? 0}%`,
    ];
    if (h.alt_advice && h.alt_advice.label) lines.push(h.alt_advice.label);
    if (h.comfort && h.comfort.level) lines.push(`Confort : ${h.comfort.level} — ${h.comfort.summary}`);
    lines.push(window.location.href);
    const text = lines.join("\n");

    let copied = false;
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        await navigator.clipboard.writeText(text);
        copied = true;
      }
    } catch (_) {}
    if (!copied) {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { copied = document.execCommand("copy"); } catch (_) {}
      document.body.removeChild(ta);
    }
    const btn = $("btn-share-briefing");
    if (btn) {
      btn.textContent = copied ? "Copié ✓" : "Erreur";
      btn.classList.toggle("copied", copied);
      setTimeout(() => {
        btn.textContent = "Partager FI";
        btn.classList.remove("copied");
      }, 2200);
    }
  }

  function statusFr(st) {
    if (st === "GO") return "GO";
    if (st === "CAUTION") return "VIGILANCE";
    if (st === "NOGO") return "NO-GO";
    return st || "—";
  }

  function fltCatBadge(cat, hideEmpty = false) {
    if (!cat) return hideEmpty ? "" : '<span class="badge badge-neutral">SANS METAR</span>';
    const cls = { VFR: "badge-vfr", MVFR: "badge-mvfr", IFR: "badge-ifr", LIFR: "badge-lifr" }[cat] || "badge-neutral";
    return `<span class="badge ${cls}">${escapeHtml(cat)}</span>`;
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function getCss(varName) {
    return getComputedStyle(document.documentElement).getPropertyValue(varName).trim();
  }

  function limitsQueryString() {
    const p = new URLSearchParams();
    p.set("preset", state.preset);
    p.set("flight_band", state.flightBand);
    for (const [k, v] of Object.entries(state.overrides)) {
      if (v !== null && v !== undefined && v !== "") p.set(k, String(v));
    }
    return p.toString();
  }

  function showBanner(msg) {
    const b = $("global-banner");
    if (!msg) {
      b.classList.add("hidden");
      b.textContent = "";
    } else {
      b.textContent = msg;
      b.classList.remove("hidden");
    }
  }

  function setupHiDpiCanvas(canvas, cssHeight) {
    const rect = canvas.parentElement.getBoundingClientRect();
    const w = Math.max(260, Math.floor(rect.width));
    const h = cssHeight;
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.floor(w * dpr);
    canvas.height = Math.floor(h * dpr);
    canvas.style.height = `${h}px`;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    return { ctx, w, h };
  }

  function bindCanvasScrub(canvas, onPoint, onLeave) {
    const getPos = (ev) => {
      const rect = canvas.getBoundingClientRect();
      const src = ev.touches && ev.touches.length ? ev.touches[0] : ev;
      return { x: src.clientX - rect.left, y: src.clientY - rect.top, width: rect.width, height: rect.height };
    };
    canvas.onmousemove = (ev) => onPoint(getPos(ev));
    canvas.onmouseleave = onLeave;
    canvas.ontouchstart = (ev) => onPoint(getPos(ev));
    canvas.ontouchmove = (ev) => onPoint(getPos(ev));
    canvas.ontouchend = () => setTimeout(onLeave, 1600);
  }

  function drawWindArrowHead(ctx, x, y, angleRad, len, color) {
    ctx.fillStyle = color;
    ctx.beginPath();
    ctx.moveTo(x, y);
    ctx.lineTo(x - Math.cos(angleRad - 0.45) * len, y - Math.sin(angleRad - 0.45) * len);
    ctx.lineTo(x - Math.cos(angleRad + 0.45) * len, y - Math.sin(angleRad + 0.45) * len);
    ctx.closePath();
    ctx.fill();
  }

  // ============================================================================
  // CLOCK & THEME
  // ============================================================================

  function syncTzUi() {
    const btn = $("btn-tz-toggle");
    if (btn) {
      btn.textContent = state.tzMode === "utc" ? "UTC" : "Loc.";
      btn.classList.toggle("is-utc", state.tzMode === "utc");
    }
    const hdr = $("table48-tz-hdr");
    if (hdr) hdr.textContent = state.tzMode === "utc" ? "Heure UTC" : "Heure loc.";
  }

  function updateClock() {
    const now = new Date();
    const utc = `${String(now.getUTCHours()).padStart(2, "0")}:${String(now.getUTCMinutes()).padStart(2, "0")}Z`;
    const loc = `${String(now.getHours()).padStart(2, "0")}:${String(now.getMinutes()).padStart(2, "0")} loc.`;
    const cl = $("live-clock");
    if (cl) cl.textContent = state.tzMode === "utc" ? `${utc} · ${loc}` : `${loc} · ${utc}`;
  }

  const SKY_ICONS = {
    sunny: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M6.76,4.84l-1.8,-1.79 -1.41,1.41 1.79,1.79 1.42,-1.41zM4,10.5H1v2h3v-2zM13,0.55h-2V3.5h2V0.55zM20.45,4.46l-1.41,-1.41 -1.79,1.79 1.41,1.41 1.79,-1.79zM17.24,18.16l1.79,1.8 1.41,-1.41 -1.8,-1.79 -1.4,1.4zM20,10.5v2h3v-2h-3zM12,5.5c-3.31,0 -6,2.69 -6,6s2.69,6 6,6 6,-2.69 6,-6 -2.69,-6 -6,-6zM11,22.45h2V19.5h-2v2.95zM3.55,18.54l1.41,1.41 1.79,-1.8 -1.41,-1.41 -1.79,1.8z"/></svg>',
    clear_night: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M12.34,2.02C6.59,1.82 2,6.42 2,12c0,5.52 4.48,10 10,10 3.71,0 6.93,-2.02 8.66,-5.02 -7.51,-0.25 -12.09,-8.43 -8.32,-14.96z"/></svg>',
    cloudy: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M19.35,10.04C18.67,6.59 15.64,4 12,4 9.11,4 6.6,5.64 5.35,8.04 2.34,8.36 0,10.91 0,14c0,3.31 2.69,6 6,6h13c2.76,0 5,-2.24 5,-5 0,-2.64 -2.05,-4.78 -4.65,-4.96z"/></svg>',
    foggy: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M2,15.5v2h20v-2H2zM2,10.5v2h20v-2H2zM2,5.5v2h20v-2H2z"/></svg>',
    rainy: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M19.35,10.04C18.67,6.59 15.64,4 12,4 9.11,4 6.6,5.64 5.35,8.04 2.34,8.36 0,10.91 0,14c0,3.31 2.69,6 6,6h13c2.76,0 5,-2.24 5,-5 0,-2.64 -2.05,-4.78 -4.65,-4.96z"/></svg>',
    snowy: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M22,11h-4.17l3.24,-3.24 -1.41,-1.42L15,11h-2V9l4.66,-4.66 -1.42,-1.41L13,6.17V2h-2v4.17L7.76,2.93 6.34,4.34 11,9v2H9L4.34,6.34 2.93,7.76 6.17,11H2v2h4.17l-3.24,3.24 1.41,1.42L9,13h2v2l-4.66,4.66 1.42,1.41L11,17.83V22h2v-4.17l3.24,3.24 1.42,-1.41L13,15v-2h2l4.66,4.66 1.41,-1.42L17.83,13H22v-2z"/></svg>',
    stormy: '<svg viewBox="0 0 24 24"><path fill="currentColor" d="M17.92,7.02C17.45,4.18 14.97,2 12,2 9.82,2 7.83,3.18 6.78,5.06 4.09,5.41 2,7.74 2,10.5 2,13.53 4.47,16 7.5,16h10c2.48,0 4.5,-2.02 4.5,-4.5 0,-2.34 -1.79,-4.27 -4.08,-4.48zM14.8,17l-2.9,3.32 2,1 -2.35,2.68 -1.41,-1.41 0.85,-0.98 -2.1,-1.05L11.79,17h3.01z"/></svg>',
  };

  function skyKindForStep(step) {
    if (!step) return "cloudy";
    if ((step.storm_prob_pct || 0) >= 25) return "stormy";
    if ((step.snow_mmh || 0) >= 0.2) return "snowy";
    if ((step.precip_mmh || 0) >= 0.3) return "rainy";
    if (step.fog_10m || (step.vis_est_m ?? 10000) <= 1500) return "foggy";
    if ((step.max_octas_3km || 0) >= 5 || (step.lcc_pct || 0) >= 65) return "cloudy";
    if (step.is_aero_night) return "clear_night";
    return "sunny";
  }

  function applyThemeAndSky(stepOverride = null) {
    const step = stepOverride || (state.briefing && state.briefing.hourly ? state.briefing.hourly[state.nowHourIdx] || state.briefing.hourly[0] : null);
    const sky = skyKindForStep(step);
    const isNightStep = Boolean(step && step.is_aero_night);
    const mode = state.themeMode || "weather";
    const dark = mode === "dark" || mode === "cockpit" || (mode === "weather" && isNightStep);

    state.theme = dark ? "night" : "day";
    const root = document.documentElement;
    root.setAttribute("data-theme-mode", mode);
    root.setAttribute("data-sky", mode === "dark" ? "clear_night" : sky);
    root.setAttribute("data-night", dark ? "1" : "0");
    root.setAttribute("data-theme", state.theme);

    document.querySelectorAll("[data-theme-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.themeMode === mode);
    });
    return { sky, isNightStep, dark };
  }

  function toggleTheme() {
    state.themeMode = state.theme === "day" ? "dark" : "light";
    applyThemeAndSky();
    redrawVisibleCanvases();
  }

  function svgWindArrow(deg, size = 14) {
    if (deg === null || deg === undefined || Number.isNaN(Number(deg))) return "";
    // Meteorological wind direction is "from", arrow points downwind (+180 deg)
    const rot = Math.round(Number(deg) + 180) % 360;
    return `<svg class="wind-arrow-svg" width="${size}" height="${size}" viewBox="0 0 24 24" style="transform:rotate(${rot}deg)" aria-hidden="true"><path fill="currentColor" d="M12 2l6 14-6-3-6 3z"/></svg>`;
  }

  function svgBearingArrow(deg, size = 14) {
    if (deg === null || deg === undefined || Number.isNaN(Number(deg))) return "";
    const rot = Math.round(Number(deg)) % 360;
    return `<svg class="wind-arrow-svg" width="${size}" height="${size}" viewBox="0 0 24 24" style="transform:rotate(${rot}deg)" aria-hidden="true"><path fill="currentColor" d="M12 2l6 16-6-4-6 4z"/></svg>`;
  }

  function svgProgressBar(pct, color = "var(--primary)", limitPct = null) {
    const p = Math.max(0, Math.min(100, Number(pct) || 0));
    const lim = limitPct !== null && limitPct !== undefined
      ? `<span class="limit-tick" style="left:${Math.max(0, Math.min(100, limitPct))}%"></span>`
      : "";
    return `<div class="mini-bar-track"><div class="mini-bar-fill" style="width:${p.toFixed(1)}%;background:${color}"></div>${lim}</div>`;
  }

  function svgLedMeter(level, maxLevel = 3) {
    const lvl = Math.max(0, Math.min(maxLevel, Number(level) || 0));
    let segs = "";
    for (let i = 1; i <= maxLevel; i++) {
      const onCls = i <= lvl ? `on-${Math.min(3, lvl)}` : (lvl === 0 && i === 1 ? "on-0" : "");
      segs += `<span class="led-seg ${onCls}"></span>`;
    }
    return `<span class="led-meter">${segs}</span>`;
  }

  function svgRingGauge(pct, label, color = "var(--primary)") {
    const p = Math.max(0, Math.min(100, Number(pct) || 0));
    const r = 18;
    const c = 2 * Math.PI * r;
    const off = c * (1 - p / 100);
    return `
      <svg width="46" height="46" viewBox="0 0 46 46" aria-hidden="true">
        <circle cx="23" cy="23" r="${r}" fill="none" stroke="rgba(100,116,139,0.22)" stroke-width="5"/>
        <circle cx="23" cy="23" r="${r}" fill="none" stroke="${color}" stroke-width="5" stroke-linecap="round"
          stroke-dasharray="${c.toFixed(1)}" stroke-dashoffset="${off.toFixed(1)}" transform="rotate(-90 23 23)"/>
        <text x="23" y="26" text-anchor="middle" font-size="10" font-weight="800" font-family="ui-monospace, monospace" fill="currentColor">${escapeHtml(label)}</text>
      </svg>`;
  }

  function svgSkyColumn(h, d) {
    const maxFt = 10000;
    const H = 132;
    const W = 108;
    const padT = 8;
    const padB = 18;
    const ph = H - padT - padB;
    const yOf = (ft) => padT + ph * (1 - Math.max(0, Math.min(maxFt, ft)) / maxFt);
    const orogFt = (d.model && d.model.model_orog_ft) || 0;

    let layers = "";
    // Ceiling band
    if (h.ceiling_high_ft !== null && h.ceiling_high_ft !== undefined) {
      const yTop = yOf(Math.min(maxFt, h.ceiling_top_ft || h.ceiling_high_ft + 1500));
      const yBot = yOf(h.ceiling_low_ft ?? 0);
      layers += `<rect x="26" y="${yTop.toFixed(1)}" width="74" height="${Math.max(5, yBot - yTop).toFixed(1)}" rx="3" fill="rgba(100,116,139,0.52)"/>`;
      const yLo = yOf(h.ceiling_low_ft ?? 0);
      const yHi = yOf(h.ceiling_high_ft);
      layers += `<rect x="26" y="${yHi.toFixed(1)}" width="74" height="${Math.max(3, yLo - yHi).toFixed(1)}" fill="rgba(245,158,11,0.55)"/>`;
      layers += `<line x1="26" y1="${yHi.toFixed(1)}" x2="100" y2="${yHi.toFixed(1)}" stroke="#F59E0B" stroke-width="1.8"/>`;
    }
    // SCT base
    if (h.sct_base_ft !== null && h.sct_base_ft !== undefined) {
      const yS = yOf(h.sct_base_ft);
      layers += `<line x1="28" y1="${yS.toFixed(1)}" x2="98" y2="${yS.toFixed(1)}" stroke="#94A3B8" stroke-width="1.5" stroke-dasharray="4 3"/>`;
    }
    // Icing band
    if (h.icing_sev >= 1 && h.icing_base_ft !== null && h.icing_top_ft !== null) {
      const yT = yOf(h.icing_top_ft);
      const yB = yOf(h.icing_base_ft);
      layers += `<rect x="26" y="${yT.toFixed(1)}" width="74" height="${Math.max(4, yB - yT).toFixed(1)}" fill="rgba(56,189,248,0.45)" stroke="#38BDF8" stroke-width="0.8"/>`;
    }
    // Iso 0°C AGL
    if (h.iso0_ft !== null && h.iso0_ft !== undefined) {
      const isoAgl = Math.max(0, h.iso0_ft - orogFt);
      const yI = yOf(isoAgl);
      layers += `<line x1="26" y1="${yI.toFixed(1)}" x2="100" y2="${yI.toFixed(1)}" stroke="#0EA5E9" stroke-width="1.6" stroke-dasharray="3 2"/>`;
      layers += `<text x="98" y="${Math.max(padT + 8, yI - 2).toFixed(1)}" text-anchor="end" font-size="7.5" font-weight="700" fill="#0EA5E9" font-family="ui-monospace, monospace">0°</text>`;
    }
    // LCL tick
    if (h.lcl_ft !== null && h.lcl_ft !== undefined) {
      const yL = yOf(h.lcl_ft);
      layers += `<line x1="26" y1="${yL.toFixed(1)}" x2="40" y2="${yL.toFixed(1)}" stroke="#A855F7" stroke-width="2"/>`;
    }
    return `
      <svg width="100%" viewBox="0 0 ${W} ${H}" aria-label="Colonne verticale">
        <line x1="26" y1="${padT}" x2="26" y2="${padT + ph}" stroke="var(--canvas-grid)" stroke-width="1"/>
        <text x="23" y="${yOf(10000) + 3}" text-anchor="end" font-size="7.5" fill="var(--muted)" font-family="ui-monospace, monospace">10k</text>
        <text x="23" y="${yOf(5000) + 3}" text-anchor="end" font-size="7.5" fill="var(--muted)" font-family="ui-monospace, monospace">5k</text>
        <text x="23" y="${yOf(2000) + 3}" text-anchor="end" font-size="7.5" fill="var(--muted)" font-family="ui-monospace, monospace">2k</text>
        <line x1="26" y1="${yOf(5000)}" x2="100" y2="${yOf(5000)}" stroke="var(--canvas-grid)" stroke-width="0.6"/>
        <line x1="26" y1="${yOf(2000)}" x2="100" y2="${yOf(2000)}" stroke="var(--canvas-grid)" stroke-width="0.6"/>
        ${layers}
        <rect x="24" y="${padT + ph}" width="78" height="6" rx="2" fill="#785A3D"/>
        <text x="63" y="${H - 2}" text-anchor="middle" font-size="7.5" fill="var(--muted)" font-family="ui-monospace, monospace">AGL (ft)</text>
      </svg>`;
  }

  function svgSunArc(eph, isAeroNight) {
    if (!eph) return "";
    const W = 220;
    const H = 64;
    const baseY = 46;
    const padX = 16;
    const arcW = W - padX * 2;
    const arcH = 34;
    let pts = "";
    for (let i = 0; i <= 24; i++) {
      const f = i / 24;
      const x = padX + f * arcW;
      const y = baseY - Math.sin(f * Math.PI) * arcH;
      pts += (i === 0 ? "M" : "L") + x.toFixed(1) + "," + y.toFixed(1) + " ";
    }
    const el = Number(eph.sun_elevation_deg || 0);
    const elFrac = Math.max(0.05, Math.min(0.95, (el + 10) / 55));
    const sx = padX + elFrac * arcW;
    const sy = baseY - Math.sin(elFrac * Math.PI) * arcH;
    const dot = isAeroNight
      ? ""
      : `<circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="9" fill="rgba(245,158,11,0.28)"/><circle cx="${sx.toFixed(1)}" cy="${sy.toFixed(1)}" r="4.8" fill="#F59E0B"/>`;
    return `
      <svg width="100%" viewBox="0 0 ${W} ${H}" aria-label="Arc solaire">
        <line x1="${padX - 4}" y1="${baseY}" x2="${W - padX + 4}" y2="${baseY}" stroke="var(--canvas-grid)" stroke-width="1.2"/>
        <path d="${pts}" fill="none" stroke="var(--primary)" stroke-width="2" opacity="0.65"/>
        ${dot}
        <text x="${padX}" y="${H - 4}" font-size="8.5" font-family="ui-monospace, monospace" fill="var(--muted)">LS-30 ${escapeHtml(fmtUtcHhmmForTz(eph.aero_day_start_utc))}</text>
        <text x="${W - padX}" y="${H - 4}" text-anchor="end" font-size="8.5" font-family="ui-monospace, monospace" fill="var(--muted)">CS+30 ${escapeHtml(fmtUtcHhmmForTz(eph.aero_night_start_utc))}</text>
      </svg>`;
  }

  function redrawVisibleCanvases() {
    if (state.activeTab === "terrain" && state.briefing) {
      renderHourlySparkCanvas();
      if (state.slotDetailOpen) {
        renderQfuCanvas();
        renderMeteogram();
      }
    } else if (state.activeTab === "route" && state.routeData) {
      renderGramet("gramet-out-canvas", "gramet-out-tooltip", state.routeData.outbound);
      renderGramet("gramet-ret-canvas", "gramet-ret-tooltip", state.routeData.return);
    } else if (state.activeTab === "details" && state.briefing) {
      renderSoundingCanvas();
      renderCarbCanvas();
    }
  }

  function isClientMode() {
    const qp = new URLSearchParams(window.location.search);
    if (qp.get("client") === "1") return true;
    if (qp.get("client") === "0") return false;
    return Boolean(window.AERO_CONFIG && window.AERO_CONFIG.mode === "client");
  }

  function ensureClientEngineConfigured() {
    if (!window.AeroClientEngine) {
      throw new Error("Moteur client (aero_client_engine.js) non chargé.");
    }
    const cfg = window.AERO_CONFIG || {};
    window.AeroClientEngine.configure({
      dataBaseUrl: cfg.dataBaseUrl || "/bin",
      airportsUrl: cfg.airportsUrl || "/data/airports_fr.json",
      liveApiUrl: cfg.liveApiUrl || "/api/live",
    });
    return window.AeroClientEngine;
  }

  // ============================================================================
  // INIT & PRESETS
  // ============================================================================

  async function init() {
    parseUrlHash();
    syncTzUi();
    updateClock();
    setInterval(updateClock, 15000);

    try {
      let health, presetsPayload;
      if (isClientMode()) {
        const eng = ensureClientEngineConfigured();
        [health, presetsPayload] = await Promise.all([eng.getHealth(), eng.getPresets()]);
      } else {
        const [hRes, pRes] = await Promise.all([fetch("/api/health"), fetch("/api/presets")]);
        health = await hRes.json();
        presetsPayload = await pRes.json();
      }
      state.presets = presetsPayload.presets || [];

      const optsHtml = state.presets
        .map((p) => `<option value="${escapeHtml(p.id)}">${escapeHtml(p.label)}</option>`)
        .join("");
      const ps = $("preset-select");
      const psm = $("preset-select-mobile");
      if (ps) { ps.innerHTML = optsHtml; ps.value = state.preset; }
      if (psm) { psm.innerHTML = optsHtml; psm.value = state.preset; }
      const curPr = state.presets.find((p) => p.id === state.preset);
      syncLimitsDrawer(curPr);
      if (curPr && $("top-profile-label")) $("top-profile-label").textContent = curPr.label;

      if (health.run_utc) {
        const runTs = Math.floor(Date.parse(health.run_utc) / 1000);
        const runLbl = Number.isNaN(runTs) ? health.run_utc.slice(11, 16) + "Z" : fmtUtcHhmmForTz(health.run_utc.slice(11, 16) + "Z", runTs);
        if ($("run-badge")) $("run-badge").textContent = `Run ${runLbl}`;
        if ($("run-badge-mobile")) $("run-badge-mobile").textContent = `${runLbl} · ${fmtAge(health.run_age_min)}`;
      } else {
        if ($("run-badge")) $("run-badge").textContent = "AROME absent";
        if ($("run-badge-mobile")) $("run-badge-mobile").textContent = "AROME absent";
      }

      if (!health.binaries_ready) {
        showBanner("Les binaires AROME 48 h ne sont pas encore générés. Lancez python3 download_aviation.py --hours 48.");
        return;
      }
      await loadAirport(state.currentIcao);
    } catch (err) {
      showBanner(`Erreur d'initialisation : ${err.message}`);
    }
  }

  function syncLimitsDrawer(lim) {
    if (!lim) return;
    $("lim-wind").value = lim.max_wind_kt;
    $("lim-gust").value = lim.max_gust_kt;
    $("lim-xwind").value = lim.max_xwind_kt;
    $("lim-ceil").value = lim.min_ceiling_ft;
    $("lim-vis").value = lim.min_vis_m;
    $("lim-storm").value = lim.max_storm_pct;
    $("lim-turb").value = lim.max_turb_sev;
    $("lim-ice").checked = Boolean(lim.allow_icing);
    $("lim-night").checked = Boolean(lim.allow_night);
  }

  // ============================================================================
  // AUTOCOMPLETE (global + route A/B)
  // ============================================================================

  function attachAutocomplete(inputEl, ddEl, onPick) {
    if (!inputEl || !ddEl) return;
    let timer = null;
    const query = () => {
      clearTimeout(timer);
      const q = inputEl.value.trim();
      timer = setTimeout(async () => {
        try {
          let data;
          if (isClientMode()) {
            const eng = ensureClientEngineConfigured();
            data = await eng.searchAirports(q, 15);
          } else {
            const res = await fetch(`/api/airports/search?q=${encodeURIComponent(q)}&limit=15`);
            data = await res.json();
          }
          if (!data.results || data.results.length === 0) {
            ddEl.innerHTML = '<div class="search-item"><span class="muted">Aucun terrain trouvé</span></div>';
          } else {
            ddEl.innerHTML = data.results
              .map((ap) => {
                const rwyMax = (ap.runways || []).reduce((m, r) => Math.max(m, r.length_m || 0), 0);
                const isGrass = (ap.runways || []).length > 0 && (ap.runways || []).every((r) => r.is_grass);
                return `
                  <div class="search-item" data-icao="${escapeHtml(ap.ident)}">
                    <div class="search-item-left">
                      <span class="search-item-id mono">${escapeHtml(ap.ident)} <span class="muted">${escapeHtml(ap.country)}</span></span>
                      <span class="search-item-name">${escapeHtml(ap.name)}${ap.municipality ? " · " + escapeHtml(ap.municipality) : ""}</span>
                    </div>
                    <span class="mono muted">${rwyMax ? rwyMax + "m" : ""}${isGrass ? " 🌿" : ""}</span>
                  </div>`;
              })
              .join("");
          }
          ddEl.classList.remove("hidden");
        } catch (_) {}
      }, 120);
    };
    inputEl.addEventListener("input", query);
    inputEl.addEventListener("focus", query);
    ddEl.addEventListener("click", (ev) => {
      const item = ev.target.closest(".search-item");
      if (item && item.dataset.icao) {
        ddEl.classList.add("hidden");
        onPick(item.dataset.icao);
      }
    });
  }

  // ============================================================================
  // DATA LOADING & HOUR SYNCHRONIZATION
  // ============================================================================

  async function loadAirport(ident, keepHour = false) {
    state.currentIcao = ident.toUpperCase();
    $("airport-search").value = "";
    $("search-results").classList.add("hidden");
    showBanner("");

    const qs = limitsQueryString();
    const hrParam = keepHour && state.hourIdx !== null ? `&hour_idx=${state.hourIdx}` : "";
    try {
      let data;
      if (isClientMode()) {
        const eng = ensureClientEngineConfigured();
        data = await eng.getAirportBriefing(state.currentIcao, {
          preset: state.preset,
          overrides: state.overrides,
          hourIdx: keepHour && state.hourIdx !== null ? state.hourIdx : null,
          flightBand: state.flightBand,
        });
      } else {
        const res = await fetch(`/api/airport/${encodeURIComponent(state.currentIcao)}?${qs}${hrParam}`);
        if (!res.ok) {
          const err = await res.json().catch(() => ({ detail: res.statusText }));
          showBanner(`Erreur : ${err.detail || res.statusText}`);
          return;
        }
        data = await res.json();
      }
      state.briefing = data;
      const hourly = data.hourly || [];
      const nowSec = Date.now() / 1000;
      let bestIdx = data.selected_hour_idx ?? 0;
      let bestDiff = Infinity;
      hourly.forEach((st, i) => {
        const diff = Math.abs((st.valid_ts_utc || 0) - nowSec);
        if (diff < bestDiff) {
          bestDiff = diff;
          bestIdx = i;
        }
      });
      state.nowHourIdx = bestIdx;

      const hadHashTarget = state.initialHashTarget !== null;
      if (hadHashTarget && hourly.length) {
        let hIdx = 0;
        let hDiff = Infinity;
        hourly.forEach((st, i) => {
          const diff = Math.abs((st.valid_ts_utc || 0) - state.initialHashTarget);
          if (diff < hDiff) {
            hDiff = diff;
            hIdx = i;
          }
        });
        state.hourIdx = hIdx;
        state.autoJumpedFromNight = false;
        state.initialHashTarget = null;
      } else if (!keepHour) {
        state.hourIdx = data.selected_hour_idx;
        state.autoJumpedFromNight = false;
        const allowNight = Boolean(data.limits && data.limits.allow_night);
        if (!allowNight && hourly[bestIdx] && hourly[bestIdx].is_aero_night) {
          const firstDay = hourly.findIndex((st, i) => i >= bestIdx && !st.is_aero_night);
          if (firstDay >= 0 && firstDay !== bestIdx) {
            state.hourIdx = firstDay;
            state.autoJumpedFromNight = true;
          }
        }
      } else {
        state.hourIdx = Math.max(0, Math.min(Math.max(0, hourly.length - 1), data.selected_hour_idx ?? state.hourIdx ?? 0));
      }

      applyThemeAndSky(hourly[state.nowHourIdx]);
      if (!keepHour) closeSlotDetail();
      syncLimitsDrawer(data.limits);
      if (state.qfuSource === "metar" && !data.live.metar) {
        state.qfuSource = "model";
      }
      populateHourSelectors(hourly);
      syncUrlHash();
      renderTerrain();
      const ribbon = $("timeline-ribbon");
      const selBtn = ribbon && ribbon.querySelector(".tl-cell.selected");
      if (ribbon && selBtn) {
        ribbon.scrollLeft = Math.max(0, selBtn.offsetLeft - ribbon.clientWidth / 2 + selBtn.offsetWidth / 2);
      }
      renderDetails();
    } catch (err) {
      showBanner(`Impossible de charger ${ident} : ${err.message}`);
    }
  }

  function populateHourSelectors(hourly) {
    if (!hourly || !hourly.length) return;
    const opts = hourly
      .map((st, i) => `<option value="${i}">${escapeHtml(fmtSlotTime(st, { withStep: true }))}</option>`)
      .join("");
    const rtSel = $("rt-dep-hour");
    if (rtSel && rtSel.options.length !== hourly.length) {
      rtSel.innerHTML = opts;
      rtSel.value = String(state.hourIdx ?? 0);
    }
    const detSel = $("det-hour-select");
    if (detSel) {
      detSel.innerHTML = opts;
      detSel.value = String(state.hourIdx ?? 0);
    }
  }

  function setSelectedHour(idx, opts = {}) {
    if (!state.briefing || !state.briefing.hourly.length) return;
    state.hourIdx = Math.max(0, Math.min(state.briefing.hourly.length - 1, Number(idx)));
    if (!opts.keepNightJumpBanner) state.autoJumpedFromNight = false;
    if ($("det-hour-select")) $("det-hour-select").value = String(state.hourIdx);
    syncUrlHash();
    renderTerrain();
    renderDetails();
  }

  function buildTimelineRibbonHtml(hourly, activeIdx) {
    return hourly
      .map((st, i) => {
        const p = fmtSlotParts(st.valid_ts_utc, st);
        const prevP = i > 0 ? fmtSlotParts(hourly[i - 1].valid_ts_utc, hourly[i - 1]) : null;
        const newDay = i > 0 && (p.isMidnight || (prevP && prevP.dateShort !== p.dateShort));
        const firstDayAfterNight = !st.is_aero_night && i > 0 && hourly[i - 1].is_aero_night;
        const showDay = i === 0 || firstDayAfterNight || (newDay && !st.is_aero_night);
        const dayLbl = showDay ? p.dateShort : "&nbsp;";
        const titleTxt = `${p.dayLabel} ${p.hhmm} (H+${st.step_hour}) — ${statusFr(st.verdict)}`;
        return `
          <button class="tl-cell status-${st.verdict} ${st.is_aero_night ? "night" : ""} ${newDay ? "day-sep" : ""} ${i === activeIdx ? "selected" : ""}" data-idx="${i}" title="${escapeHtml(titleTxt)}">
            <div class="tl-day">${dayLbl}</div>
            <div>${p.hh}<span class="tl-hr-suffix">${state.tzMode === "utc" ? "Z" : "h"}</span></div>
          </button>`;
      })
      .join("");
  }

  // ============================================================================
  // NIVEAU 1 : TERRAIN (Synthèse & Décision)
  // ============================================================================

  function renderOfficialLinksBar(ap) {
    const bar = $("official-links-bar");
    if (!bar) return;
    const vac = buildVacLink(ap);
    bar.innerHTML =
      `<a class="btn-aeroweb" href="https://aviation.meteo.fr/" target="_blank" rel="noopener noreferrer">AéroWeb · TEMSI / WINTEM ↗</a>` +
      `<a class="btn-sia" href="${escapeHtml(vac.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(vac.label)}</a>` +
      `<a class="btn-sofia" href="https://sofia-briefing.aviation-civile.gouv.fr/" target="_blank" rel="noopener noreferrer">SOFIA · NOTAM / SUP AIP ↗</a>`;
  }

  function renderAlternates(d) {
    const altGrid = $("alternates-grid");
    if (!altGrid) return;
    document.querySelectorAll(".alt-filter-chip").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.altFilter === state.altFilter);
    });
    const allAlts = d.alternates || [];
    const filtered = allAlts.filter((alt) => {
      if (state.altFilter === "paved") return Boolean(alt.has_paved);
      if (state.altFilter === "go") {
        const hv = (alt.hourly_verdicts || [])[state.hourIdx];
        return hv ? hv.v === "GO" : false;
      }
      return true;
    });
    if (!allAlts.length) {
      altGrid.innerHTML = `<div class="muted" style="font-size:12px">Aucun dégagement répertorié à &lt; 50 NM.</div>`;
      return;
    }
    if (!filtered.length) {
      altGrid.innerHTML = `<div class="muted" style="font-size:12px">Aucun dégagement ne correspond à ce filtre pour cette échéance.</div>`;
      return;
    }
    altGrid.innerHTML = filtered
      .map((alt) => {
        const hv = (alt.hourly_verdicts || [])[state.hourIdx];
        const vBadge = hv
          ? `<span class="badge ${hv.v === "GO" ? "badge-ok" : hv.v === "CAUTION" ? "badge-warn" : "badge-bad"}">${statusFr(hv.v)}</span>`
          : "";
        let fcstLine = "";
        if (hv) {
          const ceilStr = hv.ch !== null && hv.ch !== undefined ? `${round50(hv.cl ?? 0)}–${round50(hv.ch)} ft` : ">10k ft";
          const gustStr = hv.g && hv.g > (hv.w ?? 0) + 1 ? `G${Math.round(hv.g)}` : "";
          const qfuStr = hv.qfu ? ` · QFU ${escapeHtml(hv.qfu)}` : "";
          fcstLine = `<div class="alt-card-fcst">Plaf. ${escapeHtml(ceilStr)} · ${Math.round(hv.w ?? 0)}${gustStr} kt${qfuStr}</div>`;
        }
        return `
          <button class="alt-card" type="button" data-icao="${escapeHtml(alt.ident)}">
            <div class="alt-card-top">
              <span class="alt-card-id">${escapeHtml(alt.ident)}</span>
              <span class="alt-card-badges">${vBadge}${fltCatBadge(alt.flt_cat, true)}</span>
            </div>
            <div class="alt-card-name">${escapeHtml(alt.municipality || alt.name)}</div>
            ${fcstLine}
            <div class="alt-card-meta">
              <span style="display:inline-flex;align-items:center;gap:3px">${svgBearingArrow(alt.bearing_true, 12)}${alt.dist_nm} NM · ${fmtDir(alt.bearing_true)}</span>
              <span class="muted">${alt.max_runway_m} m · ${alt.has_paved ? "Dure" : "Herbe"}</span>
            </div>
          </button>`;
      })
      .join("");
    altGrid.querySelectorAll(".alt-card").forEach((card) => {
      card.addEventListener("click", () => loadAirport(card.dataset.icao));
    });
  }

  function renderTerrain() {
    const d = state.briefing;
    if (!d) return;
    const ap = d.airport;
    const h = d.hourly[state.hourIdx] || d.hourly[0];
    if (!h) return;

    // Sync quick preset & flight band chips
    document.querySelectorAll("#quick-preset-chips .sb-chip").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.preset === state.preset);
    });
    document.querySelectorAll("#quick-alt-chips .sb-chip").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.band === state.flightBand);
    });

    // Night jump banner (1.C)
    const njBanner = $("night-jump-banner");
    if (njBanner) {
      if (state.autoJumpedFromNight) {
        const pSel = fmtSlotParts(h.valid_ts_utc, h);
        const njText = $("night-jump-text");
        if (njText) njText.textContent = `Nuit aéro en cours — 1er créneau de jour (${pSel.dayLabel} ${pSel.hhmm}) affiché.`;
        njBanner.classList.remove("hidden");
      } else {
        njBanner.classList.add("hidden");
      }
    }

    // Keep the app theme stable across forecast hours; only compute the icon for the chosen hour
    const stepSky = skyKindForStep(h);

    // Hero
    $("ap-ident").textContent = ap.ident;
    if ($("route-from-lbl")) $("route-from-lbl").textContent = ap.ident;
    $("ap-name").textContent = ap.name;
    const typeMap = {
      large_airport: "Grand aéroport",
      medium_airport: "Aéroport moyen",
      small_airport: "Aérodrome / ULM",
      seaplane_base: "Hydrobase",
      heliport: "Héliport",
    };
    $("ap-type-badge").textContent = typeMap[ap.type] || ap.type;
    const elevStr = ap.elev_ft !== null ? `${ap.elev_ft} ft` : "—";
    if ($("ap-meta-short")) {
      $("ap-meta-short").textContent = `${elevStr} · Déc. ${d.declination_deg >= 0 ? "+" : ""}${d.declination_deg}°`;
    }
    const diffStr = d.model.elev_diff_m !== null && Math.abs(d.model.elev_diff_m) >= 80
      ? ` · Δ orog. ${d.model.elev_diff_m > 0 ? "+" : ""}${d.model.elev_diff_m} m`
      : "";
    $("ap-meta").textContent =
      `Lat ${ap.lat.toFixed(3)} · Lon ${ap.lon.toFixed(3)} · Alt. ${elevStr}${diffStr} · Décl. ${d.declination_deg >= 0 ? "+" : ""}${d.declination_deg}°E · Jour aéro ${fmtUtcHhmmForTz(d.ephemeris.aero_day_start_utc)}–${fmtUtcHhmmForTz(d.ephemeris.aero_night_start_utc)}`;

    if ($("top-profile-label") && d.limits && d.limits.label) {
      $("top-profile-label").textContent = d.limits.label;
    }
    if ($("hero-sky-icon")) {
      $("hero-sky-icon").innerHTML = SKY_ICONS[stepSky] || SKY_ICONS.cloudy;
    }
    if ($("hero-verdict-dot")) {
      $("hero-verdict-dot").className = `tm-verdict-dot dot-${h.verdict}`;
    }
    if ($("verdict-text")) {
      $("verdict-text").className = `slot-verdict-text verdict-${h.verdict}`;
    }
    if ($("hero-summary")) {
      $("hero-summary").textContent =
        `Plaf. ${fmtCeilingBracket(h)} · Visi ${fmtVis(h.vis_est_m)} · Vent ${fmtDir(h.wind_dir_true)}/${Math.round(h.wind_kt ?? 0)} kt · QNH ${fmtNum(h.qnh_hpa, 1)}`;
    }
    if ($("hero-kpi-strip")) {
      const kpiWindTxt = `${Math.round(h.wind_kt ?? 0)}${h.gust_kt && h.gust_kt > (h.wind_kt ?? 0) + 1 ? "G" + Math.round(h.gust_kt) : ""} kt`;
      const kpiCeil = h.ceiling_high_ft !== null && h.ceiling_high_ft !== undefined
        ? `${round50(h.ceiling_low_ft ?? 0)}–${round50(h.ceiling_high_ft)}`
        : ">10k";
      $("hero-kpi-strip").innerHTML = `
        <div class="hero-kpi"><span class="hero-kpi-lbl">Plafond</span><span class="hero-kpi-val">${escapeHtml(kpiCeil)} ft</span></div>
        <div class="hero-kpi"><span class="hero-kpi-lbl">Visi</span><span class="hero-kpi-val">${escapeHtml(fmtVis(h.vis_est_m))}</span></div>
        <div class="hero-kpi"><span class="hero-kpi-lbl">Vent</span><span class="hero-kpi-val">${svgWindArrow(h.wind_dir_true, 13)}${escapeHtml(kpiWindTxt)}</span></div>
        <div class="hero-kpi"><span class="hero-kpi-lbl">QNH</span><span class="hero-kpi-val">${h.qnh_hpa != null ? Math.round(h.qnh_hpa) : "—"} hPa</span></div>`;
    }
    if ($("hero-night-pill")) {
      $("hero-night-pill").classList.toggle("hidden", !h.is_aero_night);
    }

    // Clean pilot footer badge (1.A)
    const pFoot = $("pilot-footer-status");
    if (pFoot && d.model && d.model.run_utc) {
      const rTs = Math.floor(Date.parse(d.model.run_utc) / 1000);
      const rLbl = Number.isNaN(rTs) ? d.model.run_utc.slice(11, 16) + "Z" : fmtUtcHhmmForTz(d.model.run_utc.slice(11, 16) + "Z", rTs);
      pFoot.textContent = `AROME ${rLbl} · ${fmtAge(d.model.run_age_min)}`;
      if ($("run-badge")) $("run-badge").textContent = `Run ${rLbl}`;
    }

    renderOfficialLinksBar(ap);

    const fcBadge = $("ap-fltcat-badge");
    const heroMetar = d.live.metar || (d.live.nearest_metars && d.live.nearest_metars[0]);
    if (heroMetar && heroMetar.flt_cat) {
      fcBadge.className = `badge badge-${heroMetar.flt_cat.toLowerCase()}`;
      fcBadge.textContent = d.live.metar ? heroMetar.flt_cat : `${heroMetar.flt_cat} (${heroMetar.icao})`;
      fcBadge.classList.remove("hidden");
    } else {
      fcBadge.classList.add("hidden");
    }

    const metarStrip = $("hero-metar-strip");
    if (metarStrip) {
      if (heroMetar) {
        const dec = heroMetar.decoded || {};
        const tag = d.live.metar
          ? `METAR ${heroMetar.icao}`
          : `OFFICIEL ${heroMetar.icao} · ${heroMetar.dist_nm} NM`;
        const wTxt = dec.wind_text || `${fmtDir(heroMetar.wdir)}/${Math.round(heroMetar.wspd_kt ?? 0)}kt`;
        const vTxt = dec.vis_text || fmtVis(heroMetar.vis_m);
        const qTxt = heroMetar.qnh_hpa != null ? `QNH ${Math.round(heroMetar.qnh_hpa)}` : "";
        metarStrip.innerHTML =
          `<span class="strip-tag">${escapeHtml(tag)}</span>` +
          `${fltCatBadge(heroMetar.flt_cat)}` +
          `<span class="mono">${svgWindArrow(heroMetar.wdir, 12)} ${escapeHtml([wTxt, vTxt, qTxt].filter(Boolean).join(" · "))}</span>` +
          `<span class="strip-age">${fmtAge(heroMetar.age_min)}</span>`;
        metarStrip.classList.remove("hidden");
      } else {
        metarStrip.classList.add("hidden");
      }
    }

    // Verdict box (legacy hook + human-readable labels)
    const vb = $("verdict-card");
    if (vb) vb.className = `verdict-box verdict-${h.verdict}`;
    if ($("sel-step-h")) $("sel-step-h").textContent = h.step_hour;
    $("verdict-text").textContent = statusFr(h.verdict);
    $("verdict-time").textContent = fmtSlotTime(h);
    $("verdict-time").title = `Échéance modèle H+${h.step_hour} (${h.valid_hhmm_utc})`;

    const vib = $("vigilance-ico-bubble");
    if (vib) {
      vib.style.background = h.verdict === "GO" ? "var(--go-soft)" : h.verdict === "CAUTION" ? "var(--caution-soft)" : "var(--nogo-soft)";
      vib.style.color = h.verdict === "GO" ? "var(--go)" : h.verdict === "CAUTION" ? "var(--caution)" : "var(--nogo)";
    }

    // Best flyable windows (fixed +1h end time in active TZ)
    const wins = d.flyable_windows || [];
    if (wins.length) {
      $("windows-strip").innerHTML =
        wins.slice(0, 4).map((w) => `
          <button class="win-pill win-${w.status}" data-start-idx="${w.start_idx}">
            ${statusFr(w.status)} ${escapeHtml(fmtWindowRange(w))} (${w.duration_h}h)
          </button>`).join("");
      $("windows-strip").querySelectorAll(".win-pill").forEach((b) => {
        b.addEventListener("click", () => setSelectedHour(b.dataset.startIdx));
      });
    } else {
      $("windows-strip").innerHTML = `<span class="reason-pill reason-NOGO">Aucun créneau GO/Vig. sur 48 h</span>`;
    }

    // Interactive hourly chart variable chips sync
    document.querySelectorAll("#hourly-var-chips .hvar-chip").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.hvar === state.hourlyVar);
    });
    if (state.activeTab === "terrain") {
      renderHourlySparkCanvas();
    }

    // Timeline ribbon grouped by day (preserve horizontal scroll across hour clicks)
    const ribbon = $("timeline-ribbon");
    const prevRibbonScroll = ribbon.scrollLeft;
    ribbon.innerHTML = buildTimelineRibbonHtml(d.hourly, state.hourIdx);
    ribbon.scrollLeft = prevRibbonScroll;
    ribbon.querySelectorAll(".tl-cell").forEach((btn) => {
      btn.addEventListener("click", () => {
        const idx = Number(btn.dataset.idx);
        if (idx === state.hourIdx) {
          openSlotDetail();
        } else {
          setSelectedHour(idx);
        }
      });
    });

    $("verdict-reasons").innerHTML = (h.reasons || [])
      .map((r) => `<span class="reason-pill reason-${r.severity}">${escapeHtml(r.text)}</span>`)
      .join("");

    // Immediate 4-tile Essential summary right underneath the 48h ribbon
    const essGrid = $("slot-essential-grid");
    if (essGrid) {
      const lims = d.limits || {};
      const minCeil = Number(lims.min_ceiling_ft || 1500);
      const ceilScale = Math.max(10000, minCeil * 2);
      const ceilVal = h.ceiling_high_ft !== null && h.ceiling_high_ft !== undefined ? Math.min(ceilScale, Number(h.ceiling_high_ft)) : ceilScale;
      const ceilCol = h.ceiling_high_ft != null && h.ceiling_high_ft < minCeil ? "var(--nogo)" : h.ceiling_high_ft != null && h.ceiling_high_ft < minCeil * 1.4 ? "var(--caution)" : "var(--go)";
      const ceilTxt = h.ceiling_high_ft !== null && h.ceiling_high_ft !== undefined
        ? `${round50(h.ceiling_low_ft ?? 0)}–${round50(h.ceiling_high_ft)} ft`
        : "> 10 000 ft";

      const minVis = Number(lims.min_vis_m || 5000);
      const visScale = Math.max(10000, minVis * 1.5);
      const visVal = Math.min(visScale, Number(h.vis_est_m ?? visScale));
      const visCol = h.vis_est_m != null && h.vis_est_m < minVis ? "var(--nogo)" : h.vis_est_m != null && h.vis_est_m < minVis * 1.5 ? "var(--caution)" : "var(--go)";

      const best = h.best_qfu || (h.runway_wind && h.runway_wind.best_qfu);
      const maxXw = Number(lims.max_xwind_kt || 12);
      const xwScale = Math.max(maxXw * 1.6, 20);
      const xwVal = best ? Number(best.crosswind_kt || 0) : Number(h.wind_kt || 0);
      const xwLim = best ? maxXw : Number(lims.max_wind_kt || 20);
      const xwBarScale = best ? xwScale : Math.max(xwLim * 1.5, 25);
      const xwCol = xwVal > xwLim ? "var(--nogo)" : xwVal > xwLim * 0.75 ? "var(--caution)" : "var(--go)";
      const gustStr = h.gust_kt && h.gust_kt > (h.wind_kt ?? 0) + 1 ? `G${Math.round(h.gust_kt)}` : "";
      const windSub = best ? `QFU ${best.qfu} · Trav ${best.crosswind_kt.toFixed(0)} kt` : `${fmtDir(h.wind_dir_true)} vrai`;

      const rainVal = Number(h.precip_mmh || 0);
      const stormPct = Number(h.storm_prob_pct || 0);
      const iceActive = h.fzra_inversion || (h.icing_sev || 0) > 0;
      const iceTxt = h.fzra_inversion ? "FZRA" : iceActive ? `Giv ${h.icing_sev}` : "Giv OK";
      const turbMax = Math.max(Number(h.turb_sev || 0), Number(h.shear_sev || 0));

      essGrid.innerHTML = `
        <div class="ess-tile">
          <span class="ess-lbl">Plafond</span>
          <span class="ess-val">${escapeHtml(ceilTxt)}</span>
          <span class="ess-sub">lim ${minCeil} ft</span>
          ${svgProgressBar((ceilVal / ceilScale) * 100, ceilCol, (minCeil / ceilScale) * 100)}
        </div>
        <div class="ess-tile">
          <span class="ess-lbl">Visibilité</span>
          <span class="ess-val">${escapeHtml(fmtVis(h.vis_est_m))}</span>
          <span class="ess-sub">T−Td ${fmtNum(h.spread_c, 1)}°</span>
          ${svgProgressBar((visVal / visScale) * 100, visCol, (minVis / visScale) * 100)}
        </div>
        <button type="button" class="ess-tile ess-tile-btn" id="ess-wind-tile" title="Ouvrir le schéma vent & piste détaillé">
          <span class="ess-lbl">Vent &amp; Piste</span>
          <div class="ess-wind-body">
            <div class="ess-wind-text">
              <span class="ess-val">${Math.round(h.wind_kt ?? 0)}${gustStr} kt</span>
              <span class="ess-sub">${escapeHtml(windSub)}</span>
            </div>
            <span class="mini-rwy-wrap">${svgMiniRunwayCompass(best, h.wind_dir_true, maxXw)}</span>
          </div>
          ${svgProgressBar((xwVal / xwBarScale) * 100, xwCol, (xwLim / xwBarScale) * 100)}
        </button>
        <div class="ess-tile">
          <span class="ess-lbl">Risques &amp; QNH</span>
          <span class="ess-val">QNH ${h.qnh_hpa != null ? Math.round(h.qnh_hpa) : "—"}</span>
          <span class="ess-sub">${fmtNum(h.t2m_c, 0)}° / ${fmtNum(h.td2m_c, 0)}°C</span>
          <div class="ess-risk-chips">
            <span class="ess-chip ${rainVal >= 2 ? "warn" : ""}">${fmtNum(rainVal, 1)}mm</span>
            <span class="ess-chip ${stormPct >= 30 ? "bad" : stormPct >= 15 ? "warn" : ""}">⚡${stormPct}%</span>
            <span class="ess-chip ${iceActive ? "bad" : "ok"}">${escapeHtml(iceTxt)}</span>
            ${svgLedMeter(turbMax, 3)}
          </div>
        </div>`;
      const windTile = $("ess-wind-tile");
      if (windTile) windTile.addEventListener("click", openSlotDetail);
    }

    // Pilot insights strip (2.1 Altitude conseillée + 2.3 Confort & Brouillard dynamique)
    const insightsEl = $("pilot-insights-strip");
    if (insightsEl) {
      const rows = [];
      if (h.alt_advice && h.alt_advice.label) {
        const aCls = h.alt_advice.status === "OK" ? "ok" : h.alt_advice.status === "LOW_CEIL" ? "bad" : "warn";
        rows.push(`<div class="insight-row"><span class="insight-tag ${aCls}">Alt.</span><span>${escapeHtml(h.alt_advice.label)}</span></div>`);
      }
      if (h.comfort && h.comfort.level) {
        const cCls = h.comfort.code === 0 ? "ok" : h.comfort.code === 1 ? "warn" : "bad";
        rows.push(`<div class="insight-row"><span class="insight-tag ${cCls}">${escapeHtml(h.comfort.level)}</span><span>${escapeHtml(h.comfort.summary)}</span></div>`);
      }
      const fog = computeDynamicFogInsight(d.hourly, state.hourIdx);
      if (fog) {
        const noun = fog.has_fog ? "Brouillard / visi réduite" : "Plafond bas";
        if (fog.kind === "CLEARING" && fog.ts_utc) {
          rows.push(`<div class="insight-row"><span class="insight-tag info">Tendance</span><span>${noun} — amélioration prévue vers <strong>${escapeHtml(fmtClockShort(fog.ts_utc))}</strong>.</span></div>`);
        } else if (fog.kind === "PERSISTENT") {
          rows.push(`<div class="insight-row"><span class="insight-tag bad">Tendance</span><span>${noun} persistant sur les 18 prochaines heures.</span></div>`);
        } else if (fog.kind === "DEGRADING" && fog.start_ts_utc) {
          const endPart = fog.end_ts_utc ? ` jusqu’à ~${escapeHtml(fmtClockShort(fog.end_ts_utc))}` : "";
          rows.push(`<div class="insight-row"><span class="insight-tag warn">Tendance</span><span>${noun} attendu dès <strong>${escapeHtml(fmtClockShort(fog.start_ts_utc))}</strong>${endPart}.</span></div>`);
        }
      }
      if (rows.length) {
        insightsEl.innerHTML = rows.join("");
        insightsEl.classList.remove("hidden");
      } else {
        insightsEl.classList.add("hidden");
      }
    }

    const detailBtn = $("btn-open-slot-detail");
    if (detailBtn) {
      const pBtn = fmtSlotParts(h.valid_ts_utc, h);
      detailBtn.textContent = `Voir le détail · ${pBtn.hhmm} →`;
    }

    // Official & Observed (Card #2)
    renderObs();

    // Update detail sheet contents ONLY when open (prevents hidden 0-width canvas draws)
    if (state.slotDetailOpen) {
      renderSlotDetailContent();
    }

    // Alternates visual cards grid (2.2)
    renderAlternates(d);
  }

  function renderSlotDetailContent() {
    const d = state.briefing;
    if (!d) return;
    const h = d.hourly[state.hourIdx] || d.hourly[0];
    if (!h) return;

    const titleEl = $("sheet-slot-title");
    if (titleEl) {
      titleEl.textContent = `${d.airport.ident} · ${fmtSlotTime(h, { withTz: true })}`;
      titleEl.title = `H+${h.step_hour} (${h.valid_hhmm_utc})`;
    }
    const vBadge = $("sheet-slot-verdict");
    if (vBadge) {
      const vCls = h.verdict === "GO" ? "ok" : h.verdict === "CAUTION" ? "warn" : "bad";
      vBadge.className = `badge badge-${vCls}`;
      vBadge.textContent = statusFr(h.verdict);
    }

    if ($("qfu-src-metar")) {
      $("qfu-src-metar").disabled = !d.live.metar;
      $("qfu-src-metar").classList.toggle("active", state.qfuSource === "metar");
    }
    if ($("qfu-src-model")) {
      $("qfu-src-model").classList.toggle("active", state.qfuSource === "model");
    }

    renderThematicCards(h, d);
    renderQfuCanvas();
    renderMeteogram();
  }

  function openSlotDetail() {
    if (!state.briefing) return;
    const bd = $("slot-detail-backdrop");
    if (!bd) return;
    state.slotDetailOpen = true;
    bd.classList.remove("hidden");
    document.body.style.overflow = "hidden";
    const h = state.briefing.hourly[state.hourIdx] || state.briefing.hourly[0];
    if (h) {
      const titleEl = $("sheet-slot-title");
      if (titleEl) {
        titleEl.textContent = `${state.briefing.airport.ident} · ${fmtSlotTime(h, { withTz: true })}`;
        titleEl.title = `H+${h.step_hour} (${h.valid_hhmm_utc})`;
      }
      const vBadge = $("sheet-slot-verdict");
      if (vBadge) {
        vBadge.className = `badge badge-${h.verdict === "GO" ? "ok" : h.verdict === "CAUTION" ? "warn" : "bad"}`;
        vBadge.textContent = statusFr(h.verdict);
      }
      if ($("qfu-src-metar")) {
        $("qfu-src-metar").disabled = !state.briefing.live.metar;
        $("qfu-src-metar").classList.toggle("active", state.qfuSource === "metar");
      }
      if ($("qfu-src-model")) {
        $("qfu-src-model").classList.toggle("active", state.qfuSource === "model");
      }
      renderThematicCards(h, state.briefing);
    }
    requestAnimationFrame(() => {
      if (state.slotDetailOpen) {
        renderQfuCanvas();
        renderMeteogram();
      }
    });
  }

  function closeSlotDetail() {
    state.slotDetailOpen = false;
    const bd = $("slot-detail-backdrop");
    if (bd) bd.classList.add("hidden");
    document.body.style.overflow = "";
  }

  function renderHourlySparkCanvas() {
    const d = state.briefing;
    const canvas = $("hourly-spark-canvas");
    if (!d || !d.hourly || !d.hourly.length || !canvas) return;
    const { ctx, w, h } = setupHiDpiCanvas(canvas, 120);
    const hrs = d.hourly;
    const n = hrs.length;
    const pad = { l: 40, r: 12, t: 22, b: 22 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;
    const xOf = (i) => pad.l + (i / Math.max(1, n - 1)) * pw;

    const fg = getCss("--canvas-text");
    const grid = getCss("--canvas-grid");
    const primary = getCss("--primary");
    const goCol = getCss("--go");
    const cautionCol = getCss("--caution");
    const nogoCol = getCss("--nogo");
    const isNightTheme = state.theme === "night";

    // Night bands
    for (let i = 0; i < n; i++) {
      if (hrs[i].is_aero_night) {
        const bw = pw / Math.max(1, n - 1) + 1;
        ctx.fillStyle = isNightTheme ? "rgba(180,30,50,0.10)" : "rgba(15,23,42,0.07)";
        ctx.fillRect(Math.max(pad.l, xOf(i) - bw / 2), pad.t, bw, ph);
      }
    }

    // Selected hour column highlight
    const selX = xOf(state.hourIdx);
    ctx.fillStyle = isNightTheme ? "rgba(251,113,133,0.16)" : "rgba(65,95,145,0.13)";
    ctx.fillRect(selX - Math.max(4, pw / n / 2), pad.t, Math.max(8, pw / n), ph);

    const v = state.hourlyVar || "wind";
    const cur = hrs[state.hourIdx] || hrs[0];
    let minV = 0;
    let maxV = 10;
    let yTicks = [];
    let unitLbl = "";
    let headerText = "";

    const drawLimitLine = (val, col, label) => {
      if (val === null || val === undefined || val < minV || val > maxV) return;
      const y = pad.t + ph * (1 - (val - minV) / Math.max(1e-6, maxV - minV));
      ctx.strokeStyle = col;
      ctx.lineWidth = 1.2;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(pad.l + pw, y);
      ctx.stroke();
      ctx.setLineDash([]);
      if (label) {
        ctx.fillStyle = col;
        ctx.textAlign = "right";
        ctx.font = "700 9px ui-monospace, monospace";
        ctx.fillText(label, pad.l + pw - 2, Math.max(pad.t + 8, y - 3));
      }
    };

    const drawSeries = (vals, col, fillAlpha, dashed = false) => {
      const yOf = (val) => pad.t + ph * (1 - (val - minV) / Math.max(1e-6, maxV - minV));
      if (fillAlpha > 0) {
        ctx.beginPath();
        let started = false;
        let lastX = pad.l;
        for (let i = 0; i < n; i++) {
          const val = vals[i];
          if (val === null || val === undefined) continue;
          const x = xOf(i);
          const y = yOf(Math.max(minV, Math.min(maxV, val)));
          if (!started) { ctx.moveTo(x, pad.t + ph); ctx.lineTo(x, y); started = true; }
          else ctx.lineTo(x, y);
          lastX = x;
        }
        if (started) {
          ctx.lineTo(lastX, pad.t + ph);
          ctx.closePath();
          ctx.fillStyle = fillAlpha;
          ctx.fill();
        }
      }
      ctx.strokeStyle = col;
      ctx.lineWidth = dashed ? 1.6 : 2.2;
      ctx.setLineDash(dashed ? [4, 3] : []);
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < n; i++) {
        const val = vals[i];
        if (val === null || val === undefined) continue;
        const x = xOf(i);
        const y = yOf(Math.max(minV, Math.min(maxV, val)));
        if (!started) { ctx.moveTo(x, y); started = true; }
        else ctx.lineTo(x, y);
      }
      ctx.stroke();
      ctx.setLineDash([]);
    };

    const drawGrid = () => {
      const yOf = (val) => pad.t + ph * (1 - (val - minV) / Math.max(1e-6, maxV - minV));
      ctx.strokeStyle = grid;
      ctx.lineWidth = 0.6;
      ctx.fillStyle = fg;
      ctx.font = "9.5px ui-monospace, monospace";
      ctx.textAlign = "right";
      ctx.textBaseline = "middle";
      for (const tv of yTicks) {
        const y = yOf(tv);
        ctx.beginPath();
        ctx.moveTo(pad.l, y);
        ctx.lineTo(pad.l + pw, y);
        ctx.stroke();
        ctx.fillText(`${tv}${unitLbl}`, pad.l - 5, y);
      }
    };

    let dotVal = null;
    let dotCol = primary;

    if (v === "wind") {
      const wVals = hrs.map((x) => x.wind_kt ?? 0);
      const gVals = hrs.map((x) => x.gust_kt ?? x.wind_kt ?? 0);
      const lim = (d.limits && d.limits.max_wind_kt) || 20;
      maxV = Math.max(25, Math.ceil((Math.max(...gVals, lim) + 5) / 10) * 10);
      yTicks = [0, Math.round(maxV / 2), maxV];
      unitLbl = "";
      drawGrid();
      drawSeries(wVals, primary, isNightTheme ? "rgba(251,113,133,0.18)" : "rgba(65,95,145,0.18)", false);
      drawSeries(gVals, "#F59E0B", 0, true);
      drawLimitLine(lim, nogoCol, `Lim ${lim}kt`);
      dotVal = cur.wind_kt ?? 0;
      dotCol = primary;
      headerText = `Vent ${fmtSlotParts(cur.valid_ts_utc, cur).hhmm} : ${Math.round(cur.wind_kt ?? 0)} G${Math.round(cur.gust_kt ?? cur.wind_kt ?? 0)} kt (${fmtDir(cur.wind_dir_true)})`;
    } else if (v === "ceiling") {
      const cVals = hrs.map((x) => (x.ceiling_high_ft !== null && x.ceiling_high_ft !== undefined ? Math.min(10000, x.ceiling_high_ft) : 10000));
      const lim = (d.limits && d.limits.min_ceiling_ft) || 1500;
      maxV = 10000;
      yTicks = [0, 5000, 10000];
      unitLbl = "";
      drawGrid();
      drawSeries(cVals, "#0EA5E9", "rgba(14,165,233,0.16)", false);
      drawLimitLine(lim, cautionCol, `Lim ${lim}ft`);
      dotVal = cur.ceiling_high_ft !== null && cur.ceiling_high_ft !== undefined ? Math.min(10000, cur.ceiling_high_ft) : 10000;
      dotCol = "#0EA5E9";
      headerText = `Plafond ${fmtSlotParts(cur.valid_ts_utc, cur).hhmm} : ${fmtCeilingBracket(cur)}`;
    } else if (v === "vis") {
      const vVals = hrs.map((x) => Math.min(15, (x.vis_est_m ?? 15000) / 1000));
      const lim = ((d.limits && d.limits.min_vis_m) || 5000) / 1000;
      maxV = 15;
      yTicks = [0, 5, 10, 15];
      unitLbl = "k";
      drawGrid();
      drawSeries(vVals, goCol, isNightTheme ? "rgba(74,222,128,0.14)" : "rgba(21,128,61,0.15)", false);
      drawLimitLine(lim, nogoCol, `Lim ${lim.toFixed(0)}km`);
      dotVal = Math.min(15, (cur.vis_est_m ?? 15000) / 1000);
      dotCol = goCol;
      headerText = `Visibilité ${fmtSlotParts(cur.valid_ts_utc, cur).hhmm} : ${fmtVis(cur.vis_est_m)}`;
    } else if (v === "precip") {
      const pVals = hrs.map((x) => x.precip_mmh ?? 0);
      maxV = Math.max(4, Math.ceil(Math.max(...pVals) + 1));
      yTicks = [0, Math.round(maxV / 2), maxV];
      unitLbl = "";
      drawGrid();
      const bw = Math.max(3, (pw / n) * 0.72);
      for (let i = 0; i < n; i++) {
        const val = pVals[i];
        if (val <= 0.05) continue;
        const bh = Math.max(3, (val / maxV) * ph);
        const isSnow = (hrs[i].snow_mmh || 0) > 0.1;
        ctx.fillStyle = isSnow ? "#A855F7" : "#0EA5E9";
        ctx.beginPath();
        ctx.roundRect ? ctx.roundRect(xOf(i) - bw / 2, pad.t + ph - bh, bw, bh, [3, 3, 0, 0]) : ctx.rect(xOf(i) - bw / 2, pad.t + ph - bh, bw, bh);
        ctx.fill();
      }
      headerText = `Pluie ${fmtSlotParts(cur.valid_ts_utc, cur).hhmm} : ${fmtNum(cur.precip_mmh, 1)} mm/h`;
    } else if (v === "temp") {
      const tVals = hrs.map((x) => x.t2m_c);
      const tdVals = hrs.map((x) => x.td2m_c);
      const allT = [...tVals, ...tdVals].filter((x) => x !== null && x !== undefined);
      minV = Math.floor((Math.min(0, ...allT) - 2) / 5) * 5;
      maxV = Math.ceil((Math.max(10, ...allT) + 2) / 5) * 5;
      yTicks = [minV, Math.round((minV + maxV) / 2), maxV];
      unitLbl = "°";
      drawGrid();
      drawLimitLine(0, "#0EA5E9", "0°C");
      drawSeries(tVals, "#EF4444", "rgba(239,68,68,0.12)", false);
      drawSeries(tdVals, "#10B981", 0, true);
      dotVal = cur.t2m_c;
      dotCol = "#EF4444";
      headerText = `T/Td ${fmtSlotParts(cur.valid_ts_utc, cur).hhmm} : ${fmtNum(cur.t2m_c, 1)}° / ${fmtNum(cur.td2m_c, 1)}°C`;
    }

    // Dot for selected hour
    if (dotVal !== null && dotVal !== undefined) {
      const yDot = pad.t + ph * (1 - (Math.max(minV, Math.min(maxV, dotVal)) - minV) / Math.max(1e-6, maxV - minV));
      ctx.fillStyle = dotCol;
      ctx.strokeStyle = isNightTheme ? "#0F172A" : "#FFFFFF";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(selX, yDot, 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }

    // Bottom time ticks
    ctx.fillStyle = fg;
    ctx.font = "9px ui-monospace, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    const tickStep = w < 420 ? 12 : 6;
    for (let i = 0; i < n; i += tickStep) {
      ctx.fillText(fmtSlotParts(hrs[i].valid_ts_utc, hrs[i]).hourTick, xOf(i), pad.t + ph + 5);
    }

    // Top summary text
    ctx.fillStyle = fg;
    ctx.font = "700 10.5px ui-monospace, monospace";
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.fillText(headerText, pad.l, 5);

    canvas.style.cursor = "pointer";
    canvas.onclick = (ev) => {
      const rect = canvas.getBoundingClientRect();
      const x = ev.clientX - rect.left;
      const frac = Math.max(0, Math.min(1, (x - pad.l) / Math.max(1, pw)));
      setSelectedHour(Math.round(frac * (n - 1)));
    };
  }

  function renderMetarHeroBlock(m, titleHtml) {
    const dec = m.decoded || {};
    const freshCls = `fresh-${dec.freshness || "unknown"}`;
    const cloudsVal = (dec.clouds_text || []).join(" · ") || (m.ceiling_ft != null ? `Plaf. ${m.ceiling_ft} ft` : "CAVOK / Clair");
    const visM = m.vis_m != null ? m.vis_m : (String(dec.vis_text || "").includes("10 km") ? 10000 : null);
    const visPct = visM != null ? Math.min(100, (visM / 10000) * 100) : 100;
    const visCol = visM != null && visM < 1500 ? "var(--nogo)" : visM != null && visM < 5000 ? "var(--caution)" : "var(--go)";
    const ceilPct = m.ceiling_ft != null ? Math.min(100, (m.ceiling_ft / 5000) * 100) : 100;
    const ceilCol = m.ceiling_ft != null && m.ceiling_ft < 1000 ? "var(--nogo)" : m.ceiling_ft != null && m.ceiling_ft < 2000 ? "var(--caution)" : "var(--go)";
    const qnhVal = m.qnh_hpa != null ? Number(m.qnh_hpa) : 1013;
    const qnhPct = Math.max(0, Math.min(100, ((qnhVal - 980) / 60) * 100));
    const qnhStdPct = ((1013.25 - 980) / 60) * 100;
    const qnhCol = qnhVal < 1000 ? "var(--caution)" : "var(--primary)";
    return `
      <div class="obs-subhead">
        <span>${titleHtml} ${fltCatBadge(m.flt_cat)}</span>
        <span class="obs-fresh ${dec.freshness === "stale" ? "stale" : ""}"><span class="fresh-dot ${freshCls}"></span>${fmtAge(m.age_min)}${m.obs_time_utc ? " · " + m.obs_time_utc.slice(11, 16) + "Z" : ""}</span>
      </div>
      <div class="metar-hero-grid">
        <div class="metar-tile">
          <span class="mt-lbl">Vent</span>
          <span class="mt-val" style="display:inline-flex;align-items:center;gap:4px">${svgWindArrow(m.wdir, 14)}${escapeHtml(dec.wind_text || "—")}</span>
          ${svgProgressBar(Math.min(100, ((m.wspd_kt || 0) / 30) * 100), (m.wspd_kt || 0) >= 20 ? "var(--nogo)" : "var(--primary)", 66.7)}
        </div>
        <div class="metar-tile">
          <span class="mt-lbl">Visibilité</span>
          <span class="mt-val">${escapeHtml(dec.vis_text || fmtVis(m.vis_m))}</span>
          ${svgProgressBar(visPct, visCol, 50)}
        </div>
        <div class="metar-tile">
          <span class="mt-lbl">Nuages / Plaf.</span>
          <span class="mt-val">${escapeHtml(cloudsVal)}</span>
          ${svgProgressBar(ceilPct, ceilCol, 30)}
        </div>
        <div class="metar-tile">
          <span class="mt-lbl">QNH (1013)</span>
          <span class="mt-val">${fmtNum(m.qnh_hpa, 0, " hPa")}</span>
          ${svgProgressBar(qnhPct, qnhCol, qnhStdPct)}
        </div>
      </div>
      <div class="obs-decoded-grid" style="margin-bottom:4px">
        <div class="obs-kv"><div class="k">T / Td (écart)</div><div class="v mono">${fmtNum(m.temp_c, 0)}° / ${fmtNum(m.dewp_c, 0)}° (${fmtNum(dec.spread_c, 1)}°)</div></div>
        ${dec.wx_fr ? `<div class="obs-kv"><div class="k">Temps présent</div><div class="v">${escapeHtml(dec.wx_fr)}</div></div>` : ""}
        ${dec.trend ? `<div class="obs-kv"><div class="k">Tendance</div><div class="v mono">${escapeHtml(dec.trend)}</div></div>` : ""}
      </div>
      <details class="raw-toggle">
        <summary>METAR brut</summary>
        <div class="raw-box">${escapeHtml(m.raw)}</div>
      </details>`;
  }

  function renderObs() {
    const live = state.briefing.live;
    const parts = [];

    if (live.metar) {
      parts.push(renderMetarHeroBlock(live.metar, `METAR <strong>${escapeHtml(live.metar.icao)}</strong>`));
    } else {
      parts.push(`<div class="obs-notice-banner">Pas de METAR sur site — station officielle la plus proche :</div>`);
      if (live.nearest_metars && live.nearest_metars.length) {
        const primary = live.nearest_metars[0];
        parts.push(
          renderMetarHeroBlock(
            primary,
            `METAR voisin <strong>${escapeHtml(primary.icao)}</strong> (${primary.dist_nm} NM / ${fmtDir(primary.bearing_true)})`
          )
        );
        if (live.nearest_metars.length > 1) {
          for (const nm of live.nearest_metars.slice(1, 3)) {
            const dec = nm.decoded || {};
            parts.push(`
              <div class="beacon-row clickable" data-pick-icao="${escapeHtml(nm.icao)}">
                <span><strong>${escapeHtml(nm.icao)}</strong> (${nm.dist_nm} NM ${svgBearingArrow(nm.bearing_true, 11)}) ${fltCatBadge(nm.flt_cat)}</span>
                <span class="mono muted" style="display:inline-flex;align-items:center;gap:4px">${svgWindArrow(nm.wdir, 12)}${escapeHtml(dec.wind_text || "—")} · ${nm.qnh_hpa ?? "—"} · ${fmtAge(nm.age_min)}</span>
              </div>`);
          }
        }
      }
    }

    const taf = live.taf || live.nearest_taf;
    if (taf) {
      const label = live.taf ? `TAF ${escapeHtml(taf.icao)}` : `TAF voisin ${escapeHtml(taf.icao)} (${taf.dist_nm} NM)`;
      parts.push(`
        <div class="obs-subhead">
          <span>${label}</span>
          <span class="obs-fresh">${fmtAge(taf.age_min)}</span>
        </div>`);
      if (taf.decoded_periods && taf.decoded_periods.length) {
        parts.push(`
          <div class="taf-timeline">
            ${taf.decoded_periods.map((p) => {
              const dm = String(p.wind_text || "").match(/^(\d{3})°/);
              const pDir = dm ? Number(dm[1]) : null;
              const cat = p.flt_cat || "VFR";
              return `
                <div class="taf-block">
                  <div class="taf-block-bar cat-${escapeHtml(cat)}"></div>
                  <div class="taf-block-top">
                    <span class="taf-block-type">${escapeHtml(p.change_type)}</span>
                    ${fltCatBadge(cat)}
                  </div>
                  <div class="taf-block-time">${escapeHtml(p.from_utc)}→${escapeHtml(p.to_utc)}</div>
                  <div class="taf-block-val">${svgWindArrow(pDir, 12)}<span>${escapeHtml(p.wind_text || "—")}</span></div>
                  <div class="muted" style="font-size:10px;font-family:var(--font-mono)">${escapeHtml(p.vis_text || "—")} ${escapeHtml((p.clouds_text || [])[0] || "")}</div>
                </div>`;
            }).join("")}
          </div>`);
      }
      parts.push(`
        <details class="raw-toggle">
          <summary>Texte brut TAF &amp; tableau détaillé</summary>
          <div class="raw-box">${escapeHtml(taf.raw)}</div>
          ${taf.decoded_periods && taf.decoded_periods.length ? `
          <div class="table-scroll" style="max-height:190px;margin-top:6px">
            <table class="data-table mono">
              <thead><tr><th>Type</th><th>Période UTC</th><th>Vent</th><th>Visi</th><th>Temps / Nuages</th><th>Cat.</th></tr></thead>
              <tbody>
                ${taf.decoded_periods.map((p) => `
                  <tr>
                    <td><strong>${escapeHtml(p.change_type)}</strong></td>
                    <td>${escapeHtml(p.from_utc)} -> ${escapeHtml(p.to_utc)}</td>
                    <td>${escapeHtml(p.wind_text)}${p.wind_shear_text ? `<br><span style="color:var(--caution)">${escapeHtml(p.wind_shear_text)}</span>` : ""}</td>
                    <td>${escapeHtml(p.vis_text)}</td>
                    <td>${escapeHtml([p.wx_fr, (p.clouds_text || []).join(" ")].filter(Boolean).join(" · ") || "—")}</td>
                    <td>${fltCatBadge(p.flt_cat)}</td>
                  </tr>`).join("")}
              </tbody>
            </table>
          </div>` : ""}
        </details>`);
    }

    if (live.nearest_beacons && live.nearest_beacons.length) {
      parts.push(`<div class="obs-subhead"><span>Balises Pioupiou (&lt; 55 NM)</span></div>`);
      for (const b of live.nearest_beacons.slice(0, 3)) {
        parts.push(`
          <div class="beacon-row">
            <span><strong>${escapeHtml(b.name)}</strong> (${b.dist_nm} NM)</span>
            <span class="mono" style="display:inline-flex;align-items:center;gap:4px">${svgWindArrow(b.wind_dir, 12)}${fmtDir(b.wind_dir)}/${fmtNum(b.wind_avg_kt, 0)} G${fmtNum(b.wind_max_kt, 0)} kt (${fmtAge(b.age_min)})</span>
          </div>`);
      }
    }

    // SIGMET France status ALWAYS visible
    const frSigs = (live.sigmets || []).filter((s) => s.is_france);
    if (frSigs.length) {
      parts.push(`
        <div class="sigmet-alert-box">
          <div class="sigmet-alert-title">SIGMET France actifs (${frSigs.length}) — vérifier sur AéroWeb</div>
          ${frSigs.slice(0, 3).map((sg) => `<div class="raw-box">${escapeHtml(sg.raw)}</div>`).join("")}
        </div>`);
    } else {
      parts.push(`<div class="sigmet-ok">Aucun SIGMET actif sur les FIR françaises (LF*)</div>`);
    }

    const obsEl = $("obs-container");
    obsEl.innerHTML = parts.join("");
    obsEl.querySelectorAll("[data-pick-icao]").forEach((row) => {
      row.addEventListener("click", () => loadAirport(row.dataset.pickIcao));
    });
  }

  function renderThematicCards(h, d) {
    $("ops-hour-lbl").textContent = fmtSlotTime(h, { withTz: true });
    const cd = h.ceiling_detail || {};
    const da = h.density_alt || {};
    const carb = h.carb_icing || {};
    const perf = h.perf_estimate || {};
    const gw = d.grass_warning;
    const rh = d.runway_precip_history || {};

    const iceClass = h.fzra_inversion || h.icing_sev >= 2 ? "flag-bad" : h.icing_sev === 1 ? "flag-warn" : "flag-ok";
    const iceLabel = h.fzra_inversion
      ? "FZRA"
      : h.icing_sev > 0
      ? `Niv. ${h.icing_sev}/3 (${fmtIcingSpan(h)})`
      : "Aucun";
    const carbClass = carb.code >= 3 ? "flag-bad" : carb.code >= 1 ? "flag-warn" : "flag-ok";
    const carbLevel = Math.max(0, Math.min(3, Number(carb.code) || 0));

    // Card 1: Ciel & Couches (Vertical Sky Column SVG + L/M/H progress bars)
    const skyFlag = h.fog_10m
      ? { cls: "flag-bad", txt: "Brouillard 10 m" }
      : h.virga
      ? { cls: "flag-warn", txt: "Virga en altitude" }
      : (cd.flags_explained && cd.flags_explained.length
        ? { cls: "flag-warn", txt: cd.flags_explained[0].label }
        : null);
    const lcc = h.lcc_pct ?? 0, mcc = h.mcc_pct ?? 0, hcc = h.hcc_pct ?? 0;
    const cardSky = `
      <div class="theme-card">
        <div class="theme-title">Ciel &amp; Couches</div>
        <div class="sky-column-wrap">
          <div class="sky-svg-box">${svgSkyColumn(h, d)}</div>
          <div class="sky-metrics">
            <div><div class="sky-bar-lbl"><span>Plaf. AGL</span><strong>${escapeHtml(fmtCeilingBracket(h))}</strong></div></div>
            <div><div class="sky-bar-lbl"><span>Bas (LCC)</span><span>${lcc}%</span></div>${svgProgressBar(lcc, lcc >= 70 ? "#64748B" : "#94A3B8")}</div>
            <div><div class="sky-bar-lbl"><span>Moyen (MCC)</span><span>${mcc}%</span></div>${svgProgressBar(mcc, "#94A3B8")}</div>
            <div><div class="sky-bar-lbl"><span>Haut (HCC)</span><span>${hcc}%</span></div>${svgProgressBar(hcc, "#CBD5E1")}</div>
            <div style="display:flex;gap:4px;flex-wrap:wrap;margin-top:2px">
              <span class="kpi-flag ${cd.on_top_possible ? "flag-ok" : "flag-warn"}">${cd.on_top_possible ? "On-Top OK" : (cd.has_ceiling ? "On-Top incertain" : "CAVOK")}</span>
              ${h.sct_base_ft ? `<span class="badge badge-neutral mono">SCT ${h.sct_base_ft}ft</span>` : ""}
            </div>
          </div>
        </div>
        ${skyFlag ? `<span class="kpi-flag ${skyFlag.cls}">${escapeHtml(skyFlag.txt)}</span>` : ""}
      </div>`;

    // Card 2: Vent & Basse Couche (10m vs 500m discs + LED severity meters)
    const windFlag = h.shear_sev >= 2 || h.turb_sev >= 2
      ? { cls: h.shear_sev >= 3 || h.turb_sev >= 3 ? "flag-bad" : "flag-warn", txt: "Vigilance basse couche" }
      : { cls: "flag-ok", txt: "Basse couche calme / modérée" };
    const cardWind = `
      <div class="theme-card">
        <div class="theme-title">Vent &amp; Basse Couche</div>
        <div class="wind-compare-grid">
          <div class="wind-disc">
            <span class="wind-disc-lbl">Sol 10 m</span>
            <span style="color:var(--primary)">${svgWindArrow(h.wind_dir_true, 22)}</span>
            <span class="wind-disc-val">${fmtNum(h.wind_kt, 0)} G${fmtNum(h.gust_kt, 0)} kt</span>
            <span class="wind-disc-sub">${fmtDir(h.wind_dir_true)} vrai</span>
          </div>
          <div class="wind-disc">
            <span class="wind-disc-lbl">500 m AGL</span>
            <span style="color:var(--accent)">${svgWindArrow(h.wind_500m_dir_true, 22)}</span>
            <span class="wind-disc-val">${fmtNum(h.wind_500m_kt, 0)} kt</span>
            <span class="wind-disc-sub">${fmtDir(h.wind_500m_dir_true)} vrai</span>
          </div>
        </div>
        <div class="led-row"><span>Cisaillement</span>${svgLedMeter(h.shear_sev, 3)}</div>
        <div class="led-row"><span>Turbulence (TKE)</span>${svgLedMeter(h.turb_sev, 3)}</div>
        <div class="led-row"><span class="muted">BLH / LCL</span><span class="mono" style="font-size:11px;font-weight:700">${h.blh_ft ? h.blh_ft + " ft" : "—"} / ${h.lcl_ft !== null ? h.lcl_ft + " ft" : "—"}</span></div>
        <span class="kpi-flag ${windFlag.cls}">${escapeHtml(windFlag.txt)}</span>
      </div>`;

    // Card 3: Dangers & Thermo (2x2 risk tiles with Storm ring gauge & Icing LED)
    const stormPct = Number(h.storm_prob_pct ?? 0);
    const stormCol = stormPct >= 40 ? "var(--nogo)" : stormPct >= 20 ? "#F97316" : "var(--go)";
    const spreadVal = h.spread_c != null ? Number(h.spread_c) : 10;
    const spreadPct = Math.max(0, Math.min(100, (spreadVal / 15) * 100));
    const spreadCol = spreadVal <= 2 ? "var(--nogo)" : spreadVal <= 4 ? "var(--caution)" : "var(--go)";
    const rainVal = Number(h.precip_mmh ?? 0);
    const cardRisk = `
      <div class="theme-card">
        <div class="theme-title">Dangers &amp; Thermo</div>
        <div class="risk-grid-2x2">
          <div class="risk-tile">
            <span class="rt-lbl">Givrage SLW</span>
            ${svgLedMeter(h.fzra_inversion ? 3 : (h.icing_sev || 0), 3)}
            <span class="rt-val" style="font-size:10.5px">${escapeHtml(iceLabel)}</span>
          </div>
          <div class="risk-tile">
            <span class="rt-lbl">Orage</span>
            <span style="color:${stormCol}">${svgRingGauge(stormPct, `${stormPct}%`, stormCol)}</span>
            <span class="muted mono" style="font-size:9.5px">${h.cape_jkg ?? 0} J/kg</span>
          </div>
          <div class="risk-tile">
            <span class="rt-lbl">Pluie</span>
            <span class="rt-val">${fmtNum(rainVal, 1)} mm/h</span>
            ${svgProgressBar(Math.min(100, (rainVal / 8) * 100), rainVal > 4 ? "#1D4ED8" : "#0EA5E9")}
          </div>
          <div class="risk-tile">
            <span class="rt-lbl">Écart T–Td</span>
            <span class="rt-val">${fmtNum(spreadVal, 1)}°C</span>
            ${svgProgressBar(spreadPct, spreadCol, 20)}
          </div>
        </div>
        <span class="kpi-flag ${iceClass}">Iso 0° : ${h.iso0_ft !== null ? h.iso0_ft + " ft" : "Sol"} · T2m ${fmtNum(h.t2m_c, 1)}°C</span>
      </div>`;

    // Card 4: Jour Aéro & Perfo (Sun Arc SVG + Takeoff roll bar + Carb LED + J-1/J-2/J-3 rain histogram)
    const rollPctDelta = Number(perf.roll_pct_delta || 0);
    const rollBarPct = Math.max(8, Math.min(100, ((Number(perf.roll_factor || 1) - 0.8) / 0.8) * 100));
    const rollCol = rollPctDelta >= 25 ? "var(--nogo)" : rollPctDelta >= 10 ? "var(--caution)" : "var(--go)";
    const r24 = Number(rh.rain_24h_mm ?? 0);
    const r48 = Number(rh.rain_48h_mm ?? 0);
    const r72 = Number(rh.rain_72h_mm ?? 0);
    const rMax = Math.max(10, r24, r48, r72);
    const cardPerf = `
      <div class="theme-card">
        <div class="theme-title">Jour Aéro &amp; Perfo</div>
        <div class="sun-arc-box">${svgSunArc(d.ephemeris, h.is_aero_night)}</div>
        <div class="sky-metrics" style="gap:4px">
          <div class="sky-bar-lbl"><span>Roulage décoll.</span><strong>×${fmtNum(perf.roll_factor, 2)} (${fmtSigned(perf.roll_pct_delta, 0, "%")})</strong></div>
          ${svgProgressBar(rollBarPct, rollCol, 25)}
          <div class="led-row" style="padding:3px 0"><span>Givrage carbu</span><span style="display:inline-flex;align-items:center;gap:5px">${svgLedMeter(carbLevel, 3)}<strong class="mono" style="font-size:10px">${escapeHtml(carb.level === "NONE" ? "OK" : (carb.level || "—"))}</strong></span></div>
          <div class="led-row" style="padding:2px 0;border-bottom:none"><span class="muted">QFE · DA</span><span class="mono" style="font-size:10.5px;font-weight:700">${fmtNum(h.qfe_hpa, 0)} hPa · ${da.density_alt_ft ?? "—"} ft</span></div>
        </div>
        <div class="rain-hist-bars" title="Cumuls pluie piste J-1 / J-2 / J-3">
          <div class="rain-col"><div class="rain-col-bar" style="height:${Math.round((r24 / rMax) * 24)}px;background:${r24 >= 10 ? "#1D4ED8" : "#0EA5E9"}"></div><span class="rain-col-lbl">J-1 ${r24.toFixed(0)}</span></div>
          <div class="rain-col"><div class="rain-col-bar" style="height:${Math.round((r48 / rMax) * 24)}px;background:${r48 >= 10 ? "#1D4ED8" : "#0EA5E9"}"></div><span class="rain-col-lbl">J-2 ${r48.toFixed(0)}</span></div>
          <div class="rain-col"><div class="rain-col-bar" style="height:${Math.round((r72 / rMax) * 24)}px;background:${r72 >= 10 ? "#1D4ED8" : "#0EA5E9"}"></div><span class="rain-col-lbl">J-3 ${r72.toFixed(0)}</span></div>
        </div>
        <span class="kpi-flag ${gw && gw.level !== "GO" ? (gw.level === "NOGO" ? "flag-bad" : "flag-warn") : carbClass}">${escapeHtml(gw && gw.level !== "GO" ? gw.label : `Carbu : ${carb.label || "—"}`)}</span>
      </div>`;

    $("thematic-grid").innerHTML = cardSky + cardWind + cardRisk + cardPerf;
  }

  // ============================================================================
  // QFU WIND DIAGRAM (Canvas 2D — displays ALL runway ends)
  // ============================================================================

  function renderQfuCanvas() {
    const d = state.briefing;
    if (!d) return;
    const useMetar = state.qfuSource === "metar" && d.metar_derived && d.metar_derived.runway_wind;
    const rw = useMetar ? d.metar_derived.runway_wind : (d.hourly[state.hourIdx] || {}).runway_wind;
    const h = d.hourly[state.hourIdx];
    const windKt = useMetar ? d.live.metar.wspd_kt : h.wind_kt;
    const gustKt = useMetar ? d.live.metar.wgst_kt : h.gust_kt;

    const canvas = $("qfu-canvas");
    const dpr = Math.min(2, window.devicePixelRatio || 1);
    const size = 240;
    canvas.width = size * dpr;
    canvas.height = size * dpr;
    canvas.style.width = `${size}px`;
    canvas.style.height = `${size}px`;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

    const cx = size / 2;
    const cy = size / 2;
    const r = 92;
    const fg = getCss("--canvas-text");
    const grid = getCss("--canvas-grid");
    const accent = getCss("--accent");
    const goCol = getCss("--go");
    const nogoCol = getCss("--nogo");

    ctx.clearRect(0, 0, size, size);
    ctx.strokeStyle = grid;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.arc(cx, cy, r, 0, Math.PI * 2);
    ctx.stroke();

    ctx.fillStyle = fg;
    ctx.font = "600 11px ui-monospace, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("N", cx, cy - r - 11);
    ctx.fillText("S", cx, cy + r + 11);
    ctx.fillText("E", cx + r + 12, cy);
    ctx.fillText("O", cx - r - 12, cy);

    for (let deg = 0; deg < 360; deg += 30) {
      const a = ((deg - 90) * Math.PI) / 180;
      ctx.beginPath();
      ctx.moveTo(cx + Math.cos(a) * (r - 6), cy + Math.sin(a) * (r - 6));
      ctx.lineTo(cx + Math.cos(a) * r, cy + Math.sin(a) * r);
      ctx.stroke();
    }

    const drawn = new Set();
    for (const rwy of d.airport.runways || []) {
      if (rwy.le_hdg_true === null || rwy.le_hdg_true === undefined) continue;
      const key = `${rwy.le_ident}/${rwy.he_ident}`;
      if (drawn.has(key)) continue;
      drawn.add(key);
      const a = ((rwy.le_hdg_true - 90) * Math.PI) / 180;
      ctx.save();
      ctx.translate(cx, cy);
      ctx.rotate(a);
      ctx.fillStyle = rwy.is_grass ? "rgba(21,128,61,0.35)" : "rgba(100,116,139,0.55)";
      ctx.strokeStyle = rwy.is_grass ? goCol : fg;
      ctx.lineWidth = 1;
      ctx.fillRect(-62, -8, 124, 16);
      ctx.strokeRect(-62, -8, 124, 16);
      ctx.strokeStyle = "#fff";
      ctx.setLineDash([5, 5]);
      ctx.beginPath();
      ctx.moveTo(-54, 0);
      ctx.lineTo(54, 0);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.restore();

      // Upright QFU identifiers at both runway ends
      const leX = cx - Math.cos(a) * 76;
      const leY = cy - Math.sin(a) * 76;
      const heX = cx + Math.cos(a) * 76;
      const heY = cy + Math.sin(a) * 76;
      ctx.fillStyle = fg;
      ctx.font = "800 9.5px ui-monospace, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      if (rwy.le_ident) ctx.fillText(rwy.le_ident, leX, leY);
      if (rwy.he_ident) ctx.fillText(rwy.he_ident, heX, heY);
    }

    if (rw && rw.wind_dir_true !== null && rw.wind_dir_true !== undefined && windKt !== null) {
      const a = ((rw.wind_dir_true - 90) * Math.PI) / 180;
      const x1 = cx + Math.cos(a) * (r - 4);
      const y1 = cy + Math.sin(a) * (r - 4);
      const x2 = cx + Math.cos(a) * 18;
      const y2 = cy + Math.sin(a) * 18;
      const col = windKt > d.limits.max_wind_kt ? nogoCol : accent;
      ctx.strokeStyle = col;
      ctx.lineWidth = 4;
      ctx.beginPath();
      ctx.moveTo(x1, y1);
      ctx.lineTo(x2, y2);
      ctx.stroke();
      drawWindArrowHead(ctx, x2, y2, a + Math.PI, 12, col);
    }

    const det = $("qfu-details");
    const maxXw = Number((d.limits && d.limits.max_xwind_kt) || 12);
    const scaleXw = Math.max(maxXw * 1.6, 20);
    const limPct = Math.min(100, (maxXw / scaleXw) * 100);
    const headInfo = `
      <div style="margin-bottom:8px;display:flex;align-items:baseline;justify-content:space-between;gap:8px;flex-wrap:wrap">
        <span class="mono" style="font-size:15.5px;font-weight:800">${fmtDir(rw?.wind_dir_mag)}M / ${fmtNum(windKt, 0)}${gustKt ? "G" + fmtNum(gustKt, 0) : ""} kt</span>
        <span class="muted" style="font-size:10.5px">${useMetar ? "METAR" : "AROME 10m"} · lim. trav. ${maxXw} kt</span>
      </div>`;
    if (!rw || !rw.ends || rw.ends.length === 0) {
      det.innerHTML = headInfo + '<div class="muted">Aucune piste exploitable dans OurAirports.</div>';
    } else {
      const sorted = rw.ends.slice().sort((a, b) => b.headwind_kt - a.headwind_kt);
      det.innerHTML =
        headInfo +
        sorted
          .map((e) => {
            const isBest = rw.best_qfu && rw.best_qfu.qfu === e.qfu && rw.best_qfu.rwy_id === e.rwy_id;
            const xw = Number(e.crosswind_kt || 0);
            const gXw = Number(e.gust_crosswind_kt || xw);
            const xwBad = xw > maxXw || gXw > maxXw * 1.15;
            const xwCol = xw > maxXw ? "var(--nogo)" : gXw > maxXw ? "var(--caution)" : "var(--go)";
            const barPct = Math.min(100, (xw / scaleXw) * 100);
            const gustStr = gXw > xw + 0.5 ? ` G${gXw.toFixed(0)}` : "";
            return `
              <div class="qfu-card ${isBest ? "best" : ""}">
                <div class="qfu-card-top">
                  <span class="mono"><strong>QFU ${escapeHtml(e.qfu)}</strong> <span class="muted" style="font-size:10px">${e.length_m ?? "?"}m ${e.is_grass ? "herbe" : "dure"}${e.lighted ? " · bal." : ""}</span></span>
                  <span class="hw-pill ${e.headwind_kt >= 0 ? "hw-face" : "hw-arr"}">${e.headwind_kt >= 0 ? "Face +" : "Arr. "}${e.headwind_kt.toFixed(0)} kt</span>
                </div>
                <div class="qfu-xw-row">
                  <span class="qfu-xw-lbl" style="color:${xwBad ? "var(--nogo)" : "var(--muted)"}">Trav ${xw.toFixed(0)}${e.crosswind_side}${gustStr}</span>
                  ${svgProgressBar(barPct, xwCol, limPct)}
                </div>
              </div>`;
          })
          .join("");
    }

    // Alerts: sun glare + grass saturation
    const alerts = [];
    if (d.grass_warning && d.grass_warning.level !== "GO") {
      alerts.push(`<span class="kpi-flag ${d.grass_warning.level === "NOGO" ? "flag-bad" : "flag-warn"}">${escapeHtml(d.grass_warning.label)} (${d.grass_warning.total_72h_mm} mm/72 h)</span>`);
    }
    for (const gl of d.sun_glare || []) {
      alerts.push(`<span class="kpi-flag ${gl.severity === "HIGH" ? "flag-bad" : "flag-warn"}">${escapeHtml(gl.label)}</span>`);
    }
    $("qfu-alerts").innerHTML = alerts.join("");
  }

  // ============================================================================
  // 48H VERTICAL METEOGRAM (Canvas 2D — touch & mouse interactive)
  // ============================================================================

  function renderMeteogram() {
    const d = state.briefing;
    if (!d || !d.hourly || !d.profiles) return;
    const canvas = $("meteogram-canvas");
    const tooltip = $("meteogram-tooltip");
    const { ctx, w, h } = setupHiDpiCanvas(canvas, 310);

    const pad = { l: 64, r: 16, t: 18, b: 56 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;
    const maxAltFt = 12000;
    const n = d.hourly.length;
    const xOf = (i) => pad.l + (i / Math.max(1, n - 1)) * pw;
    const yOf = (ft) => pad.t + ph * (1 - Math.max(0, Math.min(maxAltFt, ft)) / maxAltFt);

    const fg = getCss("--canvas-text");
    const grid = getCss("--canvas-grid");
    const isNightTheme = state.theme === "night";

    for (let i = 0; i < n; i++) {
      if (d.hourly[i].is_aero_night) {
        const bw = pw / n + 1;
        ctx.fillStyle = isNightTheme ? "rgba(180,30,50,0.08)" : "rgba(15,23,42,0.06)";
        ctx.fillRect(xOf(i) - bw / 2, pad.t, bw, ph);
      }
    }

    for (let i = 0; i < n; i++) {
      const prof = d.profiles[i] || [];
      const bw = Math.max(4, pw / n + 1);
      for (let li = 0; li < prof.length; li++) {
        const lv = prof[li];
        if (lv.cc_pct === null || lv.cc_pct < 10) continue;
        const altLow = li === 0 ? 0 : (prof[li - 1].alt_agl_ft + lv.alt_agl_ft) / 2;
        const altHigh = li === prof.length - 1 ? maxAltFt : (lv.alt_agl_ft + prof[li + 1].alt_agl_ft) / 2;
        const alpha = Math.min(0.88, (lv.cc_pct / 100) * 0.85);
        ctx.fillStyle = isNightTheme ? `rgba(210,160,160,${alpha * 0.7})` : `rgba(71,85,105,${alpha})`;
        ctx.fillRect(xOf(i) - bw / 2, yOf(altHigh), bw, Math.max(2, yOf(altLow) - yOf(altHigh)));
      }
    }

    ctx.fillStyle = isNightTheme ? "rgba(251,191,36,0.35)" : "rgba(245,158,11,0.35)";
    ctx.strokeStyle = isNightTheme ? "#fbbf24" : "#d97706";
    ctx.lineWidth = 1.6;
    for (let i = 0; i < n; i++) {
      const st = d.hourly[i];
      if (st.ceiling_high_ft === null) continue;
      const bw = Math.max(4, pw / n);
      const y1 = yOf(st.ceiling_high_ft);
      const y2 = yOf(st.ceiling_low_ft ?? 0);
      ctx.fillRect(xOf(i) - bw / 2, y1, bw, Math.max(2, y2 - y1));
      ctx.beginPath();
      ctx.moveTo(xOf(i) - bw / 2, y1);
      ctx.lineTo(xOf(i) + bw / 2, y1);
      ctx.stroke();
    }

    ctx.fillStyle = "rgba(56,189,248,0.35)";
    for (let i = 0; i < n; i++) {
      const st = d.hourly[i];
      if (st.icing_sev >= 1 && st.icing_base_ft !== null && st.icing_top_ft !== null) {
        const bw = Math.max(4, pw / n);
        ctx.fillRect(xOf(i) - bw / 2, yOf(st.icing_top_ft), bw, Math.max(3, yOf(st.icing_base_ft) - yOf(st.icing_top_ft)));
      }
    }

    const orogFt = d.model.model_orog_ft || 0;
    ctx.strokeStyle = "#0ea5e9";
    ctx.lineWidth = 2;
    ctx.setLineDash([5, 4]);
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < n; i++) {
      const iso = d.hourly[i].iso0_ft;
      if (iso === null) { started = false; continue; }
      const agl = Math.max(0, iso - orogFt);
      if (!started) { ctx.moveTo(xOf(i), yOf(agl)); started = true; }
      else ctx.lineTo(xOf(i), yOf(agl));
    }
    ctx.stroke();
    ctx.setLineDash([]);

    ctx.strokeStyle = grid;
    ctx.lineWidth = 0.7;
    ctx.fillStyle = fg;
    ctx.font = "10.5px ui-monospace, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let ft = 0; ft <= maxAltFt; ft += 2000) {
      const y = yOf(ft);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(w - pad.r, y);
      ctx.stroke();
      ctx.fillText(`${ft} ft`, pad.l - 6, y);
    }

    const limC = d.limits.min_ceiling_ft;
    if (limC <= maxAltFt) {
      ctx.strokeStyle = "#ef4444";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(pad.l, yOf(limC));
      ctx.lineTo(w - pad.r, yOf(limC));
      ctx.stroke();
      ctx.setLineDash([]);
    }

    const stepX = w < 520 ? 6 : 3;
    const stripY = pad.t + ph + 28;
    for (let i = 0; i < n; i++) {
      const st = d.hourly[i];
      if (st.precip_mmh > 0.05) {
        const bh = Math.min(20, st.precip_mmh * 4);
        ctx.fillStyle = "#3b82f6";
        ctx.fillRect(xOf(i) - 3, stripY - bh, 6, bh);
      }
      if (i % stepX === 0 || i === n - 1) {
        ctx.fillStyle = fg;
        ctx.textAlign = "center";
        ctx.fillText(fmtSlotParts(st.valid_ts_utc, st).hourTick, xOf(i), h - 18);
        ctx.fillStyle = getCss("--muted");
        ctx.fillText(`${Math.round(st.wind_kt ?? 0)}kt`, xOf(i), h - 6);
      }
    }

    const sx = xOf(state.hourIdx);
    ctx.strokeStyle = getCss("--accent");
    ctx.lineWidth = 2;
    ctx.beginPath();
    ctx.moveTo(sx, pad.t);
    ctx.lineTo(sx, pad.t + ph);
    ctx.stroke();

    bindCanvasScrub(
      canvas,
      (pos) => {
        const idx = Math.max(0, Math.min(n - 1, Math.round(((pos.x - pad.l) / pw) * (n - 1))));
        const st = d.hourly[idx];
        const pSt = fmtSlotParts(st.valid_ts_utc, st);
        tooltip.innerHTML =
          `<strong>${escapeHtml(pSt.dayLabel)} ${escapeHtml(pSt.hhmm)}</strong> (${statusFr(st.verdict)})<br>` +
          `Plafond : ${fmtCeilingBracket(st)}<br>` +
          `Visi est.: ${fmtVis(st.vis_est_m)} · Pluie: ${fmtNum(st.precip_mmh, 1)} mm/h<br>` +
          `Vent 10m: ${fmtDir(st.wind_dir_true)}/${fmtNum(st.wind_kt, 0)}G${fmtNum(st.gust_kt, 0)} kt<br>` +
          `Iso 0°C : ${st.iso0_ft ?? "—"} ft · Giv.: ${st.icing_sev}/3`;
        tooltip.style.left = `${Math.min(Math.max(8, pos.width - 235), Math.max(8, pos.x + 12))}px`;
        tooltip.style.top = `10px`;
        tooltip.classList.remove("hidden");
      },
      () => tooltip.classList.add("hidden")
    );
    canvas.onclick = (ev) => {
      const rect = canvas.getBoundingClientRect();
      const idx = Math.max(0, Math.min(n - 1, Math.round(((ev.clientX - rect.left - pad.l) / pw) * (n - 1))));
      setSelectedHour(idx);
    };
  }

  // ============================================================================
  // NIVEAU 2 : ROUTE & GRAMET
  // ============================================================================

  async function computeRoute() {
    const a = $("rt-from").value.trim().toUpperCase();
    const b = $("rt-to").value.trim().toUpperCase();
    const tas = $("rt-tas").value;
    const alt = $("rt-alt").value;
    const dep = $("rt-dep-hour").value;
    const stay = $("rt-stay").value;
    if (!a || !b) return;
    showBanner("");

    const qs = limitsQueryString();
    try {
      const res = await fetch(
        `/api/route?from=${encodeURIComponent(a)}&to=${encodeURIComponent(b)}&tas_kt=${tas}&alt_ft=${alt}&dep_hour_idx=${dep}&stay_hours=${stay}&${qs}`
      );
      if (!res.ok) {
        const err = await res.json().catch(() => ({ detail: res.statusText }));
        showBanner(`Erreur route : ${err.detail || res.statusText}`);
        return;
      }
      state.routeData = await res.json();
      renderRoute();
    } catch (err) {
      showBanner(`Erreur calcul route : ${err.message}`);
    }
  }

  function renderEndpointObsCard(title, obs, aromePt) {
    const m = obs.metar || obs.nearest_metar;
    const isDir = Boolean(obs.metar);
    const mHtml = m
      ? `<div class="raw-box">${escapeHtml(m.raw)}</div>
         <div class="muted" style="font-size:11px">${isDir ? "METAR direct" : `METAR voisin ${m.icao} (${m.dist_nm} NM)`} · ${fltCatBadge(m.flt_cat)} · ${fmtAge(m.age_min)}</div>`
      : '<div class="obs-empty">Pas de METAR disponible à proximité</div>';
    return `
      <div class="card">
        <div class="card-head">
          <h2>${escapeHtml(title)}</h2>
          <span class="mono muted">${escapeHtml(aromePt.valid_hhmm_utc)}</span>
        </div>
        ${mHtml}
        <div class="obs-decoded-grid" style="margin-top:8px">
          <div class="obs-kv"><div class="k">Plafond AROME</div><div class="v mono">${aromePt.ceiling_high_ft !== null ? (aromePt.ceiling_low_ft ?? 0) + "–" + aromePt.ceiling_high_ft + " ft" : ">10 000 ft"}</div></div>
          <div class="obs-kv"><div class="k">Vent 10 m</div><div class="v mono">${fmtDir(aromePt.sfc_wind_dir)}/${fmtNum(aromePt.sfc_wind_kt, 0)} kt</div></div>
          <div class="obs-kv"><div class="k">QNH</div><div class="v mono">${fmtNum(aromePt.qnh_hpa, 1, " hPa")}</div></div>
          <div class="obs-kv"><div class="k">Visi est.</div><div class="v mono">${fmtVis(aromePt.vis_est_m)}</div></div>
        </div>
      </div>`;
  }

  function renderNavlog(tbodyId, pts) {
    $(tbodyId).innerHTML = (pts || [])
      .map(
        (p) => `
          <tr>
            <td><strong>${p.dist_nm} NM</strong></td>
            <td>${escapeHtml(p.valid_hhmm_utc)}</td>
            <td>${p.orog_ft} ft</td>
            <td>${fmtNum(p.qnh_hpa, 0)}</td>
            <td>${p.ceiling_high_ft !== null ? (p.ceiling_low_ft ?? 0) + "–" + p.ceiling_high_ft : ">10k"}</td>
            <td>${fmtVis(p.vis_est_m)}</td>
            <td>${fmtDir(p.cruise_wind_dir)}/${fmtNum(p.cruise_wind_kt, 0)}kt</td>
            <td>${p.gs_kt}kt (${fmtSigned(p.wca_deg, 0, "°")})</td>
            <td>${p.iso0_ft ?? "Sol"}</td>
            <td>${p.icing_sev}/${p.turb_sev}</td>
            <td><span class="reason-pill reason-${p.verdict}" style="padding:1px 6px;font-size:10.5px">${statusFr(p.verdict)}</span></td>
          </tr>`
      )
      .join("");
  }

  function renderLegSummary(elId, titleId, bytesId, leg) {
    $(titleId).textContent = `${leg.from.ident} → ${leg.to.ident} (${leg.dep_hhmm_utc}–${leg.arr_hhmm_utc})`;
    $(bytesId).textContent = `O(1): ${leg.byte_stats.total_kb} Ko (${leg.byte_stats.unique_sfc_pts} pts)`;
    const hwLabel = leg.mean_headwind_kt >= 0
      ? `Vent face ${leg.mean_headwind_kt} kt`
      : `Vent arrière +${Math.abs(leg.mean_headwind_kt).toFixed(1)} kt`;
    const semiBadge = leg.semicircular.applies
      ? `<span class="badge ${leg.semicircular.compliant ? "badge-vfr" : "badge-ifr"}">${leg.semicircular.compliant ? "Semi-circulaire OK" : "Suggestion: " + leg.semicircular.suggested_ft + " ft"}</span>`
      : `<span class="badge badge-neutral">Libre &lt; 3500 ft</span>`;
    $(elId).innerHTML = `
      <span class="reason-pill reason-${leg.worst_status}"><strong>${statusFr(leg.worst_status)}</strong></span>
      <span class="mono"><strong>${leg.distance_nm} NM</strong> · RM ${fmtDir(leg.track_mag_deg)} (RV ${fmtDir(leg.track_true_deg)})</span>
      <span class="mono">GS moy <strong>${leg.avg_gs_kt} kt</strong> (${hwLabel})</span>
      <span class="mono">ETE <strong>${leg.ete_min} min</strong></span>
      <span class="mono">Relief max <strong>${leg.max_terrain_ft} ft</strong></span>
      ${semiBadge}
      ${leg.has_icing ? '<span class="kpi-flag flag-bad">Givrage sur trajet</span>' : ""}
      ${leg.has_storm ? '<span class="kpi-flag flag-bad">Orage sur trajet</span>' : ""}`;
  }

  function renderRoute() {
    const r = state.routeData;
    if (!r) return;
    $("rt-meta-bar").innerHTML = `
      <span class="badge badge-model">AROME ${escapeHtml(r.model.run_utc)}</span>
      <span class="muted">${escapeHtml(r.outbound.semicircular.rule)}</span>`;

    const rta = $("rt-roundtrip-alert");
    if (r.roundtrip_alert) {
      rta.className = `roundtrip-alert rt-alert-${r.roundtrip_alert.level}`;
      rta.textContent = r.roundtrip_alert.message;
      rta.classList.remove("hidden");
    } else {
      rta.classList.add("hidden");
    }

    // Departure vs Arrival cards
    const ptsOut = r.outbound.points;
    $("rt-endpoints-grid").innerHTML =
      renderEndpointObsCard(`Départ · ${r.outbound.from.ident}`, r.departure_obs, ptsOut[0]) +
      renderEndpointObsCard(`Arrivée · ${r.outbound.to.ident}`, r.arrival_obs, ptsOut[ptsOut.length - 1]);

    // Altitude comparison table (clickable)
    $("rt-alt-comp-body").innerHTML = (r.outbound.altitude_comparison || [])
      .map(
        (a) => `
          <tr class="clickable ${a.is_selected ? "row-selected" : ""}" data-alt="${a.alt_ft}">
            <td><strong>${a.alt_ft} ft</strong>${a.is_selected ? " ★" : ""}</td>
            <td>${a.semicircular_ok ? '<span class="kpi-flag flag-ok">OK</span>' : '<span class="kpi-flag flag-warn">Non</span>'}</td>
            <td>${a.avg_gs_kt} kt</td>
            <td>${a.mean_headwind_kt >= 0 ? "Face " + a.mean_headwind_kt : "Arr. +" + Math.abs(a.mean_headwind_kt).toFixed(1)} kt</td>
            <td>${a.ete_min} min</td>
            <td>+${a.min_clearance_ft} ft</td>
            <td>${a.cloud_pct_route} %</td>
            <td>${a.icing_points} pt${a.icing_points > 1 ? "s" : ""}</td>
            <td>${a.worst_turb}/3</td>
            <td><span class="reason-pill reason-${a.status}" style="padding:1px 6px;font-size:10.5px">${statusFr(a.status)}</span></td>
          </tr>`
      )
      .join("");
    $("rt-alt-comp-body").querySelectorAll("tr.clickable").forEach((tr) => {
      tr.addEventListener("click", () => {
        $("rt-alt").value = tr.dataset.alt;
        computeRoute();
      });
    });

    renderLegSummary("rt-out-summary", "rt-out-title", "rt-out-bytes", r.outbound);
    renderLegSummary("rt-ret-summary", "rt-ret-title", "rt-ret-bytes", r.return);
    renderNavlog("rt-out-navlog", r.outbound.points);
    renderNavlog("rt-ret-navlog", r.return.points);

    if (state.activeTab === "route") {
      renderGramet("gramet-out-canvas", "gramet-out-tooltip", r.outbound);
      renderGramet("gramet-ret-canvas", "gramet-ret-tooltip", r.return);
    }

    $("rt-alts-body").innerHTML = (r.outbound.alternates || [])
      .map(
        (a) => `
          <tr class="clickable" data-icao="${escapeHtml(a.ident)}">
            <td class="mono"><strong>${escapeHtml(a.ident)}</strong></td>
            <td>${escapeHtml(a.name)}</td>
            <td class="mono">${a.along_track_nm} NM</td>
            <td class="mono">${a.xtrack_nm} NM</td>
            <td class="mono">${a.max_runway_m} m</td>
            <td>${a.has_paved ? "Dure" : "Herbe"}</td>
          </tr>`
      )
      .join("");
    $("rt-alts-body").querySelectorAll("tr.clickable").forEach((tr) => {
      tr.addEventListener("click", () => {
        switchTab("terrain");
        loadAirport(tr.dataset.icao);
      });
    });
  }

  function renderGramet(canvasId, tooltipId, leg) {
    const canvas = $(canvasId);
    const tooltip = $(tooltipId);
    const pts = leg.points;
    if (!pts || !pts.length) return;
    const { ctx, w, h } = setupHiDpiCanvas(canvas, 320);

    const pad = { l: 64, r: 20, t: 22, b: 48 };
    const pw = w - pad.l - pad.r;
    const ph = h - pad.t - pad.b;
    const maxAltFt = Math.max(12000, leg.cruise_alt_ft + 3000, leg.max_terrain_ft + 4000);
    const n = pts.length;
    const xOf = (i) => pad.l + (i / Math.max(1, n - 1)) * pw;
    const yOf = (ft) => pad.t + ph * (1 - Math.max(0, Math.min(maxAltFt, ft)) / maxAltFt);

    const isNight = state.theme === "night";
    const fg = getCss("--canvas-text");
    const grid = getCss("--canvas-grid");

    ctx.fillStyle = isNight ? "#0d1016" : "#e0f2fe";
    ctx.fillRect(pad.l, pad.t, pw, ph);

    for (let i = 0; i < n; i++) {
      if (pts[i].is_aero_night) {
        const bw = pw / n + 1;
        ctx.fillStyle = "rgba(15,23,42,0.22)";
        ctx.fillRect(xOf(i) - bw / 2, pad.t, bw, ph);
      }
    }

    for (let i = 0; i < n; i++) {
      const p = pts[i];
      const bw = Math.max(6, pw / n + 1);
      const lvs = p.levels || [];
      for (let li = 0; li < lvs.length; li++) {
        const lv = lvs[li];
        if (lv.cc_pct === null || lv.cc_pct < 12) continue;
        const low = li === 0 ? p.orog_ft : (lvs[li - 1].alt_amsl_ft + lv.alt_amsl_ft) / 2;
        const high = li === lvs.length - 1 ? Math.min(maxAltFt, lv.alt_amsl_ft + 2500) : (lv.alt_amsl_ft + lvs[li + 1].alt_amsl_ft) / 2;
        const a = Math.min(0.9, (lv.cc_pct / 100) * 0.85);
        ctx.fillStyle = isNight ? `rgba(180,140,140,${a * 0.7})` : `rgba(51,65,85,${a})`;
        ctx.fillRect(xOf(i) - bw / 2, yOf(high), bw, Math.max(2, yOf(low) - yOf(high)));
      }
      if (p.icing_sev >= 1 && p.icing_base_amsl_ft !== null && p.icing_top_amsl_ft !== null) {
        ctx.fillStyle = "rgba(56,189,248,0.42)";
        ctx.fillRect(xOf(i) - bw / 2, yOf(p.icing_top_amsl_ft), bw, Math.max(3, yOf(p.icing_base_amsl_ft) - yOf(p.icing_top_amsl_ft)));
      }
      if (p.ceiling_high_amsl_ft !== null) {
        ctx.fillStyle = "rgba(245,158,11,0.38)";
        ctx.fillRect(xOf(i) - bw / 2, yOf(p.ceiling_high_amsl_ft), bw, Math.max(2, yOf(p.ceiling_low_amsl_ft ?? p.orog_ft) - yOf(p.ceiling_high_amsl_ft)));
      }
    }

    ctx.beginPath();
    ctx.moveTo(xOf(0), yOf(0));
    for (let i = 0; i < n; i++) ctx.lineTo(xOf(i), yOf(pts[i].orog_ft));
    ctx.lineTo(xOf(n - 1), yOf(0));
    ctx.closePath();
    ctx.fillStyle = isNight ? "#2a1f1b" : "#785a3d";
    ctx.fill();
    ctx.strokeStyle = isNight ? "#5b3b2e" : "#4a3522";
    ctx.lineWidth = 1.5;
    ctx.stroke();

    ctx.strokeStyle = "#0ea5e9";
    ctx.lineWidth = 2;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    let started = false;
    for (let i = 0; i < n; i++) {
      if (pts[i].iso0_ft === null) { started = false; continue; }
      if (!started) { ctx.moveTo(xOf(i), yOf(pts[i].iso0_ft)); started = true; }
      else ctx.lineTo(xOf(i), yOf(pts[i].iso0_ft));
    }
    ctx.stroke();
    ctx.setLineDash([]);

    const cy = yOf(leg.cruise_alt_ft);
    ctx.strokeStyle = "#22c55e";
    ctx.lineWidth = 2.2;
    ctx.beginPath();
    ctx.moveTo(pad.l, cy);
    ctx.lineTo(w - pad.r, cy);
    ctx.stroke();
    ctx.fillStyle = isNight ? "#4ade80" : "#15803d";
    ctx.font = "700 10.5px ui-monospace, monospace";
    ctx.textAlign = "left";
    ctx.fillText(`Croisière ${leg.cruise_alt_ft} ft`, pad.l + 6, cy - 8);

    // Compact cruise wind vectors along the line
    const wStep = w < 520 ? 6 : 4;
    for (let i = 0; i < n; i += wStep) {
      const p = pts[i];
      if (p.cruise_wind_dir === null || p.cruise_wind_kt === null) continue;
      const cx = xOf(i);
      const ang = ((p.cruise_wind_dir - 90) * Math.PI) / 180 + Math.PI;
      ctx.strokeStyle = isNight ? "#fca5a5" : "#0f172a";
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(cx + Math.cos(ang) * 14, cy + Math.sin(ang) * 14);
      ctx.stroke();
      ctx.fillStyle = isNight ? "#fca5a5" : "#0f172a";
      ctx.font = "600 9.5px ui-monospace, monospace";
      ctx.textAlign = "center";
      ctx.fillText(`${Math.round(p.cruise_wind_kt)}kt`, cx, cy + 12);
    }

    for (let i = 0; i < n; i++) {
      const p = pts[i];
      if (p.storm_prob_pct >= 20) {
        ctx.fillText("⚡", xOf(i) - 5, pad.t + 14);
      } else if (p.turb_sev >= 2) {
        ctx.fillStyle = "#f59e0b";
        ctx.fillText("∧", xOf(i) - 3, pad.t + 14);
      }
    }

    ctx.strokeStyle = grid;
    ctx.lineWidth = 0.6;
    ctx.fillStyle = fg;
    ctx.font = "10.5px ui-monospace, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    const stepFt = maxAltFt > 14000 ? 3000 : 2000;
    for (let ft = 0; ft <= maxAltFt; ft += stepFt) {
      const y = yOf(ft);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(w - pad.r, y);
      ctx.stroke();
      ctx.fillText(`${ft} ft`, pad.l - 6, y);
    }

    const xStep = w < 520 ? 8 : 4;
    for (let i = 0; i < n; i++) {
      const p = pts[i];
      const bw = pw / n;
      ctx.fillStyle = p.verdict === "GO" ? getCss("--go") : p.verdict === "CAUTION" ? getCss("--caution") : getCss("--nogo");
      ctx.fillRect(xOf(i) - bw / 2, pad.t + ph + 4, bw + 0.5, 6);
      if (i % xStep === 0 || i === n - 1) {
        ctx.fillStyle = fg;
        ctx.textAlign = "center";
        ctx.fillText(`${Math.round(p.dist_nm)} NM`, xOf(i), h - 22);
        ctx.fillStyle = getCss("--muted");
        ctx.fillText(p.valid_hhmm_utc, xOf(i), h - 8);
      }
    }

    bindCanvasScrub(
      canvas,
      (pos) => {
        const idx = Math.max(0, Math.min(n - 1, Math.round(((pos.x - pad.l) / pw) * (n - 1))));
        const p = pts[idx];
        tooltip.innerHTML =
          `<strong>${p.dist_nm} NM · ${p.valid_hhmm_utc}</strong> (${statusFr(p.verdict)})<br>` +
          `Relief : ${p.orog_ft} ft · QNH : ${p.qnh_hpa ?? "—"} hPa<br>` +
          `Plafond AGL: ${p.ceiling_high_ft !== null ? (p.ceiling_low_ft ?? 0) + "–" + p.ceiling_high_ft + " ft" : ">10000 ft"}<br>` +
          `Vent cr.: ${fmtDir(p.cruise_wind_dir)}/${fmtNum(p.cruise_wind_kt, 0)}kt (GS ${p.gs_kt}kt, dér. ${fmtSigned(p.wca_deg, 0, "°")})<br>` +
          `Iso 0°C : ${p.iso0_ft ?? "—"} ft · Giv.: ${p.icing_sev}/3 · Turb.: ${p.turb_sev}/3`;
        tooltip.style.left = `${Math.min(Math.max(8, pos.width - 255), Math.max(8, pos.x + 12))}px`;
        tooltip.style.top = `10px`;
        tooltip.classList.remove("hidden");
      },
      () => tooltip.classList.add("hidden")
    );
  }

  // ============================================================================
  // NIVEAU 3 : ANALYSE DÉTAILLÉE (remplace la Carte)
  // ============================================================================

  function renderDetails() {
    const d = state.briefing;
    if (!d) return;
    const h = d.hourly[state.hourIdx] || d.hourly[0];
    if (!h) return;

    const rTs = d.model && d.model.run_utc ? Math.floor(Date.parse(d.model.run_utc) / 1000) : NaN;
    const rLbl = !Number.isNaN(rTs) ? fmtUtcHhmmForTz(d.model.run_utc.slice(11, 16) + "Z", rTs) : (d.model.run_utc || "");
    $("det-airport-title").textContent = `${d.airport.ident} · ${d.airport.name}`;
    $("det-subtitle").textContent = `${fmtSlotTime(h, { withTz: true })} · Run ${rLbl}`;
    if ($("det-hour-select")) $("det-hour-select").value = String(state.hourIdx);
    if ($("det-step-lbl")) $("det-step-lbl").textContent = fmtSlotTime(h);

    const detRibbon = $("det-timeline-ribbon");
    if (detRibbon) {
      const prevScroll = detRibbon.scrollLeft;
      detRibbon.innerHTML = buildTimelineRibbonHtml(d.hourly, state.hourIdx);
      detRibbon.scrollLeft = prevScroll;
      detRibbon.querySelectorAll(".tl-cell").forEach((btn) => {
        btn.addEventListener("click", () => setSelectedHour(Number(btn.dataset.idx)));
      });
    }

    renderModelVsMetar(d);
    renderSoundingTableAndInversions(d, h);
    renderCloudsConvection(d, h);
    renderRunwaysPerfAndEphemeris(d, h);
    renderTable48(d);
    renderTechAndSera(d);

    if (state.activeTab === "details") {
      renderSoundingCanvas();
      renderCarbCanvas();
    }
  }

  function renderModelVsMetar(d) {
    const mvm = d.model_vs_metar;
    const badge = $("mvm-badge");
    if (!mvm) {
      badge.className = "badge badge-neutral";
      badge.textContent = "INDISPONIBLE";
      $("mvm-content").innerHTML = '<div class="obs-empty">Aucun METAR à comparer dans un rayon de 120 NM.</div>';
      return;
    }
    const bCls = mvm.verdict === "COHERENT" ? "badge-ok" : mvm.verdict === "MODERATE" ? "badge-warn" : "badge-bad";
    badge.className = `badge ${bCls}`;
    badge.textContent = mvm.verdict === "COHERENT" ? "COHÉRENT" : mvm.verdict === "MODERATE" ? "ÉCART MODÉRÉ" : "DIVERGENCE";

    const srcTxt = mvm.is_direct
      ? `METAR direct <strong>${escapeHtml(mvm.icao)}</strong> (${fmtAge(mvm.obs_age_min)})`
      : `METAR voisin <strong>${escapeHtml(mvm.icao)}</strong> à ${mvm.dist_nm} NM (${fmtAge(mvm.obs_age_min)})`;
    const mvmTime = fmtUtcHhmmForTz(mvm.model_hhmm_utc);

    $("mvm-content").innerHTML = `
      <div style="font-size:12px;margin-bottom:8px">
        ${srcTxt} vs AROME <strong>${escapeHtml(mvmTime)}</strong>.
        <span class="muted"> ${escapeHtml(mvm.verdict_label)}</span>
      </div>
      <table class="data-table mvm-table mono">
        <thead><tr><th>Param.</th><th>Obs.</th><th>AROME</th><th>Écart</th></tr></thead>
        <tbody>
          ${mvm.rows.map((r) => {
            const stCls = r.status === "ok" ? "flag-ok" : r.status === "warn" ? "flag-warn" : r.status === "bad" ? "flag-bad" : "";
            const dTxt = r.delta !== null && r.delta !== undefined ? `${r.delta > 0 ? "+" : ""}${r.delta} ${r.unit}` : "—";
            const badgeHtml = stCls
              ? `<span class="kpi-flag ${stCls}">${escapeHtml(dTxt)}</span>`
              : escapeHtml(dTxt);
            return `
              <tr>
                <td><strong>${escapeHtml(r.label)}</strong></td>
                <td>${escapeHtml(r.obs ?? "—")}${r.obs !== null && typeof r.obs === "number" ? " " + r.unit : ""}</td>
                <td>${escapeHtml(r.model ?? "—")}${r.model !== null && typeof r.model === "number" ? " " + r.unit : ""}</td>
                <td><span class="mvm-delta-cell">${badgeHtml}</span></td>
              </tr>`;
          }).join("")}
        </tbody>
      </table>`;
  }

  function renderSoundingTableAndInversions(d, h) {
    const diag = (d.profiles_diag || [])[state.hourIdx] || { levels: [], inversions: [] };
    const invs = diag.inversions || [];
    const pills = [];
    if (invs.length) {
      for (const iv of invs) {
        pills.push(`<span class="kpi-flag flag-warn">🌡 Inversion ${iv.base_agl_ft}–${iv.top_agl_ft} ft AGL (${fmtSigned(iv.delta_t_c, 1, "°C")})</span>`);
      }
    } else {
      pills.push('<span class="kpi-flag flag-ok">Aucune inversion thermique détectée sur les 15 niveaux</span>');
    }
    if (diag.max_wind) {
      pills.push(`<span class="badge badge-neutral mono">Vent max : ${diag.max_wind.wind_kt} kt (${fmtDir(diag.max_wind.wind_dir_mag)}M) à ${escapeHtml(diag.max_wind.label)}</span>`);
    }
    if (diag.max_tke) {
      pills.push(`<span class="badge badge-neutral mono">TKE max : ${diag.max_tke.tke_m2s2.toFixed(2)} m²/s² à ${escapeHtml(diag.max_tke.label)}</span>`);
    }
    $("inversions-box").innerHTML = pills.join("");

    $("det-prof-tbody").innerHTML = (diag.levels || [])
      .slice()
      .sort((a, b) => (b.alt_agl_ft || 0) - (a.alt_agl_ft || 0))
      .map((lv) => {
        const wStr = lv.wind_kt !== null ? `${fmtDir(lv.wind_dir_true)} / ${fmtDir(lv.wind_dir_mag)}M · ${Math.round(lv.wind_kt)}kt` : "—";
        const iceTxt = lv.icing_level_sev > 0 ? `<span class="kpi-flag ${lv.icing_level_sev >= 2 ? "flag-bad" : "flag-warn"}">${lv.icing_level_sev}/3</span>` : "0";
        return `
          <tr class="${lv.is_inversion ? "row-inv" : ""}">
            <td><strong>${escapeHtml(lv.label)}</strong></td>
            <td>${lv.alt_agl_m} m / ${lv.alt_agl_ft} ft</td>
            <td>${lv.alt_amsl_ft} ft</td>
            <td>${wStr}</td>
            <td>${fmtNum(lv.t_c, 1)}° / ${fmtNum(lv.td_c, 1)}°</td>
            <td>${fmtNum(lv.spread_c, 1)}°</td>
            <td>${fmtSigned(lv.lapse_rate_c_per_1000ft, 1)}°/1k</td>
            <td>${lv.rh_pct ?? "—"}%</td>
            <td>${lv.cc_pct ?? "—"}% (${lv.cloud_octas ?? "—"}/8)</td>
            <td>${lv.clwc_gkg !== null ? lv.clwc_gkg.toFixed(3) : "—"}</td>
            <td>${lv.tke_m2s2 !== null ? lv.tke_m2s2.toFixed(2) : "—"}</td>
            <td>${(lv.rain_mr_gkg || 0).toFixed(2)} / ${(lv.snow_mr_gkg || 0).toFixed(2)}</td>
            <td>${iceTxt}</td>
          </tr>`;
      })
      .join("");
  }

  function renderSoundingCanvas() {
    const d = state.briefing;
    if (!d) return;
    const h = d.hourly[state.hourIdx];
    const diag = (d.profiles_diag || [])[state.hourIdx] || { levels: [], inversions: [] };
    const lvs = [...(diag.levels || [])].sort((a, b) => a.alt_agl_ft - b.alt_agl_ft);
    if (!lvs.length) return;

    const canvas = $("sounding-canvas");
    const tooltip = $("sounding-tooltip");
    const { ctx, w, h: ch } = setupHiDpiCanvas(canvas, 330);

    const pad = { l: 64, r: 74, t: 22, b: 36 };
    const pw = w - pad.l - pad.r;
    const ph = ch - pad.t - pad.b;
    const maxAltFt = Math.max(12000, ...lvs.map((l) => l.alt_agl_ft));
    const temps = [];
    for (const l of lvs) {
      if (l.t_c !== null) temps.push(l.t_c);
      if (l.td_c !== null) temps.push(l.td_c);
    }
    const minT = Math.floor((Math.min(-15, ...temps) - 2) / 5) * 5;
    const maxT = Math.ceil((Math.max(20, ...temps) + 2) / 5) * 5;
    const xOf = (t) => pad.l + ((t - minT) / Math.max(10, maxT - minT)) * pw;
    const yOf = (ft) => pad.t + ph * (1 - Math.max(0, Math.min(maxAltFt, ft)) / maxAltFt);

    const fg = getCss("--canvas-text");
    const grid = getCss("--canvas-grid");
    const isNight = state.theme === "night";

    // Inversion horizontal bands with subtle borders + ΔT label
    for (const iv of diag.inversions || []) {
      const yTop = yOf(iv.top_agl_ft);
      const yBot = yOf(iv.base_agl_ft);
      const bandH = Math.max(4, yBot - yTop);
      ctx.fillStyle = isNight ? "rgba(249,115,22,0.22)" : "rgba(249,115,22,0.16)";
      ctx.fillRect(pad.l, yTop, pw, bandH);
      ctx.strokeStyle = "rgba(249,115,22,0.55)";
      ctx.lineWidth = 0.8;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(pad.l, yTop); ctx.lineTo(pad.l + pw, yTop);
      ctx.moveTo(pad.l, yBot); ctx.lineTo(pad.l + pw, yBot);
      ctx.stroke();
      ctx.setLineDash([]);
      if (bandH >= 14 && iv.delta_t_c != null) {
        ctx.fillStyle = isNight ? "#FDBA74" : "#C2410C";
        ctx.font = "700 8.5px ui-monospace, monospace";
        ctx.textAlign = "right";
        ctx.textBaseline = "top";
        ctx.fillText(`Inv +${Number(iv.delta_t_c).toFixed(1)}°`, pad.l + pw - 4, yTop + 3);
      }
    }

    // Cloud cover & SLW icing horizontal bars (high-contrast on both dark and light themes)
    for (let i = 0; i < lvs.length; i++) {
      const lv = lvs[i];
      if (!lv.cc_pct || lv.cc_pct < 8) continue;
      const bw = Math.max(8, (lv.cc_pct / 100) * pw * 0.45);
      const y = yOf(lv.alt_agl_ft);
      const isIce = lv.icing_level_sev >= 1;
      ctx.fillStyle = isIce
        ? (isNight ? "rgba(56,189,248,0.46)" : "rgba(14,165,233,0.34)")
        : (isNight ? "rgba(148,163,184,0.38)" : "rgba(100,116,139,0.28)");
      ctx.fillRect(pad.l, y - 6, bw, 12);
      if (isIce) {
        ctx.strokeStyle = "#38BDF8";
        ctx.lineWidth = 1;
        ctx.strokeRect(pad.l, y - 6, bw, 12);
      }
    }

    // Grid
    ctx.strokeStyle = grid;
    ctx.lineWidth = 0.6;
    ctx.fillStyle = fg;
    ctx.font = "10.5px ui-monospace, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    const stepFt = maxAltFt > 15000 ? 4000 : 2000;
    for (let ft = 0; ft <= maxAltFt; ft += stepFt) {
      const y = yOf(ft);
      ctx.beginPath();
      ctx.moveTo(pad.l, y);
      ctx.lineTo(pad.l + pw, y);
      ctx.stroke();
      ctx.fillText(`${ft} ft`, pad.l - 6, y);
    }
    ctx.textAlign = "center";
    for (let t = minT; t <= maxT; t += 10) {
      const x = xOf(t);
      ctx.beginPath();
      ctx.moveTo(x, pad.t);
      ctx.lineTo(x, pad.t + ph);
      ctx.stroke();
      ctx.fillText(`${t}°`, x, ch - 14);
    }

    // 0°C vertical isotherm + top label
    if (0 >= minT && 0 <= maxT) {
      const x0 = xOf(0);
      ctx.strokeStyle = "#0ea5e9";
      ctx.lineWidth = 1.6;
      ctx.setLineDash([5, 4]);
      ctx.beginPath();
      ctx.moveTo(x0, pad.t);
      ctx.lineTo(x0, pad.t + ph);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#38bdf8";
      ctx.font = "700 9px ui-monospace, monospace";
      ctx.textAlign = "center";
      ctx.textBaseline = "bottom";
      ctx.fillText("0°C", x0, pad.t - 3);
    }

    // BLH & LCL horizontal reference lines + non-overlapping labels
    const refLabels = [];
    if (h.blh_ft) {
      const yB = yOf(h.blh_ft);
      ctx.strokeStyle = "#a855f7";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([4, 4]);
      ctx.beginPath();
      ctx.moveTo(pad.l, yB);
      ctx.lineTo(pad.l + pw, yB);
      ctx.stroke();
      ctx.setLineDash([]);
      refLabels.push({ y: yB, text: `BLH ${h.blh_ft}`, color: isNight ? "#c084fc" : "#7e22ce" });
    }
    if (h.lcl_ft !== null && h.lcl_ft !== undefined && h.lcl_ft <= maxAltFt) {
      const yL = yOf(h.lcl_ft);
      ctx.strokeStyle = "#d97706";
      ctx.lineWidth = 1.2;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(pad.l, yL);
      ctx.lineTo(pad.l + pw, yL);
      ctx.stroke();
      ctx.setLineDash([]);
      refLabels.push({ y: yL, text: `LCL ${h.lcl_ft}`, color: isNight ? "#fbbf24" : "#b45309" });
    }
    // Place BLH/LCL labels neatly on the right inside the plot without overlapping
    refLabels.sort((a, b) => a.y - b.y);
    let lastRefY = -Infinity;
    ctx.font = "700 9px ui-monospace, monospace";
    ctx.textAlign = "right";
    ctx.textBaseline = "bottom";
    for (const rl of refLabels) {
      let ly = rl.y - 3;
      if (Math.abs(ly - lastRefY) < 11) {
        ly = Math.min(pad.t + ph - 2, rl.y + 10);
        ctx.textBaseline = "top";
      } else {
        ctx.textBaseline = "bottom";
      }
      ctx.fillStyle = rl.color;
      ctx.fillText(rl.text, pad.l + pw - 4, ly);
      lastRefY = ly;
    }

    // Td(z) curve (green)
    ctx.strokeStyle = "#16a34a";
    ctx.lineWidth = 2.2;
    ctx.beginPath();
    let st = false;
    for (const lv of lvs) {
      if (lv.td_c === null) continue;
      if (!st) { ctx.moveTo(xOf(lv.td_c), yOf(lv.alt_agl_ft)); st = true; }
      else ctx.lineTo(xOf(lv.td_c), yOf(lv.alt_agl_ft));
    }
    ctx.stroke();

    // T(z) curve (red)
    ctx.strokeStyle = "#dc2626";
    ctx.lineWidth = 2.4;
    ctx.beginPath();
    st = false;
    for (const lv of lvs) {
      if (lv.t_c === null) continue;
      if (!st) { ctx.moveTo(xOf(lv.t_c), yOf(lv.alt_agl_ft)); st = true; }
      else ctx.lineTo(xOf(lv.t_c), yOf(lv.alt_agl_ft));
    }
    ctx.stroke();

    // Wind column on right margin (de-overlapped >= 16px apart)
    ctx.fillStyle = fg;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.font = "600 9.5px ui-monospace, monospace";
    let lastLabelY = -Infinity;
    for (let i = 0; i < lvs.length; i++) {
      const lv = lvs[i];
      if (lv.wind_kt === null) continue;
      const y = yOf(lv.alt_agl_ft);
      const isEdge = i === 0 || i === lvs.length - 1;
      if (!isEdge && Math.abs(y - lastLabelY) < 16) continue;
      ctx.fillText(`${fmtDir(lv.wind_dir_mag)} ${Math.round(lv.wind_kt)}kt`, pad.l + pw + 6, y);
      lastLabelY = y;
    }

    bindCanvasScrub(
      canvas,
      (pos) => {
        const ftHover = ((pad.t + ph - pos.y) / ph) * maxAltFt;
        const lv = lvs.reduce((best, cur) => (Math.abs(cur.alt_agl_ft - ftHover) < Math.abs(best.alt_agl_ft - ftHover) ? cur : best), lvs[0]);
        tooltip.innerHTML =
          `<strong>${escapeHtml(lv.label)}</strong> (${lv.alt_amsl_ft} ft AMSL)<br>` +
          `T / Td : ${fmtNum(lv.t_c, 1)}° / ${fmtNum(lv.td_c, 1)}° (Δ ${fmtNum(lv.spread_c, 1)}°)<br>` +
          `Vent : ${fmtDir(lv.wind_dir_mag)}M / ${fmtNum(lv.wind_kt, 0)} kt<br>` +
          `CC : ${lv.cc_pct ?? "—"}% · CLWC : ${(lv.clwc_gkg || 0).toFixed(3)} g/kg<br>` +
          `TKE : ${(lv.tke_m2s2 || 0).toFixed(2)} · Giv. : ${lv.icing_level_sev}/3`;
        tooltip.style.left = `${Math.min(Math.max(8, pos.width - 245), Math.max(8, pos.x + 12))}px`;
        tooltip.style.top = `10px`;
        tooltip.classList.remove("hidden");
      },
      () => tooltip.classList.add("hidden")
    );
  }

  function renderCloudsConvection(d, h) {
    const cd = h.ceiling_detail || {};
    const flagsHtml = (cd.flags_explained || []).length
      ? cd.flags_explained.map((f) => `<div class="obs-kv"><div class="k">⚠ ${escapeHtml(f.label)}</div><div class="v" style="font-weight:400">${escapeHtml(f.detail)}</div></div>`).join("")
      : '<div class="kpi-flag flag-ok">Aucun indicateur d’incertitude particulier sur le plafond.</div>';

    $("det-clouds-content").innerHTML = `
      <div class="obs-decoded-grid">
        <div class="obs-kv"><div class="k">Fourchette BKN/OVC</div><div class="v mono">${fmtCeilingBracket(h)} AGL</div></div>
        <div class="obs-kv"><div class="k">Équivalent AMSL</div><div class="v mono">${cd.has_ceiling ? `${cd.low_amsl_ft}–${cd.high_amsl_ft} ft` : "—"}</div></div>
        <div class="obs-kv"><div class="k">Sommet / Épaisseur</div><div class="v mono">${cd.top_agl_ft ? `${cd.top_agl_ft} ft AGL (~${cd.thickness_ft} ft)` : "—"}</div></div>
        <div class="obs-kv"><div class="k">On-Top</div><div class="v">${cd.on_top_possible ? "✓ Envisageable" : "Non / Incertain"}</div></div>
        <div class="obs-kv"><div class="k">Base SCT sous plafond</div><div class="v mono">${h.sct_base_ft ? h.sct_base_ft + " ft AGL" : "—"}</div></div>
        <div class="obs-kv"><div class="k">2ᵉ couche après trouée</div><div class="v mono">${h.layer2_base_ft ? `${h.layer2_base_ft} ft (${h.layer2_octas ?? "?"}/8)` : "Aucune"}</div></div>
        <div class="obs-kv"><div class="k">Base cumulus (LCL)</div><div class="v mono">${h.lcl_ft !== null ? `~${h.lcl_ft} ft AGL` : "—"}</div></div>
        <div class="obs-kv"><div class="k">Couche limite (BLH)</div><div class="v mono">${h.blh_ft ? h.blh_ft + " ft AGL" : "—"}</div></div>
        <div class="obs-kv"><div class="k">CAPE / Prob. orage</div><div class="v mono">${h.cape_jkg ?? 0} J/kg · ${h.storm_prob_pct ?? 0} %</div></div>
      </div>
      <div style="font-size:12px;margin:6px 0" class="muted"><strong>Analyse On-Top :</strong> ${escapeHtml(cd.on_top_reason || "—")}</div>
      <div class="cc-bars">
        ${[["Bas (LCC)", h.lcc_pct], ["Moyens (MCC)", h.mcc_pct], ["Hauts (HCC)", h.hcc_pct]].map(([lbl, pct]) => `
          <div class="cc-bar-item">
            <div style="display:flex;justify-content:space-between"><span>${lbl}</span><strong class="mono">${pct ?? 0}%</strong></div>
            <div class="cc-bar-track"><div class="cc-bar-fill" style="width:${Math.max(0, Math.min(100, pct ?? 0))}%"></div></div>
          </div>`).join("")}
      </div>
      <div style="display:flex;flex-direction:column;gap:6px">${flagsHtml}</div>`;
  }

  function renderCarbCanvas() {
    const d = state.briefing;
    if (!d || !d.hourly.length) return;
    const canvas = $("carb-canvas");
    const { ctx, w, h: ch } = setupHiDpiCanvas(canvas, 295);
    const pad = { l: 50, r: 16, t: 22, b: 44 };
    const pw = w - pad.l - pad.r;
    const ph = ch - pad.t - pad.b;

    const minT = -12, maxT = 32;
    const minTd = -18, maxTd = 26;
    const xOf = (t) => pad.l + ((t - minT) / (maxT - minT)) * pw;
    const yOf = (td) => pad.t + ph * (1 - (td - minTd) / (maxTd - minTd));
    const fg = getCss("--canvas-text");
    const grid = getCss("--canvas-grid");
    const isNight = state.theme === "night";

    // Helper: draw clean band clipped below Td = T (physical saturation limit)
    const drawBand = (t0, t1, maxSpread, color, strokeCol) => {
      ctx.beginPath();
      ctx.moveTo(xOf(t0), yOf(Math.max(minTd, Math.min(maxTd, t0))));
      ctx.lineTo(xOf(t1), yOf(Math.max(minTd, Math.min(maxTd, t1))));
      ctx.lineTo(xOf(t1), yOf(Math.max(minTd, Math.min(maxTd, t1 - maxSpread))));
      ctx.lineTo(xOf(t0), yOf(Math.max(minTd, Math.min(maxTd, t0 - maxSpread))));
      ctx.closePath();
      ctx.fillStyle = color;
      ctx.fill();
      if (strokeCol) {
        ctx.strokeStyle = strokeCol;
        ctx.lineWidth = 0.8;
        ctx.stroke();
      }
    };

    // Draw non-overlapping look (outer yellow, then orange, then red)
    drawBand(-5, 30, 14, isNight ? "rgba(234,179,8,0.22)" : "rgba(234,179,8,0.26)", "rgba(234,179,8,0.45)");
    drawBand(-8, 26, 6.5, isNight ? "rgba(249,115,22,0.34)" : "rgba(249,115,22,0.36)", "rgba(249,115,22,0.55)");
    drawBand(-5, 22, 3.0, isNight ? "rgba(220,38,38,0.58)" : "rgba(220,38,38,0.52)", "rgba(220,38,38,0.8)");

    // Grid
    ctx.strokeStyle = grid;
    ctx.lineWidth = 0.6;
    ctx.fillStyle = fg;
    ctx.font = "10px ui-monospace, monospace";
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (let t = -10; t <= 30; t += 10) {
      ctx.beginPath(); ctx.moveTo(xOf(t), pad.t); ctx.lineTo(xOf(t), pad.t + ph); ctx.stroke();
      ctx.fillText(`${t}°`, xOf(t), pad.t + ph + 5);
    }
    ctx.textAlign = "right";
    ctx.textBaseline = "middle";
    for (let td = -15; td <= 25; td += 10) {
      ctx.beginPath(); ctx.moveTo(pad.l, yOf(td)); ctx.lineTo(pad.l + pw, yOf(td)); ctx.stroke();
      ctx.fillText(`${td}°`, pad.l - 6, yOf(td));
    }

    // Saturation diagonal Td = T (100% humidity)
    ctx.strokeStyle = isNight ? "rgba(226,232,240,0.45)" : "rgba(15,23,42,0.35)";
    ctx.lineWidth = 1.2;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(xOf(minT), yOf(minT));
    ctx.lineTo(xOf(maxTd), yOf(maxTd));
    ctx.stroke();
    ctx.setLineDash([]);

    // Label: "Td = T (air saturé, 100 %)"
    ctx.save();
    ctx.translate(xOf(0.5), yOf(2.4));
    const slopeAngle = Math.atan2(yOf(20) - yOf(0), xOf(20) - xOf(0));
    ctx.rotate(slopeAngle);
    ctx.fillStyle = isNight ? "rgba(226,232,240,0.72)" : "rgba(15,23,42,0.62)";
    ctx.font = "600 9px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "bottom";
    ctx.fillText("Air saturé (Td = T · 100 %)", 0, -2);
    ctx.restore();

    // Direct rotated zone labels inside the bands (so no guessing!)
    ctx.save();
    ctx.translate(xOf(15), yOf(5.5));
    ctx.rotate(slopeAngle);
    ctx.fillStyle = isNight ? "#FDE047" : "#854D0E";
    ctx.font = "700 9px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("LÉGER (gaz réduits)", 0, 0);
    ctx.restore();

    ctx.save();
    ctx.translate(xOf(19), yOf(14.5));
    ctx.rotate(slopeAngle);
    ctx.fillStyle = isNight ? "#FDBA74" : "#9A3412";
    ctx.font = "700 9px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("MODÉRÉ", 0, 0);
    ctx.restore();

    ctx.save();
    ctx.translate(xOf(17.5), yOf(16.0));
    ctx.rotate(slopeAngle);
    ctx.fillStyle = "#FFFFFF";
    ctx.font = "800 9px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("SÉVÈRE", 0, 0);
    ctx.restore();

    // Axis titles (critical for instant comprehension!)
    ctx.fillStyle = fg;
    ctx.font = "700 10.5px sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "bottom";
    ctx.fillText("Température de l’air T (°C)  →", pad.l + pw / 2, ch - 4);

    ctx.save();
    ctx.translate(13, pad.t + ph / 2);
    ctx.rotate(-Math.PI / 2);
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText("Point de rosée Td (°C)  →", 0, 0);
    ctx.restore();

    // Top helper hint (shortened on narrow mobile screens to stay inside plot)
    ctx.fillStyle = isNight ? "rgba(226,232,240,0.68)" : "rgba(15,23,42,0.58)";
    ctx.font = "600 9px sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.fillText(w < 380 ? "Proche de Td=T → air plus humide" : "Plus on se rapproche de la diagonale Td=T, plus l’air est humide", pad.l, 5);

    // 48h trajectory
    ctx.strokeStyle = "#38bdf8";
    ctx.lineWidth = 2;
    ctx.beginPath();
    let started = false;
    for (const st of d.hourly) {
      if (st.t2m_c === null || st.td2m_c === null) continue;
      const x = xOf(Math.max(minT, Math.min(maxT, st.t2m_c)));
      const y = yOf(Math.max(minTd, Math.min(maxTd, st.td2m_c)));
      if (!started) { ctx.moveTo(x, y); started = true; } else ctx.lineTo(x, y);
    }
    ctx.stroke();

    // Selected hour crosshair + high-contrast marker (white ring, dark center)
    const cur = d.hourly[state.hourIdx];
    if (cur && cur.t2m_c !== null && cur.td2m_c !== null) {
      const sx = xOf(Math.max(minT, Math.min(maxT, cur.t2m_c)));
      const sy = yOf(Math.max(minTd, Math.min(maxTd, cur.td2m_c)));
      ctx.strokeStyle = isNight ? "rgba(255,255,255,0.55)" : "rgba(15,23,42,0.45)";
      ctx.lineWidth = 1;
      ctx.setLineDash([3, 3]);
      ctx.beginPath();
      ctx.moveTo(sx, sy); ctx.lineTo(sx, pad.t + ph);
      ctx.moveTo(sx, sy); ctx.lineTo(pad.l, sy);
      ctx.stroke();
      ctx.setLineDash([]);

      ctx.fillStyle = "#0f172a";
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 2.6;
      ctx.beginPath();
      ctx.arc(sx, sy, 6, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();

      // Callout pill placed above-left (empty sky area above Td=T diagonal)
      const tag = fmtSlotParts(cur.valid_ts_utc, cur).hhmm;
      ctx.font = "800 9.5px ui-monospace, monospace";
      const tw = ctx.measureText(tag).width + 8;
      const tx = Math.max(pad.l + 2, sx - tw - 8);
      const ty = Math.max(pad.t + 2, sy - 20);
      ctx.fillStyle = isNight ? "rgba(15,23,42,0.92)" : "rgba(255,255,255,0.94)";
      ctx.strokeStyle = isNight ? "#ffffff" : "#0f172a";
      ctx.lineWidth = 1;
      ctx.fillRect(tx, ty, tw, 14);
      ctx.strokeRect(tx, ty, tw, 14);
      ctx.fillStyle = isNight ? "#ffffff" : "#0f172a";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(tag, tx + 4, ty + 7);
    }

    // Observed METAR marker (blue diamond/circle)
    if (d.live.metar && d.live.metar.temp_c !== null && d.live.metar.dewp_c !== null) {
      const mt = d.live.metar.temp_c, mtd = d.live.metar.dewp_c;
      const mx = xOf(Math.max(minT, Math.min(maxT, mt)));
      const my = yOf(Math.max(minTd, Math.min(maxTd, mtd)));
      ctx.fillStyle = "#2563eb";
      ctx.strokeStyle = "#ffffff";
      ctx.lineWidth = 2;
      ctx.beginPath();
      ctx.arc(mx, my, 5.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.stroke();
    }

    // Clear summary + clickable 48h horizontal risk ribbon
    const ci = cur?.carb_icing || {};
    const cCode = Number(ci.code || 0);
    const badgeCls = cCode >= 3 ? "badge-bad" : cCode >= 1 ? "badge-warn" : "badge-ok";
    const ribbonHtml = d.hourly.map((st, idx) => {
      const lv = Number((st.carb_icing && st.carb_icing.code) || 0);
      const pSt = fmtSlotParts(st.valid_ts_utc, st);
      return `<button type="button" class="carb-seg lvl-${Math.min(3, lv)} ${idx === state.hourIdx ? "sel" : ""}" data-idx="${idx}" title="${escapeHtml(pSt.dayLabel)} ${escapeHtml(pSt.hhmm)} : ${escapeHtml(st.carb_icing?.label || "—")}"></button>`;
    }).join("");
    const firstP = fmtSlotParts(d.hourly[0]?.valid_ts_utc, d.hourly[0]);
    const lastSt = d.hourly[d.hourly.length - 1];
    const lastP = fmtSlotParts(lastSt?.valid_ts_utc, lastSt);
    const curP = cur ? fmtSlotParts(cur.valid_ts_utc, cur) : null;

    const leg = $("carb-legend");
    leg.innerHTML = `
      <div class="carb-verdict-row">
        <span class="badge ${badgeCls}">${escapeHtml(ci.label || "—")}</span>
        <span><strong>${curP ? escapeHtml(curP.hhmm) : "—"}</strong> : T ${fmtNum(cur?.t2m_c, 1)}° · Td ${fmtNum(cur?.td2m_c, 1)}° (écart ${fmtNum(cur?.spread_c, 1)}°)</span>
      </div>
      ${ci.detail ? `<div class="muted" style="font-size:11px;margin-top:2px">${escapeHtml(ci.detail)}</div>` : ""}
      <div class="carb-ribbon-wrap">
        <div class="carb-ribbon-lbl"><span>Évolution 48 h (cliquer pour choisir l’heure)</span><span>${escapeHtml(firstP.hhmm)} → ${escapeHtml(lastP.dayLabel)} ${escapeHtml(lastP.hhmm)}</span></div>
        <div class="carb-ribbon">${ribbonHtml}</div>
      </div>
      <div class="carb-legend-pills">
        <span class="legend-item"><span class="swatch sw-c0"></span> Faible</span>
        <span class="legend-item"><span class="swatch sw-c1"></span> Léger</span>
        <span class="legend-item"><span class="swatch sw-c2"></span> Modéré</span>
        <span class="legend-item"><span class="swatch sw-c3"></span> Sévère</span>
        <span class="legend-item"><span class="swatch sw-traj"></span> Trajectoire 48 h</span>
        ${d.live.metar ? `<span class="legend-item"><span class="swatch" style="background:#2563eb"></span> METAR ${escapeHtml(d.live.metar.icao)}</span>` : ""}
      </div>`;
    leg.querySelectorAll(".carb-seg").forEach((b) => {
      b.addEventListener("click", () => setSelectedHour(b.dataset.idx));
    });
  }

  function renderRunwaysPerfAndEphemeris(d, h) {
    const perf = h.perf_estimate || {};
    const da = h.density_alt || {};
    const rwys = d.airport.runways || [];
    const rwyRows = rwys.map((r) => `
      <tr>
        <td class="mono"><strong>${escapeHtml(r.le_ident)}/${escapeHtml(r.he_ident)}</strong></td>
        <td class="mono">${r.length_m ?? "?"} × ${r.width_m ?? "?"} m</td>
        <td>${escapeHtml(r.surface)} ${r.is_grass ? "🌿" : ""}</td>
        <td>${r.lighted ? "Oui 💡" : "Non"}</td>
        <td class="mono">${r.le_hdg_true !== null ? Math.round(r.le_hdg_true) + "°" : "—"}${r.hdg_estimated ? "*" : ""}</td>
      </tr>`).join("");

    const ephRows = (d.ephemeris_days || []).map((e) => `
      <tr>
        <td><strong>${escapeHtml(e.label)}</strong> (${e.date_short})</td>
        <td class="mono">${escapeHtml(fmtUtcHhmmForTz(e.sunrise_utc))} / ${escapeHtml(fmtUtcHhmmForTz(e.sunset_utc))}</td>
        <td class="mono">${escapeHtml(fmtUtcHhmmForTz(e.aero_day_start_utc))} – ${escapeHtml(fmtUtcHhmmForTz(e.aero_night_start_utc))}</td>
      </tr>`).join("");
    const tzHdr = state.tzMode === "utc" ? "UTC" : "heure loc.";

    $("det-runways-perf").innerHTML = `
      <div class="obs-decoded-grid">
        <div class="obs-kv"><div class="k">QNH / QFE est.</div><div class="v mono">${fmtNum(h.qnh_hpa, 1)} / ${fmtNum(h.qfe_hpa, 1)} hPa</div></div>
        <div class="obs-kv"><div class="k">PA / DA (ΔISA)</div><div class="v mono">${da.pressure_alt_ft ?? "—"} / ${da.density_alt_ft ?? "—"} ft (${fmtSigned(da.delta_isa_c, 1, "°")})</div></div>
        <div class="obs-kv"><div class="k">Roulage est.</div><div class="v mono">×${fmtNum(perf.roll_factor, 2)} (${fmtSigned(perf.roll_pct_delta, 0, "%")})</div></div>
        <div class="obs-kv"><div class="k">Vario montée est.</div><div class="v mono">${fmtSigned(perf.climb_pct_delta, 0, "%")}</div></div>
      </div>
      ${(perf.notes || []).map((n) => `<div style="font-size:11.5px;margin:2px 0">• ${escapeHtml(n)}</div>`).join("")}
      <div class="muted" style="font-size:10.5px;margin-bottom:8px">${escapeHtml(perf.disclaimer || "")}</div>
      <div class="table-scroll" style="max-height:150px">
        <table class="data-table"><thead><tr><th>Piste</th><th>Dim.</th><th>Surface</th><th>Balisage</th><th>QFU V</th></tr></thead><tbody>${rwyRows || '<tr><td colspan="5">Aucune piste renseignée</td></tr>'}</tbody></table>
      </div>
      <div class="obs-subhead"><span>Éphémérides aéro (${tzHdr}, marge ±30 min)</span></div>
      <div class="table-scroll" style="max-height:140px">
        <table class="data-table"><thead><tr><th>Jour</th><th>Lever / Coucher</th><th>Jour aéro</th></tr></thead><tbody>${ephRows}</tbody></table>
      </div>`;
  }

  function renderTable48(d) {
    const f = state.t48Filter;
    const hdr = $("table48-tz-hdr");
    if (hdr) hdr.textContent = state.tzMode === "utc" ? "Heure UTC" : "Heure loc.";
    const rows = d.hourly
      .map((st, i) => ({ st, i }))
      .filter(({ st }) => {
        if (f === "day") return !st.is_aero_night;
        if (f === "alerts") return st.verdict !== "GO";
        return true;
      });
    $("table48-tbody").innerHTML = rows
      .map(({ st, i }) => {
        const pSt = fmtSlotParts(st.valid_ts_utc, st);
        const ceilCell = st.ceiling_high_ft !== null && st.ceiling_high_ft !== undefined
          ? `${round50(st.ceiling_low_ft ?? 0)}–${round50(st.ceiling_high_ft)}`
          : ">10k";
        return `
        <tr class="clickable ${i === state.hourIdx ? "row-selected" : ""}" data-idx="${i}">
          <td><strong>${escapeHtml(pSt.dayName)} ${escapeHtml(pSt.dateShort)} ${escapeHtml(pSt.hhmm)}</strong>${st.is_aero_night ? " ☾" : ""}</td>
          <td><span class="reason-pill reason-${st.verdict}" style="padding:1px 6px;font-size:10px">${statusFr(st.verdict)}</span></td>
          <td>${ceilCell}</td>
          <td>${st.layer2_base_ft ? `${round50(st.layer2_base_ft)}ft` : "—"}</td>
          <td>${st.lcc_pct ?? "-"}/${st.mcc_pct ?? "-"}/${st.hcc_pct ?? "-"}</td>
          <td>${fmtVis(st.vis_est_m)}</td>
          <td>${fmtDir(st.wind_dir_true)}/${fmtNum(st.wind_kt, 0)}G${fmtNum(st.gust_kt, 0)}</td>
          <td>${fmtDir(st.wind_500m_dir_true)}/${fmtNum(st.wind_500m_kt, 0)}</td>
          <td>${st.shear_sev}/3</td>
          <td>${fmtNum(st.t2m_c, 0)}°/${fmtNum(st.td2m_c, 0)}°</td>
          <td>${fmtNum(st.qnh_hpa, 0)}/${fmtNum(st.qfe_hpa, 0)}</td>
          <td>${st.density_alt?.density_alt_ft ?? "—"}</td>
          <td>${fmtNum(st.precip_mmh, 1)}/${fmtNum(st.snow_mmh, 1)}/${fmtNum(st.graupel_mmh, 1)}</td>
          <td>${st.storm_prob_pct ?? 0}%</td>
          <td>${st.iso0_ft ?? "Sol"}</td>
          <td>${st.icing_sev}/${st.turb_sev}</td>
          <td>${escapeHtml(st.carb_icing?.level === "NONE" ? "OK" : st.carb_icing?.level || "—")}</td>
        </tr>`;
      })
      .join("");
    $("table48-tbody").querySelectorAll("tr.clickable").forEach((tr) => {
      tr.addEventListener("click", () => setSelectedHour(tr.dataset.idx));
    });
  }

  function renderTechAndSera(d) {
    const fs = (d.live && d.live.feed_status) || {};
    const br = d.model.byte_ranges;
    const rTs = d.model && d.model.run_utc ? Math.floor(Date.parse(d.model.run_utc) / 1000) : NaN;
    const rLbl = !Number.isNaN(rTs) ? fmtUtcHhmmForTz(d.model.run_utc.slice(11, 16) + "Z", rTs) : (d.model.run_utc || "");
    $("det-tech-content").innerHTML = `
      <div class="sera-box">
        <div><strong>Rappels réglementaires SERA / France :</strong></div>
        <div>• ${escapeHtml(d.sera.vfr_day_below_fl100)}</div>
        <div>• ${escapeHtml(d.sera.vfr_day_below_3000)}</div>
        <div>• ${escapeHtml(d.sera.vfr_night)}</div>
        <div>• ${escapeHtml(d.sera.semicircular)}</div>
        <div>• ${escapeHtml(d.sera.min_height)}</div>
        <div style="margin-top:5px"><strong>Mention légale :</strong> ${escapeHtml(d.sera.legal)}</div>
      </div>
      <div class="tech-grid" style="margin-top:10px">
        <div class="obs-kv"><div class="k">Modèle météo</div><div class="v mono">${escapeHtml(d.model.name)}<br>Run ${escapeHtml(rLbl)} (âge ${fmtAge(d.model.run_age_min)})</div></div>
        <div class="obs-kv"><div class="k">Flux temps réel</div><div class="v mono">METAR ${fs.metar?.ok ? "OK" : "ERR"} · TAF ${fs.taf?.ok ? "OK" : "ERR"} · SIGMET ${fs.sigmet?.ok ? "OK" : "ERR"} · Pioupiou ${fs.pioupiou?.ok ? "OK" : "ERR"}</div></div>
      </div>
      <details class="tech-details">
        <summary>Diagnostics techniques (développeur) ▾</summary>
        <div class="tech-grid">
          <div class="obs-kv"><div class="k">Maille AROME</div><div class="v mono">y=${d.model.grid_y}, x=${d.model.grid_x} (${d.model.grid_lat}, ${d.model.grid_lon})</div></div>
          <div class="obs-kv"><div class="k">Lecture HTTP Range O(1)</div><div class="v mono">SFC: ${br.sfc.bytes} B (${br.sfc.offset}–${br.sfc.end})<br>PROF: ${br.prof.bytes} B (${br.prof.offset}–${br.prof.end})</div></div>
        </div>
      </details>`;
  }

  // ============================================================================
  // NAVIGATION & EVENTS
  // ============================================================================

  function switchTab(tabName) {
    if (tabName === "route") tabName = "terrain";
    state.activeTab = tabName;
    document.querySelectorAll(".tab, .bnav-btn").forEach((el) => {
      const active = el.dataset.tab === tabName;
      el.classList.toggle("active", active);
      el.setAttribute("aria-selected", String(active));
    });
    document.querySelectorAll(".tab-panel").forEach((p) => {
      p.classList.toggle("active", p.id === `tab-${tabName}`);
    });
    window.scrollTo({ top: 0, behavior: "instant" });
    setTimeout(() => {
      redrawVisibleCanvases();
      if (tabName === "details") {
        const dr = $("det-timeline-ribbon");
        const sel = dr && dr.querySelector(".tl-cell.selected");
        if (dr && sel) dr.scrollLeft = Math.max(0, sel.offsetLeft - dr.clientWidth / 2 + sel.offsetWidth / 2);
      }
    }, 30);
  }

  const closePicker = () => {
    const p = $("picker-backdrop");
    if (p) p.classList.add("hidden");
    const sr = $("search-results");
    if (sr) sr.classList.add("hidden");
  };
  const openPicker = () => {
    const p = $("picker-backdrop");
    if (!p) return;
    p.classList.remove("hidden");
    setTimeout(() => {
      const inp = $("airport-search");
      if (inp) inp.focus();
    }, 60);
  };
  const openSettings = () => {
    const d = $("limits-drawer");
    if (d) d.classList.remove("hidden");
  };
  const closeSettings = () => {
    const d = $("limits-drawer");
    if (d) d.classList.add("hidden");
  };

  attachAutocomplete($("airport-search"), $("search-results"), (icao) => {
    closePicker();
    switchTab("terrain");
    loadAirport(icao);
  });
  attachAutocomplete($("rt-from"), $("rt-from-dd"), (icao) => {
    $("rt-from").value = icao;
  });
  attachAutocomplete($("rt-to"), $("rt-to-dd"), (icao) => {
    $("rt-to").value = icao;
  });

  if ($("btn-open-picker")) $("btn-open-picker").addEventListener("click", openPicker);
  if ($("btn-close-picker")) $("btn-close-picker").addEventListener("click", closePicker);
  if ($("picker-backdrop")) {
    $("picker-backdrop").addEventListener("click", (ev) => {
      if (ev.target === $("picker-backdrop")) closePicker();
    });
  }
  if ($("limits-drawer")) {
    $("limits-drawer").addEventListener("click", (ev) => {
      if (ev.target === $("limits-drawer")) closeSettings();
    });
  }
  if ($("btn-open-profile")) $("btn-open-profile").addEventListener("click", openSettings);

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      closePicker();
      closeSettings();
      closeSlotDetail();
    }
  });

  if ($("btn-open-slot-detail")) $("btn-open-slot-detail").addEventListener("click", openSlotDetail);
  if ($("btn-close-slot-detail")) $("btn-close-slot-detail").addEventListener("click", closeSlotDetail);
  if ($("slot-detail-backdrop")) {
    $("slot-detail-backdrop").addEventListener("click", (ev) => {
      if (ev.target === $("slot-detail-backdrop")) closeSlotDetail();
    });
  }
  if ($("btn-sheet-hour-prev")) {
    $("btn-sheet-hour-prev").addEventListener("click", () => {
      if (state.hourIdx > 0) setSelectedHour(state.hourIdx - 1);
    });
  }
  if ($("btn-sheet-hour-next")) {
    $("btn-sheet-hour-next").addEventListener("click", () => {
      if (state.briefing && state.hourIdx < state.briefing.hourly.length - 1) setSelectedHour(state.hourIdx + 1);
    });
  }
  if ($("btn-sheet-route")) {
    $("btn-sheet-route").addEventListener("click", () => {
      $("rt-from").value = state.currentIcao;
      if ($("rt-to").value.trim().toUpperCase() === state.currentIcao) {
        $("rt-to").value = state.currentIcao === "LFLL" ? "LFPN" : "LFLL";
      }
      if ($("rt-dep-hour")) $("rt-dep-hour").value = String(state.hourIdx ?? 0);
      closeSlotDetail();
      switchTab("route");
      computeRoute();
    });
  }
  if ($("hero-metar-strip")) {
    $("hero-metar-strip").addEventListener("click", () => {
      const card = $("card-official");
      if (card) card.scrollIntoView({ behavior: "smooth", block: "start" });
    });
  }

  document.addEventListener("click", (ev) => {
    if (!ev.target.closest(".search-wrap") && $("search-results")) $("search-results").classList.add("hidden");
    if (!ev.target.closest(".route-ac-wrap")) {
      if ($("rt-from-dd")) $("rt-from-dd").classList.add("hidden");
      if ($("rt-to-dd")) $("rt-to-dd").classList.add("hidden");
    }
  });

  document.querySelectorAll(".chip").forEach((c) => {
    c.addEventListener("click", () => {
      closePicker();
      if (state.activeTab === "route") switchTab("terrain");
      loadAirport(c.dataset.icao);
    });
  });

  document.querySelectorAll(".tab, .bnav-btn").forEach((t) => {
    t.addEventListener("click", () => switchTab(t.dataset.tab));
  });

  if ($("btn-hour-prev")) {
    $("btn-hour-prev").addEventListener("click", () => {
      if (state.hourIdx > 0) setSelectedHour(state.hourIdx - 1);
    });
  }
  if ($("btn-hour-next")) {
    $("btn-hour-next").addEventListener("click", () => {
      if (state.briefing && state.hourIdx < state.briefing.hourly.length - 1) setSelectedHour(state.hourIdx + 1);
    });
  }

  if ($("btn-route-from-here")) {
    $("btn-route-from-here").addEventListener("click", () => {
      if (!$("rt-from") || !$("rt-to")) return;
      $("rt-from").value = state.currentIcao;
      if ($("rt-to").value.trim().toUpperCase() === state.currentIcao) {
        $("rt-to").value = state.currentIcao === "LFLL" ? "LFPN" : "LFLL";
      }
      switchTab("route");
      computeRoute();
    });
  }
  $("btn-open-details").addEventListener("click", () => {
    closeSlotDetail();
    switchTab("details");
  });

  const onPresetChange = (val) => {
    state.preset = val;
    state.overrides = {};
    if ($("preset-select")) $("preset-select").value = val;
    if ($("preset-select-mobile")) $("preset-select-mobile").value = val;
    const pr = state.presets.find((p) => p.id === val);
    if (pr) {
      if ($("top-profile-label")) $("top-profile-label").textContent = pr.label;
      if ($("rt-tas")) $("rt-tas").value = pr.default_tas_kt;
      if ($("rt-alt")) $("rt-alt").value = pr.default_alt_ft;
      syncLimitsDrawer(pr);
    }
    loadAirport(state.currentIcao, true);
    if (state.routeData && $("tab-route")) computeRoute();
  };
  if ($("preset-select")) $("preset-select").addEventListener("change", (ev) => onPresetChange(ev.target.value));
  if ($("preset-select-mobile")) $("preset-select-mobile").addEventListener("change", (ev) => onPresetChange(ev.target.value));

  document.querySelectorAll("[data-theme-mode]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.themeMode = btn.dataset.themeMode;
      applyThemeAndSky();
      redrawVisibleCanvases();
    });
  });

  $("btn-limits").addEventListener("click", () => $("limits-drawer").classList.toggle("hidden"));
  $("btn-close-limits").addEventListener("click", closeSettings);
  $("btn-apply-limits").addEventListener("click", () => {
    state.overrides = {
      max_wind_kt: $("lim-wind").value,
      max_gust_kt: $("lim-gust").value,
      max_xwind_kt: $("lim-xwind").value,
      min_ceiling_ft: $("lim-ceil").value,
      min_vis_m: $("lim-vis").value,
      max_storm_pct: $("lim-storm").value,
      max_turb_sev: $("lim-turb").value,
      allow_icing: $("lim-ice").checked,
      allow_night: $("lim-night").checked,
    };
    closeSettings();
    loadAirport(state.currentIcao, true);
    if (state.routeData && $("tab-route")) computeRoute();
  });
  $("btn-reset-limits").addEventListener("click", () => {
    state.overrides = {};
    syncLimitsDrawer(state.presets.find((p) => p.id === state.preset));
    loadAirport(state.currentIcao, true);
  });

  if ($("btn-theme")) $("btn-theme").addEventListener("click", toggleTheme);

  $("qfu-src-model").addEventListener("click", () => {
    state.qfuSource = "model";
    $("qfu-src-model").classList.add("active");
    $("qfu-src-metar").classList.remove("active");
    renderQfuCanvas();
  });
  $("qfu-src-metar").addEventListener("click", () => {
    state.qfuSource = "metar";
    $("qfu-src-metar").classList.add("active");
    $("qfu-src-model").classList.remove("active");
    renderQfuCanvas();
  });

  if ($("rt-swap")) {
    $("rt-swap").addEventListener("click", () => {
      const tmp = $("rt-from").value;
      $("rt-from").value = $("rt-to").value;
      $("rt-to").value = tmp;
      computeRoute();
    });
  }
  if ($("rt-compute")) $("rt-compute").addEventListener("click", computeRoute);

  $("det-hour-select").addEventListener("change", (ev) => setSelectedHour(ev.target.value));
  if ($("btn-det-hour-prev")) {
    $("btn-det-hour-prev").addEventListener("click", () => {
      if (state.hourIdx > 0) setSelectedHour(state.hourIdx - 1);
    });
  }
  if ($("btn-det-hour-next")) {
    $("btn-det-hour-next").addEventListener("click", () => {
      if (state.briefing && state.hourIdx < state.briefing.hourly.length - 1) setSelectedHour(state.hourIdx + 1);
    });
  }

  if ($("btn-tz-toggle")) {
    $("btn-tz-toggle").addEventListener("click", () => {
      state.tzMode = state.tzMode === "utc" ? "local" : "utc";
      try { localStorage.setItem("aero_tz_mode", state.tzMode); } catch (_) {}
      syncTzUi();
      updateClock();
      syncUrlHash();
      if (state.briefing) {
        populateHourSelectors(state.briefing.hourly);
        renderTerrain();
        renderDetails();
      }
    });
  }

  document.querySelectorAll("#quick-preset-chips .sb-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = btn.dataset.preset;
      if (preset && VALID_PRESETS.has(preset)) {
        onPresetChange(preset);
      }
    });
  });

  document.querySelectorAll("#quick-alt-chips .sb-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const band = btn.dataset.band;
      if (band && VALID_BANDS.has(band)) {
        state.flightBand = band;
        state.userPickedBand = true;
        document.querySelectorAll("#quick-alt-chips .sb-chip").forEach((b) => b.classList.toggle("active", b === btn));
        syncUrlHash();
        loadAirport(state.currentIcao, true);
      }
    });
  });

  if ($("btn-jump-now")) {
    $("btn-jump-now").addEventListener("click", () => {
      setSelectedHour(state.nowHourIdx);
      const ribbon = $("timeline-ribbon");
      const selBtn = ribbon && ribbon.querySelector(".tl-cell.selected");
      if (ribbon && selBtn) {
        ribbon.scrollLeft = Math.max(0, selBtn.offsetLeft - ribbon.clientWidth / 2 + selBtn.offsetWidth / 2);
      }
    });
  }

  if ($("btn-share-briefing")) {
    $("btn-share-briefing").addEventListener("click", shareBriefingToFi);
  }

  document.querySelectorAll(".alt-filter-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.altFilter = btn.dataset.altFilter || "all";
      if (state.briefing) renderAlternates(state.briefing);
    });
  });

  document.querySelectorAll("#hourly-var-chips .hvar-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.hourlyVar = btn.dataset.hvar;
      document.querySelectorAll("#hourly-var-chips .hvar-chip").forEach((b) => b.classList.toggle("active", b === btn));
      renderHourlySparkCanvas();
    });
  });
  document.querySelectorAll("[data-t48-filter]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.t48Filter = btn.dataset.t48Filter;
      document.querySelectorAll("[data-t48-filter]").forEach((b) => b.classList.toggle("active", b === btn));
      if (state.briefing) renderTable48(state.briefing);
    });
  });

  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(redrawVisibleCanvases, 100);
  });

  init();
})();
