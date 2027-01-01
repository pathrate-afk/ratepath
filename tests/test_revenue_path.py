"""Money path: web purchases without a Telegram ID get delivered, renewals keep days, partners obey geo rules, posts are capped."""

from __future__ import annotations

import asyncio
import dataclasses
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx

from backend.config import Settings, WORKSPACE_ROOT
from backend.telegram_bot import PUBLIC_DAILY_POST_CAP, claim_public_daily_slot

_JS = r"""
import assert from "node:assert/strict";
import { createVipCheckoutSession, onRequestPost as checkoutPost } from "./functions/api/create-vip-checkout.js";
import { processNowPaymentsIpn } from "./functions/api/nowpayments-webhook.js";
import { processTelegramUpdate } from "./functions/api/telegram-webhook.js";
import { selectGeoCompliantPartners } from "./frontend/js/affiliates.js";
import { MONETIZATION_CONFIG } from "./frontend/monetization.config.js";

const env = {
  NOWPAYMENTS_API_KEY: "k", SUPABASE_URL: "https://x.supabase.co", SUPABASE_KEY: "s",
  UPSTASH_REDIS_REST_URL: "https://redis.test", UPSTASH_REDIS_REST_TOKEN: "t",
  TELEGRAM_BOT_TOKEN: "1:B", TELEGRAM_VIP_CHANNEL_AR: "-1001", ADMIN_CHAT_ID: "999",
};
const rows = new Map(), redis = new Map(), botUsers = new Map(), sent = [], kicked = [];
let invoice, invites = 0, redisDown = false, dbDown = false;
const json = (o) => new Response(JSON.stringify(o), { status: 200 });
const mock = async (url, init = {}) => {
  const u = String(url), body = init.body ? JSON.parse(init.body) : null;
  if (u.includes("nowpayments.io")) { invoice = body; return json({ id: 7, invoice_url: "https://nowpayments.io/i" }); }
  if (u.startsWith("https://redis.test")) {
    if (redisDown) return new Response("quota", { status: 429 });
    const [c, k, v] = body;
    if (c === "SET") redis.set(k, v);
    if (c === "INCR") { redis.set(k, (redis.get(k) || 0) + 1); return json({ result: redis.get(k) }); }
    return json({ result: c === "GET" ? redis.get(k) ?? null : "OK" });
  }
  if (dbDown && u.includes("supabase.co")) return new Response("down", { status: 503 });
  if (u.includes("/telegram_bot_users")) {
    const id = body?.telegram_user_id || (new URL(u).searchParams.get("telegram_user_id") || "").replace("eq.", "");
    if (body) { botUsers.set(id, { ...botUsers.get(id), ...body }); return json([]); }
    return json(botUsers.has(id) ? [botUsers.get(id)] : []);
  }
  if (u.includes("banChatMember") && !u.includes("unban")) { kicked.push(String(body.user_id)); return json({ ok: true }); }
  if (u.includes("/vip_subscriptions")) {
    if (init.method === "POST") { rows.set(body.order_id, { telegram_user_id: null, expires_at: null, ...body }); return json([]); }
    const q = new URL(u).searchParams, row = rows.get((q.get("order_id") || "").replace("eq.", ""));
    if (init.method === "PATCH") {
      const done = ["finished", "confirmed"].includes(row?.payment_status), want = q.get("payment_status") || "";
      const hit = row && !(q.get("telegram_user_id") === "is.null" && row.telegram_user_id) &&
        !(want.startsWith("not.in.") && done) && !(want.startsWith("in.") && !done);
      if (hit) Object.assign(row, body);
      return init.headers.Prefer === "return=representation" ? json(hit ? [{ order_id: row.order_id }] : []) : new Response(null, { status: 204 });
    }
    return json(row ? [row] : []);
  }
  if (u.includes("createChatInviteLink")) { invites++; return json({ ok: true, result: { invite_link: "https://t.me/+x" } }); }
  if (u.includes("sendMessage")) { sent.push(body); return json({ ok: true, result: {} }); }
  return json([]);
};
const start = (id, order) => processTelegramUpdate(
  { message: { chat: { id, type: "private" }, from: { id, language_code: "ar" }, text: `/start claim_${order}` } }, env, mock);
const days = (iso) => Math.round((Date.parse(iso) - Date.now()) / 86400000);
const pay = (order_id) => processNowPaymentsIpn({ order_id, payment_status: "finished", price_amount: 10, payment_id: 1 }, env, mock);

// 1. Paid on the website with no Telegram ID, then claimed in the bot
const a = (await createVipCheckoutSession({ lang: "ar" }, env, mock)).payload.order_id;
assert.equal(invoice.success_url, `https://t.me/RatePathTerminalBot?start=claim_${a}`);
assert.ok(`claim_${a}`.length <= 64, "Telegram start parameter limit");
await pay(a);
assert.equal((await start(50001, a)).status, "activated");
assert.ok(sent.some((m) => String(m.chat_id) === "50001" && m.text.includes("https://t.me/+x")));
assert.equal(days(rows.get(a).expires_at), 30);

// 2. Repeating the link gives no extra days or invites, and nobody else can take the order
const before = invites;
assert.equal((await start(50001, a)).status, "already_active");
assert.equal((await start(50002, a)).status, "invalid");
assert.equal(invites, before);
assert.equal(days(rows.get(a).expires_at), 30);

// 3. Claimed before the network confirms: the payment webhook delivers it
const b = (await createVipCheckoutSession({ lang: "ar" }, env, mock)).payload.order_id;
assert.equal((await start(50003, b)).status, "pending");
assert.equal((await pay(b)).telegram_user_id, "50003");

// 4. Early renewal keeps remaining days; a repeated webhook adds nothing
const c = (await createVipCheckoutSession({ telegram_user_id: "50001" }, env, mock)).payload.order_id;
assert.equal(invoice.success_url, `https://t.me/RatePathTerminalBot?start=claim_${c}`);
await pay(c); await pay(c);
assert.equal(days(rows.get(c).expires_at), 60);
// The buyer opening the return link still gets the invite, even if the bot could not message them first
sent.length = 0;
assert.equal((await start(50001, c)).status, "already_active");
assert.ok(sent[0].text.includes("https://t.me/+x"));

// 4b. Instant activation: the first full on-chain sighting activates; a short payment never does
const ipn = (order_id, payment_status, actually_paid) => processNowPaymentsIpn({ order_id, payment_status, actually_paid, pay_amount: 39, price_amount: 39, payment_id: 2 }, env, mock);
const y = (await createVipCheckoutSession({ telegram_user_id: "50009", plan_tier: "yearly_business_vip" }, env, mock)).payload.order_id;
assert.equal(invoice.price_amount, 39);
assert.equal((await ipn(y, "confirming", 1)).status, "confirming");
assert.equal((await ipn(y, "confirmed", 38)).status, "confirmed");
assert.equal(rows.get(y).expires_at, null);
assert.equal(rows.get(y).payment_status, "partially_paid"); // "confirmed" would unlock VIP in the bot
sent.length = 0;
await ipn(y, "partially_paid", 38);
assert.ok(sent.some((m) => String(m.chat_id) === "50009" && m.text.includes(y)));
assert.equal((await ipn(y, "confirming", 39)).status, "fulfilled");
assert.equal(days(rows.get(y).expires_at), 365);
assert.equal((await ipn(y, "finished", 39)).status, "already_fulfilled");

// 4c. Two status webhooks at the same moment add the days once
const z = (await createVipCheckoutSession({ telegram_user_id: "50010" }, env, mock)).payload.order_id;
const both = (await Promise.all([ipn(z, "confirming", 39), ipn(z, "confirmed", 39)])).map((r) => r.status).sort();
assert.deepEqual(both, ["fulfilled", "in_progress"]);
assert.equal(days(rows.get(z).expires_at), 30);

// 4d. The buyer opens the bot while the payment webhook is still running
const w = (await createVipCheckoutSession({}, env, mock)).payload.order_id;
sent.length = 0;
const racing = async (url, init) => {
  if (String(url).includes("createChatInviteLink") && !rows.get(w).telegram_user_id) rows.get(w).telegram_user_id = "50011";
  return mock(url, init);
};
await processNowPaymentsIpn({ order_id: w, payment_status: "confirming", pay_amount: 5, actually_paid: 5, price_amount: 5, payment_id: 3 }, env, racing);
assert.ok(sent.some((m) => String(m.chat_id) === "50011"));
assert.equal(days(rows.get(w).expires_at), 30);

// 4e. Orders sold before the price change still activate
const legacy = await processNowPaymentsIpn({ order_id: "50012_pro19_1760000000", payment_status: "finished", price_amount: 19, payment_id: 4 }, env, mock);
assert.equal(legacy.plan_tier, "monthly_personal_bot");

// 4f. Redis outage: selling and activating go on, a renewal keeps its days, and simultaneous webhooks count once
const buy = async (id) => (await createVipCheckoutSession({ telegram_user_id: id }, env, mock)).payload.order_id;
await pay("50020_vip5_1760000000");
redisDown = true;
const r2 = await buy("50020");
const outage = (await Promise.all([ipn(r2, "confirming", 39), ipn(r2, "confirmed", 39)])).map((r) => r.status).sort();
assert.deepEqual(outage, ["fulfilled", "in_progress"]);
assert.equal(days(rows.get(r2).expires_at), 60);
const realFetch = globalThis.fetch;
globalThis.fetch = mock;
const press = await checkoutPost({ env, request: new Request("https://ratepathlive.com/api/create-vip-checkout", { method: "POST", headers: { "Content-Type": "application/json", Origin: "https://ratepathlive.com" }, body: "{}" }) });
globalThis.fetch = realFetch;
assert.equal(press.status, 200);
redisDown = false;

// 4g. Database outage: nothing is half-activated, the webhook fails so NOWPayments sends it again
const db = await buy("50021");
dbDown = true;
await assert.rejects(pay(db));
dbDown = false;
assert.equal((await pay(db)).status, "fulfilled");

// 4h. Refunding a renewal takes back only its own days; refunding the last paid order ends VIP
const profile = (id) => JSON.parse(redis.get(`ratepath:tg_user:${id}`));
const first = "50022_vip5_1760000000"; await pay(first); // order ids carry the second they were made in
const renewal = await buy("50022"); await pay(renewal);
assert.equal((await ipn(renewal, "refunded")).status, "revoked");
assert.equal((await ipn(renewal, "refunded")).status, "refunded");
assert.equal(profile("50022").plan_tier, "monthly_business_vip");
assert.equal(days(profile("50022").expires_at), 30);
assert.equal(days(botUsers.get("50022").expires_at), 30);
assert.deepEqual(kicked, []);
await ipn(first, "refunded");
assert.equal(profile("50022").plan_tier, "free");
assert.equal(botUsers.get("50022").plan_tier, "free");
assert.deepEqual(kicked, ["50022"]);

// 4i. A paid order is claimable while its subscription runs, not after
const late = (await createVipCheckoutSession({}, env, mock)).payload.order_id;
await pay(late);
rows.get(late).created_at = new Date(Date.now() - 20 * 864e5).toISOString();
assert.equal((await start(50023, late)).status, "activated");
const over = (await createVipCheckoutSession({}, env, mock)).payload.order_id;
await pay(over);
rows.get(over).expires_at = new Date(Date.now() - 864e5).toISOString();
assert.equal((await start(50024, over)).status, "invalid");

// 5. Offshore exchanges are never promoted in the EU, Turkey, Syria or an unknown country; only links that pay are shown
for (const countryCode of ["DE", "SE", "TR", "SY", "GLOBAL", "XX"]) {
  for (const category of ["crypto", "gold", "fiat"]) {
    const ids = selectGeoCompliantPartners({ countryCode, category, affiliatesConfig: MONETIZATION_CONFIG.affiliates, affiliatesEnabled: true, maxCount: 9 }).map((p) => p.id);
    assert.deepEqual(ids, ["tradingview"], `${countryCode}/${category}`);
  }
}
console.log("REVENUE_PATH_OK");
"""


