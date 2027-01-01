"""Stdlib-Only Upstash Redis REST Cache for RatePath Quant Skills.

Reuses existing `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN` env vars
(with fail-safe 5s timeout and zero external pip dependencies).

Writes self-contained JSON snapshots to:
- `ratepath:quant:XAUUSD` (TTL = 900s)
- `ratepath:quant:BTCUSDT` (TTL = 900s)

Snapshot JSON is designed to be read directly by Cloudflare Pages Functions (JS)
for Phase 3 `/sim` commands with zero Python runtime dependency and zero LLM tokens.
"""

from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .conviction_gate import ConvictionDecision
from .provider import MarketSnapshot
from .quant_engine import format_price, get_instrument_spec

QUANT_REDIS_KEY_PREFIX: str = "ratepath:quant:"
DEFAULT_SNAPSHOT_TTL_SEC: int = 900
DEFAULT_HTTP_TIMEOUT_SEC: int = 5
SNAPSHOT_SCHEMA_VERSION: str = "quant_snapshot_v1"
QUANT_USER_AGENT: str = "RatePath-QuantSkills/1.1 (server)"
SUPPORTED_QUANT_SYMBOLS: tuple[str, ...] = ("BTCUSDT", "XAUUSD", "XAGUSD", "EURUSD")

PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {"", "placeholder", "none", "null", "changeme", "your_api_key_here"}
)

HttpPostCallable = Callable[[str, Mapping[str, str], bytes, int], tuple[int, str]]


def is_placeholder_secret(value: str | None) -> bool:
    """Return True when a secret/URL env var is empty or a placeholder token."""
    if value is None:
        return True
    norm = value.strip().lower()
    if norm in PLACEHOLDER_TOKENS:
        return True
    return norm.startswith(("placeholder_", "your_", "<"))


