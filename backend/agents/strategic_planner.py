"""5-Stage Strategic Market Planning & Self-Evolution Engine (Pure Decimal, ZERO floats).

Implements the institutional 5-Question Strategic Planning Methodology for RatePath's
Master Strategist (Agent 6), Quant Engine (Agent 8), and Daily Self-Calibration Lab:

  Stage 1 — Where Are We Now? (أين نحن الآن):
      Situational regime classification (Trend / Volatility / Liquidity) + structured SWOT
      (Strengths, Weaknesses, Opportunities, Threats) before any directional decision.
  Stage 2 — Where Do We Want to Go? (أين نريد أن نكون):
      Past/Present/Future baseline comparison, Reality-vs-Target Gap analysis (anti-chasing
      overextension guard), plus numeric ATR-anchored Target & Invalidation zones.
  Stage 3 — How Will We Get There? (كيف سنصل):
      Multi-Factor Confluence Policy (minimum 2 independent confirming factors), volatility
      penalty in choppy ranges, and numeric conviction KPIs.
  Stage 4 — Did We Achieve What We Wanted? (هل حققنا ما نريد):
      Per-asset accuracy audit, strict directional precision (excluding neutral padding),
      and exact failure-pattern diagnostics from realized 24h outcomes.
  Stage 5 — Correction & Continuous Evolution (التصحيح والتطوير):
      Closed-loop adaptive calibration: dynamically tightens/loosens the abstention band,
      applies per-asset caution penalties to underperforming assets, updates per-agent trust
      weights diagnostically, and feeds targeted corrective lessons into Agent 6.
"""

from __future__ import annotations

import json
from decimal import Decimal, ROUND_HALF_UP, localcontext
from pathlib import Path
from typing import Any

import httpx

from backend.agents.contracts import AgentReport, CANONICAL_BIAS_ASSETS, utc_now_iso
from backend.config import WORKSPACE_ROOT, Settings
import logging

log = logging.getLogger(__name__)

QUANT_2DP = Decimal("0.01")
QUANT_4DP = Decimal("0.0001")
DEFAULT_ABSTENTION_BAND: int = 35
MIN_ABSTENTION_BAND: int = 30
MAX_ABSTENTION_BAND: int = 50
MIN_FACTOR_WEIGHT: int = 50
MAX_FACTOR_WEIGHT: int = 150
LEARNED_MIN_FACTOR_WEIGHT: int = 70
LEARNED_MAX_FACTOR_WEIGHT: int = 130
ASSET_WEIGHT_CATEGORIES: tuple[str, ...] = ("crypto", "metal", "fiat")
DEFAULT_FACTOR_WEIGHTS: dict[str, int] = {
    "ema_trend": 100,
    "rsi_momentum": 100,
    "macd_slope": 100,
    "derivatives_funding": 100,
    "macro_dxy_yield": 100,
    "stablecoin_flow": 100,
    "structural_trend": 100,
}
CRYPTO_STRATEGIC_ASSETS: frozenset[str] = frozenset({"BTC", "ETH", "SOL", "XRP", "BNB", "DOGE"})
METAL_STRATEGIC_ASSETS: frozenset[str] = frozenset({"XAU", "XAG"})


def asset_weight_category(asset: str) -> str:
    """Map an asset symbol to its isolated factor-weight category (`crypto`, `metal`, or `fiat`)."""
    sym = str(asset or "").strip().upper()
    if sym in CRYPTO_STRATEGIC_ASSETS:
        return "crypto"
    if sym in METAL_STRATEGIC_ASSETS:
        return "metal"
    return "fiat"


def default_category_factor_weights() -> dict[str, dict[str, int]]:
    """Return fresh isolated per-category factor weights initialized to 100."""
    return {cat: dict(DEFAULT_FACTOR_WEIGHTS) for cat in ASSET_WEIGHT_CATEGORIES}
EVOLUTION_PROFILE_REDIS_KEY: str = "ratepath:evolution_profile_v1"
LOCAL_EVOLUTION_STATE_PATH: Path = WORKSPACE_ROOT / "backend" / "evolution_state.tmp.json"


