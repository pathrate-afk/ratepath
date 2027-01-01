"""Dual-Pass Pydantic Macro AI Pipeline (Strategist + Auditor) for RatePath (ريت باث).

Architecture:
- Pass 1 (Macro Strategist): Synthesizes bilingual (EN/AR) institutional thesis,
  priced-in risk warning, and 24-hour directional biases across USD, EUR, GBP, XAU, BTC, ETH, SOL.
- Pass 2 (Risk & Provenance Auditor): Audits factual grounding, priced-in calibration,
  macro directional coherence, and Arabic UTF-8 script integrity (`[\u0600-\u06FF]`).
- Provider Failover: Gemini (`gemini-4-hydrogen` via v1 Interactions API) -> Groq -> OpenRouter
  -> Deterministic Bilingual Fallback when `.env` keys are set to `placeholder` or unreachable.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from backend.config import (
    NO_RAW_SYRIA_EMOJI_PROMPT_RULE,
    Settings,
    is_placeholder_secret,
    sanitize_syria_flag_emoji,
)
from backend.fetchers import RawNewsItem
import logging

log = logging.getLogger(__name__)

BiasDirection = Literal["bullish", "bearish", "neutral"]
SeverityLevel = Literal["low", "moderate", "high"]
DEFAULT_KEY_COOLDOWN_SECONDS: int = 60

_ARABIC_SCRIPT_RE = re.compile(r"[\u0600-\u06FF]")
_ENGLISH_SCRIPT_RE = re.compile(r"[A-Za-z]")


class AsyncKeyPool:
    """Async round-robin API key rotator with 60s per-key cooldown on 429/timeout (ZERO floats)."""

    def __init__(
        self,
        provider: str,
        keys: tuple[str, ...],
        *,
        cooldown_seconds: int = DEFAULT_KEY_COOLDOWN_SECONDS,
    ) -> None:
        self.provider = provider
        self.keys: tuple[str, ...] = tuple(
            k.strip() for k in keys if not is_placeholder_secret(k)
        )
        self.cooldown_seconds = cooldown_seconds
        self._cursor: int = 0
        self._cooldown_until: dict[str, datetime] = {}
        self._lock = asyncio.Lock()

    @property
    def size(self) -> int:
        return len(self.keys)

    def is_in_cooldown(self, api_key: str, *, now: datetime | None = None) -> bool:
        now_dt = now or datetime.now(timezone.utc)
        until = self._cooldown_until.get(api_key)
        return until is not None and now_dt < until

    async def mark_cooldown(
        self,
        api_key: str,
        *,
        cooldown_seconds: int | None = None,
        now: datetime | None = None,
    ) -> None:
        secs = self.cooldown_seconds if cooldown_seconds is None else cooldown_seconds
        now_dt = now or datetime.now(timezone.utc)
        async with self._lock:
            self._cooldown_until[api_key] = now_dt + timedelta(seconds=secs)

    async def acquire(
        self, *, now: datetime | None = None
    ) -> tuple[int, str] | None:
        """Return next available `(1_based_slot, api_key)` round-robin, skipping cooling keys."""
        if not self.keys:
            return None
        now_dt = now or datetime.now(timezone.utc)
        async with self._lock:
            total = len(self.keys)
            for _ in range(total):
                idx = self._cursor
                self._cursor = (self._cursor + 1) % total
                candidate = self.keys[idx]
                until = self._cooldown_until.get(candidate)
                if until is not None:
                    if now_dt < until:
                        continue
                    del self._cooldown_until[candidate]
                return (idx + 1, candidate)
        return None


class MultiProviderRotator:
    """Manages round-robin 6-key AI pools: Gemini (1..3) -> Groq (1..3) -> OpenRouter."""

    def __init__(
        self,
        settings: Settings,
        *,
        cooldown_seconds: int = DEFAULT_KEY_COOLDOWN_SECONDS,
    ) -> None:
        self.gemini_pool = AsyncKeyPool(
            "gemini", settings.gemini_api_keys, cooldown_seconds=cooldown_seconds
        )
        self.groq_pool = AsyncKeyPool(
            "groq", settings.groq_api_keys, cooldown_seconds=cooldown_seconds
        )
        openrouter_tuple = (
            (settings.openrouter_api_key,)
            if not is_placeholder_secret(settings.openrouter_api_key)
            else ()
        )
        self.openrouter_pool = AsyncKeyPool(
            "openrouter", openrouter_tuple, cooldown_seconds=cooldown_seconds
        )

    def pool_for(self, provider: Literal["gemini", "groq", "openrouter"]) -> AsyncKeyPool:
        if provider == "gemini":
            return self.gemini_pool
        if provider == "groq":
            return self.groq_pool
        return self.openrouter_pool


class BilingualTextBlock(BaseModel):
    """Strict English or Arabic editorial block."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=5, max_length=320)
    summary: str = Field(min_length=12, max_length=900)
    macro_thesis: str = Field(min_length=12, max_length=900)


