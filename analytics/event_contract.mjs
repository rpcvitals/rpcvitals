// First-party, cookie-free analytics contract shared by the /api/v1/collect beacon and tests. Zero dependencies.
// Every inbound event is allow-listed, normalized and PII-stripped here before it can reach storage: no IP, email,
// token, query string or user agent is ever persisted. Storage writes are parameterized D1 statements only (`?`).
// Source and UA classification use generic search / AI / community / social brands, never any benchmarked provider.

export const ALLOWED_EVENTS = new Set([
  "pageview", "filter_chain", "preset_change", "tier_switch", "verify_open", "verify_copy",
  "compare_pick", "compare_go", "provider_docs_click", "provider_pricing_click", "tco_interact",
  "api_link_click", "repo_click", "mcp_call", "agent_fetch",
]);

const SITE_HOST = "rpcvitals.com";
const MAX_PATH = 96;
const MAX_FIELD = 64;
const MAX_SCAN = 512; // inputs are cut to this before any regex runs, bounding per-event CPU

// Checked in order: AI hosts first so gemini.google.com / copilot.microsoft.com never fall into google / bing search.
// Values containing a dot are matched as hosts (exact or subdomain); bare values (utm_source=perplexity) as tokens.
const SOURCE_RULES = [
  ["ai_search", {
    hosts: ["chatgpt.com", "openai.com", "perplexity.ai", "claude.ai", "gemini.google.com", "bard.google.com",
      "you.com", "phind.com", "copilot.microsoft.com", "copilot.cloud.microsoft"],
    tokens: ["chatgpt", "openai", "perplexity", "claude", "gemini", "you", "phind", "copilot"] }],
  ["organic_search", {
    hosts: ["duckduckgo.com", "search.brave.com", "ecosia.org", "kagi.com"],
    brand: /(?:^|\.)(?:google|bing|baidu|yandex)\.[a-z]{2,3}(?:\.[a-z]{2})?$/,
    tokens: ["google", "bing", "duckduckgo", "ddg", "brave", "baidu", "yandex", "ecosia", "kagi"] }],
  ["developer_community", {
    hosts: ["github.com", "news.ycombinator.com", "reddit.com", "stackoverflow.com", "dev.to", "lobste.rs",
      "hashnode.com", "hashnode.dev"],
    tokens: ["github", "hackernews", "hn", "ycombinator", "reddit", "stackoverflow", "devto", "lobsters", "hashnode"] }],
  ["social", {
    hosts: ["x.com", "twitter.com", "t.co", "linkedin.com", "lnkd.in", "discord.com", "discord.gg", "discordapp.com",
      "t.me", "telegram.org", "telegram.me", "bsky.app"],
    brand: /(?:^|\.)(?:mastodon|mstdn)\.[a-z.]+$/,
    tokens: ["x", "twitter", "linkedin", "discord", "telegram", "tg", "bluesky", "bsky", "mastodon"] }],
];

// MCP clients first (explicit protocol marker), then AI fetchers before generic crawlers ("OAI-SearchBot" is AI).
const UA_MCP = /(?:^|[^a-z])mcp(?:[^a-z]|$)|modelcontextprotocol/i;
const UA_AI = new RegExp([
  "gptbot", "chatgpt-user", "oai-searchbot", "gpt-actions", "claudebot", "claude-user", "claude-searchbot", "claude-web",
  "anthropic-ai", "perplexitybot", "perplexity-user", "google-extended", "googleother", "ccbot", "bytespider",
  "applebot-extended", "cohere-ai", "exasearchbot", "meta-webindexer", "meta-externalagent", "meta-externalfetcher",
  "amazonbot", "diffbot", "youbot", "phindbot", "mistralai-user", "duckassistbot",
].join("|"), "i");
const UA_CRAWLER = /bot\b|crawl|spider|slurp|externalhit|headless/i;
const UA_MOBILE = /mobi|android|iphone|ipad|ipod/i;
const UA_DESKTOP = /windows nt|macintosh|mac os x|x11|linux|cros/i;
const UA_DEVICE = { bot_search: "bot", bot_ai: "bot", mcp_client: "agent", mobile: "mobile", desktop: "desktop", other: "other" };

