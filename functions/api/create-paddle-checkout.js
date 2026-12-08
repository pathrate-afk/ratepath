/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `/api/create-paddle-checkout`
 *
 * Official Paddle Billing (v2) Checkout Session Creator & Public Config Endpoint:
 * - Works alongside NOWPayments USDT (`/api/create-vip-checkout`) so users can pay
 *   by Card (Visa/Mastercard), Apple Pay, Google Pay, PayPal (via Paddle) OR USDT.
 * - Supports BOTH modes seamlessly:
 *   1. Server-created Paddle Transaction (`POST /transactions` -> `txn_...` + `checkout_url`)
 *      when `PADDLE_API_KEY` is configured (audited pending order in Supabase `vip_subscriptions`).
 *   2. Client-side `Paddle.js` Overlay (`price_id` + `custom_data`) when `PADDLE_CLIENT_TOKEN`
 *      and `PADDLE_PRICE_*_ID` are configured even before an API key is provisioned.
 *
 * Required Cloudflare Pages Secrets / Environment Variables:
 * - `PADDLE_ENV`             : `"sandbox"` or `"production"` (auto-detected from token prefix if omitted)
 * - `PADDLE_CLIENT_TOKEN`    : Public client-side token (`test_...` or `live_...`)
 * - `PADDLE_API_KEY`         : Server-side secret API key (`pdl_...`) — NEVER exposed to frontend
 * - `PADDLE_PRICE_VIP_ID`    : Price ID (`pri_...`) for Business VIP ($10/mo)
 * - `PADDLE_PRICE_BOT_ID`    : Price ID (`pri_...`) for Personal Bot Pro ($19/mo)
 * - `PADDLE_WEBHOOK_SECRET`  : Webhook secret (`pdl_ntfset_...`) used by `/api/paddle-webhook`
 */

import { generateOrderId, normalizePlanTier } from "./create-vip-checkout.js";

const PLAN_PRICING = Object.freeze({
  monthly_business_vip: {
    priceUsd: 10,
    orderPrefix: "RPVIP",
    priceEnvKey: "PADDLE_PRICE_VIP_ID",
    fallbackUrlEnvKey: "PADDLE_VIP_CHECKOUT_URL",
    nameEn: "RatePath Business VIP — Market Data & Alert Terminal ($10/mo)",
    nameAr: "باقة ريت باث Business VIP — بيانات السوق والتنبيهات (10$/شهرياً)",
  },
  monthly_personal_bot: {
    priceUsd: 19,
    orderPrefix: "RPBOT",
    priceEnvKey: "PADDLE_PRICE_BOT_ID",
    fallbackUrlEnvKey: "PADDLE_PRO_CHECKOUT_URL",
    nameEn: "RatePath Personal Bot Pro — Multi-Asset Tracker ($19/mo)",
    nameAr: "باقة ريت باث Personal Bot Pro — متابعة وتنبيهات الأصول (19$/شهرياً)",
  },
});

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex",
};

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

const SUPABASE_SERVER_UA = "RatePath-Edge/2.0 (server)";

function isConfiguredValue(raw) {
  const s = String(raw || "").trim();
  return Boolean(s) && !/^(placeholder|your_|changeme)/i.test(s);
}

function withTimeout(init = {}, ms = 10000) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return { ...init, signal: AbortSignal.timeout(ms) };
  }
  return init;
}

export function resolvePaddleEnv(env) {
  const explicit = String(env?.PADDLE_ENV || "").trim().toLowerCase();
  if (explicit === "sandbox" || explicit === "test") return "sandbox";
  if (explicit === "production" || explicit === "live") return "production";

  const clientToken = String(env?.PADDLE_CLIENT_TOKEN || "").trim();
  const apiKey = String(env?.PADDLE_API_KEY || "").trim();
  if (clientToken.startsWith("test_") || apiKey.includes("_sdbx_")) {
    return "sandbox";
  }
  return "production";
}

export function getPaddleApiBase(paddleEnv) {
  return paddleEnv === "sandbox" ? "https://sandbox-api.paddle.com" : "https://api.paddle.com";
}

export function getPublicPaddleConfig(env) {
  const environment = resolvePaddleEnv(env);
  const clientToken = isConfiguredValue(env?.PADDLE_CLIENT_TOKEN)
    ? String(env.PADDLE_CLIENT_TOKEN).trim()
    : null;
  const hasApiKey = isConfiguredValue(env?.PADDLE_API_KEY);
  const vipPriceId = isConfiguredValue(env?.PADDLE_PRICE_VIP_ID)
    ? String(env.PADDLE_PRICE_VIP_ID).trim()
    : null;
  const botPriceId = isConfiguredValue(env?.PADDLE_PRICE_BOT_ID)
    ? String(env.PADDLE_PRICE_BOT_ID).trim()
    : null;

  return {
    ok: true,
    provider: "paddle",
    environment,
    client_token: clientToken,
    has_api_key: hasApiKey,
    prices: {
      monthly_business_vip: vipPriceId,
      monthly_personal_bot: botPriceId,
    },
    configured: Boolean((clientToken || hasApiKey) && (vipPriceId || botPriceId)),
  };
}

