/**
 * RatePath Quant Skills — Edge JS Runtime Helpers (Zero Float Drift, Zero Python Runtime)
 *
 * Powers admin-gated Telegram commands in `functions/api/telegram-webhook.js`:
 * - `/sim <BTCUSDT|XAUUSD|XAGUSD|EURUSD|all|stats>` :
 *     reads `ratepath:quant:<SYMBOL>` & `ratepath:quant:calibration:stats` directly from Upstash Redis (0 AI tokens)
 * - `/risk <SYMBOL> <BALANCE> <RISK_PCT> <ENTRY> <SL> <TP>` :
 *     exact 8-decimal fixed-point `BigInt` position sizing with 100% decimal parity against Python `RiskSizer`.
 *
 * Strictly analytical — zero broker execution, zero LLM token spend.
 */

export const QUANT_REDIS_KEY_PREFIX = "ratepath:quant:";
export const QUANT_CALIBRATION_STATS_KEY = "ratepath:quant:calibration:stats";
export const QUANT_SUPPORTED_SYMBOLS = Object.freeze(["BTCUSDT", "XAUUSD", "XAGUSD", "EURUSD"]);

export const DISCLAIMER_EN =
  "Analytical & statistical simulation data only — not financial advice or a guarantee of future performance.";
export const DISCLAIMER_AR =
  "بيانات ومحاكاة إحصائية لأغراض تحليلية فقط — ليست نصيحة مالية أو ضماناً للأداء المستقبلي.";

// Fixed-point precision: 8 decimal places (10^8) for exact zero-float BigInt arithmetic
const DEC_PLACES = 8;
const SCALE_8 = 100_000_000n; // 10^8
const MIN_NET_RR_2DP = 120n; // 1.20

export const QUANT_INSTRUMENT_SPECS = Object.freeze({
  BTCUSDT: Object.freeze({
    symbol: "BTCUSDT",
    priceDecimals: 2,
    costDecimals: 4,
    stepDecimals: 4,
    stepSizeStr: "0.0001",
    minQtySteps: 1n, // 0.0001 BTC
    contractMultiplier: 1n,
    maxLeverage: 3n,
    maxLeverage2dp: 300n,
    unitLabel: "BTC",
    feePlusSpreadBps: 12n, // 10 bps fees/slippage + 2 bps spread
    fixedCost8: 0n,
  }),
  XAUUSD: Object.freeze({
    symbol: "XAUUSD",
    priceDecimals: 2,
    costDecimals: 4,
    stepDecimals: 2,
    stepSizeStr: "0.01",
    minQtySteps: 1n, // 0.01 lots = 1 oz
    contractMultiplier: 100n, // 1 standard lot = 100 oz
    maxLeverage: 10n,
    maxLeverage2dp: 1000n,
    unitLabel: "lots",
    feePlusSpreadBps: 0n,
    fixedCost8: 40_000_000n, // $0.30 spread + $0.10 slippage = $0.4000
  }),
  XAGUSD: Object.freeze({
    symbol: "XAGUSD",
    priceDecimals: 3,
    costDecimals: 4,
    stepDecimals: 2,
    stepSizeStr: "0.01",
    minQtySteps: 1n, // 0.01 lots = 50 oz
    contractMultiplier: 5000n, // 1 standard lot = 5,000 oz
    maxLeverage: 10n,
    maxLeverage2dp: 1000n,
    unitLabel: "lots",
    feePlusSpreadBps: 0n,
    fixedCost8: 4_000_000n, // $0.03 spread + $0.01 slippage = $0.0400
  }),
  EURUSD: Object.freeze({
    symbol: "EURUSD",
    priceDecimals: 5,
    costDecimals: 5,
    stepDecimals: 2,
    stepSizeStr: "0.01",
    minQtySteps: 1n, // 0.01 lots = 1,000 EUR
    contractMultiplier: 100000n, // 1 standard lot = 100,000 EUR
    maxLeverage: 20n,
    maxLeverage2dp: 2000n,
    unitLabel: "lots",
    feePlusSpreadBps: 0n,
    fixedCost8: 20_000n, // 1.5 pips (0.00015) + 0.5 pip (0.00005) = 0.00020
  }),
});

export function normalizeQuantSymbol(rawSymbol) {
  const raw = String(rawSymbol || "").trim();
  if (!raw) return null;
  if (/^(ذهب|الذهب)$/.test(raw)) return "XAUUSD";
  if (/^(فضة|الفضة)$/.test(raw)) return "XAGUSD";
  if (/^(يورو|اليورو)$/.test(raw)) return "EURUSD";
  if (/^(بيتكوين|البيتكوين)$/.test(raw)) return "BTCUSDT";

  const s = raw.toUpperCase().replace(/[^A-Z0-9]/g, "");
  if (s === "XAUUSD" || s === "XAU" || s === "GOLD") return "XAUUSD";
  if (s === "XAGUSD" || s === "XAG" || s === "SILVER") return "XAGUSD";
  if (s === "EURUSD" || s === "EUR" || s === "EURO") return "EURUSD";
  if (s === "BTCUSDT" || s === "BTCUSD" || s === "BTC" || s === "BITCOIN") return "BTCUSDT";
  return null;
}

