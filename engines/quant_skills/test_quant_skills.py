"""Offline Unit & Performance Tests for RatePath Quant Skills (Stdlib Only).

Run with:
    python -m unittest discover -s engines/quant_skills -v
"""

from __future__ import annotations

import json
import time
import unittest
from decimal import Decimal
from typing import Any, Mapping

from engines.quant_skills.conviction_gate import (
    CONVICTION_THRESHOLD,
    ConvictionGate,
    EconomicEvent,
    is_in_event_blackout,
)
from engines.quant_skills.provider import (
    Candle,
    DerivativesContext,
    MarketDataProvider,
    MarketSnapshot,
)
from engines.quant_skills.quant_engine import (
    DISCLAIMER_AR,
    DISCLAIMER_EN,
    RiskSizer,
    SanityGuard,
    TimeMachineEngine,
)

BASE_NOW_UTC: int = 1_766_000_000


def _build_fixture_candles(
    *,
    count: int,
    step_sec: int,
    end_ts: int,
    start_price: Decimal,
    drift_per_bar: Decimal,
    wave_amp: Decimal,
    wick_amp: Decimal,
) -> tuple[Candle, ...]:
    """Build deterministic offline historical OHLCV bars using pure Decimal arithmetic."""
    bars: list[Candle] = []
    start_ts = end_ts - (count - 1) * step_sec
    prev_close = start_price
    # Deterministic small cyclical pattern (zero floats, zero randomness)
    cycle = (
        Decimal("0.4"),
        Decimal("0.9"),
        Decimal("0.2"),
        Decimal("-0.5"),
        Decimal("0.7"),
        Decimal("-0.3"),
        Decimal("0.6"),
        Decimal("-0.2"),
    )
    for i in range(count):
        ts = start_ts + i * step_sec
        open_px = prev_close
        delta = drift_per_bar + (wave_amp * cycle[i % len(cycle)])
        close_px = max(Decimal("1"), (open_px + delta).quantize(Decimal("0.01")))
        hi_body = open_px if open_px >= close_px else close_px
        lo_body = open_px if open_px <= close_px else close_px
        high_px = (hi_body + wick_amp).quantize(Decimal("0.01"))
        low_px = max(Decimal("0.50"), (lo_body - wick_amp).quantize(Decimal("0.01")))
        bars.append(
            Candle(
                ts=ts,
                open=open_px,
                high=high_px,
                low=low_px,
                close=close_px,
                volume=Decimal(1000 + (i % 50) * 10),
            )
        )
        prev_close = close_px
    return tuple(bars)


def _build_choppy_candles(
    *,
    count: int,
    step_sec: int,
    end_ts: int,
    anchor: Decimal,
    amp: Decimal,
) -> tuple[Candle, ...]:
    """Build mean-reverting noisy range bars (negative EV after fees/spread)."""
    bars: list[Candle] = []
    start_ts = end_ts - (count - 1) * step_sec
    pattern = (Decimal("1"), Decimal("-1"), Decimal("0.5"), Decimal("-0.5"))
    prev_close = anchor
    for i in range(count):
        ts = start_ts + i * step_sec
        open_px = prev_close
        close_px = (anchor + amp * pattern[i % len(pattern)]).quantize(Decimal("0.01"))
        hi = max(open_px, close_px) + amp
        lo = min(open_px, close_px) - amp
        bars.append(Candle(ts=ts, open=open_px, high=hi, low=lo, close=close_px, volume=Decimal("500")))
        prev_close = close_px
    return tuple(bars)


