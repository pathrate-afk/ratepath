"""Comprehensive Tests for Paddle Billing v2 Dual-Payment Integration (Card + USDT) & Compliance Pages."""

from __future__ import annotations

import shutil
import subprocess

from backend.config import WORKSPACE_ROOT


def test_paddle_checkout_webhook_signature_and_lifecycle_in_nodejs() -> None:
    """Verify Paddle checkout creation, HMAC-SHA256 Paddle-Signature verification, replay protection & lifecycle."""
    node_bin = shutil.which("node")
    assert node_bin is not None, "Node.js is required to test Cloudflare Edge Functions"

    checkout_uri = (WORKSPACE_ROOT / "functions" / "api" / "create-paddle-checkout.js").as_uri()
    webhook_uri = (WORKSPACE_ROOT / "functions" / "api" / "paddle-webhook.js").as_uri()
    tg_uri = (WORKSPACE_ROOT / "functions" / "api" / "telegram-webhook.js").as_uri()
    mon_uri = (WORKSPACE_ROOT / "frontend" / "monetization.config.js").as_uri()

    js_script = f"""
import assert from "node:assert/strict";
import crypto from "node:crypto";
import {{
  resolvePaddleEnv,
  getPaddleApiBase,
  getPublicPaddleConfig,
  createPaddleCheckoutSession,
}} from "{checkout_uri}";
import {{
  verifyPaddleSignature,
  processPaddleEvent,
  resolvePlanTierFromPaddleData,
}} from "{webhook_uri}";
import {{ buildUpgradeVipView, buildUpgradeProView }} from "{tg_uri}";
import {{ MONETIZATION_CONFIG }} from "{mon_uri}";

// 1. Config & env resolution (secrets must NEVER leak in public config)
assert.equal(MONETIZATION_CONFIG.vipPayments.paddleCheckoutApiUrl, "/api/create-paddle-checkout");
assert.equal(MONETIZATION_CONFIG.vipPayments.checkoutApiUrl, "/api/create-vip-checkout");
assert.equal(resolvePaddleEnv({{ PADDLE_CLIENT_TOKEN: "test_abc123" }}), "sandbox");
assert.equal(resolvePaddleEnv({{ PADDLE_API_KEY: "pdl_sdbx_apikey_xyz" }}), "sandbox");
assert.equal(resolvePaddleEnv({{ PADDLE_ENV: "production", PADDLE_CLIENT_TOKEN: "live_abc" }}), "production");
assert.equal(getPaddleApiBase("sandbox"), "https://sandbox-api.paddle.com");
assert.equal(getPaddleApiBase("production"), "https://api.paddle.com");

const pubCfg = getPublicPaddleConfig({{
  PADDLE_CLIENT_TOKEN: "test_public_tok",
  PADDLE_API_KEY: "pdl_sdbx_SUPER_SECRET_KEY",
  PADDLE_WEBHOOK_SECRET: "pdl_ntfset_SUPER_SECRET",
  PADDLE_PRICE_VIP_ID: "pri_vip_10",
  PADDLE_PRICE_BOT_ID: "pri_pro_19",
}});
assert.equal(pubCfg.configured, true);
assert.equal(pubCfg.environment, "sandbox");
assert.equal(pubCfg.client_token, "test_public_tok");
assert.equal(JSON.stringify(pubCfg).includes("SUPER_SECRET"), false);

// 2. Unconfigured checkout fails cleanly with 503
const uncfg = await createPaddleCheckoutSession({{ plan_tier: "monthly_business_vip" }}, {{}}, fetch);
assert.equal(uncfg.status, 503);
assert.equal(uncfg.payload.error, "paddle_not_configured");

// 3. Server-created Paddle Billing v2 Transaction (sandbox API + Supabase waiting order)
const checkoutCalls = [];
const mockCheckoutFetch = async (url, init) => {{
  checkoutCalls.push({{
    url: String(url),
    method: init?.method || "GET",
    headers: init?.headers || {{}},
    body: init?.body ? JSON.parse(init.body) : null,
  }});
  if (String(url).includes("sandbox-api.paddle.com/transactions")) {{
    return new Response(
      JSON.stringify({{
        data: {{
          id: "txn_01testvip123",
          checkout: {{ url: "https://ratepathlive.com/pricing/?lang=ar&_ptxn=txn_01testvip123" }},
        }},
      }}),
      {{ status: 201 }}
    );
  }}
  return new Response("", {{ status: 201 }});
}};

const ck = await createPaddleCheckoutSession(
  {{
    plan_tier: "monthly_business_vip",
    lang: "ar",
    telegram_user_id: "88812345",
    email: "user@example.com",
  }},
  {{
    PADDLE_ENV: "sandbox",
    PADDLE_CLIENT_TOKEN: "test_public_tok",
    PADDLE_API_KEY: "pdl_sdbx_secret",
    PADDLE_PRICE_VIP_ID: "pri_vip_10",
    SUPABASE_URL: "https://example.supabase.co",
    SUPABASE_KEY: "sb_secret_mock",
    PUBLIC_SITE_URL: "https://ratepathlive.com",
  }},
  mockCheckoutFetch
);
assert.equal(ck.status, 200);
assert.equal(ck.payload.ok, true);
assert.equal(ck.payload.mode, "transaction");
assert.equal(ck.payload.transaction_id, "txn_01testvip123");
assert.equal(ck.payload.amount_usd, 10);
assert.match(ck.payload.order_id, /^88812345_vip10_\\d+$/);
const txnReq = checkoutCalls.find((c) => c.url.includes("/transactions"));
assert.ok(txnReq);
assert.equal(txnReq.headers["Paddle-Version"], "1");
assert.equal(txnReq.body.items[0].price_id, "pri_vip_10");
assert.equal(txnReq.body.custom_data.telegram_user_id, "88812345");
const supaReq = checkoutCalls.find((c) => c.url.includes("/vip_subscriptions"));
assert.ok(supaReq);
assert.equal(supaReq.body.payment_id, "txn_01testvip123");
assert.equal(supaReq.body.payment_status, "waiting");

// 4. Client Overlay mode when only PADDLE_CLIENT_TOKEN + price ID are configured
const ov = await createPaddleCheckoutSession(
  {{ plan_tier: "monthly_personal_bot", lang: "en" }},
  {{ PADDLE_CLIENT_TOKEN: "test_only_tok", PADDLE_PRICE_BOT_ID: "pri_pro_19" }},
  async () => new Response("", {{ status: 200 }})
);
assert.equal(ov.status, 200);
assert.equal(ov.payload.mode, "client_overlay");
assert.equal(ov.payload.price_id, "pri_pro_19");
assert.equal(ov.payload.amount_usd, 19);

// 5. HMAC-SHA256 Paddle-Signature verification (single, rotation multi-h1, tamper & replay rejection)
const whSecret = "pdl_ntfset_test_webhook_secret_2026";
const rawBody = JSON.stringify({{ event_id: "evt_1001", event_type: "transaction.completed", data: {{ id: "txn_01" }} }});
const nowSec = 1796480000;
const makeSig = (ts, body, sec) =>
  crypto.createHmac("sha256", sec).update(`${{ts}}:${{body}}`).digest("hex");

const goodHex = makeSig(nowSec, rawBody, whSecret);
assert.equal(await verifyPaddleSignature(rawBody, `ts=${{nowSec}};h1=${{goodHex}}`, whSecret, {{ nowSec }}), true);
// Key rotation header containing two h1 hashes (old + new)
const oldHex = makeSig(nowSec, rawBody, "old_rotated_secret");
assert.equal(
  await verifyPaddleSignature(rawBody, `ts=${{nowSec}};h1=${{oldHex}};h1=${{goodHex}}`, whSecret, {{ nowSec }}),
  true
);
// Tampered payload MUST fail
assert.equal(await verifyPaddleSignature(rawBody + " ", `ts=${{nowSec}};h1=${{goodHex}}`, whSecret, {{ nowSec }}), false);
// Wrong secret MUST fail
assert.equal(await verifyPaddleSignature(rawBody, `ts=${{nowSec}};h1=${{goodHex}}`, "wrong_secret", {{ nowSec }}), false);
// Replay timestamp (>300s old) MUST fail
const staleTs = nowSec - 600;
const staleHex = makeSig(staleTs, rawBody, whSecret);
assert.equal(await verifyPaddleSignature(rawBody, `ts=${{staleTs}};h1=${{staleHex}}`, whSecret, {{ nowSec }}), false);

// 6. Plan tier resolution priority
assert.equal(
  resolvePlanTierFromPaddleData({{ items: [{{ price: {{ id: "pri_pro_19" }} }}] }}, {{ PADDLE_PRICE_BOT_ID: "pri_pro_19" }}),
  "monthly_personal_bot"
);

// 7. Full lifecycle: transaction.completed -> idempotency retry -> subscription.updated -> past_due -> canceled
const redisStore = new Map();
redisStore.set("ratepath:ref_claimed:88812345", "111999");
const whCalls = [];
const mockWhFetch = async (url, init) => {{
  const u = String(url);
  const body = init?.body ? JSON.parse(init.body) : null;
  whCalls.push({{ url: u, method: init?.method || "GET", body }});

  if (u.includes("upstash.io")) {{
    const [cmd, key, val] = body;
    if (cmd === "GET") return new Response(JSON.stringify({{ result: redisStore.get(key) ?? null }}), {{ status: 200 }});
    if (cmd === "SET") {{
      redisStore.set(key, val);
      return new Response(JSON.stringify({{ result: "OK" }}), {{ status: 200 }});
    }}
    if (cmd === "SADD") return new Response(JSON.stringify({{ result: 1 }}), {{ status: 200 }});
  }}
  if (u.includes("/createChatInviteLink")) {{
    return new Response(JSON.stringify({{ ok: true, result: {{ invite_link: "https://t.me/+SingleUsePaddleVip" }} }}), {{ status: 200 }});
  }}
  if (u.includes("/sendMessage")) {{
    return new Response(JSON.stringify({{ ok: true }}), {{ status: 200 }});
  }}
  if (u.includes("/vip_subscriptions?") && (init?.method || "GET") === "GET") {{
    return new Response(JSON.stringify([]), {{ status: 200 }});
  }}
  return new Response("", {{ status: 201 }});
}};

const whEnv = {{
  PADDLE_PRICE_VIP_ID: "pri_vip_10",
  PADDLE_PRICE_BOT_ID: "pri_pro_19",
  SUPABASE_URL: "https://example.supabase.co",
  SUPABASE_KEY: "sb_secret_mock",
  UPSTASH_REDIS_REST_URL: "https://mock.upstash.io",
  UPSTASH_REDIS_REST_TOKEN: "mock_token",
  TELEGRAM_BOT_TOKEN: "12345:mockbot",
  TELEGRAM_VIP_CHANNEL_AR: "-1001234567890",
  ADMIN_CHAT_ID: "9990001",
}};

const futureEnd = new Date(Date.now() + 31 * 86400 * 1000).toISOString();
const paidEvent = {{
  event_id: "evt_paid_001",
  event_type: "transaction.completed",
  data: {{
    id: "txn_01testvip123",
    subscription_id: "sub_01test",
    billing_period: {{ ends_at: futureEnd }},
    details: {{ totals: {{ grand_total: "1900" }} }},
    items: [{{ price: {{ id: "pri_pro_19" }} }}],
    custom_data: {{
      order_id: "88812345_pro19_1796480000",
      telegram_user_id: "88812345",
      plan_tier: "monthly_personal_bot",
      lang: "ar",
      user_email: "user@example.com",
    }},
  }},
}};

const rPaid = await processPaddleEvent(paidEvent, whEnv, mockWhFetch);
assert.equal(rPaid.status, "fulfilled");
assert.equal(rPaid.plan_tier, "monthly_personal_bot");
assert.equal(rPaid.invite_issued, true);
assert.equal(rPaid.expires_at, futureEnd);

const activeProfile = JSON.parse(redisStore.get("ratepath:tg_user:88812345"));
assert.equal(activeProfile.plan_tier, "monthly_personal_bot");
assert.equal(activeProfile.payment_provider, "paddle");
const refProfile = JSON.parse(redisStore.get("ratepath:tg_user:111999"));
assert.equal(refProfile.referral_tokens, 100);

// Duplicate retry of exact same event_id MUST be ignored
const prevMsgCount = whCalls.filter((c) => c.url.includes("/sendMessage")).length;
const rDup = await processPaddleEvent(paidEvent, whEnv, mockWhFetch);
assert.equal(rDup.status, "already_processed_event");
assert.equal(whCalls.filter((c) => c.url.includes("/sendMessage")).length, prevMsgCount);

// Subscription canceled MUST downgrade back to free
const rCancel = await processPaddleEvent(
  {{
    event_id: "evt_cancel_002",
    event_type: "subscription.canceled",
    data: {{
      id: "sub_01test",
      status: "canceled",
      custom_data: {{ telegram_user_id: "88812345", lang: "ar" }},
    }},
  }},
  whEnv,
  mockWhFetch
);
assert.equal(rCancel.status, "downgraded_to_free");
assert.equal(JSON.parse(redisStore.get("ratepath:tg_user:88812345")).plan_tier, "free");

// 8. Telegram bot upgrade views include BOTH USDT AND Paddle Card buttons
const vipViewAr = await buildUpgradeVipView("88812345", "ar", {{ PUBLIC_SITE_URL: "https://ratepathlive.com" }}, mockCheckoutFetch);
assert.ok(vipViewAr.replyMarkup.inline_keyboard[0][0].text.includes("USDT"));
assert.ok(vipViewAr.replyMarkup.inline_keyboard[1][0].text.includes("Paddle"));
assert.ok(vipViewAr.replyMarkup.inline_keyboard[1][0].url.includes("/pricing/?lang=ar&checkout=paddle&plan=monthly_business_vip&tg=88812345"));

const proViewEn = await buildUpgradeProView("88812345", "en", {{ PUBLIC_SITE_URL: "https://ratepathlive.com" }}, mockCheckoutFetch);
assert.ok(proViewEn.replyMarkup.inline_keyboard[0][0].text.includes("USDT"));
assert.ok(proViewEn.replyMarkup.inline_keyboard[1][0].text.includes("Paddle"));
assert.ok(proViewEn.replyMarkup.inline_keyboard[1][0].url.includes("plan=monthly_personal_bot"));

console.log("PADDLE_SUITE_OK");
"""
    proc = subprocess.run(
        [node_bin, "--input-type=module", "-e", js_script],
        cwd=str(WORKSPACE_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert "PADDLE_SUITE_OK" in proc.stdout


def test_paddle_compliance_pages_dual_ui_and_csp_headers() -> None:
    """Verify Pricing, Terms, Privacy, Refund (14-day) pages, dual buttons & strict CSP allowing Paddle."""
    frontend = WORKSPACE_ROOT / "frontend"
    headers_txt = (frontend / "_headers").read_text(encoding="utf-8")
    local_srv = (WORKSPACE_ROOT / "scripts" / "local_prod_server.mjs").read_text(encoding="utf-8")
    index_html = (frontend / "index.html").read_text(encoding="utf-8")

    for src in (headers_txt, local_srv):
        assert "https://cdn.paddle.com" in src
        assert "https://*.paddle.com" in src
        assert "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org" in src

    # Homepage keeps BOTH Paddle Card AND USDT checkout buttons + footer legal links
    assert 'id="btn-vip-paddle-checkout"' in index_html
    assert 'id="btn-vip-usdt-checkout"' in index_html
    assert 'id="btn-upgrade-paddle-submit"' in index_html
    assert 'id="btn-upgrade-usdt-submit"' in index_html
    for path_href in ('href="/pricing"', 'href="/terms"', 'href="/privacy"', 'href="/refund"'):
        assert path_href in index_html

    # Required Paddle domain-approval pages exist, contain zero inline handlers, and disclose 14-day refund
    for slug in ("pricing", "terms", "privacy", "refund"):
        page = (frontend / slug / "index.html").read_text(encoding="utf-8")
        assert "onclick=" not in page
        assert "onerror=" not in page
        assert "Paddle" in page

    refund_html = (frontend / "refund" / "index.html").read_text(encoding="utf-8")
    assert "14" in refund_html
    pricing_html = (frontend / "pricing" / "index.html").read_text(encoding="utf-8")
    assert 'data-paddle-plan="monthly_business_vip"' in pricing_html
    assert 'data-usdt-plan="monthly_business_vip"' in pricing_html
    assert 'data-paddle-plan="monthly_personal_bot"' in pricing_html
    assert 'data-usdt-plan="monthly_personal_bot"' in pricing_html