def test_web_purchase_claim_renewal_and_partner_geo_rules() -> None:
    node = shutil.which("node")
    assert node, "Node.js is required"
    proc = subprocess.run(
        [node, "--input-type=module", "-e", _JS],
        capture_output=True, text=True, encoding="utf-8", cwd=WORKSPACE_ROOT, check=False,
    )
    assert proc.returncode == 0 and "REVENUE_PATH_OK" in proc.stdout, proc.stderr


def test_public_daily_cap_blocks_after_limit_and_resets_next_day(tmp_path: Path) -> None:
    cfg = dataclasses.replace(Settings.load(), upstash_redis_rest_url="placeholder", upstash_redis_rest_token="placeholder")
    day1, day2 = (datetime(2026, 12, d, 9, tzinfo=timezone.utc) for d in (22, 23))

    async def _run() -> tuple[list[bool], bool, bool]:
        async with httpx.AsyncClient() as client:
            async def claim(key: str, now: datetime) -> bool:
                ok, _ = await claim_public_daily_slot(key, cfg, now_utc=now, client=client, local_state_path=tmp_path / "cap.json")
                return ok
            first = [await claim("public_ar", day1) for _ in range(PUBLIC_DAILY_POST_CAP + 1)]
            return first, await claim("public_en", day1), await claim("public_ar", day2)

    first, other_channel, next_day = asyncio.run(_run())
    assert first == [True] * PUBLIC_DAILY_POST_CAP + [False]
    assert other_channel and next_day


