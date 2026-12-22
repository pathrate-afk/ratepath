"""Central Manager / Orchestrator for RatePath's 7-Agent Swarm (Lane 2 — Every 20m).

Architectural Guarantees:
1. Strict Typed Contracts: Accepts ONLY Pydantic `AgentReport` objects (no free-form agent chat).
2. Hierarchy of Truth: Hard liquidity/macro truth (Agents 4, 5, 7) overrides crowd chatter
   (Agents 1, 2, 3). Automatically flags `RETAIL_TRAP` when crowd euphoria diverges from
   liquidity outflows / TVL drains / macro tightening.
3. Independent Risk & Hallucination Auditor: Validates Arabic UTF-8 script, twin-key existence
   against our 35-anchor century/crypto memory, and directional integrity.
4. Conviction Gate (`>= 75/100`) & Upstash Content-Hash Deduplication: Silences weak,
   unverified, or duplicate signals before Telegram delivery.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from pathlib import Path
from typing import Any

import httpx

from backend.agents.contracts import (
    AgentReport,
    OrchestratorDecision,
    StrategistBrief,
    SwarmNewsCopyAr,
    SwarmNewsCopyEn,
    SwarmNewsItem,
    SwarmPricedInWarning,
    normalize_assets_bias,
    utc_now_iso,
)
from backend.agents.crypto_solvency import collect_crypto_solvency
from backend.agents.forecast_tracker import (
    load_latest_catalog_feed,
    process_swarm_forecasts,
)
from backend.agents.macro_life_filter import collect_macro_life_filter
from backend.agents.master_strategist import synthesize_master_strategy
from backend.agents.price_guardian import verify_gold_with_price_guardian
from backend.agents.quant_macro_signals import collect_quant_macro_signals
from backend.agents.search_trends import collect_search_trends
from backend.agents.social_pulse import collect_social_pulse
from backend.agents.strategic_planner import load_evolution_profile
from backend.agents.telegram_scanner import collect_telegram_scanner
from backend.ai_strategist import MultiProviderRotator
from backend.config import (
    SUPABASE_SERVER_USER_AGENT,
    LIVE_FEED_TARGET_PATH,
    LOCAL_MEMORY_FALLBACK_PATH,
    WORKSPACE_ROOT,
    Settings,
    enforce_utf8_runtime,
    sanitize_syria_flag_emoji,
)
from backend.evaluator import (
    MarketMemoryStore,
    build_deterministic_embedding,
    extract_price_snapshot,
    load_latest_live_feed,
    normalize_supabase_rest_base,
)
from backend.fetchers import create_http_client, fetch_gold_spot
from backend.seed_history import get_historical_macro_twins
from backend.telegram_bot import broadcast_feed_to_telegram
import logging

log = logging.getLogger(__name__)

CONVICTION_PUBLISH_THRESHOLD: int = 75
SWARM_HASH_TTL_SECONDS_STR: str = "172800"  # 48 hours (Layer-1 Redis dedup)
JACCARD_DUPLICATE_THRESHOLD_PCT: int = 45   # >= 0.45 keyword overlap = skip (Layer-2 Supabase dedup)
SUPABASE_DEDUP_LOOKBACK_ROWS: int = 25
SOURCE_TRUST_WEIGHTS_REDIS_KEY: str = "ratepath:source_trust_weights"
LOCAL_SWARM_DEDUP_PATH: Path = WORKSPACE_ROOT / "backend" / "swarm_dedup.tmp.json"

_TOKEN_WORD_RE = re.compile(r"[A-Za-z0-9\u0600-\u06FF]{3,}")
_DEDUP_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "into", "over", "after",
        "amid", "news", "ratepath", "market", "markets", "update", "report", "says",
        "will", "have", "has", "are", "was", "were", "its", "their", "about",
        "في", "من", "على", "إلى", "عن", "مع", "هذا", "هذه", "التي", "الذي",
        "بعد", "قبل", "حول", "بين", "خلال", "تحديث", "الأسواق", "السوق", "ريت", "باث",
    }
)

DEFAULT_TRUST_WEIGHTS: dict[str, int] = {
    "agent_1_social_pulse": 20,
    "agent_2_search_trends": 20,
    "agent_3_telegram_scanner": 25,
    "agent_4_macro_life_filter": 90,
    "agent_5_crypto_solvency": 95,
    "agent_7_price_guardian": 100,
    "agent_8_quant_macro": 95,
}

_ARABIC_RE = re.compile(r"[\u0600-\u06FF]")
_ENGLISH_RE = re.compile(r"[A-Za-z]")
_VALID_TWIN_KEYS: frozenset[str] = frozenset(
    str(t["event_key"]) for t in get_historical_macro_twins()
)


def detect_hierarchy_and_retail_trap(
    reports: list[AgentReport],
    trust_weights: dict[str, int] | None = None,
) -> dict[str, Any]:
    """Apply Hierarchy of Truth (Agents 4, 5, 7 > Agents 1, 2, 3) & detect `RETAIL_TRAP`."""
    weights = trust_weights or DEFAULT_TRUST_WEIGHTS
    hard_reports = [r for r in reports if r.tier == "hard_truth" and r.healthy]
    crowd_reports = [r for r in reports if r.tier == "crowd_chatter" and r.healthy]

    hard_flags = {f for r in hard_reports for f in r.flags}

    # Crowd euphoria = explicit euphoric direction or retail-euphoria flag only
    # (CoinGecko "trending" lists and generic "JUST IN/BREAKING" wires are NOT euphoria).
    crowd_euphoric = any(r.signal_direction == "euphoria" for r in crowd_reports) or any(
        "RETAIL_EUPHORIA" in r.flags for r in crowd_reports
    )

    hard_stress_or_outflow = any(
        r.signal_direction in ("stress", "bearish", "risk_off") for r in hard_reports
    ) or bool(hard_flags & {"TVL_DRAIN", "STABLECOIN_DEPEG", "CORRUPT_SPIKE_REJECTED"})

    # RETAIL_TRAP is a crypto concept: crowd euphoria vs. HARD CRYPTO liquidity stress only
    # (Agent 5 solvency stress / TVL drain / depeg, or Agent 7 corrupt-price rejection).
    # An oil or CPI headline from Agent 4 must never turn every post into a "retail trap".
    crypto_hard_stress = any(
        r.agent_id in ("agent_5_crypto_solvency", "agent_7_price_guardian")
        and r.signal_direction in ("stress", "bearish")
        for r in hard_reports
    ) or bool(hard_flags & {"TVL_DRAIN", "STABLECOIN_DEPEG", "CORRUPT_SPIKE_REJECTED"})

    corrupt_price_rejected = "CORRUPT_SPIKE_REJECTED" in hard_flags
    retail_trap_flagged = bool(crowd_euphoric and crypto_hard_stress)

    # Pure-integer weighted score emphasizing hard truth (3x weight vs crowd 1x)
    weighted_sum = 0
    weight_total = 0
    for r in hard_reports:
        w = max(50, int(weights.get(r.agent_id, 90))) * 3
        weighted_sum += r.confidence * w
        weight_total += w
    for r in crowd_reports:
        w = max(10, int(weights.get(r.agent_id, 20)))
        effective_conf = 25 if retail_trap_flagged else r.confidence
        weighted_sum += effective_conf * w
        weight_total += w

    hierarchy_confidence = (weighted_sum // weight_total) if weight_total > 0 else 0

    return {
        "hard_healthy_count": len(hard_reports),
        "crowd_healthy_count": len(crowd_reports),
        "crowd_euphoric": crowd_euphoric,
        "hard_stress_or_outflow": hard_stress_or_outflow,
        "retail_trap_flagged": retail_trap_flagged,
        "corrupt_price_rejected": corrupt_price_rejected,
        "hierarchy_confidence": max(0, min(100, hierarchy_confidence)),
    }


def compute_swarm_content_hash(brief: StrategistBrief) -> str:
    """Deterministic content hash for Upstash 48h dedup gating of swarm alerts."""
    bias_str = ",".join(f"{k}:{v}" for k, v in sorted(brief.assets_bias_24h.items()))
    canonical = (
        f"{brief.matched_twin_key}|{brief.stage}|{brief.event_en.strip().lower()[:120]}|{bias_str}"
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def tokenize_keywords_for_jaccard(text: str) -> set[str]:
    """Extract normalized EN/AR keywords (`len >= 3`, stopwords removed) for semantic dedup."""
    normalized = (
        str(text or "")
        .lower()
        .replace("أ", "ا")
        .replace("إ", "ا")
        .replace("آ", "ا")
        .replace("ة", "ه")
        .replace("ى", "ي")
    )
    return {
        tok
        for tok in _TOKEN_WORD_RE.findall(normalized)
        if tok not in _DEDUP_STOPWORDS
    }


def is_jaccard_duplicate(
    candidate_text: str,
    existing_text: str,
    *,
    threshold_pct: int = JACCARD_DUPLICATE_THRESHOLD_PCT,
) -> bool:
    """Return True if keyword Jaccard similarity >= `threshold_pct`% (`>= 0.45`, ZERO floats)."""
    cand_tokens = tokenize_keywords_for_jaccard(candidate_text)
    exist_tokens = tokenize_keywords_for_jaccard(existing_text)
    if not cand_tokens or not exist_tokens:
        return False
    inter = len(cand_tokens & exist_tokens)
    union = len(cand_tokens | exist_tokens)
    if union == 0:
        return False
    return (inter * 100) >= (threshold_pct * union)


async def fetch_recent_market_memory_rows(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
    limit: int = SUPABASE_DEDUP_LOOKBACK_ROWS,
    local_memory_path: Path = LOCAL_MEMORY_FALLBACK_PATH,
) -> list[dict[str, str]]:
    """Query last `limit` (25) rows from Supabase `public.market_memory` (or local fallback)."""
    if settings.has_live_supabase:
        rest_base = normalize_supabase_rest_base(settings.supabase_url)
        owns_client = client is None
        http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
        try:
            resp = await http_client.get(
                f"{rest_base}/market_memory",
                params={
                    "select": "headline_en,headline_ar,summary_en,summary_ar,record_type",
                    "record_type": "neq.historical_macro_twin",
                    "order": "created_at.desc",
                    "limit": str(limit),
                },
                headers={
                    "apikey": settings.supabase_key,
                    "User-Agent": SUPABASE_SERVER_USER_AGENT,
                    "Authorization": f"Bearer {settings.supabase_key}",
                },
            )
            if resp.status_code == 200:
                rows = json.loads(resp.text)
                if isinstance(rows, list):
                    return [r for r in rows if isinstance(r, dict)]
        except Exception as exc:
            log.warning("backend.agents.orchestrator.fetch_recent_market_memory_rows failed: %s", exc)
        finally:
            if owns_client:
                await http_client.aclose()

    if local_memory_path.exists():
        try:
            rows = json.loads(local_memory_path.read_text(encoding="utf-8"))
            if isinstance(rows, list):
                non_anchors = [
                    r for r in rows
                    if isinstance(r, dict) and r.get("record_type") != "historical_macro_twin"
                ]
                return non_anchors[-limit:]
        except Exception as exc:
            log.warning("backend.agents.orchestrator.fetch_recent_market_memory_rows failed: %s", exc)
    return []


async def check_supabase_jaccard_duplicate(
    brief: StrategistBrief,
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
    recent_rows: list[dict[str, Any]] | None = None,
    local_memory_path: Path = LOCAL_MEMORY_FALLBACK_PATH,
) -> tuple[bool, str | None]:
    """Layer-2 dedup: compare candidate headline/story against last 25 `market_memory` rows (>= 0.45)."""
    rows = (
        recent_rows
        if recent_rows is not None
        else await fetch_recent_market_memory_rows(
            settings, client=client, local_memory_path=local_memory_path
        )
    )
    cand_en = f"{brief.event_en} {brief.money_flow_en}"
    cand_ar = f"{brief.event_ar} {brief.money_flow_ar}"

    for row in rows:
        hist_en = str(row.get("headline_en") or "")
        hist_en_full = f"{hist_en} {row.get('summary_en') or ''}"
        hist_ar = str(row.get("headline_ar") or "")
        hist_ar_full = f"{hist_ar} {row.get('summary_ar') or ''}"

        if (
            is_jaccard_duplicate(brief.event_en, hist_en)
            or is_jaccard_duplicate(cand_en, hist_en_full)
            or is_jaccard_duplicate(brief.event_ar, hist_ar)
            or is_jaccard_duplicate(cand_ar, hist_ar_full)
        ):
            return True, hist_en[:90] or hist_ar[:90]
    return False, None


def audit_strategist_brief(
    brief: StrategistBrief,
    hierarchy: dict[str, Any],
) -> tuple[bool, int, StrategistBrief, str | None]:
    """Independent Risk & Hallucination Auditor enforcing grounding, UTF-8 AR & trap safety."""
    # 1. Grounded historical twin check (anti-hallucination)
    brief = brief.model_copy(update={"assets_bias_24h": normalize_assets_bias(brief.assets_bias_24h)})
    if brief.matched_twin_key not in _VALID_TWIN_KEYS:
        return False, 0, brief, f"hallucinated_twin_key:{brief.matched_twin_key}"

    # 2. Bilingual script integrity check
    if not (
        _ENGLISH_RE.search(brief.event_en)
        and _ENGLISH_RE.search(brief.money_flow_en)
        and _ENGLISH_RE.search(brief.verdict_en)
    ):
        return False, 0, brief, "invalid_english_copy"
    if not (
        _ARABIC_RE.search(brief.event_ar)
        and _ARABIC_RE.search(brief.money_flow_ar)
        and _ARABIC_RE.search(brief.verdict_ar)
    ):
        return False, 0, brief, "invalid_arabic_utf8_copy"

    # 3. Require at least one healthy Tier-1 hard-truth collector
    if hierarchy["hard_healthy_count"] == 0:
        return False, 30, brief, "no_hard_truth_confirmation"

    calibrated_brief = brief.model_copy(
        update={
            "event_en": sanitize_syria_flag_emoji(brief.event_en, lang="en"),
            "event_ar": sanitize_syria_flag_emoji(brief.event_ar, lang="ar"),
            "money_flow_en": sanitize_syria_flag_emoji(brief.money_flow_en, lang="en"),
            "money_flow_ar": sanitize_syria_flag_emoji(brief.money_flow_ar, lang="ar"),
            "verdict_en": sanitize_syria_flag_emoji(brief.verdict_en, lang="en"),
            "verdict_ar": sanitize_syria_flag_emoji(brief.verdict_ar, lang="ar"),
        }
    )
    # 4. Enforce RETAIL_TRAP protection: crowd euphoria cannot produce unchecked crypto bullishness
    if hierarchy["retail_trap_flagged"]:
        adjusted_biases = dict(calibrated_brief.assets_bias_24h)
        for sym in ("BTC", "ETH", "SOL"):
            if adjusted_biases.get(sym) == "bullish":
                adjusted_biases[sym] = "neutral"
        verdict_en = calibrated_brief.verdict_en
        if "RETAIL_TRAP" not in verdict_en:
            verdict_en = f"RETAIL_TRAP: {verdict_en}"[:260]
        verdict_ar = calibrated_brief.verdict_ar
        if "فخ" not in verdict_ar:
            verdict_ar = f"تنبيه فخ أفراد: {verdict_ar}"[:260]
        calibrated_brief = calibrated_brief.model_copy(
            update={
                "assets_bias_24h": adjusted_biases,
                "verdict_en": verdict_en,
                "verdict_ar": verdict_ar,
                "priced_in_active": True,
            }
        )

    # 5. Calibrated integer conviction blending Strategist raw conviction + Hierarchy of Truth
    blended = (brief.raw_conviction * 55 + hierarchy["hierarchy_confidence"] * 45) // 100
    if hierarchy["corrupt_price_rejected"] and not hierarchy["retail_trap_flagged"]:
        # Single-source corrupt price glitches are silently blocked, not pushed as trading alerts
        blended = min(blended, 55)

    final_score = max(0, min(100, blended))
    return True, final_score, calibrated_brief, None


async def load_dynamic_trust_weights(
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
) -> dict[str, int]:
    """Load calibrated agent source trust weights from Upstash Redis (with safe defaults)."""
    merged = dict(DEFAULT_TRUST_WEIGHTS)
    if not settings.has_live_upstash:
        return merged

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
    try:
        endpoint = settings.upstash_redis_rest_url.rstrip("/")
        resp = await http_client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {settings.upstash_redis_rest_token}",
                "Content-Type": "application/json",
            },
            content=json.dumps(["GET", SOURCE_TRUST_WEIGHTS_REDIS_KEY], ensure_ascii=False).encode(
                "utf-8"
            ),
        )
        if resp.status_code == 200:
            raw_val = json.loads(resp.text).get("result")
            if raw_val:
                loaded = json.loads(str(raw_val))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if k in merged:
                            merged[k] = max(10, min(100, int(v)))
    except Exception as exc:
        log.warning("backend.agents.orchestrator.load_dynamic_trust_weights failed: %s", exc)
    finally:
        if owns_client:
            await http_client.aclose()
    return merged


async def claim_swarm_content_hash(
    content_hash: str,
    settings: Settings,
    *,
    client: httpx.AsyncClient | None = None,
    local_cache_path: Path = LOCAL_SWARM_DEDUP_PATH,
) -> tuple[bool, str | None]:
    """Atomic Upstash Redis content-hash gate (`SET ... EX 172800 NX`) fail-closed on Redis outage."""
    redis_key = f"ratepath:swarm:hash:{content_hash}"
    now_iso = utc_now_iso()

    local_map: dict[str, str] = {}
    if local_cache_path.exists():
        try:
            parsed = json.loads(local_cache_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                local_map = parsed
        except Exception:
            local_map = {}

    if redis_key in local_map:
        return False, "duplicate_content_hash_silenced"

    claimed = True
    fail_reason: str | None = None
    if settings.has_live_upstash:
        owns_client = client is None
        http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
        try:
            endpoint = settings.upstash_redis_rest_url.rstrip("/")
            resp = await http_client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {settings.upstash_redis_rest_token}",
                    "Content-Type": "application/json",
                },
                content=json.dumps(
                    ["SET", redis_key, now_iso, "EX", SWARM_HASH_TTL_SECONDS_STR, "NX"],
                    ensure_ascii=False,
                ).encode("utf-8"),
            )
            if resp.status_code != 200:
                log.warning("swarm_dedup_upstash_http_status:%s", resp.status_code)
                claimed = False
                fail_reason = "dedup_store_unavailable"
            else:
                claimed = json.loads(resp.text).get("result") == "OK"
                if not claimed:
                    fail_reason = "duplicate_content_hash_silenced"
        except Exception as exc:
            log.warning("swarm_dedup_upstash_failed:%s", type(exc).__name__)
            claimed = False
            fail_reason = "dedup_store_unavailable"
        finally:
            if owns_client:
                await http_client.aclose()

    if not claimed:
        return False, fail_reason or "duplicate_content_hash_silenced"

    local_map[redis_key] = now_iso
    local_cache_path.parent.mkdir(parents=True, exist_ok=True)
    local_cache_path.write_text(
        json.dumps(local_map, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return True, None


async def evaluate_swarm_reports(
    reports: list[AgentReport],
    *,
    settings: Settings | None = None,
    rotator: MultiProviderRotator | None = None,
    client: httpx.AsyncClient | None = None,
    use_llm: bool = True,
    dry_run: bool = False,
    local_dedup_path: Path = LOCAL_SWARM_DEDUP_PATH,
    local_memory_path: Path = LOCAL_MEMORY_FALLBACK_PATH,
    recent_memory_rows: list[dict[str, Any]] | None = None,
    trust_weights: dict[str, int] | None = None,
    evolution_profile: dict[str, Any] | None = None,
) -> OrchestratorDecision:
    """Core Central Orchestrator pipeline: Hierarchy -> Agent 6 -> Auditor -> Conviction & 2-Layer Dedup."""
    cfg = settings or Settings.load()
    weights = trust_weights or await load_dynamic_trust_weights(cfg, client=client)
    hierarchy = detect_hierarchy_and_retail_trap(reports, trust_weights=weights)

    brief = await synthesize_master_strategy(
        reports,
        settings=cfg,
        rotator=rotator,
        client=client,
        use_llm=use_llm,
        retail_trap_hint=hierarchy["retail_trap_flagged"],
        evolution_profile=evolution_profile,
    )

    auditor_ok, conviction, audited_brief, audit_err = audit_strategist_brief(brief, hierarchy)
    content_hash = compute_swarm_content_hash(audited_brief)

    publish_allowed = True
    rejection_reason = audit_err

    if not auditor_ok:
        publish_allowed = False
    elif conviction < CONVICTION_PUBLISH_THRESHOLD:
        publish_allowed = False
        rejection_reason = f"conviction_below_gate:{conviction}<{CONVICTION_PUBLISH_THRESHOLD}"
    elif not dry_run:
        # Layer 1: Upstash Redis 48h TTL content hash
        is_new, dedup_reason = await claim_swarm_content_hash(
            content_hash, cfg, client=client, local_cache_path=local_dedup_path
        )
        if not is_new:
            publish_allowed = False
            rejection_reason = dedup_reason or "duplicate_content_hash_silenced"
        else:
            # Layer 2: Supabase `public.market_memory` last-25 Jaccard similarity (>= 0.45 = skip)
            is_sem_dup, matched_title = await check_supabase_jaccard_duplicate(
                audited_brief,
                cfg,
                client=client,
                recent_rows=recent_memory_rows,
                local_memory_path=local_memory_path,
            )
            if is_sem_dup:
                publish_allowed = False
                rejection_reason = f"duplicate_supabase_jaccard_silenced:{matched_title or 'recent'}"

    return OrchestratorDecision(
        timestamp=utc_now_iso(),
        publish_allowed=publish_allowed,
        auditor_approved=auditor_ok,
        conviction_score=conviction,
        retail_trap_flagged=hierarchy["retail_trap_flagged"],
        corrupt_price_rejected=hierarchy["corrupt_price_rejected"],
        content_hash=content_hash,
        rejection_reason=rejection_reason,
        brief=audited_brief,
        agent_reports=reports,
    )


def classify_special_topic(
    decision: OrchestratorDecision,
    reports: list[AgentReport],
) -> tuple[bool, str | None]:
    """Flag `is_special_topic=True` ONLY for solvency warnings or major historical crisis reports."""
    all_flags = {flag for r in reports for flag in r.flags}
    is_solvency = bool(
        decision.retail_trap_flagged
        or ("TVL_DRAIN" in all_flags)
        or ("STABLECOIN_DEPEG" in all_flags)
    )
    if is_solvency:
        return True, "BTC"

    is_major_crisis = bool(
        decision.conviction_score >= 88
        and (
            "ENERGY_SHIPPING_PRESSURE" in all_flags
            or decision.brief.stage in ("stage_1_cash_dash", "stage_2_hard_asset_rotation")
        )
    )
    if is_major_crisis:
        biases = decision.brief.assets_bias_24h
        for sym in ("XAU", "BTC", "USD", "EUR"):
            if str(biases.get(sym, "")).lower() in ("bullish", "bearish"):
                return True, sym
        return True, "XAU"

    return False, None


async def run_lane2_swarm(
    *,
    settings: Settings | None = None,
    feed_path: Path = LIVE_FEED_TARGET_PATH,
    dry_run: bool = False,
    use_llm: bool = True,
) -> OrchestratorDecision:
    """Execute full Lane-2 7-Agent Swarm cycle (every 20m) and publish if Conviction >= 75."""
    enforce_utf8_runtime()
    cfg = settings or Settings.load()
    rotator = MultiProviderRotator(cfg)

    async with create_http_client() as client:
        # Collect Agents 1, 2, 3, 4, 5 + Agent 7 live check concurrently (fault-isolated, 8s timeout)
        async def _agent7_check() -> AgentReport:
            try:
                gold_res = await fetch_gold_spot(client)
                verdict = await verify_gold_with_price_guardian(
                    client, gold_res.xau_oz_usd, screen_source=gold_res.source
                )
                return verdict.report
            except Exception as exc:
                return AgentReport(
                    agent_id="agent_7_price_guardian",
                    tier="hard_truth",
                    healthy=False,
                    confidence=0,
                    headline="Price Guardian gold cross-check failed.",
                    error=type(exc).__name__,
                )

        evolution_profile = await load_evolution_profile(cfg, client=client)

        reports = list(
            await asyncio.gather(
                collect_social_pulse(client),
                collect_search_trends(client),
                collect_telegram_scanner(client),
                collect_macro_life_filter(client),
                collect_crypto_solvency(client),
                _agent7_check(),
                collect_quant_macro_signals(client, settings=cfg, evolution_profile=evolution_profile),
            )
        )

        decision = await evaluate_swarm_reports(
            reports,
            settings=cfg,
            rotator=rotator,
            client=client,
            use_llm=use_llm,
            dry_run=dry_run,
            evolution_profile=evolution_profile,
        )

        feed_snapshot: dict[str, Any] | None = None
        if decision.publish_allowed and not dry_run:
            feed_snapshot = await load_latest_live_feed(feed_path, client=client)

            is_special, topic_asset = classify_special_topic(decision, reports)
            swarm_news_item = SwarmNewsItem(
                id=f"swarm-{decision.content_hash[:12]}",
                published_at=decision.timestamp,
                source_name="RatePath Swarm",
                source_url=f"https://ratepathlive.com/#swarm-{decision.content_hash[:12]}",
                is_special_topic=is_special,
                topic_asset=topic_asset,
                en=SwarmNewsCopyEn(
                    title=decision.brief.event_en,
                    summary=decision.brief.money_flow_en,
                    macro_thesis=decision.brief.verdict_en,
                ),
                ar=SwarmNewsCopyAr(
                    title=decision.brief.event_ar,
                    summary=decision.brief.money_flow_ar,
                    macro_thesis=decision.brief.verdict_ar,
                ),
                priced_in_warning=SwarmPricedInWarning(
                    active=decision.brief.priced_in_active,
                    severity="high" if decision.retail_trap_flagged else "low",
                    en=decision.brief.verdict_en,
                    ar=decision.brief.verdict_ar,
                ),
                assets_bias_24h=decision.brief.assets_bias_24h,
                matched_twin_key=decision.brief.matched_twin_key,
                stage=decision.brief.stage,
                confidence_score=decision.conviction_score,
                auditor_verified=decision.auditor_approved,
            ).model_dump()
            payload_for_tg = {
                "fiat": feed_snapshot.get("fiat", {}),
                "gold": feed_snapshot.get("gold", {"prices": {"XAU_OZ": "N/A"}}),
                "crypto": feed_snapshot.get("crypto", {"assets": {"BTC": {"spot_price": "N/A"}}}),
                "news": [swarm_news_item],
            }
            await broadcast_feed_to_telegram(
                payload_for_tg, settings=cfg, client=client, max_posts_per_cycle=1
            )
            # Persist broadcast into Supabase `public.market_memory` so Layer-2 Jaccard dedup remembers it
            try:
                mem_store = MarketMemoryStore(settings=cfg)
                vec = build_deterministic_embedding(
                    f"{decision.brief.event_en} {decision.brief.money_flow_en}"
                )
                baseline_prices = extract_price_snapshot(feed_snapshot) if feed_snapshot else {}
                await mem_store.upsert_records(
                    [
                        {
                            "event_key": f"swarm-{decision.content_hash[:16]}",
                            "record_type": "live_prediction",
                            "event_timestamp": decision.timestamp,
                            "macro_regime": decision.brief.stage,
                            "source_name": "RatePath Swarm",
                            "source_url": f"https://ratepathlive.com/#swarm-{decision.content_hash[:12]}",
                            "headline_en": decision.brief.event_en,
                            "headline_ar": decision.brief.event_ar,
                            "summary_en": decision.brief.money_flow_en,
                            "summary_ar": decision.brief.money_flow_ar,
                            "priced_in_warning": swarm_news_item["priced_in_warning"],
                            "assets_bias_24h": decision.brief.assets_bias_24h,
                            "baseline_prices": baseline_prices,
                            "evaluation_status": "pending",
                            "embedding": "[" + ",".join(vec) + "]",
                        }
                    ]
                )
            except Exception as exc:
                log.warning("backend.agents.orchestrator.run_lane2_swarm failed: %s", exc)

        # High-Conviction VIP Forecasts (VIP channels only) + Hidden Shadow Training + Reply-on-Hit
        try:
            if feed_snapshot is None:
                feed_snapshot = await load_latest_live_feed(feed_path, client=client)
            catalog_snapshot = await load_latest_catalog_feed(client=client)
            await process_swarm_forecasts(
                reports,
                decision,
                live_feed=feed_snapshot,
                catalog_feed=catalog_snapshot,
                evolution_profile=evolution_profile,
                settings=cfg,
                client=client,
                dry_run=dry_run,
            )
        except Exception as exc:
            log.warning("backend.agents.orchestrator.run_lane2_swarm failed: %s", exc)

        return decision


if __name__ == "__main__":
    enforce_utf8_runtime()
    result = asyncio.run(run_lane2_swarm())
    print(
        json.dumps(
            {
                "timestamp": result.timestamp,
                "publish_allowed": result.publish_allowed,
                "auditor_approved": result.auditor_approved,
                "conviction_score": result.conviction_score,
                "retail_trap_flagged": result.retail_trap_flagged,
                "rejection_reason": result.rejection_reason,
                "matched_twin_key": result.brief.matched_twin_key,
                "provider_used": result.brief.provider_used,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
