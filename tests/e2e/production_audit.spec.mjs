import { test, expect } from "@playwright/test";

const SEO_ROUTES = [
  "/usd-to-syp",
  "/usd-to-try",
  "/usd-to-egp",
  "/gold-price-today",
  "/btc-to-usdt",
  "/usdt-to-try",
  "/usdt-to-syp",
  "/eth-to-usdt",
  "/eur-to-usd",
  "/silver-price-today",
];

/**
 * Strict Zero-Tolerance Page Telemetry Guard:
 * Fails immediately on ANY console.error, uncaught pageerror, >=400 HTTP response,
 * failed network request, broken image (`naturalWidth === 0`), or horizontal overflow.
 */
function attachStrictGuards(page, { allow404Path = null } = {}) {
  const consoleErrors = [];
  const pageErrors = [];
  const failedRequests = [];
  const badResponses = [];

  page.on("console", (msg) => {
    if (msg.type() === "error") {
      const locUrl = msg.location()?.url || "";
      if (allow404Path && locUrl.includes(allow404Path) && msg.text().includes("404")) return;
      consoleErrors.push(msg.text());
    }
  });
  page.on("pageerror", (err) => {
    pageErrors.push(String(err));
  });
  page.on("requestfailed", (req) => {
    const url = req.url();
    const reason = req.failure()?.errorText || "unknown";
    // Ignore benign browser-aborted requests triggered during intentional route navigation
    if (reason.includes("ERR_ABORTED")) return;
    failedRequests.push(`${req.method()} ${url} (${reason})`);
  });
  page.on("response", (resp) => {
    const status = resp.status();
    const url = resp.url();
    if (allow404Path && url.includes(allow404Path) && status === 404) return;
    if (status >= 400) {
      badResponses.push(`${status} ${resp.request().method()} ${url}`);
    }
  });

  return {
    async assertClean(contextLabel) {
      expect(consoleErrors, `[${contextLabel}] Console errors found`).toEqual([]);
      expect(pageErrors, `[${contextLabel}] Uncaught page errors found`).toEqual([]);
      expect(failedRequests, `[${contextLabel}] Failed network requests found`).toEqual([]);
      expect(badResponses, `[${contextLabel}] HTTP 4xx/5xx responses found`).toEqual([]);

      // Zero broken visible images
      const brokenImgs = await page.evaluate(() => {
        const imgs = Array.from(document.querySelectorAll("img"));
        return imgs
          .filter((img) => {
            const rect = img.getBoundingClientRect();
            const isVisible = rect.width > 0 && rect.height > 0 && getComputedStyle(img).display !== "none";
            return isVisible && (!img.complete || img.naturalWidth === 0);
          })
          .map((img) => img.getAttribute("src") || img.alt || "unknown-img");
      });
      expect(brokenImgs, `[${contextLabel}] Broken images detected`).toEqual([]);

      // Zero horizontal overflow
      const overflow = await page.evaluate(() => ({
        scrollWidth: document.documentElement.scrollWidth,
        innerWidth: window.innerWidth,
      }));
      expect(
        overflow.scrollWidth,
        `[${contextLabel}] Horizontal overflow detected: scrollWidth=${overflow.scrollWidth} > innerWidth=${overflow.innerWidth}`
      ).toBeLessThanOrEqual(overflow.innerWidth);
    },
  };
}