def compute_macd_decimal(values: list[Decimal]) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Compute MACD(12, 26, 9) line, signal, and histogram strictly in `decimal.Decimal`."""
    if len(values) < 35:
        return None, None, None
    with localcontext() as ctx:
        ctx.prec = 28
        k12 = Decimal("2") / Decimal("13")
        k26 = Decimal("2") / Decimal("27")
        k9 = Decimal("2") / Decimal("10")
        one = Decimal("1")

        ema12 = sum(values[:12], Decimal("0")) / Decimal("12")
        ema26 = sum(values[:26], Decimal("0")) / Decimal("26")
        for p in values[12:26]:
            ema12 = p * k12 + ema12 * (one - k12)

        macd_series: list[Decimal] = [ema12 - ema26]
        for p in values[26:]:
            ema12 = p * k12 + ema12 * (one - k12)
            ema26 = p * k26 + ema26 * (one - k26)
            macd_series.append(ema12 - ema26)

        if len(macd_series) < 9:
            return None, None, None
        sig = sum(macd_series[:9], Decimal("0")) / Decimal("9")
        for m in macd_series[9:]:
            sig = m * k9 + sig * (one - k9)

        macd_line = macd_series[-1].quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        sig_line = sig.quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        hist = (macd_line - sig_line).quantize(QUANT_4DP, rounding=ROUND_HALF_UP)
        return macd_line, sig_line, hist


def compute_close_volatility_pct(closes: list[Decimal], window: int = 14) -> Decimal | None:
    """Compute average absolute daily close-to-close move (%) in pure Decimal as ATR proxy."""
    if len(closes) <= window:
        return None
    with localcontext() as ctx:
        ctx.prec = 28
        moves: list[Decimal] = []
        recent = closes[-(window + 1):]
        for idx in range(1, len(recent)):
            prev = recent[idx - 1]
            if prev > Decimal("0"):
                moves.append((abs(recent[idx] - prev) / prev) * Decimal("100"))
        if not moves:
            return None
        avg = sum(moves, Decimal("0")) / Decimal(len(moves))
        return avg.quantize(QUANT_2DP, rounding=ROUND_HALF_UP)


def build_asset_strategic_assessment(
    *,
    asset: str,
    latest: Decimal,
    ema10: Decimal | None,
    ema20: Decimal | None,
    ema50: Decimal | None,
    rsi14: Decimal | None,
    macd_hist: Decimal | None,
    volatility_pct: Decimal | None,
    funding_rate_pct: Decimal | None,
    dxy_change_pct: Decimal | None,
    us10y_change_pct: Decimal | None,
    raw_score: int,
    confirming_factors: int,
    effective_abstention: int,
) -> dict[str, Any]:
    """Produce Stages 1-3 Strategic Plan (SWOT + Baseline Gap + Target/Invalidation + Policy)."""
    with localcontext() as ctx:
        ctx.prec = 28
        gap_ema50_pct = (
            (((latest - ema50) / ema50) * Decimal("100")).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
            if ema50 is not None and ema50 > Decimal("0")
            else Decimal("0.00")
        )
        ema_spread_pct = (
            (((ema20 - ema50) / ema50) * Decimal("100")).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
            if ema20 is not None and ema50 is not None and ema50 > Decimal("0")
            else Decimal("0.00")
        )

    is_crypto = asset in CRYPTO_STRATEGIC_ASSETS
    stretch_limit = Decimal("10.00") if is_crypto else Decimal("3.50")
    high_vol_threshold = Decimal("3.80") if is_crypto else Decimal("1.10")
    is_high_vol = volatility_pct is not None and volatility_pct >= high_vol_threshold

    # Stage 1: Situational Market Regime
    if ema20 is not None and ema50 is not None and latest > ema20 and ema20 > ema50 and ema_spread_pct >= Decimal("0.30"):
        regime = "strong_uptrend"
    elif ema20 is not None and ema50 is not None and latest < ema20 and ema20 < ema50 and ema_spread_pct <= Decimal("-0.30"):
        regime = "strong_downtrend"
    elif is_high_vol:
        regime = "volatile_chop"
    else:
        regime = "mean_reverting_range"

    # Stage 1: Structured SWOT
    strengths_en: list[str] = []
    strengths_ar: list[str] = []
    weaknesses_en: list[str] = []
    weaknesses_ar: list[str] = []
    threats_en: list[str] = []
    threats_ar: list[str] = []

    if regime == "strong_uptrend":
        strengths_en.append("Aligned EMA10/20/50 bullish structure")
        strengths_ar.append("توافق هيكل المتوسطات EMA10/20/50 صعودياً")
    elif regime == "strong_downtrend":
        strengths_en.append("Aligned EMA10/20/50 bearish momentum")
        strengths_ar.append("توافق زخم المتوسطات EMA10/20/50 هبوطياً")
    else:
        weaknesses_en.append("Sideways EMA structure limits directional edge")
        weaknesses_ar.append("تذبذب عرضي للمتوسطات يقلل وضوح الاتجاه")

    if macd_hist is not None:
        if macd_hist > Decimal("0"):
            strengths_en.append("Positive MACD momentum slope")
            strengths_ar.append("ميل زخم MACD إيجابي")
        elif macd_hist < Decimal("0"):
            weaknesses_en.append("Negative MACD momentum slope")
            weaknesses_ar.append("ميل زخم MACD سلبي")

    if abs(gap_ema50_pct) >= stretch_limit:
        threats_en.append(f"Price stretched {format(gap_ema50_pct, 'f')}% from its recent average (may cool down)")
        threats_ar.append(f"ابتعد السعر {format(gap_ema50_pct, 'f')}% عن متوسطه الأخير (قد يهدأ قليلاً)")

    if funding_rate_pct is not None and is_crypto:
        if funding_rate_pct >= Decimal("0.045"):
            threats_en.append("Crowded leveraged longs (high funding flush risk)")
            threats_ar.append("ازدحام مراكز الشراء بالرافعة (خطر تصفية هابطة)")
        elif funding_rate_pct <= Decimal("-0.015"):
            strengths_en.append("Negative funding favors short-squeeze fuel")
            strengths_ar.append("تمويل سلبي يعزز فرص ارتداد صاعد")

    if dxy_change_pct is not None and asset in ("XAU", "XAG", "EUR", "GBP"):
        if dxy_change_pct >= Decimal("0.30"):
            threats_en.append(f"Rising DXY (+{format(dxy_change_pct, 'f')}%) pressuring non-USD assets")
            threats_ar.append(f"صعود الدولار DXY (+{format(dxy_change_pct, 'f')}%) يضغط على الأصل")
        elif dxy_change_pct <= Decimal("-0.30"):
            strengths_en.append(f"Weakening DXY ({format(dxy_change_pct, 'f')}%) tailwind")
            strengths_ar.append(f"تراجع الدولار DXY ({format(dxy_change_pct, 'f')}%) يدعم الصعود")

    if is_high_vol:
        threats_en.append(f"Elevated volatility ({format(volatility_pct, 'f')}% daily avg)")
        threats_ar.append(f"تقلب مرتفع ({format(volatility_pct, 'f')}% متوسط يومي)")

    if confirming_factors < 2:
        weaknesses_en.append("Single-factor signal — awaiting 2-factor confluence")
        weaknesses_ar.append("إشارة بعامل واحد فقط — بانتظار توافق عاملين")

    # Stage 2: Gap & ATR-Anchored Reference Levels (Target & Invalidation)
    vol_unit = volatility_pct if (volatility_pct is not None and volatility_pct > Decimal("0.15")) else (Decimal("1.50") if is_crypto else Decimal("0.45"))
    with localcontext() as ctx:
        ctx.prec = 28
        step_target = latest * (vol_unit * Decimal("1.6") / Decimal("100"))
        step_inval = latest * (vol_unit * Decimal("1.1") / Decimal("100"))
        prec_q = QUANT_2DP if latest >= Decimal("100") else QUANT_4DP
        if raw_score >= effective_abstention and confirming_factors >= 2:
            target_level = (latest + step_target).quantize(prec_q, rounding=ROUND_HALF_UP)
            invalidation_level = (latest - step_inval).quantize(prec_q, rounding=ROUND_HALF_UP)
        elif raw_score <= -effective_abstention and confirming_factors >= 2:
            target_level = max(Decimal("0.0001"), (latest - step_target)).quantize(prec_q, rounding=ROUND_HALF_UP)
            invalidation_level = (latest + step_inval).quantize(prec_q, rounding=ROUND_HALF_UP)
        else:
            target_level = None
            invalidation_level = None

    return {
        "stage_1_regime": regime,
        "volatility_pct": format(volatility_pct, "f") if volatility_pct is not None else None,
        "swot": {
            "strength_en": strengths_en[0] if strengths_en else "Calm and steady market trend",
            "strength_ar": strengths_ar[0] if strengths_ar else "اتجاه هادئ ومتوازن في السوق",
            "weakness_en": weaknesses_en[0] if weaknesses_en else "No structural weakness flagged",
            "weakness_ar": weaknesses_ar[0] if weaknesses_ar else "لا توجد نقطة ضعف هيكلية بارزة",
            "threat_en": threats_en[0] if threats_en else "Standard macro headline risk",
            "threat_ar": threats_ar[0] if threats_ar else "مخاطر الأخبار الكلية الاعتيادية",
        },
        "stage_2_gap_ema50_pct": format(gap_ema50_pct, "f"),
        "target_level": format(target_level, "f") if target_level is not None else None,
        "invalidation_level": format(invalidation_level, "f") if invalidation_level is not None else None,
        "stage_3_confluence_count": confirming_factors,
        "stage_3_abstention_threshold": effective_abstention,
    }


def compute_stage4_per_asset_audit(graded_rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Stage 4 (هل حققنا ما نريد): Compute per-asset accuracy & strict directional precision."""
    per_asset: dict[str, dict[str, int]] = {
        a: {"exact_hits": 0, "directional_calls": 0, "directional_misses": 0, "neutral_calls": 0}
        for a in CANONICAL_BIAS_ASSETS
    }
    total_acc = Decimal("0")
    valid_rows = 0

    for row in graded_rows:
        acc_raw = row.get("accuracy_score")
        if acc_raw is not None:
            try:
                total_acc += Decimal(str(acc_raw))
                valid_rows += 1
            except Exception as exc:
                log.warning("backend.agents.strategic_planner.compute_stage4_per_asset_audit failed: %s", exc)

        biases = row.get("assets_bias_24h")
        realized = row.get("realized_changes_pct")
        if not isinstance(biases, dict) or not isinstance(realized, dict):
            continue

        for asset, pred in biases.items():
            sym = str(asset).strip().upper()
            if sym not in per_asset or sym not in realized:
                continue
            pred_dir = str(pred).strip().lower()
            try:
                pct = Decimal(str(realized[sym]))
            except Exception:
                continue

            if pred_dir == "neutral":
                per_asset[sym]["neutral_calls"] += 1
                continue

            per_asset[sym]["directional_calls"] += 1
            if (pred_dir == "bullish" and pct > Decimal("0.15")) or (
                pred_dir == "bearish" and pct < Decimal("-0.15")
            ):
                per_asset[sym]["exact_hits"] += 1
            elif (pred_dir == "bullish" and pct < Decimal("-0.15")) or (
                pred_dir == "bearish" and pct > Decimal("0.15")
            ):
                per_asset[sym]["directional_misses"] += 1

    asset_summary: dict[str, dict[str, Any]] = {}
    weak_assets: list[str] = []
    strong_assets: list[str] = []
    total_dir_calls = 0
    total_dir_hits = 0

    for sym, counts in per_asset.items():
        calls = counts["directional_calls"]
        hits = counts["exact_hits"]
        misses = counts["directional_misses"]
        total_dir_calls += calls
        total_dir_hits += hits
        if calls > 0:
            with localcontext() as ctx:
                ctx.prec = 28
                prec_pct = ((Decimal(hits) * Decimal("100")) / Decimal(calls)).quantize(
                    QUANT_2DP, rounding=ROUND_HALF_UP
                )
            asset_summary[sym] = {
                "directional_calls": calls,
                "exact_hits": hits,
                "directional_misses": misses,
                "precision_pct": format(prec_pct, "f"),
            }
            if calls >= 2 and prec_pct < Decimal("50.00"):
                weak_assets.append(sym)
            elif calls >= 2 and prec_pct >= Decimal("70.00"):
                strong_assets.append(sym)

    overall_acc = (
        (total_acc / Decimal(valid_rows)).quantize(QUANT_2DP, rounding=ROUND_HALF_UP)
        if valid_rows > 0
        else Decimal("0.00")
    )
    overall_precision = (
        ((Decimal(total_dir_hits) * Decimal("100")) / Decimal(total_dir_calls)).quantize(
            QUANT_2DP, rounding=ROUND_HALF_UP
        )
        if total_dir_calls > 0
        else overall_acc
    )

    return {
        "graded_rows": valid_rows,
        "overall_accuracy_pct": format(overall_acc, "f"),
        "directional_precision_pct": format(overall_precision, "f"),
        "per_asset": asset_summary,
        "weak_assets": weak_assets,
        "strong_assets": strong_assets,
    }


