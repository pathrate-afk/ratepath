"""Programmatic SEO Engine for RatePath (ريت باث).

Generates 10 high-intent bilingual (Arabic-first + English) static landing pages under
`frontend/<slug>/index.html`, plus an auto-updated `frontend/sitemap.xml` and
`frontend/robots.txt`.

Unified Calm Design System:
- Identical Morning Paper Light & Velvet Evening Dark tokens, fonts (2 weights: 400/700),
  header (logo, AR/EN switch, ⚙️ theme menu, calm nav link), and footer as the homepage.
- Zero UTC clocks: freshness indicator shows relative minutes + visitor local time.
- Gold & Silver pages lead with per-gram prices (24K, 21K, 18K for Gold; 999, 925, 800 for Silver)
  plus interactive currency switch (USD, SYP, TRY, EGP, SAR, AED), secondary ounce line,
  grams converter & grams table (1, 5, 10, 50, 100 g), and ZERO `1 USD = 0.000273 XAU`.
- Strictly avoids raw Unicode Syria flag emoji (uses custom revolution flag SVG).
"""

from __future__ import annotations

import html
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

WORKSPACE_ROOT: Path = Path(__file__).resolve().parent.parent
FRONTEND_DIR: Path = WORKSPACE_ROOT / "frontend"
LIVE_FEED_PATH: Path = FRONTEND_DIR / "public" / "live_feed.json"
CATALOG_FEED_PATH: Path = FRONTEND_DIR / "public" / "catalog_feed.json"
SITE_ORIGIN: str = "https://ratepathlive.com"
BOT_USERNAME: str = "RatePathTerminalBot"
RAW_SYRIA_FLAG: str = "\U0001F1F8\U0001F1FE"
ASSET_VERSION: str = "20261218_v1"


@dataclass(frozen=True)
class SeoPageSpec:
    slug: str
    base: str
    quote: str
    mode: str  # "pair" | "gold" | "silver"
    title_ar: str
    title_en: str
    h1_ar: str
    h1_en: str
    subtitle_ar: str
    subtitle_en: str
    desc_ar: str
    desc_en: str
    keywords: str
    faqs: tuple[tuple[str, str, str, str], ...]  # (q_ar, a_ar, q_en, a_en)


