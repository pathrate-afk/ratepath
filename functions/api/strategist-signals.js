/**
 * RatePath (ريت باث) — Cloudflare Pages Function: `GET /api/strategist-signals`
 *
 * Live Quantitative + Macro + Derivatives Probabilistic Signal Radar & Real 30-Day Track Record:
 * - Computes EMA(20), EMA(50), RSI(14), Funding Rate (OKX public), and Macro DXY/US10Y pressure
 *   for Gold (XAU), Silver (XAG), Euro (EUR), British Pound (GBP), BTC, ETH, and SOL.
 * - Applies Selective Abstention (`[-35, +35]` -> `neutral`) to avoid noisy guesswork.
 * - Queries real 30-day evaluated predictions from Supabase `public.market_memory` (NEVER fabricates accuracy).
 * - Informational data analytics only — not investment advice or guaranteed outcomes.
 */

const ALLOWED_ORIGINS = new Set([
  "https://ratepathlive.com",
  "https://www.ratepathlive.com",
  "https://web.telegram.org",
]);

const BASE_HEADERS = {
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
  "Content-Type": "application/json; charset=utf-8",
  "Cache-Control": "public, max-age=300, s-maxage=300",
  "X-Content-Type-Options": "nosniff",
  "X-Robots-Tag": "noindex",
  Vary: "Origin",
};

function corsHeaders(request, extra = {}) {
  const origin = request?.headers?.get?.("Origin") || "";
  const headers = { ...BASE_HEADERS, ...extra };
  if (ALLOWED_ORIGINS.has(origin)) {
    headers["Access-Control-Allow-Origin"] = origin;
  }
  return headers;
}

const ABSTENTION_BAND = 35;
const SUPABASE_SERVER_UA = "RatePath-Edge/2.0 (server)";
const FETCH_HEADERS = {
  Accept: "application/json",
  "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RatePathQuant/2.0",
};

function withTimeout(init = {}, ms = 6500) {
  if (typeof AbortSignal !== "undefined" && typeof AbortSignal.timeout === "function") {
    return { ...init, signal: AbortSignal.timeout(ms) };
  }
  return init;
}

export function computeEma(values, period) {
  if (!Array.isArray(values) || values.length < period || period <= 0) return null;
  const k = 2 / (period + 1);
  let ema = values.slice(0, period).reduce((acc, v) => acc + v, 0) / period;
  for (let i = period; i < values.length; i++) {
    ema = values[i] * k + ema * (1 - k);
  }
  return ema;
}

export function computeRsi(values, period = 14) {
  if (!Array.isArray(values) || values.length <= period) return null;
  let gainSum = 0;
  let lossSum = 0;
  for (let i = 1; i <= period; i++) {
    const d = values[i] - values[i - 1];
    if (d > 0) gainSum += d;
    else lossSum += -d;
  }
  let avgGain = gainSum / period;
  let avgLoss = lossSum / period;
  for (let i = period + 1; i < values.length; i++) {
    const d = values[i] - values[i - 1];
    const g = Math.max(d, 0);
    const l = d < 0 ? -d : 0;
    avgGain = (avgGain * (period - 1) + g) / period;
    avgLoss = (avgLoss * (period - 1) + l) / period;
  }
  if (avgLoss === 0) return avgGain > 0 ? 100 : 50;
  const rs = avgGain / avgLoss;
  return 100 - 100 / (1 + rs);
}

export function computeMacd(values) {
  if (!Array.isArray(values) || values.length < 35) return { macd: null, signal: null, hist: null };
  const k12 = 2 / 13;
  const k26 = 2 / 27;
  const k9 = 2 / 10;
  let ema12 = values.slice(0, 12).reduce((a, b) => a + b, 0) / 12;
  let ema26 = values.slice(0, 26).reduce((a, b) => a + b, 0) / 26;
  for (let i = 12; i < 26; i++) ema12 = values[i] * k12 + ema12 * (1 - k12);
  const series = [ema12 - ema26];
  for (let i = 26; i < values.length; i++) {
    ema12 = values[i] * k12 + ema12 * (1 - k12);
    ema26 = values[i] * k26 + ema26 * (1 - k26);
    series.push(ema12 - ema26);
  }
  if (series.length < 9) return { macd: null, signal: null, hist: null };
  let sig = series.slice(0, 9).reduce((a, b) => a + b, 0) / 9;
  for (let i = 9; i < series.length; i++) sig = series[i] * k9 + sig * (1 - k9);
  const macd = series[series.length - 1];
  return { macd, signal: sig, hist: macd - sig };
}

