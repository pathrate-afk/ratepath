#!/usr/bin/env python3
"""Walk-Forward Backtest of RatePath's Production VIP Quant Signal Path (Pure Decimal, ZERO floats).

Replays the exact production pipeline without modifying production code:
  1. `backend.agents.quant_macro_signals.score_asset_quant_signal` (window W=65)
  2. `backend.agents.forecast_tracker.select_forecast_candidates` & imported `VIP_*`/`SHADOW_*`/`FORECAST_*` rules
  3. `backend.agents.forecast_tracker._anchor_horizon_levels` & `FORECAST_ASSET_SPECS`
  4. `engines.quant_skills.quant_engine.get_instrument_spec` & `round_trip_cost_per_unit`

Usage:
  python scripts/backtest_vip_scorer.py --fetch --data-dir <dir>
  python scripts/backtest_vip_scorer.py --data-dir <dir> --out <dir>
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Literal, Sequence

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from backend.agents.contracts import AgentReport, OrchestratorDecision, StrategistBrief
from backend.agents.forecast_tracker import (
    FORECAST_ASSET_SPECS,
    FORECAST_EXPIRY_HOURS,
    FORECAST_MATURITY_HOURS,
    LONG_TERM_DEFAULT_EXPIRY_HOURS,
    LONG_TERM_DEFAULT_MATURITY_HOURS,
    LONG_TERM_SHADOW_MIN_ABS_SCORE,
    LONG_TERM_VIP_MIN_ABS_SCORE,
    LONG_TERM_WEAK_MIN_ABS_SCORE,
    SHADOW_CONFLUENCE_MIN_ABS_SCORE,
    SHADOW_MIN_ABS_SCORE,
    VIP_COOLDOWN_SECONDS,
    VIP_LONG_COOLDOWN_SECONDS,
    VIP_MIN_ABS_SCORE,
    VIP_MIN_CONFIDENCE,
    VIP_MIN_ORCHESTRATOR_CONVICTION,
    VIP_WEAK_ASSET_MIN_ABS_SCORE,
    ForecastAssetSpec,
    ForecastHorizon,
    _anchor_horizon_levels,
    select_forecast_candidates,
)
from backend.agents.quant_macro_signals import (
    ABSTENTION_BAND,
    CRYPTO_QUANT_ASSETS,
    EXTENDED_QUANT_ASSETS,
    score_asset_quant_signal,
)
from engines.quant_skills.quant_engine import get_instrument_spec, round_trip_cost_per_unit

PRODUCTION_WINDOW_SIZE: int = 65  # quant_macro_signals.py:678 (KuCoin 4h) and :746 (Yahoo 1d)
TWO_YEARS_SECONDS: int = 730 * 86400
FOUR_HOURS_SECONDS: int = 4 * 3600
RANDOM_BASELINE_ITERATIONS: int = 1000
RANDOM_BASELINE_SEED: int = 42

WILSON_Z_95: Decimal = Decimal("1.96")
QUANT_2DP: Decimal = Decimal("0.01")
QUANT_4DP: Decimal = Decimal("0.0001")
ZERO: Decimal = Decimal("0")
ONE: Decimal = Decimal("1")
HUNDRED: Decimal = Decimal("100")
BPS_DIVISOR: Decimal = Decimal("10000")

# Pre-declared eligibility thresholds (Phase 02 Section 5.5 — FIXED)
ELIG_MIN_N: int = 30
ELIG_MIN_EXPECTANCY_R: Decimal = Decimal("0.10")
ELIG_MIN_RANDOM_PERCENTILE: Decimal = Decimal("95")

# Instrument cost mapping for assets covered by engines.quant_skills.quant_engine
QUANT_ENGINE_COST_MAP: dict[str, str] = {
    "BTC": "BTCUSDT",
    "XAU": "XAUUSD",
    "XAG": "XAGUSD",
    "EUR": "EURUSD",
}

# Declared default round-trip costs (bps) for assets outside QUANT_ENGINE_COST_MAP
DEFAULT_COST_BPS: dict[str, Decimal] = {
    "ETH": Decimal("12"),
    "SOL": Decimal("12"),
    "XRP": Decimal("12"),
    "BNB": Decimal("12"),
    "DOGE": Decimal("12"),
    "GBP": Decimal("4"),
    "USD": Decimal("4"),
}

YAHOO_TICKERS: dict[str, str] = {
    "XAU": "GC=F",
    "XAG": "SI=F",
    "EUR": "EURUSD=X",
    "GBP": "GBPUSD=X",
    "USD": "DX-Y.NYB",
    "US10Y": "^TNX",
}

FUNDING_B_ASSETS: tuple[str, ...] = ("BTC", "ETH", "SOL")

_FETCH_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) RatePathBacktest/2.0",
}

EvalMode = Literal["close_based", "high_low_conservative"]
TrackName = Literal["standalone", "macro_aligned_upper_bound"]
VersionName = Literal["A", "B"]

# Explicit reference tuple keeping all imported production threshold constants active/inspectable
IMPORTED_PRODUCTION_CONSTANTS: dict[str, int] = {
    "ABSTENTION_BAND": ABSTENTION_BAND,
    "VIP_COOLDOWN_SECONDS": VIP_COOLDOWN_SECONDS,
    "VIP_LONG_COOLDOWN_SECONDS": VIP_LONG_COOLDOWN_SECONDS,
    "VIP_MIN_ABS_SCORE": VIP_MIN_ABS_SCORE,
    "VIP_WEAK_ASSET_MIN_ABS_SCORE": VIP_WEAK_ASSET_MIN_ABS_SCORE,
    "VIP_MIN_CONFIDENCE": VIP_MIN_CONFIDENCE,
    "VIP_MIN_ORCHESTRATOR_CONVICTION": VIP_MIN_ORCHESTRATOR_CONVICTION,
    "SHADOW_MIN_ABS_SCORE": SHADOW_MIN_ABS_SCORE,
    "SHADOW_CONFLUENCE_MIN_ABS_SCORE": SHADOW_CONFLUENCE_MIN_ABS_SCORE,
    "FORECAST_MATURITY_HOURS": FORECAST_MATURITY_HOURS,
    "FORECAST_EXPIRY_HOURS": FORECAST_EXPIRY_HOURS,
    "LONG_TERM_DEFAULT_MATURITY_HOURS": LONG_TERM_DEFAULT_MATURITY_HOURS,
    "LONG_TERM_DEFAULT_EXPIRY_HOURS": LONG_TERM_DEFAULT_EXPIRY_HOURS,
    "LONG_TERM_VIP_MIN_ABS_SCORE": LONG_TERM_VIP_MIN_ABS_SCORE,
    "LONG_TERM_WEAK_MIN_ABS_SCORE": LONG_TERM_WEAK_MIN_ABS_SCORE,
    "LONG_TERM_SHADOW_MIN_ABS_SCORE": LONG_TERM_SHADOW_MIN_ABS_SCORE,
}


@dataclass(frozen=True)
class OHLCBar:
    ts: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True)
class SignalEvent:
    asset: str
    horizon: ForecastHorizon
    track: TrackName
    version: VersionName
    bar_index: int
    ts: int
    direction: Literal["bullish", "bearish"]
    entry: Decimal
    target: Decimal
    invalidation: Decimal
    volatility_pct: str | None
    score: int
    confidence: int
    confirming_factors: int
    expiry_hours: int


@dataclass(frozen=True)
class TradeOutcome:
    signal: SignalEvent
    eval_mode: EvalMode
    outcome: Literal["hit", "miss", "expired"]
    r_gross: Decimal
    cost: Decimal
    risk_r: Decimal
    r_net: Decimal
    rr_net: Decimal
    exit_ts: int
    exit_price: Decimal


def q4(val: Decimal) -> Decimal:
    return val.quantize(QUANT_4DP, rounding=ROUND_HALF_UP)


def fmt4(val: Decimal | None) -> str:
    if val is None:
        return "N/A"
    return format(q4(val), "f")


def utc_date_str(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_iso_str(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def round_trip_cost_for_asset(asset: str, entry: Decimal) -> Decimal:
    """Compute per-unit round-trip cost strictly in Decimal using quant_engine or declared defaults."""
    sym = asset.upper()
    if sym in QUANT_ENGINE_COST_MAP:
        spec = get_instrument_spec(QUANT_ENGINE_COST_MAP[sym])
        return round_trip_cost_per_unit(spec, entry)
    bps = DEFAULT_COST_BPS.get(sym, Decimal("12"))
    with localcontext() as ctx:
        ctx.prec = 28
        return ((entry * bps) / BPS_DIVISOR).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)


def wilson_lower_bound_95(hits: int, n: int, z: Decimal = WILSON_Z_95) -> Decimal:
    """Compute Wilson 95% lower confidence bound strictly in Decimal (ZERO floats)."""
    if n <= 0 or hits <= 0:
        return ZERO.quantize(QUANT_4DP)
    with localcontext() as ctx:
        ctx.prec = 28
        n_dec = Decimal(n)
        p = Decimal(hits) / n_dec
        z2 = z * z
        denom = ONE + (z2 / n_dec)
        center = p + (z2 / (Decimal("2") * n_dec))
        radicand = (p * (ONE - p)) / n_dec + (z2 / (Decimal("4") * n_dec * n_dec))
        margin = z * radicand.sqrt()
        lower = (center - margin) / denom
        if lower < ZERO:
            lower = ZERO
        if lower > ONE:
            lower = ONE
        return lower.quantize(QUANT_4DP, rounding=ROUND_HALF_UP)


def compute_median_decimal(values: Sequence[Decimal]) -> Decimal:
    if not values:
        return ZERO.quantize(QUANT_4DP)
    ordered = sorted(values)
    mid = len(ordered) // 2
    with localcontext() as ctx:
        ctx.prec = 28
        if len(ordered) % 2 == 1:
            return ordered[mid].quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        return ((ordered[mid - 1] + ordered[mid]) / Decimal("2")).quantize(
            QUANT_4DP, rounding=ROUND_HALF_UP
        )


def evaluate_trade_outcome(
    *,
    asset: str,
    direction: Literal["bullish", "bearish"],
    entry: Decimal,
    target: Decimal,
    invalidation: Decimal,
    future_bars: Sequence[OHLCBar],
    expiry_ts: int,
    eval_mode: EvalMode,
    cost: Decimal | None = None,
) -> tuple[Literal["hit", "miss", "expired"], Decimal, Decimal, Decimal, Decimal, Decimal, int, Decimal] | None:
    """Grade one trade strictly in Decimal (`close_based` or `high_low_conservative`).

    Returns `(outcome, r_gross, cost_val, risk_r, r_net, rr_net, exit_ts, exit_price)` or `None`.
    """
    window_bars = [b for b in future_bars if b.ts <= expiry_ts]
    if not window_bars:
        # Weekend/holiday closure on daily series: grade on first available session reopen bar
        if not future_bars:
            return None
        window_bars = [future_bars[0]]

    with localcontext() as ctx:
        ctx.prec = 28
        risk_r = abs(entry - invalidation)
        if risk_r <= ZERO:
            return None
        cost_val = cost if cost is not None else round_trip_cost_for_asset(asset, entry)
        reward_gross = abs(target - entry)

        outcome: Literal["hit", "miss", "expired"] = "expired"
        exit_ts = window_bars[-1].ts
        exit_price = window_bars[-1].close

        for bar in window_bars:
            if eval_mode == "close_based":
                if direction == "bullish":
                    if bar.close <= invalidation:
                        outcome, exit_ts, exit_price = "miss", bar.ts, bar.close
                        break
                    if bar.close >= target:
                        outcome, exit_ts, exit_price = "hit", bar.ts, bar.close
                        break
                else:
                    if bar.close >= invalidation:
                        outcome, exit_ts, exit_price = "miss", bar.ts, bar.close
                        break
                    if bar.close <= target:
                        outcome, exit_ts, exit_price = "hit", bar.ts, bar.close
                        break
            else:
                # high_low_conservative: if both target and invalidation are touched on the same bar -> miss
                if direction == "bullish":
                    touched_inv = bar.low <= invalidation
                    touched_tgt = bar.high >= target
                else:
                    touched_inv = bar.high >= invalidation
                    touched_tgt = bar.low <= target

                if touched_inv:
                    outcome, exit_ts, exit_price = "miss", bar.ts, invalidation
                    break
                if touched_tgt:
                    outcome, exit_ts, exit_price = "hit", bar.ts, target
                    break

        if outcome == "hit":
            r_gross = reward_gross / risk_r
        elif outcome == "miss":
            r_gross = Decimal("-1")
        else:
            dir_sign = ONE if direction == "bullish" else Decimal("-1")
            r_gross = (dir_sign * (exit_price - entry)) / risk_r

        r_net = r_gross - (cost_val / risk_r)
        rr_net = (reward_gross - cost_val) / (risk_r + cost_val)
        return outcome, r_gross, cost_val, risk_r, r_net, rr_net, exit_ts, exit_price


def _build_dummy_decision(conviction_score: int) -> OrchestratorDecision:
    """Build deterministic OrchestratorDecision to invoke production `select_forecast_candidates`."""
    brief = StrategistBrief(
        event_en="Historical replay baseline context",
        event_ar="سياق إعادة التشغيل التاريخي المرجعي",
        money_flow_en="Deterministic historical walk-forward replay",
        money_flow_ar="إعادة تشغيل تاريخية حتمية بدون نظر للمستقبل",
        verdict_en="Neutral historical replay container",
        verdict_ar="حاوية تقييم تاريخي محايدة",
        matched_twin_key="hist-2008-gfc-lehman-liquidity",
        stage="consolidation",
        priced_in_active=False,
        assets_bias_24h={
            "USD": "neutral",
            "EUR": "neutral",
            "GBP": "neutral",
            "XAU": "neutral",
            "BTC": "neutral",
            "ETH": "neutral",
            "SOL": "neutral",
        },
        raw_conviction=conviction_score,
        provider_used="historical_replay",
    )
    return OrchestratorDecision(
        timestamp="2026-01-01T00:00:00Z",
        publish_allowed=True,
        auditor_approved=True,
        conviction_score=conviction_score,
        retail_trap_flagged=False,
        corrupt_price_rejected=False,
        content_hash="replay0000000001",
        rejection_reason=None,
        brief=brief,
        agent_reports=[],
    )


def evaluate_bar_vip_candidates(
    *,
    asset: str,
    window_closes: list[Decimal],
    dxy_change_pct: Decimal | None = None,
    us10y_change_pct: Decimal | None = None,
    funding_rate_pct: Decimal | None = None,
    stablecoin_net_flow_m: Decimal | None = None,
    track: TrackName = "standalone",
) -> list[dict[str, Any]]:
    """Run exact production `score_asset_quant_signal` -> `select_forecast_candidates` on ONE bar window.

    Uses ONLY `window_closes` (strictly causal) and passes through the production selector unchanged.
    """
    row = score_asset_quant_signal(
        asset=asset,
        closes=window_closes,
        funding_rate_pct=funding_rate_pct,
        dxy_change_pct=dxy_change_pct,
        us10y_change_pct=us10y_change_pct,
        stablecoin_net_flow_m=stablecoin_net_flow_m,
    )
    plan = row.get("strategic_plan") or {}
    ext_entry = {
        "bias": row["bias"],
        "score": int(row["score"]),
        "confidence": int(row["confidence"]),
        "latest_price": row.get("latest_price"),
        "confirming_factors": int(row.get("confirming_factors", 0)),
        "effective_band": int(row.get("effective_band", ABSTENTION_BAND)),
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
    report = AgentReport(
        agent_id="agent_8_quant_macro",
        tier="hard_truth",
        timestamp="2026-01-01T00:00:00Z",
        healthy=True,
        signal_direction="neutral",
        confidence=int(row["confidence"]),
        headline=f"Historical replay bar for {asset}",
        metrics={"extended_quant_json": json.dumps({asset: ext_entry}, ensure_ascii=False)},
    )
    conviction = VIP_MIN_ORCHESTRATOR_CONVICTION if track == "macro_aligned_upper_bound" else 0
    decision = _build_dummy_decision(conviction)
    live_prices = {asset: window_closes[-1]} if window_closes else {}
    vip_candidates, _ = select_forecast_candidates(
        [report],
        decision,
        evolution_profile={},
        live_prices=live_prices,
    )
    return vip_candidates


def align_daily_macro_change(
    target_ts: int,
    macro_bars: Sequence[OHLCBar],
) -> Decimal | None:
    """Strictly causal alignment of daily macro (DXY/US10Y) 1-day % change up to `target_ts` date.

    Matches `quant_macro_signals.py:744-745`: `((closes[k] - closes[k-1]) / closes[k-1]) * 100` (2dp).
    Uses previous trading day if target date has no trading bar (weekends/holidays).
    """
    if len(macro_bars) < 2:
        return None
    target_date = utc_date_str(target_ts)
    idx = -1
    for i, bar in enumerate(macro_bars):
        if utc_date_str(bar.ts) <= target_date:
            idx = i
        else:
            break
    if idx < 1:
        return None
    prev_c = macro_bars[idx - 1].close
    curr_c = macro_bars[idx].close
    if prev_c <= ZERO:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        chg = ((curr_c - prev_c) / prev_c) * HUNDRED
        return chg.quantize(QUANT_2DP, rounding=ROUND_HALF_UP)


def align_funding_rate(
    target_ts: int,
    funding_points: Sequence[tuple[int, Decimal]],
    max_age_seconds: int = 16 * 3600,
) -> Decimal | None:
    """Strictly causal alignment: latest funding rate with `ts <= target_ts` within `max_age_seconds`."""
    if not funding_points:
        return None
    lo, hi = 0, len(funding_points) - 1
    best = -1
    while lo <= hi:
        mid = (lo + hi) // 2
        if funding_points[mid][0] <= target_ts:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    if best < 0:
        return None
    pts_ts, rate_pct = funding_points[best]
    if target_ts - pts_ts > max_age_seconds:
        return None
    return rate_pct


def generate_walk_forward_signals(
    *,
    asset: str,
    bars: Sequence[OHLCBar],
    dxy_bars: Sequence[OHLCBar] = (),
    us10y_bars: Sequence[OHLCBar] = (),
    funding_points: Sequence[tuple[int, Decimal]] = (),
    version: VersionName = "A",
    track: TrackName = "standalone",
    window_size: int = PRODUCTION_WINDOW_SIZE,
) -> dict[ForecastHorizon, list[SignalEvent]]:
    """Walk-forward signal generation over `bars` with zero look-ahead and production cooldowns."""
    spec: ForecastAssetSpec = FORECAST_ASSET_SPECS[asset]
    is_crypto = asset in CRYPTO_QUANT_ASSETS
    signals_by_horizon: dict[ForecastHorizon, list[SignalEvent]] = {
        "short_term_scalp": [],
        "long_term_invest": [],
    }
    last_signal_ts: dict[ForecastHorizon, int | None] = {
        "short_term_scalp": None,
        "long_term_invest": None,
    }
    cooldowns: dict[ForecastHorizon, int] = {
        "short_term_scalp": VIP_COOLDOWN_SECONDS,
        "long_term_invest": VIP_LONG_COOLDOWN_SECONDS,
    }

    if len(bars) < window_size:
        return signals_by_horizon

    closes = [b.close for b in bars]
    last_bar_ts = bars[-1].ts

    for t in range(window_size - 1, len(bars)):
        bar = bars[t]
        window_closes = closes[t - window_size + 1 : t + 1]

        dxy_chg: Decimal | None = None
        us10y_chg: Decimal | None = None
        funding_pct: Decimal | None = None

        if asset in ("USD", "EUR", "GBP"):
            dxy_chg = align_daily_macro_change(bar.ts, dxy_bars)
        elif asset in ("XAU", "XAG"):
            dxy_chg = align_daily_macro_change(bar.ts, dxy_bars)
            us10y_chg = align_daily_macro_change(bar.ts, us10y_bars)
        elif is_crypto and version == "B":
            funding_pct = align_funding_rate(bar.ts, funding_points)

        candidates = evaluate_bar_vip_candidates(
            asset=asset,
            window_closes=window_closes,
            dxy_change_pct=dxy_chg,
            us10y_change_pct=us10y_chg,
            funding_rate_pct=funding_pct,
            stablecoin_net_flow_m=None,
            track=track,
        )
        for cand in candidates:
            horizon: ForecastHorizon = (
                "long_term_invest"
                if cand.get("horizon") == "long_term_invest"
                else "short_term_scalp"
            )
            expiry_hours = int(
                cand.get("expiry_hours")
                or (
                    LONG_TERM_DEFAULT_EXPIRY_HOURS
                    if horizon == "long_term_invest"
                    else FORECAST_EXPIRY_HOURS
                )
            )
            # Exclude right-tail signals whose full expiry window extends past available data
            if bar.ts + (expiry_hours * 3600) > last_bar_ts:
                continue

            prev_ts = last_signal_ts[horizon]
            if prev_ts is not None and (bar.ts - prev_ts) < cooldowns[horizon]:
                continue

            direction: Literal["bullish", "bearish"] = (
                "bearish" if cand["direction"] == "bearish" else "bullish"
            )
            entry = bar.close
            vol_pct = cand.get("volatility_pct")
            tgt_str, inv_str = _anchor_horizon_levels(entry, direction, horizon, vol_pct, spec)

            signals_by_horizon[horizon].append(
                SignalEvent(
                    asset=asset,
                    horizon=horizon,
                    track=track,
                    version=version,
                    bar_index=t,
                    ts=bar.ts,
                    direction=direction,
                    entry=entry,
                    target=Decimal(tgt_str),
                    invalidation=Decimal(inv_str),
                    volatility_pct=str(vol_pct) if vol_pct is not None else None,
                    score=int(cand["score"]),
                    confidence=int(cand["confidence"]),
                    confirming_factors=int(cand["confirming_factors"]),
                    expiry_hours=expiry_hours,
                )
            )
            last_signal_ts[horizon] = bar.ts

    return signals_by_horizon


def compute_metrics_block(outcomes: Sequence[TradeOutcome]) -> dict[str, Any]:
    """Compute Decimal-only performance metrics for a sequence of graded trades."""
    n = len(outcomes)
    if n == 0:
        return {
            "n": 0,
            "hits": 0,
            "misses": 0,
            "expired": 0,
            "hit_rate": "0.0000",
            "wilson_lower_95": "0.0000",
            "rr_net_avg": "0.0000",
            "breakeven_hit_rate": "1.0000",
            "expectancy_R_net": "0.0000",
            "median_R": "0.0000",
            "max_consecutive_misses": 0,
        }

    hits = sum(1 for o in outcomes if o.outcome == "hit")
    misses = sum(1 for o in outcomes if o.outcome == "miss")
    expired = sum(1 for o in outcomes if o.outcome == "expired")

    max_consec = 0
    cur_consec = 0
    for o in outcomes:
        if o.outcome == "miss":
            cur_consec += 1
            if cur_consec > max_consec:
                max_consec = cur_consec
        else:
            cur_consec = 0

    with localcontext() as ctx:
        ctx.prec = 28
        n_dec = Decimal(n)
        hit_rate = (Decimal(hits) / n_dec).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        wilson_lo = wilson_lower_bound_95(hits, n)
        rr_net_avg = (sum((o.rr_net for o in outcomes), ZERO) / n_dec).quantize(
            QUANT_4DP, rounding=ROUND_HALF_UP
        )
        if ONE + rr_net_avg > ZERO:
            breakeven = (ONE / (ONE + rr_net_avg)).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        else:
            breakeven = ONE.quantize(QUANT_4DP)
        expectancy = (sum((o.r_net for o in outcomes), ZERO) / n_dec).quantize(
            QUANT_4DP, rounding=ROUND_HALF_UP
        )
        median_r = compute_median_decimal([o.r_net for o in outcomes])

    return {
        "n": n,
        "hits": hits,
        "misses": misses,
        "expired": expired,
        "hit_rate": format(hit_rate, "f"),
        "wilson_lower_95": format(wilson_lo, "f"),
        "rr_net_avg": format(rr_net_avg, "f"),
        "breakeven_hit_rate": format(breakeven, "f"),
        "expectancy_R_net": format(expectancy, "f"),
        "median_R": format(median_r, "f"),
        "max_consecutive_misses": max_consec,
    }


def compute_baselines(
    *,
    signals: Sequence[SignalEvent],
    bars: Sequence[OHLCBar],
    eval_mode: EvalMode,
    strategy_expectancy: Decimal,
    seed: int = RANDOM_BASELINE_SEED,
    iterations: int = RANDOM_BASELINE_ITERATIONS,
) -> dict[str, Any]:
    """Evaluate `always_long`, `inverted`, and seeded `random` (1000 draws) on exact signal timestamps."""
    if not signals:
        return {
            "always_long": compute_metrics_block([]),
            "inverted": compute_metrics_block([]),
            "random": {
                "iterations": iterations,
                "seed": seed,
                "mean_expectancy_R_net": "0.0000",
                "p95_expectancy_R_net": "0.0000",
                "strategy_percentile": "0.00",
            },
        }

    spec = FORECAST_ASSET_SPECS[signals[0].asset]
    long_outcomes: list[TradeOutcome] = []
    inv_outcomes: list[TradeOutcome] = []
    pair_r_nets: list[tuple[Decimal, Decimal]] = []

    for sig in signals:
        future_bars = bars[sig.bar_index + 1 :]
        expiry_ts = sig.ts + sig.expiry_hours * 3600

        bull_tgt_s, bull_inv_s = _anchor_horizon_levels(
            sig.entry, "bullish", sig.horizon, sig.volatility_pct, spec
        )
        bear_tgt_s, bear_inv_s = _anchor_horizon_levels(
            sig.entry, "bearish", sig.horizon, sig.volatility_pct, spec
        )

        bull_res = evaluate_trade_outcome(
            asset=sig.asset,
            direction="bullish",
            entry=sig.entry,
            target=Decimal(bull_tgt_s),
            invalidation=Decimal(bull_inv_s),
            future_bars=future_bars,
            expiry_ts=expiry_ts,
            eval_mode=eval_mode,
        )
        bear_res = evaluate_trade_outcome(
            asset=sig.asset,
            direction="bearish",
            entry=sig.entry,
            target=Decimal(bear_tgt_s),
            invalidation=Decimal(bear_inv_s),
            future_bars=future_bars,
            expiry_ts=expiry_ts,
            eval_mode=eval_mode,
        )
        if bull_res is None or bear_res is None:
            continue

        bull_to = TradeOutcome(
            signal=sig,
            eval_mode=eval_mode,
            outcome=bull_res[0],
            r_gross=bull_res[1],
            cost=bull_res[2],
            risk_r=bull_res[3],
            r_net=bull_res[4],
            rr_net=bull_res[5],
            exit_ts=bull_res[6],
            exit_price=bull_res[7],
        )
        bear_to = TradeOutcome(
            signal=sig,
            eval_mode=eval_mode,
            outcome=bear_res[0],
            r_gross=bear_res[1],
            cost=bear_res[2],
            risk_r=bear_res[3],
            r_net=bear_res[4],
            rr_net=bear_res[5],
            exit_ts=bear_res[6],
            exit_price=bear_res[7],
        )
        long_outcomes.append(bull_to)
        inv_outcomes.append(bear_to if sig.direction == "bullish" else bull_to)
        pair_r_nets.append((bull_to.r_net, bear_to.r_net))

    if not pair_r_nets:
        return {
            "always_long": compute_metrics_block([]),
            "inverted": compute_metrics_block([]),
            "random": {
                "iterations": iterations,
                "seed": seed,
                "mean_expectancy_R_net": "0.0000",
                "p95_expectancy_R_net": "0.0000",
                "strategy_percentile": "0.00",
            },
        }

    rng = random.Random(seed)
    n_dec = Decimal(len(pair_r_nets))
    rand_expectancies: list[Decimal] = []
    with localcontext() as ctx:
        ctx.prec = 28
        for _ in range(iterations):
            total = ZERO
            for r_bull, r_bear in pair_r_nets:
                total += r_bull if rng.getrandbits(1) == 0 else r_bear
            rand_expectancies.append((total / n_dec).quantize(QUANT_4DP, rounding=ROUND_HALF_UP))

        rand_sorted = sorted(rand_expectancies)
        rand_mean = (sum(rand_expectancies, ZERO) / Decimal(iterations)).quantize(
            QUANT_4DP, rounding=ROUND_HALF_UP
        )
        p95_idx = min(iterations - 1, (iterations * 95) // 100)
        rand_p95 = rand_sorted[p95_idx]
        beats = sum(1 for val in rand_expectancies if val < strategy_expectancy)
        percentile = ((Decimal(beats) * HUNDRED) / Decimal(iterations)).quantize(
            QUANT_2DP, rounding=ROUND_HALF_UP
        )

    return {
        "always_long": compute_metrics_block(long_outcomes),
        "inverted": compute_metrics_block(inv_outcomes),
        "random": {
            "iterations": iterations,
            "seed": seed,
            "mean_expectancy_R_net": format(rand_mean, "f"),
            "p95_expectancy_R_net": format(rand_p95, "f"),
            "strategy_percentile": format(percentile, "f"),
        },
    }


def evaluate_eligibility(record: dict[str, Any]) -> tuple[Literal["VIP_ELIGIBLE", "NOT_ELIGIBLE"], str | None]:
    """Apply pre-declared Phase 02 Section 5.5 eligibility rules verbatim (NEVER modified)."""
    overall = record["overall"]
    split_70 = record["stability_70_30"]["first_70"]
    split_30 = record["stability_70_30"]["last_30"]
    rand_pct = Decimal(record["baselines"]["random"]["strategy_percentile"])

    if int(overall["n"]) < ELIG_MIN_N:
        return "NOT_ELIGIBLE", f"n<{ELIG_MIN_N} ({overall['n']})"
    if Decimal(overall["wilson_lower_95"]) <= Decimal(overall["breakeven_hit_rate"]):
        return (
            "NOT_ELIGIBLE",
            f"wilson_lower<=breakeven ({overall['wilson_lower_95']}<={overall['breakeven_hit_rate']})",
        )
    exp_70 = Decimal(split_70["expectancy_R_net"])
    exp_30 = Decimal(split_30["expectancy_R_net"])
    if int(split_70["n"]) == 0 or int(split_30["n"]) == 0 or exp_70 < ELIG_MIN_EXPECTANCY_R or exp_30 < ELIG_MIN_EXPECTANCY_R:
        return (
            "NOT_ELIGIBLE",
            f"stability_expectancy_R_net<{ELIG_MIN_EXPECTANCY_R} (70%={exp_70}, 30%={exp_30})",
        )
    if rand_pct < ELIG_MIN_RANDOM_PERCENTILE:
        return "NOT_ELIGIBLE", f"random_percentile<{ELIG_MIN_RANDOM_PERCENTILE} ({rand_pct})"
    return "VIP_ELIGIBLE", None


def compute_confidence_calibration(outcomes: Sequence[TradeOutcome]) -> list[dict[str, Any]]:
    """Bucket VIP outcomes by confidence into 72-79, 80-87, 88-92."""
    buckets = [
        ("72-79", 72, 79),
        ("80-87", 80, 87),
        ("88-92", 88, 92),
    ]
    rows: list[dict[str, Any]] = []
    for label, lo, hi in buckets:
        subset = [o for o in outcomes if lo <= o.signal.confidence <= hi]
        m = compute_metrics_block(subset)
        rows.append(
            {
                "bucket": label,
                "n": m["n"],
                "hits": m["hits"],
                "misses": m["misses"],
                "expired": m["expired"],
                "hit_rate": m["hit_rate"],
                "wilson_lower_95": m["wilson_lower_95"],
                "expectancy_R_net": m["expectancy_R_net"],
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Historical Market Data Fetchers (--fetch)
# ---------------------------------------------------------------------------


def _to_decimal_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    if not s or s.lower() in ("none", "null", "nan", "inf", "-inf"):
        return None
    try:
        d = Decimal(s)
        if not d.is_finite() or d <= ZERO:
            return None
        return format(d, "f")
    except Exception:
        return None


async def fetch_kucoin_4h_history(
    client: httpx.AsyncClient,
    asset: str,
    *,
    now_ts: int,
    lookback_seconds: int = TWO_YEARS_SECONDS,
) -> dict[str, Any]:
    """Paginate KuCoin public 4hour candles backwards up to 2 years (pure Decimal strings)."""
    symbol = f"{asset}-USDT"
    start_target = now_ts - lookback_seconds
    cursor_end = now_ts
    seen: dict[int, dict[str, Any]] = {}
    pages = 0
    max_pages = 10

    while cursor_end > start_target and pages < max_pages:
        pages += 1
        chunk_start = max(start_target, cursor_end - (1400 * FOUR_HOURS_SECONDS))
        resp = await client.get(
            "https://api.kucoin.com/api/v1/market/candles",
            params={
                "type": "4hour",
                "symbol": symbol,
                "startAt": str(chunk_start),
                "endAt": str(cursor_end),
            },
            headers=_FETCH_HEADERS,
            timeout=15,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"kucoin_http_{resp.status_code}")
        payload = json.loads(resp.text, parse_float=str, parse_int=str)
        rows = payload.get("data") or []
        if not isinstance(rows, list) or not rows:
            break
        oldest_ts = cursor_end
        added = 0
        for row in rows:
            if not isinstance(row, list) or len(row) < 5:
                continue
            ts = int(row[0])
            o_s = _to_decimal_str(row[1])
            c_s = _to_decimal_str(row[2])
            h_s = _to_decimal_str(row[3])
            l_s = _to_decimal_str(row[4])
            if not (o_s and c_s and h_s and l_s):
                continue
            if ts not in seen:
                seen[ts] = {"ts": ts, "open": o_s, "high": h_s, "low": l_s, "close": c_s}
                added += 1
            if ts < oldest_ts:
                oldest_ts = ts
        if added == 0 or oldest_ts >= cursor_end:
            break
        cursor_end = oldest_ts - 1
        await asyncio.sleep(0.35)

    ordered = [seen[k] for k in sorted(seen.keys())]
    return {
        "asset": asset,
        "symbol": symbol,
        "source": "kucoin_4h",
        "interval": "4hour",
        "fetched_at": utc_iso_str(now_ts),
        "candle_count": len(ordered),
        "start_ts": ordered[0]["ts"] if ordered else None,
        "end_ts": ordered[-1]["ts"] if ordered else None,
        "candles": ordered,
    }


async def fetch_yahoo_2y_daily(
    client: httpx.AsyncClient,
    asset: str,
    ticker: str,
    *,
    now_ts: int,
) -> dict[str, Any]:
    """Fetch 2y daily OHLC from Yahoo Finance public chart API (pure Decimal strings)."""
    resp = await client.get(
        f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}",
        params={"range": "2y", "interval": "1d"},
        headers=_FETCH_HEADERS,
        timeout=15,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"yahoo_http_{resp.status_code}")
    payload = json.loads(resp.text, parse_float=str, parse_int=str)
    result = (payload.get("chart", {}).get("result") or [None])[0]
    if not isinstance(result, dict):
        raise RuntimeError("yahoo_empty_result")
    timestamps = result.get("timestamp") or []
    quote = (result.get("indicators", {}).get("quote") or [{}])[0]
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []

    seen: dict[int, dict[str, Any]] = {}
    for i, ts_raw in enumerate(timestamps):
        if ts_raw is None:
            continue
        ts = int(ts_raw)
        c_s = _to_decimal_str(closes[i] if i < len(closes) else None)
        if not c_s:
            continue
        o_s = _to_decimal_str(opens[i] if i < len(opens) else None) or c_s
        h_s = _to_decimal_str(highs[i] if i < len(highs) else None) or c_s
        l_s = _to_decimal_str(lows[i] if i < len(lows) else None) or c_s
        # Enforce OHLC consistency in Decimal
        o_d, h_d, l_d, c_d = Decimal(o_s), Decimal(h_s), Decimal(l_s), Decimal(c_s)
        hi_d = max(o_d, h_d, l_d, c_d)
        lo_d = min(o_d, h_d, l_d, c_d)
        seen[ts] = {
            "ts": ts,
            "open": format(o_d, "f"),
            "high": format(hi_d, "f"),
            "low": format(lo_d, "f"),
            "close": format(c_d, "f"),
        }

    ordered = [seen[k] for k in sorted(seen.keys())]
    return {
        "asset": asset,
        "symbol": ticker,
        "source": "yahoo_1d",
        "interval": "1d",
        "fetched_at": utc_iso_str(now_ts),
        "candle_count": len(ordered),
        "start_ts": ordered[0]["ts"] if ordered else None,
        "end_ts": ordered[-1]["ts"] if ordered else None,
        "candles": ordered,
    }


async def fetch_okx_funding_history(
    client: httpx.AsyncClient,
    asset: str,
    *,
    now_ts: int,
    lookback_seconds: int = TWO_YEARS_SECONDS,
) -> dict[str, Any]:
    """Fetch public OKX perpetual funding rate history for BTC/ETH/SOL (for Version B)."""
    inst_id = f"{asset}-USDT-SWAP"
    start_ms = (now_ts - lookback_seconds) * 1000
    after_ms: str | None = None
    seen: dict[int, str] = {}
    max_pages = 25

    for _ in range(max_pages):
        params: dict[str, str] = {"instId": inst_id, "limit": "100"}
        if after_ms is not None:
            params["after"] = after_ms
        resp = await client.get(
            "https://www.okx.com/api/v5/public/funding-rate-history",
            params=params,
            headers=_FETCH_HEADERS,
            timeout=12,
        )
        if resp.status_code != 200:
            raise RuntimeError(f"okx_http_{resp.status_code}")
        payload = json.loads(resp.text, parse_float=str, parse_int=str)
        rows = payload.get("data") or []
        if not isinstance(rows, list) or not rows:
            break
        oldest_ms: int | None = None
        added = 0
        for row in rows:
            ft_raw = str(row.get("fundingTime", "")).strip()
            fr_raw = str(row.get("fundingRate", "")).strip()
            if not ft_raw or not fr_raw:
                continue
            ft_ms = int(ft_raw)
            ts_sec = ft_ms // 1000
            with localcontext() as ctx:
                ctx.prec = 28
                pct = (Decimal(fr_raw) * HUNDRED).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
            if ts_sec not in seen:
                seen[ts_sec] = format(pct, "f")
                added += 1
            if oldest_ms is None or ft_ms < oldest_ms:
                oldest_ms = ft_ms
        if added == 0 or oldest_ms is None or oldest_ms <= start_ms:
            break
        after_ms = str(oldest_ms)
        await asyncio.sleep(0.25)

    ordered = [{"ts": k, "funding_rate_pct": seen[k]} for k in sorted(seen.keys())]
    return {
        "asset": asset,
        "symbol": inst_id,
        "source": "okx_funding_history",
        "fetched_at": utc_iso_str(now_ts),
        "point_count": len(ordered),
        "start_ts": ordered[0]["ts"] if ordered else None,
        "end_ts": ordered[-1]["ts"] if ordered else None,
        "points": ordered,
    }


async def fetch_all_market_data(data_dir: Path) -> dict[str, Any]:
    data_dir.mkdir(parents=True, exist_ok=True)
    now_ts = int(time.time())
    manifest: dict[str, Any] = {
        "fetched_at": utc_iso_str(now_ts),
        "assets": {},
        "funding": {},
        "errors": [],
    }

    async with httpx.AsyncClient() as client:
        for asset in CRYPTO_QUANT_ASSETS:
            try:
                series = await fetch_kucoin_4h_history(client, asset, now_ts=now_ts)
                out_path = data_dir / f"{asset}.json"
                out_path.write_text(
                    json.dumps(series, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
                manifest["assets"][asset] = {
                    "source": series["source"],
                    "candle_count": series["candle_count"],
                    "start_date": utc_date_str(series["start_ts"]) if series["start_ts"] else None,
                    "end_date": utc_date_str(series["end_ts"]) if series["end_ts"] else None,
                }
                print(f"[FETCH] {asset} (KuCoin 4h): {series['candle_count']} candles")
            except Exception as exc:
                err_msg = f"{asset}:kucoin:{type(exc).__name__}:{exc}"
                manifest["errors"].append(err_msg)
                print(f"[WARN] {err_msg}", file=sys.stderr)
            await asyncio.sleep(0.35)

        for asset, ticker in YAHOO_TICKERS.items():
            try:
                series = await fetch_yahoo_2y_daily(client, asset, ticker, now_ts=now_ts)
                out_path = data_dir / f"{asset}.json"
                out_path.write_text(
                    json.dumps(series, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                    newline="\n",
                )
                manifest["assets"][asset] = {
                    "source": series["source"],
                    "symbol": ticker,
                    "candle_count": series["candle_count"],
                    "start_date": utc_date_str(series["start_ts"]) if series["start_ts"] else None,
                    "end_date": utc_date_str(series["end_ts"]) if series["end_ts"] else None,
                }
                print(f"[FETCH] {asset} (Yahoo 1d {ticker}): {series['candle_count']} candles")
            except Exception as exc:
                err_msg = f"{asset}:yahoo:{type(exc).__name__}:{exc}"
                manifest["errors"].append(err_msg)
                print(f"[WARN] {err_msg}", file=sys.stderr)
            await asyncio.sleep(0.35)

        for asset in FUNDING_B_ASSETS:
            try:
                fseries = await fetch_okx_funding_history(client, asset, now_ts=now_ts)
                if fseries["point_count"] > 0:
                    out_path = data_dir / f"{asset}_funding.json"
                    out_path.write_text(
                        json.dumps(fseries, ensure_ascii=False, indent=2) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
                    manifest["funding"][asset] = {
                        "source": fseries["source"],
                        "point_count": fseries["point_count"],
                        "start_date": utc_date_str(fseries["start_ts"]) if fseries["start_ts"] else None,
                        "end_date": utc_date_str(fseries["end_ts"]) if fseries["end_ts"] else None,
                    }
                    print(f"[FETCH] {asset} funding (OKX): {fseries['point_count']} points")
                else:
                    manifest["funding"][asset] = {"source": "okx_funding_history", "point_count": 0}
            except Exception as exc:
                err_msg = f"{asset}:okx_funding:{type(exc).__name__}:{exc}"
                manifest["errors"].append(err_msg)
                print(f"[WARN] {err_msg}", file=sys.stderr)
            await asyncio.sleep(0.30)

    (data_dir / "_fetch_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest


# ---------------------------------------------------------------------------
# Offline Backtest Runner & Deterministic Report Writers (--data-dir --out)
# ---------------------------------------------------------------------------


def load_bars_from_json(path: Path) -> tuple[dict[str, Any], list[OHLCBar]]:
    raw = json.loads(path.read_text(encoding="utf-8"), parse_float=str)
    bars: list[OHLCBar] = []
    for item in raw.get("candles") or []:
        bars.append(
            OHLCBar(
                ts=int(item["ts"]),
                open=Decimal(str(item["open"])),
                high=Decimal(str(item["high"])),
                low=Decimal(str(item["low"])),
                close=Decimal(str(item["close"])),
            )
        )
    bars.sort(key=lambda b: b.ts)
    return raw, bars


def load_funding_from_json(path: Path) -> list[tuple[int, Decimal]]:
    raw = json.loads(path.read_text(encoding="utf-8"), parse_float=str)
    pts: list[tuple[int, Decimal]] = []
    for item in raw.get("points") or []:
        pts.append((int(item["ts"]), Decimal(str(item["funding_rate_pct"]))))
    pts.sort(key=lambda x: x[0])
    return pts


def run_offline_backtest(data_dir: Path) -> dict[str, Any]:
    """Run deterministic walk-forward backtest strictly from saved files in `data_dir`."""
    dxy_bars: list[OHLCBar] = []
    us10y_bars: list[OHLCBar] = []
    data_summary: dict[str, Any] = {}

    if (data_dir / "USD.json").exists():
        meta, dxy_bars = load_bars_from_json(data_dir / "USD.json")
        data_summary["USD"] = _summarize_series(meta, dxy_bars)
    if (data_dir / "US10Y.json").exists():
        meta, us10y_bars = load_bars_from_json(data_dir / "US10Y.json")
        data_summary["US10Y"] = _summarize_series(meta, us10y_bars)

    funding_map: dict[str, list[tuple[int, Decimal]]] = {}
    funding_summary: dict[str, Any] = {}
    for sym in FUNDING_B_ASSETS:
        fpath = data_dir / f"{sym}_funding.json"
        if fpath.exists():
            pts = load_funding_from_json(fpath)
            if pts:
                funding_map[sym] = pts
                funding_summary[sym] = {
                    "point_count": len(pts),
                    "start_date": utc_date_str(pts[0][0]),
                    "end_date": utc_date_str(pts[-1][0]),
                }

    version_b_available = bool(funding_map)

    results: list[dict[str, Any]] = []
    eligibility_table: list[dict[str, Any]] = []
    calibration_pools: dict[tuple[TrackName, EvalMode, ForecastHorizon, VersionName], list[TradeOutcome]] = {}
    missing_assets: list[str] = []

    for asset in EXTENDED_QUANT_ASSETS:
        apath = data_dir / f"{asset}.json"
        if not apath.exists():
            missing_assets.append(asset)
            continue
        meta, bars = load_bars_from_json(apath)
        data_summary[asset] = _summarize_series(meta, bars)

        versions: list[VersionName] = ["A"]
        if asset in funding_map:
            versions.append("B")

        for version in versions:
            fpts = funding_map.get(asset, []) if version == "B" else []
            for track in ("standalone", "macro_aligned_upper_bound"):
                sig_map = generate_walk_forward_signals(
                    asset=asset,
                    bars=bars,
                    dxy_bars=dxy_bars,
                    us10y_bars=us10y_bars,
                    funding_points=fpts,
                    version=version,
                    track=track,
                    window_size=PRODUCTION_WINDOW_SIZE,
                )
                for horizon in ("short_term_scalp", "long_term_invest"):
                    signals = sig_map[horizon]
                    for eval_mode in ("high_low_conservative", "close_based"):
                        outcomes: list[TradeOutcome] = []
                        for sig in signals:
                            res = evaluate_trade_outcome(
                                asset=asset,
                                direction=sig.direction,
                                entry=sig.entry,
                                target=sig.target,
                                invalidation=sig.invalidation,
                                future_bars=bars[sig.bar_index + 1 :],
                                expiry_ts=sig.ts + sig.expiry_hours * 3600,
                                eval_mode=eval_mode,
                            )
                            if res is None:
                                continue
                            outcomes.append(
                                TradeOutcome(
                                    signal=sig,
                                    eval_mode=eval_mode,
                                    outcome=res[0],
                                    r_gross=res[1],
                                    cost=res[2],
                                    risk_r=res[3],
                                    r_net=res[4],
                                    rr_net=res[5],
                                    exit_ts=res[6],
                                    exit_price=res[7],
                                )
                            )

                        pool_key = (track, eval_mode, horizon, version)
                        calibration_pools.setdefault(pool_key, []).extend(outcomes)

                        overall = compute_metrics_block(outcomes)
                        split_idx = (len(outcomes) * 70) // 100
                        first_70 = compute_metrics_block(outcomes[:split_idx])
                        last_30 = compute_metrics_block(outcomes[split_idx:])
                        baselines = compute_baselines(
                            signals=[o.signal for o in outcomes],
                            bars=bars,
                            eval_mode=eval_mode,
                            strategy_expectancy=Decimal(overall["expectancy_R_net"]),
                            seed=RANDOM_BASELINE_SEED,
                            iterations=RANDOM_BASELINE_ITERATIONS,
                        )
                        rec: dict[str, Any] = {
                            "asset": asset,
                            "horizon": horizon,
                            "track": track,
                            "version": version,
                            "eval_mode": eval_mode,
                            "overall": overall,
                            "stability_70_30": {
                                "first_70": first_70,
                                "last_30": last_30,
                            },
                            "baselines": baselines,
                        }
                        results.append(rec)

                        if (
                            eval_mode == "high_low_conservative"
                            and track == "standalone"
                            and version == "A"
                        ):
                            verdict, failed_rule = evaluate_eligibility(rec)
                            eligibility_table.append(
                                {
                                    "asset": asset,
                                    "horizon": horizon,
                                    "verdict": verdict,
                                    "failed_rule": failed_rule,
                                    "n": overall["n"],
                                    "hit_rate": overall["hit_rate"],
                                    "wilson_lower_95": overall["wilson_lower_95"],
                                    "breakeven_hit_rate": overall["breakeven_hit_rate"],
                                    "expectancy_R_net": overall["expectancy_R_net"],
                                    "exp_70": first_70["expectancy_R_net"],
                                    "exp_30": last_30["expectancy_R_net"],
                                    "random_percentile": baselines["random"]["strategy_percentile"],
                                }
                            )

    calibration_summary: dict[str, Any] = {}
    for (track, eval_mode, horizon, version), pool in sorted(calibration_pools.items()):
        key = f"{version}:{track}:{horizon}:{eval_mode}"
        calibration_summary[key] = compute_confidence_calibration(pool)

    return {
        "schema_version": "phase_02_backtest_v1",
        "production_window_size": PRODUCTION_WINDOW_SIZE,
        "cost_model": {
            "quant_engine_mapped": QUANT_ENGINE_COST_MAP,
            "default_bps": {k: format(v, "f") for k, v in DEFAULT_COST_BPS.items()},
        },
        "eligibility_rules": {
            "eval_mode": "high_low_conservative",
            "track": "standalone",
            "version": "A",
            "min_n": ELIG_MIN_N,
            "wilson_gt_breakeven": True,
            "min_expectancy_R_net_both_splits": format(ELIG_MIN_EXPECTANCY_R, "f"),
            "min_random_percentile": format(ELIG_MIN_RANDOM_PERCENTILE, "f"),
        },
        "imported_production_constants": IMPORTED_PRODUCTION_CONSTANTS,
        "version_b_funding_available": version_b_available,
        "funding_summary": funding_summary,
        "missing_assets": missing_assets,
        "data_summary": data_summary,
        "eligibility": eligibility_table,
        "results": results,
        "confidence_calibration": calibration_summary,
    }


def _summarize_series(meta: dict[str, Any], bars: Sequence[OHLCBar]) -> dict[str, Any]:
    return {
        "source": meta.get("source"),
        "symbol": meta.get("symbol"),
        "interval": meta.get("interval"),
        "fetched_at": meta.get("fetched_at"),
        "candle_count": len(bars),
        "start_date": utc_date_str(bars[0].ts) if bars else None,
        "end_date": utc_date_str(bars[-1].ts) if bars else None,
    }


def render_backtest_markdown(report: dict[str, Any]) -> str:
    """Render concise numeric-only Markdown tables in required order (Section 5.6 & 5.8 Anti-Slop)."""
    lines: list[str] = [
        "# Phase 02 — Walk-Forward Backtest of VIP Quant Signal Path",
        "",
        "## Assumptions & Cost Model",
        f"- Window `W = {report['production_window_size']}` (`quant_macro_signals.py:678,746`); pure `Decimal` arithmetic (zero floats).",
        "- Costs: `BTC/XAU/XAG/EUR` via `engines.quant_skills.quant_engine.round_trip_cost_per_unit`; defaults: crypto `12 bps` (`ETH, SOL, XRP, BNB, DOGE`), FX `4 bps` (`GBP`), DXY `4 bps` (`USD`).",
        f"- Cooldowns: short-term `{VIP_COOLDOWN_SECONDS}s` (24h), long-term `{VIP_LONG_COOLDOWN_SECONDS}s` (7d).",
        "- `macro_aligned_upper_bound`: assumes `decision.conviction_score >= 74`, `auditor_approved=True`, `contradicts_agent6` ignored.",
        f"- Version B (OKX funding history): {'available for ' + ', '.join(sorted(report['funding_summary'].keys())) if report['version_b_funding_available'] else 'B غير متاح'}.",
        "- Pre-declared eligibility (`high_low_conservative`, `standalone`, `A`): `n >= 30`, `wilson_lower_95 > breakeven_hit_rate`, `expectancy_R_net >= 0.10` in both 70% and 30% splits, `random_percentile >= 95`.",
        "",
        "## 1. Eligibility Table (`high_low_conservative` | `standalone` | `A`)",
        "",
        "| Asset | Horizon | Verdict | n | Hit% | Wilson95 | Breakeven | Exp R | 70% R | 30% R | Rand Pct | First Failed Rule |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]

    elig_rows = report["eligibility"]
    elig_count = sum(1 for r in elig_rows if r["verdict"] == "VIP_ELIGIBLE")
    for r in elig_rows:
        lines.append(
            f"| {r['asset']} | {r['horizon']} | {r['verdict']} | {r['n']} | {r['hit_rate']} | "
            f"{r['wilson_lower_95']} | {r['breakeven_hit_rate']} | {r['expectancy_R_net']} | "
            f"{r['exp_70']} | {r['exp_30']} | {r['random_percentile']} | {r['failed_rule'] or '-'} |"
        )
    lines.append("")
    lines.append(f"Eligible pairs: `{elig_count}/{len(elig_rows)}`.")
    lines.append("")

    # 2. Per-Asset Summary (Short-Term vs Long-Term separated)
    lines.append("## 2. Per-Asset Summary — Short-Term (`short_term_scalp`)")
    lines.append("")
    lines.append("| Asset | Ver | Track | Eval | n | H/M/E | Hit% | Wilson95 | BE | Exp R | Med R | MaxMiss | 70% R | 30% R |")
    lines.append("|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for rec in report["results"]:
        if rec["horizon"] != "short_term_scalp":
            continue
        o = rec["overall"]
        s70 = rec["stability_70_30"]["first_70"]
        s30 = rec["stability_70_30"]["last_30"]
        lines.append(
            f"| {rec['asset']} | {rec['version']} | {rec['track']} | {rec['eval_mode']} | {o['n']} | "
            f"{o['hits']}/{o['misses']}/{o['expired']} | {o['hit_rate']} | {o['wilson_lower_95']} | "
            f"{o['breakeven_hit_rate']} | {o['expectancy_R_net']} | {o['median_R']} | "
            f"{o['max_consecutive_misses']} | {s70['expectancy_R_net']} | {s30['expectancy_R_net']} |"
        )
    lines.append("")

    lines.append("## 2b. Per-Asset Summary — Long-Term (`long_term_invest`)")
    lines.append("")
    lines.append("| Asset | Ver | Track | Eval | n | H/M/E | Hit% | Wilson95 | BE | Exp R | Med R | MaxMiss | 70% R | 30% R |")
    lines.append("|---|---|---|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    for rec in report["results"]:
        if rec["horizon"] != "long_term_invest":
            continue
        o = rec["overall"]
        s70 = rec["stability_70_30"]["first_70"]
        s30 = rec["stability_70_30"]["last_30"]
        lines.append(
            f"| {rec['asset']} | {rec['version']} | {rec['track']} | {rec['eval_mode']} | {o['n']} | "
            f"{o['hits']}/{o['misses']}/{o['expired']} | {o['hit_rate']} | {o['wilson_lower_95']} | "
            f"{o['breakeven_hit_rate']} | {o['expectancy_R_net']} | {o['median_R']} | "
            f"{o['max_consecutive_misses']} | {s70['expectancy_R_net']} | {s30['expectancy_R_net']} |"
        )
    lines.append("")

    # 3. Confidence Calibration
    lines.append("## 3. Confidence Calibration (`72-79`, `80-87`, `88-92`)")
    lines.append("")
    lines.append("| Slice (`Ver:Track:Horizon:Eval`) | Bucket | n | H/M/E | Hit% | Wilson95 | Exp R |")
    lines.append("|---|---|---:|---|---:|---:|---:|")
    for slice_key, rows in report["confidence_calibration"].items():
        for row in rows:
            lines.append(
                f"| {slice_key} | {row['bucket']} | {row['n']} | {row['hits']}/{row['misses']}/{row['expired']} | "
                f"{row['hit_rate']} | {row['wilson_lower_95']} | {row['expectancy_R_net']} |"
            )
    lines.append("")

    # 4. Baselines Comparison (`high_low_conservative` & `close_based`, Version A)
    lines.append("## 4. Baselines Comparison (`always_long`, `inverted`, `random` x1000 seed=42)")
    lines.append("")
    lines.append("| Asset | Ver | Horizon | Track | Eval | n | Strat R | AlwaysLong R | Inverted R | RandMean R | RandP95 R | Strat Pct |")
    lines.append("|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
    for rec in report["results"]:
        o = rec["overall"]
        b = rec["baselines"]
        lines.append(
            f"| {rec['asset']} | {rec['version']} | {rec['horizon']} | {rec['track']} | {rec['eval_mode']} | {o['n']} | "
            f"{o['expectancy_R_net']} | {b['always_long']['expectancy_R_net']} | {b['inverted']['expectancy_R_net']} | "
            f"{b['random']['mean_expectancy_R_net']} | {b['random']['p95_expectancy_R_net']} | {b['random']['strategy_percentile']} |"
        )
    lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(
        description="Walk-forward historical backtest of RatePath's production VIP quant signal path."
    )
    parser.add_argument("--fetch", action="store_true", help="Fetch raw historical OHLC + OKX funding into --data-dir.")
    parser.add_argument("--data-dir", type=Path, required=True, help="Directory holding raw <ASSET>.json historical series.")
    parser.add_argument("--out", type=Path, help="Output directory for phase_02_backtest.json and phase_02_backtest.md.")
    args = parser.parse_args(argv)

    if args.fetch:
        manifest = asyncio.run(fetch_all_market_data(args.data_dir))
        print(f"[OK] Fetch complete: assets={len(manifest['assets'])}, funding={len(manifest['funding'])}, errors={len(manifest['errors'])}")
        if not args.out:
            return 0

    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        report = run_offline_backtest(args.data_dir)
        json_path = args.out / "phase_02_backtest.json"
        md_path = args.out / "phase_02_backtest.md"
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        md_path.write_text(
            render_backtest_markdown(report),
            encoding="utf-8",
            newline="\n",
        )
        elig = sum(1 for r in report["eligibility"] if r["verdict"] == "VIP_ELIGIBLE")
        print(f"[OK] Backtest written: {json_path} & {md_path} (eligible={elig}/{len(report['eligibility'])})")
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
