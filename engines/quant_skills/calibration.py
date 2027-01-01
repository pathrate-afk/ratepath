"""Strictly Additive Honest Calibration Ledger & 24h Post-Mortem Grader.

Records every `HIGH_CONVICTION` quant snapshot and later grades its actual
real-market outcome (`HIT_TP`, `HIT_SL`, `EXPIRED`) using subsequent candles
and the conservative intrabar SL-first rule.

Non-Breaking / Additive Design:
- NEVER modifies `backend/schema.sql`, `daily_drill.py`, or `evaluator.py`.
- NEVER inserts `record_type='live_prediction'` or `evaluation_status='pending'`
  into `public.market_memory` (so existing 24h LLM evaluators remain 100% isolated).
- Persists pending/graded records via:
  1. Upstash Redis (`ratepath:quant:calibration:ledger`) — works out-of-the-box
     with zero SQL migration.
  2. Optional dedicated Supabase table `public.quant_calibration_ledger`
     (`schema_quant_calibration.sql`) — gracefully skipped if table does not exist yet.
  3. Post-grading additive mirror into `public.market_memory` strictly as
     `record_type='calibration_lesson'`, `evaluation_status='graded'` (read-only audit).
  4. Local UTF-8 JSON ledger fallback for offline tests and dry-runs.

Zero external pip dependencies. Pure `Decimal` math (zero floats).
"""

from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .conviction_gate import ConvictionDecision
from .provider import Candle
from .quant_engine import (
    DISCLAIMER_AR,
    DISCLAIMER_EN,
    QUANT_2DP,
    QUANT_4DP,
    get_instrument_spec,
    round_trip_cost_per_unit,
)
from .redis_cache import (
    DEFAULT_HTTP_TIMEOUT_SEC,
    UpstashRedisCache,
    is_placeholder_secret,
    load_runtime_env,
)

CALIBRATION_LEDGER_REDIS_KEY: str = "ratepath:quant:calibration:ledger"
CALIBRATION_STATS_REDIS_KEY: str = "ratepath:quant:calibration:stats"
CALIBRATION_LEDGER_TTL_SEC: int = 90 * 86400  # 90-day retention
CALIBRATION_MAX_RECORDS: int = 500
DEFAULT_HORIZON_SEC: int = 86400              # 24-hour post-mortem grading window
DEFAULT_DUPLICATE_COOLDOWN_SEC: int = 14400   # 4h cooldown per (symbol, direction) while pending
SUPABASE_SERVER_USER_AGENT: str = "RatePath-Backend/2.0 (server)"

HttpRequestCallable = Callable[[str, str, Mapping[str, str], bytes | None, int], tuple[int, str]]