export function computeVolatilityPct(closes, window = 14) {
  if (!Array.isArray(closes) || closes.length <= window) return null;
  const recent = closes.slice(-(window + 1));
  let sum = 0;
  let cnt = 0;
  for (let i = 1; i < recent.length; i++) {
    if (recent[i - 1] > 0) {
      sum += (Math.abs(recent[i] - recent[i - 1]) / recent[i - 1]) * 100;
      cnt++;
    }
  }
  return cnt > 0 ? sum / cnt : null;
}

export function scoreAssetQuant({
  asset,
  closes,
  fundingPct = null,
  dxyChgPct = null,
  us10yChgPct = null,
  abstentionBand = ABSTENTION_BAND,
  cautionPenalty = 0,
}) {
  const effectiveBand = Math.max(30, Math.min(46, Number(abstentionBand || ABSTENTION_BAND) + Math.min(6, Math.max(0, Number(cautionPenalty || 0)))));
  if (!Array.isArray(closes) || closes.length < 20) {
    return {
      asset,
      score: 0,
      bias: "neutral",
      confidence: 40,
      price: closes?.[closes.length - 1] ?? null,
      change_24h_pct: null,
      ema20: null,
      ema50: null,
      rsi14: null,
      macd_hist: null,
      funding_8h_pct: fundingPct,
      strategic_5stage: null,
      reason_en: "Insufficient candle depth — holding neutral.",
      reason_ar: "بيانات الشموع غير كافية حالياً — القراءة محايدة.",
    };
  }

  const latest = closes[closes.length - 1];
  const prev = closes[closes.length - 2] || latest;
  const chg24 = prev > 0 ? ((latest - prev) / prev) * 100 : 0;
  const ema10 = computeEma(closes, 10);
  const ema20 = computeEma(closes, 20);
  const ema50 = computeEma(closes, Math.min(50, closes.length));
  const rsi14 = computeRsi(closes, 14);
  const { hist: macdHist } = computeMacd(closes);
  const volPct = computeVolatilityPct(closes, 14);

  let score = 0;
  let bullFactors = 0;
  let bearFactors = 0;
  const factorsEn = [];
  const factorsAr = [];
  const threatsEn = [];
  const threatsAr = [];

  const isCrypto = asset === "BTC" || asset === "ETH" || asset === "SOL";
  let regime = "mean_reverting_range";
  let gapEma50Pct = 0;

  // Stage 1 & 2: Multi-Timeframe Trend (EMA10/20/50) + Anti-Chasing Reality-vs-Target Gap Guard
  if (ema20 && ema50 && ema50 > 0) {
    const spreadPct = ((ema20 - ema50) / ema50) * 100;
    gapEma50Pct = ((latest - ema50) / ema50) * 100;

    if (latest > ema20 && ema20 > ema50 && spreadPct >= 0.1) {
      let pts = spreadPct >= 0.3 ? 38 : 24;
      if (ema10 && latest > ema10 && ema10 > ema20) pts = Math.min(40, pts + 4);
      score += pts;
      bullFactors++;
      if (spreadPct >= 0.3) regime = "strong_uptrend";
      factorsEn.push("EMA10/20/50 uptrend");
      factorsAr.push("توافق متوسطات EMA10/20/50 صعوداً");
    } else if (latest < ema20 && ema20 < ema50 && spreadPct <= -0.1) {
      let pts = spreadPct <= -0.3 ? 38 : 24;
      if (ema10 && latest < ema10 && ema10 < ema20) pts = Math.min(40, pts + 4);
      score -= pts;
      bearFactors++;
      if (spreadPct <= -0.3) regime = "strong_downtrend";
      factorsEn.push("EMA10/20/50 downtrend");
      factorsAr.push("ضغط متوسطات EMA10/20/50 هبوطاً");
    } else if (latest > ema20 && gapEma50Pct >= 0.25) {
      score += 10;
      bullFactors++;
      factorsEn.push("Mild rebound above EMA20");
      factorsAr.push("ارتداد محدود فوق EMA20");
    } else if (latest < ema20 && gapEma50Pct <= -0.25) {
      score -= 10;
      bearFactors++;
      factorsEn.push("Mild pullback below EMA20");
      factorsAr.push("تراجع محدود تحت EMA20");
    }

    const stretchCap = isCrypto ? 11.0 : 4.0;
    if (gapEma50Pct >= stretchCap) {
      score -= 14;
      threatsEn.push(`Stretched +${gapEma50Pct.toFixed(1)}% above EMA50`);
      threatsAr.push(`تمدد سعري +${gapEma50Pct.toFixed(1)}% فوق EMA50`);
    } else if (gapEma50Pct <= -stretchCap) {
      score += 14;
      threatsEn.push(`Oversold ${gapEma50Pct.toFixed(1)}% below EMA50`);
      threatsAr.push(`ابتعاد حاد ${gapEma50Pct.toFixed(1)}% تحت EMA50`);
    }
  }

  // Stage 3: RSI(14) + MACD(12,26,9) Momentum Confluence
  if (rsi14 !== null) {
    if (rsi14 >= 54 && rsi14 <= 69) {
      score += 20;
      bullFactors++;
      factorsEn.push(`Healthy RSI (${rsi14.toFixed(1)})`);
      factorsAr.push(`زخم متوازن RSI (${rsi14.toFixed(1)})`);
    } else if (rsi14 >= 31 && rsi14 <= 46) {
      score -= 20;
      bearFactors++;
      factorsEn.push(`Weak RSI (${rsi14.toFixed(1)})`);
      factorsAr.push(`ضعف زخم RSI (${rsi14.toFixed(1)})`);
    } else if (rsi14 > 76) {
      score -= 15;
      bearFactors++;
      threatsEn.push(`Overbought RSI (${rsi14.toFixed(1)})`);
      threatsAr.push(`تشبع شرائي RSI (${rsi14.toFixed(1)})`);
    } else if (rsi14 < 24) {
      score += 15;
      bullFactors++;
      factorsEn.push(`Oversold bounce RSI (${rsi14.toFixed(1)})`);
      factorsAr.push(`تشبع بيعي داعم لارتداد RSI (${rsi14.toFixed(1)})`);
    }
  }

  if (macdHist !== null && latest > 0 && Math.abs(macdHist) / latest >= 0.0005) {
    if (macdHist > 0) {
      score += 8;
      bullFactors++;
    } else if (macdHist < 0) {
      score -= 8;
      bearFactors++;
    }
  }

  // 3. Crypto Derivatives Funding
  if (isCrypto && fundingPct !== null) {
    if (fundingPct >= 0.045) {
      score -= 30;
      bearFactors++;
      threatsEn.push(`Crowded long funding (${fundingPct.toFixed(3)}%)`);
      threatsAr.push(`ازدحام شراء بتمويل مرتفع (${fundingPct.toFixed(3)}%)`);
    } else if (fundingPct <= -0.015) {
      score += 30;
      bullFactors++;
      factorsEn.push(`Negative funding squeeze (${fundingPct.toFixed(3)}%)`);
      factorsAr.push(`تمويل سلبي يدعم ارتداداً (${fundingPct.toFixed(3)}%)`);
    } else if (fundingPct >= 0.005 && fundingPct <= 0.025) {
      score += 10;
      bullFactors++;
      factorsEn.push(`Balanced funding (${fundingPct.toFixed(3)}%)`);
      factorsAr.push(`معدل تمويل صحي (${fundingPct.toFixed(3)}%)`);
    }
  }

  // 4. Macro DXY & US10Y for Gold, Silver, Euro, Pound
  if (asset === "XAU" || asset === "XAG" || asset === "EUR" || asset === "GBP") {
    if (dxyChgPct !== null) {
      if (dxyChgPct <= -0.3) {
        score += 22;
        bullFactors++;
        factorsEn.push(`Weaker DXY (${dxyChgPct.toFixed(2)}%)`);
        factorsAr.push(`تراجع الدولار DXY (${dxyChgPct.toFixed(2)}%)`);
      } else if (dxyChgPct >= 0.3) {
        score -= 22;
        bearFactors++;
        threatsEn.push(`Stronger DXY (+${dxyChgPct.toFixed(2)}%)`);
        threatsAr.push(`قوة الدولار DXY (+${dxyChgPct.toFixed(2)}%)`);
      }
    }
    if ((asset === "XAU" || asset === "XAG") && us10yChgPct !== null) {
      if (us10yChgPct <= -1.0) {
        score += 13;
        bullFactors++;
        factorsEn.push("Falling US10Y yields");
        factorsAr.push("تراجع عوائد السندات الأمريكية");
      } else if (us10yChgPct >= 1.0) {
        score -= 13;
        bearFactors++;
        threatsEn.push("Rising US10Y yields");
        threatsAr.push("ارتفاع عوائد السندات الأمريكية");
      }
    }
  }

  // Stage 3 High-Volatility Chop Dampener
  const highVolLimit = isCrypto ? 3.8 : 1.1;
  if (volPct !== null && volPct >= highVolLimit && regime === "mean_reverting_range") {
    regime = "volatile_chop";
    score = Math.round(score * 0.75);
    threatsEn.push(`High daily volatility (${volPct.toFixed(1)}%)`);
    threatsAr.push(`تقلب يومي مرتفع (${volPct.toFixed(1)}%)`);
  }

  score = Math.max(-100, Math.min(100, Math.round(score)));
  const confluenceCount = score > 0 ? bullFactors : score < 0 ? bearFactors : 0;
  const hasConfluence = confluenceCount >= 2 || Math.abs(score) >= 55;
  const bias =
    score >= effectiveBand && hasConfluence
      ? "bullish"
      : score <= -effectiveBand && hasConfluence
      ? "bearish"
      : "neutral";
  const confidence = bias === "neutral"
    ? Math.min(60, Math.round(45 + Math.abs(score) * 0.3))
    : Math.min(90, Math.round(45 + Math.abs(score) * 0.45));

  // Stage 2 ATR-Anchored Reference Target & Invalidation Zones
  const volUnit = volPct && volPct > 0.15 ? volPct : isCrypto ? 1.5 : 0.45;
  const prec = latest >= 100 ? 2 : 4;
  const targetLevel =
    bias === "bullish"
      ? Number((latest * (1 + (volUnit * 1.6) / 100)).toFixed(prec))
      : bias === "bearish"
      ? Number(Math.max(0.0001, latest * (1 - (volUnit * 1.6) / 100)).toFixed(prec))
      : null;
  const invalidationLevel =
    bias === "bullish"
      ? Number(Math.max(0.0001, latest * (1 - (volUnit * 1.1) / 100)).toFixed(prec))
      : bias === "bearish"
      ? Number((latest * (1 + (volUnit * 1.1) / 100)).toFixed(prec))
      : null;

  return {
    asset,
    score,
    bias,
    confidence,
    price: Number(latest.toFixed(prec)),
    change_24h_pct: Number(chg24.toFixed(2)),
    ema20: ema20 !== null ? Number(ema20.toFixed(prec)) : null,
    ema50: ema50 !== null ? Number(ema50.toFixed(prec)) : null,
    rsi14: rsi14 !== null ? Number(rsi14.toFixed(1)) : null,
    macd_hist: macdHist !== null ? Number(macdHist.toFixed(prec)) : null,
    funding_8h_pct: fundingPct !== null ? Number(fundingPct.toFixed(4)) : null,
    strategic_5stage: {
      regime,
      volatility_pct: volPct !== null ? Number(volPct.toFixed(2)) : null,
      gap_ema50_pct: Number(gapEma50Pct.toFixed(2)),
      confluence_count: confluenceCount,
      effective_abstention: effectiveBand,
      target_level: targetLevel,
      invalidation_level: invalidationLevel,
      swot: {
        strength_en: factorsEn[0] || "Balanced multi-factor posture",
        strength_ar: factorsAr[0] || "توازن رقمي بين المؤشرات",
        threat_en: threatsEn[0] || "Standard macro headline volatility",
        threat_ar: threatsAr[0] || "مخاطر الأخبار المفاجئة الاعتيادية",
      },
    },
    reason_en:
      factorsEn.slice(0, 2).join(" • ") ||
      "Signals inside adaptive neutral band (awaiting 2-factor confluence).",
    reason_ar:
      factorsAr.slice(0, 2).join(" • ") ||
      "الأرقام ضمن نطاق الحياد التكيفي (بانتظار توافق عاملين).",
  };
}

