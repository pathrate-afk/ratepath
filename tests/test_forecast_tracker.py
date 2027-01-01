"""Tests for High-Conviction VIP Forecasts, Reply-on-Hit Confirmation, Shadow Trainer & Factor Learning."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from backend.agents.contracts import AgentReport, OrchestratorDecision, StrategistBrief
from backend.agents.forecast_tracker import (
    ELIGIBLE_FORECAST_PAIRS,
    FORECAST_ASSET_SPECS,
    ForecastLedgerStore,
    build_vip_forecast_payload,
    check_and_confirm_active_forecasts,
    diagnose_and_reinforce_forecast,
    extract_extended_price_map,
    process_swarm_forecasts,
    select_forecast_candidates,
)
from backend.agents.quant_macro_signals import score_asset_quant_signal
from backend.agents.strategic_planner import (
    DEFAULT_FACTOR_WEIGHTS,
    EVOLUTION_PROFILE_REDIS_KEY,
    load_evolution_profile,
)
from backend.config import Settings


def _make_settings(*, live_tg: bool = True, live_redis: bool = True) -> Settings:
    return Settings(
        gemini_api_key="placeholder",
        groq_api_key="placeholder",
        openrouter_api_key="placeholder",
        supabase_url="placeholder",
        supabase_key="placeholder",
        upstash_redis_rest_url="https://mock-upstash.example.com" if live_redis else "placeholder",
        upstash_redis_rest_token="mock_token" if live_redis else "placeholder",
        telegram_bot_token="123456:MOCK_BOT_TOKEN" if live_tg else "placeholder",
        telegram_public_channel="placeholder",
        telegram_vip_channel="placeholder",
        telegram_public_channel_en="-100111111",
        telegram_public_channel_ar="-100222222",
        telegram_vip_channel_en="-100333333",
        telegram_vip_channel_ar="-100444444",
        admin_chat_id="-100999999",
    )


def _sample_decision(
    *,
    conviction: int = 84,
    auditor_ok: bool = True,
    retail_trap: bool = False,
    corrupt_price: bool = False,
    biases: dict[str, str] | None = None,
) -> OrchestratorDecision:
    brief = StrategistBrief(
        event_en="Institutional demand drives Gold and major crypto rotation",
        event_ar="طلب مؤسسي يقود تحرك الذهب وأبرز العملات الرقمية",
        money_flow_en="Liquidity rotating into precious metals and high-beta leaders.",
        money_flow_ar="تحوّل السيولة نحو المعادن الثمينة وأبرز العملات الرقمية.",
        verdict_en="Multi-factor confirmation supports directional follow-through.",
        verdict_ar="توافق عدة مؤشرات يدعم استمرارية الزخم الحالي بحذر.",
        matched_twin_key="hist-1973-oil-embargo-stagflation",
        stage="stage_2_hard_asset_rotation",
        priced_in_active=False,
        assets_bias_24h=biases
        or {
            "USD": "bearish",
            "EUR": "bullish",
            "GBP": "neutral",
            "XAU": "bullish",
            "BTC": "bullish",
            "ETH": "neutral",
            "SOL": "bullish",
        },
        raw_conviction=conviction,
        provider_used="deterministic_swarm",
    )
    return OrchestratorDecision(
        publish_allowed=True,
        auditor_approved=auditor_ok,
        conviction_score=conviction,
        retail_trap_flagged=retail_trap,
        corrupt_price_rejected=corrupt_price,
        content_hash="abcdef1234567890",
        brief=brief,
        agent_reports=[],
    )


def _sample_reports_with_extended_quant() -> list[AgentReport]:
    extended_quant = {
        "XAU": {
            "bias": "bullish",
            "score": 68,
            "confidence": 78,
            "latest_price": "3600.00",
            "confirming_factors": 3,
            "effective_band": 35,
            "factor_votes": {
                "ema_trend": 1,
                "rsi_momentum": 1,
                "macd_slope": 1,
                "derivatives_funding": 0,
                "macro_dxy_yield": 1,
                "stablecoin_flow": 0,
            },
            "regime": "strong_uptrend",
            "target_level": "3655.00",
            "invalidation_level": "3565.00",
            "volatility_pct": "0.75",
        },
        "XAG": {
            "bias": "bullish",
            "score": 62,
            "confidence": 75,
            "latest_price": "43.50",
            "confirming_factors": 3,
            "effective_band": 35,
            "factor_votes": {
                "ema_trend": 1,
                "rsi_momentum": 1,
                "macd_slope": 1,
                "derivatives_funding": 0,
                "macro_dxy_yield": 1,
                "stablecoin_flow": 0,
            },
            "regime": "strong_uptrend",
            "target_level": "44.60",
            "invalidation_level": "42.80",
            "volatility_pct": "1.10",
        },
        "XRP": {
            "bias": "bullish",
            "score": 40,  # Below VIP bar (52), qualifies for HIDDEN SHADOW training!
            "confidence": 63,
            "latest_price": "2.4500",
            "confirming_factors": 2,
            "effective_band": 35,
            "factor_votes": {
                "ema_trend": 1,
                "rsi_momentum": 1,
                "macd_slope": 0,
                "derivatives_funding": 0,
                "macro_dxy_yield": 0,
                "stablecoin_flow": 0,
            },
            "regime": "strong_uptrend",
            "target_level": "2.6000",
            "invalidation_level": "2.3500",
            "volatility_pct": "2.80",
        },
    }
    return [
        AgentReport(
            agent_id="agent_4_macro_life_filter",
            tier="hard_truth",
            healthy=True,
            signal_direction="risk_off",
            confidence=85,
            headline="Oil shipping stress lifts safe-haven demand",
            flags=["ENERGY_SHIPPING_PRESSURE"],
        ),
        AgentReport(
            agent_id="agent_5_crypto_solvency",
            tier="hard_truth",
            healthy=True,
            signal_direction="bullish",
            confidence=82,
            headline="Stablecoin inflows expanding",
            flags=["STABLECOIN_INFLOW"],
            metrics={"stablecoin_net_flow_24h_m": "310.00"},
        ),
        AgentReport(
            agent_id="agent_8_quant_macro",
            tier="hard_truth",
            healthy=True,
            signal_direction="bullish",
            confidence=82,
            headline="Quant Ensemble (11/11 assets): XAU:bullish(+68), XAG:bullish(+62)",
            metrics={
                "extended_quant_json": json.dumps(extended_quant, ensure_ascii=False),
                "dxy_24h_pct": "-0.45",
                "us10y_24h_pct": "-1.25",
                "btc_funding_8h_pct": "0.0080",
            },
            flags=["QUANT_ENSEMBLE_ACTIVE"],
        ),
    ]


def test_vip_only_forecast_disclaimer_shadow_separation_and_reply_on_hit(tmp_path: Path) -> None:
    """Verify VIP-only forecast dispatch, hidden shadow recording, direct reply_to_message_id on hit & zero duplicates."""
    redis_kv: dict[str, str] = {}
    sent_tg_payloads: list[dict[str, Any]] = []
    next_msg_id = {"val": 500}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "mock-upstash.example.com" in url:
            cmd = json.loads(request.content.decode("utf-8"))
            op = cmd[0].upper()
            if op == "GET":
                return httpx.Response(200, json={"result": redis_kv.get(cmd[1])})
            if op == "SET":
                is_nx = "NX" in [str(x).upper() for x in cmd[3:]]
                if is_nx and cmd[1] in redis_kv:
                    return httpx.Response(200, json={"result": None})
                redis_kv[cmd[1]] = cmd[2]
                return httpx.Response(200, json={"result": "OK"})
            return httpx.Response(400, json={"error": "unsupported"})

        if "api.telegram.org" in url and "/sendMessage" in url:
            body = json.loads(request.content.decode("utf-8"))
            sent_tg_payloads.append(body)
            next_msg_id["val"] += 1
            return httpx.Response(
                200,
                json={"ok": True, "result": {"message_id": next_msg_id["val"]}},
            )

        return httpx.Response(404, text="not mocked")

    cfg = _make_settings(live_tg=True, live_redis=True)
    ledger = ForecastLedgerStore(
        settings=cfg,
        local_ledger_path=tmp_path / "forecasts.tmp.json",
        local_cooldown_path=tmp_path / "cooldowns.tmp.json",
    )
    reports = _sample_reports_with_extended_quant()
    decision = _sample_decision()

    live_feed_t0 = {
        "gold": {"prices": {"XAU_OZ": "3600.00"}},
        "fiat": {
            "rates": {
                "EUR": {"usd_per_unit": "1.0850"},
                "GBP": {"usd_per_unit": "1.2700"},
            }
        },
        "crypto": {
            "assets": {
                "BTC": {"spot_price": "92000.00"},
                "ETH": {"spot_price": "3200.00"},
                "SOL": {"spot_price": "190.00"},
            }
        },
    }
    catalog_t0 = {
        "metals": {"XAG_OZ": {"price_usd": "43.50"}},
        "crypto": [
            {"symbol": "XRP", "price_usd": "2.4500"},
            {"symbol": "BNB", "price_usd": "640.00"},
            {"symbol": "DOGE", "price_usd": "0.3200"},
        ],
    }

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        evo_tmp = tmp_path / "evo_state.tmp.json"
        async with httpx.AsyncClient(transport=transport) as client:
            res = await process_swarm_forecasts(
                reports,
                decision,
                live_feed=live_feed_t0,
                catalog_feed=catalog_t0,
                settings=cfg,
                ledger=ledger,
                client=client,
                dry_run=False,
                local_evo_path=evo_tmp,
                eligible_pairs={("XAU", "short_term_scalp"), ("XAG", "short_term_scalp")},
            )
            # XAU & XAG are high-conviction VIP; XRP is logged silently as shadow!
            assert res["vip_published"] == 2
            assert res["shadow_recorded"] == 1

            # Ensure ZERO messages went to public channels (-100111111, -100222222) and ZERO for shadow XRP
            chat_ids_sent = {p["chat_id"] for p in sent_tg_payloads}
            assert chat_ids_sent == {"-100444444", "-100333333"}
            assert len(sent_tg_payloads) == 4  # XAU (AR+EN) + XAG (AR+EN)
            assert all("XRP" not in p["text"] for p in sent_tg_payloads)

            # Verify Arabic & English disclaimers ("والله أعلم" / "God knows best")
            ar_posts = [p["text"] for p in sent_tg_payloads if p["chat_id"] == "-100444444"]
            en_posts = [p["text"] for p in sent_tg_payloads if p["chat_id"] == "-100333333"]
            assert all("والله أعلم" in txt and "ليس استشارة" in txt for txt in ar_posts)
            assert all("God knows best" in txt and "not exact financial" in txt for txt in en_posts)

            # Verify exact Telegram message_ids were captured for reply-on-hit
            saved = await ledger.load_forecasts(client=client)
            xau_rec = next(r for r in saved if r["asset"] == "XAU")
            xrp_rec = next(r for r in saved if r["asset"] == "XRP")
            assert xau_rec["mode"] == "vip_published" and xau_rec["is_shadow"] is False
            assert xau_rec["vip_message_ids"]["vip_ar"] > 500
            assert xau_rec["vip_message_ids"]["vip_en"] > 500
            assert xrp_rec["mode"] == "shadow" and xrp_rec["is_shadow"] is True
            assert xrp_rec["vip_message_ids"] == {}

            # Simulate Gold rising +1.50% ($3600 -> $3654) AND Shadow XRP rising +4.08% ($2.45 -> $2.55)
            live_feed_t1 = {
                **live_feed_t0,
                "gold": {"prices": {"XAU_OZ": "3654.00"}},
            }
            catalog_t1 = {
                "metals": {"XAG_OZ": {"price_usd": "43.60"}},  # Not yet at +1.40% hit
                "crypto": [{"symbol": "XRP", "price_usd": "2.5500"}],
            }

            sent_before_reply = len(sent_tg_payloads)
            confirm = await check_and_confirm_active_forecasts(
                live_feed_t1,
                catalog_t1,
                settings=cfg,
                ledger=ledger,
                client=client,
                now_utc=datetime.now(timezone.utc) + timedelta(hours=3),
                local_evo_path=evo_tmp,
            )
            assert confirm["hits"] == 2  # XAU VIP hit + XRP shadow hit
            assert confirm["vip_replies_sent"] == 2  # Reply in vip_ar + vip_en ONLY for XAU (ZERO for shadow XRP!)

            replies = sent_tg_payloads[sent_before_reply:]
            assert len(replies) == 2
            ar_reply = next(p for p in replies if p["chat_id"] == "-100444444")
            en_reply = next(p for p in replies if p["chat_id"] == "-100333333")
            assert ar_reply["reply_to_message_id"] == xau_rec["vip_message_ids"]["vip_ar"]
            assert en_reply["reply_to_message_id"] == xau_rec["vip_message_ids"]["vip_en"]
            assert "تأكيد نجاح التوقّع السابق" in ar_reply["text"]
            assert "+1.50%" in ar_reply["text"]
            assert "Forecast Confirmed" in en_reply["text"]

            # Verify winning factor weights were reinforced in Upstash Redis evolution profile!
            assert EVOLUTION_PROFILE_REDIS_KEY in redis_kv
            evo = await load_evolution_profile(settings=cfg, client=client, local_path=evo_tmp)
            assert evo["factor_weights"]["ema_trend"] > DEFAULT_FACTOR_WEIGHTS["ema_trend"]
            assert evo["factor_weights"]["rsi_momentum"] > DEFAULT_FACTOR_WEIGHTS["rsi_momentum"]
            assert evo["forecast_stats"]["vip_hits"] == 1
            assert evo["forecast_stats"]["shadow_hits"] == 1

            # Running a second check must NOT send duplicate replies!
            second_confirm = await check_and_confirm_active_forecasts(
                live_feed_t1,
                catalog_t1,
                settings=cfg,
                ledger=ledger,
                client=client,
                now_utc=datetime.now(timezone.utc) + timedelta(hours=4),
                local_evo_path=evo_tmp,
            )
            assert second_confirm["vip_replies_sent"] == 0

    asyncio.run(_run())


def test_miss_root_cause_diagnosis_and_factor_weight_rebalancing() -> None:
    """Verify on MISS: diagnoses WHAT CHANGED, penalizes wrong factors, rewards dissenting factor, and alters Agent 8 score."""
    failed_record = {
        "id": "shadow-fail-1",
        "asset": "BTC",
        "category": "crypto",
        "mode": "shadow",
        "direction": "bullish",
        "entry_price": "92000.00",
        "volatility_pct": "4.20",
        "factor_votes": {
            "ema_trend": 1,
            "rsi_momentum": 1,
            "macd_slope": 0,
            "derivatives_funding": -1,  # Dissented! Warned of crowded longs
            "macro_dxy_yield": 0,
            "stablecoin_flow": -1,
        },
        "entry_macro": {
            "dxy_24h_pct": "-0.10",
            "us10y_24h_pct": "0.20",
            "btc_funding_8h_pct": "0.0500",
            "macro_direction": "neutral",
        },
    }
    current_macro = {
        "dxy_24h_pct": "0.75",        # +0.85 DXY reversal!
        "us10y_24h_pct": "2.40",      # +2.20 yield shock!
        "btc_funding_8h_pct": "0.0050",  # Funding flush!
        "macro_direction": "risk_off",   # Macro shock override!
    }

    diag = diagnose_and_reinforce_forecast(
        failed_record,
        outcome="miss",
        move_pct=Decimal("-4.10"),
        current_macro=current_macro,
        factor_weights=dict(DEFAULT_FACTOR_WEIGHTS),
    )

    # Must identify the exact market shifts that flipped the result
    assert "dxy_reversal" in diag["root_causes"]
    assert "yield_shock" in diag["root_causes"]
    assert "derivatives_funding_flush" in diag["root_causes"]
    assert "macro_news_override" in diag["root_causes"]
    assert "high_volatility_whipsaw" in diag["root_causes"]

    # Must penalize wrong bullish factors and reward dissenting bearish warnings!
    new_fw = diag["updated_factor_weights"]
    assert new_fw["ema_trend"] < 100
    assert new_fw["rsi_momentum"] < 100
    assert new_fw["derivatives_funding"] > 100
    assert new_fw["stablecoin_flow"] > 100
    assert "ما الذي تغيّر" in diag["lesson_ar"]
    assert "what changed" in diag["lesson_en"]

    # Verify learned factor weights actually impact Agent 8 quant scoring in pure Decimal
    uptrend = [Decimal("100") + Decimal(i) * Decimal("1") for i in range(55)]
    base_score = score_asset_quant_signal(
        asset="XRP", closes=uptrend, factor_weights=dict(DEFAULT_FACTOR_WEIGHTS)
    )["score"]
    boosted_fw = {**DEFAULT_FACTOR_WEIGHTS, "ema_trend": 140, "rsi_momentum": 135}
    boosted_score = score_asset_quant_signal(
        asset="XRP", closes=uptrend, factor_weights=boosted_fw
    )["score"]
    assert boosted_score > base_score


def test_extended_11_assets_price_map_and_retail_trap_blocks_vip_crypto() -> None:
    """Verify all 11 most-traded assets resolve cleanly as pure Decimal and RETAIL_TRAP blocks bullish crypto VIP calls."""
    assert set(FORECAST_ASSET_SPECS.keys()) == {
        "XAU", "XAG", "USD", "EUR", "GBP", "BTC", "ETH", "SOL", "XRP", "BNB", "DOGE"
    }
    prices = extract_extended_price_map(
        {
            "gold": {"prices": {"XAU_OZ": "3600.00"}},
            "fiat": {"rates": {"EUR": {"usd_per_unit": "1.0800"}, "GBP": {"usd_per_unit": "1.2650"}}},
            "crypto": {
                "assets": {
                    "BTC": {"spot_price": "91000.00"},
                    "ETH": {"spot_price": "3100.00"},
                    "SOL": {"spot_price": "185.00"},
                }
            },
        },
        {
            "metals": {"XAG_OZ": {"price_usd": "43.25"}},
            "crypto": [
                {"symbol": "XRP", "price_usd": "2.4200"},
                {"symbol": "BNB", "price_usd": "635.00"},
                {"symbol": "DOGE", "price_usd": "0.3150"},
            ],
        },
        quant_prices={"USD": "100.45"},
    )
    for sym in FORECAST_ASSET_SPECS:
        assert isinstance(prices[sym], Decimal) and prices[sym] > Decimal("0")

    # Under active RETAIL_TRAP, bullish crypto must NEVER qualify for VIP publication
    trap_decision = _sample_decision(retail_trap=True)
    ext = {
        "BTC": {
            "bias": "bullish",
            "score": 72,
            "confidence": 82,
            "latest_price": "91000.00",
            "confirming_factors": 3,
            "effective_band": 35,
            "factor_votes": {"ema_trend": 1, "rsi_momentum": 1, "macd_slope": 1},
        }
    }
    reports = [
        AgentReport(
            agent_id="agent_8_quant_macro",
            tier="hard_truth",
            healthy=True,
            signal_direction="bullish",
            confidence=82,
            headline="BTC strong",
            metrics={"extended_quant_json": json.dumps(ext, ensure_ascii=False)},
        )
    ]
    vip_cands, shadow_cands = select_forecast_candidates(reports, trap_decision, live_prices=prices)
    assert vip_cands == []
    assert len(shadow_cands) == 1  # Still records silently for training!


def test_dual_horizon_scalp_and_long_term_investment_with_approximate_eta(tmp_path: Path) -> None:
    """Verify Agent 8 & Forecast Tracker separate Fast Speculation vs Long-Term Investment with approximate ETAs & multi-day reply."""
    # Steady 60-day uptrend in Gold -> strong structural long-term investment + short-term momentum
    uptrend_gold = [Decimal("3200") + Decimal(i) * Decimal("7") for i in range(60)]
    q_res = score_asset_quant_signal(
        asset="XAU",
        closes=uptrend_gold,
        dxy_change_pct=Decimal("-0.55"),
        us10y_change_pct=Decimal("-1.25"),
    )
    assert q_res["short_term"] is not None
    assert q_res["long_term"] is not None
    st = q_res["short_term"]
    lt = q_res["long_term"]
    assert st["horizon"] == "short_term_scalp"
    assert lt["horizon"] == "long_term_invest"
    assert lt["bias"] == "bullish" and lt["score"] >= 60
    assert "ساعة" in st["eta_ar"] and "hours" in st["eta_en"]
    assert ("أيام" in lt["eta_ar"] or "يوماً" in lt["eta_ar"] or "أسابيع" in lt["eta_ar"])
    assert ("days" in lt["eta_en"] or "weeks" in lt["eta_en"])
    assert lt["maturity_hours"] >= 168 and lt["expiry_hours"] >= 336

    # Build VIP card for Long-Term Investment & verify ETA + counterpart fast-trading view + disclaimer
    lt_candidate = {
        "asset": "XAU",
        "category": "metal",
        "horizon": "long_term_invest",
        "direction": "bullish",
        "entry_price": "3613.00",
        "target_level": lt["target_level"],
        "invalidation_level": lt["invalidation_level"],
        "eta_ar": lt["eta_ar"],
        "eta_en": lt["eta_en"],
        "maturity_hours": lt["maturity_hours"],
        "expiry_hours": lt["expiry_hours"],
        "factor_votes": q_res["factor_votes"],
        "counterpart_outlook": {
            "horizon": "short_term_scalp",
            "bias": st["bias"],
            "eta_ar": st["eta_ar"],
            "eta_en": st["eta_en"],
        },
    }
    ar_card = build_vip_forecast_payload(lt_candidate, chat_id="-100444444", lang="ar")["text"]
    en_card = build_vip_forecast_payload(lt_candidate, chat_id="-100333333", lang="en")["text"]
    assert "استثمار طويل" in ar_card and "الوقت التقريبي" in ar_card and "المضاربة السريعة" in ar_card
    assert "والله أعلم" in ar_card
    assert "Long-Term Investment" in en_card and "Approximate Timeframe" in en_card and "God knows best" in en_card

    # Multi-day tracking test: a long-term Gold forecast must NOT expire at 72h, and must reply on day 6 when +2.50% hits!
    redis_kv: dict[str, str] = {}
    replies_sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "mock-upstash.example.com" in url:
            cmd = json.loads(request.content.decode("utf-8"))
            op = cmd[0].upper()
            if op == "GET":
                return httpx.Response(200, json={"result": redis_kv.get(cmd[1])})
            if op == "SET":
                redis_kv[cmd[1]] = cmd[2]
                return httpx.Response(200, json={"result": "OK"})
        if "api.telegram.org" in url and "/sendMessage" in url:
            replies_sent.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 901}})
        return httpx.Response(404)

    cfg = _make_settings(live_tg=True, live_redis=True)
    ledger = ForecastLedgerStore(
        settings=cfg,
        local_ledger_path=tmp_path / "lt_forecasts.tmp.json",
        local_cooldown_path=tmp_path / "lt_cooldowns.tmp.json",
    )
    evo_tmp = tmp_path / "lt_evo.tmp.json"
    t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

    async def _run() -> None:
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            await ledger.save_forecasts(
                [
                    {
                        "id": "lt-xau-1",
                        "mode": "vip_published",
                        "is_shadow": False,
                        "status": "active",
                        "created_at": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "confirmed_reply_sent": False,
                        "vip_message_ids": {"vip_ar": 888, "vip_en": 889},
                        **lt_candidate,
                    }
                ],
                client=client,
            )

            # Day 3 (72h): Gold only +1.10% (would trigger scalp +0.90%, MUST NOT close long-term +2.16% yet!)
            day3_res = await check_and_confirm_active_forecasts(
                {"gold": {"prices": {"XAU_OZ": "3652.74"}}},
                None,
                settings=cfg,
                ledger=ledger,
                client=client,
                now_utc=t0 + timedelta(days=3),
                local_evo_path=evo_tmp,
            )
            assert day3_res["hits"] == 0 and day3_res["expired"] == 0 and day3_res["vip_replies_sent"] == 0

            # Day 6 (144h): Gold rises +2.50% ($3613 -> $3703.33) -> Long-Term VIP Reply fires referencing msg 888/889!
            day6_res = await check_and_confirm_active_forecasts(
                {"gold": {"prices": {"XAU_OZ": "3703.33"}}},
                None,
                settings=cfg,
                ledger=ledger,
                client=client,
                now_utc=t0 + timedelta(days=6),
                local_evo_path=evo_tmp,
            )
            assert day6_res["hits"] == 1 and day6_res["vip_replies_sent"] == 2
            ar_rep = next(p for p in replies_sent if p["chat_id"] == "-100444444")
            assert ar_rep["reply_to_message_id"] == 888
            assert "استثمار طويل" in ar_rep["text"]
            assert "6 أيام" in ar_rep["text"]
            assert day6_res["forecast_stats"]["long_term_hits"] == 1

    asyncio.run(_run())

    # Verify live-anchored target/invalidation invariant: for bearish GBP, target < entry < invalidation ALWAYS
    gbp_ext = {
        "GBP": {
            "bias": "bearish",
            "score": -68,
            "confidence": 78,
            "latest_price": "1.3005",
            "confirming_factors": 3,
            "effective_band": 35,
            "factor_votes": {"ema_trend": -1, "rsi_momentum": -1, "macd_slope": -1},
            "volatility_pct": "0.55",
        }
    }
    gbp_rep = [
        AgentReport(
            agent_id="agent_8_quant_macro",
            tier="hard_truth",
            healthy=True,
            signal_direction="bearish",
            confidence=78,
            headline="GBP bearish",
            metrics={"extended_quant_json": json.dumps(gbp_ext, ensure_ascii=False)},
        )
    ]
    vip_gbp, _ = select_forecast_candidates(
        gbp_rep,
        _sample_decision(biases={"USD": "bullish", "EUR": "bearish", "GBP": "bearish", "XAU": "neutral", "BTC": "neutral", "ETH": "neutral", "SOL": "neutral"}),
        live_prices={"GBP": Decimal("1.3106")},
    )
    assert len(vip_gbp) == 1
    assert Decimal(vip_gbp[0]["target_level"]) < Decimal("1.3106") < Decimal(vip_gbp[0]["invalidation_level"])


def test_honest_level_based_grading_invalidation_first_target_first_and_expired_flat(
    tmp_path: Path,
) -> None:
    """Verify honest target/invalidation grading:
    (a) price drops past invalidation then rallies to target -> stays miss;
    (b) price reaches published target first -> hit (no early hit_pct shortcut);
    (c) neither touched within expiry -> expired_flat recorded to market_memory with accuracy_score 0.00;
    plus evaluator excludes neutral calls (no partial credit) and strategist-signals computes expectancy_pct.
    """
    import shutil
    import subprocess
    from backend.agents.forecast_tracker import evaluate_active_forecasts
    from backend.config import WORKSPACE_ROOT
    from backend.evaluator import MarketMemoryStore, grade_prediction_24h

    cfg = _make_settings(live_tg=False, live_redis=False)
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)

    def _base_record(rec_id: str) -> dict[str, Any]:
        return {
            "id": rec_id,
            "asset": "XAU",
            "category": "metal",
            "mode": "shadow",
            "is_shadow": True,
            "horizon": "short_term_scalp",
            "status": "active",
            "direction": "bullish",
            "entry_price": "3600.00",
            "target_level": "3680.00",        # +2.22% published target (above legacy 0.90% hit_pct!)
            "invalidation_level": "3570.00",  # -0.83% published invalidation
            "expiry_hours": 24,
            "created_at": t0.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "confirmed_reply_sent": False,
            "vip_message_ids": {},
            "factor_votes": {"ema_trend": 1, "rsi_momentum": 1},
        }

    async def _run() -> None:
        # (a) Price drops past published invalidation (3570) first, then later rallies past target (3680) -> MUST be miss!
        ledger_a = ForecastLedgerStore(
            settings=cfg,
            local_ledger_path=tmp_path / "ledger_a.json",
            local_cooldown_path=tmp_path / "cool_a.json",
        )
        mem_a = MarketMemoryStore(settings=cfg, local_path=tmp_path / "mem_a.json")
        await ledger_a.save_forecasts([_base_record("case-a-inval-first")])

        res_a1 = await evaluate_active_forecasts(
            {"XAU": Decimal("3568.00")},
            settings=cfg,
            ledger=ledger_a,
            now_utc=t0 + timedelta(hours=2),
            local_evo_path=tmp_path / "evo_a.json",
            memory_store=mem_a,
        )
        assert res_a1["misses"] == 1 and res_a1["hits"] == 0

        # Later rally above published target 3680 MUST NOT flip closed miss into hit
        res_a2 = await evaluate_active_forecasts(
            {"XAU": Decimal("3700.00")},
            settings=cfg,
            ledger=ledger_a,
            now_utc=t0 + timedelta(hours=6),
            local_evo_path=tmp_path / "evo_a.json",
            memory_store=mem_a,
        )
        assert res_a2["hits"] == 0 and res_a2["misses"] == 0
        saved_a = await ledger_a.load_forecasts()
        assert saved_a[0]["status"] == "miss"

        # (b) Price rises +1.2% (3643, above legacy 0.90% hit_pct but below published target 3680) -> still active;
        # then reaches published target 3680 -> hit!
        ledger_b = ForecastLedgerStore(
            settings=cfg,
            local_ledger_path=tmp_path / "ledger_b.json",
            local_cooldown_path=tmp_path / "cool_b.json",
        )
        mem_b = MarketMemoryStore(settings=cfg, local_path=tmp_path / "mem_b.json")
        await ledger_b.save_forecasts([_base_record("case-b-target-first")])

        res_b1 = await evaluate_active_forecasts(
            {"XAU": Decimal("3643.00")},
            settings=cfg,
            ledger=ledger_b,
            now_utc=t0 + timedelta(hours=3),
            local_evo_path=tmp_path / "evo_b.json",
            memory_store=mem_b,
        )
        assert res_b1["hits"] == 0 and res_b1["misses"] == 0

        res_b2 = await evaluate_active_forecasts(
            {"XAU": Decimal("3681.50")},
            settings=cfg,
            ledger=ledger_b,
            now_utc=t0 + timedelta(hours=5),
            local_evo_path=tmp_path / "evo_b.json",
            memory_store=mem_b,
        )
        assert res_b2["hits"] == 1 and res_b2["misses"] == 0
        saved_b = await ledger_b.load_forecasts()
        assert saved_b[0]["status"] == "hit"

        # (c) Neither target nor invalidation touched before 24h expiry -> expired_flat recorded to market_memory with 0.00
        ledger_c = ForecastLedgerStore(
            settings=cfg,
            local_ledger_path=tmp_path / "ledger_c.json",
            local_cooldown_path=tmp_path / "cool_c.json",
        )
        mem_c = MarketMemoryStore(settings=cfg, local_path=tmp_path / "mem_c.json")
        await ledger_c.save_forecasts([_base_record("case-c-expired-flat")])

        res_c = await evaluate_active_forecasts(
            {"XAU": Decimal("3610.00")},
            settings=cfg,
            ledger=ledger_c,
            now_utc=t0 + timedelta(hours=25),
            local_evo_path=tmp_path / "evo_c.json",
            memory_store=mem_c,
        )
        assert res_c["expired"] == 1 and res_c["hits"] == 0 and res_c["misses"] == 0
        saved_c = await ledger_c.load_forecasts()
        assert saved_c[0]["status"] == "expired_flat"

        mem_rows = json.loads((tmp_path / "mem_c.json").read_text(encoding="utf-8"))
        flat_row = next(r for r in mem_rows if r["event_key"] == "fc-learn-case-c-expired-flat")
        assert flat_row["record_type"] == "evaluated_lesson"
        assert flat_row["evaluation_status"] == "graded"
        assert flat_row["accuracy_score"] == "0.00"

    asyncio.run(_run())

    # Evaluator: neutral calls excluded from score, and flat move on directional call receives 0 (no partial credit)
    ev = grade_prediction_24h(
        {"XAU": "bullish", "BTC": "neutral", "ETH": "bearish"},
        {"XAU_OZ": "3600.00", "BTC": "90000.00", "ETH": "3000.00"},
        {"XAU_OZ": "3650.00", "BTC": "90010.00", "ETH": "3001.00"},
    )
    assert ev["accuracy_score"] == "50.00"  # 1 hit (XAU) + 1 miss (ETH flat); neutral BTC excluded!

    # Strategist-signals JS: directional_precision_pct is main accuracy & expectancy_pct formula is exact
    node_bin = shutil.which("node")
    assert node_bin is not None
    sig_uri = (WORKSPACE_ROOT / "functions" / "api" / "strategist-signals.js").as_uri()
    js = f"""