class ArabicTextBlock(BilingualTextBlock):
    """Arabic editorial block enforcing authentic UTF-8 Arabic characters."""

    @field_validator("title", "summary", "macro_thesis")
    @classmethod
    def _ensure_arabic_script(cls, value: str) -> str:
        cleaned = sanitize_syria_flag_emoji(value.strip(), lang="ar")
        if not _ARABIC_SCRIPT_RE.search(cleaned):
            raise ValueError("Arabic text field must contain authentic UTF-8 Arabic script.")
        return cleaned


class EnglishTextBlock(BilingualTextBlock):
    """English editorial block enforcing Latin script characters."""

    @field_validator("title", "summary", "macro_thesis")
    @classmethod
    def _ensure_english_script(cls, value: str) -> str:
        cleaned = sanitize_syria_flag_emoji(value.strip(), lang="en")
        if not _ENGLISH_SCRIPT_RE.search(cleaned):
            raise ValueError("English text field must contain English characters.")
        return cleaned


class PricedInWarningModel(BaseModel):
    """Bilingual priced-in exhaustion warning."""

    model_config = ConfigDict(extra="forbid")

    active: bool
    severity: SeverityLevel
    en: str = Field(min_length=8, max_length=400)
    ar: str = Field(min_length=8, max_length=400)

    @field_validator("en")
    @classmethod
    def _validate_en(cls, value: str) -> str:
        return sanitize_syria_flag_emoji(value.strip(), lang="en")

    @field_validator("ar")
    @classmethod
    def _validate_ar(cls, value: str) -> str:
        cleaned = sanitize_syria_flag_emoji(value.strip(), lang="ar")
        if not _ARABIC_SCRIPT_RE.search(cleaned):
            raise ValueError("priced_in_warning.ar must contain UTF-8 Arabic script.")
        return cleaned


class AssetsBias24hModel(BaseModel):
    """24-hour institutional asset directional biases."""

    model_config = ConfigDict(extra="forbid")

    USD: BiasDirection
    EUR: BiasDirection
    GBP: BiasDirection
    XAU: BiasDirection
    BTC: BiasDirection
    ETH: BiasDirection
    SOL: BiasDirection


class StrategistDraft(BaseModel):
    """Pass 1 Output: Macro Strategist structured synthesis."""

    model_config = ConfigDict(extra="forbid")

    en: EnglishTextBlock
    ar: ArabicTextBlock
    priced_in_warning: PricedInWarningModel
    assets_bias_24h: AssetsBias24hModel
    confidence_score: int = Field(ge=0, le=100)


class AuditorReview(BaseModel):
    """Pass 2 Output: Risk & Fact Auditor structured verification."""

    model_config = ConfigDict(extra="forbid")

    approved: bool
    adjusted_confidence: int = Field(ge=0, le=100)
    priced_in_warning: PricedInWarningModel
    assets_bias_24h: AssetsBias24hModel
    en: EnglishTextBlock
    ar: ArabicTextBlock


class AnalyzedNewsRecord(BaseModel):
    """Final contract-compliant news item ready for `live_feed.json`."""

    model_config = ConfigDict(extra="forbid")

    id: str
    published_at: str
    source_name: str
    source_url: str
    en: EnglishTextBlock
    ar: ArabicTextBlock
    priced_in_warning: PricedInWarningModel
    assets_bias_24h: AssetsBias24hModel
    confidence_score: int = Field(ge=0, le=100)
    auditor_verified: bool


# ---------------------------------------------------------------------------
# Deterministic Bilingual Macro Engine (Pass 1 Strategist + Pass 2 Auditor)
# ---------------------------------------------------------------------------

