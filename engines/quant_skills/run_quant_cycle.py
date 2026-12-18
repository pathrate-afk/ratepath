"""Isolated Runner for RatePath Quant Skills (Phase 2 — Stdlib Only).

Fetches live market data (`BTCUSDT` via Bybit/OKX public REST; `XAUUSD` via
Twelve Data or OANDA v20 Practice when API keys are present), evaluates
`ConvictionGate` (SanityGuard + 10,000-path fixed-point TimeMachine + MTF +
Derivatives/Macro + Event Blackout), caches JSON snapshots to Upstash Redis
(`ratepath:quant:XAUUSD` / `ratepath:quant:BTCUSDT`, TTL=900s), and updates
the strictly additive honest calibration ledger.

Zero live Telegram broadcasts. Zero broker execution. Zero LLM token spend.

Usage:
    python -m engines.quant_skills.run_quant_cycle --dry-run
    python -m engines.quant_skills.run_quant_cycle --symbols BTCUSDT,XAUUSD
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Mapping, Sequence

from .calibration import QuantCalibrationLedger
from .conviction_gate import ConvictionGate, EconomicEvent
from .provider import MarketDataProvider, MarketSnapshot
from .quant_engine import DISCLAIMER_AR, DISCLAIMER_EN
from .redis_cache import (
    DEFAULT_SNAPSHOT_TTL_SEC,
    UpstashRedisCache,
    build_cached_snapshot_payload,
    is_placeholder_secret,
    load_runtime_env,
    quant_snapshot_key,
)

DEFAULT_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "XAUUSD")


def _configure_utf8_stdio() -> None:
    for stream_name in ("stdout", "stderr"):
        stream = getattr(sys, stream_name, None)
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def _has_xauusd_credentials(env: Mapping[str, str]) -> bool:
    return (
        not is_placeholder_secret(env.get("TWELVEDATA_API_KEY"))
        or not is_placeholder_secret(env.get("OANDA_API_KEY"))
    )


def run_quant_cycle(
    *,
    symbols: Sequence[str] = DEFAULT_SYMBOLS,
    dry_run: bool = False,
    num_paths: int = 10_000,
    horizon_bars: int = 24,
    ttl_sec: int = DEFAULT_SNAPSHOT_TTL_SEC,
    seed: int = 42,
    skip_calibration: bool = False,
    high_impact_events: Sequence[EconomicEvent | Mapping[str, Any]] = (),
    env: Mapping[str, str] | None = None,
    provider: MarketDataProvider | None = None,
    redis_cache: UpstashRedisCache | None = None,
    calibration_ledger: QuantCalibrationLedger | None = None,
    now_utc: int | None = None,
) -> dict[str, Any]:
    """Execute one deterministic Quant Skills cycle across requested symbols."""
    runtime_env = dict(env) if env is not None else load_runtime_env()
    now_ts = int(now_utc) if now_utc is not None else int(time.time())

    data_provider = provider or MarketDataProvider(
        twelvedata_api_key=runtime_env.get("TWELVEDATA_API_KEY", ""),
        oanda_api_key=runtime_env.get("OANDA_API_KEY", ""),
        now_fn=lambda: now_ts,
    )
    cache = redis_cache or UpstashRedisCache(env=runtime_env)
    ledger = calibration_ledger or QuantCalibrationLedger(
        redis_cache=cache if not dry_run else None,
        env=runtime_env,
    )

    normalized_symbols = [s.strip().upper() for s in symbols if s.strip()]
    results: dict[str, Any] = {}

    for sym in normalized_symbols:
        if sym not in ("BTCUSDT", "XAUUSD"):
            results[sym] = {
                "status": "SKIPPED_UNSUPPORTED_SYMBOL",
                "redis_key": None,
                "error": f"Unsupported symbol: {sym}",
            }
            continue

        if sym == "XAUUSD" and provider is None and not _has_xauusd_credentials(runtime_env):
            results[sym] = {
                "status": "SKIPPED_MISSING_API_KEY",
                "redis_key": quant_snapshot_key(sym),
                "message": "Set TWELVEDATA_API_KEY or OANDA_API_KEY to enable live XAUUSD fetch.",
                "redis_write": {"ok": False, "skipped": True, "reason": "SKIPPED_MISSING_API_KEY"},
            }
            continue

        snapshot: MarketSnapshot = (
            data_provider.fetch_btcusdt() if sym == "BTCUSDT" else data_provider.fetch_xauusd()
        )
        decision = ConvictionGate.evaluate(
            snapshot=snapshot,
            now_utc=now_ts,
            high_impact_events=high_impact_events,
            num_paths=num_paths,
            horizon_bars=horizon_bars,
            seed=seed,
        )
        payload = build_cached_snapshot_payload(
            decision,
            snapshot,
            cached_at_utc=now_ts,
            ttl_sec=ttl_sec,
        )

        # Redis cache write (strictly skipped in --dry-run)
        if dry_run:
            redis_write: dict[str, Any] = {
                "ok": False,
                "skipped": True,
                "key": quant_snapshot_key(sym),
                "ttl_sec": ttl_sec,
                "reason": "DRY_RUN",
            }
        else:
            redis_write = cache.set_quant_snapshot(sym, payload, ttl_sec=ttl_sec).to_dict()

        # Calibration hook (grade existing pending setups using fresh 15m candles + log HIGH_CONVICTION)
        calibration_info: dict[str, Any]
        if skip_calibration:
            calibration_info = {"skipped": True, "reason": "SKIP_CALIBRATION_FLAG"}
        else:
            grade_candles = snapshot.candles_15m or snapshot.candles_1h
            grade_res = ledger.grade_pending_for_symbol(
                sym,
                grade_candles,
                now_utc=now_ts,
                persist=not dry_run,
            )
            record_res = ledger.record_high_conviction(
                decision,
                persist=not dry_run,
            )
            calibration_info = {
                "grading": {
                    "graded_count_this_run": grade_res["graded_count_this_run"],
                    "stats": grade_res["stats"],
                },
                "recording": {
                    "recorded": record_res["recorded"],
                    "reason": record_res["reason"],
                    "snapshot_id": record_res["snapshot_id"],
                },
            }

        tm_summary: dict[str, Any] | None = None
        if decision.time_machine is not None:
            tm_summary = {
                "target_first_pct": str(decision.time_machine.target_first_pct),
                "stop_first_pct": str(decision.time_machine.stop_first_pct),
                "open_at_horizon_pct": str(decision.time_machine.open_at_horizon_pct),
                "expected_value_r": str(decision.time_machine.expected_value_r),
                "net_rr": str(decision.time_machine.net_rr),
                "verdict": decision.time_machine.verdict,
                "elapsed_ms": decision.time_machine.elapsed_ms,
                "replay_windows": decision.time_machine.historical_replay.windows_tested,
            }

        results[sym] = {
            "status": "OK" if snapshot.source != "unavailable" else "DATA_UNAVAILABLE",
            "data_source": snapshot.source,
            "candle_counts": {
                "15m": len(snapshot.candles_15m),
                "1H": len(snapshot.candles_1h),
                "4H": len(snapshot.candles_4h),
            },
            "last_price": payload.get("last_price"),
            "signal_state": decision.signal_state,
            "direction": decision.direction,
            "conviction_score": decision.conviction_score,
            "market_regime": decision.market_regime,
            "timeframe_trends": dict(decision.timeframe_trends),
            "blocking_reasons": list(decision.blocking_reasons),
            "reference_levels": payload.get("reference_levels"),
            "derivatives": payload.get("derivatives"),
            "time_machine": tm_summary,
            "provider_errors": list(snapshot.errors),
            "redis_key": quant_snapshot_key(sym),
            "redis_write": redis_write,
            "calibration": calibration_info,
        }

    return {
        "dry_run": dry_run,
        "evaluated_at_utc": now_ts,
        "redis_configured": cache.is_configured,
        "supabase_configured": ledger.has_live_supabase,
        "symbols": results,
        "disclaimer_en": DISCLAIMER_EN,
        "disclaimer_ar": DISCLAIMER_AR,
    }


def main(argv: Sequence[str] | None = None) -> int:
    _configure_utf8_stdio()
    parser = argparse.ArgumentParser(
        description="RatePath Quant Skills Runner (Stdlib Only — Zero LLM Tokens, Zero Telegram Broadcasts)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch public data and evaluate gates without writing to Redis or Supabase.",
    )
    parser.add_argument(
        "--symbols",
        default="BTCUSDT,XAUUSD",
        help="Comma-separated symbols to evaluate (default: BTCUSDT,XAUUSD).",
    )
    parser.add_argument(
        "--paths",
        type=int,
        default=10_000,
        help="Monte Carlo path count (default: 10000).",
    )
    parser.add_argument(
        "--ttl",
        type=int,
        default=DEFAULT_SNAPSHOT_TTL_SEC,
        help="Upstash Redis snapshot TTL in seconds (default: 900).",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic simulation PRNG seed (default: 42).",
    )
    parser.add_argument(
        "--skip-calibration",
        action="store_true",
        help="Skip calibration grading/recording.",
    )
    args = parser.parse_args(argv)

    sym_list = [s.strip().upper() for s in str(args.symbols).split(",") if s.strip()]
    summary = run_quant_cycle(
        symbols=sym_list,
        dry_run=bool(args.dry_run),
        num_paths=max(1, int(args.paths)),
        ttl_sec=max(60, int(args.ttl)),
        seed=int(args.seed),
        skip_calibration=bool(args.skip_calibration),
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