def test_affiliate_click_counter_and_inline_partner_slots() -> None:
    """Verify /api/aff-click increments rp:aff:<partner>:<yyyymmdd> with zero PII and partner cards match geo rules."""
    node = shutil.which("node")
    assert node, "Node.js is required"
    js = r"""
import assert from "node:assert/strict";
import { recordAffiliateClick, onRequestPost } from "./functions/api/aff-click.js";
import { renderAffiliateCardsHtml, selectNativeAffiliateCards } from "./frontend/js/affiliates.js";

const pipelineCalls = [];
const mockFetch = async (url, init) => {
  pipelineCalls.push({ url: String(url), body: JSON.parse(init.body) });
  return new Response(JSON.stringify([{ result: 7 }, { result: 1 }]), { status: 200 });
};
const env = { UPSTASH_REDIS_REST_URL: "https://redis.test", UPSTASH_REDIS_REST_TOKEN: "tok" };
const fixedDate = new Date("2026-12-26T10:00:00Z");

// 1. Valid partner increments exact key rp:aff:<partner>:<yyyymmdd> with zero personal data
const r1 = await recordAffiliateClick("ByBit", env, mockFetch, fixedDate);
assert.equal(r1.ok, true);
assert.equal(r1.key, "rp:aff:bybit:20261226");
assert.equal(r1.count, 7);
assert.equal(pipelineCalls.length, 1);
assert.deepEqual(pipelineCalls[0].body[0], ["INCR", "rp:aff:bybit:20261226"]);

// 2. Rejects unknown / Redis-injection partner IDs cleanly (HTTP 400)
for (const bad of ["", "unknown_broker", "bybit:2026\r\nFLUSHALL", "../etc"]) {
  const rb = await recordAffiliateClick(bad, env, mockFetch, fixedDate);
  assert.equal(rb.ok, false);
  assert.equal(rb.status, 400);
}
assert.equal(pipelineCalls.length, 1, "Invalid partner must NEVER hit Upstash");

// 3. Rejects oversized bodies (HTTP 413) and checks CORS allow-list
const bigReq = new Request("https://ratepathlive.com/api/aff-click", {
  method: "POST",
  headers: { "Content-Type": "application/json", Origin: "https://evil.example" },
  body: JSON.stringify({ partner: "bybit", pad: "x".repeat(1200) }),
});
const bigResp = await onRequestPost({ request: bigReq, env: {} });
assert.equal(bigResp.status, 413);
assert.equal(bigResp.headers.get("Access-Control-Allow-Origin"), null);

const okReq = new Request("https://ratepathlive.com/api/aff-click", {
  method: "POST",
  headers: { "Content-Type": "application/json", Origin: "https://ratepathlive.com" },
  body: JSON.stringify({ partner: "wise" }),
});
const okResp = await onRequestPost({ request: okReq, env: {} });
assert.equal(okResp.status, 200);
assert.equal(okResp.headers.get("Access-Control-Allow-Origin"), "https://ratepathlive.com");

// 4. Native slot selection & labelled card HTML include data-aff-partner, rel="sponsored noopener" & Sponsored/إعلان
const cfg = { bybit: "https://www.bybitglobal.com/en/invite/?ref=TEST", wise: "https://wise.com/invite/u/TEST" };
const usdtCards = selectNativeAffiliateCards({ countryCode: "AE", affiliatesConfig: cfg, affiliatesEnabled: true, slot: "usdt", maxCount: 1 });
const remTr = selectNativeAffiliateCards({ countryCode: "TR", affiliatesConfig: cfg, affiliatesEnabled: true, slot: "remittance", maxCount: 1 });
const remSy = selectNativeAffiliateCards({ countryCode: "SY", affiliatesConfig: cfg, affiliatesEnabled: true, slot: "remittance", maxCount: 1 });
assert.equal(usdtCards.length, 1);
assert.equal(usdtCards[0].id, "bybit");
assert.equal(remTr.length, 1);
assert.equal(remTr[0].id, "wise");
assert.equal(remSy.length, 0, "Sanctioned SY must stay blocked for Wise");

const htmlAr = renderAffiliateCardsHtml(remTr, true);
assert.ok(htmlAr.includes('data-aff-partner="wise"'));
assert.ok(htmlAr.includes('rel="sponsored noopener noreferrer"'));
assert.ok(htmlAr.includes("إعلان"));
console.log("AFF_CLICK_OK");
"""
    proc = subprocess.run(
        [node, "--input-type=module", "-e", js],
        capture_output=True, text=True, encoding="utf-8", cwd=WORKSPACE_ROOT, check=False,
    )
    assert proc.returncode == 0 and "AFF_CLICK_OK" in proc.stdout, proc.stderr

    app_src = (WORKSPACE_ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    assert 'data-aff-slot="usdt"' in app_src
    assert 'data-aff-slot="remittance"' in app_src
    assert 'data-aff-partner=' in app_src
