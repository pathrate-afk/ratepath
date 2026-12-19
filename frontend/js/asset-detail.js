/**
 * RatePath (ريت باث) — Interactive Per-Asset Detail Modal Controller
 *
 * Calm, everyday-readable per-asset sheet:
 * 1. Pegged currency badge (SAR, AED, QAR, BHD, OMR, JOD), hidden EMA/RSI on pegs,
 *    and minimum +/-0.5% Y-axis floor so tiny peg noise is never drawn as a crash.
 * 2. SYP consistent parallel-market label ("سعر السوق الموازي – SP-Today") and zero
 *    empty "—" timeframe grids when upstream history is unavailable.
 * 3. Adaptive-decimal converter (defaults to 1,000 for high-denomination currencies
 *    like SYP so results read naturally like "1,000 ل.س = 23.21 درهم", never "0.02").
 * 4. Strictly asset-matched news formatted in visitor's local time (zero UTC).
 */

import { convertAllAssets } from "./decimal-math.js";
import { getSyriaRevolutionFlagSvg } from "./syria-flag.js";
import { formatLocalTime } from "./site-chrome.js";

const USD_PEGGED_MAP = Object.freeze({
  SAR: { peg: 3.75, label: "3.75" },
  AED: { peg: 3.6725, label: "3.6725" },
  QAR: { peg: 3.64, label: "3.64" },
  BHD: { peg: 0.376, label: "0.376" },
  OMR: { peg: 0.3845, label: "0.3845" },
  JOD: { peg: 0.709, label: "0.709" },
});

