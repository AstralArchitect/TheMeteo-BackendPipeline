/**
 * TheMeteo Telemetry API — Cloudflare Worker + D1 (SQLite)
 * Zéro dépendance externe (ES Module pur + Web Crypto API).
 */

const JWKS_CACHE = {
  domain: "",
  fetchedAt: 0,
  keys: new Map(),
};

let SCHEMA_ENSURED = false;

async function ensureSchema(db) {
  if (SCHEMA_ENSURED) return;
  await db.batch([
    db.prepare(
      `CREATE TABLE IF NOT EXISTS remote_commands (
        cmd_id TEXT PRIMARY KEY,
        server_id TEXT NOT NULL,
        action TEXT NOT NULL,
        target_ref TEXT,
        force INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        created_ts INTEGER NOT NULL,
        created_utc TEXT NOT NULL,
        expires_ts INTEGER NOT NULL,
        claimed_ts INTEGER,
        finished_ts INTEGER,
        requested_by TEXT,
        old_commit TEXT,
        new_commit TEXT,
        result_message TEXT,
        output_log TEXT
      )`
    ),
    db.prepare(
      `CREATE INDEX IF NOT EXISTS idx_remote_commands_server_status
       ON remote_commands (server_id, status, created_ts ASC)`
    ),
  ]);
  SCHEMA_ENSURED = true;
}

function jsonResponse(data, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      "Cache-Control": "no-store",
      ...extraHeaders,
    },
  });
}

function corsHeaders(request, env) {
  const allowed = (env.ALLOWED_ORIGIN || "").trim();
  if (!allowed) return {};
  const origin = request.headers.get("Origin") || "";
  if (allowed === "*" || origin === allowed) {
    return {
      "Access-Control-Allow-Origin": allowed === "*" ? "*" : origin,
      "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
      "Access-Control-Allow-Headers": "Content-Type, Authorization, Cf-Access-Jwt-Assertion",
      "Vary": "Origin",
    };
  }
  return {};
}

async function timingSafeEqualStr(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || !b) return false;
  const enc = new TextEncoder();
  const [ha, hb] = await Promise.all([
    crypto.subtle.digest("SHA-256", enc.encode(a)),
    crypto.subtle.digest("SHA-256", enc.encode(b)),
  ]);
  const ba = new Uint8Array(ha);
  const bb = new Uint8Array(hb);
  let diff = 0;
  for (let i = 0; i < ba.length; i++) {
    diff |= ba[i] ^ bb[i];
  }
  return diff === 0;
}

function extractBearer(request) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return "";
  return auth.slice(7).trim();
}

function base64UrlToUint8Array(str) {
  const pad = "=".repeat((4 - (str.length % 4)) % 4);
  const b64 = (str + pad).replace(/-/g, "+").replace(/_/g, "/");
  const bin = atob(b64);
  const bytes = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) {
    bytes[i] = bin.charCodeAt(i);
  }
  return bytes;
}

