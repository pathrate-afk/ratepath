"""Core Deterministic Quant Engine: SanityGuard, TimeMachineEngine & RiskSizer.

Zero external pip dependencies. Zero LLM calls. Zero float pricing/risk math:
- Pricing, fees, spread, R:R, EV, and position sizing use exact `decimal.Decimal`
  with strict `ROUND_DOWN` quantity truncation to instrument `step_size`.
- 10,000-path seeded Monte Carlo simulation & rolling 60-90 day historical replay
  run in pure scaled fixed-point `int` arithmetic (< 1.0s for 10,000 paths).

Strictly analytical — no order execution, not financial advice.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Sequence

from .provider import Candle

DISCLAIMER_EN: str = (
    "Analytical & statistical simulation data only — not financial advice or a guarantee of future performance."
)
DISCLAIMER_AR: str = (
    "بيانات ومحاكاة إحصائية لأغراض تحليلية فقط — ليست نصيحة مالية أو ضماناً للأداء المستقبلي."
)

# Fixed-point integer scaling factors for ultra-fast, zero-float 10,000-path simulation
PX_SCALE: int = 1_000_000     # 0.000001 price precision (exact for 5dp EURUSD & 3dp XAGUSD)
RET_SCALE: int = 1_000_000    # 1 ppm (0.0001%) return precision
R_SCALE: int = 10_000         # 0.0001 R precision

QUANT_2DP: Decimal = Decimal("0.01")
QUANT_4DP: Decimal = Decimal("0.0001")


@dataclass(frozen=True)
class InstrumentSpec:
    """Immutable deterministic execution-cost, sizing & sanity rules per symbol."""

    symbol: str
    max_staleness_sec: int
    max_bar_spike_pct: Decimal
    step_size: Decimal
    min_qty: Decimal
    contract_multiplier: Decimal
    max_leverage: Decimal
    unit_label: str
    price_decimals: int = 2
    # Round-trip cost model: bps-based (crypto) OR fixed USD/unit spread+slippage (metals/FX)
    fee_bps_round_trip: Decimal = Decimal("0")
    spread_bps: Decimal = Decimal("0")
    spread_usd: Decimal = Decimal("0")
    slippage_usd: Decimal = Decimal("0")


INSTRUMENT_SPECS: dict[str, InstrumentSpec] = {
    "BTCUSDT": InstrumentSpec(
        symbol="BTCUSDT",
        max_staleness_sec=300,
        max_bar_spike_pct=Decimal("15.0"),
        step_size=Decimal("0.0001"),
        min_qty=Decimal("0.0001"),
        contract_multiplier=Decimal("1"),
        max_leverage=Decimal("3"),
        unit_label="BTC",
        price_decimals=2,
        fee_bps_round_trip=Decimal("10"),  # 10 bps round-trip fees + slippage
        spread_bps=Decimal("2"),           # + 2 bps realistic bid/ask spread
    ),
    "XAUUSD": InstrumentSpec(
        symbol="XAUUSD",
        max_staleness_sec=900,
        max_bar_spike_pct=Decimal("5.0"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        contract_multiplier=Decimal("100"),  # 1 standard lot = 100 troy oz (0.01 lot = 1 oz)
        max_leverage=Decimal("10"),
        unit_label="lots",
        price_decimals=2,
        spread_usd=Decimal("0.30"),          # $0.30 spread
        slippage_usd=Decimal("0.10"),        # + $0.10 slippage
    ),
    "XAGUSD": InstrumentSpec(
        symbol="XAGUSD",
        max_staleness_sec=900,
        max_bar_spike_pct=Decimal("8.0"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        contract_multiplier=Decimal("5000"),  # 1 standard lot = 5,000 oz (0.01 lot = 50 oz)
        max_leverage=Decimal("10"),
        unit_label="lots",
        price_decimals=3,
        spread_usd=Decimal("0.03"),           # $0.03 spread
        slippage_usd=Decimal("0.01"),         # + $0.01 slippage
    ),
    "EURUSD": InstrumentSpec(
        symbol="EURUSD",
        max_staleness_sec=900,
        max_bar_spike_pct=Decimal("4.0"),
        step_size=Decimal("0.01"),
        min_qty=Decimal("0.01"),
        contract_multiplier=Decimal("100000"),  # 1 standard lot = 100,000 EUR (0.01 lot = 1,000 EUR)
        max_leverage=Decimal("20"),
        unit_label="lots",
        price_decimals=5,
        spread_usd=Decimal("0.00015"),          # 1.5 pips spread
        slippage_usd=Decimal("0.00005"),        # + 0.5 pip slippage
    ),
}


def get_instrument_spec(symbol: str) -> InstrumentSpec:
    sym = str(symbol or "").strip().upper()
    if sym not in INSTRUMENT_SPECS:
        raise ValueError(f"Unsupported symbol '{symbol}'. Supported: {', '.join(sorted(INSTRUMENT_SPECS))}")
    return INSTRUMENT_SPECS[sym]


def price_quant(spec: InstrumentSpec) -> Decimal:
    """Return exact quantization quantum for an instrument's price precision (2dp, 3dp, or 5dp)."""
    return Decimal("1").scaleb(-spec.price_decimals)


