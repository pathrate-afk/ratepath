/**
 * RatePath (ريت باث) — Unified SEO Pair, Gold & Silver Page Hydrator (100% CSP Compliant)
 *
 * - URL-first language resolution: Arabic URL always renders Arabic (stored preference
 *   never overrides the URL). Explicit `?lang=en` renders English.
 * - Unified Light/Dark theme + ⚙️ settings menu via `site-chrome.js`.
 * - Zero UTC clocks: relative freshness ("Updated X min ago" + pulsing green / red >15m dot)
 *   and visitor local time only.
 * - Gold & Silver pages: interactive per-gram hero (24K/21K/18K or 999/925/800) with
 *   currency switcher (USD, SYP, TRY, EGP, SAR, AED), secondary ounce, and grams table (1–100g).
 * - Pair pages: live rate, honest 24h delta (▲/▼/—), 7-day SVG sparkline (hidden if <3 pts),
 *   bidirectional converter, and quick table.
 */

import { AFFILIATES_ENABLED, MONETIZATION_CONFIG } from "../monetization.config.js";
import {
  detectVisitorCountry,
  renderAffiliateCardsHtml,
  selectGeoCompliantPartners,
} from "./affiliates.js";
import { FALLBACK_FEED_SNAPSHOT, FALLBACK_CATALOG_SNAPSHOT } from "./fallback-snapshot.js";
import { getSyriaRevolutionFlagSvg } from "./syria-flag.js";
import {
  bindSiteSettingsMenu,
  enableAsyncGoogleFonts,
  formatLocalTime,
  renderSparklineSvg,
  resolveUrlFirstLang,
} from "./site-chrome.js";

const LIVE_FEED_URLS = [
  "https://raw.githubusercontent.com/pathrate-afk/ratepath/live-data/live_feed.json",
  "/public/live_feed.json",
  "/live_feed.json",
];
const CATALOG_FEED_URLS = [
  "https://raw.githubusercontent.com/pathrate-afk/ratepath/live-data/catalog_feed.json",
  "/public/catalog_feed.json",
  "/catalog_feed.json",
];
const LS_FEED_KEY = "ratepath_cached_feed_v1";
const LS_CATALOG_KEY = "ratepath_cached_catalog_v1";

const state = {
  lang: "ar",
  slug: "",
  base: "USD",
  quote: "SYP",
  mode: "pair", // "pair" | "gold" | "silver"
  swapped: false,
  amount: 1,
  metalCurrency: "USD",
  metalKarat: "GRAM_21K",
  feed: FALLBACK_FEED_SNAPSHOT,
  catalog: FALLBACK_CATALOG_SNAPSHOT,
  country: null, // null until /api/geo answers: never show a partner before we know it is allowed
};

let settingsCtrl = null;

function safeNum(val) {
  const n = Number(val);
  return Number.isFinite(n) && n > 0 ? n : null;
}

function formatSmartNumber(num) {
  if (!Number.isFinite(num)) return "—";
  const abs = Math.abs(num);
  let minDecimals = 2;
  let maxDecimals = 2;
  if (abs > 0 && abs < 0.01) {
    minDecimals = 5;
    maxDecimals = 6;
  } else if (abs < 0.1) {
    minDecimals = 4;
    maxDecimals = 4;
  } else if (abs < 1) {
    minDecimals = 3;
    maxDecimals = 4;
  }
  return new Intl.NumberFormat("en-US", {
    minimumFractionDigits: minDecimals,
    maximumFractionDigits: maxDecimals,
  }).format(num);
}

function formatCurrencyPrice(num, ccy) {
  if (!Number.isFinite(num)) return "—";
  const formatted = formatSmartNumber(num);
  return ccy === "USD" ? `$${formatted}` : `${formatted} ${ccy}`;
}