async function fetchCryptoCloses(sym) {
  // Primary: Yahoo Finance crypto daily candles (100% reliable on Cloudflare Edge)
  const yahooRes = await fetchYahooCloses(`${sym}-USD`);
  if (yahooRes.closes.length >= 20) return yahooRes.closes;

  // Fallback: KuCoin 4h candles
  try {
    const resp = await fetch(
      `https://api.kucoin.com/api/v1/market/candles?type=4hour&symbol=${encodeURIComponent(sym)}-USDT`,
      withTimeout({ headers: FETCH_HEADERS, cf: { cacheTtl: 180, cacheEverything: true } })
    );
    if (!resp.ok) return [];
    const data = await resp.json();
    const rows = Array.isArray(data?.data) ? data.data.slice(0, 65).reverse() : [];
    return rows.map((r) => Number(r[2])).filter((n) => Number.isFinite(n) && n > 0);
  } catch {
    return [];
  }
}

async function fetchOkxFundingPct(sym) {
  try {
    const resp = await fetch(
      `https://www.okx.com/api/v5/public/funding-rate?instId=${encodeURIComponent(sym)}-USDT-SWAP`,
      withTimeout({ headers: FETCH_HEADERS, cf: { cacheTtl: 180, cacheEverything: true } })
    );
    if (!resp.ok) return null;
    const data = await resp.json();
    const raw = Number(data?.data?.[0]?.fundingRate);
    return Number.isFinite(raw) ? raw * 100 : null;
  } catch {
    return null;
  }
}