def cost_quant(spec: InstrumentSpec) -> Decimal:
    """Return exact quantization quantum for per-unit cost precision (`max(4, price_decimals)`)."""
    return Decimal("1").scaleb(-max(4, spec.price_decimals))


def format_price(value: Decimal, spec: InstrumentSpec) -> str:
    """Format a Decimal price strictly to `spec.price_decimals` without truncation."""
    return str(value.quantize(price_quant(spec), rounding=ROUND_HALF_UP))


def round_trip_cost_per_unit(spec: InstrumentSpec, entry: Decimal) -> Decimal:
    """Compute realistic round-trip spread + fees + slippage per 1 base unit (1 BTC, 1 oz, or 1 EUR)."""
    bps_cost = (entry * (spec.fee_bps_round_trip + spec.spread_bps)) / Decimal("10000")
    fixed_cost = spec.spread_usd + spec.slippage_usd
    return (bps_cost + fixed_cost).quantize(cost_quant(spec), rounding=ROUND_HALF_UP)


# ---------------------------------------------------------------------------
# 1. SanityGuard — Strict Fail-Closed Market Data Integrity Validator
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SanityResult:
    status: str  # "PASS" | "STALE_DATA" | "INVALID_DATA"
    passed: bool
    symbol: str
    timeframe: str
    candle_count: int
    staleness_sec: int | None
    reasons: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "passed": self.passed,
            "symbol": self.symbol,
            "timeframe": self.timeframe,
            "candle_count": self.candle_count,
            "staleness_sec": self.staleness_sec,
            "reasons": list(self.reasons),
        }


class SanityGuard:
    """Fail-closed validator for candle monotonicity, OHLC integrity, spikes & freshness."""

    @staticmethod
    def validate(
        *,
        symbol: str,
        candles: Sequence[Candle],
        now_utc: int,
        timeframe: str = "15m",
        min_candles: int = 30,
        max_staleness_sec: int | None = None,
    ) -> SanityResult:
        spec = get_instrument_spec(symbol)
        staleness_cap = spec.max_staleness_sec if max_staleness_sec is None else max_staleness_sec
        reasons: list[str] = []
        is_stale_or_empty = False

        count = len(candles)
        if count == 0:
            return SanityResult(
                status="STALE_DATA",
                passed=False,
                symbol=spec.symbol,
                timeframe=timeframe,
                candle_count=0,
                staleness_sec=None,
                reasons=("NO_CANDLES",),
            )

        if count < min_candles:
            is_stale_or_empty = True
            reasons.append(f"INSUFFICIENT_CANDLES:{count}<{min_candles}")

        last_ts = candles[-1].ts
        staleness_sec = now_utc - last_ts
        if staleness_sec < -60:
            reasons.append(f"FUTURE_TIMESTAMP:{staleness_sec}s")
        if staleness_sec > staleness_cap:
            is_stale_or_empty = True
            reasons.append(f"STALE_FEED:{staleness_sec}s>{staleness_cap}s")

        prev_ts: int | None = None
        prev_close: Decimal | None = None
        max_intrabar_pct = spec.max_bar_spike_pct * Decimal("2")

        for idx, bar in enumerate(candles):
            if prev_ts is not None and bar.ts <= prev_ts:
                reasons.append(f"NON_MONOTONIC_TS:idx={idx}")
                break
            prev_ts = bar.ts

            if bar.open <= 0 or bar.high <= 0 or bar.low <= 0 or bar.close <= 0 or bar.volume < 0:
                reasons.append(f"NON_POSITIVE_OHLC:idx={idx}")
                break

            top_body = bar.open if bar.open >= bar.close else bar.close
            bot_body = bar.open if bar.open <= bar.close else bar.close
            if bar.high < top_body or bar.low > bot_body or bar.high < bar.low:
                reasons.append(f"INCONSISTENT_OHLC:idx={idx}")
                break

            intrabar_pct = ((bar.high - bar.low) * Decimal("100")) / bar.low
            if intrabar_pct > max_intrabar_pct:
                reasons.append(f"ABNORMAL_INTRABAR_SPIKE:idx={idx}:{intrabar_pct.quantize(QUANT_2DP)}%")
                break

            if prev_close is not None and prev_close > 0:
                jump_pct = (abs(bar.close - prev_close) * Decimal("100")) / prev_close
                if jump_pct > spec.max_bar_spike_pct:
                    reasons.append(f"ABNORMAL_CLOSE_SPIKE:idx={idx}:{jump_pct.quantize(QUANT_2DP)}%")
                    break
            prev_close = bar.close

        if not reasons:
            return SanityResult(
                status="PASS",
                passed=True,
                symbol=spec.symbol,
                timeframe=timeframe,
                candle_count=count,
                staleness_sec=staleness_sec,
                reasons=(),
            )

        return SanityResult(
            status="STALE_DATA" if is_stale_or_empty else "INVALID_DATA",
            passed=False,
            symbol=spec.symbol,
            timeframe=timeframe,
            candle_count=count,
            staleness_sec=staleness_sec,
            reasons=tuple(reasons),
        )