function getUsdPerUnit(code, feed, catalog) {
  const sym = String(code || "").toUpperCase();
  if (sym === "USD") return 1;
  if (sym === "USDT") {
    return safeNum(feed?.crypto?.assets?.USDT?.spot_price) || 1;
  }
  if (sym === "XAU" || sym === "XAU_OZ") {
    return safeNum(feed?.gold?.prices?.XAU_OZ) || safeNum(catalog?.metals?.XAU_OZ?.price_usd) || 3653.5;
  }
  if (sym === "GRAM_24K") {
    return safeNum(feed?.gold?.prices?.GRAM_24K) || safeNum(catalog?.metals?.GRAM_24K?.price_usd) || 117.46;
  }
  if (sym === "GRAM_21K") {
    return safeNum(feed?.gold?.prices?.GRAM_21K) || safeNum(catalog?.metals?.GRAM_21K?.price_usd) || 102.78;
  }
  if (sym === "GRAM_18K") {
    return safeNum(feed?.gold?.prices?.GRAM_18K) || safeNum(catalog?.metals?.GRAM_18K?.price_usd) || 88.1;
  }
  if (sym === "XAG" || sym === "XAG_OZ") {
    return safeNum(feed?.gold?.prices?.XAG_OZ) || safeNum(catalog?.metals?.XAG_OZ?.price_usd) || 43.75;
  }
  if (sym === "XAG_GRAM") {
    return safeNum(feed?.gold?.prices?.XAG_GRAM) || safeNum(catalog?.metals?.XAG_GRAM?.price_usd) || 1.41;
  }
  if (sym === "XAG_925") {
    const g = getUsdPerUnit("XAG_GRAM", feed, catalog);
    return g ? g * 0.925 : null;
  }
  if (sym === "XAG_800") {
    const g = getUsdPerUnit("XAG_GRAM", feed, catalog);
    return g ? g * 0.8 : null;
  }

  const cLive = safeNum(feed?.crypto?.assets?.[sym]?.spot_price);
  if (cLive) return cLive;
  if (Array.isArray(catalog?.crypto)) {
    const match = catalog.crypto.find((c) => String(c.symbol || "").toUpperCase() === sym);
    const p = safeNum(match?.price_usd);
    if (p) return p;
  }

  if (sym === "SYP") {
    const spCat = catalog?.fiat?.SYP;
    if (spCat?.source === "sp-today" && safeNum(spCat.units_per_usd)) {
      return 1 / safeNum(spCat.units_per_usd);
    }
  }
  const fiatLive = safeNum(feed?.fiat?.rates?.[sym]?.units_per_usd);
  if (fiatLive) return 1 / fiatLive;
  const fiatCat = safeNum(catalog?.fiat?.[sym]?.units_per_usd);
  if (fiatCat) return 1 / fiatCat;
  return null;
}

function getReal24hChange(code, feed, catalog) {
  const sym = String(code || "").toUpperCase();
  const candidates = [
    feed?.crypto?.assets?.[sym]?.change_24h_pct,
    feed?.fiat?.rates?.[sym]?.change_24h_pct,
    sym.startsWith("GRAM_") || sym.startsWith("XAU") ? feed?.gold?.change_24h_pct : null,
    catalog?.fiat?.[sym]?.change_24h_pct,
  ];
  if (Array.isArray(catalog?.crypto)) {
    const match = catalog.crypto.find((c) => String(c.symbol || "").toUpperCase() === sym);
    if (match?.change_24h_pct != null) candidates.push(match.change_24h_pct);
  }
  for (const raw of candidates) {
    if (raw === null || raw === undefined || String(raw).trim() === "") continue;
    const n = Number(String(raw).replace(/[^0-9.+-]/g, ""));
    if (Number.isFinite(n)) return n;
  }
  return null;
}

function getHistory7dPoints(code, feed, catalog) {
  const sym = String(code || "").toUpperCase();
  const candidates = [
    feed?.history_7d?.[sym],
    feed?.history?.[sym],
    catalog?.history_7d?.[sym],
    catalog?.history?.[sym],
  ];
  for (const arr of candidates) {
    if (Array.isArray(arr) && arr.length >= 3) return arr;
  }
  return null;
}

