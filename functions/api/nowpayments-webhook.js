/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `POST /api/nowpayments-webhook`
 *
 * Official NOWPayments IPN Webhook Handler:
 * 1. Verifies `x-nowpayments-sig` HMAC-SHA512 signature over recursively sorted JSON keys
 *    using `env.NOWPAYMENTS_IPN_SECRET` (constant-time compare).
 * 2. Parses `order_id` metadata (`{telegram_user_id}_{plan}_{timestamp}` OR `RPVIP-/RPVIP1Y-`).
 * 3. As soon as the full amount is seen on-chain (`confirming`), or on `confirmed` / `finished`:
 *    - Upgrades the user to VIP (50 assets) and sets `expires_at` (30 or 365 days) across Supabase (`vip_subscriptions`, `user_tracker_profiles`,
 *      `telegram_bot_users`) AND Upstash Redis (`ratepath:tg_user:{telegram_user_id}`).
 *    - Generates a single-use (`member_limit: 1`, 24h expiry) Telegram VIP invite link
 *      (using `TELEGRAM_VIP_CHANNEL_AR`/`TELEGRAM_VIP_CHANNEL_EN` or `VIP_CHANNEL_ID`).
 *    - Delivers instant confirmation + private VIP invite link directly to the user on Telegram
 *      and notifies `ADMIN_CHAT_ID`.
 */

const JSON_HEADERS = {
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex",
};
const SUPABASE_SERVER_UA = "RatePath-Edge/2.0 (server)";
const COMPLETED_STATUSES = new Set(["finished", "confirmed"]);
const IN_FLIGHT_STATUSES = new Set(["confirming", "confirmed", "sending"]);
const SUBSCRIPTION_DAYS = 30;
const TG_USER_REDIS_PREFIX = "ratepath:tg_user:";
const TG_USERS_INDEX_REDIS_KEY = "ratepath:tg_users:index";
const REF_CLAIMED_REDIS_PREFIX = "ratepath:ref_claimed:";
const REF_PAID_BONUS_REDIS_PREFIX = "ratepath:ref_paid_bonus:";
const REFERRAL_PAID_UPGRADE_TOKENS = 100;

export function sortObjectKeysDeep(val) {
  if (Array.isArray(val)) return val.map(sortObjectKeysDeep);
  if (val && typeof val === "object") {
    const sorted = {};
    for (const key of Object.keys(val).sort()) {
      sorted[key] = sortObjectKeysDeep(val[key]);
    }
    return sorted;
  }
  return val;
}

export function parseOrderIdMetadata(orderId, priceAmount = 10) {
  const raw = String(orderId || "").trim();
  const structured = raw.match(
    /^(\d{5,20})_(vip5|vip39|vip10|vip2m|pro19|monthly_business_vip|monthly_business_vip_2m|monthly_personal_bot)_(\d+)$/i
  );
  if (structured) {
    const tgId = structured[1];
    const planTok = structured[2].toLowerCase();
    if (planTok === "vip39") {
      return { telegramUserId: tgId, planTier: "monthly_business_vip", durationDays: 365 };
    }
    if (planTok === "vip2m" || planTok === "monthly_business_vip_2m") {
      return { telegramUserId: tgId, planTier: "monthly_business_vip", durationDays: 60 };
    }
    const tier =
      planTok === "pro19" || planTok === "monthly_personal_bot"
        ? "monthly_personal_bot"
        : "monthly_business_vip";
    return { telegramUserId: tgId, planTier: tier, durationDays: SUBSCRIPTION_DAYS };
  }
  if (raw.startsWith("RPVIP1Y-")) {
    return { telegramUserId: null, planTier: "monthly_business_vip", durationDays: 365 };
  }
  if (raw.startsWith("RPVIP2M-")) {
    return { telegramUserId: null, planTier: "monthly_business_vip", durationDays: 60 };
  }
  const fallbackTier =
    raw.startsWith("RPBOT-") || Number(priceAmount) >= 19
      ? "monthly_personal_bot"
      : "monthly_business_vip";
  return { telegramUserId: null, planTier: fallbackTier, durationDays: SUBSCRIPTION_DAYS };
}

