/**
 * RatePath Quant Skills — Edge JS Runtime Helpers (Zero Float Drift, Zero Python Runtime)
 *
 * Powers admin-gated Telegram commands in `functions/api/telegram-webhook.js`:
 * - `/sim <XAUUSD|BTCUSDT>` : reads `ratepath:quant:<SYMBOL>` JSON directly from Upstash Redis (0 AI tokens)
 * - `/sim stats`            : reads `ratepath:quant:calibration:stats` from Upstash Redis (0 AI tokens)
 * - `/risk <SYMBOL> <BALANCE> <RISK_PCT> <ENTRY> <SL> <TP>` :
 *     exact fixed-point `BigInt` position sizing with 100% decimal parity against Python `RiskSizer`.
 *
 * Strictly analytical — zero broker execution, zero LLM token spend.
 */

export const QUANT_REDIS_KEY_PREFIX = "ratepath:quant:";
export const QUANT_CALIBRATION_STATS_KEY = "ratepath:quant:calibration:stats";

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
    stepDecimals: 4,
    stepSizeStr: "0.0001",
    minQtySteps: 1n, // 0.0001 BTC
    contractMultiplier: 1n,
    maxLeverage: 3n,
    maxLeverage2dp: 300n,
    unitLabel: "BTC",
    feePlusSpreadBps: 12n, // 10 bps fees/slippage + 2 bps spread
    fixedCost4dp: 0n,
  }),
  XAUUSD: Object.freeze({
    symbol: "XAUUSD",
    stepDecimals: 2,
    stepSizeStr: "0.01",
    minQtySteps: 1n, // 0.01 lots
    contractMultiplier: 100n, // 1 standard lot = 100 oz
    maxLeverage: 10n,
    maxLeverage2dp: 1000n,
    unitLabel: "lots",
    feePlusSpreadBps: 0n,
    fixedCost4dp: 4000n, // $0.30 spread + $0.10 slippage = $0.4000
  }),
});