_HAWKISH_USD_TERMS = (
    "rate hike",
    "hawkish",
    "higher for longer",
    "hot inflation",
    "inflation soars",
    "inflation accelerates",
    "cpi rises",
    "sticky inflation",
    "yields surge",
    "yields climb",
    "strong payrolls",
    "strong dollar",
    "dollar surges",
    "dollar climbs",
    "tariff",
    "tariffs",
)
_DOVISH_USD_TERMS = (
    "rate cut",
    "rate cuts",
    "dovish",
    "cooling inflation",
    "disinflation",
    "fed pause",
    "jobless claims rise",
    "unemployment rises",
    "yields fall",
    "yields drop",
    "weaker dollar",
    "dollar edges off",
    "dollar slips",
    "dollar falls",
)
_RISK_OFF_SAFE_HAVEN_TERMS = (
    "geopolitical",
    "war",
    "conflict",
    "sanctions",
    "crisis",
    "recession",
    "selloff",
    "sell-off",
    "market rout",
    "cyberattack",
    "cyberattacks",
    "doomsday",
    "turmoil",
    "safe haven",
    "safe-haven",
    "central bank gold",
    "gold rises",
    "gold hits",
)
# Whole words for short names: "eth" is also in "whether", "sol" in "solution", "gold" in "Goldman"
_CRYPTO_ASSET_RE = re.compile(r"\b(?:bitcoin|btc|crypto|digital asset|ethereum|solana|(?:eth|sol)\b)")
_GOLD_ASSET_RE = re.compile(r"\b(?:gold\b|xau)")
_CRYPTO_BULL_TERMS = (
    "etf inflow",
    "etf inflows",
    "institutional adoption",
    "bitcoin surges",
    "bitcoin rallies",
    "bitcoin jumps",
    "bitcoin rises",
    "bitcoin climbs",
    "crypto rally",
    "crypto surges",
    "bull run",
    "all-time high",
    "record high",
    "buying interest",
    "risk-on",
)
_CRYPTO_BEAR_TERMS = (
    "hack",
    "crackdown",
    "liquidation",
    "liquidations",
    "outflow",
    "outflows",
    "sec lawsuit",
    "risk-off",
    "market rout",
    "plunge",
    "plunges",
    "crash",
    "crashes",
    "slump",
    "slumps",
    "worst year",
    "gives up",
    "selloff",
    "sell-off",
    "sold billions",
    "out of crypto",
    "tumbles",
    "bearish",
    "loss",
    "losses",
    "drops",
    "falls",
    "declines",
)
_GOLD_BULL_TERMS = (
    "central bank gold",
    "gold rises",
    "gold surges",
    "gold rallies",
    "gold climbs",
    "gold jumps",
    "gold hits record",
    "gold gains",
    "safe haven",
    "safe-haven",
)
_GOLD_BEAR_TERMS = (
    "gold falls",
    "gold drops",
    "gold tumbles",
    "gold slides",
    "gold slips",
    "gold heads for",
    "monthly loss",
    "annual drop",
    "annual drops",
    "worst year",
    "down from record",
    "hawkish fed",
)
_PRICED_IN_TERMS = (
    "as expected",
    "in line with expectations",
    "widely expected",
    "expected by",
    "polled economists",
    "consensus",
    "already priced",
    "unchanged",
    "steady",
    "anticipated",
    "holds rates",
    "digest",
)

_SOURCE_AR_MAP: dict[str, str] = {
    "CNBC": "سي إن بي سي (CNBC)",
    "MarketWatch": "ماركت ووتش (MarketWatch)",
    "Investing.com": "إنفستينج (Investing.com)",
    "Federal Reserve": "الاحتياطي الفيدرالي الأمريكي",
}


def _contains_any(text_lower: str, phrases: tuple[str, ...]) -> bool:
    return any(p in text_lower for p in phrases)