def compute_stage5_evolution_profile(
    audit: dict[str, Any],
    *,
    current_weights: dict[str, int],
    previous_abstention_band: int = DEFAULT_ABSTENTION_BAND,
) -> dict[str, Any]:
    """Stage 5 (التصحيح والتطوير): Closed-loop adaptive recalibration of band, weights & lessons."""
    overall_acc = Decimal(str(audit.get("overall_accuracy_pct", "0.00")))
    dir_prec = Decimal(str(audit.get("directional_precision_pct", "0.00")))
    graded_rows = int(audit.get("graded_rows", 0))
    weak_assets: list[str] = list(audit.get("weak_assets", []))
    strong_assets: list[str] = list(audit.get("strong_assets", []))

    next_band = previous_abstention_band
    next_weights = dict(current_weights)
    asset_penalties: dict[str, int] = {}

    if graded_rows > 0:
        # Tighter selective abstention whenever precision dips; slight relaxation only on proven high accuracy
        if dir_prec < Decimal("52.00") or overall_acc < Decimal("55.00"):
            next_band = min(MAX_ABSTENTION_BAND, previous_abstention_band + 4)
            for crowd_key in ("agent_1_social_pulse", "agent_2_search_trends", "agent_3_telegram_scanner"):
                next_weights[crowd_key] = max(10, int(next_weights.get(crowd_key, 20)) - 4)
            for hard_key in ("agent_4_macro_life_filter", "agent_5_crypto_solvency", "agent_8_quant_macro"):
                next_weights[hard_key] = min(100, int(next_weights.get(hard_key, 90)) + 2)
        elif dir_prec >= Decimal("72.00") and overall_acc >= Decimal("75.00"):
            next_band = max(MIN_ABSTENTION_BAND, previous_abstention_band - 2)
            for hard_key in ("agent_4_macro_life_filter", "agent_5_crypto_solvency", "agent_8_quant_macro"):
                next_weights[hard_key] = min(100, int(next_weights.get(hard_key, 90)) + 2)

        for sym in weak_assets:
            asset_penalties[sym] = 10
    else:
        # Quiet 24h window: prevent permanent self-silencing spiral at MAX_ABSTENTION_BAND
        if previous_abstention_band > DEFAULT_ABSTENTION_BAND:
            next_band = max(DEFAULT_ABSTENTION_BAND, previous_abstention_band - 3)
        for crowd_key in ("agent_1_social_pulse", "agent_2_search_trends", "agent_3_telegram_scanner"):
            cur_w = int(next_weights.get(crowd_key, 20))
            if cur_w < 20:
                next_weights[crowd_key] = min(20, cur_w + 2)

    weak_str = ", ".join(weak_assets) if weak_assets else "none"
    strong_str = ", ".join(strong_assets) if strong_assets else "none"

    if graded_rows > 0:
        lesson_en = (
            f"Stage 4/5 Audit: 24h accuracy {format(overall_acc, 'f')}% (directional precision {format(dir_prec, 'f')}%). "
            f"Strong assets: [{strong_str}]. Weak assets penalized (+10 confluence bar): [{weak_str}]. "
            f"Adaptive abstention band calibrated to +/-{next_band} — require 2-factor confluence before calling bias."
        )
        lesson_ar = (
            f"مراجعة المرحلتين 4 و5: دقة 24 ساعة {format(overall_acc, 'f')}% (دقة الاتجاه الصريح {format(dir_prec, 'f')}%). "
            f"الأصول الأقوى: [{strong_str}]، والأصول الأضعف تحت تشديد المعايير (+10): [{weak_str}]. "
            f"تمت معايرة نطاق الحياد التكيفي إلى +/-{next_band} مع اشتراط توافق عاملين قبل إصدار أي اتجاه."
        )
    else:
        lesson_en = (
            f"Stage 4/5 Audit: 0 predictions matured in 24h window — holding adaptive abstention at +/-{next_band} "
            f"and enforcing 5-stage SWOT + 2-factor confluence discipline."
        )
        lesson_ar = (
            f"مراجعة المرحلتين 4 و5: لم تصل توقعات لنافذة 24 ساعة اليوم — الإبقاء على نطاق الحياد +/-{next_band} "
            f"والالتزام الصارم بتحليل SWOT الخماسي وتوافق عاملين."
        )

    return {
        "updated_at": utc_now_iso(),
        "abstention_band": next_band,
        "trust_weights": next_weights,
        "asset_penalties": asset_penalties,
        "weak_assets": weak_assets,
        "strong_assets": strong_assets,
        "overall_accuracy_pct": format(overall_acc, "f"),
        "directional_precision_pct": format(dir_prec, "f"),
        "lesson_en": lesson_en,
        "lesson_ar": lesson_ar,
    }