class TestMarketDataProvider(unittest.TestCase):
    def test_btcusdt_bybit_primary_and_okx_fallback(self) -> None:
        # 1. Bybit primary returns newest-first millisecond klines -> sorted ascending UTC seconds
        def mock_bybit(url: str, _headers: Mapping[str, str], _timeout: float) -> dict[str, Any]:
            if "api.bybit.com/v5/market/kline" in url:
                return {
                    "retCode": 0,
                    "result": {
                        "list": [
                            [str((BASE_NOW_UTC - 60) * 1000), "68100", "68250", "68050", "68200", "12.5"],
                            [str((BASE_NOW_UTC - 960) * 1000), "68000", "68150", "67950", "68100", "10.2"],
                        ]
                    },
                }
            if "funding/history" in url:
                return {"retCode": 0, "result": {"list": [{"fundingRate": "0.0001"}]}}
            if "open-interest" in url:
                return {"retCode": 0, "result": {"list": [{"openInterest": "48500.25"}]}}
            raise AssertionError(f"Unexpected URL: {url}")

        provider = MarketDataProvider(http_get=mock_bybit, now_fn=lambda: BASE_NOW_UTC)
        snap = provider.fetch_btcusdt()
        self.assertEqual(snap.source, "bybit_v5")
        self.assertEqual(len(snap.candles_15m), 2)
        self.assertLess(snap.candles_15m[0].ts, snap.candles_15m[1].ts)
        self.assertEqual(snap.candles_15m[1].close, Decimal("68200"))
        self.assertEqual(snap.derivatives.funding_rate, Decimal("0.0001"))
        self.assertEqual(snap.derivatives.open_interest, Decimal("48500.25"))

        # 2. When Bybit times out, provider transparently falls back to OKX public API
        def mock_bybit_down_okx_up(url: str, _headers: Mapping[str, str], _timeout: float) -> dict[str, Any]:
            if "api.bybit.com" in url:
                raise TimeoutError("Bybit timed out")
            if "okx.com/api/v5/market/candles" in url:
                return {
                    "code": "0",
                    "data": [
                        [str((BASE_NOW_UTC - 60) * 1000), "68100", "68300", "68000", "68250", "20.0"],
                        [str((BASE_NOW_UTC - 960) * 1000), "67950", "68120", "67900", "68100", "18.0"],
                    ],
                }
            if "okx.com/api/v5/public/funding-rate" in url:
                return {"code": "0", "data": [{"fundingRate": "-0.00005"}]}
            if "okx.com/api/v5/public/open-interest" in url:
                return {"code": "0", "data": [{"oiCcy": "31200.5"}]}
            raise AssertionError(f"Unexpected URL: {url}")

        fallback_provider = MarketDataProvider(http_get=mock_bybit_down_okx_up, now_fn=lambda: BASE_NOW_UTC)
        snap_okx = fallback_provider.fetch_btcusdt()
        self.assertEqual(snap_okx.source, "okx_v5")
        self.assertEqual(snap_okx.candles_15m[-1].close, Decimal("68250"))
        self.assertEqual(snap_okx.derivatives.funding_rate, Decimal("-0.00005"))

    def test_xauusd_twelvedata_and_oanda_and_graceful_failure(self) -> None:
        def mock_td(url: str, _headers: Mapping[str, str], _timeout: float) -> dict[str, Any]:
            self.assertIn("api.twelvedata.com", url)
            return {
                "status": "ok",
                "values": [
                    {"datetime": "2026-12-18 12:00:00", "open": "2650.00", "high": "2654.50", "low": "2649.10", "close": "2653.20"},
                    {"datetime": "2026-12-18 11:45:00", "open": "2648.00", "high": "2651.00", "low": "2647.50", "close": "2650.00"},
                ],
            }

        p_td = MarketDataProvider(http_get=mock_td, twelvedata_api_key="test_td_key", now_fn=lambda: BASE_NOW_UTC)
        s_td = p_td.fetch_xauusd()
        self.assertEqual(s_td.source, "twelvedata")
        self.assertEqual(s_td.candles_15m[-1].close, Decimal("2653.20"))
        self.assertLess(s_td.candles_15m[0].ts, s_td.candles_15m[1].ts)

        def mock_oanda(url: str, headers: Mapping[str, str], _timeout: float) -> dict[str, Any]:
            self.assertIn("api-fxpractice.oanda.com", url)
            self.assertEqual(headers.get("Authorization"), "Bearer test_oanda_key")
            return {
                "candles": [
                    {"time": f"{BASE_NOW_UTC - 900}.000000000", "volume": 120, "mid": {"o": "2649.0", "h": "2652.0", "l": "2648.5", "c": "2651.0"}},
                    {"time": f"{BASE_NOW_UTC - 120}.000000000", "volume": 140, "mid": {"o": "2651.0", "h": "2655.0", "l": "2650.2", "c": "2654.0"}},
                ]
            }

        p_oa = MarketDataProvider(http_get=mock_oanda, twelvedata_api_key="", oanda_api_key="test_oanda_key", now_fn=lambda: BASE_NOW_UTC)
        s_oa = p_oa.fetch_xauusd()
        self.assertEqual(s_oa.source, "oanda_v20_practice")
        self.assertEqual(s_oa.candles_15m[-1].close, Decimal("2654.0"))

        # Graceful failure when no key is configured (returns empty snapshot without crashing)
        p_empty = MarketDataProvider(twelvedata_api_key="", oanda_api_key="", now_fn=lambda: BASE_NOW_UTC)
        s_empty = p_empty.fetch_xauusd()
        self.assertEqual(s_empty.source, "unavailable")
        self.assertEqual(len(s_empty.candles_15m), 0)
        self.assertIn("no_xauusd_api_key_configured", s_empty.errors)


