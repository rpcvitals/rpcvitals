// Offline contract tests for first-party analytics: node --test tests/analytics_contract.test.mjs
import { test } from "node:test";
import assert from "node:assert/strict";
import {
  ALLOWED_EVENTS, classifyReferrer, classifyUa, sanitizeEvent, recordAnalyticsEvent, ROLLUP_SQL, FUNNEL_SQL,
} from "../analytics/event_contract.mjs";
import { onRequestPost, onRequestOptions } from "../functions/api/v1/collect.js";
import { onRequest as onMiddlewareRequest, markdownAssetForPath } from "../functions/_middleware.js";

const ORIGIN = "https://rpcvitals.com";
const NOW = Date.UTC(2026, 11, 19, 8, 30, 15);
const UA = {
  mac: "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
  iphone: "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) Mobile/15E148 Safari/604.1",
  googlebot: "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
};

function mockDb({ fail = false } = {}) {
  const prepared = [];
  const batches = [];
  return {
    prepared, batches,
    prepare(sql) {
      const st = { sql, args: null, bind(...args) { st.args = args; return st; } };
      prepared.push(st);
      return st;
    },
    async batch(stmts) {
      batches.push(stmts);
      if (fail) throw new Error("d1 down");
      return stmts.map(() => ({ success: true }));
    },
  };
}

async function post(body, { headers = {}, env = {}, country = "DE" } = {}) {
  const req = new Request(`${ORIGIN}/api/v1/collect`, {
    method: "POST", body: typeof body === "string" ? body : JSON.stringify(body),
    headers: { "content-type": "application/json", "user-agent": UA.mac, origin: ORIGIN, ...headers },
  });
  Object.defineProperty(req, "cf", { value: { country } });
  const pending = [];
  const res = await onRequestPost({ request: req, env, waitUntil: (p) => pending.push(p) });
  await Promise.all(pending);
  return res;
}

test("classifyReferrer covers every source family", () => {
  const cases = {
    organic_search: ["google.com", "www.google.co.uk", "google.com.br", "bing.com", "duckduckgo.com",
      "search.brave.com", "baidu.com", "yandex.ru", "ecosia.org", "kagi.com"],
    ai_search: ["chatgpt.com", "chat.openai.com", "perplexity.ai", "claude.ai", "gemini.google.com", "you.com",
      "phind.com", "copilot.microsoft.com"],
    developer_community: ["github.com", "news.ycombinator.com", "old.reddit.com", "stackoverflow.com", "dev.to",
      "lobste.rs", "hashnode.dev"],
    social: ["x.com", "twitter.com", "t.co", "linkedin.com", "discord.com", "t.me", "telegram.org", "bsky.app",
      "mastodon.social"],
    referral: ["example.org", "notgoogle.com", "box.com"],
  };
  for (const [type, hosts] of Object.entries(cases)) {
    for (const h of hosts) assert.equal(classifyReferrer(h, "", ""), type, h);
  }
  assert.equal(classifyReferrer("", "chatgpt.com", ""), "ai_search");
  assert.equal(classifyReferrer("google.com", "perplexity", ""), "ai_search", "utm tag beats referrer host");
  assert.equal(classifyReferrer("", "", "hn"), "developer_community");
  assert.equal(classifyReferrer("", "newsletter", ""), "referral");
  assert.equal(classifyReferrer("", "", ""), "direct");
  assert.equal(classifyReferrer("www.rpcvitals.com", "", ""), "direct");
});

test("classifyUa separates crawlers, AI bots, MCP clients and humans", () => {
  assert.equal(classifyUa(UA.googlebot), "bot_search");
  assert.equal(classifyUa("Mozilla/5.0 (compatible; bingbot/2.0)"), "bot_search");
  for (const ua of ["GPTBot/1.2", "ClaudeBot/1.0", "PerplexityBot/1.0", "OAI-SearchBot/1.0", "Claude-User/1.0",
    "ExaSearchBot/1.0", "Meta-WebIndexer/1.0", "gpt-actions/1.0"]) {
    assert.equal(classifyUa(`Mozilla/5.0 (compatible; ${ua})`), "bot_ai", ua);
  }
  assert.equal(classifyUa("rpcvitals-mcp/0.1.0"), "mcp_client");
  assert.equal(classifyUa("mcp-remote/0.1 node"), "mcp_client");
  assert.equal(classifyUa(UA.iphone), "mobile");
  assert.equal(classifyUa("Mozilla/5.0 (Linux; Android 15; Pixel 9) Mobile Safari/537.36"), "mobile");
  assert.equal(classifyUa(UA.mac), "desktop");
  for (const ua of ["", null, "curl/8.7.1"]) assert.equal(classifyUa(ua), "other");
});