def _deterministic_strategist_pass1(
    item: RawNewsItem, market_context: dict[str, str]
) -> StrategistDraft:
    """Pass 1 (Deterministic Strategist): Derive macro biases & bilingual thesis."""
    corpus = f"{item.title} {item.summary}".lower()

    is_hawkish = _contains_any(corpus, _HAWKISH_USD_TERMS)
    is_dovish = _contains_any(corpus, _DOVISH_USD_TERMS)
    is_safe_haven = _contains_any(corpus, _RISK_OFF_SAFE_HAVEN_TERMS)
    mentions_crypto = bool(_CRYPTO_ASSET_RE.search(corpus))
    mentions_gold = bool(_GOLD_ASSET_RE.search(corpus))
    is_crypto_bull = mentions_crypto and _contains_any(corpus, _CRYPTO_BULL_TERMS)
    is_crypto_bear = mentions_crypto and _contains_any(corpus, _CRYPTO_BEAR_TERMS)
    is_gold_bull = mentions_gold and _contains_any(corpus, _GOLD_BULL_TERMS)
    is_gold_bear = mentions_gold and _contains_any(corpus, _GOLD_BEAR_TERMS)
    is_priced_in = _contains_any(corpus, _PRICED_IN_TERMS)

    if is_hawkish and not is_dovish:
        usd_bias: BiasDirection = "bullish"
        eur_bias: BiasDirection = "bearish"
        gbp_bias: BiasDirection = "bearish"
        xau_bias: BiasDirection = "bullish" if (is_safe_haven and not is_gold_bear) else "bearish"
        btc_bias: BiasDirection = "bearish"
        regime_en = "Stronger US Dollar"
        regime_ar = "قوة في سعر الدولار الأمريكي"
        thesis_en = (
            f"Updates from {item.source_name} point to stronger demand for the US dollar, "
            f"which may keep pressure on gold and major currencies in the short term."
        )
        thesis_ar = (
            f"تشير أخبار {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} إلى قوة واضحة في الدولار الأمريكي، "
            f"ما قد يضغط قليلاً على أسعار الذهب وبقية العملات الرئيسية اليوم."
        )
        base_conf = 76
    elif is_dovish and not is_hawkish:
        usd_bias = "bearish"
        eur_bias = "bullish"
        gbp_bias = "bullish"
        xau_bias = "bullish"
        btc_bias = "bullish"
        regime_en = "Support for Gold & Currencies"
        regime_ar = "دعم للذهب والعملات الرئيسية"
        thesis_en = (
            f"Signals reported by {item.source_name} point toward calmer interest rates, "
            f"which usually supports gold prices and major currencies against the dollar."
        )
        thesis_ar = (
            f"تشير معطيات {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} إلى هدوء توقعات الفائدة، "
            f"وهو ما يمنح دعماً إضافياً لأسعار الذهب والعملات أمام الدولار."
        )
        base_conf = 78
    elif is_safe_haven:
        usd_bias = "bullish"
        eur_bias = "bearish"
        gbp_bias = "bearish"
        xau_bias = "bullish" if not is_gold_bear else "neutral"
        btc_bias = "bearish" if is_crypto_bear else "neutral"
        regime_en = "Higher Demand for Gold & Safety"
        regime_ar = "إقبال متزايد على الذهب والملاذات الآمنة"
        thesis_en = (
            f"Cautious headlines from {item.source_name} are encouraging savers and markets "
            f"to lean toward gold and US dollar cash for safety."
        )
        thesis_ar = (
            f"تدفع أجواء الحذر الواردة عبر {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} "
            f"المتعاملين نحو زيادة الإقبال على الذهب والدولار كخيار أكثر أماناً."
        )
        base_conf = 80
    elif is_crypto_bear:
        usd_bias = "neutral"
        eur_bias = "neutral"
        gbp_bias = "neutral"
        xau_bias = "bearish" if (is_gold_bear and not is_gold_bull) else "neutral"
        btc_bias = "bearish"
        regime_en = "Pressure on Digital Currencies"
        regime_ar = "ضغط وتراجع في العملات الرقمية"
        thesis_en = (
            f"Cautious headlines from {item.source_name} point to selling pressure "
            f"and softer sentiment across Bitcoin and major digital currencies today."
        )
        thesis_ar = (
            f"تشير أخبار {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} "
            f"إلى ضغط بيعي وحذر واضح في بيتكوين والعملات الرقمية الرئيسية اليوم."
        )
        base_conf = 72
    elif is_crypto_bull and not is_crypto_bear:
        usd_bias = "neutral"
        eur_bias = "neutral"
        gbp_bias = "neutral"
        xau_bias = "neutral"
        btc_bias = "bullish"
        regime_en = "Positive Move in Digital Currencies"
        regime_ar = "تحرك إيجابي في العملات الرقمية"
        thesis_en = (
            f"Fresh buying interest reported by {item.source_name} is supporting Bitcoin "
            f"and major digital currencies today."
        )
        thesis_ar = (
            f"تعكس أخبار {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} "
            f"طلباً إيجابياً وملحوظاً على بيتكوين والعملات الرقمية الرئيسية اليوم."
        )
        base_conf = 72
    elif is_gold_bear and not is_gold_bull:
        usd_bias = "neutral"
        eur_bias = "neutral"
        gbp_bias = "neutral"
        xau_bias = "bearish"
        btc_bias = "neutral"
        regime_en = "Pressure on Gold Prices"
        regime_ar = "ضغط وتراجع في أسعار الذهب"
        thesis_en = (
            f"Updates from {item.source_name} reflect downward pressure on spot gold "
            f"as traders weigh interest-rate and macro headwinds."
        )
        thesis_ar = (
            f"تشير تقارير {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} "
            f"إلى ضغط بيعي وتراجع في أسعار الذهب الفوري وسط متابعة تطورات الفائدة."
        )
        base_conf = 70
    else:
        usd_bias = "neutral"
        eur_bias = "neutral"
        gbp_bias = "neutral"
        xau_bias = "bullish" if (is_gold_bull and not is_gold_bear) else "neutral"
        btc_bias = "bearish" if is_crypto_bear else "neutral"
        regime_en = "Calm & Steady Market"
        regime_ar = "استقرار وهدوء في السوق"
        thesis_en = (
            f"Latest updates from {item.source_name} suggest calm, steady movement across "
            f"currencies and gold today while markets wait for new economic data."
        )
        thesis_ar = (
            f"تشير التطورات الاقتصادية من {_SOURCE_AR_MAP.get(item.source_name, item.source_name)} "
            f"إلى حركة هادئة ومستقرة في العملات والذهب اليوم بانتظار بيانات اقتصادية جديدة."
        )
        base_conf = 68

    eth_bias: BiasDirection = btc_bias
    sol_bias: BiasDirection = btc_bias

    xau_spot = market_context.get("XAU_OZ", "N/A")
    btc_spot = market_context.get("BTC", "N/A")
    source_ar = _SOURCE_AR_MAP.get(item.source_name, f"المصدر المالي ({item.source_name})")

    if is_priced_in:
        priced_in = PricedInWarningModel(
            active=True,
            severity="high",
            en=(
                "This news was widely expected, so prices may move gently or pause "
                "after the initial reaction."
            ),
            ar=(
                "هذا الخبر كان متوقعاً لدى أغلب المتابعين، لذلك قد تهدأ الحركة السعرية "
                "أو تشهد جني أرباح بسيط بعد التفاعل الأولي."
            ),
        )
    else:
        priced_in = PricedInWarningModel(
            active=False,
            severity="low",
            en=(
                "This is fresh market news that may gradually influence currency "
                "and gold prices today."
            ),
            ar=(
                "هذا خبر جديد في السوق وقد ينعكس تدريجياً على أسعار العملات والذهب "
                "خلال الساعات القادمة."
            ),
        )

    ar_title = f"ريت باث | {regime_ar} — قراءة في تقرير {source_ar}"
    ar_summary = (
        f"رصدت منصة ريت باث خبراً اقتصادياً من {source_ar} بعنوان: «{item.title}». "
        f"يأتي هذا التطور بينما يتداول الذهب قرب {xau_spot} دولار للأونصة والبيتكوين قرب "
        f"{btc_spot} دولار اليوم."
    )

    return StrategistDraft(
        en=EnglishTextBlock(
            title=item.title,
            summary=item.summary,
            macro_thesis=f"{regime_en}: {thesis_en}",
        ),
        ar=ArabicTextBlock(
            title=ar_title[:320],
            summary=ar_summary[:900],
            macro_thesis=thesis_ar[:900],
        ),
        priced_in_warning=priced_in,
        assets_bias_24h=AssetsBias24hModel(
            USD=usd_bias,
            EUR=eur_bias,
            GBP=gbp_bias,
            XAU=xau_bias,
            BTC=btc_bias,
            ETH=eth_bias,
            SOL=sol_bias,
        ),
        confidence_score=base_conf,
    )


