"""Multi-Source Market Data Provider for RatePath Quant Skills (Stdlib Only).

Fetches and normalizes OHLCV candles + derivatives/macro context into exact
`decimal.Decimal` objects and monotonic UTC epoch-second timestamps:
- BTCUSDT: Bybit v5 public REST API (with automatic OKX public REST fallback). No API key required.
- XAUUSD: Twelve Data API (`TWELVEDATA_API_KEY`) or OANDA v20 Practice API (`OANDA_API_KEY`),
  with strict 5-second timeout and graceful failure handling.

Strictly analytical — zero broker order execution, zero private trading keys.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Mapping

DEFAULT_TIMEOUT_SECONDS: float = 5.0
USER_AGENT: str = "RatePath-QuantSkills/1.0 (+https://ratepathlive.com)"

HttpGetFn = Callable[[str, Mapping[str, str], float], dict[str, Any]]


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
    if isinstance(raw, (int, float)):
        val = int(raw)
        return val // 1000 if val >= 10_000_000_000 else val
    text = str(raw).strip()
    if not text:
        return None
    if text.isdigit():
        val = int(text)
        return val // 1000 if val >= 10_000_000_000 else val
    # Handle fractional epoch seconds (e.g. OANDA UNIX format "1700000000.000000000")
    try:
        dec_ts = Decimal(text)
        if dec_ts.is_finite() and dec_ts > 0:
            val = int(dec_ts)
            return val // 1000 if val >= 10_000_000_000 else val
    except InvalidOperation:
        pass
    # Handle ISO-8601 / "YYYY-MM-DD HH:MM:SS" strings (interpreted strictly as UTC)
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


def default_http_get_json(url: str, headers: Mapping[str, str], timeout: float) -> dict[str, Any]:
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
        o, h, l, c, v = (_to_decimal(row[1]), _to_decimal(row[2]), _to_decimal(row[3]), _to_decimal(row[4]), _to_decimal(row[5]))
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
        o, h, l, c, v = (_to_decimal(row[1]), _to_decimal(row[2]), _to_decimal(row[3]), _to_decimal(row[4]), _to_decimal(row[5]))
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


class MarketDataProvider:
    """Resilient stdlib-only multi-source market data client for BTCUSDT and XAUUSD."""

    def __init__(
        self,
        *,
        http_get: HttpGetFn = default_http_get_json,
        timeout_sec: float = DEFAULT_TIMEOUT_SECONDS,
        twelvedata_api_key: str | None = None,
        oanda_api_key: str | None = None,
        now_fn: Callable[[], int] | None = None,
    ) -> None:
        self._http_get = http_get
        self._timeout = timeout_sec
        self._twelvedata_key = (
            twelvedata_api_key if twelvedata_api_key is not None else os.getenv("TWELVEDATA_API_KEY", "")
        ).strip()
        self._oanda_key = (
            oanda_api_key if oanda_api_key is not None else os.getenv("OANDA_API_KEY", "")
        ).strip()
        self._now_fn = now_fn or (lambda: int(datetime.now(timezone.utc).timestamp()))

    def _safe_get(self, url: str, headers: Mapping[str, str] | None = None) -> tuple[dict[str, Any] | None, str | None]:
        try:
            data = self._http_get(url, headers or {}, self._timeout)
            return data, None
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, json.JSONDecodeError) as exc:
            return None, f"{type(exc).__name__}: {exc}"
        except Exception as exc:
            return None, f"{type(exc).__name__}: {exc}"

    def _fetch_bybit_btcusdt(
        self, limit_15m: int, limit_1h: int, limit_4h: int
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], DerivativesContext, list[str]]:
        errors: list[str] = []
        tf_map = (("15", limit_15m), ("60", limit_1h), ("240", limit_4h))
        parsed: list[tuple[Candle, ...]] = []
        for interval, lim in tf_map:
            url = (
                "https://api.bybit.com/v5/market/kline?"
                + urllib.parse.urlencode({"category": "linear", "symbol": "BTCUSDT", "interval": interval, "limit": lim})
            )
            data, err = self._safe_get(url)
            if err or not data or str(data.get("retCode", "0")) != "0":
                errors.append(f"bybit_kline_{interval}:{err or data.get('retMsg') if data else 'empty'}")
                parsed.append(())
            else:
                parsed.append(parse_bybit_klines(data))

        funding: Decimal | None = None
        oi: Decimal | None = None

        f_data, f_err = self._safe_get(
            "https://api.bybit.com/v5/market/funding/history?category=linear&symbol=BTCUSDT&limit=1"
        )
        if not f_err and f_data and str(f_data.get("retCode", "0")) == "0":
            flist = (f_data.get("result") or {}).get("list") or []
            if flist and isinstance(flist[0], Mapping):
                funding = _to_decimal(flist[0].get("fundingRate"))
        elif f_err:
            errors.append(f"bybit_funding:{f_err}")

        oi_data, oi_err = self._safe_get(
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
        # OKX caps single-request limit at 300 bars cleanly
        tf_map = (("15m", min(limit_15m, 300)), ("1H", min(limit_1h, 300)), ("4H", min(limit_4h, 300)))
        parsed: list[tuple[Candle, ...]] = []
        for bar, lim in tf_map:
            url = (
                "https://www.okx.com/api/v5/market/candles?"
                + urllib.parse.urlencode({"instId": "BTC-USDT-SWAP", "bar": bar, "limit": lim})
            )
            data, err = self._safe_get(url)
            if err or not data or str(data.get("code", "0")) != "0":
                errors.append(f"okx_kline_{bar}:{err or data.get('msg') if data else 'empty'}")
                parsed.append(())
            else:
                parsed.append(parse_okx_klines(data))

        funding: Decimal | None = None
        oi: Decimal | None = None

        f_data, f_err = self._safe_get("https://www.okx.com/api/v5/public/funding-rate?instId=BTC-USDT-SWAP")
        if not f_err and f_data and str(f_data.get("code", "0")) == "0":
            flist = f_data.get("data") or []
            if flist and isinstance(flist[0], Mapping):
                funding = _to_decimal(flist[0].get("fundingRate"))
        elif f_err:
            errors.append(f"okx_funding:{f_err}")

        oi_data, oi_err = self._safe_get(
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
        """Fetch BTCUSDT 15m/1H/4H klines + funding + OI via Bybit v5 with OKX fallback."""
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
        )

    def _fetch_twelvedata_xauusd(
        self, limit_15m: int, limit_1h: int, limit_4h: int
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], list[str]]:
        errors: list[str] = []
        if not self._twelvedata_key or self._twelvedata_key.lower() == "placeholder":
            return (), (), (), ["twelvedata_key_missing"]
        tf_map = (("15min", limit_15m), ("1h", limit_1h), ("4h", limit_4h))
        parsed: list[tuple[Candle, ...]] = []
        for interval, lim in tf_map:
            url = (
                "https://api.twelvedata.com/time_series?"
                + urllib.parse.urlencode(
                    {
                        "symbol": "XAU/USD",
                        "interval": interval,
                        "outputsize": lim,
                        "timezone": "UTC",
                        "apikey": self._twelvedata_key,
                    }
                )
            )
            data, err = self._safe_get(url)
            if err or not data or data.get("status") == "error":
                errors.append(f"twelvedata_{interval}:{err or (data.get('message') if data else 'empty')}")
                parsed.append(())
            else:
                parsed.append(parse_twelvedata_klines(data))
        return parsed[0], parsed[1], parsed[2], errors

    def _fetch_oanda_xauusd(
        self, limit_15m: int, limit_1h: int, limit_4h: int
    ) -> tuple[tuple[Candle, ...], tuple[Candle, ...], tuple[Candle, ...], list[str]]:
        errors: list[str] = []
        if not self._oanda_key or self._oanda_key.lower() == "placeholder":
            return (), (), (), ["oanda_key_missing"]
        headers = {
            "Authorization": f"Bearer {self._oanda_key}",
            "Accept-Datetime-Format": "UNIX",
        }
        tf_map = (("M15", limit_15m), ("H1", limit_1h), ("H4", limit_4h))
        parsed: list[tuple[Candle, ...]] = []
        for gran, lim in tf_map:
            url = (
                "https://api-fxpractice.oanda.com/v3/instruments/XAU_USD/candles?"
                + urllib.parse.urlencode({"granularity": gran, "count": lim, "price": "M"})
            )
            data, err = self._safe_get(url, headers=headers)
            if err or not data or "candles" not in data:
                errors.append(f"oanda_{gran}:{err or 'empty'}")
                parsed.append(())
            else:
                parsed.append(parse_oanda_klines(data))
        return parsed[0], parsed[1], parsed[2], errors

    def fetch_xauusd(
        self,
        *,
        limit_15m: int = 200,
        limit_1h: int = 200,
        limit_4h: int = 540,
        dxy_change_pct: Decimal | None = None,
    ) -> MarketSnapshot:
        """Fetch XAUUSD 15m/1H/4H candles via Twelve Data or OANDA v20 Practice API."""
        now_utc = self._now_fn()
        errors: list[str] = []

        if self._twelvedata_key and self._twelvedata_key.lower() != "placeholder":
            c15, c1h, c4h, td_errs = self._fetch_twelvedata_xauusd(limit_15m, limit_1h, limit_4h)
            errors.extend(td_errs)
            if c15 and c1h and c4h:
                return MarketSnapshot(
                    symbol="XAUUSD",
                    fetched_at_utc=now_utc,
                    source="twelvedata",
                    candles_15m=c15,
                    candles_1h=c1h,
                    candles_4h=c4h,
                    derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="macro_input"),
                    errors=tuple(errors),
                )

        if self._oanda_key and self._oanda_key.lower() != "placeholder":
            o15, o1h, o4h, oa_errs = self._fetch_oanda_xauusd(limit_15m, limit_1h, limit_4h)
            errors.extend(oa_errs)
            if o15 and o1h and o4h:
                return MarketSnapshot(
                    symbol="XAUUSD",
                    fetched_at_utc=now_utc,
                    source="oanda_v20_practice",
                    candles_15m=o15,
                    candles_1h=o1h,
                    candles_4h=o4h,
                    derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="macro_input"),
                    errors=tuple(errors),
                )

        if not errors:
            errors.append("no_xauusd_api_key_configured")

        return MarketSnapshot(
            symbol="XAUUSD",
            fetched_at_utc=now_utc,
            source="unavailable",
            candles_15m=(),
            candles_1h=(),
            candles_4h=(),
            derivatives=DerivativesContext(dxy_change_pct=dxy_change_pct, source="none"),
            errors=tuple(errors),
        )
