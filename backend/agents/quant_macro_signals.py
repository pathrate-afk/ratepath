"""Agent 8: Quantitative Technical, Derivatives & Macro Signal Collector (Pure Decimal, ZERO floats).

Collects hard numerical market structure for Gold (XAU), Silver (XAG), Euro (EUR), British Pound (GBP),
and top Crypto (BTC, ETH, SOL):
1. Technical Structure: EMA(20), EMA(50), RSI(14), ATR(14) computed strictly in `decimal.Decimal`.
2. Crypto Derivatives Flow: Live Perpetual Funding Rate & Open-Interest stress (OKX / KuCoin / Binance public).
3. Macro Drivers: Live US Dollar Index (`DX-Y.NYB`) & US 10-Year Treasury Yield (`^TNX`) 24h changes.
4. Selective Abstention Ensemble: Scores each asset from -100 to +100. Scores inside [-35, +35]
   remain strictly `neutral` to filter market noise and maximize real directional accuracy.

Legal & Ethical Notice: Probabilistic numerical analytics only — not financial advice or guaranteed outcomes.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal, ROUND_HALF_UP, localcontext
from typing import Any

import httpx

from backend.agents.contracts import AgentReport, BiasDirection, CANONICAL_BIAS_ASSETS, utc_now_iso
from backend.agents.strategic_planner import (
    DEFAULT_FACTOR_WEIGHTS,
    MAX_FACTOR_WEIGHT,
    MIN_FACTOR_WEIGHT,
    asset_weight_category,
    build_asset_strategic_assessment,
    compute_close_volatility_pct,
    compute_macd_decimal,
    load_evolution_profile,
    load_local_evolution_profile,
)
from backend.config import Settings
from backend.math_engine import parse_strict_decimal
import logging

log = logging.getLogger(__name__)

ABSTENTION_BAND: int = 35
QUANT_2DP = Decimal("0.01")
QUANT_4DP = Decimal("0.0001")
CRYPTO_QUANT_ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL", "XRP", "BNB", "DOGE")
EXTENDED_QUANT_ASSETS: tuple[str, ...] = (
    "USD",
    "EUR",
    "GBP",
    "XAU",
    "XAG",
    "BTC",
    "ETH",
    "SOL",
    "XRP",
    "BNB",
    "DOGE",
)

_HTTP_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RatePathQuant/2.0",
}


def compute_ema_decimal(values: list[Decimal], period: int) -> Decimal | None:
    """Compute Exponential Moving Average strictly using `decimal.Decimal` (ZERO floats)."""
    if len(values) < period or period <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        k = Decimal("2") / Decimal(period + 1)
        one_minus_k = Decimal("1") - k
        ema = sum(values[:period], Decimal("0")) / Decimal(period)
        for price in values[period:]:
            ema = (price * k) + (ema * one_minus_k)
        return ema.quantize(QUANT_4DP, rounding=ROUND_HALF_UP)


def compute_rsi_decimal(values: list[Decimal], period: int = 14) -> Decimal | None:
    """Compute Wilder's Relative Strength Index RSI(14) strictly in `decimal.Decimal`."""
    if len(values) <= period or period <= 0:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        gains: list[Decimal] = []
        losses: list[Decimal] = []
        for idx in range(1, len(values)):
            diff = values[idx] - values[idx - 1]
            if diff > Decimal("0"):
                gains.append(diff)
                losses.append(Decimal("0"))
            elif diff < Decimal("0"):
                gains.append(Decimal("0"))
                losses.append(-diff)
            else:
                gains.append(Decimal("0"))
                losses.append(Decimal("0"))

        avg_gain = sum(gains[:period], Decimal("0")) / Decimal(period)
        avg_loss = sum(losses[:period], Decimal("0")) / Decimal(period)
        p_dec = Decimal(period)
        p_minus_1 = Decimal(period - 1)
        for g, l in zip(gains[period:], losses[period:]):
            avg_gain = (avg_gain * p_minus_1 + g) / p_dec
            avg_loss = (avg_loss * p_minus_1 + l) / p_dec

        if avg_loss == Decimal("0"):
            return Decimal("100.00") if avg_gain > Decimal("0") else Decimal("50.00")
        rs = avg_gain / avg_loss
        rsi = Decimal("100") - (Decimal("100") / (Decimal("1") + rs))
        return rsi.quantize(QUANT_2DP, rounding=ROUND_HALF_UP)


def compute_efficiency_ratio_decimal(
    values: list[Decimal], period: int = 14
) -> Decimal | None:
    """Compute Kaufman Efficiency Ratio ER(14) strictly in `decimal.Decimal` (ZERO floats).

    Returns a value in `[0.0000, 1.0000]`:
    - Low values (`< 0.22`) indicate sideways chop / whipsaw with high noise.
    - High values (`>= 0.35`) indicate clean directional trend efficiency.
    """
    if len(values) <= period or period <= 0:
        return None
    window = values[-(period + 1) :]
    with localcontext() as ctx:
        ctx.prec = 28
        net_move = abs(window[-1] - window[0])
        path_len = Decimal("0")
        for idx in range(1, len(window)):
            path_len += abs(window[idx] - window[idx - 1])
        if path_len <= Decimal("0"):
            return Decimal("0.0000")
        er = net_move / path_len
        if er > Decimal("1"):
            er = Decimal("1")
        return er.quantize(QUANT_4DP, rounding=ROUND_HALF_UP)


