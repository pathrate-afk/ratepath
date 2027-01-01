"""Tests for the 5-Stage Strategic Market Planning & Self-Evolution Engine (ZERO floats)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import httpx

from backend.agents.contracts import AgentReport
from backend.agents.crypto_solvency import evaluate_solvency_telemetry
from backend.agents.orchestrator import DEFAULT_TRUST_WEIGHTS
from backend.agents.quant_macro_signals import score_asset_quant_signal
from backend.agents.strategic_planner import (
    DEFAULT_FACTOR_WEIGHTS,
    EVOLUTION_PROFILE_REDIS_KEY,
    build_swarm_5stage_strategic_briefing,
    compute_macd_decimal,
    compute_stage4_per_asset_audit,
    compute_stage5_evolution_profile,
    load_evolution_profile,
    load_local_evolution_profile,
    save_evolution_profile,
    save_local_evolution_profile,
)
from backend.ai_strategist import GEMINI_MODELS
from backend.config import WORKSPACE_ROOT, Settings
from backend.evaluator import MarketMemoryStore


def test_5stage_quant_scoring_swot_gap_and_confluence() -> None:
    """Verify Stages 1-3: EMA10/20/50 + MACD + RSI + SWOT + Target/Invalidation + 2-Factor Confluence."""
    # Clean steady uptrend across 55 daily closes (pure Decimal)
    uptrend = [Decimal("3000") + Decimal(i) * Decimal("5") for i in range(55)]
    res = score_asset_quant_signal(
        asset="XAU",
        closes=uptrend,
        dxy_change_pct=Decimal("-0.55"),
        us10y_change_pct=Decimal("-1.20"),
    )
    assert res["bias"] == "bullish"
    assert res["macd_hist"] is not None
    plan = res["strategic_plan"]
    assert plan is not None
    assert plan["stage_1_regime"] == "strong_uptrend"
    assert plan["stage_3_confluence_count"] >= 2
    assert plan["target_level"] is not None and Decimal(plan["target_level"]) > uptrend[-1]
    assert plan["invalidation_level"] is not None and Decimal(plan["invalidation_level"]) < uptrend[-1]
    assert "strength_ar" in plan["swot"] and "threat_ar" in plan["swot"]

    # Stage 5 caution penalty (+15) on an uncertain asset tightens the abstention bar
    flat_closes = [Decimal("100") + (Decimal("0.20") if i % 2 == 0 else Decimal("-0.20")) for i in range(55)]
    flat_res = score_asset_quant_signal(
        asset="EUR",
        closes=flat_closes,
        abstention_band=42,
        asset_caution_penalty=10,
    )
    assert flat_res["bias"] == "neutral"
    assert flat_res["strategic_plan"]["stage_3_abstention_threshold"] == 52


def test_stage4_per_asset_audit_and_stage5_self_evolution(tmp_path: Path) -> None:
    """Verify Stage 4 per-asset directional precision & Stage 5 closed-loop adaptive recalibration."""
    graded_rows = [
        {
            "accuracy_score": "50.00",
            "assets_bias_24h": {"XAU": "bullish", "BTC": "bullish", "SOL": "bullish"},
            "realized_changes_pct": {"XAU": "1.20", "BTC": "-2.10", "SOL": "-3.50"},
        },
        {
            "accuracy_score": "45.00",
            "assets_bias_24h": {"XAU": "bullish", "BTC": "bullish", "SOL": "bullish"},
            "realized_changes_pct": {"XAU": "0.85", "BTC": "-1.40", "SOL": "-2.90"},
        },
        {
            "accuracy_score": "50.00",
            "assets_bias_24h": {"XAU": "bullish", "BTC": "bearish", "SOL": "bullish"},
            "realized_changes_pct": {"XAU": "0.90", "BTC": "-0.80", "SOL": "-1.80"},
        },
    ]

    audit = compute_stage4_per_asset_audit(graded_rows)
    assert audit["graded_rows"] == 3
    assert "XAU" in audit["strong_assets"]
    assert "SOL" in audit["weak_assets"]

    evo = compute_stage5_evolution_profile(
        audit,
        current_weights=DEFAULT_TRUST_WEIGHTS,
        previous_abstention_band=35,
    )
    # Low overall accuracy MUST automatically tighten abstention band & penalize weak assets
    assert evo["abstention_band"] > 35
    assert evo["asset_penalties"].get("SOL") == 10
    assert "SOL" in evo["lesson_en"] and "SOL" in evo["lesson_ar"]
    assert evo["trust_weights"]["agent_1_social_pulse"] < DEFAULT_TRUST_WEIGHTS["agent_1_social_pulse"]

    # Round-trip local persistence + swarm 5-stage briefing injection for Agent 6
    evo_file = tmp_path / "evolution_state.tmp.json"
    save_local_evolution_profile(evo, path=evo_file)
    loaded = load_local_evolution_profile(path=evo_file)
    assert loaded["abstention_band"] == evo["abstention_band"]
    assert loaded["asset_penalties"]["SOL"] == 10

    briefing = build_swarm_5stage_strategic_briefing(
        [
            AgentReport(
                agent_id="agent_5_crypto_solvency",
                tier="hard_truth",
                healthy=True,
                signal_direction="bullish",
                confidence=82,
                headline="Stablecoin supply expanding",
                flags=["STABLECOIN_INFLOW"],
            )
        ],
        evolution_profile=loaded,
    )
    assert briefing["methodology"] == "5_stage_strategic_planning_v2"
    assert briefing["stage_3_how_we_get_there"]["adaptive_abstention_band"] == evo["abstention_band"]
    assert "SOL" in briefing["stage_5_correction_and_evolution"]["penalized_assets_extra_caution"]


def test_agent5_stablecoin_net_flow_and_macd_pure_decimal() -> None:
    """Verify Agent 5 tracks USDT/USDC net supply velocity and MACD computes in pure Decimal."""
    rep = evaluate_solvency_telemetry(
        tvl_change_24h_pct=Decimal("1.50"),
        stablecoin_pegs={"USDT": Decimal("1.0000"), "USDC": Decimal("1.0000")},
        btc_quote_volume_usd=Decimal("1500000000"),
        btc_24h_change_pct=Decimal("1.20"),
        stablecoin_net_flow_24h_m=Decimal("320.50"),
    )
    assert "STABLECOIN_INFLOW" in rep.flags
    assert rep.metrics["stablecoin_net_flow_24h_m"] == "320.50"

    vals = [Decimal("100") + Decimal(i) for i in range(40)]
    macd_line, sig_line, hist = compute_macd_decimal(vals)
    assert isinstance(macd_line, Decimal) and isinstance(sig_line, Decimal) and isinstance(hist, Decimal)


def test_edge_strategist_signals_5stage_js_contract() -> None:
    """Verify Cloudflare Edge `strategist-signals.js` emits full 5-Stage Strategic metadata."""
    edge_path = (WORKSPACE_ROOT / "functions" / "api" / "strategist-signals.js").resolve().as_uri()
    script = f"""
