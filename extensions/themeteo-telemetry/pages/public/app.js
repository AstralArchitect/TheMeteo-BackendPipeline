(() => {
  const state = {
    range: "24h",
    data: null,
    pollTimer: null,
    tickTimer: null,
  };

  const els = {
    brandDot: document.getElementById("brand-dot"),
    serverSub: document.getElementById("server-subtitle"),
    btnRefresh: document.getElementById("btn-refresh"),
    heroCard: document.getElementById("hero-card"),
    statusBadge: document.getElementById("status-badge"),
    heroTitle: document.getElementById("hero-title"),
    heroDesc: document.getElementById("hero-desc"),
    countdownLabel: document.getElementById("countdown-label"),
    countdownValue: document.getElementById("countdown-value"),
    countdownSub: document.getElementById("countdown-sub"),
    lastSeenValue: document.getElementById("last-seen-value"),
    lastSeenSub: document.getElementById("last-seen-sub"),
    weatherMeta: document.getElementById("weather-meta"),
    modelsGrid: document.getElementById("models-grid"),
    hwMeta: document.getElementById("hw-meta"),
    hwGrid: document.getElementById("hw-grid"),
    timelineKpis: document.getElementById("timeline-kpis"),
    timelineBar: document.getElementById("timeline-bar"),
    timelineAxis: document.getElementById("timeline-axis"),
    chartsGrid: document.getElementById("charts-grid"),
    runsCount: document.getElementById("runs-count"),
    runsList: document.getElementById("runs-list"),
    logsPanel: document.getElementById("logs-panel"),
    sleepsPanel: document.getElementById("sleeps-panel"),
    controlMeta: document.getElementById("control-meta"),
    gitSummary: document.getElementById("git-summary"),
    btnGitPull: document.getElementById("btn-git-pull"),
    btnGitRollback: document.getElementById("btn-git-rollback"),
    btnReboot: document.getElementById("btn-reboot"),
    activeCmdBanner: document.getElementById("active-cmd-banner"),
    commandsList: document.getElementById("commands-list"),
    cmdModal: document.getElementById("cmd-modal"),
    modalTitle: document.getElementById("modal-title"),
    modalDesc: document.getElementById("modal-desc"),
    modalExtra: document.getElementById("modal-extra"),
    modalCancel: document.getElementById("modal-cancel"),
    modalConfirm: document.getElementById("modal-confirm"),
    tooltip: document.getElementById("tooltip"),
  };

  function esc(v) {
    return String(v ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtDur(sec) {
    if (sec == null || Number.isNaN(sec)) return "—";
    const s = Math.max(0, Math.floor(sec));
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    const r = s % 60;
    if (d > 0) return `${d}j ${h}h ${m}m`;
    if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
    if (m > 0) return `${m}m ${String(r).padStart(2, "0")}s`;
    return `${r}s`;
  }

  function fmtClock(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("fr-FR", { hour: "2-digit", minute: "2-digit" });
  }

  function fmtDateTime(ts) {
    if (!ts) return "—";
    const d = new Date(ts * 1000);
    return d.toLocaleString("fr-FR", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function parseIsoTs(iso) {
    if (!iso) return null;
    const ms = Date.parse(iso);
    return Number.isNaN(ms) ? null : Math.floor(ms / 1000);
  }

  function fmtRelativeIso(iso) {
    const ts = parseIsoTs(iso);
    if (!ts) return "—";
    const diff = Math.max(0, Math.floor(Date.now() / 1000) - ts);
    return `il y a ${fmtDur(diff)}`;
  }

  function formatRunTag(runIso) {
    if (!runIso) return "N/A";
    const m = String(runIso).match(/^(\d{4}-\d{2}-\d{2})T(\d{2}):/);
    if (m) return `${m[1].slice(5)} ${m[2]}z`;
    return String(runIso);
  }

  function renderHero(data) {
    const eff = data.effective_status;
    const latest = data.latest || {};
    const slp = latest.sleep || {};
    const hw = latest.hardware || {};

    els.heroCard.className = "hero-card";
    els.statusBadge.className = "status-badge";
    els.brandDot.className = "brand-dot";

    const stateConfig = {
      SLEEPING: {
        cls: "st-sleep",
        dot: "sleep",
        badge: "EN VEILLE PROFONDE",
        title: `Serveur en veille (${slp.sleep_hw_label || "S3 / S0ix"})`,
        desc: slp.next_run_label
          ? `En attente du prochain créneau : ${slp.next_run_label}`
          : "Mise en veille post-run active.",
      },
      SLEEPING_SNOOZE: {
        cls: "st-snooze",
        dot: "warn",
        badge: "VEILLE SNOOZE",
        title: "En veille (Retard modèle amont)",
        desc: `Météo-France ou ECMWF tarde à publier — nouvelle tentative prévue au réveil (${slp.next_run_label || "—"}).`,
      },
      RUNNING: {
        cls: "st-run",
        dot: "running",
        badge: "CALCUL EN COURS",
        title: "Pipeline météo TheMeteo actif",
        desc: slp.pipeline_status || latest.busy_lock?.stage || "Téléchargement / Parsing / Upload R2 en cours",
      },
      ONLINE: {
        cls: "st-online",
        dot: "online",
        badge: "ÉVEILLÉ",
        title: slp.human_presence_detected ? "Serveur éveillé • Présence humaine" : "Serveur éveillé • Idle / Attente",
        desc: slp.block_reason || "Machine active (cadence télémétrie 5 min)",
      },
      MISSED_WAKE: {
        cls: "st-danger",
        dot: "danger",
        badge: "⚠️ RÉVEIL RTC RATÉ",
        title: "Le serveur ne s'est pas réveillé à l'heure prévue",
        desc: "Dépassement de la fenêtre de grâce RTC +15 min. Vérifier l'alimentation, le RTC ou le réseau.",
      },
      OFFLINE_UNEXPECTED: {
        cls: "st-danger",
        dot: "danger",
        badge: "🚨 HORS LIGNE INATTENDU",
        desc: "Aucun battement de cœur reçu depuis plus de 15 min sans mise en veille annoncée.",
        title: "Perte de contact avec le serveur",
      },
      WAITING_FIRST_PUSH: {
        cls: "st-sleep",
        dot: "",
        badge: "EN ATTENTE",
        title: "En attente du premier battement de cœur du serveur",
        desc: "Le Worker et D1 sont prêts. Lancez `themeteo-telemetry push` sur le serveur pour initialiser.",
      },
    };

    const cfg = stateConfig[eff] || stateConfig.ONLINE;
    els.heroCard.classList.add(cfg.cls);
    els.statusBadge.classList.add(cfg.cls);
    if (cfg.dot) els.brandDot.classList.add(cfg.dot);
    els.statusBadge.textContent = cfg.badge;
    els.heroTitle.textContent = cfg.title;
    els.heroDesc.textContent = cfg.desc;

    els.serverSub.textContent = `${data.server_id || "themeteo-home"} • ${hw.cpu_model || "Linux Home Server"}`;
    updateLiveCounters();
  }

  function updateLiveCounters() {
    const data = state.data;
    if (!data) return;

    const nowSec = Math.floor(Date.now() / 1000);
    if (data.last_seen_ts) {
      const age = Math.max(0, nowSec - Number(data.last_seen_ts));
      els.lastSeenValue.textContent = `il y a ${fmtDur(age)}`;
      els.lastSeenSub.textContent = fmtDateTime(data.last_seen_ts);
    } else {
      els.lastSeenValue.textContent = "Jamais";
      els.lastSeenSub.textContent = "—";
    }

    const slp = data.latest?.sleep || {};
    const plannedTs = slp.planned_wake_ts ? Number(slp.planned_wake_ts) : null;
    const eff = data.effective_status;

    if (eff === "SLEEPING" || eff === "SLEEPING_SNOOZE") {
      els.countdownLabel.textContent = "Prochain réveil RTC";
      if (plannedTs) {
        const rem = plannedTs - nowSec;
        els.countdownValue.textContent = rem > 0 ? `dans ${fmtDur(rem)}` : `dû (+${fmtDur(-rem)})`;
        els.countdownSub.textContent = `${fmtDateTime(plannedTs)} (${slp.next_run_label || "—"})`;
      } else {
        els.countdownValue.textContent = "Non planifié";
        els.countdownSub.textContent = "—";
      }
    } else if (eff === "MISSED_WAKE") {
      els.countdownLabel.textContent = "Retard réveil RTC";
      els.countdownValue.textContent = plannedTs ? `+${fmtDur(nowSec - plannedTs)}` : "—";
      els.countdownSub.textContent = plannedTs ? `Prévu à ${fmtDateTime(plannedTs)}` : "—";
    } else {
      els.countdownLabel.textContent = "Uptime système";
      els.countdownValue.textContent = fmtDur(data.latest?.uptime_sec);
      els.countdownSub.textContent = plannedTs ? `Prochain créneau : ${fmtClock(plannedTs)}` : (slp.next_run_label || "—");
    }
  }

  function renderModels(data) {
    const wx = data.latest?.weather || {};
    const models = wx.models || {};
    const entries = Object.entries(models);

    els.weatherMeta.textContent = wx.last_success_utc
      ? `Dernier succès global : ${fmtRelativeIso(wx.last_success_utc)} (${wx.last_status || "OK"})`
      : "Aucune donnée météo enregistrée";

    if (entries.length === 0) {
      els.modelsGrid.innerHTML = `<div class="card empty-state">En attente des métadonnées de modèles.</div>`;
      return;
    }

    els.modelsGrid.innerHTML = entries
      .map(([, m]) => {
        const nextExp = m.next_expected || {};
        return `
          <div class="model-card">
            <div class="model-head">
              <span class="model-name">${esc(m.label)}</span>
              <span class="model-tag">${esc(formatRunTag(m.latest_run))}</span>
            </div>
            <div class="model-row">
              <span>Parsé</span>
              <strong>${esc(fmtRelativeIso(m.parsed_at_utc))}</strong>
            </div>
            <div class="model-row">
              <span>Prochain attendu</span>
              <strong>${nextExp.run ? `${esc(formatRunTag(nextExp.run))} (${fmtDur(nextExp.eta_sec)})` : "—"}</strong>
            </div>
          </div>
        `;
      })
      .join("");
  }

  function barClass(pct) {
    if (pct == null) return "";
    if (pct >= 88) return "danger";
    if (pct >= 72) return "warn";
    return "ok";
  }

  function formatPowerProfile(hw) {
    const lbl = String(hw.power_profile_label || "");
    if (lbl.includes("DÉROGATION") || hw.override_active) return "Boost Dérogation";
    if (lbl.includes("UTILISATEUR ACTIF")) return `Actif ${hw.power_limit_w ?? "?"}W`;
    if (lbl.includes("PLANNING")) return `Planning ${hw.power_limit_w ?? "?"}W`;
    return hw.power_profile_mode || "auto";
  }

  function renderHardware(data) {
    const hw = data.latest?.hardware;
    if (!hw) {
      els.hwMeta.textContent = "—";
      els.hwGrid.innerHTML = `<div class="card empty-state">Aucune télémétrie matérielle disponible.</div>`;
      return;
    }

    const net = hw.network || {};
    els.hwMeta.textContent = `${hw.power_backend || "CPU"} • ${hw.cpu_cores || "?"} threads`;

    const cpuPct = hw.cpu_percent ?? 0;
    const ramPct = hw.ram_percent ?? 0;
    const tmpfsTotal = hw.tmpfs_total_gb || 0;
    const tmpfsUsedMb = hw.tmpfs_themeteo_mb ?? 0;
    const tmpfsPct = tmpfsTotal > 0 ? Math.min(100, (tmpfsUsedMb / (tmpfsTotal * 1024)) * 100) : 0;

    const powerRatio = hw.hw_max_power_w ? Math.min(100, ((hw.power_limit_w || 0) / hw.hw_max_power_w) * 100) : 0;

    els.hwGrid.innerHTML = `
      <div class="hw-card">
        <div class="hw-title">CPU &amp; Fréquence</div>
        <div class="hw-big">${hw.cpu_percent != null ? `${hw.cpu_percent}%` : "—"}</div>
        <div class="bar-track"><div class="bar-fill ${barClass(cpuPct)}" style="width:${cpuPct}%"></div></div>
        <div class="hw-sub"><span>Fréq moy / max</span><span>${hw.cpu_freq_avg_ghz ?? "—"} / ${hw.hw_max_ghz ?? "—"} GHz</span></div>
        <div class="hw-sub"><span>Load Avg</span><span>${hw.load_1m ?? "—"} · ${hw.load_5m ?? "—"} · ${hw.load_15m ?? "—"}</span></div>
      </div>

      <div class="hw-card">
        <div class="hw-title">Énergie (frequencyconf) &amp; Thermique</div>
        <div class="hw-big">${hw.power_limit_w != null ? `${hw.power_limit_w} W` : "—"} <span class="muted" style="font-size:0.95rem">/ ${hw.hw_max_power_w ?? "—"} W</span></div>
        <div class="bar-track"><div class="bar-fill" style="width:${powerRatio}%"></div></div>
        <div class="hw-sub"><span>Temp CPU / NVMe</span><span>${hw.cpu_temp_c != null ? `${hw.cpu_temp_c} °C` : "—"} / ${hw.nvme_temp_c != null ? `${hw.nvme_temp_c} °C` : "—"}</span></div>
        <div class="hw-sub"><span>Conso RAPL / Mode</span><span>${hw.actual_power_w != null ? `${hw.actual_power_w} W` : "N/A"} · ${esc(formatPowerProfile(hw))}</span></div>
      </div>

      <div class="hw-card">
        <div class="hw-title">RAM Système &amp; tmpfs</div>
        <div class="hw-big">${hw.ram_used_gb ?? "—"} <span class="muted" style="font-size:0.95rem">/ ${hw.ram_total_gb ?? "—"} Go (${ramPct}%)</span></div>
        <div class="bar-track"><div class="bar-fill ${barClass(ramPct)}" style="width:${ramPct}%"></div></div>
        <div class="hw-sub"><span>TheMeteo tmpfs</span><span>${tmpfsUsedMb} Mo / ${tmpfsTotal} Go</span></div>
        <div class="bar-track" style="margin-top:4px"><div class="bar-fill" style="width:${tmpfsPct}%"></div></div>
      </div>

      <div class="hw-card">
        <div class="hw-title">Disque &amp; Réseau (${esc(net.interface || "eno1")})</div>
        <div class="hw-big">${esc((net.operstate || "unknown").toUpperCase())}</div>
        <div class="hw-sub"><span>Débit Rx / Tx</span><span>${net.rx_mbps != null ? `${net.rx_mbps} / ${net.tx_mbps} Mbps` : "—"}</span></div>
        <div class="hw-sub"><span>SSD utilisé</span><span>${hw.disk_used_gb ?? "—"} / ${hw.disk_total_gb ?? "—"} Go (${hw.disk_percent ?? "—"}%)</span></div>
        <div class="hw-sub"><span>Swap</span><span>${hw.swap_used_gb ?? 0} / ${hw.swap_total_gb ?? 0} Go</span></div>
      </div>
    `;
  }

  function showTooltip(evt, html) {
    els.tooltip.innerHTML = html;
    els.tooltip.classList.remove("hidden");
    els.tooltip.style.left = `${Math.min(window.innerWidth - 240, evt.clientX + 12)}px`;
    els.tooltip.style.top = `${Math.max(10, evt.clientY - 38)}px`;
  }

  function hideTooltip() {
    els.tooltip.classList.add("hidden");
  }

  function renderTimeline(data) {
    const tl = data.timeline || {};
    const kpis = tl.kpis || {};
    const segs = tl.segments || [];
    const startTs = tl.start_ts || 0;
    const endTs = tl.end_ts || 1;
    const total = Math.max(1, endTs - startTs);

    els.timelineKpis.innerHTML = `
      <span class="kpi-chip">Veille <strong>${kpis.sleeping_pct ?? 0}%</strong></span>
      <span class="kpi-chip">Calcul <strong>${kpis.running_pct ?? 0}%</strong></span>
      <span class="kpi-chip">Idle <strong>${kpis.online_pct ?? 0}%</strong></span>
      <span class="kpi-chip">Anomalie <strong>${kpis.anomaly_pct ?? 0}%</strong></span>
    `;

    const segClass = {
      SLEEPING: "st-sleep",
      SLEEPING_SNOOZE: "st-snooze",
      RUNNING: "st-run",
      ONLINE: "st-online",
      MISSED_WAKE: "st-anomaly",
      OFFLINE_UNEXPECTED: "st-anomaly",
      UNMONITORED: "st-unmonitored",
    };

    const segLabel = {
      SLEEPING: "Veille S3/S0ix",
      SLEEPING_SNOOZE: "Veille Snooze",
      RUNNING: "Calcul Météo",
      ONLINE: "Éveillé (Idle/Bureau)",
      MISSED_WAKE: "Réveil RTC raté",
      OFFLINE_UNEXPECTED: "Hors ligne inattendu",
      UNMONITORED: "Avant mise en service",
    };

    if (segs.length === 0) {
      els.timelineBar.innerHTML = `<div style="width:100%;display:flex;align-items:center;justify-content:center;font-size:0.78rem;color:var(--muted)">Pas encore d'historique sur cette fenêtre</div>`;
    } else {
      els.timelineBar.innerHTML = segs
        .map((s, idx) => {
          const wPct = ((s.end_ts - s.start_ts) / total) * 100;
          return `<div class="tl-seg ${segClass[s.state] || "st-online"}" style="width:${wPct.toFixed(3)}%" data-seg-idx="${idx}"></div>`;
        })
        .join("");

      els.timelineBar.querySelectorAll(".tl-seg").forEach((node) => {
        const idx = Number(node.getAttribute("data-seg-idx"));
        const s = segs[idx];
        node.addEventListener("mousemove", (e) => {
          showTooltip(
            e,
            `<strong>${esc(segLabel[s.state] || s.state)}</strong><br>${fmtDateTime(s.start_ts)} → ${fmtDateTime(s.end_ts)}<br>Durée : ${fmtDur(s.end_ts - s.start_ts)}`
          );
        });
        node.addEventListener("mouseleave", hideTooltip);
      });
    }

    const midTs = Math.floor((startTs + endTs) / 2);
    els.timelineAxis.innerHTML = `<span>${fmtDateTime(startTs)}</span><span>${fmtDateTime(midTs)}</span><span>Maintenant</span>`;
  }

  function buildSvgChart({ title, unit, color, series, segments, startTs, endTs, extractor, minVal = 0, maxValOverride = null }) {
    const W = 520;
    const H = 150;
    const padL = 34;
    const padR = 10;
    const padT = 12;
    const padB = 20;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const span = Math.max(1, endTs - startTs);

    const vals = series.map(extractor).filter((v) => v != null && !Number.isNaN(v));
    const latestVal = vals.length > 0 ? vals[vals.length - 1] : null;
    const effMin = typeof minVal === "function" ? minVal(vals) : minVal;
    const maxV = maxValOverride != null ? maxValOverride : Math.max(effMin + 1, ...(vals.length ? vals : [100]));

    const xOf = (ts) => padL + ((ts - startTs) / span) * plotW;
    const yOf = (v) => padT + plotH - (Math.max(effMin, Math.min(maxV, v)) - effMin) / (maxV - effMin) * plotH;

    // Zones ombrées pendant la veille
    const sleepRects = (segments || [])
      .filter((s) => s.state === "SLEEPING" || s.state === "SLEEPING_SNOOZE")
      .map((s) => {
        const x1 = xOf(s.start_ts);
        const x2 = xOf(s.end_ts);
        const fill = s.state === "SLEEPING_SNOOZE" ? "rgba(245,158,11,0.10)" : "rgba(99,102,241,0.12)";
        return `<rect x="${x1.toFixed(1)}" y="${padT}" width="${Math.max(1, x2 - x1).toFixed(1)}" height="${plotH}" fill="${fill}" />`;
      })
      .join("");

    // Découpe la courbe en sous-segments continus et conserve les points isolés
    const paths = [];
    const isolatedPts = [];
    let curPts = [];
    let prevTs = null;
    const flushSegment = () => {
      if (curPts.length >= 2) paths.push(curPts);
      else if (curPts.length === 1) isolatedPts.push(curPts[0]);
      curPts = [];
    };

    for (const p of series) {
      const v = extractor(p);
      const isSleepPt = p.status === "SLEEPING" || p.event_type === "pre_sleep";
      if (v == null || Number.isNaN(v) || (prevTs != null && p.ts - prevTs > 1500)) {
        flushSegment();
      }
      if (v != null && !Number.isNaN(v)) {
        curPts.push([xOf(p.ts), yOf(v)]);
      }
      if (isSleepPt) {
        flushSegment();
      }
      prevTs = p.ts;
    }
    flushSegment();

    const pathTags = paths
      .map((pts) => {
        const d = pts.map((pt, i) => `${i === 0 ? "M" : "L"}${pt[0].toFixed(1)},${pt[1].toFixed(1)}`).join(" ");
        return `<path d="${d}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" />`;
      })
      .join("");

    const dots = isolatedPts
      .map((pt) => `<circle cx="${pt[0].toFixed(1)}" cy="${pt[1].toFixed(1)}" r="2.5" fill="${color}" />`)
      .join("");

    return `
      <div class="chart-card">
        <div class="chart-header">
          <span class="chart-title">${esc(title)}</span>
          <span class="chart-val">${latestVal != null ? `${latestVal} ${esc(unit)}` : "—"}</span>
        </div>
        <svg viewBox="0 0 ${W} ${H}" class="chart-svg">
          ${sleepRects}
          <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="#243047" stroke-dasharray="3 3" />
          <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#243047" />
          <text x="4" y="${padT + 9}" fill="#8b9bb4" font-size="10" font-family="monospace">${Math.round(maxV)}</text>
          <text x="4" y="${padT + plotH}" fill="#8b9bb4" font-size="10" font-family="monospace">${Math.round(effMin)}</text>
          ${pathTags}
          ${dots}
        </svg>
      </div>
    `;
  }

  function renderCharts(data) {
    const series = data.series || [];
    const tl = data.timeline || {};
    const startTs = tl.start_ts || Math.floor(Date.now() / 1000) - 86400;
    const endTs = tl.end_ts || Math.floor(Date.now() / 1000);
    const segs = tl.segments || [];

    els.chartsGrid.innerHTML = [
      buildSvgChart({
        title: "Utilisation CPU",
        unit: "%",
        color: "#06b6d4",
        series,
        segments: segs,
        startTs,
        endTs,
        extractor: (p) => p.cpu_percent,
        minVal: 0,
        maxValOverride: 100,
      }),
      buildSvgChart({
        title: "Température CPU",
        unit: "°C",
        color: "#f59e0b",
        series,
        segments: segs,
        startTs,
        endTs,
        extractor: (p) => p.cpu_temp_c,
        minVal: (vals) => (vals.length ? Math.min(15, Math.floor(Math.min(...vals) - 2)) : 10),
        maxValOverride: 100,
      }),
      buildSvgChart({
        title: "Limite TDP (frequencyconf)",
        unit: "W",
        color: "#3b82f6",
        series,
        segments: segs,
        startTs,
        endTs,
        extractor: (p) => p.power_limit_w,
        minVal: 0,
      }),
      buildSvgChart({
        title: "RAM utilisée",
        unit: "Go",
        color: "#10b981",
        series,
        segments: segs,
        startTs,
        endTs,
        extractor: (p) => p.ram_used_gb,
        minVal: 0,
      }),
    ].join("");
  }

  function renderRuns(data) {
    const runs = data.runs || [];
    els.runsCount.textContent = `${runs.length} récent(s)`;
    if (runs.length === 0) {
      els.runsList.innerHTML = `<div class="empty-state">Aucun run pipeline enregistré pour le moment.</div>`;
      return;
    }

    els.runsList.innerHTML = runs
      .map((r, i) => {
        const stepsHtml = (r.steps || [])
          .map(
            (st) => `
              <div class="step-row">
                <span>${esc(st.name)}</span>
                <span class="mono">${esc(st.status)} · ${st.duration_sec}s</span>
              </div>
            `
          )
          .join("");
        return `
          <div class="run-item">
            <div class="run-summary" data-run-idx="${i}">
              <div>
                <span class="run-badge ${esc(r.status)}">${esc(r.status)}</span>
                <span class="mono" style="font-size:0.8rem;margin-left:6px">${fmtDateTime(r.finished_ts)}</span>
              </div>
              <div class="mono" style="font-size:0.8rem;color:var(--muted)">${fmtDur(r.duration_sec)} ▾</div>
            </div>
            ${r.error_message ? `<div style="color:#fca5a5;font-size:0.78rem;margin-top:5px">${esc(r.error_message)}</div>` : ""}
            <div class="run-steps hidden" id="run-steps-${i}">${stepsHtml || "Aucun détail d'étape"}</div>
          </div>
        `;
      })
      .join("");

    els.runsList.querySelectorAll(".run-summary").forEach((node) => {
      node.addEventListener("click", () => {
        const idx = node.getAttribute("data-run-idx");
        const box = document.getElementById(`run-steps-${idx}`);
        if (box) box.classList.toggle("hidden");
      });
    });
  }

  function renderLogsAndSleeps(data) {
    const logs = data.error_logs || [];
    if (logs.length === 0) {
      els.logsPanel.innerHTML = `<div class="empty-state">Aucun warning ou erreur récent.</div>`;
    } else {
      els.logsPanel.innerHTML = logs
        .map(
          (l) => `
            <div class="log-item">
              <div class="log-head">
                <span class="lvl-${esc(l.level)}">${esc(l.level)} · ${esc(l.source)}</span>
                <span class="mono">${fmtDateTime(l.ts)}</span>
              </div>
              <div class="mono" style="font-size:0.77rem;word-break:break-word">${esc(l.message)}</div>
            </div>
          `
        )
        .join("");
    }

    const sleeps = data.sleep_events || [];
    if (sleeps.length === 0) {
      els.sleepsPanel.innerHTML = `<div class="empty-state">Aucun cycle veille/réveil enregistré.</div>`;
    } else {
      els.sleepsPanel.innerHTML = sleeps
        .map(
          (ev) => `
            <div class="log-item">
              <div class="log-head">
                <strong>${esc(ev.event_type.toUpperCase())}${ev.is_snooze ? " (SNOOZE)" : ""}</strong>
                <span class="mono">${fmtDateTime(ev.ts)}</span>
              </div>
              <div style="font-size:0.78rem;color:var(--muted)">
                ${ev.sleep_hw_label ? `${esc(ev.sleep_hw_label)} · ` : ""}
                ${ev.actual_sleep_sec != null ? `Durée réelle : ${fmtDur(ev.actual_sleep_sec)} · ` : ""}
                ${ev.next_run_label ? `Cible : ${esc(ev.next_run_label)}` : esc(ev.reason || "")}
              </div>
            </div>
          `
        )
        .join("");
    }
  }

  let pendingModalConfirm = null;

  function closeModal() {
    els.cmdModal.classList.add("hidden");
    pendingModalConfirm = null;
  }

  function openModal({ title, desc, extraHtml = "", confirmLabel = "Confirmer", onConfirm }) {
    els.modalTitle.textContent = title;
    els.modalDesc.textContent = desc;
    els.modalExtra.innerHTML = extraHtml;
    els.modalConfirm.textContent = confirmLabel;
    pendingModalConfirm = onConfirm;
    els.cmdModal.classList.remove("hidden");
  }

  async function sendCommand(payload) {
    const resp = await fetch("/api/commands", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ server_id: state.data?.server_id || "themeteo-home", ...payload }),
    });
    const out = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(out.error || `HTTP ${resp.status}`);
    }
    await fetchDashboard();
  }

  async function cancelCommand(cmdId) {
    const resp = await fetch("/api/commands/cancel", {
      method: "POST",
      headers: { "Content-Type": "application/json", Accept: "application/json" },
      body: JSON.stringify({ cmd_id: cmdId }),
    });
    if (!resp.ok) {
      const out = await resp.json().catch(() => ({}));
      alert(out.error || `Erreur HTTP ${resp.status}`);
    }
    await fetchDashboard();
  }

  function renderCommands(data) {
    const git = data.latest?.git || {};
    const caps = data.latest?.capabilities || {};
    const cmds = data.commands || [];

    if (!git.available) {
      els.gitSummary.innerHTML = `<span class="git-pill">État Git non encore remonté</span>`;
    } else {
      const branchLabel = git.detached ? "DETACHED HEAD" : (git.branch || "main");
      const dirtyLabel = git.dirty ? `Modifié (${git.dirty_files_count})` : "Propre";
      els.gitSummary.innerHTML = `
        <span class="git-pill">${esc(branchLabel)}</span>
        <span class="git-pill">${esc(git.head_short || "—")}</span>
        <span class="git-pill ${git.dirty ? "warn" : "ok"}">${esc(dirtyLabel)}</span>
        <span class="muted">${esc(git.head_subject || "")}</span>
      `;
    }

    const rebootReady = caps.reboot_nopasswd ? "Prêt (sudoers OK)" : "Non vérifié (lancer install.py / themeteoctl update)";
    els.controlMeta.textContent = `Reboot Sudo : ${rebootReady}`;

    const activeCmd = cmds.find((c) => ["PENDING", "DEFERRED", "EXECUTING"].includes(c.status));
    const hasActive = Boolean(activeCmd);
    els.btnGitPull.disabled = hasActive;
    els.btnGitRollback.disabled = hasActive;
    els.btnReboot.disabled = hasActive;

    if (activeCmd) {
      let hint = "En attente du prochain contact du serveur (au réveil RTC ou au prochain heartbeat).";
      if (activeCmd.status === "DEFERRED") hint = activeCmd.result_message || "Différée : calcul météo en cours.";
      if (activeCmd.status === "EXECUTING") hint = activeCmd.result_message || "Exécution en cours sur le serveur...";
      els.activeCmdBanner.classList.remove("hidden");
      els.activeCmdBanner.innerHTML = `
        <div>
          <span class="cmd-badge ${esc(activeCmd.status)}">${esc(activeCmd.status)}</span>
          <strong style="margin-left:6px">${esc(activeCmd.action)}</strong>
          ${activeCmd.target_ref ? `<span class="mono muted">(${esc(activeCmd.target_ref.slice(0, 7))})</span>` : ""}
          <div class="muted" style="font-size:0.78rem;margin-top:3px">${esc(hint)}</div>
        </div>
        ${
          activeCmd.status !== "EXECUTING"
            ? `<button class="btn-refresh" id="btn-cancel-active-cmd">Annuler</button>`
            : ""
        }
      `;
      const cancelBtn = document.getElementById("btn-cancel-active-cmd");
      if (cancelBtn) {
        cancelBtn.addEventListener("click", () => cancelCommand(activeCmd.cmd_id));
      }
    } else {
      els.activeCmdBanner.classList.add("hidden");
      els.activeCmdBanner.innerHTML = "";
    }

    if (cmds.length === 0) {
      els.commandsList.innerHTML = `<div class="empty-state">Aucune commande distante envoyée.</div>`;
      return;
    }

    els.commandsList.innerHTML = cmds
      .map((c, idx) => {
        const commitsDiff =
          c.old_commit && c.new_commit ? `${c.old_commit.slice(0, 7)} → ${c.new_commit.slice(0, 7)}` : (c.target_ref ? c.target_ref.slice(0, 7) : "");
        return `
          <div class="run-item">
            <div class="run-summary" data-cmd-idx="${idx}">
              <div>
                <span class="cmd-badge ${esc(c.status)}">${esc(c.status)}</span>
                <strong style="margin-left:6px;font-size:0.84rem">${esc(c.action)}</strong>
                ${commitsDiff ? `<span class="mono muted" style="font-size:0.76rem;margin-left:6px">${esc(commitsDiff)}</span>` : ""}
              </div>
              <div class="mono muted" style="font-size:0.76rem">${fmtDateTime(c.created_ts)} ${c.output_log ? "▾" : ""}</div>
            </div>
            ${c.result_message ? `<div class="muted" style="font-size:0.78rem;margin-top:4px">${esc(c.result_message)}</div>` : ""}
            ${c.output_log ? `<pre class="run-steps hidden mono" id="cmd-log-${idx}" style="white-space:pre-wrap;margin-bottom:0">${esc(c.output_log)}</pre>` : ""}
          </div>
        `;
      })
      .join("");

    els.commandsList.querySelectorAll(".run-summary").forEach((node) => {
      node.addEventListener("click", () => {
        const idx = node.getAttribute("data-cmd-idx");
        const box = document.getElementById(`cmd-log-${idx}`);
        if (box) box.classList.toggle("hidden");
      });
    });
  }

  function scheduleNextPoll(data) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    let intervalMs = 300_000; // 5 min par défaut
    const hasActiveCmd = (data?.commands || []).some((c) => ["PENDING", "DEFERRED", "EXECUTING"].includes(c.status));
    if (hasActiveCmd) {
      intervalMs = 10_000; // 10s tant qu'une commande est active
    } else {
      const plannedTs = data?.latest?.sleep?.planned_wake_ts;
      const nowSec = Math.floor(Date.now() / 1000);
      if (plannedTs && Math.abs(plannedTs - nowSec) < 600) {
        intervalMs = 60_000; // 1 min autour de l'heure prévue de réveil
      }
    }
    state.pollTimer = setTimeout(fetchDashboard, intervalMs);
  }

  async function fetchDashboard() {
    try {
      const resp = await fetch(`/api/dashboard?range=${encodeURIComponent(state.range)}`, {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
      const data = await resp.json();
      state.data = data;

      renderHero(data);
      renderModels(data);
      renderHardware(data);
      renderTimeline(data);
      renderCharts(data);
      renderCommands(data);
      renderRuns(data);
      renderLogsAndSleeps(data);
      scheduleNextPoll(data);
    } catch (err) {
      els.statusBadge.textContent = "ERREUR API";
      els.statusBadge.className = "status-badge st-danger";
      els.heroTitle.textContent = "Impossible de joindre l'API de supervision";
      els.heroDesc.textContent = String(err.message || err);
      state.pollTimer = setTimeout(fetchDashboard, 60_000);
    }
  }

  document.querySelectorAll(".range-pills .pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".range-pills .pill").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.range = btn.getAttribute("data-range") || "24h";
      fetchDashboard();
    });
  });

  document.querySelectorAll(".tab-pills .tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-pills .tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const tab = btn.getAttribute("data-tab");
      els.logsPanel.classList.toggle("hidden", tab !== "logs");
      els.sleepsPanel.classList.toggle("hidden", tab !== "sleeps");
    });
  });

  els.btnRefresh.addEventListener("click", fetchDashboard);
  els.modalCancel.addEventListener("click", closeModal);
  els.cmdModal.addEventListener("click", (e) => {
    if (e.target === els.cmdModal) closeModal();
  });
  els.modalConfirm.addEventListener("click", async () => {
    if (!pendingModalConfirm) return;
    els.modalConfirm.disabled = true;
    try {
      await pendingModalConfirm();
      closeModal();
    } catch (err) {
      alert(`Erreur : ${err.message || err}`);
    } finally {
      els.modalConfirm.disabled = false;
    }
  });

  els.btnGitPull.addEventListener("click", () => {
    openModal({
      title: "Mettre à jour le serveur (Git Pull)",
      desc: "Le serveur va récupérer origin/main, compiler c_core, valider la syntaxe Python et redémarrer les services. En cas d'erreur, un auto-rollback restaurera le commit précédent.",
      confirmLabel: "Lancer Git Pull",
      onConfirm: () => sendCommand({ action: "GIT_PULL" }),
    });
  });

  els.btnGitRollback.addEventListener("click", () => {
    const commits = state.data?.latest?.git?.recent_commits || [];
    const optionsHtml = commits
      .map((c) => `<option value="${esc(c.sha)}">${esc(c.short)} — ${esc(c.subject)}</option>`)
      .join("");
    openModal({
      title: "Rollback vers un commit précis",
      desc: "Sélectionnez un commit récent ou saisissez un SHA (7 à 40 caractères hexadécimaux). La brique télémétrie reste préservée.",
      extraHtml: `
        ${commits.length ? `<label>Commits récents :<select class="modal-select" id="rb-select"><option value="">— Choisir —</option>${optionsHtml}</select></label>` : ""}
        <label>SHA cible :<input class="modal-input" id="rb-input" placeholder="ex: 1a0f09e" /></label>
      `,
      confirmLabel: "Exécuter le Rollback",
      onConfirm: () => {
        const sel = document.getElementById("rb-select");
        const inp = document.getElementById("rb-input");
        const sha = (inp?.value || sel?.value || "").trim();
        if (!/^[0-9a-fA-F]{7,40}$/.test(sha)) {
          throw new Error("SHA invalide (7 à 40 caractères hexadécimaux requis).");
        }
        return sendCommand({ action: "GIT_ROLLBACK", target_ref: sha });
      },
    });
    setTimeout(() => {
      const sel = document.getElementById("rb-select");
      const inp = document.getElementById("rb-input");
      if (sel && inp) {
        sel.addEventListener("change", () => {
          if (sel.value) inp.value = sel.value;
        });
      }
    }, 0);
  });

  els.btnReboot.addEventListener("click", () => {
    openModal({
      title: "Redémarrer le serveur",
      desc: "Le serveur exécutera un redémarrage système complet dès qu'il est joignable (triple protection anti-boucle active).",
      extraHtml: `
        <label style="display:flex;align-items:center;gap:8px;cursor:pointer">
          <input type="checkbox" id="reboot-force" />
          <span>Forcer immédiatement même si un calcul météo est en cours</span>
        </label>
      `,
      confirmLabel: "Confirmer le Reboot",
      onConfirm: () => {
        const force = Boolean(document.getElementById("reboot-force")?.checked);
        return sendCommand({ action: "REBOOT", force });
      },
    });
  });

  state.tickTimer = setInterval(updateLiveCounters, 1000);
  fetchDashboard();
})();
