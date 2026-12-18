/**
 * Offline Phase 3 Verification Suite (Zero Network Calls):
 * 1. Exact decimal parity between JS BigInt `evaluateQuantRiskBigInt` and Python `RiskSizer.evaluate`
 *    across 12 diverse test vectors (LONG/SHORT, XAUUSD/BTCUSDT, blocks, edge rounding).
 * 2. Latency benchmark confirming `/risk` executes in << 50ms.
 * 3. End-to-end `processTelegramUpdate` verification for admin gating, `/sim <SYMBOL>`,
 *    `/sim stats`, missing/expired Redis cache, and `/risk` with zero LLM calls.
 */

import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

import {
  QUANT_CALIBRATION_STATS_KEY,
  QUANT_REDIS_KEY_PREFIX,
  evaluateQuantRiskBigInt,
} from "../../shared/quant_skills.js";
import { processTelegramUpdate } from "../../functions/api/telegram-webhook.js";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const PY_CANDIDATES = [
  path.join(ROOT, ".venv", "Scripts", "python.exe"),
  path.join(ROOT, ".venv", "bin", "python"),
  "python",
  "python3",
];
const PYTHON_BIN = PY_CANDIDATES.find((p) => p === "python" || p === "python3" || fs.existsSync(p));

// ---------------------------------------------------------------------------
// 1. Exact Decimal Parity: JS Fixed-Point BigInt vs Python Decimal RiskSizer
// ---------------------------------------------------------------------------

