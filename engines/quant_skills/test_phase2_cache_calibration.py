"""Offline Unit Tests for Phase 2: Upstash Redis Cache, Honest Calibration & Runner.

Zero network calls. Zero external pip dependencies. Zero writes to production state.
Run with:
    python -m unittest discover -s engines/quant_skills -v
"""

from __future__ import annotations

import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from engines.quant_skills.calibration import (
    CALIBRATION_LEDGER_REDIS_KEY,
    CALIBRATION_STATS_REDIS_KEY,
    CalibrationRecord,
    QuantCalibrationLedger,
    compute_calibration_stats,
    grade_calibration_record,
)
from engines.quant_skills.conviction_gate import ConvictionGate
from engines.quant_skills.provider import Candle, DerivativesContext, MarketSnapshot
from engines.quant_skills.quant_engine import DISCLAIMER_AR, DISCLAIMER_EN
from engines.quant_skills.redis_cache import (
    DEFAULT_SNAPSHOT_TTL_SEC,
    SNAPSHOT_SCHEMA_VERSION,
    UpstashRedisCache,
    build_cached_snapshot_payload,
    quant_snapshot_key,
)
from engines.quant_skills.run_quant_cycle import run_quant_cycle
from engines.quant_skills.test_quant_skills import BASE_NOW_UTC, _build_fixture_candles


def _build_aligned_bull_snapshot(symbol: str) -> MarketSnapshot:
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


class _FakeUpstashServer:
    """In-memory Upstash REST mock supporting SET/EX and GET."""

    def __init__(self, *, fail_status: int | None = None, raise_timeout: bool = False) -> None:
        self.store: dict[str, tuple[str, int | None]] = {}
        self.calls: list[dict[str, Any]] = []
        self.fail_status = fail_status
        self.raise_timeout = raise_timeout

    def __call__(self, url: str, headers: Mapping[str, str], body: bytes, timeout_sec: int) -> tuple[int, str]:
        cmd = json.loads(body.decode("utf-8"))
        self.calls.append({"url": url, "headers": dict(headers), "cmd": cmd, "timeout_sec": timeout_sec})
        if self.raise_timeout:
            raise TimeoutError("simulated timeout")
        if self.fail_status is not None:
            return self.fail_status, '{"error":"simulated failure"}'

        op = str(cmd[0]).upper()
        if op == "SET":
            key = str(cmd[1])
            val = str(cmd[2])
            ttl = int(cmd[4]) if len(cmd) >= 5 and str(cmd[3]).upper() == "EX" else None
            self.store[key] = (val, ttl)
            return 200, json.dumps({"result": "OK"})
        if op == "GET":
            key = str(cmd[1])
            entry = self.store.get(key)
            return 200, json.dumps({"result": entry[0] if entry is not None else None})
        return 400, json.dumps({"error": f"unsupported op {op}"})


class _FakeSupabaseServer:
    """In-memory Supabase PostgREST mock verifying strictly additive writes."""

    def __init__(self, *, dedicated_table_exists: bool = False) -> None:
        self.dedicated_table_exists = dedicated_table_exists
        self.dedicated_rows: list[dict[str, Any]] = []
        self.market_memory_rows: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []

    def __call__(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_sec: int,
    ) -> tuple[int, str]:
        parsed_body = json.loads(body.decode("utf-8")) if body else None
        self.requests.append({"method": method, "url": url, "headers": dict(headers), "body": parsed_body})
        if "/quant_calibration_ledger" in url:
            if not self.dedicated_table_exists:
                return 404, '{"code":"PGRST205","message":"Could not find the table public.quant_calibration_ledger"}'
            if isinstance(parsed_body, list):
                self.dedicated_rows.extend(parsed_body)
            return 201, ""
        if "/market_memory" in url:
            if isinstance(parsed_body, list):
                self.market_memory_rows.extend(parsed_body)
            return 201, ""
        return 404, '{"error":"unknown"}'


