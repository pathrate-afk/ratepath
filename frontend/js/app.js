/**
 * RatePath (ريت باث) — Institutional Terminal Application Controller
 * Connects `/frontend/public/live_feed.json` to Single-Input BigInt Converter,
 * Instant EN/AR Switcher, Wake-Lock, PWA Offline Cache, Telegram WebApp,
 * Dynamic Affiliate CTAs, Canvas PNG Quote Card, and VIP Price Alerts.
 */

import {
  buildAssetCatalog,
  computeTickDeltas,
  convertAllAssets,
  parseDecimalToScaled,
} from "./decimal-math.js";
import { TRANSLATIONS, updateSeoJsonLd } from "./i18n.js";
import {
  downloadCanvasAsPng,
  renderQuoteCardCanvas,
  shareCanvasPng,
} from "./quote-card.js";
import { getSyriaRevolutionFlagSvg } from "./syria-flag.js";
import {
  addAssetToWorkspace,
  isWorkspaceCustomized,
  loadWorkspaceFromTelegramCloud,
  loadWorkspaceLocal,
  mergeWorkspaces,
  moveAssetByDelta,
  pinAssetToTop,
  removeAssetFromWorkspace,
  reorderAssetBefore,
  resetWorkspaceDefaults,
  saveWorkspaceLocal,
} from "./workspace.js";
import {
  ensureFreshSession,
  fetchCloudLayout,
  isCloudSyncConfigured,
  sendEmailOtp,
  signOutCloudSync,
  upsertCloudLayout,
  verifyEmailOtp,
} from "./auth_sync.js";
import {
  PARTNER_GEO_RULES,
  detectVisitorCountry,
  renderAffiliateCardsHtml,
  selectGeoCompliantPartners,
  selectNativeAffiliateCards,
} from "./affiliates.js";
import { createAssetDetailController } from "./asset-detail.js";
import { createQuantAndBotController } from "./quant_and_bot.js";
import { formatLocalTime } from "./site-chrome.js";
import {
  FALLBACK_CATALOG_SNAPSHOT,
  FALLBACK_FEED_SNAPSHOT,
} from "./fallback-snapshot.js";
import {
  AFFILIATES_ENABLED,
  CATALOG_FEED_URL,
  CMC_SEARCH_API_URL,
  FEATURE_FLAGS,
  LIVE_FEED_URL,
  MONETIZATION_CONFIG,
  PUBLIC_SITE_URL,
} from "../monetization.config.js";

const STORAGE_KEYS = {
  LANG: "ratepath_lang",
  THEME: "ratepath_theme_v1",
  VIEW_MODE: "ratepath_view_mode_v1",
  FEED_CACHE: "ratepath_cached_feed_v1",
  FEED_FETCHED_AT: "ratepath_feed_fetched_at_v1",
  CATALOG_CACHE: "ratepath_cached_catalog_v1",
  PREV_FEED: "ratepath_prev_feed_v1",
  ALERTS: "ratepath_vip_alerts_v1",
  WATCHLIST_STARS: "ratepath_watchlist_stars_v1",
};

const DEFAULT_FEED_ENDPOINTS = [
  "./public/live_feed.json",
  "/frontend/public/live_feed.json",
  "./live_feed.json",
];

const DEFAULT_CATALOG_ENDPOINTS = [
  "./public/catalog_feed.json",
  "/frontend/public/catalog_feed.json",
  "./catalog_feed.json",
];

function resolveFeedEndpoints() {
  const customUrl = String(
    LIVE_FEED_URL || MONETIZATION_CONFIG?.LIVE_FEED_URL || MONETIZATION_CONFIG?.cloudFeedUrl || ""
  ).trim();
  if (/^https?:\/\//i.test(customUrl)) {
    return [customUrl, ...DEFAULT_FEED_ENDPOINTS];
  }
  return DEFAULT_FEED_ENDPOINTS;
}

function resolveCatalogEndpoints() {
  const customUrl = String(
    CATALOG_FEED_URL || MONETIZATION_CONFIG?.CATALOG_FEED_URL || ""
  ).trim();
  if (/^https?:\/\//i.test(customUrl)) {
    return [customUrl, ...DEFAULT_CATALOG_ENDPOINTS];
  }
  return DEFAULT_CATALOG_ENDPOINTS;
}

function resolveInitialLang() {
  const path = (window.location.pathname || "").toLowerCase();
  const urlLang = (new URLSearchParams(window.location.search).get("lang") || "").toLowerCase();
  if (urlLang === "ar" || path === "/ar" || path.startsWith("/ar/")) {
    try {
      localStorage.setItem(STORAGE_KEYS.LANG, "ar");
    } catch {
      // Ignore storage failures
    }
    return "ar";
  }
  if (urlLang === "en" || path === "/en" || path.startsWith("/en/")) {
    try {
      localStorage.setItem(STORAGE_KEYS.LANG, "en");
    } catch {
      // Ignore storage failures
    }
    return "en";
  }
  try {
    const saved = localStorage.getItem(STORAGE_KEYS.LANG);
    if (saved === "ar" || saved === "en") return saved;
  } catch {
    // Ignore storage failures
  }
  return "ar";
}

const state = {
  lang: resolveInitialLang(),
  theme: (() => {
    try {
      return localStorage.getItem(STORAGE_KEYS.THEME) === "dark" ? "dark" : "light";
    } catch {
      return "light";
    }
  })(),
  workspaceView: "board",
  amount: "100",
  baseAssetId: "USD",
  targetAssetId: resolveInitialLang() === "ar" ? "SYP" : "EUR",
  selectedChartAssetId: "XAU_OZ",
  selectedChartTf: "1d",
  chartHistoryCache: new Map(),
  lastRenderedRates: {},
  latestQuantData: null,
  mobileTab: "rates",
  deviceProfile: "desktop",
  isOffline: false,
  feedFromCache: false,
  sectionAvailable: {
    funding: true,
    quant: true,
    news: true,
  },
  wakeLockSentinel: null,
  wakeLockActive: false,
  feed: null,
  catalogFeed: null,
  catalog: null,
  previousCatalog: null,
  tickDeltas: {},
  conversionResult: null,
  alerts: loadStoredAlerts(),
  workspace: loadWorkspaceLocal(),
  editMode: false,
  workspaceFilter: "all",
  pickerTab: "all",
  pickerQuery: "",
  pickerRemoteResults: [],
  pickerRemoteLoading: false,
  authSession: null,
  pendingOtpEmail: "",
  visitorCountry: "GLOBAL",
  expandedMobileIds: new Set(),
  sessionPrevFeed: null,
  lastVisitDismissed: false,
  settingsMenuOpen: false,
  starredIds: (() => {
    try {
      const raw = localStorage.getItem("ratepath_watchlist_stars_v1");
      const parsed = raw ? JSON.parse(raw) : [];
      return Array.isArray(parsed) ? new Set(parsed.map(String)) : new Set();
    } catch {
      return new Set();
    }
  })(),
};

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeHref(url) {
  const s = String(url || "").trim();
  const fallback = `${String(PUBLIC_SITE_URL || "https://ratepathlive.com").replace(/\/+$/, "")}/`;
  return /^https?:\/\//i.test(s) ? s : fallback;
}

function loadStoredAlerts() {
  try {
    const raw = localStorage.getItem(STORAGE_KEYS.ALERTS);
    const parsed = raw ? JSON.parse(raw) : [];
    return Array.isArray(parsed) ? parsed : [];
  } catch {
    return [];
  }
}

function saveStoredAlerts() {
  try {
    localStorage.setItem(STORAGE_KEYS.ALERTS, JSON.stringify(state.alerts));
  } catch {
    // Ignore storage quota errors
  }
}

function triggerTelegramHaptic(style = "light") {
  try {
    const tg = window.Telegram?.WebApp;
    if (tg?.HapticFeedback?.impactOccurred) {
      tg.HapticFeedback.impactOccurred(style);
    }
  } catch {
    // Non-Telegram browser
  }
}

let toastTimer = null;
function showToast(message) {
  const toastEl = document.getElementById("toast-notification");
  const toastMsgEl = document.getElementById("toast-message");
  if (!toastEl || !toastMsgEl) return;
  toastMsgEl.textContent = message;
  toastEl.classList.remove("opacity-0", "pointer-events-none", "translate-y-3");
  toastEl.classList.add("opacity-100", "translate-y-0");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    toastEl.classList.add("opacity-0", "pointer-events-none", "translate-y-3");
    toastEl.classList.remove("opacity-100", "translate-y-0");
  }, 3200);
}

// ---------------------------------------------------------------------------
// 1. Telegram Mini App & Offline-First PWA Registration
// ---------------------------------------------------------------------------

function enableAsyncGoogleFonts() {
  const link = document.getElementById("rp-google-fonts");
  if (link && link.media !== "all") {
    link.media = "all";
  }
}

function applyTelegramWebAppTheme() {
  const tg = window.Telegram?.WebApp;
  if (!tg) return;
  try {
    tg.ready();
    tg.expand();
    const bgHex = state.theme === "dark" ? "#131B26" : "#F5F4EF";
    if (typeof tg.setHeaderColor === "function") tg.setHeaderColor(bgHex);
    if (typeof tg.setBackgroundColor === "function") tg.setBackgroundColor(bgHex);
    const tgLang = tg.initDataUnsafe?.user?.language_code;
    if (!localStorage.getItem(STORAGE_KEYS.LANG) && tgLang?.startsWith("ar")) {
      state.lang = "ar";
    }
  } catch (err) {
    console.warn("Telegram WebApp initialization warning:", err);
  }
}

function initTelegramMiniApp() {
  if (window.Telegram?.WebApp) {
    applyTelegramWebAppTheme();
    return;
  }
  const inTelegramWebView =
    window.location.hash.includes("tgWebApp") ||
    window.location.search.includes("tgWebApp") ||
    /Telegram/i.test(navigator.userAgent || "") ||
    Boolean(window.TelegramWebviewProxy);
  if (!inTelegramWebView) return;

  const script = document.createElement("script");
  script.src = "https://telegram.org/js/telegram-web-app.js";
  script.async = true;
  script.addEventListener("load", applyTelegramWebAppTheme, { once: true });
  document.head.appendChild(script);
}

function registerServiceWorker() {
  if (!("serviceWorker" in navigator) || !window.location.protocol.startsWith("http")) {
    return;
  }
  const host = window.location.hostname;
  const isLocal = host === "localhost" || host === "127.0.0.1" || host === "[::1]";
  if (isLocal) {
    // Bypass SW caching on localhost and clear any stale local SW registrations
    navigator.serviceWorker
      .getRegistrations()
      .then((regs) => Promise.all(regs.map((r) => r.unregister())))
      .catch(() => {});
    return;
  }
  const hadController = Boolean(navigator.serviceWorker.controller);
  navigator.serviceWorker.addEventListener("controllerchange", () => {
    if (!hadController) return;
    try {
      if (sessionStorage.getItem("rp_sw_reloaded_v30")) return;
      sessionStorage.setItem("rp_sw_reloaded_v30", "1");
    } catch {
      // Ignore storage failures
    }
    window.location.reload();
  });
  navigator.serviceWorker
    .register("./sw.js?v=20261222_v1", { updateViaCache: "none" })
    .then((reg) => reg.update?.())
    .catch(() => {});
}

// ---------------------------------------------------------------------------
// 2. Screen Wake-Lock Controller
// ---------------------------------------------------------------------------

async function toggleWakeLock() {
  const t = TRANSLATIONS[state.lang];
  if (!("wakeLock" in navigator)) {
    showToast(t.wakeLockUnsupported);
    renderWakeLockButton();
    return;
  }

  try {
    if (state.wakeLockSentinel) {
      await state.wakeLockSentinel.release();
      state.wakeLockSentinel = null;
      state.wakeLockActive = false;
      showToast(state.lang === "ar" ? "تم إيقاف تثبيت إضاءة الشاشة" : "Screen Wake-Lock released");
    } else {
      const sentinel = await navigator.wakeLock.request("screen");
      state.wakeLockSentinel = sentinel;
      state.wakeLockActive = true;
      sentinel.addEventListener("release", () => {
        state.wakeLockActive = false;
        state.wakeLockSentinel = null;
        renderWakeLockButton();
      });
      showToast(state.lang === "ar" ? "تم تثبيت إضاءة الشاشة لمتابعة السوق" : "Screen Wake-Lock active");
    }
  } catch {
    state.wakeLockActive = false;
    showToast(t.wakeLockUnsupported);
  }
  renderWakeLockButton();
}

function renderWakeLockButton() {
  const btn = document.getElementById("btn-wake-lock");
  const label = document.getElementById("wake-lock-label");
  if (!btn || !label) return;
  const t = TRANSLATIONS[state.lang];
  if (!("wakeLock" in navigator)) {
    label.textContent = t.wakeLockUnsupported;
    btn.setAttribute("aria-pressed", "false");
    return;
  }
  label.textContent = state.wakeLockActive ? t.wakeLockOn : t.wakeLockOff;
  btn.setAttribute("aria-pressed", state.wakeLockActive ? "true" : "false");
  btn.classList.toggle("border-amber-400/70", state.wakeLockActive);
  btn.classList.toggle("bg-amber-500/15", state.wakeLockActive);
  btn.classList.toggle("text-amber-300", state.wakeLockActive);
}

// ---------------------------------------------------------------------------
// 3. Feed Loader (Instant Cached First-Paint + Timeout-Guarded Live Refresh)
// ---------------------------------------------------------------------------

async function fetchJsonWithTimeout(url, timeoutMs = 4500) {
  const controller = typeof AbortController !== "undefined" ? new AbortController() : null;
  const timer = controller ? setTimeout(() => controller.abort(), timeoutMs) : null;
  try {
    const resp = await fetch(`${url}?t=${Date.now()}`, {
      cache: "no-store",
      ...(controller ? { signal: controller.signal } : {}),
    });
    if (resp.ok) {
      return await resp.json();
    }
    return null;
  } catch {
    return null;
  } finally {
    if (timer) clearTimeout(timer);
  }
}

function bootstrapInitialSnapshot() {
  let cachedFeed = null;
  let cachedCatalog = null;
  let prevFeed = null;
  try {
    const rawF = localStorage.getItem(STORAGE_KEYS.FEED_CACHE);
    if (rawF) cachedFeed = JSON.parse(rawF);
  } catch {
    // Ignore storage errors
  }
  try {
    const rawC = localStorage.getItem(STORAGE_KEYS.CATALOG_CACHE);
    if (rawC) cachedCatalog = JSON.parse(rawC);
  } catch {
    // Ignore storage errors
  }
  try {
    const rawP = localStorage.getItem(STORAGE_KEYS.PREV_FEED);
    if (rawP) prevFeed = JSON.parse(rawP);
  } catch {
    // Ignore storage errors
  }

  state.sessionPrevFeed = prevFeed;
  state.feed = cachedFeed || FALLBACK_FEED_SNAPSHOT;
  state.catalogFeed = cachedCatalog || FALLBACK_CATALOG_SNAPSHOT;
  state.feedFromCache = true;
  rebuildCatalogFromState();
  recomputeAndRenderAll();
}

function formatCurrentLocalTime(lang = state.lang) {
  return formatLocalTime(new Date(), lang);
}

async function fetchCatalogFeed() {
  let loadedCatalog = null;
  for (const url of resolveCatalogEndpoints()) {
    const data = await fetchJsonWithTimeout(url, 4500);
    if (data && typeof data === "object" && (data.fiat || data.crypto || data.metals)) {
      loadedCatalog = data;
      break;
    }
  }
  if (loadedCatalog) {
    try {
      localStorage.setItem(STORAGE_KEYS.CATALOG_CACHE, JSON.stringify(loadedCatalog));
    } catch {
      // Catalog may exceed tight quota on old mobile WebViews; keep in memory
    }
    return loadedCatalog;
  }
  try {
    const cached = localStorage.getItem(STORAGE_KEYS.CATALOG_CACHE);
    return cached ? JSON.parse(cached) : FALLBACK_CATALOG_SNAPSHOT;
  } catch {
    return FALLBACK_CATALOG_SNAPSHOT;
  }
}

function resolveInitialAssetParam() {
  try {
    const raw = (new URLSearchParams(window.location.search).get("asset") || "").trim().toUpperCase();
    if (!raw) return null;
    if (raw === "XAU" || raw === "GOLD") return "XAU_OZ";
    if (raw === "XAG" || raw === "SILVER") return "XAG_OZ";
    return raw;
  } catch {
    return null;
  }
}

const INITIAL_DEEP_LINK_ASSET = resolveInitialAssetParam();
let deepLinkAssetApplied = false;

function rebuildCatalogFromState() {
  if (!state.feed) return;
  const prevRaw = localStorage.getItem(STORAGE_KEYS.PREV_FEED);
  const prevFeed = prevRaw ? JSON.parse(prevRaw) : null;

  state.catalog = buildAssetCatalog(
    state.feed,
    state.catalogFeed,
    state.workspace?.added_custom_assets || {}
  );
  state.previousCatalog = prevFeed ? buildAssetCatalog(prevFeed, state.catalogFeed) : null;
  state.tickDeltas = computeTickDeltas(state.catalog, state.previousCatalog);

  if (!deepLinkAssetApplied && INITIAL_DEEP_LINK_ASSET) {
    const directMatch = state.catalog.byId[INITIAL_DEEP_LINK_ASSET];
    const codeMatch = directMatch
      ? directMatch
      : state.catalog.allSearchable.find((item) => item.code === INITIAL_DEEP_LINK_ASSET);
    if (codeMatch) {
      state.baseAssetId = codeMatch.id;
      deepLinkAssetApplied = true;
    }
  }

  if (!state.catalog.byId[state.baseAssetId]) {
    state.baseAssetId = "USD";
  }
}

async function fetchLiveFeed() {
  let loadedFeed = null;
  let fromOfflineCache = false;

  const catalogPromise = fetchCatalogFeed();

  for (const url of resolveFeedEndpoints()) {
    const data = await fetchJsonWithTimeout(url, 4500);
    if (data && typeof data === "object" && (data.fiat || data.gold || data.crypto)) {
      loadedFeed = data;
      break;
    }
  }

  const loadedCatalog = await catalogPromise;
  if (loadedCatalog) {
    state.catalogFeed = loadedCatalog;
  }

  if (!loadedFeed) {
    try {
      const cachedRaw = localStorage.getItem(STORAGE_KEYS.FEED_CACHE);
      loadedFeed = cachedRaw ? JSON.parse(cachedRaw) : FALLBACK_FEED_SNAPSHOT;
    } catch {
      loadedFeed = FALLBACK_FEED_SNAPSHOT;
    }
    fromOfflineCache = true;
  } else {
    try {
      const existingCached = localStorage.getItem(STORAGE_KEYS.FEED_CACHE);
      const loadedStr = JSON.stringify(loadedFeed);
      if (existingCached && existingCached !== loadedStr) {
        localStorage.setItem(STORAGE_KEYS.PREV_FEED, existingCached);
        if (!state.sessionPrevFeed) {
          try {
            state.sessionPrevFeed = JSON.parse(existingCached);
          } catch {
            // Ignore corrupt prior cache
          }
        }
      }
      localStorage.setItem(STORAGE_KEYS.FEED_CACHE, loadedStr);
      localStorage.setItem(STORAGE_KEYS.FEED_FETCHED_AT, String(Date.now()));
    } catch {
      // Ignore storage quota errors
    }
  }

  state.isOffline = fromOfflineCache || !navigator.onLine;
  state.feedFromCache = fromOfflineCache;
  state.feed = loadedFeed;
  rebuildCatalogFromState();

  recomputeAndRenderAll();
  evaluateLocalPriceAlerts();
}

// ---------------------------------------------------------------------------
// 4. Instant Bilingual (EN LTR / AR RTL) & Zero-CLS Rendering
// ---------------------------------------------------------------------------