test("sanitizeEvent normalizes, truncates and strips PII / secrets", () => {
  const meta = { country: "DE", ua: UA.mac, now: NOW };
  assert.equal(ALLOWED_EVENTS.size, 15);
  assert.equal(sanitizeEvent({ event: "agent_fetch", path: "/.well-known/mcp.json", target: "discovery_manifest" }, meta)?.path, "/.well-known/mcp.json");
  assert.equal(sanitizeEvent({ event: "agent_fetch", path: "/pricing/", target: "markdown_negotiation" }, meta)?.path, "/pricing/");
  assert.equal(sanitizeEvent({ event: "agent_fetch", path: "/openapi.json", target: "discovery_manifest" }, meta)?.path, "/openapi.json");
  assert.equal(sanitizeEvent({ event: "agent_fetch", path: "/benchmarks/rpc-cost/", target: "markdown_negotiation" }, meta)?.path, "/benchmarks/rpc-cost/");
  assert.equal(sanitizeEvent({ event: "agent_fetch", path: "/api/citable.json", target: "discovery_manifest" }, meta)?.path, "/api/citable.json");
  assert.equal(sanitizeEvent({ event: "agent_fetch", path: "/api/stat/rpc-standard-mix-cost.json", target: "discovery_manifest" }, meta)?.path, "/api/stat/rpc-standard-mix-cost.json");
  for (const bad of [null, "pageview", [], { event: "drop_table", path: "/" }, { event: "pageview" },
    { event: "pageview", path: "https://evil.example/" }, { event: "pageview", path: "//evil.example/x" }]) {
    assert.equal(sanitizeEvent(bad, meta), null);
  }
  const fakeAlice = "alice" + "@" + "example.com";
  const fakeBob = "bob" + "@" + "example.com";
  const ev = sanitizeEvent({
    event: "provider_docs_click", path: `/chains/eth/?q=${fakeAlice}#top`, sid: "abc123xyz",
    ref_host: "https://www.Google.com/search?q=rpc", utm_source: "ChatGPT.com", utm_medium: "referral",
    utm_campaign: "launch", target: "https://docs.example.net/rpc/quickstart?apikey=zzz#auth",
  }, meta);
  assert.deepEqual(ev, {
    ts_utc: "2026-12-19T08:30:15Z", day: "2026-12-19", sid: "abc123xyz", event: "provider_docs_click",
    path: "/chains/eth/", source_type: "ai_search", source_host: "google.com",
    campaign: "chatgpt.com/referral/launch", target: "docs.example.net/rpc/quickstart", country: "DE", device: "desktop",
  });
  const dirty = sanitizeEvent({
    event: "pageview", path: `/u/${fakeAlice}/203.0.113.7/0123456789abcdef0123456789abcdef/${"a-".repeat(100)}`,
    ref_host: "203.0.113.7", utm_source: "token=hunter2", utm_campaign: "x-".repeat(50), ref: fakeBob,
    target: "0123456789abcdef0123456789abcdef", sid: "NOT-VALID!",
  }, { country: "T1", ua: "" });
  assert.equal(dirty.path, "/other");
  assert.equal(dirty.source_host, "");
  assert.equal(dirty.campaign, "x-".repeat(16));
  assert.equal(dirty.target, "");
  assert.equal(dirty.sid, "");
  assert.equal(dirty.country, "XX");
  assert.equal(dirty.device, "other");
  const blob = JSON.stringify(dirty);
  for (const leak of ["@", "alice", "bob", "203.0.113", "hunter2", "0123456789abcdef"]) assert.ok(!blob.includes(leak), leak);
  assert.equal(sanitizeEvent({ event: "pageview", path: "/", ref_host: "www.rpcvitals.com" }, meta).source_type, "direct");
  assert.equal(sanitizeEvent({ event: "pageview", path: "/", ref_host: "rpcvitals.pages.dev" }, meta).source_type, "direct");
  assert.equal(sanitizeEvent({ event: "pageview", path: "/", ref_host: `${"a".repeat(70)}.com` }, meta).source_host, "");
  assert.equal(sanitizeEvent({ event: "pageview", path: "/" }, { country: "de" }).country, "XX");
  assert.equal(sanitizeEvent({ event: "mcp_call", path: "/mcp" }, { ua: "rpcvitals-mcp/0.1.0" }).device, "agent");
  assert.equal(sanitizeEvent({ event: "pageview", path: "/", sid: "13800138000", target: "+1-415-555-0199" }).sid, "");
  assert.equal(sanitizeEvent({ event: "pageview", path: "/", target: "+1-415-555-0199" }).target, "");
  assert.equal(sanitizeEvent({ event: "pageview", path: "/" }, { ua: UA.googlebot }).device, "bot");
});