const PARITY_VECTORS = [
  { name: "XAUUSD LONG PASS", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2640", takeProfit: "2670" },
  { name: "XAUUSD SHORT PASS", symbol: "XAUUSD", balanceUsd: "25000.50", riskPct: "0.75", entry: "2680.25", stopLoss: "2692.75", takeProfit: "2650.25" },
  { name: "BTCUSDT LONG PASS", symbol: "BTCUSDT", balanceUsd: "5000", riskPct: "1", entry: "68000", stopLoss: "67000", takeProfit: "70000" },
  { name: "BTCUSDT SHORT PASS (live dry-run levels)", symbol: "BTCUSDT", balanceUsd: "5000", riskPct: "1", entry: "44294.9", stopLoss: "45571.98", takeProfit: "41740.73" },
  { name: "XAUUSD LEVERAGE CAP BLOCK (>10x)", symbol: "XAUUSD", balanceUsd: "1000", riskPct: "5", entry: "2650", stopLoss: "2649", takeProfit: "2655" },
  { name: "BTCUSDT LEVERAGE CAP BLOCK (>3x)", symbol: "BTCUSDT", balanceUsd: "1000", riskPct: "5", entry: "68000", stopLoss: "67850", takeProfit: "68900" },
  { name: "XAUUSD NET RR BLOCK (<1.2)", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2640", takeProfit: "2661" },
  { name: "BTCUSDT FEE-CRUSHED NET RR BLOCK", symbol: "BTCUSDT", balanceUsd: "10000", riskPct: "1", entry: "68000", stopLoss: "67780", takeProfit: "68440" },
  { name: "XAUUSD SIZE BELOW MIN STEP BLOCK", symbol: "XAUUSD", balanceUsd: "100", riskPct: "0.5", entry: "2650", stopLoss: "2600", takeProfit: "2750" },
  { name: "DAILY LOSS LIMIT BLOCK", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2640", takeProfit: "2670", dailyLossPct: "3.0" },
  { name: "EVENT BLACKOUT BLOCK", symbol: "BTCUSDT", balanceUsd: "5000", riskPct: "1", entry: "68000", stopLoss: "67000", takeProfit: "70000", eventBlackout: true },
  { name: "INVALID PRICE LEVELS", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2660", takeProfit: "2670" },
];

const pyScript = `
import json, sys
from decimal import Decimal
from engines.quant_skills.quant_engine import RiskSizer

vectors = json.loads(sys.stdin.read())
out = []
for v in vectors:
    r = RiskSizer.evaluate(
        symbol=v["symbol"],
        balance_usd=Decimal(str(v["balanceUsd"])),
        risk_pct=Decimal(str(v["riskPct"])),
        entry=Decimal(str(v["entry"])),
        stop_loss=Decimal(str(v["stopLoss"])),
        take_profit=Decimal(str(v["takeProfit"])),
        daily_loss_pct=Decimal(str(v.get("dailyLossPct", "0"))),
        event_blackout=bool(v.get("eventBlackout", False)),
    )
    out.append(r.to_dict())
print(json.dumps(out))
`;

const pyRaw = execFileSync(PYTHON_BIN, ["-c", pyScript], {
  cwd: ROOT,
  input: JSON.stringify(PARITY_VECTORS),
  encoding: "utf-8",
});
const pyResults = JSON.parse(pyRaw);

const COMPARE_FIELDS = [
  "symbol",
  "direction",
  "verdict",
  "block_reasons",
  "position_size",
  "unit_label",
  "notional_usd",
  "effective_leverage",
  "max_leverage",
  "planned_risk_usd",
  "actual_risk_usd",
  "gross_rr",
  "net_rr",
  "cost_per_unit",
];

for (let i = 0; i < PARITY_VECTORS.length; i++) {
  const vec = PARITY_VECTORS[i];
  const jsRes = evaluateQuantRiskBigInt(vec);
  const pyRes = pyResults[i];
  assert.equal(jsRes.ok, true, `JS risk call failed on ${vec.name}`);
  for (const field of COMPARE_FIELDS) {
    assert.deepEqual(
      jsRes[field],
      pyRes[field],
      `Mismatch on [${vec.name}] field "${field}": JS=${JSON.stringify(jsRes[field])} vs PY=${JSON.stringify(pyRes[field])}`
    );
  }
}
console.log(`[PASS] JS BigInt <-> Python Decimal exact parity verified across all ${PARITY_VECTORS.length} vectors.`);

// ---------------------------------------------------------------------------
// 2. Speed Benchmark (<50ms per /risk call)
// ---------------------------------------------------------------------------

const t0 = performance.now();
for (let i = 0; i < 1000; i++) {
  evaluateQuantRiskBigInt(PARITY_VECTORS[i % 4]);
}
const totalMs = performance.now() - t0;
const avgMs = totalMs / 1000;
assert.ok(avgMs < 50, `Expected <50ms per /risk call, got ${avgMs.toFixed(3)}ms`);
console.log(`[PASS] BigInt /risk speed: 1,000 calls in ${totalMs.toFixed(2)}ms (avg ${avgMs.toFixed(4)}ms/call << 50ms).`);

// ---------------------------------------------------------------------------
// 3. End-to-End Webhook Tests: Admin Gate, /sim, /sim stats, /risk (0 LLM)
// ---------------------------------------------------------------------------

const ENV = {
  ADMIN_TELEGRAM_ID: "999000111",
  TELEGRAM_BOT_TOKEN: "12345:TEST_TOKEN",
  UPSTASH_REDIS_REST_URL: "https://mock-upstash.local",
  UPSTASH_REDIS_REST_TOKEN: "mock_redis_token",
};

const sampleBtcSnapshot = {
  schema_version: "quant_snapshot_v1",
  symbol: "BTCUSDT",
  signal_state: "HIGH_CONVICTION",
  direction: "SHORT",
  conviction_score: 95,
  market_regime: "TRENDING_DOWN",
  timeframe_trends: { "15m": "DOWN", "1H": "DOWN", "4H": "DOWN" },
  blocking_reasons: [],
  reference_levels: { entry: "44294.9", stop_loss: "45571.98", take_profit: "41740.73", atr_4h: "1064.2357" },
  time_machine: {
    num_paths: 10000,
    target_first_pct: "37.67",
    stop_first_pct: "47.43",
    open_at_horizon_pct: "14.90",
    expected_value_r: "0.3099",
    net_rr: "1.8801",
    verdict: "FAVORABLE",
  },
  data_source: "bybit_v5",
  last_price: "44294.9",
  evaluated_at_utc: Math.floor(Date.now() / 1000) - 120,
};

const sampleStats = {
  total_recorded: 6,
  pending_count: 1,
  graded_count: 5,
  hit_tp_count: 3,
  hit_sl_count: 1,
  expired_count: 1,
  tp_hit_rate_pct: "60.00",
  sl_hit_rate_pct: "20.00",
  expired_rate_pct: "20.00",
  avg_realized_r: "0.9200",
  cumulative_r: "4.6000",
};

function createMockFetch(redisStore) {
  const sentMessages = [];
  const redisGets = [];
  const llmCalls = [];

  const fetchImpl = async (url, init = {}) => {
    const u = String(url);
    if (u.includes("groq.com") || u.includes("generativelanguage.googleapis.com") || u.includes("openrouter.ai")) {
      llmCalls.push(u);
      throw new Error("LLM MUST NEVER BE CALLED FOR /sim OR /risk");
    }
    if (u.startsWith(ENV.UPSTASH_REDIS_REST_URL)) {
      const cmd = JSON.parse(String(init.body || "[]"));
      if (String(cmd[0]).toUpperCase() === "GET") {
        redisGets.push(cmd[1]);
        const hit = Object.prototype.hasOwnProperty.call(redisStore, cmd[1]) ? redisStore[cmd[1]] : null;
        return new Response(JSON.stringify({ result: hit }), { status: 200 });
      }
      return new Response(JSON.stringify({ result: "OK" }), { status: 200 });
    }
    if (u.includes("api.telegram.org") && u.includes("sendMessage")) {
      const payload = JSON.parse(String(init.body || "{}"));
      sentMessages.push(payload);
      return new Response(JSON.stringify({ ok: true, result: { message_id: sentMessages.length } }), { status: 200 });
    }
    throw new Error(`Unexpected external fetch in offline test: ${u}`);
  };

  return { fetchImpl, sentMessages, redisGets, llmCalls };
}

function makeMsgUpdate(userId, text, langCode = "en") {
  return {
    message: {
      chat: { id: userId, type: "private" },
      from: { id: userId, language_code: langCode },
      text,
    },
  };
}

// 3a. Non-admin strictly denied for /sim, /sim stats, and /risk (ZERO Redis reads, ZERO leak)
{
  const mock = createMockFetch({ [`${QUANT_REDIS_KEY_PREFIX}BTCUSDT`]: JSON.stringify(sampleBtcSnapshot) });
  for (const cmd of ["/sim BTCUSDT", "/sim stats", "/risk XAUUSD 10000 1 2650 2640 2670"]) {
    const res = await processTelegramUpdate(makeMsgUpdate(12345678, cmd, "ar"), ENV, mock.fetchImpl);
    assert.equal(res.handled, true);
    assert.equal(res.mode, "quant_admin_denied");
  }
  assert.equal(mock.redisGets.length, 0, "Non-admin must NEVER trigger Upstash Redis reads");
  assert.equal(mock.llmCalls.length, 0);
  for (const m of mock.sentMessages) {
    assert.ok(!m.text.includes("44294.9"), "Non-admin reply must never leak cached price/snapshot");
    assert.ok(!m.text.includes("999000111"), "Non-admin reply must never leak admin ID");
  }
  console.log("[PASS] Admin gate strictly blocks non-admin users on /sim, /sim stats, and /risk (0 leaks).");
}

// 3b. Admin `/sim BTCUSDT` cache hit + `/sim XAUUSD` cache miss + `/sim stats`
{
  const mock = createMockFetch({
    [`${QUANT_REDIS_KEY_PREFIX}BTCUSDT`]: JSON.stringify(sampleBtcSnapshot),
    [QUANT_CALIBRATION_STATS_KEY]: JSON.stringify(sampleStats),
  });

  const simBtc = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim BTCUSDT"), ENV, mock.fetchImpl);
  assert.equal(simBtc.mode, "quant_sim_snapshot");
  assert.equal(simBtc.cacheHit, true);
  assert.equal(simBtc.signalState, "HIGH_CONVICTION");
  const btcHtml = mock.sentMessages.at(-1).text;
  assert.ok(btcHtml.includes("HIGH_CONVICTION"));
  assert.ok(btcHtml.includes("95/100"));
  assert.ok(btcHtml.includes("37.67%"));
  assert.ok(btcHtml.includes("0.3099R"));
  assert.ok(btcHtml.includes("44294.9"));
  assert.ok(btcHtml.includes("not financial advice"));
  assert.ok(btcHtml.includes("ليست نصيحة مالية"));

  const simXauMiss = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim XAUUSD"), ENV, mock.fetchImpl);
  assert.equal(simXauMiss.mode, "quant_sim_snapshot");
  assert.equal(simXauMiss.cacheHit, false);
  assert.ok(mock.sentMessages.at(-1).text.includes("ratepath:quant:XAUUSD"));

  const simStats = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim stats"), ENV, mock.fetchImpl);
  assert.equal(simStats.mode, "quant_sim_stats");
  assert.equal(simStats.hasStats, true);
  const statsHtml = mock.sentMessages.at(-1).text;
  assert.ok(statsHtml.includes("60.00%"));
  assert.ok(statsHtml.includes("HIT_TP"));
  assert.ok(statsHtml.includes("EXPIRED"));
  assert.ok(statsHtml.includes("0.9200R"));

  assert.equal(mock.llmCalls.length, 0);
  console.log("[PASS] Admin /sim BTCUSDT (hit), /sim XAUUSD (graceful miss), and /sim stats verified (0 AI tokens).");
}

// 3c. Admin `/risk` PASS and BLOCK end-to-end (<50ms, 0 LLM)
{
  const mock = createMockFetch({});
  const tStart = performance.now();
  const rPass = await processTelegramUpdate(
    makeMsgUpdate(999000111, "/risk XAUUSD 10000 1 2650 2640 2670"),
    ENV,
    mock.fetchImpl
  );
  const elapsedMs = performance.now() - tStart;
  assert.equal(rPass.mode, "quant_risk_computed");
  assert.equal(rPass.verdict, "PASS");
  assert.equal(rPass.result.position_size, "0.09");
  assert.ok(elapsedMs < 50, `Expected /risk webhook handler <50ms, took ${elapsedMs.toFixed(2)}ms`);
  assert.ok(mock.sentMessages.at(-1).text.includes("0.09 lots"));
  assert.ok(mock.sentMessages.at(-1).text.includes("PASS"));

  const rBlock = await processTelegramUpdate(
    makeMsgUpdate(999000111, "/risk XAUUSD 1000 5 2650 2649 2655"),
    ENV,
    mock.fetchImpl
  );
  assert.equal(rBlock.mode, "quant_risk_computed");
  assert.equal(rBlock.verdict, "BLOCK");
  assert.ok(mock.sentMessages.at(-1).text.includes("LEVERAGE_EXCEEDS_CAP"));
  assert.equal(mock.llmCalls.length, 0);
  console.log(`[PASS] Admin /risk PASS & BLOCK verified end-to-end in ${elapsedMs.toFixed(2)}ms (0 AI tokens).`);
}
