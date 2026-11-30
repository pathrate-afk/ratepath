"""Tests for the 5-Stage Strategic Market Planning & Self-Evolution Engine (ZERO floats)."""

from __future__ import annotations

import json
import subprocess
from decimal import Decimal
from pathlib import Path

from backend.agents.contracts import AgentReport
from backend.agents.crypto_solvency import evaluate_solvency_telemetry
from backend.agents.orchestrator import DEFAULT_TRUST_WEIGHTS
from backend.agents.quant_macro_signals import score_asset_quant_signal
from backend.agents.strategic_planner import (
    build_swarm_5stage_strategic_briefing,
    compute_macd_decimal,
    compute_stage4_per_asset_audit,
    compute_stage5_evolution_profile,
    load_local_evolution_profile,
    save_local_evolution_profile,
)
from backend.config import WORKSPACE_ROOT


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