export function normalizeQuantSymbol(rawSymbol) {
  const s = String(rawSymbol || "")
    .trim()
    .toUpperCase()
    .replace(/[^A-Z0-9]/g, "");
  if (s === "XAUUSD" || s === "XAU" || s === "GOLD") return "XAUUSD";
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

/** Compute exact round-trip spread+fees+slippage cost per unit at 4dp (matching Python `round_trip_cost_per_unit`). */
export function computeRoundTripCost4dp(spec, entry8) {
  let bpsCost4dp = 0n;
  if (spec.feePlusSpreadBps > 0n) {
    // entry8 is scaled by 10^8; bps divides by 10^4; converting 8dp->4dp divides by another 10^4 => 10^8
    bpsCost4dp = divRoundHalfUp(entry8 * spec.feePlusSpreadBps, 100_000_000n);
  }
  return bpsCost4dp + spec.fixedCost4dp;
}

/**
 * Exact Fixed-Point `BigInt` Risk Sizer — 100% decimal parity with Python `RiskSizer.evaluate`.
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
      supportedSymbols: Object.keys(QUANT_INSTRUMENT_SPECS),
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
      cost_per_unit: "0.0000",
      disclaimer_en: DISCLAIMER_EN,
      disclaimer_ar: DISCLAIMER_AR,
    };
  }

  const cost4dp = computeRoundTripCost4dp(spec, entry8);
  const cost8 = cost4dp * 10_000n;
  const costStr = formatScaledBigInt(cost4dp, 4);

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
  // bal8 * riskPct8 has 16dp; /100 adds 2dp (18dp); keep 2dp => divide by 10^16 (BigInt `/` truncates toward zero)
  const plannedRisk2dp = (bal8 * riskPct8) / 10_000_000_000_000_000n;
  const riskPerContract8 = netRisk8 * spec.contractMultiplier;

  // raw_qty = (plannedRisk2dp / 10^2) / (riskPerContract8 / 10^8) = (plannedRisk2dp * 10^6) / riskPerContract8
  // Strictly ROUND_DOWN to stepDecimals (`d`): floor((plannedRisk2dp * 10^(6 + d)) / riskPerContract8)
  const qtyScalePow = 10n ** BigInt(6 + spec.stepDecimals);
  const qtySteps = (plannedRisk2dp * qtyScalePow) / riskPerContract8;
  const qtyStr = formatScaledBigInt(qtySteps, spec.stepDecimals);

  if (qtySteps < spec.minQtySteps) {
    reasons.push(`SIZE_BELOW_MIN_STEP:${qtyStr}<${spec.stepSizeStr}`);
  }

  // notional_usd (2dp, ROUND_HALF_UP) = (qtySteps / 10^d) * contractMultiplier * (entry8 / 10^8)
  const denomNotional = 10n ** BigInt(spec.stepDecimals + DEC_PLACES);
  const notional2dp = divRoundHalfUp(qtySteps * spec.contractMultiplier * entry8 * 100n, denomNotional);

  // effective_leverage (2dp, ROUND_HALF_UP) = (notional2dp / 100) / (bal8 / 10^8)
  const effLev2dp = divRoundHalfUp(notional2dp * SCALE_8, bal8);
  const effLevStr = formatScaledBigInt(effLev2dp, 2);

  // actual_risk_usd (2dp, ROUND_HALF_UP) = (qtySteps / 10^d) * (riskPerContract8 / 10^8)
  const actualRisk2dp = divRoundHalfUp(qtySteps * riskPerContract8 * 100n, denomNotional);

  if (effLev2dp > spec.maxLeverage2dp) {
    reasons.push(`LEVERAGE_EXCEEDS_CAP:${effLevStr}x>${spec.maxLeverage.toString()}x`);
  }

  const verdict = reasons.length === 0 ? "PASS" : "BLOCK";

  return {
    ok: true,
    symbol: spec.symbol,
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
// Telegram Bilingual HTML Formatters (`/sim`, `/sim stats`, `/risk`)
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
    "• <code>/sim BTCUSDT</code> — Live cached BTC snapshot",
    "• <code>/sim XAUUSD</code> — Live cached Gold snapshot",
    "• <code>/sim stats</code> — Audited calibration scoreboard",
    "• <code>/risk XAUUSD 10000 1 2650 2640 2670</code> — Exact BigInt position sizer",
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
      symbol === "XAUUSD"
        ? "• Note: Ensure <code>TWELVEDATA_API_KEY</code> or <code>OANDA_API_KEY</code> is configured and the 15m Quant workflow has run."
        : "• Note: Trigger <code>RatePath Quant Skills Cache &amp; Calibration</code> workflow or wait for the next 15m run.",
      "",
      `ℹ️ <i>${escapeHtml(DISCLAIMER_EN)}</i>`,
      `ℹ️ <i>${escapeHtml(DISCLAIMER_AR)}</i>`,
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
    lines.push(`<b>Last Price / آخر سعر:</b> <code>${escapeHtml(snapshot.last_price)}</code>`);
  }

  const ref = snapshot.reference_levels;
  if (ref && ref.entry && ref.stop_loss && ref.take_profit) {
    lines.push(
      "",
      `📐 <b>Analytical Levels / المستويات المرجعية (${escapeHtml(dir)}):</b>`,
      `• Entry / دخول: <code>${escapeHtml(ref.entry)}</code>`,
      `• Stop / وقف: <code>${escapeHtml(ref.stop_loss)}</code>`,
      `• Target / هدف: <code>${escapeHtml(ref.take_profit)}</code>` +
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

  lines.push(
    "",
    `🕒 <b>Data Age / عمر البيانات:</b> ${escapeHtml(age.en)} (${escapeHtml(age.ar)}) · <code>${escapeHtml(src)}</code>`,
    "",
    `ℹ️ <i>${escapeHtml(snapshot.disclaimer_en || DISCLAIMER_EN)}</i>`,
    `ℹ️ <i>${escapeHtml(snapshot.disclaimer_ar || DISCLAIMER_AR)}</i>`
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
  const winRate = stats.tp_hit_rate_pct !== null && stats.tp_hit_rate_pct !== undefined ? `${stats.tp_hit_rate_pct}%` : "— (awaiting graded)";
  const avgEv = stats.avg_realized_r !== null && stats.avg_realized_r !== undefined ? `${stats.avg_realized_r}R` : "—";
  const cumR = stats.cumulative_r !== null && stats.cumulative_r !== undefined ? `${stats.cumulative_r}R` : "0.0000R";

  return [
    "📊 <b>RatePath Quant Calibration — Audited Stats</b>",
    "<i>إحصائيات الدقة الحقيقية المدقّقة (تشمل الإشارات المنتهية بدون تضخيم)</i>",
    "",
    `• Total Recorded / الإجمالي: <code>${total}</code> (Pending: <code>${pending}</code> · Graded: <code>${graded}</code>)`,
    `• HIT_TP / تحقق الهدف: <code>${hitTp}</code>`,
    `• HIT_SL / تفعيل الوقف: <code>${hitSl}</code>`,
    `• EXPIRED / انتهت المدة: <code>${expired}</code>`,
    `• Audited Win Rate / الدقة الفعلية: <code>${escapeHtml(winRate)}</code>`,
    `• Avg Realized EV / متوسط العائد: <code>${escapeHtml(avgEv)}</code>  |  Cumulative: <code>${escapeHtml(cumR)}</code>`,
    "",
    `ℹ️ <i>${escapeHtml(stats.disclaimer_en || DISCLAIMER_EN)}</i>`,
    `ℹ️ <i>${escapeHtml(stats.disclaimer_ar || DISCLAIMER_AR)}</i>`,
  ].join("\n");
}

export function buildRiskUsageHtml() {
  return [
    "⚖️ <b>RiskSizer Usage / طريقة استخدام حاسبة المخاطرة</b>",
    "",
    "<code>/risk &lt;SYMBOL&gt; &lt;BALANCE&gt; &lt;RISK_PCT&gt; &lt;ENTRY&gt; &lt;SL&gt; &lt;TP&gt;</code>",
    "",
    "Examples / أمثلة:",
    "• <code>/risk XAUUSD 10000 1 2650 2640 2670</code>",
    "• <code>/risk BTCUSDT 5000 1 68000 67000 70000</code>",
  ].join("\n");
}

export function formatRiskResultHtml(res) {
  if (!res || !res.ok) {
    return [
      "⚠️ <b>Unsupported Symbol / رمز غير مدعوم</b>",
      "Supported: <code>XAUUSD</code>, <code>BTCUSDT</code>",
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
    `• Net R:R / صافي العائد للمخاطرة: <code>${escapeHtml(res.net_rr)}</code> (Gross: <code>${escapeHtml(res.gross_rr)}</code> · Cost/u: <code>$${escapeHtml(res.cost_per_unit)}</code>)`,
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
        `Use <code>/sim BTCUSDT</code>, <code>/sim XAUUSD</code>, or <code>/sim stats</code>.`;
      await sendReplyFn(chatId, msg, env, fetchImpl);
      return { handled: true, mode: "quant_sim_invalid_symbol" };
    }
    if (parsed.subcommand === "stats") {
      const rawStats = await upstashCmdFn(env, ["GET", QUANT_CALIBRATION_STATS_KEY], fetchImpl);
      let statsObj = null;
      if (typeof rawStats === "string" && rawStats.trim()) {
        try {
          statsObj = JSON.parse(rawStats);
        } catch {
          statsObj = null;
        }
      } else if (rawStats && typeof rawStats === "object") {
        statsObj = rawStats;
      }
      const html = formatSimStatsHtml(statsObj);
      await sendReplyFn(chatId, html, env, fetchImpl);
      return { handled: true, mode: "quant_sim_stats", hasStats: Boolean(statsObj) };
    }

    // `/sim <XAUUSD|BTCUSDT>`
    const key = `${QUANT_REDIS_KEY_PREFIX}${parsed.symbol}`;
    const rawSnap = await upstashCmdFn(env, ["GET", key], fetchImpl);
    let snapObj = null;
    if (typeof rawSnap === "string" && rawSnap.trim()) {
      try {
        snapObj = JSON.parse(rawSnap);
      } catch {
        snapObj = null;
      }
    } else if (rawSnap && typeof rawSnap === "object") {
      snapObj = rawSnap;
    }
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