def _utc_iso(ts_utc: int) -> str:
    return datetime.fromtimestamp(int(ts_utc), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_supabase_rest_base(supabase_url: str) -> str:
    cleaned = supabase_url.strip().rstrip("/")
    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme and parsed.netloc:
        origin = f"{parsed.scheme}://{parsed.netloc}"
        path = parsed.path.rstrip("/")
        if path in ("", "/rest/v1"):
            return f"{origin}/rest/v1"
        if path.endswith("/rest/v1"):
            return f"{origin}{path}"
        return f"{origin}{path}/rest/v1"
    return f"{cleaned}/rest/v1"


def _build_ssl_context() -> ssl.SSLContext:
    """Build verified TLS context, preferring `certifi` CA bundle when installed (stdlib fallback)."""
    try:
        import certifi  # type: ignore[import-not-found]
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _default_http_request(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout_sec: int,
) -> tuple[int, str]:
    req = urllib.request.Request(url=url, data=body, headers=dict(headers), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec, context=_build_ssl_context()) as resp:
            status = int(getattr(resp, "status", 200))
            return status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except OSError:
            err_body = str(exc)
        return int(exc.code), err_body


@dataclass(frozen=True)
class CalibrationRecord:
    """Single audited `HIGH_CONVICTION` setup and its realized market outcome."""

    snapshot_id: str
    symbol: str
    direction: str  # "LONG" | "SHORT"
    entry: Decimal
    stop_loss: Decimal
    take_profit: Decimal
    net_rr: Decimal
    expected_value_r: Decimal
    conviction_score: int
    market_regime: str
    evaluated_at_utc: int
    expires_at_utc: int
    status: str = "PENDING"  # "PENDING" | "GRADED"
    outcome: str | None = None  # "HIT_TP" | "HIT_SL" | "EXPIRED"
    realized_r: Decimal | None = None
    accuracy_score: Decimal | None = None
    exit_price: Decimal | None = None
    graded_at_utc: int | None = None
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "snapshot_id": self.snapshot_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "entry": str(self.entry),
            "stop_loss": str(self.stop_loss),
            "take_profit": str(self.take_profit),
            "net_rr": str(self.net_rr),
            "expected_value_r": str(self.expected_value_r),
            "conviction_score": self.conviction_score,
            "market_regime": self.market_regime,
            "evaluated_at_utc": self.evaluated_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "status": self.status,
            "outcome": self.outcome,
            "realized_r": str(self.realized_r) if self.realized_r is not None else None,
            "accuracy_score": str(self.accuracy_score) if self.accuracy_score is not None else None,
            "exit_price": str(self.exit_price) if self.exit_price is not None else None,
            "graded_at_utc": self.graded_at_utc,
            "notes": self.notes,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CalibrationRecord:
        return cls(
            snapshot_id=str(raw["snapshot_id"]),
            symbol=str(raw["symbol"]).upper(),
            direction=str(raw["direction"]).upper(),
            entry=Decimal(str(raw["entry"])),
            stop_loss=Decimal(str(raw["stop_loss"])),
            take_profit=Decimal(str(raw["take_profit"])),
            net_rr=Decimal(str(raw["net_rr"])),
            expected_value_r=Decimal(str(raw["expected_value_r"])),
            conviction_score=int(raw["conviction_score"]),
            market_regime=str(raw["market_regime"]),
            evaluated_at_utc=int(raw["evaluated_at_utc"]),
            expires_at_utc=int(raw["expires_at_utc"]),
            status=str(raw.get("status", "PENDING")).upper(),
            outcome=str(raw["outcome"]).upper() if raw.get("outcome") else None,
            realized_r=Decimal(str(raw["realized_r"])) if raw.get("realized_r") is not None else None,
            accuracy_score=Decimal(str(raw["accuracy_score"])) if raw.get("accuracy_score") is not None else None,
            exit_price=Decimal(str(raw["exit_price"])) if raw.get("exit_price") is not None else None,
            graded_at_utc=int(raw["graded_at_utc"]) if raw.get("graded_at_utc") is not None else None,
            notes=str(raw.get("notes", "")),
        )

    def to_supabase_ledger_row(self) -> dict[str, Any]:
        """Map to optional additive `public.quant_calibration_ledger` table."""
        return {
            "snapshot_id": self.snapshot_id,
            "symbol": self.symbol,
            "direction": self.direction,
            "entry_price": str(self.entry),
            "stop_loss": str(self.stop_loss),
            "take_profit": str(self.take_profit),
            "net_rr": str(self.net_rr),
            "expected_value_r": str(self.expected_value_r),
            "conviction_score": self.conviction_score,
            "market_regime": self.market_regime,
            "evaluated_at_utc": self.evaluated_at_utc,
            "expires_at_utc": self.expires_at_utc,
            "status": self.status,
            "outcome": self.outcome,
            "realized_r": str(self.realized_r) if self.realized_r is not None else None,
            "accuracy_score": str(self.accuracy_score) if self.accuracy_score is not None else None,
            "exit_price": str(self.exit_price) if self.exit_price is not None else None,
            "graded_at_utc": self.graded_at_utc,
            "notes": self.notes,
        }

    def to_market_memory_lesson_row(self) -> dict[str, Any]:
        """Build strictly additive graded `calibration_lesson` audit row for `public.market_memory`.

        NEVER emits `record_type='live_prediction'` or `evaluation_status='pending'` or
        `record_type='evaluated_lesson'`, keeping existing `daily_drill.py` and `evaluator.py`
        100% isolated.
        """
        if self.status != "GRADED" or self.outcome is None:
            raise ValueError("Only GRADED CalibrationRecords may be mirrored to market_memory")

        exit_px = self.exit_price if self.exit_price is not None else self.entry
        pct_move = (
            ((exit_px - self.entry) * Decimal("100") / self.entry).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
            if self.entry > 0
            else Decimal("0.0000")
        )
        asset_key_map = {"XAUUSD": "XAU", "XAGUSD": "XAG", "EURUSD": "EUR", "BTCUSDT": "BTC"}
        asset_key = asset_key_map.get(self.symbol, self.symbol)
        bias_label = "bullish" if self.direction == "LONG" else "bearish"
        outcome_ar_map = {
            "HIT_TP": "تحقق الهدف (HIT_TP)",
            "HIT_SL": "تفعيل وقف الخسارة (HIT_SL)",
            "EXPIRED": "انتهت المدة دون تحقق الهدف (EXPIRED)",
        }
        outcome_ar = outcome_ar_map.get(self.outcome, self.outcome)
        r_str = str(self.realized_r) if self.realized_r is not None else "0.0000"
        acc_str = str(self.accuracy_score) if self.accuracy_score is not None else "0.00"

        lesson_en = (
            f"Quant Calibration Audit [{self.symbol} {self.direction}]: {self.outcome} "
            f"(realized {r_str}R, entry={self.entry}, sl={self.stop_loss}, tp={self.take_profit}, "
            f"exit={exit_px}, conviction={self.conviction_score}/100)."
        )
        lesson_ar = (
            f"تدقيق معايرة كمي [{self.symbol} {self.direction}]: {outcome_ar} "
            f"(العائد المحقق {r_str}R، دخول={self.entry}، وقف={self.stop_loss}، هدف={self.take_profit}، "
            f"إغلاق={exit_px}، درجة القناعة={self.conviction_score}/100)."
        )

        return {
            "event_key": f"quant-cal-{self.snapshot_id}",
            "record_type": "calibration_lesson",
            "event_timestamp": _utc_iso(self.evaluated_at_utc),
            "macro_regime": "quant_skills_calibration",
            "source_name": "RatePath Quant Skills",
            "source_url": "https://ratepathlive.com/#quant-calibration",
            "headline_en": f"Quant Calibration [{self.symbol} {self.direction}] -> {self.outcome}",
            "headline_ar": f"معايرة كمية [{self.symbol} {self.direction}] -> {outcome_ar}",
            "summary_en": lesson_en,
            "summary_ar": lesson_ar,
            "priced_in_warning": {
                "active": False,
                "severity": "low",
                "quant_calibration": self.to_dict(),
            },
            "assets_bias_24h": {asset_key: bias_label},
            "baseline_prices": {self.symbol: str(self.entry)},
            "realized_prices_24h": {self.symbol: str(exit_px)},
            "realized_changes_pct": {self.symbol: str(pct_move)},
            "evaluation_status": "graded",
            "accuracy_score": acc_str,
            "evaluated_at": _utc_iso(self.graded_at_utc or self.expires_at_utc),
            "lesson_en": lesson_en,
            "lesson_ar": lesson_ar,
        }


@dataclass(frozen=True)
class CalibrationStats:
    """Honest audited calibration statistics in exact `Decimal` (zero fabricated rates)."""

    total_recorded: int
    pending_count: int
    graded_count: int
    hit_tp_count: int
    hit_sl_count: int
    expired_count: int
    tp_hit_rate_pct: Decimal | None
    sl_hit_rate_pct: Decimal | None
    expired_rate_pct: Decimal | None
    avg_realized_r: Decimal | None
    cumulative_r: Decimal
    disclaimer_en: str = DISCLAIMER_EN
    disclaimer_ar: str = DISCLAIMER_AR

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_recorded": self.total_recorded,
            "pending_count": self.pending_count,
            "graded_count": self.graded_count,
            "hit_tp_count": self.hit_tp_count,
            "hit_sl_count": self.hit_sl_count,
            "expired_count": self.expired_count,
            "tp_hit_rate_pct": str(self.tp_hit_rate_pct) if self.tp_hit_rate_pct is not None else None,
            "sl_hit_rate_pct": str(self.sl_hit_rate_pct) if self.sl_hit_rate_pct is not None else None,
            "expired_rate_pct": str(self.expired_rate_pct) if self.expired_rate_pct is not None else None,
            "avg_realized_r": str(self.avg_realized_r) if self.avg_realized_r is not None else None,
            "cumulative_r": str(self.cumulative_r),
            "disclaimer_en": self.disclaimer_en,
            "disclaimer_ar": self.disclaimer_ar,
        }