async function fetchYahooCloses(ticker) {
  try {
    const resp = await fetch(
      `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(ticker)}?range=3mo&interval=1d`,
      withTimeout({ headers: FETCH_HEADERS, cf: { cacheTtl: 300, cacheEverything: true } })
    );
    if (!resp.ok) return { closes: [], chgPct: null };
    const data = await resp.json();
    const rawCloses = data?.chart?.result?.[0]?.indicators?.quote?.[0]?.close || [];
    const closes = rawCloses.map(Number).filter((n) => Number.isFinite(n) && n > 0).slice(-65);
    if (closes.length < 2) return { closes, chgPct: null };
    const chgPct = ((closes[closes.length - 1] - closes[closes.length - 2]) / closes[closes.length - 2]) * 100;
    return { closes, chgPct };
  } catch {
    return { closes: [], chgPct: null };
  }
}

export function computeTrackRecordStats(list) {
  const rows = Array.isArray(list) ? list : [];
  const validScores = rows
    .map((r) => Number(r.accuracy_score))
    .filter((n) => Number.isFinite(n) && n >= 0 && n <= 100);
  const rawAvg =
    validScores.length > 0
      ? Number((validScores.reduce((a, b) => a + b, 0) / validScores.length).toFixed(1))
      : null;

  // Stage 4 & 5 Live Audit: per-asset directional precision, expectancy & adaptive abstention calibration
  const perAsset = {};
  let dirCalls = 0;
  let dirHits = 0;
  const hitMoves = [];
  const missMoves = [];
  for (const r of rows) {
    const biases = r?.assets_bias_24h;
    const realized = r?.realized_changes_pct;
    if (!biases || !realized || typeof biases !== "object" || typeof realized !== "object") continue;
    for (const [rawSym, pred] of Object.entries(biases)) {
      const sym = String(rawSym).toUpperCase();
      const pDir = String(pred).toLowerCase();
      if (pDir !== "bullish" && pDir !== "bearish") continue;
      const pct = Number(realized[rawSym] ?? realized[sym]);
      if (!Number.isFinite(pct)) continue;
      if (!perAsset[sym]) perAsset[sym] = { calls: 0, hits: 0 };
      perAsset[sym].calls += 1;
      dirCalls += 1;
      const isHit = (pDir === "bullish" && pct > 0.15) || (pDir === "bearish" && pct < -0.15);
      if (isHit) {
        perAsset[sym].hits += 1;
        dirHits += 1;
        hitMoves.push(Math.abs(pct));
      } else {
        missMoves.push(Math.abs(pct));
      }
    }
  }
  const dirPrecision = dirCalls > 0 ? Number(((dirHits / dirCalls) * 100).toFixed(1)) : null;
  const hitRate = dirCalls > 0 ? dirHits / dirCalls : 0;
  const missRate = dirCalls > 0 ? (dirCalls - dirHits) / dirCalls : 0;
  const avgHitMove = hitMoves.length > 0 ? hitMoves.reduce((a, b) => a + b, 0) / hitMoves.length : 0;
  const avgMissMove = missMoves.length > 0 ? missMoves.reduce((a, b) => a + b, 0) / missMoves.length : 0;
  const expectancyPct =
    dirCalls > 0 ? Number((avgHitMove * hitRate - avgMissMove * missRate).toFixed(2)) : null;

  const weakAssets = [];
  const assetPenalties = {};
  for (const [sym, st] of Object.entries(perAsset)) {
    if (st.calls >= 3 && (st.hits / st.calls) * 100 < 50) {
      weakAssets.push(sym);
      assetPenalties[sym] = 10;
    }
  }
  let adaptiveBand = ABSTENTION_BAND;
  if (validScores.length >= 5 && dirPrecision !== null) {
    if (dirPrecision < 52) adaptiveBand = 43;
    else if (dirPrecision < 58) adaptiveBand = 39;
    else if (dirPrecision >= 74) adaptiveBand = 32;
  }

  return {
    graded_count_30d: validScores.length,
    directional_calls_30d: dirCalls,
    accuracy_pct: dirPrecision,
    avg_accuracy_pct: dirPrecision,
    directional_precision_pct: dirPrecision,
    raw_avg_score_pct: rawAvg,
    expectancy_pct: expectancyPct,
    adaptive_abstention_band: adaptiveBand,
    weak_assets: weakAssets,
    asset_penalties: assetPenalties,
  };
}