test("recordAnalyticsEvent binds every value; SQL never contains user input", async () => {
  const meta = { country: "US", ua: UA.iphone, now: NOW };
  const evil = sanitizeEvent({ event: "pageview", path: "/x');DROP-TABLE-daily_rollup;--", sid: "sess01" }, meta);
  const db = mockDb();
  await recordAnalyticsEvent(db, evil);
  await recordAnalyticsEvent(db, sanitizeEvent({ event: "verify_copy", path: "/", target: "eth" }, meta));
  assert.equal(db.batches.length, 2);
  assert.deepEqual(db.batches.map((b) => b.length), [2, 2]);
  assert.deepEqual([...new Set(db.prepared.map((s) => s.sql))].sort(), [FUNNEL_SQL, ROLLUP_SQL].sort());
  assert.match(ROLLUP_SQL, /ON CONFLICT \(.+\) DO UPDATE SET count = count \+ 1$/);
  for (const st of db.prepared) {
    assert.equal(st.args.length, (st.sql.match(/\?/g) || []).length);
    assert.ok(!st.sql.includes("DROP") && !st.sql.includes("sess01"));
  }
  assert.deepEqual(db.prepared[0].args, ["2026-12-19", "pageview", "/other", "direct", "", "",
    "", "US", "mobile"]);
  assert.equal(db.prepared[1].args[1], "sess01");
  const botDb = mockDb();
  await recordAnalyticsEvent(botDb, sanitizeEvent({ event: "pageview", path: "/" }, { ua: UA.googlebot }));
  await recordAnalyticsEvent(botDb, sanitizeEvent({ event: "mcp_call", path: "/mcp" }, { ua: UA.googlebot }));
  assert.deepEqual(botDb.batches.map((b) => b.length), [1, 2], "crawler pageviews never reach funnel_events");
  assert.equal(await recordAnalyticsEvent(botDb, null), null);
});

