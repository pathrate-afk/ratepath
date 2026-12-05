/**
 * RatePath (ريت باث) — Lazy-Loaded Paddle Billing (v2) Checkout Client
 *
 * - Keeps initial page load at ZERO extra bytes (only loads `cdn.paddle.com/paddle/v2/paddle.js`
 *   when the user clicks "Pay by Card / Apple Pay" or opens a `?_ptxn=` / `?checkout=paddle` link).
 * - Works seamlessly alongside NOWPayments USDT checkout.
 * - Supports Sandbox (`test_...`) and Production (`live_...`) automatically from server config.
 */

import { MONETIZATION_CONFIG } from "../monetization.config.js";

const PADDLE_SCRIPT_URL = "https://cdn.paddle.com/paddle/v2/paddle.js";
let paddleScriptPromise = null;
let initializedKey = null;

function isRealValue(val) {
  const s = String(val || "").trim();
  return Boolean(s) && !/^(placeholder|your_|changeme)/i.test(s);
}

export function loadPaddleJs() {
  if (typeof window === "undefined") {
    return Promise.reject(new Error("Paddle.js requires a browser environment."));
  }
  if (window.Paddle && typeof window.Paddle.Initialize === "function") {
    return Promise.resolve(window.Paddle);
  }
  if (paddleScriptPromise) return paddleScriptPromise;

  paddleScriptPromise = new Promise((resolve, reject) => {
    const existing = document.querySelector(`script[src="${PADDLE_SCRIPT_URL}"]`);
    if (existing) {
      existing.addEventListener("load", () => resolve(window.Paddle), { once: true });
      existing.addEventListener("error", () => reject(new Error("Failed to load Paddle.js")), { once: true });
      return;
    }
    const script = document.createElement("script");
    script.src = PADDLE_SCRIPT_URL;
    script.async = true;
    script.onload = () => {
      if (window.Paddle) resolve(window.Paddle);
      else reject(new Error("Paddle global unavailable after script load."));
    };
    script.onerror = () => {
      paddleScriptPromise = null;
      reject(new Error("Failed to load Paddle.js"));
    };
    document.head.appendChild(script);
  });

  return paddleScriptPromise;
}

function ensurePaddleInitialized(Paddle, environment, token, onCompleted) {
  const key = `${environment}:${token}`;
  if (initializedKey === key) return;
  if (environment === "sandbox" && Paddle.Environment?.set) {
    Paddle.Environment.set("sandbox");
  }
  Paddle.Initialize({
    token,
    eventCallback: (evt) => {
      if (evt?.name === "checkout.completed" && typeof onCompleted === "function") {
        onCompleted(evt);
      }
    },
  });
  initializedKey = key;
}

/**
 * Open Paddle Card / Apple Pay / Google Pay / PayPal Checkout Overlay (or hosted checkout URL).
 */