def _default_evolution_profile() -> dict[str, Any]:
    return {
        "abstention_band": DEFAULT_ABSTENTION_BAND,
        "asset_penalties": {},
        "weak_assets": [],
        "strong_assets": [],
        "overall_accuracy_pct": None,
        "directional_precision_pct": None,
        "factor_weights": dict(DEFAULT_FACTOR_WEIGHTS),
        "category_factor_weights": default_category_factor_weights(),
        "forecast_stats": {
            "vip_hits": 0,
            "vip_misses": 0,
            "shadow_hits": 0,
            "shadow_misses": 0,
            "short_term_hits": 0,
            "short_term_misses": 0,
            "long_term_hits": 0,
            "long_term_misses": 0,
            "expired_flat": 0,
        },
    }


def _sanitize_evolution_profile(parsed: Any) -> dict[str, Any]:
    """Validate and bound a loaded Stage-5 evolution profile dictionary safely."""
    defaults = _default_evolution_profile()
    if not isinstance(parsed, dict):
        return defaults
    try:
        band = int(parsed.get("abstention_band", DEFAULT_ABSTENTION_BAND))
        defaults["abstention_band"] = max(MIN_ABSTENTION_BAND, min(MAX_ABSTENTION_BAND, band))
    except Exception as exc:
        log.warning("backend.agents.strategic_planner._sanitize_evolution_profile failed: %s", exc)
    if isinstance(parsed.get("asset_penalties"), dict):
        penalties: dict[str, int] = {}
        for k, v in parsed["asset_penalties"].items():
            try:
                penalties[str(k).upper()] = max(0, min(20, int(v)))
            except Exception:
                continue
        defaults["asset_penalties"] = penalties
    if isinstance(parsed.get("weak_assets"), list):
        defaults["weak_assets"] = [str(x).upper() for x in parsed["weak_assets"]]
    if isinstance(parsed.get("strong_assets"), list):
        defaults["strong_assets"] = [str(x).upper() for x in parsed["strong_assets"]]
    if isinstance(parsed.get("factor_weights"), dict):
        merged_fw = dict(DEFAULT_FACTOR_WEIGHTS)
        for fk, fv in parsed["factor_weights"].items():
            if fk in merged_fw:
                try:
                    merged_fw[fk] = max(MIN_FACTOR_WEIGHT, min(MAX_FACTOR_WEIGHT, int(fv)))
                except Exception:
                    continue
        defaults["factor_weights"] = merged_fw
    if isinstance(parsed.get("category_factor_weights"), dict):
        merged_cfw = default_category_factor_weights()
        for cat in ASSET_WEIGHT_CATEGORIES:
            raw_cat = parsed["category_factor_weights"].get(cat)
            if isinstance(raw_cat, dict):
                for fk, fv in raw_cat.items():
                    if fk in merged_cfw[cat]:
                        try:
                            merged_cfw[cat][fk] = max(MIN_FACTOR_WEIGHT, min(MAX_FACTOR_WEIGHT, int(fv)))
                        except Exception:
                            continue
        defaults["category_factor_weights"] = merged_cfw
    elif isinstance(parsed.get("factor_weights"), dict):
        # Legacy Redis profile without per-category map: seed safely clamped to learned bounds
        seeded_cfw = default_category_factor_weights()
        for cat in ASSET_WEIGHT_CATEGORIES:
            for fk, fv in defaults["factor_weights"].items():
                seeded_cfw[cat][fk] = max(LEARNED_MIN_FACTOR_WEIGHT, min(LEARNED_MAX_FACTOR_WEIGHT, int(fv)))
        defaults["category_factor_weights"] = seeded_cfw
    if isinstance(parsed.get("forecast_stats"), dict):
        stats_clean: dict[str, int] = dict(defaults["forecast_stats"])
        for sk in stats_clean:
            try:
                stats_clean[sk] = max(0, int(parsed["forecast_stats"].get(sk, 0)))
            except Exception:
                continue
        defaults["forecast_stats"] = stats_clean
    defaults["overall_accuracy_pct"] = parsed.get("overall_accuracy_pct")
    defaults["directional_precision_pct"] = parsed.get("directional_precision_pct")
    if parsed.get("updated_at"):
        defaults["updated_at"] = str(parsed["updated_at"])
    return defaults