test("onRequestPost status contract: 204 / 400 / 403 / 413 and D1 degradation", async () => {
  const ok = { event: "pageview", path: "/", sid: "abcdef12" };
  const db = mockDb();
  const res = await post(ok, { env: { ANALYTICS_DB: db }, headers: { origin: ORIGIN } });
  assert.equal(res.status, 204);
  assert.equal(res.headers.get("cache-control"), "no-store");
  assert.equal(res.headers.get("x-content-type-options"), "nosniff");
  assert.equal(await res.text(), "");
  assert.equal(db.batches.length, 1);
  assert.equal(db.prepared[0].args.at(-2), "DE");
  assert.equal((await post(ok, { headers: { "content-type": "text/plain;charset=UTF-8" } })).status, 204);
  assert.equal((await post({ event: "nope", path: "/" })).status, 400);
  assert.equal((await post("{not json")).status, 400);
  assert.equal((await post(ok, { headers: { "content-type": "text/html" } })).status, 415);
  assert.equal((await post(ok, { headers: { origin: "https://evil.example" } })).status, 403);
  assert.equal((await post(ok, { headers: { "sec-fetch-site": "cross-site" } })).status, 403);
  assert.equal((await post(ok, { headers: { "content-length": "5000" } })).status, 413);
  assert.equal((await post({ ...ok, target: "a".repeat(5000) })).status, 413, "streamed body cap");
  assert.equal((await post(ok, { env: {} })).status, 204, "no D1 binding");
  const prevDb = mockDb();
  const prevRes = await onRequestPost({
    request: new Request("https://abc123.rpcvitals.pages.dev/api/v1/collect", {
      method: "POST", headers: { "content-type": "application/json", origin: "https://abc123.rpcvitals.pages.dev" },
      body: JSON.stringify(ok),
    }),
    env: { ANALYTICS_DB: prevDb },
    waitUntil: (p) => p,
  });
  assert.equal(prevRes.status, 204);
  assert.equal(prevDb.batches.length, 0, "*.pages.dev preview traffic never writes to prod D1");
  assert.equal((await onRequestPost({ request: new Request(`${ORIGIN}/api/v1/collect`, {
    method: "POST", body: JSON.stringify(ok) }) })).status, 403, "bare script without same-origin proof rejected");
  assert.equal((await onRequestPost({ request: new Request(`${ORIGIN}/api/v1/collect`, {
    method: "POST", headers: { "sec-fetch-site": "same-origin" }, body: JSON.stringify(ok) }) })).status, 204, "no env / waitUntil");
  const down = mockDb({ fail: true });
  assert.equal((await post(ok, { env: { ANALYTICS_DB: down } })).status, 204, "D1 failure stays invisible");
  assert.equal(down.batches.length, 1);
  const opt = onRequestOptions();
  assert.equal(opt.status, 204);
  assert.equal(opt.headers.get("allow"), "POST, OPTIONS");
});

test("middleware: paid markdown routes, Vary append, and ASSETS.fetch exception fallback", async () => {
  assert.equal(markdownAssetForPath("/paid"), "/api/v1/paid/leaderboard.md");
  assert.equal(markdownAssetForPath("/paid/"), "/api/v1/paid/leaderboard.md");
  assert.equal(markdownAssetForPath("/paid/compare/alchemy-vs-infura/"), "/api/v1/paid/compare/alchemy-vs-infura.md");

  // 1) Existing Vary: Origin must be preserved and merged into "Origin, Accept".
  const reqHtml = new Request(`${ORIGIN}/paid/compare/alchemy-vs-infura/`, { method: "GET" });
  const resHtml = await onMiddlewareRequest({
    request: reqHtml,
    env: {},
    next: async () => new Response("<html>ok</html>", { headers: { "content-type": "text/html", vary: "Origin" } }),
  });
  assert.equal(resHtml.headers.get("vary"), "Origin, Accept");
  assert.equal(resHtml.headers.get("cloudflare-cdn-cache-control"), "no-store");

  // 2) ASSETS.fetch throwing must gracefully fall back to context.next() HTML instead of 500.
  const reqMd = new Request(`${ORIGIN}/paid/`, {
    method: "GET",
    headers: { accept: "text/markdown" },
  });
  const resFallback = await onMiddlewareRequest({
    request: reqMd,
    env: {
      ASSETS: {
        fetch: async () => {
          throw new Error("assets binding transient error");
        },
      },
    },
    next: async () => new Response("<html>paid</html>", { headers: { "content-type": "text/html", vary: "Origin" } }),
  });
  assert.equal(resFallback.status, 200);
  assert.equal(await resFallback.text(), "<html>paid</html>");
  assert.equal(resFallback.headers.get("vary"), "Origin, Accept");

  // 3) ASSETS.fetch succeeding serves text/markdown and appends Accept without clobbering Vary: Origin.
  const resMd = await onMiddlewareRequest({
    request: reqMd,
    env: {
      ASSETS: {
        fetch: async () => new Response("# Paid\n", { status: 200, headers: { vary: "Origin" } }),
      },
    },
    next: async () => new Response("<html>should-not-run</html>"),
  });
  assert.equal(resMd.status, 200);
  assert.equal(resMd.headers.get("content-type"), "text/markdown; charset=utf-8");
  assert.equal(resMd.headers.get("x-markdown-source"), "/api/v1/paid/leaderboard.md");
  assert.equal(resMd.headers.get("vary"), "Origin, Accept");
});