export async function launchPaddleCheckout({
  planTier = "monthly_business_vip",
  lang = "ar",
  telegramUserId = "",
  email = "",
  buttonEl = null,
  showToast = null,
} = {}) {
  const isAr = lang !== "en";
  const notify = (msg) => {
    if (typeof showToast === "function") showToast(msg);
  };
  const vipCfg = MONETIZATION_CONFIG?.vipPayments || {};
  const apiUrl = vipCfg.paddleCheckoutApiUrl || "/api/create-paddle-checkout";
  const cleanTg = String(telegramUserId || "").trim().replace(/^@/, "");
  const cleanEmail = String(email || "").trim().toLowerCase();

  if (buttonEl) buttonEl.disabled = true;
  try {
    let data = null;
    let respOk = false;
    try {
      const resp = await fetch(apiUrl, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plan_tier: planTier,
          lang: isAr ? "ar" : "en",
          telegram_user_id: cleanTg || null,
          email: cleanEmail || null,
          source: "ratepath_web",
        }),
      });
      respOk = resp.ok;
      data = await resp.json().catch(() => null);
    } catch {
      respOk = false;
      data = null;
    }

    // Optional frontend-only static config fallback if backend returns 503
    if (!respOk || !data?.ok) {
      const staticToken = isRealValue(vipCfg.paddleClientToken) ? String(vipCfg.paddleClientToken).trim() : null;
      const staticPrice =
        planTier === "monthly_personal_bot"
          ? isRealValue(vipCfg.paddlePersonalBotPriceId)
            ? String(vipCfg.paddlePersonalBotPriceId).trim()
            : null
          : isRealValue(vipCfg.paddleVipPriceId)
            ? String(vipCfg.paddleVipPriceId).trim()
            : null;
      const staticEnv =
        String(vipCfg.paddleEnvironment || "").toLowerCase() === "sandbox" || staticToken?.startsWith("test_")
          ? "sandbox"
          : "production";

      if (staticToken && staticPrice) {
        const Paddle = await loadPaddleJs();
        ensurePaddleInitialized(Paddle, staticEnv, staticToken, () => {
          notify(
            isAr
              ? "✅ تم استلام الدفع عبر البطاقة (Paddle)! جاري تفعيل اشتراكك وإرسال رابط VIP."
              : "✅ Card payment received via Paddle! Activating your subscription now."
          );
        });
        const customData = {
          plan_tier: planTier,
          lang: isAr ? "ar" : "en",
          source: "ratepath_web_client",
        };
        if (/^\d{5,20}$/.test(cleanTg)) customData.telegram_user_id = cleanTg;
        const openOpts = {
          items: [{ priceId: staticPrice, quantity: 1 }],
          customData,
          settings: {
            displayMode: "overlay",
            theme: document.documentElement.dataset.theme === "light" ? "light" : "dark",
            locale: isAr ? "ar" : "en",
            successUrl: `${window.location.origin}/?lang=${isAr ? "ar" : "en"}&vip_checkout=success&provider=paddle&plan=${encodeURIComponent(planTier)}`,
          },
        };
        if (/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(cleanEmail)) {
          openOpts.customer = { email: cleanEmail };
        }
        Paddle.Checkout.open(openOpts);
        return { ok: true, mode: "static_client_overlay" };
      }

      notify(
        isAr
          ? "الدفع بالبطاقة (Paddle) جاهز للتفعيل فور ربط مفاتيح حسابك — يمكنك الدفع الفوري بـ USDT الآن."
          : "Card checkout (Paddle) activates as soon as Paddle keys are connected — instant USDT payment is available now."
      );
      return { ok: false, reason: data?.error || "paddle_not_configured" };
    }

    if (data.mode === "static_link" && typeof data.checkout_url === "string" && data.checkout_url.startsWith("https://")) {
      window.open(data.checkout_url, "_blank", "noopener,noreferrer");
      return { ok: true, mode: "static_link" };
    }

    // Prefer seamless Paddle.js in-page overlay when public client_token is present
    if (isRealValue(data.client_token)) {
      const Paddle = await loadPaddleJs();
      const theme = document.documentElement.dataset.theme === "light" ? "light" : "dark";
      ensurePaddleInitialized(Paddle, data.environment || "production", data.client_token, () => {
        notify(
          isAr
            ? "✅ تم الدفع بنجاح عبر البطاقة (Paddle)! سيتم تفعيل باقتك وإرسال رابط قناة VIP تلقائياً."
            : "✅ Paddle card payment successful! Your tier and VIP invite link are activating automatically."
        );
      });

      const checkoutOpts = {
        settings: {
          displayMode: "overlay",
          theme,
          locale: isAr ? "ar" : "en",
          successUrl: data.success_url,
        },
      };
      if (data.transaction_id) {
        checkoutOpts.transactionId = data.transaction_id;
      } else if (data.price_id) {
        checkoutOpts.items = [{ priceId: data.price_id, quantity: 1 }];
        if (data.custom_data) checkoutOpts.customData = data.custom_data;
      }
      if (data.customer_email) {
        checkoutOpts.customer = { email: data.customer_email };
      }

      Paddle.Checkout.open(checkoutOpts);
      return { ok: true, mode: data.mode || "overlay", orderId: data.order_id };
    }

    // Redirect fallback if only checkout_url (default payment link) is available
    if (typeof data.checkout_url === "string" && data.checkout_url.startsWith("https://")) {
      window.location.href = data.checkout_url;
      return { ok: true, mode: "redirect", orderId: data.order_id };
    }

    notify(
      isAr
        ? "تعذر فتح نافذة الدفع بالبطاقة الآن؛ يمكنك استخدام خيار USDT الفوري."
        : "Could not open card checkout right now; instant USDT checkout is available."
    );
    return { ok: false, reason: "missing_checkout_target" };
  } catch {
    notify(
      isAr
        ? "تعذر الاتصال بخدمة الدفع بالبطاقة (Paddle)؛ جرّب مجدداً أو استخدم USDT."
        : "Unable to reach Paddle checkout right now; please retry or use USDT."
    );
    return { ok: false, reason: "network_or_sdk_error" };
  } finally {
    if (buttonEl) buttonEl.disabled = false;
  }
}

/**
 * Automatically initialize Paddle.js when a visitor lands via a Paddle `?_ptxn=txn_...` payment link
 * so Paddle opens the overlay seamlessly on the configured default payment page.
 */
export async function resumePendingPaddleTransaction({ lang = "ar", showToast = null } = {}) {
  try {
    const params = new URLSearchParams(window.location.search);
    const ptxn = (params.get("_ptxn") || "").trim();
    if (!ptxn) return false;

    const vipCfg = MONETIZATION_CONFIG?.vipPayments || {};
    const apiUrl = vipCfg.paddleCheckoutApiUrl || "/api/create-paddle-checkout";
    const resp = await fetch(apiUrl, { method: "GET" });
    const cfg = resp.ok ? await resp.json().catch(() => null) : null;
    const token = isRealValue(cfg?.client_token)
      ? cfg.client_token
      : isRealValue(vipCfg.paddleClientToken)
        ? vipCfg.paddleClientToken
        : null;
    if (!token) return false;

    const env = cfg?.environment || (token.startsWith("test_") ? "sandbox" : "production");
    const Paddle = await loadPaddleJs();
    const isAr = lang !== "en";
    ensurePaddleInitialized(Paddle, env, token, () => {
      if (typeof showToast === "function") {
        showToast(
          isAr
            ? "✅ تم الدفع بنجاح عبر البطاقة (Paddle)! تم تفعيل اشتراكك."
            : "✅ Card payment completed via Paddle! Your subscription is now active."
        );
      }
    });
    return true;
  } catch {
    return false;
  }
}
