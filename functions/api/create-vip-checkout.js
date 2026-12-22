/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `POST /api/create-vip-checkout`
 *
 * Creates a live $10.00 USD / month USDT invoice via NOWPayments (`POST /v1/invoice`)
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
    priceUsd: 10,
    durationDays: 30,
    orderPrefix: "RPVIP",
    planCode: "vip10",
    resolvedTier: "monthly_business_vip",
    descAr: "اشتراك ريت باث Business VIP + البوت الشخصي (30 يوماً)",
    descEn: "RatePath Business VIP + Personal Bot (30 Days)",
  },
  monthly_business_vip_2m: {
    priceUsd: 20,
    durationDays: 60,
    orderPrefix: "RPVIP2M",
    planCode: "vip2m",
    resolvedTier: "monthly_business_vip",
    descAr: "اشتراك ريت باث Business VIP + البوت الشخصي (60 يوماً — شهران بالبطاقة)",
    descEn: "RatePath Business VIP + Personal Bot (60 Days — 2-Month Card Pass)",
  },
  monthly_personal_bot: {
    priceUsd: 19,
    durationDays: 30,
    orderPrefix: "RPBOT",
    planCode: "pro19",
    resolvedTier: "monthly_personal_bot",
    descAr: "اشتراك البوت الشخصي الذكي Pro + قناة VIP (30 يوماً)",
    descEn: "RatePath Personal AI Tracker Bot Pro + VIP (30 Days)",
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
    const planCode =
      planTier === "monthly_personal_bot"
        ? "pro19"
        : planTier === "monthly_business_vip_2m"
          ? "vip2m"
          : "vip10";
    return `${cleanTg}_${planCode}_${unixTs}`;
  }
  const rand = crypto.randomUUID().replace(/-/g, "").slice(0, 12).toUpperCase();
  return `${prefix}-${Date.now().toString(36).toUpperCase()}-${rand}`;
}

export function normalizePlanTier(raw) {
  const s = String(raw || "monthly_business_vip").trim().toLowerCase();
  if (s === "monthly_personal_bot" || s === "personal_bot" || s === "pro_bot") {
    return "monthly_personal_bot";
  }
  if (s === "monthly_business_vip_2m" || s === "vip_2m" || s === "vip2m") {
    return "monthly_business_vip_2m";
  }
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
  // NOWPayments fiat/card gateways enforce a ~$18 USD minimum; Business VIP via card uses 2-month pass ($20 = 60 days, same $10/mo rate)
  const billingPlanKey =
    paymentMethod === "card" && requestedTier === "monthly_business_vip"
      ? "monthly_business_vip_2m"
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
  // Use floating rate (`is_fixed_rate: false`) + `is_fee_paid_by_user: false` to avoid NOWPayments' cross-chain fixed-rate lock spread (~$4.60 on $10).
  const invoiceReq = {
    price_amount: priceUsd,
    price_currency: "usd",
    order_id: orderId,
    order_description: lang === "ar" ? planSpec.descAr : planSpec.descEn,
    ipn_callback_url: `${siteBase}/api/nowpayments-webhook`,
    // Without a Telegram ID we cannot deliver anything, so the buyer returns to the bot, which claims the order.
    success_url: telegramUserId
      ? `${siteBase}/?lang=${lang}&vip_checkout=success&method=${paymentMethod}&plan=${encodeURIComponent(planTier)}&order=${encodeURIComponent(orderId)}`
      : `https://t.me/${botUsername}?start=claim_${orderId}`,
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

export async function onRequestPost(context) {
  let body;
  try {
    body = await context.request.json();
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "invalid_json" }), {
      status: 400,
      headers: JSON_HEADERS,
    });
  }

  try {
    const res = await createVipCheckoutSession(body, context.env, fetch);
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