async function fetchReal30DayTrackRecord(env) {
  const defaultRes = {
    graded_count_30d: 0,
    directional_calls_30d: 0,
    accuracy_pct: null,
    avg_accuracy_pct: null,
    directional_precision_pct: null,
    raw_avg_score_pct: null,
    expectancy_pct: null,
    pending_count: 0,
    adaptive_abstention_band: ABSTENTION_BAND,
    weak_assets: [],
    asset_penalties: {},
    recent: [],
  };
  const supaUrl = String(env?.SUPABASE_URL || "").trim().replace(/\/+$/, "");
  const supaKey = String(env?.SUPABASE_KEY || "").trim();
  if (!supaUrl || !supaKey || supaUrl.toLowerCase() === "placeholder" || supaKey.toLowerCase() === "placeholder") {
    return defaultRes;
  }
  const restBase = supaUrl.endsWith("/rest/v1") ? supaUrl : `${supaUrl}/rest/v1`;
  const sinceIso = new Date(Date.now() - 30 * 86400 * 1000).toISOString();
  const headers = {
    apikey: supaKey,
    Authorization: `Bearer ${supaKey}`,
    "User-Agent": SUPABASE_SERVER_UA,
  };
  try {
    const [gradedResp, pendingResp] = await Promise.all([
      fetch(
        `${restBase}/market_memory?record_type=eq.evaluated_lesson&evaluation_status=eq.graded&evaluated_at=gte.${encodeURIComponent(sinceIso)}&select=event_key,accuracy_score,evaluated_at,headline_en,headline_ar,assets_bias_24h,realized_changes_pct&order=evaluated_at.desc&limit=100`,
        withTimeout({ headers })
      ),
      fetch(
        `${restBase}/market_memory?record_type=eq.live_prediction&evaluation_status=eq.pending&select=id&limit=100`,
        withTimeout({ headers })
      ),
    ]);
    const gradedRows = gradedResp.ok ? await gradedResp.json() : [];
    const pendingRows = pendingResp.ok ? await pendingResp.json() : [];
    const list = Array.isArray(gradedRows) ? gradedRows : [];
    const stats = computeTrackRecordStats(list);

    return {
      ...stats,
      pending_count: Array.isArray(pendingRows) ? pendingRows.length : 0,
      recent: list.slice(0, 3).map((r) => ({
        evaluated_at: r.evaluated_at,
        accuracy_score: r.accuracy_score,
        headline_en: r.headline_en,
        headline_ar: r.headline_ar,
      })),
    };
  } catch {
    return defaultRes;
  }
}

