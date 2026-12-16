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
        <div class="hw-sub"><span>Conso RAPL / Mode</span><span>${hw.actual_power_w != null ? `${hw.actual_power_w} W` : "N/A"} · ${esc(hw.power_profile_mode || "auto")}</span></div>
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
    };

    const segLabel = {
      SLEEPING: "Veille S3/S0ix",
      SLEEPING_SNOOZE: "Veille Snooze",
      RUNNING: "Calcul Météo",
      ONLINE: "Éveillé (Idle/Bureau)",
      MISSED_WAKE: "Réveil RTC raté",
      OFFLINE_UNEXPECTED: "Hors ligne inattendu",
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
    const maxV = maxValOverride != null ? maxValOverride : Math.max(minVal + 1, ...(vals.length ? vals : [100]));

    const xOf = (ts) => padL + ((ts - startTs) / span) * plotW;
    const yOf = (v) => padT + plotH - (Math.max(minVal, Math.min(maxV, v)) - minVal) / (maxV - minVal) * plotH;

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

    // Découpe la courbe en sous-segments continus (coupe si point SLEEPING ou trou > 25 min)
    const paths = [];
    let curPts = [];
    let prevTs = null;
    for (const p of series) {
      const v = extractor(p);
      const isSleepPt = p.status === "SLEEPING" || p.event_type === "pre_sleep";
      if (v == null || Number.isNaN(v) || (prevTs != null && p.ts - prevTs > 1500)) {
        if (curPts.length >= 2) paths.push(curPts);
        curPts = [];
      }
      if (v != null && !Number.isNaN(v)) {
        curPts.push([xOf(p.ts), yOf(v)]);
      }
      if (isSleepPt) {
        if (curPts.length >= 2) paths.push(curPts);
        curPts = [];
      }
      prevTs = p.ts;
    }
    if (curPts.length >= 2) paths.push(curPts);

    const pathTags = paths
      .map((pts) => {
        const d = pts.map((pt, i) => `${i === 0 ? "M" : "L"}${pt[0].toFixed(1)},${pt[1].toFixed(1)}`).join(" ");
        return `<path d="${d}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" />`;
      })
      .join("");

    const dots =
      paths.length === 0 && series.length > 0
        ? series
            .map((p) => {
              const v = extractor(p);
              if (v == null) return "";
              return `<circle cx="${xOf(p.ts).toFixed(1)}" cy="${yOf(v).toFixed(1)}" r="2.5" fill="${color}" />`;
            })
            .join("")
        : "";

    return `
      <div class="chart-card">
        <div class="chart-header">
          <span class="chart-title">${esc(title)}</span>
          <span class="chart-val">${latestVal != null ? `${latestVal} ${esc(unit)}` : "—"}</span>
        </div>
        <svg viewBox="0 0 ${W} ${H}" class="chart-svg" preserveAspectRatio="none">
          ${sleepRects}
          <line x1="${padL}" y1="${padT}" x2="${W - padR}" y2="${padT}" stroke="#243047" stroke-dasharray="3 3" />
          <line x1="${padL}" y1="${padT + plotH}" x2="${W - padR}" y2="${padT + plotH}" stroke="#243047" />
          <text x="4" y="${padT + 9}" fill="#8b9bb4" font-size="10" font-family="monospace">${Math.round(maxV)}</text>
          <text x="4" y="${padT + plotH}" fill="#8b9bb4" font-size="10" font-family="monospace">${Math.round(minVal)}</text>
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
        minVal: 20,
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

  function scheduleNextPoll(data) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    let intervalMs = 300_000; // 5 min par défaut
    const plannedTs = data?.latest?.sleep?.planned_wake_ts;
    const nowSec = Math.floor(Date.now() / 1000);
    if (plannedTs && Math.abs(plannedTs - nowSec) < 600) {
      intervalMs = 60_000; // 1 min autour de l'heure prévue de réveil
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

  state.tickTimer = setInterval(updateLiveCounters, 1000);
  fetchDashboard();
})();
