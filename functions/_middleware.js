// Cloudflare Pages middleware:
// 1) Keep *.pages.dev preview hosts out of search indexes so only the canonical apex domain (rpcvitals.com) is indexed.
// 2) Serve zero-parse GFM Markdown when an agent sends `Accept: text/markdown` (or `?format=md`) on supported HTML routes.
// 3) Optionally record privacy-preserving `agent_fetch` counts in D1 via waitUntil (zero added latency; zero PII).

const DISCOVERY_LINK =
  '</llms.txt>; rel="describedby"; type="text/markdown", ' +
  '</api/v1/leaderboard.json>; rel="alternate"; type="application/json", ' +
  '</.well-known/mcp.json>; rel="service-desc"; type="application/json"';

const AGENT_DISCOVERY_PATH = /^\/(llms(-full)?\.txt|\.well-known\/(mcp|agent)\.json|openapi\.json|api\/citable\.json|api\/stat\/[a-z0-9-]{1,64}\.json)$/i;
const COMPARE_ROUTE = /^\/compare\/([a-z0-9-]{1,80})\/?$/i;
const PAID_COMPARE_ROUTE = /^\/paid\/compare\/([a-z0-9-]{1,80})\/?$/i;
const BENCHMARK_ROUTE = /^\/benchmarks\/([a-z0-9-]{1,64})\/?$/i;

function appendVary(headers, token) {
  const cur = headers.get("vary") || "";
  const parts = cur.split(",").map((s) => s.trim()).filter(Boolean);
  if (!parts.some((p) => p.toLowerCase() === token.toLowerCase())) {
    parts.push(token);
  }
  headers.set("vary", parts.join(", "));
}

function acceptQ(accept, mime) {
  if (!accept) return 0;
  let best = 0;
  for (const part of String(accept).toLowerCase().split(",")) {
    const [rawType, ...params] = part.trim().split(";");
    const type = (rawType || "").trim();
    if (type !== mime) continue;
    let q = 1;
    for (const p of params) {
      const m = /^q\s*=\s*([0-9.]+)$/.exec(p.trim());
      if (m) {
        const v = Number(m[1]);
        if (Number.isFinite(v)) q = v;
      }
    }
    if (q > best) best = q;
  }
  return best;
}

export function wantsMarkdown(request, url) {
  if (request.method !== "GET" && request.method !== "HEAD") return false;
  if (url.searchParams.get("format") === "md") return true;
  const accept = request.headers.get("accept") || "";
  const mdQ = acceptQ(accept, "text/markdown");
  if (mdQ <= 0) return false;
  const htmlQ = acceptQ(accept, "text/html");
  return mdQ >= htmlQ;
}

export function markdownAssetForPath(pathname) {
  if (pathname === "/" || pathname === "/index.html") return "/api/v1/leaderboard.md";
  if (pathname === "/pricing" || pathname === "/pricing/") return "/api/v1/pricing.md";
  if (pathname === "/real-workload" || pathname === "/real-workload/") return "/api/v1/workloads.md";
  if (pathname === "/compare" || pathname === "/compare/") return "/api/v1/leaderboard.md";
  if (pathname === "/providers" || pathname === "/providers/") return "/api/v1/leaderboard.md";
  if (pathname === "/chains" || pathname === "/chains/") return "/api/v1/workloads.md";
  if (pathname === "/status" || pathname === "/status/" || pathname === "/methodology" || pathname === "/methodology/") return "/llms.txt";
  if (pathname === "/paid" || pathname === "/paid/") return "/api/v1/paid/leaderboard.md";
  const pcmp = PAID_COMPARE_ROUTE.exec(pathname);
  if (pcmp) return `/api/v1/paid/compare/${pcmp[1].toLowerCase()}.md`;
  const cmp = COMPARE_ROUTE.exec(pathname);
  if (cmp) return `/api/v1/compare/${cmp[1].toLowerCase()}.md`;
  const bm = BENCHMARK_ROUTE.exec(pathname);
  if (bm) return `/api/v1/benchmarks/${bm[1].toLowerCase()}.md`;
  return null;
}

function recordAgentFetch(context, pathname, target) {
  const { request, env } = context;
  if (!env?.ANALYTICS_DB || typeof context.waitUntil !== "function") return;
  const ua = request.headers.get("user-agent") || "";
  const isDiscovery = target === "markdown_negotiation" || AGENT_DISCOVERY_PATH.test(pathname);
  context.waitUntil(
    import("../analytics/event_contract.mjs")
      .then(({ classifyUa, sanitizeEvent, recordAnalyticsEvent }) => {
        const uaClass = classifyUa(ua);
        if (!isDiscovery && uaClass !== "bot_ai" && uaClass !== "mcp_client") return;
        const event = sanitizeEvent(
          { event: "agent_fetch", path: pathname, target: target || uaClass },
          { country: request.cf?.country, ua },
        );
        return event && recordAnalyticsEvent(env.ANALYTICS_DB, event);
      })
      .catch(() => {}),
  );
}

export async function onRequest(context) {
  const { request, env } = context;
  const url = new URL(request.url);
  const host = url.hostname.toLowerCase();
  const canonical = (env?.CANONICAL_HOST || "rpcvitals.com").toLowerCase();
  const isPreview = host !== canonical && host !== "localhost" && host !== "127.0.0.1";

  const mdPath = markdownAssetForPath(url.pathname);
  if (mdPath && wantsMarkdown(request, url) && env?.ASSETS?.fetch) {
    try {
      const assetRes = await env.ASSETS.fetch(new Request(new URL(mdPath, url.origin), { method: request.method }));
      if (assetRes && assetRes.ok) {
        const out = new Response(assetRes.body, assetRes);
        out.headers.set("content-type", "text/markdown; charset=utf-8");
        out.headers.set("cloudflare-cdn-cache-control", "no-store");
        appendVary(out.headers, "Accept");
        out.headers.set("x-markdown-source", mdPath);
        out.headers.set("x-content-type-options", "nosniff");
        out.headers.set("link", DISCOVERY_LINK);
        if (isPreview) out.headers.set("x-robots-tag", "noindex, nofollow");
        recordAgentFetch(context, url.pathname, "markdown_negotiation");
        return out;
      }
    } catch {
      // Fall back to standard HTML response if static Markdown fetch fails.
    }
  }

  const response = await context.next();
  recordAgentFetch(context, url.pathname, AGENT_DISCOVERY_PATH.test(url.pathname) ? "discovery_manifest" : "");
  if (!isPreview && !mdPath) return response;
  const out = new Response(response.body, response);
  if (mdPath) {
    out.headers.set("cloudflare-cdn-cache-control", "no-store");
    appendVary(out.headers, "Accept");
  }
  if (isPreview) out.headers.set("x-robots-tag", "noindex, nofollow");
  return out;
}