# ---------------------------------------------------------------------------
# 2. TimeMachineEngine — Fixed-Point 10,000-Path Seeded Monte Carlo + Replay
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HistoricalReplayResult:
    windows_tested: int
    target_first_pct: Decimal
    stop_first_pct: Decimal
    open_at_horizon_pct: Decimal
    expected_value_r: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "windows_tested": self.windows_tested,
            "target_first_pct": str(self.target_first_pct),
            "stop_first_pct": str(self.stop_first_pct),
            "open_at_horizon_pct": str(self.open_at_horizon_pct),
            "expected_value_r": str(self.expected_value_r),
        }


@dataclass(frozen=True)
class TimeMachineResult:
    symbol: str
    direction: str
    num_paths: int
    horizon_bars: int
    seed: int
    target_first_pct: Decimal
    stop_first_pct: Decimal
    open_at_horizon_pct: Decimal
    expected_value_r: Decimal
    gross_rr: Decimal
    net_rr: Decimal
    cost_per_unit: Decimal
    verdict: str  # "UNFAVORABLE" | "COIN_FLIP" | "SLIGHT_EDGE" | "FAVORABLE"
    historical_replay: HistoricalReplayResult
    elapsed_ms: int
    disclaimer_en: str = DISCLAIMER_EN
    disclaimer_ar: str = DISCLAIMER_AR

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "direction": self.direction,
            "num_paths": self.num_paths,
            "horizon_bars": self.horizon_bars,
            "seed": self.seed,
            "target_first_pct": str(self.target_first_pct),
            "stop_first_pct": str(self.stop_first_pct),
            "open_at_horizon_pct": str(self.open_at_horizon_pct),
            "expected_value_r": str(self.expected_value_r),
            "gross_rr": str(self.gross_rr),
            "net_rr": str(self.net_rr),
            "cost_per_unit": str(self.cost_per_unit),
            "verdict": self.verdict,
            "historical_replay": self.historical_replay.to_dict(),
            "elapsed_ms": self.elapsed_ms,
            "disclaimer_en": self.disclaimer_en,
            "disclaimer_ar": self.disclaimer_ar,
        }


def _classify_ev_verdict(ev_r: Decimal) -> str:
    if ev_r < Decimal("-0.05"):
        return "UNFAVORABLE"
    if ev_r < Decimal("0.05"):
        return "COIN_FLIP"
    if ev_r < Decimal("0.15"):
        return "SLIGHT_EDGE"
    return "FAVORABLE"