class TestSanityGuard(unittest.TestCase):
    def test_valid_and_stale_thresholds(self) -> None:
        btc_fresh = _build_fixture_candles(
            count=60, step_sec=900, end_ts=BASE_NOW_UTC - 120,
            start_price=Decimal("65000"), drift_per_bar=Decimal("25"),
            wave_amp=Decimal("40"), wick_amp=Decimal("30"),
        )
        res_ok = SanityGuard.validate(symbol="BTCUSDT", candles=btc_fresh, now_utc=BASE_NOW_UTC)
        self.assertEqual(res_ok.status, "PASS")
        self.assertTrue(res_ok.passed)

        # BTCUSDT stale > 300s must fail closed with STALE_DATA
        btc_stale = _build_fixture_candles(
            count=60, step_sec=900, end_ts=BASE_NOW_UTC - 301,
            start_price=Decimal("65000"), drift_per_bar=Decimal("25"),
            wave_amp=Decimal("40"), wick_amp=Decimal("30"),
        )
        res_btc_stale = SanityGuard.validate(symbol="BTCUSDT", candles=btc_stale, now_utc=BASE_NOW_UTC)
        self.assertEqual(res_btc_stale.status, "STALE_DATA")
        self.assertFalse(res_btc_stale.passed)

        # XAUUSD stale > 900s must fail closed with STALE_DATA
        xau_stale = _build_fixture_candles(
            count=60, step_sec=900, end_ts=BASE_NOW_UTC - 901,
            start_price=Decimal("2600"), drift_per_bar=Decimal("0.8"),
            wave_amp=Decimal("1.5"), wick_amp=Decimal("1.2"),
        )
        res_xau_stale = SanityGuard.validate(symbol="XAUUSD", candles=xau_stale, now_utc=BASE_NOW_UTC)
        self.assertEqual(res_xau_stale.status, "STALE_DATA")
        self.assertFalse(res_xau_stale.passed)

    def test_rejects_broken_ohlc_non_monotonic_and_abnormal_spike(self) -> None:
        base = list(
            _build_fixture_candles(
                count=40, step_sec=900, end_ts=BASE_NOW_UTC - 60,
                start_price=Decimal("2650"), drift_per_bar=Decimal("0.5"),
                wave_amp=Decimal("1.0"), wick_amp=Decimal("1.0"),
            )
        )
        # Broken OHLC: high < close
        bad_ohlc = list(base)
        b = bad_ohlc[10]
        bad_ohlc[10] = Candle(ts=b.ts, open=b.open, high=b.close - Decimal("1"), low=b.low, close=b.close, volume=b.volume)
        r1 = SanityGuard.validate(symbol="XAUUSD", candles=bad_ohlc, now_utc=BASE_NOW_UTC)
        self.assertFalse(r1.passed)
        self.assertTrue(any("INCONSISTENT_OHLC" in s for s in r1.reasons))

        # Non-monotonic timestamp
        bad_ts = list(base)
        bad_ts[15] = Candle(ts=bad_ts[14].ts, open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume)
        r2 = SanityGuard.validate(symbol="XAUUSD", candles=bad_ts, now_utc=BASE_NOW_UTC)
        self.assertFalse(r2.passed)
        self.assertTrue(any("NON_MONOTONIC_TS" in s for s in r2.reasons))

        # Abnormal 10% single-bar Gold spike (> 5% cap)
        bad_spike = list(base)
        prev = bad_spike[19]
        spiked_close = (prev.close * Decimal("1.10")).quantize(Decimal("0.01"))
        bad_spike[20] = Candle(
            ts=bad_spike[20].ts,
            open=prev.close,
            high=spiked_close,
            low=prev.close,
            close=spiked_close,
            volume=prev.volume,
        )
        r3 = SanityGuard.validate(symbol="XAUUSD", candles=bad_spike, now_utc=BASE_NOW_UTC)
        self.assertFalse(r3.passed)
        self.assertTrue(any("ABNORMAL_CLOSE_SPIKE" in s for s in r3.reasons))