def grade_calibration_record(
    record: CalibrationRecord,
    candles: Sequence[Candle],
    *,
    now_utc: int,
) -> CalibrationRecord:
    """Grade one PENDING `CalibrationRecord` strictly against published SL/TP levels.

    Rules (honest, non-inflated):
    - Checks bars strictly after `record.evaluated_at_utc` up to `record.expires_at_utc`
      in chronological order.
    - Conservative intrabar tie-breaker: if a single candle touches BOTH SL and TP,
      `HIT_SL` wins.
    - At `now_utc >= record.expires_at_utc` with neither barrier hit: `EXPIRED`
      with `accuracy_score = 0.00` (zero partial credit).
    """
    if record.status != "PENDING":
        return record

    post_bars = sorted(
        (c for c in candles if record.evaluated_at_utc < c.ts <= record.expires_at_utc),
        key=lambda bar: bar.ts,
    )
    is_long = record.direction == "LONG"

    for bar in post_bars:
        if is_long:
            if bar.low <= record.stop_loss:
                return CalibrationRecord(
                    snapshot_id=record.snapshot_id,
                    symbol=record.symbol,
                    direction=record.direction,
                    entry=record.entry,
                    stop_loss=record.stop_loss,
                    take_profit=record.take_profit,
                    net_rr=record.net_rr,
                    expected_value_r=record.expected_value_r,
                    conviction_score=record.conviction_score,
                    market_regime=record.market_regime,
                    evaluated_at_utc=record.evaluated_at_utc,
                    expires_at_utc=record.expires_at_utc,
                    status="GRADED",
                    outcome="HIT_SL",
                    realized_r=Decimal("-1.0000"),
                    accuracy_score=Decimal("0.00"),
                    exit_price=record.stop_loss,
                    graded_at_utc=bar.ts,
                    notes="Touched published stop_loss first (conservative SL-first rule).",
                )
            if bar.high >= record.take_profit:
                return CalibrationRecord(
                    snapshot_id=record.snapshot_id,
                    symbol=record.symbol,
                    direction=record.direction,
                    entry=record.entry,
                    stop_loss=record.stop_loss,
                    take_profit=record.take_profit,
                    net_rr=record.net_rr,
                    expected_value_r=record.expected_value_r,
                    conviction_score=record.conviction_score,
                    market_regime=record.market_regime,
                    evaluated_at_utc=record.evaluated_at_utc,
                    expires_at_utc=record.expires_at_utc,
                    status="GRADED",
                    outcome="HIT_TP",
                    realized_r=record.net_rr.quantize(QUANT_4DP, rounding=ROUND_HALF_UP),
                    accuracy_score=Decimal("100.00"),
                    exit_price=record.take_profit,
                    graded_at_utc=bar.ts,
                    notes="Touched published take_profit before stop_loss.",
                )
        else:
            if bar.high >= record.stop_loss:
                return CalibrationRecord(
                    snapshot_id=record.snapshot_id,
                    symbol=record.symbol,
                    direction=record.direction,
                    entry=record.entry,
                    stop_loss=record.stop_loss,
                    take_profit=record.take_profit,
                    net_rr=record.net_rr,
                    expected_value_r=record.expected_value_r,
                    conviction_score=record.conviction_score,
                    market_regime=record.market_regime,
                    evaluated_at_utc=record.evaluated_at_utc,
                    expires_at_utc=record.expires_at_utc,
                    status="GRADED",
                    outcome="HIT_SL",
                    realized_r=Decimal("-1.0000"),
                    accuracy_score=Decimal("0.00"),
                    exit_price=record.stop_loss,
                    graded_at_utc=bar.ts,
                    notes="Touched published stop_loss first (conservative SL-first rule).",
                )
            if bar.low <= record.take_profit:
                return CalibrationRecord(
                    snapshot_id=record.snapshot_id,
                    symbol=record.symbol,
                    direction=record.direction,
                    entry=record.entry,
                    stop_loss=record.stop_loss,
                    take_profit=record.take_profit,
                    net_rr=record.net_rr,
                    expected_value_r=record.expected_value_r,
                    conviction_score=record.conviction_score,
                    market_regime=record.market_regime,
                    evaluated_at_utc=record.evaluated_at_utc,
                    expires_at_utc=record.expires_at_utc,
                    status="GRADED",
                    outcome="HIT_TP",
                    realized_r=record.net_rr.quantize(QUANT_4DP, rounding=ROUND_HALF_UP),
                    accuracy_score=Decimal("100.00"),
                    exit_price=record.take_profit,
                    graded_at_utc=bar.ts,
                    notes="Touched published take_profit before stop_loss.",
                )

    if now_utc < record.expires_at_utc:
        return record

    # Horizon expired with neither SL nor TP hit -> EXPIRED (0.00 accuracy score, honest net R)
    final_px = post_bars[-1].close if post_bars else record.entry
    spec = get_instrument_spec(record.symbol)
    cost = round_trip_cost_per_unit(spec, record.entry)
    gross_risk = (record.entry - record.stop_loss) if is_long else (record.stop_loss - record.entry)
    net_risk = gross_risk + cost
    if net_risk > 0:
        net_pnl = (final_px - record.entry - cost) if is_long else (record.entry - final_px - cost)
        realized_r = (net_pnl / net_risk).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
    else:
        realized_r = Decimal("0.0000")

    return CalibrationRecord(
        snapshot_id=record.snapshot_id,
        symbol=record.symbol,
        direction=record.direction,
        entry=record.entry,
        stop_loss=record.stop_loss,
        take_profit=record.take_profit,
        net_rr=record.net_rr,
        expected_value_r=record.expected_value_r,
        conviction_score=record.conviction_score,
        market_regime=record.market_regime,
        evaluated_at_utc=record.evaluated_at_utc,
        expires_at_utc=record.expires_at_utc,
        status="GRADED",
        outcome="EXPIRED",
        realized_r=realized_r,
        accuracy_score=Decimal("0.00"),
        exit_price=final_px,
        graded_at_utc=now_utc,
        notes="24h horizon expired without touching published SL or TP (zero partial credit).",
    )


