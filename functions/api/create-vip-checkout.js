/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `POST /api/create-vip-checkout`
 *
 * Creates a live VIP invoice ($5 / 30 days or $39 / 365 days) via NOWPayments (`POST /v1/invoice`)
 * settled directly into the owner's configured NOWPayments payout USDT wallet,
 * and logs a `waiting` subscription record in Supabase `public.vip_subscriptions`.
 *
 * Required Cloudflare Pages Secrets:
 * - `NOWPAYMENTS_API_KEY` (from NOWPayments Dashboard -> Store Settings -> API Keys)
 * - `SUPABASE_URL`, `SUPABASE_KEY` (service/secret key for server-side subscription logging)
 * - `PUBLIC_SITE_URL` (e.g. https://yourdomain.com)
 */

const PLAN_PRICING = Object.freeze({
  monthly_business_vip: {
    priceUsd: 5,
    durationDays: 30,
    orderPrefix: "RPVIP",
    planCode: "vip5",
    resolvedTier: "monthly_business_vip",
    descAr: "اشتراك ريت باث Business VIP + البوت الشخصي (30 يوماً)",
    descEn: "RatePath Business VIP + Personal Bot (30 Days)",
  },
  yearly_business_vip: {
    priceUsd: 39,
    durationDays: 365,
    orderPrefix: "RPVIP1Y",
    planCode: "vip39",
    resolvedTier: "monthly_business_vip",
    descAr: "اشتراك ريت باث Business VIP + البوت الشخصي (سنة كاملة)",
    descEn: "RatePath Business VIP + Personal Bot (1 Year)",
  },
});
const ALLOWED_USDT_NETWORKS = new Set([
  "usdtbsc",   // USDT BEP-20 (BNB Smart Chain — default, ultra-low fees)
  "usdtton",   // USDT TON (Telegram native network — ultra-low fees)
  "usdtsol",   // USDT Solana
  "usdtarb",   // USDT Arbitrum
  "usdtmatic", // USDT Polygon
  "usdttrc20", // USDT TRC-20 (TRON — higher network fee)
]);

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex",
};
const SUPABASE_SERVER_UA = "RatePath-Edge/2.0 (server)";

function withTimeout(init = {}, ms = 10000) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return { ...init, signal: AbortSignal.timeout(ms) };
  }
  return init;
}

export function normalizePayCurrency(raw) {
  const cleaned = String(raw || "usdtbsc").trim().toLowerCase();
  return ALLOWED_USDT_NETWORKS.has(cleaned) ? cleaned : "usdtbsc";
}

export function normalizePaymentMethod(raw) {
  const s = String(raw || "usdt").trim().toLowerCase();
  if (s === "card" || s === "fiat" || s === "visa" || s === "mastercard") {
    return "card";
  }
  if (s === "crypto" || s === "multi" || s === "coins" || s === "any") {
    return "crypto";
  }
  return "usdt";
}

export function generateOrderId(prefix = "RPVIP", telegramUserId = null, planTier = "monthly_business_vip") {
  const unixTs = Math.floor(Date.now() / 1000);
  const cleanTg = String(telegramUserId || "").trim().replace(/^@/, "");
  if (/^\d{5,20}$/.test(cleanTg)) {
    return `${cleanTg}_${PLAN_PRICING[normalizePlanTier(planTier)].planCode}_${unixTs}`;
  }
  const rand = crypto.randomUUID().replace(/-/g, "").slice(0, 12).toUpperCase();
  return `${prefix}-${Date.now().toString(36).toUpperCase()}-${rand}`;
}

export function normalizePlanTier(raw) {
  const s = String(raw || "monthly_business_vip").trim().toLowerCase();
  if (s === "yearly_business_vip") return s;
  // Retired plans (Pro, 2-month pass) still requested by old links and cached pages buy the monthly VIP
  return "monthly_business_vip";
}

