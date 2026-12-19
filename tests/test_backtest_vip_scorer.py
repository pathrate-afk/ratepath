"""Offline Unit Tests for Walk-Forward VIP Quant Backtester (Phase 02 — Zero Network)."""

from __future__ import annotations

from decimal import Decimal

from scripts.backtest_vip_scorer import (
    FOUR_HOURS_SECONDS,
    OHLCBar,
    SignalEvent,
    compute_baselines,
    evaluate_trade_outcome,
    generate_walk_forward_signals,
    wilson_lower_bound_95,
)


def _make_trending_btc_bars(
    count: int = 120,
    start_ts: int = 1_700_000_000,
    step_seconds: int = FOUR_HOURS_SECONDS,
) -> list[OHLCBar]:
    """Build deterministic accelerating wave BTC 4h bars triggering standalone VIP (EMA+RSI+MACD)."""
    bars: list[OHLCBar] = []
    price = Decimal("50000.00")
    for i in range(count):
        ts = start_ts + i * step_seconds
        if i < 45:
            # Flat consolidation so EMA50 stays anchored near 50,000
            close = price + Decimal((i % 2) * 50)
        else:
            # Accelerating sawtooth waves (strong MACD_hist >= 0.05% of price, RSI in [54, 69])
            step = (i - 45) % 4
            if step in (0, 1, 2):
                price = (price + Decimal("420.00")).quantize(Decimal("0.01"))
            else:
                price = (price - Decimal("620.00")).quantize(Decimal("0.01"))
            close = price
        open_p = bars[-1].close if bars else close
        hi = max(open_p, close) + Decimal("80.00")
        lo = min(open_p, close) - Decimal("80.00")
        bars.append(OHLCBar(ts=ts, open=open_p, high=hi, low=lo, close=close))
    return bars


def test_wilson_lower_bound_7_of_10() -> None:
    """1. Wilson 95% lower bound for hits=7, n=10 must equal 0.3968 (4dp)."""
    assert wilson_lower_bound_95(hits=7, n=10) == Decimal("0.3968")


def test_high_low_conservative_same_bar_both_touched_is_miss() -> None:
    """2. A single candle touching both target and invalidation must grade as `miss`."""
    entry = Decimal("100.00")
    target = Decimal("110.00")
    invalidation = Decimal("95.00")
    bar = OHLCBar(
        ts=1_700_003_600,
        open=Decimal("100.00"),
        high=Decimal("112.00"),  # touches target >= 110
        low=Decimal("94.00"),    # ALSO touches invalidation <= 95
        close=Decimal("111.00"),
    )
    res = evaluate_trade_outcome(
        asset="BTC",
        direction="bullish",
        entry=entry,
        target=target,
        invalidation=invalidation,
        future_bars=[bar],
        expiry_ts=1_700_010_000,
        eval_mode="high_low_conservative",
        cost=Decimal("0"),
    )
    assert res is not None
    outcome, r_gross, _cost, _risk_r, r_net, _rr_net, _exit_ts, _exit_px = res
    assert outcome == "miss"
    assert r_gross == Decimal("-1")
    assert r_net == Decimal("-1")


def test_cost_deduction_matches_exact_r_formula() -> None:
    """3. Round-trip cost reduces net R by exact `cost / R` across hit, miss, and expired."""
    entry = Decimal("100")
    target = Decimal("120")       # reward = 20
    invalidation = Decimal("90")  # R = 10 -> hit gross_R = 2.0
    cost = Decimal("1")           # cost / R = 0.1

    # Hit: gross=2.0, net=1.9
    hit_bar = OHLCBar(ts=3600, open=Decimal("100"), high=Decimal("121"), low=Decimal("99"), close=Decimal("120"))
    res_hit = evaluate_trade_outcome(
        asset="ETH",
        direction="bullish",
        entry=entry,
        target=target,
        invalidation=invalidation,
        future_bars=[hit_bar],
        expiry_ts=7200,
        eval_mode="high_low_conservative",
        cost=cost,
    )
    assert res_hit is not None
    assert res_hit[0] == "hit"
    assert res_hit[1] == Decimal("2")
    assert res_hit[4] == Decimal("1.9")
    # RR_net = (20 - 1) / (10 + 1) = 19 / 11
    assert res_hit[5] == Decimal("19") / Decimal("11")

    # Miss: gross=-1.0, net=-1.1
    miss_bar = OHLCBar(ts=3600, open=Decimal("100"), high=Decimal("101"), low=Decimal("89"), close=Decimal("90"))
    res_miss = evaluate_trade_outcome(
        asset="ETH",
        direction="bullish",
        entry=entry,
        target=target,
        invalidation=invalidation,
        future_bars=[miss_bar],
        expiry_ts=7200,
        eval_mode="high_low_conservative",
        cost=cost,
    )
    assert res_miss is not None
    assert res_miss[0] == "miss"
    assert res_miss[4] == Decimal("-1.1")

    # Expired: close=105 -> gross=+0.5, net=+0.4
    exp_bar = OHLCBar(ts=3600, open=Decimal("100"), high=Decimal("106"), low=Decimal("98"), close=Decimal("105"))
    res_exp = evaluate_trade_outcome(
        asset="ETH",
        direction="bullish",
        entry=entry,
        target=target,
        invalidation=invalidation,
        future_bars=[exp_bar],
        expiry_ts=7200,
        eval_mode="high_low_conservative",
        cost=cost,
    )
    assert res_exp is not None
    assert res_exp[0] == "expired"
    assert res_exp[1] == Decimal("0.5")
    assert res_exp[4] == Decimal("0.4")