def compute_calibration_stats(records: Sequence[CalibrationRecord]) -> CalibrationStats:
    """Compute honest audited hit rates & realized R across all recorded setups."""
    total = len(records)
    pending = sum(1 for r in records if r.status == "PENDING")
    graded_rows = [r for r in records if r.status == "GRADED" and r.outcome is not None]
    graded = len(graded_rows)
    hit_tp = sum(1 for r in graded_rows if r.outcome == "HIT_TP")
    hit_sl = sum(1 for r in graded_rows if r.outcome == "HIT_SL")
    expired = sum(1 for r in graded_rows if r.outcome == "EXPIRED")

    cumulative_r = sum(
        (r.realized_r for r in graded_rows if r.realized_r is not None),
        Decimal("0.0000"),
    ).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)

    if graded == 0:
        return CalibrationStats(
            total_recorded=total,
            pending_count=pending,
            graded_count=0,
            hit_tp_count=0,
            hit_sl_count=0,
            expired_count=0,
            tp_hit_rate_pct=None,
            sl_hit_rate_pct=None,
            expired_rate_pct=None,
            avg_realized_r=None,
            cumulative_r=Decimal("0.0000"),
        )

    denom = Decimal(graded)
    tp_pct = (Decimal(hit_tp * 100) / denom).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
    sl_pct = (Decimal(hit_sl * 100) / denom).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
    exp_pct = (Decimal(expired * 100) / denom).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
    avg_r = (cumulative_r / denom).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)

    return CalibrationStats(
        total_recorded=total,
        pending_count=pending,
        graded_count=graded,
        hit_tp_count=hit_tp,
        hit_sl_count=hit_sl,
        expired_count=expired,
        tp_hit_rate_pct=tp_pct,
        sl_hit_rate_pct=sl_pct,
        expired_rate_pct=exp_pct,
        avg_realized_r=avg_r,
        cumulative_r=cumulative_r,
    )