def parse_dotenv_file(env_path: Path) -> dict[str, str]:
    """Read a `.env` file using pure stdlib UTF-8 parsing without mutating `os.environ`."""
    values: dict[str, str] = {}
    if not env_path.exists():
        return values
    try:
        raw = env_path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw_line in raw.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def load_runtime_env(env_path: Path | None = None) -> dict[str, str]:
    """Build merged runtime env dict (`.env` defaults overlaid by real `os.environ`)."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    target_env = env_path if env_path is not None else (repo_root / ".env")
    merged = parse_dotenv_file(target_env)
    for key, val in os.environ.items():
        if val is not None:
            merged[key] = val
    return merged


def quant_snapshot_key(symbol: str) -> str:
    """Return canonical Upstash Redis key (`ratepath:quant:XAUUSD` / `ratepath:quant:BTCUSDT`)."""
    sym = str(symbol or "").strip().upper()
    if not sym:
        raise ValueError("symbol must be non-empty")
    return f"{QUANT_REDIS_KEY_PREFIX}{sym}"


def _build_ssl_context() -> ssl.SSLContext:
    """Build verified TLS context, preferring `certifi` CA bundle when installed (stdlib fallback)."""
    try:
        import certifi  # type: ignore[import-not-found]
        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _default_http_post(
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout_sec: int,
) -> tuple[int, str]:
    req = urllib.request.Request(url=url, data=body, headers=dict(headers), method="POST")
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
class CacheWriteResult:
    ok: bool
    key: str
    ttl_sec: int | None
    skipped: bool = False
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "key": self.key,
            "ttl_sec": self.ttl_sec,
            "skipped": self.skipped,
            "error": self.error,
        }


def build_cached_snapshot_payload(
    decision: ConvictionDecision,
    snapshot: MarketSnapshot | None = None,
    *,
    cached_at_utc: int | None = None,
    ttl_sec: int = DEFAULT_SNAPSHOT_TTL_SEC,
) -> dict[str, Any]:
    """Serialize a `ConvictionDecision` into a compact, JS-friendly Redis JSON payload."""
    now_ts = int(cached_at_utc) if cached_at_utc is not None else int(time.time())
    base = decision.to_dict()
    spec = get_instrument_spec(decision.symbol)

    last_price: str | None = None
    data_source: str = "unknown"
    market_status: str = "OPEN"
    derivatives_payload: dict[str, Any] = {
        "funding_rate": None,
        "open_interest": None,
        "dxy_change_pct": None,
        "source": "none",
    }

    if snapshot is not None:
        data_source = snapshot.source
        market_status = getattr(snapshot, "market_status", "OPEN")
        if snapshot.candles_15m:
            last_price = format_price(snapshot.candles_15m[-1].close, spec)
        elif snapshot.candles_1h:
            last_price = format_price(snapshot.candles_1h[-1].close, spec)
        deriv = snapshot.derivatives
        derivatives_payload = {
            "funding_rate": str(deriv.funding_rate) if deriv.funding_rate is not None else None,
            "open_interest": str(deriv.open_interest) if deriv.open_interest is not None else None,
            "dxy_change_pct": str(deriv.dxy_change_pct) if deriv.dxy_change_pct is not None else None,
            "source": deriv.source,
        }

    base.update(
        {
            "schema_version": SNAPSHOT_SCHEMA_VERSION,
            "market_status": market_status,
            "price_decimals": spec.price_decimals,
            "data_source": data_source,
            "last_price": last_price,
            "derivatives": derivatives_payload,
            "cached_at_utc": now_ts,
            "ttl_sec": int(ttl_sec),
        }
    )
    return base


class UpstashRedisCache:
    """Fail-safe stdlib-only Upstash REST client (5s timeout, zero external deps)."""

    def __init__(
        self,
        url: str | None = None,
        token: str | None = None,
        *,
        timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
        http_post: HttpPostCallable | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        runtime_env = dict(env) if env is not None else load_runtime_env()
        self.url: str = (url if url is not None else runtime_env.get("UPSTASH_REDIS_REST_URL", "")).strip().rstrip("/")
        self.token: str = (token if token is not None else runtime_env.get("UPSTASH_REDIS_REST_TOKEN", "")).strip()
        self.timeout_sec: int = max(1, int(timeout_sec))
        self._http_post: HttpPostCallable = http_post or _default_http_post

    @property
    def is_configured(self) -> bool:
        return (
            not is_placeholder_secret(self.url)
            and not is_placeholder_secret(self.token)
            and self.url.startswith(("http://", "https://"))
        )

    def execute(self, command: Sequence[Any]) -> tuple[bool, Any, str | None]:
        """Execute a single Upstash REST Redis command array safely."""
        if not self.is_configured:
            return False, None, "UPSTASH_NOT_CONFIGURED"

        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "User-Agent": QUANT_USER_AGENT,
        }
        body = json.dumps(list(command), ensure_ascii=False).encode("utf-8")
        try:
            status, text = self._http_post(self.url, headers, body, self.timeout_sec)
            if status < 200 or status >= 300:
                return False, None, f"UPSTASH_HTTP_{status}:{text[:160]}"
            parsed = json.loads(text) if text.strip() else {}
            if isinstance(parsed, dict) and parsed.get("error"):
                return False, None, f"UPSTASH_CMD_ERROR:{parsed['error']}"
            return True, (parsed.get("result") if isinstance(parsed, dict) else parsed), None
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError, ValueError) as exc:
            return False, None, f"{type(exc).__name__}:{exc}"

    def set_json(
        self,
        key: str,
        payload: Any,
        *,
        ttl_sec: int | None = None,
    ) -> CacheWriteResult:
        """Write JSON-serialized value to Redis with optional EX TTL."""
        if not self.is_configured:
            return CacheWriteResult(
                ok=False, key=key, ttl_sec=ttl_sec, skipped=True, error="UPSTASH_NOT_CONFIGURED"
            )
        serialized = json.dumps(payload, ensure_ascii=False)
        cmd: list[Any] = ["SET", key, serialized]
        if ttl_sec is not None and int(ttl_sec) > 0:
            cmd.extend(["EX", int(ttl_sec)])
        ok, _res, err = self.execute(cmd)
        return CacheWriteResult(ok=ok, key=key, ttl_sec=ttl_sec, skipped=False, error=err)

    def get_json(self, key: str) -> Any | None:
        """Read and JSON-parse a Redis value safely (returns None on miss or failure)."""
        ok, result, _err = self.execute(["GET", key])
        if not ok or result is None:
            return None
        if isinstance(result, str):
            try:
                return json.loads(result)
            except json.JSONDecodeError:
                return None
        return result

    def set_quant_snapshot(
        self,
        symbol: str,
        payload: Mapping[str, Any],
        *,
        ttl_sec: int = DEFAULT_SNAPSHOT_TTL_SEC,
    ) -> CacheWriteResult:
        """Persist a symbol's quant snapshot under `ratepath:quant:<SYMBOL>` with TTL=900s."""
        key = quant_snapshot_key(symbol)
        return self.set_json(key, dict(payload), ttl_sec=int(ttl_sec))

    def get_quant_snapshot(self, symbol: str) -> dict[str, Any] | None:
        """Fetch cached quant snapshot JSON for `symbol` (`XAUUSD` / `BTCUSDT`)."""
        val = self.get_json(quant_snapshot_key(symbol))
        return val if isinstance(val, dict) else None
