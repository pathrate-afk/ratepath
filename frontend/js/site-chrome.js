/**
 * RatePath (ريت باث) — Shared Unified Chrome & Utility Controller
 *
 * Powers consistent Light/Dark theming, Settings (⚙️) menu, local-time formatting
 * (zero UTC clocks), URL-first language resolution, and inline 7-day SVG sparklines
 * across every page (SEO pair pages, Gold/Silver, Pricing, Legal, and 404).
 */

export const THEME_STORAGE_KEY = "ratepath_theme_v1";

export function enableAsyncGoogleFonts() {
  const link = document.getElementById("rp-google-fonts");
  if (link && link.media !== "all") {
    link.media = "all";
  }
}

export function getStoredTheme() {
  try {
    return localStorage.getItem(THEME_STORAGE_KEY) === "dark" ? "dark" : "light";
  } catch {
    return "light";
  }
}

export function applySiteTheme(theme = getStoredTheme(), lang = "ar") {
  const normalized = theme === "dark" ? "dark" : "light";
  const isAr = lang === "ar";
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
    labelEl.textContent =
      normalized === "dark"
        ? isAr
          ? "الوضع النهاري الفاتح"
          : "Light Mode"
        : isAr
        ? "الوضع المسائي الداكن"
        : "Dark Mode";
  }

  const btn = document.getElementById("btn-toggle-theme");
  if (btn) {
    btn.setAttribute(
      "aria-label",
      normalized === "dark"
        ? isAr
          ? "التبديل إلى الوضع النهاري الفاتح"
          : "Switch to light mode"
        : isAr
        ? "التبديل إلى الوضع المسائي الداكن"
        : "Switch to dark mode"
    );
  }

  try {
    localStorage.setItem(THEME_STORAGE_KEY, normalized);
  } catch {
    // Ignore storage quota errors
  }
  return normalized;
}

/**
 * URL-first language resolution:
 * - Explicit `?lang=ar|en` or `/ar` / `/en` path always wins.
 * - Otherwise follows the page's canonical URL language (`defaultLang`, Arabic by default).
 * - Stored `localStorage` preference NEVER overrides a URL's language.
 */
export function resolveUrlFirstLang(defaultLang = "ar") {
  try {
    const path = (window.location.pathname || "").toLowerCase();
    const q = (new URLSearchParams(window.location.search).get("lang") || "").toLowerCase();
    if (q === "ar" || q === "en") return q;
    if (path === "/ar" || path.startsWith("/ar/")) return "ar";
    if (path === "/en" || path.startsWith("/en/")) return "en";
  } catch {
    // Fallback to document default
  }
  const docLang = (document.documentElement.getAttribute("lang") || defaultLang).toLowerCase();
  return docLang === "en" ? "en" : "ar";
}

export function bindSiteSettingsMenu({ getLang = () => "ar", onThemeChange = null } = {}) {
  let menuOpen = false;
  let currentTheme = applySiteTheme(getStoredTheme(), getLang());

  const setOpen = (open) => {
    menuOpen = Boolean(open);
    const menu = document.getElementById("header-settings-menu");
    const trigger = document.getElementById("btn-header-settings");
    if (menu) menu.classList.toggle("hidden", !menuOpen);
    if (trigger) trigger.setAttribute("aria-expanded", menuOpen ? "true" : "false");
  };

  document.getElementById("btn-header-settings")?.addEventListener("click", (e) => {
    e.stopPropagation();
    setOpen(!menuOpen);
  });

  document.getElementById("btn-toggle-theme")?.addEventListener("click", () => {
    currentTheme = applySiteTheme(currentTheme === "dark" ? "light" : "dark", getLang());
    setOpen(false);
    if (typeof onThemeChange === "function") onThemeChange(currentTheme);
  });

  document.addEventListener("click", (e) => {
    if (menuOpen && !e.target.closest("#header-settings-wrap")) {
      setOpen(false);
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && menuOpen) setOpen(false);
  });

  return {
    refreshLabels() {
      applySiteTheme(currentTheme, getLang());
      const isAr = getLang() === "ar";
      const trigger = document.getElementById("btn-header-settings");
      if (trigger) {
        trigger.setAttribute("aria-label", isAr ? "إعدادات العرض" : "Display settings");
        trigger.setAttribute("title", isAr ? "الإعدادات" : "Settings");
      }
    },
    getTheme: () => currentTheme,
  };
}

/**
 * Format an ISO timestamp in the visitor's LOCAL time (never UTC).
 */
export function formatLocalTime(isoOrDate, lang = "ar", { includeDate = false } = {}) {
  const dt = isoOrDate instanceof Date ? isoOrDate : new Date(isoOrDate);
  if (!Number.isFinite(dt.getTime())) return "";
  try {
    const locale = lang === "ar" ? "ar-EG-u-nu-latn" : "en-US";
    if (includeDate) {
      return new Intl.DateTimeFormat(locale, {
        month: "short",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      }).format(dt);
    }
    return new Intl.DateTimeFormat(locale, {
      hour: "2-digit",
      minute: "2-digit",
    }).format(dt);
  } catch {
    const hh = String(dt.getHours()).padStart(2, "0");
    const mm = String(dt.getMinutes()).padStart(2, "0");
    return `${hh}:${mm}`;
  }
}

/**
 * Build a crisp 60x20 inline SVG 7-day sparkline. Returns empty string if fewer than 3 real points.
 */
export function renderSparklineSvg(points, { width = 60, height = 20, cls = "rp-sparkline" } = {}) {
  if (!Array.isArray(points) || points.length < 3) return "";
  const nums = points
    .map((p) => (typeof p === "object" && p !== null ? Number(p.v ?? p.close ?? p.price) : Number(p)))
    .filter((n) => Number.isFinite(n) && n > 0);
  if (nums.length < 3) return "";
  const pad = 2;
  const min = Math.min(...nums);
  const max = Math.max(...nums);
  const span = max - min || max * 0.005 || 1;
  const stepX = (width - pad * 2) / (nums.length - 1);
  const coords = nums
    .map((val, idx) => {
      const x = (pad + idx * stepX).toFixed(1);
      const y = (height - pad - ((val - min) / span) * (height - pad * 2)).toFixed(1);
      return `${x},${y}`;
    })
    .join(" ");
  const delta = nums[nums.length - 1] - nums[0];
  const stroke =
    delta > 0 ? "var(--dir-up-text)" : delta < 0 ? "var(--dir-down-text)" : "var(--text-secondary)";
  return `<svg width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" class="${cls}" aria-hidden="true"><polyline fill="none" stroke="${stroke}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" points="${coords}" /></svg>`;
}