class QuantCalibrationLedger:
    """Strictly additive calibration ledger backed by Upstash Redis, optional Supabase, or local JSON."""

    def __init__(
        self,
        *,
        redis_cache: UpstashRedisCache | None = None,
        supabase_url: str | None = None,
        supabase_key: str | None = None,
        local_path: Path | None = None,
        timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
        http_request: HttpRequestCallable | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        runtime_env = dict(env) if env is not None else load_runtime_env()
        self.redis_cache = redis_cache
        self.supabase_url = (
            supabase_url if supabase_url is not None else runtime_env.get("SUPABASE_URL", "")
        ).strip()
        self.supabase_key = (
            supabase_key if supabase_key is not None else runtime_env.get("SUPABASE_KEY", "")
        ).strip()
        self.local_path = local_path
        self.timeout_sec = max(1, int(timeout_sec))
        self._http_request: HttpRequestCallable = http_request or _default_http_request

    @property
    def has_live_supabase(self) -> bool:
        return (
            not is_placeholder_secret(self.supabase_url)
            and not is_placeholder_secret(self.supabase_key)
            and self.supabase_url.startswith(("http://", "https://"))
        )

    def _supabase_headers(self, *, prefer: str | None = None) -> dict[str, str]:
        headers = {
            "apikey": self.supabase_key,
            "Authorization": f"Bearer {self.supabase_key}",
            "User-Agent": SUPABASE_SERVER_USER_AGENT,
            "Content-Type": "application/json",
        }
        if prefer:
            headers["Prefer"] = prefer
        return headers

    def load_records(self) -> list[CalibrationRecord]:
        """Load calibration records from Redis (preferred live store) or local fallback."""
        raw_items: Any = None
        if self.redis_cache is not None and self.redis_cache.is_configured:
            raw_items = self.redis_cache.get_json(CALIBRATION_LEDGER_REDIS_KEY)

        if raw_items is None and self.local_path is not None and self.local_path.exists():
            try:
                text = self.local_path.read_text(encoding="utf-8")
                raw_items = json.loads(text) if text.strip() else []
            except (OSError, json.JSONDecodeError):
                raw_items = []

        if not isinstance(raw_items, list):
            return []

        parsed: list[CalibrationRecord] = []
        for item in raw_items:
            if not isinstance(item, Mapping):
                continue
            try:
                parsed.append(CalibrationRecord.from_dict(item))
            except (KeyError, ValueError):
                continue
        return parsed

    def save_records(self, records: Sequence[CalibrationRecord]) -> dict[str, Any]:
        """Persist bounded ledger + audited stats to Redis and/or local fallback."""
        trimmed = sorted(records, key=lambda r: r.evaluated_at_utc)[-CALIBRATION_MAX_RECORDS:]
        serialized = [r.to_dict() for r in trimmed]
        stats = compute_calibration_stats(trimmed)
        result: dict[str, Any] = {
            "count": len(trimmed),
            "redis_saved": False,
            "local_saved": False,
        }

        if self.redis_cache is not None and self.redis_cache.is_configured:
            w_ledger = self.redis_cache.set_json(
                CALIBRATION_LEDGER_REDIS_KEY,
                serialized,
                ttl_sec=CALIBRATION_LEDGER_TTL_SEC,
            )
            w_stats = self.redis_cache.set_json(
                CALIBRATION_STATS_REDIS_KEY,
                stats.to_dict(),
                ttl_sec=CALIBRATION_LEDGER_TTL_SEC,
            )
            result["redis_saved"] = bool(w_ledger.ok and w_stats.ok)

        if self.local_path is not None:
            self.local_path.parent.mkdir(parents=True, exist_ok=True)
            self.local_path.write_text(
                json.dumps(serialized, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            result["local_saved"] = True

        return result

    def _upsert_supabase_dedicated_table(self, record: CalibrationRecord) -> tuple[bool, str]:
        """Best-effort upsert into optional `public.quant_calibration_ledger` (soft-skips if unmigrated)."""
        if not self.has_live_supabase:
            return False, "SUPABASE_NOT_CONFIGURED"
        rest_base = _normalize_supabase_rest_base(self.supabase_url)
        url = f"{rest_base}/quant_calibration_ledger?on_conflict=snapshot_id"
        body = json.dumps([record.to_supabase_ledger_row()], ensure_ascii=False).encode("utf-8")
        try:
            status, text = self._http_request(
                "POST",
                url,
                self._supabase_headers(prefer="resolution=merge-duplicates,return=minimal"),
                body,
                self.timeout_sec,
            )
            if 200 <= status < 300:
                return True, "OK"
            if status == 404 or "PGRST205" in text or "42P01" in text:
                return False, "OPTIONAL_TABLE_NOT_CREATED"
            return False, f"HTTP_{status}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"{type(exc).__name__}"

    def _mirror_graded_lesson_to_market_memory(self, record: CalibrationRecord) -> tuple[bool, str]:
        """Mirror a finalized graded quant audit strictly as `calibration_lesson` (`graded`)."""
        if not self.has_live_supabase:
            return False, "SUPABASE_NOT_CONFIGURED"
        if record.status != "GRADED" or record.outcome is None:
            return False, "NOT_GRADED"
        rest_base = _normalize_supabase_rest_base(self.supabase_url)
        url = f"{rest_base}/market_memory?on_conflict=event_key"
        body = json.dumps([record.to_market_memory_lesson_row()], ensure_ascii=False).encode("utf-8")
        try:
            status, text = self._http_request(
                "POST",
                url,
                self._supabase_headers(prefer="resolution=merge-duplicates,return=minimal"),
                body,
                self.timeout_sec,
            )
            if 200 <= status < 300:
                return True, "OK"
            return False, f"HTTP_{status}:{text[:120]}"
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return False, f"{type(exc).__name__}"

    def record_high_conviction(
        self,
        decision: ConvictionDecision,
        *,
        horizon_sec: int = DEFAULT_HORIZON_SEC,
        duplicate_cooldown_sec: int = DEFAULT_DUPLICATE_COOLDOWN_SEC,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Record a `HIGH_CONVICTION` decision into the calibration ledger (idempotent + deduped)."""
        if decision.signal_state != "HIGH_CONVICTION":
            return {"recorded": False, "reason": "NOT_HIGH_CONVICTION", "snapshot_id": None}
        if (
            decision.entry is None
            or decision.stop_loss is None
            or decision.take_profit is None
            or decision.time_machine is None
            or decision.direction not in ("LONG", "SHORT")
        ):
            return {"recorded": False, "reason": "MISSING_REFERENCE_LEVELS", "snapshot_id": None}

        snapshot_id = f"{decision.symbol.upper()}-{decision.evaluated_at_utc}"
        records = self.load_records()

        for existing in records:
            if existing.snapshot_id == snapshot_id:
                return {"recorded": False, "reason": "DUPLICATE_SNAPSHOT_ID", "snapshot_id": snapshot_id}
            if (
                existing.status == "PENDING"
                and existing.symbol == decision.symbol.upper()
                and existing.direction == decision.direction
                and abs(decision.evaluated_at_utc - existing.evaluated_at_utc) < duplicate_cooldown_sec
            ):
                return {"recorded": False, "reason": "ACTIVE_PENDING_COOLDOWN", "snapshot_id": existing.snapshot_id}

        new_rec = CalibrationRecord(
            snapshot_id=snapshot_id,
            symbol=decision.symbol.upper(),
            direction=decision.direction,
            entry=decision.entry,
            stop_loss=decision.stop_loss,
            take_profit=decision.take_profit,
            net_rr=decision.time_machine.net_rr,
            expected_value_r=decision.time_machine.expected_value_r,
            conviction_score=decision.conviction_score,
            market_regime=decision.market_regime,
            evaluated_at_utc=decision.evaluated_at_utc,
            expires_at_utc=decision.evaluated_at_utc + int(horizon_sec),
            status="PENDING",
        )

        if not persist:
            return {"recorded": False, "reason": "DRY_RUN", "snapshot_id": snapshot_id, "record": new_rec.to_dict()}

        records.append(new_rec)
        save_info = self.save_records(records)
        sb_ok, sb_status = self._upsert_supabase_dedicated_table(new_rec)
        return {
            "recorded": True,
            "reason": "RECORDED",
            "snapshot_id": snapshot_id,
            "record": new_rec.to_dict(),
            "storage": save_info,
            "supabase_dedicated_table": {"ok": sb_ok, "status": sb_status},
        }

    def grade_pending_for_symbol(
        self,
        symbol: str,
        candles: Sequence[Candle],
        *,
        now_utc: int,
        persist: bool = True,
    ) -> dict[str, Any]:
        """Grade all PENDING records for `symbol` using subsequent `candles` (SL-first rule)."""
        sym = symbol.strip().upper()
        records = self.load_records()
        updated_records: list[CalibrationRecord] = []
        newly_graded: list[CalibrationRecord] = []

        for rec in records:
            if rec.symbol == sym and rec.status == "PENDING":
                graded = grade_calibration_record(rec, candles, now_utc=now_utc)
                updated_records.append(graded)
                if graded.status == "GRADED":
                    newly_graded.append(graded)
            else:
                updated_records.append(rec)

        mirror_results: list[dict[str, Any]] = []
        save_info: dict[str, Any] = {"skipped": not persist}
        if persist and newly_graded:
            save_info = self.save_records(updated_records)
            for rec in newly_graded:
                tbl_ok, tbl_status = self._upsert_supabase_dedicated_table(rec)
                mem_ok, mem_status = self._mirror_graded_lesson_to_market_memory(rec)
                mirror_results.append(
                    {
                        "snapshot_id": rec.snapshot_id,
                        "outcome": rec.outcome,
                        "dedicated_table": {"ok": tbl_ok, "status": tbl_status},
                        "market_memory_lesson": {"ok": mem_ok, "status": mem_status},
                    }
                )

        stats = compute_calibration_stats(updated_records)
        return {
            "symbol": sym,
            "graded_count_this_run": len(newly_graded),
            "newly_graded": [r.to_dict() for r in newly_graded],
            "mirror_results": mirror_results,
            "storage": save_info,
            "stats": stats.to_dict(),
        }

    def publish_stats_heartbeat(
        self,
        *,
        evaluated_at_utc: int,
        wait_no_edge_symbols: Sequence[str] = (),
        persist: bool = True,
    ) -> dict[str, Any]:
        """Always publish live calibration stats + cycle heartbeat so `/sim stats` is never empty `null`."""
        records = self.load_records()
        stats_payload = compute_calibration_stats(records).to_dict()

        prev_cycles = 0
        prev_wait_cycles = 0
        if self.redis_cache is not None and self.redis_cache.is_configured:
            prev = self.redis_cache.get_json(CALIBRATION_STATS_REDIS_KEY)
            if isinstance(prev, Mapping):
                try:
                    prev_cycles = max(0, int(prev.get("cycles_audited", 0)))
                    prev_wait_cycles = max(0, int(prev.get("wait_no_edge_cycles", 0)))
                except (TypeError, ValueError):
                    prev_cycles = 0
                    prev_wait_cycles = 0

        stats_payload["last_cycle_utc"] = int(evaluated_at_utc)
        stats_payload["cycles_audited"] = prev_cycles + 1
        stats_payload["wait_no_edge_cycles"] = prev_wait_cycles + (1 if wait_no_edge_symbols else 0)
        stats_payload["last_wait_no_edge_symbols"] = [str(s).upper() for s in wait_no_edge_symbols]

        saved = False
        if persist and self.redis_cache is not None and self.redis_cache.is_configured:
            w = self.redis_cache.set_json(
                CALIBRATION_STATS_REDIS_KEY,
                stats_payload,
                ttl_sec=CALIBRATION_LEDGER_TTL_SEC,
            )
            saved = bool(w.ok)

        return {"saved": saved, "stats": stats_payload}