def _deterministic_auditor_pass2(
    raw_item: RawNewsItem, draft: StrategistDraft
) -> AuditorReview:
    """Pass 2 (Deterministic Risk & Fact Auditor): Verify coherence & calibrate confidence."""
    adjusted_conf = draft.confidence_score
    biases = draft.assets_bias_24h

    # Rule 1: If priced_in_warning is active with high severity, cap directional overconfidence
    if draft.priced_in_warning.active and draft.priced_in_warning.severity == "high":
        adjusted_conf = min(adjusted_conf, 64)

    # Rule 2: Prevent contradictory G10 USD vs EUR identical non-neutral direction unless explicit
    if biases.USD == "bullish" and biases.EUR == "bullish":
        biases = biases.model_copy(update={"EUR": "neutral"})
    elif biases.USD == "bearish" and biases.EUR == "bearish":
        biases = biases.model_copy(update={"EUR": "neutral"})

    # Rule 3: Ensure source provenance is preserved & Arabic script passes strict check
    approved = bool(
        raw_item.source_url.startswith(("https://", "http://"))
        and _ARABIC_SCRIPT_RE.search(draft.ar.title)
        and _ARABIC_SCRIPT_RE.search(draft.ar.summary)
    )

    return AuditorReview(
        approved=approved,
        adjusted_confidence=max(50, min(95, adjusted_conf)),
        priced_in_warning=draft.priced_in_warning,
        assets_bias_24h=biases,
        en=draft.en,
        ar=draft.ar,
    )


# ---------------------------------------------------------------------------
# Live Multi-LLM Providers (Gemini -> Groq -> OpenRouter)
# ---------------------------------------------------------------------------


