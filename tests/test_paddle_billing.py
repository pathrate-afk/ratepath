"""Tests for Dual Payment Flow: NOWPayments Card (Visa/MC Fiat) + Direct USDT, with Paddle Hidden on UI."""

from __future__ import annotations

import shutil
import subprocess

from backend.config import WORKSPACE_ROOT


def test_nowpayments_card_and_usdt_dual_checkout_and_60d_webhook_in_nodejs() -> None:
    """Verify NOWPayments Card invoices omit pay_currency, map VIP card to $20/60d, and fulfill 60d expiry."""
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to test Cloudflare Edge Functions"

    np_checkout_uri = (WORKSPACE_ROOT / "functions" / "api" / "create-vip-checkout.js").as_uri()
    np_webhook_uri = (WORKSPACE_ROOT / "functions" / "api" / "nowpayments-webhook.js").as_uri()
    tg_uri = (WORKSPACE_ROOT / "functions" / "api" / "telegram-webhook.js").as_uri()
    mon_uri = (WORKSPACE_ROOT / "frontend" / "monetization.config.js").as_uri()

    js_script = f"""
import assert from "node:assert/strict";
import {{ createVipCheckoutSession, normalizePaymentMethod }} from "{np_checkout_uri}";
import {{ parseOrderIdMetadata, processNowPaymentsIpn }} from "{np_webhook_uri}";
import {{ buildUpgradeVipView, buildUpgradeProView }} from "{tg_uri}";
import {{ MONETIZATION_CONFIG }} from "{mon_uri}";

// 1. Config flags: Multi-crypto enabled, Card pending KYB (false), Paddle hidden (false)
assert.equal(MONETIZATION_CONFIG.vipPayments.multiCryptoCheckoutEnabled, true);
assert.equal(MONETIZATION_CONFIG.vipPayments.cardCheckoutEnabled, false);
assert.equal(MONETIZATION_CONFIG.vipPayments.paddleEnabled, false);
assert.equal(MONETIZATION_CONFIG.vipPayments.vipCardTwoMonthPriceUsd, "20");
assert.equal(normalizePaymentMethod("card"), "card");
assert.equal(normalizePaymentMethod("visa"), "card");
assert.equal(normalizePaymentMethod("crypto"), "crypto");
assert.equal(normalizePaymentMethod("multi"), "crypto");
assert.equal(normalizePaymentMethod("usdt"), "usdt");
assert.equal(normalizePaymentMethod(undefined), "usdt");

const calls = [];
const mockFetch = async (url, init) => {{
  const body = init?.body ? JSON.parse(init.body) : null;
  calls.push({{ url: String(url), method: init?.method || "GET", body }});
  if (String(url).includes("api.nowpayments.io/v1/invoice")) {{
    return new Response(
      JSON.stringify({{ id: "inv_card_1", invoice_url: "https://nowpayments.io/payment/?iid=inv_card_1" }}),
      {{ status: 200 }}
    );
  }}
  return new Response("", {{ status: 201 }});
}};

const env = {{
  NOWPAYMENTS_API_KEY: "np_live_mock",
  PUBLIC_SITE_URL: "https://ratepathlive.com",
}};

// 2. Business VIP via Card -> $20 / 60 days (clears ~$18 card minimum), pay_currency omitted
const vipCard = await createVipCheckoutSession(
  {{ plan_tier: "monthly_business_vip", payment_method: "card", lang: "ar", telegram_user_id: "55599911" }},
  env,
  mockFetch
);
assert.equal(vipCard.status, 200);
assert.equal(vipCard.payload.amount_usd, 20);
assert.equal(vipCard.payload.duration_days, 60);
assert.equal(vipCard.payload.plan_tier, "monthly_business_vip");
assert.equal(vipCard.payload.payment_method, "card");
assert.match(vipCard.payload.order_id, /^55599911_vip2m_\\d+$/);
const vipCardReq = calls[calls.length - 1].body;
assert.equal("pay_currency" in vipCardReq, false, "pay_currency must be omitted for card/fiat invoice");
assert.equal(vipCardReq.is_fixed_rate, false);
assert.ok(vipCardReq.success_url.includes("method=card"));

// 3. Personal Bot Pro via Card -> $19 / 30 days, pay_currency omitted
const proCard = await createVipCheckoutSession(
  {{ plan_tier: "monthly_personal_bot", payment_method: "card", lang: "en", telegram_user_id: "55599911" }},
  env,
  mockFetch
);
assert.equal(proCard.status, 200);
assert.equal(proCard.payload.amount_usd, 19);
assert.equal(proCard.payload.duration_days, 30);
assert.match(proCard.payload.order_id, /^55599911_pro19_\\d+$/);
assert.equal("pay_currency" in calls[calls.length - 1].body, false);

// 4. Business VIP via Multi-Crypto (300+ coins) -> $10 / 30 days, pay_currency omitted, floating rate
const vipMulti = await createVipCheckoutSession(
  {{ plan_tier: "monthly_business_vip", payment_method: "crypto", lang: "ar", telegram_user_id: "55599911" }},
  env,
  mockFetch
);
assert.equal(vipMulti.status, 200);
assert.equal(vipMulti.payload.amount_usd, 10);
assert.equal(vipMulti.payload.duration_days, 30);
assert.equal(vipMulti.payload.pay_currency, "multi_crypto");
assert.equal("pay_currency" in calls[calls.length - 1].body, false);
assert.equal(calls[calls.length - 1].body.is_fixed_rate, false);

// 4b. Business VIP via USDT -> stays $10 / 30 days with explicit pay_currency & floating rate (no $4.60 fixed lock spread)
const vipUsdt = await createVipCheckoutSession(
  {{ plan_tier: "monthly_business_vip", payment_method: "usdt", pay_currency: "usdtton", lang: "ar", telegram_user_id: "55599911" }},
  env,
  mockFetch
);
assert.equal(vipUsdt.status, 200);
assert.equal(vipUsdt.payload.amount_usd, 10);
assert.equal(vipUsdt.payload.duration_days, 30);
assert.equal(calls[calls.length - 1].body.pay_currency, "usdtton");
assert.equal(calls[calls.length - 1].body.is_fixed_rate, false);

// 5. Webhook parses vip2m -> 60-day Business VIP expiry
const parsed2m = parseOrderIdMetadata("55599911_vip2m_1796600000", 20);
assert.equal(parsed2m.planTier, "monthly_business_vip");
assert.equal(parsed2m.durationDays, 60);
assert.equal(parsed2m.telegramUserId, "55599911");
assert.equal(parseOrderIdMetadata("RPVIP2M-ABC-123", 20).durationDays, 60);

const ipnRes = await processNowPaymentsIpn(
  {{ order_id: "55599911_vip2m_1796600000", payment_status: "finished", payment_id: "pay_2m", price_amount: 20, pay_currency: "usd" }},
  {{}},
  async () => new Response("", {{ status: 200 }})
);
assert.equal(ipnRes.status, "fulfilled");
assert.equal(ipnRes.plan_tier, "monthly_business_vip");
const daysRemaining = (Date.parse(ipnRes.expires_at) - Date.now()) / (86400 * 1000);
assert.ok(daysRemaining >= 59 && daysRemaining <= 61, `Expected ~60 days, got ${{daysRemaining}}`);

// 6. Telegram bot shows USDT + 300+ coins by default (NO Paddle), and flips to Card when NOWPAYMENTS_CARD_ENABLED=true
const vipViewAr = await buildUpgradeVipView("55599911", "ar", {{ PUBLIC_SITE_URL: "https://ratepathlive.com" }}, mockFetch);
assert.ok(vipViewAr.replyMarkup.inline_keyboard[0][0].text.includes("USDT"));
assert.ok(vipViewAr.replyMarkup.inline_keyboard[1][0].text.includes("300"));
assert.ok(vipViewAr.replyMarkup.inline_keyboard[1][0].url.includes("checkout=crypto"));
assert.equal(JSON.stringify(vipViewAr).toLowerCase().includes("paddle"), false);

const proViewEn = await buildUpgradeProView("55599911", "en", {{ PUBLIC_SITE_URL: "https://ratepathlive.com" }}, mockFetch);
assert.ok(proViewEn.replyMarkup.inline_keyboard[0][0].text.includes("USDT"));
assert.ok(proViewEn.replyMarkup.inline_keyboard[1][0].text.includes("300+ Coins"));
assert.equal(JSON.stringify(proViewEn).toLowerCase().includes("paddle"), false);

const vipCardFlag = await buildUpgradeVipView("55599911", "en", {{ PUBLIC_SITE_URL: "https://ratepathlive.com", NOWPAYMENTS_CARD_ENABLED: "true" }}, mockFetch);
assert.ok(vipCardFlag.replyMarkup.inline_keyboard[1][0].text.includes("Visa / Mastercard"));
assert.ok(vipCardFlag.replyMarkup.inline_keyboard[1][0].url.includes("checkout=card"));

console.log("NOWPAY_DUAL_OK");
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", js_script],
        cwd=str(WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert "NOWPAY_DUAL_OK" in proc.stdout


def test_paddle_hidden_from_public_ui_and_nowpayments_card_active() -> None:
    """Verify Paddle is completely hidden from public HTML, i18n, and CSP while NOWPayments Card + USDT UI is intact."""
    frontend = WORKSPACE_ROOT / "frontend"
    headers_txt = (frontend / "_headers").read_text(encoding="utf-8")
    local_srv = (WORKSPACE_ROOT / "scripts" / "local_prod_server.mjs").read_text(encoding="utf-8")
    index_html = (frontend / "index.html").read_text(encoding="utf-8")
    i18n_js = (frontend / "js" / "i18n.js").read_text(encoding="utf-8")

    # Tight CSP without unused Paddle origins
    for src in (headers_txt, local_srv):
        assert "paddle.com" not in src.lower()
        assert "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org" in src

    # Homepage renders dual NOWPayments Card + USDT buttons with zero Paddle text
    assert "paddle" not in index_html.lower()
    assert "paddle" not in i18n_js.lower()
    assert 'id="btn-vip-card-checkout"' in index_html
    assert 'id="btn-vip-usdt-checkout"' in index_html
    assert 'id="btn-upgrade-card-submit"' in index_html
    assert 'id="btn-upgrade-usdt-submit"' in index_html

    # Legal & pricing pages stay clean, live, CSP-safe, deliverable email, zero Paddle mentions
    for slug in ("pricing", "terms", "privacy", "refund"):
        page = (frontend / slug / "index.html").read_text(encoding="utf-8")
        assert "onclick=" not in page
        assert "onerror=" not in page
        assert "paddle" not in page.lower()
        assert "NOWPayments" in page
        if slug != "pricing":
            assert "ahamowi@gmail.com" in page

    pricing_html = (frontend / "pricing" / "index.html").read_text(encoding="utf-8")
    assert 'data-card-plan="monthly_business_vip"' in pricing_html
    assert 'data-usdt-plan="monthly_business_vip"' in pricing_html
    assert 'data-card-plan="monthly_personal_bot"' in pricing_html
    assert 'data-usdt-plan="monthly_personal_bot"' in pricing_html