function computeRate(fromCode, toCode) {
  const usdFrom = getUsdPerUnit(fromCode, state.feed, state.catalog);
  const usdTo = getUsdPerUnit(toCode, state.feed, state.catalog);
  if (!usdFrom || !usdTo) return null;
  return usdFrom / usdTo;
}

function updateFreshnessLabel() {
  const el = document.getElementById("seo-updated-label");
  const dot = document.getElementById("seo-freshness-dot");
  if (!el) return;

  const stamp = state.feed?.meta?.generated_at || state.feed?.fiat?.updated_at;
  const parsedMs = stamp ? Date.parse(stamp) : NaN;
  const ageMin = Number.isFinite(parsedMs) ? Math.max(0, Math.floor((Date.now() - parsedMs) / 60000)) : 0;
  const isStale = ageMin > 15;

  if (dot) {
    dot.className = isStale ? "rp-fresh-dot rp-fresh-dot-stale" : "rp-fresh-dot rp-fresh-dot-live";
  }

  const localClock = Number.isFinite(parsedMs) ? formatLocalTime(new Date(parsedMs), state.lang) : "";
  if (state.lang === "ar") {
    el.textContent =
      ageMin < 1
        ? `آخر تحديث: قبل أقل من دقيقة${localClock ? ` (${localClock})` : ""}`
        : `آخر تحديث: قبل ${ageMin} دقيقة${localClock ? ` (${localClock})` : ""}`;
  } else {
    el.textContent =
      ageMin < 1
        ? `Updated less than 1 min ago${localClock ? ` (${localClock})` : ""}`
        : `Updated ${ageMin} min ago${localClock ? ` (${localClock})` : ""}`;
  }
}

function renderChangeAndSparkline(primaryCode) {
  const chgBadge = document.getElementById("seo-change-badge");
  if (chgBadge) {
    const chg = getReal24hChange(primaryCode, state.feed, state.catalog);
    if (chg !== null) {
      const absStr = Math.abs(chg).toFixed(2);
      chgBadge.setAttribute("dir", "ltr");
      if (chg > 0) {
        chgBadge.textContent = `▲ ${absStr}% (24h)`;
        chgBadge.className = "rp-chg-up inline-flex items-center px-2.5 py-1 text-xs font-bold tabular-nums";
      } else if (chg < 0) {
        chgBadge.textContent = `▼ ${absStr}% (24h)`;
        chgBadge.className = "rp-chg-down inline-flex items-center px-2.5 py-1 text-xs font-bold tabular-nums";
      } else {
        chgBadge.textContent = "0.00% (24h)";
        chgBadge.className = "rp-chg-flat inline-flex items-center px-2 py-1 text-xs font-bold tabular-nums";
      }
      chgBadge.hidden = false;
    } else {
      chgBadge.hidden = true;
    }
  }

  const sparkSlot = document.getElementById("seo-sparkline-slot");
  if (sparkSlot) {
    const pts = getHistory7dPoints(primaryCode, state.feed, state.catalog);
    sparkSlot.innerHTML = pts ? renderSparklineSvg(pts) : "";
  }
}