def save_local_evolution_profile(
    profile: dict[str, Any],
    path: Path = LOCAL_EVOLUTION_STATE_PATH,
) -> None:
    """Persist latest Stage-5 evolution state locally in UTF-8 JSON."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def load_local_evolution_profile(
    path: Path = LOCAL_EVOLUTION_STATE_PATH,
) -> dict[str, Any]:
    """Load persisted Stage-5 evolution state from local JSON (safe defaults when uninitialized)."""
    if not path.exists():
        return _default_evolution_profile()
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        return _sanitize_evolution_profile(parsed)
    except Exception:
        return _default_evolution_profile()


async def save_evolution_profile(
    profile: dict[str, Any],
    settings: Settings | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    local_path: Path = LOCAL_EVOLUTION_STATE_PATH,
) -> bool:
    """Persist Stage-5 evolution profile to local JSON AND Upstash Redis (survives ephemeral CI runners)."""
    save_local_evolution_profile(profile, path=local_path)
    cfg = settings or Settings.load()
    if not cfg.has_live_upstash:
        return False

    owns_client = client is None
    http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
    try:
        endpoint = cfg.upstash_redis_rest_url.rstrip("/")
        resp = await http_client.post(
            endpoint,
            headers={
                "Authorization": f"Bearer {cfg.upstash_redis_rest_token}",
                "Content-Type": "application/json",
            },
            content=json.dumps(
                ["SET", EVOLUTION_PROFILE_REDIS_KEY, json.dumps(profile, ensure_ascii=False)],
                ensure_ascii=False,
            ).encode("utf-8"),
        )
        resp.raise_for_status()
        return True
    except Exception:
        return False
    finally:
        if owns_client:
            await http_client.aclose()


async def load_evolution_profile(
    settings: Settings | None = None,
    *,
    client: httpx.AsyncClient | None = None,
    local_path: Path = LOCAL_EVOLUTION_STATE_PATH,
) -> dict[str, Any]:
    """Load Stage-5 evolution profile from Upstash Redis first, falling back to local JSON safely."""
    cfg = settings or Settings.load()
    if cfg.has_live_upstash:
        owns_client = client is None
        http_client = client or httpx.AsyncClient(timeout=httpx.Timeout(8))
        try:
            endpoint = cfg.upstash_redis_rest_url.rstrip("/")
            resp = await http_client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {cfg.upstash_redis_rest_token}",
                    "Content-Type": "application/json",
                },
                content=json.dumps(["GET", EVOLUTION_PROFILE_REDIS_KEY], ensure_ascii=False).encode(
                    "utf-8"
                ),
            )
            if resp.status_code == 200:
                raw_val = json.loads(resp.text).get("result")
                if raw_val:
                    loaded = json.loads(str(raw_val))
                    if isinstance(loaded, dict):
                        return _sanitize_evolution_profile(loaded)
        except Exception as exc:
            log.warning("backend.agents.strategic_planner.load_evolution_profile failed: %s", exc)
        finally:
            if owns_client:
                await http_client.aclose()
    return load_local_evolution_profile(path=local_path)


def build_swarm_5stage_strategic_briefing(
    reports: list[AgentReport],
    *,
    evolution_profile: dict[str, Any] | None = None,
    retail_trap_hint: bool = False,
) -> dict[str, Any]:
    """Build compact 5-Stage Strategic Briefing injected into Agent 6 (Master Strategist)."""
    evo = evolution_profile or load_local_evolution_profile()
    by_id = {r.agent_id: r for r in reports if r.healthy}
    hard_reports = [r for r in reports if r.healthy and r.tier == "hard_truth"]
    crowd_reports = [r for r in reports if r.healthy and r.tier == "crowd_chatter"]
    all_flags = sorted({f for r in hard_reports for f in r.flags})

    # Stage 1 (Where Are We Now? — Situational Scan & SWOT)
    strengths: list[str] = []
    weaknesses: list[str] = []
    threats: list[str] = []

    if "STABLECOIN_INFLOW" in all_flags:
        strengths.append("Net USDT/USDC institutional liquidity expansion")
    if "TVL_DRAIN" in all_flags or "STABLECOIN_DEPEG" in all_flags:
        threats.append("Active crypto solvency or stablecoin peg stress")
    if "ENERGY_SHIPPING_PRESSURE" in all_flags:
        threats.append("Energy/shipping supply shock fueling inflation hedging")
    if retail_trap_hint:
        threats.append("Crowd euphoria diverging against hard liquidity outflows (RETAIL_TRAP)")
    if len(hard_reports) < 2:
        weaknesses.append("Limited hard-truth collector confirmation — keep conviction conservative")
    if not strengths:
        strengths.append(f"{len(hard_reports)} hard-truth collectors online and cross-verified")

    # Stage 2 (Where Do We Want to Go? — Baseline & Gap)
    quant_report = by_id.get("agent_8_quant_macro")
    quant_biases: dict[str, str] = {}
    if quant_report and quant_report.metrics.get("quant_biases_json"):
        try:
            raw_b = json.loads(quant_report.metrics["quant_biases_json"])
            if isinstance(raw_b, dict):
                quant_biases = {str(k).upper(): str(v).lower() for k, v in raw_b.items()}
        except Exception:
            quant_biases = {}

    active_directional = [f"{k}:{v}" for k, v in quant_biases.items() if v in ("bullish", "bearish")]

    return {
        "methodology": "5_stage_strategic_planning_v2",
        "stage_1_where_are_we_now": {
            "hard_truth_active": [r.agent_id for r in hard_reports],
            "crowd_chatter_active": [r.agent_id for r in crowd_reports],
            "active_flags": all_flags,
            "swot": {
                "strengths": strengths,
                "weaknesses": weaknesses or ["None"],
                "threats": threats or ["Standard macro volatility"],
            },
        },
        "stage_2_where_we_want_to_go": {
            "quant_directional_candidates": active_directional or ["neutral_consolidation"],
            "goal": "Emit directional bias ONLY where multi-factor numerical & macro gap favors clear edge",
        },
        "stage_3_how_we_get_there": {
            "confluence_policy": "Minimum 2 independent confirming factors required; hard truth overrides crowd 3:1",
            "adaptive_abstention_band": int(evo.get("abstention_band", DEFAULT_ABSTENTION_BAND)),
        },
        "stage_4_outcome_audit": {
            "overall_accuracy_pct": evo.get("overall_accuracy_pct"),
            "directional_precision_pct": evo.get("directional_precision_pct"),
            "strong_assets": evo.get("strong_assets", []),
            "weak_assets": evo.get("weak_assets", []),
        },
        "stage_5_correction_and_evolution": {
            "penalized_assets_extra_caution": evo.get("asset_penalties", {}),
            "learned_factor_weights": evo.get("factor_weights", dict(DEFAULT_FACTOR_WEIGHTS)),
            "forecast_training_stats": evo.get("forecast_stats", {}),
            "directive": (
                f"Apply extra skepticism and prefer neutral on weak assets {evo.get('weak_assets', [])} unless hard confluence is overwhelming."
                if evo.get("weak_assets")
                else "Maintain strict 2-factor confluence and anti-chasing discipline."
            ),
        },
    }