async function persistPendingOrder(env, fetchImpl, row) {
  const supaUrl = String(env?.SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const supaKey = String(env?.SUPABASE_KEY || "").trim();
  if (!isConfiguredValue(supaUrl) || !isConfiguredValue(supaKey)) return;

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
        body: JSON.stringify(row),
      })
    );
  } catch {
    // Non-blocking: Paddle webhook reconciles using custom_data.order_id
  }
}

export async function createPaddleCheckoutSession(body, env, fetchImpl = fetch) {
  const environment = resolvePaddleEnv(env);
  const apiBase = getPaddleApiBase(environment);
  const clientToken = isConfiguredValue(env?.PADDLE_CLIENT_TOKEN)
    ? String(env.PADDLE_CLIENT_TOKEN).trim()
    : null;
  const apiKey = isConfiguredValue(env?.PADDLE_API_KEY)
    ? String(env.PADDLE_API_KEY).trim()
    : null;

  const lang = String(body?.lang || "ar").toLowerCase() === "en" ? "en" : "ar";
  const planTier = normalizePlanTier(body?.plan_tier);
  const planSpec = PLAN_PRICING[planTier] || PLAN_PRICING.monthly_business_vip;
  const priceId = isConfiguredValue(env?.[planSpec.priceEnvKey])
    ? String(env[planSpec.priceEnvKey]).trim()
    : null;
  const staticCheckoutUrl = isConfiguredValue(env?.[planSpec.fallbackUrlEnvKey])
    ? String(env[planSpec.fallbackUrlEnvKey]).trim()
    : null;

  if (!priceId || (!apiKey && !clientToken)) {
    if (staticCheckoutUrl?.startsWith("https://")) {
      return {
        status: 200,
        payload: {
          ok: true,
          provider: "paddle",
          mode: "static_link",
          environment,
          checkout_url: staticCheckoutUrl,
          plan_tier: planTier,
          amount_usd: planSpec.priceUsd,
        },
      };
    }
    return {
      status: 503,
      payload: {
        ok: false,
        provider: "paddle",
        error: "paddle_not_configured",
        message: "Paddle Billing credentials or price IDs are not configured on Cloudflare Pages yet.",
      },
    };
  }

  const rawEmail = String(body?.email || "").trim().toLowerCase();
  const userEmail = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(rawEmail) ? rawEmail : null;
  const rawTgId = String(body?.telegram_user_id || "").trim().replace(/^@/, "");
  const telegramUserId = /^\d{5,20}$/.test(rawTgId) ? rawTgId : null;

  const siteBase = String(env?.PUBLIC_SITE_URL || "https://ratepathlive.com")
    .trim()
    .replace(/\/+$/, "");
  const orderId = generateOrderId(planSpec.orderPrefix, telegramUserId, planTier);
  const successUrl = `${siteBase}/?lang=${lang}&vip_checkout=success&provider=paddle&plan=${encodeURIComponent(planTier)}&order=${encodeURIComponent(orderId)}`;
  const pricingBaseUrl = `${siteBase}/pricing/?lang=${lang}`;

  const customData = {
    order_id: orderId,
    plan_tier: planTier,
    lang,
    source: String(body?.source || "ratepath_web").slice(0, 32),
  };
  if (telegramUserId) customData.telegram_user_id = telegramUserId;
  if (userEmail) customData.user_email = userEmail;

  // Mode 1: Full Server-Created Transaction via Paddle Billing v2 API (`POST /transactions`)
  if (apiKey) {
    const txnBody = {
      items: [{ price_id: priceId, quantity: 1 }],
      collection_mode: "automatic",
      custom_data: customData,
      checkout: {
        url: pricingBaseUrl,
      },
    };

    const pResp = await fetchImpl(
      `${apiBase}/transactions`,
      withTimeout({
        method: "POST",
        headers: {
          Authorization: `Bearer ${apiKey}`,
          "Content-Type": "application/json",
          "Paddle-Version": "1",
        },
        body: JSON.stringify(txnBody),
      })
    );

    if (!pResp.ok) {
      // If client overlay token exists, fall back cleanly to client overlay mode
      if (clientToken) {
        await persistPendingOrder(env, fetchImpl, {
          order_id: orderId,
          payment_id: null,
          user_email: userEmail,
          telegram_user_id: telegramUserId,
          plan_tier: planTier,
          lang,
          amount_usd: planSpec.priceUsd,
          payment_status: "waiting",
        });
        return {
          status: 200,
          payload: {
            ok: true,
            provider: "paddle",
            mode: "client_overlay",
            environment,
            client_token: clientToken,
            transaction_id: null,
            checkout_url: `${pricingBaseUrl}&checkout=paddle&plan=${encodeURIComponent(planTier)}${telegramUserId ? `&tg=${encodeURIComponent(telegramUserId)}` : ""}`,
            price_id: priceId,
            order_id: orderId,
            plan_tier: planTier,
            amount_usd: planSpec.priceUsd,
            customer_email: userEmail,
            success_url: successUrl,
            custom_data: customData,
          },
        };
      }
      return {
        status: 502,
        payload: {
          ok: false,
          provider: "paddle",
          error: "paddle_upstream_error",
          upstream_status: pResp.status,
        },
      };
    }

    const pJson = await pResp.json();
    const txnData = pJson?.data || {};
    const transactionId = String(txnData.id || "").trim() || null;
    const rawCheckoutUrl = String(txnData?.checkout?.url || "").trim();
    const checkoutUrl = rawCheckoutUrl.startsWith("https://")
      ? rawCheckoutUrl
      : transactionId
        ? `${pricingBaseUrl}&_ptxn=${encodeURIComponent(transactionId)}`
        : null;

    if (!transactionId) {
      return {
        status: 502,
        payload: { ok: false, provider: "paddle", error: "invalid_paddle_transaction" },
      };
    }

    await persistPendingOrder(env, fetchImpl, {
      order_id: orderId,
      payment_id: transactionId,
      user_email: userEmail,
      telegram_user_id: telegramUserId,
      plan_tier: planTier,
      lang,
      amount_usd: planSpec.priceUsd,
      payment_status: "waiting",
    });

    return {
      status: 200,
      payload: {
        ok: true,
        provider: "paddle",
        mode: "transaction",
        environment,
        client_token: clientToken,
        transaction_id: transactionId,
        checkout_url: checkoutUrl,
        price_id: priceId,
        order_id: orderId,
        plan_tier: planTier,
        amount_usd: planSpec.priceUsd,
        customer_email: userEmail,
        success_url: successUrl,
        custom_data: customData,
      },
    };
  }

  // Mode 2: Client-side Paddle.js Overlay Checkout (Client Token + Price ID)
  await persistPendingOrder(env, fetchImpl, {
    order_id: orderId,
    payment_id: null,
    user_email: userEmail,
    telegram_user_id: telegramUserId,
    plan_tier: planTier,
    lang,
    amount_usd: planSpec.priceUsd,
    payment_status: "waiting",
  });

  return {
    status: 200,
    payload: {
      ok: true,
      provider: "paddle",
      mode: "client_overlay",
      environment,
      client_token: clientToken,
      transaction_id: null,
      checkout_url: `${pricingBaseUrl}&checkout=paddle&plan=${encodeURIComponent(planTier)}${telegramUserId ? `&tg=${encodeURIComponent(telegramUserId)}` : ""}`,
      price_id: priceId,
      order_id: orderId,
      plan_tier: planTier,
      amount_usd: planSpec.priceUsd,
      customer_email: userEmail,
      success_url: successUrl,
      custom_data: customData,
    },
  };
}