function renderMetalPage() {
  const isGold = state.mode === "gold";
  const ccy = state.metalCurrency || "USD";
  const karats = isGold ? ["GRAM_24K", "GRAM_21K", "GRAM_18K"] : ["XAG_GRAM", "XAG_925", "XAG_800"];
  const ozCode = isGold ? "XAU_OZ" : "XAG_OZ";

  // 1. Update currency switch pill active states
  document.querySelectorAll("[data-metal-ccy-switch]").forEach((btn) => {
    const active = btn.getAttribute("data-metal-ccy-switch") === ccy;
    btn.setAttribute("data-active", active ? "true" : "false");
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });

  // 2. Update 3 per-gram hero cards
  for (const k of karats) {
    const priceEl = document.querySelector(`[data-metal-hero-price="${k}"]`);
    const r = computeRate(k, ccy);
    if (priceEl && r) {
      priceEl.textContent = formatCurrencyPrice(r, ccy);
    }
  }

  // 3. Secondary ounce readout
  const ozEl = document.getElementById("seo-ounce-secondary");
  const ozVal = computeRate(ozCode, ccy);
  if (ozEl && ozVal) {
    ozEl.textContent = formatCurrencyPrice(ozVal, ccy);
  }

  // 4. Grams converter
  const karatRate = computeRate(state.metalKarat, ccy);
  const outEl = document.getElementById("conv-output");
  const toLbl = document.getElementById("conv-to-code");
  const unitHint = document.getElementById("conv-unit-rate");
  if (toLbl) toLbl.textContent = ccy;
  if (outEl && karatRate) {
    outEl.textContent = formatCurrencyPrice((Number(state.amount) || 0) * karatRate, ccy);
  }
  if (unitHint && karatRate) {
    unitHint.textContent = `1 g = ${formatCurrencyPrice(karatRate, ccy)}`;
  }

  // 5. Grams table (1, 5, 10, 50, 100 g)
  const thTo = document.getElementById("quick-th-to");
  if (thTo) thTo.textContent = ccy;
  document.querySelectorAll("[data-gram-qty]").forEach((row) => {
    const qty = Number(row.getAttribute("data-gram-qty"));
    const outCell = row.querySelector("[data-gram-out]");
    if (outCell && karatRate && Number.isFinite(qty)) {
      outCell.textContent = formatCurrencyPrice(qty * karatRate, ccy);
    }
  });

  // 6. Regional matrix table
  document.querySelectorAll("[data-metal-unit][data-metal-ccy]").forEach((cell) => {
    const unit = cell.getAttribute("data-metal-unit");
    const cellCcy = cell.getAttribute("data-metal-ccy");
    const r = computeRate(unit, cellCcy);
    if (r) {
      cell.textContent = formatCurrencyPrice(r, cellCcy);
    }
  });

  renderChangeAndSparkline(isGold ? "GRAM_21K" : "XAG_GRAM");
}

function renderPairPage() {
  const fromCode = state.swapped ? state.quote : state.base;
  const toCode = state.swapped ? state.base : state.quote;
  const primaryRate = computeRate(state.base, state.quote);
  const convRate = computeRate(fromCode, toCode);

  const heroVal = document.getElementById("seo-hero-rate");
  if (heroVal && primaryRate) {
    heroVal.textContent = `${formatSmartNumber(primaryRate)} ${state.quote}`;
  }

  const inverseVal = document.getElementById("seo-inverse-rate");
  if (inverseVal && primaryRate) {
    inverseVal.textContent = `1 ${state.quote} = ${formatSmartNumber(1 / primaryRate)} ${state.base}`;
  }

  const oldSypNote = document.getElementById("seo-old-syp-note");
  if (oldSypNote && state.quote === "SYP" && primaryRate) {
    const oldVal = Math.round(primaryRate * 100).toLocaleString("en-US");
    oldSypNote.textContent =
      state.lang === "ar"
        ? `تعادل ${oldVal} ليرة سورية قديمة`
        : `Equals ${oldVal} old Syrian Pounds`;
  }

  const fromLbl = document.getElementById("conv-from-code");
  const toLbl = document.getElementById("conv-to-code");
  const outEl = document.getElementById("conv-output");
  const unitHint = document.getElementById("conv-unit-rate");
  if (fromLbl) fromLbl.textContent = fromCode;
  if (toLbl) toLbl.textContent = toCode;
  if (outEl && convRate) {
    const converted = (Number(state.amount) || 0) * convRate;
    outEl.textContent = `${formatSmartNumber(converted)} ${toCode}`;
  }
  if (unitHint && convRate) {
    unitHint.textContent = `1 ${fromCode} = ${formatSmartNumber(convRate)} ${toCode}`;
  }

  const thFrom = document.getElementById("quick-th-from");
  const thTo = document.getElementById("quick-th-to");
  if (thFrom) thFrom.textContent = fromCode;
  if (thTo) thTo.textContent = toCode;
  document.querySelectorAll("[data-quick-qty]").forEach((row) => {
    const qty = Number(row.getAttribute("data-quick-qty"));
    const inCell = row.querySelector("[data-quick-in]");
    const outCell = row.querySelector("[data-quick-out]");
    if (inCell && Number.isFinite(qty)) {
      inCell.textContent = `${new Intl.NumberFormat("en-US").format(qty)} ${fromCode}`;
    }
    if (outCell && convRate && Number.isFinite(qty)) {
      outCell.textContent = `${formatSmartNumber(qty * convRate)} ${toCode}`;
    }
  });

  // Check 24h change & sparkline on the non-USD leg (e.g., SYP, TRY, EGP, BTC, ETH, EUR)
  const assetKey = state.base === "USD" || state.base === "USDT" ? state.quote : state.base;
  renderChangeAndSparkline(assetKey);
}