function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function getExpectedMinPriceUsd(orderId, existingRow) {
  if (existingRow && Number(existingRow.amount_usd) > 0) {
    return Number(existingRow.amount_usd);
  }
  const raw = String(orderId || "").trim();
  if (raw.startsWith("RPVIP1Y-") || /_vip39_\d+$/.test(raw)) return 39;
  if (raw.startsWith("RPBOT-") || /_pro19_\d+$/.test(raw)) return 19;
  return 5;
}

async function removeUserFromVipChannels(tgUserId, env, fetchImpl = fetch) {
  const botToken = String(env?.TELEGRAM_BOT_TOKEN || "").trim();
  if (!tgUserId || !botToken || botToken.toLowerCase() === "placeholder") return;
  const channels = [env?.TELEGRAM_VIP_CHANNEL_AR, env?.TELEGRAM_VIP_CHANNEL_EN, env?.VIP_CHANNEL_ID]
    .map((c) => String(c || "").trim())
    .filter((c, i, arr) => c && c.toLowerCase() !== "placeholder" && arr.indexOf(c) === i);
  for (const chatId of channels) {
    try {
      await fetchImpl(`https://api.telegram.org/bot${botToken}/banChatMember`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, user_id: Number(tgUserId) }),
      });
      await fetchImpl(`https://api.telegram.org/bot${botToken}/unbanChatMember`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ chat_id: chatId, user_id: Number(tgUserId), only_if_banned: true }),
      });
    } catch {
      // Best-effort channel revocation
    }
  }
}

/** Activate on first full on-chain sighting instead of waiting for confirmations; never on a short payment. */
function isPaymentSufficient(ipn, status, expectedMinUsd = 5) {
  const currency = String(ipn?.price_currency || "usd").trim().toLowerCase();
  if (currency !== "usd") return false;
  const rawPrice = ipn?.price_amount != null ? Number(ipn.price_amount) : expectedMinUsd;
  if (!Number.isFinite(rawPrice) || rawPrice + 0.01 < expectedMinUsd) return false;
  if (status === "finished") return true;
  if (!IN_FLIGHT_STATUSES.has(status)) return false;
  if (ipn?.pay_amount == null || ipn?.actually_paid == null) return status === "confirmed";
  return Number(ipn.pay_amount) > 0 && Number(ipn.actually_paid) >= Number(ipn.pay_amount);
}

function timingSafeEqualHex(a, b) {
  const s1 = String(a || "").trim().toLowerCase();
  const s2 = String(b || "").trim().toLowerCase();
  if (!s1 || !s2 || s1.length !== s2.length) return false;
  let diff = 0;
  for (let i = 0; i < s1.length; i++) {
    diff |= s1.charCodeAt(i) ^ s2.charCodeAt(i);
  }
  return diff === 0;
}

export async function verifyNowPaymentsSignature(payloadObj, sigHeader, ipnSecret) {
  const secret = String(ipnSecret || "").trim();
  const provided = String(sigHeader || "").trim().toLowerCase();
  if (!secret || secret.toLowerCase() === "placeholder" || !provided) return false;

  const canonicalJson = JSON.stringify(sortObjectKeysDeep(payloadObj));
  const enc = new TextEncoder();
  const cryptoKey = await crypto.subtle.importKey(
    "raw",
    enc.encode(secret),
    { name: "HMAC", hash: "SHA-512" },
    false,
    ["sign"]
  );
  const sigBuf = await crypto.subtle.sign("HMAC", cryptoKey, enc.encode(canonicalJson));
  const computedHex = Array.from(new Uint8Array(sigBuf))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("");
  return timingSafeEqualHex(computedHex, provided);
}