class TestUpstashRedisCache(unittest.TestCase):
    def test_set_and_get_quant_snapshots_with_900s_ttl(self) -> None:
        server = _FakeUpstashServer()
        cache = UpstashRedisCache(
            url="https://example-upstash.upstash.io/",
            token="test_token_123",
            timeout_sec=5,
            http_post=server,
        )
        self.assertTrue(cache.is_configured)

        for sym in ("BTCUSDT", "XAUUSD"):
            snap = _build_aligned_bull_snapshot(sym)
            decision = ConvictionGate.evaluate(snapshot=snap, now_utc=BASE_NOW_UTC, num_paths=1_000, seed=42)
            payload = build_cached_snapshot_payload(decision, snap, cached_at_utc=BASE_NOW_UTC)
            res = cache.set_quant_snapshot(sym, payload)
            self.assertTrue(res.ok)
            self.assertEqual(res.key, f"ratepath:quant:{sym}")
            self.assertEqual(res.ttl_sec, DEFAULT_SNAPSHOT_TTL_SEC)

            # Verify exact Redis EX=900 command and round-trip JSON for Phase 3 JS /sim
            raw_val, stored_ttl = server.store[quant_snapshot_key(sym)]
            self.assertEqual(stored_ttl, 900)
            loaded = cache.get_quant_snapshot(sym)
            self.assertIsNotNone(loaded)
            assert loaded is not None
            self.assertEqual(loaded["schema_version"], SNAPSHOT_SCHEMA_VERSION)
            self.assertEqual(loaded["symbol"], sym)
            self.assertEqual(loaded["signal_state"], "HIGH_CONVICTION")
            self.assertIsNotNone(loaded["reference_levels"])
            self.assertEqual(loaded["disclaimer_en"], DISCLAIMER_EN)
            self.assertEqual(loaded["disclaimer_ar"], DISCLAIMER_AR)
            self.assertIn("entry", loaded["reference_levels"])
            self.assertIn("stop_loss", loaded["reference_levels"])
            self.assertIn("take_profit", loaded["reference_levels"])
            self.assertTrue(len(raw_val) > 100)

    def test_fail_safe_on_placeholder_timeout_and_http_error(self) -> None:
        # Placeholder credentials -> clean skip
        unconfigured = UpstashRedisCache(url="placeholder", token="placeholder", env={})
        self.assertFalse(unconfigured.is_configured)
        skip_res = unconfigured.set_quant_snapshot("BTCUSDT", {"symbol": "BTCUSDT"})
        self.assertFalse(skip_res.ok)
        self.assertTrue(skip_res.skipped)
        self.assertEqual(skip_res.error, "UPSTASH_NOT_CONFIGURED")

        # Network timeout -> fail-safe (no crash)
        timeout_cache = UpstashRedisCache(
            url="https://example.upstash.io",
            token="tok",
            http_post=_FakeUpstashServer(raise_timeout=True),
        )
        t_res = timeout_cache.set_quant_snapshot("BTCUSDT", {"symbol": "BTCUSDT"})
        self.assertFalse(t_res.ok)
        self.assertIn("TimeoutError", str(t_res.error))
        self.assertIsNone(timeout_cache.get_quant_snapshot("BTCUSDT"))

        # HTTP 500 -> fail-safe
        err_cache = UpstashRedisCache(
            url="https://example.upstash.io",
            token="tok",
            http_post=_FakeUpstashServer(fail_status=500),
        )
        e_res = err_cache.set_quant_snapshot("XAUUSD", {"symbol": "XAUUSD"})
        self.assertFalse(e_res.ok)
        self.assertIn("UPSTASH_HTTP_500", str(e_res.error))