test.describe("RatePath Strict Production E2E Suite (Desktop 1440x900 & Mobile 390x844)", () => {
  test("1. Main Terminal (/): Live data, Converter, Search, Detail Modal, Quote PNG, VIP Modals & Language Toggle", async ({
    page,
  }, testInfo) => {
    const isMobile = testInfo.project.name.includes("mobile");
    const guard = attachStrictGuards(page);

    await page.goto("/", { waitUntil: "networkidle" });
    await page.waitForTimeout(800);

    // 1. Default Morning Paper Light Theme + Non-empty 17-asset table (USD excluded from rows, kept in dropdowns)
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    const cardsCount = await page.locator("[data-ws-card]").count();
    expect(cardsCount, "Default workspace must never be empty").toBeGreaterThanOrEqual(17);
    expect(await page.locator('[data-ws-card="USD"]').count(), "USD must not render as a table row").toBe(0);
    expect(await page.locator('#converter-asset-select option[value="USD"]').count()).toBe(1);
    await expect(page.locator("#workspace-empty-state")).toBeHidden();

    // Zero clutter, ads, affiliates, or institutional boilerplate visible
    const bodyText = await page.locator("body").innerText();
    for (const banned of [
      "Your workspace is empty",
      "A-ADS",
      "Exness",
      "Bybit",
      "Short BITGET",
      "Funding Spreads",
      "BigInt Exact",
      "mean-reversion",
      "Balanced Cross-Asset Consolidation",
      "monetization.config.js",
      "NaN",
    ]) {
      expect(bodyText, `Forbidden clutter/jargon visible: ${banned}`).not.toContain(banned);
    }

    // Strict anti-inversion math check & buy <= mid <= sell on every single row
    const mathCheck = await page.evaluate(() => {
      const rows = Array.from(document.querySelectorAll("[data-ws-card]"));
      const violations = [];
      const values = {};
      for (const r of rows) {
        const id = r.getAttribute("data-ws-card");
        const buy = Number(r.getAttribute("data-buy-val"));
        const mid = Number(r.getAttribute("data-mid-val"));
        const sell = Number(r.getAttribute("data-sell-val"));
        values[id] = { buy, mid, sell };
        if (
          !Number.isFinite(buy) ||
          !Number.isFinite(mid) ||
          !Number.isFinite(sell) ||
          buy > mid + 1e-9 ||
          mid > sell + 1e-9
        ) {
          violations.push(`${id}: buy=${buy}, mid=${mid}, sell=${sell}`);
        }
      }
      return { count: rows.length, violations, values };
    });
    expect(mathCheck.count).toBeGreaterThanOrEqual(17);
    expect(mathCheck.violations, "Every row must satisfy buy <= mid <= sell").toEqual([]);
    expect(mathCheck.values.GRAM_21K.mid, "21K gold gram must be $80..$200 (never 0.0095)").toBeGreaterThanOrEqual(80);
    expect(mathCheck.values.GRAM_21K.mid).toBeLessThanOrEqual(200);
    expect(mathCheck.values.XAU_OZ.mid, "XAU troy oz must be > $2000").toBeGreaterThan(2000);
    expect(mathCheck.values.BTC.mid, "BTC must be > $10000").toBeGreaterThan(10000);
    expect(mathCheck.values.SYP.mid, "SYP must be 50..500").toBeGreaterThanOrEqual(50);
    expect(mathCheck.values.SYP.mid).toBeLessThanOrEqual(500);
    expect(mathCheck.values.EUR.mid, "EUR must be quoted in USD (> 1.00)").toBeGreaterThan(1.0);
    expect(mathCheck.values.GBP.mid, "GBP must be quoted in USD (> 1.10)").toBeGreaterThan(1.1);
    await expect(page.locator('svg[data-flag="syria-revolution"]').first()).toBeVisible();

    // Customize controls (pin/up/down/remove) must stay hidden until Customize mode is ON
    expect(await page.locator("[data-ws-pin]").count()).toBe(0);

    // Toggle Morning Paper Light <-> Velvet Evening Dark via header ⚙️ settings menu
    await expect(page.locator("#btn-lang-en")).toBeVisible();
    await expect(page.locator("#btn-lang-ar")).toBeVisible();
    await expect(page.locator("#btn-open-vip-alerts")).toBeVisible();
    await expect(page.locator("#header-settings-menu")).toBeHidden();
    await page.locator("#btn-header-settings").click();
    await expect(page.locator("#header-settings-menu")).toBeVisible();
    await page.locator("#btn-toggle-theme").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await expect(page.locator("#header-settings-menu")).toBeHidden();
    await page.locator("#btn-header-settings").click();
    await page.locator("#btn-toggle-theme").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");

    // 2. Converter interaction: open Calculator tab on mobile, test 1-tap chips & amount conversion
    if (isMobile) {
      await page.locator('.mobile-nav-btn[data-tab="converter"]').click();
      await page.waitForTimeout(200);
    }
    const amtInput = page.locator("#converter-amount-input");
    await amtInput.fill("250");
    await expect(page.locator("#usd-equivalent-readout")).toContainText("250");

    await page.locator('[data-quick-preset="gold:10"]').click();
    await expect(amtInput).toHaveValue("10");
    await page.locator('[data-quick-preset="usd:100"]').click();
    await expect(amtInput).toHaveValue("100");

    await page.locator("#converter-asset-select").selectOption("BTC");
    await expect(page.locator("#usd-equivalent-readout")).not.toContainText("$100.00 USD");
    await page.locator("#converter-asset-select").selectOption("USD");
    await amtInput.fill("100");

    // 3. Language toggle EN <-> AR
    await page.locator("#btn-lang-ar").click();
    await expect(page.locator("html")).toHaveAttribute("dir", "rtl");
    await expect(page.locator("html")).toHaveAttribute("lang", "ar");
    await page.locator("#btn-lang-en").click();
    await expect(page.locator("html")).toHaveAttribute("dir", "ltr");
    await expect(page.locator("html")).toHaveAttribute("lang", "en");

    // 4. Customize Mode -> Reveals pin/up/down/remove + "+ Add Currency" Search (XRP dedup + Arabic "سولانا")
    if (isMobile) {
      await page.locator('.mobile-nav-btn[data-tab="customize"]').click();
      await page.waitForTimeout(200);
    } else {
      await page.locator("#btn-toggle-edit-mode").click();
    }
    expect(await page.locator("[data-ws-pin]").count()).toBeGreaterThanOrEqual(1);
    await page.locator("#btn-open-asset-picker").click();
    await expect(page.locator("#modal-asset-picker")).toBeVisible();
    const pickerSearch = page.locator('#modal-asset-picker input[type="search"], #modal-asset-picker input[type="text"]').first();
    await pickerSearch.fill("XRP");
    await page.waitForTimeout(250);
    const xrpCount = await page.locator("#asset-picker-results [data-picker-toggle]").filter({ hasText: /./ }).count();
    const xrpRows = await page.locator("#asset-picker-results > div").filter({ hasText: /\bXRP\b/ }).count();
    expect(xrpCount).toBeGreaterThanOrEqual(1);
    expect(xrpRows, "XRP search must return exactly 1 deduplicated result").toBe(1);

    await pickerSearch.fill("سولانا");
    await page.waitForTimeout(250);
    await expect(page.locator("#asset-picker-results")).toContainText("SOL");
    await page.locator("#btn-close-picker-modal").click();
    await expect(page.locator("#modal-asset-picker")).toBeHidden();

    // Exit Customize mode before clicking asset row
    await page.locator("#btn-toggle-edit-mode").click();
    expect(await page.locator("[data-ws-pin]").count()).toBe(0);

    // 5. Asset Detail Modal: BTC -> (mobile expands row first, then taps Details) -> converter 50 -> EUR -> Swap -> Close
    await page.locator('[data-select-asset="BTC"]').first().click();
    if (isMobile) {
      await expect(page.locator('[data-mobile-expanded-panel="BTC"]')).toBeVisible();
      await page.locator('[data-open-detail="BTC"]').click();
    }
    await expect(page.locator("#modal-asset-detail")).toBeVisible();
    await expect(page.locator("#detail-modal-title")).toContainText("BTC");
    const detailAmt = page.locator("#detail-conv-amount");
    await detailAmt.fill("50");
    await page.locator("#detail-conv-target").selectOption("EUR");
    await page.locator("#btn-detail-conv-swap").click();
    await expect(page.locator("#detail-modal-title")).toContainText("BTC");
    await expect(detailAmt).toHaveValue("50");
    await expect(page.locator("#detail-conv-result")).toContainText("50 EUR =");
    await page.locator("#btn-close-detail-modal").click();
    await expect(page.locator("#modal-asset-detail")).toBeHidden();

    // 6. Quote Card PNG modal (inside Quick Calculator card)
    if (isMobile) {
      await page.locator('.mobile-nav-btn[data-tab="converter"]').click();
      await page.waitForTimeout(200);
    }
    await page.locator("#btn-open-quote-card").click();
    await expect(page.locator("#modal-quote-card")).toBeVisible();
    const canvasDims = await page.locator("#quote-card-canvas").evaluate((c) => ({ w: c.width, h: c.height }));
    expect(canvasDims.w).toBe(1200);
    expect(canvasDims.h).toBe(630);
    await page.locator("#btn-close-quote-modal").click();
    await expect(page.locator("#modal-quote-card")).toBeHidden();

    // 7. 4-Tab Mobile bottom nav OR Desktop VIP & Personal Bot modals
    if (isMobile) {
      await expect(page.locator("#mobile-bottom-nav")).toBeVisible();
      expect(await page.locator(".mobile-nav-btn").count()).toBe(4);
      for (const tab of ["rates", "converter", "customize", "rates"]) {
        await page.locator(`.mobile-nav-btn[data-tab="${tab}"]`).click();
        await page.waitForTimeout(150);
      }
      await page.locator('.mobile-nav-btn[data-tab="vip"]').click();
      await expect(page.locator("#modal-vip-alerts")).toBeVisible();
      await page.locator("#btn-open-personal-bot").click();
      await expect(page.locator("#modal-personal-bot")).toBeVisible();
      await page.locator("#btn-close-pbot-modal").click();
      await expect(page.locator("#modal-personal-bot")).toBeHidden();
    } else {
      await page.locator("#btn-open-vip-alerts").click();
      await expect(page.locator("#modal-vip-alerts")).toBeVisible();
      await page.locator("#btn-open-personal-bot").click();
      await expect(page.locator("#modal-personal-bot")).toBeVisible();
      await page.locator("#btn-close-pbot-modal").click();
      await expect(page.locator("#modal-personal-bot")).toBeHidden();
    }

    await guard.assertClean(`Main Terminal / (${testInfo.project.name})`);
  });

  test("2. Bilingual Root Routes (/ar & /en) render cleanly with zero errors", async ({ page }, testInfo) => {
    const guard = attachStrictGuards(page);
    for (const route of ["/ar", "/en"]) {
      await page.goto(route, { waitUntil: "networkidle" });
      await page.waitForTimeout(400);
      await guard.assertClean(`Route ${route} (${testInfo.project.name})`);
    }
  });

  test("3. All 10 Programmatic SEO Routes: Zero errors, live hydration, Converter, Swap, Lang Toggle & Zero Overflow", async ({
    page,
  }, testInfo) => {
    const guard = attachStrictGuards(page);

    for (const route of SEO_ROUTES) {
      await page.goto(route, { waitUntil: "networkidle" });
      await page.waitForTimeout(300);

      // Hero rate hydrated (not blank or dash)
      const heroRate = (await page.locator("#seo-hero-rate").innerText()).trim();
      expect(heroRate, `${route} hero rate missing`).toMatch(/\d/);
      expect(heroRate).not.toBe("—");

      // Local freshness bar visible (ZERO UTC clocks anywhere)
      await expect(page.locator("#seo-updated-label")).toBeVisible();
      await expect(page.locator("#seo-freshness-dot")).toBeVisible();
      const visibleText = await page.locator("body").innerText();
      expect(visibleText, `${route} must not display UTC clocks`).not.toMatch(/\b\d{2}:\d{2}(:\d{2})?\s*UTC\b/);

      // Telegram CTA visible
      await expect(page.locator('a[href*="RatePathTerminalBot"]').first()).toBeVisible();

      // Zero raw Unicode Syria flag emoji anywhere
      const rawHtml = await page.content();
      expect(rawHtml).not.toContain("\uD83C\uDDF8\uD83C\uDDFE");

      // Interactive converter + Language toggle + Theme toggle on primary routes
      if (route === "/usd-to-syp" || route === "/gold-price-today" || route === "/btc-to-usdt") {
        const beforeOut = (await page.locator("#conv-output").innerText()).trim();
        await page.locator("#conv-amount").fill("100");
        await page.waitForTimeout(150);
        const afterOut = (await page.locator("#conv-output").innerText()).trim();
        expect(afterOut).not.toBe(beforeOut);

        if (route === "/gold-price-today") {
          // Currency switcher updates hero + gram conversion table (1, 5, 10, 50, 100 g)
          await page.locator('[data-metal-ccy-switch="SYP"]').click();
          await expect(page.locator("#seo-hero-rate")).toContainText("SYP");
          await expect(page.locator("[data-gram-qty]")).toHaveCount(5);
          expect(visibleText).not.toContain("0.00027");
          await page.locator('[data-metal-ccy-switch="USD"]').click();
        } else {
          const thFromBefore = (await page.locator("#quick-th-from").innerText()).trim();
          await page.locator("#conv-swap").click();
          const thFromAfter = (await page.locator("#quick-th-from").innerText()).trim();
          expect(thFromAfter).not.toBe(thFromBefore);
          await page.locator("#conv-swap").click();
        }

        const titleBefore = await page.title();
        await page.locator("#btn-lang-en").click();
        const titleAfter = await page.title();
        expect(titleAfter).not.toBe(titleBefore);
        await page.locator("#btn-lang-ar").click();

        // Unified Light/Dark toggle via ⚙️ menu
        await page.locator("#btn-header-settings").click();
        await page.locator("#btn-toggle-theme").click();
        await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
        await page.locator("#btn-header-settings").click();
        await page.locator("#btn-toggle-theme").click();
        await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
      }

      if (route === "/usd-to-syp") {
        await expect(page.locator('svg[data-flag="syria-revolution"]')).toBeVisible();
      }
      if (route === "/gold-price-today") {
        expect(await page.locator("body").innerText()).not.toContain("XAU_OZ");
      }

      await guard.assertClean(`SEO ${route} (${testInfo.project.name})`);
    }
  });

  test("4. Real API Endpoints, Sitemap, Robots & 404 Page Verification", async ({ page, request }, testInfo) => {
    // Sitemap & Robots
    const sm = await request.get("/sitemap.xml");
    expect(sm.status()).toBe(200);
    const smBody = await sm.text();
    for (const r of SEO_ROUTES) {
      expect(smBody).toContain(`https://ratepathlive.com${r}`);
    }
    const rb = await request.get("/robots.txt");
    expect(rb.status()).toBe(200);
    expect(await rb.text()).toContain("Sitemap: https://ratepathlive.com/sitemap.xml");

    // Real Edge API endpoints
    const geo = await request.get("/api/geo");
    expect(geo.status()).toBe(200);
    expect((await geo.json()).ok).toBe(true);

    const news = await request.get("/api/live-news?lang=ar");
    expect(news.status()).toBe(200);
    const newsJson = await news.json();
    expect(Array.isArray(newsJson.items || newsJson.news)).toBe(true);

    const signals = await request.get("/api/strategist-signals");
    expect(signals.status()).toBe(200);

    const detail = await request.get("/api/asset-detail?id=BTC&code=BTC&category=crypto&name=Bitcoin&lang=en");
    expect(detail.status()).toBe(200);

    const tgGet = await request.get("/api/telegram-webhook");
    expect(tgGet.status()).toBe(200);
    expect((await tgGet.json()).ok).toBe(true);

    // Security rejection checks: invalid webhook secret & invalid IPN HMAC must return 401
    const tgBadPost = await request.post("/api/telegram-webhook", {
      headers: { "X-Telegram-Bot-Api-Secret-Token": "invalid_secret_test" },
      data: { update_id: 1 },
    });
    expect(tgBadPost.status()).toBe(401);

    const ipnBadPost = await request.post("/api/nowpayments-webhook", {
      headers: { "x-nowpayments-sig": "deadbeef" },
      data: { order_id: "123_vip10_1", payment_status: "finished" },
    });
    expect(ipnBadPost.status()).toBe(401);

    // 404 Page rendering
    const guard404 = attachStrictGuards(page, { allow404Path: "/nonexistent-404-audit" });
    const resp404 = await page.goto("/nonexistent-404-audit", { waitUntil: "networkidle" });
    expect(resp404.status()).toBe(404);
    await expect(page.locator("body")).toContainText("الصفحة غير موجودة");
    await guard404.assertClean(`404 Page (${testInfo.project.name})`);
  });

  test("5. Readability & Daily-Return UX (375px Mobile & 1280px Desktop, Light & Dark Themes)", async ({
    page,
  }) => {
    const guard = attachStrictGuards(page);

    // Helper: compute WCAG contrast ratio for foreground color composited over background
    const auditThemeContrast = async (label) => {
      const results = await page.evaluate(() => {
        const parseRgba = (str) => {
          const m = String(str || "").match(/rgba?\(\s*([\d.]+)\s*,\s*([\d.]+)\s*,\s*([\d.]+)(?:\s*,\s*([\d.]+))?\s*\)/i);
          if (!m) return { r: 255, g: 255, b: 255, a: 1 };
          return {
            r: Number(m[1]),
            g: Number(m[2]),
            b: Number(m[3]),
            a: m[4] === undefined ? 1 : Number(m[4]),
          };
        };
        const composite = (fg, bg) => ({
          r: fg.r * fg.a + bg.r * (1 - fg.a),
          g: fg.g * fg.a + bg.g * (1 - fg.a),
          b: fg.b * fg.a + bg.b * (1 - fg.a),
          a: 1,
        });
        const lum = ({ r, g, b }) => {
          const c = [r, g, b].map((v) => {
            const s = v / 255;
            return s <= 0.03928 ? s / 12.92 : Math.pow((s + 0.055) / 1.055, 2.4);
          });
          return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
        };
        const ratio = (c1, c2) => {
          const l1 = lum(c1);
          const l2 = lum(c2);
          return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
        };
        const surfaceBg = parseRgba(getComputedStyle(document.querySelector(".rp-card") || document.body).backgroundColor);

        const checks = [];
        const inspect = (name, el) => {
          if (!el) return;
          const st = getComputedStyle(el);
          const bgRaw = parseRgba(st.backgroundColor);
          const bg = bgRaw.a < 1 ? composite(bgRaw, surfaceBg) : bgRaw;
          const fg = parseRgba(st.color);
          checks.push({ name, ratio: Number(ratio(fg, bg).toFixed(2)), fg: st.color, bg: st.backgroundColor });
        };

        inspect("row-primary", document.querySelector("[data-ws-card] .rp-text-primary"));
        inspect("quote-cell", document.querySelector("[data-ws-card] .rp-quote-cell"));
        inspect("chg-up", document.querySelector(".rp-chg-up"));
        inspect("chg-down", document.querySelector(".rp-chg-down"));
        inspect("chg-flat", document.querySelector(".rp-chg-flat"));
        inspect("freshness-text", document.getElementById("feed-freshness-text"));
        return checks;
      });
      for (const c of results) {
        expect(c.ratio, `[${label}] WCAG contrast too low for ${c.name}: ${c.ratio} (${c.fg} on ${c.bg})`).toBeGreaterThanOrEqual(4.5);
      }
    };

    // Intercept live feed with a deterministic fresh feed (<= 2 min old) containing real 24h changes & 7d history on SYP/BTC (and <3 pts on EUR)
    const nowIso = new Date(Date.now() - 2 * 60 * 1000).toISOString();
    const staleIso = new Date(Date.now() - 22 * 60 * 1000).toISOString();
    let feedMode = "fresh";

    const buildMockFeed = (iso, sypRate = "156.00", gold21k = "105.00", tryRate = "44.50", btcPrice = "69200.00") => ({
      meta: { platform: "RatePath", generated_at: iso, status: "healthy" },
      fiat: {
        base: "USD",
        updated_at: iso,
        rates: {
          EUR: { units_per_usd: "0.9200", usd_per_unit: "1.0870", pair_label: "EUR/USD", display_rate: "1.0870" },
          GBP: { units_per_usd: "0.7800", usd_per_unit: "1.2821", pair_label: "GBP/USD", display_rate: "1.2821" },
          TRY: { units_per_usd: tryRate, usd_per_unit: String((1 / Number(tryRate)).toFixed(6)), pair_label: "USD/TRY", display_rate: tryRate, change_24h_pct: "0.84" },
          SAR: { units_per_usd: "3.7500", usd_per_unit: "0.2667", pair_label: "USD/SAR", display_rate: "3.7500" },
          AED: { units_per_usd: "3.6725", usd_per_unit: "0.2723", pair_label: "USD/AED", display_rate: "3.6725" },
          EGP: { units_per_usd: "54.10", usd_per_unit: "0.0185", pair_label: "USD/EGP", display_rate: "54.10" },
          SYP: {
            units_per_usd: sypRate,
            buy_rate: String((Number(sypRate) - 0.5).toFixed(2)),
            sell_rate: String((Number(sypRate) + 0.5).toFixed(2)),
            usd_per_unit: String((1 / Number(sypRate)).toFixed(6)),
            pair_label: "USD/SYP",
            display_rate: sypRate,
            change_24h_pct: "1.25",
          },
        },
      },
      gold: {
        currency: "USD",
        updated_at: iso,
        change_24h_pct: "-0.48",
        prices: {
          XAU_OZ: "3728.00",
          GRAM_24K: "119.86",
          GRAM_21K: gold21k,
          GRAM_18K: "89.90",
          XAG_OZ: "34.10",
          XAG_GRAM: "1.10",
        },
      },
      crypto: {
        quote_currency: "USD",
        updated_at: iso,
        assets: {
          BTC: { spot_price: btcPrice, change_24h_pct: "-1.35" },
          ETH: { spot_price: "2340.00", change_24h_pct: "2.15" },
          SOL: { spot_price: "145.00", change_24h_pct: "0.95" },
          USDT: { spot_price: "1.0001", change_24h_pct: "0.00" },
        },
      },
      history_7d: {
        SYP: [151.0, 152.2, 153.5, 154.0, 155.1, 155.6, 156.0],
        BTC: [71500, 70800, 70100, 69800, 69500, 69100, 69200],
        EUR: [1.08, 1.09], // Fewer than 3 points -> sparkline MUST stay hidden
      },
    });

    await page.route(/live_feed\.json/, async (route) => {
      const payload = feedMode === "fresh" ? buildMockFeed(nowIso) : buildMockFeed(staleIso);
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(payload) });
    });

    // --- 1) Desktop 1280x800: First Visit (no PREV_FEED) ---
    await page.setViewportSize({ width: 1280, height: 800 });
    await page.goto("/?lang=en", { waitUntil: "networkidle" });
    await page.waitForTimeout(300);

    // Since-last-visit strip MUST be hidden on first visit
    await expect(page.locator("#since-last-visit-strip")).toBeHidden();

    // Freshness indicator: green pulsing dot + "Updated X min ago"
    await expect(page.locator("#feed-freshness-bar")).toBeVisible();
    await expect(page.locator("#feed-freshness-text")).toContainText(/Updated (2|3|less than 1) min ago/);
    await expect(page.locator("#feed-freshness-dot")).toHaveClass(/rp-fresh-dot-live/);

    // Neutral Buy/Sell styling (transparent bg, no red/green) + red/green ONLY on 24h change
    const colorAudit = await page.evaluate(() => {
      const buyCell = document.querySelector('[data-ws-card="SYP"] [data-col="buy"] .rp-quote-cell');
      const sellCell = document.querySelector('[data-ws-card="SYP"] [data-col="sell"] .rp-quote-cell');
      const chgUp = document.querySelector('[data-ws-card="SYP"] [data-col="change24h"] .rp-chg-up');
      const chgDown = document.querySelector('[data-ws-card="BTC"] [data-col="change24h"] .rp-chg-down');
      const chgFlat = document.querySelector('[data-ws-card="EUR"] [data-col="change24h"] .rp-chg-flat');
      return {
        buyBg: buyCell ? getComputedStyle(buyCell).backgroundColor : null,
        sellBg: sellCell ? getComputedStyle(sellCell).backgroundColor : null,
        upText: chgUp?.textContent?.trim(),
        upDir: chgUp?.getAttribute("dir"),
        downText: chgDown?.textContent?.trim(),
        flatText: chgFlat?.textContent?.trim(),
      };
    });
    expect(colorAudit.buyBg).toBe("rgba(0, 0, 0, 0)");
    expect(colorAudit.sellBg).toBe("rgba(0, 0, 0, 0)");
    expect(colorAudit.upText).toBe("▲ 1.25%");
    expect(colorAudit.upDir).toBe("ltr");
    expect(colorAudit.downText).toBe("▼ 1.35%");
    expect(colorAudit.flatText).toBe("—");

    // 7-day inline SVG sparklines (60x20): shown when >= 3 points (SYP, BTC), hidden when < 3 points (EUR)
    const sypSpark = page.locator('[data-ws-card="SYP"] svg.rp-sparkline').first();
    await expect(sypSpark).toBeVisible();
    await expect(sypSpark).toHaveAttribute("width", "60");
    await expect(sypSpark).toHaveAttribute("height", "20");
    expect(await page.locator('[data-ws-card="EUR"] svg.rp-sparkline').count()).toBe(0);

    // WCAG contrast >= 4.5:1 in Light mode
    await auditThemeContrast("Desktop 1280 Light");

    // Switch to Dark mode via ⚙️ menu and verify WCAG contrast >= 4.5:1
    await page.locator("#btn-header-settings").click();
    await expect(page.locator("#btn-toggle-theme")).toBeVisible();
    await page.locator("#btn-toggle-theme").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await auditThemeContrast("Desktop 1280 Dark");

    // Switch back to Light mode
    await page.locator("#btn-header-settings").click();
    await page.locator("#btn-toggle-theme").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "light");

    // Watchlist-first ordering: pin BTC -> BTC moves to first row with ★
    await page.locator("#btn-toggle-edit-mode").click();
    await page.locator('[data-ws-pin="BTC"]').click();
    await page.locator("#btn-toggle-edit-mode").click();
    const firstRowId = await page.locator("[data-ws-card]").first().getAttribute("data-ws-card");
    expect(firstRowId).toBe("BTC");
    await expect(page.locator('[data-ws-card="BTC"] .rp-watchlist-star')).toBeVisible();

    // --- 2) Returning visit ("Since your last visit" strip) + Instant cached paint + Stale red dot ---
    const prevSnapshot = buildMockFeed(staleIso, "150.00", "102.00", "46.00", "65000.00");
    await page.evaluate((prev) => {
      localStorage.setItem("ratepath_prev_feed_v1", JSON.stringify(prev));
      localStorage.setItem("ratepath_cached_feed_v1", JSON.stringify(prev));
    }, prevSnapshot);
    feedMode = "stale";
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(300);

    // Stale (>15 min) turns freshness dot red
    await expect(page.locator("#feed-freshness-dot")).toHaveClass(/rp-fresh-dot-stale/);

    // Since-last-visit strip shows up to 3 biggest moves & is dismissible
    await expect(page.locator("#since-last-visit-strip")).toBeVisible();
    const moveChips = page.locator("#since-last-visit-items > span");
    const chipCount = await moveChips.count();
    expect(chipCount).toBeGreaterThanOrEqual(1);
    expect(chipCount).toBeLessThanOrEqual(3);
    const chipsText = await page.locator("#since-last-visit-items").innerText();
    expect(chipsText).toMatch(/[▲▼]\s*[+-]\d+\.\d{2}%/);
    await page.locator("#btn-dismiss-last-visit").click();
    await expect(page.locator("#since-last-visit-strip")).toBeHidden();

    // --- 3) prefers-reduced-motion disables pulsing animation on freshness dot ---
    feedMode = "fresh";
    await page.emulateMedia({ reducedMotion: "reduce" });
    await page.reload({ waitUntil: "networkidle" });
    await page.waitForTimeout(250);
    const animName = await page.locator("#feed-freshness-dot").evaluate((el) => getComputedStyle(el).animationName);
    expect(animName).toBe("none");
    await page.emulateMedia({ reducedMotion: "no-preference" });

    // --- 4) Mobile 375x812: Compact row + Tap to expand Buy/Sell & Sparkline + Light & Dark contrast ---
    await page.setViewportSize({ width: 375, height: 812 });
    await page.goto("/?lang=ar", { waitUntil: "networkidle" });
    await page.waitForTimeout(300);

    // Arabic freshness text
    await expect(page.locator("#feed-freshness-text")).toContainText(/آخر تحديث: قبل/);

    // Desktop Buy/Sell columns are hidden on 375px mobile before tapping
    await expect(page.locator('[data-ws-card="SYP"] [data-col="buy"]')).toBeHidden();
    await expect(page.locator('[data-ws-card="SYP"] [data-col="sell"]')).toBeHidden();
    await expect(page.locator('[data-mobile-expanded-panel="SYP"]')).toHaveCount(0);

    // Tapping row expands Buy/Sell and 60x20 sparkline
    await page.locator('[data-select-asset="SYP"]').click();
    const expanded = page.locator('[data-mobile-expanded-panel="SYP"]');
    await expect(expanded).toBeVisible();
    await expect(expanded.locator("svg.rp-sparkline")).toBeVisible();

    await auditThemeContrast("Mobile 375 AR Light");

    // Toggle Dark theme on mobile 375px & check contrast + zero overflow
    await page.locator("#btn-header-settings").click();
    await page.locator("#btn-toggle-theme").click();
    await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
    await auditThemeContrast("Mobile 375 AR Dark");

    await guard.assertClean("UX Audit 375px & 1280px Light & Dark");
  });

  test("6. Unified Design System: Pegged SAR Dialog, SYP Parallel Label, URL Language Lock & Pricing/Legal Themes", async ({
    page,
  }, testInfo) => {
    const isMobile = testInfo.project.name.includes("mobile");
    const guard = attachStrictGuards(page);

    // 1. URL language lock: stored 'en' preference MUST NOT override Arabic URL /usd-to-syp/
    await page.goto("/?lang=en", { waitUntil: "networkidle" });
    await page.evaluate(() => localStorage.setItem("ratepath_lang", "en"));
    await page.goto("/usd-to-syp/", { waitUntil: "networkidle" });
    await expect(page.locator("html")).toHaveAttribute("lang", "ar");
    await expect(page.locator("html")).toHaveAttribute("dir", "rtl");

    // 2. Pricing + Legal pages share unified Light/Dark theme + Arabic titles + zero overflow
    for (const route of ["/pricing/", "/terms/", "/privacy/", "/refund/"]) {
      await page.goto(route, { waitUntil: "networkidle" });
      await expect(page.locator("html")).toHaveAttribute("lang", "ar");
      await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
      expect(await page.title()).toMatch(/[\u0600-\u06FF]/);
      await page.locator("#btn-header-settings").click();
      await page.locator("#btn-toggle-theme").click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", "dark");
      await page.locator("#btn-header-settings").click();
      await page.locator("#btn-toggle-theme").click();
      await expect(page.locator("html")).toHaveAttribute("data-theme", "light");
    }

    // 3. Asset Detail Dialog: SAR peg badge + no EMA/RSI, SYP consistent label + adaptive 1,000 SYP conversion + no empty '—' timeframe row
    await page.goto("/?lang=ar", { waitUntil: "networkidle" });
    await page.waitForTimeout(500);

    // Open SAR dialog
    await page.locator('[data-select-asset="SAR"]').first().click();
    if (isMobile) {
      await page.locator('[data-open-detail="SAR"]').click();
    }
    await expect(page.locator("#modal-asset-detail")).toBeVisible();
    await expect(page.locator("#detail-modal-peg-badge")).toContainText("مربوط بالدولار عند 3.75");
    await page.waitForTimeout(900);
    const sarText = await page.locator("#detail-analysis-box").innerText();
    expect(sarText).not.toContain("RSI(14)");
    expect(sarText).not.toContain("EMA20");
    await page.locator("#btn-close-detail-modal").click();

    // Open SYP dialog
    await page.locator('[data-select-asset="SYP"]').first().click();
    if (isMobile) {
      await page.locator('[data-open-detail="SYP"]').click();
    }
    await expect(page.locator("#modal-asset-detail")).toBeVisible();
    await expect(page.locator("#detail-modal-subtitle")).toContainText("سعر السوق الموازي – SP-Today");
    await expect(page.locator("#detail-conv-amount")).toHaveValue("1000");
    await page.waitForTimeout(900);
    expect(await page.locator("#detail-analysis-box [data-detail-tf]").count()).toBe(0);
    const sypQuickText = await page.locator("#detail-conv-quick-grid").innerText();
    expect(sypQuickText).not.toMatch(/\b0\.02\b/);
    await page.locator("#btn-close-detail-modal").click();

    await guard.assertClean(`Unified Design System (${testInfo.project.name})`);
  });
});
