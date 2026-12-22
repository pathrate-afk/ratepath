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
import { createVipCheckoutSession } from "./functions/api/create-vip-checkout.js";
import { processNowPaymentsIpn } from "./functions/api/nowpayments-webhook.js";
import { processTelegramUpdate } from "./functions/api/telegram-webhook.js";
import { selectGeoCompliantPartners } from "./frontend/js/affiliates.js";
import { MONETIZATION_CONFIG } from "./frontend/monetization.config.js";

const env = {
  NOWPAYMENTS_API_KEY: "k", SUPABASE_URL: "https://x.supabase.co", SUPABASE_KEY: "s",
  UPSTASH_REDIS_REST_URL: "https://redis.test", UPSTASH_REDIS_REST_TOKEN: "t",
  TELEGRAM_BOT_TOKEN: "1:B", TELEGRAM_VIP_CHANNEL_AR: "-1001", ADMIN_CHAT_ID: "999",
};
const rows = new Map(), redis = new Map(), sent = [];
let invoice, invites = 0;
const json = (o) => new Response(JSON.stringify(o), { status: 200 });
const mock = async (url, init = {}) => {
  const u = String(url), body = init.body ? JSON.parse(init.body) : null;
  if (u.includes("nowpayments.io")) { invoice = body; return json({ id: 7, invoice_url: "https://nowpayments.io/i" }); }
  if (u.startsWith("https://redis.test")) {
    const [c, k, v] = body;
    if (c === "SET") redis.set(k, v);
    return json({ result: c === "GET" ? redis.get(k) ?? null : "OK" });
  }
  if (u.includes("/vip_subscriptions")) {
    if (init.method === "POST") { rows.set(body.order_id, { telegram_user_id: null, expires_at: null, ...body }); return json([]); }
    const q = new URL(u).searchParams, row = rows.get((q.get("order_id") || "").replace("eq.", ""));
    if (init.method === "PATCH") {
      if (row && !(q.get("telegram_user_id") === "is.null" && row.telegram_user_id)) Object.assign(row, body);
      return new Response(null, { status: 204 });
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
assert.ok(invoice.success_url.startsWith("https://ratepathlive.com/"));
await pay(c); await pay(c);
assert.equal(days(rows.get(c).expires_at), 60);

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