def _extract_json_object(raw_text: str) -> str:
    stripped = raw_text.strip()
    if stripped.startswith("```"):
        lines = [ln for ln in stripped.splitlines() if not ln.strip().startswith("```")]
        stripped = "\n".join(lines).strip()
    start = stripped.find("{")
    end = stripped.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("LLM response did not contain a valid JSON object.")
    return stripped[start : end + 1]


GEMINI_MODELS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
    "gemini-4-hydrogen",
    "gemini-2.5-flash-lite",
)
GROQ_MODELS: tuple[str, ...] = (
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "qwen/qwen3.8-27b",
)
GROQ_PRIMARY_MODEL: str = GROQ_MODELS[0]
OPENROUTER_PRIMARY_MODEL: str = "meta-llama/llama-3.3-70b-instruct"


async def _call_gemini_structured(
    client: httpx.AsyncClient,
    api_key: str,
    system_prompt: str,
    user_prompt: str,
    json_schema: dict[str, Any],
) -> str:
    """Call Gemini v1 Interactions API with model-level resilience against 503 demand spikes."""
    last_exc: Exception | None = None
    for model_name in GEMINI_MODELS:
        payload = {
            "model": model_name,
            "store": False,
            "system_instruction": system_prompt,
            "input": user_prompt,
            "response_format": {
                "type": "text",
                "mime_type": "application/json",
                "schema": json_schema,
            },
        }
        resp = await client.post(
            "https://generativelanguage.googleapis.com/v1/interactions",
            headers={
                "x-goog-api-key": api_key,
                "Content-Type": "application/json",
            },
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        )
        if resp.status_code in (400, 404, 503):
            last_exc = httpx.HTTPStatusError(
                f"Gemini {model_name} unavailable ({resp.status_code})", request=resp.request, response=resp
            )
            continue
        resp.raise_for_status()
        data = json.loads(resp.text)

        if isinstance(data.get("output_text"), str) and data["output_text"].strip():
            return data["output_text"]

        text_chunks: list[str] = []
        for step in data.get("steps", []):
            if isinstance(step, dict) and step.get("type") == "model_output":
                for part in step.get("content", []):
                    if isinstance(part, dict) and part.get("type") == "text" and part.get("text"):
                        text_chunks.append(part["text"])
        if not text_chunks:
            raise ValueError("Gemini v1/interactions returned no model_output text.")
        return "".join(text_chunks)

    if last_exc is not None:
        raise last_exc
    raise ValueError("No Gemini models configured.")


async def _call_openai_compatible_json(
    client: httpx.AsyncClient,
    endpoint: str,
    api_key: str,
    model: str,
    system_prompt: str,
    user_prompt: str,
) -> str:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
    }
    resp = await client.post(
        endpoint,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    )
    resp.raise_for_status()
    data = json.loads(resp.text)
    return str(data["choices"][0]["message"]["content"])


async def _call_groq_structured(
    client: httpx.AsyncClient,
    api_key: str,
    system_prompt: str,
    user_prompt: str,
) -> str:
    """Call Groq OpenAI-compatible JSON endpoint with model-level fallback across verified `GROQ_MODELS`."""
    last_exc: Exception | None = None
    for model_name in GROQ_MODELS:
        try:
            return await _call_openai_compatible_json(
                client,
                "https://api.groq.com/openai/v1/chat/completions",
                api_key,
                model_name,
                system_prompt,
                user_prompt,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 404, 503):
                last_exc = exc
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise ValueError("No Groq models configured.")


def _should_cooldown_exception(exc: Exception) -> bool:
    """Trigger 60s per-key cooldown on HTTP 429 rate limits or network timeouts."""
    if isinstance(exc, httpx.TimeoutException):
        return True
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
        return True
    return False


