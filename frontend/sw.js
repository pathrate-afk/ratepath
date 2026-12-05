/* RatePath (ريت باث) Offline-First Service Worker (Bypassed on localhost & /api/) */
const CACHE_VERSION = "ratepath-pwa-v27";
const FEED_CACHE_NAME = "ratepath-live-feed-v3";

const IS_LOCALHOST =
  self.location.hostname === "localhost" ||
  self.location.hostname === "127.0.0.1" ||
  self.location.hostname === "[::1]";

const APP_SHELL_ASSETS = [
  "./",
  "./index.html",
  "./logo.png",
  "./favicon.ico",
  "./manifest.json",
  "./monetization.config.js",
  "./styles/tailwind.min.css",
  "./styles/terminal.css",
  "./js/decimal-math.js",
  "./js/fallback-snapshot.js",
  "./js/syria-flag.js",
  "./js/workspace.js",
  "./js/auth_sync.js",
  "./js/affiliates.js",
  "./js/asset-detail.js",
  "./js/quant_and_bot.js",
  "./js/paddle-checkout.js",
  "./js/i18n.js",
  "./js/quote-card.js",
  "./js/seo-pair-page.js",
  "./js/app.js",
  "./icons/logo-mark-80.webp",
  "./icons/logo-mark.png",
  "./icons/favicon-32x32.png",
  "./icons/apple-touch-icon.png",
  "./icons/icon-192x192.png",
  "./icons/icon-512x512.png",
  "./public/live_feed.json",
  "./public/catalog_feed.json"
];

self.addEventListener("install", (event) => {
  if (IS_LOCALHOST) {
    self.skipWaiting();
    return;
  }
  event.waitUntil(
    caches.open(CACHE_VERSION).then((cache) =>
      Promise.all(
        APP_SHELL_ASSETS.map((asset) =>
          fetch(new Request(asset, { cache: "reload" }))
            .then((resp) => (resp.ok ? cache.put(asset, resp) : null))
            .catch(() => null)
        )
      )
    )
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => IS_LOCALHOST || (key !== CACHE_VERSION && key !== FEED_CACHE_NAME))
          .map((key) => caches.delete(key))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  // Always bypass Service Worker caching on localhost for instant local development
  if (IS_LOCALHOST) return;

  const { request } = event;
  if (request.method !== "GET") return;

  const url = new URL(request.url);

  // Never intercept Cloudflare Pages serverless `/api/*` endpoints (avoid caching or HTML fallback)
  if (url.origin === self.location.origin && url.pathname.startsWith("/api/")) {
    return;
  }

  // Network-first with guaranteed offline cache fallback for live_feed.json & catalog_feed.json
  if (url.pathname.endsWith("/live_feed.json") || url.pathname.endsWith("/catalog_feed.json")) {
    const fallbackShellAsset = url.pathname.endsWith("/catalog_feed.json")
      ? "./public/catalog_feed.json"
      : "./public/live_feed.json";
    event.respondWith(
      fetch(request)
        .then((networkResp) => {
          if (networkResp && networkResp.ok) {
            const clone = networkResp.clone();
            caches.open(FEED_CACHE_NAME).then((cache) => cache.put(request, clone));
          }
          return networkResp;
        })
        .catch(async () => {
          const feedCache = await caches.open(FEED_CACHE_NAME);
          const cachedFeed = await feedCache.match(request);
          if (cachedFeed) return cachedFeed;
          const shellCache = await caches.open(CACHE_VERSION);
          return shellCache.match(fallbackShellAsset);
        })
    );
    return;
  }

  // Network-first (revalidated) with offline cache fallback for same-origin App Shell & JS modules
  if (url.origin === self.location.origin) {
    const isCodeAsset =
      url.pathname === "/" ||
      url.pathname.endsWith(".html") ||
      url.pathname.endsWith(".js") ||
      url.pathname.endsWith(".css");
    const netReq = isCodeAsset ? new Request(request, { cache: "no-cache" }) : request;
    event.respondWith(
      fetch(netReq)
        .then((resp) => {
          if (resp && resp.ok) {
            const clone = resp.clone();
            caches.open(CACHE_VERSION).then((c) => c.put(request, clone));
          }
          return resp;
        })
        .catch(async () => {
          const cached = await caches.match(request);
          if (cached) return cached;
          return caches.match("./index.html");
        })
    );
  }
});