function renderAll() {
  if (state.mode === "gold" || state.mode === "silver") {
    renderMetalPage();
  } else {
    renderPairPage();
  }
  updateFreshnessLabel();
}

function renderAffiliateSlot() {
  const slot = document.getElementById("native-affiliate-slot");
  if (!slot || !state.country) return;
  const category =
    state.mode !== "pair" ? "gold" : ["USDT", "BTC", "ETH"].includes(state.base) ? "crypto" : "fiat";
  const partners = selectGeoCompliantPartners({
    countryCode: state.country,
    category,
    affiliatesConfig: MONETIZATION_CONFIG.affiliates,
    affiliatesEnabled: AFFILIATES_ENABLED,
    maxCount: 2,
  });
  slot.innerHTML = partners.length > 0 ? renderAffiliateCardsHtml(partners, state.lang === "ar") : "";
  slot.classList.toggle("hidden", partners.length === 0);
}

function applyLanguage(lang, { syncUrl = false } = {}) {
  state.lang = lang === "en" ? "en" : "ar";
  const isAr = state.lang === "ar";
  document.documentElement.lang = state.lang;
  document.documentElement.dir = isAr ? "rtl" : "ltr";

  const nextTitle = document.body.getAttribute(isAr ? "data-title-ar" : "data-title-en");
  if (nextTitle) document.title = nextTitle;

  document.querySelectorAll("[data-ar][data-en]").forEach((el) => {
    const val = el.getAttribute(isAr ? "data-ar" : "data-en");
    if (val !== null) el.textContent = val;
  });

  const btnEn = document.getElementById("btn-lang-en");
  const btnAr = document.getElementById("btn-lang-ar");
  if (btnEn && btnAr) {
    btnEn.setAttribute("data-active", !isAr ? "true" : "false");
    btnEn.setAttribute("aria-pressed", !isAr ? "true" : "false");
    btnAr.setAttribute("data-active", isAr ? "true" : "false");
    btnAr.setAttribute("aria-pressed", isAr ? "true" : "false");
  }

  if (syncUrl) {
    try {
      const nextUrl = new URL(window.location.href);
      nextUrl.searchParams.set("lang", state.lang);
      window.history.replaceState({}, "", nextUrl.toString());
    } catch {
      // Ignore history restrictions
    }
  }

  settingsCtrl?.refreshLabels();
  renderAll();
  renderAffiliateSlot();
}

async function fetchJsonWithTimeout(url, timeoutMs = 5500) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(url, { cache: "no-cache", signal: ctrl.signal });
    if (!resp.ok) return null;
    return await resp.json();
  } catch {
    return null;
  } finally {
    clearTimeout(timer);
  }
}

function hydrateCachedFeedsFirst() {
  try {
    const cachedF = JSON.parse(localStorage.getItem(LS_FEED_KEY) || "null");
    if (cachedF?.fiat) state.feed = cachedF;
  } catch {
    // Keep embedded fallback
  }
  try {
    const cachedC = JSON.parse(localStorage.getItem(LS_CATALOG_KEY) || "null");
    if (cachedC?.meta) state.catalog = cachedC;
  } catch {
    // Keep embedded fallback
  }
}