SEO_PAGES: tuple[SeoPageSpec, ...] = (
    SeoPageSpec(
        slug="usd-to-syp",
        base="USD",
        quote="SYP",
        mode="pair",
        title_ar="سعر الدولار مقابل الليرة السورية اليوم + محوّل فوري | ريت باث",
        title_en="USD to SYP Live Rate Today & Instant Converter | RatePath",
        h1_ar="سعر الدولار مقابل الليرة السورية اليوم (USD/SYP)",
        h1_en="USD to SYP Exchange Rate Today",
        subtitle_ar="سعر السوق الموازي – SP-Today مع محوّل فوري وتنبيهات تيليجرام مجانية.",
        subtitle_en="Parallel market – SP-Today live rate with instant calculator and free Telegram alerts.",
        desc_ar="تابع سعر الدولار مقابل الليرة السورية اليوم لحظة بلحظة مع محوّل عملات فوري وتنبيهات سعر مجانية عبر تيليجرام على ريت باث.",
        desc_en="Live USD to SYP exchange rate today with instant currency converter and free Telegram price alerts on RatePath.",
        keywords="سعر الدولار مقابل الليرة السورية اليوم, الدولار في سوريا, محول العملات, USD to SYP, Syrian Pound rate today",
        faqs=(
            (
                "كم سعر الدولار مقابل الليرة السورية اليوم؟",
                "يعرض ريت باث سعر الدولار مقابل الليرة السورية وفق سعر السوق الموازي – SP-Today بتحديث مستمر عبر بطاقة السعر والمحوّل الفوري أعلاه.",
                "What is the USD to SYP exchange rate today?",
                "RatePath displays the live US Dollar to Syrian Pound parallel market rate (SP-Today) updated continuously in the card and converter above.",
            ),
            (
                "كيف أفعل تنبيه سعر الدولار مقابل الليرة السورية على تيليجرام؟",
                "اضغط على زر تفعيل التنبيه المجاني لفتح @RatePathTerminalBot، اختر الليرة السورية SYP وحدد السعر المستهدف ليصلك إشعار لحظي.",
                "How can I get free Telegram alerts for USD/SYP?",
                "Tap the Free Telegram Alert button to open @RatePathTerminalBot, add SYP to your free watchlist, and set your exact target price.",
            ),
            (
                "هل يمكن تحويل أي مبلغ من الدولار إلى الليرة السورية والعكس؟",
                "نعم، المحوّل الفوري يدعم التحويل بالاتجاهين (USD ↔ SYP) بدقة فورية مع إظهار المعادل بالليرة السورية القديمة.",
                "Can I convert any amount between USD and SYP?",
                "Yes, the built-in instant converter supports bidirectional USD ↔ SYP conversions with quick presets and old-SYP equivalents.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="usd-to-try",
        base="USD",
        quote="TRY",
        mode="pair",
        title_ar="سعر الدولار مقابل الليرة التركية اليوم + محوّل فوري | ريت باث",
        title_en="USD to TRY Live Rate Today & Instant Converter | RatePath",
        h1_ar="سعر الدولار مقابل الليرة التركية اليوم (USD/TRY)",
        h1_en="USD to TRY Exchange Rate Today",
        subtitle_ar="سعر صرف الدولار مقابل الليرة التركية لحظياً مع حاسبة تحويل فورية وتنبيهات سعر مجانية.",
        subtitle_en="Live US Dollar to Turkish Lira exchange rate with instant calculator and free Telegram alerts.",
        desc_ar="اعرف سعر الدولار مقابل الليرة التركية اليوم USD/TRY مباشرة مع محوّل فوري وجدول تحويل سريع وتنبيهات تيليجرام مجانية.",
        desc_en="Check live USD to TRY exchange rate today with instant Turkish Lira converter and free Telegram price alerts.",
        keywords="سعر الدولار مقابل الليرة التركية اليوم, الدولار في تركيا, USD to TRY, Turkish Lira converter",
        faqs=(
            (
                "كم سعر صرف الدولار مقابل الليرة التركية الآن؟",
                "يتم تحديث سعر صرف الدولار مقابل الليرة التركية (USD/TRY) تلقائياً على مدار الساعة في البطاقة الرئيسية والمحوّل أعلاه.",
                "What is the current USD to TRY rate?",
                "USD/TRY is fetched from live FX feeds and updated automatically in the rate card and calculator above.",
            ),
            (
                "كيف أحصل على تنبيه عند صعود أو هبوط الليرة التركية؟",
                "عبر بوت @RatePathTerminalBot المجاني يمكنك إضافة TRY وتحديد سعر مستهدف ليصلك إشعار فوري لحظة وصول السعر.",
                "How do I set a USD/TRY price alert?",
                "Open @RatePathTerminalBot, select Turkish Lira (TRY) on your free watchlist, and set a custom target price.",
            ),
            (
                "هل يظهر جدول تحويل لمبالغ 10 و100 و1000 دولار بالليرة التركية؟",
                "نعم، الجدول السريع بجانب المحوّل يحسب تلقائياً قيمة 1 و10 و50 و100 و500 و1,000 دولار بالليرة التركية.",
                "Does this page show quick USD to TRY conversion amounts?",
                "Yes, the live conversion table calculates 1, 10, 50, 100, 500, and 1,000 USD in Turkish Lira automatically.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="usd-to-egp",
        base="USD",
        quote="EGP",
        mode="pair",
        title_ar="سعر الدولار مقابل الجنيه المصري اليوم + محوّل فوري | ريت باث",
        title_en="USD to EGP Live Rate Today & Instant Converter | RatePath",
        h1_ar="سعر الدولار مقابل الجنيه المصري اليوم (USD/EGP)",
        h1_en="USD to EGP Exchange Rate Today",
        subtitle_ar="تابع سعر الدولار في مصر اليوم مقابل الجنيه المصري مع حاسبة تحويل فورية وتنبيهات تيليجرام.",
        subtitle_en="Live US Dollar to Egyptian Pound rate today with instant converter and free Telegram price alerts.",
        desc_ar="سعر الدولار مقابل الجنيه المصري اليوم USD/EGP بتحديث مباشر، حاسبة تحويل فورية بالاتجاهين وتنبيهات أسعار مجانية على تيليجرام.",
        desc_en="Live USD to EGP exchange rate today with instant Egyptian Pound calculator and free Telegram alerts on RatePath.",
        keywords="سعر الدولار مقابل الجنيه المصري اليوم, سعر الدولار في مصر, USD to EGP, Egyptian Pound rate",
        faqs=(
            (
                "ما هو سعر الدولار مقابل الجنيه المصري اليوم؟",
                "يعرض ريت باث سعر الدولار مقابل الجنيه المصري (USD/EGP) بتحديث فوري مستمر مع إمكانية التحويل المباشر لأي مبلغ.",
                "What is today's USD to EGP exchange rate?",
                "RatePath tracks USD/EGP in real time with automatic updates and an instant two-way converter.",
            ),
            (
                "هل تنبيهات سعر الدولار مقابل الجنيه المصري مجانية؟",
                "نعم، يمكنك متابعة حتى 3 أصول مجاناً وتفعيل تنبيهات فورية عبر @RatePathTerminalBot بدون أي رسوم.",
                "Are USD/EGP Telegram alerts free?",
                "Yes, the Free plan on @RatePathTerminalBot lets you track 3 assets with instant price alerts at zero cost.",
            ),
            (
                "هل أسعار ريت باث تُعد نصيحة استثمارية؟",
                "لا، ريت باث منصة معلوماتية لمتابعة البيانات وأسعار الصرف اللحظية فقط ولا تقدم نصائح استثمارية.",
                "Is RatePath financial advice?",
                "No. RatePath provides informational market data and price alerts only — never investment advice.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="gold-price-today",
        base="GRAM_21K",
        quote="USD",
        mode="gold",
        title_ar="سعر غرام الذهب اليوم عيار 24 و21 و18 بالدولار والعملات العربية | ريت باث",
        title_en="Gold Price Today per Gram (24K, 21K, 18K Live) | RatePath",
        h1_ar="سعر غرام الذهب اليوم — عيار 24 و21 و18",
        h1_en="Gold Price Today — 24K, 21K & 18K per Gram",
        subtitle_ar="سعر غرام الذهب الفوري عيار 24 و21 و18 بالدولار والليرة السورية والتركية والجنيه المصري والريال والدرهم.",
        subtitle_en="Live 24K, 21K, and 18K gold prices per gram in USD, SYP, TRY, EGP, SAR & AED, with spot ounce below.",
        desc_ar="تابع سعر غرام الذهب اليوم عيار 24 وعيار 21 وعيار 18 بالدولار والليرة السورية والتركية والمصري والريال والدرهم مع حاسبة الغرامات.",
        desc_en="Check live Gold price today per gram (24K, 21K, 18K) in USD, SYP, TRY, EGP, SAR & AED with gram converter and free Telegram alerts.",
        keywords="سعر الذهب اليوم, سعر جرام الذهب عيار 21, سعر الذهب عيار 24, سعر الذهب عيار 18, gold price today per gram",
        faqs=(
            (
                "كيف يُحسب سعر غرام الذهب عيار 24 و21 و18 من سعر الأونصة؟",
                "تساوي الأونصة التروي 31.1034768 غرام ذهب خالص (عيار 24)، بينما يُحسب عيار 21 بضرب عيار 24 في 21/24 (87.5%) وعيار 18 بضربه في 18/24 (75%).",
                "How are 24K, 21K, and 18K gold gram prices calculated?",
                "One troy ounce equals 31.1034768 grams of pure 24K gold. 21K is 21/24 (87.5%) and 18K is 18/24 (75%) of the 24K gram price.",
            ),
            (
                "هل يمكنني عرض سعر غرام الذهب بالليرة السورية أو التركية أو الجنيه المصري؟",
                "نعم، اضغط على العملة المطلوبة (USD، SYP، TRY، EGP، SAR، AED) في الأعلى لتحديث أسعار جميع العيارات وجدول الغرامات فوراً.",
                "Can I view gold gram prices in SYP, TRY, EGP, SAR, or AED?",
                "Yes — tap any currency pill above (USD, SYP, TRY, EGP, SAR, AED) to switch all karat cards and the gram table instantly.",
            ),
            (
                "كيف أضبط تنبيهاً فورياً عند وصول الذهب لسعر محدد؟",
                "اضغط على زر التنبيه المجاني لفتح @RatePathTerminalBot، اختر الذهب وحدد السعر المستهدف لتلقي إشعار فوري.",
                "How do I set a live Gold price alert?",
                "Tap the Telegram Alert button to open @RatePathTerminalBot, add Gold, and enter your target price level.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="btc-to-usdt",
        base="BTC",
        quote="USDT",
        mode="pair",
        title_ar="سعر البيتكوين اليوم BTC/USDT + حاسبة الكريبتو | ريت باث",
        title_en="BTC to USDT Live Price Today & Crypto Calculator | RatePath",
        h1_ar="سعر البيتكوين اليوم مقابل التيثر (BTC/USDT)",
        h1_en="Bitcoin Price Today (BTC to USDT)",
        subtitle_ar="سعر البيتكوين المباشر مقابل USDT مع حاسبة كريبتو فورية وتنبيهات سعر على تيليجرام.",
        subtitle_en="Live Bitcoin (BTC) to Tether (USDT) spot price with instant calculator and Telegram alerts.",
        desc_ar="اعرف سعر البيتكوين اليوم BTC/USDT مباشرة مع حاسبة تحويل فورية وتنبيهات الأسعار المجانية عبر @RatePathTerminalBot.",
        desc_en="Real-time BTC to USDT price today with instant crypto converter and free Telegram alerts on RatePath.",
        keywords="سعر البيتكوين اليوم, BTC to USDT, Bitcoin price today, حاسبة البيتكوين, crypto converter",
        faqs=(
            (
                "كم سعر البيتكوين اليوم مقابل USDT؟",
                "يعرض ريت باث السعر الفوري للبيتكوين (BTC/USDT) المحدّث تلقائياً من أسواق السيولة العالمية مع نسبة التغير خلال 24 ساعة.",
                "What is the live BTC to USDT price right now?",
                "RatePath displays live BTC/USDT spot pricing with 24-hour change indicators and an instant converter above.",
            ),
            (
                "هل يمكن تفعيل تنبيه فوري عند وصول البيتكوين لمستوى معين؟",
                "نعم، افتح @RatePathTerminalBot وأضف BTC وحدد مستوى الصعود أو الهبوط ليصلك تنبيه لحظي.",
                "Can I set a Bitcoin price alert on Telegram?",
                "Yes — open @RatePathTerminalBot, select Bitcoin (BTC), and set a custom target price alert.",
            ),
            (
                "هل تدعم حاسبة BTC/USDT التحويل العكسي من USDT إلى BTC؟",
                "نعم، اضغط زر التبديل (⇄) لمعرفة كم بيتكوين تحصل عليه مقابل أي مبلغ بالـ USDT فوراً.",
                "Can I convert USDT back to BTC?",
                "Yes, tap the swap button (⇄) inside the calculator to convert any USDT amount into BTC instantaneously.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="usdt-to-try",
        base="USDT",
        quote="TRY",
        mode="pair",
        title_ar="سعر التيثر USDT مقابل الليرة التركية اليوم + محوّل فوري | ريت باث",
        title_en="USDT to TRY Live Rate Today & Converter | RatePath",
        h1_ar="سعر التيثر USDT مقابل الليرة التركية اليوم (USDT/TRY)",
        h1_en="USDT to TRY Live Rate Today",
        subtitle_ar="احسب قيمة USDT بالليرة التركية لحظياً مع جدول تحويل سريع وتنبيهات تيليجرام مجانية.",
        subtitle_en="Real-time Tether (USDT) to Turkish Lira (TRY) live converter and free Telegram price alerts.",
        desc_ar="سعر USDT مقابل الليرة التركية اليوم بتحديث مباشر، محوّل فوري لـ 10 و100 و1000 USDT بالليرة التركية وتنبيهات أسعار مجانية.",
        desc_en="Live USDT to TRY exchange rate today with instant Tether to Turkish Lira calculator and free Telegram alerts.",
        keywords="سعر USDT مقابل الليرة التركية, USDT to TRY, Tether Turkish Lira, تحويل usdt الى ليرة تركية",
        faqs=(
            (
                "كم يساوي 1 USDT بالليرة التركية اليوم؟",
                "يعرض المحوّل أعلاه سعر 1 USDT بالليرة التركية (TRY) بتحديث تلقائي لحظي بالاعتماد على سعر التيثر وسعر الليرة التركية.",
                "How much is 1 USDT in Turkish Lira today?",
                "The live rate card above calculates 1 USDT in TRY continuously using real-time Tether and FX feeds.",
            ),
            (
                "هل يمكن ضبط تنبيه لزوج USDT/TRY على تيليجرام؟",
                "نعم، اضغط زر التنبيه المجاني في الصفحة لتفعيل تنبيهات فورية على @RatePathTerminalBot.",
                "Can I get free Telegram alerts for USDT/TRY?",
                "Yes, tap the Telegram Alert button to track TRY and USDT for free inside @RatePathTerminalBot.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="usdt-to-syp",
        base="USDT",
        quote="SYP",
        mode="pair",
        title_ar="سعر التيثر USDT مقابل الليرة السورية اليوم + محوّل فوري | ريت باث",
        title_en="USDT to SYP Live Rate Today & Converter | RatePath",
        h1_ar="سعر التيثر USDT مقابل الليرة السورية اليوم (USDT/SYP)",
        h1_en="USDT to SYP Live Rate Today",
        subtitle_ar="سعر السوق الموازي – SP-Today لتحويل USDT إلى الليرة السورية والعكس لحظياً.",
        subtitle_en="Parallel market – SP-Today live Tether (USDT) to Syrian Pound (SYP) converter and alerts.",
        desc_ar="تابع سعر USDT مقابل الليرة السورية اليوم بتحديث مستمر مع محوّل فوري وتنبيهات تيليجرام مجانية عبر ريت باث.",
        desc_en="Live USDT to SYP rate today with instant bidirectional converter and free Telegram price alerts on RatePath.",
        keywords="سعر USDT مقابل الليرة السورية, USDT to SYP, تحويل usdt الى ليرة سورية, Tether Syrian Pound",
        faqs=(
            (
                "كم يساوي 1 USDT بالليرة السورية اليوم؟",
                "تظهر القيمة اللحظية لـ 1 USDT مقابل الليرة السورية وفق سعر السوق الموازي – SP-Today مع حاسبة تحويل فورية لأي مبلغ.",
                "What is 1 USDT in Syrian Pounds today?",
                "The live card above shows the real-time parallel market USDT to SYP rate (SP-Today) with instant conversion.",
            ),
            (
                "كيف أتابع تغيرات سعر USDT/SYP تلقائياً؟",
                "فعّل التنبيه المجاني عبر @RatePathTerminalBot لتصلك إشعارات لحظية عند تجاوز السعر المستهدف.",
                "How can I track USDT/SYP changes automatically?",
                "Start @RatePathTerminalBot and add SYP to your free watchlist to get instant price notifications.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="eth-to-usdt",
        base="ETH",
        quote="USDT",
        mode="pair",
        title_ar="سعر الإيثيريوم ETH مقابل USDT اليوم + حاسبة فورية | ريت باث",
        title_en="ETH to USDT Live Price Today & Calculator | RatePath",
        h1_ar="سعر الإيثيريوم اليوم مقابل التيثر (ETH/USDT)",
        h1_en="Ethereum Price Today (ETH to USDT)",
        subtitle_ar="سعر الإيثيريوم المباشر مقابل USDT مع حاسبة كريبتو دقيقة وتنبيهات الأسعار.",
        subtitle_en="Live Ethereum (ETH) to USDT spot price with instant converter and free Telegram alerts.",
        desc_ar="اعرف سعر الإيثيريوم اليوم ETH/USDT لحظة بلحظة مع حاسبة تحويل فورية وتنبيهات مجانية على تيليجرام عبر ريت باث.",
        desc_en="Check live ETH to USDT price today with instant Ethereum calculator and free Telegram alerts.",
        keywords="سعر الايثيريوم اليوم, ETH to USDT, Ethereum price today, حاسبة الايثيريوم",
        faqs=(
            (
                "ما هو سعر الإيثيريوم مقابل USDT الآن؟",
                "يعرض ريت باث السعر الفوري المباشر لعملة الإيثيريوم (ETH/USDT) مع تحديث تلقائي وحاسبة بالاتجاهين.",
                "What is the live ETH to USDT price?",
                "RatePath updates the ETH/USDT spot rate automatically with 24h performance and an instant calculator.",
            ),
            (
                "كيف أستقبل تنبيهات سعر الإيثيريوم مجاناً؟",
                "افتح @RatePathTerminalBot وأضف ETH إلى قائمتك المجانية وحدد السعر المستهدف.",
                "How do I set a free Ethereum price alert?",
                "Open @RatePathTerminalBot, add ETH to your watchlist, and enter your target price level.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="eur-to-usd",
        base="EUR",
        quote="USD",
        mode="pair",
        title_ar="سعر اليورو مقابل الدولار اليوم EUR/USD + محوّل فوري | ريت باث",
        title_en="EUR to USD Live Exchange Rate Today & Converter | RatePath",
        h1_ar="سعر اليورو مقابل الدولار اليوم (EUR/USD)",
        h1_en="EUR to USD Exchange Rate Today",
        subtitle_ar="سعر صرف اليورو مقابل الدولار الأمريكي لحظياً مع محوّل فوري وتنبيهات تيليجرام مجانية.",
        subtitle_en="Real-time Euro to US Dollar (EUR/USD) exchange rate with instant converter and free Telegram alerts.",
        desc_ar="تابع سعر اليورو مقابل الدولار اليوم EUR/USD مباشرة مع محوّل عملات فوري وتنبيهات سعر مجانية على تيليجرام عبر ريت باث.",
        desc_en="Live EUR to USD exchange rate today with instant Euro to Dollar converter and free Telegram price alerts.",
        keywords="سعر اليورو مقابل الدولار اليوم, EUR to USD, Euro Dollar converter, محول اليورو للدولار",
        faqs=(
            (
                "كم سعر صرف اليورو مقابل الدولار اليوم؟",
                "يعرض ريت باث سعر صرف زوج اليورو/دولار (EUR/USD) بتحديث مستمر مع محوّل فوري يحسب أي مبلغ بالاتجاهين.",
                "What is the EUR to USD exchange rate today?",
                "RatePath displays the live EUR/USD rate refreshed continuously alongside a bidirectional converter.",
            ),
            (
                "هل يمكن الحصول على تنبيهات فورية لزوج EUR/USD على تيليجرام؟",
                "نعم، اضغط على زر التنبيه المجاني لفتح @RatePathTerminalBot وإضافة اليورو EUR لقائمة متابعتك.",
                "Can I receive instant EUR/USD Telegram alerts?",
                "Yes — open @RatePathTerminalBot, select Euro (EUR), and set an instant target price alert.",
            ),
        ),
    ),
    SeoPageSpec(
        slug="silver-price-today",
        base="XAG_GRAM",
        quote="USD",
        mode="silver",
        title_ar="سعر غرام الفضة اليوم عيار 999 و925 بالدولار والعملات العربية | ريت باث",
        title_en="Silver Price Today per Gram (999, 925 & Spot Oz) | RatePath",
        h1_ar="سعر غرام الفضة اليوم — عيار 999 و925 و800",
        h1_en="Silver Price Today — 999, 925 & 800 per Gram",
        subtitle_ar="سعر غرام الفضة النقي عيار 999 وعيار 925 بالدولار والليرة السورية والتركية والجنيه المصري والريال والدرهم.",
        subtitle_en="Live 999, 925, and 800 silver prices per gram in USD, SYP, TRY, EGP, SAR & AED, with spot ounce below.",
        desc_ar="سعر غرام الفضة اليوم عيار 999 وعيار 925 بالدولار والليرة السورية والتركية والجنيه المصري والريال والدرهم مع حاسبة الغرامات.",
        desc_en="Check live Silver price today per gram (999, 925, 800) in USD, SYP, TRY, EGP, SAR & AED with gram converter and free Telegram alerts.",
        keywords="سعر الفضة اليوم, سعر غرام الفضة 999, سعر الفضة عيار 925, silver price today per gram",
        faqs=(
            (
                "كم سعر غرام الفضة عيار 999 و925 اليوم؟",
                "يُحسب غرام الفضة النقي عيار 999 بقسمة سعر أونصة الفضة الفورية على 31.1034768، وعيار 925 (الإسترليني) بضرب عيار 999 في 92.5%.",
                "How are 999 and 925 silver gram prices calculated?",
                "Pure 999 silver per gram equals the spot troy ounce divided by 31.1034768, and 925 sterling silver is 92.5% of the 999 gram price.",
            ),
            (
                "هل يمكن متابعة سعر الفضة عبر تنبيهات تيليجرام؟",
                "نعم، أضف الفضة (XAG) مجاناً عبر @RatePathTerminalBot لتلقي إشعار فوري عند السعر الذي تحدده.",
                "Can I track Silver alerts on Telegram?",
                "Yes, add Silver on @RatePathTerminalBot to receive instant target price notifications.",
            ),
        ),
    ),
)

METAL_CURRENCIES: tuple[tuple[str, str, str], ...] = (
    ("USD", "دولار ($)", "USD"),
    ("SYP", "ل.س (SYP)", "SYP"),
    ("TRY", "ليرة تركية", "TRY"),
    ("EGP", "جنيه مصري", "EGP"),
    ("SAR", "ريال سعودي", "SAR"),
    ("AED", "درهم إماراتي", "AED"),
)


def _dec(val: Any) -> Decimal | None:
    try:
        d = Decimal(str(val).strip())
        return d if d > 0 else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt_dec(d: Decimal | None) -> str:
    if d is None:
        return "—"
    if d < Decimal("0.01"):
        q = d.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return f"{q:,.6f}"
    if d < Decimal("1"):
        q = d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        return f"{q:,.4f}"
    q = d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return f"{q:,.2f}"


def _usd_per_unit(code: str, feed: dict[str, Any], catalog: dict[str, Any]) -> Decimal | None:
    sym = code.upper()
    if sym in ("USD", "USDT"):
        return Decimal("1")
    gold_prices = (feed.get("gold") or {}).get("prices") or {}
    cat_metals = catalog.get("metals") or {}
    if sym in ("XAU", "XAU_OZ"):
        return _dec(gold_prices.get("XAU_OZ")) or _dec((cat_metals.get("XAU_OZ") or {}).get("price_usd")) or Decimal("3653.50")
    if sym == "GRAM_24K":
        return _dec(gold_prices.get("GRAM_24K")) or _dec((cat_metals.get("GRAM_24K") or {}).get("price_usd")) or Decimal("117.46")
    if sym == "GRAM_21K":
        return _dec(gold_prices.get("GRAM_21K")) or _dec((cat_metals.get("GRAM_21K") or {}).get("price_usd")) or Decimal("102.78")
    if sym == "GRAM_18K":
        return _dec(gold_prices.get("GRAM_18K")) or _dec((cat_metals.get("GRAM_18K") or {}).get("price_usd")) or Decimal("88.10")
    if sym in ("XAG", "XAG_OZ"):
        return _dec(gold_prices.get("XAG_OZ")) or _dec((cat_metals.get("XAG_OZ") or {}).get("price_usd")) or Decimal("43.75")
    if sym == "XAG_GRAM":
        return _dec(gold_prices.get("XAG_GRAM")) or _dec((cat_metals.get("XAG_GRAM") or {}).get("price_usd")) or Decimal("1.41")
    if sym == "XAG_925":
        base999 = _usd_per_unit("XAG_GRAM", feed, catalog)
        return (base999 * Decimal("0.925")) if base999 else None
    if sym == "XAG_800":
        base999 = _usd_per_unit("XAG_GRAM", feed, catalog)
        return (base999 * Decimal("0.800")) if base999 else None

    crypto_live = ((feed.get("crypto") or {}).get("assets") or {}).get(sym) or {}
    if _dec(crypto_live.get("spot_price")):
        return _dec(crypto_live.get("spot_price"))
    for item in catalog.get("crypto") or []:
        if str(item.get("symbol") or "").upper() == sym:
            p = _dec(item.get("price_usd"))
            if p:
                return p

    # Prefer SP-Today catalog rate for SYP
    if sym == "SYP":
        fiat_cat = (catalog.get("fiat") or {}).get("SYP") or {}
        u_cat = _dec(fiat_cat.get("units_per_usd"))
        if u_cat and fiat_cat.get("source") == "sp-today":
            return Decimal("1") / u_cat

    fiat_live = ((feed.get("fiat") or {}).get("rates") or {}).get(sym) or {}
    u_live = _dec(fiat_live.get("units_per_usd"))
    if u_live:
        return Decimal("1") / u_live
    fiat_cat = (catalog.get("fiat") or {}).get(sym) or {}
    u_cat = _dec(fiat_cat.get("units_per_usd"))
    if u_cat:
        return Decimal("1") / u_cat
    return None


def _pair_rate(base: str, quote: str, feed: dict[str, Any], catalog: dict[str, Any]) -> Decimal | None:
    u_from = _usd_per_unit(base, feed, catalog)
    u_to = _usd_per_unit(quote, feed, catalog)
    if not u_from or not u_to:
        return None
    return u_from / u_to


def _display_code(code: str) -> str:
    sym = code.upper()
    mapping = {
        "GRAM_24K": "24K (g)",
        "GRAM_21K": "21K (g)",
        "GRAM_18K": "18K (g)",
        "XAG_GRAM": "999 (g)",
        "XAG_925": "925 (g)",
        "XAG_800": "800 (g)",
    }
    return mapping.get(sym, sym)


def _render_unified_header() -> str:
    return """  <header class="rp-header sticky top-0 z-40">
    <div class="rp-seo-wrap px-3 sm:px-5 h-16 flex items-center justify-between gap-2 sm:gap-4">
      <a href="/" class="flex items-center gap-2 sm:gap-2.5 min-w-0 shrink-0 focus:outline-none">
        <picture class="shrink-0">
          <source srcset="/icons/logo-mark-80.webp 80w, /icons/logo-mark.webp 256w" sizes="36px" type="image/webp" />
          <img src="/icons/logo-mark.png" alt="RatePath | ريت باث" width="36" height="36"
            class="w-8 h-8 sm:w-9 sm:h-9 rounded-xl shrink-0 object-cover border rp-border-soft" />
        </picture>
        <div class="min-w-0">
          <div class="flex items-center gap-1.5">
            <span class="text-sm sm:text-base font-bold rp-text-primary whitespace-nowrap" data-ar="ريت باث" data-en="RatePath">ريت باث</span>
            <span class="text-xs font-bold rp-text-accent hidden sm:inline whitespace-nowrap" data-ar="• RatePath" data-en="• ريت باث">• RatePath</span>
          </div>
          <p class="hidden sm:block text-xs rp-text-secondary leading-tight" data-ar="مسار العملات والذهب" data-en="Currencies &amp; Gold Path">مسار العملات والذهب</p>
        </div>
      </a>

      <div class="flex items-center gap-1.5 sm:gap-2 shrink-0">
        <div class="rp-lang-group inline-flex items-center p-0.5 rounded-xl" role="group" aria-label="Language switcher">
          <button id="btn-lang-en" type="button" data-active="false"
            class="rp-lang-btn px-2.5 py-1 rounded-lg text-xs font-bold cursor-pointer">
            EN
          </button>
          <button id="btn-lang-ar" type="button" data-active="true"
            class="rp-lang-btn px-2.5 py-1 rounded-lg text-xs font-bold cursor-pointer">
            عربي
          </button>
        </div>

        <div id="header-settings-wrap" class="relative">
          <button id="btn-header-settings" type="button" aria-label="إعدادات العرض" title="الإعدادات"
            aria-haspopup="menu" aria-expanded="false" aria-controls="header-settings-menu"
            class="rp-btn-secondary inline-flex items-center justify-center w-9 h-9 rounded-xl shrink-0 cursor-pointer">
            <span aria-hidden="true" class="text-sm leading-none">⚙️</span>
          </button>
          <div id="header-settings-menu" role="menu" aria-labelledby="btn-header-settings"
            class="hidden rp-settings-menu absolute end-0 mt-2 p-1.5 z-50 space-y-1">
            <button id="btn-toggle-theme" type="button" role="menuitem" aria-label="التبديل إلى الوضع المسائي الداكن"
              class="rp-menu-item cursor-pointer">
              <span class="inline-flex items-center gap-2">
                <span id="theme-toggle-icon" aria-hidden="true" class="text-sm leading-none">🌙</span>
                <span id="theme-toggle-label" data-ar="الوضع المسائي الداكن" data-en="Dark Mode">الوضع المسائي الداكن</span>
              </span>
            </button>
          </div>
        </div>

        <a href="/pricing/"
          class="rp-btn-secondary inline-flex items-center gap-1 px-3 h-9 rounded-xl text-xs sm:text-sm font-bold whitespace-nowrap">
          <span aria-hidden="true">⭐</span>
          <span data-ar="VIP" data-en="VIP">VIP</span>
        </a>
      </div>
    </div>
  </header>"""


def _render_unified_footer() -> str:
    return """  <footer class="rp-seo-wrap px-3 sm:px-5 py-7 mt-8 border-t rp-border-soft text-xs sm:text-sm rp-text-secondary space-y-4">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <nav aria-label="Pricing and Legal Policies" class="flex flex-wrap items-center gap-x-4 gap-y-2 font-bold">
        <a href="/" class="rp-text-primary hover:underline" data-ar="الأسعار المباشرة" data-en="Live Rates">الأسعار المباشرة</a>
        <a href="/pricing/" class="rp-text-secondary hover:underline" data-ar="الأسعار والباقات" data-en="Pricing">الأسعار والباقات</a>
        <a href="/terms/" class="rp-text-secondary hover:underline" data-ar="الشروط والأحكام" data-en="Terms">الشروط والأحكام</a>
        <a href="/privacy/" class="rp-text-secondary hover:underline" data-ar="سياسة الخصوصية" data-en="Privacy">سياسة الخصوصية</a>
        <a href="/refund/" class="rp-text-secondary hover:underline" data-ar="سياسة الاسترداد" data-en="Refund">سياسة الاسترداد</a>
      </nav>

      <div class="flex flex-wrap items-center gap-3 font-bold" dir="ltr">
        <a href="https://t.me/RatePathLive" target="_blank" rel="noopener noreferrer" class="rp-text-secondary hover:underline">@RatePathLive</a>
        <span aria-hidden="true">•</span>
        <a href="https://t.me/RatePath_AR" target="_blank" rel="noopener noreferrer" class="rp-text-secondary hover:underline">@RatePath_AR</a>
        <span aria-hidden="true">•</span>
        <a href="https://t.me/RatePathTerminalBot" target="_blank" rel="noopener noreferrer" class="rp-text-accent hover:underline">@RatePathTerminalBot</a>
      </div>
    </div>

    <p class="text-xs leading-relaxed rp-text-secondary"
       data-ar="ريت باث (RatePath) يقدم بيانات سوقية وأدوات تحويل وتنبيهات معلوماتية فقط — ليست نصيحة استثمارية أو مالية."
       data-en="RatePath provides live market data, conversion tools &amp; informational price alerts only — not financial advice.">
      ريت باث (RatePath) يقدم بيانات سوقية وأدوات تحويل وتنبيهات معلوماتية فقط — ليست نصيحة استثمارية أو مالية.
    </p>
  </footer>"""


def _build_metal_hero_and_converter_html(
    spec: SeoPageSpec,
    feed: dict[str, Any],
    catalog: dict[str, Any],
    bot_cta_url: str,
) -> str:
    is_gold = spec.mode == "gold"
    karats = (
        [
            ("GRAM_24K", "عيار 24", "24K Gold", "للغرام الواحد", "Per gram"),
            ("GRAM_21K", "عيار 21", "21K Gold", "الأكثر تداولاً · للغرام", "Most popular · per gram"),
            ("GRAM_18K", "عيار 18", "18K Gold", "للغرام الواحد", "Per gram"),
        ]
        if is_gold
        else [
            ("XAG_GRAM", "فضة 999", "999 Fine Silver", "نقية · للغرام الواحد", "Pure · per gram"),
            ("XAG_925", "فضة 925", "925 Sterling", "إسترليني · للغرام", "Sterling · per gram"),
            ("XAG_800", "فضة 800", "800 Silver", "للغرام الواحد", "Per gram"),
        ]
    )
    oz_code = "XAU_OZ" if is_gold else "XAG_OZ"
    oz_usd = _pair_rate(oz_code, "USD", feed, catalog)
    primary_gram_code = "GRAM_21K" if is_gold else "XAG_GRAM"
    primary_gram_usd = _pair_rate(primary_gram_code, "USD", feed, catalog)

    ccy_pills = []
    for idx, (ccy, lbl_ar, lbl_en) in enumerate(METAL_CURRENCIES):
        active = "true" if idx == 0 else "false"
        ccy_pills.append(
            f'<button type="button" data-metal-ccy-switch="{ccy}" data-active="{active}" aria-pressed="{active}" '
            f'class="rp-ccy-pill px-3 py-1.5 rounded-xl text-xs sm:text-sm font-bold cursor-pointer whitespace-nowrap" '
            f'data-ar="{html.escape(lbl_ar)}" data-en="{html.escape(lbl_en)}">{html.escape(lbl_ar)}</button>'
        )

    karat_cards = []
    for unit_code, title_ar, title_en, sub_ar, sub_en in karats:
        val_usd = _pair_rate(unit_code, "USD", feed, catalog)
        is_primary = unit_code == primary_gram_code
        card_cls = "rp-card rp-plan-featured p-4 space-y-1.5" if is_primary else "rp-subtle rounded-2xl p-4 space-y-1.5"
        hero_id_attr = ' id="seo-hero-rate"' if is_primary else ""
        karat_cards.append(
            f"""
        <div class="{card_cls}" data-metal-hero-card="{unit_code}">
          <div class="flex items-center justify-between gap-2">
            <span class="text-sm sm:text-base font-bold rp-text-primary" data-ar="{html.escape(title_ar)}" data-en="{html.escape(title_en)}">{html.escape(title_ar)}</span>
            <span class="text-xs rp-text-secondary" data-ar="{html.escape(sub_ar)}" data-en="{html.escape(sub_en)}">{html.escape(sub_ar)}</span>
          </div>
          <div{hero_id_attr} data-metal-hero-price="{unit_code}" class="text-2xl sm:text-3xl font-bold rp-text-accent tabular-nums" dir="ltr">${_fmt_dec(val_usd)}</div>
        </div>"""
        )

    gram_rows = []
    for qty in (1, 5, 10, 50, 100):
        q_val = (Decimal(qty) * primary_gram_usd) if primary_gram_usd else None
        gram_rows.append(
            f'<tr class="border-t rp-border-soft" data-gram-qty="{qty}">'
            f'<td class="px-3 py-2.5 text-sm rp-text-secondary tabular-nums" dir="ltr" data-gram-in>{qty} g</td>'
            f'<td class="px-3 py-2.5 text-sm font-bold rp-text-primary tabular-nums text-end" dir="ltr" data-gram-out>${_fmt_dec(q_val)}</td>'
            f"</tr>"
        )

    karat_select_opts = []
    for unit_code, title_ar, title_en, _, _ in karats:
        sel_attr = " selected" if unit_code == primary_gram_code else ""
        karat_select_opts.append(
            f'<option value="{unit_code}" data-ar="{html.escape(title_ar)}" data-en="{html.escape(title_en)}"{sel_attr}>{html.escape(title_ar)}</option>'
        )

    # Full regional comparison table (24K/21K/18K or 999/925/800 + secondary Ounce)
    table_units = [
        *[(u, ta, te) for u, ta, te, _, _ in karats],
        (
            oz_code,
            "الأونصة العالمية (31.10 غرام)" if is_gold else "أونصة الفضة (31.10 غرام)",
            "Troy Ounce (31.10 g)" if is_gold else "Silver Ounce (31.10 g)",
        ),
    ]
    ccys = ("USD", "SYP", "TRY", "EGP", "SAR", "AED")
    matrix_rows = []
    for unit_code, lbl_ar, lbl_en in table_units:
        cells = []
        for ccy in ccys:
            val = _pair_rate(unit_code, ccy, feed, catalog)
            prefix = "$" if ccy == "USD" else ""
            suffix = "" if ccy == "USD" else f" {ccy}"
            cells.append(
                f'<td class="px-2.5 py-2.5 text-sm rp-text-primary tabular-nums whitespace-nowrap" dir="ltr" '
                f'data-metal-unit="{unit_code}" data-metal-ccy="{ccy}">{prefix}{_fmt_dec(val)}{suffix}</td>'
            )
        matrix_rows.append(
            f'<tr class="border-t rp-border-soft">'
            f'<td class="px-3 py-2.5 text-sm font-bold rp-text-primary whitespace-nowrap" data-ar="{html.escape(lbl_ar)}" data-en="{html.escape(lbl_en)}">{html.escape(lbl_ar)}</td>'
            f'{"".join(cells)}'
            f"</tr>"
        )

    oz_label_ar = "الأونصة العالمية (31.10 غرام):" if is_gold else "أونصة الفضة العالمية (31.10 غرام):"
    oz_label_en = "Spot Troy Ounce (31.10 g):" if is_gold else "Spot Silver Ounce (31.10 g):"
    conv_title_ar = "حاسبة غرامات الذهب" if is_gold else "حاسبة غرامات الفضة"
    conv_title_en = "Gold Gram Calculator" if is_gold else "Silver Gram Calculator"
    table_title_ar = "جدول تحويل الغرامات (1 – 100 غرام)"
    table_title_en = "Gram Conversion Table (1 – 100 g)"
    matrix_title_ar = "أسعار الذهب بالعملات العربية والعالمية" if is_gold else "أسعار الفضة بالعملات العربية والعالمية"
    matrix_title_en = "Live Gold Prices in Regional Currencies" if is_gold else "Live Silver Prices in Regional Currencies"

    return f"""    <!-- Hero: Per-Gram Karat Cards + Interactive Currency Switcher -->
    <section class="rp-card p-5 sm:p-7 space-y-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span class="inline-flex items-center gap-2 text-xs sm:text-sm rp-text-secondary">
          <span id="seo-freshness-dot" class="rp-fresh-dot rp-fresh-dot-live" aria-hidden="true"></span>
          <span id="seo-updated-label" data-ar="تحديث مباشر" data-en="Updated live">تحديث مباشر</span>
        </span>
        <span id="seo-change-badge" dir="ltr" hidden></span>
      </div>

      <div class="space-y-1.5">
        <h1 class="text-2xl sm:text-3xl font-bold rp-text-primary leading-snug"
            data-ar="{html.escape(spec.h1_ar)}" data-en="{html.escape(spec.h1_en)}">{html.escape(spec.h1_ar)}</h1>
        <p class="text-sm sm:text-base rp-text-secondary leading-relaxed"
           data-ar="{html.escape(spec.subtitle_ar)}" data-en="{html.escape(spec.subtitle_en)}">{html.escape(spec.subtitle_ar)}</p>
      </div>

      <!-- Currency Switcher (USD, SYP, TRY, EGP, SAR, AED) -->
      <div class="space-y-2">
        <span class="block text-xs font-bold rp-text-secondary" data-ar="اختر العملة للعرض والحاسبة:" data-en="Display currency:">اختر العملة للعرض والحاسبة:</span>
        <div class="flex flex-wrap items-center gap-2" role="group" aria-label="Display currency">
          {"".join(ccy_pills)}
        </div>
      </div>

      <!-- 3 Equal Per-Gram Hero Cards -->
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-3.5">
        {"".join(karat_cards)}
      </div>

      <!-- Secondary Ounce Reference + Optional 7-day Sparkline -->
      <div class="p-3.5 rounded-xl rp-subtle flex flex-wrap items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-2 text-sm">
          <span class="rp-text-secondary" data-ar="{html.escape(oz_label_ar)}" data-en="{html.escape(oz_label_en)}">{html.escape(oz_label_ar)}</span>
          <strong id="seo-ounce-secondary" class="rp-text-primary tabular-nums" dir="ltr">${_fmt_dec(oz_usd)}</strong>
        </div>
        <span id="seo-sparkline-slot" class="inline-flex items-center"></span>
      </div>

      <!-- ONE Highlighted Calm Full-Width Telegram CTA -->
      <div class="flex flex-col sm:flex-row items-stretch sm:items-center gap-3 pt-1">
        <a href="{bot_cta_url}" target="_blank" rel="noopener noreferrer"
           class="rp-btn-primary w-full sm:flex-1 py-3.5 px-4 rounded-xl text-sm sm:text-base font-bold text-center whitespace-nowrap">
          <span data-ar="🔔 فعّل تنبيه السعر مجاناً على تيليجرام" data-en="🔔 Get Free Telegram Price Alert">🔔 فعّل تنبيه السعر مجاناً على تيليجرام</span>
        </a>
        <a href="/?asset={'XAU' if is_gold else 'XAG'}"
           class="rp-btn-secondary w-full sm:w-auto py-3.5 px-5 rounded-xl text-sm font-bold text-center whitespace-nowrap"
           data-ar="كل الأسعار المباشرة" data-en="All Live Rates">
          كل الأسعار المباشرة
        </a>
      </div>
    </section>

    <!-- Grams Converter + Grams Table (1, 5, 10, 50, 100 g) -->
    <section class="mt-6 rp-seo-grid gap-6">
      <div class="rp-card p-5 sm:p-6 space-y-4">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <h2 class="text-lg font-bold rp-text-primary" data-ar="{html.escape(conv_title_ar)}" data-en="{html.escape(conv_title_en)}">{html.escape(conv_title_ar)}</h2>
          <select id="metal-karat-select" aria-label="اختر العيار"
            class="rp-input h-10 px-3 rounded-xl text-sm font-bold cursor-pointer">
            {"".join(karat_select_opts)}
          </select>
        </div>

        <div>
          <label for="conv-amount" class="block text-sm rp-text-secondary mb-1.5" data-ar="أدخل الوزن بالغرام" data-en="Enter weight in grams">أدخل الوزن بالغرام</label>
          <div class="flex items-center gap-2" dir="ltr">
            <input id="conv-amount" type="number" inputmode="decimal" step="any" min="0" value="1"
                   class="rp-input w-full h-12 px-4 rounded-xl text-lg font-bold tabular-nums outline-none" />
            <span id="conv-from-code" class="rp-subtle px-4 h-12 inline-flex items-center rounded-xl text-sm font-bold rp-text-primary shrink-0">g</span>
          </div>
        </div>

        <div class="flex flex-wrap gap-2" dir="ltr">
          <button type="button" data-chip-amount="1" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">1 g</button>
          <button type="button" data-chip-amount="5" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">5 g</button>
          <button type="button" data-chip-amount="10" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">10 g</button>
          <button type="button" data-chip-amount="50" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">50 g</button>
          <button type="button" data-chip-amount="100" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">100 g</button>
        </div>

        <div class="p-4 rounded-xl rp-subtle space-y-1">
          <div class="flex items-center justify-between text-xs sm:text-sm rp-text-secondary">
            <span data-ar="القيمة التقديرية اليوم" data-en="Estimated Value Today">القيمة التقديرية اليوم</span>
            <span id="conv-to-code" class="font-bold rp-text-accent" dir="ltr">USD</span>
          </div>
          <div id="conv-output" dir="ltr" class="text-2xl sm:text-3xl font-bold rp-text-accent tabular-nums">${_fmt_dec(primary_gram_usd)}</div>
          <div id="conv-unit-rate" dir="ltr" class="text-xs sm:text-sm rp-text-secondary tabular-nums">1 g = ${_fmt_dec(primary_gram_usd)}</div>
        </div>
      </div>

      <div class="rp-card p-5 sm:p-6">
        <h2 class="text-lg font-bold rp-text-primary mb-3" data-ar="{html.escape(table_title_ar)}" data-en="{html.escape(table_title_en)}">{html.escape(table_title_ar)}</h2>
        <table class="w-full text-start border-collapse">
          <thead>
            <tr class="text-xs sm:text-sm rp-text-secondary border-b rp-border-soft">
              <th id="quick-th-from" class="px-3 py-2 text-start" data-ar="الوزن (غرام)" data-en="Weight (g)">الوزن (غرام)</th>
              <th id="quick-th-to" class="px-3 py-2 text-end" dir="ltr">USD</th>
            </tr>
          </thead>
          <tbody>
            {"".join(gram_rows)}
          </tbody>
        </table>
      </div>
    </section>

    <!-- Multi-Currency Regional Breakdown Table -->
    <section class="mt-6 rp-card p-5 sm:p-6">
      <h2 class="text-lg font-bold rp-text-primary mb-4" data-ar="{html.escape(matrix_title_ar)}" data-en="{html.escape(matrix_title_en)}">{html.escape(matrix_title_ar)}</h2>
      <div class="overflow-x-auto">
        <table class="w-full text-start border-collapse">
          <thead>
            <tr class="text-xs sm:text-sm rp-text-secondary border-b rp-border-soft">
              <th class="px-3 py-2.5 text-start" data-ar="العيار / الوحدة" data-en="Karat / Unit">العيار / الوحدة</th>
              <th class="px-2.5 py-2.5 text-start" dir="ltr">USD</th>
              <th class="px-2.5 py-2.5 text-start" dir="ltr">SYP</th>
              <th class="px-2.5 py-2.5 text-start" dir="ltr">TRY</th>
              <th class="px-2.5 py-2.5 text-start" dir="ltr">EGP</th>
              <th class="px-2.5 py-2.5 text-start" dir="ltr">SAR</th>
              <th class="px-2.5 py-2.5 text-start" dir="ltr">AED</th>
            </tr>
          </thead>
          <tbody>
            {"".join(matrix_rows)}
          </tbody>
        </table>
      </div>
    </section>"""


def _build_pair_hero_and_converter_html(
    spec: SeoPageSpec,
    feed: dict[str, Any],
    catalog: dict[str, Any],
    rate: Decimal | None,
    bot_cta_url: str,
) -> str:
    rate_str = _fmt_dec(rate)
    inv_rate = (Decimal("1") / rate) if rate else None
    inv_str = _fmt_dec(inv_rate)
    base_label = _display_code(spec.base)
    quote_label = _display_code(spec.quote)

    syp_flag_slot = (
        '<span data-syria-flag-slot class="inline-flex items-center shrink-0"></span>'
        if "SYP" in (spec.base, spec.quote)
        else ""
    )

    old_syp_html = ""
    if spec.quote == "SYP" and rate:
        old_val = int((rate * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
        old_syp_html = (
            f'<div id="seo-old-syp-note" class="text-xs sm:text-sm rp-text-secondary tabular-nums mt-1">'
            f'<span data-ar="تعادل {old_val:,} ليرة سورية قديمة" data-en="Equals {old_val:,} old Syrian Pounds">تعادل {old_val:,} ليرة سورية قديمة</span>'
            f"</div>"
        )

    quick_rows = []
    for qty in (1, 10, 50, 100, 500, 1000):
        q_val = (Decimal(qty) * rate) if rate else None
        quick_rows.append(
            f'<tr class="border-t rp-border-soft" data-quick-qty="{qty}">'
            f'<td class="px-3 py-2.5 text-sm rp-text-secondary tabular-nums" dir="ltr" data-quick-in>{qty:,} {base_label}</td>'
            f'<td class="px-3 py-2.5 text-sm font-bold rp-text-primary tabular-nums text-end" dir="ltr" data-quick-out>{_fmt_dec(q_val)} {quote_label}</td>'
            f"</tr>"
        )

    return f"""    <!-- Calm Pair Hero Card (Same Visual Language as Homepage) -->
    <section class="rp-card p-5 sm:p-7 space-y-5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <span class="inline-flex items-center gap-2 text-xs sm:text-sm rp-text-secondary">
          <span id="seo-freshness-dot" class="rp-fresh-dot rp-fresh-dot-live" aria-hidden="true"></span>
          <span id="seo-updated-label" data-ar="تحديث مباشر" data-en="Updated live">تحديث مباشر</span>
        </span>
        <span id="seo-change-badge" dir="ltr" hidden></span>
      </div>

      <div class="space-y-1.5">
        <h1 class="text-2xl sm:text-3xl font-bold rp-text-primary leading-snug flex items-center gap-2.5 flex-wrap">
          {syp_flag_slot}
          <span data-ar="{html.escape(spec.h1_ar)}" data-en="{html.escape(spec.h1_en)}">{html.escape(spec.h1_ar)}</span>
        </h1>
        <p class="text-sm sm:text-base rp-text-secondary leading-relaxed"
           data-ar="{html.escape(spec.subtitle_ar)}" data-en="{html.escape(spec.subtitle_en)}">{html.escape(spec.subtitle_ar)}</p>
      </div>

      <div class="p-4 sm:p-5 rounded-2xl rp-subtle space-y-2">
        <div class="flex flex-wrap items-center justify-between gap-3">
          <div dir="ltr" class="text-start">
            <div class="text-xs sm:text-sm rp-text-secondary font-bold">1 {base_label} =</div>
            <div id="seo-hero-rate" class="mt-0.5 text-3xl sm:text-4xl font-bold rp-text-primary tabular-nums">{rate_str} {quote_label}</div>
          </div>
          <span id="seo-sparkline-slot" class="inline-flex items-center"></span>
        </div>
        <div id="seo-inverse-rate" class="text-xs sm:text-sm rp-text-secondary tabular-nums" dir="ltr">1 {quote_label} = {inv_str} {base_label}</div>
        {old_syp_html}
      </div>

      <!-- Normal Full-Width Telegram Alert CTA (Never Wraps Awkwardly on 375px) -->
      <div class="flex flex-col sm:flex-row items-stretch sm:items-center gap-3">
        <a href="{bot_cta_url}" target="_blank" rel="noopener noreferrer"
           class="rp-btn-primary w-full sm:flex-1 py-3.5 px-4 rounded-xl text-sm sm:text-base font-bold text-center whitespace-nowrap">
          <span data-ar="🔔 فعّل تنبيه السعر مجاناً على تيليجرام" data-en="🔔 Get Free Telegram Price Alert">🔔 فعّل تنبيه السعر مجاناً على تيليجرام</span>
        </a>
        <a href="/?asset={spec.base}"
           class="rp-btn-secondary w-full sm:w-auto py-3.5 px-5 rounded-xl text-sm font-bold text-center whitespace-nowrap"
           data-ar="كل الأسعار المباشرة" data-en="All Live Rates">
          كل الأسعار المباشرة
        </a>
      </div>
    </section>

    <!-- Instant Converter + Quick Conversion Table -->
    <section class="mt-6 rp-seo-grid gap-6">
      <div class="rp-card p-5 sm:p-6 space-y-4">
        <div class="flex items-center justify-between gap-2">
          <h2 class="text-lg font-bold rp-text-primary" data-ar="المحوّل الفوري ({base_label} ↔ {quote_label})" data-en="Instant Converter ({base_label} ↔ {quote_label})">المحوّل الفوري ({base_label} ↔ {quote_label})</h2>
          <button id="conv-swap" type="button" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-xs sm:text-sm font-bold cursor-pointer">⇄ <span data-ar="عكس" data-en="Swap">عكس</span></button>
        </div>

        <div>
          <label for="conv-amount" class="block text-sm rp-text-secondary mb-1.5" data-ar="أدخل المبلغ" data-en="Enter amount">أدخل المبلغ</label>
          <div class="flex items-center gap-2" dir="ltr">
            <input id="conv-amount" type="number" inputmode="decimal" step="any" min="0" value="1"
                   class="rp-input w-full h-12 px-4 rounded-xl text-lg font-bold tabular-nums outline-none" />
            <span id="conv-from-code" class="rp-subtle px-4 h-12 inline-flex items-center rounded-xl text-sm font-bold rp-text-accent shrink-0">{base_label}</span>
          </div>
        </div>

        <div class="flex flex-wrap gap-2" dir="ltr">
          <button type="button" data-chip-amount="1" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">1</button>
          <button type="button" data-chip-amount="10" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">10</button>
          <button type="button" data-chip-amount="100" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">100</button>
          <button type="button" data-chip-amount="500" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">500</button>
          <button type="button" data-chip-amount="1000" class="rp-btn-secondary px-3 py-1.5 rounded-xl text-sm font-bold cursor-pointer">1,000</button>
        </div>

        <div class="p-4 rounded-xl rp-subtle space-y-1">
          <div class="flex items-center justify-between text-xs sm:text-sm rp-text-secondary">
            <span data-ar="النتيجة الفورية" data-en="Instant Result">النتيجة الفورية</span>
            <span id="conv-to-code" class="font-bold rp-text-accent" dir="ltr">{quote_label}</span>
          </div>
          <div id="conv-output" dir="ltr" class="text-2xl sm:text-3xl font-bold rp-text-accent tabular-nums">{rate_str} {quote_label}</div>
          <div id="conv-unit-rate" dir="ltr" class="text-xs sm:text-sm rp-text-secondary tabular-nums">1 {base_label} = {rate_str} {quote_label}</div>
        </div>
      </div>

      <div class="rp-card p-5 sm:p-6">
        <h2 class="text-lg font-bold rp-text-primary mb-3" data-ar="جدول التحويل السريع" data-en="Quick Conversion Table">جدول التحويل السريع</h2>
        <table class="w-full text-start border-collapse">
          <thead>
            <tr class="text-xs sm:text-sm rp-text-secondary border-b rp-border-soft">
              <th id="quick-th-from" class="px-3 py-2 text-start" dir="ltr">{base_label}</th>
              <th id="quick-th-to" class="px-3 py-2 text-end" dir="ltr">{quote_label}</th>
            </tr>
          </thead>
          <tbody>
            {"".join(quick_rows)}
          </tbody>
        </table>
      </div>
    </section>"""


def _render_seo_page_html(
    spec: SeoPageSpec,
    feed: dict[str, Any],
    catalog: dict[str, Any],
    generated_date: str,
) -> str:
    canonical_url = f"{SITE_ORIGIN}/{spec.slug}/"
    rate = _pair_rate(spec.base, spec.quote, feed, catalog)
    bot_cta_url = f"https://t.me/{BOT_USERNAME}?start=seo_{spec.slug.replace('-', '_')}"

    faq_entities = []
    for q_ar, a_ar, q_en, a_en in spec.faqs:
        faq_entities.append({"@type": "Question", "name": q_ar, "acceptedAnswer": {"@type": "Answer", "text": a_ar}})
        faq_entities.append({"@type": "Question", "name": q_en, "acceptedAnswer": {"@type": "Answer", "text": a_en}})

    json_ld_obj = {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "FinancialProduct",
                "name": f"{spec.title_ar} | {spec.title_en}",
                "description": f"{spec.desc_ar} {spec.desc_en}",
                "url": canonical_url,
                "provider": {"@type": "Organization", "name": "RatePath | ريت باث", "url": f"{SITE_ORIGIN}/"},
                "feesAndCommissionsSpecification": "Free live market data and instant converter; optional Telegram Pro alert plans.",
                "offers": {
                    "@type": "Offer",
                    "price": str(rate.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)) if rate else "0",
                    "priceCurrency": spec.quote if len(spec.quote) == 3 else "USD",
                    "availability": "https://schema.org/InStock",
                },
            },
            {"@type": "FAQPage", "mainEntity": faq_entities},
        ],
    }
    json_ld_str = json.dumps(json_ld_obj, ensure_ascii=False, indent=2)

    body_main_html = (
        _build_metal_hero_and_converter_html(spec, feed, catalog, bot_cta_url)
        if spec.mode in ("gold", "silver")
        else _build_pair_hero_and_converter_html(spec, feed, catalog, rate, bot_cta_url)
    )

    faqs_html = []
    for faq_idx, (q_ar, a_ar, q_en, a_en) in enumerate(spec.faqs):
        open_attr = " open" if faq_idx == 0 else ""
        faqs_html.append(
            f"""
        <details class="rp-card p-4 sm:p-5"{open_attr}>
          <summary class="cursor-pointer font-bold rp-text-primary text-sm sm:text-base list-none flex items-center justify-between gap-2">
            <span data-ar="{html.escape(q_ar)}" data-en="{html.escape(q_en)}">{html.escape(q_ar)}</span>
            <span class="rp-text-accent text-xs shrink-0" aria-hidden="true">▾</span>
          </summary>
          <p class="mt-2.5 text-sm sm:text-base rp-text-secondary leading-relaxed" data-ar="{html.escape(a_ar)}" data-en="{html.escape(a_en)}">{html.escape(a_ar)}</p>
        </details>"""
        )

    related_links = []
    for other in SEO_PAGES:
        active_cls = "rp-btn-accent-soft font-bold" if other.slug == spec.slug else "rp-btn-secondary"
        related_links.append(
            f'<a href="/{other.slug}/" class="px-3.5 py-2.5 rounded-xl text-sm transition {active_cls}" '
            f'data-ar="{html.escape(other.h1_ar)}" data-en="{html.escape(other.h1_en)}">{html.escape(other.h1_ar)}</a>'
        )

    page_html = f"""<!DOCTYPE html>
<html lang="ar" dir="rtl" data-theme="light">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover" />
  <title>{html.escape(spec.title_ar)}</title>
  <meta name="description" content="{html.escape(spec.desc_ar)}" />
  <meta name="keywords" content="{html.escape(spec.keywords)}" />
  <meta name="theme-color" content="#F5F4EF" />

  <link rel="canonical" href="{canonical_url}" />
  <link rel="alternate" hreflang="ar" href="{canonical_url}?lang=ar" />
  <link rel="alternate" hreflang="en" href="{canonical_url}?lang=en" />
  <link rel="alternate" hreflang="x-default" href="{canonical_url}" />

  <meta property="og:type" content="website" />
  <meta property="og:url" content="{canonical_url}" />
  <meta property="og:site_name" content="RatePath | ريت باث" />
  <meta property="og:title" content="{html.escape(spec.title_ar)}" />
  <meta property="og:description" content="{html.escape(spec.desc_ar)}" />
  <meta property="og:image" content="{SITE_ORIGIN}/icons/logo-full.jpg" />
  <meta name="twitter:card" content="summary_large_image" />
  <meta name="twitter:title" content="{html.escape(spec.title_en)}" />
  <meta name="twitter:description" content="{html.escape(spec.desc_en)}" />
  <meta name="twitter:image" content="{SITE_ORIGIN}/icons/logo-full.jpg" />

  <link rel="icon" href="/favicon.ico" sizes="any" />
  <link rel="icon" type="image/png" sizes="32x32" href="/icons/favicon-32x32.png" />
  <link rel="apple-touch-icon" sizes="180x180" href="/icons/apple-touch-icon.png" />

  <link rel="preconnect" href="https://fonts.googleapis.com" />
  <link rel="preconnect" href="https://fonts.gstatic.com" crossorigin />
  <link id="rp-google-fonts" href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;700&amp;family=Plus+Jakarta+Sans:wght@400;700&amp;display=optional" rel="stylesheet" media="print" />
  <noscript><link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;700&amp;family=Plus+Jakarta+Sans:wght@400;700&amp;display=optional" rel="stylesheet" /></noscript>

  <link rel="stylesheet" href="/styles/tailwind.min.css?v={ASSET_VERSION}" />
  <link rel="stylesheet" href="/styles/terminal.css?v={ASSET_VERSION}" />

  <script type="application/ld+json">
{json_ld_str}
  </script>
</head>
<body class="min-h-screen antialiased" data-seo-slug="{spec.slug}" data-base="{spec.base}" data-quote="{spec.quote}" data-mode="{spec.mode}" data-title-ar="{html.escape(spec.title_ar)}" data-title-en="{html.escape(spec.title_en)}">
{_render_unified_header()}

  <main class="rp-seo-wrap px-3 sm:px-5 py-6 sm:py-8">
{body_main_html}

    <!-- Geo-Filtered Partner Slot (hidden until a permitted partner exists) -->
    <section id="native-affiliate-slot" aria-label="Sponsored partner links" class="hidden mt-6 rp-card p-4 space-y-2.5"></section>

    <!-- FAQ Section (Matching JSON-LD FAQPage) -->
    <section class="mt-8 space-y-3">
      <h2 class="text-lg sm:text-xl font-bold rp-text-primary" data-ar="الأسئلة الشائعة" data-en="Frequently Asked Questions">الأسئلة الشائعة</h2>
      <div class="space-y-3">
        {"".join(faqs_html)}
      </div>
    </section>

    <!-- Cross-Links to All Live Pages -->
    <section class="mt-8 rp-card p-5 sm:p-6">
      <h2 class="text-base sm:text-lg font-bold rp-text-primary mb-3.5" data-ar="أسعار وحاسبات أخرى على ريت باث" data-en="More Live Converters on RatePath">أسعار وحاسبات أخرى على ريت باث</h2>
      <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5">
        {"".join(related_links)}
      </div>
    </section>
  </main>

{_render_unified_footer()}

  <script type="module" src="/js/seo-pair-page.js?v={ASSET_VERSION}"></script>
</body>
</html>
"""
    assert RAW_SYRIA_FLAG not in page_html, f"Raw Syria flag leaked in {spec.slug}"
    return page_html


def generate_sitemap_xml(generated_date: str) -> str:
    entries = [
        f"""  <url>
    <loc>{SITE_ORIGIN}/</loc>
    <lastmod>{generated_date}</lastmod>
    <xhtml:link rel="alternate" hreflang="en" href="{SITE_ORIGIN}/?lang=en" />
    <xhtml:link rel="alternate" hreflang="ar" href="{SITE_ORIGIN}/?lang=ar" />
    <xhtml:link rel="alternate" hreflang="x-default" href="{SITE_ORIGIN}/" />
    <changefreq>hourly</changefreq>
    <priority>1.0</priority>
  </url>""",
        f"""  <url>
    <loc>{SITE_ORIGIN}/ar</loc>
    <lastmod>{generated_date}</lastmod>
    <xhtml:link rel="alternate" hreflang="en" href="{SITE_ORIGIN}/en" />
    <xhtml:link rel="alternate" hreflang="ar" href="{SITE_ORIGIN}/ar" />
    <xhtml:link rel="alternate" hreflang="x-default" href="{SITE_ORIGIN}/" />
    <changefreq>hourly</changefreq>
    <priority>1.0</priority>
  </url>""",
        f"""  <url>
    <loc>{SITE_ORIGIN}/en</loc>
    <lastmod>{generated_date}</lastmod>
    <xhtml:link rel="alternate" hreflang="en" href="{SITE_ORIGIN}/en" />
    <xhtml:link rel="alternate" hreflang="ar" href="{SITE_ORIGIN}/ar" />
    <xhtml:link rel="alternate" hreflang="x-default" href="{SITE_ORIGIN}/" />
    <changefreq>hourly</changefreq>
    <priority>0.9</priority>
  </url>""",
    ]
    for spec in SEO_PAGES:
        url = f"{SITE_ORIGIN}/{spec.slug}/"
        entries.append(
            f"""  <url>
    <loc>{url}</loc>
    <lastmod>{generated_date}</lastmod>
    <xhtml:link rel="alternate" hreflang="ar" href="{url}?lang=ar" />
    <xhtml:link rel="alternate" hreflang="en" href="{url}?lang=en" />
    <xhtml:link rel="alternate" hreflang="x-default" href="{url}" />
    <changefreq>hourly</changefreq>
    <priority>0.9</priority>
  </url>"""
        )

    for extra_slug, prio in (("pricing", "0.8"), ("terms", "0.4"), ("privacy", "0.4"), ("refund", "0.4")):
        url = f"{SITE_ORIGIN}/{extra_slug}/"
        entries.append(
            f"""  <url>
    <loc>{url}</loc>
    <lastmod>{generated_date}</lastmod>
    <xhtml:link rel="alternate" hreflang="en" href="{url}?lang=en" />
    <xhtml:link rel="alternate" hreflang="ar" href="{url}?lang=ar" />
    <xhtml:link rel="alternate" hreflang="x-default" href="{url}" />
    <changefreq>monthly</changefreq>
    <priority>{prio}</priority>
  </url>"""
        )

    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"\n'
        '        xmlns:xhtml="http://www.w3.org/1999/xhtml">\n'
        + "\n".join(entries)
        + "\n</urlset>\n"
    )


def generate_robots_txt() -> str:
    allow_lines = [f"Allow: /{spec.slug}/" for spec in SEO_PAGES]
    return "\n".join(
        [
            "User-agent: *",
            "Allow: /",
            "Allow: /ar",
            "Allow: /en",
            *allow_lines,
            "Allow: /pricing/",
            "Allow: /terms/",
            "Allow: /privacy/",
            "Allow: /refund/",
            "Allow: /public/live_feed.json",
            "Disallow: /api/",
            "Disallow: /server.py",
            "",
            f"Sitemap: {SITE_ORIGIN}/sitemap.xml",
            "",
        ]
    )


def generate_all_seo_assets(*, frontend_dir: Path = FRONTEND_DIR) -> dict[str, Any]:
    feed = json.loads(LIVE_FEED_PATH.read_text(encoding="utf-8")) if LIVE_FEED_PATH.exists() else {}
    catalog = json.loads(CATALOG_FEED_PATH.read_text(encoding="utf-8")) if CATALOG_FEED_PATH.exists() else {}
    today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    generated_routes: list[str] = []
    for spec in SEO_PAGES:
        out_dir = frontend_dir / spec.slug
        out_dir.mkdir(parents=True, exist_ok=True)
        html_text = _render_seo_page_html(spec, feed, catalog, today_str)
        (out_dir / "index.html").write_text(html_text, encoding="utf-8")
        generated_routes.append(f"/{spec.slug}/")

    (frontend_dir / "sitemap.xml").write_text(generate_sitemap_xml(today_str), encoding="utf-8")
    (frontend_dir / "robots.txt").write_text(generate_robots_txt(), encoding="utf-8")
    return {
        "generated_count": len(generated_routes),
        "routes": generated_routes,
        "sitemap": str(frontend_dir / "sitemap.xml"),
        "robots": str(frontend_dir / "robots.txt"),
    }


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    summary = generate_all_seo_assets()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