class TestHonestCalibrationGrading(unittest.TestCase):
    def _make_record(self, *, direction: str = "LONG", symbol: str = "XAUUSD") -> CalibrationRecord:
        if direction == "LONG":
            entry, sl, tp = Decimal("2650.00"), Decimal("2640.00"), Decimal("2670.00")
        else:
            entry, sl, tp = Decimal("2650.00"), Decimal("2660.00"), Decimal("2630.00")
        return CalibrationRecord(
            snapshot_id=f"{symbol}-{BASE_NOW_UTC}-{direction}",
            symbol=symbol,
            direction=direction,
            entry=entry,
            stop_loss=sl,
            take_profit=tp,
            net_rr=Decimal("1.8846"),
            expected_value_r=Decimal("0.4200"),
            conviction_score=85,
            market_regime="TRENDING_UP" if direction == "LONG" else "TRENDING_DOWN",
            evaluated_at_utc=BASE_NOW_UTC,
            expires_at_utc=BASE_NOW_UTC + 86400,
        )

    def test_sl_before_tp_is_hit_sl_even_if_later_rallies(self) -> None:
        rec = self._make_record(direction="LONG")
        candles = (
            # Bar 1: drops past SL=2640
            Candle(BASE_NOW_UTC + 900, Decimal("2650"), Decimal("2652"), Decimal("2638"), Decimal("2641"), Decimal("10")),
            # Bar 2: rallies past TP=2670 — must NOT overwrite earlier SL hit
            Candle(BASE_NOW_UTC + 1800, Decimal("2641"), Decimal("2675"), Decimal("2640"), Decimal("2672"), Decimal("10")),
        )
        graded = grade_calibration_record(rec, candles, now_utc=BASE_NOW_UTC + 3600)
        self.assertEqual(graded.status, "GRADED")
        self.assertEqual(graded.outcome, "HIT_SL")
        self.assertEqual(graded.realized_r, Decimal("-1.0000"))
        self.assertEqual(graded.accuracy_score, Decimal("0.00"))
        self.assertEqual(graded.graded_at_utc, BASE_NOW_UTC + 900)

    def test_conservative_intrabar_both_touched_counts_sl_first(self) -> None:
        rec = self._make_record(direction="LONG")
        candles = (
            Candle(BASE_NOW_UTC + 900, Decimal("2650"), Decimal("2680"), Decimal("2635"), Decimal("2675"), Decimal("10")),
        )
        graded = grade_calibration_record(rec, candles, now_utc=BASE_NOW_UTC + 1800)
        self.assertEqual(graded.outcome, "HIT_SL")
        self.assertEqual(graded.realized_r, Decimal("-1.0000"))

    def test_tp_first_and_short_tp_and_expired_with_zero_partial_credit(self) -> None:
        # LONG HIT_TP
        rec_tp = self._make_record(direction="LONG")
        c_tp = (
            Candle(BASE_NOW_UTC + 900, Decimal("2650"), Decimal("2671"), Decimal("2648"), Decimal("2670"), Decimal("10")),
        )
        g_tp = grade_calibration_record(rec_tp, c_tp, now_utc=BASE_NOW_UTC + 1800)
        self.assertEqual(g_tp.outcome, "HIT_TP")
        self.assertEqual(g_tp.realized_r, Decimal("1.8846"))
        self.assertEqual(g_tp.accuracy_score, Decimal("100.00"))

        # SHORT HIT_TP
        rec_short = self._make_record(direction="SHORT")
        c_short = (
            Candle(BASE_NOW_UTC + 900, Decimal("2650"), Decimal("2655"), Decimal("2629"), Decimal("2630"), Decimal("10")),
        )
        g_short = grade_calibration_record(rec_short, c_short, now_utc=BASE_NOW_UTC + 1800)
        self.assertEqual(g_short.outcome, "HIT_TP")
        self.assertEqual(g_short.exit_price, Decimal("2630.00"))

        # EXPIRED after 24h without touching SL or TP -> 0.00 accuracy (never inflated!)
        rec_exp = self._make_record(direction="LONG")
        c_flat = (
            Candle(BASE_NOW_UTC + 3600, Decimal("2650"), Decimal("2656"), Decimal("2646"), Decimal("2654"), Decimal("10")),
        )
        still_pending = grade_calibration_record(rec_exp, c_flat, now_utc=BASE_NOW_UTC + 7200)
        self.assertEqual(still_pending.status, "PENDING")
        self.assertIsNone(still_pending.outcome)

        expired = grade_calibration_record(rec_exp, c_flat, now_utc=BASE_NOW_UTC + 86400)
        self.assertEqual(expired.status, "GRADED")
        self.assertEqual(expired.outcome, "EXPIRED")
        self.assertEqual(expired.accuracy_score, Decimal("0.00"))
        # Net PnL = (2654 - 2650 - 0.40) / (10 + 0.40) = 3.60 / 10.40 = 0.3462R
        self.assertEqual(expired.realized_r, Decimal("0.3462"))

        # Honest stats include EXPIRED in denominator: 1 HIT_TP + 1 HIT_SL + 1 EXPIRED -> 33.33%
        g_sl = grade_calibration_record(
            self._make_record(direction="LONG"),
            (Candle(BASE_NOW_UTC + 900, Decimal("2650"), Decimal("2651"), Decimal("2639"), Decimal("2640"), Decimal("10")),),
            now_utc=BASE_NOW_UTC + 1800,
        )
        stats = compute_calibration_stats([g_tp, g_sl, expired, still_pending])
        self.assertEqual(stats.total_recorded, 4)
        self.assertEqual(stats.pending_count, 1)
        self.assertEqual(stats.graded_count, 3)
        self.assertEqual(stats.tp_hit_rate_pct, Decimal("33.33"))
        self.assertEqual(stats.sl_hit_rate_pct, Decimal("33.33"))
        self.assertEqual(stats.expired_rate_pct, Decimal("33.33"))

    def test_additive_ledger_redis_and_non_breaking_supabase_mirror(self) -> None:
        redis_srv = _FakeUpstashServer()
        cache = UpstashRedisCache(url="https://ex.upstash.io", token="tok", http_post=redis_srv)
        # Simulate Supabase where optional `quant_calibration_ledger` is NOT migrated yet (HTTP 404)
        sb_srv = _FakeSupabaseServer(dedicated_table_exists=False)
        ledger = QuantCalibrationLedger(
            redis_cache=cache,
            supabase_url="https://proj.supabase.co",
            supabase_key="sb_secret_test",
            http_request=sb_srv,
        )

        snap = _build_aligned_bull_snapshot("XAUUSD")
        high_dec = ConvictionGate.evaluate(snapshot=snap, now_utc=BASE_NOW_UTC, num_paths=1_000, seed=42)
        self.assertEqual(high_dec.signal_state, "HIGH_CONVICTION")

        # Record HIGH_CONVICTION -> saved to Redis, dedicated table 404 gracefully ignored, ZERO market_memory writes yet!
        rec_res = ledger.record_high_conviction(high_dec)
        self.assertTrue(rec_res["recorded"])
        self.assertEqual(rec_res["supabase_dedicated_table"]["status"], "OPTIONAL_TABLE_NOT_CREATED")
        self.assertIn(CALIBRATION_LEDGER_REDIS_KEY, redis_srv.store)
        self.assertIn(CALIBRATION_STATS_REDIS_KEY, redis_srv.store)
        self.assertEqual(len(sb_srv.market_memory_rows), 0)

        # Duplicate within 4h cooldown is cleanly deduplicated
        dup_res = ledger.record_high_conviction(high_dec)
        self.assertFalse(dup_res["recorded"])

        # Grade against candle hitting TP -> mirrors strictly additive `calibration_lesson` (graded)
        assert high_dec.take_profit is not None
        assert high_dec.entry is not None
        hit_bar = Candle(
            BASE_NOW_UTC + 900,
            high_dec.entry,
            high_dec.take_profit + Decimal("5.00"),
            high_dec.entry,
            high_dec.take_profit + Decimal("2.00"),
            Decimal("100"),
        )
        grade_res = ledger.grade_pending_for_symbol("XAUUSD", [hit_bar], now_utc=BASE_NOW_UTC + 1800)
        self.assertEqual(grade_res["graded_count_this_run"], 1)
        self.assertEqual(len(sb_srv.market_memory_rows), 1)
        mm_row = sb_srv.market_memory_rows[0]
        # CRITICAL non-breaking invariant: NEVER `live_prediction`, `evaluated_lesson`, or `pending`
        self.assertEqual(mm_row["record_type"], "calibration_lesson")
        self.assertEqual(mm_row["evaluation_status"], "graded")
        self.assertEqual(mm_row["macro_regime"], "quant_skills_calibration")
        self.assertEqual(mm_row["accuracy_score"], "100.00")
        self.assertNotIn("embedding", mm_row)
        self.assertIn("quant_calibration", mm_row["priced_in_warning"])
        # Verify non-browser User-Agent header sent for sb_secret_ compatibility
        self.assertEqual(sb_srv.requests[-1]["headers"]["User-Agent"], "RatePath-Backend/2.0 (server)")