class TestRiskSizer(unittest.TestCase):
    def test_exact_decimal_round_down_gold_and_btc(self) -> None:
        # XAUUSD: balance $10,000, risk 1% ($100), entry 2650, SL 2630 (gross risk $20 + $0.40 cost = $20.40/oz)
        # 1 lot = 100 oz -> risk/lot = $2,040 -> raw = 100 / 2040 = 0.049019... -> MUST ROUND_DOWN to 0.04 lots!
        res_gold = RiskSizer.evaluate(
            symbol="XAUUSD",
            balance_usd=Decimal("10000"),
            risk_pct=Decimal("1.0"),
            entry=Decimal("2650.00"),
            stop_loss=Decimal("2630.00"),
            take_profit=Decimal("2695.00"),
        )
        self.assertEqual(res_gold.verdict, "PASS")
        self.assertEqual(res_gold.position_size, Decimal("0.04"))
        self.assertEqual(res_gold.unit_label, "lots")
        self.assertLessEqual(res_gold.actual_risk_usd, res_gold.planned_risk_usd)
        self.assertLessEqual(res_gold.effective_leverage, Decimal("10"))

        # BTCUSDT: balance $10,000, risk 1% ($100), entry 68000, SL 67000
        # round-trip cost = 68000 * 12 / 10000 = $81.60 -> net risk = $1081.60/BTC
        # raw = 100 / 1081.60 = 0.0924556... -> MUST ROUND_DOWN to 0.0924 BTC!
        res_btc = RiskSizer.evaluate(
            symbol="BTCUSDT",
            balance_usd=Decimal("10000"),
            risk_pct=Decimal("1.0"),
            entry=Decimal("68000"),
            stop_loss=Decimal("67000"),
            take_profit=Decimal("70500"),
        )
        self.assertEqual(res_btc.verdict, "PASS")
        self.assertEqual(res_btc.position_size, Decimal("0.0924"))
        self.assertEqual(res_btc.unit_label, "BTC")
        self.assertLessEqual(res_btc.actual_risk_usd, res_btc.planned_risk_usd)
        self.assertLessEqual(res_btc.effective_leverage, Decimal("3"))

    def test_risk_sizer_hard_blocks(self) -> None:
        # 1. Net R:R < 1.2 blocked (even when gross R:R = 1.21)
        low_rr = RiskSizer.evaluate(
            symbol="BTCUSDT",
            balance_usd=Decimal("10000"),
            risk_pct=Decimal("1.0"),
            entry=Decimal("68000"),
            stop_loss=Decimal("67500"),
            take_profit=Decimal("68605"),
        )
        self.assertEqual(low_rr.verdict, "BLOCK")
        self.assertTrue(any("NET_RR_BELOW_MIN" in r for r in low_rr.block_reasons))

        # 2. Leverage exceeds cap (BTC > 3x: very tight SL with high risk%)
        high_lev = RiskSizer.evaluate(
            symbol="BTCUSDT",
            balance_usd=Decimal("10000"),
            risk_pct=Decimal("2.0"),
            entry=Decimal("68000"),
            stop_loss=Decimal("67800"),
            take_profit=Decimal("68600"),
        )
        self.assertEqual(high_lev.verdict, "BLOCK")
        self.assertTrue(any("LEVERAGE_EXCEEDS_CAP" in r for r in high_lev.block_reasons))

        # 3. Daily loss limit exceeded
        daily_stop = RiskSizer.evaluate(
            symbol="XAUUSD",
            balance_usd=Decimal("10000"),
            risk_pct=Decimal("1.0"),
            entry=Decimal("2650"),
            stop_loss=Decimal("2630"),
            take_profit=Decimal("2700"),
            daily_loss_pct=Decimal("3.0"),
            max_daily_loss_pct=Decimal("3.0"),
        )
        self.assertEqual(daily_stop.verdict, "BLOCK")
        self.assertIn("DAILY_LOSS_LIMIT_EXCEEDED", daily_stop.block_reasons)

        # 4. Event blackout active
        ev_block = RiskSizer.evaluate(
            symbol="XAUUSD",
            balance_usd=Decimal("10000"),
            risk_pct=Decimal("1.0"),
            entry=Decimal("2650"),
            stop_loss=Decimal("2630"),
            take_profit=Decimal("2700"),
            event_blackout=True,
        )
        self.assertEqual(ev_block.verdict, "BLOCK")
        self.assertIn("EVENT_BLACKOUT", ev_block.block_reasons)