async function verifyCloudflareAccessJwt(request, env) {
  const teamDomain = (env.CF_ACCESS_TEAM_DOMAIN || "").trim().replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const expectedAudRaw = (env.CF_ACCESS_AUD || "").trim();
  if (!teamDomain || !expectedAudRaw) return null;
  const expectedAuds = expectedAudRaw.split(",").map((s) => s.trim()).filter(Boolean);
  if (expectedAuds.length === 0) return null;

  const token = request.headers.get("Cf-Access-Jwt-Assertion") || "";
  if (!token) return null;

  const parts = token.split(".");
  if (parts.length !== 3) return null;

  try {
    const header = JSON.parse(new TextDecoder().decode(base64UrlToUint8Array(parts[0])));
    const payload = JSON.parse(new TextDecoder().decode(base64UrlToUint8Array(parts[1])));
    const nowSec = Math.floor(Date.now() / 1000);

    if (typeof payload.exp !== "number" || payload.exp < nowSec) return null;
    const audList = Array.isArray(payload.aud) ? payload.aud : [payload.aud];
    if (!audList.some((a) => expectedAuds.includes(a))) return null;

    const expectedIss = `https://${teamDomain}`;
    if (payload.iss && payload.iss !== expectedIss) return null;

    const nowMs = Date.now();
    if (JWKS_CACHE.domain !== teamDomain || nowMs - JWKS_CACHE.fetchedAt > 3600_000 || !JWKS_CACHE.keys.has(header.kid)) {
      const certsResp = await fetch(`https://${teamDomain}/cdn-cgi/access/certs`);
      if (!certsResp.ok) return null;
      const certsJson = await certsResp.json();
      const newMap = new Map();
      for (const jwk of certsJson.keys || []) {
        if (jwk.kty === "RSA" && jwk.kid) {
          const key = await crypto.subtle.importKey(
            "jwk",
            jwk,
            { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" },
            false,
            ["verify"]
          );
          newMap.set(jwk.kid, key);
        }
      }
      JWKS_CACHE.domain = teamDomain;
      JWKS_CACHE.fetchedAt = nowMs;
      JWKS_CACHE.keys = newMap;
    }

    const pubKey = JWKS_CACHE.keys.get(header.kid);
    if (!pubKey) return null;

    const signedData = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
    const sigBytes = base64UrlToUint8Array(parts[2]);
    const valid = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", pubKey, sigBytes, signedData);
    if (!valid) return null;
    return {
      ok: true,
      email: typeof payload.email === "string" ? payload.email : "access-user",
    };
  } catch {
    return null;
  }
}

async function authorizeRead(request, env) {
  const token = extractBearer(request);
  if (token) {
    if (env.READ_API_TOKEN && (await timingSafeEqualStr(token, env.READ_API_TOKEN))) return true;
    if (env.INGEST_API_TOKEN && (await timingSafeEqualStr(token, env.INGEST_API_TOKEN))) return true;
  }
  return Boolean(await verifyCloudflareAccessJwt(request, env));
}

async function authorizeCommand(request, env) {
  return await verifyCloudflareAccessJwt(request, env);
}

function buildSnapshotStatements(db, snap) {
  const stmts = [];
  const serverId = String(snap.server_id || "themeteo-home").slice(0, 64);
  const ts = Number(snap.timestamp_unix) || Math.floor(Date.now() / 1000);
  const tsUtc = String(snap.timestamp_utc || new Date(ts * 1000).toISOString());
  const eventType = String(snap.event_type || "heartbeat");
  const rawStatus = String(snap.status || "ONLINE");
  const slp = snap.sleep || {};
  const hw = snap.hardware || {};
  const net = hw.network || {};
  const isSnooze = slp.is_snooze ? 1 : 0;
  const plannedWakeTs = slp.planned_wake_ts != null ? Number(slp.planned_wake_ts) : null;
  const nowSec = Math.floor(Date.now() / 1000);

  stmts.push(
    db
      .prepare(
        `INSERT INTO server_state (
          server_id, last_seen_ts, last_seen_utc, raw_status, last_event,
          planned_wake_ts, planned_wake_utc, is_snooze, sleep_reason,
          sleep_hw_label, next_run_label, uptime_sec, payload_json, updated_at_ts
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(server_id) DO UPDATE SET
          last_seen_ts = excluded.last_seen_ts,
          last_seen_utc = excluded.last_seen_utc,
          raw_status = excluded.raw_status,
          last_event = excluded.last_event,
          planned_wake_ts = excluded.planned_wake_ts,
          planned_wake_utc = excluded.planned_wake_utc,
          is_snooze = excluded.is_snooze,
          sleep_reason = excluded.sleep_reason,
          sleep_hw_label = excluded.sleep_hw_label,
          next_run_label = excluded.next_run_label,
          uptime_sec = excluded.uptime_sec,
          payload_json = excluded.payload_json,
          updated_at_ts = excluded.updated_at_ts
        WHERE excluded.last_seen_ts >= server_state.last_seen_ts`
      )
      .bind(
        serverId,
        ts,
        tsUtc,
        rawStatus,
        eventType,
        plannedWakeTs,
        slp.planned_wake_utc || null,
        isSnooze,
        slp.reason || null,
        slp.sleep_hw_label || null,
        slp.next_run_label || null,
        snap.uptime_sec != null ? Number(snap.uptime_sec) : null,
        JSON.stringify(snap),
        nowSec
      )
  );

  stmts.push(
    db
      .prepare(
        `INSERT INTO heartbeats (
          server_id, ts, event_type, status, is_snooze, planned_wake_ts,
          cpu_percent, cpu_temp_c, nvme_temp_c, power_limit_w, actual_power_w,
          cpu_freq_avg_ghz, ram_used_gb, ram_total_gb, ram_percent,
          tmpfs_themeteo_mb, net_rx_mbps, net_tx_mbps, block_reason
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
      )
      .bind(
        serverId,
        ts,
        eventType,
        rawStatus,
        isSnooze,
        plannedWakeTs,
        hw.cpu_percent != null ? Number(hw.cpu_percent) : null,
        hw.cpu_temp_c != null ? Number(hw.cpu_temp_c) : null,
        hw.nvme_temp_c != null ? Number(hw.nvme_temp_c) : null,
        hw.power_limit_w != null ? Number(hw.power_limit_w) : null,
        hw.actual_power_w != null ? Number(hw.actual_power_w) : null,
        hw.cpu_freq_avg_ghz != null ? Number(hw.cpu_freq_avg_ghz) : null,
        hw.ram_used_gb != null ? Number(hw.ram_used_gb) : null,
        hw.ram_total_gb != null ? Number(hw.ram_total_gb) : null,
        hw.ram_percent != null ? Number(hw.ram_percent) : null,
        hw.tmpfs_themeteo_mb != null ? Number(hw.tmpfs_themeteo_mb) : null,
        net.rx_mbps != null ? Number(net.rx_mbps) : null,
        net.tx_mbps != null ? Number(net.tx_mbps) : null,
        slp.block_reason || null
      )
  );

  if (["pre_sleep", "post_wake", "sleep_aborted", "boot"].includes(eventType)) {
    if (eventType === "post_wake") {
      // Déduplique côté D1 si un post_wake est déjà enregistré à ±30s
      stmts.push({
        _dedupPostWake: true,
        serverId,
        ts,
        tsUtc,
        sleepHwMode: slp.sleep_hw_mode || null,
        sleepHwLabel: slp.sleep_hw_label || null,
        isSnooze,
        plannedWakeTs,
        actualSleepSec: slp.actual_sleep_sec != null ? Number(slp.actual_sleep_sec) : null,
        nextRunLabel: slp.next_run_label || null,
        reason: slp.reason || null,
      });
    } else {
      stmts.push(
        db
          .prepare(
            `INSERT INTO sleep_events (
              server_id, ts, ts_utc, event_type, sleep_hw_mode, sleep_hw_label,
              is_snooze, planned_wake_ts, actual_sleep_sec, next_run_label, reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`
          )
          .bind(
            serverId,
            ts,
            tsUtc,
            eventType,
            slp.sleep_hw_mode || null,
            slp.sleep_hw_label || null,
            isSnooze,
            plannedWakeTs,
            slp.actual_sleep_sec != null ? Number(slp.actual_sleep_sec) : null,
            slp.next_run_label || null,
            slp.reason || null
          )
      );
    }
  }

  for (const run of snap.recent_runs || []) {
    if (!run || !run.run_id) continue;
    stmts.push(
      db
        .prepare(
          `INSERT INTO pipeline_runs (
            run_id, server_id, started_ts, started_utc, finished_ts, finished_utc,
            duration_sec, status, error_message, models_json, steps_json
          ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
          ON CONFLICT(run_id) DO UPDATE SET
            finished_ts = excluded.finished_ts,
            finished_utc = excluded.finished_utc,
            duration_sec = excluded.duration_sec,
            status = excluded.status,
            error_message = excluded.error_message,
            models_json = excluded.models_json,
            steps_json = excluded.steps_json`
        )
        .bind(
          String(run.run_id),
          serverId,
          Number(run.started_ts) || ts,
          String(run.started_utc || tsUtc),
          Number(run.finished_ts) || ts,
          String(run.finished_utc || tsUtc),
          Number(run.duration_sec) || 0,
          String(run.status || "UNKNOWN"),
          run.error_message || null,
          JSON.stringify(run.models || {}),
          JSON.stringify(run.steps || [])
        )
    );
  }

  for (const lg of snap.error_logs || []) {
    if (!lg || !lg.log_id) continue;
    stmts.push(
      db
        .prepare(
          `INSERT OR IGNORE INTO error_logs (
            log_id, server_id, ts, ts_utc, level, source, message
          ) VALUES (?, ?, ?, ?, ?, ?, ?)`
        )
        .bind(
          String(lg.log_id),
          serverId,
          Number(lg.ts) || ts,
          String(lg.ts_utc || tsUtc),
          String(lg.level || "WARNING"),
          String(lg.source || "themeteo"),
          String(lg.message || "")
        )
    );
  }

  return stmts;
}

function computeEffectiveStatus(stateRow, nowSec, staleOnlineSec, missedWakeGraceSec) {
  if (!stateRow) {
    return {
      effective_status: "WAITING_FIRST_PUSH",
      remaining_wake_sec: null,
      overdue_sec: null,
      stale_sec: null,
    };
  }

  const staleSec = Math.max(0, nowSec - Number(stateRow.last_seen_ts));
  const raw = stateRow.raw_status;
  const plannedWakeTs = stateRow.planned_wake_ts != null ? Number(stateRow.planned_wake_ts) : null;

  if (raw === "SLEEPING") {
    if (plannedWakeTs && nowSec > plannedWakeTs + missedWakeGraceSec) {
      return {
        effective_status: "MISSED_WAKE",
        remaining_wake_sec: 0,
        overdue_sec: nowSec - plannedWakeTs,
        stale_sec: staleSec,
      };
    }
    const rem = plannedWakeTs ? Math.max(0, plannedWakeTs - nowSec) : null;
    return {
      effective_status: stateRow.is_snooze ? "SLEEPING_SNOOZE" : "SLEEPING",
      remaining_wake_sec: rem,
      overdue_sec: plannedWakeTs && nowSec > plannedWakeTs ? nowSec - plannedWakeTs : 0,
      stale_sec: staleSec,
    };
  }

  if (staleSec > staleOnlineSec) {
    return {
      effective_status: "OFFLINE_UNEXPECTED",
      remaining_wake_sec: null,
      overdue_sec: staleSec - staleOnlineSec,
      stale_sec: staleSec,
    };
  }

  return {
    effective_status: raw === "RUNNING" ? "RUNNING" : "ONLINE",
    remaining_wake_sec: null,
    overdue_sec: 0,
    stale_sec: staleSec,
  };
}

function classifyPointState(pt) {
  if (!pt) return "UNKNOWN";
  if (pt.status === "SLEEPING") return pt.is_snooze ? "SLEEPING_SNOOZE" : "SLEEPING";
  if (pt.status === "RUNNING") return "RUNNING";
  return "ONLINE";
}

function buildTimelineSegments(anchor, points, startTs, endTs, staleOnlineSec, missedWakeGraceSec) {
  const events = [];
  if (anchor) {
    events.push({ ...anchor, ts: startTs, _fromAnchor: true });
  }
  for (const p of points) {
    if (p.ts >= startTs && p.ts <= endTs) {
      events.push(p);
    }
  }

  if (events.length === 0) {
    return {
      segments: [{ start_ts: startTs, end_ts: endTs, state: "UNMONITORED" }],
      kpis: { sleeping_pct: 0, running_pct: 0, online_pct: 0, anomaly_pct: 0 },
    };
  }

  const rawSegments = [];
  if (!anchor && events[0].ts > startTs) {
    rawSegments.push({ start_ts: startTs, end_ts: events[0].ts, state: "UNMONITORED" });
  }
  for (let i = 0; i < events.length; i++) {
    const cur = events[i];
    const segStart = Math.max(startTs, cur.ts);
    const segEnd = i + 1 < events.length ? Math.min(endTs, events[i + 1].ts) : endTs;
    if (segEnd <= segStart) continue;

    const st = classifyPointState(cur);
    if (st === "SLEEPING" || st === "SLEEPING_SNOOZE") {
      const wakeTs = cur.planned_wake_ts != null ? Number(cur.planned_wake_ts) : null;
      if (wakeTs && segEnd > wakeTs + missedWakeGraceSec) {
        const splitAt = Math.max(segStart, wakeTs + missedWakeGraceSec);
        if (splitAt > segStart) {
          rawSegments.push({ start_ts: segStart, end_ts: splitAt, state: st });
        }
        rawSegments.push({ start_ts: splitAt, end_ts: segEnd, state: "MISSED_WAKE" });
      } else {
        rawSegments.push({ start_ts: segStart, end_ts: segEnd, state: st });
      }
    } else {
      if (segEnd - segStart > staleOnlineSec) {
        const splitAt = segStart + staleOnlineSec;
        rawSegments.push({ start_ts: segStart, end_ts: splitAt, state: st });
        rawSegments.push({ start_ts: splitAt, end_ts: segEnd, state: "OFFLINE_UNEXPECTED" });
      } else {
        rawSegments.push({ start_ts: segStart, end_ts: segEnd, state: st });
      }
    }
  }

  const merged = [];
  for (const s of rawSegments) {
    const last = merged[merged.length - 1];
    if (last && last.state === s.state && last.end_ts === s.start_ts) {
      last.end_ts = s.end_ts;
    } else {
      merged.push({ ...s });
    }
  }

  let totalSec = 0;
  let sleepSec = 0;
  let runSec = 0;
  let onlineSec = 0;
  let anomalySec = 0;

  for (const s of merged) {
    if (s.state === "UNMONITORED") continue;
    const d = s.end_ts - s.start_ts;
    totalSec += d;
    if (s.state === "SLEEPING" || s.state === "SLEEPING_SNOOZE") sleepSec += d;
    else if (s.state === "RUNNING") runSec += d;
    else if (s.state === "ONLINE") onlineSec += d;
    else anomalySec += d;
  }

  const pct = (v) => (totalSec > 0 ? Math.round((v / totalSec) * 1000) / 10 : 0);

  return {
    segments: merged,
    kpis: {
      sleeping_pct: pct(sleepSec),
      running_pct: pct(runSec),
      online_pct: pct(onlineSec),
      anomaly_pct: pct(anomalySec),
    },
  };
}

function downsamplePoints(points, maxPoints = 1500) {
  if (points.length <= maxPoints) return points;
  const step = Math.ceil(points.length / maxPoints);
  const out = [];
  for (let i = 0; i < points.length; i++) {
    const p = points[i];
    const isTransition = p.event_type && p.event_type !== "heartbeat";
    if (i % step === 0 || isTransition || i === points.length - 1) {
      out.push(p);
    }
  }
  return out;
}

async function expireOldCommands(db, nowSec) {
  await db
    .prepare(
      `UPDATE remote_commands SET status = 'EXPIRED', finished_ts = ?
       WHERE status IN ('PENDING', 'DEFERRED') AND expires_ts < ?`
    )
    .bind(nowSec, nowSec)
    .run();
}

async function getPendingCommandForServer(db, serverId, nowSec) {
  await expireOldCommands(db, nowSec);
  return await db
    .prepare(
      `SELECT cmd_id, server_id, action, target_ref, force, status, created_ts, created_utc, expires_ts
       FROM remote_commands
       WHERE server_id = ? AND status IN ('PENDING', 'DEFERRED') AND expires_ts >= ?
       ORDER BY created_ts ASC LIMIT 1`
    )
    .bind(serverId, nowSec)
    .first();
}

export default {
  async fetch(request, env) {
    const cors = corsHeaders(request, env);
    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: cors });
    }

    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === "GET" && path === "/api/health") {
      return jsonResponse({ ok: true, ts: Math.floor(Date.now() / 1000) }, 200, cors);
    }

    await ensureSchema(env.DB);

    if (request.method === "POST" && path === "/api/ingest") {
      const token = extractBearer(request);
      if (!(await timingSafeEqualStr(token, env.INGEST_API_TOKEN || ""))) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }

      let body;
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ error: "Invalid JSON" }, 400, cors);
      }

      const items = Array.isArray(body?.batch) ? body.batch : [body];
      if (items.length === 0 || items.length > 50) {
        return jsonResponse({ error: "Batch must contain 1..50 snapshots" }, 400, cors);
      }

      const rawStmts = [];
      for (const snap of items) {
        if (!snap || typeof snap !== "object") continue;
        rawStmts.push(...buildSnapshotStatements(env.DB, snap));
      }

      const stmts = [];
      for (const st of rawStmts) {
        if (st && st._dedupPostWake) {
          const existing = await env.DB.prepare(
            `SELECT id FROM sleep_events
             WHERE server_id = ? AND event_type = 'post_wake' AND ABS(ts - ?) <= 30
             ORDER BY ts DESC LIMIT 1`
          )
            .bind(st.serverId, st.ts)
            .first();
          if (existing) {
            stmts.push(
              env.DB
                .prepare(
                  `UPDATE sleep_events
                   SET ts = ?, ts_utc = ?, actual_sleep_sec = COALESCE(?, actual_sleep_sec)
                   WHERE id = ?`
                )
                .bind(st.ts, st.tsUtc, st.actualSleepSec, existing.id)
            );
          } else {
            stmts.push(
              env.DB
                .prepare(
                  `INSERT INTO sleep_events (
                    server_id, ts, ts_utc, event_type, sleep_hw_mode, sleep_hw_label,
                    is_snooze, planned_wake_ts, actual_sleep_sec, next_run_label, reason
                  ) VALUES (?, ?, ?, 'post_wake', ?, ?, ?, ?, ?, ?, ?)`
                )
                .bind(
                  st.serverId,
                  st.ts,
                  st.tsUtc,
                  st.sleepHwMode,
                  st.sleepHwLabel,
                  st.isSnooze,
                  st.plannedWakeTs,
                  st.actualSleepSec,
                  st.nextRunLabel,
                  st.reason
                )
            );
          }
        } else {
          stmts.push(st);
        }
      }

      if (stmts.length > 0) {
        await env.DB.batch(stmts);
      }

      const lastSnap = items[items.length - 1] || {};
      const sid = String(lastSnap.server_id || "themeteo-home").slice(0, 64);
      const nowSec = Math.floor(Date.now() / 1000);
      const snapTs = Number(lastSnap.timestamp_unix) || nowSec;

      // Confirme automatiquement un REBOOT en cours dès que le serveur revient après redémarrage
      const execReboot = await env.DB.prepare(
        `SELECT cmd_id, claimed_ts FROM remote_commands
         WHERE server_id = ? AND action = 'REBOOT' AND status = 'EXECUTING'
         ORDER BY created_ts DESC LIMIT 1`
      )
        .bind(sid)
        .first();
      if (execReboot) {
        const bootTs = lastSnap.uptime_sec != null ? snapTs - Number(lastSnap.uptime_sec) : null;
        const confirmed =
          lastSnap.event_type === "boot" ||
          (bootTs != null && execReboot.claimed_ts && bootTs >= Number(execReboot.claimed_ts) - 30);
        if (confirmed) {
          await env.DB
            .prepare(
              `UPDATE remote_commands
               SET status = 'SUCCEEDED', finished_ts = ?, result_message = 'Redémarrage confirmé — serveur de retour en ligne.'
               WHERE cmd_id = ?`
            )
            .bind(nowSec, execReboot.cmd_id)
            .run();
        }
      }

      const pendingCommand = await getPendingCommandForServer(env.DB, sid, nowSec);
      return jsonResponse(
        {
          ok: true,
          ingested: items.length,
          statements: stmts.length,
          pending_command: pendingCommand || null,
        },
        200,
        cors
      );
    }

    if (request.method === "POST" && path === "/api/commands") {
      const accessAuth = await authorizeCommand(request, env);
      if (!accessAuth) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }
      let body;
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ error: "Invalid JSON" }, 400, cors);
      }

      const action = String(body?.action || "").toUpperCase();
      if (!["REBOOT", "GIT_PULL", "GIT_ROLLBACK"].includes(action)) {
        return jsonResponse({ error: "Action invalide (REBOOT, GIT_PULL, GIT_ROLLBACK)" }, 400, cors);
      }
      const targetRef = body?.target_ref != null ? String(body.target_ref).trim() : null;
      if (action === "GIT_ROLLBACK" && (!targetRef || !/^[0-9a-fA-F]{7,40}$/.test(targetRef))) {
        return jsonResponse({ error: "SHA de rollback invalide (7..40 caractères hexadécimaux requis)" }, 400, cors);
      }

      const serverId = String(body?.server_id || "themeteo-home").slice(0, 64);
      const force = body?.force ? 1 : 0;
      const nowSec = Math.floor(Date.now() / 1000);
      await expireOldCommands(env.DB, nowSec);

      const active = await env.DB.prepare(
        `SELECT cmd_id, action, status FROM remote_commands
         WHERE server_id = ? AND (
           status IN ('PENDING', 'DEFERRED')
           OR (status = 'EXECUTING' AND COALESCE(claimed_ts, created_ts) > ?)
         )
         LIMIT 1`
      )
        .bind(serverId, nowSec - 1800)
        .first();

      if (active) {
        return jsonResponse(
          { error: `Une commande (${active.action} / ${active.status}) est déjà en cours ou en attente.` },
          409,
          cors
        );
      }

      const cmdId = crypto.randomUUID();
      const createdUtc = new Date(nowSec * 1000).toISOString();
      const expiresTs = nowSec + 86400;
      const requestedBy = accessAuth.email;

      await env.DB
        .prepare(
          `INSERT INTO remote_commands (
            cmd_id, server_id, action, target_ref, force, status,
            created_ts, created_utc, expires_ts, requested_by
          ) VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?)`
        )
        .bind(cmdId, serverId, action, targetRef, force, nowSec, createdUtc, expiresTs, requestedBy)
        .run();

      return jsonResponse(
        {
          ok: true,
          command: {
            cmd_id: cmdId,
            server_id: serverId,
            action,
            target_ref: targetRef,
            force,
            status: "PENDING",
            created_ts: nowSec,
            created_utc: createdUtc,
            expires_ts: expiresTs,
          },
        },
        201,
        cors
      );
    }

    if (request.method === "POST" && path === "/api/commands/cancel") {
      const accessAuth = await authorizeCommand(request, env);
      if (!accessAuth) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }
      let body;
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ error: "Invalid JSON" }, 400, cors);
      }
      const cmdId = String(body?.cmd_id || "").trim();
      if (!cmdId) {
        return jsonResponse({ error: "cmd_id requis" }, 400, cors);
      }
      const nowSec = Math.floor(Date.now() / 1000);
      const res = await env.DB
        .prepare(
          `UPDATE remote_commands
           SET status = 'CANCELLED', finished_ts = ?, result_message = 'Annulée depuis le dashboard.'
           WHERE cmd_id = ? AND status IN ('PENDING', 'DEFERRED')`
        )
        .bind(nowSec, cmdId)
        .run();
      if (!res?.meta?.changes) {
        return jsonResponse({ error: "Commande introuvable ou déjà en cours d'exécution." }, 409, cors);
      }
      return jsonResponse({ ok: true, cmd_id: cmdId, status: "CANCELLED" }, 200, cors);
    }

    if (request.method === "GET" && path === "/api/commands/poll") {
      const token = extractBearer(request);
      if (!(await timingSafeEqualStr(token, env.INGEST_API_TOKEN || ""))) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }
      const sid = String(url.searchParams.get("server_id") || "themeteo-home").slice(0, 64);
      const nowSec = Math.floor(Date.now() / 1000);
      const pendingCommand = await getPendingCommandForServer(env.DB, sid, nowSec);
      return jsonResponse({ ok: true, pending_command: pendingCommand || null }, 200, cors);
    }

    if (request.method === "POST" && path === "/api/commands/ack") {
      const token = extractBearer(request);
      if (!(await timingSafeEqualStr(token, env.INGEST_API_TOKEN || ""))) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }
      let body;
      try {
        body = await request.json();
      } catch {
        return jsonResponse({ error: "Invalid JSON" }, 400, cors);
      }
      const cmdId = String(body?.cmd_id || "").trim();
      const status = String(body?.status || "").toUpperCase();
      if (!cmdId || !["DEFERRED", "EXECUTING", "SUCCEEDED", "FAILED"].includes(status)) {
        return jsonResponse({ error: "cmd_id ou status invalide" }, 400, cors);
      }

      const nowSec = Math.floor(Date.now() / 1000);
      const resMsg = body?.result_message != null ? String(body.result_message).slice(0, 1000) : null;
      const outLog = body?.output_log != null ? String(body.output_log).slice(0, 12000) : null;
      const oldCommit = body?.old_commit != null ? String(body.old_commit).slice(0, 64) : null;
      const newCommit = body?.new_commit != null ? String(body.new_commit).slice(0, 64) : null;

      if (status === "EXECUTING") {
        const res = await env.DB
          .prepare(
            `UPDATE remote_commands
             SET status = 'EXECUTING', claimed_ts = ?, result_message = COALESCE(?, result_message), old_commit = COALESCE(?, old_commit)
             WHERE cmd_id = ? AND status IN ('PENDING', 'DEFERRED') AND expires_ts >= ?`
          )
          .bind(nowSec, resMsg, oldCommit, cmdId, nowSec)
          .run();
        if (!res?.meta?.changes) {
          return jsonResponse({ ok: false, cancelled: true, error: "Commande annulée ou expirée" }, 409, cors);
        }
        return jsonResponse({ ok: true, cmd_id: cmdId, status: "EXECUTING" }, 200, cors);
      }

      if (status === "DEFERRED") {
        await env.DB
          .prepare(
            `UPDATE remote_commands SET status = 'DEFERRED', result_message = COALESCE(?, result_message)
             WHERE cmd_id = ? AND status IN ('PENDING', 'DEFERRED')`
          )
          .bind(resMsg, cmdId)
          .run();
        return jsonResponse({ ok: true, cmd_id: cmdId, status: "DEFERRED" }, 200, cors);
      }

      await env.DB
        .prepare(
          `UPDATE remote_commands
           SET status = ?, finished_ts = ?, result_message = ?, output_log = ?,
               old_commit = COALESCE(?, old_commit), new_commit = COALESCE(?, new_commit)
           WHERE cmd_id = ?`
        )
        .bind(status, nowSec, resMsg, outLog, oldCommit, newCommit, cmdId)
        .run();
      return jsonResponse({ ok: true, cmd_id: cmdId, status }, 200, cors);
    }

    if (request.method === "GET" && path === "/api/dashboard") {
      if (!(await authorizeRead(request, env))) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }

      const rangeParam = url.searchParams.get("range") || "24h";
      const rangeMap = { "24h": 86400, "7d": 7 * 86400, "30d": 30 * 86400 };
      const windowSec = rangeMap[rangeParam] || 86400;

      const staleOnlineSec = Number(env.STALE_ONLINE_SEC || 900);
      const missedWakeGraceSec = Number(env.MISSED_WAKE_GRACE_SEC || 900);
      const nowSec = Math.floor(Date.now() / 1000);
      const startTs = nowSec - windowSec;

      const requestedServerId = url.searchParams.get("server_id");
      const stateRow = requestedServerId
        ? await env.DB.prepare("SELECT * FROM server_state WHERE server_id = ?").bind(requestedServerId).first()
        : await env.DB.prepare("SELECT * FROM server_state ORDER BY last_seen_ts DESC LIMIT 1").first();

      if (!stateRow) {
        return jsonResponse(
          {
            server_id: requestedServerId || "themeteo-home",
            now_ts: nowSec,
            range: rangeParam,
            effective_status: "WAITING_FIRST_PUSH",
            remaining_wake_sec: null,
            overdue_sec: null,
            stale_sec: null,
            latest: null,
            timeline: { start_ts: startTs, end_ts: nowSec, segments: [], kpis: { sleeping_pct: 0, running_pct: 0, online_pct: 0, anomaly_pct: 0 } },
            series: [],
            runs: [],
            sleep_events: [],
            error_logs: [],
          },
          200,
          cors
        );
      }

      const sid = stateRow.server_id;
      const statusInfo = computeEffectiveStatus(stateRow, nowSec, staleOnlineSec, missedWakeGraceSec);

      const [anchorRow, hbRes, runsRes, sleepRes, logsRes, cmdsRes] = await Promise.all([
        env.DB.prepare(
          `SELECT ts, event_type, status, is_snooze, planned_wake_ts
           FROM heartbeats WHERE server_id = ? AND ts < ? ORDER BY ts DESC LIMIT 1`
        )
          .bind(sid, startTs)
          .first(),
        env.DB.prepare(
          `SELECT ts, event_type, status, is_snooze, planned_wake_ts,
                  cpu_percent, cpu_temp_c, nvme_temp_c, power_limit_w, actual_power_w,
                  cpu_freq_avg_ghz, ram_used_gb, ram_total_gb, ram_percent,
                  tmpfs_themeteo_mb, net_rx_mbps, net_tx_mbps
           FROM heartbeats WHERE server_id = ? AND ts >= ? ORDER BY ts ASC`
        )
          .bind(sid, startTs)
          .all(),
        env.DB.prepare(
          `SELECT run_id, started_ts, started_utc, finished_ts, finished_utc,
                  duration_sec, status, error_message, models_json, steps_json
           FROM pipeline_runs WHERE server_id = ? ORDER BY finished_ts DESC LIMIT 20`
        )
          .bind(sid)
          .all(),
        env.DB.prepare(
          `SELECT ts, ts_utc, event_type, sleep_hw_mode, sleep_hw_label,
                  is_snooze, planned_wake_ts, actual_sleep_sec, next_run_label, reason
           FROM sleep_events WHERE server_id = ? ORDER BY ts DESC LIMIT 20`
        )
          .bind(sid)
          .all(),
        env.DB.prepare(
          `SELECT log_id, ts, ts_utc, level, source, message
           FROM error_logs WHERE server_id = ? ORDER BY ts DESC LIMIT 30`
        )
          .bind(sid)
          .all(),
        env.DB.prepare(
          `SELECT cmd_id, server_id, action, target_ref, force, status,
                  created_ts, created_utc, expires_ts, claimed_ts, finished_ts,
                  requested_by, old_commit, new_commit, result_message, output_log
           FROM remote_commands WHERE server_id = ? ORDER BY created_ts DESC, rowid DESC LIMIT 15`
        )
          .bind(sid)
          .all(),
      ]);

      const rawPoints = hbRes.results || [];
      const timelineData = buildTimelineSegments(
        anchorRow,
        rawPoints,
        startTs,
        nowSec,
        staleOnlineSec,
        missedWakeGraceSec
      );

      let latestPayload = null;
      try {
        latestPayload = JSON.parse(stateRow.payload_json);
      } catch {
        latestPayload = null;
      }

      const runs = (runsRes.results || []).map((r) => ({
        run_id: r.run_id,
        started_ts: r.started_ts,
        started_utc: r.started_utc,
        finished_ts: r.finished_ts,
        finished_utc: r.finished_utc,
        duration_sec: r.duration_sec,
        status: r.status,
        error_message: r.error_message,
        models: JSON.parse(r.models_json || "{}"),
        steps: JSON.parse(r.steps_json || "[]"),
      }));

      return jsonResponse(
        {
          server_id: sid,
          now_ts: nowSec,
          range: rangeParam,
          last_seen_ts: stateRow.last_seen_ts,
          last_seen_utc: stateRow.last_seen_utc,
          ...statusInfo,
          latest: latestPayload,
          timeline: {
            start_ts: startTs,
            end_ts: nowSec,
            segments: timelineData.segments,
            kpis: timelineData.kpis,
          },
          series: downsamplePoints(rawPoints, 1500),
          runs,
          sleep_events: sleepRes.results || [],
          error_logs: logsRes.results || [],
          commands: cmdsRes.results || [],
        },
        200,
        cors
      );
    }

    if (request.method === "GET" && path === "/api/runs") {
      if (!(await authorizeRead(request, env))) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }
      const limit = Math.min(100, Math.max(1, Number(url.searchParams.get("limit") || 30)));
      const res = await env.DB.prepare(
        `SELECT run_id, server_id, started_ts, started_utc, finished_ts, finished_utc,
                duration_sec, status, error_message, models_json, steps_json
         FROM pipeline_runs ORDER BY finished_ts DESC LIMIT ?`
      )
        .bind(limit)
        .all();
      return jsonResponse({ runs: res.results || [] }, 200, cors);
    }

    if (request.method === "GET" && path === "/api/logs") {
      if (!(await authorizeRead(request, env))) {
        return jsonResponse({ error: "Unauthorized" }, 401, cors);
      }
      const limit = Math.min(100, Math.max(1, Number(url.searchParams.get("limit") || 50)));
      const res = await env.DB.prepare(
        `SELECT log_id, server_id, ts, ts_utc, level, source, message
         FROM error_logs ORDER BY ts DESC LIMIT ?`
      )
        .bind(limit)
        .all();
      return jsonResponse({ logs: res.results || [] }, 200, cors);
    }

    return jsonResponse({ error: "Not Found" }, 404, cors);
  },

  async scheduled(_controller, env, _ctx) {
    await ensureSchema(env.DB);
    const retentionDays = Math.max(7, Number(env.RETENTION_DAYS || 90));
    const cutoffTs = Math.floor(Date.now() / 1000) - retentionDays * 86400;
    await env.DB.batch([
      env.DB.prepare("DELETE FROM heartbeats WHERE ts < ?").bind(cutoffTs),
      env.DB.prepare("DELETE FROM sleep_events WHERE ts < ?").bind(cutoffTs),
      env.DB.prepare("DELETE FROM error_logs WHERE ts < ?").bind(cutoffTs),
      env.DB.prepare("DELETE FROM pipeline_runs WHERE finished_ts < ?").bind(cutoffTs),
      env.DB.prepare("DELETE FROM remote_commands WHERE created_ts < ?").bind(cutoffTs),
    ]);
  },
};