def test_cooldown_enforces_24h_spacing_for_short_term_vip() -> None:
    """4. Consecutive short-term signals on the same asset within 24h must emit only one."""
    from scripts.backtest_vip_scorer import evaluate_bar_vip_candidates

    bars = _make_trending_btc_bars(count=120)
    closes = [b.close for b in bars]
    raw_qualifying_ts: list[int] = []
    for t in range(64, len(bars) - 12):
        cands = evaluate_bar_vip_candidates(
            asset="BTC",
            window_closes=closes[t - 64 : t + 1],
            track="standalone",
        )
        if any(c.get("horizon") == "short_term_scalp" for c in cands):
            raw_qualifying_ts.append(bars[t].ts)

    # Confirm raw consecutive qualifying bars exist within 24h (< 86400s) before cooldown filtering
    assert any(
        (b - a) < 86400 for a, b in zip(raw_qualifying_ts, raw_qualifying_ts[1:])
    ), "Synthetic series must contain consecutive qualifying bars within 24h"

    sig_map = generate_walk_forward_signals(
        asset="BTC",
        bars=bars,
        version="A",
        track="standalone",
        window_size=65,
    )
    st_signals = sig_map["short_term_scalp"]
    assert len(st_signals) >= 2, "Synthetic trend must emit at least two short-term VIP signals"
    assert len(st_signals) < len(raw_qualifying_ts)
    for prev, curr in zip(st_signals, st_signals[1:]):
        assert (curr.ts - prev.ts) >= 86400


def test_no_lookahead_mutating_bar_after_t_does_not_change_signal_at_t() -> None:
    """5. Modifying any candle strictly after bar `t` must not alter the signal generated at `t`."""
    bars_orig = _make_trending_btc_bars(count=120)
    sig_orig = generate_walk_forward_signals(
        asset="BTC",
        bars=bars_orig,
        version="A",
        track="standalone",
        window_size=65,
    )["short_term_scalp"]
    assert sig_orig, "Expected at least one signal in synthetic series"

    first_sig = sig_orig[0]
    t = first_sig.bar_index
    assert t + 1 < len(bars_orig)

    # Mutate candle t+1 dramatically (crash by 50%) — must NOT affect signal at bar t
    bars_mut = list(bars_orig)
    future_bar = bars_mut[t + 1]
    bars_mut[t + 1] = OHLCBar(
        ts=future_bar.ts,
        open=future_bar.open,
        high=future_bar.open,
        low=Decimal("10000.00"),
        close=Decimal("10000.00"),
    )

    sig_mut = generate_walk_forward_signals(
        asset="BTC",
        bars=bars_mut,
        version="A",
        track="standalone",
        window_size=65,
    )["short_term_scalp"]
    assert sig_mut
    assert sig_mut[0] == first_sig


def test_random_baseline_is_deterministic_with_seed_42() -> None:
    """6. Two invocations of `compute_baselines` with seed=42 produce identical random output."""
    bars = _make_trending_btc_bars(count=120)
    signals = generate_walk_forward_signals(
        asset="BTC",
        bars=bars,
        version="A",
        track="standalone",
        window_size=65,
    )["short_term_scalp"]
    assert len(signals) >= 2

    run_1 = compute_baselines(
        signals=signals,
        bars=bars,
        eval_mode="high_low_conservative",
        strategy_expectancy=Decimal("0.2500"),
        seed=42,
        iterations=1000,
    )
    run_2 = compute_baselines(
        signals=signals,
        bars=bars,
        eval_mode="high_low_conservative",
        strategy_expectancy=Decimal("0.2500"),
        seed=42,
        iterations=1000,
    )
    assert run_1 == run_2
    assert isinstance(run_1["random"]["mean_expectancy_R_net"], str)
    assert isinstance(run_1["random"]["strategy_percentile"], str)