export async function onRequestOptions() {
  return new Response(null, { status: 204, headers: CORS_HEADERS });
}

function isPaddleCheckoutEnabled(env) {
  return String(env?.PADDLE_ENABLED || "").trim().toLowerCase() === "true";
}

export async function onRequestGet(context) {
  if (!isPaddleCheckoutEnabled(context.env)) {
    return new Response(JSON.stringify({ ok: false, enabled: false, error: "paddle_disabled" }), {
      status: 410,
      headers: { ...JSON_HEADERS, ...CORS_HEADERS },
    });
  }
  const cfg = getPublicPaddleConfig(context.env);
  return new Response(JSON.stringify(cfg), {
    status: 200,
    headers: { ...JSON_HEADERS, ...CORS_HEADERS },
  });
}

export async function onRequestPost(context) {
  if (!isPaddleCheckoutEnabled(context.env)) {
    return new Response(JSON.stringify({ ok: false, enabled: false, error: "paddle_disabled" }), {
      status: 410,
      headers: { ...JSON_HEADERS, ...CORS_HEADERS },
    });
  }
  let body;
  try {
    body = await context.request.json();
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "invalid_json" }), {
      status: 400,
      headers: { ...JSON_HEADERS, ...CORS_HEADERS },
    });
  }

  try {
    const res = await createPaddleCheckoutSession(body, context.env, fetch);
    return new Response(JSON.stringify(res.payload), {
      status: res.status,
      headers: { ...JSON_HEADERS, ...CORS_HEADERS },
    });
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "internal_error" }), {
      status: 500,
      headers: { ...JSON_HEADERS, ...CORS_HEADERS },
    });
  }
}
