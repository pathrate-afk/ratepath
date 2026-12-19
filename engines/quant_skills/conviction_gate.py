"""High-Conviction Signal Filter (Silence During Noise) — Pure Deterministic Rules.

Computes a transparent 0-100 Conviction Score strictly from verifiable market rules:
1. Multi-timeframe trend/regime alignment (15m + 1H + 4H via exact Decimal EMA20/EMA50).
2. Positive TimeMachine Expected Value (`expected_value_r >= 0.15`) AND `net_rr >= 1.3`.
3. Derivatives/Macro confirmation (BTCUSDT funding crowding filter; XAUUSD DXY divergence).
4. Hard fail-closed gates: `SanityGuard == PASS` on all timeframes AND `Event Blackout == FALSE`
   (blocks +/-30 minutes around high-impact USD releases like CPI, NFP, FOMC).

Zero LLM guessing. Zero fabricated win rates. Outputs `WAIT_NO_EDGE` with exact
blocking reasons whenever conditions do not strictly align.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Mapping, Sequence

from .provider import Candle, DerivativesContext, MarketSnapshot
from .quant_engine import (
    DISCLAIMER_AR,
    DISCLAIMER_EN,
    QUANT_4DP,
    RiskSizeResult,
    SanityGuard,
    SanityResult,
    TimeMachineEngine,
    TimeMachineResult,
    cost_quant,
    format_price,
    get_instrument_spec,
    price_quant,
)

CONVICTION_THRESHOLD: int = 75
MIN_EV_R: Decimal = Decimal("0.15")
MIN_NET_RR: Decimal = Decimal("1.3")
DEFAULT_EVENT_BLACKOUT_WINDOW_SEC: int = 1800  # 30 minutes before & after high-impact USD news

# BTCUSDT 8h funding crowding threshold (+/-0.05% per 8h = +/-0.0005 decimal)
BTC_CROWDED_FUNDING_ABS: Decimal = Decimal("0.0005")
# XAUUSD DXY macro divergence thresholds (%)
XAU_DXY_FAVORABLE_PCT: Decimal = Decimal("0.15")
XAU_DXY_OPPOSING_BLOCK_PCT: Decimal = Decimal("0.50")


@dataclass(frozen=True)
class EconomicEvent:
    """High-impact macroeconomic release timestamp in UTC epoch seconds (e.g. CPI, NFP, FOMC)."""

    name: str
    ts_utc: int
    currency: str = "USD"
    impact: str = "HIGH"


def is_in_event_blackout(
    now_utc: int,
    events: Sequence[EconomicEvent | Mapping[str, Any]],
    *,
    window_sec: int = DEFAULT_EVENT_BLACKOUT_WINDOW_SEC,
) -> tuple[bool, str | None]:
    """Return (True, event_name) if `now_utc` is within +/-`window_sec` of any HIGH-impact USD event."""
    for ev in events:
        if isinstance(ev, EconomicEvent):
            impact = ev.impact.upper()
            ccy = ev.currency.upper()
            ts = ev.ts_utc
            name = ev.name
        else:
            impact = str(ev.get("impact", "HIGH")).upper()
            ccy = str(ev.get("currency", "USD")).upper()
            ts = int(ev.get("ts_utc", 0))
            name = str(ev.get("name", "HIGH_IMPACT_EVENT"))
        if impact != "HIGH" or ccy != "USD":
            continue
        if abs(now_utc - ts) <= window_sec:
            return True, name
    return False, None


def compute_ema_decimal(values: Sequence[Decimal], period: int) -> Decimal | None:
    """Compute exact Decimal EMA over a sequence of closing prices."""
    if len(values) < period or period <= 0:
        return None
    alpha = Decimal("2") / Decimal(period + 1)
    one_minus = Decimal("1") - alpha
    ema = sum(values[:period], Decimal("0")) / Decimal(period)
    for px in values[period:]:
        ema = (px * alpha) + (ema * one_minus)
    return ema


def compute_atr_decimal(
    candles: Sequence[Candle], period: int = 14, *, decimals: int = 4
) -> Decimal | None:
    """Compute exact Decimal ATR(14) quantized cleanly to `decimals` (4dp default, 5dp for EURUSD)."""
    if len(candles) <= period or period <= 0:
        return None
    trs: list[Decimal] = []
    for i in range(1, len(candles)):
        prev_c = candles[i - 1].close
        bar = candles[i]
        tr = max(bar.high - bar.low, abs(bar.high - prev_c), abs(bar.low - prev_c))
        trs.append(tr)
    if len(trs) < period:
        return None
    recent = trs[-period:]
    q = Decimal("1").scaleb(-max(2, int(decimals)))
    return (sum(recent, Decimal("0")) / Decimal(period)).quantize(q, rounding=ROUND_HALF_UP)


def classify_timeframe_trend(
    candles: Sequence[Candle],
    fast: int = 20,
    slow: int = 50,
    *,
    min_sep_pct: Decimal = Decimal("0.0005"),
    min_sep_atr_mult: Decimal = Decimal("0.25"),
) -> str:
    """Classify a timeframe strictly as UP, DOWN, or NEUTRAL via Decimal EMA20/EMA50.

    Requires meaningful separation between EMA20 and EMA50 (at least both `min_sep_pct`
    of EMA50 and `min_sep_atr_mult * ATR(14)`) so flat sideways chop cannot trigger a
    false trend classification from tiny rounding noise.
    """
    closes = [c.close for c in candles]
    ema_fast = compute_ema_decimal(closes, fast)
    ema_slow = compute_ema_decimal(closes, slow)
    if ema_fast is None or ema_slow is None or ema_slow <= 0:
        return "NEUTRAL"
    sep = abs(ema_fast - ema_slow)
    min_sep = ema_slow * min_sep_pct
    atr = compute_atr_decimal(candles, period=14, decimals=6)
    if atr is not None:
        atr_floor = atr * min_sep_atr_mult
        if atr_floor > min_sep:
            min_sep = atr_floor
    if sep < min_sep:
        return "NEUTRAL"
    last_close = closes[-1]
    if last_close > ema_fast and ema_fast > ema_slow:
        return "UP"
    if last_close < ema_fast and ema_fast < ema_slow:
        return "DOWN"
    return "NEUTRAL"


@dataclass(frozen=True)
class ConvictionDecision:
    symbol: str
    signal_state: str  # "HIGH_CONVICTION" | "WAIT_NO_EDGE"
    direction: str     # "LONG" | "SHORT" | "NONE"
    conviction_score: int
    market_regime: str
    timeframe_trends: dict[str, str]
    blocking_reasons: tuple[str, ...]
    score_breakdown: dict[str, int]
    sanity_checks: dict[str, SanityResult]
    event_blackout: bool
    blackout_event_name: str | None
    time_machine: TimeMachineResult | None
    risk_check: RiskSizeResult | None
    evaluated_at_utc: int
    entry: Decimal | None = None
    stop_loss: Decimal | None = None
    take_profit: Decimal | None = None
    atr_4h: Decimal | None = None
    disclaimer_en: str = DISCLAIMER_EN
    disclaimer_ar: str = DISCLAIMER_AR

    def to_dict(self) -> dict[str, Any]:
        spec = get_instrument_spec(self.symbol)
        ref_levels = (
            {
                "entry": format_price(self.entry, spec),
                "stop_loss": format_price(self.stop_loss, spec),
                "take_profit": format_price(self.take_profit, spec),
                "atr_4h": str(self.atr_4h) if self.atr_4h is not None else None,
                "price_decimals": spec.price_decimals,
            }
            if (self.entry is not None and self.stop_loss is not None and self.take_profit is not None)
            else None
        )
        return {
            "symbol": self.symbol,
            "signal_state": self.signal_state,
            "direction": self.direction,
            "conviction_score": self.conviction_score,
            "market_regime": self.market_regime,
            "timeframe_trends": dict(self.timeframe_trends),
            "blocking_reasons": list(self.blocking_reasons),
            "score_breakdown": dict(self.score_breakdown),
            "reference_levels": ref_levels,
            "sanity_checks": {k: v.to_dict() for k, v in self.sanity_checks.items()},
            "event_blackout": self.event_blackout,
            "blackout_event_name": self.blackout_event_name,
            "time_machine": self.time_machine.to_dict() if self.time_machine else None,
            "risk_check": self.risk_check.to_dict() if self.risk_check else None,
            "evaluated_at_utc": self.evaluated_at_utc,
            "disclaimer_en": self.disclaimer_en,
            "disclaimer_ar": self.disclaimer_ar,
        }


class ConvictionGate:
    """Deterministic High-Conviction Filter — stays silent (`WAIT_NO_EDGE`) during noise."""

    @staticmethod
    def _score_derivatives_or_macro(
        *,
        symbol: str,
        direction: str,
        derivatives: DerivativesContext,
    ) -> tuple[int, str | None]:
        sym = symbol.upper()
        if sym == "BTCUSDT":
            fr = derivatives.funding_rate
            if fr is None:
                return 15, None
            if direction == "LONG" and fr >= BTC_CROWDED_FUNDING_ABS:
                return 0, f"CROWDED_FUNDING_AGAINST_LONG:{fr}"
            if direction == "SHORT" and fr <= -BTC_CROWDED_FUNDING_ABS:
                return 0, f"CROWDED_FUNDING_AGAINST_SHORT:{fr}"
            # Uncrowded / contrarian-friendly funding
            if (direction == "LONG" and fr <= Decimal("0.0001")) or (direction == "SHORT" and fr >= Decimal("-0.0001")):
                bonus = 5 if (derivatives.open_interest is not None and derivatives.open_interest > 0) else 0
                return min(25, 20 + bonus), None
            return 18, None

        if sym in ("XAUUSD", "XAGUSD", "EURUSD"):
            dxy = derivatives.dxy_change_pct
            if dxy is None:
                return 15, None
            if direction == "LONG" and dxy >= XAU_DXY_OPPOSING_BLOCK_PCT:
                return 0, f"DXY_SURGE_AGAINST_{sym}_LONG:+{dxy}%"
            if direction == "SHORT" and dxy <= -XAU_DXY_OPPOSING_BLOCK_PCT:
                return 0, f"DXY_DROP_AGAINST_{sym}_SHORT:{dxy}%"
            if (direction == "LONG" and dxy <= -XAU_DXY_FAVORABLE_PCT) or (
                direction == "SHORT" and dxy >= XAU_DXY_FAVORABLE_PCT
            ):
                return 25, None
            return 20, None

        return 15, None

    @classmethod
    def evaluate(
        cls,
        *,
        snapshot: MarketSnapshot,
        now_utc: int,
        direction: str | None = None,
        entry: Decimal | None = None,
        stop_loss: Decimal | None = None,
        take_profit: Decimal | None = None,
        high_impact_events: Sequence[EconomicEvent | Mapping[str, Any]] = (),
        event_blackout_override: bool = False,
        risk_check: RiskSizeResult | None = None,
        num_paths: int = 10_000,
        horizon_bars: int = 24,
        seed: int = 42,
    ) -> ConvictionDecision:
        symbol = snapshot.symbol.upper()
        spec = get_instrument_spec(symbol)
        blocking: list[str] = []

        # 0. Hard Gate: Weekend Market Closure for FX/Metals (zero stale evaluation spam)
        if getattr(snapshot, "market_status", "OPEN") == "MARKET_CLOSED":
            return ConvictionDecision(
                symbol=symbol,
                signal_state="WAIT_NO_EDGE",
                direction="NONE",
                conviction_score=0,
                market_regime="MARKET_CLOSED",
                timeframe_trends={"15m": "CLOSED", "1H": "CLOSED", "4H": "CLOSED"},
                blocking_reasons=("WEEKEND_MARKET_CLOSED",),
                score_breakdown={"mtf_alignment": 0, "timemachine_ev": 0, "net_rr": 0, "derivatives_macro": 0},
                sanity_checks={},
                event_blackout=False,
                blackout_event_name=None,
                time_machine=None,
                risk_check=risk_check,
                evaluated_at_utc=now_utc,
            )

        # 1. Hard Gate: Event Blackout (+/-30 min around CPI/NFP/FOMC)
        ev_blackout, ev_name = is_in_event_blackout(now_utc, high_impact_events)
        if event_blackout_override:
            ev_blackout = True
            ev_name = ev_name or "MANUAL_EVENT_BLACKOUT"
        if ev_blackout:
            blocking.append(f"EVENT_BLACKOUT:{ev_name}")

        # 2. Hard Gate: SanityGuard on snapshot fetch age + 15m, 1H, 4H candles
        # Exchange klines carry bar OPEN timestamps, so an active live bar spans
        # `[ts, ts + bar_duration)`. Staleness past bar close is strictly capped at
        # BTCUSDT <= 300s and XAUUSD <= 900s, and snapshot.fetched_at_utc itself is
        # also strictly capped at <= 300s (BTCUSDT) / <= 900s (XAUUSD).
        fresh_cap_sec = 300 if symbol == "BTCUSDT" else 900
        snapshot_age_sec = now_utc - int(snapshot.fetched_at_utc)
        if snapshot_age_sec > fresh_cap_sec:
            blocking.append(f"SANITY_SNAPSHOT_STALE_DATA:{snapshot_age_sec}s>{fresh_cap_sec}s")

        sanity_15m = SanityGuard.validate(
            symbol=symbol,
            candles=snapshot.candles_15m,
            now_utc=now_utc,
            timeframe="15m",
            min_candles=55,
            max_staleness_sec=900 + fresh_cap_sec,
        )
        sanity_1h = SanityGuard.validate(
            symbol=symbol,
            candles=snapshot.candles_1h,
            now_utc=now_utc,
            timeframe="1H",
            min_candles=55,
            max_staleness_sec=3600 + fresh_cap_sec,
        )
        sanity_4h = SanityGuard.validate(
            symbol=symbol,
            candles=snapshot.candles_4h,
            now_utc=now_utc,
            timeframe="4H",
            min_candles=55,
            max_staleness_sec=14400 + fresh_cap_sec,
        )
        sanity_checks = {"15m": sanity_15m, "1H": sanity_1h, "4H": sanity_4h}

        for tf_name, res in sanity_checks.items():
            if not res.passed:
                blocking.append(f"SANITY_{tf_name}_{res.status}")

        if snapshot_age_sec > fresh_cap_sec or not all(r.passed for r in sanity_checks.values()):
            return ConvictionDecision(
                symbol=symbol,
                signal_state="WAIT_NO_EDGE",
                direction="NONE",
                conviction_score=0,
                market_regime="UNVERIFIED_DATA",
                timeframe_trends={"15m": "UNKNOWN", "1H": "UNKNOWN", "4H": "UNKNOWN"},
                blocking_reasons=tuple(blocking),
                score_breakdown={"mtf_alignment": 0, "timemachine_ev": 0, "net_rr": 0, "derivatives_macro": 0},
                sanity_checks=sanity_checks,
                event_blackout=ev_blackout,
                blackout_event_name=ev_name,
                time_machine=None,
                risk_check=risk_check,
                evaluated_at_utc=now_utc,
            )

        # 3. Multi-Timeframe Trend & Regime Alignment (15m + 1H + 4H)
        t15 = classify_timeframe_trend(snapshot.candles_15m)
        t1h = classify_timeframe_trend(snapshot.candles_1h)
        t4h = classify_timeframe_trend(snapshot.candles_4h)
        tf_trends = {"15m": t15, "1H": t1h, "4H": t4h}

        if direction is None:
            if t4h == "UP" and t1h == "UP":
                resolved_dir = "LONG"
            elif t4h == "DOWN" and t1h == "DOWN":
                resolved_dir = "SHORT"
            else:
                resolved_dir = "NONE"
        else:
            resolved_dir = str(direction).strip().upper()
            if resolved_dir not in ("LONG", "SHORT"):
                resolved_dir = "NONE"

        if resolved_dir == "NONE":
            blocking.append("NO_DIRECTIONAL_CONSENSUS")
            return ConvictionDecision(
                symbol=symbol,
                signal_state="WAIT_NO_EDGE",
                direction="NONE",
                conviction_score=0,
                market_regime="CHOPPY_RANGE",
                timeframe_trends=tf_trends,
                blocking_reasons=tuple(blocking),
                score_breakdown={"mtf_alignment": 0, "timemachine_ev": 0, "net_rr": 0, "derivatives_macro": 0},
                sanity_checks=sanity_checks,
                event_blackout=ev_blackout,
                blackout_event_name=ev_name,
                time_machine=None,
                risk_check=risk_check,
                evaluated_at_utc=now_utc,
            )

        expected_trend = "UP" if resolved_dir == "LONG" else "DOWN"
        opposite_trend = "DOWN" if resolved_dir == "LONG" else "UP"
        aligned_count = sum(1 for t in (t15, t1h, t4h) if t == expected_trend)
        opposed_count = sum(1 for t in (t15, t1h, t4h) if t == opposite_trend)

        if aligned_count == 3:
            mtf_score = 40
            market_regime = "TRENDING_UP" if resolved_dir == "LONG" else "TRENDING_DOWN"
        elif aligned_count == 2 and opposed_count == 0:
            mtf_score = 22
            market_regime = "EARLY_TREND_UP" if resolved_dir == "LONG" else "EARLY_TREND_DOWN"
        else:
            mtf_score = 0
            market_regime = "CONFLICTED_REGIME"
            blocking.append(f"MTF_MISALIGNED:15m={t15},1H={t1h},4H={t4h}")

        # 4. Derive ATR-based analytical reference levels using exact instrument price_decimals
        p_quant = price_quant(spec)
        last_close = snapshot.candles_15m[-1].close
        eff_entry = (entry if entry is not None else last_close).quantize(p_quant, rounding=ROUND_HALF_UP)
        atr_4h = compute_atr_decimal(snapshot.candles_4h, period=14, decimals=max(4, spec.price_decimals))
        if stop_loss is None or take_profit is None:
            atr = atr_4h or (eff_entry * Decimal("0.01"))
            sl_dist = (atr * Decimal("1.2")).quantize(p_quant, rounding=ROUND_HALF_UP)
            tp_dist = (atr * Decimal("2.4")).quantize(p_quant, rounding=ROUND_HALF_UP)
            if sl_dist <= 0:
                sl_dist = max(p_quant, (eff_entry * Decimal("0.005")).quantize(p_quant, rounding=ROUND_HALF_UP))
                tp_dist = (sl_dist * Decimal("2")).quantize(p_quant, rounding=ROUND_HALF_UP)
            if resolved_dir == "LONG":
                eff_sl = (eff_entry - sl_dist).quantize(p_quant, rounding=ROUND_HALF_UP)
                eff_tp = (eff_entry + tp_dist).quantize(p_quant, rounding=ROUND_HALF_UP)
            else:
                eff_sl = (eff_entry + sl_dist).quantize(p_quant, rounding=ROUND_HALF_UP)
                eff_tp = (eff_entry - tp_dist).quantize(p_quant, rounding=ROUND_HALF_UP)
        else:
            eff_sl = stop_loss.quantize(p_quant, rounding=ROUND_HALF_UP)
            eff_tp = take_profit.quantize(p_quant, rounding=ROUND_HALF_UP)

        # 5. Run TimeMachineEngine (10,000 fixed-point paths + 60-90d historical replay on 4H bars)
        sim_candles = snapshot.candles_4h if len(snapshot.candles_4h) >= 60 else snapshot.candles_1h
        tm = TimeMachineEngine.run(
            symbol=symbol,
            candles=sim_candles,
            direction=resolved_dir,
            entry=eff_entry,
            stop_loss=eff_sl,
            take_profit=eff_tp,
            horizon_bars=horizon_bars,
            num_paths=num_paths,
            seed=seed,
        )

        # EV & Net R:R hard gates + deterministic scoring (max 35 pts)
        if tm.expected_value_r < MIN_EV_R:
            ev_score = 0
            blocking.append(f"EV_BELOW_MIN:{tm.expected_value_r}<{MIN_EV_R}")
        elif tm.expected_value_r >= Decimal("0.40"):
            ev_score = 25
        elif tm.expected_value_r >= Decimal("0.25"):
            ev_score = 20
        else:
            ev_score = 15

        if tm.net_rr < MIN_NET_RR:
            rr_score = 0
            blocking.append(f"NET_RR_BELOW_1_3:{tm.net_rr}<{MIN_NET_RR}")
        elif tm.net_rr >= Decimal("1.8"):
            rr_score = 10
        else:
            rr_score = 6

        # 6. Derivatives / Macro Confirmation (max 25 pts)
        deriv_score, deriv_block = cls._score_derivatives_or_macro(
            symbol=symbol, direction=resolved_dir, derivatives=snapshot.derivatives
        )
        if deriv_block:
            blocking.append(deriv_block)

        # 7. Optional RiskSizer hard gate
        if risk_check is not None and risk_check.verdict != "PASS":
            blocking.append(f"RISK_BLOCK:{','.join(risk_check.block_reasons)}")

        total_score = max(0, min(100, mtf_score + ev_score + rr_score + deriv_score))
        if total_score < CONVICTION_THRESHOLD:
            blocking.append(f"CONVICTION_BELOW_{CONVICTION_THRESHOLD}:{total_score}")

        signal_state = "HIGH_CONVICTION" if (not blocking and total_score >= CONVICTION_THRESHOLD) else "WAIT_NO_EDGE"

        return ConvictionDecision(
            symbol=symbol,
            signal_state=signal_state,
            direction=resolved_dir,
            conviction_score=total_score,
            market_regime=market_regime,
            timeframe_trends=tf_trends,
            blocking_reasons=tuple(blocking),
            score_breakdown={
                "mtf_alignment": mtf_score,
                "timemachine_ev": ev_score,
                "net_rr": rr_score,
                "derivatives_macro": deriv_score,
            },
            sanity_checks=sanity_checks,
            event_blackout=ev_blackout,
            blackout_event_name=ev_name,
            time_machine=tm,
            risk_check=risk_check,
            evaluated_at_utc=now_utc,
            entry=eff_entry,
            stop_loss=eff_sl,
            take_profit=eff_tp,
            atr_4h=atr_4h,
        )