// Anything that could identify a person or carry a credential is dropped (or the path segment redacted).
const PII_PATTERNS = [
  /@|%40/,                                                     // email address / URL userinfo
  /\b\d{1,3}(?:\.\d{1,3}){3}\b/,                               // IPv4
  /[0-9a-f]{0,4}:[0-9a-f]{0,4}:[0-9a-f]{0,4}/i,                // IPv6
  /(?:token|secret|passw(?:or)?d?|api[_-]?key|apikey|auth|bearer|session|jwt|signature|private[_-]?key|mnemonic)\s*[=:]/i,
  /eyj[a-z0-9_-]{8,}/i,                                        // JWT header
  /[A-Za-z0-9]{24,}/,                                          // opaque key / hash / address / API key path segment
  /(?:^|[^\da-z])\+?\d(?:[\s().-]?\d){7,}(?:$|[^\da-z])/i,     // phone numbers (8+ digits with optional separators)
];
const CONTROL = /[\u0000-\u001f\u007f]/g;
const HOST_RE = /^(?=.{1,64}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+(?:[a-z]{2,24}|xn--[a-z0-9-]{2,20})$/;
const SID_RE = /^(?=.*[a-z])[a-z0-9]{6,16}$/;
const COUNTRY_RE = /^[A-Z]{2}$/;

const hasPii = (s) => PII_PATTERNS.some((re) => re.test(s));
const str = (v) => (typeof v === "string" || typeof v === "number" ? String(v).slice(0, MAX_SCAN) : "");
const isSelf = (host) => host === SITE_HOST || host.endsWith(`.${SITE_HOST}`)
  || host === "rpcvitals.pages.dev" || host.endsWith(".rpcvitals.pages.dev");
// Lowercase tag/host form: scheme, www., port, path, query and hash removed ("https://www.X.com/a?b" -> "x.com").
const normTag = (v) => str(v).trim().toLowerCase().replace(/^[a-z][a-z0-9+.-]*:\/\//, "").replace(/^www\./, "")
  .split(/[/?#:]/)[0];

function sourceOf(value) {
  if (!value) return "";
  const isHost = value.includes(".");
  for (const [type, rule] of SOURCE_RULES) {
    if (isHost ? rule.hosts.some((d) => value === d || value.endsWith(`.${d}`)) || rule.brand?.test(value)
      : rule.tokens.includes(value)) return type;
  }
  return "";
}

// Explicit campaign tags (utm_source, then ref) win over the raw referrer host; same-site referrers count as direct.
export function classifyReferrer(refHost, utmSource, refParam) {
  const host = normTag(refHost);
  const self = isSelf(host);
  const utm = normTag(utmSource);
  const ref = normTag(refParam);
  for (const v of [utm, ref, self ? "" : host]) {
    const type = sourceOf(v);
    if (type) return type;
  }
  return (host && !self) || utm || ref ? "referral" : "direct";
}

export function classifyUa(ua) {
  const s = str(ua);
  if (!s.trim()) return "other";
  if (UA_MCP.test(s)) return "mcp_client";
  if (UA_AI.test(s)) return "bot_ai";
  if (UA_CRAWLER.test(s)) return "bot_search";
  if (UA_MOBILE.test(s)) return "mobile";
  if (UA_DESKTOP.test(s)) return "desktop";
  return "other";
}

const ROUTE_ALLOW = /^(\/|\/(status|methodology|real-workload|pricing|benchmarks|providers|chains|compare)\/?|\/(benchmarks|providers|chains|compare)\/[a-z0-9-]{1,64}\/?|\/paid\/compare\/[a-z0-9-]{1,64}\/?|\/mcp|\/llms(-full)?\.txt|\/\.well-known\/(mcp|agent)\.json|\/openapi\.json|\/api\/citable\.json|\/api\/stat\/[a-z0-9-]{1,64}\.json|\/api\/v1\/[a-z0-9._/-]{1,64})$/i;

// Site path only: must start with a single "/", query/hash dropped, unknown routes collapse to "/other" to cap cardinality.
function cleanPath(v) {
  if (typeof v !== "string") return null;
  const p = v.slice(0, MAX_SCAN).split(/[?#]/)[0].replace(/[\u0000- \u007f\\]/g, "");
  if (!p.startsWith("/") || p.startsWith("//")) return null;
  const scrubbed = p.split("/").map((seg) => (hasPii(seg) ? "_" : seg)).join("/").slice(0, MAX_PATH);
  return ROUTE_ALLOW.test(scrubbed) ? scrubbed : "/other";
}

// Lowercase registrable-looking hostname <= 64 chars (IPs, userinfo and same-site hosts rejected), "" otherwise.
function cleanHost(v) {
  let s = str(v).trim().toLowerCase();
  if (s.includes("://")) {
    try { s = new URL(s).hostname; } catch { return ""; }
  }
  s = s.split(/[/?#]/)[0].replace(/:\d+$/, "").replace(/\.$/, "").replace(/^www\./, "");
  return HOST_RE.test(s) && !isSelf(s) ? s : "";
}

function cleanTag(v) {
  const s = str(v).replace(CONTROL, "").trim().toLowerCase();
  if (!s || hasPii(s)) return "";
  return s.replace(/[^a-z0-9._-]+/g, "-").replace(/^-+|-+$/g, "").slice(0, 32);
}

// Free-form target (chain, preset, tier, outbound link): URLs collapse to host + path, query/hash/userinfo dropped.
function cleanTarget(v) {
  let s = str(v).replace(CONTROL, "").trim();
  if (/^https?:\/\//i.test(s)) {
    try { const u = new URL(s); s = u.hostname.replace(/^www\./, "") + u.pathname; } catch { return ""; }
  }
  s = s.split(/[?#]/)[0];
  if (!s || hasPii(s)) return "";
  return s.replace(/[^A-Za-z0-9._:/+-]+/g, "-").slice(0, MAX_FIELD);
}

function utcStamp(now) {
  const d = new Date(now ?? Date.now());
  return `${(Number.isNaN(d.getTime()) ? new Date() : d).toISOString().slice(0, 19)}Z`;
}

// Returns the normalized event, or null when it is not an allow-listed event with a valid site path.
// meta: { country, ua, now } from the edge (request.cf.country, user-agent header); clients cannot set them.
export function sanitizeEvent(raw, meta = {}) {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  if (typeof raw.event !== "string" || !ALLOWED_EVENTS.has(raw.event)) return null;
  const path = cleanPath(raw.path);
  if (path === null) return null;
  const sourceHost = cleanHost(raw.ref_host ?? raw.referrer);
  const utmSource = cleanTag(raw.utm_source);
  const ref = cleanTag(raw.ref);
  const campaign = [utmSource, cleanTag(raw.utm_medium), cleanTag(raw.utm_campaign), ref]
    .filter(Boolean).join("/").slice(0, MAX_FIELD);
  const ts = utcStamp(meta?.now);
  return {
    ts_utc: ts,
    day: ts.slice(0, 10),
    sid: typeof raw.sid === "string" && SID_RE.test(raw.sid) ? raw.sid : "",
    event: raw.event,
    path,
    source_type: classifyReferrer(sourceHost, utmSource, ref),
    source_host: sourceHost,
    campaign,
    target: cleanTarget(raw.target),
    country: typeof meta?.country === "string" && COUNTRY_RE.test(meta.country) ? meta.country : "XX",
    device: UA_DEVICE[classifyUa(meta?.ua)],
  };
}

const DIMS = "day, event, path, source_type, source_host, campaign, target, country, device";
export const ROLLUP_SQL = `INSERT INTO daily_rollup (${DIMS}, count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1) `
  + `ON CONFLICT (${DIMS}) DO UPDATE SET count = count + 1`;
export const FUNNEL_SQL = `INSERT INTO funnel_events (ts_utc, sid, ${DIMS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`;

// One D1 round trip: rollup UPSERT always; funnel detail only for non-crawlers (humans / agents) or mcp_call,
// so crawler floods can never blow up the detail table.
export async function recordAnalyticsEvent(db, ev) {
  if (!db || !ev || !ALLOWED_EVENTS.has(ev.event)) return null;
  const dims = [ev.day, ev.event, ev.path, ev.source_type, ev.source_host, ev.campaign, ev.target, ev.country, ev.device];
  const stmts = [db.prepare(ROLLUP_SQL).bind(...dims)];
  if (ev.device !== "bot" || ev.event === "mcp_call") stmts.push(db.prepare(FUNNEL_SQL).bind(ev.ts_utc, ev.sid, ...dims));
  return db.batch(stmts);
}