class TestTimeMachineEngine(unittest.TestCase):
    def test_conservative_intrabar_sl_first_rule(self) -> None:
        # Every bar sweeps BOTH -5% low and +5% high -> conservative rule MUST count SL first 100% of the time!
        bars: list[Candle] = []
        for i in range(60):
            bars.append(
                Candle(
                    ts=BASE_NOW_UTC - (60 - i) * 900,
                    open=Decimal("100.00"),
                    high=Decimal("105.00"),
                    low=Decimal("95.00"),
                    close=Decimal("100.00"),
                    volume=Decimal("1000"),
                )
            )
        res = TimeMachineEngine.run(
            symbol="XAUUSD",
            candles=bars,
            direction="LONG",
            entry=Decimal("100.00"),
            stop_loss=Decimal("98.00"),
            take_profit=Decimal("102.00"),
            horizon_bars=10,
            num_paths=1_000,
            seed=7,
        )
        self.assertEqual(res.stop_first_pct, Decimal("100.00"))
        self.assertEqual(res.target_first_pct, Decimal("0.00"))
        self.assertEqual(res.historical_replay.stop_first_pct, Decimal("100.00"))

    def test_10000_paths_reproducibility_and_under_1_second_performance(self) -> None:
        # 540 x 4H bars = 90 full days of real-structured historical data
        btc_4h = _build_fixture_candles(
            count=540, step_sec=14400, end_ts=BASE_NOW_UTC - 60,
            start_price=Decimal("58000"), drift_per_bar=Decimal("18"),
            wave_amp=Decimal("240"), wick_amp=Decimal("160"),
        )
        entry_btc = btc_4h[-1].close
        t0 = time.perf_counter()
        res1 = TimeMachineEngine.run(
            symbol="BTCUSDT",
            candles=btc_4h,
            direction="LONG",
            entry=entry_btc,
            stop_loss=entry_btc - Decimal("900"),
            take_profit=entry_btc + Decimal("2100"),
            horizon_bars=24,
            num_paths=10_000,
            seed=2026,
        )
        wall_btc = time.perf_counter() - t0

        res2 = TimeMachineEngine.run(
            symbol="BTCUSDT",
            candles=btc_4h,
            direction="LONG",
            entry=entry_btc,
            stop_loss=entry_btc - Decimal("900"),
            take_profit=entry_btc + Decimal("2100"),
            horizon_bars=24,
            num_paths=10_000,
            seed=2026,
        )
        # Reproducible seeded output
        self.assertEqual(res1.target_first_pct, res2.target_first_pct)
        self.assertEqual(res1.stop_first_pct, res2.stop_first_pct)
        self.assertEqual(res1.expected_value_r, res2.expected_value_r)
        self.assertEqual(
            res1.target_first_pct + res1.stop_first_pct + res1.open_at_horizon_pct,
            Decimal("100.00"),
        )
        self.assertLess(res1.net_rr, res1.gross_rr)
        self.assertGreater(res1.historical_replay.windows_tested, 500)
        self.assertLess(wall_btc, 1.0, f"BTCUSDT 10,000-path simulation took {wall_btc:.3f}s (>= 1.0s)")

        # Also benchmark XAUUSD 10,000 paths + 90-day replay
        xau_4h = _build_fixture_candles(
            count=540, step_sec=14400, end_ts=BASE_NOW_UTC - 60,
            start_price=Decimal("2520"), drift_per_bar=Decimal("0.30"),
            wave_amp=Decimal("4.5"), wick_amp=Decimal("3.0"),
        )
        entry_xau = xau_4h[-1].close
        t1 = time.perf_counter()
        res_xau = TimeMachineEngine.run(
            symbol="XAUUSD",
            candles=xau_4h,
            direction="LONG",
            entry=entry_xau,
            stop_loss=entry_xau - Decimal("18"),
            take_profit=entry_xau + Decimal("42"),
            horizon_bars=24,
            num_paths=10_000,
            seed=2026,
        )
        wall_xau = time.perf_counter() - t1
        self.assertLess(wall_xau, 1.0, f"XAUUSD 10,000-path simulation took {wall_xau:.3f}s (>= 1.0s)")
        self.assertIn(res_xau.verdict, ("UNFAVORABLE", "COIN_FLIP", "SLIGHT_EDGE", "FAVORABLE"))
        print(
            f"\n[PERF] 10,000-path + 90d replay: BTCUSDT={res1.elapsed_ms}ms (wall={wall_btc*1000:.1f}ms), "
            f"XAUUSD={res_xau.elapsed_ms}ms (wall={wall_xau*1000:.1f}ms)"
        )


