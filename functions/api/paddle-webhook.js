/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `POST /api/paddle-webhook`
 *
 * Official Paddle Billing (v2) Webhook Handler:
 * 1. Reads the exact raw request body string BEFORE JSON parsing.
 * 2. Verifies `Paddle-Signature` (`ts=<unix>;h1=<hex>`) using HMAC-SHA256 over `${ts}:${rawBody}`
 *    with `env.PADDLE_WEBHOOK_SECRET`, supports multiple `h1` values during secret rotation,
 *    uses constant-time hex comparison, and enforces ±300s timestamp replay tolerance.
 * 3. Handles full subscription lifecycle:
 *    - `transaction.completed` / `transaction.paid`: activates/renews VIP/Pro across Supabase
 *      (`vip_subscriptions`, `user_tracker_profiles`, `telegram_bot_users`) + Upstash Redis
 *      (`ratepath:tg_user:{id}`), issues single-use 24h Telegram VIP invite link, awards +100
 *      viral referral bonus tokens once per referred user, and notifies admin.
 *    - `subscription.activated` / `subscription.updated` / `subscription.resumed`: syncs active
 *      billing period & tier without duplicate welcome/invite spam.
 *    - `subscription.past_due` / `subscription.paused`: logs status & sends polite billing notice.
 *    - `subscription.canceled`: downgrades tier to `free` across Supabase + Redis and notifies user.
 */

import { parseOrderIdMetadata } from "./nowpayments-webhook.js";

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex",
};

const SUPABASE_SERVER_UA = "RatePath-Edge/2.0 (server)";
const SUBSCRIPTION_DAYS = 30;
const DEFAULT_MAX_SIGNATURE_AGE_SEC = 300;
const EVENT_IDEMPOTENCY_TTL_SEC = 7 * 86400;

const TG_USER_REDIS_PREFIX = "ratepath:tg_user:";
const TG_USERS_INDEX_REDIS_KEY = "ratepath:tg_users:index";
const REF_CLAIMED_REDIS_PREFIX = "ratepath:ref_claimed:";
const REF_PAID_BONUS_REDIS_PREFIX = "ratepath:ref_paid_bonus:";
const PADDLE_EVT_REDIS_PREFIX = "ratepath:paddle_evt:";
const REFERRAL_PAID_UPGRADE_TOKENS = 100;

const PAID_EVENTS = new Set(["transaction.completed", "transaction.paid"]);
const ACTIVE_SYNC_EVENTS = new Set([
  "subscription.activated",
  "subscription.updated",
  "subscription.resumed",
]);
const BILLING_WARNING_EVENTS = new Set(["subscription.past_due", "subscription.paused"]);

function isConfiguredValue(raw) {
  const s = String(raw || "").trim();
  return Boolean(s) && !/^(placeholder|your_|changeme)/i.test(s);
}

function timingSafeEqualHex(a, b) {
  const s1 = String(a || "").trim().toLowerCase();
  const s2 = String(b || "").trim().toLowerCase();
  if (!s1 || !s2 || s1.length !== s2.length) return false;
  let diff = 0;
  for (let i = 0; i < s1.length; i += 1) {
    diff |= s1.charCodeAt(i) ^ s2.charCodeAt(i);
  }
  return diff === 0;
}

export function parsePaddleSignatureHeader(sigHeader) {
  const raw = String(sigHeader || "").trim();
  if (!raw) return { ts: null, h1s: [] };

  let ts = null;
  const h1s = [];
  for (const part of raw.split(";")) {
    const eq = part.indexOf("=");
    if (eq <= 0) continue;
    const key = part.slice(0, eq).trim().toLowerCase();
    const val = part.slice(eq + 1).trim();
    if (!val) continue;
    if (key === "ts" && /^\d+$/.test(val)) {
      ts = val;
    } else if (key === "h1" && /^[0-9a-fA-F]{64}$/.test(val)) {
      h1s.push(val.toLowerCase());
    }
  }
  return { ts, h1s };
}