function esc(v) {
  return String(v ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function safeUrl(u) {
  const s = String(u || "").trim();
  return /^https?:\/\//i.test(s) ? s : "https://ratepathlive.com/";
}

function getClientPegInfo(codeRaw, serverPegInfo = null) {
  if (serverPegInfo?.is_pegged) return serverPegInfo;
  const code = String(codeRaw || "").trim().toUpperCase();
  const cfg = USD_PEGGED_MAP[code];
  if (!cfg) return null;
  return {
    is_pegged: true,
    peg_currency: "USD",
    peg_rate: cfg.peg,
    peg_label: cfg.label,
    badge_ar: `مربوط بالدولار عند ${cfg.label}`,
    badge_en: `Pegged to USD at ${cfg.label}`,
  };
}

/**
 * Adaptive decimal formatting: never truncates small cross-rates to "0.02".
 */
function formatAdaptiveNumber(num) {
  if (!Number.isFinite(num)) return "—";
  if (num === 0) return "0";
  const abs = Math.abs(num);
  let minD = 2;
  let maxD = 2;
  if (abs >= 100) {
    minD = 2;
    maxD = 2;
  } else if (abs >= 1) {
    minD = 2;
    maxD = 2;
  } else if (abs >= 0.1) {
    minD = 3;
    maxD = 3;
  } else if (abs >= 0.01) {
    minD = 4;
    maxD = 4;
  } else if (abs >= 0.0001) {
    minD = 5;
    maxD = 5;
  } else {
    minD = 6;
    maxD = 6;
  }
  return new Intl.NumberFormat("en-US", {
    minimumFractionDigits: minD,
    maximumFractionDigits: maxD,
  }).format(num);
}

function formatInputAmountDisplay(raw) {
  const n = Number(String(raw || "0").replace(/,/g, ""));
  if (!Number.isFinite(n)) return String(raw || "0");
  return n >= 1000 ? n.toLocaleString("en-US", { maximumFractionDigits: 4 }) : String(raw || "0");
}

function unitShortLabel(asset, isAr) {
  const code = String(asset?.code || "").toUpperCase();
  if (!isAr) return code;
  const arUnits = {
    SYP: "ل.س",
    AED: "درهم",
    SAR: "ريال",
    TRY: "ليرة تركية",
    EGP: "جنيه",
    USD: "دولار",
    EUR: "يورو",
    GBP: "إسترليني",
    QAR: "ريال قطري",
    JOD: "دينار أردني",
    KWD: "دينار كويتي",
  };
  return arUnits[code] || code;
}

/**
 * Render clean area/line SVG chart.
 * For pegged currencies (SAR/AED/QAR/BHD/OMR/JOD), enforces a sensible +/-0.5% minimum Y-axis
 * window around the peg so 0.01% interbank micro-noise never looks like a dramatic crash.
 */
function renderSvgChart(series, isUp, pegInfo = null) {
  if (!Array.isArray(series) || series.length < 2) {
    return "";
  }
  const w = 640;
  const h = 150;
  const padX = 8;
  const padY = 16;
  const vals = series.map((p) => Number(p.v)).filter(Number.isFinite);
  if (vals.length < 2) return "";

  const dataMin = Math.min(...vals);
  const dataMax = Math.max(...vals);
  const mid = pegInfo?.is_pegged ? Number(pegInfo.peg_rate) : (dataMin + dataMax) / 2;

  // Enforce a sensible minimum Y-axis span (+/-0.5% for pegged FX, +/-0.2% floor for others)
  const minHalfRange = pegInfo?.is_pegged ? mid * 0.005 : mid * 0.002;
  const minV = Math.min(dataMin, mid - minHalfRange);
  const maxV = Math.max(dataMax, mid + minHalfRange);
  const span = maxV - minV || mid * 0.01 || 1;

  const coords = vals.map((v, idx) => {
    const x = padX + (idx / (vals.length - 1)) * (w - padX * 2);
    const y = h - padY - ((v - minV) / span) * (h - padY * 2);
    return [x.toFixed(1), y.toFixed(1)];
  });

  const linePath = coords.map(([x, y], i) => `${i === 0 ? "M" : "L"}${x},${y}`).join(" ");
  const areaPath = `${linePath} L${coords[coords.length - 1][0]},${h - 2} L${coords[0][0]},${h - 2} Z`;
  const strokeColor = pegInfo?.is_pegged
    ? "var(--accent-primary)"
    : isUp
    ? "var(--dir-up-text)"
    : "var(--dir-down-text)";
  const fillStart = pegInfo?.is_pegged
    ? "var(--accent-tint)"
    : isUp
    ? "var(--dir-up-bg)"
    : "var(--dir-down-bg)";

  const pegGuideY = pegInfo?.is_pegged
    ? (h - padY - ((pegInfo.peg_rate - minV) / span) * (h - padY * 2)).toFixed(1)
    : null;
  const pegGuideLine = pegGuideY
    ? `<line x1="${padX}" y1="${pegGuideY}" x2="${w - padX}" y2="${pegGuideY}" stroke="var(--border-soft)" stroke-width="1" stroke-dasharray="4 4" />`
    : "";

  return `
    <svg viewBox="0 0 ${w} ${h}" class="w-full h-36 sm:h-40 block" preserveAspectRatio="none" role="img" aria-label="Price chart">
      <defs>
        <linearGradient id="rpAssetChartGrad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="${fillStart}" stop-opacity="0.75" />
          <stop offset="100%" stop-color="${fillStart}" stop-opacity="0" />
        </linearGradient>
      </defs>
      ${pegGuideLine}
      <path d="${areaPath}" fill="url(#rpAssetChartGrad)" />
      <path d="${linePath}" fill="none" stroke="${strokeColor}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" />
      <circle cx="${coords[coords.length - 1][0]}" cy="${coords[coords.length - 1][1]}" r="4" fill="${strokeColor}" />
    </svg>
  `;
}

export function createAssetDetailController({
  getState,
  getLocalizedAssetName,
  setMainBaseAsset,
  showToast,
}) {
  const detailState = {
    open: false,
    assetId: null,
    activeTf: "1d",
    loading: false,
    data: null,
    convAmount: "1",
    convTargetId: "USD",
    convSwapped: false,
    cache: new Map(),
  };

  function getAssetObj(assetId) {
    return getState()?.catalog?.byId?.[assetId] || null;
  }

  function defaultTargetFor(assetId) {
    if (assetId === "USD") return "SYP";
    return "USD";
  }

  function defaultAmountFor(asset) {
    if (!asset) return "1";
    if (asset.category === "fiat" && asset.id !== "USD") {
      const unitsPerUsd = Number(asset.unitsPerUsdScaled || 0n) / 1e18;
      if (Number.isFinite(unitsPerUsd) && unitsPerUsd >= 100) return "1000";
      if (Number.isFinite(unitsPerUsd) && unitsPerUsd >= 20) return "100";
    }
    return "1";
  }

  async function fetchAssetDetailData(asset, lang) {
    const cacheKey = `${asset.id}:${lang}`;
    const cached = detailState.cache.get(cacheKey);
    if (cached && Date.now() - cached.ts < 180000) {
      detailState.data = cached.payload;
      detailState.loading = false;
      renderModalContent();
      return;
    }

    detailState.loading = true;
    detailState.data = null;
    renderModalContent();

    try {
      const nameParam = lang === "ar" ? asset.nameAr || asset.nameEn : asset.nameEn || asset.code;
      const resp = await fetch(
        `/api/asset-detail?id=${encodeURIComponent(asset.id)}&code=${encodeURIComponent(asset.code)}&category=${encodeURIComponent(asset.category)}&name=${encodeURIComponent(nameParam || asset.code)}&lang=${encodeURIComponent(lang)}`
      );
      if (resp.ok) {
        const payload = await resp.json();
        detailState.cache.set(cacheKey, { ts: Date.now(), payload });
        if (detailState.assetId === asset.id) {
          detailState.data = payload;
        }
      }
    } catch {
      // Keep graceful fallback state
    } finally {
      if (detailState.assetId === asset.id) {
        detailState.loading = false;
        renderModalContent();
      }
    }
  }

  function openAssetDetail(assetId) {
    const asset = getAssetObj(assetId);
    if (!asset) return;
    const modal = document.getElementById("modal-asset-detail");
    if (!modal) return;

    detailState.open = true;
    detailState.assetId = asset.id;
    detailState.activeTf = "1d";
    detailState.convAmount = defaultAmountFor(asset);
    detailState.convTargetId = defaultTargetFor(asset.id);
    detailState.convSwapped = false;

    modal.classList.remove("hidden");
    modal.classList.add("flex");
    document.body.style.overflow = "hidden";

    const amtInput = document.getElementById("detail-conv-amount");
    if (amtInput) amtInput.value = detailState.convAmount;

    populateDetailTargetSelect();
    renderModalContent();
    fetchAssetDetailData(asset, getState().lang);
  }

  function closeAssetDetail() {
    const modal = document.getElementById("modal-asset-detail");
    if (!modal) return;
    detailState.open = false;
    modal.classList.add("hidden");
    modal.classList.remove("flex");
    const otherOpen = [
      "modal-quote-card",
      "modal-vip-alerts",
      "modal-personal-bot",
      "modal-asset-picker",
      "modal-auth-sync",
      "modal-usdt-upgrade",
    ].some((id) => {
      const el = document.getElementById(id);
      return el && !el.classList.contains("hidden");
    });
    if (!otherOpen) {
      document.body.style.overflow = "";
    }
  }

  function populateDetailTargetSelect() {
    const sel = document.getElementById("detail-conv-target");
    const appState = getState();
    if (!sel || !appState?.catalog) return;

    const allItems = appState.catalog.allSearchable || appState.catalog.ordered || [];
    const seen = new Set();
    const list = [];
    for (const id of appState.workspace?.ordered_ids || []) {
      const a = appState.catalog.byId[id];
      if (a && !seen.has(a.id)) {
        seen.add(a.id);
        list.push(a);
      }
    }
    for (const a of allItems) {
      if (a && !seen.has(a.id)) {
        seen.add(a.id);
        list.push(a);
      }
    }

    sel.innerHTML = list
      .map((a) => {
        const name = getLocalizedAssetName(a);
        return `<option value="${esc(a.id)}" ${a.id === detailState.convTargetId ? "selected" : ""}>${esc(a.code)} — ${esc(name)}</option>`;
      })
      .join("");
    if (detailState.convTargetId && appState.catalog.byId[detailState.convTargetId]) {
      sel.value = detailState.convTargetId;
    }
  }

  function computeAdaptiveValue(rawConvEntry) {
    const rawNum = Number(String(rawConvEntry?.rawPlain || rawConvEntry?.formatted || "0").replace(/,/g, ""));
    if (!Number.isFinite(rawNum)) return { num: 0, text: "0" };
    return { num: rawNum, text: formatAdaptiveNumber(rawNum) };
  }

  function renderDetailConverter() {
    const resultEl = document.getElementById("detail-conv-result");
    const quickGrid = document.getElementById("detail-conv-quick-grid");
    const sourceCodeEl = document.getElementById("detail-conv-source-code");
    const appState = getState();
    const isAr = appState.lang === "ar";
    const asset = getAssetObj(detailState.assetId);
    if (!asset || !appState?.catalog) return;

    const targetAsset = appState.catalog.byId[detailState.convTargetId] || appState.catalog.byId.USD;
    const effectiveFrom = detailState.convSwapped ? targetAsset : asset;
    const effectiveTo = detailState.convSwapped ? asset : targetAsset;

    if (sourceCodeEl) sourceCodeEl.textContent = effectiveFrom.code;

    const quickIds = ["USD", "EUR", "GBP", "SAR", "AED", "TRY", "EGP", "SYP", "GRAM_21K", "XAU_OZ", "BTC"]
      .filter((id) => id !== effectiveFrom.id && appState.catalog.byId[id])
      .slice(0, 6);
    const targetIds = [...new Set([effectiveTo.id, ...quickIds])];
    const amtStr = detailState.convAmount || "0";
    const conv = convertAllAssets(amtStr, effectiveFrom.id, appState.catalog, targetIds);
    const mainVal = computeAdaptiveValue(conv.conversions?.[effectiveTo.id]);
    const amtDisplay = formatInputAmountDisplay(amtStr);
    const fromShort = isAr ? unitShortLabel(effectiveFrom, true) : effectiveFrom.code;
    const toShort = isAr ? unitShortLabel(effectiveTo, true) : effectiveTo.code;

    if (resultEl) {
      // Preserve `50 EUR =` exact LTR readout format in EN while showing natural localized units in AR
      resultEl.innerHTML = isAr
        ? `
          <span class="text-sm rp-text-secondary tabular-nums"><bdi dir="ltr">${esc(amtDisplay)}</bdi> ${esc(fromShort)} =</span>
          <strong class="text-lg sm:text-xl font-bold rp-text-accent tabular-nums"><bdi dir="ltr">${esc(mainVal.text)}</bdi> ${esc(toShort)}</strong>
        `
        : `
          <span class="text-sm rp-text-secondary tabular-nums" dir="ltr">${esc(amtDisplay)} ${esc(effectiveFrom.code)} =</span>
          <strong class="text-lg sm:text-xl font-bold rp-text-accent tabular-nums" dir="ltr">${esc(mainVal.text)} ${esc(effectiveTo.code)}</strong>
        `;
    }

    if (quickGrid) {
      // If user typed a tiny amount (e.g. 1 SYP -> 0.023 AED), also show a natural 1,000-unit scale reference
      const rawAmtNum = Number(String(amtStr).replace(/,/g, ""));
      const shouldUseNaturalScale =
        Number.isFinite(rawAmtNum) &&
        rawAmtNum > 0 &&
        rawAmtNum < 10 &&
        effectiveFrom.category === "fiat" &&
        Number(effectiveFrom.unitsPerUsdScaled || 0n) / 1e18 >= 100;
      const scaleFactor = shouldUseNaturalScale ? 1000 : 1;
      const scaledConv = shouldUseNaturalScale
        ? convertAllAssets(String(rawAmtNum * scaleFactor), effectiveFrom.id, appState.catalog, quickIds)
        : conv;
      const cardAmtLabel = formatInputAmountDisplay(String(rawAmtNum * scaleFactor));

      quickGrid.innerHTML = quickIds
        .map((qid) => {
          const qa = appState.catalog.byId[qid];
          const valObj = computeAdaptiveValue(scaledConv.conversions?.[qid]);
          const name = getLocalizedAssetName(qa);
          const qShort = unitShortLabel(qa, isAr);
          const pairLine = isAr
            ? `${cardAmtLabel} ${fromShort} = ${valObj.text} ${qShort}`
            : `${cardAmtLabel} ${effectiveFrom.code} = ${valObj.text} ${qa.code}`;
          return `
            <button type="button" data-detail-pick-target="${esc(qid)}"
              class="rp-card p-3 rounded-xl text-start transition-colors cursor-pointer hover:border-[var(--accent-primary)]">
              <div class="flex items-center justify-between gap-1">
                <span class="text-xs font-bold rp-text-accent" dir="ltr">${esc(qa.code)}</span>
                <span class="text-xs rp-text-secondary rp-asset-name">${esc(name)}</span>
              </div>
              <div class="text-sm font-bold rp-text-primary tabular-nums mt-1" dir="ltr">${esc(valObj.text)} ${esc(qa.code)}</div>
              <div class="text-[11px] rp-text-secondary tabular-nums mt-0.5">${esc(pairLine)}</div>
            </button>
          `;
        })
        .join("");
    }
  }

  function renderModalContent() {
    if (!detailState.open) return;
    const appState = getState();
    const isAr = appState.lang === "ar";
    const asset = getAssetObj(detailState.assetId);
    if (!asset) return;

    const pegInfo = getClientPegInfo(asset.code, detailState.data?.peg_info);

    // 1. Header
    const titleEl = document.getElementById("detail-modal-title");
    const subEl = document.getElementById("detail-modal-subtitle");
    const priceEl = document.getElementById("detail-modal-spot");
    const flagSlot = document.getElementById("detail-modal-flag");
    const pegBadge = document.getElementById("detail-modal-peg-badge");

    const localizedName = getLocalizedAssetName(asset);
    if (titleEl) titleEl.textContent = `${localizedName} (${asset.code})`;
    if (subEl) {
      if (asset.id === "SYP") {
        subEl.textContent = isAr ? "سعر السوق الموازي – SP-Today" : "Parallel market – SP-Today";
      } else {
        subEl.textContent = detailState.data
          ? isAr
            ? detailState.data.unit_label_ar
            : detailState.data.unit_label_en
          : asset.pairLabel;
      }
    }
    if (pegBadge) {
      if (pegInfo?.is_pegged) {
        pegBadge.textContent = isAr ? pegInfo.badge_ar : pegInfo.badge_en;
        pegBadge.classList.remove("hidden");
      } else {
        pegBadge.textContent = "";
        pegBadge.classList.add("hidden");
      }
    }
    if (priceEl) {
      const isDirectUsdQuote =
        asset.category === "fiat" &&
        asset.id !== "USD" &&
        String(asset.pairLabel || "").toUpperCase().startsWith(`${String(asset.code || "").toUpperCase()}/USD`);
      priceEl.setAttribute("dir", "ltr");
      priceEl.textContent =
        asset.category === "fiat"
          ? asset.id === "USD"
            ? "$1.00 USD"
            : isDirectUsdQuote
            ? `1 ${asset.code} = $${asset.spotDisplay} USD`
            : `1 USD = ${asset.spotDisplay} ${asset.code}`
          : `$${asset.spotDisplay}`;
    }
    if (flagSlot) {
      if (asset.id === "SYP") {
        flagSlot.innerHTML = getSyriaRevolutionFlagSvg("w-[27px] h-[18px] rounded-[3px] ring-1 ring-white/20");
        flagSlot.classList.remove("hidden");
      } else {
        flagSlot.innerHTML = "";
        flagSlot.classList.add("hidden");
      }
    }

    // 2. Multi-Timeframe Analysis (1D / 1W / 1M / 1Y) — NEVER render rows of empty "—" cards
    const analysisBox = document.getElementById("detail-analysis-box");
    if (analysisBox) {
      if (detailState.loading) {
        analysisBox.innerHTML = `<div class="p-5 rounded-xl rp-subtle text-sm rp-text-secondary text-center">${
          isAr
            ? "جارٍ تحميل التحليل التاريخي والرسوم البيانية وأحدث الأخبار..."
            : "Loading historical performance, chart & targeted news..."
        }</div>`;
      } else if (!detailState.data) {
        analysisBox.innerHTML = `<div class="p-4 rounded-xl rp-subtle text-sm rp-text-secondary text-center">${
          isAr ? "البيانات التاريخية غير متوفرة حالياً؛ يمكنك استخدام الحاسبة المباشرة أدناه." : "Historical chart temporarily unavailable; use the live converter below."
        }</div>`;
      } else {
        const d = detailState.data;
        const tfs = { ...(d.timeframes || {}) };

        // If local feed holds real 7-day history (e.g., for SYP) and upstream 1w is empty, synthesize truthful 1w summary
        if (!tfs["1w"] && Array.isArray(asset.history7d) && asset.history7d.length >= 2) {
          const vals = asset.history7d
            .map((p) => (typeof p === "object" && p !== null ? Number(p.v ?? p.close ?? p.price) : Number(p)))
            .filter((n) => Number.isFinite(n) && n > 0);
          if (vals.length >= 2) {
            const first = vals[0];
            const last = vals[vals.length - 1];
            const chg = Number((((last - first) / first) * 100).toFixed(2));
            tfs["1w"] = {
              start: first,
              current: last,
              high: Math.max(...vals),
              low: Math.min(...vals),
              change_pct: chg,
              direction: chg > 0.05 ? "up" : chg < -0.05 ? "down" : "flat",
              series: vals.map((v, i) => ({ t: i, v })),
            };
          }
        }

        const tfDefs = [
          { key: "1d", ar: "يوم (24س)", en: "1 Day" },
          { key: "1w", ar: "أسبوع", en: "1 Week" },
          { key: "1m", ar: "شهر", en: "1 Month" },
          { key: "1y", ar: "سنوي", en: "1 Year" },
        ];

        const availableTfs = tfDefs.filter(({ key }) => Boolean(tfs[key]));
        if (availableTfs.length > 0 && !tfs[detailState.activeTf]) {
          detailState.activeTf = availableTfs[0].key;
        }

        const tfGridHtml = availableTfs.length
          ? `<div class="grid grid-cols-2 ${availableTfs.length >= 3 ? "sm:grid-cols-4" : "sm:grid-cols-2"} gap-2">${availableTfs
              .map(({ key, ar, en }) => {
                const win = tfs[key];
                const active = detailState.activeTf === key;
                const activeCls = active ? "rp-card rp-upgrade-selected" : "rp-subtle";
                const pct = Number(win.change_pct || 0);
                const pillStyle =
                  pct > 0.05
                    ? "color: var(--dir-up-text);"
                    : pct < -0.05
                    ? "color: var(--dir-down-text);"
                    : "color: var(--text-secondary);";
                const arrow = pct > 0.05 ? "▲" : pct < -0.05 ? "▼" : "•";
                const sign = pct > 0 ? "+" : "";
                return `
                  <button type="button" data-detail-tf="${key}" class="p-3 rounded-xl ${activeCls} text-start transition-all cursor-pointer">
                    <span class="block text-xs font-bold ${active ? "rp-text-accent" : "rp-text-secondary"}">${isAr ? ar : en}</span>
                    <span class="block text-sm font-bold tabular-nums mt-0.5" style="${pillStyle}" dir="ltr">${arrow} ${sign}${esc(pct)}%</span>
                    <span class="block text-[11px] rp-text-secondary tabular-nums mt-0.5" dir="ltr">L:${esc(win.low)} · H:${esc(win.high)}</span>
                  </button>
                `;
              })
              .join("")}</div>`
          : "";

        const activeWin = availableTfs.length ? tfs[detailState.activeTf] || tfs[availableTfs[0].key] : null;
        const syncedCurrent = asset.spotDisplay || activeWin?.current;
        const chartHtml = activeWin
          ? `
            <div class="p-3.5 rounded-xl rp-subtle space-y-2">
              <div class="flex flex-wrap items-center justify-between gap-2 text-xs rp-text-secondary tabular-nums" dir="ltr">
                <span>${isAr ? "أدنى" : "Low"}: <strong class="rp-text-primary">${esc(activeWin.low)}</strong></span>
                <span>${isAr ? "الحالي" : "Now"}: <strong class="rp-text-accent">${esc(syncedCurrent)}</strong></span>
                <span>${isAr ? "أعلى" : "High"}: <strong class="rp-text-primary">${esc(activeWin.high)}</strong></span>
              </div>
              ${renderSvgChart(activeWin.series, Number(activeWin.change_pct || 0) >= 0, pegInfo)}
            </div>
          `
          : "";

        // Strictly hide EMA/RSI analysis on pegged currencies (SAR, AED, QAR, BHD, OMR, JOD)
        const tech = d.technicals || {};
        const techPills = [];
        if (!pegInfo?.is_pegged) {
          if (tech.rsi14 != null) {
            techPills.push(
              `<span class="rp-pill-neutral px-2.5 py-1 text-xs font-bold tabular-nums" dir="ltr">RSI(14): ${esc(tech.rsi14)}</span>`
            );
          }
          if (tech.ema20 != null && tech.ema50 != null) {
            const up = tech.ema20 > tech.ema50;
            techPills.push(
              `<span class="${up ? "rp-chg-up" : "rp-chg-down"} px-2.5 py-1 text-xs font-bold tabular-nums" dir="ltr">${up ? "▲" : "▼"} EMA20 ${esc(tech.ema20)} / EMA50 ${esc(tech.ema50)}</span>`
            );
          }
        }

        const summaryText = isAr ? d.analysis?.ar : d.analysis?.en;
        analysisBox.innerHTML = `
          ${tfGridHtml}
          ${chartHtml}
          ${techPills.length ? `<div class="flex flex-wrap items-center gap-2">${techPills.join("")}</div>` : ""}
          ${summaryText ? `<p class="text-sm rp-text-primary leading-relaxed p-3.5 rounded-xl rp-subtle">${esc(summaryText)}</p>` : ""}
        `;
      }
    }

    // 3. Converter right below analysis
    renderDetailConverter();

    // 4. Latest Asset-Specific News at bottom (local time, zero UTC, clean empty fallback)
    const newsBox = document.getElementById("detail-news-list");
    if (newsBox) {
      if (detailState.loading) {
        newsBox.innerHTML = `<div class="text-sm rp-text-secondary py-2">${
          isAr ? "جارٍ جلب آخر أخبار هذه العملة..." : "Fetching latest headlines for this asset..."
        }</div>`;
      } else {
        const items = detailState.data?.headlines || [];
        if (!items.length) {
          newsBox.innerHTML = `<div class="p-3.5 rounded-xl rp-subtle text-sm rp-text-secondary">${
            isAr ? "لا توجد أخبار حديثة لهذا الأصل حالياً." : "No recent news for this asset right now."
          }</div>`;
        } else {
          newsBox.innerHTML = items
            .map((h) => {
              const dt = h.published_at ? formatLocalTime(h.published_at, isAr ? "ar" : "en", { includeDate: true }) : "";
              return `
                <a href="${safeUrl(h.url)}" target="_blank" rel="noopener noreferrer"
                  class="block p-3.5 rounded-xl rp-subtle hover:border-[var(--accent-primary)] transition-colors space-y-1">
                  <div class="flex items-center justify-between gap-2 text-xs">
                    <span class="font-bold rp-text-accent">${esc(h.source)} ↗</span>
                    ${dt ? `<span class="rp-text-secondary tabular-nums" dir="ltr">${esc(dt)}</span>` : ""}
                  </div>
                  <p class="text-sm font-bold rp-text-primary leading-snug">${esc(h.title)}</p>
                </a>
              `;
            })
            .join("");
        }
      }
    }
  }

  function bindEvents() {
    document.getElementById("btn-close-detail-modal")?.addEventListener("click", closeAssetDetail);
    document.getElementById("modal-asset-detail")?.addEventListener("click", (e) => {
      if (e.target.id === "modal-asset-detail") closeAssetDetail();
    });

    document.getElementById("btn-detail-set-main-base")?.addEventListener("click", () => {
      if (detailState.assetId) {
        setMainBaseAsset(detailState.assetId);
        const isAr = getState().lang === "ar";
        showToast(isAr ? "تم تعيينها كعملة الأساس بالصفحة الرئيسية" : "Set as main converter base");
      }
    });

    document.getElementById("detail-conv-amount")?.addEventListener("input", (e) => {
      const raw = String(e.target.value || "");
      let cleaned = raw.replace(/[^0-9\u0660-\u0669.,\u066B\u066C]/g, "");
      const firstDot = cleaned.search(/[.\u066B]/);
      if (firstDot !== -1) {
        cleaned = cleaned.slice(0, firstDot + 1) + cleaned.slice(firstDot + 1).replace(/[.\u066B]/g, "");
      }
      if (cleaned !== raw) e.target.value = cleaned;
      detailState.convAmount = cleaned;
      renderDetailConverter();
    });

    document.getElementById("detail-conv-target")?.addEventListener("change", (e) => {
      detailState.convTargetId = e.target.value;
      detailState.convSwapped = false;
      renderDetailConverter();
    });

    document.getElementById("btn-detail-conv-swap")?.addEventListener("click", () => {
      detailState.convSwapped = !detailState.convSwapped;
      renderDetailConverter();
    });

    document.addEventListener("click", (e) => {
      const tfBtn = e.target.closest("[data-detail-tf]");
      if (tfBtn && detailState.open) {
        detailState.activeTf = tfBtn.getAttribute("data-detail-tf") || "1d";
        renderModalContent();
        return;
      }

      const pickTargetBtn = e.target.closest("[data-detail-pick-target]");
      if (pickTargetBtn && detailState.open) {
        detailState.convTargetId = pickTargetBtn.getAttribute("data-detail-pick-target") || "USD";
        const sel = document.getElementById("detail-conv-target");
        if (sel) sel.value = detailState.convTargetId;
        renderDetailConverter();
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && detailState.open) {
        closeAssetDetail();
      }
    });
  }

  return {
    init: bindEvents,
    open: openAssetDetail,
    close: closeAssetDetail,
    refreshIfOpen() {
      if (detailState.open && detailState.assetId) {
        const asset = getAssetObj(detailState.assetId);
        if (asset) {
          populateDetailTargetSelect();
          renderModalContent();
          fetchAssetDetailData(asset, getState().lang);
        }
      }
    },
  };
}