class TestConvictionGate(unittest.TestCase):
    def _build_aligned_bull_snapshot(self, symbol: str) -> MarketSnapshot:
        if symbol == "BTCUSDT":
            c15 = _build_fixture_candles(
                count=120, step_sec=900, end_ts=BASE_NOW_UTC - 60,
                start_price=Decimal("62000"), drift_per_bar=Decimal("52"),
                wave_amp=Decimal("120"), wick_amp=Decimal("80"),
            )
            c1h = _build_fixture_candles(
                count=120, step_sec=3600, end_ts=BASE_NOW_UTC - 120,
                start_price=Decimal("56000"), drift_per_bar=Decimal("100"),
                wave_amp=Decimal("220"), wick_amp=Decimal("160"),
            )
            c4h = _build_fixture_candles(
                count=480, step_sec=14400, end_ts=BASE_NOW_UTC - 120,
                start_price=Decimal("42000"), drift_per_bar=Decimal("55"),
                wave_amp=Decimal("320"), wick_amp=Decimal("220"),
            )
            deriv = DerivativesContext(
                funding_rate=Decimal("0.00005"), open_interest=Decimal("52000"), source="bybit_v5"
            )
        else:
            c15 = _build_fixture_candles(
                count=120, step_sec=900, end_ts=BASE_NOW_UTC - 60,
                start_price=Decimal("2600"), drift_per_bar=Decimal("0.60"),
                wave_amp=Decimal("0.80"), wick_amp=Decimal("0.50"),
            )
            c1h = _build_fixture_candles(
                count=120, step_sec=3600, end_ts=BASE_NOW_UTC - 120,
                start_price=Decimal("2550"), drift_per_bar=Decimal("1.00"),
                wave_amp=Decimal("1.40"), wick_amp=Decimal("0.90"),
            )
            c4h = _build_fixture_candles(
                count=480, step_sec=14400, end_ts=BASE_NOW_UTC - 120,
                start_price=Decimal("2350"), drift_per_bar=Decimal("0.70"),
                wave_amp=Decimal("1.50"), wick_amp=Decimal("1.00"),
            )
            deriv = DerivativesContext(dxy_change_pct=Decimal("-0.35"), source="macro_input")

        return MarketSnapshot(
            symbol=symbol,
            fetched_at_utc=BASE_NOW_UTC,
            source="offline_fixture",
            candles_15m=c15,
            candles_1h=c1h,
            candles_4h=c4h,
            derivatives=deriv,
        )

    def test_high_conviction_when_all_gates_align(self) -> None:
        for sym in ("BTCUSDT", "XAUUSD"):
            snap = self._build_aligned_bull_snapshot(sym)
            decision = ConvictionGate.evaluate(snapshot=snap, now_utc=BASE_NOW_UTC, num_paths=2_000, seed=42)
            self.assertEqual(decision.signal_state, "HIGH_CONVICTION", f"{sym} blocked: {decision.blocking_reasons}")
            self.assertGreaterEqual(decision.conviction_score, CONVICTION_THRESHOLD)
            self.assertEqual(decision.blocking_reasons, ())
            self.assertEqual(decision.disclaimer_en, DISCLAIMER_EN)
            self.assertEqual(decision.disclaimer_ar, DISCLAIMER_AR)
            # Clean JSON round-trip (ready for Phase 2 Redis & Phase 3 Cloudflare JS)
            encoded = json.dumps(decision.to_dict(), ensure_ascii=False)
            self.assertIn("HIGH_CONVICTION", encoded)

    def test_event_blackout_30_min_window_blocks_signal(self) -> None:
        snap = self._build_aligned_bull_snapshot("XAUUSD")
        cpi_in_15m = [EconomicEvent(name="US_CPI", ts_utc=BASE_NOW_UTC + 900, currency="USD", impact="HIGH")]
        in_window, ev_name = is_in_event_blackout(BASE_NOW_UTC, cpi_in_15m)
        self.assertTrue(in_window)
        self.assertEqual(ev_name, "US_CPI")

        blocked = ConvictionGate.evaluate(
            snapshot=snap, now_utc=BASE_NOW_UTC, high_impact_events=cpi_in_15m, num_paths=1_000
        )
        self.assertEqual(blocked.signal_state, "WAIT_NO_EDGE")
        self.assertTrue(blocked.event_blackout)
        self.assertTrue(any("EVENT_BLACKOUT:US_CPI" in r for r in blocked.blocking_reasons))

        # 31 minutes away -> outside 30-minute blackout window
        cpi_in_31m = [EconomicEvent(name="US_CPI", ts_utc=BASE_NOW_UTC + 1860, currency="USD", impact="HIGH")]
        still_in, _ = is_in_event_blackout(BASE_NOW_UTC, cpi_in_31m)
        self.assertFalse(still_in)

    def test_wait_no_edge_on_stale_crowded_funding_and_chop(self) -> None:
        # 1a. Stale snapshot fetch age (>300s for BTCUSDT) -> WAIT_NO_EDGE
        snap_stale = self._build_aligned_bull_snapshot("BTCUSDT")
        dec_stale_snap = ConvictionGate.evaluate(snapshot=snap_stale, now_utc=BASE_NOW_UTC + 600, num_paths=1_000)
        self.assertEqual(dec_stale_snap.signal_state, "WAIT_NO_EDGE")
        self.assertTrue(any("SANITY_SNAPSHOT_STALE_DATA" in r for r in dec_stale_snap.blocking_reasons))

        # 1b. Stale 15m bar (>900s bar duration + 300s cap = 1200s) -> WAIT_NO_EDGE
        dec_stale_bar = ConvictionGate.evaluate(snapshot=snap_stale, now_utc=BASE_NOW_UTC + 1300, num_paths=1_000)
        self.assertEqual(dec_stale_bar.signal_state, "WAIT_NO_EDGE")
        self.assertTrue(any("SANITY_15m_STALE_DATA" in r for r in dec_stale_bar.blocking_reasons))

        # 1c. Active live mid-candle 15m open timestamp (e.g. 10 min into current 15m bar, fresh fetch) -> PASSES Sanity
        mid_candle_snap = MarketSnapshot(
            symbol="BTCUSDT",
            fetched_at_utc=BASE_NOW_UTC + 540,  # fetched fresh right now
            source="bybit_v5",
            candles_15m=snap_stale.candles_15m,  # open_ts is 600s ago (active forming 15m bar)
            candles_1h=snap_stale.candles_1h,
            candles_4h=snap_stale.candles_4h,
            derivatives=snap_stale.derivatives,
        )
        dec_mid = ConvictionGate.evaluate(snapshot=mid_candle_snap, now_utc=BASE_NOW_UTC + 540, num_paths=1_000)
        self.assertEqual(dec_mid.signal_state, "HIGH_CONVICTION")

        # 2. Crowded BTC funding (+0.08% per 8h against LONG) -> WAIT_NO_EDGE
        base_btc = self._build_aligned_bull_snapshot("BTCUSDT")
        crowded_snap = MarketSnapshot(
            symbol="BTCUSDT",
            fetched_at_utc=BASE_NOW_UTC,
            source="offline_fixture",
            candles_15m=base_btc.candles_15m,
            candles_1h=base_btc.candles_1h,
            candles_4h=base_btc.candles_4h,
            derivatives=DerivativesContext(funding_rate=Decimal("0.0008"), open_interest=Decimal("60000"), source="bybit_v5"),
        )
        dec_crowded = ConvictionGate.evaluate(snapshot=crowded_snap, now_utc=BASE_NOW_UTC, num_paths=1_000)
        self.assertEqual(dec_crowded.signal_state, "WAIT_NO_EDGE")
        self.assertTrue(any("CROWDED_FUNDING_AGAINST_LONG" in r for r in dec_crowded.blocking_reasons))

        # 3. Choppy range bars -> WAIT_NO_EDGE
        chop_15 = _build_choppy_candles(count=100, step_sec=900, end_ts=BASE_NOW_UTC - 60, anchor=Decimal("2650"), amp=Decimal("2"))
        chop_1h = _build_choppy_candles(count=100, step_sec=3600, end_ts=BASE_NOW_UTC - 120, anchor=Decimal("2650"), amp=Decimal("3"))
        chop_4h = _build_choppy_candles(count=200, step_sec=14400, end_ts=BASE_NOW_UTC - 120, anchor=Decimal("2650"), amp=Decimal("4"))
        chop_snap = MarketSnapshot(
            symbol="XAUUSD",
            fetched_at_utc=BASE_NOW_UTC,
            source="offline_fixture",
            candles_15m=chop_15,
            candles_1h=chop_1h,
            candles_4h=chop_4h,
        )
        dec_chop = ConvictionGate.evaluate(snapshot=chop_snap, now_utc=BASE_NOW_UTC, num_paths=1_000)
        self.assertEqual(dec_chop.signal_state, "WAIT_NO_EDGE")
        self.assertEqual(dec_chop.market_regime, "CHOPPY_RANGE")
        self.assertEqual(dec_chop.conviction_score, 0)
        self.assertIn("NO_DIRECTIONAL_CONSENSUS", dec_chop.blocking_reasons)

        # 4. Tight BTC stop where 12 bps round-trip fees crush Net R:R < 1.3 -> WAIT_NO_EDGE
        dec_fee_crushed = ConvictionGate.evaluate(
            snapshot=base_btc,
            now_utc=BASE_NOW_UTC,
            direction="LONG",
            entry=Decimal("68000"),
            stop_loss=Decimal("67780"),   # $220 stop
            take_profit=Decimal("68440"), # $440 gross TP (2.0 gross R:R, ~1.19 net R:R after 12 bps cost)
            num_paths=1_000,
        )
        self.assertEqual(dec_fee_crushed.signal_state, "WAIT_NO_EDGE")
        self.assertTrue(any("NET_RR_BELOW_1_3" in r for r in dec_fee_crushed.blocking_reasons))


if __name__ == "__main__":
    unittest.main()