function escapeHtml(raw) {
  return String(raw ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function normalizeDigits(raw) {
  return String(raw ?? "")
    .trim()
    .replace(/[\u0660-\u0669]/g, (d) => String(d.charCodeAt(0) - 0x0660))
    .replace(/[\u06F0-\u06F9]/g, (d) => String(d.charCodeAt(0) - 0x06f0))
    .replace(/\u066B/g, ".")
    .replace(/[\u066C,]/g, "")
    .replace(/^[$€£]+/, "")
    .replace(/%$/, "")
    .trim();
}

/**
 * Parse a decimal string into exact scaled `BigInt` (scale = 10^scaleDigits) with zero floats.
 * Returns `null` if invalid.
 */
export function parseDecimalToBigInt(raw, scaleDigits = DEC_PLACES) {
  const clean = normalizeDigits(raw);
  if (!clean) return null;
  const match = clean.match(/^([+-])?(\d+)(?:\.(\d+))?$/);
  if (!match) return null;
  const neg = match[1] === "-";
  const intPart = match[2];
  const fracPart = match[3] || "";
  if (fracPart.length > scaleDigits + 8) return null;
  const paddedFrac = (fracPart + "0".repeat(scaleDigits)).slice(0, scaleDigits);
  const scalePow = 10n ** BigInt(scaleDigits);
  let val = BigInt(intPart) * scalePow + BigInt(paddedFrac || "0");
  if (neg && val !== 0n) val = -val;
  return val;
}

/** Exact integer division with `ROUND_HALF_UP` (away from zero on ties, matching Python Decimal). */
export function divRoundHalfUp(num, den) {
  if (den === 0n) throw new Error("Division by zero");
  const isNeg = (num < 0n) !== (den < 0n);
  const a = num < 0n ? -num : num;
  const b = den < 0n ? -den : den;
  let q = a / b;
  const r = a % b;
  if (r * 2n >= b) {
    q += 1n;
  }
  return isNeg && q !== 0n ? -q : q;
}

/** Format a scaled `BigInt` into an exact fixed-decimal string (e.g. `12345n`, 2 -> `"123.45"`). */
export function formatScaledBigInt(val, decimals) {
  const isNeg = val < 0n;
  const abs = isNeg ? -val : val;
  if (decimals <= 0) {
    return `${isNeg ? "-" : ""}${abs.toString()}`;
  }
  const factor = 10n ** BigInt(decimals);
  const whole = abs / factor;
  const frac = (abs % factor).toString().padStart(decimals, "0");
  return `${isNeg ? "-" : ""}${whole.toString()}.${frac}`;
}

/** Format a raw decimal string strictly to `spec.priceDecimals` (`5` for EURUSD, `3` for XAGUSD, `2` for XAUUSD/BTCUSDT). */
export function formatPriceForSymbol(rawValue, symbol) {
  const norm = normalizeQuantSymbol(symbol);
  const spec = norm ? QUANT_INSTRUMENT_SPECS[norm] : null;
  if (!spec) return String(rawValue ?? "");
  const scaled8 = parseDecimalToBigInt(rawValue, DEC_PLACES);
  if (scaled8 === null) return String(rawValue ?? "");
  const shift = 10n ** BigInt(DEC_PLACES - spec.priceDecimals);
  const rounded = divRoundHalfUp(scaled8, shift);
  return formatScaledBigInt(rounded, spec.priceDecimals);
}

/**
 * Compute exact round-trip spread+fees+slippage per unit quantized to `spec.costDecimals`
 * (`4` for BTCUSDT/XAUUSD/XAGUSD, `5` for EURUSD) — 100% parity with Python `round_trip_cost_per_unit`.
 */
export function computeRoundTripCost(spec, entry8) {
  let raw8 = spec.fixedCost8;
  if (spec.feePlusSpreadBps > 0n) {
    // entry8 * bps / 10000 (keep full precision before quantizing to costDecimals)
    const bpsNumerator = entry8 * spec.feePlusSpreadBps;
    const dropFactor = 10n ** BigInt(4 + DEC_PLACES - spec.costDecimals);
    const bpsAtCostDec = divRoundHalfUp(bpsNumerator, dropFactor);
    const fixedAtCostDec = divRoundHalfUp(spec.fixedCost8, 10n ** BigInt(DEC_PLACES - spec.costDecimals));
    const totalAtCostDec = bpsAtCostDec + fixedAtCostDec;
    return {
      costAtCostDec: totalAtCostDec,
      cost8: totalAtCostDec * (10n ** BigInt(DEC_PLACES - spec.costDecimals)),
      costStr: formatScaledBigInt(totalAtCostDec, spec.costDecimals),
    };
  }
  const shift = 10n ** BigInt(DEC_PLACES - spec.costDecimals);
  const totalAtCostDec = divRoundHalfUp(raw8, shift);
  return {
    costAtCostDec: totalAtCostDec,
    cost8: totalAtCostDec * shift,
    costStr: formatScaledBigInt(totalAtCostDec, spec.costDecimals),
  };
}

/**
 * Exact Fixed-Point `BigInt` Risk Sizer — 100% decimal parity with Python `RiskSizer.evaluate`
 * across BTCUSDT, XAUUSD, XAGUSD (5,000 oz), and EURUSD (100,000 EUR, 5-decimal precision).
 */
export function evaluateQuantRiskBigInt({
  symbol,
  balanceUsd,
  riskPct,
  entry,
  stopLoss,
  takeProfit,
  dailyLossPct = "0",
  maxDailyLossPct = "3.0",
  eventBlackout = false,
}) {
  const normSym = normalizeQuantSymbol(symbol);
  if (!normSym) {
    return {
      ok: false,
      error: "UNSUPPORTED_SYMBOL",
      supportedSymbols: [...QUANT_SUPPORTED_SYMBOLS],
    };
  }
  const spec = QUANT_INSTRUMENT_SPECS[normSym];
  const reasons = [];

  if (eventBlackout) {
    reasons.push("EVENT_BLACKOUT");
  }

  const dailyLoss8 = parseDecimalToBigInt(dailyLossPct, DEC_PLACES);
  const maxDailyLoss8 = parseDecimalToBigInt(maxDailyLossPct, DEC_PLACES);
  if (dailyLoss8 !== null && maxDailyLoss8 !== null && dailyLoss8 >= maxDailyLoss8) {
    reasons.push("DAILY_LOSS_LIMIT_EXCEEDED");
  }

  const bal8 = parseDecimalToBigInt(balanceUsd, DEC_PLACES);
  const riskPct8 = parseDecimalToBigInt(riskPct, DEC_PLACES);
  const entry8 = parseDecimalToBigInt(entry, DEC_PLACES);
  const sl8 = parseDecimalToBigInt(stopLoss, DEC_PLACES);
  const tp8 = parseDecimalToBigInt(takeProfit, DEC_PLACES);

  const zeroQtyStr = formatScaledBigInt(0n, spec.stepDecimals);
  const zeroCostStr = formatScaledBigInt(0n, spec.costDecimals);

  if (
    bal8 === null ||
    riskPct8 === null ||
    entry8 === null ||
    sl8 === null ||
    tp8 === null ||
    bal8 <= 0n ||
    riskPct8 <= 0n ||
    riskPct8 > 100n * SCALE_8 ||
    entry8 <= 0n ||
    sl8 <= 0n ||
    tp8 <= 0n
  ) {
    reasons.push("INVALID_INPUTS");
    return {
      ok: true,
      symbol: spec.symbol,
      price_decimals: spec.priceDecimals,
      direction: "INVALID",
      verdict: "BLOCK",
      block_reasons: reasons,
      position_size: zeroQtyStr,
      unit_label: spec.unitLabel,
      notional_usd: "0.00",
      effective_leverage: "0.00",
      max_leverage: spec.maxLeverage.toString(),
      planned_risk_usd: "0.00",
      actual_risk_usd: "0.00",
      gross_rr: "0.00",
      net_rr: "0.00",
      cost_per_unit: zeroCostStr,
      disclaimer_en: DISCLAIMER_EN,
      disclaimer_ar: DISCLAIMER_AR,
    };
  }

  const { cost8, costStr } = computeRoundTripCost(spec, entry8);

  let direction;
  let grossRisk8;
  let grossReward8;
  if (tp8 > entry8 && entry8 > sl8) {
    direction = "LONG";
    grossRisk8 = entry8 - sl8;
    grossReward8 = tp8 - entry8;
  } else if (tp8 < entry8 && entry8 < sl8) {
    direction = "SHORT";
    grossRisk8 = sl8 - entry8;
    grossReward8 = entry8 - tp8;
  } else {
    reasons.push("INVALID_PRICE_LEVELS");
    return {
      ok: true,
      symbol: spec.symbol,
      price_decimals: spec.priceDecimals,
      direction: "INVALID",
      verdict: "BLOCK",
      block_reasons: reasons,
      position_size: zeroQtyStr,
      unit_label: spec.unitLabel,
      notional_usd: "0.00",
      effective_leverage: "0.00",
      max_leverage: spec.maxLeverage.toString(),
      planned_risk_usd: "0.00",
      actual_risk_usd: "0.00",
      gross_rr: "0.00",
      net_rr: "0.00",
      cost_per_unit: costStr,
      disclaimer_en: DISCLAIMER_EN,
      disclaimer_ar: DISCLAIMER_AR,
    };
  }

  const netRisk8 = grossRisk8 + cost8;
  const netReward8 = grossReward8 - cost8;

  const grossRr2dp = divRoundHalfUp(grossReward8 * 100n, grossRisk8);
  const netRr2dp = divRoundHalfUp(netReward8 * 100n, netRisk8);
  const grossRrStr = formatScaledBigInt(grossRr2dp, 2);
  const netRrStr = formatScaledBigInt(netRr2dp, 2);

  if (netRr2dp < MIN_NET_RR_2DP) {
    reasons.push(`NET_RR_BELOW_MIN:${netRrStr}<1.2`);
  }

  // planned_risk_usd = ROUND_DOWN(balance * risk_pct / 100, 2dp)
  const plannedRisk2dp = (bal8 * riskPct8) / 10_000_000_000_000_000n;
  const riskPerContract8 = netRisk8 * spec.contractMultiplier;

  // Strictly ROUND_DOWN to stepDecimals (`d`)
  const qtyScalePow = 10n ** BigInt(6 + spec.stepDecimals);
  const qtySteps = (plannedRisk2dp * qtyScalePow) / riskPerContract8;
  const qtyStr = formatScaledBigInt(qtySteps, spec.stepDecimals);

  if (qtySteps < spec.minQtySteps) {
    reasons.push(`SIZE_BELOW_MIN_STEP:${qtyStr}<${spec.stepSizeStr}`);
  }

  const denomNotional = 10n ** BigInt(spec.stepDecimals + DEC_PLACES);
  const notional2dp = divRoundHalfUp(qtySteps * spec.contractMultiplier * entry8 * 100n, denomNotional);
  const effLev2dp = divRoundHalfUp(notional2dp * SCALE_8, bal8);
  const effLevStr = formatScaledBigInt(effLev2dp, 2);
  const actualRisk2dp = divRoundHalfUp(qtySteps * riskPerContract8 * 100n, denomNotional);

  if (effLev2dp > spec.maxLeverage2dp) {
    reasons.push(`LEVERAGE_EXCEEDS_CAP:${effLevStr}x>${spec.maxLeverage.toString()}x`);
  }

  const verdict = reasons.length === 0 ? "PASS" : "BLOCK";

  return {
    ok: true,
    symbol: spec.symbol,
    price_decimals: spec.priceDecimals,
    direction,
    verdict,
    block_reasons: reasons,
    position_size: qtyStr,
    unit_label: spec.unitLabel,
    notional_usd: formatScaledBigInt(notional2dp, 2),
    effective_leverage: effLevStr,
    max_leverage: spec.maxLeverage.toString(),
    planned_risk_usd: formatScaledBigInt(plannedRisk2dp, 2),
    actual_risk_usd: formatScaledBigInt(actualRisk2dp, 2),
    gross_rr: grossRrStr,
    net_rr: netRrStr,
    cost_per_unit: costStr,
    disclaimer_en: DISCLAIMER_EN,
    disclaimer_ar: DISCLAIMER_AR,
  };
}

// ---------------------------------------------------------------------------
// Telegram Bilingual HTML Formatters (`/sim`, `/sim all`, `/sim stats`, `/risk`)
// ---------------------------------------------------------------------------

function formatDataAge(evaluatedAtUtc, nowSec) {
  const ts = Number(evaluatedAtUtc);
  if (!Number.isFinite(ts) || ts <= 0) {
    return { en: "unknown", ar: "غير معروف", ageSec: null };
  }
  const ageSec = Math.max(0, Math.floor(nowSec - ts));
  if (ageSec < 60) {
    return { en: `${ageSec}s ago`, ar: `قبل ${ageSec} ثانية`, ageSec };
  }
  const mins = Math.floor(ageSec / 60);
  if (mins < 60) {
    return { en: `${mins}m ago`, ar: `قبل ${mins} دقيقة`, ageSec };
  }
  const hrs = Math.floor(mins / 60);
  const remMin = mins % 60;
  return { en: `${hrs}h ${remMin}m ago`, ar: `قبل ${hrs} س ${remMin} د`, ageSec };
}

export function buildQuantAccessDeniedHtml(lang = "ar") {
  return lang === "en"
    ? "🔒 <b>Unavailable</b>\nThis analytical command is currently not enabled on your account."
    : "🔒 <b>غير متاح حالياً</b>\nهذه الأداة التحليلية غير مفعّلة حالياً على حسابك.";
}

export function buildSimUsageHtml() {
  return [
    "🧪 <b>RatePath Quant Skills — Admin Preview</b>",
    "<i>أوامر المحاكاة والمعايرة الكمية (للمشرف فقط — 0 توكن AI)</i>",
    "",
    "• <code>/sim all</code> — Multi-asset overview (BTC, Gold, Silver, Euro)",
    "• <code>/sim BTCUSDT</code> (or <code>BTC</code>) — Live Bitcoin snapshot",
    "• <code>/sim XAUUSD</code> (or <code>GOLD</code>) — Live Gold snapshot",
    "• <code>/sim XAGUSD</code> (or <code>SILVER</code>) — Live Silver snapshot",
    "• <code>/sim EURUSD</code> (or <code>EUR</code>) — Live Euro/USD snapshot",
    "• <code>/sim stats</code> — Audited calibration scoreboard",
    "• <code>/risk EURUSD 10000 1 1.08500 1.08200 1.09100</code> — Exact BigInt risk sizer",
  ].join("\n");
}

export function formatSimSnapshotHtml(symbol, snapshot, nowSec = Math.floor(Date.now() / 1000)) {
  if (!snapshot || typeof snapshot !== "object") {
    const key = `${QUANT_REDIS_KEY_PREFIX}${symbol}`;
    return [
      `⚠️ <b>Quant Snapshot Unavailable — ${escapeHtml(symbol)}</b>`,
      `<i>اللقطة الكمية غير متوفرة حالياً في الذاكرة المؤقتة (${escapeHtml(symbol)})</i>`,
      "",
      `• Redis Key: <code>${escapeHtml(key)}</code> (empty or expired TTL 900s)`,
      symbol !== "BTCUSDT"
        ? "• Note: Ensure <code>TWELVEDATA_API_KEYS</code> / <code>TWELVEDATA_API_KEY</code> or <code>OANDA_API_KEY</code> is configured and markets are open."
        : "• Note: Trigger <code>RatePath Quant Skills Cache &amp; Calibration</code> workflow or wait for the next 15m run.",
      "",
      `ℹ️ <i>${escapeHtml(DISCLAIMER_EN)}</i>`,
      `ℹ️ <i>${escapeHtml(DISCLAIMER_AR)}</i>`,
    ].join("\n");
  }

  if (snapshot.market_status === "MARKET_CLOSED" || snapshot.market_regime === "MARKET_CLOSED") {
    const age = formatDataAge(snapshot.evaluated_at_utc, nowSec);
    return [
      `🌙 <b>RatePath Quant Card — ${escapeHtml(symbol)}</b>`,
      `<b>Status / الحالة:</b> ⏸ MARKET_CLOSED | السوق مغلق (عطلة نهاية الأسبوع)`,
      "• FX &amp; Metals pause Fri 22:00 UTC → Sun 22:00 UTC to protect API quota (BTCUSDT runs 24/7).",
      `🕒 <b>Checked / آخر فحص:</b> ${escapeHtml(age.en)} (${escapeHtml(age.ar)})`,
      "",
      `ℹ️ <i>${escapeHtml(snapshot.disclaimer_en || DISCLAIMER_EN)}</i>`,
      `ℹ️ <i>${escapeHtml(snapshot.disclaimer_ar || DISCLAIMER_AR)}</i>`,
    ].join("\n");
  }

  const state = String(snapshot.signal_state || "WAIT_NO_EDGE");
  const isHigh = state === "HIGH_CONVICTION";
  const badge = isHigh ? "🟢 HIGH_CONVICTION | قناعة عالية" : "⏸ WAIT_NO_EDGE | انتظار (لا توجد أفضلية)";
  const score = Number.isFinite(Number(snapshot.conviction_score)) ? Number(snapshot.conviction_score) : 0;
  const dir = String(snapshot.direction || "NONE");
  const regime = String(snapshot.market_regime || "UNKNOWN");
  const trends = snapshot.timeframe_trends || {};
  const tfLine = `15m: ${trends["15m"] || "?"} · 1H: ${trends["1H"] || "?"} · 4H: ${trends["4H"] || "?"}`;
  const age = formatDataAge(snapshot.evaluated_at_utc, nowSec);
  const src = String(snapshot.data_source || "unknown");

  const lines = [
    `🧪 <b>RatePath Quant Card — ${escapeHtml(symbol)}</b>`,
    `<b>Status / الحالة:</b> ${badge}`,
    `<b>Conviction / درجة القناعة:</b> <code>${score}/100</code>`,
    `<b>Regime / النظام:</b> <code>${escapeHtml(regime)}</code> (${escapeHtml(tfLine)})`,
  ];

  if (snapshot.last_price) {
    lines.push(`<b>Last Price / آخر سعر:</b> <code>${escapeHtml(formatPriceForSymbol(snapshot.last_price, symbol))}</code>`);
  }

  const ref = snapshot.reference_levels;
  if (ref && ref.entry && ref.stop_loss && ref.take_profit) {
    lines.push(
      "",
      `📐 <b>Analytical Levels / المستويات المرجعية (${escapeHtml(dir)}):</b>`,
      `• Entry / دخول: <code>${escapeHtml(formatPriceForSymbol(ref.entry, symbol))}</code>`,
      `• Stop / وقف: <code>${escapeHtml(formatPriceForSymbol(ref.stop_loss, symbol))}</code>`,
      `• Target / هدف: <code>${escapeHtml(formatPriceForSymbol(ref.take_profit, symbol))}</code>` +
        (ref.atr_4h ? `  (4H ATR: <code>${escapeHtml(ref.atr_4h)}</code>)` : "")
    );
  }

  const tm = snapshot.time_machine;
  if (tm && typeof tm === "object") {
    lines.push(
      "",
      `⏳ <b>TimeMachine Odds / احتمالات المحاكاة (${escapeHtml(tm.num_paths || 10000)} paths):</b>`,
      `• Target First / الهدف أولاً: <code>${escapeHtml(tm.target_first_pct)}%</code>`,
      `• Stop First / الوقف أولاً: <code>${escapeHtml(tm.stop_first_pct)}%</code>`,
      `• Open at Horizon / مفتوحة: <code>${escapeHtml(tm.open_at_horizon_pct)}%</code>`,
      `• Expected Value (EV): <code>${escapeHtml(tm.expected_value_r)}R</code>  |  Net R:R: <code>${escapeHtml(tm.net_rr)}</code>`,
      `• Verdict / التقييم: <code>${escapeHtml(tm.verdict)}</code>`
    );
  }

  const blocks = Array.isArray(snapshot.blocking_reasons) ? snapshot.blocking_reasons : [];
  if (!isHigh || blocks.length > 0) {
    lines.push(
      "",
      "🚧 <b>Blocking Gates / أسباب التوقف:</b>",
      ...(blocks.length > 0
        ? blocks.map((b) => `• <code>${escapeHtml(b)}</code>`)
        : ["• <code>NO_EDGE_CONDITIONS_NOT_ALIGNED</code>"])
    );
  }

  const isStaleCache = Number.isFinite(age.ageSec) && age.ageSec > 900;
  lines.push(
    "",
    `🕒 <b>Data Age / عمر البيانات:</b> ${escapeHtml(age.en)} (${escapeHtml(age.ar)}) · <code>${escapeHtml(src)}</code>` +
      (isStaleCache ? "\n⚠️ <b>Stale Cache Notice:</b> Snapshot is &gt;15m old (awaiting next scheduled refresh)." : ""),
    "",
    `ℹ️ <i>${escapeHtml(snapshot.disclaimer_en || DISCLAIMER_EN)}</i>`,
    `ℹ️ <i>${escapeHtml(snapshot.disclaimer_ar || DISCLAIMER_AR)}</i>`
  );

  return lines.join("\n");
}

export function formatSimAllHtml(snapshotsBySymbol, nowSec = Math.floor(Date.now() / 1000)) {
  const lines = [
    "🧪 <b>RatePath Quant Overview — All 4 Assets</b>",
    "<i>الملخص الكمي الموحد (بيتكوين · ذهب · فضة · يورو) — 0 توكن AI</i>",
    "",
  ];

  for (const sym of QUANT_SUPPORTED_SYMBOLS) {
    const snap = snapshotsBySymbol[sym];
    if (!snap || typeof snap !== "object") {
      lines.push(`• <b>${escapeHtml(sym)}</b>: ⚪ <code>NO_CACHE</code> (expired/missing)`);
      continue;
    }
    if (snap.market_status === "MARKET_CLOSED" || snap.market_regime === "MARKET_CLOSED") {
      lines.push(`• <b>${escapeHtml(sym)}</b>: 🌙 <code>MARKET_CLOSED</code> (weekend)`);
      continue;
    }
    const isHigh = snap.signal_state === "HIGH_CONVICTION";
    const icon = isHigh ? "🟢" : "⏸";
    const score = Number.isFinite(Number(snap.conviction_score)) ? Number(snap.conviction_score) : 0;
    const dir = String(snap.direction || "NONE");
    const px = snap.last_price ? formatPriceForSymbol(snap.last_price, sym) : "—";
    const ev = snap.time_machine?.expected_value_r ? `EV ${snap.time_machine.expected_value_r}R` : "no EV";
    const age = formatDataAge(snap.evaluated_at_utc, nowSec);
    const staleTag = Number.isFinite(age.ageSec) && age.ageSec > 900 ? " ⚠️stale" : "";
    lines.push(
      `• <b>${escapeHtml(sym)}</b> (${escapeHtml(px)}): ${icon} <code>${escapeHtml(snap.signal_state)}</code> ` +
        `| <code>${escapeHtml(dir)}</code> | <code>${score}/100</code> | <code>${escapeHtml(ev)}</code> (${escapeHtml(age.en)}${staleTag})`
    );
  }

  lines.push(
    "",
    "📌 Tap <code>/sim BTCUSDT</code>, <code>/sim XAUUSD</code>, <code>/sim XAGUSD</code>, or <code>/sim EURUSD</code> for full card.",
    "",
    `ℹ️ <i>${escapeHtml(DISCLAIMER_EN)}</i>`,
    `ℹ️ <i>${escapeHtml(DISCLAIMER_AR)}</i>`
  );
  return lines.join("\n");
}

export function formatSimStatsHtml(stats) {
  if (!stats || typeof stats !== "object") {
    return [
      "📊 <b>RatePath Quant Calibration — Audited Stats</b>",
      "<i>إحصائيات المعايرة الكمية المدقّقة</i>",
      "",
      "• Status: No recorded <code>HIGH_CONVICTION</code> setups yet (<code>0</code> graded).",
      "• الحالة: لا توجد إشارات مسجلة حتى الآن — تتحدّث الإحصائيات تلقائياً فور إغلاق أول إشارة.",
      "",
      `ℹ️ <i>${escapeHtml(DISCLAIMER_EN)}</i>`,
      `ℹ️ <i>${escapeHtml(DISCLAIMER_AR)}</i>`,
    ].join("\n");
  }

  const total = Number(stats.total_recorded || 0);
  const pending = Number(stats.pending_count || 0);
  const graded = Number(stats.graded_count || 0);
  const hitTp = Number(stats.hit_tp_count || 0);
  const hitSl = Number(stats.hit_sl_count || 0);
  const expired = Number(stats.expired_count || 0);
  const winRate =
    stats.tp_hit_rate_pct !== null && stats.tp_hit_rate_pct !== undefined
      ? `${stats.tp_hit_rate_pct}%`
      : "— (awaiting graded)";
  const avgEv =
    stats.avg_realized_r !== null && stats.avg_realized_r !== undefined ? `${stats.avg_realized_r}R` : "—";
  const cumR =
    stats.cumulative_r !== null && stats.cumulative_r !== undefined ? `${stats.cumulative_r}R` : "0.0000R";

  const lines = [
    "📊 <b>RatePath Quant Calibration — Audited Stats</b>",
    "<i>إحصائيات الدقة الحقيقية المدقّقة (تشمل الإشارات المنتهية بدون تضخيم)</i>",
    "",
    `• Total Recorded / الإجمالي: <code>${total}</code> (Pending: <code>${pending}</code> · Graded: <code>${graded}</code>)`,
    `• HIT_TP / تحقق الهدف: <code>${hitTp}</code>`,
    `• HIT_SL / تفعيل الوقف: <code>${hitSl}</code>`,
    `• EXPIRED / انتهت المدة: <code>${expired}</code>`,
    `• Audited Win Rate / الدقة الفعلية: <code>${escapeHtml(winRate)}</code>`,
    `• Avg Realized EV / متوسط العائد: <code>${escapeHtml(avgEv)}</code>  |  Cumulative: <code>${escapeHtml(cumR)}</code>`,
  ];

  const cycles = Number(stats.cycles_audited || 0);
  if (cycles > 0) {
    const waitCycles = Number(stats.wait_no_edge_cycles || 0);
    lines.push(
      `• Cycles Audited / الدورات المفحوصة: <code>${cycles}</code> (WAIT_NO_EDGE: <code>${waitCycles}</code>)`
    );
  }
  lines.push(
    "",
    `ℹ️ <i>${escapeHtml(stats.disclaimer_en || DISCLAIMER_EN)}</i>`,
    `ℹ️ <i>${escapeHtml(stats.disclaimer_ar || DISCLAIMER_AR)}</i>`
  );
  return lines.join("\n");
}

export function buildRiskUsageHtml() {
  return [
    "⚖️ <b>RiskSizer Usage / طريقة استخدام حاسبة المخاطرة</b>",
    "",
    "<code>/risk &lt;SYMBOL&gt; &lt;BALANCE&gt; &lt;RISK_PCT&gt; &lt;ENTRY&gt; &lt;SL&gt; &lt;TP&gt;</code>",
    "",
    "Examples / أمثلة:",
    "• <code>/risk XAUUSD 10000 1 2650 2640 2670</code>",
    "• <code>/risk XAGUSD 10000 1 31.250 30.750 32.250</code>",
    "• <code>/risk EURUSD 10000 1 1.08500 1.08200 1.09100</code>",
    "• <code>/risk BTCUSDT 5000 1 68000 67000 70000</code>",
  ].join("\n");
}

export function formatRiskResultHtml(res) {
  if (!res || !res.ok) {
    return [
      "⚠️ <b>Unsupported Symbol / رمز غير مدعوم</b>",
      "Supported: <code>BTCUSDT</code>, <code>XAUUSD</code>, <code>XAGUSD</code>, <code>EURUSD</code>",
      "",
      buildRiskUsageHtml(),
    ].join("\n");
  }

  const isPass = res.verdict === "PASS";
  const badge = isPass ? "✅ PASS | مقبول ضمن ضوابط المخاطرة" : "🛑 BLOCK | مرفوض حسب ضوابط المخاطرة";

  const lines = [
    `⚖️ <b>RatePath RiskSizer — ${escapeHtml(res.symbol)} (${escapeHtml(res.direction)})</b>`,
    `<b>Verdict / القرار:</b> ${badge}`,
    "",
    `• Position Size / الحجم المقترح: <code>${escapeHtml(res.position_size)} ${escapeHtml(res.unit_label)}</code> (ROUND_DOWN)`,
    `• Notional / القيمة الاسمية: <code>$${escapeHtml(res.notional_usd)}</code>`,
    `• Leverage / الرافعة الفعلية: <code>${escapeHtml(res.effective_leverage)}x</code> (Max: <code>${escapeHtml(res.max_leverage)}x</code>)`,
    `• Planned Risk / المخاطرة المخططة: <code>$${escapeHtml(res.planned_risk_usd)}</code>`,
    `• Actual Risk / المخاطرة الفعلية: <code>$${escapeHtml(res.actual_risk_usd)}</code>`,
    `• Net R:R / صافي العائد للمخاطرة: <code>${escapeHtml(res.net_rr)}</code> (Gross: <code>${escapeHtml(res.gross_rr)}</code> · Cost/u: <code>${escapeHtml(res.cost_per_unit)}</code>)`,
  ];

  if (Array.isArray(res.block_reasons) && res.block_reasons.length > 0) {
    lines.push(
      "",
      "🚧 <b>Block Reasons / أسباب الرفض:</b>",
      ...res.block_reasons.map((r) => `• <code>${escapeHtml(r)}</code>`)
    );
  }

  lines.push(
    "",
    `ℹ️ <i>${escapeHtml(res.disclaimer_en || DISCLAIMER_EN)}</i>`,
    `ℹ️ <i>${escapeHtml(res.disclaimer_ar || DISCLAIMER_AR)}</i>`
  );

  return lines.join("\n");
}

/**
 * Parse raw `/sim ...` or `/risk ...` text. Returns `null` if not a quant command.
 */
export function parseQuantCommand(rawText) {
  const trimmed = String(rawText || "").trim();
  const simMatch = trimmed.match(/^\/sim(?:@\w+)?(?:\s+([\s\S]+))?$/i);
  if (simMatch) {
    const arg = String(simMatch[1] || "").trim();
    if (!arg) return { command: "sim", subcommand: "usage" };
    if (/^stats?$/i.test(arg)) return { command: "sim", subcommand: "stats" };
    if (/^(all|الكل)$/i.test(arg)) return { command: "sim", subcommand: "all" };
    const sym = normalizeQuantSymbol(arg.split(/\s+/)[0]);
    if (!sym) return { command: "sim", subcommand: "invalid_symbol", rawArg: arg };
    return { command: "sim", subcommand: "snapshot", symbol: sym };
  }

  const riskMatch = trimmed.match(/^\/risk(?:@\w+)?(?:\s+([\s\S]+))?$/i);
  if (riskMatch) {
    const argStr = String(riskMatch[1] || "").trim();
    if (!argStr) return { command: "risk", subcommand: "usage" };
    const parts = argStr.split(/\s+/);
    if (parts.length < 6) {
      return { command: "risk", subcommand: "usage" };
    }
    return {
      command: "risk",
      subcommand: "compute",
      symbol: parts[0],
      balanceUsd: parts[1],
      riskPct: parts[2],
      entry: parts[3],
      stopLoss: parts[4],
      takeProfit: parts[5],
    };
  }

  return null;
}

function parseRedisJson(raw) {
  if (typeof raw === "string" && raw.trim()) {
    try {
      return JSON.parse(raw);
    } catch {
      return null;
    }
  }
  return raw && typeof raw === "object" ? raw : null;
}

/**
 * Unified admin-gated dispatcher invoked by `processTelegramUpdate` in `telegram-webhook.js`.
 */
export async function handleAdminQuantCommand({
  rawText,
  chatId,
  userId,
  lang,
  env,
  fetchImpl,
  isAdminFn,
  upstashCmdFn,
  sendReplyFn,
  nowSec = Math.floor(Date.now() / 1000),
}) {
  const parsed = parseQuantCommand(rawText);
  if (!parsed) return null;

  // Strict fail-closed admin gate (zero leak of internal snapshots or stats to non-admins)
  if (!isAdminFn(userId, env)) {
    await sendReplyFn(chatId, buildQuantAccessDeniedHtml(lang), env, fetchImpl);
    return { handled: true, mode: "quant_admin_denied", command: parsed.command };
  }

  if (parsed.command === "sim") {
    if (parsed.subcommand === "usage") {
      await sendReplyFn(chatId, buildSimUsageHtml(), env, fetchImpl);
      return { handled: true, mode: "quant_sim_usage" };
    }
    if (parsed.subcommand === "invalid_symbol") {
      const msg =
        `⚠️ <b>Unsupported Symbol:</b> <code>${escapeHtml(parsed.rawArg)}</code>\n` +
        `Use <code>/sim BTCUSDT</code>, <code>/sim XAUUSD</code>, <code>/sim XAGUSD</code>, <code>/sim EURUSD</code>, <code>/sim all</code>, or <code>/sim stats</code>.`;
      await sendReplyFn(chatId, msg, env, fetchImpl);
      return { handled: true, mode: "quant_sim_invalid_symbol" };
    }
    if (parsed.subcommand === "stats") {
      const rawStats = await upstashCmdFn(env, ["GET", QUANT_CALIBRATION_STATS_KEY], fetchImpl);
      const statsObj = parseRedisJson(rawStats);
      const html = formatSimStatsHtml(statsObj);
      await sendReplyFn(chatId, html, env, fetchImpl);
      return { handled: true, mode: "quant_sim_stats", hasStats: Boolean(statsObj) };
    }
    if (parsed.subcommand === "all") {
      const entries = await Promise.all(
        QUANT_SUPPORTED_SYMBOLS.map(async (sym) => {
          const raw = await upstashCmdFn(env, ["GET", `${QUANT_REDIS_KEY_PREFIX}${sym}`], fetchImpl);
          return [sym, parseRedisJson(raw)];
        })
      );
      const mapObj = Object.fromEntries(entries);
      const html = formatSimAllHtml(mapObj, nowSec);
      await sendReplyFn(chatId, html, env, fetchImpl);
      const hits = entries.filter(([, v]) => Boolean(v)).length;
      return { handled: true, mode: "quant_sim_all", cacheHits: hits };
    }

    // `/sim <BTCUSDT|XAUUSD|XAGUSD|EURUSD>`
    const key = `${QUANT_REDIS_KEY_PREFIX}${parsed.symbol}`;
    const rawSnap = await upstashCmdFn(env, ["GET", key], fetchImpl);
    const snapObj = parseRedisJson(rawSnap);
    const html = formatSimSnapshotHtml(parsed.symbol, snapObj, nowSec);
    await sendReplyFn(chatId, html, env, fetchImpl);
    return {
      handled: true,
      mode: "quant_sim_snapshot",
      symbol: parsed.symbol,
      cacheHit: Boolean(snapObj),
      signalState: snapObj?.signal_state || null,
    };
  }

  // `/risk <SYMBOL> <BALANCE> <RISK_PCT> <ENTRY> <SL> <TP>`
  if (parsed.subcommand === "usage") {
    await sendReplyFn(chatId, buildRiskUsageHtml(), env, fetchImpl);
    return { handled: true, mode: "quant_risk_usage" };
  }

  const riskResult = evaluateQuantRiskBigInt({
    symbol: parsed.symbol,
    balanceUsd: parsed.balanceUsd,
    riskPct: parsed.riskPct,
    entry: parsed.entry,
    stopLoss: parsed.stopLoss,
    takeProfit: parsed.takeProfit,
  });
  const html = formatRiskResultHtml(riskResult);
  await sendReplyFn(chatId, html, env, fetchImpl);
  return {
    handled: true,
    mode: "quant_risk_computed",
    symbol: riskResult.symbol || parsed.symbol,
    verdict: riskResult.verdict || "ERROR",
    result: riskResult,
  };
}