class _StubProvider:
    def __init__(self, snaps: Mapping[str, MarketSnapshot]) -> None:
        self._snaps = {k.upper(): v for k, v in snaps.items()}

    def fetch_symbol(self, symbol: str, *, respect_weekend_close: bool = True) -> MarketSnapshot:
        del respect_weekend_close
        sym = symbol.upper()
        if sym in self._snaps:
            return self._snaps[sym]
        return MarketSnapshot(sym, BASE_NOW_UTC, "unavailable", (), (), (), DerivativesContext(), ("no_key",))


class TestQuantCycleRunner(unittest.TestCase):
    def test_dry_run_makes_zero_writes_and_skips_xauusd_without_key(self) -> None:
        redis_srv = _FakeUpstashServer()
        cache = UpstashRedisCache(url="https://ex.upstash.io", token="tok", http_post=redis_srv)
        btc_snap = _build_aligned_bull_snapshot("BTCUSDT")

        with tempfile.TemporaryDirectory() as td:
            local_ledger = Path(td) / "ledger.json"
            ledger = QuantCalibrationLedger(redis_cache=cache, local_path=local_ledger, env={})
            out = run_quant_cycle(
                symbols=("BTCUSDT", "XAUUSD"),
                dry_run=True,
                num_paths=1_000,
                env={},  # No TWELVEDATA_API_KEY / OANDA_API_KEY
                provider=_StubProvider({"BTCUSDT": btc_snap}),  # type: ignore[arg-type]
                redis_cache=cache,
                calibration_ledger=ledger,
                now_utc=BASE_NOW_UTC,
            )
            self.assertTrue(out["dry_run"])
            self.assertEqual(out["symbols"]["BTCUSDT"]["status"], "OK")
            self.assertEqual(out["symbols"]["BTCUSDT"]["signal_state"], "HIGH_CONVICTION")
            self.assertTrue(out["symbols"]["BTCUSDT"]["redis_write"]["skipped"])
            self.assertEqual(out["symbols"]["BTCUSDT"]["calibration"]["recording"]["reason"], "DRY_RUN")
            # Zero SET commands executed during dry-run
            set_calls = [c for c in redis_srv.calls if str(c["cmd"][0]).upper() == "SET"]
            self.assertEqual(len(set_calls), 0)
            self.assertFalse(local_ledger.exists())

    def test_missing_fx_metals_keys_and_weekend_guard_in_runner(self) -> None:
        # Weekday with no keys -> cleanly skips XAUUSD, XAGUSD, EURUSD without crashing
        out = run_quant_cycle(
            symbols=("XAUUSD", "XAGUSD", "EURUSD"),
            dry_run=True,
            env={},
            now_utc=BASE_NOW_UTC,
        )
        for sym in ("XAUUSD", "XAGUSD", "EURUSD"):
            self.assertEqual(out["symbols"][sym]["status"], "SKIPPED_MISSING_API_KEY")
            self.assertEqual(out["symbols"][sym]["redis_key"], f"ratepath:quant:{sym}")

        # Weekend (Saturday 2026-12-19 12:00 UTC) -> FX/Metals return MARKET_CLOSED while BTCUSDT runs 24/7
        sat_noon = 1797681600
        btc_sat = MarketSnapshot(
            symbol="BTCUSDT",
            fetched_at_utc=sat_noon,
            source="bybit_v5",
            candles_15m=_build_fixture_candles(count=120, step_sec=900, end_ts=sat_noon - 60, start_price=Decimal("62000"), drift_per_bar=Decimal("52"), wave_amp=Decimal("120"), wick_amp=Decimal("80")),
            candles_1h=_build_fixture_candles(count=120, step_sec=3600, end_ts=sat_noon - 120, start_price=Decimal("56000"), drift_per_bar=Decimal("100"), wave_amp=Decimal("220"), wick_amp=Decimal("160")),
            candles_4h=_build_fixture_candles(count=200, step_sec=14400, end_ts=sat_noon - 120, start_price=Decimal("48000"), drift_per_bar=Decimal("55"), wave_amp=Decimal("320"), wick_amp=Decimal("220")),
            derivatives=DerivativesContext(funding_rate=Decimal("0.00005"), open_interest=Decimal("52000"), source="bybit_v5"),
        )
        wknd_out = run_quant_cycle(
            symbols=("BTCUSDT", "XAUUSD", "XAGUSD", "EURUSD"),
            dry_run=True,
            num_paths=500,
            env={"TWELVEDATA_API_KEYS": "k1,k2"},
            provider=_StubProvider({"BTCUSDT": btc_sat}),  # type: ignore[arg-type]
            now_utc=sat_noon,
        )
        self.assertTrue(wknd_out["fx_metals_market_closed"])
        self.assertEqual(wknd_out["twelvedata_key_count"], 2)
        self.assertEqual(wknd_out["symbols"]["BTCUSDT"]["status"], "OK")
        for sym in ("XAUUSD", "XAGUSD", "EURUSD"):
            self.assertEqual(wknd_out["symbols"][sym]["status"], "MARKET_CLOSED")
            self.assertIn("WEEKEND_MARKET_CLOSED", wknd_out["symbols"][sym]["blocking_reasons"])

    def test_eurusd_5dp_calibration_grading_and_redis_cache_keys(self) -> None:
        rec = CalibrationRecord(
            snapshot_id=f"EURUSD-{BASE_NOW_UTC}",
            symbol="EURUSD",
            direction="LONG",
            entry=Decimal("1.08500"),
            stop_loss=Decimal("1.08200"),
            take_profit=Decimal("1.09100"),
            net_rr=Decimal("1.8125"),
            expected_value_r=Decimal("0.3500"),
            conviction_score=86,
            market_regime="TRENDING_UP",
            evaluated_at_utc=BASE_NOW_UTC,
            expires_at_utc=BASE_NOW_UTC + 86400,
        )
        hit_tp_bar = Candle(BASE_NOW_UTC + 900, Decimal("1.08500"), Decimal("1.09120"), Decimal("1.08450"), Decimal("1.09110"), Decimal("500"))
        graded = grade_calibration_record(rec, [hit_tp_bar], now_utc=BASE_NOW_UTC + 1800)
        self.assertEqual(graded.outcome, "HIT_TP")
        self.assertEqual(graded.exit_price, Decimal("1.09100"))
        mm_row = graded.to_market_memory_lesson_row()
        self.assertEqual(mm_row["assets_bias_24h"], {"EUR": "bullish"})
        self.assertEqual(mm_row["record_type"], "calibration_lesson")
        self.assertEqual(mm_row["evaluation_status"], "graded")

    def test_heartbeat_stats_persisted_even_when_zero_high_conviction(self) -> None:
        redis_srv = _FakeUpstashServer()
        cache = UpstashRedisCache(
            url="https://mock-upstash.example.com",
            token="secret-token",
            http_post=redis_srv,
        )
        ledger = QuantCalibrationLedger(redis_cache=cache, env={})
        hb1 = ledger.publish_stats_heartbeat(
            evaluated_at_utc=BASE_NOW_UTC,
            wait_no_edge_symbols=("BTCUSDT",),
            persist=True,
        )
        self.assertTrue(hb1["saved"])
        self.assertIn(CALIBRATION_STATS_REDIS_KEY, redis_srv.store)
        self.assertEqual(hb1["stats"]["cycles_audited"], 1)
        self.assertEqual(hb1["stats"]["wait_no_edge_cycles"], 1)
        self.assertEqual(hb1["stats"]["total_recorded"], 0)

        hb2 = ledger.publish_stats_heartbeat(
            evaluated_at_utc=BASE_NOW_UTC + 900,
            wait_no_edge_symbols=("BTCUSDT",),
            persist=True,
        )
        self.assertEqual(hb2["stats"]["cycles_audited"], 2)
        self.assertEqual(hb2["stats"]["wait_no_edge_cycles"], 2)


if __name__ == "__main__":
    unittest.main()
