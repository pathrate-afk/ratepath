"""Agent 4: Macro & Household Life Pressure Filter (Lane 2 — Tier-1 Hard Truth, timeout=8s).

Filters global central-bank, energy, shipping, tariff, and cost-of-living RSS feeds
to detect lawmaker motives and household inflation stress before price repricing.
"""

from __future__ import annotations

import asyncio
import re

import feedparser
import httpx

from backend.agents.contracts import AgentReport, utc_now_iso

MACRO_LIFE_RSS_FEEDS: tuple[tuple[str, str], ...] = (
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml"),
    ("ECB", "https://www.ecb.europa.eu/rss/press.html"),
    (
        "CNBC Economy",
        "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
    ),
    ("Investing Economy", "https://www.investing.com/rss/news_14.rss"),
    ("Investing Commodities", "https://www.investing.com/rss/news_11.rss"),
)

# Whole-word regexes prevent false positives such as "oil" in "turmoil",
# "war" in "award/toward/software", "rent" in "current", "gas" in "Las Vegas".
_LOCAL_PERMIT_NOISE_RE = re.compile(
    r"\b(waste\s*water|wastewater|draft permit|informal mining|local council|zoning|discharging)\b",
    re.IGNORECASE,
)
_ENERGY_SHIPPING_RE = re.compile(
    r"\b(oil|crude|brent|wti|opec\+?|energy|shipping|red sea|strait of hormuz|freight|natural gas|tariffs?|sanctions?)\b",
    re.IGNORECASE,
)
_LIFE_INFLATION_RE = re.compile(
    r"\b(inflation|cpi|pce|rents?|mortgages?|grocery|food prices|cost of living|unemployment|payrolls|rate cuts?|rate hikes?|interest rates?)\b",
    re.IGNORECASE,
)
_RISK_OFF_RE = re.compile(r"\b(sanctions?|war|tariffs?|blockade|shipping attack|oil (prices )?(spike|surge|soar|jump)s?)\b", re.IGNORECASE)
_EASING_RE = re.compile(r"\b(rate cuts?|easing|stimulus|unemployment (rises|jumps))\b", re.IGNORECASE)
_TIGHTENING_RE = re.compile(r"\b(rate hikes?|hot(ter)? inflation|inflation (rises|accelerates|jumps)|cpi (rises|jumps))\b", re.IGNORECASE)


async def _fetch_feed(
    client: httpx.AsyncClient, name: str, url: str
) -> list[tuple[str, str, str]]:
    resp = await client.get(
        url,
        headers={"User-Agent": "RatePathMacroFilter/1.0 (+https://ratepathlive.com)"},
        timeout=httpx.Timeout(8),
    )
    resp.raise_for_status()
    parsed = feedparser.parse(resp.content)
    rows: list[tuple[str, str, str]] = []
    for entry in parsed.entries[:6]:
        title = str(entry.get("title", "")).strip()
        link = str(entry.get("link", "")).strip()
        if title and link.startswith(("https://", "http://")):
            rows.append((name, title, link))
    return rows


async def collect_macro_life_filter(client: httpx.AsyncClient | None = None) -> AgentReport:
    """Collect hard central-bank, energy, shipping, and cost-of-living signals (timeout=8s)."""
    owns_client = client is None
    http_client = client or httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(8))

    try:
        outcomes = await asyncio.gather(
            *(_fetch_feed(http_client, name, url) for name, url in MACRO_LIFE_RSS_FEEDS),
            return_exceptions=True,
        )
        rows: list[tuple[str, str, str]] = []
        for out in outcomes:
            if isinstance(out, list):
                rows.extend(out)

        if not rows:
            return AgentReport(
                agent_id="agent_4_macro_life_filter",
                tier="hard_truth",
                timestamp=utc_now_iso(),
                healthy=False,
                signal_direction="neutral",
                confidence=0,
                headline="Macro and central bank RSS feeds unavailable.",
                error="macro_feeds_empty",
            )

        energy_hits: list[tuple[str, str, str]] = []
        life_hits: list[tuple[str, str, str]] = []
        for row in rows:
            title = row[1]
            if _LOCAL_PERMIT_NOISE_RE.search(title):
                continue
            if _ENERGY_SHIPPING_RE.search(title):
                energy_hits.append(row)
            if _LIFE_INFLATION_RE.search(title):
                life_hits.append(row)

        flags: list[str] = []
        if energy_hits:
            flags.append("ENERGY_SHIPPING_PRESSURE")
        if life_hits:
            flags.append("HOUSEHOLD_POLICY_PRESSURE")

        risk_off_count = sum(1 for r in rows if _RISK_OFF_RE.search(r[1]))
        easing_count = sum(1 for r in rows if _EASING_RE.search(r[1]))
        tightening_count = sum(1 for r in rows if _TIGHTENING_RE.search(r[1]))

        lead = (energy_hits or life_hits or rows)[0]
        lead_title = lead[1]
        # Multi-headline consensus calibration: require stronger confirmation for peak confidence
        if _RISK_OFF_RE.search(lead_title) or risk_off_count >= 2:
            direction = "risk_off"
            confidence = 88 if risk_off_count >= 2 else 82
            flags.append("MACRO_CONSENSUS_RISK_OFF")
        elif _EASING_RE.search(lead_title) and easing_count >= tightening_count:
            direction = "bullish"
            confidence = 85 if easing_count >= 2 else 79
            flags.append("MACRO_DOVISH_EASING")
        elif _TIGHTENING_RE.search(lead_title) and tightening_count >= easing_count:
            direction = "bearish"
            confidence = 85 if tightening_count >= 2 else 79
            flags.append("MACRO_HAWKISH_TIGHTENING")
        elif energy_hits or life_hits:
            direction = "neutral"
            confidence = 74
        else:
            direction = "neutral"
            confidence = 70

        evidence = [r[2] for r in (energy_hits + life_hits + rows)[:4]]
        return AgentReport(
            agent_id="agent_4_macro_life_filter",
            tier="hard_truth",
            timestamp=utc_now_iso(),
            healthy=True,
            signal_direction=direction,
            confidence=confidence,
            headline=f"[{lead[0]}] {lead[1][:220]}",
            evidence_urls=evidence,
            metrics={
                "headlines_scanned": str(len(rows)),
                "energy_shipping_hits": str(len(energy_hits)),
                "household_policy_hits": str(len(life_hits)),
                "risk_off_consensus": str(risk_off_count),
                "dovish_vs_hawkish": f"{easing_count}:{tightening_count}",
            },
            flags=flags,
        )
    except Exception as exc:
        return AgentReport(
            agent_id="agent_4_macro_life_filter",
            tier="hard_truth",
            timestamp=utc_now_iso(),
            healthy=False,
            signal_direction="neutral",
            confidence=0,
            headline="Agent 4 Macro Life Filter error.",
            error=type(exc).__name__,
        )
    finally:
        if owns_client:
            await http_client.aclose()
