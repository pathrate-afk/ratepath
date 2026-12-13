/**
 * RatePath (ريت باث) — Cloudflare Pages Edge Security, Clean Bilingual Routing & Anti-Stale Cache Middleware
 * 1. Blocks direct access to local helper files (e.g. `/server.py`) with HTTP 404.
 * 2. Serves `/ar` and `/en` cleanly without stripping language context via 308 redirect.
 * 3. Enforces `no-cache` on `/sw.js`, HTML, JS, and CSS so Cloudflare's 4h Browser Cache TTL never serves stale UI.
 */

export async function onRequest(context) {
  const url = new URL(context.request.url);
  const p = url.pathname.toLowerCase();

  if (p.endsWith(".py")) {
    return new Response("Not Found", {
      status: 404,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "X-Content-Type-Options": "nosniff",
        "X-Robots-Tag": "noindex",
      },
    });
  }

  let resp;
  if ((p === "/ar" || p === "/ar/" || p === "/en" || p === "/en/") && context.env?.ASSETS?.fetch) {
    const rootUrl = new URL("/", url.origin);
    resp = await context.env.ASSETS.fetch(new Request(rootUrl, context.request));
  } else {
    resp = await context.next();
  }

  // Prevent Cloudflare 4-hour Browser Cache TTL from overriding max-age=0 on SW, HTML, JS & CSS
  const isSw = p === "/sw.js";
  const isFreshAsset =
    p === "/" ||
    p === "/ar" ||
    p === "/ar/" ||
    p === "/en" ||
    p === "/en/" ||
    p.endsWith(".html") ||
    p.endsWith(".js") ||
    p.endsWith(".css");

  if (isSw || isFreshAsset) {
    const nextResp = new Response(resp.body, resp);
    nextResp.headers.set(
      "Cache-Control",
      isSw ? "no-cache, no-store, must-revalidate" : "no-cache, must-revalidate"
    );
    return nextResp;
  }

  return resp;
}