def compute_atr_pct_decimal(
    highs: list[Decimal],
    lows: list[Decimal],
    closes: list[Decimal],
    period: int = 14,
) -> Decimal | None:
    """Compute ATR(14) as a percentage of latest close strictly in `decimal.Decimal`."""
    n = min(len(highs), len(lows), len(closes))
    if n <= period or closes[-1] <= Decimal("0"):
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        trs: list[Decimal] = []
        for idx in range(1, n):
            hl = highs[idx] - lows[idx]
            hc = abs(highs[idx] - closes[idx - 1])
            lc = abs(lows[idx] - closes[idx - 1])
            trs.append(max(hl, hc, lc))
        atr = sum(trs[-period:], Decimal("0")) / Decimal(period)
        atr_pct = (atr / closes[-1]) * Decimal("100")
        return atr_pct.quantize(QUANT_2DP, rounding=ROUND_HALF_UP)


def compute_dual_horizon_outlook(
    *,
    asset: str,
    closes: list[Decimal],
    latest: Decimal,
    ema20: Decimal | None,
    ema50: Decimal | None,
    rsi14: Decimal | None,
    vol_pct: Decimal | None,
    short_score: int,
    short_bias: BiasDirection,
    short_confirming: int,
    dxy_change_pct: Decimal | None,
    us10y_change_pct: Decimal | None,
    stablecoin_net_flow_m: Decimal | None,
    factor_weights: dict[str, int],
) -> dict[str, Any]:
    """Compute BOTH Short-Term Speculation (`short_term`) AND Long-Term Investment (`long_term`)
    outlooks with mathematically grounded approximate timeframes (Pure Decimal, ZERO floats).
    """
    is_crypto = asset in CRYPTO_QUANT_ASSETS
    prec_q = QUANT_2DP if latest >= Decimal("100") else QUANT_4DP
    vol_unit = (
        vol_pct
        if (vol_pct is not None and vol_pct > Decimal("0.20"))
        else (Decimal("1.80") if is_crypto else Decimal("0.55"))
    )

    # ---- 1. Short-Term Speculation / Fast Trading (`المضاربة السريعة`) ----
    with localcontext() as ctx:
        ctx.prec = 28
        st_tgt_step = latest * (vol_unit * Decimal("1.4") / Decimal("100"))
        st_inv_step = latest * (vol_unit * Decimal("1.0") / Decimal("100"))
        if short_bias == "bullish":
            st_target: Decimal | None = (latest + st_tgt_step).quantize(prec_q, rounding=ROUND_HALF_UP)
            st_inval: Decimal | None = max(Decimal("0.0001"), (latest - st_inv_step)).quantize(prec_q, rounding=ROUND_HALF_UP)
        elif short_bias == "bearish":
            st_target = max(Decimal("0.0001"), (latest - st_tgt_step)).quantize(prec_q, rounding=ROUND_HALF_UP)
            st_inval = (latest + st_inv_step).quantize(prec_q, rounding=ROUND_HALF_UP)
        else:
            st_target = None
            st_inval = None

    high_velocity = (
        (is_crypto and vol_unit >= Decimal("2.60") and abs(short_score) >= 60)
        or (not is_crypto and vol_unit >= Decimal("0.85") and abs(short_score) >= 60)
    )
    if is_crypto:
        if high_velocity:
            st_eta_ar = "4 إلى 16 ساعة تقريباً"
            st_eta_en = "~4–16 hours"
            st_mat_h, st_exp_h = 24, 48
        else:
            st_eta_ar = "8 إلى 24 ساعة تقريباً"
            st_eta_en = "~8–24 hours"
            st_mat_h, st_exp_h = 24, 48
    else:
        if high_velocity:
            st_eta_ar = "6 إلى 24 ساعة تقريباً"
            st_eta_en = "~6–24 hours"
            st_mat_h, st_exp_h = 24, 48
        else:
            st_eta_ar = "12 إلى 36 ساعة تقريباً"
            st_eta_en = "~12–36 hours"
            st_mat_h, st_exp_h = 36, 60

    # ---- 2. Long-Term / Swing Investment (`الاستثمار الطويل / متوسط المدى`) ----
    long_raw = 0
    long_bull_factors = 0
    long_bear_factors = 0
    structural_vote = 0

    if ema20 is not None and ema50 is not None and ema50 > Decimal("0"):
        with localcontext() as ctx:
            ctx.prec = 28
            spread_pct = ((ema20 - ema50) / ema50) * Decimal("100")
            gap_ema50_pct = ((latest - ema50) / ema50) * Decimal("100")

        strong_spread = Decimal("2.00") if is_crypto else Decimal("0.75")
        mod_spread = Decimal("0.80") if is_crypto else Decimal("0.30")
        if latest > ema50 and spread_pct >= strong_spread:
            long_raw += _scale_factor_pts(38, factor_weights.get("structural_trend", 100))
            long_bull_factors += 1
            structural_vote = 1
        elif latest < ema50 and spread_pct <= -strong_spread:
            long_raw -= _scale_factor_pts(38, factor_weights.get("structural_trend", 100))
            long_bear_factors += 1
            structural_vote = -1
        elif latest > ema20 and ema20 > ema50 and spread_pct >= mod_spread:
            long_raw += _scale_factor_pts(22, factor_weights.get("structural_trend", 100))
            long_bull_factors += 1
            structural_vote = 1
        elif latest < ema20 and ema20 < ema50 and spread_pct <= -mod_spread:
            long_raw -= _scale_factor_pts(22, factor_weights.get("structural_trend", 100))
            long_bear_factors += 1
            structural_vote = -1

        # Anti-chasing investor guard: never chase blow-off tops on long-term entries
        overext = Decimal("14.00") if is_crypto else Decimal("5.50")
        if gap_ema50_pct >= overext:
            long_raw -= 18
        elif gap_ema50_pct <= -overext:
            long_raw += 18

    # Multi-period structural price trajectory across full lookback window
    if len(closes) >= 30 and closes[0] > Decimal("0") and closes[-21] > Decimal("0"):
        with localcontext() as ctx:
            ctx.prec = 28
            full_slope = ((latest - closes[0]) / closes[0]) * Decimal("100")
            mid_slope = ((latest - closes[-21]) / closes[-21]) * Decimal("100")
        slope_bar = Decimal("5.00") if is_crypto else Decimal("1.80")
        mid_bar = Decimal("2.00") if is_crypto else Decimal("0.70")
        if full_slope >= slope_bar and mid_slope >= mid_bar:
            long_raw += _scale_factor_pts(24, factor_weights.get("structural_trend", 100))
            long_bull_factors += 1
            if structural_vote == 0:
                structural_vote = 1
        elif full_slope <= -slope_bar and mid_slope <= -mid_bar:
            long_raw -= _scale_factor_pts(24, factor_weights.get("structural_trend", 100))
            long_bear_factors += 1
            if structural_vote == 0:
                structural_vote = -1

    # Healthy investor accumulation RSI zone (non-overheated momentum)
    if rsi14 is not None:
        if Decimal("46") <= rsi14 <= Decimal("66") and long_raw > 0:
            long_raw += 12
            long_bull_factors += 1
        elif Decimal("34") <= rsi14 <= Decimal("54") and long_raw < 0:
            long_raw -= 12
            long_bear_factors += 1

    # Persistent macro/liquidity alignment for long-term thesis
    if is_crypto and stablecoin_net_flow_m is not None:
        if stablecoin_net_flow_m >= Decimal("200.00"):
            long_raw += _scale_factor_pts(14, factor_weights.get("stablecoin_flow", 100))
            long_bull_factors += 1
        elif stablecoin_net_flow_m <= Decimal("-200.00"):
            long_raw -= _scale_factor_pts(14, factor_weights.get("stablecoin_flow", 100))
            long_bear_factors += 1
    elif asset in ("XAU", "XAG", "EUR", "GBP"):
        if dxy_change_pct is not None and dxy_change_pct <= Decimal("-0.30"):
            long_raw += _scale_factor_pts(14, factor_weights.get("macro_dxy_yield", 100))
            long_bull_factors += 1
        elif dxy_change_pct is not None and dxy_change_pct >= Decimal("0.30"):
            long_raw -= _scale_factor_pts(14, factor_weights.get("macro_dxy_yield", 100))
            long_bear_factors += 1
        if asset in ("XAU", "XAG") and us10y_change_pct is not None:
            if us10y_change_pct <= Decimal("-1.00"):
                long_raw += 8
                long_bull_factors += 1
            elif us10y_change_pct >= Decimal("1.00"):
                long_raw -= 8
                long_bear_factors += 1
    elif asset == "USD" and dxy_change_pct is not None:
        if dxy_change_pct >= Decimal("0.30"):
            long_raw += _scale_factor_pts(16, factor_weights.get("macro_dxy_yield", 100))
            long_bull_factors += 1
        elif dxy_change_pct <= Decimal("-0.30"):
            long_raw -= _scale_factor_pts(16, factor_weights.get("macro_dxy_yield", 100))
            long_bear_factors += 1

    long_score = max(-100, min(100, long_raw))
    long_confirming = long_bull_factors if long_score > 0 else long_bear_factors if long_score < 0 else 0
    if long_score >= 46 and long_confirming >= 2:
        long_bias: BiasDirection = "bullish"
    elif long_score <= -46 and long_confirming >= 2:
        long_bias = "bearish"
    else:
        long_bias = "neutral"

    long_conf = min(92, 48 + (abs(long_score) * 44) // 100) if long_bias != "neutral" else 55

    with localcontext() as ctx:
        ctx.prec = 28
        lt_tgt_step = latest * (vol_unit * Decimal("4.2") / Decimal("100"))
        lt_inv_step = latest * (vol_unit * Decimal("2.4") / Decimal("100"))
        if long_bias == "bullish":
            lt_target: Decimal | None = (latest + lt_tgt_step).quantize(prec_q, rounding=ROUND_HALF_UP)
            lt_inval: Decimal | None = max(Decimal("0.0001"), (latest - lt_inv_step)).quantize(prec_q, rounding=ROUND_HALF_UP)
        elif long_bias == "bearish":
            lt_target = max(Decimal("0.0001"), (latest - lt_tgt_step)).quantize(prec_q, rounding=ROUND_HALF_UP)
            lt_inval = (latest + lt_inv_step).quantize(prec_q, rounding=ROUND_HALF_UP)
        else:
            lt_target = None
            lt_inval = None

    if is_crypto:
        if abs(long_score) >= 68:
            lt_eta_ar = "4 إلى 10 أيام تقريباً"
            lt_eta_en = "~4–10 days"
            lt_mat_h, lt_exp_h = 168, 336
        else:
            lt_eta_ar = "1 إلى 3 أسابيع تقريباً"
            lt_eta_en = "~1–3 weeks"
            lt_mat_h, lt_exp_h = 240, 504
    else:
        if abs(long_score) >= 68:
            lt_eta_ar = "5 إلى 14 يوماً تقريباً"
            lt_eta_en = "~5–14 days"
            lt_mat_h, lt_exp_h = 240, 504
        else:
            lt_eta_ar = "2 إلى 4 أسابيع تقريباً"
            lt_eta_en = "~2–4 weeks"
            lt_mat_h, lt_exp_h = 336, 672

    return {
        "structural_vote": structural_vote,
        "short_term": {
            "horizon": "short_term_scalp",
            "bias": short_bias,
            "score": short_score,
            "confirming_factors": short_confirming,
            "target_level": format(st_target, "f") if st_target is not None else None,
            "invalidation_level": format(st_inval, "f") if st_inval is not None else None,
            "eta_ar": st_eta_ar,
            "eta_en": st_eta_en,
            "maturity_hours": st_mat_h,
            "expiry_hours": st_exp_h,
        },
        "long_term": {
            "horizon": "long_term_invest",
            "bias": long_bias,
            "score": long_score,
            "confidence": long_conf,
            "confirming_factors": long_confirming,
            "target_level": format(lt_target, "f") if lt_target is not None else None,
            "invalidation_level": format(lt_inval, "f") if lt_inval is not None else None,
            "eta_ar": lt_eta_ar,
            "eta_en": lt_eta_en,
            "maturity_hours": lt_mat_h,
            "expiry_hours": lt_exp_h,
        },
    }


def _scale_factor_pts(raw_pts: int, weight: int) -> int:
    """Scale integer score contribution by learned factor weight (`50..150`, baseline `100`, ZERO floats)."""
    bounded_w = max(MIN_FACTOR_WEIGHT, min(MAX_FACTOR_WEIGHT, int(weight)))
    if raw_pts >= 0:
        return (raw_pts * bounded_w) // 100
    return -((-raw_pts * bounded_w) // 100)


def score_asset_quant_signal(
    *,
    asset: str,
    closes: list[Decimal],
    funding_rate_pct: Decimal | None = None,
    dxy_change_pct: Decimal | None = None,
    us10y_change_pct: Decimal | None = None,
    abstention_band: int | None = None,
    asset_caution_penalty: int = 0,
    factor_weights: dict[str, int] | None = None,
    stablecoin_net_flow_m: Decimal | None = None,
) -> dict[str, Any]:
    """5-Stage Strategic Quant Scorer (EMA10/20/50 + MACD + RSI + Funding + DXY + SWOT + Gap Guard).

    Applies learned integer `factor_weights` (`50..150`, default `100`) reinforced from prior
    VIP + hidden shadow training outcomes, Stage 3 Multi-Factor Confluence Gate (>= 2 factors),
    and Stage 5 Adaptive Selective Abstention (`[-effective_band, +effective_band]` -> `neutral`).
    """
    fw = dict(DEFAULT_FACTOR_WEIGHTS)
    if isinstance(factor_weights, dict):
        for fk, fv in factor_weights.items():
            if fk in fw:
                try:
                    fw[fk] = max(MIN_FACTOR_WEIGHT, min(MAX_FACTOR_WEIGHT, int(fv)))
                except Exception:
                    continue

    effective_band = (
        max(30, min(60, abstention_band + max(0, asset_caution_penalty)))
        if abstention_band is not None
        else max(30, min(60, ABSTENTION_BAND + max(0, asset_caution_penalty)))
    )
    empty_votes = {k: 0 for k in DEFAULT_FACTOR_WEIGHTS}
    if len(closes) < 20 or closes[-1] <= Decimal("0"):
        return {
            "asset": asset,
            "score": 0,
            "bias": "neutral",
            "confidence": 40,
            "latest_price": None,
            "confirming_factors": 0,
            "effective_band": effective_band,
            "factor_votes": empty_votes,
            "short_term": None,
            "long_term": None,
            "ema20": None,
            "ema50": None,
            "rsi14": None,
            "macd_hist": None,
            "efficiency_ratio": None,
            "strategic_plan": None,
        }

    latest = closes[-1]
    ema10 = compute_ema_decimal(closes, 10)
    ema20 = compute_ema_decimal(closes, 20)
    ema50 = compute_ema_decimal(closes, min(50, len(closes)))
    rsi14 = compute_rsi_decimal(closes, 14)
    _, _, macd_hist = compute_macd_decimal(closes)
    vol_pct = compute_close_volatility_pct(closes, 14)
    efficiency_ratio = compute_efficiency_ratio_decimal(closes, 14)

    is_crypto = asset in CRYPTO_QUANT_ASSETS
    score = 0
    bull_factors = 0
    bear_factors = 0
    factor_votes: dict[str, int] = dict(empty_votes)

    # 1. Multi-timeframe Trend Structure: EMA10 / EMA20 / EMA50 (max +/- 40 pts, weighted)
    if ema20 is not None and ema50 is not None and ema50 > Decimal("0"):
        with localcontext() as ctx:
            ctx.prec = 28
            spread_pct = ((ema20 - ema50) / ema50) * Decimal("100")
            gap_ema50_pct = ((latest - ema50) / ema50) * Decimal("100")
        ema_raw = 0
        if latest > ema20 and ema20 > ema50 and spread_pct >= Decimal("0.10"):
            pts = 38 if spread_pct >= Decimal("0.30") else 24
            if ema10 is not None and latest > ema10 and ema10 > ema20:
                pts = min(40, pts + 4)
            ema_raw = pts
            bull_factors += 1
            factor_votes["ema_trend"] = 1
        elif latest < ema20 and ema20 < ema50 and spread_pct <= Decimal("-0.10"):
            pts = 38 if spread_pct <= Decimal("-0.30") else 24
            if ema10 is not None and latest < ema10 and ema10 < ema20:
                pts = min(40, pts + 4)
            ema_raw = -pts
            bear_factors += 1
            factor_votes["ema_trend"] = -1
        elif latest > ema20 and gap_ema50_pct >= Decimal("0.25"):
            ema_raw = 10
            bull_factors += 1
            factor_votes["ema_trend"] = 1
        elif latest < ema20 and gap_ema50_pct <= Decimal("-0.25"):
            ema_raw = -10
            bear_factors += 1
            factor_votes["ema_trend"] = -1

        score += _scale_factor_pts(ema_raw, fw["ema_trend"])

        # Stage 2 Anti-Chasing Reality-vs-Target Gap Guard: cool stretched parabolic moves
        stretch_cap = Decimal("11.00") if is_crypto else Decimal("4.00")
        if gap_ema50_pct >= stretch_cap:
            score -= 14
        elif gap_ema50_pct <= -stretch_cap:
            score += 14

    # 2. RSI(14) + MACD(12,26,9) Momentum Confluence (weighted)
    if rsi14 is not None:
        rsi_raw = 0
        if Decimal("54") <= rsi14 <= Decimal("69"):
            rsi_raw = 20
            bull_factors += 1
            factor_votes["rsi_momentum"] = 1
        elif Decimal("31") <= rsi14 <= Decimal("46"):
            rsi_raw = -20
            bear_factors += 1
            factor_votes["rsi_momentum"] = -1
        elif rsi14 > Decimal("76"):
            rsi_raw = -15
            bear_factors += 1
            factor_votes["rsi_momentum"] = -1
        elif rsi14 < Decimal("24"):
            rsi_raw = 15
            bull_factors += 1
            factor_votes["rsi_momentum"] = 1
        score += _scale_factor_pts(rsi_raw, fw["rsi_momentum"])

    if macd_hist is not None and latest > Decimal("0"):
        with localcontext() as ctx:
            ctx.prec = 28
            macd_norm = abs(macd_hist) / latest
        if macd_norm >= Decimal("0.0005"):
            if macd_hist > Decimal("0"):
                score += _scale_factor_pts(8, fw["macd_slope"])
                bull_factors += 1
                factor_votes["macd_slope"] = 1
            elif macd_hist < Decimal("0"):
                score += _scale_factor_pts(-8, fw["macd_slope"])
                bear_factors += 1
                factor_votes["macd_slope"] = -1

    # 3. Crypto Derivatives Positioning & Stablecoin Liquidity Flow (weighted)
    if is_crypto and funding_rate_pct is not None:
        fund_raw = 0
        if funding_rate_pct >= Decimal("0.045"):
            fund_raw = -30
            bear_factors += 1
            factor_votes["derivatives_funding"] = -1
        elif funding_rate_pct <= Decimal("-0.015"):
            fund_raw = 30
            bull_factors += 1
            factor_votes["derivatives_funding"] = 1
        elif Decimal("0.005") <= funding_rate_pct <= Decimal("0.025"):
            fund_raw = 10
            bull_factors += 1
            factor_votes["derivatives_funding"] = 1
        score += _scale_factor_pts(fund_raw, fw["derivatives_funding"])

    if is_crypto and stablecoin_net_flow_m is not None:
        if stablecoin_net_flow_m >= Decimal("200.00"):
            score += _scale_factor_pts(10, fw["stablecoin_flow"])
            bull_factors += 1
            factor_votes["stablecoin_flow"] = 1
        elif stablecoin_net_flow_m <= Decimal("-200.00"):
            score += _scale_factor_pts(-10, fw["stablecoin_flow"])
            bear_factors += 1
            factor_votes["stablecoin_flow"] = -1

    # 4. Macro DXY & US10Y Driver for Gold, Silver, Euro, Pound, USD (weighted)
    macro_raw = 0
    if asset in ("XAU", "XAG", "EUR", "GBP"):
        if dxy_change_pct is not None:
            if dxy_change_pct <= Decimal("-0.30"):
                macro_raw += 22
                bull_factors += 1
            elif dxy_change_pct >= Decimal("0.30"):
                macro_raw -= 22
                bear_factors += 1
        if us10y_change_pct is not None and asset in ("XAU", "XAG"):
            if us10y_change_pct <= Decimal("-1.00"):
                macro_raw += 13
                bull_factors += 1
            elif us10y_change_pct >= Decimal("1.00"):
                macro_raw -= 13
                bear_factors += 1
    elif asset == "USD":
        if dxy_change_pct is not None:
            if dxy_change_pct >= Decimal("0.30"):
                macro_raw += 28
                bull_factors += 1
            elif dxy_change_pct <= Decimal("-0.30"):
                macro_raw -= 28
                bear_factors += 1

    if macro_raw != 0:
        score += _scale_factor_pts(macro_raw, fw["macro_dxy_yield"])
        factor_votes["macro_dxy_yield"] = 1 if macro_raw > 0 else -1

    # Stage 3 Choppy / Sideways Whipsaw Regime Dampeners (pure Decimal, ZERO floats)
    # Apply only when real bar-to-bar oscillation exists (vol_pct > 0), preserving pure funding/macro warnings on flat inputs.
    if (
        efficiency_ratio is not None
        and efficiency_ratio < Decimal("0.22")
        and vol_pct is not None
        and vol_pct > Decimal("0")
    ):
        # Sideways whipsaw market: compress directional conviction so weak noise stays neutral
        score = (score * 65) // 100

    chop_vol = Decimal("3.80") if is_crypto else Decimal("1.10")
    if (
        vol_pct is not None
        and vol_pct >= chop_vol
        and ema20 is not None
        and ema50 is not None
        and ema50 > Decimal("0")
    ):
        with localcontext() as ctx:
            ctx.prec = 28
            abs_spread = abs(((ema20 - ema50) / ema50) * Decimal("100"))
        if abs_spread < Decimal("0.25"):
            score = (score * 75) // 100

    score = max(-100, min(100, score))
    confirming = bull_factors if score > 0 else bear_factors if score < 0 else 0

    # Stage 3 Confluence + Selective Abstention Gate: require >= 2 confirming factors OR extreme score >= 55
    has_confluence = confirming >= 2 or abs(score) >= 55
    if score >= effective_band and has_confluence:
        bias: BiasDirection = "bullish"
    elif score <= -effective_band and has_confluence:
        bias = "bearish"
    else:
        bias = "neutral"

    confidence = min(92, 45 + (abs(score) * 45) // 100)
    if bias == "neutral":
        confidence = min(confidence, 60)

    strategic_plan = build_asset_strategic_assessment(
        asset=asset,
        latest=latest,
        ema10=ema10,
        ema20=ema20,
        ema50=ema50,
        rsi14=rsi14,
        macd_hist=macd_hist,
        volatility_pct=vol_pct,
        funding_rate_pct=funding_rate_pct,
        dxy_change_pct=dxy_change_pct,
        us10y_change_pct=us10y_change_pct,
        raw_score=score,
        confirming_factors=confirming,
        effective_abstention=effective_band,
    )

    dual_horizons = compute_dual_horizon_outlook(
        asset=asset,
        closes=closes,
        latest=latest,
        ema20=ema20,
        ema50=ema50,
        rsi14=rsi14,
        vol_pct=vol_pct,
        short_score=score,
        short_bias=bias,
        short_confirming=confirming,
        dxy_change_pct=dxy_change_pct,
        us10y_change_pct=us10y_change_pct,
        stablecoin_net_flow_m=stablecoin_net_flow_m,
        factor_weights=fw,
    )
    factor_votes["structural_trend"] = int(dual_horizons["structural_vote"])

    return {
        "asset": asset,
        "score": score,
        "bias": bias,
        "confidence": confidence,
        "latest_price": format(latest, "f"),
        "confirming_factors": confirming,
        "effective_band": effective_band,
        "factor_votes": factor_votes,
        "short_term": dual_horizons["short_term"],
        "long_term": dual_horizons["long_term"],
        "ema20": format(ema20, "f") if ema20 is not None else None,
        "ema50": format(ema50, "f") if ema50 is not None else None,
        "rsi14": format(rsi14, "f") if rsi14 is not None else None,
        "macd_hist": format(macd_hist, "f") if macd_hist is not None else None,
        "efficiency_ratio": format(efficiency_ratio, "f") if efficiency_ratio is not None else None,
        "strategic_plan": strategic_plan,
    }


async def _fetch_kucoin_4h_closes(client: httpx.AsyncClient, symbol: str) -> list[Decimal]:
    """Fetch last ~60 4-hour candle closes from KuCoin public market API (no API key)."""
    try:
        resp = await client.get(
            "https://api.kucoin.com/api/v1/market/candles",
            params={"type": "4hour", "symbol": f"{symbol}-USDT"},
            headers=_HTTP_HEADERS,
            timeout=8,
        )
        if resp.status_code != 200:
            return []
        raw = json.loads(resp.text)
        rows = raw.get("data") or []
        if not isinstance(rows, list) or len(rows) < 20:
            return []
        # KuCoin returns newest-first: [time, open, close, high, low, volume, turnover]
        ordered = list(reversed(rows[:65]))
        closes: list[Decimal] = []
        for row in ordered:
            if isinstance(row, list) and len(row) >= 3:
                closes.append(parse_strict_decimal(str(row[2]), field_name=f"kucoin.{symbol}.close"))
        if len(closes) >= 20:
            return closes
    except Exception as exc:
        log.warning("backend.agents.quant_macro_signals._fetch_kucoin_4h_closes failed: %s", exc)
    # Fallback to Yahoo Finance daily crypto candles if KuCoin is geo/IP throttled
    yahoo_closes, _ = await _fetch_yahoo_daily_closes(client, f"{symbol}-USD")
    return yahoo_closes


async def _fetch_okx_funding_pct(client: httpx.AsyncClient, symbol: str) -> Decimal | None:
    """Fetch live 8h perpetual funding rate (%) from OKX public API (fallback: None)."""
    try:
        resp = await client.get(
            "https://www.okx.com/api/v5/public/funding-rate",
            params={"instId": f"{symbol}-USDT-SWAP"},
            headers=_HTTP_HEADERS,
            timeout=7,
        )
        if resp.status_code != 200:
            return None
        data = json.loads(resp.text).get("data") or []
        if not data:
            return None
        rate_raw = str(data[0].get("fundingRate", "")).strip()
        if not rate_raw:
            return None
        with localcontext() as ctx:
            ctx.prec = 28
            pct = Decimal(rate_raw) * Decimal("100")
            return pct.quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
    except Exception:
        return None


async def _fetch_yahoo_daily_closes(
    client: httpx.AsyncClient, ticker: str
) -> tuple[list[Decimal], Decimal | None]:
    """Fetch 3-month daily closes and latest 24h % move from Yahoo Finance public chart API."""
    try:
        resp = await client.get(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
            params={"range": "3mo", "interval": "1d"},
            headers=_HTTP_HEADERS,
            timeout=8,
        )
        if resp.status_code != 200:
            return [], None
        payload = json.loads(resp.text)
        result = (payload.get("chart", {}).get("result") or [None])[0]
        if not isinstance(result, dict):
            return [], None
        raw_closes = (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
        closes: list[Decimal] = []
        for val in raw_closes:
            if val is not None:
                dec = parse_strict_decimal(str(val), field_name=f"yahoo.{ticker}.close")
                closes.append(dec)
        if len(closes) < 2:
            return closes, None
        with localcontext() as ctx:
            ctx.prec = 28
            chg = ((closes[-1] - closes[-2]) / closes[-2]) * Decimal("100")
            chg_q = chg.quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        return closes[-65:], chg_q
    except Exception:
        return [], None


async def collect_quant_macro_signals(
    client: httpx.AsyncClient,
    *,
    settings: Settings | None = None,
    evolution_profile: dict[str, Any] | None = None,
    stablecoin_net_flow_m: Decimal | None = None,
) -> AgentReport:
    """Agent 8 collector: combines technical EMA/RSI/MACD, crypto funding & DXY/US10Y across 11 most-traded assets."""
    try:
        (
            btc_closes,
            eth_closes,
            sol_closes,
            xrp_closes,
            bnb_closes,
            doge_closes,
            btc_funding,
            eth_funding,
            sol_funding,
            xrp_funding,
            bnb_funding,
            doge_funding,
            xau_res,
            xag_res,
            eur_res,
            gbp_res,
            dxy_res,
            us10y_res,
        ) = await asyncio.gather(
            _fetch_kucoin_4h_closes(client, "BTC"),
            _fetch_kucoin_4h_closes(client, "ETH"),
            _fetch_kucoin_4h_closes(client, "SOL"),
            _fetch_kucoin_4h_closes(client, "XRP"),
            _fetch_kucoin_4h_closes(client, "BNB"),
            _fetch_kucoin_4h_closes(client, "DOGE"),
            _fetch_okx_funding_pct(client, "BTC"),
            _fetch_okx_funding_pct(client, "ETH"),
            _fetch_okx_funding_pct(client, "SOL"),
            _fetch_okx_funding_pct(client, "XRP"),
            _fetch_okx_funding_pct(client, "BNB"),
            _fetch_okx_funding_pct(client, "DOGE"),
            _fetch_yahoo_daily_closes(client, "GC=F"),
            _fetch_yahoo_daily_closes(client, "SI=F"),
            _fetch_yahoo_daily_closes(client, "EURUSD=X"),
            _fetch_yahoo_daily_closes(client, "GBPUSD=X"),
            _fetch_yahoo_daily_closes(client, "DX-Y.NYB"),
            _fetch_yahoo_daily_closes(client, "^TNX"),
        )
    except Exception as exc:
        return AgentReport(
            agent_id="agent_8_quant_macro",
            tier="hard_truth",
            timestamp=utc_now_iso(),
            healthy=False,
            signal_direction="neutral",
            confidence=0,
            headline="Quant & Macro collector failed to reach market endpoints.",
            error=type(exc).__name__,
        )

    dxy_closes, dxy_chg = dxy_res
    _, us10y_chg = us10y_res
    xau_closes, _ = xau_res
    xag_closes, _ = xag_res
    eur_closes, _ = eur_res
    gbp_closes, _ = gbp_res

    # Stage 5 Closed-Loop Self-Evolution: apply calibrated abstention band, penalties & learned factor weights
    if evolution_profile is not None:
        evo = evolution_profile
    elif settings is not None:
        evo = await load_evolution_profile(settings, client=client)
    else:
        evo = load_local_evolution_profile()
    evo_band = int(evo.get("abstention_band", ABSTENTION_BAND))
    evo_penalties = evo.get("asset_penalties", {}) if isinstance(evo.get("asset_penalties"), dict) else {}
    evo_factor_weights = (
        evo.get("factor_weights", dict(DEFAULT_FACTOR_WEIGHTS))
        if isinstance(evo.get("factor_weights"), dict)
        else dict(DEFAULT_FACTOR_WEIGHTS)
    )
    evo_cat_weights = (
        evo.get("category_factor_weights")
        if isinstance(evo.get("category_factor_weights"), dict)
        else {}
    )

    def _weights_for(asset_sym: str) -> dict[str, int]:
        cat_w = evo_cat_weights.get(asset_weight_category(asset_sym))
        return cat_w if isinstance(cat_w, dict) else evo_factor_weights

    asset_scores: dict[str, dict[str, Any]] = {
        "USD": score_asset_quant_signal(
            asset="USD", closes=dxy_closes, dxy_change_pct=dxy_chg,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("USD", 0)),
            factor_weights=_weights_for("USD"),
        ),
        "EUR": score_asset_quant_signal(
            asset="EUR", closes=eur_closes, dxy_change_pct=dxy_chg,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("EUR", 0)),
            factor_weights=_weights_for("EUR"),
        ),
        "GBP": score_asset_quant_signal(
            asset="GBP", closes=gbp_closes, dxy_change_pct=dxy_chg,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("GBP", 0)),
            factor_weights=_weights_for("GBP"),
        ),
        "XAU": score_asset_quant_signal(
            asset="XAU", closes=xau_closes, dxy_change_pct=dxy_chg, us10y_change_pct=us10y_chg,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("XAU", 0)),
            factor_weights=_weights_for("XAU"),
        ),
        "XAG": score_asset_quant_signal(
            asset="XAG", closes=xag_closes, dxy_change_pct=dxy_chg, us10y_change_pct=us10y_chg,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("XAG", 0)),
            factor_weights=_weights_for("XAG"),
        ),
        "BTC": score_asset_quant_signal(
            asset="BTC", closes=btc_closes, funding_rate_pct=btc_funding,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("BTC", 0)),
            factor_weights=_weights_for("BTC"), stablecoin_net_flow_m=stablecoin_net_flow_m,
        ),
        "ETH": score_asset_quant_signal(
            asset="ETH", closes=eth_closes, funding_rate_pct=eth_funding,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("ETH", 0)),
            factor_weights=_weights_for("ETH"), stablecoin_net_flow_m=stablecoin_net_flow_m,
        ),
        "SOL": score_asset_quant_signal(
            asset="SOL", closes=sol_closes, funding_rate_pct=sol_funding,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("SOL", 0)),
            factor_weights=_weights_for("SOL"), stablecoin_net_flow_m=stablecoin_net_flow_m,
        ),
        "XRP": score_asset_quant_signal(
            asset="XRP", closes=xrp_closes, funding_rate_pct=xrp_funding,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("XRP", 0)),
            factor_weights=_weights_for("XRP"), stablecoin_net_flow_m=stablecoin_net_flow_m,
        ),
        "BNB": score_asset_quant_signal(
            asset="BNB", closes=bnb_closes, funding_rate_pct=bnb_funding,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("BNB", 0)),
            factor_weights=_weights_for("BNB"), stablecoin_net_flow_m=stablecoin_net_flow_m,
        ),
        "DOGE": score_asset_quant_signal(
            asset="DOGE", closes=doge_closes, funding_rate_pct=doge_funding,
            abstention_band=evo_band, asset_caution_penalty=int(evo_penalties.get("DOGE", 0)),
            factor_weights=_weights_for("DOGE"), stablecoin_net_flow_m=stablecoin_net_flow_m,
        ),
    }

    active_assets = [a for a in CANONICAL_BIAS_ASSETS if asset_scores[a]["ema20"] is not None]
    active_extended = [a for a in EXTENDED_QUANT_ASSETS if asset_scores[a]["ema20"] is not None]
    if not active_assets:
        return AgentReport(
            agent_id="agent_8_quant_macro",
            tier="hard_truth",
            timestamp=utc_now_iso(),
            healthy=False,
            signal_direction="neutral",
            confidence=0,
            headline="Quant & Macro candles unavailable across upstream venues.",
            error="empty_candles",
        )

    flags: list[str] = ["QUANT_ENSEMBLE_ACTIVE"]
    if btc_funding is not None and btc_funding >= Decimal("0.045"):
        flags.append("CRYPTO_FUNDING_OVERHEATED")
    elif btc_funding is not None and btc_funding <= Decimal("-0.015"):
        flags.append("CRYPTO_SHORT_SQUEEZE_SETUP")
    if dxy_chg is not None and dxy_chg >= Decimal("0.50"):
        flags.append("USD_DXY_BREAKOUT")
    elif dxy_chg is not None and dxy_chg <= Decimal("-0.50"):
        flags.append("USD_DXY_PULLBACK")

    directional = [
        f"{sym}:{asset_scores[sym]['bias']}({asset_scores[sym]['score']:+d})"
        for sym in ("XAU", "XAG", "EUR", "BTC", "ETH", "SOL", "XRP", "BNB")
        if asset_scores[sym]["bias"] != "neutral"
    ]
    headline = (
        f"Quant Ensemble ({len(active_extended)}/{len(EXTENDED_QUANT_ASSETS)} assets): "
        + (", ".join(directional[:5]) if directional else "Range-bound neutral regime (selective abstention)")
    )[:300]

    # Determine aggregate direction & confidence
    max_abs = max(abs(int(asset_scores[sym]["score"])) for sym in active_assets)
    if asset_scores["BTC"]["bias"] == "bearish" and asset_scores["XAU"]["bias"] == "bullish":
        overall_dir = "risk_off"
    elif asset_scores["BTC"]["bias"] == "bullish" or asset_scores["XAU"]["bias"] == "bullish":
        overall_dir = "bullish"
    elif asset_scores["BTC"]["bias"] == "bearish" or asset_scores["EUR"]["bias"] == "bearish":
        overall_dir = "bearish"
    else:
        overall_dir = "neutral"

    confidence = min(90, 50 + (max_abs * 40) // 100)

    extended_payload: dict[str, dict[str, Any]] = {}
    for sym in EXTENDED_QUANT_ASSETS:
        row = asset_scores[sym]
        plan = row.get("strategic_plan") or {}
        extended_payload[sym] = {
            "bias": row["bias"],
            "score": int(row["score"]),
            "confidence": int(row["confidence"]),
            "latest_price": row.get("latest_price"),
            "confirming_factors": int(row.get("confirming_factors", 0)),
            "effective_band": int(row.get("effective_band", evo_band)),
            "factor_votes": row.get("factor_votes", {}),
            "short_term": row.get("short_term"),
            "long_term": row.get("long_term"),
            "rsi14": row.get("rsi14"),
            "regime": plan.get("stage_1_regime", "unknown"),
            "target_level": plan.get("target_level"),
            "invalidation_level": plan.get("invalidation_level"),
            "volatility_pct": plan.get("volatility_pct"),
            "swot_strength_ar": (plan.get("swot") or {}).get("strength_ar"),
            "swot_strength_en": (plan.get("swot") or {}).get("strength_en"),
            "swot_threat_ar": (plan.get("swot") or {}).get("threat_ar"),
            "swot_threat_en": (plan.get("swot") or {}).get("threat_en"),
        }

    metrics: dict[str, str] = {
        "quant_biases_json": json.dumps(
            {sym: asset_scores[sym]["bias"] for sym in CANONICAL_BIAS_ASSETS},
            ensure_ascii=False,
        ),
        "quant_scores_json": json.dumps(
            {sym: int(asset_scores[sym]["score"]) for sym in CANONICAL_BIAS_ASSETS},
            ensure_ascii=False,
        ),
        "strategic_regimes_json": json.dumps(
            {
                sym: (asset_scores[sym].get("strategic_plan") or {}).get("stage_1_regime", "unknown")
                for sym in CANONICAL_BIAS_ASSETS
            },
            ensure_ascii=False,
        ),
        "extended_quant_json": json.dumps(extended_payload, ensure_ascii=False),
        "factor_weights_json": json.dumps(evo_factor_weights, ensure_ascii=False),
        "adaptive_abstention_band": str(evo_band),
        "active_quant_assets": str(len(active_extended)),
    }
    if dxy_chg is not None:
        metrics["dxy_24h_pct"] = format(dxy_chg, "f")
    if us10y_chg is not None:
        metrics["us10y_24h_pct"] = format(us10y_chg, "f")
    if btc_funding is not None:
        metrics["btc_funding_8h_pct"] = format(btc_funding, "f")
    for sym in ("XAU", "XAG", "EUR", "BTC"):
        if asset_scores[sym]["rsi14"] is not None:
            metrics[f"rsi14_{sym.lower()}"] = str(asset_scores[sym]["rsi14"])

    return AgentReport(
        agent_id="agent_8_quant_macro",
        tier="hard_truth",
        timestamp=utc_now_iso(),
        healthy=True,
        signal_direction=overall_dir,  # type: ignore[arg-type]
        confidence=confidence,
        headline=headline,
        evidence_urls=[
            "https://api.kucoin.com/api/v1/market/candles",
            "https://www.okx.com/api/v5/public/funding-rate",
            "https://query1.finance.yahoo.com/v8/finance/chart/GC=F",
        ],
        metrics=metrics,
        flags=flags,
    )
