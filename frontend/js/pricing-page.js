/**
 * RatePath (ريت باث) — CSP-Safe Controller for Pricing, Terms, Privacy & Refund Pages.
 * Powers instant EN/AR switching, dual NOWPayments checkout (Card Visa/MC/Apple Pay + Direct USDT),
 * and automatic `?checkout=card` deep links from `@RatePathTerminalBot`.
 */

import { MONETIZATION_CONFIG } from "../monetization.config.js";

const LS_LANG_KEY = "ratepath_lang";

function detectInitialLang() {
  try {
    const q = (new URLSearchParams(window.location.search).get("lang") || "").toLowerCase();
    if (q === "ar" || q === "en") return q;
    const saved = (localStorage.getItem(LS_LANG_KEY) || "").toLowerCase();
    if (saved === "ar" || saved === "en") return saved;
  } catch {
    // Default English
  }
  return "en";
}

function showPageToast(msg) {
  const el = document.getElementById("rp-page-toast");
  const txt = document.getElementById("rp-page-toast-msg");
  if (!el || !txt) return;
  txt.textContent = String(msg || "");
  el.classList.remove("opacity-0", "pointer-events-none", "translate-y-3");
  window.clearTimeout(showPageToast._timer);
  showPageToast._timer = window.setTimeout(() => {
    el.classList.add("opacity-0", "pointer-events-none", "translate-y-3");
  }, 4500);
}

function applyLang(lang) {
  const isAr = lang === "ar";
  document.documentElement.lang = isAr ? "ar" : "en";
  document.documentElement.dir = isAr ? "rtl" : "ltr";
  try {
    localStorage.setItem(LS_LANG_KEY, isAr ? "ar" : "en");
  } catch {
    // Ignore storage errors
  }

  document.querySelectorAll("[data-en][data-ar]").forEach((node) => {
    node.textContent = isAr ? node.getAttribute("data-ar") : node.getAttribute("data-en");
  });
  document.querySelectorAll("[data-placeholder-en][data-placeholder-ar]").forEach((node) => {
    node.setAttribute(
      "placeholder",
      isAr ? node.getAttribute("data-placeholder-ar") : node.getAttribute("data-placeholder-en")
    );
  });

  const toggleBtn = document.getElementById("page-lang-toggle");
  if (toggleBtn) {
    toggleBtn.textContent = isAr ? "🇬🇧 English" : "🇸🇦 العربية";
  }
}

async function launchNowPaymentsCheckout(planTier, paymentMethod, lang, btnEl) {
  const isAr = lang === "ar";
  const tgInput = document.getElementById("pricing-tg-user-id");
  const emailInput = document.getElementById("pricing-user-email");
  const netSelect = document.getElementById("pricing-usdt-network");
  const tgUserId = (tgInput?.value || "").trim().replace(/^@/, "");
  const userEmail = (emailInput?.value || "").trim().toLowerCase();
  const payCurrency =
    paymentMethod === "card" || paymentMethod === "crypto" ? null : netSelect?.value || "usdtbsc";
  const vipCfg = MONETIZATION_CONFIG?.vipPayments || {};
  const checkoutUrl = vipCfg.checkoutApiUrl || "/api/create-vip-checkout";
  const fallbackUrl = String(
    planTier === "monthly_personal_bot"
      ? vipCfg.nowPaymentsPersonalBotUrl || vipCfg.nowPaymentsVipUrl || ""
      : vipCfg.nowPaymentsVipUrl || ""
  ).trim();

  if (btnEl) btnEl.disabled = true;
  try {
    const resp = await fetch(checkoutUrl, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        plan_tier: planTier,
        payment_method: paymentMethod,
        lang: isAr ? "ar" : "en",
        pay_currency: payCurrency,
        telegram_user_id: tgUserId || null,
        email: userEmail || null,
      }),
    });
    const data = await resp.json().catch(() => ({}));
    if (resp.ok && data?.ok && typeof data.invoice_url === "string" && data.invoice_url.startsWith("https://")) {
      window.location.href = data.invoice_url;
      return;
    }
    if (/^https:\/\//i.test(fallbackUrl) && !/placeholder|your_/i.test(fallbackUrl)) {
      window.open(fallbackUrl, "_blank", "noopener,noreferrer");
      return;
    }
    showPageToast(
      isAr
        ? "تعذر إنشاء فاتورة الدفع الآن؛ حاول مجدداً أو تواصل عبر @RatePathTerminalBot."
        : "Invoice could not be initialized right now; please retry or message @RatePathTerminalBot."
    );
  } catch {
    showPageToast(
      isAr ? "تعذر الاتصال ببوابة الدفع حالياً." : "Payment gateway unreachable right now."
    );
  } finally {
    if (btnEl) btnEl.disabled = false;
  }
}

document.addEventListener("DOMContentLoaded", () => {
  let currentLang = detectInitialLang();
  applyLang(currentLang);

  // Pre-fill Telegram ID from deep link (?tg=123456)
  const params = new URLSearchParams(window.location.search);
  const tgParam = (params.get("tg") || "").trim().replace(/[^0-9]/g, "");
  const tgInput = document.getElementById("pricing-tg-user-id");
  if (tgInput && tgParam) {
    tgInput.value = tgParam;
  }

  document.getElementById("page-lang-toggle")?.addEventListener("click", () => {
    currentLang = currentLang === "ar" ? "en" : "ar";
    applyLang(currentLang);
  });

  const secondaryMethod = MONETIZATION_CONFIG?.vipPayments?.cardCheckoutEnabled ? "card" : "crypto";

  document.querySelectorAll("[data-card-plan]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const planTier = btn.getAttribute("data-card-plan") || "monthly_business_vip";
      await launchNowPaymentsCheckout(planTier, secondaryMethod, currentLang, btn);
    });
  });

  document.querySelectorAll("[data-usdt-plan]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const planTier = btn.getAttribute("data-usdt-plan") || "monthly_business_vip";
      await launchNowPaymentsCheckout(planTier, "usdt", currentLang, btn);
    });
  });

  // Auto-open NOWPayments hosted invoice if launched from Telegram Bot deep link (?checkout=crypto or ?checkout=card)
  const autoCheckout = params.get("checkout");
  if (autoCheckout === "crypto" || autoCheckout === "card") {
    const requestedPlan =
      params.get("plan") === "monthly_personal_bot"
        ? "monthly_personal_bot"
        : "monthly_business_vip";
    const resolvedMethod =
      autoCheckout === "card" && MONETIZATION_CONFIG?.vipPayments?.cardCheckoutEnabled ? "card" : "crypto";
    launchNowPaymentsCheckout(requestedPlan, resolvedMethod, currentLang, null);
  }
});
