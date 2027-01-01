"""High-Conviction VIP Forecast Engine, Hidden Shadow Trainer & Reply-on-Hit Self-Learner.

Architecture (Pure Decimal & Integer Math — ZERO floats, Explicit UTF-8):
1. **VIP High-Conviction Directional Forecasts (`vip_ar` & `vip_en` ONLY)**:
   - Evaluates the 11 most-traded global assets: Gold (`XAU`), Silver (`XAG`), US Dollar (`USD`),
     Euro (`EUR`), British Pound (`GBP`), Bitcoin (`BTC`), Ethereum (`ETH`), Solana (`SOL`),
     XRP (`XRP`), BNB (`BNB`), and Dogecoin (`DOGE`).
   - Publishes ONLY when multi-factor confluence, Agent 8 quant conviction, and Orchestrator/Auditor
     alignment exceed strict high-confidence thresholds (zero spam, 24h per-asset cooldown).
   - Always includes explicit Arabic/English disclaimer stating it is a data-based probabilistic
     forecast, not exact financial advice ("والله أعلم" / "and God knows best").
   - Captures and persists the exact Telegram `message_id` per VIP channel.

2. **Automatic Reply-on-Hit Confirmation (`reply_to_message_id`)**:
   - Continuously checks active VIP forecasts on every 5-minute `run_cycle.py` tick and 20-minute
     swarm cycle.
   - The moment a published forecast achieves its directional move threshold, sends a direct
     Telegram **Reply** referencing the exact original VIP post with entry price, current price,
     percentage move, elapsed time, and transparency reminder (strictly once per forecast).

3. **Hidden Shadow Training Predictions (`is_shadow=True` — ZERO Telegram Output)**:
   - Silently logs directional signals across all 11 most-traded assets (throttled 1 per asset
     every 6h) with full factor-vote & macro-regime snapshots.
   - Tracks market shifts continuously without displaying unverified calls to users.

4. **Diagnostic Root-Cause Analysis & Closed-Loop Factor Reinforcement**:
   - On HIT: Reinforces (`+3`..`+4`, bounded `50..150`) the exact indicator weights (`ema_trend`,
     `rsi_momentum`, `macd_slope`, `derivatives_funding`, `macro_dxy_yield`, `stablecoin_flow`)
     that produced the winning forecast inside Upstash Redis `ratepath:evolution_profile_v1`.
   - On MISS: Diagnoses WHAT CHANGED in the market (`dxy_reversal`, `yield_shock`,
     `derivatives_funding_flush`, `macro_news_override`, `high_volatility_whipsaw`, or
     `false_technical_signal`), penalizes misleading factors (`-4`..`-5`), rewards dissenting
     factors that predicted the actual direction (`+2`), and writes a targeted bilingual
     `calibration_lesson` into Supabase `public.market_memory` for Agent 6.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any, Literal

import httpx

from backend.agents.contracts import (
    AgentReport,
    CANONICAL_BIAS_ASSETS,
    OrchestratorDecision,
    utc_now_iso,
)
from backend.agents.strategic_planner import (
    ASSET_WEIGHT_CATEGORIES,
    DEFAULT_FACTOR_WEIGHTS,
    LEARNED_MAX_FACTOR_WEIGHT,
    LEARNED_MIN_FACTOR_WEIGHT,
    LOCAL_EVOLUTION_STATE_PATH,
    MAX_FACTOR_WEIGHT,
    MIN_FACTOR_WEIGHT,
    asset_weight_category,
    default_category_factor_weights,
    load_evolution_profile,
    save_evolution_profile,
)
from backend.config import (
    CATALOG_FEED_TARGET_PATH,
    SUPABASE_SERVER_USER_AGENT,
    WORKSPACE_ROOT,
    Settings,
    enforce_utf8_runtime,
    sanitize_syria_flag_emoji,
)
from backend.evaluator import (
    MarketMemoryStore,
    build_deterministic_embedding,
    extract_price_snapshot,
)
from backend.math_engine import (
    QUANT_2DP,
    QUANT_4DP,
    format_decimal,
    loads_decimal_json,
    parse_strict_decimal,
)
from backend.telegram_bot import (
    _esc,
    _send_telegram_payload,
    normalize_preserve_newlines,
    send_admin_watchdog_alert,
)
import logging

log = logging.getLogger(__name__)

ACTIVE_FORECASTS_REDIS_KEY: str = "ratepath:forecasts:active_v1"
VIP_COOLDOWN_REDIS_PREFIX: str = "ratepath:vip_forecast:cd:"
SHADOW_COOLDOWN_REDIS_PREFIX: str = "ratepath:shadow_forecast:cd:"
LOCAL_FORECASTS_PATH: Path = WORKSPACE_ROOT / "backend" / "forecasts_active.tmp.json"
LOCAL_FORECAST_COOLDOWN_PATH: Path = WORKSPACE_ROOT / "backend" / "forecast_cooldowns.tmp.json"
REMOTE_CATALOG_FEED_URL: str = (
    "https://raw.githubusercontent.com/pathrate-afk/ratepath/live-data/catalog_feed.json"
)

ForecastHorizon = Literal["short_term_scalp", "long_term_invest"]

VIP_COOLDOWN_SECONDS: int = 86400        # 24 hours per asset for short-term VIP calls
VIP_LONG_COOLDOWN_SECONDS: int = 604800  # 7 days per asset for long-term investment VIP calls
SHADOW_COOLDOWN_SECONDS: int = 21600     # 6 hours per asset for short-term shadow training
SHADOW_LONG_COOLDOWN_SECONDS: int = 172800  # 48 hours per asset for long-term shadow training
MAX_VIP_FORECASTS_PER_CYCLE: int = 2
MAX_ACTIVE_LEDGER_SIZE: int = 120

# Strict allow-list of (ASSET_SYMBOL, HORIZON) pairs eligible to publish to VIP channels.
# Empty by default: all directional forecasts run in shadow mode (logged & graded, zero VIP posts).
ELIGIBLE_FORECAST_PAIRS: frozenset[tuple[str, str]] = frozenset()
FORECAST_MATURITY_HOURS: int = 24
FORECAST_EXPIRY_HOURS: int = 48
LONG_TERM_DEFAULT_MATURITY_HOURS: int = 240
LONG_TERM_DEFAULT_EXPIRY_HOURS: int = 504

VIP_MIN_ABS_SCORE: int = 52
VIP_WEAK_ASSET_MIN_ABS_SCORE: int = 64
VIP_MIN_CONFIDENCE: int = 72
VIP_MIN_ORCHESTRATOR_CONVICTION: int = 74
SHADOW_MIN_ABS_SCORE: int = 35
SHADOW_CONFLUENCE_MIN_ABS_SCORE: int = 28
LONG_TERM_VIP_MIN_ABS_SCORE: int = 62
LONG_TERM_WEAK_MIN_ABS_SCORE: int = 70
LONG_TERM_SHADOW_MIN_ABS_SCORE: int = 46

EPOCH_UTC: datetime = datetime(1970, 1, 1, tzinfo=timezone.utc)
PCT_100: Decimal = Decimal("100")


@dataclass(frozen=True)
class ForecastAssetSpec:
    symbol: str
    category: Literal["metal", "fiat", "crypto"]
    emoji: str
    name_ar: str
    name_en: str
    prefix: str
    quant: Decimal
    hit_pct: Decimal         # Decisive directional move triggering immediate confirmation
    mature_hit_pct: Decimal  # Minimum directional move at 24h close to count as hit
    miss_pct: Decimal        # Opposite move magnitude counting as miss


FORECAST_ASSET_SPECS: dict[str, ForecastAssetSpec] = {
    "XAU": ForecastAssetSpec("XAU", "metal", "🪙", "الذهب (أونصة XAU)", "Gold (XAU/USD)", "$", QUANT_2DP, Decimal("0.90"), Decimal("0.55"), Decimal("0.85")),
    "XAG": ForecastAssetSpec("XAG", "metal", "⚪", "الفضة (أونصة XAG)", "Silver (XAG/USD)", "$", QUANT_2DP, Decimal("1.40"), Decimal("0.85"), Decimal("1.30")),
    "USD": ForecastAssetSpec("USD", "fiat", "💵", "مؤشر الدولار (DXY)", "US Dollar Index (DXY)", "", QUANT_2DP, Decimal("0.55"), Decimal("0.35"), Decimal("0.55")),
    "EUR": ForecastAssetSpec("EUR", "fiat", "💶", "اليورو (EUR/USD)", "Euro (EUR/USD)", "$", QUANT_4DP, Decimal("0.55"), Decimal("0.35"), Decimal("0.55")),
    "GBP": ForecastAssetSpec("GBP", "fiat", "💷", "الجنيه الإسترليني (GBP/USD)", "British Pound (GBP/USD)", "$", QUANT_4DP, Decimal("0.60"), Decimal("0.35"), Decimal("0.60")),
    "BTC": ForecastAssetSpec("BTC", "crypto", "₿", "بيتكوين (BTC)", "Bitcoin (BTC)", "$", QUANT_2DP, Decimal("2.20"), Decimal("1.30"), Decimal("2.20")),
    "ETH": ForecastAssetSpec("ETH", "crypto", "Ξ", "إيثيريوم (ETH)", "Ethereum (ETH)", "$", QUANT_2DP, Decimal("2.60"), Decimal("1.50"), Decimal("2.60")),
    "SOL": ForecastAssetSpec("SOL", "crypto", "◎", "سولانا (SOL)", "Solana (SOL)", "$", QUANT_2DP, Decimal("3.20"), Decimal("1.80"), Decimal("3.20")),
    "XRP": ForecastAssetSpec("XRP", "crypto", "💎", "ريبل (XRP)", "XRP", "$", QUANT_4DP, Decimal("3.00"), Decimal("1.70"), Decimal("3.00")),
    "BNB": ForecastAssetSpec("BNB", "crypto", "🟡", "عملة BNB", "BNB", "$", QUANT_2DP, Decimal("2.50"), Decimal("1.40"), Decimal("2.50")),
    "DOGE": ForecastAssetSpec("DOGE", "crypto", "🐕", "دوجكوين (DOGE)", "Dogecoin (DOGE)", "$", QUANT_4DP, Decimal("3.50"), Decimal("2.00"), Decimal("3.50")),
}

_FACTOR_LABELS_AR: dict[str, str] = {
    "ema_trend": "توافق المتوسطات (EMA10/20/50)",
    "rsi_momentum": "زخم القوة النسبية (RSI 14)",
    "macd_slope": "ميل زخم (MACD)",
    "derivatives_funding": "تمويل المشتقات والرافعة المالية",
    "macro_dxy_yield": "ضغط الدولار والعوائد (DXY / US10Y)",
    "stablecoin_flow": "تدفقات العملات المستقرة (USDT / USDC)",
    "structural_trend": "الاتجاه الهيكلي طويل المدى (EMA20/50 والميل الأسبوعي)",
}

_FACTOR_LABELS_EN: dict[str, str] = {
    "ema_trend": "EMA10/20/50 trend structure",
    "rsi_momentum": "RSI(14) momentum regime",
    "macd_slope": "MACD momentum slope",
    "derivatives_funding": "perpetual funding positioning",
    "macro_dxy_yield": "USD Index (DXY) & US10Y macro driver",
    "stablecoin_flow": "USDT/USDC net liquidity flow",
    "structural_trend": "multi-week structural trend (EMA20/50 slope)",
}


def _utc_epoch_seconds(now: datetime | None = None) -> int:
    dt = now or datetime.now(timezone.utc)
    delta = dt - EPOCH_UTC
    return delta.days * 86400 + delta.seconds


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def _fmt_price(spec: ForecastAssetSpec, val: Decimal) -> str:
    formatted = format_decimal(val, spec.quant)
    if "." in formatted:
        int_part, frac_part = formatted.split(".", 1)
        num_str = f"{int(int_part):,}.{frac_part}"
    else:
        num_str = f"{int(formatted):,}"
    return f"{spec.prefix}{num_str}"


def _format_elapsed_label(seconds: int, lang: Literal["ar", "en"]) -> str:
    mins = max(1, seconds // 60)
    if mins < 60:
        return f"{mins} دقيقة" if lang == "ar" else f"{mins}m"
    hours = mins // 60
    rem_mins = mins % 60
    if hours >= 24:
        days = hours // 24
        rem_hours = hours % 24
        if lang == "ar":
            if days == 1:
                return f"يوم و{rem_hours} ساعات" if rem_hours >= 2 else "يوم واحد"
            if days == 2:
                return "يومين"
            return f"{days} أيام" if days <= 10 else f"{days} يوماً"
        return f"{days}d {rem_hours}h" if rem_hours >= 2 else f"{days}d"
    if lang == "ar":
        if hours == 1:
            return f"ساعة و{rem_mins} دقيقة" if rem_mins >= 5 else "ساعة واحدة"
        if hours == 2:
            return f"ساعتين و{rem_mins} دقيقة" if rem_mins >= 5 else "ساعتين"
        return f"{hours} ساعات" if hours <= 10 else f"{hours} ساعة"
    return f"{hours}h {rem_mins}m" if rem_mins >= 5 else f"{hours}h"


# ---------------------------------------------------------------------------
# Price Extraction Across All 11 Most-Traded Assets (Pure Decimal)
# ---------------------------------------------------------------------------


def extract_extended_price_map(
    live_feed: dict[str, Any] | None,
    catalog_feed: dict[str, Any] | None = None,
    *,
    quant_prices: dict[str, str] | None = None,
) -> dict[str, Decimal]:
    """Extract exact Decimal spot prices for all 11 most-traded forecast assets."""
    prices: dict[str, Decimal] = {}

    if isinstance(live_feed, dict):
        gold_oz = live_feed.get("gold", {}).get("prices", {}).get("XAU_OZ")
        if gold_oz:
            try:
                prices["XAU"] = parse_strict_decimal(str(gold_oz), field_name="fc.XAU")
            except Exception as exc:
                log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)
        fiat_rates = live_feed.get("fiat", {}).get("rates", {})
        for fx_sym in ("EUR", "GBP"):
            usd_per_u = (fiat_rates.get(fx_sym) or {}).get("usd_per_unit")
            if usd_per_u:
                try:
                    prices[fx_sym] = parse_strict_decimal(str(usd_per_u), field_name=f"fc.{fx_sym}")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)
        try:
            snap = extract_price_snapshot(live_feed)
            if snap.get("USD_INDEX_PROXY"):
                prices["USD_PROXY"] = parse_strict_decimal(
                    snap["USD_INDEX_PROXY"], field_name="fc.USD_PROXY"
                )
        except Exception as exc:
            log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)
        crypto_assets = live_feed.get("crypto", {}).get("assets", {})
        for sym in ("BTC", "ETH", "SOL"):
            sp = (crypto_assets.get(sym) or {}).get("spot_price")
            if sp:
                try:
                    prices[sym] = parse_strict_decimal(str(sp), field_name=f"fc.{sym}")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)

    if isinstance(catalog_feed, dict):
        metals = catalog_feed.get("metals", {})
        if "XAU" not in prices:
            xau_cat = (metals.get("XAU_OZ") or {}).get("price_usd")
            if xau_cat:
                try:
                    prices["XAU"] = parse_strict_decimal(str(xau_cat), field_name="fc.cat.XAU")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)
        xag_cat = (metals.get("XAG_OZ") or {}).get("price_usd")
        if xag_cat:
            try:
                prices["XAG"] = parse_strict_decimal(str(xag_cat), field_name="fc.cat.XAG")
            except Exception as exc:
                log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)
        for coin in catalog_feed.get("crypto") or []:
            if not isinstance(coin, dict):
                continue
            csym = str(coin.get("symbol") or "").strip().upper()
            if csym in FORECAST_ASSET_SPECS and csym not in prices and coin.get("price_usd"):
                try:
                    prices[csym] = parse_strict_decimal(
                        str(coin["price_usd"]), field_name=f"fc.cat.{csym}"
                    )
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)

    if isinstance(quant_prices, dict):
        for qsym, qval in quant_prices.items():
            sym = str(qsym).strip().upper()
            if not qval:
                continue
            if sym == "USD":
                try:
                    prices["USD"] = parse_strict_decimal(str(qval), field_name="fc.quant.USD")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)
            elif sym in FORECAST_ASSET_SPECS and sym not in prices:
                try:
                    prices[sym] = parse_strict_decimal(str(qval), field_name=f"fc.quant.{sym}")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.extract_extended_price_map failed: %s", exc)

    return prices


async def load_latest_catalog_feed(
    catalog_path: Path = CATALOG_FEED_TARGET_PATH,
    *,
    client: httpx.AsyncClient | None = None,
    allow_remote: bool = True,
) -> dict[str, Any]:
    """Load fresh `catalog_feed.json` (pulling remote `live-data` copy if local copy is stale)."""
    local_data: dict[str, Any] = {}
    local_fresh = False
    if catalog_path.exists():
        try:
            local_data = loads_decimal_json(catalog_path.read_text(encoding="utf-8"))
            gen_dt = _parse_iso_utc(local_data.get("meta", {}).get("generated_at"))
            if gen_dt is not None:
                age = datetime.now(timezone.utc) - gen_dt
                local_fresh = (age.days * 86400 + age.seconds) <= 1800
        except Exception:
            local_data = {}

    if local_fresh or not allow_remote or catalog_path != CATALOG_FEED_TARGET_PATH:
        return local_data

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(10))
    try:
        resp = await http_client.get(
            REMOTE_CATALOG_FEED_URL,
            headers={"User-Agent": SUPABASE_SERVER_USER_AGENT},
        )
        if resp.status_code == 200 and resp.text.strip():
            remote = loads_decimal_json(resp.text)
            if isinstance(remote, dict) and remote.get("crypto"):
                return remote
    except Exception as exc:
        log.warning("backend.agents.forecast_tracker.load_latest_catalog_feed failed: %s", exc)
    finally:
        if owns_client:
            await http_client.aclose()
    return local_data


async def _fetch_live_dxy_spot(client: httpx.AsyncClient) -> Decimal | None:
    """Fetch current DX-Y.NYB index spot strictly when an active USD/DXY forecast requires check."""
    try:
        resp = await client.get(
            "https://query1.finance.yahoo.com/v8/finance/chart/DX-Y.NYB",
            params={"range": "5d", "interval": "1d"},
            headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0 RatePathForecast/2.0"},
            timeout=httpx.Timeout(7),
        )
        if resp.status_code != 200:
            return None
        payload = json.loads(resp.text)
        res = (payload.get("chart", {}).get("result") or [None])[0]
        if not isinstance(res, dict):
            return None
        px = (res.get("meta") or {}).get("regularMarketPrice")
        if px is not None:
            return parse_strict_decimal(str(px), field_name="live.dxy")
    except Exception:
        return None
    return None


# ---------------------------------------------------------------------------
# Upstash Redis + Local Fallback Ledger & Cooldown Store
# ---------------------------------------------------------------------------


async def _upstash_cmd(
    settings: Settings,
    cmd: list[str],
    *,
    client: httpx.AsyncClient | None = None,
) -> Any:
    if not settings.has_live_upstash:
        return None
    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
    try:
        resp = await http_client.post(
            settings.upstash_redis_rest_url.rstrip("/"),
            headers={
                "Authorization": f"Bearer {settings.upstash_redis_rest_token}",
                "Content-Type": "application/json",
            },
            content=json.dumps(cmd, ensure_ascii=False).encode("utf-8"),
        )
        if resp.status_code == 200:
            return json.loads(resp.text).get("result")
    except Exception:
        return None
    finally:
        if owns_client:
            await http_client.aclose()
    return None


class ForecastLedgerStore:
    """Persists active & recent VIP/Shadow forecasts and per-asset cooldowns in Upstash + local JSON."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        local_ledger_path: Path = LOCAL_FORECASTS_PATH,
        local_cooldown_path: Path = LOCAL_FORECAST_COOLDOWN_PATH,
    ) -> None:
        self.settings = settings or Settings.load()
        self.local_ledger_path = local_ledger_path
        self.local_cooldown_path = local_cooldown_path

    def _read_local_ledger(self) -> list[dict[str, Any]]:
        if not self.local_ledger_path.exists():
            return []
        try:
            data = json.loads(self.local_ledger_path.read_text(encoding="utf-8"))
            return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []
        except Exception:
            return []

    def _write_local_ledger(self, records: list[dict[str, Any]]) -> None:
        self.local_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        trimmed = records[-MAX_ACTIVE_LEDGER_SIZE:]
        self.local_ledger_path.write_text(
            json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    async def load_forecasts(self, *, client: httpx.AsyncClient | None = None) -> list[dict[str, Any]]:
        raw = await _upstash_cmd(self.settings, ["GET", ACTIVE_FORECASTS_REDIS_KEY], client=client)
        if raw:
            try:
                parsed = json.loads(str(raw))
                if isinstance(parsed, list):
                    return [r for r in parsed if isinstance(r, dict)]
            except Exception as exc:
                log.warning("backend.agents.forecast_tracker.load_forecasts failed: %s", exc)
        return self._read_local_ledger()

    async def save_forecasts(
        self,
        records: list[dict[str, Any]],
        *,
        client: httpx.AsyncClient | None = None,
    ) -> bool:
        trimmed = records[-MAX_ACTIVE_LEDGER_SIZE:]
        self._write_local_ledger(trimmed)
        res = await _upstash_cmd(
            self.settings,
            ["SET", ACTIVE_FORECASTS_REDIS_KEY, json.dumps(trimmed, ensure_ascii=False)],
            client=client,
        )
        return res == "OK"

    async def claim_cooldown(
        self,
        asset: str,
        *,
        mode: Literal["vip_published", "shadow"],
        horizon: ForecastHorizon = "short_term_scalp",
        now_utc: datetime | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> bool:
        """Atomically claim per-asset+horizon cooldown (24h/7d VIP, 6h/48h Shadow). Returns True if allowed."""
        prefix = VIP_COOLDOWN_REDIS_PREFIX if mode == "vip_published" else SHADOW_COOLDOWN_REDIS_PREFIX
        if mode == "vip_published":
            ttl = VIP_LONG_COOLDOWN_SECONDS if horizon == "long_term_invest" else VIP_COOLDOWN_SECONDS
        else:
            ttl = SHADOW_LONG_COOLDOWN_SECONDS if horizon == "long_term_invest" else SHADOW_COOLDOWN_SECONDS
        redis_key = f"{prefix}{asset.upper()}:{horizon}"
        now_ts = _utc_epoch_seconds(now_utc)

        if self.settings.has_live_upstash:
            res = await _upstash_cmd(
                self.settings,
                ["SET", redis_key, str(now_ts), "EX", str(ttl), "NX"],
                client=client,
            )
            if res is not None:
                return res == "OK"
            # SET ... NX returns None in Upstash REST when key already exists
            existing = await _upstash_cmd(self.settings, ["GET", redis_key], client=client)
            if existing is not None:
                return False

        # Local JSON fallback
        local_map: dict[str, int] = {}
        if self.local_cooldown_path.exists():
            try:
                parsed = json.loads(self.local_cooldown_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    local_map = {str(k): int(v) for k, v in parsed.items()}
            except Exception:
                local_map = {}

        prev_ts = local_map.get(redis_key)
        if prev_ts is not None and (now_ts - prev_ts) < ttl:
            return False

        local_map[redis_key] = now_ts
        self.local_cooldown_path.parent.mkdir(parents=True, exist_ok=True)
        self.local_cooldown_path.write_text(
            json.dumps(local_map, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        return True


# ---------------------------------------------------------------------------
# Two-Tier Candidate Selection (High-Conviction VIP vs Hidden Shadow)
# ---------------------------------------------------------------------------


def _extract_macro_context(reports: list[AgentReport]) -> dict[str, str]:
    by_id = {r.agent_id: r for r in reports if r.healthy}
    macro = by_id.get("agent_4_macro_life_filter")
    solvency = by_id.get("agent_5_crypto_solvency")
    quant = by_id.get("agent_8_quant_macro")
    ctx: dict[str, str] = {
        "macro_direction": macro.signal_direction if macro else "neutral",
        "solvency_direction": solvency.signal_direction if solvency else "neutral",
    }
    if quant:
        for k in ("dxy_24h_pct", "us10y_24h_pct", "btc_funding_8h_pct"):
            if quant.metrics.get(k) is not None:
                ctx[k] = str(quant.metrics[k])
    if solvency and solvency.metrics.get("stablecoin_net_flow_24h_m") is not None:
        ctx["stablecoin_net_flow_24h_m"] = str(solvency.metrics["stablecoin_net_flow_24h_m"])
    return ctx


def _anchor_horizon_levels(
    entry_dec: Decimal,
    direction: Literal["bullish", "bearish"],
    horizon: ForecastHorizon,
    volatility_pct: Any,
    spec: ForecastAssetSpec,
) -> tuple[str, str]:
    """Compute target & invalidation levels strictly anchored to live `entry_dec` (ZERO drift vs daily close)."""
    vol_dec: Decimal | None = None
    if volatility_pct is not None and str(volatility_pct).strip():
        try:
            v = parse_strict_decimal(str(volatility_pct), field_name="anchor.vol")
            if v > Decimal("0.20"):
                vol_dec = v
        except Exception:
            vol_dec = None
    if vol_dec is None:
        vol_dec = Decimal("1.80") if spec.category == "crypto" else Decimal("0.55")

    tgt_mult = Decimal("4.2") if horizon == "long_term_invest" else Decimal("1.4")
    inv_mult = Decimal("2.4") if horizon == "long_term_invest" else Decimal("1.0")
    min_tgt_pct = (
        (spec.hit_pct * Decimal("2.4")) if horizon == "long_term_invest" else spec.hit_pct
    )
    min_inv_pct = (
        (spec.miss_pct * Decimal("1.8")) if horizon == "long_term_invest" else spec.miss_pct
    )

    with localcontext() as ctx:
        ctx.prec = 28
        tgt_pct = max(min_tgt_pct, vol_dec * tgt_mult)
        inv_pct = max(min_inv_pct, vol_dec * inv_mult)
        step_tgt = entry_dec * (tgt_pct / PCT_100)
        step_inv = entry_dec * (inv_pct / PCT_100)
        if direction == "bullish":
            target = (entry_dec + step_tgt).quantize(spec.quant, rounding=ROUND_HALF_UP)
            inval = max(Decimal("0.0001"), (entry_dec - step_inv)).quantize(spec.quant, rounding=ROUND_HALF_UP)
        else:
            target = max(Decimal("0.0001"), (entry_dec - step_tgt)).quantize(spec.quant, rounding=ROUND_HALF_UP)
            inval = (entry_dec + step_inv).quantize(spec.quant, rounding=ROUND_HALF_UP)
    return format(target, "f"), format(inval, "f")


def select_forecast_candidates(
    reports: list[AgentReport],
    decision: OrchestratorDecision,
    *,
    evolution_profile: dict[str, Any] | None = None,
    live_prices: dict[str, Decimal] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split Agent 8 signals into (high_conviction_vip_candidates, hidden_shadow_candidates)."""
    by_id = {r.agent_id: r for r in reports if r.healthy}
    quant = by_id.get("agent_8_quant_macro")
    if not quant or not quant.metrics.get("extended_quant_json"):
        return [], []

    try:
        ext_map = json.loads(quant.metrics["extended_quant_json"])
    except Exception:
        return [], []
    if not isinstance(ext_map, dict):
        return [], []

    evo = evolution_profile or {}
    weak_assets = {str(a).upper() for a in evo.get("weak_assets", [])}
    macro_ctx = _extract_macro_context(reports)
    solvency = by_id.get("agent_5_crypto_solvency")
    stable_flow_vote = 0
    if solvency:
        if "STABLECOIN_INFLOW" in solvency.flags:
            stable_flow_vote = 1
        elif "STABLECOIN_OUTFLOW" in solvency.flags:
            stable_flow_vote = -1

    prices = live_prices or {}
    vip_candidates: list[dict[str, Any]] = []
    shadow_candidates: list[dict[str, Any]] = []

    for sym, spec in FORECAST_ASSET_SPECS.items():
        data = ext_map.get(sym)
        if not isinstance(data, dict):
            continue
        score = int(data.get("score", 0))
        abs_score = abs(score)
        bias = str(data.get("bias", "neutral")).lower()
        confirming = int(data.get("confirming_factors", 0))
        eff_band = int(data.get("effective_band", 35))
        conf = int(data.get("confidence", 50))

        # Resolve consistent entry price
        entry_dec: Decimal | None = None
        price_basis = "spot_usd"
        if sym == "USD":
            if prices.get("USD") is not None:
                entry_dec = prices["USD"]
                price_basis = "dxy"
            elif data.get("latest_price"):
                try:
                    entry_dec = parse_strict_decimal(str(data["latest_price"]), field_name="sel.USD")
                    price_basis = "dxy"
                except Exception:
                    entry_dec = None
            elif prices.get("USD_PROXY") is not None:
                entry_dec = prices["USD_PROXY"]
                price_basis = "usd_proxy"
        else:
            if prices.get(sym) is not None:
                entry_dec = prices[sym]
            elif data.get("latest_price"):
                try:
                    entry_dec = parse_strict_decimal(str(data["latest_price"]), field_name=f"sel.{sym}")
                except Exception:
                    entry_dec = None
            price_basis = "fx_usd" if spec.category == "fiat" else "spot_usd"

        if entry_dec is None or entry_dec <= Decimal("0"):
            continue

        st_info = data.get("short_term") if isinstance(data.get("short_term"), dict) else {}
        lt_info = data.get("long_term") if isinstance(data.get("long_term"), dict) else {}
        default_st_eta_ar = "8 إلى 24 ساعة تقريباً" if spec.category == "crypto" else "12 إلى 36 ساعة تقريباً"
        default_st_eta_en = "~8–24 hours" if spec.category == "crypto" else "~12–36 hours"
        default_lt_eta_ar = "1 إلى 3 أسابيع تقريباً" if spec.category == "crypto" else "2 إلى 4 أسابيع تقريباً"
        default_lt_eta_en = "~1–3 weeks" if spec.category == "crypto" else "~2–4 weeks"

        factor_votes = dict(data.get("factor_votes") or {})
        if spec.category == "crypto" and stable_flow_vote != 0 and int(factor_votes.get("stablecoin_flow", 0)) == 0:
            factor_votes["stablecoin_flow"] = stable_flow_vote

        is_weak = sym in weak_assets
        common_fields: dict[str, Any] = {
            "asset": sym,
            "category": spec.category,
            "entry_price": format_decimal(entry_dec, spec.quant),
            "price_basis": price_basis,
            "proxy_entry_price": format_decimal(prices["USD_PROXY"], QUANT_4DP) if sym == "USD" and prices.get("USD_PROXY") else None,
            "regime": str(data.get("regime", "unknown")),
            "volatility_pct": data.get("volatility_pct"),
            "rsi14": data.get("rsi14"),
            "factor_votes": factor_votes,
            "entry_macro": macro_ctx,
            "swot_strength_ar": data.get("swot_strength_ar") or "",
            "swot_strength_en": data.get("swot_strength_en") or "",
            "swot_threat_ar": data.get("swot_threat_ar") or "",
            "swot_threat_en": data.get("swot_threat_en") or "",
        }

        # ---- Horizon A: Short-Term Speculation / Fast Trading (`المضاربة السريعة`) ----
        direction: Literal["bullish", "bearish"] | None = None
        if bias in ("bullish", "bearish"):
            direction = bias  # type: ignore[assignment]
        elif abs_score >= SHADOW_CONFLUENCE_MIN_ABS_SCORE and confirming >= 2:
            direction = "bullish" if score > 0 else "bearish"

        if direction is not None:
            st_tgt_str, st_inv_str = _anchor_horizon_levels(
                entry_dec, direction, "short_term_scalp", data.get("volatility_pct"), spec
            )
            counterpart_lt = {
                "horizon": "long_term_invest",
                "bias": str(lt_info.get("bias", "neutral")).lower(),
                "eta_ar": str(lt_info.get("eta_ar") or default_lt_eta_ar),
                "eta_en": str(lt_info.get("eta_en") or default_lt_eta_en),
                "target_level": lt_info.get("target_level"),
            }
            st_candidate: dict[str, Any] = {
                **common_fields,
                "horizon": "short_term_scalp",
                "direction": direction,
                "score": score,
                "abs_score": abs_score,
                "confidence": conf,
                "confirming_factors": confirming,
                "effective_band": eff_band,
                "target_level": st_tgt_str,
                "invalidation_level": st_inv_str,
                "eta_ar": str(st_info.get("eta_ar") or default_st_eta_ar),
                "eta_en": str(st_info.get("eta_en") or default_st_eta_en),
                "maturity_hours": int(st_info.get("maturity_hours", FORECAST_MATURITY_HOURS)),
                "expiry_hours": int(st_info.get("expiry_hours", FORECAST_EXPIRY_HOURS)),
                "counterpart_outlook": counterpart_lt if lt_info else None,
            }

            vip_score_bar = (
                max(VIP_WEAK_ASSET_MIN_ABS_SCORE, eff_band + 12)
                if is_weak
                else max(VIP_MIN_ABS_SCORE, eff_band + 12)
            )
            vip_min_factors = 3 if is_weak else 2
            contradicts_agent6 = (
                sym in CANONICAL_BIAS_ASSETS
                and decision.brief.assets_bias_24h.get(sym) in ("bullish", "bearish")
                and decision.brief.assets_bias_24h.get(sym) != direction
            )
            blocked_by_trap = decision.retail_trap_flagged and spec.category == "crypto" and direction == "bullish"

            strong_standalone_quant = (
                not is_weak
                and abs_score >= max(62, eff_band + 20)
                and confirming >= 3
                and conf >= 73
            )
            macro_aligned_quant = (
                decision.conviction_score >= VIP_MIN_ORCHESTRATOR_CONVICTION
                and abs_score >= vip_score_bar
                and confirming >= vip_min_factors
                and conf >= VIP_MIN_CONFIDENCE
            )

            qualifies_vip = (
                bias in ("bullish", "bearish")
                and decision.auditor_approved
                and not decision.corrupt_price_rejected
                and not blocked_by_trap
                and not contradicts_agent6
                and (macro_aligned_quant or strong_standalone_quant)
            )

            if qualifies_vip:
                vip_candidates.append(st_candidate)
            elif abs_score >= SHADOW_MIN_ABS_SCORE or (
                abs_score >= SHADOW_CONFLUENCE_MIN_ABS_SCORE and confirming >= 2
            ):
                shadow_candidates.append(st_candidate)

        # ---- Horizon B: Medium/Long-Term Structural Investment (`الاستثمار الطويل`) ----
        if lt_info:
            lt_bias = str(lt_info.get("bias", "neutral")).lower()
            lt_score = int(lt_info.get("score", 0))
            lt_abs = abs(lt_score)
            lt_conf = int(lt_info.get("confidence", 55))
            lt_confirming = int(lt_info.get("confirming_factors", 0))
            if lt_bias in ("bullish", "bearish") and lt_confirming >= 2:
                lt_dir: Literal["bullish", "bearish"] = lt_bias  # type: ignore[assignment]
                lt_tgt_str, lt_inv_str = _anchor_horizon_levels(
                    entry_dec, lt_dir, "long_term_invest", data.get("volatility_pct"), spec
                )
                counterpart_st = {
                    "horizon": "short_term_scalp",
                    "bias": bias,
                    "eta_ar": str(st_info.get("eta_ar") or default_st_eta_ar),
                    "eta_en": str(st_info.get("eta_en") or default_st_eta_en),
                    "target_level": st_info.get("target_level") or data.get("target_level"),
                }
                lt_candidate: dict[str, Any] = {
                    **common_fields,
                    "horizon": "long_term_invest",
                    "direction": lt_dir,
                    "score": lt_score,
                    "abs_score": lt_abs,
                    "confidence": lt_conf,
                    "confirming_factors": lt_confirming,
                    "effective_band": eff_band,
                    "target_level": lt_tgt_str,
                    "invalidation_level": lt_inv_str,
                    "eta_ar": str(lt_info.get("eta_ar") or default_lt_eta_ar),
                    "eta_en": str(lt_info.get("eta_en") or default_lt_eta_en),
                    "maturity_hours": int(lt_info.get("maturity_hours", LONG_TERM_DEFAULT_MATURITY_HOURS)),
                    "expiry_hours": int(lt_info.get("expiry_hours", LONG_TERM_DEFAULT_EXPIRY_HOURS)),
                    "counterpart_outlook": counterpart_st,
                }
                lt_blocked_by_trap = decision.retail_trap_flagged and spec.category == "crypto" and lt_dir == "bullish"
                lt_vip_bar = LONG_TERM_WEAK_MIN_ABS_SCORE if is_weak else LONG_TERM_VIP_MIN_ABS_SCORE
                lt_vip_factors = 3 if is_weak else (2 if lt_abs >= 72 else 3)
                lt_qualifies_vip = (
                    decision.auditor_approved
                    and not decision.corrupt_price_rejected
                    and not lt_blocked_by_trap
                    and lt_abs >= lt_vip_bar
                    and lt_confirming >= lt_vip_factors
                    and lt_conf >= VIP_MIN_CONFIDENCE
                )
                if lt_qualifies_vip:
                    vip_candidates.append(lt_candidate)
                elif lt_abs >= LONG_TERM_SHADOW_MIN_ABS_SCORE:
                    shadow_candidates.append(lt_candidate)

    vip_candidates.sort(key=lambda c: (c["abs_score"], c["confirming_factors"]), reverse=True)
    shadow_candidates.sort(key=lambda c: c["abs_score"], reverse=True)
    return vip_candidates, shadow_candidates


# ---------------------------------------------------------------------------
# Bilingual VIP Telegram Formatters (Forecast Post + Direct Reply-on-Hit)
# ---------------------------------------------------------------------------


def _describe_supporting_factors(
    factor_votes: dict[str, int],
    direction: Literal["bullish", "bearish"],
    lang: Literal["ar", "en"],
) -> str:
    want = 1 if direction == "bullish" else -1
    labels = _FACTOR_LABELS_AR if lang == "ar" else _FACTOR_LABELS_EN
    aligned = [labels[k] for k, v in factor_votes.items() if int(v) == want and k in labels]
    if not aligned:
        return (
            "توافق المؤشرات الفنية وحركة السيولة الحالية"
            if lang == "ar"
            else "Multi-factor technical & liquidity confluence"
        )
    sep = " + "
    return sep.join(aligned[:3])


def _format_horizon_badge(horizon: str, lang: Literal["ar", "en"]) -> str:
    if horizon == "long_term_invest":
        return "🏦 استثمار طويل/متوسط المدى" if lang == "ar" else "🏦 Medium/Long-Term Investment"
    return "⚡ مضاربة سريعة (قصير المدى)" if lang == "ar" else "⚡ Fast Trading / Short-Term"


def _format_bias_short(bias: str, lang: Literal["ar", "en"]) -> str:
    b = str(bias or "neutral").lower()
    if lang == "ar":
        return "▲ صعود مرجّح" if b == "bullish" else ("🔻 هبوط مرجّح" if b == "bearish" else "➖ محايد / تجميع")
    return "▲ Bullish" if b == "bullish" else ("🔻 Bearish" if b == "bearish" else "➖ Neutral / Range")


def build_vip_forecast_payload(
    candidate: dict[str, Any],
    *,
    chat_id: str,
    lang: Literal["ar", "en"],
) -> dict[str, Any]:
    """Build dual-horizon high-conviction VIP forecast post with approximate ETA & disclaimer ('والله أعلم')."""
    sym = str(candidate["asset"]).upper()
    spec = FORECAST_ASSET_SPECS[sym]
    direction: Literal["bullish", "bearish"] = candidate["direction"]
    horizon = str(candidate.get("horizon") or "short_term_scalp")
    is_long = horizon == "long_term_invest"

    entry_dec = parse_strict_decimal(str(candidate["entry_price"]), field_name=f"fmt.{sym}")
    entry_str = _fmt_price(spec, entry_dec)
    factors_text = _describe_supporting_factors(candidate.get("factor_votes", {}), direction, lang)

    eta_ar = str(
        candidate.get("eta_ar")
        or ("1 إلى 3 أسابيع تقريباً" if is_long else "8 إلى 24 ساعة تقريباً")
    )
    eta_en = str(
        candidate.get("eta_en")
        or ("~1–3 weeks" if is_long else "~8–24 hours")
    )

    target_raw = candidate.get("target_level")
    inval_raw = candidate.get("invalidation_level")
    levels_line_ar = ""
    levels_line_en = ""
    if target_raw and inval_raw:
        try:
            t_str = _fmt_price(spec, parse_strict_decimal(str(target_raw), field_name="fmt.target"))
            i_str = _fmt_price(spec, parse_strict_decimal(str(inval_raw), field_name="fmt.inval"))
            levels_line_ar = f"\n• منطقة المتابعة (هدف / إبطال): <code>{_esc(t_str)}</code> / <code>{_esc(i_str)}</code>"
            levels_line_en = f"\n• Reference Zone (Target / Invalidation): <code>{_esc(t_str)}</code> / <code>{_esc(i_str)}</code>"
        except Exception as exc:
            log.warning("backend.agents.forecast_tracker.build_vip_forecast_payload failed: %s", exc)

    counterpart = candidate.get("counterpart_outlook")
    counterpart_block_ar = ""
    counterpart_block_en = ""
    if isinstance(counterpart, dict) and counterpart.get("bias"):
        cp_horizon = str(counterpart.get("horizon", "long_term_invest"))
        cp_badge_ar = "🏦 الاستثمار الطويل" if cp_horizon == "long_term_invest" else "⚡ المضاربة السريعة"
        cp_badge_en = "🏦 Long-Term View" if cp_horizon == "long_term_invest" else "⚡ Fast-Trading View"
        cp_eta_ar = str(counterpart.get("eta_ar") or "")
        cp_eta_en = str(counterpart.get("eta_en") or "")
        cp_bias_ar = _format_bias_short(str(counterpart["bias"]), "ar")
        cp_bias_en = _format_bias_short(str(counterpart["bias"]), "en")
        counterpart_block_ar = (
            f"\n\n🧭 <b>نظرة الأفق الآخر:</b>\n"
            f"• {cp_badge_ar} ({_esc(cp_eta_ar)}): <b>{cp_bias_ar}</b>"
        )
        counterpart_block_en = (
            f"\n\n🧭 <b>Other Timeframe Context:</b>\n"
            f"• {cp_badge_en} ({_esc(cp_eta_en)}): <b>{cp_bias_en}</b>"
        )

    horizon_badge = _format_horizon_badge(horizon, lang)

    if lang == "ar":
        dir_label = "▲ صعود مرجّح" if direction == "bullish" else "🔻 هبوط مرجّح"
        title_prefix = "🏦 توقّع استثمار طويل المدى" if is_long else "⚡ توقّع مضاربة سريعة"
        body = (
            f"🎯 <b>{title_prefix} — {spec.emoji} {_esc(spec.name_ar)}</b>\n\n"
            f"📊 <b>القراءة الرقمية الآن:</b>\n"
            f"• نوع الفرصة: <b>{horizon_badge}</b>\n"
            f"• الاتجاه المرجّح: <b>{dir_label}</b>\n"
            f"• السعر وقت التوقّع: <code>{_esc(entry_str)}</code>"
            f"{levels_line_ar}\n"
            f"• ⏳ الوقت التقريبي المتوقّع: <b>{_esc(eta_ar)}</b>"
            f"{counterpart_block_ar}\n\n"
            f"🔎 <b>البيانات الداعمة:</b>\n"
            f"• {_esc(factors_text)}\n\n"
            f"⚖️ <i>تنويه مهم: هذا مجرد توقّع وتخمين احتمالي (مع وقت تقريبي) مبني على قراءة البيانات "
            f"والمؤشرات الحالية فقط، وليس استشارة مالية أو توصية استثمارية دقيقة — والله أعلم.</i>"
        )
        text = sanitize_syria_flag_emoji(normalize_preserve_newlines(body), lang="ar")
    else:
        dir_label = "▲ Bullish Bias" if direction == "bullish" else "🔻 Bearish Bias"
        title_prefix = "🏦 Long-Term Investment Forecast" if is_long else "⚡ Fast Trading Forecast"
        body = (
            f"🎯 <b>{title_prefix} — {spec.emoji} {_esc(spec.name_en)}</b>\n\n"
            f"📊 <b>Live Quantitative Reading:</b>\n"
            f"• Strategy Horizon: <b>{horizon_badge}</b>\n"
            f"• Projected Direction: <b>{dir_label}</b>\n"
            f"• Price at Forecast: <code>{_esc(entry_str)}</code>"
            f"{levels_line_en}\n"
            f"• ⏳ Approximate Timeframe: <b>{_esc(eta_en)}</b>"
            f"{counterpart_block_en}\n\n"
            f"🔎 <b>Confirming Data Drivers:</b>\n"
            f"• {_esc(factors_text)}\n\n"
            f"⚖️ <i>Disclaimer: This is strictly a data-driven probabilistic forecast (with approximate "
            f"timeframe) based on current market indicators, not exact financial or investment advice — and God knows best.</i>"
        )
        text = sanitize_syria_flag_emoji(normalize_preserve_newlines(body), lang="en")

    return {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }


def build_vip_hit_reply_payload(
    record: dict[str, Any],
    *,
    current_price: Decimal,
    move_pct: Decimal,
    elapsed_seconds: int,
    chat_id: str,
    reply_to_message_id: int | None,
    lang: Literal["ar", "en"],
) -> dict[str, Any]:
    """Build direct Telegram Reply confirming a previously published VIP forecast succeeded."""
    sym = str(record["asset"]).upper()
    spec = FORECAST_ASSET_SPECS[sym]
    direction = str(record["direction"]).lower()
    horizon = str(record.get("horizon") or "short_term_scalp")
    horizon_badge = _format_horizon_badge(horizon, lang)
    entry_dec = parse_strict_decimal(str(record["entry_price"]), field_name=f"reply.{sym}.entry")
    entry_str = _fmt_price(spec, entry_dec)
    curr_str = _fmt_price(spec, current_price)
    pct_str = format_decimal(abs(move_pct), QUANT_2DP)
    arrow = "▲ +" if move_pct >= Decimal("0") else "🔻 -"
    elapsed_lbl = _format_elapsed_label(elapsed_seconds, lang)

    if lang == "ar":
        move_word = "صعوداً" if direction == "bullish" else "هبوطاً"
        body = (
            f"✅ <b>تأكيد نجاح التوقّع السابق — {spec.emoji} {_esc(spec.name_ar)}</b>\n\n"
            f"📈 <b>الحركة الفعلية المسجّلة:</b>\n"
            f"• الأفق: <b>{horizon_badge}</b>\n"
            f"• السعر وقت التوقّع: <code>{_esc(entry_str)}</code>\n"
            f"• السعر الآن: <code>{_esc(curr_str)}</code> (<b>{arrow}{pct_str}%</b>)\n"
            f"• المدة الفعلية: خلال <b>{_esc(elapsed_lbl)}</b>\n\n"
            f"💡 تحققت القراءة الاتجاهية السابقة {move_word} كما أشرنا في المنشور المرجعي أعلاه.\n\n"
            f"⚖️ <i>تذكير: تبقى جميع القراءات تحليل بيانات احتمالي وليست ضماناً للنتائج المستقبلية ولا استشارة مالية — والله أعلم.</i>"
        )
        text = sanitize_syria_flag_emoji(normalize_preserve_newlines(body), lang="ar")
    else:
        move_word = "higher" if direction == "bullish" else "lower"
        body = (
            f"✅ <b>Forecast Confirmed — {spec.emoji} {_esc(spec.name_en)}</b>\n\n"
            f"📈 <b>Realized Market Move:</b>\n"
            f"• Horizon: <b>{horizon_badge}</b>\n"
            f"• Entry Forecast Price: <code>{_esc(entry_str)}</code>\n"
            f"• Current Price: <code>{_esc(curr_str)}</code> (<b>{arrow}{pct_str}%</b>)\n"
            f"• Actual Elapsed: <b>{_esc(elapsed_lbl)}</b>\n\n"
            f"💡 The projected move {move_word} referenced in the original post above materialized cleanly.\n\n"
            f"⚖️ <i>Reminder: All signals remain probabilistic data analytics and not guaranteed outcomes or financial advice — and God knows best.</i>"
        )
        text = sanitize_syria_flag_emoji(normalize_preserve_newlines(body), lang="en")

    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to_message_id is not None and int(reply_to_message_id) > 0:
        payload["reply_to_message_id"] = int(reply_to_message_id)
        payload["allow_sending_without_reply"] = True
    return payload


# ---------------------------------------------------------------------------
# Diagnostic Root-Cause Analysis & Factor Weight Self-Reinforcement
# ---------------------------------------------------------------------------


def diagnose_and_reinforce_forecast(
    record: dict[str, Any],
    *,
    outcome: Literal["hit", "miss", "expired_flat"],
    move_pct: Decimal,
    current_macro: dict[str, str] | None,
    factor_weights: dict[str, int],
) -> dict[str, Any]:
    """Diagnose what changed on a miss OR reinforce winning factors on a hit (pure integer/Decimal)."""
    updated_weights = dict(DEFAULT_FACTOR_WEIGHTS)
    for k, v in factor_weights.items():
        if k in updated_weights:
            updated_weights[k] = max(LEARNED_MIN_FACTOR_WEIGHT, min(LEARNED_MAX_FACTOR_WEIGHT, int(v)))

    sym = str(record.get("asset", "")).upper()
    direction = str(record.get("direction", "bullish")).lower()
    predicted_sign = 1 if direction == "bullish" else -1
    realized_sign = 1 if move_pct > Decimal("0") else (-1 if move_pct < Decimal("0") else 0)
    votes = record.get("factor_votes") if isinstance(record.get("factor_votes"), dict) else {}
    is_vip = record.get("mode") == "vip_published"

    if outcome == "expired_flat":
        # Gentle mean-reversion toward baseline 100 during flat markets prevents weight lock-in
        for fk, cur_w in list(updated_weights.items()):
            if cur_w > 100:
                updated_weights[fk] = cur_w - 1
            elif cur_w < 100:
                updated_weights[fk] = cur_w + 1
        return {
            "updated_factor_weights": updated_weights,
            "root_causes": [],
            "reinforced_factors": [],
            "penalized_factors": [],
            "lesson_en": f"{sym} stayed range-bound ({format_decimal(move_pct, QUANT_2DP)}%) after 24h — nudged factor weights gently toward baseline.",
            "lesson_ar": f"تحرك {sym} بشكل عرضي هادئ ({format_decimal(move_pct, QUANT_2DP)}%) بعد 24 ساعة — تمت موازنة أوزان المؤشرات تدريجياً نحو خط الأساس.",
        }

    reinforced: list[str] = []
    penalized: list[str] = []
    root_causes: list[str] = []

    if outcome == "hit":
        step = 3
        for fk, raw_vote in votes.items():
            if fk not in updated_weights:
                continue
            v_int = int(raw_vote)
            if v_int == predicted_sign:
                updated_weights[fk] = min(LEARNED_MAX_FACTOR_WEIGHT, updated_weights[fk] + step)
                reinforced.append(fk)
            elif v_int == -predicted_sign:
                updated_weights[fk] = max(LEARNED_MIN_FACTOR_WEIGHT, updated_weights[fk] - 1)
                penalized.append(fk)

        factors_en = ", ".join(reinforced) or "multi_factor_confluence"
        factors_ar = " + ".join(_FACTOR_LABELS_AR.get(f, f) for f in reinforced) or "توافق المؤشرات"
        lesson_en = (
            f"HIT reinforced ({sym} {direction}, realized {format_decimal(move_pct, QUANT_2DP)}%): "
            f"boosted [{factors_en}] weights to strengthen future accuracy."
        )
        lesson_ar = (
            f"تعزيز نجاح ({sym} {direction}، تحقق {format_decimal(move_pct, QUANT_2DP)}%): "
            f"تم رفع وزن [{factors_ar}] لزيادة دقة القراءات القادمة."
        )
        return {
            "updated_factor_weights": updated_weights,
            "root_causes": ["confirmed_factor_alignment"],
            "reinforced_factors": reinforced,
            "penalized_factors": penalized,
            "lesson_en": lesson_en,
            "lesson_ar": lesson_ar,
        }

    # outcome == "miss": Inspect WHAT CHANGED in macro/derivatives/volatility to flip the result
    entry_macro = record.get("entry_macro") if isinstance(record.get("entry_macro"), dict) else {}
    curr_macro = current_macro or {}

    def _dec_or_none(val: Any) -> Decimal | None:
        if val is None or str(val).strip() == "":
            return None
        try:
            return parse_strict_decimal(str(val), field_name="diag.val", allow_zero=True, allow_negative=True)
        except Exception:
            return None

    entry_dxy = _dec_or_none(entry_macro.get("dxy_24h_pct"))
    curr_dxy = _dec_or_none(curr_macro.get("dxy_24h_pct"))
    if entry_dxy is not None and curr_dxy is not None and abs(curr_dxy - entry_dxy) >= Decimal("0.45"):
        root_causes.append("dxy_reversal")

    entry_tnx = _dec_or_none(entry_macro.get("us10y_24h_pct"))
    curr_tnx = _dec_or_none(curr_macro.get("us10y_24h_pct"))
    if entry_tnx is not None and curr_tnx is not None and abs(curr_tnx - entry_tnx) >= Decimal("1.50"):
        root_causes.append("yield_shock")

    entry_fund = _dec_or_none(entry_macro.get("btc_funding_8h_pct"))
    curr_fund = _dec_or_none(curr_macro.get("btc_funding_8h_pct"))
    if (
        record.get("category") == "crypto"
        and entry_fund is not None
        and curr_fund is not None
        and abs(curr_fund - entry_fund) >= Decimal("0.0250")
    ):
        root_causes.append("derivatives_funding_flush")

    entry_m_dir = str(entry_macro.get("macro_direction", "neutral"))
    curr_m_dir = str(curr_macro.get("macro_direction", "neutral"))
    if curr_m_dir != entry_m_dir and curr_m_dir != "neutral":
        root_causes.append("macro_news_override")

    entry_vol = _dec_or_none(record.get("volatility_pct"))
    if entry_vol is not None and (
        (record.get("category") == "crypto" and entry_vol >= Decimal("3.50"))
        or (record.get("category") != "crypto" and entry_vol >= Decimal("1.00"))
    ):
        root_causes.append("high_volatility_whipsaw")

    if record.get("horizon") == "long_term_invest":
        root_causes.append("structural_trend_reversal")

    if not root_causes:
        root_causes.append("false_technical_signal")

    pen_step = 3
    for fk, raw_vote in votes.items():
        if fk not in updated_weights:
            continue
        v_int = int(raw_vote)
        if v_int == predicted_sign:
            updated_weights[fk] = max(LEARNED_MIN_FACTOR_WEIGHT, updated_weights[fk] - pen_step)
            penalized.append(fk)
        elif realized_sign != 0 and v_int == realized_sign:
            # Reward the dissenting indicator that correctly warned against the failed call
            updated_weights[fk] = min(LEARNED_MAX_FACTOR_WEIGHT, updated_weights[fk] + 2)
            reinforced.append(fk)

    cause_ar_map = {
        "dxy_reversal": "انعكاس مفاجئ في مؤشر الدولار DXY",
        "yield_shock": "تغير حاد في عوائد السندات الأمريكية US10Y",
        "derivatives_funding_flush": "تصفية رافعة مالية وتغير مفاجئ في التمويل",
        "macro_news_override": "خبر اقتصادي/سياسي طارئ غلب المؤشرات الفنية",
        "high_volatility_whipsaw": "تقلب سعري مرتفع وارتداد عكسي سريع",
        "structural_trend_reversal": "انكسار الاتجاه الهيكلي طويل المدى",
        "false_technical_signal": "إشارة فنية غير مدعومة بسيولة مستمرة",
    }
    causes_en = ", ".join(root_causes)
    causes_ar = " + ".join(cause_ar_map.get(c, c) for c in root_causes)
    pen_str = ", ".join(penalized) or "none"

    lesson_en = (
        f"MISS diagnosis ({sym} predicted {direction}, realized {format_decimal(move_pct, QUANT_2DP)}%): "
        f"what changed=[{causes_en}]; down-weighted [{pen_str}] to prevent repeat error."
    )
    lesson_ar = (
        f"تشخيص خطأ ({sym} توقّع {direction} وتحقق {format_decimal(move_pct, QUANT_2DP)}%): "
        f"ما الذي تغيّر=[{causes_ar}]؛ تم خفض وزن [{pen_str}] لتفادي تكرار الخطأ."
    )
    return {
        "updated_factor_weights": updated_weights,
        "root_causes": root_causes,
        "reinforced_factors": reinforced,
        "penalized_factors": penalized,
        "lesson_en": lesson_en,
        "lesson_ar": lesson_ar,
    }


# ---------------------------------------------------------------------------
# Active Forecast Evaluation, Reply-on-Hit Dispatcher & Supabase Lesson Writer
# ---------------------------------------------------------------------------


async def _record_diagnostic_lesson_to_supabase(
    record: dict[str, Any],
    diag: dict[str, Any],
    *,
    outcome: Literal["hit", "miss", "expired_flat"],
    move_pct: Decimal,
    settings: Settings,
    memory_store: MarketMemoryStore | None = None,
) -> None:
    """Persist hit/miss/expired_flat outcome into Supabase `public.market_memory` so statistics stay honest."""
    store = memory_store or MarketMemoryStore(settings=settings)
    sym = str(record["asset"]).upper()
    fid = str(record["id"])
    acc_str = "100.00" if outcome == "hit" else "0.00"
    lesson_en = str(diag["lesson_en"])
    lesson_ar = str(diag["lesson_ar"])
    vec = build_deterministic_embedding(f"forecast_training {sym} {outcome} {lesson_en}")
    record_type = "calibration_lesson" if outcome == "miss" else "evaluated_lesson"
    macro_regime = (
        "calibration_lesson"
        if outcome == "miss"
        else ("forecast_expired_flat" if outcome == "expired_flat" else "forecast_reinforcement")
    )
    headline_ar_status = (
        "نجاح"
        if outcome == "hit"
        else ("انتهاء بدون هدف" if outcome == "expired_flat" else "تشخيص خطأ")
    )
    row: dict[str, Any] = {
        "event_key": f"fc-learn-{fid}",
        "record_type": record_type,
        "event_timestamp": str(record.get("created_at") or utc_now_iso()),
        "macro_regime": macro_regime,
        "source_name": "RatePath Forecast Trainer",
        "source_url": f"https://ratepathlive.com/?asset={sym}",
        "headline_en": f"Forecast Training ({sym} {record.get('mode', 'shadow')}): {outcome.upper()}",
        "headline_ar": f"تدريب التوقعات ({sym}): {headline_ar_status}",
        "summary_en": lesson_en,
        "summary_ar": lesson_ar,
        "priced_in_warning": {"active": outcome == "miss", "severity": "moderate" if outcome == "miss" else "low", "en": lesson_en, "ar": lesson_ar},
        "assets_bias_24h": {sym: str(record.get("direction", "neutral"))},
        "baseline_prices": {sym: str(record.get("entry_price", "0"))},
        "realized_changes_pct": {sym: format_decimal(move_pct, QUANT_2DP)},
        "evaluation_status": "graded",
        "accuracy_score": acc_str,
        "evaluated_at": utc_now_iso(),
        "lesson_en": lesson_en,
        "lesson_ar": lesson_ar,
        "embedding": "[" + ",".join(vec) + "]",
    }
    try:
        await store.upsert_records([row])
    except Exception as exc:
        log.warning("backend.agents.forecast_tracker._record_diagnostic_lesson_to_supabase failed: %s", exc)


async def evaluate_active_forecasts(
    live_prices: dict[str, Decimal],
    *,
    settings: Settings | None = None,
    ledger: ForecastLedgerStore | None = None,
    current_macro: dict[str, str] | None = None,
    client: httpx.AsyncClient | None = None,
    now_utc: datetime | None = None,
    dry_run: bool = False,
    local_evo_path: Path = LOCAL_EVOLUTION_STATE_PATH,
    memory_store: MarketMemoryStore | None = None,
) -> dict[str, Any]:
    """Check all active VIP & Shadow forecasts, reply on VIP hits, diagnose misses & reinforce weights."""
    enforce_utf8_runtime()
    cfg = settings or Settings.load()
    store = ledger or ForecastLedgerStore(settings=cfg)
    now_dt = now_utc or datetime.now(timezone.utc)
    now_ts = _utc_epoch_seconds(now_dt)

    records = await store.load_forecasts(client=client)
    if not records:
        return {"checked": 0, "vip_replies_sent": 0, "hits": 0, "misses": 0, "expired": 0}

    prices = dict(live_prices)
    # If an active USD forecast uses `dxy` basis and we don't have DXY yet, fetch it cleanly
    needs_dxy = any(
        r.get("status") == "active" and r.get("asset") == "USD" and r.get("price_basis") == "dxy"
        for r in records
    )
    if needs_dxy and "USD" not in prices and not dry_run:
        owns_dxy_client = client is None
        dxy_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
        try:
            dxy_live = await _fetch_live_dxy_spot(dxy_client)
            if dxy_live is not None:
                prices["USD"] = dxy_live
        finally:
            if owns_dxy_client:
                await dxy_client.aclose()

    evo = await load_evolution_profile(cfg, client=client, local_path=local_evo_path)
    factor_weights = dict(evo.get("factor_weights") or DEFAULT_FACTOR_WEIGHTS)
    category_factor_weights: dict[str, dict[str, int]] = default_category_factor_weights()
    raw_cfw = evo.get("category_factor_weights")
    if isinstance(raw_cfw, dict):
        for cat in ASSET_WEIGHT_CATEGORIES:
            if isinstance(raw_cfw.get(cat), dict):
                for fk in DEFAULT_FACTOR_WEIGHTS:
                    if fk in raw_cfw[cat]:
                        category_factor_weights[cat][fk] = max(
                            LEARNED_MIN_FACTOR_WEIGHT,
                            min(LEARNED_MAX_FACTOR_WEIGHT, int(raw_cfw[cat][fk])),
                        )
    stats = dict(evo.get("forecast_stats") or {"vip_hits": 0, "vip_misses": 0, "shadow_hits": 0, "shadow_misses": 0})
    targets = cfg.resolve_telegram_targets()

    checked = 0
    vip_replies_sent = 0
    hits = 0
    misses = 0
    expired = 0
    ledger_dirty = False
    evo_dirty = False

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(12))

    try:
        for rec in records:
            if rec.get("status") != "active":
                continue
            sym = str(rec.get("asset", "")).upper()
            spec = FORECAST_ASSET_SPECS.get(sym)
            if spec is None:
                continue

            created_dt = _parse_iso_utc(rec.get("created_at"))
            elapsed_sec = max(60, now_ts - _utc_epoch_seconds(created_dt)) if created_dt else 3600
            elapsed_hours = elapsed_sec // 3600

            # Resolve apples-to-apples current price vs entry price
            curr_price: Decimal | None = None
            entry_price_str = str(rec.get("entry_price", ""))
            if sym == "USD" and rec.get("price_basis") == "dxy":
                curr_price = prices.get("USD")
                if curr_price is None and rec.get("proxy_entry_price") and prices.get("USD_PROXY"):
                    curr_price = prices["USD_PROXY"]
                    entry_price_str = str(rec["proxy_entry_price"])
            elif sym == "USD" and rec.get("price_basis") == "usd_proxy":
                curr_price = prices.get("USD_PROXY")
            else:
                curr_price = prices.get(sym)

            horizon = str(rec.get("horizon") or "short_term_scalp")
            is_long = horizon == "long_term_invest"
            rec_expiry_h = int(
                rec.get("expiry_hours")
                or (LONG_TERM_DEFAULT_EXPIRY_HOURS if is_long else FORECAST_EXPIRY_HOURS)
            )

            if curr_price is None or not entry_price_str:
                if elapsed_hours >= rec_expiry_h:
                    rec["status"] = "expired_flat"
                    rec["evaluated_at"] = utc_now_iso()
                    expired += 1
                    stats["expired_flat"] = int(stats.get("expired_flat", 0)) + 1
                    ledger_dirty = True
                    evo_dirty = True
                    if not dry_run:
                        flat_diag = diagnose_and_reinforce_forecast(
                            rec,
                            outcome="expired_flat",
                            move_pct=Decimal("0.00"),
                            current_macro=current_macro,
                            factor_weights=factor_weights,
                        )
                        await _record_diagnostic_lesson_to_supabase(
                            rec,
                            flat_diag,
                            outcome="expired_flat",
                            move_pct=Decimal("0.00"),
                            settings=cfg,
                            memory_store=memory_store,
                        )
                continue

            checked += 1
            try:
                entry_dec = parse_strict_decimal(entry_price_str, field_name=f"eval.{sym}.entry")
            except Exception as exc:
                log.warning("backend.agents.forecast_tracker.evaluate_active_forecasts failed: %s", exc)
                continue

            with localcontext() as ctx:
                ctx.prec = 28
                move_pct = (((curr_price - entry_dec) / entry_dec) * PCT_100).quantize(
                    QUANT_2DP, rounding=ROUND_HALF_UP
                )

            direction = str(rec.get("direction", "bullish")).lower()
            dir_lit: Literal["bullish", "bearish"] = "bearish" if direction == "bearish" else "bullish"
            horizon_lit: ForecastHorizon = "long_term_invest" if is_long else "short_term_scalp"

            # Grade strictly against the PUBLISHED target_level & invalidation_level stored on the record.
            target_dec: Decimal | None = None
            inval_dec: Decimal | None = None
            raw_target = rec.get("target_level")
            raw_inval = rec.get("invalidation_level")
            if raw_target is not None and str(raw_target).strip():
                try:
                    target_dec = parse_strict_decimal(str(raw_target), field_name=f"eval.{sym}.target")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.evaluate_active_forecasts failed: %s", exc)
            if raw_inval is not None and str(raw_inval).strip():
                try:
                    inval_dec = parse_strict_decimal(str(raw_inval), field_name=f"eval.{sym}.invalidation")
                except Exception as exc:
                    log.warning("backend.agents.forecast_tracker.evaluate_active_forecasts failed: %s", exc)

            if target_dec is None or inval_dec is None:
                fb_tgt, fb_inv = _anchor_horizon_levels(
                    entry_dec, dir_lit, horizon_lit, rec.get("volatility_pct"), spec
                )
                if target_dec is None:
                    target_dec = Decimal(fb_tgt)
                if inval_dec is None:
                    inval_dec = Decimal(fb_inv)

            outcome: Literal["hit", "miss", "expired_flat"] | None = None
            if dir_lit == "bullish":
                if curr_price <= inval_dec:
                    outcome = "miss"
                elif curr_price >= target_dec:
                    outcome = "hit"
                elif elapsed_hours >= rec_expiry_h:
                    outcome = "expired_flat"
            else:
                if curr_price >= inval_dec:
                    outcome = "miss"
                elif curr_price <= target_dec:
                    outcome = "hit"
                elif elapsed_hours >= rec_expiry_h:
                    outcome = "expired_flat"

            if outcome is None:
                continue

            # Apply Diagnostic Learning & Isolated Per-Category Factor Weight Reinforcement
            asset_cat = asset_weight_category(sym)
            diag = diagnose_and_reinforce_forecast(
                rec,
                outcome=outcome,
                move_pct=move_pct,
                current_macro=current_macro,
                factor_weights=category_factor_weights[asset_cat],
            )
            category_factor_weights[asset_cat] = diag["updated_factor_weights"]
            for fk in DEFAULT_FACTOR_WEIGHTS:
                cat_total = sum(category_factor_weights[c][fk] for c in ASSET_WEIGHT_CATEGORIES)
                factor_weights[fk] = (cat_total + (len(ASSET_WEIGHT_CATEGORIES) // 2)) // len(ASSET_WEIGHT_CATEGORIES)

            rec["status"] = outcome
            rec["evaluated_at"] = utc_now_iso()
            rec["realized_price"] = format_decimal(curr_price, spec.quant)
            rec["realized_move_pct"] = format_decimal(move_pct, QUANT_2DP)
            rec["diagnosis"] = {
                "root_causes": diag["root_causes"],
                "reinforced_factors": diag["reinforced_factors"],
                "penalized_factors": diag["penalized_factors"],
                "lesson_en": diag["lesson_en"],
                "lesson_ar": diag["lesson_ar"],
            }
            ledger_dirty = True

            is_vip = rec.get("mode") == "vip_published"
            if outcome == "hit":
                hits += 1
                stat_key = "vip_hits" if is_vip else "shadow_hits"
                stats[stat_key] = int(stats.get(stat_key, 0)) + 1
                h_stat_key = "long_term_hits" if is_long else "short_term_hits"
                stats[h_stat_key] = int(stats.get(h_stat_key, 0)) + 1
                evo_dirty = True

                # Direct Telegram Reply to original VIP post (`reply_to_message_id`)
                if is_vip and not rec.get("confirmed_reply_sent") and cfg.has_live_telegram and not dry_run:
                    vip_msg_ids = rec.get("vip_message_ids") if isinstance(rec.get("vip_message_ids"), dict) else {}
                    sent_any_reply = False
                    for t_key, lang_code in (("vip_ar", "ar"), ("vip_en", "en"), ("vip_legacy", "en")):
                        chat_id = targets.get(t_key)
                        if not chat_id:
                            continue
                        orig_msg_id = vip_msg_ids.get(t_key)
                        reply_payload = build_vip_hit_reply_payload(
                            rec,
                            current_price=curr_price,
                            move_pct=move_pct,
                            elapsed_seconds=elapsed_sec,
                            chat_id=chat_id,
                            reply_to_message_id=int(orig_msg_id) if orig_msg_id else None,
                            lang=lang_code,  # type: ignore[arg-type]
                        )
                        try:
                            await _send_telegram_payload(
                                http_client,
                                cfg.telegram_bot_token,
                                reply_payload,
                                enforce_paragraph_spacing=True,
                            )
                            vip_replies_sent += 1
                            sent_any_reply = True
                        except Exception as exc:
                            await send_admin_watchdog_alert(
                                f"VIP Forecast Reply Failure ({t_key})",
                                str(exc),
                                settings=cfg,
                                client=http_client,
                            )
                    if sent_any_reply:
                        rec["confirmed_reply_sent"] = True

                if not dry_run:
                    await _record_diagnostic_lesson_to_supabase(
                        rec, diag, outcome="hit", move_pct=move_pct, settings=cfg, memory_store=memory_store
                    )
            elif outcome == "miss":
                misses += 1
                stat_key = "vip_misses" if is_vip else "shadow_misses"
                stats[stat_key] = int(stats.get(stat_key, 0)) + 1
                h_stat_key = "long_term_misses" if is_long else "short_term_misses"
                stats[h_stat_key] = int(stats.get(h_stat_key, 0)) + 1
                evo_dirty = True
                if not dry_run:
                    await _record_diagnostic_lesson_to_supabase(
                        rec, diag, outcome="miss", move_pct=move_pct, settings=cfg, memory_store=memory_store
                    )
            else:
                expired += 1
                stats["expired_flat"] = int(stats.get("expired_flat", 0)) + 1
                evo_dirty = True
                if not dry_run:
                    await _record_diagnostic_lesson_to_supabase(
                        rec, diag, outcome="expired_flat", move_pct=move_pct, settings=cfg, memory_store=memory_store
                    )

        if ledger_dirty and not dry_run:
            await store.save_forecasts(records, client=http_client)
        if evo_dirty and not dry_run:
            evo["factor_weights"] = factor_weights
            evo["category_factor_weights"] = category_factor_weights
            evo["forecast_stats"] = stats
            evo["updated_at"] = utc_now_iso()
            await save_evolution_profile(evo, settings=cfg, client=http_client, local_path=local_evo_path)
    finally:
        if owns_client:
            await http_client.aclose()

    return {
        "checked": checked,
        "vip_replies_sent": vip_replies_sent,
        "hits": hits,
        "misses": misses,
        "expired": expired,
        "factor_weights": factor_weights,
        "forecast_stats": stats,
    }


# ---------------------------------------------------------------------------
# End-to-End Swarm Hook & 5-Minute Worker Hit-Check Hook
# ---------------------------------------------------------------------------


def _make_forecast_id(
    asset: str, direction: str, mode: str, now_iso: str, horizon: str = "short_term_scalp"
) -> str:
    raw = f"{asset}|{horizon}|{direction}|{mode}|{now_iso[:16]}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:14]


async def process_swarm_forecasts(
    reports: list[AgentReport],
    decision: OrchestratorDecision,
    *,
    live_feed: dict[str, Any] | None = None,
    catalog_feed: dict[str, Any] | None = None,
    evolution_profile: dict[str, Any] | None = None,
    settings: Settings | None = None,
    ledger: ForecastLedgerStore | None = None,
    client: httpx.AsyncClient | None = None,
    dry_run: bool = False,
    local_evo_path: Path = LOCAL_EVOLUTION_STATE_PATH,
    eligible_pairs: frozenset[tuple[str, str]] | set[tuple[str, str]] | None = None,
) -> dict[str, Any]:
    """Run full forecast loop inside Lane-2 Swarm: evaluate active -> publish VIP -> log Shadow."""
    enforce_utf8_runtime()
    cfg = settings or Settings.load()
    store = ledger or ForecastLedgerStore(settings=cfg)

    by_id = {r.agent_id: r for r in reports if r.healthy}
    quant = by_id.get("agent_8_quant_macro")
    quant_prices: dict[str, str] = {}
    if quant and quant.metrics.get("extended_quant_json"):
        try:
            ext = json.loads(quant.metrics["extended_quant_json"])
            if isinstance(ext, dict):
                quant_prices = {
                    k: str(v.get("latest_price"))
                    for k, v in ext.items()
                    if isinstance(v, dict) and v.get("latest_price")
                }
        except Exception:
            quant_prices = {}

    live_prices = extract_extended_price_map(live_feed, catalog_feed, quant_prices=quant_prices)
    current_macro = _extract_macro_context(reports)

    # 1. Evaluate all active VIP & Shadow forecasts first (replies on hits, learns from misses)
    eval_summary = await evaluate_active_forecasts(
        live_prices,
        settings=cfg,
        ledger=store,
        current_macro=current_macro,
        client=client,
        dry_run=dry_run,
        local_evo_path=local_evo_path,
    )

    # 2. Select new High-Conviction VIP candidates + Hidden Shadow training candidates
    evo = evolution_profile or await load_evolution_profile(cfg, client=client, local_path=local_evo_path)
    vip_cands, shadow_cands = select_forecast_candidates(
        reports,
        decision,
        evolution_profile=evo,
        live_prices=live_prices,
    )

    records = await store.load_forecasts(client=client)
    active_vip_keys = {
        (str(r.get("asset", "")).upper(), str(r.get("horizon") or "short_term_scalp"))
        for r in records
        if r.get("status") == "active" and r.get("mode") == "vip_published"
    }
    active_shadow_keys = {
        (str(r.get("asset", "")).upper(), str(r.get("horizon") or "short_term_scalp"))
        for r in records
        if r.get("status") == "active" and r.get("mode") == "shadow"
    }

    targets = cfg.resolve_telegram_targets()
    vip_published_count = 0
    shadow_recorded_count = 0
    now_iso = utc_now_iso()

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(12))

    active_eligible = ELIGIBLE_FORECAST_PAIRS if eligible_pairs is None else eligible_pairs
    try:
        # 2a. Publish High-Conviction Forecasts to VIP Channels ONLY if (asset, horizon) is eligible
        for cand in vip_cands:
            sym = str(cand["asset"]).upper()
            horizon: ForecastHorizon = (
                "long_term_invest"
                if cand.get("horizon") == "long_term_invest"
                else "short_term_scalp"
            )
            key = (sym, horizon)
            if key not in active_eligible:
                # Shadow-only until (asset, horizon) earns explicit eligibility
                shadow_cands.append(cand)
                continue
            if vip_published_count >= MAX_VIP_FORECASTS_PER_CYCLE:
                # Overflow high-conviction candidates still train silently in shadow mode
                shadow_cands.append(cand)
                continue
            if key in active_vip_keys:
                continue

            if not dry_run:
                allowed = await store.claim_cooldown(
                    sym, mode="vip_published", horizon=horizon, client=http_client
                )
                if not allowed:
                    continue

            vip_msg_ids: dict[str, int] = {}
            sent_any = False
            if cfg.has_live_telegram and not dry_run:
                for t_key, lang_code in (("vip_ar", "ar"), ("vip_en", "en"), ("vip_legacy", "en")):
                    chat_id = targets.get(t_key)
                    if not chat_id:
                        continue
                    payload = build_vip_forecast_payload(
                        cand, chat_id=chat_id, lang=lang_code  # type: ignore[arg-type]
                    )
                    try:
                        tg_res = await _send_telegram_payload(
                            http_client,
                            cfg.telegram_bot_token,
                            payload,
                            enforce_paragraph_spacing=True,
                        )
                        msg_id = (tg_res.get("result") or {}).get("message_id")
                        if msg_id is not None:
                            vip_msg_ids[t_key] = int(msg_id)
                        sent_any = True
                    except Exception as exc:
                        await send_admin_watchdog_alert(
                            f"VIP Forecast Send Failure ({t_key} {sym})",
                            str(exc),
                            settings=cfg,
                            client=http_client,
                        )

            if sent_any or dry_run:
                vip_published_count += 1
                active_vip_keys.add(key)
                if not dry_run:
                    records.append(
                        {
                            "id": _make_forecast_id(sym, cand["direction"], "vip_published", now_iso, horizon),
                            "mode": "vip_published",
                            "is_shadow": False,
                            "status": "active",
                            "created_at": now_iso,
                            "confirmed_reply_sent": False,
                            "vip_message_ids": vip_msg_ids,
                            **cand,
                        }
                    )

        # 2b. Silently Record Hidden Shadow Training Predictions (ZERO Telegram output)
        for cand in shadow_cands:
            sym = str(cand["asset"]).upper()
            horizon = (
                "long_term_invest"
                if cand.get("horizon") == "long_term_invest"
                else "short_term_scalp"
            )
            key = (sym, horizon)
            if key in active_shadow_keys or key in active_vip_keys:
                continue
            if not dry_run:
                allowed = await store.claim_cooldown(
                    sym, mode="shadow", horizon=horizon, client=http_client
                )
                if not allowed:
                    continue
                records.append(
                    {
                        "id": _make_forecast_id(sym, cand["direction"], "shadow", now_iso, horizon),
                        "mode": "shadow",
                        "is_shadow": True,
                        "status": "active",
                        "created_at": now_iso,
                        "confirmed_reply_sent": False,
                        "vip_message_ids": {},
                        **cand,
                    }
                )
            shadow_recorded_count += 1
            active_shadow_keys.add(key)

        if (vip_published_count > 0 or shadow_recorded_count > 0) and not dry_run:
            await store.save_forecasts(records, client=http_client)
    finally:
        if owns_client:
            await http_client.aclose()

    return {
        "evaluation": eval_summary,
        "vip_candidates": len(vip_cands),
        "vip_published": vip_published_count,
        "shadow_candidates": len(shadow_cands),
        "shadow_recorded": shadow_recorded_count,
        "dry_run": dry_run,
    }


async def check_and_confirm_active_forecasts(
    live_feed: dict[str, Any] | None,
    catalog_feed: dict[str, Any] | None = None,
    *,
    settings: Settings | None = None,
    ledger: ForecastLedgerStore | None = None,
    client: httpx.AsyncClient | None = None,
    now_utc: datetime | None = None,
    dry_run: bool = False,
    local_evo_path: Path = LOCAL_EVOLUTION_STATE_PATH,
    memory_store: MarketMemoryStore | None = None,
) -> dict[str, Any]:
    """Fast 5-minute check called by `run_cycle.py` to reply immediately when VIP forecasts hit."""
    live_prices = extract_extended_price_map(live_feed, catalog_feed)
    return await evaluate_active_forecasts(
        live_prices,
        settings=settings,
        ledger=ledger,
        current_macro=None,
        client=client,
        now_utc=now_utc,
        dry_run=dry_run,
        local_evo_path=local_evo_path,
        memory_store=memory_store,
    )
