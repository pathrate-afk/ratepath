/**
 * RatePath (ريت باث) — Cloudflare Pages Edge Security, Clean Bilingual Routing & Anti-Stale Cache Middleware
 * 1. Blocks direct access to local helper files (e.g. `/server.py`) with HTTP 404.
 * 2. Serves `/ar` and `/en` cleanly without stripping language context via 308 redirect.
 * 3. Enforces `no-cache` on `/sw.js`, HTML, JS, and CSS so Cloudflare's 4h Browser Cache TTL never serves stale UI.
 */

const RATE_LIMIT_MAX_PER_MIN = 60;
const WEBHOOK_PATHS = new Set(["/api/nowpayments-webhook", "/api/telegram-webhook"]);

async function checkApiRateLimit(request, env) {
  const redisUrl = String(env?.UPSTASH_REDIS_REST_URL || "").trim().replace(/\/+$/, "");
  const redisToken = String(env?.UPSTASH_REDIS_REST_TOKEN || "").trim();
  if (!redisUrl || !redisToken || redisUrl.toLowerCase() === "placeholder" || redisToken.toLowerCase() === "placeholder") {
    return { limited: false };
  }
  const ip =
    request.headers.get("CF-Connecting-IP") ||
    (request.headers.get("X-Forwarded-For") || "").split(",")[0].trim() ||
    "unknown";
  const minuteBucket = Math.floor(Date.now() / 60000);
  const key = `rl:${ip}:${minuteBucket}`;
  try {
    const init = {
      method: "POST",
      headers: {
        Authorization: `Bearer ${redisToken}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify([
        ["INCR", key],
        ["EXPIRE", key, 60],
      ]),
    };
    if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
      init.signal = AbortSignal.timeout(1500);
    }
    const resp = await fetch(`${redisUrl}/pipeline`, init);
    if (!resp.ok) return { limited: false };
    const data = await resp.json();
    const count = Number(data?.[0]?.result);
    if (Number.isFinite(count) && count > RATE_LIMIT_MAX_PER_MIN) {
      return { limited: true, count };
    }
  } catch {
    // Fail open when Upstash is unavailable
  }
  return { limited: false };
}

export async function onRequest(context) {
  const url = new URL(context.request.url);
  const p = url.pathname.toLowerCase();

  if (p.endsWith(".py")) {
    return new Response("Not Found", {
      status: 404,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex",
      },
    });
  }

  if (p.startsWith("/api/") && !WEBHOOK_PATHS.has(p) && context.request.method !== "OPTIONS") {
    const rl = await checkApiRateLimit(context.request, context.env);
    if (rl.limited) {
      return new Response(JSON.stringify({ ok: false, error: "rate_limit_exceeded" }), {
        status: 429,
        headers: {
          "Content-Type": "application/json; charset=utf-8",
          "Cache-Control": "no-store",
          "Retry-After": "60",
          "X-Content-Type-Options": "nosniff",
          "X-Robots-Tag": "noindex",
        },
      });
    }
  }

  let resp;
  if ((p === "/ar" || p === "/ar/" || p === "/en" || p === "/en/") && context.env?.ASSETS?.fetch) {
    const rootUrl = new URL("/", url.origin);
    resp = await context.env.ASSETS.fetch(new Request(rootUrl, context.request));
  } else {
    resp = await context.next();
  }

  // Prevent Cloudflare 4-hour Browser Cache TTL from overriding max-age=0 on SW, HTML, JS & CSS
  const isSw = p === "/sw.js";
  const isFreshAsset =
    p === "/" ||
    p === "/ar" ||
    p === "/ar/" ||
    p === "/en" ||
    p === "/en/" ||
    p.endsWith(".html") ||
    p.endsWith(".js") ||
    p.endsWith(".css");

  if (isSw || isFreshAsset) {
    const nextResp = new Response(resp.body, resp);
    nextResp.headers.set(
      "Cache-Control",
      isSw ? "no-cache, no-store, must-revalidate" : "no-cache, must-revalidate"
    );
    return nextResp;
  }

  return resp;
}
