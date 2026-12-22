/**
 * Offline Phase 3+ Multi-Asset Verification Suite (Zero Network Calls):
 * 1. Exact decimal parity between JS BigInt `evaluateQuantRiskBigInt` and Python `RiskSizer.evaluate`
 *    across 20 diverse test vectors covering BTCUSDT, XAUUSD, XAGUSD (5000 oz, 3dp), and EURUSD (100,000 EUR, 5dp).
 * 2. Latency benchmark confirming `/risk` executes in << 50ms.
 * 3. End-to-end `processTelegramUpdate` verification for admin gating, friendly aliases,
 *    `/sim <BTCUSDT|XAUUSD|XAGUSD|EURUSD|all|stats>`, 5-decimal EURUSD / 3-decimal XAGUSD formatting,
 *    MARKET_CLOSED rendering, and `/risk` with zero LLM calls.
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
  formatPriceForSymbol,
  normalizeQuantSymbol,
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
// 1. Exact Decimal Parity: JS Fixed-Point BigInt vs Python Decimal RiskSizer (20 Vectors)
// ---------------------------------------------------------------------------

const PARITY_VECTORS = [
  // XAUUSD (100 oz, 2dp, max 10x, cost 0.4000)
  { name: "XAUUSD LONG PASS", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2640", takeProfit: "2670" },
  { name: "XAUUSD SHORT PASS", symbol: "XAUUSD", balanceUsd: "25000.50", riskPct: "0.75", entry: "2680.25", stopLoss: "2692.75", takeProfit: "2650.25" },
  { name: "XAUUSD LEVERAGE CAP BLOCK (>10x)", symbol: "XAUUSD", balanceUsd: "1000", riskPct: "5", entry: "2650", stopLoss: "2649", takeProfit: "2655" },
  { name: "XAUUSD NET RR BLOCK (<1.2)", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2640", takeProfit: "2661" },
  { name: "XAUUSD SIZE BELOW MIN STEP", symbol: "XAUUSD", balanceUsd: "100", riskPct: "0.5", entry: "2650", stopLoss: "2600", takeProfit: "2750" },

  // XAGUSD (5000 oz, 3dp, max 10x, cost 0.0400)
  { name: "XAGUSD LONG PASS (5000 oz)", symbol: "XAGUSD", balanceUsd: "10000", riskPct: "1", entry: "31.250", stopLoss: "30.750", takeProfit: "32.250" },
  { name: "XAGUSD SHORT PASS (3dp)", symbol: "XAGUSD", balanceUsd: "15000.75", riskPct: "1.25", entry: "31.485", stopLoss: "31.985", takeProfit: "30.185" },
  { name: "XAGUSD LEVERAGE CAP BLOCK (>10x)", symbol: "XAGUSD", balanceUsd: "1000", riskPct: "5", entry: "31.250", stopLoss: "31.150", takeProfit: "31.650" },
  { name: "XAGUSD NET RR BLOCK (<1.2)", symbol: "XAGUSD", balanceUsd: "10000", riskPct: "1", entry: "31.250", stopLoss: "31.050", takeProfit: "31.500" },

  // EURUSD (100,000 EUR, 5dp, max 20x, cost 0.00020)
  { name: "EURUSD LONG PASS (5dp)", symbol: "EURUSD", balanceUsd: "10000", riskPct: "1", entry: "1.08500", stopLoss: "1.08200", takeProfit: "1.09100" },
  { name: "EURUSD SHORT PASS (5dp)", symbol: "EURUSD", balanceUsd: "20000", riskPct: "0.5", entry: "1.08425", stopLoss: "1.08675", takeProfit: "1.07825" },
  { name: "EURUSD LEVERAGE CAP BLOCK (>20x)", symbol: "EURUSD", balanceUsd: "1000", riskPct: "3", entry: "1.08500", stopLoss: "1.08380", takeProfit: "1.08900" },
  { name: "EURUSD NET RR BLOCK (<1.2)", symbol: "EURUSD", balanceUsd: "10000", riskPct: "1", entry: "1.08500", stopLoss: "1.08350", takeProfit: "1.08690" },
  { name: "EURUSD INVALID INPUTS (5dp zero cost)", symbol: "EURUSD", balanceUsd: "0", riskPct: "1", entry: "1.08500", stopLoss: "1.08200", takeProfit: "1.09100" },

  // BTCUSDT (1 BTC, 2dp, max 3x, 12 bps)
  { name: "BTCUSDT LONG PASS", symbol: "BTCUSDT", balanceUsd: "5000", riskPct: "1", entry: "68000", stopLoss: "67000", takeProfit: "70000" },
  { name: "BTCUSDT SHORT PASS (live levels)", symbol: "BTCUSDT", balanceUsd: "5000", riskPct: "1", entry: "44294.9", stopLoss: "45571.98", takeProfit: "41740.73" },
  { name: "BTCUSDT LEVERAGE CAP BLOCK (>3x)", symbol: "BTCUSDT", balanceUsd: "1000", riskPct: "5", entry: "68000", stopLoss: "67850", takeProfit: "68900" },
  { name: "BTCUSDT FEE-CRUSHED NET RR BLOCK", symbol: "BTCUSDT", balanceUsd: "10000", riskPct: "1", entry: "68000", stopLoss: "67780", takeProfit: "68440" },

  // Hard controls
  { name: "DAILY LOSS LIMIT BLOCK", symbol: "XAUUSD", balanceUsd: "10000", riskPct: "1", entry: "2650", stopLoss: "2640", takeProfit: "2670", dailyLossPct: "3.0" },
  { name: "EVENT BLACKOUT BLOCK", symbol: "EURUSD", balanceUsd: "10000", riskPct: "1", entry: "1.08500", stopLoss: "1.08200", takeProfit: "1.09100", eventBlackout: true },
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
console.log(`[PASS] JS BigInt <-> Python Decimal exact parity verified across all ${PARITY_VECTORS.length} vectors (BTCUSDT, XAUUSD, XAGUSD, EURUSD).`);

// Verify exact price formatting & friendly aliases
assert.equal(formatPriceForSymbol("1.085", "EURUSD"), "1.08500");
assert.equal(formatPriceForSymbol("31.25", "XAGUSD"), "31.250");
assert.equal(formatPriceForSymbol("2650", "XAUUSD"), "2650.00");
assert.equal(normalizeQuantSymbol("GOLD"), "XAUUSD");
assert.equal(normalizeQuantSymbol("SILVER"), "XAGUSD");
assert.equal(normalizeQuantSymbol("XAG"), "XAGUSD");
assert.equal(normalizeQuantSymbol("EUR"), "EURUSD");
assert.equal(normalizeQuantSymbol("يورو"), "EURUSD");
assert.equal(normalizeQuantSymbol("فضة"), "XAGUSD");
assert.equal(normalizeQuantSymbol("BTC"), "BTCUSDT");

// ---------------------------------------------------------------------------
// 2. Speed Benchmark (<50ms per /risk call)
// ---------------------------------------------------------------------------

const t0 = performance.now();
for (let i = 0; i < 1000; i++) {
  evaluateQuantRiskBigInt(PARITY_VECTORS[i % PARITY_VECTORS.length]);
}
const totalMs = performance.now() - t0;
const avgMs = totalMs / 1000;
assert.ok(avgMs < 50, `Expected <50ms per /risk call, got ${avgMs.toFixed(3)}ms`);
console.log(`[PASS] BigInt /risk speed: 1,000 calls in ${totalMs.toFixed(2)}ms (avg ${avgMs.toFixed(4)}ms/call << 50ms).`);

// ---------------------------------------------------------------------------
// 3. End-to-End Webhook Tests: Admin Gate, /sim all, /sim EUR, /sim SILVER, /risk (0 LLM)
// ---------------------------------------------------------------------------

const ENV = {
  ADMIN_TELEGRAM_ID: "999000111",
  TELEGRAM_BOT_TOKEN: "12345:TEST_TOKEN",
  UPSTASH_REDIS_REST_URL: "https://mock-upstash.local",
  UPSTASH_REDIS_REST_TOKEN: "mock_redis_token",
};

const nowSec = Math.floor(Date.now() / 1000);

const sampleBtcSnapshot = {
  schema_version: "quant_snapshot_v1",
  symbol: "BTCUSDT",
  market_status: "OPEN",
  signal_state: "HIGH_CONVICTION",
  direction: "SHORT",
  conviction_score: 95,
  market_regime: "TRENDING_DOWN",
  timeframe_trends: { "15m": "DOWN", "1H": "DOWN", "4H": "DOWN" },
  blocking_reasons: [],
  reference_levels: { entry: "44294.90", stop_loss: "45571.98", take_profit: "41740.73", atr_4h: "1064.2357" },
  time_machine: { num_paths: 10000, target_first_pct: "37.67", stop_first_pct: "47.43", open_at_horizon_pct: "14.90", expected_value_r: "0.3099", net_rr: "1.8801", verdict: "FAVORABLE" },
  data_source: "bybit_v5",
  last_price: "44294.90",
  evaluated_at_utc: nowSec - 120,
};

const sampleEurSnapshot = {
  schema_version: "quant_snapshot_v1",
  symbol: "EURUSD",
  market_status: "OPEN",
  signal_state: "HIGH_CONVICTION",
  direction: "LONG",
  conviction_score: 86,
  market_regime: "TRENDING_UP",
  timeframe_trends: { "15m": "UP", "1H": "UP", "4H": "UP" },
  blocking_reasons: [],
  reference_levels: { entry: "1.08500", stop_loss: "1.08200", take_profit: "1.09100", atr_4h: "0.00250" },
  time_machine: { num_paths: 10000, target_first_pct: "48.10", stop_first_pct: "39.20", open_at_horizon_pct: "12.70", expected_value_r: "0.3650", net_rr: "1.8125", verdict: "FAVORABLE" },
  data_source: "twelvedata",
  last_price: "1.08500",
  evaluated_at_utc: nowSec - 60,
};

const sampleXagClosed = {
  schema_version: "quant_snapshot_v1",
  symbol: "XAGUSD",
  market_status: "MARKET_CLOSED",
  signal_state: "WAIT_NO_EDGE",
  direction: "NONE",
  conviction_score: 0,
  market_regime: "MARKET_CLOSED",
  blocking_reasons: ["WEEKEND_MARKET_CLOSED"],
  evaluated_at_utc: nowSec - 60,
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

// 3a. Non-admin strictly denied (ZERO Redis reads, ZERO leak)
{
  const mock = createMockFetch({ [`${QUANT_REDIS_KEY_PREFIX}EURUSD`]: JSON.stringify(sampleEurSnapshot) });
  for (const cmd of ["/sim all", "/sim EUR", "/sim stats", "/risk SILVER 10000 1 31.250 30.750 32.250"]) {
    const res = await processTelegramUpdate(makeMsgUpdate(12345678, cmd, "ar"), ENV, mock.fetchImpl);
    assert.equal(res.handled, true);
    assert.equal(res.mode, "quant_admin_denied");
  }
  assert.equal(mock.redisGets.length, 0);
  assert.equal(mock.llmCalls.length, 0);
  console.log("[PASS] Admin gate strictly blocks non-admin users across all 4 symbols + /sim all (0 leaks).");
}

// 3b. Admin `/sim all`, `/sim EUR` (5dp preserved), `/sim SILVER` (MARKET_CLOSED), `/sim stats`
{
  const mock = createMockFetch({
    [`${QUANT_REDIS_KEY_PREFIX}BTCUSDT`]: JSON.stringify(sampleBtcSnapshot),
    [`${QUANT_REDIS_KEY_PREFIX}EURUSD`]: JSON.stringify(sampleEurSnapshot),
    [`${QUANT_REDIS_KEY_PREFIX}XAGUSD`]: JSON.stringify(sampleXagClosed),
    [QUANT_CALIBRATION_STATS_KEY]: JSON.stringify(sampleStats),
  });

  const simAll = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim all"), ENV, mock.fetchImpl);
  assert.equal(simAll.mode, "quant_sim_all");
  assert.equal(simAll.cacheHits, 3);
  const allHtml = mock.sentMessages.at(-1).text;
  assert.ok(allHtml.includes("BTCUSDT"));
  assert.ok(allHtml.includes("XAUUSD"));
  assert.ok(allHtml.includes("XAGUSD"));
  assert.ok(allHtml.includes("EURUSD"));
  assert.ok(allHtml.includes("1.08500"), "EURUSD 5-decimal precision must be preserved in /sim all");
  assert.ok(allHtml.includes("MARKET_CLOSED"));

  const simEur = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim EUR"), ENV, mock.fetchImpl);
  assert.equal(simEur.symbol, "EURUSD");
  const eurHtml = mock.sentMessages.at(-1).text;
  assert.ok(eurHtml.includes("1.08500"));
  assert.ok(eurHtml.includes("1.08200"));
  assert.ok(eurHtml.includes("1.09100"));

  const simSilver = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim SILVER"), ENV, mock.fetchImpl);
  assert.equal(simSilver.symbol, "XAGUSD");
  assert.ok(mock.sentMessages.at(-1).text.includes("MARKET_CLOSED"));

  const simStats = await processTelegramUpdate(makeMsgUpdate(999000111, "/sim stats"), ENV, mock.fetchImpl);
  assert.equal(simStats.mode, "quant_sim_stats");
  assert.ok(mock.sentMessages.at(-1).text.includes("60.00%"));
  assert.equal(mock.llmCalls.length, 0);
  console.log("[PASS] Admin /sim all, /sim EUR (5dp), /sim SILVER (MARKET_CLOSED), and /sim stats verified.");
}

// 3c. Admin `/risk EUR` & `/risk SILVER` end-to-end (<50ms, 0 LLM)
{
  const mock = createMockFetch({});
  const tStart = performance.now();
  const rEur = await processTelegramUpdate(
    makeMsgUpdate(999000111, "/risk EUR 10000 1 1.08500 1.08200 1.09100"),
    ENV,
    mock.fetchImpl
  );
  const elapsedMs = performance.now() - tStart;
  assert.equal(rEur.mode, "quant_risk_computed");
  assert.equal(rEur.symbol, "EURUSD");
  assert.equal(rEur.verdict, "PASS");
  assert.equal(rEur.result.position_size, "0.31");
  assert.equal(rEur.result.cost_per_unit, "0.00020");
  assert.ok(elapsedMs < 50);

  const rXag = await processTelegramUpdate(
    makeMsgUpdate(999000111, "/risk SILVER 10000 1 31.250 30.750 32.250"),
    ENV,
    mock.fetchImpl
  );
  assert.equal(rXag.symbol, "XAGUSD");
  assert.equal(rXag.verdict, "PASS");
  assert.equal(rXag.result.position_size, "0.03");
  assert.equal(mock.llmCalls.length, 0);
  console.log(`[PASS] Admin /risk EUR (0.31 lots, 5dp) & /risk SILVER (0.03 lots, 3dp) verified in ${elapsedMs.toFixed(2)}ms (0 AI tokens).`);
}