async function upstashCmd(env, cmdArray, fetchImpl = fetch) {
  const url = String(env?.UPSTASH_REDIS_REST_URL || "").trim().replace(/\/+$/, "");
  const token = String(env?.UPSTASH_REDIS_REST_TOKEN || "").trim();
  if (!url || !token || url.toLowerCase() === "placeholder" || token.toLowerCase() === "placeholder") {
    return null;
  }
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
  if (!channelId || !botToken || String(channelId).toLowerCase() === "placeholder") return null;
  const expireDate = Math.floor(Date.now() / 1000) + 86400; // 24-hour single-use invite
  try {
    const resp = await fetchImpl(`https://api.telegram.org/bot${botToken}/createChatInviteLink`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        chat_id: channelId,
        member_limit: 1,
        expire_date: expireDate,
        name: `RatePath VIP USDT ${new Date().toISOString().slice(0, 10)}`,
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
  if (!chatId || !botToken) return false;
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

/** Redis profile backed by its Supabase copy, so a Redis outage never loses days the customer already paid for. */
async function loadStoredProfile(tgUserId, env, supa, fetchImpl) {
  let cached = null;
  let row = null;
  const rawCached = await upstashCmd(env, ["GET", `${TG_USER_REDIS_PREFIX}${tgUserId}`], fetchImpl);
  try {
    cached = JSON.parse(rawCached);
  } catch {
    // Unreadable cache entry: use the Supabase copy
  }
  if (supa) {
    try {
      const resp = await fetchImpl(
        `${supa.restBase}/telegram_bot_users?telegram_user_id=eq.${encodeURIComponent(tgUserId)}&select=*&limit=1`,
        { headers: supa.headers }
      );
      if (resp.ok) row = (await resp.json())?.[0] || null;
    } catch {
      // The Redis copy is enough
    }
  }
  if (!cached && !row) return null;
  const laterMs = Math.max(Date.parse(cached?.expires_at || "") || 0, Date.parse(row?.expires_at || "") || 0);
  return { ...row, ...cached, expires_at: laterMs ? new Date(laterMs).toISOString() : null };
}

/** `isClaim`: a paid web order is being linked to its buyer's Telegram, so deliver it without re-extending it. */
export async function processNowPaymentsIpn(ipnPayload, env, fetchImpl = fetch, { isClaim = false } = {}) {
  const orderId = String(ipnPayload?.order_id || "").trim();
  const paymentStatus = String(ipnPayload?.payment_status || "").trim().toLowerCase();
  const paymentId = ipnPayload?.payment_id != null ? String(ipnPayload.payment_id) : null;
  const priceAmount = Number(ipnPayload?.price_amount || 5);

  if (!orderId) {
    return { handled: false, reason: "missing_order_id" };
  }

  const parsedMeta = parseOrderIdMetadata(orderId, priceAmount);

  const supaUrl = String(env?.SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const supaKey = String(env?.SUPABASE_KEY || "").trim();
  const hasSupa =
    Boolean(supaUrl && supaKey) &&
    supaUrl.toLowerCase() !== "placeholder" &&
    supaKey.toLowerCase() !== "placeholder";
  const restBase = supaUrl.endsWith("/rest/v1") ? supaUrl : `${supaUrl}/rest/v1`;
  const supaHeaders = {
    apikey: supaKey,
    Authorization: `Bearer ${supaKey}`,
    "User-Agent": SUPABASE_SERVER_UA,
    "Content-Type": "application/json",
  };

  const supa = hasSupa ? { restBase, headers: supaHeaders } : null;
  const orderUrl = `${restBase}/vip_subscriptions?order_id=eq.${encodeURIComponent(orderId)}`;
  // True when a row matched. Throws when the database is unavailable, so NOWPayments sends the webhook again.
  const patchOrder = async (filter, body) => {
    const resp = await fetchImpl(`${orderUrl}${filter}&select=order_id`, {
      method: "PATCH",
      headers: { ...supaHeaders, Prefer: "return=representation" },
      body: JSON.stringify(body),
    });
    if (!resp.ok) throw new Error(`order_update_failed_${resp.status}`);
    return (await resp.json()).length > 0;
  };

  const botToken = String(env?.TELEGRAM_BOT_TOKEN || "").trim();
  const rawAdminId = String(env?.ADMIN_TELEGRAM_ID || env?.ADMIN_CHAT_ID || "").trim();
  const adminId = rawAdminId.toLowerCase() === "placeholder" ? "" : rawAdminId;

  let existingRow = null;
  if (hasSupa) {
    const rGet = await fetchImpl(`${orderUrl}&select=*&limit=1`, { headers: supaHeaders });
    if (!rGet.ok) throw new Error(`order_read_failed_${rGet.status}`);
    existingRow = (await rGet.json())?.[0] || null;
  }

  // Idempotency guard: if already fulfilled for this order, skip duplicate fulfillment (but REVOKE on failed/refunded!)
  if (
    !isClaim &&
    existingRow &&
    COMPLETED_STATUSES.has(String(existingRow.payment_status || "")) &&
    (existingRow.invite_link_issued || existingRow.expires_at)
  ) {
    if (paymentStatus === "failed" || paymentStatus === "refunded") {
      // Only one webhook may take this order's days back
      if (!(await patchOrder("&payment_status=in.(finished,confirmed)", { payment_status: paymentStatus }))) {
        return { handled: true, status: "already_revoked", order_id: orderId };
      }
      const revTgId = existingRow.telegram_user_id ? String(existingRow.telegram_user_id) : null;
      const stored = revTgId ? await loadStoredProfile(revTgId, env, supa, fetchImpl) : null;
      // Take back only what this order added; days from other payments stay
      const leftMs = (Date.parse(stored?.expires_at || "") || 0) - parsedMeta.durationDays * 86400 * 1000;
      const keepsVip = leftMs > Date.now();
      const next = {
        plan_tier: keepsVip ? stored.plan_tier : "free",
        expires_at: keepsVip ? new Date(leftMs).toISOString() : null,
      };
      const patchRow = (query, body) =>
        fetchImpl(`${restBase}/${query}`, {
          method: "PATCH",
          headers: { ...supaHeaders, Prefer: "return=minimal" },
          body: JSON.stringify(body),
        }).catch(() => {});
      if (stored) {
        await upstashCmd(
          env,
          ["SET", `${TG_USER_REDIS_PREFIX}${revTgId}`, JSON.stringify({ ...stored, ...next })],
          fetchImpl
        );
        await patchRow(`telegram_bot_users?telegram_user_id=eq.${encodeURIComponent(revTgId)}`, next);
      }
      if (!keepsVip) {
        const free = { plan_tier: "free" };
        if (revTgId) {
          await patchRow(`user_tracker_profiles?telegram_chat_id=eq.${encodeURIComponent(revTgId)}`, free);
          await removeUserFromVipChannels(revTgId, env, fetchImpl);
        }
        if (existingRow.user_email) {
          await patchRow(`user_tracker_profiles?email=eq.${encodeURIComponent(existingRow.user_email)}`, free);
        }
      }
      await sendTelegramMessage(
        adminId,
        `⚠️ Order <code>${escapeHtml(orderId)}</code> was activated, but its payment is now <b>${escapeHtml(paymentStatus)}</b>. ` +
          (keepsVip
            ? `Its ${parsedMeta.durationDays} days were removed; VIP from earlier payments runs until ${next.expires_at.slice(0, 10)}.`
            : "VIP access has been revoked."),
        botToken,
        fetchImpl
      );
      return { handled: true, status: "revoked", order_id: orderId, expires_at: next.expires_at };
    }
    return { handled: true, status: "already_fulfilled", order_id: orderId };
  }

  const expectedMinUsd = getExpectedMinPriceUsd(orderId, existingRow);
  const isPaid = isPaymentSufficient(ipnPayload, paymentStatus, expectedMinUsd);
  let inviteLink = existingRow?.invite_link_issued || null;
  let expiresAt = existingRow?.expires_at || null;

  const tgUserId =
    String(existingRow?.telegram_user_id || parsedMeta.telegramUserId || "").trim() || null;

  const cachedRedisProfile = tgUserId ? await loadStoredProfile(tgUserId, env, supa, fetchImpl) : null;

  const lang =
    existingRow?.lang === "en" || cachedRedisProfile?.lang === "en" ? "en" : "ar";
  const resolvedTier = existingRow?.plan_tier || parsedMeta.planTier;

  const durationDays = parsedMeta.durationDays || SUBSCRIPTION_DAYS;
  if (isPaid) {
    if (!isClaim || !expiresAt) {
      // Early renewals keep the days the customer already paid for
      const baseMs = Math.max(Date.now(), Date.parse(cachedRedisProfile?.expires_at || "") || 0);
      expiresAt = new Date(baseMs + durationDays * 86400 * 1000).toISOString();
    }
    const targetVipChannel =
      (lang === "en" ? env?.TELEGRAM_VIP_CHANNEL_EN : env?.TELEGRAM_VIP_CHANNEL_AR) ||
      env?.VIP_CHANNEL_ID ||
      env?.TELEGRAM_VIP_CHANNEL_AR ||
      env?.TELEGRAM_VIP_CHANNEL_EN;
    if (botToken && targetVipChannel) {
      inviteLink = await createSingleUseVipInviteLink(targetVipChannel, botToken, fetchImpl);
    }
  }

  if (hasSupa) {
    // Every reader treats "confirmed" / "finished" as an active subscription, so a short payment never gets them
    let storedStatus = paymentStatus || "waiting";
    if (isPaid && paymentStatus !== "finished") storedStatus = "confirmed";
    if (!isPaid && COMPLETED_STATUSES.has(paymentStatus)) storedStatus = "partially_paid";
    const patchBody = {
      payment_status: storedStatus,
      payment_id: paymentId || existingRow?.payment_id || null,
      // Omitted when unknown so a claim made meanwhile is not erased
      ...(tgUserId ? { telegram_user_id: tgUserId } : {}),
      invite_link_issued: inviteLink,
      expires_at: expiresAt,
    };
    let saved;
    if (existingRow) {
      // Status webhooks can arrive together; only the first to complete the order may add days
      saved = await patchOrder(isClaim ? "" : "&payment_status=not.in.(finished,confirmed)", patchBody);
    } else {
      const resp = await fetchImpl(`${restBase}/vip_subscriptions`, {
        method: "POST",
        headers: { ...supaHeaders, Prefer: "return=minimal" },
        body: JSON.stringify({
          order_id: orderId,
          amount_usd: Number.isFinite(priceAmount) ? priceAmount : 5,
          plan_tier: resolvedTier,
          lang,
          ...patchBody,
        }),
      });
      // `order_id` is unique: 409 means another webhook stored it first
      if (!resp.ok && resp.status !== 409) throw new Error(`order_insert_failed_${resp.status}`);
      saved = resp.ok;
    }
    if (isPaid && !saved) return { handled: false, status: "in_progress", order_id: orderId };

    try {
      // Sync active paid tier into user_tracker_profiles & telegram_bot_users when paid
      if (isPaid) {
        if (existingRow?.user_email) {
          await fetchImpl(
            `${restBase}/user_tracker_profiles?email=eq.${encodeURIComponent(existingRow.user_email)}`,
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
      }
    } catch {
      // Logged best-effort
    }
  }

  // Sync instant paid tier upgrade into Upstash Redis hot profile (<50ms unlock in bot!)
  if (isPaid && tgUserId) {
    const nextRedisProfile = {
      ...(cachedRedisProfile && typeof cachedRedisProfile === "object" ? cachedRedisProfile : {}),
      telegram_user_id: tgUserId,
      lang,
      plan_tier: resolvedTier,
      expires_at: expiresAt,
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

  if (isPaid && botToken) {
    const isPersonalBot = resolvedTier === "monthly_personal_bot";
    if (tgUserId) {
      const inviteBlockAr = inviteLink
        ? `\n\n🔑 رابط الدخول الخاص لقناة VIP (للاستخدام مرة واحدة خلال 24 ساعة):\n${inviteLink}`
        : "";
      const inviteBlockEn = inviteLink
        ? `\n\n🔑 Your private single-use VIP channel invite link (valid 24h):\n${inviteLink}`
        : "";
      const userMsg =
        lang === "ar"
          ? `✅ <b>تم تفعيل اشتراكك بنجاح!</b>\n\n` +
            `💎 الباقة: <b>${isPersonalBot ? "البوت الشخصي الذكي Pro + VIP" : "Business VIP + البوت الشخصي"}</b>\n` +
            `📊 الحد النشط الآن: <b>50 أصلاً</b> مع أولوية التنبيهات الفورية لمدة <b>${durationDays} يوماً</b>.` +
            `${inviteBlockAr}\n\n` +
            `🤖 اضغط الزر أدناه لإضافة أصولك الآن أو أرسل /watchlist.\n\n` +
            `⚖️ <i>خدمة برمجية لمتابعة البيانات وتنبيهات الأسعار فقط وليست نصيحة استثمارية.</i>`
          : `✅ <b>Your Subscription Is Now Active!</b>\n\n` +
            `💎 Plan: <b>${isPersonalBot ? "Personal Bot Pro + VIP" : "Business VIP + Personal Bot"}</b>\n` +
            `📊 Active Limit: <b>50 assets</b> with priority breakout alerts for <b>${durationDays} days</b>.` +
            `${inviteBlockEn}\n\n` +
            `🤖 Tap below to add your assets now or send /watchlist.\n\n` +
            `⚖️ <i>Informational data &amp; price-alert service only — not investment advice.</i>`;
      const markup = {
        inline_keyboard: [
          [
            {
              text: lang === "ar" ? "➕ إضافة أصل الآن" : "➕ Add Asset Now",
              callback_data: "cb:add_menu",
            },
            {
              text: lang === "ar" ? "📊 قائمة متابعتي" : "📊 My Watchlist",
              callback_data: "cb:watchlist",
            },
          ],
        ],
      };
      await sendTelegramMessage(tgUserId, userMsg, botToken, fetchImpl, markup);
    }

    // Viral Referral Paid Upgrade Bonus (+100 referral tokens to referrer, once per referred user)
    let referralBonusAwarded = false;
    let rewardedReferrerId = null;
    if (tgUserId) {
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

      if (referrerId && referrerId !== tgUserId) {
        const paidKey = `${REF_PAID_BONUS_REDIS_PREFIX}${tgUserId}`;
        const alreadyRewarded = await upstashCmd(env, ["GET", paidKey], fetchImpl);
        if (!alreadyRewarded) {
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
          referralBonusAwarded = true;
          rewardedReferrerId = referrerId;
        }
      }
    }

    if (!isClaim && adminId) {
      const adminMsg =
        `💰 <b>New RatePath USDT Payment Confirmed!</b>\n` +
        `• Plan: <code>${escapeHtml(resolvedTier)}</code>\n` +
        `• User TG ID: <code>${escapeHtml(tgUserId || "web_only")}</code>\n` +
        `• Order: <code>${escapeHtml(orderId)}</code>\n` +
        `• Amount: <code>$${escapeHtml(priceAmount)} USD</code> (${escapeHtml(String(ipnPayload?.pay_currency || "USDT").toUpperCase())})\n` +
        `• Expires: <code>${escapeHtml(String(expiresAt || "").slice(0, 10))}</code>\n` +
        `• Invite Issued: ${inviteLink ? "✅ Yes" : "⚠️ Manual follow-up"}` +
        (referralBonusAwarded ? `\n• Referral Bonus: +100 tokens -> <code>${escapeHtml(rewardedReferrerId)}</code>` : "");
      await sendTelegramMessage(adminId, adminMsg, botToken, fetchImpl);
    }
  }

  if (paymentStatus === "partially_paid" && tgUserId) {
    await sendTelegramMessage(
      tgUserId,
      lang === "ar"
        ? `⚠️ وصلت دفعتك ناقصة، لذلك لم يتفعّل الاشتراك بعد. أرسل /support مع رقم الطلب:\n<code>${escapeHtml(orderId)}</code>`
        : `⚠️ Your payment arrived short, so the subscription is not active yet. Send /support with your order ID:\n<code>${escapeHtml(orderId)}</code>`,
      botToken,
      fetchImpl
    );
  }

  // The buyer may have opened the bot while this webhook was running: deliver to them now
  if (isPaid && !tgUserId && !isClaim && hasSupa) {
    const rLinked = await fetchImpl(
      `${restBase}/vip_subscriptions?order_id=eq.${encodeURIComponent(orderId)}&select=telegram_user_id&limit=1`,
      { headers: supaHeaders }
    ).catch(() => null);
    const linkedRow = rLinked?.ok ? (await rLinked.json().catch(() => []))?.[0] : null;
    if (linkedRow?.telegram_user_id) {
      return processNowPaymentsIpn(ipnPayload, env, fetchImpl, { isClaim: true });
    }
  }

  return {
    handled: true,
    status: isPaid ? "fulfilled" : paymentStatus,
    order_id: orderId,
    telegram_user_id: tgUserId,
    plan_tier: resolvedTier,
    expires_at: expiresAt,
    invite_issued: Boolean(inviteLink),
  };
}

const MAX_WEBHOOK_BODY_BYTES = 64 * 1024;

export async function onRequestPost(context) {
  const { request, env } = context;
  const contentLength = Number(request.headers.get("content-length") || 0);
  if (Number.isFinite(contentLength) && contentLength > MAX_WEBHOOK_BODY_BYTES) {
    return new Response(JSON.stringify({ ok: false, error: "payload_too_large" }), {
      status: 413,
      headers: JSON_HEADERS,
    });
  }

  let payload;
  try {
    const rawText = await request.text();
    if (new TextEncoder().encode(rawText).byteLength > MAX_WEBHOOK_BODY_BYTES) {
      return new Response(JSON.stringify({ ok: false, error: "payload_too_large" }), {
        status: 413,
        headers: JSON_HEADERS,
      });
    }
    payload = JSON.parse(rawText);
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "invalid_json" }), {
      status: 400,
      headers: JSON_HEADERS,
    });
  }

  const sig = request.headers.get("x-nowpayments-sig");
  const valid = await verifyNowPaymentsSignature(payload, sig, env?.NOWPAYMENTS_IPN_SECRET);
  if (!valid) {
    console.warn(JSON.stringify({ event: "nowpayments_ipn_invalid_sig", status: 401 }));
    return new Response(JSON.stringify({ ok: false, error: "invalid_ipn_signature" }), {
      status: 401,
      headers: JSON_HEADERS,
    });
  }

  try {
    const result = await processNowPaymentsIpn(payload, env, fetch);
    // Any non-2xx answer makes NOWPayments send the notification again
    const busy = result.status === "in_progress";
    return new Response(JSON.stringify({ ok: !busy, ...result }), {
      status: busy ? 409 : 200,
      headers: JSON_HEADERS,
    });
  } catch {
    return new Response(JSON.stringify({ ok: false, error: "internal_error" }), {
      status: 500,
      headers: JSON_HEADERS,
    });
  }
}