export async function verifyPaddleSignature(rawBody, sigHeader, webhookSecret, opts = {}) {
  if (!isConfiguredValue(webhookSecret) || typeof rawBody !== "string") return false;
  const secret = String(webhookSecret).trim();
  const { ts, h1s } = parsePaddleSignatureHeader(sigHeader);
  if (!ts || h1s.length === 0) return false;

  const maxAgeSec =
    typeof opts.maxAgeSec === "number" && opts.maxAgeSec >= 0
      ? opts.maxAgeSec
      : DEFAULT_MAX_SIGNATURE_AGE_SEC;
  const nowSec =
    typeof opts.nowSec === "number" ? opts.nowSec : Math.floor(Date.now() / 1000);
  const tsNum = Number(ts);
  if (!Number.isFinite(tsNum) || (maxAgeSec > 0 && Math.abs(nowSec - tsNum) > maxAgeSec)) {
    return false;
  }

  const signedPayload = `${ts}:${rawBody}`;
  const enc = new TextEncoder();
  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", cryptoKey, enc.encode(signedPayload));
  const computedHex = Array.from(new Uint8Array(sigBuf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");

  return h1s.some((candidate) => timingSafeEqualHex(computedHex, candidate));
}

async function upstashCmd(env, cmdArray, fetchImpl = fetch) {
  const url = String(env?.UPSTASH_REDIS_REST_URL || "").trim().replace(/\/+$/, "");
  const token = String(env?.UPSTASH_REDIS_REST_TOKEN || "").trim();
  if (!isConfiguredValue(url) || !isConfiguredValue(token)) return null;
  try {
    const resp = await fetchImpl(url, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "Content-Type": "application/json",
      },
      body: JSON.stringify(cmdArray),
    });
    if (!resp.ok) return null;
    const data = await resp.json();
    return data?.result ?? null;
  } catch {
    return null;
  }
}

async function createSingleUseVipInviteLink(channelId, botToken, fetchImpl = fetch) {
  if (!isConfiguredValue(channelId) || !isConfiguredValue(botToken)) return null;
  const expireDate = Math.floor(Date.now() / 1000) + 86400;
  try {
    const resp = await fetchImpl(`https://api.telegram.org/bot${botToken}/createChatInviteLink`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chat_id: channelId,
        member_limit: 1,
        expire_date: expireDate,
        name: `RatePath VIP Card ${new Date().toISOString().slice(0, 10)}`,
      }),
    });
    if (!resp.ok) return null;
    const data = await resp.json();
    return data?.ok ? String(data?.result?.invite_link || "") || null : null;
  } catch {
    return null;
  }
}

