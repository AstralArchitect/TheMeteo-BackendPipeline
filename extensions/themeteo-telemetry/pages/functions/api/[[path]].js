/**
 * Cloudflare Pages Function — Proxy same-origin sécurisé vers le Worker API.
 * Protégé par Cloudflare Access (Zero Trust) côté Pages.
 */

const JWKS_CACHE = {
  domain: "",
  fetchedAt: 0,
  keys: new Map(),
};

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

async function verifyAccessJwtIfConfigured(request, env) {
  const teamDomain = (env.CF_ACCESS_TEAM_DOMAIN || "").trim().replace(/^https?:\/\//, "").replace(/\/+$/, "");
  const expectedAudRaw = (env.CF_ACCESS_AUD || "").trim();
  if (!teamDomain || !expectedAudRaw) {
    return { ok: false, reason: "Cloudflare Access not configured (fail-closed)" };
  }
  const expectedAuds = expectedAudRaw.split(",").map((s) => s.trim()).filter(Boolean);
  if (expectedAuds.length === 0) {
    return { ok: false, reason: "Cloudflare Access AUD missing (fail-closed)" };
  }

  const token = request.headers.get("Cf-Access-Jwt-Assertion") || "";
  if (!token) return { ok: false, reason: "Missing Cf-Access-Jwt-Assertion header" };

  const parts = token.split(".");
  if (parts.length !== 3) return { ok: false, reason: "Malformed JWT" };

  try {
    const header = JSON.parse(new TextDecoder().decode(base64UrlToUint8Array(parts[0])));
    const payload = JSON.parse(new TextDecoder().decode(base64UrlToUint8Array(parts[1])));
    const nowSec = Math.floor(Date.now() / 1000);

    if (typeof payload.exp !== "number" || payload.exp < nowSec) {
      return { ok: false, reason: "Expired Access JWT" };
    }
    const audList = Array.isArray(payload.aud) ? payload.aud : [payload.aud];
    if (!audList.some((a) => expectedAuds.includes(a))) {
      return { ok: false, reason: "Invalid Access AUD" };
    }
    const expectedIss = `https://${teamDomain}`;
    if (payload.iss && payload.iss !== expectedIss) {
      return { ok: false, reason: "Invalid Access Issuer" };
    }

    const nowMs = Date.now();
    if (JWKS_CACHE.domain !== teamDomain || nowMs - JWKS_CACHE.fetchedAt > 3600_000 || !JWKS_CACHE.keys.has(header.kid)) {
      const certsResp = await fetch(`https://${teamDomain}/cdn-cgi/access/certs`);
      if (!certsResp.ok) return { ok: false, reason: "Failed to fetch Access JWKS" };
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
    if (!pubKey) return { ok: false, reason: "Unknown JWKS kid" };

    const signedData = new TextEncoder().encode(`${parts[0]}.${parts[1]}`);
    const sigBytes = base64UrlToUint8Array(parts[2]);
    const valid = await crypto.subtle.verify("RSASSA-PKCS1-v1_5", pubKey, sigBytes, signedData);
    return valid ? { ok: true } : { ok: false, reason: "Invalid JWT signature" };
  } catch {
    return { ok: false, reason: "JWT verification error" };
  }
}

export async function onRequest(context) {
  const { request, env } = context;
  const reqUrl = new URL(request.url);
  const path = reqUrl.pathname;

  const isReadMethod = request.method === "GET" || request.method === "HEAD";
  const isAllowedPost =
    request.method === "POST" && (path === "/api/commands" || path === "/api/commands/cancel");

  if (!isReadMethod && !isAllowedPost) {
    const status = request.method === "POST" ? 403 : 405;
    return new Response(JSON.stringify({ error: status === 403 ? "Forbidden" : "Method Not Allowed" }), {
      status,
      headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
    });
  }

  const accessCheck = await verifyAccessJwtIfConfigured(request, env);
  if (!accessCheck.ok) {
    return new Response(JSON.stringify({ error: "Forbidden", detail: accessCheck.reason }), {
      status: 403,
      headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
    });
  }

  const targetHeaders = new Headers();
  targetHeaders.set("Accept", "application/json");
  if (env.READ_API_TOKEN) {
    targetHeaders.set("Authorization", `Bearer ${env.READ_API_TOKEN}`);
  }
  const accessJwt = request.headers.get("Cf-Access-Jwt-Assertion");
  if (accessJwt) {
    targetHeaders.set("Cf-Access-Jwt-Assertion", accessJwt);
  }
  const accessEmail = request.headers.get("Cf-Access-Authenticated-User-Email");
  if (accessEmail) {
    targetHeaders.set("Cf-Access-Authenticated-User-Email", accessEmail);
  }

  const fetchOpts = {
    method: request.method,
    headers: targetHeaders,
  };
  if (isAllowedPost) {
    targetHeaders.set("Content-Type", request.headers.get("Content-Type") || "application/json");
    fetchOpts.body = await request.text();
  }

  let upstreamResp;
  if (env.TELEMETRY_WORKER) {
    const internalUrl = `https://telemetry-worker${reqUrl.pathname}${reqUrl.search}`;
    upstreamResp = await env.TELEMETRY_WORKER.fetch(internalUrl, fetchOpts);
  } else {
    const base = (env.WORKER_API_URL || "").trim().replace(/\/+$/, "");
    if (!base) {
      return new Response(
        JSON.stringify({ error: "Configuration manquante : WORKER_API_URL ou Service Binding TELEMETRY_WORKER requis." }),
        { status: 500, headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" } }
      );
    }
    const targetUrl = `${base}${reqUrl.pathname}${reqUrl.search}`;
    upstreamResp = await fetch(targetUrl, fetchOpts);
  }

  const respHeaders = new Headers(upstreamResp.headers);
  respHeaders.set("Cache-Control", "no-store");
  return new Response(upstreamResp.body, {
    status: upstreamResp.status,
    headers: respHeaders,
  });
}