class TimeMachineEngine:
    """Fast deterministic Monte Carlo + rolling historical replay in scaled fixed-point `int`."""

    @staticmethod
    def _extract_fixed_point_returns(candles: Sequence[Candle]) -> tuple[list[int], list[int], list[int]]:
        """Extract per-bar (high, low, close) moves in scaled integer ppm relative to prior close."""
        r_highs: list[int] = []
        r_lows: list[int] = []
        r_closes: list[int] = []
        for i in range(1, len(candles)):
            prev_c = candles[i - 1].close
            bar = candles[i]
            if prev_c <= 0:
                continue
            r_highs.append(int((bar.high * RET_SCALE) // prev_c) - RET_SCALE)
            r_lows.append(int((bar.low * RET_SCALE) // prev_c) - RET_SCALE)
            r_closes.append(int((bar.close * RET_SCALE) // prev_c) - RET_SCALE)
        return r_highs, r_lows, r_closes

    @staticmethod
    def _run_historical_replay(
        *,
        candles: Sequence[Candle],
        is_long: bool,
        sl_ppm: int,
        tp_ppm: int,
        cost_ppm: int,
        horizon_bars: int,
        net_rr_scaled: int,
        net_risk_ppm: int,
    ) -> HistoricalReplayResult:
        """Slide across all 60-90d historical windows using the conservative SL-first intrabar rule."""
        total = len(candles)
        max_start = total - horizon_bars
        if max_start <= 0 or net_risk_ppm <= 0:
            zero = Decimal("0.00")
            return HistoricalReplayResult(0, zero, zero, zero, zero)

        # Pre-scale candle arrays once into fast ints
        highs = [int(c.high * PX_SCALE) for c in candles]
        lows = [int(c.low * PX_SCALE) for c in candles]
        closes = [int(c.close * PX_SCALE) for c in candles]

        tp_hits = 0
        sl_hits = 0
        open_hits = 0
        ev_sum_scaled = 0

        for start in range(max_start):
            entry_px = closes[start]
            if entry_px <= 0:
                continue
            cost_px = (entry_px * cost_ppm) // RET_SCALE
            half_cost = cost_px // 2
            if is_long:
                sl_px = (entry_px * (RET_SCALE - sl_ppm)) // RET_SCALE + half_cost
                tp_px = (entry_px * (RET_SCALE + tp_ppm)) // RET_SCALE + half_cost
            else:
                sl_px = (entry_px * (RET_SCALE + sl_ppm)) // RET_SCALE - half_cost
                tp_px = (entry_px * (RET_SCALE - tp_ppm)) // RET_SCALE - half_cost

            outcome = 0  # 0=open, 1=tp, -1=sl
            end_idx = start + horizon_bars
            for j in range(start + 1, end_idx + 1):
                if is_long:
                    # Conservative intrabar rule: if both SL and TP touch in the same bar, count SL first
                    if lows[j] <= sl_px:
                        outcome = -1
                        break
                    if highs[j] >= tp_px:
                        outcome = 1
                        break
                else:
                    if highs[j] >= sl_px:
                        outcome = -1
                        break
                    if lows[j] <= tp_px:
                        outcome = 1
                        break

            if outcome == 1:
                tp_hits += 1
                ev_sum_scaled += net_rr_scaled
            elif outcome == -1:
                sl_hits += 1
                ev_sum_scaled -= R_SCALE
            else:
                open_hits += 1
                final_px = closes[end_idx]
                net_pnl_px = (final_px - entry_px - cost_px) if is_long else (entry_px - final_px - cost_px)
                risk_px = max(1, (entry_px * net_risk_ppm) // RET_SCALE)
                r_scaled = (net_pnl_px * R_SCALE) // risk_px
                ev_sum_scaled += r_scaled

        n = tp_hits + sl_hits + open_hits
        if n == 0:
            zero = Decimal("0.00")
            return HistoricalReplayResult(0, zero, zero, zero, zero)

        tp_pct = (Decimal(tp_hits * 100) / Decimal(n)).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        sl_pct = (Decimal(sl_hits * 100) / Decimal(n)).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        open_pct = (Decimal("100.00") - tp_pct - sl_pct).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        ev_r = (Decimal(ev_sum_scaled) / Decimal(n * R_SCALE)).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        return HistoricalReplayResult(
            windows_tested=n,
            target_first_pct=tp_pct,
            stop_first_pct=sl_pct,
            open_at_horizon_pct=open_pct,
            expected_value_r=ev_r,
        )

    @classmethod
    def run(
        cls,
        *,
        symbol: str,
        candles: Sequence[Candle],
        direction: str,
        entry: Decimal,
        stop_loss: Decimal,
        take_profit: Decimal,
        horizon_bars: int = 24,
        num_paths: int = 10_000,
        seed: int = 42,
    ) -> TimeMachineResult:
        t0 = time.perf_counter_ns()
        spec = get_instrument_spec(symbol)
        dir_upper = str(direction or "").strip().upper()
        if dir_upper not in ("LONG", "SHORT"):
            raise ValueError(f"direction must be LONG or SHORT, got '{direction}'")
        if entry <= 0 or stop_loss <= 0 or take_profit <= 0:
            raise ValueError("entry, stop_loss, and take_profit must be strictly positive Decimals")
        if horizon_bars < 1 or num_paths < 1:
            raise ValueError("horizon_bars and num_paths must be >= 1")

        is_long = dir_upper == "LONG"
        gross_risk = (entry - stop_loss) if is_long else (stop_loss - entry)
        gross_reward = (take_profit - entry) if is_long else (entry - take_profit)
        if gross_risk <= 0 or gross_reward <= 0:
            raise ValueError("Invalid SL/TP placement for the chosen direction")

        cost_per_unit = round_trip_cost_per_unit(spec, entry)
        net_risk = gross_risk + cost_per_unit
        net_reward = gross_reward - cost_per_unit
        gross_rr = (gross_reward / gross_risk).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        net_rr = (net_reward / net_risk).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)

        r_highs, r_lows, r_closes = cls._extract_fixed_point_returns(candles)
        n_rets = len(r_closes)
        if n_rets < 1:
            raise ValueError("At least 2 candles are required to run TimeMachineEngine")

        # Integer fixed-point thresholds (relative to entry price in ppm, incorporating round-trip cost)
        sl_ppm = int((gross_risk * RET_SCALE) // entry)
        tp_ppm = int((gross_reward * RET_SCALE) // entry)
        cost_ppm = int((cost_per_unit * RET_SCALE) // entry)
        net_risk_ppm = max(1, sl_ppm + cost_ppm)
        net_rr_scaled = int((net_rr * R_SCALE).to_integral_value(rounding=ROUND_HALF_UP))

        # Effective barriers include conservative half-cost shift on entry & exit
        entry_int = RET_SCALE
        half_cost_ppm = cost_ppm // 2
        if is_long:
            sl_int = entry_int - sl_ppm + half_cost_ppm
            tp_int = entry_int + tp_ppm + half_cost_ppm
        else:
            sl_int = entry_int + sl_ppm - half_cost_ppm
            tp_int = entry_int - tp_ppm - half_cost_ppm

        # Fast seeded deterministic integer PRNG (64-bit LCG — zero float, reproducible across platforms)
        rng_state = (int(seed) & 0xFFFFFFFFFFFFFFFF) ^ 0x9E3779B97F4A7C15
        lcg_mult = 6364136223846793005
        lcg_inc = 1442695040888963407
        mask64 = 0xFFFFFFFFFFFFFFFF

        # Pre-compute multiplier arrays (RET_SCALE + r) so inner loop does 1 multiply + 1 floor-div
        m_highs = [RET_SCALE + r for r in r_highs]
        m_lows = [RET_SCALE + r for r in r_lows]
        m_closes = [RET_SCALE + r for r in r_closes]
        ret_scale_local = RET_SCALE
        r_scale_local = R_SCALE

        tp_hits = 0
        sl_hits = 0
        open_hits = 0
        ev_sum_scaled = 0

        if is_long:
            for _ in range(num_paths):
                px = entry_int
                hit = 0
                for _step in range(horizon_bars):
                    rng_state = (rng_state * lcg_mult + lcg_inc) & mask64
                    idx = (rng_state >> 32) % n_rets
                    # Conservative intrabar rule: check stop BEFORE target
                    if (px * m_lows[idx]) // ret_scale_local <= sl_int:
                        hit = -1
                        break
                    if (px * m_highs[idx]) // ret_scale_local >= tp_int:
                        hit = 1
                        break
                    px = (px * m_closes[idx]) // ret_scale_local
                if hit == 1:
                    tp_hits += 1
                    ev_sum_scaled += net_rr_scaled
                elif hit == -1:
                    sl_hits += 1
                    ev_sum_scaled -= r_scale_local
                else:
                    open_hits += 1
                    ev_sum_scaled += ((px - entry_int - cost_ppm) * r_scale_local) // net_risk_ppm
        else:
            for _ in range(num_paths):
                px = entry_int
                hit = 0
                for _step in range(horizon_bars):
                    rng_state = (rng_state * lcg_mult + lcg_inc) & mask64
                    idx = (rng_state >> 32) % n_rets
                    # Conservative intrabar rule: check stop BEFORE target
                    if (px * m_highs[idx]) // ret_scale_local >= sl_int:
                        hit = -1
                        break
                    if (px * m_lows[idx]) // ret_scale_local <= tp_int:
                        hit = 1
                        break
                    px = (px * m_closes[idx]) // ret_scale_local
                if hit == 1:
                    tp_hits += 1
                    ev_sum_scaled += net_rr_scaled
                elif hit == -1:
                    sl_hits += 1
                    ev_sum_scaled -= r_scale_local
                else:
                    open_hits += 1
                    ev_sum_scaled += ((entry_int - px - cost_ppm) * r_scale_local) // net_risk_ppm

        tp_pct = (Decimal(tp_hits * 100) / Decimal(num_paths)).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        sl_pct = (Decimal(sl_hits * 100) / Decimal(num_paths)).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        open_pct = (Decimal("100.00") - tp_pct - sl_pct).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        ev_r = (Decimal(ev_sum_scaled) / Decimal(num_paths * R_SCALE)).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)

        hist_replay = cls._run_historical_replay(
            candles=candles,
            is_long=is_long,
            sl_ppm=sl_ppm,
            tp_ppm=tp_ppm,
            cost_ppm=cost_ppm,
            horizon_bars=horizon_bars,
            net_rr_scaled=net_rr_scaled,
            net_risk_ppm=net_risk_ppm,
        )

        elapsed_ms = max(0, (time.perf_counter_ns() - t0) // 1_000_000)
        return TimeMachineResult(
            symbol=spec.symbol,
            direction=dir_upper,
            num_paths=num_paths,
            horizon_bars=horizon_bars,
            seed=seed,
            target_first_pct=tp_pct,
            stop_first_pct=sl_pct,
            open_at_horizon_pct=open_pct,
            expected_value_r=ev_r,
            gross_rr=gross_rr,
            net_rr=net_rr,
            cost_per_unit=cost_per_unit,
            verdict=_classify_ev_verdict(ev_r),
            historical_replay=hist_replay,
            elapsed_ms=elapsed_ms,
        )


# ---------------------------------------------------------------------------
# 3. RiskSizer — Exact Decimal Position Sizing & Hard Risk Controls
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RiskSizeResult:
    symbol: str
    direction: str
    verdict: str  # "PASS" | "BLOCK"
    block_reasons: tuple[str, ...]
    position_size: Decimal
    unit_label: str
    notional_usd: Decimal
    effective_leverage: Decimal
    max_leverage: Decimal
    planned_risk_usd: Decimal
    actual_risk_usd: Decimal
    gross_rr: Decimal
    net_rr: Decimal
    cost_per_unit: Decimal
    disclaimer_en: str = DISCLAIMER_EN
    disclaimer_ar: str = DISCLAIMER_AR

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "direction": self.direction,
            "verdict": self.verdict,
            "block_reasons": list(self.block_reasons),
            "position_size": str(self.position_size),
            "unit_label": self.unit_label,
            "notional_usd": str(self.notional_usd),
            "effective_leverage": str(self.effective_leverage),
            "max_leverage": str(self.max_leverage),
            "planned_risk_usd": str(self.planned_risk_usd),
            "actual_risk_usd": str(self.actual_risk_usd),
            "gross_rr": str(self.gross_rr),
            "net_rr": str(self.net_rr),
            "cost_per_unit": str(self.cost_per_unit),
            "disclaimer_en": self.disclaimer_en,
            "disclaimer_ar": self.disclaimer_ar,
        }


class RiskSizer:
    """Exact Decimal position sizer rounded strictly ROUND_DOWN to instrument step_size."""

    MIN_NET_RR: Decimal = Decimal("1.2")

    @classmethod
    def evaluate(
        cls,
        *,
        symbol: str,
        balance_usd: Decimal,
        risk_pct: Decimal,
        entry: Decimal,
        stop_loss: Decimal,
        take_profit: Decimal,
        daily_loss_pct: Decimal = Decimal("0"),
        max_daily_loss_pct: Decimal = Decimal("3.0"),
        event_blackout: bool = False,
    ) -> RiskSizeResult:
        spec = get_instrument_spec(symbol)
        reasons: list[str] = []

        if event_blackout:
            reasons.append("EVENT_BLACKOUT")
        if daily_loss_pct >= max_daily_loss_pct:
            reasons.append("DAILY_LOSS_LIMIT_EXCEEDED")

        if balance_usd <= 0 or risk_pct <= 0 or risk_pct > Decimal("100") or entry <= 0 or stop_loss <= 0 or take_profit <= 0:
            reasons.append("INVALID_INPUTS")
            return RiskSizeResult(
                symbol=spec.symbol,
                direction="INVALID",
                verdict="BLOCK",
                block_reasons=tuple(reasons),
                position_size=Decimal("0").quantize(spec.step_size),
                unit_label=spec.unit_label,
                notional_usd=Decimal("0.00"),
                effective_leverage=Decimal("0.00"),
                max_leverage=spec.max_leverage,
                planned_risk_usd=Decimal("0.00"),
                actual_risk_usd=Decimal("0.00"),
                gross_rr=Decimal("0.00"),
                net_rr=Decimal("0.00"),
                cost_per_unit=Decimal("0").quantize(cost_quant(spec)),
            )

        if take_profit > entry > stop_loss:
            direction = "LONG"
            gross_risk = entry - stop_loss
            gross_reward = take_profit - entry
        elif take_profit < entry < stop_loss:
            direction = "SHORT"
            gross_risk = stop_loss - entry
            gross_reward = entry - take_profit
        else:
            reasons.append("INVALID_PRICE_LEVELS")
            return RiskSizeResult(
                symbol=spec.symbol,
                direction="INVALID",
                verdict="BLOCK",
                block_reasons=tuple(reasons),
                position_size=Decimal("0").quantize(spec.step_size),
                unit_label=spec.unit_label,
                notional_usd=Decimal("0.00"),
                effective_leverage=Decimal("0.00"),
                max_leverage=spec.max_leverage,
                planned_risk_usd=Decimal("0.00"),
                actual_risk_usd=Decimal("0.00"),
                gross_rr=Decimal("0.00"),
                net_rr=Decimal("0.00"),
                cost_per_unit=round_trip_cost_per_unit(spec, entry),
            )

        cost = round_trip_cost_per_unit(spec, entry)
        net_risk_per_unit = gross_risk + cost
        net_reward_per_unit = gross_reward - cost

        gross_rr = (gross_reward / gross_risk).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        net_rr = (net_reward_per_unit / net_risk_per_unit).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        if net_rr < cls.MIN_NET_RR:
            reasons.append(f"NET_RR_BELOW_MIN:{net_rr}<{cls.MIN_NET_RR}")

        planned_risk_usd = (balance_usd * risk_pct / Decimal("100")).quantize(QUANT_2DP, rounding=ROUND_DOWN)
        risk_per_contract = net_risk_per_unit * spec.contract_multiplier
        raw_qty = planned_risk_usd / risk_per_contract
        # Strictly ROUND_DOWN to valid step_size so actual risk never exceeds planned budget
        qty = raw_qty.quantize(spec.step_size, rounding=ROUND_DOWN)

        if qty < spec.min_qty:
            reasons.append(f"SIZE_BELOW_MIN_STEP:{qty}<{spec.min_qty}")

        notional_usd = (qty * spec.contract_multiplier * entry).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        effective_leverage = (notional_usd / balance_usd).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        actual_risk_usd = (qty * risk_per_contract).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)

        if effective_leverage > spec.max_leverage:
            reasons.append(f"LEVERAGE_EXCEEDS_CAP:{effective_leverage}x>{spec.max_leverage}x")

        verdict = "PASS" if not reasons else "BLOCK"
        return RiskSizeResult(
            symbol=spec.symbol,
            direction=direction,
            verdict=verdict,
            block_reasons=tuple(reasons),
            position_size=qty if verdict == "PASS" else qty,
            unit_label=spec.unit_label,
            notional_usd=notional_usd,
            effective_leverage=effective_leverage,
            max_leverage=spec.max_leverage,
            planned_risk_usd=planned_risk_usd,
            actual_risk_usd=actual_risk_usd,
            gross_rr=gross_rr,
            net_rr=net_rr,
            cost_per_unit=cost,
        )