async function sendTelegramMessage(chatId, text, botToken, fetchImpl = fetch, replyMarkup = null) {
  if (!chatId || !isConfiguredValue(botToken)) return false;
  try {
    const payload = {
      chat_id: chatId,
      text,
      parse_mode: "HTML",
      disable_web_page_preview: true,
    };
    if (replyMarkup) payload.reply_markup = replyMarkup;
    const resp = await fetchImpl(`https://api.telegram.org/bot${botToken}/sendMessage`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    return resp.ok;
  } catch {
    return false;
  }
}

function parseAmountUsd(data) {
  const minorStr =
    data?.details?.totals?.grand_total ??
    data?.details?.totals?.total ??
    data?.details?.totals?.subtotal ??
    data?.items?.[0]?.price?.unit_price?.amount ??
    null;
  if (minorStr != null && /^\d+$/.test(String(minorStr).trim())) {
    const usd = Number(minorStr) / 100;
    if (Number.isFinite(usd) && usd > 0) return Number(usd.toFixed(2));
  }
  return null;
}

export function resolvePlanTierFromPaddleData(data, env, orderId = "") {
  const customTier = String(data?.custom_data?.plan_tier || "").trim().toLowerCase();
  if (customTier === "monthly_personal_bot" || customTier === "personal_bot" || customTier === "pro_bot") {
    return "monthly_personal_bot";
  }
  if (customTier === "monthly_business_vip" || customTier === "business_vip") {
    return "monthly_business_vip";
  }

  const botPriceId = String(env?.PADDLE_PRICE_BOT_ID || "").trim();
  const vipPriceId = String(env?.PADDLE_PRICE_VIP_ID || "").trim();
  const itemPriceIds = (Array.isArray(data?.items) ? data.items : [])
    .map((it) => String(it?.price?.id || it?.price_id || "").trim())
    .filter(Boolean);
  if (botPriceId && itemPriceIds.includes(botPriceId)) return "monthly_personal_bot";
  if (vipPriceId && itemPriceIds.includes(vipPriceId)) return "monthly_business_vip";

  const amountUsd = parseAmountUsd(data) ?? 10;
  return parseOrderIdMetadata(orderId, amountUsd).planTier;
}

function resolvePeriodEndIso(data) {
  const rawEnd =
    data?.billing_period?.ends_at ||
    data?.current_billing_period?.ends_at ||
    data?.scheduled_change?.effective_at ||
    null;
  if (rawEnd) {
    const ms = Date.parse(String(rawEnd));
    if (Number.isFinite(ms) && ms > Date.now()) {
      return new Date(ms).toISOString();
    }
  }
  return new Date(Date.now() + SUBSCRIPTION_DAYS * 86400 * 1000).toISOString();
}

function resolveSupabaseCtx(env) {
  const supaUrl = String(env?.SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const supaKey = String(env?.SUPABASE_KEY || "").trim();
  const hasSupa = isConfiguredValue(supaUrl) && isConfiguredValue(supaKey);
  const restBase = supaUrl.endsWith("/rest/v1") ? supaUrl : `${supaUrl}/rest/v1`;
  const supaHeaders = {
    apikey: supaKey,
    Authorization: `Bearer ${supaKey}`,
    "User-Agent": SUPABASE_SERVER_UA,
    "Content-Type": "application/json",
  };
  return { hasSupa, restBase, supaHeaders };
}

async function awardReferralBonusIfEligible(tgUserId, cachedRedisProfile, env, supaCtx, botToken, fetchImpl) {
  if (!tgUserId) return { awarded: false, referrerId: null };
  const { hasSupa, restBase, supaHeaders } = supaCtx;

  let referrerId = cachedRedisProfile?.referred_by ? String(cachedRedisProfile.referred_by).trim() : null;
  if (!referrerId) {
    const claimed = await upstashCmd(env, ["GET", `${REF_CLAIMED_REDIS_PREFIX}${tgUserId}`], fetchImpl);
    if (typeof claimed === "string" && /^\d{5,20}$/.test(claimed.trim())) {
      referrerId = claimed.trim();
    }
  }
  if (!referrerId && hasSupa) {
    try {
      const rRef = await fetchImpl(
        `${restBase}/telegram_bot_users?telegram_user_id=eq.${encodeURIComponent(tgUserId)}&select=referred_by&limit=1`,
        { headers: supaHeaders }
      );
      if (rRef.ok) {
        const refRows = await rRef.json();
        if (Array.isArray(refRows) && refRows[0]?.referred_by) {
          referrerId = String(refRows[0].referred_by).trim();
        }
      }
    } catch {
      // Best-effort
    }
  }

  if (!referrerId || referrerId === tgUserId) return { awarded: false, referrerId: null };

  const paidKey = `${REF_PAID_BONUS_REDIS_PREFIX}${tgUserId}`;
  const alreadyRewarded = await upstashCmd(env, ["GET", paidKey], fetchImpl);
  if (alreadyRewarded) return { awarded: false, referrerId: null };

  await upstashCmd(env, ["SET", paidKey, referrerId], fetchImpl);
  let refProfile = {
    telegram_user_id: referrerId,
    lang: "ar",
    plan_tier: "free",
    watchlist: [],
    referral_tokens: 0,
    referral_count: 0,
    paid_referral_count: 0,
  };
  const rawRef = await upstashCmd(env, ["GET", `${TG_USER_REDIS_PREFIX}${referrerId}`], fetchImpl);
  if (typeof rawRef === "string" && rawRef.trim()) {
    try {
      refProfile = { ...refProfile, ...JSON.parse(rawRef) };
    } catch {
      // Keep defaults
    }
  }
  refProfile.referral_tokens =
    Math.max(0, Number(refProfile.referral_tokens || 0)) + REFERRAL_PAID_UPGRADE_TOKENS;
  refProfile.paid_referral_count = Math.max(0, Number(refProfile.paid_referral_count || 0)) + 1;
  refProfile.updated_at = new Date().toISOString();

  await upstashCmd(
    env,
    ["SET", `${TG_USER_REDIS_PREFIX}${referrerId}`, JSON.stringify(refProfile)],
    fetchImpl
  );
  if (hasSupa) {
    await Promise.allSettled([
      fetchImpl(`${restBase}/telegram_bot_users?on_conflict=telegram_user_id`, {
        method: "POST",
        headers: { ...supaHeaders, Prefer: "resolution=merge-duplicates,return=minimal" },
        body: JSON.stringify({
          telegram_user_id: referrerId,
          referral_tokens: refProfile.referral_tokens,
          paid_referral_count: refProfile.paid_referral_count,
        }),
      }),
      fetchImpl(`${restBase}/referral_events`, {
        method: "POST",
        headers: { ...supaHeaders, Prefer: "return=minimal" },
        body: JSON.stringify({
          referrer_user_id: referrerId,
          referred_user_id: tgUserId,
          event_type: "paid_upgrade",
          tokens_delta: REFERRAL_PAID_UPGRADE_TOKENS,
        }),
      }),
    ]);
  }

  const refIsAr = refProfile.lang !== "en";
  const bonusMsg = refIsAr
    ? `🏆 <b>مكافأة ترقية صديق! +${REFERRAL_PAID_UPGRADE_TOKENS} نقطة!</b>\n\n` +
      `قام أحد الأصدقاء الذين دعوتهم بالترقية إلى باقة RatePath المدفوعة.\n` +
      `🪙 رصيدك الآن: <b>${refProfile.referral_tokens} نقطة</b> — يمكنك استبدال كل 100 نقطة بـ <b>7 أيام Business VIP مجاناً</b> بضغطة واحدة!`
    : `🏆 <b>Referral VIP Upgrade Bonus! +${REFERRAL_PAID_UPGRADE_TOKENS} Tokens!</b>\n\n` +
      `A friend you invited just upgraded to a paid RatePath plan.\n` +
      `🪙 Your Balance: <b>${refProfile.referral_tokens} tokens</b> — redeem every 100 tokens for <b>7 Free Business VIP Days</b> in one tap!`;
  await sendTelegramMessage(referrerId, bonusMsg, botToken, fetchImpl, {
    inline_keyboard: [
      [
        {
          text: refIsAr
            ? "💎 استبدال 100 نقطة = 7 أيام VIP مجاناً"
            : "💎 Redeem 100 Tokens → 7 Free VIP Days",
          callback_data: "cb:ref_redeem",
        },
      ],
    ],
  });
  return { awarded: true, referrerId };
}

export async function processPaddleEvent(eventPayload, env, fetchImpl = fetch) {
  const eventId = String(eventPayload?.event_id || "").trim();
  const eventType = String(eventPayload?.event_type || "").trim().toLowerCase();
  const data = eventPayload?.data || {};

  if (!eventType || !data || typeof data !== "object") {
    return { handled: false, reason: "invalid_event_payload" };
  }

  // Event-level idempotency check via Upstash Redis (handles Paddle automatic retries safely)
  if (eventId) {
    const evtKey = `${PADDLE_EVT_REDIS_PREFIX}${eventId}`;
    const alreadySeen = await upstashCmd(env, ["GET", evtKey], fetchImpl);
    if (alreadySeen) {
      return { handled: true, status: "already_processed_event", event_id: eventId, event_type: eventType };
    }
    await upstashCmd(env, ["SET", evtKey, eventType, "EX", String(EVENT_IDEMPOTENCY_TTL_SEC)], fetchImpl);
  }

  const customData = data.custom_data && typeof data.custom_data === "object" ? data.custom_data : {};
  const paymentId = String(data.id || "").trim() || null;
  const subscriptionId = String(data.subscription_id || (eventType.startsWith("subscription.") ? data.id : "") || "").trim() || null;
  const orderId =
    String(customData.order_id || "").trim() ||
    (paymentId ? `PADDLE-${paymentId}` : subscriptionId ? `PADDLE-${subscriptionId}` : "");

  const parsedMeta = parseOrderIdMetadata(orderId, parseAmountUsd(data) ?? 10);
  const rawEmail = String(
    customData.user_email || data?.customer?.email || data?.billing_details?.email || ""
  )
    .trim()
    .toLowerCase();
  const userEmail = /^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(rawEmail) ? rawEmail : null;
  const rawTgId = String(customData.telegram_user_id || parsedMeta.telegramUserId || "")
    .trim()
    .replace(/^@/, "");

  const supaCtx = resolveSupabaseCtx(env);
  const { hasSupa, restBase, supaHeaders } = supaCtx;

  let existingRow = null;
  if (hasSupa && (orderId || paymentId)) {
    try {
      const queryFilter = orderId
        ? `order_id=eq.${encodeURIComponent(orderId)}`
        : `payment_id=eq.${encodeURIComponent(paymentId)}`;
      const rGet = await fetchImpl(
        `${restBase}/vip_subscriptions?${queryFilter}&select=*&limit=1`,
        { headers: supaHeaders }
      );
      if (rGet.ok) {
        const rows = await rGet.json();
        if (Array.isArray(rows) && rows.length > 0) existingRow = rows[0];
      }
    } catch {
      // Continue safely
    }
  }

  const tgUserId =
    (/^\d{5,20}$/.test(rawTgId) ? rawTgId : null) ||
    (existingRow?.telegram_user_id ? String(existingRow.telegram_user_id).trim() : null);

  let cachedRedisProfile = null;
  if (tgUserId) {
    const rawCached = await upstashCmd(env, ["GET", `${TG_USER_REDIS_PREFIX}${tgUserId}`], fetchImpl);
    if (typeof rawCached === "string" && rawCached.trim()) {
      try {
        cachedRedisProfile = JSON.parse(rawCached);
      } catch {
        cachedRedisProfile = null;
      }
    }
  }

  const resolvedEmail = userEmail || existingRow?.user_email || null;
  const lang =
    customData.lang === "en" || existingRow?.lang === "en" || cachedRedisProfile?.lang === "en"
      ? "en"
      : "ar";
  const resolvedTier = resolvePlanTierFromPaddleData(data, env, orderId);
  const amountUsd =
    parseAmountUsd(data) ?? (resolvedTier === "monthly_personal_bot" ? 19 : 10);
  const botToken = String(env?.TELEGRAM_BOT_TOKEN || "").trim();
  const adminId = String(env?.ADMIN_TELEGRAM_ID || env?.ADMIN_CHAT_ID || "").trim();

  // -------------------------------------------------------------------------
  // 1. Paid Transaction -> Activate / Renew Paid Tier + Issue VIP Invite Link
  // -------------------------------------------------------------------------
  if (PAID_EVENTS.has(eventType)) {
    const txnAlreadyFulfilled =
      existingRow &&
      String(existingRow.payment_status || "").toLowerCase() === "finished" &&
      existingRow.payment_id === paymentId &&
      (existingRow.invite_link_issued || existingRow.expires_at);
    if (txnAlreadyFulfilled) {
      return {
        handled: true,
        status: "already_fulfilled",
        event_type: eventType,
        order_id: orderId,
        payment_id: paymentId,
      };
    }

    const expiresAt = resolvePeriodEndIso(data);
    let inviteLink = existingRow?.invite_link_issued || null;
    const targetVipChannel =
      (lang === "en" ? env?.TELEGRAM_VIP_CHANNEL_EN : env?.TELEGRAM_VIP_CHANNEL_AR) ||
      env?.VIP_CHANNEL_ID ||
      env?.TELEGRAM_VIP_CHANNEL_AR ||
      env?.TELEGRAM_VIP_CHANNEL_EN;

    if (isConfiguredValue(botToken) && isConfiguredValue(targetVipChannel)) {
      inviteLink = await createSingleUseVipInviteLink(targetVipChannel, botToken, fetchImpl);
    }

    if (hasSupa && orderId) {
      const subPatch = {
        payment_status: "finished",
        payment_id: paymentId || existingRow?.payment_id || null,
        user_email: resolvedEmail,
        telegram_user_id: tgUserId,
        plan_tier: resolvedTier,
        lang,
        amount_usd: amountUsd,
        invite_link_issued: inviteLink,
        expires_at: expiresAt,
      };
      try {
        if (existingRow) {
          await fetchImpl(
            `${restBase}/vip_subscriptions?order_id=eq.${encodeURIComponent(orderId)}`,
            {
              method: "PATCH",
              headers: { ...supaHeaders, Prefer: "return=minimal" },
              body: JSON.stringify(subPatch),
            }
          );
        } else {
          await fetchImpl(`${restBase}/vip_subscriptions`, {
            method: "POST",
            headers: { ...supaHeaders, Prefer: "return=minimal" },
            body: JSON.stringify({ order_id: orderId, ...subPatch }),
          });
        }

        if (resolvedEmail) {
          await fetchImpl(
            `${restBase}/user_tracker_profiles?email=eq.${encodeURIComponent(resolvedEmail)}`,
            {
              method: "PATCH",
              headers: { ...supaHeaders, Prefer: "return=minimal" },
              body: JSON.stringify({ plan_tier: resolvedTier }),
            }
          ).catch(() => {});
        }
        if (tgUserId) {
          await fetchImpl(
            `${restBase}/user_tracker_profiles?telegram_chat_id=eq.${encodeURIComponent(tgUserId)}`,
            {
              method: "PATCH",
              headers: { ...supaHeaders, Prefer: "return=minimal" },
              body: JSON.stringify({ plan_tier: resolvedTier }),
            }
          ).catch(() => {});

          await fetchImpl(`${restBase}/telegram_bot_users?on_conflict=telegram_user_id`, {
            method: "POST",
            headers: { ...supaHeaders, Prefer: "resolution=merge-duplicates,return=minimal" },
            body: JSON.stringify({
              telegram_user_id: tgUserId,
              lang,
              plan_tier: resolvedTier,
              expires_at: expiresAt,
              expiry_reminded_at: null,
              alerts_paused: false,
            }),
          }).catch(() => {});
        }
      } catch {
        // Best-effort persistence
      }
    }

    if (tgUserId) {
      const nextRedisProfile = {
        ...(cachedRedisProfile && typeof cachedRedisProfile === "object" ? cachedRedisProfile : {}),
        telegram_user_id: tgUserId,
        lang,
        plan_tier: resolvedTier,
        expires_at: expiresAt,
        payment_provider: "paddle",
        paddle_subscription_id: subscriptionId || cachedRedisProfile?.paddle_subscription_id || null,
        alerts_paused: false,
        watchlist: Array.isArray(cachedRedisProfile?.watchlist) ? cachedRedisProfile.watchlist : [],
        updated_at: new Date().toISOString(),
      };
      await upstashCmd(
        env,
        ["SET", `${TG_USER_REDIS_PREFIX}${tgUserId}`, JSON.stringify(nextRedisProfile)],
        fetchImpl
      );
      await upstashCmd(env, ["SADD", TG_USERS_INDEX_REDIS_KEY, tgUserId], fetchImpl);
    }

    let refResult = { awarded: false, referrerId: null };
    if (isConfiguredValue(botToken)) {
      const isPersonalBot = resolvedTier === "monthly_personal_bot";
      const maxSlots = isPersonalBot ? 50 : 10;
      if (tgUserId) {
        const inviteBlockAr = inviteLink
          ? `\n\n🔑 رابط الدخول الخاص لقناة VIP (للاستخدام مرة واحدة خلال 24 ساعة):\n${inviteLink}`
          : "";
        const inviteBlockEn = inviteLink
          ? `\n\n🔑 Your private single-use VIP channel invite link (valid 24h):\n${inviteLink}`
          : "";
        const userMsg =
          lang === "ar"
            ? `✅ <b>تم تفعيل اشتراكك بنجاح عبر البطاقة (Paddle)!</b>\n\n` +
              `💎 الباقة: <b>${isPersonalBot ? "Personal Bot Pro + VIP (19$/شهر)" : "Business VIP + البوت الشخصي (10$/شهر)"}</b>\n` +
              `📊 الحد النشط الآن: <b>${maxSlots} أصول</b> مع أولوية التنبيهات الفورية.\n` +
              `📅 صالح حتى: <code>${expiresAt.slice(0, 10)}</code>` +
              `${inviteBlockAr}\n\n` +
              `🧾 تم إرسال فاتورة Paddle الرسمية إلى بريدك الإلكتروني ويمكنك إدارة أو إلغاء الاشتراك في أي وقت.\n\n` +
              `⚖️ <i>خدمة برمجية لمتابعة البيانات وتنبيهات الأسعار فقط وليست نصيحة استثمارية.</i>`
            : `✅ <b>Your Subscription Is Now Active via Card (Paddle)!</b>\n\n` +
              `💎 Plan: <b>${isPersonalBot ? "Personal Bot Pro + VIP ($19/mo)" : "Business VIP + Personal Bot ($10/mo)"}</b>\n` +
              `📊 Active Limit: <b>${maxSlots} assets</b> with priority breakout alerts.\n` +
              `📅 Valid through: <code>${expiresAt.slice(0, 10)}</code>` +
              `${inviteBlockEn}\n\n` +
              `🧾 Your official Paddle invoice was emailed to you; you can manage or cancel anytime.\n\n` +
              `⚖️ <i>Informational data &amp; price-alert software only — not investment advice.</i>`;
        await sendTelegramMessage(tgUserId, userMsg, botToken, fetchImpl, {
          inline_keyboard: [
            [
              { text: lang === "ar" ? "➕ إضافة أصل الآن" : "➕ Add Asset Now", callback_data: "cb:add_menu" },
              { text: lang === "ar" ? "📊 قائمة متابعتي" : "📊 My Watchlist", callback_data: "cb:watchlist" },
            ],
          ],
        });

        refResult = await awardReferralBonusIfEligible(
          tgUserId,
          cachedRedisProfile,
          env,
          supaCtx,
          botToken,
          fetchImpl
        );
      }

      if (isConfiguredValue(adminId)) {
        const adminMsg =
          `💳 <b>New RatePath Paddle Card Payment Confirmed!</b>\n` +
          `• Plan: <code>${resolvedTier}</code>\n` +
          `• User TG ID: <code>${tgUserId || "web_only"}</code>\n` +
          `• Email: <code>${resolvedEmail || "paddle_hosted"}</code>\n` +
          `• Order: <code>${orderId}</code>\n` +
          `• Txn: <code>${paymentId || "-"}</code>\n` +
          `• Amount: <code>$${amountUsd} USD</code> (Paddle)\n` +
          `• Expires: <code>${expiresAt.slice(0, 10)}</code>\n` +
          `• Invite Issued: ${inviteLink ? "✅ Yes" : "⚠️ Web-only / manual"}` +
          (refResult.awarded ? `\n• Referral Bonus: +100 tokens -> <code>${refResult.referrerId}</code>` : "");
        await sendTelegramMessage(adminId, adminMsg, botToken, fetchImpl);
      }
    }

    return {
      handled: true,
      status: "fulfilled",
      provider: "paddle",
      event_type: eventType,
      order_id: orderId,
      payment_id: paymentId,
      telegram_user_id: tgUserId,
      plan_tier: resolvedTier,
      expires_at: expiresAt,
      invite_issued: Boolean(inviteLink),
    };
  }

  // -------------------------------------------------------------------------
  // 2. Active Subscription Sync (renewals / plan upgrades / resumed)
  // -------------------------------------------------------------------------
  if (ACTIVE_SYNC_EVENTS.has(eventType)) {
    const subStatus = String(data.status || "").trim().toLowerCase();
    if (subStatus === "active" || subStatus === "trialing") {
      const expiresAt = resolvePeriodEndIso(data);
      if (hasSupa && tgUserId) {
        await fetchImpl(`${restBase}/telegram_bot_users?on_conflict=telegram_user_id`, {
          method: "POST",
          headers: { ...supaHeaders, Prefer: "resolution=merge-duplicates,return=minimal" },
          body: JSON.stringify({
            telegram_user_id: tgUserId,
            lang,
            plan_tier: resolvedTier,
            expires_at: expiresAt,
            alerts_paused: false,
          }),
        }).catch(() => {});
      }
      if (tgUserId) {
        const nextRedisProfile = {
          ...(cachedRedisProfile && typeof cachedRedisProfile === "object" ? cachedRedisProfile : {}),
          telegram_user_id: tgUserId,
          lang,
          plan_tier: resolvedTier,
          expires_at: expiresAt,
          payment_provider: "paddle",
          paddle_subscription_id: subscriptionId || cachedRedisProfile?.paddle_subscription_id || null,
          alerts_paused: false,
          watchlist: Array.isArray(cachedRedisProfile?.watchlist) ? cachedRedisProfile.watchlist : [],
          updated_at: new Date().toISOString(),
        };
        await upstashCmd(
          env,
          ["SET", `${TG_USER_REDIS_PREFIX}${tgUserId}`, JSON.stringify(nextRedisProfile)],
          fetchImpl
        );
      }
      return {
        handled: true,
        status: "subscription_synced",
        event_type: eventType,
        plan_tier: resolvedTier,
        expires_at: expiresAt,
      };
    }
    return { handled: true, status: `ignored_status_${subStatus || "unknown"}`, event_type: eventType };
  }

  // -------------------------------------------------------------------------
  // 3. Past-Due / Paused Billing Reminder (preserves grace window)
  // -------------------------------------------------------------------------
  if (BILLING_WARNING_EVENTS.has(eventType)) {
    if (hasSupa && existingRow && orderId) {
      await fetchImpl(
        `${restBase}/vip_subscriptions?order_id=eq.${encodeURIComponent(orderId)}`,
        {
          method: "PATCH",
          headers: { ...supaHeaders, Prefer: "return=minimal" },
          body: JSON.stringify({ payment_status: eventType.replace("subscription.", "") }),
        }
      ).catch(() => {});
    }
    if (tgUserId && isConfiguredValue(botToken)) {
      const warnMsg =
        lang === "ar"
          ? `⚠️ <b>تنبيه تجديد الاشتراك (Paddle)</b>\n\nتعذّر خصم الدفعة الشهرية أو تم إيقاف الاشتراك مؤقتاً. يرجى تحديث وسيلة الدفع من رسالة Paddle على بريدك الإلكتروني للحفاظ على ميزات VIP وتنبيهاتك دون انقطاع.`
          : `⚠️ <b>Subscription Billing Notice (Paddle)</b>\n\nYour monthly renewal is past due or paused. Please update your payment method via the Paddle email receipt to keep your VIP access and alerts active.`;
      await sendTelegramMessage(tgUserId, warnMsg, botToken, fetchImpl);
    }
    return { handled: true, status: "billing_warning_logged", event_type: eventType };
  }

  // -------------------------------------------------------------------------
  // 4. Subscription Canceled -> Downgrade back to Free cleanly
  // -------------------------------------------------------------------------
  if (eventType === "subscription.canceled") {
    if (hasSupa) {
      if (existingRow && orderId) {
        await fetchImpl(
          `${restBase}/vip_subscriptions?order_id=eq.${encodeURIComponent(orderId)}`,
          {
            method: "PATCH",
            headers: { ...supaHeaders, Prefer: "return=minimal" },
            body: JSON.stringify({ payment_status: "canceled" }),
          }
        ).catch(() => {});
      }
      if (resolvedEmail) {
        await fetchImpl(
          `${restBase}/user_tracker_profiles?email=eq.${encodeURIComponent(resolvedEmail)}`,
          {
            method: "PATCH",
            headers: { ...supaHeaders, Prefer: "return=minimal" },
            body: JSON.stringify({ plan_tier: "free" }),
          }
        ).catch(() => {});
      }
      if (tgUserId) {
        await Promise.allSettled([
          fetchImpl(
            `${restBase}/user_tracker_profiles?telegram_chat_id=eq.${encodeURIComponent(tgUserId)}`,
            {
              method: "PATCH",
              headers: { ...supaHeaders, Prefer: "return=minimal" },
              body: JSON.stringify({ plan_tier: "free" }),
            }
          ),
          fetchImpl(`${restBase}/telegram_bot_users?on_conflict=telegram_user_id`, {
            method: "POST",
            headers: { ...supaHeaders, Prefer: "resolution=merge-duplicates,return=minimal" },
            body: JSON.stringify({
              telegram_user_id: tgUserId,
              plan_tier: "free",
              expires_at: null,
            }),
          }),
        ]);
      }
    }

    if (tgUserId) {
      const nextRedisProfile = {
        ...(cachedRedisProfile && typeof cachedRedisProfile === "object" ? cachedRedisProfile : {}),
        telegram_user_id: tgUserId,
        lang,
        plan_tier: "free",
        expires_at: null,
        updated_at: new Date().toISOString(),
      };
      await upstashCmd(
        env,
        ["SET", `${TG_USER_REDIS_PREFIX}${tgUserId}`, JSON.stringify(nextRedisProfile)],
        fetchImpl
      );
    }

    if (isConfiguredValue(botToken)) {
      if (tgUserId) {
        const cancelMsg =
          lang === "ar"
            ? `ℹ️ <b>تم إلغاء اشتراكك في RatePath عبر Paddle.</b>\n\nتم تحويل حسابك إلى الباقة المجانية (حتى 3 أصول). يمكنك إعادة الترقية بالبطاقة أو بـ USDT في أي وقت.`
            : `ℹ️ <b>Your RatePath Paddle subscription has ended.</b>\n\nYour account is now on the Free tier (up to 3 assets). You can re-upgrade by Card or USDT anytime.`;
        await sendTelegramMessage(tgUserId, cancelMsg, botToken, fetchImpl, {
          inline_keyboard: [
            [{ text: lang === "ar" ? "💎 إعادة الاشتراك" : "💎 Re-Subscribe", callback_data: "cb:upgrade_vip" }],
          ],
        });
      }
      if (isConfiguredValue(adminId)) {
        await sendTelegramMessage(
          adminId,
          `📉 <b>Paddle Subscription Canceled</b>\n• TG ID: <code>${tgUserId || "web_only"}</code>\n• Sub: <code>${subscriptionId || "-"}</code>`,
          botToken,
          fetchImpl
        );
      }
    }

    return {
      handled: true,
      status: "downgraded_to_free",
      event_type: eventType,
      telegram_user_id: tgUserId,
      subscription_id: subscriptionId,
    };
  }

  return { handled: true, status: "ignored_event_type", event_type: eventType };
}

export async function onRequestGet(context) {
  return new Response(
    JSON.stringify({
      ok: true,
      service: "ratepath-paddle-webhook",
      configured: isConfiguredValue(context.env?.PADDLE_WEBHOOK_SECRET),
    }),
    { status: 200, headers: JSON_HEADERS }
  );
}

export async function onRequestPost(context) {
  const { request, env } = context;
  const rawBody = await request.text();
  const sigHeader = request.headers.get("paddle-signature") || request.headers.get("Paddle-Signature");

  const valid = await verifyPaddleSignature(rawBody, sigHeader, env?.PADDLE_WEBHOOK_SECRET);
  if (!valid) {
    return new Response(JSON.stringify({ ok: false, error: "invalid_paddle_signature" }), {
      status: 401,
      headers: JSON_HEADERS,
    });
  }

  let payload;
  try {
    payload = JSON.parse(rawBody);
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "invalid_json" }), {
      status: 400,
      headers: JSON_HEADERS,
    });
  }

  try {
    const result = await processPaddleEvent(payload, env, fetch);
    return new Response(JSON.stringify({ ok: true, ...result }), {
      status: 200,
      headers: JSON_HEADERS,
    });
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "internal_error" }), {
      status: 200,
      headers: JSON_HEADERS,
    });
  }
}