async def _run_llm_with_fallback(
    client: httpx.AsyncClient,
    settings: Settings,
    system_prompt: str,
    user_prompt: str,
    schema_model: type[BaseModel],
    *,
    rotator: MultiProviderRotator | None = None,
) -> BaseModel:
    schema_dict = schema_model.model_json_schema()
    pool_mgr = rotator or MultiProviderRotator(settings)
    errors: list[str] = []

    # 1. Gemini Pool (GEMINI_API_KEY_1..3 round-robin with 60s cooldown on 429/timeout)
    for _ in range(pool_mgr.gemini_pool.size):
        acquired = await pool_mgr.gemini_pool.acquire()
        if acquired is None:
            break
        slot, api_key = acquired
        try:
            raw = await _call_gemini_structured(
                client,
                api_key,
                system_prompt,
                user_prompt,
                schema_dict,
            )
            return schema_model.model_validate_json(_extract_json_object(raw))
        except Exception as exc:
            if _should_cooldown_exception(exc):
                await pool_mgr.gemini_pool.mark_cooldown(api_key)
            errors.append(f"gemini#{slot}: {type(exc).__name__}")

    # 2. Groq Pool (GROQ_API_KEY_1..3 round-robin with 60s cooldown on 429/timeout)
    for _ in range(pool_mgr.groq_pool.size):
        acquired = await pool_mgr.groq_pool.acquire()
        if acquired is None:
            break
        slot, api_key = acquired
        try:
            raw = await _call_groq_structured(
                client,
                api_key,
                f"{system_prompt}\nRespond strictly matching JSON schema: {json.dumps(schema_dict, ensure_ascii=False)}",
                user_prompt,
            )
            return schema_model.model_validate_json(_extract_json_object(raw))
        except Exception as exc:
            if _should_cooldown_exception(exc):
                await pool_mgr.groq_pool.mark_cooldown(api_key)
            errors.append(f"groq#{slot}: {type(exc).__name__}")

    # 3. OpenRouter Pool (OPENROUTER_API_KEY)
    for _ in range(pool_mgr.openrouter_pool.size):
        acquired = await pool_mgr.openrouter_pool.acquire()
        if acquired is None:
            break
        slot, api_key = acquired
        try:
            raw = await _call_openai_compatible_json(
                client,
                "https://openrouter.ai/api/v1/chat/completions",
                api_key,
                OPENROUTER_PRIMARY_MODEL,
                f"{system_prompt}\nRespond strictly matching JSON schema: {json.dumps(schema_dict, ensure_ascii=False)}",
                user_prompt,
            )
            return schema_model.model_validate_json(_extract_json_object(raw))
        except Exception as exc:
            if _should_cooldown_exception(exc):
                await pool_mgr.openrouter_pool.mark_cooldown(api_key)
            errors.append(f"openrouter#{slot}: {type(exc).__name__}")

    raise RuntimeError(f"Live LLM chain unavailable -> {' | '.join(errors)}")


class ProviderProbeResult(BaseModel):
    """Structured ping response for live Gemini/Groq pool connectivity checks."""

    model_config = ConfigDict(extra="forbid")

    status: str
    platform_ar: str


async def probe_provider_via_rotator(
    provider: Literal["gemini", "groq"],
    *,
    settings: Settings | None = None,
    rotator: MultiProviderRotator | None = None,
    client: httpx.AsyncClient | None = None,
) -> dict[str, Any]:
    """Execute one real structured call against the specified provider via `AsyncKeyPool`."""
    resolved = settings or Settings.load()
    pool_mgr = rotator or MultiProviderRotator(resolved)
    pool = pool_mgr.pool_for(provider)
    if pool.size == 0:
        return {"ok": False, "provider": provider, "error": "no_keys_configured"}

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(20))
    schema_dict = ProviderProbeResult.model_json_schema()
    sys_prompt = "Return a valid JSON object matching the schema with status='ok' and platform_ar='ريت باث'."
    usr_prompt = "Ping check for RatePath institutional engine."
    attempts: list[str] = []

    try:
        for _ in range(pool.size):
            acquired = await pool.acquire()
            if acquired is None:
                break
            slot, api_key = acquired
            try:
                if provider == "gemini":
                    raw = await _call_gemini_structured(
                        http_client, api_key, sys_prompt, usr_prompt, schema_dict
                    )
                else:
                    raw = await _call_groq_structured(
                        http_client,
                        api_key,
                        f"{sys_prompt}\nSchema: {json.dumps(schema_dict, ensure_ascii=False)}",
                        usr_prompt,
                    )
                parsed = ProviderProbeResult.model_validate_json(_extract_json_object(raw))
                return {
                    "ok": True,
                    "provider": provider,
                    "slot": slot,
                    "pool_size": pool.size,
                    "status": parsed.status,
                    "platform_ar": parsed.platform_ar,
                }
            except Exception as exc:
                if _should_cooldown_exception(exc):
                    await pool.mark_cooldown(api_key)
                status_info = (
                    f"HTTP {exc.response.status_code}"
                    if isinstance(exc, httpx.HTTPStatusError)
                    else type(exc).__name__
                )
                attempts.append(f"slot#{slot}:{status_info}")
        return {
            "ok": False,
            "provider": provider,
            "pool_size": pool.size,
            "attempts": attempts,
        }
    finally:
        if owns_client:
            await http_client.aclose()


# ---------------------------------------------------------------------------
# Public Dual-Pass Entry Point
# ---------------------------------------------------------------------------