import assert from "node:assert/strict";
import {{ computeTrackRecordStats }} from "{sig_uri}";
const stats = computeTrackRecordStats([
  {{ accuracy_score: "100.00", assets_bias_24h: {{ XAU: "bullish", EUR: "neutral" }}, realized_changes_pct: {{ XAU: "2.00", EUR: "0.02" }} }},
  {{ accuracy_score: "100.00", assets_bias_24h: {{ BTC: "bearish" }}, realized_changes_pct: {{ BTC: "-4.00" }} }},
  {{ accuracy_score: "0.00", assets_bias_24h: {{ ETH: "bullish" }}, realized_changes_pct: {{ ETH: "-1.50" }} }},
  {{ accuracy_score: "0.00", assets_bias_24h: {{ SOL: "bullish" }}, realized_changes_pct: {{ SOL: "0.05" }} }},
]);
// 2 hits (moves 2.0, 4.0 -> avg 3.0, rate 0.5) & 2 misses (|moves| 1.5, 0.05 -> avg 0.775, rate 0.5)
// expectancy = 3.0 * 0.5 - 0.775 * 0.5 = 1.5 - 0.3875 = 1.1125 -> 1.11
assert.equal(stats.directional_precision_pct, 50);
assert.equal(stats.avg_accuracy_pct, 50);
assert.equal(stats.accuracy_pct, 50);
assert.equal(stats.expectancy_pct, 1.11);
console.log("STRATEGIST_EXPECTANCY_OK");
"""
    proc = subprocess.run([node_bin, "--input-type=module", "-e", js], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert "STRATEGIST_EXPECTANCY_OK" in proc.stdout


def test_empty_eligible_pairs_forces_shadow_only_zero_vip_posts(tmp_path: Path) -> None:
    """Default ELIGIBLE_FORECAST_PAIRS is empty -> process_swarm_forecasts sends ZERO VIP posts and logs shadow."""
    assert ELIGIBLE_FORECAST_PAIRS == frozenset()

    sent_tg: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "api.telegram.org" in str(request.url):
            sent_tg.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "result": {"message_id": 999}})
        return httpx.Response(404, text="not mocked")

    cfg = _make_settings(live_tg=True, live_redis=False)
    ledger = ForecastLedgerStore(
        settings=cfg,
        local_ledger_path=tmp_path / "forecasts_shadow.tmp.json",
        local_cooldown_path=tmp_path / "cooldowns_shadow.tmp.json",
    )
    reports = _sample_reports_with_extended_quant()
    decision = _sample_decision()
    live_feed = {
        "gold": {"prices": {"XAU_OZ": "3600.00"}},
        "fiat": {"rates": {"EUR": {"usd_per_unit": "1.0850"}, "GBP": {"usd_per_unit": "1.2700"}}},
        "crypto": {"assets": {"BTC": {"spot_price": "92000.00"}, "ETH": {"spot_price": "3200.00"}, "SOL": {"spot_price": "190.00"}}},
    }
    catalog = {"metals": {"XAG_OZ": {"price_usd": "43.50"}}, "crypto": [{"symbol": "XRP", "price_usd": "2.4500"}]}

    async def _run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            res = await process_swarm_forecasts(
                reports,
                decision,
                live_feed=live_feed,
                catalog_feed=catalog,
                settings=cfg,
                ledger=ledger,
                client=client,
                dry_run=False,
                local_evo_path=tmp_path / "evo_shadow.tmp.json",
            )
            assert res["vip_published"] == 0
            assert len(sent_tg) == 0
            assert res["shadow_recorded"] == 3  # XAU, XAG (demoted to shadow) + XRP (shadow)
            saved = await ledger.load_forecasts(client=client)
            assert len(saved) == 3
            assert all(r["mode"] == "shadow" and r["is_shadow"] is True for r in saved)

    asyncio.run(_run())


def test_per_category_weights_isolated_and_chop_efficiency_filter(tmp_path: Path) -> None:
    """Verify: (1) crypto miss never alters metal/fiat weights, (2) symmetric 70..130 bounds + flat mean-reversion, (3) Kaufman ER chop dampener."""
    from backend.agents.forecast_tracker import evaluate_active_forecasts
    from backend.agents.quant_macro_signals import compute_efficiency_ratio_decimal, score_asset_quant_signal
    from backend.agents.strategic_planner import (
        LEARNED_MAX_FACTOR_WEIGHT,
        LEARNED_MIN_FACTOR_WEIGHT,
        load_local_evolution_profile,
    )

    # 1. Pure-Decimal Kaufman Efficiency Ratio: straight trend = 1.0000, pure alternating chop = 0.0000
    trend_closes = [Decimal("100") + Decimal(i) * Decimal("2") for i in range(60)]
    chop_closes = [Decimal("100") + (Decimal("3") if i % 2 == 0 else Decimal("-3")) for i in range(60)]
    er_trend = compute_efficiency_ratio_decimal(trend_closes, 14)
    er_chop = compute_efficiency_ratio_decimal(chop_closes, 14)
    assert er_trend == Decimal("1.0000")
    assert er_chop == Decimal("0.0000")

    chop_scored = score_asset_quant_signal(asset="BTC", closes=chop_closes)
    assert chop_scored["efficiency_ratio"] == "0.0000"
    assert chop_scored["bias"] == "neutral"

    # 2. Symmetric 70..130 bounds + mean-reversion on expired_flat
    miss_rec = {
        "id": "iso-doge-miss",
        "asset": "DOGE",
        "category": "crypto",
        "mode": "shadow",
        "horizon": "short_term_scalp",
        "direction": "bullish",
        "entry_price": "0.2000",
        "target_level": "0.2070",
        "invalidation_level": "0.1930",
        "status": "active",
        "created_at": "2026-12-30T00:00:00Z",
        "factor_votes": {"ema_trend": 1, "rsi_momentum": 1, "macd_slope": 1},
    }
    diag_floor = diagnose_and_reinforce_forecast(
        miss_rec,
        outcome="miss",
        move_pct=Decimal("-4.00"),
        current_macro={},
        factor_weights={**DEFAULT_FACTOR_WEIGHTS, "ema_trend": 71},
    )
    assert diag_floor["updated_factor_weights"]["ema_trend"] == LEARNED_MIN_FACTOR_WEIGHT
    assert diag_floor["updated_factor_weights"]["rsi_momentum"] == 97  # symmetric -3

    diag_flat = diagnose_and_reinforce_forecast(
        miss_rec,
        outcome="expired_flat",
        move_pct=Decimal("0.00"),
        current_macro={},
        factor_weights={**DEFAULT_FACTOR_WEIGHTS, "ema_trend": 80, "macd_slope": 120},
    )
    assert diag_flat["updated_factor_weights"]["ema_trend"] == 81
    assert diag_flat["updated_factor_weights"]["macd_slope"] == 119
    assert LEARNED_MAX_FACTOR_WEIGHT == 130

    # 3. Per-category isolation: DOGE miss lowers ONLY crypto weights; metal & fiat stay at 100!
    cfg = _make_settings(live_tg=False, live_redis=False)
    ledger = ForecastLedgerStore(
        settings=cfg,
        local_ledger_path=tmp_path / "iso_forecasts.tmp.json",
        local_cooldown_path=tmp_path / "iso_cd.tmp.json",
    )
    evo_path = tmp_path / "iso_evo.tmp.json"

    async def _run() -> None:
        await ledger.save_forecasts([miss_rec])
        res = await evaluate_active_forecasts(
            {"DOGE": Decimal("0.1900")},
            settings=cfg,
            ledger=ledger,
            now_utc=datetime(2026, 12, 30, 6, 0, tzinfo=timezone.utc),
            local_evo_path=evo_path,
        )
        assert res["misses"] == 1
        saved_evo = load_local_evolution_profile(path=evo_path)
        cfw = saved_evo["category_factor_weights"]
        assert cfw["crypto"]["ema_trend"] == 97
        assert cfw["metal"]["ema_trend"] == 100
        assert cfw["fiat"]["ema_trend"] == 100

    asyncio.run(_run())