export async function onRequestOptions(context) {
  return new Response(null, { status: 204, headers: corsHeaders(context?.request) });
}

export async function onRequestGet(context) {
  const { request } = context;
  const cache = typeof caches !== "undefined" ? caches.default : null;
  if (cache) {
    const hit = await cache.match(request);
    if (hit) return hit;
  }

  const [
    btcCloses,
    ethCloses,
    solCloses,
    btcFunding,
    ethFunding,
    solFunding,
    xau,
    xag,
    eur,
    gbp,
    dxy,
    us10y,
    trackRecord,
  ] = await Promise.all([
    fetchCryptoCloses("BTC"),
    fetchCryptoCloses("ETH"),
    fetchCryptoCloses("SOL"),
    fetchOkxFundingPct("BTC"),
    fetchOkxFundingPct("ETH"),
    fetchOkxFundingPct("SOL"),
    fetchYahooCloses("GC=F"),
    fetchYahooCloses("SI=F"),
    fetchYahooCloses("EURUSD=X"),
    fetchYahooCloses("GBPUSD=X"),
    fetchYahooCloses("DX-Y.NYB"),
    fetchYahooCloses("^TNX"),
    fetchReal30DayTrackRecord(context.env),
  ]);

  const dxyChg = dxy.chgPct;
  const us10yChg = us10y.chgPct;
  const adaptiveBand = Number(trackRecord?.adaptive_abstention_band || ABSTENTION_BAND);
  const penalties = trackRecord?.asset_penalties || {};

  const signals = [
    scoreAssetQuant({ asset: "XAU", closes: xau.closes, dxyChgPct: dxyChg, us10yChgPct: us10yChg, abstentionBand: adaptiveBand, cautionPenalty: penalties.XAU || 0 }),
    scoreAssetQuant({ asset: "XAG", closes: xag.closes, dxyChgPct: dxyChg, us10yChgPct: us10yChg, abstentionBand: adaptiveBand, cautionPenalty: penalties.XAG || 0 }),
    scoreAssetQuant({ asset: "EUR", closes: eur.closes, dxyChgPct: dxyChg, abstentionBand: adaptiveBand, cautionPenalty: penalties.EUR || 0 }),
    scoreAssetQuant({ asset: "GBP", closes: gbp.closes, dxyChgPct: dxyChg, abstentionBand: adaptiveBand, cautionPenalty: penalties.GBP || 0 }),
    scoreAssetQuant({ asset: "BTC", closes: btcCloses, fundingPct: btcFunding, abstentionBand: adaptiveBand, cautionPenalty: penalties.BTC || 0 }),
    scoreAssetQuant({ asset: "ETH", closes: ethCloses, fundingPct: ethFunding, abstentionBand: adaptiveBand, cautionPenalty: penalties.ETH || 0 }),
    scoreAssetQuant({ asset: "SOL", closes: solCloses, fundingPct: solFunding, abstentionBand: adaptiveBand, cautionPenalty: penalties.SOL || 0 }),
  ];

  const resp = new Response(
    JSON.stringify({
      generated_at: new Date().toISOString(),
      model: `RatePath 5-Stage Strategic Ensemble v3 (SWOT + Confluence + Adaptive +/-${adaptiveBand})`,
      strategic_framework: {
        stages: [
          "1. Where Are We Now (Regime & SWOT)",
          "2. Where Do We Want to Go (Baseline Gap & Target/Invalidation)",
          "3. How Will We Get There (2-Factor Confluence & Volatility Policy)",
          "4. Did We Achieve It (30d Directional Precision Audit)",
          "5. Correction & Evolution (Adaptive Band & Weak-Asset Penalties)",
        ],
        adaptive_abstention_band: adaptiveBand,
        weak_assets_penalized: trackRecord?.weak_assets || [],
      },
      macro_context: {
        dxy_price: dxy.closes.length ? Number(dxy.closes[dxy.closes.length - 1].toFixed(2)) : null,
        dxy_24h_pct: dxyChg !== null ? Number(dxyChg.toFixed(2)) : null,
        us10y_yield: us10y.closes.length ? Number(us10y.closes[us10y.closes.length - 1].toFixed(2)) : null,
        us10y_24h_pct: us10yChg !== null ? Number(us10yChg.toFixed(2)) : null,
      },
      signals,
      track_record_30d: trackRecord,
      legal_notice: {
        en: "Informational data & statistical analytics only — NOT financial advice or guaranteed outcomes. Market numbers change continuously and no model predicts the future with certainty.",
        ar: "تحليل رقمي وإحصائي للمعلومات والبيانات فقط — ليس نصيحة استثمارية ولا ضماناً لصعود أو هبوط أي أصل؛ الأسواق تتحرك بلغة الأرقام المتغيرة ولا أحد يعلم الغيب.",
      },
    }),
    { status: 200, headers: corsHeaders(request) }
  );
  if (resp.status === 200 && cache) {
    const p = cache.put(request, resp.clone());
    if (typeof context.waitUntil === "function") context.waitUntil(p);
  }
  return resp;
}