async def analyze_macro_news_batch(
    raw_items: list[RawNewsItem],
    market_context: dict[str, str],
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
    rotator: MultiProviderRotator | None = None,
) -> tuple[list[AnalyzedNewsRecord], Literal["live_llm", "deterministic_fallback"]]:
    """Run Pass 1 (Strategist) + Pass 2 (Auditor) on verified news with deterministic fallback."""
    resolved_settings = settings or Settings.load()
    pool_mgr = rotator or MultiProviderRotator(resolved_settings)
    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(20))

    analyzed: list[AnalyzedNewsRecord] = []
    used_live_llm = False

    try:
        for item in raw_items:
            if resolved_settings.has_live_llm:
                try:
                    strat_sys = (
                        "You are the Principal Macro Strategist at RatePath (ريت باث). "
                        "Apply the 5-Stage Strategic Planning Protocol to every event: "
                        "(1) Where Are We Now: assess current macro regime & SWOT (strengths/weaknesses/threats); "
                        "(2) Where Do We Want to Go: compare baseline vs reality-vs-target gap (never chase priced-in stretched moves); "
                        "(3) How Will We Get There: require multi-factor confluence and use selective abstention ('neutral') on uncertain assets; "
                        "(4-5) Outcome & Self-Correction: discount weak noisy headlines and state risks transparently. "
                        "Produce institutional English and Modern Standard Arabic macro analysis, "
                        "priced-in risk warning, and 24h biases (bullish/bearish/neutral). "
                        f"{NO_RAW_SYRIA_EMOJI_PROMPT_RULE}"
                    )
                    strat_usr = json.dumps(
                        {
                            "source_name": item.source_name,
                            "source_url": item.source_url,
                            "title": item.title,
                            "summary": item.summary,
                            "market_snapshot": market_context,
                        },
                        ensure_ascii=False,
                    )
                    draft_obj = await _run_llm_with_fallback(
                        http_client,
                        resolved_settings,
                        strat_sys,
                        strat_usr,
                        StrategistDraft,
                        rotator=pool_mgr,
                    )
                    assert isinstance(draft_obj, StrategistDraft)

                    audit_sys = (
                        "You are the Chief Risk & Provenance Auditor at RatePath (ريت باث). "
                        "Audit the Strategist draft against the source headline for factual grounding, "
                        "priced-in exhaustion risk, macro coherence, and authentic Arabic UTF-8 script. "
                        f"{NO_RAW_SYRIA_EMOJI_PROMPT_RULE}"
                    )
                    audit_usr = json.dumps(
                        {
                            "raw_source": {
                                "source_name": item.source_name,
                                "source_url": item.source_url,
                                "title": item.title,
                                "summary": item.summary,
                            },
                            "strategist_draft": draft_obj.model_dump(),
                        },
                        ensure_ascii=False,
                    )
                    verdict_obj = await _run_llm_with_fallback(
                        http_client,
                        resolved_settings,
                        audit_sys,
                        audit_usr,
                        AuditorReview,
                        rotator=pool_mgr,
                    )
                    assert isinstance(verdict_obj, AuditorReview)
                    used_live_llm = True

                    analyzed.append(
                        AnalyzedNewsRecord(
                            id=item.id,
                            published_at=item.published_at,
                            source_name=item.source_name,
                            source_url=item.source_url,
                            en=verdict_obj.en,
                            ar=verdict_obj.ar,
                            priced_in_warning=verdict_obj.priced_in_warning,
                            assets_bias_24h=verdict_obj.assets_bias_24h,
                            confidence_score=verdict_obj.adjusted_confidence,
                            auditor_verified=verdict_obj.approved,
                        )
                    )
                    continue
                except Exception as exc:
                    # Seamless graceful degradation to deterministic bilingual engine
                    log.warning("backend.ai_strategist.analyze_macro_news_batch failed: %s", exc)

            draft = _deterministic_strategist_pass1(item, market_context)
            verdict = _deterministic_auditor_pass2(item, draft)
            analyzed.append(
                AnalyzedNewsRecord(
                    id=item.id,
                    published_at=item.published_at,
                    source_name=item.source_name,
                    source_url=item.source_url,
                    en=verdict.en,
                    ar=verdict.ar,
                    priced_in_warning=verdict.priced_in_warning,
                    assets_bias_24h=verdict.assets_bias_24h,
                    confidence_score=verdict.adjusted_confidence,
                    auditor_verified=verdict.approved,
                )
            )
    finally:
        if owns_client:
            await http_client.aclose()

    mode: Literal["live_llm", "deterministic_fallback"] = (
        "live_llm" if used_live_llm else "deterministic_fallback"
    )
    return analyzed, mode
