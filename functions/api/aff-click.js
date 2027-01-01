/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `POST /api/aff-click`
 *
 * Privacy-preserving aggregate click counter for labelled affiliate partner cards.
 * Increments strictly `rp:aff:<partner>:<yyyymmdd>` in Upstash Redis — stores ZERO personal data
 * (no IP, no User-Agent, no cookies, no user IDs, no referrer).
 */

const ALLOWED_ORIGINS = new Set([
  "https://ratepathlive.com",
  "https://www.ratepathlive.com",
  "https://web.telegram.org",
]);

export const ALLOWED_AFFILIATE_PARTNERS = Object.freeze(
  new Set([
    "bybit",
    "okx",
    "mexc",
    "bitget",
    "binance",
    "kraken",
    "coinbase",
    "exness",
    "tradingview",
    "pionex",
    "threecommas",
    "cryptohopper",
    "ledger",
    "wise",
    "remitly",
  ])
);

const MAX_BODY_BYTES = 1024;
const COUNTER_TTL_SECONDS = 34560000; // 400 days retention for aggregate daily totals

function buildCorsHeaders(request) {
  const origin = String(request?.headers?.get("Origin") || "").trim();
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex",
    Vary: "Origin",
  };
  if (ALLOWED_ORIGINS.has(origin)) {
    headers["Access-Control-Allow-Origin"] = origin;
    headers["Access-Control-Allow-Methods"] = "POST, OPTIONS";
    headers["Access-Control-Allow-Headers"] = "Content-Type";
  }
  return headers;
}

export function normalizeAffiliatePartnerId(raw) {
  const clean = String(raw || "").trim().toLowerCase();
  return ALLOWED_AFFILIATE_PARTNERS.has(clean) ? clean : null;
}

export async function recordAffiliateClick(
  partnerRaw,
  env,
  fetchImpl = fetch,
  nowDate = new Date()
) {
  const partner = normalizeAffiliatePartnerId(partnerRaw);
  if (!partner) {
    return { ok: false, status: 400, error: "invalid_partner" };
  }

  const day = nowDate.toISOString().slice(0, 10).replace(/-/g, "");
  const key = `rp:aff:${partner}:${day}`;

  const redisUrl = String(env?.UPSTASH_REDIS_REST_URL || "").trim().replace(/\/+$/, "");
  const redisToken = String(env?.UPSTASH_REDIS_REST_TOKEN || "").trim();
  if (
    !redisUrl ||
    !redisToken ||
    redisUrl.toLowerCase() === "placeholder" ||
    redisToken.toLowerCase() === "placeholder"
  ) {
    return { ok: true, status: 200, partner, day, key, counted: false };
  }

  try {
    const init = {
      method: "POST",
      headers: {
        Authorization: `Bearer ${redisToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify([
        ["INCR", key],
        ["EXPIRE", key, COUNTER_TTL_SECONDS],
      ]),
    };
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
      init.signal = AbortSignal.timeout(2500);
    }
    const resp = await fetchImpl(`${redisUrl}/pipeline`, init);
    if (!resp.ok) {
      return { ok: true, status: 200, partner, day, key, counted: false };
    }
    const data = await resp.json();
    const count = Number(data?.[0]?.result);
    return {
      ok: true,
      status: 200,
      partner,
      day,
      key,
      counted: Number.isFinite(count),
      count: Number.isFinite(count) ? count : null,
    };
  } catch {
    // Fail open — click tracking must never break user navigation
    return { ok: true, status: 200, partner, day, key, counted: false };
  }
}

export async function onRequestOptions(context) {
  return new Response(null, { status: 204, headers: buildCorsHeaders(context.request) });
}

export async function onRequestPost(context) {
  const headers = buildCorsHeaders(context.request);
  const contentLength = Number(context.request.headers.get("content-length") || 0);
  if (Number.isFinite(contentLength) && contentLength > MAX_BODY_BYTES) {
    return new Response(JSON.stringify({ ok: false, error: "payload_too_large" }), {
      status: 413,
      headers,
    });
  }

  let partnerRaw = "";
  try {
    const rawText = await context.request.text();
    if (new TextEncoder().encode(rawText).byteLength > MAX_BODY_BYTES) {
      return new Response(JSON.stringify({ ok: false, error: "payload_too_large" }), {
        status: 413,
        headers,
      });
    }
    const body = rawText.trim() ? JSON.parse(rawText) : {};
    partnerRaw = body?.partner;
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "invalid_json" }), {
      status: 400,
      headers,
    });
  }

  const res = await recordAffiliateClick(partnerRaw, context.env, fetch);
  return new Response(
    JSON.stringify(
      res.ok
        ? { ok: true, partner: res.partner, day: res.day, counted: res.counted }
        : { ok: false, error: res.error }
    ),
    { status: res.status, headers }
  );
}