async function refreshLiveFeeds() {
  let freshFeed = null;
  for (const url of LIVE_FEED_URLS) {
    freshFeed = await fetchJsonWithTimeout(url, 5500);
    if (freshFeed?.fiat && freshFeed.gold) break;
  }
  let freshCat = null;
  for (const url of CATALOG_FEED_URLS) {
    freshCat = await fetchJsonWithTimeout(url, 5500);
    if (freshCat?.meta) break;
  }

  if (freshFeed) {
    state.feed = freshFeed;
    try {
      localStorage.setItem(LS_FEED_KEY, JSON.stringify(freshFeed));
    } catch {
      // Ignore quota errors
    }
  }
  if (freshCat) {
    state.catalog = freshCat;
    try {
      localStorage.setItem(LS_CATALOG_KEY, JSON.stringify(freshCat));
    } catch {
      // Ignore quota errors
    }
  }

  renderAll();
}

function mountSyriaFlagBadges() {
  document.querySelectorAll("[data-syria-flag-slot]").forEach((slot) => {
    slot.innerHTML = getSyriaRevolutionFlagSvg("w-7 h-5 rounded-[3px] shrink-0 shadow-sm ring-1 ring-black/10 inline-block");
  });
}

function initSeoPairPage() {
  enableAsyncGoogleFonts();
  detectVisitorCountry().then((cc) => {
    state.country = cc;
    renderAffiliateSlot();
  });
  const body = document.body;
  state.slug = body.getAttribute("data-seo-slug") || "";
  state.base = (body.getAttribute("data-base") || "USD").toUpperCase();
  state.quote = (body.getAttribute("data-quote") || "SYP").toUpperCase();
  state.mode = body.getAttribute("data-mode") || "pair";
  state.metalKarat = state.mode === "silver" ? "XAG_GRAM" : "GRAM_21K";

  hydrateCachedFeedsFirst();

  // Strictly follow URL language (never let stored localStorage override an Arabic URL)
  const initialLang = resolveUrlFirstLang("ar");
  settingsCtrl = bindSiteSettingsMenu({ getLang: () => state.lang });

  mountSyriaFlagBadges();
  applyLanguage(initialLang, { syncUrl: false });

  document.getElementById("btn-lang-en")?.addEventListener("click", () => applyLanguage("en", { syncUrl: true }));
  document.getElementById("btn-lang-ar")?.addEventListener("click", () => applyLanguage("ar", { syncUrl: true }));

  const amtInput = document.getElementById("conv-amount");
  if (amtInput) {
    amtInput.addEventListener("input", () => {
      const v = Number(amtInput.value);
      state.amount = Number.isFinite(v) && v >= 0 ? v : 0;
      renderAll();
    });
  }

  document.getElementById("conv-swap")?.addEventListener("click", () => {
    state.swapped = !state.swapped;
    renderAll();
  });

  document.getElementById("metal-karat-select")?.addEventListener("change", (e) => {
    state.metalKarat = e.target.value;
    renderAll();
  });

  document.querySelectorAll("[data-metal-ccy-switch]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const next = btn.getAttribute("data-metal-ccy-switch");
      if (next) {
        state.metalCurrency = next;
        renderAll();
      }
    });
  });

  document.querySelectorAll("[data-chip-amount]").forEach((chip) => {
    chip.addEventListener("click", () => {
      const val = Number(chip.getAttribute("data-chip-amount"));
      if (Number.isFinite(val)) {
        state.amount = val;
        if (amtInput) amtInput.value = String(val);
        renderAll();
      }
    });
  });

  refreshLiveFeeds();
  setInterval(refreshLiveFeeds, 60000);
  setInterval(updateFreshnessLabel, 30000);
}

if (typeof document !== "undefined") {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initSeoPairPage);
  } else {
    initSeoPairPage();
  }
}