function applyLanguageAttributes() {
  const htmlEl = document.documentElement;
  const isAr = state.lang === "ar";
  htmlEl.setAttribute("lang", isAr ? "ar" : "en");
  htmlEl.setAttribute("dir", isAr ? "rtl" : "ltr");

  const t = TRANSLATIONS[state.lang];
  document.title = isAr
    ? "ريت باث (RatePath) | محول العملات المباشر، سعر الذهب اليوم (الدولار مقابل الليرة السورية والتركية والمصري) والكريبتو"
    : "RatePath (ريت باث) | Live Currency Converter, Gold Price Today (USD to SYP, TRY, EGP) & Crypto Funding Rates";
  const metaDesc = document.querySelector('meta[name="description"]');
  if (metaDesc) {
    metaDesc.setAttribute(
      "content",
      isAr
        ? "محول العملات المباشر وسعر الذهب والفضة اليوم (عيار 24 و21 و18)، سعر الدولار مقابل الليرة السورية والتركية والجنيه المصري واليورو والريال، وأسعار بيتكوين وإيثيريوم وتيثر وفروق التمويل."
        : "Live currency converter, gold & silver price today (24K/21K/18K), real-time USD to SYP, TRY, EGP, EUR, SAR, AED, BTC, ETH, SOL, USDT & 8h crypto funding rates."
    );
  }

  document.querySelectorAll("[data-i18n]").forEach((el) => {
    const key = el.getAttribute("data-i18n");
    if (key && typeof t[key] === "string") {
      el.textContent = t[key];
    }
  });

  document.querySelectorAll("[data-i18n-title]").forEach((el) => {
    const key = el.getAttribute("data-i18n-title");
    if (key && typeof t[key] === "string") {
      el.setAttribute("title", t[key]);
    }
  });

  const btnEn = document.getElementById("btn-lang-en");
  const btnAr = document.getElementById("btn-lang-ar");
  if (btnEn && btnAr) {
    btnEn.setAttribute("data-active", !isAr ? "true" : "false");
    btnEn.setAttribute("aria-pressed", !isAr ? "true" : "false");
    btnAr.setAttribute("data-active", isAr ? "true" : "false");
    btnAr.setAttribute("aria-pressed", isAr ? "true" : "false");
  }

  const settingsBtn = document.getElementById("btn-header-settings");
  if (settingsBtn) {
    settingsBtn.setAttribute("aria-label", isAr ? "إعدادات العرض والمزامنة" : "Display and sync settings");
    settingsBtn.setAttribute("title", isAr ? "الإعدادات" : "Settings");
  }
  const dismissLastVisitBtn = document.getElementById("btn-dismiss-last-visit");
  if (dismissLastVisitBtn) {
    dismissLastVisitBtn.setAttribute("aria-label", isAr ? "إغلاق" : "Dismiss");
  }

  renderDailyHabitPill(state.latestQuantData);
  renderWakeLockButton();
}

function renderDailyHabitPill(quantData = state.latestQuantData) {
  if (quantData) state.latestQuantData = quantData;
  const isAr = state.lang === "ar";
  const hour = new Date().getHours();
  const isEvening = hour >= 18 || hour < 5;
  const icon = isEvening ? "🌙" : "☀️";

  const sypItem = state.catalog?.byId?.SYP;
  const g21Item = state.catalog?.byId?.GRAM_21K;
  const btcItem = state.catalog?.byId?.BTC;
  const parts = [];

  if (sypItem) {
    const sypPricing = computeRowPricingModel(sypItem);
    const sypChg = parseRealChange24h(sypItem.change24hPct);
    if (sypChg !== null && Math.abs(sypChg) >= 0.15) {
      const sign = sypChg > 0 ? "+" : "";
      parts.push(
        isAr
          ? `الليرة السورية ${sign}${sypChg.toFixed(1)}% (${sypPricing.midDisplay} ل.س)`
          : `Syrian Pound ${sign}${sypChg.toFixed(1)}% (${sypPricing.midDisplay} SYP)`
      );
    } else if (sypPricing.midNum > 0) {
      parts.push(
        isAr
          ? `الليرة السورية مستقرة عند ${sypPricing.midDisplay} ل.س`
          : `Syrian Pound steady at ${sypPricing.midDisplay} SYP`
      );
    }
  }

  if (g21Item) {
    const g21Pricing = computeRowPricingModel(g21Item);
    const g21Chg = parseRealChange24h(g21Item.change24hPct);
    if (g21Chg !== null && Math.abs(g21Chg) >= 0.05) {
      const sign = g21Chg > 0 ? "+" : "";
      parts.push(
        isAr
          ? `الذهب ${sign}${g21Chg.toFixed(1)}% (عيار 21 عند ${g21Pricing.midDisplay})`
          : `Gold ${sign}${g21Chg.toFixed(1)}% (21K at ${g21Pricing.midDisplay})`
      );
    } else if (g21Pricing.midNum > 0) {
      parts.push(
        isAr
          ? `الذهب عيار 21 عند ${g21Pricing.midDisplay} للغرام`
          : `Gold 21K at ${g21Pricing.midDisplay}/g`
      );
    }
  }

  if (btcItem) {
    const btcChg = parseRealChange24h(btcItem.change24hPct);
    if (btcChg !== null && Math.abs(btcChg) >= 0.1) {
      const sign = btcChg > 0 ? "+" : "";
      parts.push(
        isAr
          ? `بيتكوين ${sign}${btcChg.toFixed(1)}% اليوم`
          : `Bitcoin ${sign}${btcChg.toFixed(1)}% today`
      );
    }
  }

  const fullText = parts.length
    ? isAr
      ? parts.join("، ")
      : parts.join(", ")
    : isAr
    ? "أسعار العملات والذهب محدثة ومستقرة اليوم."
    : "Live currency and gold rates are steady today.";

  const ic = document.getElementById("daily-habit-icon");
  const tx = document.getElementById("daily-habit-text");
  if (ic) ic.textContent = icon;
  if (tx) tx.textContent = fullText;
}

function renderStatusAndTopTicker() {
  if (!state.feed || !state.catalog) return;
  const t = TRANSLATIONS[state.lang];

  const statusText = document.getElementById("status-text");
  const statusDot = document.getElementById("status-dot");
  const statusBadge = document.getElementById("status-badge");
  const updatedEl = document.getElementById("last-updated-time");

  const generatedMs = Date.parse(state.feed.meta?.generated_at || "");
  const fetchedMs = Number(localStorage.getItem(STORAGE_KEYS.FEED_FETCHED_AT) || 0);
  const refMs = Number.isFinite(generatedMs) ? generatedMs : fetchedMs || Date.now();
  const ageMinutes = Math.max(0, Math.floor((Date.now() - refMs) / 60000));
  const isStale = ageMinutes > 30;
  const healthy = !state.isOffline && !state.feedFromCache && state.feed.meta?.status === "healthy" && !isStale;
  if (statusText) {
    if (state.isOffline || state.feedFromCache) {
      statusText.textContent =
        ageMinutes >= 1 ? t.delayedFeed.replace("{m}", String(ageMinutes)) : t.offlineMode;
    } else if (isStale) {
      statusText.textContent = t.delayedFeed.replace("{m}", String(ageMinutes));
    } else {
      statusText.textContent = t.liveHealthy;
    }
  }
  if (statusDot) {
    statusDot.className = healthy
      ? "w-2 h-2 rounded-full bg-emerald-400 animate-pulse"
      : "w-2 h-2 rounded-full bg-amber-400";
  }
  if (statusBadge) {
    statusBadge.className = healthy
      ? "inline-flex items-center gap-1.5 px-2 sm:px-2.5 py-1 rounded-full text-[11px] font-semibold whitespace-nowrap shrink-0 bg-emerald-500/10 text-emerald-300 border border-emerald-500/30"
      : "inline-flex items-center gap-1.5 px-2 sm:px-2.5 py-1 rounded-full text-[11px] font-semibold whitespace-nowrap shrink-0 bg-amber-500/10 text-amber-300 border border-amber-500/30";
  }
  if (updatedEl) {
    updatedEl.textContent = formatCurrentLocalTime(state.lang);
  }

  const tickerContainer = document.getElementById("top-live-ticker");
  if (!tickerContainer) return;

  const tickerIds = ["XAU_OZ", "GRAM_21K", "XAG_OZ", "BTC", "ETH", "EUR", "SAR", "AED", "EGP", "TRY", "SYP"];
  tickerContainer.innerHTML = tickerIds
    .map((id) => {
      const item = state.catalog.byId[id];
      if (!item) return "";
      const tick = state.tickDeltas[id] || { pctStr: "0.00%", direction: "neutral" };
      // Prefer real 24h change (CoinMarketCap) when available; hide meaningless 0.00% pills
      const chg24 = item.change24hPct && item.change24hPct !== "0.00" ? item.change24hPct : null;
      const delta = chg24
        ? {
            pctStr: `${chg24}%`,
            direction: chg24.startsWith("-") ? "bearish" : "bullish",
          }
        : tick;
      const showPct = delta.pctStr !== "0.00%";
      const badgeColor =
        delta.direction === "bullish"
          ? "text-emerald-400 bg-emerald-500/10 border-emerald-500/25"
          : delta.direction === "bearish"
          ? "text-rose-400 bg-rose-500/10 border-rose-500/25"
          : "text-slate-300 bg-slate-800/80 border-slate-700/60";
      const arrow =
        delta.direction === "bullish" ? "▲" : delta.direction === "bearish" ? "▼" : "•";
      const flagHtml =
        id === "SYP"
          ? getSyriaRevolutionFlagSvg("w-[18px] h-[12px] rounded-[2px] shrink-0 ring-1 ring-white/20")
          : "";
      const pctHtml = showPct
        ? `<span class="text-[10px] font-semibold px-1.5 py-0.5 rounded border font-mono ${badgeColor}" dir="ltr">${arrow} ${escapeHtml(delta.pctStr.replace(/^\+/, ""))}</span>`
        : "";

      return `
        <button type="button" data-select-asset="${escapeHtml(id)}"
          class="shrink-0 inline-flex items-center gap-2 px-3 py-1 rounded-lg bg-slate-900/80 hover:bg-slate-800/90 border border-slate-800 hover:border-amber-500/40 transition-colors cursor-pointer whitespace-nowrap">
          ${flagHtml}
          <span class="text-xs font-bold text-amber-300 font-mono" dir="ltr">${escapeHtml(item.pairLabel)}</span>
          <span class="text-xs font-bold text-white font-mono tabular-nums" dir="ltr">${escapeHtml(item.spotDisplay)}</span>
          ${pctHtml}
        </button>
      `;
    })
    .join("");
}

function applyTheme(theme = state.theme) {
  const normalized = theme === "dark" ? "dark" : "light";
  state.theme = normalized;
  const htmlEl = document.documentElement;
  htmlEl.dataset.theme = normalized;
  htmlEl.classList.toggle("dark", normalized === "dark");
  const themeMeta = document.querySelector('meta[name="theme-color"]');
  if (themeMeta) {
    themeMeta.setAttribute("content", normalized === "dark" ? "#131B26" : "#F5F4EF");
  }
  const iconEl = document.getElementById("theme-toggle-icon");
  if (iconEl) {
    iconEl.textContent = normalized === "dark" ? "☀️" : "🌙";
  }
  const labelEl = document.getElementById("theme-toggle-label");
  if (labelEl) {
    const t = TRANSLATIONS[state.lang] || TRANSLATIONS.en;
    labelEl.textContent = normalized === "dark" ? t.menuThemeLight : t.menuThemeDark;
  }
  const btn = document.getElementById("btn-toggle-theme");
  if (btn) {
    btn.setAttribute(
      "aria-label",
      normalized === "dark"
        ? state.lang === "ar"
          ? "التبديل إلى الوضع النهاري المريح"
          : "Switch to light mode"
        : state.lang === "ar"
        ? "التبديل إلى الوضع المسائي الداكن"
        : "Switch to dark mode"
    );
  }
  try {
    localStorage.setItem(STORAGE_KEYS.THEME, normalized);
  } catch {
    // Ignore storage failures
  }
}

function renderConverterBaseFlag() {
  const flagSlot = document.getElementById("converter-base-flag");
  if (flagSlot) {
    if (state.baseAssetId === "SYP") {
      flagSlot.innerHTML = getSyriaRevolutionFlagSvg("w-[27px] h-[18px] rounded-[3px] shrink-0 ring-1 ring-white/20");
      flagSlot.classList.remove("hidden");
      flagSlot.classList.add("inline-flex");
    } else {
      flagSlot.innerHTML = "";
      flagSlot.classList.add("hidden");
      flagSlot.classList.remove("inline-flex");
    }
  }
  const targetSlot = document.getElementById("converter-target-flag");
  if (targetSlot) {
    if (state.targetAssetId === "SYP") {
      targetSlot.innerHTML = getSyriaRevolutionFlagSvg("w-[27px] h-[18px] rounded-[3px] shrink-0 ring-1 ring-white/20");
      targetSlot.classList.remove("hidden");
      targetSlot.classList.add("inline-flex");
    } else {
      targetSlot.innerHTML = "";
      targetSlot.classList.add("hidden");
      targetSlot.classList.remove("inline-flex");
    }
  }
}

function renderAlertAssetFlag() {
  const flagSlot = document.getElementById("alert-asset-flag");
  const alertSelect = document.getElementById("alert-asset-select");
  if (!flagSlot || !alertSelect) return;
  if (alertSelect.value === "SYP") {
    flagSlot.innerHTML = getSyriaRevolutionFlagSvg("w-[21px] h-[14px] rounded-[2px] shrink-0 ring-1 ring-white/20");
    flagSlot.classList.remove("hidden");
    flagSlot.classList.add("inline-flex");
  } else {
    flagSlot.innerHTML = "";
    flagSlot.classList.add("hidden");
    flagSlot.classList.remove("inline-flex");
  }
}

function getLocalizedAssetName(asset) {
  const t = TRANSLATIONS[state.lang] || TRANSLATIONS.en;
  if (t.assets[asset.id]) return t.assets[asset.id];
  return state.lang === "ar"
    ? asset.nameAr || asset.nameEn || asset.code
    : asset.nameEn || asset.code;
}

function getActiveWorkspaceAssets() {
  if (!state.catalog) return [];
  const ids = Array.isArray(state.workspace?.ordered_ids) ? state.workspace.ordered_ids : [];
  return ids.map((id) => state.catalog.byId[id]).filter(Boolean);
}

function formatOptionLabel(asset, name) {
  if (asset.id === "SYP") {
    return state.lang === "ar" ? `ل.س — ${name}` : `SYP — ${name}`;
  }
  return `${asset.code} — ${name}`;
}

function populateAssetSelectors() {
  if (!state.catalog) return;
  const convSelect = document.getElementById("converter-asset-select");
  const alertSelect = document.getElementById("alert-asset-select");

  // Converter includes all active visitor workspace assets (in their exact order) + base asset
  const activeAssets = getActiveWorkspaceAssets();
  const selectorAssets = activeAssets.length > 0 ? [...activeAssets] : [...state.catalog.ordered];
  if (!selectorAssets.some((a) => a.id === state.baseAssetId) && state.catalog.byId[state.baseAssetId]) {
    selectorAssets.unshift(state.catalog.byId[state.baseAssetId]);
  }
  if (!selectorAssets.some((a) => a.id === "USD") && state.catalog.byId.USD) {
    selectorAssets.push(state.catalog.byId.USD);
  }

  const optionsHtml = selectorAssets
    .map((asset) => {
      const name = getLocalizedAssetName(asset);
      const selected = asset.id === state.baseAssetId ? "selected" : "";
      const label = formatOptionLabel(asset, name);
      return `<option value="${escapeHtml(asset.id)}" ${selected}>${escapeHtml(label)}</option>`;
    })
    .join("");

  if (convSelect) {
    convSelect.innerHTML = optionsHtml;
    convSelect.value = state.baseAssetId;
  }

  // Ensure target asset exists and differs from base asset
  if (!state.catalog.byId[state.targetAssetId] || state.targetAssetId === state.baseAssetId) {
    const preferred =
      state.baseAssetId === "USD"
        ? state.lang === "ar"
          ? "SYP"
          : "EUR"
        : "USD";
    state.targetAssetId = state.catalog.byId[preferred] ? preferred : selectorAssets.find((a) => a.id !== state.baseAssetId)?.id || "USD";
  }

  const targetSelect = document.getElementById("converter-target-select");
  if (targetSelect) {
    targetSelect.innerHTML = selectorAssets
      .map((asset) => {
        const name = getLocalizedAssetName(asset);
        const selected = asset.id === state.targetAssetId ? "selected" : "";
        return `<option value="${escapeHtml(asset.id)}" ${selected}>${escapeHtml(formatOptionLabel(asset, name))}</option>`;
      })
      .join("");
    targetSelect.value = state.targetAssetId;
  }

  const chartSelect = document.getElementById("chart-pair-select");
  if (chartSelect) {
    if (!state.catalog.byId[state.selectedChartAssetId]) {
      state.selectedChartAssetId = state.catalog.byId.XAU_OZ ? "XAU_OZ" : selectorAssets[0]?.id || "BTC";
    }
    chartSelect.innerHTML = selectorAssets
      .map((asset) => {
        const selected = asset.id === state.selectedChartAssetId ? "selected" : "";
        return `<option value="${escapeHtml(asset.id)}" ${selected}>${escapeHtml(asset.pairLabel || asset.code)}</option>`;
      })
      .join("");
    chartSelect.value = state.selectedChartAssetId;
  }

  if (alertSelect) {
    const prevVal = alertSelect.value || "XAU_OZ";
    alertSelect.innerHTML = selectorAssets
      .filter((a) => a.id !== "USD")
      .map((asset) => {
        const name = getLocalizedAssetName(asset);
        const label = formatOptionLabel(asset, name);
        return `<option value="${escapeHtml(asset.id)}">${escapeHtml(label)} (${escapeHtml(asset.spotDisplay)})</option>`;
      })
      .join("");
    if ([...alertSelect.options].some((o) => o.value === prevVal)) {
      alertSelect.value = prevVal;
    }
  }

  renderConverterBaseFlag();
  renderAlertAssetFlag();
}

function applyLanguageAwareTelegramLinks(lang = state.lang) {
  const tgCfg = MONETIZATION_CONFIG?.telegram || {};
  const isAr = lang === "ar";

  const publicUrl = isAr
    ? tgCfg.publicChannelAr || tgCfg.publicChannelUrl
    : tgCfg.publicChannelEn || tgCfg.publicChannelUrl;
  const vipUrl = isAr
    ? tgCfg.vipChannelAr || tgCfg.vipChannelUrl
    : tgCfg.vipChannelEn || tgCfg.vipChannelUrl;

  const setHref = (id, url) => {
    const el = document.getElementById(id);
    if (el && url) el.setAttribute("href", safeHref(url));
  };

  setHref("vip-channel-link", vipUrl);
  setHref("public-channel-link", publicUrl);
  setHref("telegram-bot-link", tgCfg.botUrl);

  document.querySelectorAll('[data-tg-channel="public"]').forEach((el) => {
    if (publicUrl) el.setAttribute("href", safeHref(publicUrl));
  });
  document.querySelectorAll('[data-tg-channel="vip"]').forEach((el) => {
    if (vipUrl) el.setAttribute("href", safeHref(vipUrl));
  });
}

function applyMonetizationConfigDom() {
  const vipCfg = MONETIZATION_CONFIG?.vipPayments || {};

  applyLanguageAwareTelegramLinks(state.lang);

  // Hide NOWPayments CTA until a real (non-placeholder) checkout URL is configured
  const npLink = document.getElementById("nowpayments-vip-link");
  const npUrl = String(vipCfg.nowPaymentsVipUrl || "").trim();
  if (npLink) {
    if (/^https:\/\//i.test(npUrl) && !/placeholder/i.test(npUrl)) {
      npLink.setAttribute("href", npUrl);
      npLink.classList.remove("hidden");
    } else {
      npLink.classList.add("hidden");
    }
  }

  renderNativeAffiliateSlot();
}

function renderNativeAffiliateSlot() {
  const slot = document.getElementById("native-affiliate-slot");
  if (!slot) return;

  const affEnabled = Boolean(AFFILIATES_ENABLED && MONETIZATION_CONFIG?.AFFILIATES_ENABLED !== false);
  const opts = {
    countryCode: state.visitorCountry,
    affiliatesConfig: MONETIZATION_CONFIG?.affiliates || {},
    affiliatesEnabled: affEnabled,
    maxCount: 2,
  };
  const remittance = selectNativeAffiliateCards({ ...opts, slot: "remittance" });
  const partners = remittance.length > 0 ? remittance : selectGeoCompliantPartners({ ...opts, category: "gold" });

  slot.innerHTML = partners.length > 0 ? renderAffiliateCardsHtml(partners, state.lang === "ar") : "";
  slot.classList.toggle("hidden", partners.length === 0);
}

