"""Offline Contract Integrity & Fail-Closed Publication Tests (Phase 01)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from backend.agents.contracts import (
    AgentReport,
    StrategistBrief,
    SwarmNewsCopyAr,
    SwarmNewsCopyEn,
    SwarmNewsItem,
    SwarmPricedInWarning,
)
from backend.agents.orchestrator import (
    audit_strategist_brief,
    claim_swarm_content_hash,
    detect_hierarchy_and_retail_trap,
)
from backend.config import CONTRACT_SCHEMA_PATH, LIVE_FEED_TARGET_PATH, Settings


def _upstash_mock_settings() -> Settings:
    return Settings(
        gemini_api_key="placeholder",
        groq_api_key="placeholder",
        openrouter_api_key="placeholder",
        supabase_url="placeholder",
        supabase_key="placeholder",
        upstash_redis_rest_url="https://mock-upstash.local",
        upstash_redis_rest_token="mock-upstash-token",
        telegram_bot_token="placeholder",
        telegram_public_channel="placeholder",
        telegram_vip_channel="placeholder",
        admin_chat_id="placeholder",
    )


def test_live_feed_passes_contract_schema() -> None:
    """1. `frontend/public/live_feed.json` passes `shared/contract.schema.json` with zero errors."""
    schema = json.loads(CONTRACT_SCHEMA_PATH.read_text(encoding="utf-8"))
    live_feed = json.loads(LIVE_FEED_TARGET_PATH.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    errors = list(validator.iter_errors(live_feed))
    assert errors == []


def test_agent_report_rejects_tier_mismatch() -> None:
    """2. Crowd agent declaring `tier='hard_truth'` must fail Pydantic validation."""
    with pytest.raises(ValidationError):
        AgentReport(
            agent_id="agent_1_social_pulse",
            tier="hard_truth",
            headline="Crowd chatter impersonating hard truth",
        )


def test_agent_report_rejects_unknown_agent_id() -> None:
    """3. Unregistered `agent_id` must fail Pydantic validation."""
    with pytest.raises(ValidationError):
        AgentReport(
            agent_id="agent_99_fake",  # type: ignore[arg-type]
            tier="hard_truth",
            headline="Unknown collector report",
        )


def test_retail_trap_abstains_to_neutral_without_forcing_conviction_82() -> None:
    """4. Retail trap turns bullish BTC/ETH/SOL to neutral and never forces blended score to 82."""
    crowd_hype = AgentReport(
        agent_id="agent_1_social_pulse",
        tier="crowd_chatter",
        healthy=True,
        signal_direction="euphoria",
        confidence=90,
        headline="Retail FOMO surge on social feeds",
        flags=["RETAIL_EUPHORIA"],
    )
    solvency_stress = AgentReport(
        agent_id="agent_5_crypto_solvency",
        tier="hard_truth",
        healthy=True,
        signal_direction="stress",
        confidence=60,
        headline="Moderate DeFi liquidity outflow observed",
        flags=["TVL_DRAIN"],
    )
    hierarchy = detect_hierarchy_and_retail_trap([crowd_hype, solvency_stress])
    assert hierarchy["retail_trap_flagged"] is True

    brief = StrategistBrief(
        event_en="Retail crypto euphoria diverges from DeFi outflows",
        event_ar="تفاؤل الأفراد يتعارض مع خروج سيولة الكريبتو",
        money_flow_en="Liquidity rotating defensively while retail chases upside",
        money_flow_ar="السيولة تتجه نحو الحذر بينما يلاحق الأفراد الصعود",
        verdict_en="Avoid chasing breakout until inflows recover",
        verdict_ar="تجنب ملاحقة الاختراق قبل عودة السيولة",
        matched_twin_key="crypto-2022-ftx-solvency-collapse",
        assets_bias_24h={
            "USD": "neutral",
            "XAU": "neutral",
            "BTC": "bullish",
            "ETH": "bullish",
            "SOL": "bearish",
        },
        raw_conviction=60,
    )

    ok, score, audited, err = audit_strategist_brief(brief, hierarchy)
    expected = (brief.raw_conviction * 55 + hierarchy["hierarchy_confidence"] * 45) // 100

    assert ok is True
    assert err is None
    assert audited.assets_bias_24h["BTC"] == "neutral"
    assert audited.assets_bias_24h["ETH"] == "neutral"
    assert audited.assets_bias_24h["SOL"] == "bearish"
    assert audited.priced_in_active is True
    assert "RETAIL_TRAP" in audited.verdict_en
    assert "فخ" in audited.verdict_ar
    assert score == expected
    assert score < 75
    assert score != 82


def test_claim_swarm_content_hash_fails_closed_on_upstash_500(tmp_path: Path) -> None:
    """5. Upstash HTTP 500 must fail closed (`claimed=False`) and must NOT write to local cache."""
    cfg = _upstash_mock_settings()
    local_cache = tmp_path / "swarm_dedup_fail.json"
    transport = httpx.MockTransport(lambda _req: httpx.Response(500, text="internal_error"))

    async def _run() -> tuple[bool, str | None]:
        async with httpx.AsyncClient(transport=transport) as client:
            return await claim_swarm_content_hash(
                "abcdef123456",
                cfg,
                client=client,
                local_cache_path=local_cache,
            )

    claimed, reason = asyncio.run(_run())
    assert claimed is False
    assert reason == "dedup_store_unavailable"
    assert not local_cache.exists()


def test_claim_swarm_content_hash_succeeds_and_writes_local_cache_on_upstash_ok(
    tmp_path: Path,
) -> None:
    """6. Upstash HTTP 200 `{'result': 'OK'}` claims the hash and writes it locally."""
    cfg = _upstash_mock_settings()
    local_cache = tmp_path / "swarm_dedup_ok.json"
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"result": "OK"}))

    async def _run() -> tuple[bool, str | None]:
        async with httpx.AsyncClient(transport=transport) as client:
            return await claim_swarm_content_hash(
                "abcdef654321",
                cfg,
                client=client,
                local_cache_path=local_cache,
            )

    claimed, reason = asyncio.run(_run())
    assert claimed is True
    assert reason is None
    assert local_cache.exists()
    cached = json.loads(local_cache.read_text(encoding="utf-8"))
    assert "ratepath:swarm:hash:abcdef654321" in cached


def test_swarm_news_item_matches_schema_and_forbids_extra_fields() -> None:
    """7. `SwarmNewsItem` validates against `$defs/news_item` and forbids unknown extra fields."""
    schema = json.loads(CONTRACT_SCHEMA_PATH.read_text(encoding="utf-8"))
    news_item_schema = {
        "$schema": schema["$schema"],
        "$defs": schema["$defs"],
        "$ref": "#/$defs/news_item",
    }

    item = SwarmNewsItem(
        id="swarm-abcdef123456",
        published_at="2026-12-20T00:00:00Z",
        source_name="RatePath Swarm",
        source_url="https://ratepathlive.com/#swarm-abcdef123456",
        en=SwarmNewsCopyEn(
            title="Gold steadies as dollar yields pause",
            summary="Institutional flows remain balanced across gold and FX.",
            macro_thesis="Monitor macro liquidity before taking directional risk.",
        ),
        ar=SwarmNewsCopyAr(
            title="الذهب يستقر مع هدوء عوائد الدولار",
            summary="التدفقات المؤسسية متوازنة بين الذهب والعملات.",
            macro_thesis="راقب السيولة الكلية قبل اتخاذ قرار اتجاهي.",
        ),
        priced_in_warning=SwarmPricedInWarning(
            active=False,
            severity="low",
            en="No retail trap divergence detected.",
            ar="لا يوجد تعارض فخ أفراد حالياً.",
        ),
        assets_bias_24h={
            "USD": "neutral",
            "EUR": "neutral",
            "GBP": "neutral",
            "XAU": "bullish",
            "BTC": "neutral",
            "ETH": "neutral",
            "SOL": "neutral",
        },
        confidence_score=80,
        auditor_verified=True,
        is_special_topic=False,
        topic_asset=None,
        matched_twin_key="hist-2008-gfc-lehman-liquidity",
        stage="consolidation",
    )

    dumped = item.model_dump(
        exclude={"is_special_topic", "topic_asset", "matched_twin_key", "stage"}
    )
    validator = Draft202012Validator(news_item_schema)
    assert list(validator.iter_errors(dumped)) == []

    with pytest.raises(ValidationError):
        SwarmNewsItem(
            **item.model_dump(),
            unexpected_extra_field="forbidden",  # type: ignore[call-arg]
        )