import {{ scoreAssetQuant }} from "{edge_path}";
const closes = Array.from({{ length: 55 }}, (_, i) => 3000 + i * 5);
const res = scoreAssetQuant({{ asset: "XAU", closes, dxyChgPct: -0.6, us10yChgPct: -1.1, abstentionBand: 38 }});
console.log(JSON.stringify(res));
"""
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(proc.stdout.strip())
    assert payload["bias"] == "bullish"
    assert payload["macd_hist"] is not None
    s5 = payload["strategic_5stage"]
    assert s5["regime"] == "strong_uptrend"
    assert s5["confluence_count"] >= 2
    assert s5["effective_abstention"] == 38
    assert s5["target_level"] > payload["price"]
    assert s5["invalidation_level"] < payload["price"]
    assert s5["swot"]["strength_ar"] and s5["swot"]["threat_ar"]


def test_stage5_upstash_redis_sync_and_recently_graded_fetch(tmp_path: Path) -> None:
    """Verify Stage-5 evolution syncs via Upstash Redis across ephemeral runners and reads hourly graded rows."""
    redis_kv: dict[str, str] = {}

    def redis_handler(request: httpx.Request) -> httpx.Response:
        cmd = json.loads(request.content.decode("utf-8"))
        op = cmd[0].upper()
        if op == "SET":
            redis_kv[cmd[1]] = cmd[2]
            return httpx.Response(200, json={"result": "OK"})
        if op == "GET":
            return httpx.Response(200, json={"result": redis_kv.get(cmd[1])})
        return httpx.Response(400, json={"error": "unsupported"})

    live_upstash_cfg = Settings(
        gemini_api_key="placeholder",
        groq_api_key="placeholder",
        openrouter_api_key="placeholder",
        supabase_url="placeholder",
        supabase_key="placeholder",
        upstash_redis_rest_url="https://mock-upstash.example.com",
        upstash_redis_rest_token="test_token_123",
        telegram_bot_token="placeholder",
        telegram_public_channel="placeholder",
        telegram_vip_channel="placeholder",
        admin_chat_id="placeholder",
    )

    profile = {
        "updated_at": "2026-12-02T05:30:00Z",
        "abstention_band": 43,
        "asset_penalties": {"EUR": 10, "USD": 10},
        "weak_assets": ["EUR", "USD"],
        "strong_assets": ["XAU"],
        "overall_accuracy_pct": "62.10",
        "directional_precision_pct": "37.00",
    }

    async def _run() -> None:
        transport = httpx.MockTransport(redis_handler)
        async with httpx.AsyncClient(transport=transport) as client:
            saved = await save_evolution_profile(
                profile,
                settings=live_upstash_cfg,
                client=client,
                local_path=tmp_path / "writer_evo.tmp.json",
            )
            assert saved is True
            assert EVOLUTION_PROFILE_REDIS_KEY in redis_kv

            # Simulate a fresh ephemeral GitHub Actions runner with NO local file
            loaded = await load_evolution_profile(
                settings=live_upstash_cfg,
                client=client,
                local_path=tmp_path / "missing_runner_evo.tmp.json",
            )
            assert loaded["abstention_band"] == 43
            assert loaded["asset_penalties"] == {"EUR": 10, "USD": 10}
            assert loaded["weak_assets"] == ["EUR", "USD"]
            assert loaded["strong_assets"] == ["XAU"]

        # Verify MarketMemoryStore.fetch_recently_graded_predictions reads hourly-graded local rows
        mem_path = tmp_path / "memory.tmp.json"
        now_dt = datetime.now(timezone.utc)
        recent_iso = (now_dt - timedelta(hours=4)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_iso = (now_dt - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%SZ")
        mem_path.write_text(
            json.dumps(
                [
                    {
                        "event_key": "recent-graded-1",
                        "record_type": "evaluated_lesson",
                        "evaluation_status": "graded",
                        "evaluated_at": recent_iso,
                        "accuracy_score": "78.57",
                        "assets_bias_24h": {"XAU": "bullish"},
                        "realized_changes_pct": {"XAU": "1.10"},
                    },
                    {
                        "event_key": "stale-graded-2",
                        "record_type": "evaluated_lesson",
                        "evaluation_status": "graded",
                        "evaluated_at": old_iso,
                        "accuracy_score": "50.00",
                        "assets_bias_24h": {"EUR": "bullish"},
                        "realized_changes_pct": {"EUR": "-0.80"},
                    },
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        store = MarketMemoryStore(settings=live_upstash_cfg, local_path=mem_path)
        rows_24h = await store.fetch_recently_graded_predictions(
            lookback_hours=24, reference_now=now_dt
        )
        assert [r["event_key"] for r in rows_24h] == ["recent-graded-1"]

        rows_30d = await store.fetch_recently_graded_predictions(
            lookback_hours=24 * 30, reference_now=now_dt
        )
        assert len(rows_30d) == 2

    asyncio.run(_run())


def test_active_ai_models_zero_deprecated_404_references() -> None:
    """Ensure telegram-webhook.js and ai_strategist.py use only verified active AI models."""
    webhook_src = (WORKSPACE_ROOT / "functions" / "api" / "telegram-webhook.js").read_text(
        encoding="utf-8"
    )
    for retired in (
        "llama-3.3-70b-versatile",
        "gemini-2.5-flash",
        "google/gemini-2.0-flash-exp:free",
    ):
        assert retired not in webhook_src, f"Retired 404 model still present in telegram-webhook.js: {retired}"

    for active in (
        "openai/gpt-oss-120b",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
        "meta-llama/llama-3.3-70b-instruct",
    ):
        assert active in webhook_src, f"Expected active model missing from telegram-webhook.js: {active}"

    # Fast healthy Gemini models must precede high-demand gemini-4-hydrogen
    assert GEMINI_MODELS[0] == "gemini-3.5-flash-lite"
    assert GEMINI_MODELS[1] == "gemini-3.1-flash-lite"


def test_master_strategist_llm_narrative_only_cannot_override_quant_bias(tmp_path: Path) -> None:
    """LLM in master_strategist is scoped strictly to narrative; assets_bias_24h stays locked to deterministic quant."""
    from backend.agents.master_strategist import synthesize_master_strategy
    from backend.ai_strategist import (
        GROQ_MODELS,
        _call_gemini_structured,
        _call_groq_structured,
    )

    quant_biases = {
        "USD": "bearish",
        "EUR": "bullish",
        "GBP": "neutral",
        "XAU": "bullish",
        "BTC": "neutral",
        "ETH": "neutral",
        "SOL": "bearish",
    }
    reports = [
        AgentReport(
            agent_id="agent_8_quant_macro",
            tier="hard_truth",
            healthy=True,
            signal_direction="bullish",
            confidence=82,
            headline="Quant signals favor Gold and Euro while USD softens",
            metrics={"quant_biases_json": json.dumps(quant_biases, ensure_ascii=False)},
            flags=["QUANT_ENSEMBLE_ACTIVE"],
        )
    ]

    llm_opposing_response = {
        "event_en": "LLM Narrative Summary Headline",
        "event_ar": "ملخص سردي إخباري من النموذج اللغوي",
        "money_flow_en": "Narrative liquidity summary.",
        "money_flow_ar": "ملخص حركة السيولة الإخباري.",
        "verdict_en": "Narrative takeaway only.",
        "verdict_ar": "خلاصة وصفية فقط.",
        "matched_twin_key": "hist-1973-oil-embargo-stagflation",
        "stage": "consolidation",
        "priced_in_active": False,
        "assets_bias_24h": {
            "USD": "bullish",
            "EUR": "bearish",
            "GBP": "bullish",
            "XAU": "bearish",
            "BTC": "bullish",
            "ETH": "bullish",
            "SOL": "bullish",
        },
        "raw_conviction": 81,
    }

    gemini_models_tried: list[str] = []
    groq_models_tried: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = json.loads(request.content.decode("utf-8"))
        if "generativelanguage.googleapis.com" in url:
            model = body.get("model", "")
            gemini_models_tried.append(model)
            if model == GEMINI_MODELS[0]:
                return httpx.Response(404, json={"error": "model_not_found"})
            return httpx.Response(
                200,
                json={"output_text": json.dumps(llm_opposing_response, ensure_ascii=False)},
            )
        if "api.groq.com" in url:
            model = body.get("model", "")
            groq_models_tried.append(model)
            if model == GROQ_MODELS[0]:
                return httpx.Response(404, json={"error": "model_not_found"})
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"ok": true}'}}]},
            )
        return httpx.Response(404, text="unmocked")

    cfg = Settings(
        gemini_api_key="test_gem_key",
        groq_api_key="test_groq_key",
        openrouter_api_key="placeholder",
        supabase_url="placeholder",
        supabase_key="placeholder",
        upstash_redis_rest_url="placeholder",
        upstash_redis_rest_token="placeholder",
        telegram_bot_token="placeholder",
        telegram_public_channel="placeholder",
        telegram_vip_channel="placeholder",
        admin_chat_id="placeholder",
    )

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            brief = await synthesize_master_strategy(
                reports,
                settings=cfg,
                client=client,
                use_llm=True,
                evolution_profile={"factor_weights": dict(DEFAULT_FACTOR_WEIGHTS)},
            )
            # LLM narrative preserved
            assert brief.provider_used == "live_llm_rotator"
            assert brief.event_en == "LLM Narrative Summary Headline"
            assert brief.event_ar == "ملخص سردي إخباري من النموذج اللغوي"
            # Direction LOCKED strictly to deterministic quant path (LLM opposing directions ignored!)
            assert brief.assets_bias_24h == quant_biases
            # Gemini model fallback worked cleanly on 404
            assert gemini_models_tried[:2] == [GEMINI_MODELS[0], GEMINI_MODELS[1]]

            # Direct Groq fallback test on 404
            groq_out = await _call_groq_structured(client, "test_groq_key", "sys", "usr")
            assert '"ok": true' in groq_out
            assert groq_models_tried[:2] == [GROQ_MODELS[0], GROQ_MODELS[1]]

            # Direct Gemini fallback test on 404
            gem_out = await _call_gemini_structured(client, "test_gem_key", "sys", "usr", {"type": "object"})
            assert "LLM Narrative Summary Headline" in gem_out

    asyncio.run(_run())