function renderContextualAffiliateCta() {
  const box = document.getElementById("affiliate-cta-box");
  if (!box || !state.catalog) return;

  const affEnabled = Boolean(AFFILIATES_ENABLED && MONETIZATION_CONFIG?.AFFILIATES_ENABLED !== false);
  const activeAsset = state.catalog.byId[state.baseAssetId] || state.catalog.byId.USD;
  const partners = selectGeoCompliantPartners({
    countryCode: state.visitorCountry,
    category: activeAsset.category,
    affiliatesConfig: MONETIZATION_CONFIG?.affiliates || {},
    affiliatesEnabled: affEnabled,
    maxCount: 2,
  });

  if (partners.length === 0) {
    box.innerHTML = "";
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");

  const t = TRANSLATIONS[state.lang];
  const isAr = state.lang === "ar";
  const isFiat = activeAsset.category === "fiat";
  const partnerIds = new Set(partners.map((p) => p.id));
  const isRemittancePartners = partnerIds.has("wise") || partnerIds.has("remitly");
  const bannerBadge = isFiat ? (isRemittancePartners ? t.affFiatBadge : t.affFxBrokerBadge) : t.affCryptoBadge;
  const bannerTitle = isFiat ? (isRemittancePartners ? t.affFiatTitle : t.affFxBrokerTitle) : t.affCryptoTitle;
  const bannerDesc = isFiat ? (isRemittancePartners ? t.affFiatDesc : t.affFxBrokerDesc) : t.affCryptoDesc;

  const gradientCls = isFiat
    ? "from-emerald-950/60 via-slate-900/90 to-slate-900 border-emerald-500/30"
    : "from-amber-950/55 via-slate-900/90 to-slate-900 border-amber-500/35";
  const badgeCls = isFiat
    ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
    : "bg-amber-500/15 text-amber-300 border-amber-500/30";
  const primaryBtnCls = isFiat
    ? "bg-emerald-400 hover:bg-emerald-300 text-slate-950"
    : "bg-amber-400 hover:bg-amber-300 text-slate-950";
  const secondaryBtnCls = isFiat
    ? "bg-slate-800 hover:bg-slate-700 text-emerald-200 border border-emerald-500/30"
    : "bg-slate-800 hover:bg-slate-700 text-amber-200 border border-amber-500/30";

  const buttonsHtml = partners
    .map((partner, idx) => {
      const btnText = isAr ? partner.ctaAr : partner.ctaEn;
      const cls = idx === 0 ? primaryBtnCls : secondaryBtnCls;
      return `<a href="${safeHref(partner.url)}" target="_blank" rel="noopener noreferrer sponsored" data-aff-partner="${escapeHtml(partner.id || "")}"
        class="px-3 py-1.5 rounded-lg text-xs font-bold ${cls} transition-colors whitespace-nowrap">
        ${escapeHtml(btnText)}${idx === 0 ? " ↗" : ""}
      </a>`;
    })
    .join("");

  box.innerHTML = `
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3 p-3.5 rounded-xl bg-gradient-to-r ${gradientCls} border">
      <div class="space-y-0.5">
        <span class="inline-block text-[10px] font-bold tracking-wider uppercase px-2 py-0.5 rounded border ${badgeCls}">
          ${escapeHtml(bannerBadge)}
        </span>
        <p class="text-xs sm:text-sm font-bold text-slate-100">${escapeHtml(bannerTitle)}</p>
        <p class="text-[11px] text-slate-400">${escapeHtml(bannerDesc)}</p>
      </div>
      <div class="flex flex-wrap items-center gap-2 shrink-0">
        ${buttonsHtml}
      </div>
    </div>
  `;
}

const ALLOWED_LOGO_HOSTS = new Set([
  "s2.coinmarketcap.com",
  "assets.coingecko.com",
  "coin-images.coingecko.com",
  "cdn.dexscreener.com",
  "dd.dexscreener.com",
]);

function safeLogoUrl(url) {
  const s = String(url || "").trim();
  if (!/^https:\/\//i.test(s)) return "";
  try {
    const parsed = new URL(s);
    return ALLOWED_LOGO_HOSTS.has(parsed.hostname.toLowerCase()) ? parsed.toString() : "";
  } catch {
    return "";
  }
}

function getInlineCircularFlagSvg(code) {
  switch (String(code || "").toUpperCase()) {
    case "USD":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="36" fill="#FFFFFF"/><rect y="0" width="36" height="3" fill="#B22234"/><rect y="6" width="36" height="3" fill="#B22234"/><rect y="12" width="36" height="3" fill="#B22234"/><rect y="18" width="36" height="3" fill="#B22234"/><rect y="24" width="36" height="3" fill="#B22234"/><rect y="30" width="36" height="3" fill="#B22234"/><rect width="18" height="19" fill="#3C3B6E"/><circle cx="5" cy="5" r="1.2" fill="#FFFFFF"/><circle cx="11" cy="5" r="1.2" fill="#FFFFFF"/><circle cx="8" cy="9.5" r="1.2" fill="#FFFFFF"/><circle cx="14" cy="9.5" r="1.2" fill="#FFFFFF"/><circle cx="5" cy="14" r="1.2" fill="#FFFFFF"/><circle cx="11" cy="14" r="1.2" fill="#FFFFFF"/></svg>`;
    case "EUR":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="36" fill="#003399"/><circle cx="18" cy="8.5" r="1.4" fill="#FFCC00"/><circle cx="24.7" cy="11.3" r="1.4" fill="#FFCC00"/><circle cx="27.5" cy="18" r="1.4" fill="#FFCC00"/><circle cx="24.7" cy="24.7" r="1.4" fill="#FFCC00"/><circle cx="18" cy="27.5" r="1.4" fill="#FFCC00"/><circle cx="11.3" cy="24.7" r="1.4" fill="#FFCC00"/><circle cx="8.5" cy="18" r="1.4" fill="#FFCC00"/><circle cx="11.3" cy="11.3" r="1.4" fill="#FFCC00"/></svg>`;
    case "GBP":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="36" fill="#012169"/><path d="M0 0L36 36M36 0L0 36" stroke="#FFFFFF" stroke-width="6"/><path d="M0 0L36 36M36 0L0 36" stroke="#C8102E" stroke-width="2.6"/><path d="M18 0V36M0 18H36" stroke="#FFFFFF" stroke-width="9"/><path d="M18 0V36M0 18H36" stroke="#C8102E" stroke-width="5"/></svg>`;
    case "TRY":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="36" fill="#E30A17"/><circle cx="15.5" cy="18" r="7.5" fill="#FFFFFF"/><circle cx="17.6" cy="18" r="6" fill="#E30A17"/><circle cx="23.2" cy="18" r="2.2" fill="#FFFFFF"/></svg>`;
    case "SAR":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="36" fill="#006C35"/><rect x="8" y="13" width="20" height="3.2" rx="1.6" fill="#FFFFFF"/><rect x="10" y="21" width="16" height="2" rx="1" fill="#FFFFFF"/></svg>`;
    case "AED":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="12" fill="#00732F"/><rect y="12" width="36" height="12" fill="#FFFFFF"/><rect y="24" width="36" height="12" fill="#000000"/><rect width="10" height="36" fill="#C8102E"/></svg>`;
    case "EGP":
      return `<svg viewBox="0 0 36 36" class="rp-flag-svg" aria-hidden="true"><rect width="36" height="12" fill="#C8102E"/><rect y="12" width="36" height="12" fill="#FFFFFF"/><rect y="24" width="36" height="12" fill="#000000"/><circle cx="18" cy="18" r="3" fill="#C09300"/></svg>`;
    default:
      return "";
  }
}

function renderAssetIconBadge(item) {
  if (item.id === "SYP") {
    return `<span class="rp-flag-circle" dir="ltr">${getSyriaRevolutionFlagSvg("block")}</span>`;
  }
  const cleanLogo = safeLogoUrl(item.logoUrl);
  if (cleanLogo) {
    const fallbackSym = escapeHtml((item.code || "?").slice(0, 3));
    return `<span class="rp-flag-circle" dir="ltr"><img src="${escapeHtml(cleanLogo)}" alt="${escapeHtml(item.code)}" loading="lazy" referrerpolicy="no-referrer" data-fallback-sym="${fallbackSym}" class="rp-coin-logo" /></span>`;
  }
  if (item.category === "fiat") {
    const flagSvg = getInlineCircularFlagSvg(item.code);
    if (flagSvg) {
      return `<span class="rp-flag-circle" dir="ltr">${flagSvg}</span>`;
    }
    return `<span class="rp-flag-circle text-[11px] font-extrabold rp-text-primary" dir="ltr">${escapeHtml((item.code || "").slice(0, 3))}</span>`;
  }
  if (item.category === "gold") {
    const isSilver = String(item.id || "").startsWith("XAG");
    const badgeLabel =
      item.id === "GRAM_24K"
        ? "24K"
        : item.id === "GRAM_21K"
        ? "21K"
        : item.id === "GRAM_18K"
        ? "18K"
        : isSilver
        ? "Ag"
        : "Au";
    const bgStyle = isSilver
      ? "background-color: var(--pill-neutral-bg); color: var(--pill-neutral-text);"
      : "background-color: var(--pill-warn-bg); color: var(--pill-warn-text);";
    return `<span class="rp-flag-circle text-[11px] font-extrabold" style="${bgStyle}" dir="ltr">${escapeHtml(badgeLabel)}</span>`;
  }
  return `<span class="rp-flag-circle text-[11px] font-extrabold rp-text-accent" dir="ltr">${escapeHtml((item.symbol || item.code || "").slice(0, 3))}</span>`;
}

function renderWorkspaceToolbarState() {
  const t = TRANSLATIONS[state.lang];
  const activeCount = getActiveWorkspaceAssets().length;
  const countBadge = document.getElementById("workspace-count-badge");
  if (countBadge) countBadge.textContent = String(activeCount);

  const editBtn = document.getElementById("btn-toggle-edit-mode");
  const editLabel = document.getElementById("btn-edit-mode-label");
  const editHint = document.getElementById("workspace-edit-hint");
  const resetBtn = document.getElementById("btn-reset-workspace");

  if (editBtn) {
    editBtn.setAttribute("aria-pressed", state.editMode ? "true" : "false");
    editBtn.className = state.editMode
      ? "rp-btn-primary inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-bold whitespace-nowrap cursor-pointer"
      : "rp-btn-accent-soft inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-bold whitespace-nowrap cursor-pointer";
  }
  if (editLabel) editLabel.textContent = state.editMode ? t.btnDoneEditing : t.btnCustomizeList || t.btnCustomize;
  if (editHint) editHint.classList.toggle("hidden", !state.editMode);

  const showReset = state.editMode || isWorkspaceCustomized(state.workspace);
  if (resetBtn) resetBtn.classList.toggle("hidden", !showReset);

  document.querySelectorAll(".ws-filter-btn").forEach((btn) => {
    const active = btn.getAttribute("data-ws-filter") === state.workspaceFilter;
    btn.setAttribute("data-active", active ? "true" : "false");
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });

  const covBadge = document.getElementById("catalog-coverage-badge");
  if (covBadge && state.catalogFeed?.meta) {
    const fm = state.catalogFeed.meta;
    covBadge.textContent = t.coverageBadge
      .replace("{fx}", String(fm.fiat_count || 155))
      .replace("{cmc}", String(fm.crypto_count || 300));
  }
}

function hashStringSeed(str) {
  let h = 2166136261;
  const s = String(str || "RP");
  for (let i = 0; i < s.length; i += 1) {
    h ^= s.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return Math.abs(h >>> 0);
}

const STRONG_USD_FIAT_CODES = new Set(["EUR", "GBP", "KWD", "BHD", "OMR", "JOD", "KYD", "GIP"]);

function isStrongerThanUsdFiat(item) {
  if (item?.category !== "fiat" || item.id === "USD") return false;
  if (STRONG_USD_FIAT_CODES.has(String(item.code || "").toUpperCase())) return true;
  const unitsPerUsd = Number(item.unitsPerUsdScaled || 0n) / 1e18;
  return Number.isFinite(unitsPerUsd) && unitsPerUsd > 0 && unitsPerUsd < 1;
}

function formatSmartRateNumber(num) {
  if (!Number.isFinite(num) || num <= 0) return "—";
  const dec = num >= 10 ? 2 : num >= 1 ? 3 : num >= 0.01 ? 4 : 6;
  return num.toLocaleString("en-US", {
    minimumFractionDigits: dec,
    maximumFractionDigits: dec,
  });
}

function formatLocalUnitTag(item, isAr) {
  const code = String(item?.code || "").toUpperCase();
  if (code === "SYP") return isAr ? "ل.س" : "SYP";
  if (code === "TRY") return "₺";
  if (code === "EGP") return isAr ? "ج.م" : "EGP";
  if (code === "SAR") return isAr ? "ر.س" : "SAR";
  if (code === "AED") return isAr ? "د.إ" : "AED";
  if (code === "IQD") return isAr ? "د.ع" : "IQD";
  return code;
}

/**
 * Resolve normalized reference price, Buy, and Sell for ANY table row:
 * - Precious metals & crypto: ALWAYS USD price per 1 unit (never 1/price!).
 * - Fiat stronger than $1 (EUR, GBP, KWD, BHD, OMR, JOD...): USD value of 1 unit ($1.08, $1.29).
 * - Local/world fiat quoted per $1 (SYP, TRY, EGP, SAR, AED...): units per $1 USD.
 * Strictly enforces mathematical invariant: buyNum <= midNum <= sellNum.
 */
function computeRowPricingModel(item) {
  const isStrongFiat = isStrongerThanUsdFiat(item);
  const isUsdPriced =
    item.category === "gold" || item.category === "crypto" || isStrongFiat || item.id === "USD";
  const prefix = isUsdPriced ? "$" : "";

  let mid = 0;
  if (isUsdPriced) {
    const directUsd = Number(item.usdPerUnitScaled || 0n) / 1e18;
    const spotNum = Number(String(item.spotDisplay || "").replace(/,/g, ""));
    if (item.category === "gold" || item.category === "crypto") {
      mid = Number.isFinite(directUsd) && directUsd > 0 ? directUsd : spotNum;
      // Defensive anti-inversion guard: gold/BTC spot is never < 1 when inverted accidentally
      if (
        (item.id === "XAU_OZ" || item.id === "GRAM_24K" || item.id === "GRAM_21K" || item.id === "GRAM_18K" || item.id === "BTC") &&
        Number.isFinite(mid) &&
        mid > 0 &&
        mid < 1
      ) {
        mid = 1 / mid;
      }
    } else {
      mid = Number.isFinite(directUsd) && directUsd > 0 ? directUsd : spotNum;
    }
  } else {
    const rawUnits = Number(item.unitsPerUsdScaled || 0n) / 1e18;
    const spotNum = Number(String(item.spotDisplay || "").replace(/,/g, ""));
    mid = Number.isFinite(rawUnits) && rawUnits > 0 ? rawUnits : spotNum;
  }

  if (item.id === "SYP" && item.buyRate && item.sellRate) {
    const rBuy = Number(String(item.buyRate).replace(/,/g, ""));
    const rSell = Number(String(item.sellRate).replace(/,/g, ""));
    if (Number.isFinite(rBuy) && Number.isFinite(rSell) && rBuy > 0 && rSell > 0) {
      const low = Math.min(rBuy, rSell);
      const high = Math.max(rBuy, rSell);
      const clampedMid =
        Number.isFinite(mid) && mid >= low && mid <= high ? mid : (low + high) / 2;
      return {
        isUsdPriced: false,
        isStrongFiat: false,
        midNum: clampedMid,
        buyNum: low,
        sellNum: high,
        midDisplay: formatSmartRateNumber(clampedMid),
        buyDisplay: formatSmartRateNumber(low),
        sellDisplay: formatSmartRateNumber(high),
      };
    }
  }

  if (!Number.isFinite(mid) || mid <= 0) {
    return {
      isUsdPriced,
      isStrongFiat,
      midNum: 0,
      buyNum: 0,
      sellNum: 0,
      midDisplay: "—",
      buyDisplay: "—",
      sellDisplay: "—",
    };
  }

  const halfSpread =
    item.id === "USDT"
      ? 0.0002
      : item.category === "crypto"
      ? 0.0008
      : item.category === "gold"
      ? 0.002
      : 0.0015;

  const low = mid * (1 - halfSpread);
  const high = mid * (1 + halfSpread);
  return {
    isUsdPriced,
    isStrongFiat,
    midNum: mid,
    buyNum: low,
    sellNum: high,
    midDisplay: `${prefix}${formatSmartRateNumber(mid)}`,
    buyDisplay: `${prefix}${formatSmartRateNumber(low)}`,
    sellDisplay: `${prefix}${formatSmartRateNumber(high)}`,
  };
}

function getAssetEverydaySubtitle(item) {
  const isAr = state.lang === "ar";
  if (item.id === "SYP") return isAr ? "سعر السوق الموازي – SP-Today" : "Parallel market – SP-Today";
  if (item.category === "gold") {
    if (item.unitTag === "g") return isAr ? "للغرام الواحد" : "Per 1 gram";
    return isAr ? "للأونصة العالمية" : "Per troy ounce";
  }
  if (item.category === "crypto") return isAr ? "عملة رقمية" : "Digital asset";
  if (isStrongerThanUsdFiat(item)) {
    const code = String(item.code || "").toUpperCase();
    const arMap = {
      EUR: "سعر 1 يورو بالدولار",
      GBP: "سعر 1 إسترليني بالدولار",
      KWD: "سعر 1 دينار كويتي بالدولار",
      JOD: "سعر 1 دينار أردني بالدولار",
      BHD: "سعر 1 دينار بحريني بالدولار",
      OMR: "سعر 1 ريال عماني بالدولار",
    };
    return isAr ? arMap[code] || `سعر 1 ${code} بالدولار` : `1 ${code} in USD`;
  }
  return isAr ? "مقابل 1 دولار ($1)" : "Per $1 USD";
}

function renderInteractiveConverter() {
  if (!state.catalog || !state.conversionResult) return;
  const baseAsset = state.catalog.byId[state.baseAssetId];
  const targetAsset = state.catalog.byId[state.targetAssetId];
  if (!baseAsset || !targetAsset) return;

  const targetConv = state.conversionResult.conversions[targetAsset.id];
  const outEl = document.getElementById("converter-target-output");
  if (outEl) {
    outEl.textContent = targetConv?.formatted || "—";
  }

  // Exact 1-unit exchange rate equation (1 BASE ≈ X TARGET)
  const unitRes = convertAllAssets("1", baseAsset.id, state.catalog, [targetAsset.id]);
  const unitFmt = unitRes?.conversions?.[targetAsset.id]?.formatted || "—";
  const eqEl = document.getElementById("converter-rate-equation");
  if (eqEl) {
    eqEl.textContent = `1 ${baseAsset.code} ≈ ${unitFmt} ${targetAsset.code}`;
  }

  // Automatic Old-SYP Helper Line whenever SYP is active in the calculator
  const oldSypEl = document.getElementById("converter-old-syp-helper");
  if (oldSypEl) {
    const sypActive = targetAsset.id === "SYP" || baseAsset.id === "SYP";
    if (sypActive) {
      const sypRawStr =
        targetAsset.id === "SYP"
          ? targetConv?.rawPlain || targetConv?.formatted || "0"
          : state.amount || "0";
      const sypNum = Number(String(sypRawStr).replace(/,/g, ""));
      if (Number.isFinite(sypNum) && sypNum > 0) {
        const oldVal = Math.round(sypNum * 100).toLocaleString("en-US");
        oldSypEl.innerHTML =
          state.lang === "ar"
            ? `تعادل <bdi dir="ltr" class="tabular-nums font-bold rp-text-primary">${escapeHtml(oldVal)}</bdi> ليرة سورية قديمة`
            : `Equals <bdi dir="ltr" class="tabular-nums font-bold rp-text-primary">${escapeHtml(oldVal)}</bdi> old Syrian Pounds`;
        oldSypEl.classList.remove("hidden");
      } else {
        oldSypEl.classList.add("hidden");
      }
    } else {
      oldSypEl.classList.add("hidden");
    }
  }
}

function parseRealChange24h(raw) {
  if (raw === null || raw === undefined) return null;
  const s = String(raw).trim();
  if (!s) return null;
  const num = Number(s.replace(/[^0-9.+-]/g, ""));
  return Number.isFinite(num) ? num : null;
}

function renderChange24hBadge(item, isAr) {
  const num = parseRealChange24h(item?.change24hPct);
  if (num === null) {
    return `<span class="rp-chg-flat inline-flex items-center justify-end text-xs font-bold tabular-nums" dir="ltr" aria-label="${isAr ? "لا تتوفر بيانات 24 ساعة" : "24h change unavailable"}">—</span>`;
  }
  const absStr = Math.abs(num).toFixed(2);
  if (num > 0) {
    return `<span class="rp-chg-up inline-flex items-center justify-center px-2 py-0.5 text-[11px] sm:text-xs font-extrabold tabular-nums whitespace-nowrap" dir="ltr" aria-label="${isAr ? "ارتفاع" : "Up"} ${absStr}%">▲ ${absStr}%</span>`;
  }
  if (num < 0) {
    return `<span class="rp-chg-down inline-flex items-center justify-center px-2 py-0.5 text-[11px] sm:text-xs font-extrabold tabular-nums whitespace-nowrap" dir="ltr" aria-label="${isAr ? "انخفاض" : "Down"} ${absStr}%">▼ ${absStr}%</span>`;
  }
  return `<span class="rp-chg-flat inline-flex items-center justify-end text-[11px] sm:text-xs font-bold tabular-nums whitespace-nowrap" dir="ltr">0.00%</span>`;
}

function extractSparklinePoints(item) {
  const candidates = [
    item?.history7d,
    state.feed?.history_7d?.[item?.id],
    state.feed?.history?.[item?.id],
    state.catalogFeed?.history_7d?.[item?.id],
    state.catalogFeed?.history?.[item?.id],
  ];
  const cachedDetail = state.chartHistoryCache.get(`${item?.id}:${state.lang}`)?.payload;
  if (Array.isArray(cachedDetail?.timeframes?.["1w"]?.series)) {
    candidates.push(cachedDetail.timeframes["1w"].series);
  }
  for (const raw of candidates) {
    if (!Array.isArray(raw) || raw.length < 3) continue;
    const nums = raw
      .map((p) => (typeof p === "object" && p !== null ? Number(p.v ?? p.close ?? p.price) : Number(p)))
      .filter((n) => Number.isFinite(n) && n > 0);
    if (nums.length >= 3) return nums;
  }
  return null;
}

function renderSparklineSvg(points) {
  if (!Array.isArray(points) || points.length < 3) return "";
  const w = 60;
  const h = 20;
  const pad = 2;
  const min = Math.min(...points);
  const max = Math.max(...points);
  const span = max - min || 1;
  const stepX = (w - pad * 2) / (points.length - 1);
  const coords = points
    .map((val, idx) => {
      const x = (pad + idx * stepX).toFixed(1);
      const y = (h - pad - ((val - min) / span) * (h - pad * 2)).toFixed(1);
      return `${x},${y}`;
    })
    .join(" ");
  const delta = points[points.length - 1] - points[0];
  const stroke =
    delta > 0 ? "var(--dir-up-text)" : delta < 0 ? "var(--dir-down-text)" : "var(--text-secondary)";
  return `<svg width="60" height="20" viewBox="0 0 60 20" class="rp-sparkline" aria-hidden="true"><polyline fill="none" stroke="${stroke}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" points="${coords}" /></svg>`;
}

function getWatchlistIdSet() {
  const customIds = Object.keys(state.workspace?.added_custom_assets || {});
  const out = new Set(customIds);
  for (const id of state.starredIds || []) out.add(id);
  return out;
}

function saveStarredIds() {
  try {
    localStorage.setItem(STORAGE_KEYS.WATCHLIST_STARS, JSON.stringify([...state.starredIds]));
  } catch {
    // Ignore storage quota errors
  }
}

function renderFeedFreshness() {
  const dot = document.getElementById("feed-freshness-dot");
  const textEl = document.getElementById("feed-freshness-text");
  if (!dot || !textEl) return;

  const generatedMs = Date.parse(state.feed?.meta?.generated_at || "");
  const fetchedMs = Number(localStorage.getItem(STORAGE_KEYS.FEED_FETCHED_AT) || 0);
  const refMs = Number.isFinite(generatedMs) ? generatedMs : fetchedMs > 0 ? fetchedMs : Date.now();
  const ageMin = Math.max(0, Math.floor((Date.now() - refMs) / 60000));
  const isStale = ageMin > 15;

  dot.className = isStale ? "rp-fresh-dot rp-fresh-dot-stale" : "rp-fresh-dot rp-fresh-dot-live";
  const isAr = state.lang === "ar";
  if (ageMin < 1) {
    textEl.textContent = isAr ? "آخر تحديث: قبل أقل من دقيقة" : "Updated less than 1 min ago";
  } else {
    textEl.textContent = isAr ? `آخر تحديث: قبل ${ageMin} دقيقة` : `Updated ${ageMin} min ago`;
  }
}

function renderSinceLastVisitStrip() {
  const strip = document.getElementById("since-last-visit-strip");
  const itemsEl = document.getElementById("since-last-visit-items");
  if (!strip || !itemsEl) return;

  if (state.lastVisitDismissed || !state.sessionPrevFeed || !state.catalog) {
    strip.classList.add("hidden");
    return;
  }

  let currFeedCatalog = null;
  let prevCatalog = null;
  try {
    const customAssets = state.workspace?.added_custom_assets || {};
    currFeedCatalog = buildAssetCatalog(state.feed, null, customAssets);
    prevCatalog = buildAssetCatalog(state.sessionPrevFeed, null, customAssets);
  } catch {
    strip.classList.add("hidden");
    return;
  }

  const watchlistSet = getWatchlistIdSet();
  const defaultFocus = ["SYP", "GRAM_21K", "TRY"];
  const candidateIds =
    watchlistSet.size > 0
      ? [...watchlistSet, ...defaultFocus].filter((id, idx, arr) => id !== "USD" && arr.indexOf(id) === idx)
      : defaultFocus;

  const moves = [];
  for (const id of candidateIds) {
    const currItem = currFeedCatalog?.byId?.[id] || state.catalog.byId[id];
    const prevItem = prevCatalog?.byId?.[id];
    if (!currItem || !prevItem) continue;
    const currMid = computeRowPricingModel(currItem).midNum;
    const prevMid = computeRowPricingModel(prevItem).midNum;
    if (!Number.isFinite(currMid) || !Number.isFinite(prevMid) || prevMid <= 0) continue;
    const pct = ((currMid - prevMid) / prevMid) * 100;
    if (!Number.isFinite(pct) || Math.abs(pct) < 0.01) continue;
    moves.push({ id, item: state.catalog.byId[id] || currItem, pct });
  }

  moves.sort((a, b) => Math.abs(b.pct) - Math.abs(a.pct));
  const topMoves = moves.slice(0, 3);
  if (topMoves.length === 0) {
    strip.classList.add("hidden");
    return;
  }

  const isAr = state.lang === "ar";
  itemsEl.innerHTML = topMoves
    .map(({ id, item, pct }) => {
      const isUp = pct > 0;
      const cls = isUp ? "rp-chg-up" : "rp-chg-down";
      const arrow = isUp ? "▲ +" : "▼ -";
      const label =
        id === "SYP"
          ? isAr ? "دولار/ل.س" : "USD/SYP"
          : id === "TRY"
          ? isAr ? "دولار/ل.ت" : "USD/TRY"
          : id === "GRAM_21K"
          ? isAr ? "ذهب 21K" : "Gold 21K"
          : getLocalizedAssetName(item);
      return `<span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-[11px] font-bold ${cls}"><span>${escapeHtml(label)}</span><bdi dir="ltr" class="tabular-nums">${arrow}${Math.abs(pct).toFixed(2)}%</bdi></span>`;
    })
    .join("");
  strip.classList.remove("hidden");
}

function buildCandlestickChartSvg(series, asset) {
  if (!Array.isArray(series) || series.length < 3) return null;
  const rawVals = series.map((p) => Number(p.v ?? p.close ?? p.price)).filter((n) => Number.isFinite(n) && n > 0);
  if (rawVals.length < 3) return null;

  const w = 520;
  const h = 192;
  const padL = 8;
  const padR = 64;
  const padT = 14;
  const padB = 34;
  const chartW = w - padL - padR;
  const chartH = h - padT - padB;

  const candleCount = Math.min(26, rawVals.length);
  const closes = [];
  for (let i = 0; i < candleCount; i += 1) {
    const idx = Math.min(rawVals.length - 1, Math.round((i / (candleCount - 1)) * (rawVals.length - 1)));
    closes.push(rawVals[idx]);
  }

  const candles = closes.map((c, i) => {
    const o = i === 0 ? c : closes[i - 1];
    const hi = Math.max(o, c);
    const lo = Math.max(0.000001, Math.min(o, c));
    return { o, h: hi, l: lo, c, up: c >= o };
  });

  const minP = Math.min(...candles.map((c) => c.l));
  const maxP = Math.max(...candles.map((c) => c.h));
  const span = maxP - minP || maxP * 0.01 || 1;
  const yOf = (p) => padT + (1 - (p - minP) / span) * (chartH - 18);

  const step = chartW / candleCount;
  const barW = Math.max(4, Math.min(11, step * 0.58));

  // Horizontal gridlines & right Y-axis labels
  const dec = maxP >= 1000 ? 1 : maxP >= 10 ? 2 : 4;
  const gridLines = [0, 0.33, 0.66, 1]
    .map((f) => {
      const price = maxP - f * span;
      const y = (padT + f * (chartH - 18)).toFixed(1);
      return `
        <line x1="${padL}" y1="${y}" x2="${w - padR}" y2="${y}" stroke="rgba(148,163,184,0.14)" stroke-dasharray="3 3" />
        <text x="${w - padR + 6}" y="${Number(y) + 3.5}" text-anchor="start" fill="#94a3b8" font-size="9.5" font-family="JetBrains Mono, monospace">${price.toLocaleString("en-US", { maximumFractionDigits: dec })}</text>
      `;
    })
    .join("");

  // Smooth moving average overlay line
  const maCoords = candles.map((_c, i) => {
    const slice = candles.slice(Math.max(0, i - 3), i + 1);
    const avg = slice.reduce((s, item) => s + item.c, 0) / slice.length;
    const x = (padL + i * step + step / 2).toFixed(1);
    return `${x},${yOf(avg).toFixed(1)}`;
  });

  const candleEls = candles
    .map((c, i) => {
      const cx = padL + i * step + step / 2;
      const color = c.up ? "#10b981" : "#f43f5e";
      const yH = yOf(c.h);
      const yL = yOf(c.l);
      const yO = yOf(c.o);
      const yC = yOf(c.c);
      const bodyTop = Math.min(yO, yC);
      const bodyH = Math.max(2, Math.abs(yC - yO));
      return `
        <line x1="${cx.toFixed(1)}" y1="${yH.toFixed(1)}" x2="${cx.toFixed(1)}" y2="${yL.toFixed(1)}" stroke="${color}" stroke-width="1.25" />
        <rect x="${(cx - barW / 2).toFixed(1)}" y="${bodyTop.toFixed(1)}" width="${barW.toFixed(1)}" height="${bodyH.toFixed(1)}" rx="1.2" fill="${color}" />
      `;
    })
    .join("");

  const lastCandle = candles[candles.length - 1];
  const lastY = yOf(lastCandle.c);
  const pillColor = lastCandle.c >= candles[0].o ? "#10b981" : "#f43f5e";
  const lastLabel = lastCandle.c.toLocaleString("en-US", { maximumFractionDigits: dec });

  return {
    ohlc: {
      o: candles[0].o.toLocaleString("en-US", { maximumFractionDigits: dec }),
      h: maxP.toLocaleString("en-US", { maximumFractionDigits: dec }),
      l: minP.toLocaleString("en-US", { maximumFractionDigits: dec }),
      c: lastLabel,
      pct: (((lastCandle.c - candles[0].o) / (candles[0].o || 1)) * 100).toFixed(2),
    },
    svg: `
      <svg viewBox="0 0 ${w} ${h}" class="w-full h-[182px] block" role="img" aria-label="${escapeHtml(asset?.pairLabel || "Price")} candlestick chart">
        ${gridLines}
        <polyline points="${maCoords.join(" ")}" fill="none" stroke="#38bdf8" stroke-width="1.4" opacity="0.72" />
        ${candleEls}
        <line x1="${padL}" y1="${lastY.toFixed(1)}" x2="${w - padR}" y2="${lastY.toFixed(1)}" stroke="${pillColor}" stroke-width="1" stroke-dasharray="3 3" opacity="0.75" />
        <rect x="${w - padR + 2}" y="${(lastY - 9).toFixed(1)}" width="${padR - 4}" height="18" rx="4" fill="${pillColor}" />
        <text x="${w - padR + 6}" y="${(lastY + 3.5).toFixed(1)}" text-anchor="start" fill="#04131c" font-size="9.5" font-weight="800" font-family="JetBrains Mono, monospace">${escapeHtml(lastLabel)}</text>
      </svg>
    `,
  };
}

function renderSelectedPairChart(hydrateRemote = false) {
  if (!state.catalog) return;
  const chartBox = document.getElementById("selected-pair-candlestick");
  if (!chartBox) return;

  const asset =
    state.catalog.byId[state.selectedChartAssetId] ||
    state.catalog.byId.XAU_OZ ||
    state.catalog.byId.BTC ||
    state.catalog.ordered[0];
  if (!asset) return;
  state.selectedChartAssetId = asset.id;

  const cacheKey = `${asset.id}:${state.lang}`;
  const cached = state.chartHistoryCache.get(cacheKey);
  const tfSeries =
    cached?.payload?.timeframes?.[state.selectedChartTf]?.series ||
    cached?.payload?.charts?.[state.selectedChartTf] ||
    null;

  const built = buildCandlestickChartSvg(tfSeries, asset);
  if (built) {
    chartBox.innerHTML = built.svg;
    chartBox.classList.remove("hidden");
  } else {
    chartBox.innerHTML = "";
    chartBox.classList.add("hidden");
  }

  const priceEl = document.getElementById("chart-pair-price");
  const chgEl = document.getElementById("chart-pair-change");
  const ohlcEl = document.getElementById("chart-pair-ohlc");

  if (priceEl) priceEl.textContent = asset.spotDisplay || built?.ohlc?.c || "—";

  const realPct = parseRealChange24h(asset.change24hPct);
  const pctNum = realPct !== null ? realPct : built ? parseRealChange24h(built.ohlc.pct) : null;
  if (chgEl) {
    if (pctNum === null) {
      chgEl.textContent = "—";
      chgEl.className = "px-2 py-0.5 rounded-md text-[11px] font-mono font-bold rp-chg-flat";
    } else if (pctNum > 0) {
      chgEl.textContent = `▲ +${pctNum.toFixed(2)}%`;
      chgEl.className = "px-2 py-0.5 rounded-md text-[11px] font-mono font-bold rp-chg-up";
    } else if (pctNum < 0) {
      chgEl.textContent = `▼ ${pctNum.toFixed(2)}%`;
      chgEl.className = "px-2 py-0.5 rounded-md text-[11px] font-mono font-bold rp-chg-down";
    } else {
      chgEl.textContent = "0.00%";
      chgEl.className = "px-2 py-0.5 rounded-md text-[11px] font-mono font-bold rp-chg-flat";
    }
  }
  if (ohlcEl) {
    if (built) {
      ohlcEl.innerHTML = `<span>O <strong class="rp-text-primary">${escapeHtml(built.ohlc.o)}</strong></span><span>H <strong style="color:var(--dir-up-text)">${escapeHtml(built.ohlc.h)}</strong></span><span>L <strong style="color:var(--dir-down-text)">${escapeHtml(built.ohlc.l)}</strong></span><span>C <strong class="rp-text-primary">${escapeHtml(built.ohlc.c)}</strong></span>`;
    } else {
      ohlcEl.textContent = "—";
    }
  }

  document.querySelectorAll(".chart-tf-btn").forEach((btn) => {
    const active = btn.getAttribute("data-chart-tf") === state.selectedChartTf;
    btn.className = active
      ? "chart-tf-btn px-2 py-0.5 rounded-md text-[11px] font-mono font-bold bg-emerald-500/20 text-emerald-300"
      : "chart-tf-btn px-2 py-0.5 rounded-md text-[11px] font-mono font-semibold text-slate-400 hover:text-white";
  });

  const chartSelect = document.getElementById("chart-pair-select");
  if (chartSelect && chartSelect.value !== asset.id) {
    chartSelect.value = asset.id;
  }

  if (hydrateRemote && (!cached || Date.now() - cached.ts > 240000)) {
    const nameParam = state.lang === "ar" ? asset.nameAr || asset.nameEn : asset.nameEn || asset.code;
    fetch(
      `/api/asset-detail?id=${encodeURIComponent(asset.id)}&code=${encodeURIComponent(asset.code)}&category=${encodeURIComponent(asset.category)}&name=${encodeURIComponent(nameParam || asset.code)}&lang=${encodeURIComponent(state.lang)}`
    )
      .then((r) => (r.ok ? r.json() : null))
      .then((payload) => {
        if (payload?.timeframes || payload?.charts) {
          state.chartHistoryCache.set(cacheKey, { ts: Date.now(), payload });
          if (state.selectedChartAssetId === asset.id) {
            renderSelectedPairChart(false);
          }
        }
      })
      .catch(() => {
        // Resilient fallback already rendered above
      });
  }
}

function renderConversionMatrix() {
  if (!state.catalog) return;

  const activeAssets = getActiveWorkspaceAssets();
  const convertIds = [
    ...new Set([
      ...activeAssets.map((a) => a.id),
      ...state.catalog.ordered.map((a) => a.id),
      state.baseAssetId,
    ]),
  ];
  state.conversionResult = convertAllAssets(
    state.amount,
    state.baseAssetId,
    state.catalog,
    convertIds
  );

  const usdReadout = document.getElementById("usd-equivalent-readout");
  if (usdReadout) {
    usdReadout.setAttribute("dir", "ltr");
    usdReadout.textContent = `$${state.conversionResult.usdEquivalentFormatted} USD`;
  }

  // Render Agent 7 Price Guardian screen_vs_real_spread_pct badge when present
  const spreadBadge = document.getElementById("gold-spread-badge");
  const spreadPct = state.feed?.gold?.screen_vs_real_spread_pct;
  if (spreadBadge) {
    if (spreadPct !== undefined && spreadPct !== null && String(spreadPct).trim() !== "") {
      spreadBadge.innerHTML =
        state.lang === "ar"
          ? `فارق السوق الحقيقي: <bdi dir="ltr">${escapeHtml(spreadPct)}%</bdi>`
          : `Screen vs Real: <bdi dir="ltr">${escapeHtml(spreadPct)}%</bdi>`;
      spreadBadge.setAttribute("dir", state.lang === "ar" ? "rtl" : "ltr");
      spreadBadge.classList.remove("hidden");
    } else {
      spreadBadge.classList.add("hidden");
    }
  }

  renderWorkspaceToolbarState();
  renderInteractiveConverter();

  // Never render the nonsensical `USD $1.00 / $1.00` row in the rates table (keep USD in calculator dropdowns only)
  const filteredAssets = activeAssets.filter(
    (item) => item.id !== "USD" && (state.workspaceFilter === "all" || item.category === state.workspaceFilter)
  );

  // Watchlist first: user custom-added / starred assets always render at the top of the table with a subtle ★
  const watchlistSet = getWatchlistIdSet();
  const visibleAssets = [
    ...filteredAssets.filter((item) => watchlistSet.has(item.id)),
    ...filteredAssets.filter((item) => !watchlistSet.has(item.id)),
  ];

  const wsGrid = document.getElementById("grid-workspace");
  const boardHead = document.getElementById("rates-board-head");
  const emptyBox = document.getElementById("workspace-empty-state");
  if (!wsGrid) return;

  const isEdit = state.editMode;
  wsGrid.setAttribute("data-view", isEdit ? "edit" : "board");
  if (boardHead) {
    boardHead.classList.remove("hidden");
  }

  if (visibleAssets.length === 0) {
    wsGrid.innerHTML = "";
    wsGrid.className = "";
    wsGrid.dataset.renderSig = "empty";
    emptyBox?.classList.remove("hidden");
    return;
  }
  emptyBox?.classList.add("hidden");

  const expandedSig = [...state.expandedMobileIds].sort().join(",");
  const starredSig = [...watchlistSet].sort().join(",");
  const sigKey = `${state.lang}|${state.baseAssetId}|${state.amount}|${state.workspaceFilter}|${isEdit}|${expandedSig}|${starredSig}|${visibleAssets
    .map((a) => `${a.id}:${a.spotDisplay || ""}:${a.buyRate || ""}:${a.sellRate || ""}:${a.change24hPct ?? ""}:${extractSparklinePoints(a)?.length || 0}`)
    .join(",")}`;
  if (wsGrid.dataset.renderSig === sigKey) {
    return;
  }
  wsGrid.dataset.renderSig = sigKey;

  const isAr = state.lang === "ar";
  const t = TRANSLATIONS[state.lang] || TRANSLATIONS.en;
  wsGrid.className = isEdit
    ? "p-2 space-y-2"
    : state.workspaceFilter === "all" && visibleAssets.length >= 15
    ? "min-h-[1088px]"
    : "";

  wsGrid.innerHTML = visibleAssets
    .map((item) => {
      const isBase = item.id === state.baseAssetId;
      const isWatchlist = watchlistSet.has(item.id);
      const isExpanded = !isEdit && state.expandedMobileIds.has(item.id);
      const localizedName = getLocalizedAssetName(item);
      const subtitle = getAssetEverydaySubtitle(item);
      const pricing = computeRowPricingModel(item);
      const { midNum, buyNum, sellNum, midDisplay, buyDisplay, sellDisplay, isUsdPriced, isStrongFiat } = pricing;
      const localTag = formatLocalUnitTag(item, isAr);
      const perUsdFormatted = isUsdPriced ? midDisplay : `${midDisplay} ${localTag}`;
      const change24hHtml = renderChange24hBadge(item, isAr);
      const sparkPoints = extractSparklinePoints(item);
      const sparkSvg = renderSparklineSvg(sparkPoints);
      const starHtml = isWatchlist
        ? `<span class="rp-watchlist-star" title="${isAr ? "في قائمتي" : "In watchlist"}" aria-label="${isAr ? "في قائمتي" : "In watchlist"}">★</span>`
        : "";

      const prevNum = state.lastRenderedRates[item.id];
      let tickFlashCls = "";
      if (Number.isFinite(prevNum) && Number.isFinite(midNum) && prevNum !== midNum) {
        tickFlashCls = midNum > prevNum ? "rp-tick-up" : "rp-tick-down";
      }
      state.lastRenderedRates[item.id] = midNum;

      // Subtle everyday helper line under reference price (old SYP conversion, per-gram, or unit label)
      let perUsdHelper = "";
      let oldSypExpandedNote = "";
      if (item.id === "SYP" && Number.isFinite(midNum) && midNum > 0) {
        const oldSypStr = Math.round(midNum * 100).toLocaleString("en-US");
        perUsdHelper = isAr
          ? `<span class="block text-[11px] rp-text-secondary tabular-nums">تعادل <bdi dir="ltr">${escapeHtml(oldSypStr)}</bdi> ل.س قديمة</span>`
          : `<span class="block text-[11px] rp-text-secondary tabular-nums">= <bdi dir="ltr">${escapeHtml(oldSypStr)}</bdi> old SYP</span>`;
        oldSypExpandedNote = isAr
          ? `<span class="text-[11px] rp-text-secondary tabular-nums">تعادل <bdi dir="ltr">${escapeHtml(oldSypStr)}</bdi> ل.س قديمة</span>`
          : `<span class="text-[11px] rp-text-secondary tabular-nums">= <bdi dir="ltr">${escapeHtml(oldSypStr)}</bdi> old SYP</span>`;
      } else if (item.category === "gold") {
        const unitSub =
          item.unitTag === "g"
            ? isAr
              ? "للغرام الواحد"
              : "Per 1 gram"
            : isAr
            ? "للأونصة العالمية"
            : "Per troy ounce";
        perUsdHelper = `<span class="block text-[11px] rp-text-secondary">${escapeHtml(unitSub)}</span>`;
      } else if (item.category === "crypto" || isStrongFiat) {
        perUsdHelper = `<span class="block text-[11px] rp-text-secondary"><bdi dir="ltr">1 ${escapeHtml(item.code)}</bdi></span>`;
      } else {
        perUsdHelper = `<span class="block text-[11px] rp-text-secondary">${isAr ? "مقابل 1 دولار" : "Per $1 USD"}</span>`;
      }

      const editStripHtml = isEdit
        ? `
          <div style="grid-column: 1 / -1;" class="flex items-center justify-between gap-2 pb-2 mb-1 border-b rp-border-soft" dir="ltr">
            <span class="rp-drag-handle inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-xs font-bold select-none"
              data-ws-drag-handle="${escapeHtml(item.id)}" title="Drag to reorder">⋮⋮</span>
            <div class="inline-flex items-center gap-1.5">
              <button type="button" data-ws-pin="${escapeHtml(item.id)}" title="Pin to Top"
                class="rp-btn-secondary w-7 h-7 inline-flex items-center justify-center rounded-lg text-xs cursor-pointer">📌</button>
              <button type="button" data-ws-up="${escapeHtml(item.id)}" title="Move Up"
                class="rp-btn-secondary w-7 h-7 inline-flex items-center justify-center rounded-lg text-xs font-bold cursor-pointer">↑</button>
              <button type="button" data-ws-down="${escapeHtml(item.id)}" title="Move Down"
                class="rp-btn-secondary w-7 h-7 inline-flex items-center justify-center rounded-lg text-xs font-bold cursor-pointer">↓</button>
              <button type="button" data-ws-remove="${escapeHtml(item.id)}" title="Remove"
                class="rp-pill-sell w-7 h-7 inline-flex items-center justify-center rounded-lg text-xs font-extrabold cursor-pointer">✕</button>
            </div>
          </div>
        `
        : "";

      const mobileExpandHtml = isExpanded
        ? `
          <div class="rp-mobile-expand sm:hidden flex flex-wrap items-center justify-between gap-2 text-xs" data-mobile-expanded-panel="${escapeHtml(item.id)}">
            <div class="flex flex-wrap items-center gap-3">
              <div class="flex items-center gap-1.5">
                <span class="text-[11px] font-bold rp-text-secondary">${escapeHtml(t.colBuy)}:</span>
                <span class="rp-quote-cell text-xs font-bold tabular-nums" dir="ltr">${escapeHtml(buyDisplay)}</span>
              </div>
              <div class="flex items-center gap-1.5">
                <span class="text-[11px] font-bold rp-text-secondary">${escapeHtml(t.colSell)}:</span>
                <span class="rp-quote-cell text-xs font-bold tabular-nums" dir="ltr">${escapeHtml(sellDisplay)}</span>
              </div>
              ${sparkSvg}
              ${oldSypExpandedNote}
            </div>
            <button type="button" data-open-detail="${escapeHtml(item.id)}"
              class="rp-btn-secondary px-2.5 py-1 rounded-lg text-[11px] font-bold cursor-pointer whitespace-nowrap">
              ${escapeHtml(t.mobileDetailsBtn)}
            </button>
          </div>
        `
        : "";

      return `
        <div data-ws-card="${escapeHtml(item.id)}"
          data-mid-val="${escapeHtml(String(midNum))}"
          data-buy-val="${escapeHtml(String(buyNum))}"
          data-sell-val="${escapeHtml(String(sellNum))}"
          data-active-base="${isBase ? "true" : "false"}"
          data-watchlist="${isWatchlist ? "true" : "false"}"
          data-expanded="${isExpanded ? "true" : "false"}"
          ${isEdit ? 'draggable="true"' : `data-select-asset="${escapeHtml(item.id)}" role="button" tabindex="0" aria-expanded="${isExpanded ? "true" : "false"}"`}
          class="rp-board-row rp-rates-grid px-3 sm:px-4 py-3 select-none ${
            isEdit ? "rp-edit-row" : "cursor-pointer"
          }">
          ${editStripHtml}
          <!-- Col 1: Currency & Asset (Flag, 2-Line Wrap Name, optional ★, Subtitle) -->
          <div class="flex items-center gap-2.5 sm:gap-3 min-w-0">
            ${renderAssetIconBadge(item)}
            <div class="min-w-0">
              <div class="flex items-start gap-1.5 min-w-0">
                ${starHtml}
                <span class="text-sm sm:text-[15px] font-bold rp-text-primary rp-asset-name">${escapeHtml(localizedName)}</span>
                <span class="hidden md:inline text-xs font-bold rp-text-secondary shrink-0 mt-0.5" dir="ltr">${escapeHtml(item.code)}</span>
              </div>
              <span class="block text-xs rp-text-secondary leading-snug mt-0.5">${escapeHtml(subtitle)}</span>
            </div>
          </div>

          <!-- Mobile (<640px) Compact Col: Big Mid Price + 24h Direction Only -->
          <div class="sm:hidden flex items-center justify-end gap-2 shrink-0">
            <div class="flex flex-col items-end gap-0.5">
              <span class="text-[15px] font-extrabold rp-text-primary tabular-nums leading-tight ${tickFlashCls}" dir="ltr">
                ${escapeHtml(perUsdFormatted)}
              </span>
              ${change24hHtml}
            </div>
            ${isEdit ? "" : `<span class="rp-row-chevron" aria-hidden="true">▾</span>`}
          </div>

          <!-- Desktop Col 2: Price / Per $1 + Inline 7-Day Sparkline (60x20, hidden if < 3 pts) -->
          <div class="hidden sm:block text-end min-w-0">
            <div class="inline-flex items-center justify-end gap-2 max-w-full">
              ${sparkSvg}
              <span class="inline-block text-sm font-extrabold rp-text-primary tabular-nums truncate ${tickFlashCls}" dir="ltr">
                ${escapeHtml(perUsdFormatted)}
              </span>
            </div>
            ${perUsdHelper}
          </div>

          <!-- Desktop Col 3: 24h Direction (ONLY column with red/green semantic color) -->
          <div class="hidden sm:flex justify-end min-w-0" data-col="change24h">
            ${change24hHtml}
          </div>

          <!-- Desktop Col 4: Neutral Muted Buy -->
          <div class="hidden sm:flex justify-end min-w-0" data-col="buy">
            <span class="rp-quote-cell text-xs sm:text-[13px] font-semibold tabular-nums truncate max-w-full" dir="ltr">
              ${escapeHtml(buyDisplay)}
            </span>
          </div>

          <!-- Desktop Col 5: Neutral Muted Sell -->
          <div class="hidden sm:flex justify-end min-w-0" data-col="sell">
            <span class="rp-quote-cell text-xs sm:text-[13px] font-semibold tabular-nums truncate max-w-full" dir="ltr">
              ${escapeHtml(sellDisplay)}
            </span>
          </div>

          ${mobileExpandHtml}
        </div>
        ${
          item.id === "USDT" && !isEdit
            ? (() => {
                const affEnabled = Boolean(AFFILIATES_ENABLED && MONETIZATION_CONFIG?.AFFILIATES_ENABLED !== false);
                const exPartners = selectNativeAffiliateCards({
                  countryCode: state.visitorCountry,
                  affiliatesConfig: MONETIZATION_CONFIG?.affiliates || {},
                  affiliatesEnabled: affEnabled,
                  slot: "usdt",
                  maxCount: 1,
                });
                if (exPartners.length === 0) return "";
                const sponsorTag = isAr ? "إعلان / Sponsored" : "Sponsored / إعلان";
                const linksHtml = exPartners
                  .map((p) => {
                    const rule = PARTNER_GEO_RULES[p.id] || p;
                    const cta = isAr ? rule.ctaAr : rule.ctaEn;
                    return `<a href="${safeHref(p.url)}" rel="sponsored noopener" target="_blank" data-aff-partner="${escapeHtml(p.id)}" class="rp-btn-secondary px-2.5 py-1 rounded-lg text-[11px] font-bold whitespace-nowrap">${escapeHtml(cta)} ↗</a>`;
                  })
                  .join("");
                return `<div class="rp-board-row flex flex-wrap items-center justify-between gap-2 px-3 sm:px-4 py-2 text-[11px] rp-subtle" data-aff-slot="usdt"><span class="font-bold rp-text-secondary">${escapeHtml(sponsorTag)}</span><div class="flex flex-wrap items-center gap-1.5">${linksHtml}</div></div>`;
              })()
            : ""
        }
        ${
          !isEdit && (item.id === "SYP" || item.id === "TRY" || item.id === "EGP") && !visibleAssets.slice(0, visibleAssets.indexOf(item)).some((prev) => prev.id === "SYP" || prev.id === "TRY" || prev.id === "EGP")
            ? (() => {
                const affEnabled = Boolean(AFFILIATES_ENABLED && MONETIZATION_CONFIG?.AFFILIATES_ENABLED !== false);
                const remPartners = selectNativeAffiliateCards({
                  countryCode: state.visitorCountry,
                  affiliatesConfig: MONETIZATION_CONFIG?.affiliates || {},
                  affiliatesEnabled: affEnabled,
                  slot: "remittance",
                  maxCount: 1,
                });
                if (remPartners.length === 0) return "";
                const sponsorTag = isAr ? "إعلان / Sponsored" : "Sponsored / إعلان";
                const linksHtml = remPartners
                  .map((p) => {
                    const rule = PARTNER_GEO_RULES[p.id] || p;
                    const cta = isAr ? rule.ctaAr : rule.ctaEn;
                    return `<a href="${safeHref(p.url)}" rel="sponsored noopener" target="_blank" data-aff-partner="${escapeHtml(p.id)}" class="rp-btn-secondary px-2.5 py-1 rounded-lg text-[11px] font-bold whitespace-nowrap">${escapeHtml(cta)} ↗</a>`;
                  })
                  .join("");
                return `<div class="rp-board-row flex flex-wrap items-center justify-between gap-2 px-3 sm:px-4 py-2 text-[11px] rp-subtle" data-aff-slot="remittance"><span class="font-bold rp-text-secondary">${escapeHtml(sponsorTag)}</span><div class="flex flex-wrap items-center gap-1.5">${linksHtml}</div></div>`;
              })()
            : ""
        }
      `;
    })
    .join("");
}

function translateFundingSignal(signal) {
  const raw = String(signal || "neutral_carry");
  const isAr = state.lang === "ar";
  if (raw === "neutral_carry") return isAr ? "توازن محايد" : "Neutral carry";
  const parts = raw.split("_");
  if (parts.length === 4 && parts[0] === "short" && parts[2] === "long") {
    const shortEx = parts[1].toUpperCase();
    const longEx = parts[3].toUpperCase();
    return isAr ? `بيع ${shortEx} · شراء ${longEx}` : `Short ${shortEx} · Long ${longEx}`;
  }
  return raw.replace(/_/g, " ");
}

function renderFundingSpreads() {
  const panel = document.getElementById("funding-panel");
  const tbody = document.getElementById("funding-table-body");
  const mobileFundingBtn = document.querySelector('.mobile-nav-btn[data-tab="funding"]');
  const flags = FEATURE_FLAGS || MONETIZATION_CONFIG?.FEATURE_FLAGS || {};
  if (!tbody) return;

  if (flags.showFundingSpreads === false) {
    state.sectionAvailable.funding = false;
    panel?.classList.add("hidden");
    mobileFundingBtn?.classList.add("hidden");
    return;
  }

  const cryptoMap = state.feed?.crypto?.assets || {};
  const rowsHtml = ["BTC", "ETH", "SOL"]
    .map((sym) => {
      const entry = cryptoMap[sym];
      if (!entry?.funding) return "";
      const f = entry.funding;
      const isNeutral = f.arbitrage_signal === "neutral_carry";
      const pillClass = isNeutral
        ? "bg-slate-800 text-slate-300 border-slate-700"
        : "bg-amber-500/15 text-amber-300 border-amber-500/35";

      return `
        <tr class="border-b border-slate-800/70 hover:bg-slate-800/35 transition-colors">
          <td class="py-2 px-2">
            <div class="font-bold text-xs text-white font-mono" dir="ltr">${escapeHtml(sym)}</div>
            <div class="text-[10px] text-slate-400 font-mono" dir="ltr">$${escapeHtml(entry.spot_price)}</div>
          </td>
          <td class="py-2 px-1.5 font-mono text-[11px] sm:text-xs text-slate-200 tabular-nums whitespace-nowrap" dir="ltr">
            <span class="block text-[9px] sm:text-[10px] uppercase text-slate-400">${escapeHtml(f.primary_exchange)}</span>
            ${escapeHtml(f.primary_rate)}
          </td>
          <td class="py-2 px-1.5 font-mono text-[11px] sm:text-xs text-slate-200 tabular-nums whitespace-nowrap hidden sm:table-cell" dir="ltr">
            <span class="block text-[9px] sm:text-[10px] uppercase text-slate-400">${escapeHtml(f.secondary_exchange)}</span>
            ${escapeHtml(f.secondary_rate)}
          </td>
          <td class="py-2 px-1.5 font-mono text-[11px] sm:text-xs font-bold text-emerald-300 tabular-nums whitespace-nowrap" dir="ltr">
            ${escapeHtml(f.spread_bps)} bps
          </td>
          <td class="py-2 px-1.5 font-mono text-[11px] sm:text-xs font-bold text-amber-300 tabular-nums whitespace-nowrap" dir="ltr">
            ${escapeHtml(f.annualized_spread_pct)}%
          </td>
          <td class="py-2 px-2 text-end">
            <span class="inline-block text-[10px] font-mono font-semibold px-1.5 py-0.5 rounded border leading-tight max-w-[7.5rem] text-center ${pillClass}" dir="${state.lang === "ar" ? "rtl" : "ltr"}">
              ${escapeHtml(translateFundingSignal(f.arbitrage_signal))}
            </span>
          </td>
        </tr>
      `;
    })
    .filter(Boolean);

  tbody.innerHTML = rowsHtml.join("");
  const hasRows = rowsHtml.length > 0;
  state.sectionAvailable.funding = hasRows || flags.autoHideEmptySections === false;
  if (!state.sectionAvailable.funding) {
    panel?.classList.add("hidden");
    mobileFundingBtn?.classList.add("hidden");
  } else {
    mobileFundingBtn?.classList.remove("hidden");
  }
}

function renderVerifiedNews() {
  const listEl = document.getElementById("news-feed-list");
  if (!listEl) return;

  const t = TRANSLATIONS[state.lang];
  const isAr = state.lang === "ar";
  const maxAgeMs = 30 * 24 * 60 * 60 * 1000;
  const freshItems = (state.feed?.news || []).filter((item) => {
    const pubMs = Date.parse(item?.published_at || "");
    if (!Number.isFinite(pubMs)) return true;
    return Date.now() - pubMs <= maxAgeMs;
  });

  listEl.innerHTML = freshItems
    .map((item) => {
      const copy = isAr ? item.ar : item.en;
      const pw = item.priced_in_warning || {};
      const pwText = isAr ? pw.ar : pw.en;

      const pwStyle = pw.active
        ? pw.severity === "high"
          ? "bg-rose-950/50 border-rose-500/40 text-rose-200"
          : "bg-amber-950/50 border-amber-500/40 text-amber-200"
        : "bg-emerald-950/35 border-emerald-500/30 text-emerald-200";

      const biasPills = Object.entries(item.assets_bias_24h || {})
        .map(([assetKey, dir]) => {
          const cls =
            dir === "bullish"
              ? "bg-emerald-500/15 text-emerald-300 border-emerald-500/30"
              : dir === "bearish"
              ? "bg-rose-500/15 text-rose-300 border-rose-500/30"
              : "bg-slate-800/90 text-slate-300 border-slate-700";
          const dirLabel =
            dir === "bullish" ? t.biasBullish : dir === "bearish" ? t.biasBearish : t.biasNeutral;
          return `<span class="inline-flex items-center gap-1 text-[10px] font-semibold px-2 py-0.5 rounded border ${cls}">
            <strong class="font-mono" dir="ltr">${escapeHtml(assetKey)}</strong> ${escapeHtml(dirLabel)}
          </span>`;
        })
        .join("");

      const pubShort = item.published_at ? formatLocalTime(item.published_at, state.lang, { includeDate: true }) : "";

      return `
        <article class="p-4 rounded-xl bg-slate-900/75 border border-slate-800/90 hover:border-slate-700 transition-colors space-y-3">
          <div class="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <div class="flex items-center gap-2">
              <a href="${safeHref(item.source_url)}" target="_blank" rel="noopener noreferrer"
                class="inline-flex items-center gap-1 font-bold text-amber-300 hover:text-amber-200 underline decoration-amber-500/40">
                <span>${escapeHtml(item.source_name)}</span>
                <span aria-hidden="true">↗</span>
              </a>
              <span class="text-slate-400 font-mono" dir="ltr">${escapeHtml(pubShort)}</span>
            </div>
            <div class="flex items-center gap-1.5">
              ${
                item.auditor_verified
                  ? `<span class="px-2 py-0.5 rounded-full text-[10px] font-bold bg-emerald-500/15 text-emerald-300 border border-emerald-500/30">✓ ${escapeHtml(t.auditorVerified)}</span>`
                  : ""
              }
            </div>
          </div>

          <h3 class="text-sm sm:text-base font-bold text-white leading-snug">
            ${escapeHtml(copy?.title || "")}
          </h3>

          <p class="text-xs text-slate-300 leading-relaxed">
            ${escapeHtml(copy?.summary || "")}
          </p>

          <div class="p-2.5 rounded-lg bg-slate-950/70 border border-slate-800/80">
            <span class="block text-[10px] font-bold uppercase tracking-wider text-amber-400 mb-0.5">
              ${escapeHtml(t.macroThesisLabel)}
            </span>
            <p class="text-xs text-slate-200 leading-relaxed">${escapeHtml(copy?.macro_thesis || "")}</p>
          </div>

          <div class="p-2.5 rounded-lg border text-[11px] leading-relaxed ${pwStyle}">
            <strong class="font-bold">${escapeHtml(pw.active ? t.pricedInActive : t.pricedInFresh)}:</strong>
            ${escapeHtml(pwText || "")}
          </div>

          <div class="flex flex-wrap gap-1.5 pt-0.5">
            ${biasPills}
          </div>
        </article>
      `;
    })
    .join("");
}

// ---------------------------------------------------------------------------
// 5. VIP Telegram Price Alert Engine
// ---------------------------------------------------------------------------

function renderVipAlertsList() {
  const listEl = document.getElementById("active-alerts-list");
  const badgeEl = document.getElementById("vip-badge-count");
  const t = TRANSLATIONS[state.lang];

  if (badgeEl) {
    badgeEl.textContent = String(state.alerts.length);
    badgeEl.classList.toggle("hidden", state.alerts.length === 0);
  }
  if (!listEl) return;

  if (state.alerts.length === 0) {
    listEl.innerHTML = `<p class="text-xs rp-text-secondary py-3 text-center">${escapeHtml(t.noActiveAlerts)}</p>`;
    return;
  }

  listEl.innerHTML = state.alerts
    .map(
      (al) => `
      <div class="flex items-center justify-between gap-2 p-2.5 rounded-xl rp-subtle">
        <div class="text-xs inline-flex items-center gap-1.5">
          ${al.assetId === "SYP" ? getSyriaRevolutionFlagSvg("w-[18px] h-[12px] rounded-[2px] shrink-0") : ""}
          <span class="font-bold rp-text-accent" dir="ltr">${escapeHtml(al.assetId)}</span>
          <span class="rp-text-secondary mx-1">${al.condition === "above" ? "≥" : "≤"}</span>
          <span class="font-bold rp-text-primary tabular-nums" dir="ltr">${escapeHtml(al.targetPrice)}</span>
          ${
            al.triggered
              ? `<span class="ms-1.5 px-1.5 py-0.5 text-[10px] rp-pill-buy font-bold">TRIGGERED</span>`
              : ""
          }
        </div>
        <button type="button" data-delete-alert="${escapeHtml(al.id)}"
          class="text-[11px] font-bold rp-pill-sell px-2 py-1 cursor-pointer">
          ${escapeHtml(t.deleteAlertLabel)}
        </button>
      </div>
    `
    )
    .join("");
}

function evaluateLocalPriceAlerts() {
  if (!state.catalog || state.alerts.length === 0) return;
  let updated = false;

  for (const al of state.alerts) {
    if (al.triggered) continue;
    const item = state.catalog.byId[al.assetId];
    if (!item) continue;
    const currentScaled = parseDecimalToScaled(item.spotDisplay);
    const targetScaled = parseDecimalToScaled(al.targetPrice);
    if (currentScaled === null || targetScaled === null) continue;

    const hit =
      (al.condition === "above" && currentScaled >= targetScaled) ||
      (al.condition === "below" && currentScaled <= targetScaled);

    if (hit) {
      al.triggered = true;
      updated = true;
      showToast(
        state.lang === "ar"
          ? `تنبيه VIP: وصل ${al.assetId} إلى ${item.spotDisplay}!`
          : `VIP Alert Triggered: ${al.assetId} reached ${item.spotDisplay}!`
      );
    }
  }

  if (updated) {
    saveStoredAlerts();
    renderVipAlertsList();
  }
}

// ---------------------------------------------------------------------------
// 6. Automatic Device Detection (Mobile / Tablet / Desktop / Wide) & Modals
// ---------------------------------------------------------------------------

function detectAndApplyDeviceProfile() {
  const vw = Math.max(
    320,
    Math.round(window.innerWidth || document.documentElement.clientWidth || 1024)
  );
  const vh = Math.max(
    320,
    Math.round(
      window.visualViewport?.height || window.innerHeight || document.documentElement.clientHeight || 768
    )
  );
  const device =
    vw < 768 ? "mobile" : vw < 1024 ? "tablet" : vw < 1536 ? "desktop" : "wide";
  const orientation = vw >= vh ? "landscape" : "portrait";
  const isTouch =
    (typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches) ||
    (navigator.maxTouchPoints || 0) > 0;

  state.deviceProfile = device;
  const root = document.documentElement;
  root.dataset.device = device;
  root.dataset.orientation = orientation;
  root.dataset.touch = isTouch ? "true" : "false";
  root.style.setProperty("--rp-vw", `${vw}px`);
  root.style.setProperty("--rp-vh", `${(vh * 0.01).toFixed(2)}px`);

  const headerEl = document.querySelector("header.rp-header");
  if (headerEl) {
    const syncHeaderHeight = () => {
      const h = Math.round(headerEl.getBoundingClientRect().height);
      if (h > 40) {
        root.style.setProperty("--rp-header-h", `${h}px`);
      }
    };
    if (typeof window.requestAnimationFrame === "function") {
      window.requestAnimationFrame(syncHeaderHeight);
    } else {
      syncHeaderHeight();
    }
  }
  return device;
}

function syncBodyScrollLock() {
  const modalIds = [
    "modal-quote-card",
    "modal-vip-alerts",
    "modal-personal-bot",
    "modal-asset-picker",
    "modal-auth-sync",
    "modal-asset-detail",
    "modal-usdt-upgrade",
  ];
  const anyOpen = modalIds.some((id) => {
    const el = document.getElementById(id);
    return el && !el.classList.contains("hidden");
  });
  document.body.style.overflow = anyOpen ? "hidden" : "";
}

function openPersonalBotModal() {
  closeVipAlertsModal();
  const modal = document.getElementById("modal-personal-bot");
  if (!modal) return;
  quantBotController.renderAll?.();
  modal.classList.remove("hidden");
  modal.classList.add("flex");
  syncBodyScrollLock();
  setTimeout(() => document.getElementById("pbot-search-input")?.focus(), 40);
  triggerTelegramHaptic("light");
}

function closePersonalBotModal() {
  const modal = document.getElementById("modal-personal-bot");
  if (!modal) return;
  modal.classList.add("hidden");
  modal.classList.remove("flex");
  syncBodyScrollLock();
}

function applyMobileTabVisibility() {
  document.documentElement.dataset.mobileTab = state.mobileTab;
  const isTabletOrDesktop = window.matchMedia("(min-width: 768px)").matches;
  const ratesPanel = document.getElementById("rates-panel");
  const converterPanel = document.getElementById("converter-panel");
  const outlookCard = document.getElementById("market-outlook-card");

  if (isTabletOrDesktop) {
    ratesPanel?.classList.remove("hidden");
    converterPanel?.classList.remove("hidden");
    outlookCard?.classList.remove("hidden");
  } else {
    const showRates = state.mobileTab === "rates" || state.mobileTab === "customize";
    const showConverter = state.mobileTab === "converter";
    ratesPanel?.classList.toggle("hidden", !showRates);
    converterPanel?.classList.toggle("hidden", !showConverter);
    outlookCard?.classList.remove("hidden");
  }

  document.querySelectorAll(".mobile-nav-btn").forEach((btn) => {
    const tab = btn.getAttribute("data-tab");
    const active =
      tab === state.mobileTab || (tab === "customize" && state.editMode && state.mobileTab === "rates");
    btn.setAttribute("data-active", active ? "true" : "false");
    btn.setAttribute("aria-pressed", active ? "true" : "false");
  });
}

function openQuoteCardModal() {
  const modal = document.getElementById("modal-quote-card");
  const canvas = document.getElementById("quote-card-canvas");
  if (!modal || !canvas) return;
  renderQuoteCardCanvas(canvas, state);
  modal.classList.remove("hidden");
  modal.classList.add("flex");
  syncBodyScrollLock();
  triggerTelegramHaptic("medium");
}

function closeQuoteCardModal() {
  const modal = document.getElementById("modal-quote-card");
  if (!modal) return;
  modal.classList.add("hidden");
  modal.classList.remove("flex");
  syncBodyScrollLock();
}

function openVipAlertsModal() {
  const modal = document.getElementById("modal-vip-alerts");
  if (!modal) return;
  const alertSelect = document.getElementById("alert-asset-select");
  const priceInput = document.getElementById("alert-price-input");
  if (alertSelect && priceInput && !priceInput.value && state.catalog) {
    const chosen = state.catalog.byId[alertSelect.value] || state.catalog.byId.XAU_OZ;
    if (chosen) priceInput.value = chosen.spotDisplay;
  }
  renderVipAlertsList();
  modal.classList.remove("hidden");
  modal.classList.add("flex");
  syncBodyScrollLock();
  triggerTelegramHaptic("medium");
}

function closeVipAlertsModal() {
  const modal = document.getElementById("modal-vip-alerts");
  if (!modal) return;
  modal.classList.add("hidden");
  modal.classList.remove("flex");
  syncBodyScrollLock();
}

// ---------------------------------------------------------------------------
// 6b. Workspace Persistence, Asset Search Picker & Supabase Email Sync
// ---------------------------------------------------------------------------

let cloudSyncTimer = null;
function scheduleCloudWorkspaceSync() {
  if (!state.authSession) return;
  clearTimeout(cloudSyncTimer);
  cloudSyncTimer = setTimeout(async () => {
    await upsertCloudLayout(state.authSession, state.workspace);
  }, 800);
}

function commitWorkspaceChange(nextWorkspace, { rebuildCatalog = false, toastMsg = null } = {}) {
  state.workspace = saveWorkspaceLocal(nextWorkspace);
  if (rebuildCatalog) {
    rebuildCatalogFromState();
  }
  populateAssetSelectors();
  renderConversionMatrix();
  renderContextualAffiliateCta();
  if (!document.getElementById("modal-asset-picker")?.classList.contains("hidden")) {
    renderAssetPickerResults();
  }
  scheduleCloudWorkspaceSync();
  if (toastMsg) showToast(toastMsg);
}

function openAssetPickerModal() {
  const modal = document.getElementById("modal-asset-picker");
  if (!modal) return;
  const searchInput = document.getElementById("asset-search-input");
  if (searchInput) {
    searchInput.placeholder = TRANSLATIONS[state.lang].pickerSearchPlaceholder;
    searchInput.value = state.pickerQuery;
  }
  renderAssetPickerResults();
  modal.classList.remove("hidden");
  modal.classList.add("flex");
  syncBodyScrollLock();
  setTimeout(() => searchInput?.focus(), 40);
  triggerTelegramHaptic("light");
}

function closeAssetPickerModal() {
  const modal = document.getElementById("modal-asset-picker");
  if (!modal) return;
  modal.classList.add("hidden");
  modal.classList.remove("flex");
  syncBodyScrollLock();
}

async function runRemoteCmcSearch(queryText) {
  const q = String(queryText || "").trim();
  if (q.length < 2) return;
  state.pickerRemoteLoading = true;
  renderAssetPickerResults();

  try {
    const endpoint = String(CMC_SEARCH_API_URL || "/api/cmc-search").trim();
    const resp = await fetch(`${endpoint}?q=${encodeURIComponent(q)}`);
    if (resp.ok) {
      const data = await resp.json();
      state.pickerRemoteResults = Array.isArray(data?.results) ? data.results : [];
    } else {
      state.pickerRemoteResults = [];
    }
  } catch {
    state.pickerRemoteResults = [];
  } finally {
    state.pickerRemoteLoading = false;
    renderAssetPickerResults();
  }
}

const ARABIC_ASSET_SYNONYMS = {
  "سولانا": "SOL",
  "السولانا": "SOL",
  "بيتكوين": "BTC",
  "بتكوين": "BTC",
  "البيتكوين": "BTC",
  "ايثيريوم": "ETH",
  "ايثريوم": "ETH",
  "ريبل": "XRP",
  "تيثر": "USDT",
  "دوجكوين": "DOGE",
  "تون": "TON",
  "تونكوين": "TON",
  "كاردانو": "ADA",
  "بيبي": "PEPE",
  "شيبا": "SHIB",
  "بينانس": "BNB",
  "ذهب": "XAU",
  "الذهب": "XAU",
  "فضه": "XAG",
  "الفضه": "XAG",
  "دولار": "USD",
  "يورو": "EUR",
  "استرليني": "GBP",
  "باوند": "GBP",
  "ليره سوريه": "SYP",
  "سوري": "SYP",
  "ليره تركيه": "TRY",
  "تركي": "TRY",
  "جنيه مصري": "EGP",
  "مصري": "EGP",
  "ريال سعودي": "SAR",
  "درهم اماراتي": "AED",
  "دينار اردني": "JOD",
  "دينار كويتي": "KWD",
  "دينار عراقي": "IQD",
  "روبل": "RUB",
};

function normalizeSearchToken(raw) {
  return String(raw || "")
    .trim()
    .toLowerCase()
    .replace(/[أإآ]/g, "ا")
    .replace(/ة/g, "ه")
    .replace(/ى/g, "ي");
}

function renderAssetPickerResults() {
  const listEl = document.getElementById("asset-picker-results");
  const remoteBtn = document.getElementById("btn-cmc-remote-search");
  if (!listEl || !state.catalog) return;

  const t = TRANSLATIONS[state.lang];
  const q = state.pickerQuery.trim().toLowerCase();
  const qNorm = normalizeSearchToken(q);
  const synCode = ARABIC_ASSET_SYNONYMS[qNorm] || "";
  const activeSet = new Set(state.workspace?.ordered_ids || []);

  document.querySelectorAll(".picker-tab-btn").forEach((btn) => {
    const active = btn.getAttribute("data-picker-tab") === state.pickerTab;
    btn.className = active
      ? "picker-tab-btn rp-btn-primary px-3 py-1 rounded-xl text-xs font-bold cursor-pointer"
      : "picker-tab-btn rp-btn-secondary px-3 py-1 rounded-xl text-xs font-semibold cursor-pointer";
  });

  if (remoteBtn) {
    remoteBtn.classList.toggle("hidden", q.length < 2);
  }

  const localMatches = state.catalog.allSearchable.filter((item) => {
    if (state.pickerTab !== "all" && item.category !== state.pickerTab) return false;
    if (!q) return true;
    const arAssetName = TRANSLATIONS.ar?.assets?.[item.id] || "";
    const enAssetName = TRANSLATIONS.en?.assets?.[item.id] || "";
    const hay = normalizeSearchToken(
      `${item.id} ${item.code} ${item.nameEn || ""} ${item.nameAr || ""} ${arAssetName} ${enAssetName} ${getLocalizedAssetName(item)}`
    );
    if (synCode && String(item.code || "").toUpperCase() === synCode) return true;
    return hay.includes(qNorm);
  });

  // Prioritize exact symbol matches & primary market-cap rank first, then deduplicate by category+code
  if (q) {
    localMatches.sort((a, b) => {
      const aCode = String(a.code || "").toLowerCase();
      const bCode = String(b.code || "").toLowerCase();
      const aExact = (synCode && aCode === synCode.toLowerCase()) || aCode === qNorm ? 0 : aCode.startsWith(qNorm) ? 1 : 2;
      const bExact = (synCode && bCode === synCode.toLowerCase()) || bCode === qNorm ? 0 : bCode.startsWith(qNorm) ? 1 : 2;
      if (aExact !== bExact) return aExact - bExact;
      const aRank = Number(a.cmcRank || 999999);
      const bRank = Number(b.cmcRank || 999999);
      return aRank - bRank;
    });
  }

  const dedupedLocal = [];
  const seenCodeKeys = new Set();
  for (const item of localMatches) {
    const codeKey =
      item.category === "gold"
        ? `gold:${item.id}`
        : `${item.category}:${String(item.code || item.id).toUpperCase()}`;
    if (seenCodeKeys.has(codeKey)) continue;
    seenCodeKeys.add(codeKey);
    dedupedLocal.push(item);
  }

  // Merge remote online World Fiat & Crypto results if available (strictly deduplicated by id AND code)
  const existingIds = new Set(dedupedLocal.map((x) => x.id));
  const combined = [...dedupedLocal.slice(0, 80)];
  for (const rc of state.pickerRemoteResults) {
    if (!rc?.id || existingIds.has(rc.id)) continue;
    const isRemoteFiat = rc.category === "fiat" && rc.units_per_usd;
    const rCat = isRemoteFiat ? "fiat" : "crypto";
    if (state.pickerTab !== "all" && rCat !== state.pickerTab) {
      continue;
    }
    const rCodeKey = `${rCat}:${String(rc.code || rc.symbol || rc.id).toUpperCase()}`;
    if (seenCodeKeys.has(rCodeKey)) continue;
    seenCodeKeys.add(rCodeKey);
    existingIds.add(rc.id);
    combined.push({
      id: rc.id,
      code: rc.code || rc.symbol,
      symbol: rc.symbol || rc.code,
      category: rCat,
      nameEn: rc.name_en || rc.name || rc.symbol,
      nameAr: rc.name_ar || rc.name || rc.symbol,
      spotDisplay: isRemoteFiat ? rc.units_per_usd : rc.price_usd || "0",
      pairLabel: isRemoteFiat ? `USD/${rc.code || rc.symbol}` : `${rc.symbol}/USD`,
      logoUrl: rc.logo_url || "",
      change24hPct: rc.change_24h_pct ?? null,
      cmcId: rc.cmc_id ?? null,
      cmcRank: rc.rank ?? null,
      _remoteDescriptor: rc,
    });
  }

  if (state.pickerRemoteLoading && combined.length === 0) {
    listEl.innerHTML = `<p class="text-xs rp-text-accent py-6 text-center">${escapeHtml(t.pickerRemoteLoading)}</p>`;
    return;
  }

  if (combined.length === 0) {
    listEl.innerHTML = `
      <div class="py-8 px-4 text-center space-y-3">
        <p class="text-xs rp-text-secondary">${escapeHtml(t.pickerNoResults)}</p>
        <button type="button" id="btn-inline-remote-cmc"
          class="rp-btn-accent-soft px-3.5 py-2 rounded-xl text-xs font-bold cursor-pointer">
          ${escapeHtml(t.pickerRemoteSearchBtn)}
        </button>
      </div>
    `;
    return;
  }

  listEl.innerHTML = combined
    .map((item) => {
      const isAdded = activeSet.has(item.id);
      const priceText =
        item.category === "fiat"
          ? `1 USD = ${item.spotDisplay} ${item.code}`
          : `$${item.spotDisplay}`;
      const chgBadge =
        parseRealChange24h(item.change24hPct) !== null
          ? renderChange24hBadge(item, state.lang === "ar")
          : "";
      const rankTag = item.cmcRank
        ? `<span class="text-[10px] rp-text-secondary tabular-nums" dir="ltr">#${Number(item.cmcRank)}</span>`
        : "";
      const btnCls = isAdded ? "rp-pill-buy" : "rp-btn-primary";

      return `
        <div class="flex items-center justify-between gap-2.5 p-2.5 rounded-xl rp-subtle transition-colors">
          <div class="flex items-center gap-2.5 min-w-0">
            ${renderAssetIconBadge(item)}
            <div class="min-w-0">
              <div class="flex items-center gap-1.5">
                <span class="text-xs font-extrabold rp-text-primary" dir="ltr">${escapeHtml(item.code)}</span>
                ${rankTag}
                ${chgBadge}
              </div>
              <p class="text-[11px] rp-text-secondary truncate">${escapeHtml(getLocalizedAssetName(item))}</p>
            </div>
          </div>
          <div class="flex items-center gap-2.5 shrink-0">
            <span class="hidden sm:inline text-xs font-semibold rp-text-primary tabular-nums" dir="ltr">${escapeHtml(priceText)}</span>
            <button type="button" data-picker-toggle="${escapeHtml(item.id)}"
              class="px-3 py-1.5 rounded-xl text-xs font-bold cursor-pointer ${btnCls}">
              ${escapeHtml(isAdded ? t.pickerAddedBtn : t.pickerAddBtn)}
            </button>
          </div>
        </div>
      `;
    })
    .join("");
}

function renderAuthSyncState() {
  const t = TRANSLATIONS[state.lang];
  const dot = document.getElementById("auth-sync-dot");
  const btnLabel = document.getElementById("auth-sync-btn-label");
  const noticeEl = document.getElementById("auth-config-notice");
  const emailForm = document.getElementById("auth-email-form");
  const otpForm = document.getElementById("auth-otp-form");
  const signedInBox = document.getElementById("auth-signed-in-box");
  const emailDisplay = document.getElementById("auth-user-email-display");

  const configured = isCloudSyncConfigured();
  const signedIn = Boolean(state.authSession?.user?.id);
  const headerSyncBtn = document.getElementById("btn-open-auth-sync");

  // Gracefully hide Cloud Sync header trigger if Supabase public credentials are not configured
  if (headerSyncBtn) {
    headerSyncBtn.classList.toggle("hidden", !configured);
  }
  if (dot) {
    dot.classList.toggle("hidden", !signedIn);
  }
  const settingsSyncDot = document.getElementById("header-settings-sync-dot");
  if (settingsSyncDot) {
    settingsSyncDot.classList.toggle("hidden", !signedIn);
  }
  if (btnLabel) {
    btnLabel.textContent = signedIn ? t.menuSyncActive || t.btnEmailSynced : t.menuSyncWorkspace || t.btnEmailSync;
  }
  if (noticeEl) {
    noticeEl.classList.toggle("hidden", configured);
  }
  if (signedIn) {
    emailForm?.classList.add("hidden");
    otpForm?.classList.add("hidden");
    signedInBox?.classList.remove("hidden");
    if (emailDisplay) emailDisplay.textContent = state.authSession.user.email || "";
  } else {
    signedInBox?.classList.add("hidden");
    const waitingOtp = Boolean(state.pendingOtpEmail);
    emailForm?.classList.toggle("hidden", waitingOtp || !configured);
    otpForm?.classList.toggle("hidden", !waitingOtp || !configured);
  }
}

function openAuthSyncModal() {
  setSettingsMenuOpen(false);
  const modal = document.getElementById("modal-auth-sync");
  if (!modal) return;
  renderAuthSyncState();
  modal.classList.remove("hidden");
  modal.classList.add("flex");
  syncBodyScrollLock();
  triggerTelegramHaptic("light");
}

function closeAuthSyncModal() {
  const modal = document.getElementById("modal-auth-sync");
  if (!modal) return;
  modal.classList.add("hidden");
  modal.classList.remove("flex");
  syncBodyScrollLock();
}

async function initCloudAndTelegramSync() {
  // 1. Check Telegram Mini App CloudStorage first
  const tgWs = await loadWorkspaceFromTelegramCloud();
  if (tgWs) {
    const mergedTg = mergeWorkspaces(state.workspace, tgWs);
    state.workspace = saveWorkspaceLocal(mergedTg);
  }

  // 2. Check Supabase Email session (Magic Link redirect or stored session)
  const session = await ensureFreshSession();
  if (session) {
    state.authSession = session;
    const cloudLayout = await fetchCloudLayout(session);
    if (cloudLayout) {
      const merged = mergeWorkspaces(state.workspace, cloudLayout);
      state.workspace = saveWorkspaceLocal(merged);
      await upsertCloudLayout(session, state.workspace);
    } else {
      await upsertCloudLayout(session, state.workspace);
    }
    rebuildCatalogFromState();
    recomputeAndRenderAll();
    quantBotController.syncPersonalBotProfile();
  }
  renderAuthSyncState();
}

function bindWorkspaceDragAndDrop() {
  const grid = document.getElementById("grid-workspace");
  if (!grid) return;

  let draggedId = null;

  // Desktop HTML5 Drag-and-Drop
  grid.addEventListener("dragstart", (e) => {
    if (!state.editMode) return;
    const card = e.target.closest("[data-ws-card]");
    if (!card) return;
    draggedId = card.getAttribute("data-ws-card");
    card.classList.add("rp-dragging");
    if (e.dataTransfer) {
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", draggedId || "");
    }
  });

  grid.addEventListener("dragover", (e) => {
    if (!state.editMode || !draggedId) return;
    e.preventDefault();
    const targetCard = e.target.closest("[data-ws-card]");
    grid.querySelectorAll(".rp-drag-over").forEach((el) => {
      el.classList.remove("rp-drag-over");
    });
    if (targetCard && targetCard.getAttribute("data-ws-card") !== draggedId) {
      targetCard.classList.add("rp-drag-over");
    }
  });

  grid.addEventListener("drop", (e) => {
    if (!state.editMode || !draggedId) return;
    e.preventDefault();
    const targetCard = e.target.closest("[data-ws-card]");
    const targetId = targetCard?.getAttribute("data-ws-card");
    grid.querySelectorAll(".rp-drag-over, .rp-dragging").forEach((el) => {
      el.classList.remove("rp-drag-over", "rp-dragging");
    });
    if (targetId && targetId !== draggedId) {
      commitWorkspaceChange(reorderAssetBefore(state.workspace, draggedId, targetId));
      triggerTelegramHaptic("light");
    }
    draggedId = null;
  });

  grid.addEventListener("dragend", () => {
    grid.querySelectorAll(".rp-drag-over, .rp-dragging").forEach((el) => {
      el.classList.remove("rp-drag-over", "rp-dragging");
    });
    draggedId = null;
  });

  // Mobile Touch Pointer Drag-and-Drop on `.rp-drag-handle`
  let touchDragId = null;
  grid.addEventListener("pointerdown", (e) => {
    if (!state.editMode || e.pointerType === "mouse") return;
    const handle = e.target.closest("[data-ws-drag-handle]");
    if (!handle) return;
    touchDragId = handle.getAttribute("data-ws-drag-handle");
    const card = handle.closest("[data-ws-card]");
    card?.classList.add("rp-dragging");
    e.preventDefault();
  });

  window.addEventListener("pointermove", (e) => {
    if (!touchDragId) return;
    const under = document.elementFromPoint(e.clientX, e.clientY)?.closest?.("[data-ws-card]");
    grid.querySelectorAll(".rp-drag-over").forEach((el) => {
      el.classList.remove("rp-drag-over");
    });
    if (under && under.getAttribute("data-ws-card") !== touchDragId) {
      under.classList.add("rp-drag-over");
    }
  });

  window.addEventListener("pointerup", (e) => {
    if (!touchDragId) return;
    const under = document.elementFromPoint(e.clientX, e.clientY)?.closest?.("[data-ws-card]");
    const targetId = under?.getAttribute("data-ws-card");
    grid.querySelectorAll(".rp-drag-over, .rp-dragging").forEach((el) => {
      el.classList.remove("rp-drag-over", "rp-dragging");
    });
    if (targetId && targetId !== touchDragId) {
      commitWorkspaceChange(reorderAssetBefore(state.workspace, touchDragId, targetId));
      triggerTelegramHaptic("light");
    }
    touchDragId = null;
  });
}

// ---------------------------------------------------------------------------
// 7. Master Render & Event Wiring
// ---------------------------------------------------------------------------

const assetDetailController = createAssetDetailController({
  getState: () => state,
  getLocalizedAssetName,
  setMainBaseAsset: (id) => setActiveBaseAsset(id),
  showToast,
});

const quantBotController = createQuantAndBotController({
  getState: () => state,
  showToast,
  openAuthModal: () => openAuthSyncModal(),
  openPersonalBotModal: () => openPersonalBotModal(),
  onOutlookUpdated: (quantData) => renderDailyHabitPill(quantData),
  syncBodyScrollLock,
  setSectionAvailability: (sectionKey, available) => {
    if (sectionKey in state.sectionAvailable) {
      state.sectionAvailable[sectionKey] = Boolean(available);
      applyMobileTabVisibility();
    }
  },
  jumpToNewsTab: () => {
    if (!window.matchMedia("(min-width: 768px)").matches) {
      state.mobileTab = "rates";
      applyMobileTabVisibility();
    }
  },
});

function setSettingsMenuOpen(open) {
  state.settingsMenuOpen = Boolean(open);
  const menu = document.getElementById("header-settings-menu");
  const trigger = document.getElementById("btn-header-settings");
  if (menu) menu.classList.toggle("hidden", !state.settingsMenuOpen);
  if (trigger) trigger.setAttribute("aria-expanded", state.settingsMenuOpen ? "true" : "false");
}

function recomputeAndRenderAll() {
  applyLanguageAttributes();
  applyTheme(state.theme);
  applyLanguageAwareTelegramLinks(state.lang);
  populateAssetSelectors();
  renderStatusAndTopTicker();
  renderFeedFreshness();
  renderSinceLastVisitStrip();
  renderConversionMatrix();
  renderDailyHabitPill();
  renderSelectedPairChart(false);
  renderContextualAffiliateCta();
  renderNativeAffiliateSlot();
  renderFundingSpreads();
  renderVerifiedNews();
  renderVipAlertsList();
  renderAuthSyncState();
  quantBotController.renderAll();
  assetDetailController.refreshIfOpen();
  const pbotSearch = document.getElementById("pbot-search-input");
  if (pbotSearch) {
    pbotSearch.placeholder = TRANSLATIONS[state.lang]?.pbotSearchPlaceholder || pbotSearch.placeholder;
  }
  document.querySelectorAll("[data-i18n-placeholder]").forEach((el) => {
    const k = el.getAttribute("data-i18n-placeholder");
    if (k && TRANSLATIONS[state.lang]?.[k]) {
      el.placeholder = TRANSLATIONS[state.lang][k];
    }
  });
  document.querySelectorAll("[data-seo-link-ar][data-seo-link-en]").forEach((el) => {
    const txt = el.getAttribute(state.lang === "ar" ? "data-seo-link-ar" : "data-seo-link-en");
    if (txt) el.textContent = txt;
  });
  updateSeoJsonLd(state.feed, state.lang);
  applyMobileTabVisibility();

  const canvas = document.getElementById("quote-card-canvas");
  const quoteModal = document.getElementById("modal-quote-card");
  if (canvas && quoteModal && !quoteModal.classList.contains("hidden")) {
    renderQuoteCardCanvas(canvas, state);
  }
}

function setLanguage(lang) {
  if (lang !== "en" && lang !== "ar") return;
  state.lang = lang;
  localStorage.setItem(STORAGE_KEYS.LANG, lang);
  try {
    if (window.location.protocol.startsWith("http") && window.history?.replaceState) {
      const nextUrl = new URL(window.location.href);
      nextUrl.searchParams.set("lang", lang);
      window.history.replaceState({}, "", nextUrl.toString());
    }
  } catch {
    // Ignore history API restrictions
  }
  triggerTelegramHaptic("light");
  recomputeAndRenderAll();
}

function setActiveBaseAsset(assetId) {
  if (!state.catalog?.byId?.[assetId]) return;
  state.baseAssetId = assetId;
  triggerTelegramHaptic("light");
  populateAssetSelectors();
  renderConversionMatrix();
  renderContextualAffiliateCta();
}

function bindEvents() {
  document.getElementById("btn-lang-en")?.addEventListener("click", () => setLanguage("en"));
  document.getElementById("btn-lang-ar")?.addEventListener("click", () => setLanguage("ar"));

  const amountInput = document.getElementById("converter-amount-input");
  if (amountInput) {
    amountInput.value = state.amount;
    amountInput.addEventListener("input", (e) => {
      // Accept only Western/Arabic-Indic digits and one decimal separator
      const raw = String(e.target.value || "");
      let cleaned = raw.replace(/[^0-9\u0660-\u0669.,\u066B\u066C]/g, "");
      const firstDot = cleaned.search(/[.\u066B]/);
      if (firstDot !== -1) {
        cleaned =
          cleaned.slice(0, firstDot + 1) + cleaned.slice(firstDot + 1).replace(/[.\u066B]/g, "");
      }
      if (cleaned !== raw) e.target.value = cleaned;
      state.amount = cleaned;
      renderConversionMatrix();
    });
  }

  document.getElementById("converter-asset-select")?.addEventListener("change", (e) => {
    setActiveBaseAsset(e.target.value);
  });

  document.getElementById("converter-target-select")?.addEventListener("change", (e) => {
    const nextTarget = e.target.value;
    if (state.catalog?.byId?.[nextTarget]) {
      state.targetAssetId = nextTarget;
      state.selectedChartAssetId = nextTarget;
      renderConverterBaseFlag();
      renderInteractiveConverter();
      renderSelectedPairChart(true);
      triggerTelegramHaptic("light");
    }
  });

  document.getElementById("btn-converter-swap")?.addEventListener("click", (e) => {
    const btn = e.currentTarget;
    const prevBase = state.baseAssetId;
    state.baseAssetId = state.targetAssetId;
    state.targetAssetId = prevBase;
    btn.classList.toggle("rp-swapped");
    triggerTelegramHaptic("light");
    populateAssetSelectors();
    renderConversionMatrix();
    renderContextualAffiliateCta();
  });

  document.getElementById("btn-converter-quote-cta")?.addEventListener("click", openQuoteCardModal);
  document.getElementById("btn-converter-alert-cta")?.addEventListener("click", openVipAlertsModal);

  document.getElementById("btn-header-settings")?.addEventListener("click", (e) => {
    e.stopPropagation();
    setSettingsMenuOpen(!state.settingsMenuOpen);
    triggerTelegramHaptic("light");
  });

  document.getElementById("btn-dismiss-last-visit")?.addEventListener("click", () => {
    state.lastVisitDismissed = true;
    document.getElementById("since-last-visit-strip")?.classList.add("hidden");
  });

  document.getElementById("btn-toggle-theme")?.addEventListener("click", () => {
    applyTheme(state.theme === "dark" ? "light" : "dark");
    setSettingsMenuOpen(false);
    triggerTelegramHaptic("light");
  });

  const setWorkspaceView = (mode) => {
    state.workspaceView = mode === "cards" ? "cards" : "board";
    try {
      localStorage.setItem(STORAGE_KEYS.VIEW_MODE, state.workspaceView);
    } catch {
      // Ignore storage failures
    }
    renderConversionMatrix();
    triggerTelegramHaptic("light");
  };
  document.getElementById("btn-view-board")?.addEventListener("click", () => setWorkspaceView("board"));
  document.getElementById("btn-view-cards")?.addEventListener("click", () => setWorkspaceView("cards"));

  document.getElementById("chart-pair-select")?.addEventListener("change", (e) => {
    const nextId = e.target.value;
    if (state.catalog?.byId?.[nextId]) {
      state.selectedChartAssetId = nextId;
      renderSelectedPairChart(true);
      triggerTelegramHaptic("light");
    }
  });

  document.querySelectorAll(".chart-tf-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedChartTf = btn.getAttribute("data-chart-tf") || "1d";
      renderSelectedPairChart(true);
      triggerTelegramHaptic("light");
    });
  });

  document.getElementById("btn-chart-open-detail")?.addEventListener("click", () => {
    if (state.selectedChartAssetId) {
      assetDetailController.open(state.selectedChartAssetId);
    }
  });

  document.querySelectorAll(".preset-chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      const quickPreset = chip.getAttribute("data-quick-preset");
      if (quickPreset) {
        const [kind, rawVal] = quickPreset.split(":");
        const val = rawVal || "100";
        state.amount = val;
        if (amountInput) amountInput.value = val;
        if (kind === "usd") {
          state.baseAssetId = "USD";
          if (state.targetAssetId === "USD") {
            state.targetAssetId = state.lang === "ar" ? "SYP" : "EUR";
          }
        } else if (kind === "gold") {
          state.baseAssetId = state.catalog?.byId?.GRAM_21K ? "GRAM_21K" : "XAU_OZ";
          if (state.targetAssetId === state.baseAssetId) {
            state.targetAssetId = state.lang === "ar" ? "SYP" : "USD";
          }
        }
        populateAssetSelectors();
        triggerTelegramHaptic("light");
        renderConversionMatrix();
        return;
      }
      const val = chip.getAttribute("data-amount") || "100";
      state.amount = val;
      if (amountInput) amountInput.value = val;
      triggerTelegramHaptic("light");
      renderConversionMatrix();
    });
  });

  // Event delegation for workspace controls, asset selection, picker toggles & alerts
  document.addEventListener("click", (e) => {
    if (state.settingsMenuOpen && !e.target.closest("#header-settings-wrap")) {
      setSettingsMenuOpen(false);
    }

    const pinBtn = e.target.closest("[data-ws-pin]");
    if (pinBtn) {
      const id = pinBtn.getAttribute("data-ws-pin");
      if (id) {
        state.starredIds.add(id);
        saveStarredIds();
      }
      commitWorkspaceChange(pinAssetToTop(state.workspace, id));
      triggerTelegramHaptic("light");
      return;
    }

    const upBtn = e.target.closest("[data-ws-up]");
    if (upBtn) {
      const id = upBtn.getAttribute("data-ws-up");
      commitWorkspaceChange(moveAssetByDelta(state.workspace, id, -1));
      triggerTelegramHaptic("light");
      return;
    }

    const downBtn = e.target.closest("[data-ws-down]");
    if (downBtn) {
      const id = downBtn.getAttribute("data-ws-down");
      commitWorkspaceChange(moveAssetByDelta(state.workspace, id, 1));
      triggerTelegramHaptic("light");
      return;
    }

    const removeBtn = e.target.closest("[data-ws-remove]");
    if (removeBtn) {
      const id = removeBtn.getAttribute("data-ws-remove");
      if (id && state.starredIds.has(id)) {
        state.starredIds.delete(id);
        saveStarredIds();
      }
      commitWorkspaceChange(removeAssetFromWorkspace(state.workspace, id), {
        toastMsg: state.lang === "ar" ? "تمت إزالة البطاقة من واجهتك" : "Card removed from workspace",
      });
      triggerTelegramHaptic("medium");
      return;
    }

    const pickerToggle = e.target.closest("[data-picker-toggle]");
    if (pickerToggle) {
      const id = pickerToggle.getAttribute("data-picker-toggle");
      const activeSet = new Set(state.workspace?.ordered_ids || []);
      if (activeSet.has(id)) {
        commitWorkspaceChange(removeAssetFromWorkspace(state.workspace, id));
      } else {
        const localItem = state.catalog?.byId?.[id];
        const remoteItem = state.pickerRemoteResults.find((r) => r.id === id);
        const descriptor = remoteItem || {
          id,
          cmc_id: localItem?.cmcId ?? null,
          code: localItem?.code || id,
          symbol: localItem?.symbol || id,
          name: localItem?.nameEn || id,
          name_en: localItem?.nameEn || id,
          name_ar: localItem?.nameAr || id,
          price_usd: localItem?.category !== "fiat" ? localItem?.spotDisplay : null,
          units_per_usd: localItem?.category === "fiat" ? localItem?.spotDisplay : null,
          change_24h_pct: localItem?.change24hPct ?? null,
          logo_url: localItem?.logoUrl || "",
          rank: localItem?.cmcRank ?? null,
          category: localItem?.category || "crypto",
        };
        commitWorkspaceChange(addAssetToWorkspace(state.workspace, descriptor, { pinTop: false, autoGroup: true }), {
          rebuildCatalog: true,
          toastMsg:
            state.lang === "ar"
              ? `تمت إضافة ${descriptor.code} وترتيبها تلقائياً في صفحتك`
              : `${descriptor.code} added and auto-organized in your workspace`,
        });
      }
      triggerTelegramHaptic("light");
      return;
    }

    if (e.target.closest("#btn-inline-remote-cmc")) {
      runRemoteCmcSearch(state.pickerQuery);
      return;
    }

    const detailBtn = e.target.closest("[data-open-detail]");
    if (detailBtn) {
      e.stopPropagation();
      const targetId = detailBtn.getAttribute("data-open-detail");
      if (targetId) {
        state.selectedChartAssetId = targetId;
        setActiveBaseAsset(targetId);
        renderSelectedPairChart(true);
        assetDetailController.open(targetId);
      }
      return;
    }

    const assetTrigger = e.target.closest("[data-select-asset]");
    if (assetTrigger && !state.editMode) {
      const clickedId = assetTrigger.getAttribute("data-select-asset");
      if (window.matchMedia("(max-width: 639px)").matches) {
        if (state.expandedMobileIds.has(clickedId)) {
          state.expandedMobileIds.delete(clickedId);
        } else {
          state.expandedMobileIds.add(clickedId);
        }
        renderConversionMatrix();
        triggerTelegramHaptic("light");
        return;
      }
      state.selectedChartAssetId = clickedId;
      setActiveBaseAsset(clickedId);
      renderSelectedPairChart(true);
      assetDetailController.open(clickedId);
      return;
    }

    const delAlertBtn = e.target.closest("[data-delete-alert]");
    if (delAlertBtn) {
      const id = delAlertBtn.getAttribute("data-delete-alert");
      state.alerts = state.alerts.filter((a) => a.id !== id);
      saveStoredAlerts();
      renderVipAlertsList();
    }
  });

  // Personal Workspace Toolbar & Filter Pills
  document.getElementById("btn-toggle-edit-mode")?.addEventListener("click", () => {
    state.editMode = !state.editMode;
    renderConversionMatrix();
    triggerTelegramHaptic("medium");
  });

  const handleResetWorkspace = () => {
    state.starredIds.clear();
    saveStarredIds();
    commitWorkspaceChange(resetWorkspaceDefaults(), {
      rebuildCatalog: true,
      toastMsg:
        state.lang === "ar"
          ? "تمت استعادة الواجهة الافتراضية بنجاح"
          : "Default workspace layout restored",
    });
    state.workspaceFilter = "all";
    renderConversionMatrix();
  };
  document.getElementById("btn-reset-workspace")?.addEventListener("click", handleResetWorkspace);
  document.getElementById("btn-empty-reset")?.addEventListener("click", handleResetWorkspace);

  document.getElementById("btn-open-asset-picker")?.addEventListener("click", openAssetPickerModal);
  document.getElementById("btn-empty-add")?.addEventListener("click", openAssetPickerModal);
  document.getElementById("btn-close-picker-modal")?.addEventListener("click", closeAssetPickerModal);

  document.querySelectorAll(".ws-filter-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.workspaceFilter = btn.getAttribute("data-ws-filter") || "all";
      renderConversionMatrix();
    });
  });

  document.querySelectorAll(".picker-tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.pickerTab = btn.getAttribute("data-picker-tab") || "all";
      renderAssetPickerResults();
    });
  });

  let remoteSearchDebounce = null;
  document.getElementById("asset-search-input")?.addEventListener("input", (e) => {
    state.pickerQuery = e.target.value || "";
    state.pickerRemoteResults = [];
    renderAssetPickerResults();
    clearTimeout(remoteSearchDebounce);
    // Automatically search online for ANY world fiat currency or crypto coin if local matches < 2
    if (state.pickerQuery.trim().length >= 2) {
      remoteSearchDebounce = setTimeout(() => {
        const q = state.pickerQuery.trim().toLowerCase();
        const localHits = (state.catalog?.allSearchable || []).filter((item) => {
          if (state.pickerTab !== "all" && item.category !== state.pickerTab) return false;
          return `${item.id} ${item.code} ${item.nameEn || ""} ${item.nameAr || ""}`.toLowerCase().includes(q);
        });
        const hasExactLocal = localHits.some(
          (item) =>
            String(item.code || "").toLowerCase() === q ||
            String(item.id || "").toLowerCase() === q
        );
        if (localHits.length < 2 && !hasExactLocal) {
          runRemoteCmcSearch(state.pickerQuery);
        }
      }, 350);
    }
  });

  document.getElementById("btn-cmc-remote-search")?.addEventListener("click", () => {
    runRemoteCmcSearch(state.pickerQuery);
  });

  // Supabase Email Sync Modal
  document.getElementById("btn-open-auth-sync")?.addEventListener("click", openAuthSyncModal);
  document.getElementById("btn-close-auth-modal")?.addEventListener("click", closeAuthSyncModal);

  document.getElementById("auth-email-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const emailInput = document.getElementById("auth-email-input");
    const email = (emailInput?.value || "").trim();
    const res = await sendEmailOtp(email);
    if (res.ok) {
      state.pendingOtpEmail = res.email;
      const hint = document.getElementById("auth-otp-sent-hint");
      if (hint) {
        hint.textContent =
          state.lang === "ar"
            ? `تم إرسال رمز التحقق ورابط الدخول إلى ${res.email}`
            : `Magic link & 6-digit code sent to ${res.email}`;
      }
      renderAuthSyncState();
    } else {
      showToast(
        state.lang === "ar"
          ? `تعذر الإرسال: ${res.error}`
          : `Could not send code: ${res.error}`
      );
    }
  });

  document.getElementById("btn-auth-back-email")?.addEventListener("click", () => {
    state.pendingOtpEmail = "";
    renderAuthSyncState();
  });

  document.getElementById("auth-otp-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const code = (document.getElementById("auth-otp-input")?.value || "").trim();
    const res = await verifyEmailOtp(state.pendingOtpEmail, code);
    if (res.ok && res.session) {
      state.authSession = res.session;
      state.pendingOtpEmail = "";
      const cloudLayout = await fetchCloudLayout(res.session);
      if (cloudLayout) {
        const merged = mergeWorkspaces(state.workspace, cloudLayout);
        state.workspace = saveWorkspaceLocal(merged);
      }
      await upsertCloudLayout(res.session, state.workspace);
      rebuildCatalogFromState();
      recomputeAndRenderAll();
      quantBotController.syncPersonalBotProfile();
      showToast(
        state.lang === "ar"
          ? "تمت مزامنة واجهتك الخاصة بنجاح!"
          : "Workspace synced across devices!"
      );
    } else {
      showToast(
        state.lang === "ar"
          ? "رمز التحقق غير صحيح أو منتهي الصلاحية"
          : "Invalid or expired verification code"
      );
    }
  });

  document.getElementById("btn-cloud-sync-now")?.addEventListener("click", async () => {
    if (!state.authSession) return;
    const res = await upsertCloudLayout(state.authSession, state.workspace);
    showToast(
      res.ok
        ? state.lang === "ar"
          ? "تم حفظ ومزامنة الترتيب في السحابة"
          : "Workspace synced to cloud"
        : state.lang === "ar"
        ? "تعذر الاتصال بالسحابة حالياً"
        : "Cloud sync temporarily unavailable"
    );
  });

  document.getElementById("btn-auth-signout")?.addEventListener("click", async () => {
    await signOutCloudSync();
    state.authSession = null;
    state.pendingOtpEmail = "";
    renderAuthSyncState();
    quantBotController.syncPersonalBotProfile();
    showToast(state.lang === "ar" ? "تم تسجيل الخروج (الحفظ المحلي مستمر)" : "Signed out (browser auto-save remains active)");
  });

  bindWorkspaceDragAndDrop();

  document.getElementById("btn-wake-lock")?.addEventListener("click", toggleWakeLock);
  document.getElementById("btn-refresh-feed")?.addEventListener("click", async () => {
    await fetchLiveFeed();
    showToast(state.lang === "ar" ? "تمت مزامنة الأسعار الحية بنجاح" : "Live market feed synchronized");
  });

  document.getElementById("btn-open-quote-card")?.addEventListener("click", openQuoteCardModal);
  document.getElementById("btn-close-quote-modal")?.addEventListener("click", closeQuoteCardModal);
  document.getElementById("btn-download-png")?.addEventListener("click", () => {
    const canvas = document.getElementById("quote-card-canvas");
    downloadCanvasAsPng(canvas, state.baseAssetId);
  });
  document.getElementById("btn-share-png")?.addEventListener("click", async () => {
    const canvas = document.getElementById("quote-card-canvas");
    const res = await shareCanvasPng(canvas, state.baseAssetId);
    if (res === "copied") {
      showToast(state.lang === "ar" ? "تم نسخ بطاقة PNG إلى الحافظة!" : "Quote Card PNG copied to clipboard!");
    } else if (res === "downloaded") {
      showToast(state.lang === "ar" ? "تم تحميل بطاقة PNG" : "Quote Card PNG downloaded");
    }
  });

  document.getElementById("btn-open-vip-alerts")?.addEventListener("click", openVipAlertsModal);
  document.getElementById("btn-close-vip-modal")?.addEventListener("click", closeVipAlertsModal);

  document.getElementById("alert-asset-select")?.addEventListener("change", (e) => {
    const chosen = state.catalog?.byId?.[e.target.value];
    const priceInput = document.getElementById("alert-price-input");
    if (chosen && priceInput) priceInput.value = chosen.spotDisplay;
    renderAlertAssetFlag();
  });

  document.getElementById("alert-form")?.addEventListener("submit", (e) => {
    e.preventDefault();
    const assetId = document.getElementById("alert-asset-select")?.value || "XAU_OZ";
    const condition = document.getElementById("alert-condition-select")?.value || "above";
    const targetPrice = (document.getElementById("alert-price-input")?.value || "").trim();

    if (parseDecimalToScaled(targetPrice) === null) {
      showToast(state.lang === "ar" ? "يرجى إدخال سعر مستهدف صحيح" : "Please enter a valid target price");
      return;
    }

    state.alerts.unshift({
      id: `al-${Date.now()}`,
      assetId,
      condition,
      targetPrice,
      triggered: false,
    });
    if (state.alerts.length > 50) {
      state.alerts = state.alerts.slice(0, 50);
    }
    saveStoredAlerts();
    renderVipAlertsList();
    evaluateLocalPriceAlerts();
    showToast(state.lang === "ar" ? "تم تفعيل تنبيه السعر بنجاح" : "Price alert armed");
  });

  document.querySelectorAll(".mobile-nav-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const tab = btn.getAttribute("data-tab") || "rates";
      if (tab === "vip") {
        openVipAlertsModal();
        return;
      }
      if (tab === "customize") {
        state.mobileTab = "customize";
        state.editMode = true;
        triggerTelegramHaptic("light");
        renderConversionMatrix();
        applyMobileTabVisibility();
        window.scrollTo({ top: 0, behavior: "smooth" });
        return;
      }
      if (tab === "rates") {
        state.editMode = false;
      }
      state.mobileTab = tab;
      triggerTelegramHaptic("light");
      renderConversionMatrix();
      applyMobileTabVisibility();
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  });

  let viewportRaf = 0;
  const handleViewportChange = () => {
    if (viewportRaf) return;
    viewportRaf = window.requestAnimationFrame(() => {
      viewportRaf = 0;
      detectAndApplyDeviceProfile();
      applyMobileTabVisibility();
    });
  };
  window.addEventListener("resize", handleViewportChange, { passive: true });
  window.addEventListener("orientationchange", handleViewportChange, { passive: true });
  window.visualViewport?.addEventListener("resize", handleViewportChange, { passive: true });
  window.addEventListener("online", () => {
    state.isOffline = false;
    fetchLiveFeed();
  });
  window.addEventListener("offline", () => {
    state.isOffline = true;
    renderStatusAndTopTicker();
  });

  document.addEventListener("visibilitychange", async () => {
    if (document.visibilityState === "visible" && state.wakeLockActive && !state.wakeLockSentinel) {
      try {
        state.wakeLockSentinel = await navigator.wakeLock.request("screen");
      } catch {
        // Ignore if denied
      }
    }
  });

  async function startVipNowPaymentsCheckout(paymentMethod = "usdt", btnEl = null) {
    const planTier = document.getElementById("vip-plan-tier")?.value || "monthly_business_vip";
    const payCurrency = document.getElementById("vip-usdt-network")?.value || "usdtbsc";
    const tgUserId = (document.getElementById("vip-tg-user-id")?.value || "").trim();
    const vipCfg = MONETIZATION_CONFIG?.vipPayments || {};
    const checkoutEndpoint = vipCfg.checkoutApiUrl || "/api/create-vip-checkout";
    const staticFallbackUrl = String(
      planTier === "monthly_business_vip" ? vipCfg.nowPaymentsVipUrl || "" : ""
    ).trim();

    if (btnEl) btnEl.disabled = true;
    try {
      const resp = await fetch(checkoutEndpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          plan_tier: planTier,
          payment_method: paymentMethod,
          lang: state.lang,
          pay_currency: paymentMethod === "card" || paymentMethod === "crypto" ? null : payCurrency,
          telegram_user_id: tgUserId || null,
          email: state.authSession?.user?.email || null,
        }),
      });
      const data = await resp.json().catch(() => ({}));
      if (resp.ok && data?.ok && typeof data.invoice_url === "string" && data.invoice_url.startsWith("https://")) {
        window.location.href = data.invoice_url;
        return;
      }
      if (/^https:\/\//i.test(staticFallbackUrl) && !/placeholder/i.test(staticFallbackUrl)) {
        window.open(staticFallbackUrl, "_blank", "noopener,noreferrer");
        return;
      }
      showToast(
        state.lang === "ar"
          ? "تعذر إنشاء رابط الدفع الآن؛ حاول مجدداً أو اشترك عبر @RatePathTerminalBot."
          : "Could not initialize checkout right now; please retry or subscribe via @RatePathTerminalBot."
      );
    } catch {
      if (/^https:\/\//i.test(staticFallbackUrl) && !/placeholder/i.test(staticFallbackUrl)) {
        window.open(staticFallbackUrl, "_blank", "noopener,noreferrer");
      } else {
        showToast(
          state.lang === "ar"
            ? "تعذر الاتصال ببوابة الدفع الآن؛ يمكنك الاشتراك عبر @RatePathTerminalBot"
            : "Payment gateway unreachable right now; please subscribe via @RatePathTerminalBot"
        );
      }
    } finally {
      if (btnEl) btnEl.disabled = false;
    }
  }

  // NOWPayments Multi-Coin (300+ crypto) — switches to Card automatically when cardCheckoutEnabled=true
  document.getElementById("btn-vip-card-checkout")?.addEventListener("click", async () => {
    const btn = document.getElementById("btn-vip-card-checkout");
    const method = MONETIZATION_CONFIG?.vipPayments?.cardCheckoutEnabled ? "card" : "crypto";
    await startVipNowPaymentsCheckout(method, btn);
  });

  // Direct USDT NOWPayments Checkout Form
  document.getElementById("vip-usdt-checkout-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const btn = document.getElementById("btn-vip-usdt-checkout");
    await startVipNowPaymentsCheckout("usdt", btn);
  });

  // CSP-safe coin logo error fallback (zero inline DOM error handler attributes)
  document.addEventListener(
    "error",
    (e) => {
      const target = e.target;
      if (target instanceof HTMLImageElement && target.classList.contains("rp-coin-logo")) {
        const span = document.createElement("span");
        span.className = "text-[10px] font-bold rp-text-primary";
        span.textContent = target.dataset.fallbackSym || "?";
        target.replaceWith(span);
      }
    },
    true
  );

  document.getElementById("btn-close-pbot-modal")?.addEventListener("click", closePersonalBotModal);

  // Close modals on Escape or backdrop click + keyboard row activation
  document.addEventListener("keydown", (e) => {
    if ((e.key === "Enter" || e.key === " ") && !state.editMode) {
      const row = e.target?.closest?.("[data-select-asset]");
      if (row && e.target === row) {
        e.preventDefault();
        row.click();
        return;
      }
    }
    if (e.key === "Escape") {
      setSettingsMenuOpen(false);
      closeQuoteCardModal();
      closeVipAlertsModal();
      closePersonalBotModal();
      closeAssetPickerModal();
      closeAuthSyncModal();
      quantBotController.closeUpgradeModal?.();
    }
  });
  document.getElementById("modal-quote-card")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-quote-card") closeQuoteCardModal();
  });
  document.getElementById("modal-vip-alerts")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-vip-alerts") closeVipAlertsModal();
  });
  document.getElementById("modal-personal-bot")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-personal-bot") closePersonalBotModal();
  });
  document.getElementById("modal-asset-picker")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-asset-picker") closeAssetPickerModal();
  });
  document.getElementById("modal-auth-sync")?.addEventListener("click", (e) => {
    if (e.target.id === "modal-auth-sync") closeAuthSyncModal();
  });
}

