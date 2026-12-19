"""Unit tests for Per-Asset Deep Analysis (1D/1W/1M/1Y), Converter & Targeted Asset News."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

WORKSPACE = Path(__file__).resolve().parent.parent


def _run_node(script: str) -> dict:
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=str(WORKSPACE),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(proc.stdout.strip())


def test_asset_detail_ticker_resolution_and_window_math() -> None:
    """Verify ticker mapping for USD (DXY), Gold karats, Silver, EUR, RUB, SYP (SP-Today) & BTC."""
    res = _run_node(
        """
        import { resolveYahooSpec, summarizeWindow } from './functions/api/asset-detail.js';

        const usd = resolveYahooSpec('USD', 'USD', 'fiat');
        const g21 = resolveYahooSpec('GRAM_21K', '21K', 'gold');
        const xagG = resolveYahooSpec('XAG_GRAM', 'XAG_G', 'gold');
        const eur = resolveYahooSpec('EUR', 'EUR', 'fiat');
        const rub = resolveYahooSpec('RUB', 'RUB', 'fiat');
        const syp = resolveYahooSpec('SYP', 'SYP', 'fiat');
        const btc = resolveYahooSpec('BTC', 'BTC', 'crypto');
        const btcNoCat = resolveYahooSpec('BTC', 'BTC', '');
        const ethNoCat = resolveYahooSpec('ETH', 'ETH', '');
        const solNoCat = resolveYahooSpec('SOL', 'SOL', '');
        const xrpNoCat = resolveYahooSpec('XRP', 'XRP', '');

        const win = summarizeWindow([
          { t: 1, v: 100 },
          { t: 2, v: 120 },
          { t: 3, v: 90 },
          { t: 4, v: 110 },
        ]);

        console.log(JSON.stringify({
          usdTicker: usd.ticker,
          g21Ticker: g21.ticker,
          g21ScaleOk: g21.scale > 0.025 && g21.scale < 0.03,
          xagGTicker: xagG.ticker,
          eurTicker: eur.ticker,
          rubTicker: rub.ticker,
          sypSkipped: syp.skipYahoo,
          btcTicker: btc.ticker,
          btcNoCatTicker: btcNoCat.ticker,
          ethNoCatTicker: ethNoCat.ticker,
          solNoCatTicker: solNoCat.ticker,
          xrpNoCatTicker: xrpNoCat.ticker,
          winPct: win.change_pct,
          winHigh: win.high,
          winLow: win.low,
          winDir: win.direction,
        }));
        """
    )
    assert res["usdTicker"] == "DX-Y.NYB"
    assert res["g21Ticker"] == "GC=F"
    assert res["g21ScaleOk"] is True
    assert res["xagGTicker"] == "SI=F"
    assert res["eurTicker"] == "EURUSD=X"
    assert res["rubTicker"] == "RUB=X"
    assert res["sypSkipped"] is True
    assert res["btcTicker"] == "BTC-USD"
    assert res["btcNoCatTicker"] == "BTC-USD"
    assert res["ethNoCatTicker"] == "ETH-USD"
    assert res["solNoCatTicker"] == "SOL-USD"
    assert res["xrpNoCatTicker"] == "XRP-USD"
    assert res["winPct"] == 10
    assert res["winHigh"] == 120
    assert res["winLow"] == 90
    assert res["winDir"] == "up"


def test_asset_detail_modal_markup_and_csp_safety() -> None:
    """Verify #modal-asset-detail contains analysis, converter & news sections with zero inline handlers."""
    html_src = (WORKSPACE / "frontend" / "index.html").read_text(encoding="utf-8")
    js_src = (WORKSPACE / "frontend" / "js" / "asset-detail.js").read_text(encoding="utf-8")
    assert 'id="modal-asset-detail"' in html_src
    assert 'id="detail-analysis-box"' in html_src
    assert 'id="detail-conv-amount"' in html_src
    assert 'id="detail-conv-target"' in html_src
    assert 'id="detail-news-list"' in html_src
    assert "onerror=" not in js_src
    assert "onclick=" not in js_src
    # Main chart must hydrate real timeframes series from /api/asset-detail
    app_js = (WORKSPACE / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    assert "cached?.payload?.timeframes?.[state.selectedChartTf]?.series" in app_js
    # All modal/drawer inputs must expose accessible labels
    for input_id in (
        "pbot-search-input",
        "vip-tg-user-id",
        "asset-search-input",
        "detail-conv-amount",
        "upgrade-tg-user-id",
    ):
        idx = html_src.find(f'id="{input_id}"')
        assert idx != -1, f"Missing input #{input_id}"
        snippet = html_src[idx : idx + 300]
        assert 'aria-label="' in snippet, f"Input #{input_id} missing aria-label"


def test_pegged_fx_sanitization_and_strict_news_filtering() -> None:
    """Verify pegged currency outlier removal (JS + Python) and strict asset-matched news filtering."""
    from backend.seed_history import normalize_pegged_fx_series

    raw_sar = [
        {"t": 1, "v": 3.6146},
        {"t": 2, "v": 3.7501},
        {"t": 3, "v": 3.7919},
        {"t": 4, "v": 3.7504},
        {"t": 5, "v": 3.6213},
    ]
    cleaned_py = normalize_pegged_fx_series("SAR", raw_sar)
    assert [p["v"] for p in cleaned_py] == [3.7501, 3.7504]

    res = _run_node(
        """
        import { getPegInfo, sanitizePeggedSeries, matchesAssetKeywords, resolveYahooSpec } from './functions/api/asset-detail.js';

        const sarPeg = getPegInfo('SAR');
        const eurPeg = getPegInfo('EUR');
        const cleaned = sanitizePeggedSeries([
          { t: 1, v: 3.6146 },
          { t: 2, v: 3.7502 },
          { t: 3, v: 3.7919 },
          { t: 4, v: 3.7508 },
        ], 'SAR');
        const sypSpec = resolveYahooSpec('SYP', 'SYP', 'fiat');
        const sypMatchesSyria = matchesAssetKeywords('سعر الليرة السورية اليوم في دمشق', ['سوري', 'دمشق', 'syp']);
        const sypRejectsJpy = matchesAssetKeywords('USD/JPY climbs ahead of Bank of Japan rate decision', ['syria', 'syrian', 'syp']);

        console.log(JSON.stringify({
          sarPegBadgeAr: sarPeg?.badge_ar,
          eurPeg,
          cleanedVals: cleaned.map((p) => p.v),
          sypLabelAr: sypSpec.unitLabelAr,
          sypMatchesSyria,
          sypRejectsJpy,
        }));
        """
    )
    assert res["sarPegBadgeAr"] == "مربوط بالدولار عند 3.75"
    assert res["eurPeg"] is None
    assert res["cleanedVals"] == [3.7502, 3.7508]
    assert res["sypLabelAr"] == "سعر السوق الموازي – SP-Today"
    assert res["sypMatchesSyria"] is True
    assert res["sypRejectsJpy"] is False