export async function createVipCheckoutSession(body, env, fetchImpl = fetch) {
  const apiKey = String(env?.NOWPAYMENTS_API_KEY || "").trim();
  if (!apiKey || apiKey.toLowerCase() === "placeholder") {
    return {
      status: 503,
      payload: {
        ok: false,
        error: "nowpayments_not_configured",
        message: "NOWPayments API key is not configured on Cloudflare Pages yet.",
      },
    };
  }

  const lang = String(body?.lang || "ar").toLowerCase() === "en" ? "en" : "ar";
  const paymentMethod = normalizePaymentMethod(body?.payment_method);
  const requestedTier = normalizePlanTier(body?.plan_tier);
  // NOWPayments fiat/card gateways enforce a ~$18 USD minimum, so a card can only buy the yearly plan
  const billingPlanKey =
    paymentMethod === "card" && requestedTier === "monthly_business_vip"
      ? "yearly_business_vip"
      : requestedTier;
  const planSpec = PLAN_PRICING[billingPlanKey] || PLAN_PRICING.monthly_business_vip;
  const planTier = planSpec.resolvedTier;
  const priceUsd = planSpec.priceUsd;
  const durationDays = planSpec.durationDays;
  const omitPayCurrency = paymentMethod === "card" || paymentMethod === "crypto";
  const payCurrency = omitPayCurrency ? null : normalizePayCurrency(body?.pay_currency);
  const rawEmail = String(body?.email || "").trim().toLowerCase();
  const userEmail = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(rawEmail) ? rawEmail : null;
  const rawTgId = String(body?.telegram_user_id || "").trim().replace(/^@/, "");
  const telegramUserId = /^\d{5,20}$/.test(rawTgId) ? rawTgId : null;

  const siteBase = String(env?.PUBLIC_SITE_URL || "https://ratepathlive.com")
    .trim()
    .replace(/\/+$/, "");
  const orderId = generateOrderId(planSpec.orderPrefix, telegramUserId, billingPlanKey);
  const botUsername = String(env?.BOT_USERNAME || "RatePathTerminalBot").trim().replace(/^@/, "");

  // For Multi-Coin (300+ crypto) or Card/Fiat via NOWPayments hosted invoice, omit `pay_currency` so the visitor chooses on checkout.
  // Use floating rate (`is_fixed_rate: false`) + `is_fee_paid_by_user: false` to avoid NOWPayments' cross-chain fixed-rate lock spread.
  const invoiceReq = {
    price_amount: priceUsd,
    price_currency: "usd",
    order_id: orderId,
    order_description: lang === "ar" ? planSpec.descAr : planSpec.descEn,
    ipn_callback_url: `${siteBase}/api/nowpayments-webhook`,
    // Every buyer returns to the bot: it links the order and hands over the VIP invite, even if they never started it.
    success_url: `https://t.me/${botUsername}?start=claim_${orderId}`,
    cancel_url: `${siteBase}/?lang=${lang}&vip_checkout=cancelled`,
    is_fixed_rate: false,
    is_fee_paid_by_user: false,
  };
  if (payCurrency) {
    invoiceReq.pay_currency = payCurrency;
  }

  const npResp = await fetchImpl(
    "https://api.nowpayments.io/v1/invoice",
    withTimeout({
      method: "POST",
      headers: {
        "x-api-key": apiKey,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(invoiceReq),
    })
  );

  if (!npResp.ok) {
    return {
      status: 502,
      payload: {
        ok: false,
        error: "nowpayments_upstream_error",
      },
    };
  }

  const npData = await npResp.json();
  const invoiceUrl = String(npData?.invoice_url || "").trim();
  const paymentId = npData?.id != null ? String(npData.id) : null;
  if (!invoiceUrl.startsWith("https://")) {
    return {
      status: 502,
      payload: { ok: false, error: "invalid_invoice_url" },
    };
  }

  // Persist pending order into Supabase `public.vip_subscriptions` (non-blocking if offline)
  const supaUrl = String(env?.SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const supaKey = String(env?.SUPABASE_KEY || "").trim();
  if (
    supaUrl &&
    supaKey &&
    supaUrl.toLowerCase() !== "placeholder" &&
    supaKey.toLowerCase() !== "placeholder"
  ) {
    const restBase = supaUrl.endsWith("/rest/v1") ? supaUrl : `${supaUrl}/rest/v1`;
    try {
      await fetchImpl(
        `${restBase}/vip_subscriptions`,
        withTimeout({
          method: "POST",
          headers: {
            apikey: supaKey,
            Authorization: `Bearer ${supaKey}`,
            "User-Agent": SUPABASE_SERVER_UA,
            "Content-Type": "application/json",
            Prefer: "return=minimal",
          },
          body: JSON.stringify({
            order_id: orderId,
            payment_id: paymentId,
            user_email: userEmail,
            telegram_user_id: telegramUserId,
            plan_tier: planTier,
            lang,
            amount_usd: priceUsd,
            payment_status: "waiting",
          }),
        })
      );
    } catch {
      // Invoice already issued; webhook will reconcile order_id
    }
  }

  return {
    status: 200,
    payload: {
      ok: true,
      order_id: orderId,
      invoice_url: invoiceUrl,
      plan_tier: planTier,
      billing_plan: billingPlanKey,
      amount_usd: priceUsd,
      duration_days: durationDays,
      payment_method: paymentMethod,
      pay_currency: payCurrency || (paymentMethod === "card" ? "card_or_crypto" : "multi_crypto"),
    },
  };
}

const MAX_CHECKOUT_BODY_BYTES = 8 * 1024;
const CHECKOUT_RATE_LIMIT_MAX_10M = 8;

function isAllowedCheckoutOrigin(request, env) {
  const secFetch = String(request.headers.get("sec-fetch-site") || "").trim().toLowerCase();
  if (secFetch === "cross-site") return false;
  const origin = String(request.headers.get("origin") || "").trim().replace(/\/+$/, "");
  if (!origin) return true;
  const siteBase = String(env?.PUBLIC_SITE_URL || "https://ratepathlive.com").trim().replace(/\/+$/, "");
  const allowed = new Set([
    "https://ratepathlive.com",
    "https://www.ratepathlive.com",
    "https://web.telegram.org",
    siteBase,
  ]);
  if (allowed.has(origin)) return true;
  try {
    const reqUrl = new URL(request.url);
    const origUrl = new URL(origin);
    if (origUrl.origin === reqUrl.origin) return true;
    if (["localhost", "127.0.0.1"].includes(reqUrl.hostname) && ["localhost", "127.0.0.1"].includes(origUrl.hostname)) {
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

async function checkCheckoutRateLimit(request, env) {
  const redisUrl = String(env?.UPSTASH_REDIS_REST_URL || "").trim().replace(/\/+$/, "");
  const redisToken = String(env?.UPSTASH_REDIS_REST_TOKEN || "").trim();
  if (!redisUrl || !redisToken || redisUrl.toLowerCase() === "placeholder" || redisToken.toLowerCase() === "placeholder") {
    return { allowed: true };
  }
  const ip =
    request.headers.get("CF-Connecting-IP") ||
    (request.headers.get("X-Forwarded-For") || "").split(",")[0].trim() ||
    "unknown";
  const bucket = Math.floor(Date.now() / 600000);
  const key = `rl:checkout:${ip}:${bucket}`;
  try {
    const resp = await fetch(`${redisUrl}/pipeline`, withTimeout({
      method: "POST",
      headers: { Authorization: `Bearer ${redisToken}`, "Content-Type": "application/json" },
      body: JSON.stringify([["INCR", key], ["EXPIRE", key, 600]]),
    }, 1500));
    if (!resp.ok) return { allowed: false, unavailable: true };
    const data = await resp.json();
    const count = Number(data?.[0]?.result);
    if (Number.isFinite(count) && count > CHECKOUT_RATE_LIMIT_MAX_10M) {
      return { allowed: false };
    }
    return { allowed: true };
  } catch {
    return { allowed: false, unavailable: true };
  }
}

export async function onRequestPost(context) {
  const { request, env } = context;

  if (!isAllowedCheckoutOrigin(request, env)) {
    return new Response(JSON.stringify({ ok: false, error: "forbidden_origin" }), {
      status: 403,
      headers: JSON_HEADERS,
    });
  }

  const ctype = String(request.headers.get("content-type") || "").toLowerCase();
  if (!ctype.includes("application/json")) {
    return new Response(JSON.stringify({ ok: false, error: "unsupported_media_type" }), {
      status: 415,
      headers: JSON_HEADERS,
    });
  }

  const rl = await checkCheckoutRateLimit(request, env);
  if (!rl.allowed) {
    return new Response(JSON.stringify({ ok: false, error: rl.unavailable ? "rate_limiter_unavailable" : "checkout_rate_limited" }), {
      status: rl.unavailable ? 503 : 429,
      headers: { ...JSON_HEADERS, "Retry-After": "60" },
    });
  }

  const contentLength = Number(request.headers.get("content-length") || 0);
  if (Number.isFinite(contentLength) && contentLength > MAX_CHECKOUT_BODY_BYTES) {
    return new Response(JSON.stringify({ ok: false, error: "payload_too_large" }), {
      status: 413,
      headers: JSON_HEADERS,
    });
  }

  let body;
  try {
    const rawText = await request.text();
    if (new TextEncoder().encode(rawText).byteLength > MAX_CHECKOUT_BODY_BYTES) {
      return new Response(JSON.stringify({ ok: false, error: "payload_too_large" }), {
        status: 413,
        headers: JSON_HEADERS,
      });
    }
    body = JSON.parse(rawText);
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "invalid_json" }), {
      status: 400,
      headers: JSON_HEADERS,
    });
  }

  try {
    const res = await createVipCheckoutSession(body, env, fetch);
    return new Response(JSON.stringify(res.payload), {
      status: res.status,
      headers: JSON_HEADERS,
    });
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "internal_error" }), {
      status: 500,
      headers: JSON_HEADERS,
    });
  }
}