// Boot Sequence
document.addEventListener("DOMContentLoaded", async () => {
  enableAsyncGoogleFonts();
  applyTheme(state.theme);
  detectAndApplyDeviceProfile();
  initTelegramMiniApp();
  registerServiceWorker();
  applyMonetizationConfigDom();
  applyLanguageAttributes();
  bindEvents();
  bootstrapInitialSnapshot();
  applyMobileTabVisibility();
  quantBotController.init();
  assetDetailController.init();

  // Handle return state from NOWPayments (Card / Fiat or USDT) checkout
  try {
    const urlParams = new URLSearchParams(window.location.search);
    const vipStatus = urlParams.get("vip_checkout");
    const payMethod = urlParams.get("method");
    if (vipStatus === "success") {
      const viaCard = payMethod === "card";
      const viaMulti = payMethod === "crypto";
      showToast(
        state.lang === "ar"
          ? viaCard
            ? "✅ تم استلام الدفع بالبطاقة عبر NOWPayments! سيصلك التفعيل ورابط قناة VIP تلقائياً فور التأكيد."
            : viaMulti
              ? "✅ تم استلام طلب الدفع عبر NOWPayments! سيصلك التفعيل ورابط قناة VIP فور تأكيد الشبكة."
              : "✅ تم استلام طلب الدفع بـ USDT! سيصلك رابط قناة رجال الأعمال VIP فور تأكيد الشبكة."
          : viaCard
            ? "✅ Card payment submitted via NOWPayments! Your tier and private VIP invite link arrive automatically once confirmed."
            : viaMulti
              ? "✅ Crypto payment submitted via NOWPayments! Your private Business VIP invite link arrives once confirmed."
              : "✅ USDT payment submitted! Your private Business VIP invite link arrives as soon as the network confirms."
      );
    } else if (vipStatus === "cancelled") {
      showToast(
        state.lang === "ar" ? "تم إلغاء عملية الدفع." : "VIP checkout was cancelled."
      );
    }
  } catch {
    // Ignore URL errors
  }

  const geoPromise = detectVisitorCountry().then((cc) => {
    state.visitorCountry = cc;
    renderContextualAffiliateCta();
    renderNativeAffiliateSlot();
    renderConversionMatrix();
    quantBotController.renderBotsAffiliateShelf();
  });
  await fetchLiveFeed();
  await Promise.allSettled([geoPromise, initCloudAndTelegramSync()]);
  setInterval(fetchLiveFeed, 30000);
  setInterval(renderFeedFreshness, 30000);
});
