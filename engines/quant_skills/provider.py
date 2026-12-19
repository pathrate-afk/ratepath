"""Multi-Source Market Data Provider for RatePath Quant Skills (Stdlib Only).

Fetches and normalizes OHLCV candles + derivatives/macro context into exact
`decimal.Decimal` objects and monotonic UTC epoch-second timestamps:
- BTCUSDT: Bybit v5 public REST API (with automatic OKX public REST fallback). 24/7, no API key required.
- XAUUSD, XAGUSD, EURUSD:
  - Priority 1: Twelve Data API with multi-key rotation (`TWELVEDATA_API_KEYS` comma-separated,
    rotating cleanly on HTTP 429 / credit rate limits, falling back to `TWELVEDATA_API_KEY`).
  - Priority 2: OANDA v20 Practice API (`OANDA_API_KEY`, mapping `XAU_USD`, `XAG_USD`, `EUR_USD`).
  - Quota protection: Weekend Market-Closed Guard (Fri 22:00 UTC -> Sun 22:00 UTC), deterministic
    pure-Decimal `15m -> 1H` resampling (only 2 API calls per symbol instead of 3: 6 calls/cycle
    stays below Twelve Data's 8 req/min burst cap and 800 req/day free tier), and polite pacing.

Strictly analytical — zero broker order execution, zero secret leaks in error strings.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping, Sequence

DEFAULT_TIMEOUT_SECONDS: int = 5
DEFAULT_TWELVEDATA_SPACING_SEC: int = 1
USER_AGENT: str = "RatePath-QuantSkills/1.1 (+https://ratepathlive.com)"

PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {"", "placeholder", "none", "null", "changeme", "your_api_key_here"}
)

FX_METALS_SYMBOLS: frozenset[str] = frozenset({"XAUUSD", "XAGUSD", "EURUSD"})

TWELVEDATA_SYMBOL_MAP: dict[str, str] = {
    "XAUUSD": "XAU/USD",
    "XAGUSD": "XAG/USD",
    "EURUSD": "EUR/USD",
}

OANDA_INSTRUMENT_MAP: dict[str, str] = {
    "XAUUSD": "XAU_USD",
    "XAGUSD": "XAG_USD",
    "EURUSD": "EUR_USD",
}

HttpGetFn = Callable[[str, Mapping[str, str], int], dict[str, Any]]
SleepFn = Callable[[int], None]

_APIKEY_QUERY_RE = re.compile(r"(apikey=)[^&\s\"']+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def _is_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    low = value.strip().lower()
    if low in PLACEHOLDER_TOKENS:
        return True
    return low.startswith(("placeholder_", "your_", "<"))


def redact_secrets(text: str) -> str:
    """Strip any apikey query parameter or Bearer token from error text before storing/logging."""
    cleaned = _APIKEY_QUERY_RE.sub(r"\1***", str(text or ""))
    return _BEARER_RE.sub(r"\1***", cleaned)


def resolve_twelvedata_keys(
    *,
    twelvedata_api_keys: str | Sequence[str] | None = None,
    twelvedata_api_key: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """Resolve deduplicated Twelve Data key pool: `TWELVEDATA_API_KEYS` (Priority 1a) -> `TWELVEDATA_API_KEY` (1b)."""
    source_env = env if env is not None else os.environ
    raw_multi = (
        twelvedata_api_keys if twelvedata_api_keys is not None else source_env.get("TWELVEDATA_API_KEYS", "")
    )
    raw_single = (
        twelvedata_api_key if twelvedata_api_key is not None else source_env.get("TWELVEDATA_API_KEY", "")
    )

    candidates: list[str] = []
    if isinstance(raw_multi, str):
        candidates.extend(re.split(r"[,;\n]+", raw_multi))
    elif isinstance(raw_multi, Sequence):
        candidates.extend(str(item) for item in raw_multi)

    if isinstance(raw_single, str) and raw_single.strip():
        candidates.append(raw_single)

    pool: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        tok = raw.strip().strip('"').strip("'")
        if not _is_placeholder(tok) and tok not in seen:
            pool.append(tok)
            seen.add(tok)
    return tuple(pool)


def is_fx_metals_market_closed(now_utc: int) -> bool:
    """Return True during the FX/Metals weekend closure (Fri 22:00 UTC -> Sun 22:00 UTC)."""
    dt = datetime.fromtimestamp(int(now_utc), tz=timezone.utc)
    wd = dt.weekday()  # Mon=0 .. Fri=4, Sat=5, Sun=6
    if wd == 4 and dt.hour >= 22:
        return True
    if wd == 5:
        return True
    if wd == 6 and dt.hour < 22:
        return True
    return False


@dataclass(frozen=True)
class Candle:
    """Normalized OHLCV candle with UTC epoch-second open timestamp and exact Decimal prices."""

    ts: int
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "ts": self.ts,
            "open": str(self.open),
            "high": str(self.high),
            "low": str(self.low),
            "close": str(self.close),
            "volume": str(self.volume),
        }


@dataclass(frozen=True)
class DerivativesContext:
    """Optional derivatives/macro context for deterministic ConvictionGate confirmation."""

    funding_rate: Decimal | None = None
    open_interest: Decimal | None = None
    dxy_change_pct: Decimal | None = None
    source: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "funding_rate": str(self.funding_rate) if self.funding_rate is not None else None,
            "open_interest": str(self.open_interest) if self.open_interest is not None else None,
            "dxy_change_pct": str(self.dxy_change_pct) if self.dxy_change_pct is not None else None,
            "source": self.source,
        }


@dataclass(frozen=True)
class MarketSnapshot:
    """Multi-timeframe normalized snapshot consumed by SanityGuard, TimeMachine & ConvictionGate."""

    symbol: str
    fetched_at_utc: int
    source: str
    candles_15m: tuple[Candle, ...]
    candles_1h: tuple[Candle, ...]
    candles_4h: tuple[Candle, ...]
    derivatives: DerivativesContext = DerivativesContext()
    errors: tuple[str, ...] = ()
    market_status: str = "OPEN"  # "OPEN" | "MARKET_CLOSED"


def _to_decimal(raw: Any) -> Decimal | None:
    if raw is None:
        return None
    try:
        d = Decimal(str(raw).strip())
        return d if d.is_finite() else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _to_utc_epoch_seconds(raw: Any) -> int | None:
    """Normalize epoch seconds, epoch milliseconds, or ISO-8601 UTC string to int UTC seconds."""
    if raw is None:
        return None
    if isinstance(raw, int):
        return raw // 1000 if raw >= 10_000_000_000 else raw
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        val = int(text)
        return val // 1000 if val >= 10_000_000_000 else val
    try:
        dec_ts = Decimal(text)
        if dec_ts.is_finite() and dec_ts > 0:
            val = int(dec_ts)
            return val // 1000 if val >= 10_000_000_000 else val
    except InvalidOperation:
        pass
    iso = text.replace(" ", "T")
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def _dedupe_and_sort_candles(candles: list[Candle]) -> tuple[Candle, ...]:
    by_ts: dict[int, Candle] = {}
    for c in candles:
        by_ts[c.ts] = c
    return tuple(by_ts[k] for k in sorted(by_ts.keys()))


def resample_candles(candles: Sequence[Candle], target_step_sec: int = 3600) -> tuple[Candle, ...]:
    """Deterministically resample lower-timeframe bars (e.g. 15m -> 1H) in pure Decimal."""
    if not candles or target_step_sec <= 0:
        return ()
    ordered = sorted(candles, key=lambda c: c.ts)
    buckets: dict[int, list[Candle]] = {}
    for bar in ordered:
        b_ts = (bar.ts // target_step_sec) * target_step_sec
        buckets.setdefault(b_ts, []).append(bar)

    out: list[Candle] = []
    for b_ts in sorted(buckets.keys()):
        grp = buckets[b_ts]
        hi = grp[0].high
        lo = grp[0].low
        vol = Decimal("0")
        for b in grp:
            if b.high > hi:
                hi = b.high
            if b.low < lo:
                lo = b.low
            vol += b.volume
        out.append(
            Candle(
                ts=b_ts,
                open=grp[0].open,
                high=hi,
                low=lo,
                close=grp[-1].close,
                volume=vol,
            )
        )
    return tuple(out)


def default_http_get_json(url: str, headers: Mapping[str, str], timeout: int) -> dict[str, Any]:
    req_headers = {"Accept": "application/json", "User-Agent": USER_AGENT, **dict(headers)}
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8")
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {"data": parsed}


def parse_bybit_klines(payload: Mapping[str, Any]) -> tuple[Candle, ...]:
    """Parse Bybit v5 `/v5/market/kline` payload (`[startTime, open, high, low, close, volume, ...]`)."""
    rows = ((payload.get("result") or {}).get("list")) or []
    out: list[Candle] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ts = _to_utc_epoch_seconds(row[0])
        o, h, l, c, v = (
            _to_decimal(row[1]),
            _to_decimal(row[2]),
            _to_decimal(row[3]),
            _to_decimal(row[4]),
            _to_decimal(row[5]),
        )
        if ts is not None and None not in (o, h, l, c, v):
            out.append(Candle(ts=ts, open=o, high=h, low=l, close=c, volume=v))  # type: ignore[arg-type]
    return _dedupe_and_sort_candles(out)


def parse_okx_klines(payload: Mapping[str, Any]) -> tuple[Candle, ...]:
    """Parse OKX v5 `/api/v5/market/candles` payload (`[ts, o, h, l, c, vol, ...]`)."""
    rows = payload.get("data") or []
    out: list[Candle] = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        ts = _to_utc_epoch_seconds(row[0])
        o, h, l, c, v = (
            _to_decimal(row[1]),
            _to_decimal(row[2]),
            _to_decimal(row[3]),
            _to_decimal(row[4]),
            _to_decimal(row[5]),
        )
        if ts is not None and None not in (o, h, l, c, v):
            out.append(Candle(ts=ts, open=o, high=h, low=l, close=c, volume=v))  # type: ignore[arg-type]
    return _dedupe_and_sort_candles(out)


def parse_twelvedata_klines(payload: Mapping[str, Any]) -> tuple[Candle, ...]:
    """Parse Twelve Data `/time_series` payload (`values: [{datetime, open, high, low, close, volume?}]`)."""
    rows = payload.get("values") or []
    out: list[Candle] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ts = _to_utc_epoch_seconds(row.get("datetime"))
        o = _to_decimal(row.get("open"))
        h = _to_decimal(row.get("high"))
        l = _to_decimal(row.get("low"))
        c = _to_decimal(row.get("close"))
        v = _to_decimal(row.get("volume"))
        if v is None:
            v = Decimal("0")
        if ts is not None and None not in (o, h, l, c):
            out.append(Candle(ts=ts, open=o, high=h, low=l, close=c, volume=v))  # type: ignore[arg-type]
    return _dedupe_and_sort_candles(out)


def parse_oanda_klines(payload: Mapping[str, Any]) -> tuple[Candle, ...]:
    """Parse OANDA v20 Practice `/candles` payload (`candles: [{time, volume, mid: {o,h,l,c}}]`)."""
    rows = payload.get("candles") or []
    out: list[Candle] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        ts = _to_utc_epoch_seconds(row.get("time"))
        mid = row.get("mid") or row.get("bid") or row.get("ask") or {}
        if not isinstance(mid, Mapping):
            continue
        o = _to_decimal(mid.get("o"))
        h = _to_decimal(mid.get("h"))
        l = _to_decimal(mid.get("l"))
        c = _to_decimal(mid.get("c"))
        v = _to_decimal(row.get("volume"))
        if v is None:
            v = Decimal("0")
        if ts is not None and None not in (o, h, l, c):
            out.append(Candle(ts=ts, open=o, high=h, low=l, close=c, volume=v))  # type: ignore[arg-type]
    return _dedupe_and_sort_candles(out)


def _is_twelvedata_rate_limited(data: Mapping[str, Any] | None, err: str | None) -> bool:
    if err and ("429" in err or "rate limit" in err.lower()):
        return True
    if not data:
        return False
    code = str(data.get("code", "")).strip()
    msg = str(data.get("message", "")).lower()
    if code == "429":
        return True
    return "api credits" in msg or "rate limit" in msg or "too many requests" in msg


class MarketDataProvider:
    """Resilient stdlib-only multi-source market data client for BTCUSDT, XAUUSD, XAGUSD & EURUSD."""

    def __init__(
        self,
        *,
        http_get: HttpGetFn = default_http_get_json,
        timeout_sec: int = DEFAULT_TIMEOUT_SECONDS,
        twelvedata_api_keys: str | Sequence[str] | None = None,
        twelvedata_api_key: str | None = None,
        oanda_api_key: str | None = None,
        env: Mapping[str, str] | None = None,
        now_fn: Callable[[], int] | None = None,
        sleep_fn: SleepFn | None = None,
        twelvedata_spacing_sec: int = DEFAULT_TWELVEDATA_SPACING_SEC,
    ) -> None:
        source_env = env if env is not None else os.environ
        self._http_get = http_get
        self._timeout = max(1, int(timeout_sec))
        self._twelvedata_keys: tuple[str, ...] = resolve_twelvedata_keys(
            twelvedata_api_keys=twelvedata_api_keys,
            twelvedata_api_key=twelvedata_api_key,
            env=source_env,
        )
        self._td_key_idx: int = 0
        raw_oanda = (
            oanda_api_key if oanda_api_key is not None else source_env.get("OANDA_API_KEY", "")
        ).strip()
        self._oanda_key: str = "" if _is_placeholder(raw_oanda) else raw_oanda
        self._now_fn = now_fn or (lambda: int(datetime.now(timezone.utc).timestamp()))
        self._sleep_fn: SleepFn = sleep_fn or time.sleep
        self._td_spacing_sec = max(0, int(twelvedata_spacing_sec))
        self._td_requests_made: int = 0

    @property
    def twelvedata_key_count(self) -> int:
        return len(self._twelvedata_keys)

    @property
    def has_fx_metals_credentials(self) -> bool:
        return bool(self._twelvedata_keys or self._oanda_key)

    def _safe_get(
        self, url: str, headers: Mapping[str, str] | None = None
    ) -> tuple[dict[str, Any] | None, str | None, int | None]:
        try:
            data = self._http_get(url, headers or {}, self._timeout)
            return data, None, 200
        except urllib.error.HTTPError as exc:
            return None, redact_secrets(f"HTTPError:{exc.code}"), int(exc.code)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            return None, redact_secrets(f"{type(exc).__name__}: {exc}"), None
        except Exception as exc:
            return None, redact_secrets(f"{type(exc).__name__}: {exc}"), None

    def _fetch_bybit_btcusdt(
        self, limit_15m: int, limit_1h: int, limit_4h: int
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], DerivativesContext, list[str]]:
        errors: list[str] = []
        tf_map = (("15", limit_15m), ("60", limit_1h), ("240", limit_4h))
        parsed: list[tuple[Candle, ...]] = []
        for interval, lim in tf_map:
            url = (
                "https://api.bybit.com/v5/market/kline?"
                + urllib.parse.urlencode(
                    {"category": "linear", "symbol": "BTCUSDT", "interval": interval, "limit": lim}
                )
            )
            data, err, _code = self._safe_get(url)
            if err or not data or str(data.get("retCode", "0")) != "0":
                msg = err or (str(data.get("retMsg")) if data else "empty")
                errors.append(f"bybit_kline_{interval}:{redact_secrets(msg)}")
                parsed.append(())
            else:
                parsed.append(parse_bybit_klines(data))

        funding: Decimal | None = None
        oi: Decimal | None = None

        f_data, f_err, _ = self._safe_get(
            "https://api.bybit.com/v5/market/funding/history?category=linear&symbol=BTCUSDT&limit=1"
        )
        if not f_err and f_data and str(f_data.get("retCode", "0")) == "0":
            flist = (f_data.get("result") or {}).get("list") or []
            if flist and isinstance(flist[0], Mapping):
                funding = _to_decimal(flist[0].get("fundingRate"))
        elif f_err:
            errors.append(f"bybit_funding:{f_err}")

        oi_data, oi_err, _ = self._safe_get(
            "https://api.bybit.com/v5/market/open-interest?category=linear&symbol=BTCUSDT&intervalTime=1h&limit=1"
        )
        if not oi_err and oi_data and str(oi_data.get("retCode", "0")) == "0":
            oilist = (oi_data.get("result") or {}).get("list") or []
            if oilist and isinstance(oilist[0], Mapping):
                oi = _to_decimal(oilist[0].get("openInterest"))
        elif oi_err:
            errors.append(f"bybit_oi:{oi_err}")

        deriv = DerivativesContext(funding_rate=funding, open_interest=oi, source="bybit_v5")
        return parsed[0], parsed[1], parsed[2], deriv, errors

    def _fetch_okx_btcusdt(
        self, limit_15m: int, limit_1h: int, limit_4h: int
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], DerivativesContext, list[str]]:
        errors: list[str] = []
        tf_map = (("15m", min(limit_15m, 300)), ("1H", min(limit_1h, 300)), ("4H", min(limit_4h, 300)))
        parsed: list[tuple[Candle, ...]] = []
        for bar, lim in tf_map:
            url = (
                "https://www.okx.com/api/v5/market/candles?"
                + urllib.parse.urlencode({"instId": "BTC-USDT-SWAP", "bar": bar, "limit": lim})
            )
            data, err, _code = self._safe_get(url)
            if err or not data or str(data.get("code", "0")) != "0":
                msg = err or (str(data.get("msg")) if data else "empty")
                errors.append(f"okx_kline_{bar}:{redact_secrets(msg)}")
                parsed.append(())
            else:
                parsed.append(parse_okx_klines(data))

        funding: Decimal | None = None
        oi: Decimal | None = None

        f_data, f_err, _ = self._safe_get("https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP")
        if not f_err and f_data and str(f_data.get("code", "0")) == "0":
            flist = f_data.get("data") or []
            if flist and isinstance(flist[0], Mapping):
                funding = _to_decimal(flist[0].get("fundingRate"))
        elif f_err:
            errors.append(f"okx_funding:{f_err}")

        oi_data, oi_err, _ = self._safe_get(
            "https://www.okx.com/api/v5/public/open-interest?instType=SWAP&instId=BTC-USDT-SWAP"
        )
        if not oi_err and oi_data and str(oi_data.get("code", "0")) == "0":
            oilist = oi_data.get("data") or []
            if oilist and isinstance(oilist[0], Mapping):
                oi = _to_decimal(oilist[0].get("oiCcy") or oilist[0].get("oi"))
        elif oi_err:
            errors.append(f"okx_oi:{oi_err}")

        deriv = DerivativesContext(funding_rate=funding, open_interest=oi, source="okx_v5")
        return parsed[0], parsed[1], parsed[2], deriv, errors

    def fetch_btcusdt(
        self, *, limit_15m: int = 200, limit_1h: int = 200, limit_4h: int = 540
    ) -> MarketSnapshot:
        """Fetch BTCUSDT 15m/1H/4H klines + funding + OI via Bybit v5 with OKX fallback (24/7)."""
        now_utc = self._now_fn()
        c15, c1h, c4h, deriv, bybit_errs = self._fetch_bybit_btcusdt(limit_15m, limit_1h, limit_4h)
        if c15 and c1h and c4h:
            return MarketSnapshot(
                symbol="BTCUSDT",
                fetched_at_utc=now_utc,
                source="bybit_v5",
                candles_15m=c15,
                candles_1h=c1h,
                candles_4h=c4h,
                derivatives=deriv,
                errors=tuple(bybit_errs),
                market_status="OPEN",
            )

        okx_15, okx_1h, okx_4h, okx_deriv, okx_errs = self._fetch_okx_btcusdt(limit_15m, limit_1h, limit_4h)
        final_15 = c15 or okx_15
        final_1h = c1h or okx_1h
        final_4h = c4h or okx_4h
        final_deriv = DerivativesContext(
            funding_rate=deriv.funding_rate if deriv.funding_rate is not None else okx_deriv.funding_rate,
            open_interest=deriv.open_interest if deriv.open_interest is not None else okx_deriv.open_interest,
            source=deriv.source if deriv.funding_rate is not None else okx_deriv.source,
        )
        src = "okx_v5" if (not c15 and okx_15) else ("bybit_okx_hybrid" if (c15 or okx_15) else "unavailable")
        return MarketSnapshot(
            symbol="BTCUSDT",
            fetched_at_utc=now_utc,
            source=src,
            candles_15m=final_15,
            candles_1h=final_1h,
            candles_4h=final_4h,
            derivatives=final_deriv,
            errors=tuple(bybit_errs + okx_errs),
            market_status="OPEN",
        )

    def _twelvedata_request_with_rotation(
        self, td_symbol: str, interval: str, outputsize: int
    ) -> tuple[tuple[Candle, ...], list[str]]:
        """Execute a single Twelve Data request, rotating keys cleanly on HTTP 429 / credit limits."""
        errors: list[str] = []
        n_keys = len(self._twelvedata_keys)
        if n_keys == 0:
            return (), ["twelvedata_key_missing"]

        start_idx = self._td_key_idx
        for attempt in range(n_keys):
            key_idx = (start_idx + attempt) % n_keys
            api_key = self._twelvedata_keys[key_idx]
            if self._td_requests_made > 0 and self._td_spacing_sec > 0:
                self._sleep_fn(self._td_spacing_sec)
            self._td_requests_made += 1

            url = (
                "https://api.twelvedata.com/time_series?"
                + urllib.parse.urlencode(
                    {
                        "symbol": td_symbol,
                        "interval": interval,
                        "outputsize": outputsize,
                        "timezone": "UTC",
                        "apikey": api_key,
                    }
                )
            )
            data, err, status_code = self._safe_get(url)
            rate_limited = status_code == 429 or _is_twelvedata_rate_limited(data, err)
            if not err and data and data.get("status") != "error":
                candles = parse_twelvedata_klines(data)
                if candles:
                    self._td_key_idx = key_idx
                    return candles, errors
                errors.append(f"twelvedata_{interval}_key{key_idx + 1}:empty_values")
                continue

            if rate_limited:
                errors.append(f"twelvedata_{interval}_key{key_idx + 1}:rate_limited_429")
                self._td_key_idx = (key_idx + 1) % n_keys
                continue

            detail = err or (str(data.get("message")) if data else "empty")
            errors.append(f"twelvedata_{interval}_key{key_idx + 1}:{redact_secrets(detail)}")
            break

        return (), errors

    def _fetch_twelvedata_fx_metal(
        self, symbol: str, *, limit_15m: int = 320, limit_4h: int = 480
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], list[str]]:
        """Quota-safe Twelve Data fetch: ONLY 2 calls/symbol (15m + 4H); 1H resampled deterministically."""
        td_symbol = TWELVEDATA_SYMBOL_MAP[symbol]
        if not self._twelvedata_keys:
            return (), (), (), ["twelvedata_key_missing"]

        errors: list[str] = []
        c15, err15 = self._twelvedata_request_with_rotation(td_symbol, "15min", limit_15m)
        errors.extend(err15)
        c1h = resample_candles(c15, 3600) if c15 else ()

        c4h, err4h = self._twelvedata_request_with_rotation(td_symbol, "4h", limit_4h)
        errors.extend(err4h)
        return c15, c1h, c4h, errors

    def _fetch_oanda_fx_metal(
        self, symbol: str, *, limit_15m: int = 320, limit_4h: int = 480
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], list[str]]:
        """Priority-2 fallback via OANDA v20 Practice (2 calls/symbol: M15 + H4; H1 resampled locally)."""
        errors: list[str] = []
        if not self._oanda_key:
            return (), (), (), ["oanda_key_missing"]
        instrument = OANDA_INSTRUMENT_MAP[symbol]
        headers = {
            "Authorization": f"Bearer {self._oanda_key}",
            "Accept-Datetime-Format": "UNIX",
        }
        parsed: dict[str, tuple[Candle, ...]] = {}
        for gran, lim in (("M15", limit_15m), ("H4", limit_4h)):
            url = (
                f"https://api-fxpractice.oanda.com/v3/instruments/{instrument}/candles?"
                + urllib.parse.urlencode({"granularity": gran, "count": lim, "price": "M"})
            )
            data, err, _code = self._safe_get(url, headers=headers)
            if err or not data or "candles" not in data:
                errors.append(f"oanda_{gran}:{redact_secrets(err or 'empty')}")
                parsed[gran] = ()
            else:
                parsed[gran] = parse_oanda_klines(data)
        c15 = parsed.get("M15", ())
        c1h = resample_candles(c15, 3600) if c15 else ()
        c4h = parsed.get("H4", ())
        return c15, c1h, c4h, errors

    def fetch_fx_metal(
        self,
        symbol: str,
        *,
        limit_15m: int = 320,
        limit_4h: int = 480,
        dxy_change_pct: Decimal | None = None,
        respect_weekend_close: bool = True,
    ) -> MarketSnapshot:
        """Fetch XAUUSD, XAGUSD, or EURUSD with Weekend Guard, Twelve Data rotation, & OANDA fallback."""
        sym = str(symbol or "").strip().upper()
        if sym not in FX_METALS_SYMBOLS:
            raise ValueError(f"Unsupported FX/Metal symbol '{symbol}'. Supported: {sorted(FX_METALS_SYMBOLS)}")

        now_utc = self._now_fn()
        if respect_weekend_close and is_fx_metals_market_closed(now_utc):
            return MarketSnapshot(
                symbol=sym,
                fetched_at_utc=now_utc,
                source="market_closed",
                candles_15m=(),
                candles_1h=(),
                candles_4h=(),
                derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="none"),
                errors=("WEEKEND_MARKET_CLOSED",),
                market_status="MARKET_CLOSED",
            )

        errors: list[str] = []
        if self._twelvedata_keys:
            c15, c1h, c4h, td_errs = self._fetch_twelvedata_fx_metal(sym, limit_15m=limit_15m, limit_4h=limit_4h)
            errors.extend(td_errs)
            if c15 and c1h and c4h:
                return MarketSnapshot(
                    symbol=sym,
                    fetched_at_utc=now_utc,
                    source="twelvedata",
                    candles_15m=c15,
                    candles_1h=c1h,
                    candles_4h=c4h,
                    derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="macro_input"),
                    errors=tuple(errors),
                    market_status="OPEN",
                )

        if self._oanda_key:
            o15, o1h, o4h, oa_errs = self._fetch_oanda_fx_metal(sym, limit_15m=limit_15m, limit_4h=limit_4h)
            errors.extend(oa_errs)
            if o15 and o1h and o4h:
                return MarketSnapshot(
                    symbol=sym,
                    fetched_at_utc=now_utc,
                    source="oanda_v20_practice",
                    candles_15m=o15,
                    candles_1h=o1h,
                    candles_4h=o4h,
                    derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="macro_input"),
                    errors=tuple(errors),
                    market_status="OPEN",
                )

        if not errors:
            errors.append(f"no_{sym.lower()}_api_key_configured")

        return MarketSnapshot(
            symbol=sym,
            fetched_at_utc=now_utc,
            source="unavailable",
            candles_15m=(),
            candles_1h=(),
            candles_4h=(),
            derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="none"),
            errors=tuple(errors),
            market_status="OPEN",
        )

    def fetch_xauusd(
        self,
        *,
        limit_15m: int = 320,
        limit_1h: int = 200,  # kept for signature backward compatibility (1H resampled locally from 15m)
        limit_4h: int = 480,
        dxy_change_pct: Decimal | None = None,
        respect_weekend_close: bool = True,
    ) -> MarketSnapshot:
        """Fetch XAUUSD (Gold) 15m/1H/4H candles via Twelve Data rotation or OANDA v20 Practice."""
        del limit_1h
        return self.fetch_fx_metal(
            "XAUUSD",
            limit_15m=limit_15m,
            limit_4h=limit_4h,
            dxy_change_pct=dxy_change_pct,
            respect_weekend_close=respect_weekend_close,
        )

    def fetch_xagusd(
        self,
        *,
        limit_15m: int = 320,
        limit_4h: int = 480,
        dxy_change_pct: Decimal | None = None,
        respect_weekend_close: bool = True,
    ) -> MarketSnapshot:
        """Fetch XAGUSD (Silver) 15m/1H/4H candles via Twelve Data rotation or OANDA v20 Practice."""
        return self.fetch_fx_metal(
            "XAGUSD",
            limit_15m=limit_15m,
            limit_4h=limit_4h,
            dxy_change_pct=dxy_change_pct,
            respect_weekend_close=respect_weekend_close,
        )

    def fetch_eurusd(
        self,
        *,
        limit_15m: int = 320,
        limit_4h: int = 480,
        dxy_change_pct: Decimal | None = None,
        respect_weekend_close: bool = True,
    ) -> MarketSnapshot:
        """Fetch EURUSD (Euro/USD) 15m/1H/4H candles via Twelve Data rotation or OANDA v20 Practice."""
        return self.fetch_fx_metal(
            "EURUSD",
            limit_15m=limit_15m,
            limit_4h=limit_4h,
            dxy_change_pct=dxy_change_pct,
            respect_weekend_close=respect_weekend_close,
        )

    def fetch_symbol(
        self,
        symbol: str,
        *,
        dxy_change_pct: Decimal | None = None,
        respect_weekend_close: bool = True,
    ) -> MarketSnapshot:
        """Unified symbol dispatcher for BTCUSDT, XAUUSD, XAGUSD, and EURUSD."""
        sym = str(symbol or "").strip().upper()
        if sym == "BTCUSDT":
            return self.fetch_btcusdt()
        if sym in FX_METALS_SYMBOLS:
            return self.fetch_fx_metal(
                sym, dxy_change_pct=dxy_change_pct, respect_weekend_close=respect_weekend_close
            )
        raise ValueError(f"Unsupported symbol '{symbol}'")
