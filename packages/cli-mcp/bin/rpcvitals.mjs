#!/usr/bin/env node
// rpcvitals: zero-dependency, read-only CLI for the independent RPCVitals public benchmark API.
// Also exports the shared read-only data layer consumed by bin/rpcvitals-mcp.mjs and the Hosted /mcp Pages Function.
// No top-level node: imports or process access, so the data layer also loads in Cloudflare Workers.

import { buildPricingResult, buildRecommendationResult, compareCommercialPair, computeScenarioBill } from "./rpcvitals-pricing.mjs";
export { computeScenarioBill };

export const VERSION = "0.1.0";
export const DEFAULT_BASE_URL = "https://rpcvitals.com";
const TIMEOUT_MS = 15000;
const MAX_LIMIT = 1000;
export const MAX_RESPONSE_BYTES = 8 * 1024 * 1024;
const CMP_METRICS = ["global_hub_avg_ms", "global_hub_p50_ms", "best_hub_ms", "worst_hub_ms",
  "eu_post_blocknum_ms", "apac_post_blocknum_ms", "apac_post_balance_ms"];

export class HttpError extends Error {
  constructor(status, url) { super(`HTTP ${status} for ${url}`); Object.assign(this, { status, url }); }
}

const norm = (s) => String(s ?? "").toLowerCase().replace(/[^a-z0-9]+/g, "");
// Same rule as the site (site/render_ai.py slugify_provider): NFKD, ASCII-only, non-alnum runs -> "-".
const slugify = (s) => String(s ?? "").normalize("NFKD").replace(/[^\x00-\x7f]/g, "").toLowerCase()
  .replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const withUrl = (apiUrl, doc, key) => (isObj(doc) ? { api_url: apiUrl, ...doc } : { api_url: apiUrl, [key]: doc });
// Terminal-injection guard: C0/C1 controls (incl. ESC, CSI, OSC, CR/LF), zero-width and bidi overrides.
const UNSAFE_TEXT = /[\u0000-\u001f\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069]/g;
export const clean = (s) => String(s).replace(UNSAFE_TEXT, "?");
// JSON.stringify escapes C0 only; escape DEL/C1/bidi too so --json output is inert in any terminal.
export const jsonSafe = (s) => s.replace(/[\u007f-\u009f\u200b-\u200f\u202a-\u202e\u2066-\u2069]/g,
  (c) => `\\u${c.charCodeAt(0).toString(16).padStart(4, "0")}`);

export function resolveBaseUrl(explicit) {
  const raw = String(explicit || globalThis.process?.env?.RPCVITALS_BASE_URL || DEFAULT_BASE_URL).trim();
  const u = URL.canParse(raw) ? new URL(raw) : null;
  if (!u) throw new Error("invalid base URL (expected http(s)://host[/prefix])");
  if (u.protocol !== "https:" && u.protocol !== "http:") throw new Error("base URL must use http or https");
  if (u.username || u.password) throw new Error("base URL must not embed credentials");
  return `${u.origin}${u.pathname}`.replace(/\/+$/, "");
}

async function request(base, path) {
  const url = `${base}${path}`;
  const headers = { accept: "application/json, application/x-ndjson, text/plain", "user-agent": `rpcvitals-cli/${VERSION}` };
  // redirect: "error" -> never silently follow a downgrade to http or a hop to another host.
  const res = await fetch(url, { headers, redirect: "error", signal: AbortSignal.timeout(TIMEOUT_MS) }).catch((err) => {
    const why = /redirect/i.test(String(err?.cause?.message || "")) ? "redirect refused" : err?.cause?.code || err?.name || "unknown";
    throw new Error(`network error fetching ${url}: ${why}`);
  });
  if (!res.ok) { await res.body?.cancel().catch(() => {}); throw new HttpError(res.status, url); }
  const tooLarge = () => new Error(`response from ${url} exceeds ${MAX_RESPONSE_BYTES} bytes`);
  if (Number(res.headers.get("content-length")) > MAX_RESPONSE_BYTES) { await res.body?.cancel().catch(() => {}); throw tooLarge(); }
  if (!res.body) return "";
  const reader = res.body.getReader();
  const chunks = [];
  let total = 0;
  for (;;) {
    let step;
    try { step = await reader.read(); } catch (err) { throw new Error(`network error reading ${url}: ${err?.cause?.code || err?.name || "unknown"}`); }
    if (step.done) break;
    total += step.value.byteLength;
    if (total > MAX_RESPONSE_BYTES) { await reader.cancel().catch(() => {}); throw tooLarge(); }
    chunks.push(step.value);
  }
  return Buffer.concat(chunks, total).toString("utf8");
}

// A source is { base, text(path) }: `base` only labels api_url fields, `text` fetches one artifact (404 -> HttpError).
export const httpSource = (baseUrl) => {
  const base = resolveBaseUrl(baseUrl);
  return { base, text: (path) => request(base, path) };
};
const sourceOf = ({ baseUrl, source }) => source ?? httpSource(baseUrl);

async function fetchJson(src, path) {
  const text = await src.text(path);
  try { return JSON.parse(text); } catch { throw new Error(`invalid JSON from ${src.base}${path}`); }
}

function clampLimit(v, def = 10) {
  const n = v === undefined || v === null || v === "" ? def : Number(v);
  if (!Number.isInteger(n) || n < 1) throw new Error(`limit must be a positive integer (got ${v})`);
  return Math.min(n, MAX_LIMIT);
}

async function loadBoard(src, tier = "public") {
  if (tier !== "public" && tier !== "paid") throw new Error(`tier must be "public" or "paid" (got ${tier})`);
  const path = tier === "paid" ? "/api/v1/paid/leaderboard.json" : "/api/v1/leaderboard.json";
  let doc;
  try { doc = await fetchJson(src, path); } catch (err) {
    if (tier === "paid" && err instanceof HttpError && err.status === 404) {
      throw new Error(`paid-tier leaderboard is not published yet (${err.url} -> HTTP 404); ` +
        "Paid and Public tiers are never mixed, use --tier public for the public board");
    }
    throw err;
  }
  if (!isObj(doc) || !Array.isArray(doc.providers)) throw new Error(`unexpected leaderboard schema at ${src.base}${path}`);
  return { doc, apiUrl: `${src.base}${path}` };
}

const hubsOf = (doc) => (doc.methodology?.hubs?.length ? doc.methodology.hubs : Object.keys(doc.providers[0]?.hubs_ms || {}));

function findProvider(doc, name) {
  const key = norm(name);
  const row = key && doc.providers.find((r) => norm(r.provider) === key || norm(r.slug) === key);
  if (!row) throw new Error(`provider "${name}" not found; available: ${doc.providers.map((r) => r.provider).join(", ")}`);
  return row;
}

const scoreOf = (r) => num(r.overall_score) ?? num(r.score_6d);
const dimsOf = (r) => (isObj(r.dimension_scores) ? r.dimension_scores : isObj(r.scores) ? r.scores : {});
const provisionalOf = (r) => (typeof r.provisional === "boolean" ? r.provisional : r.rank === null || r.rank === undefined);
const rankStatusOf = (r) => r.rank_status ?? (provisionalOf(r) ? "provisional" : "ranked");
// Site order: ranked rows by rank (= overall_score desc, competition ranks), then provisional rows by overall_score.
const byScore = (a, b) => (a.rank ?? Infinity) - (b.rank ?? Infinity) || (scoreOf(b) ?? -Infinity) - (scoreOf(a) ?? -Infinity);

export async function getLeaderboard({ baseUrl, source, region, tier = "public", limit } = {}) {
  const [src, n] = [sourceOf({ baseUrl, source }), clampLimit(limit)];
  const { doc, apiUrl } = await loadBoard(src, tier || "public");
  const hubs = hubsOf(doc);
  const city = region ? hubs.find((h) => norm(h) === norm(region)) : null;
  if (region && !city) throw new Error(`region "${region}" not found; available hubs: ${hubs.join(", ")}`);
  const rows = doc.providers.map((r) => ({ ...r, region_ms: city ? num(r.hubs_ms?.[city]) : undefined }));
  rows.sort(city ? (a, b) => (a.region_ms ?? Infinity) - (b.region_ms ?? Infinity) || byScore(a, b) : byScore);
  return {
    api_url: apiUrl, tier: doc.tier ?? tier, generated_at_utc: doc.generated_at_utc ?? null,
    snapshot_timestamp_utc: doc.snapshot_timestamp_utc ?? null, region: city,
    sorted_by: city ? `region:${city}` : "overall_score",
    sort_description: city ? `hubs_ms.${city} ascending (ties: overall_score rank)`
      : "overall_score descending (competition rank; provisional rows last)",
    hubs, total_providers: rows.length,
    providers: rows.slice(0, n).map((r, i) => ({
      position: i + 1, global_rank: r.rank ?? null, provider: r.provider, rank_status: rankStatusOf(r),
      provisional: provisionalOf(r), overall_score: scoreOf(r), dimension_scores: dimsOf(r),
      coverage: r.coverage ?? num(r.dimension_coverage_pct),
      freshness: r.freshness ?? { total_data_freshness_ms: num(r.total_data_freshness_ms) },
      reliability: r.reliability ?? { reliability_pct: num(r.reliability_pct) },
      ...(city ? { region: city, region_ms: r.region_ms } : {}),
      global_hub_avg_ms: r.global_hub_avg_ms ?? null, global_hub_p50_ms: r.global_hub_p50_ms ?? null,
      best_hub_ms: r.best_hub_ms ?? null, worst_hub_ms: r.worst_hub_ms ?? null, hubs_ms: r.hubs_ms ?? {},
    })),
  };
}

function versus(x, y, higherBetter, na, nb) {
  const [p, q] = [num(x), num(y)];
  const delta = p !== null && q !== null ? Math.round((p - q) * 100) / 100 : null;
  const winner = delta === null ? null : delta === 0 ? "tie" : (delta > 0) === higherBetter ? na : nb;
  return { a: x ?? null, b: y ?? null, delta_a_minus_b: delta, winner };
}

// One canonical shape for both modes: a published compare page only adds provenance (`comparison`, `source`).
function assembleCompare(doc, ra, rb) {
  const [na, nb] = [ra.provider, rb.provider];
  const metrics = Object.fromEntries(CMP_METRICS.map((k) => [k, versus(ra[k], rb[k], false, na, nb)]));
  const hubs = hubsOf(doc);
  const hubsMs = Object.fromEntries(hubs.map((c) => [c, versus(ra.hubs_ms?.[c], rb.hubs_ms?.[c], false, na, nb)]));
  const wins = { provider_a: 0, provider_b: 0, tie: 0 };
  for (const h of Object.values(hubsMs)) if (h.winner) wins[h.winner === "tie" ? "tie" : h.winner === na ? "provider_a" : "provider_b"] += 1;
  const [da, db] = [dimsOf(ra), dimsOf(rb)];
  const dims = [...new Set([...Object.keys(da), ...Object.keys(db)])];
  const overall = versus(scoreOf(ra), scoreOf(rb), true, na, nb);
  const role = (r, x) => ({ role: x, provider: r.provider, slug: slugify(r.slug || r.provider), rank: r.rank ?? null,
    rank_status: rankStatusOf(r), provisional: provisionalOf(r) });
  return {
    schema_version: 1, tier: doc.tier ?? "public", generated_at_utc: doc.generated_at_utc ?? null,
    snapshot_timestamp_utc: doc.snapshot_timestamp_utc ?? null, providers: [role(ra, "a"), role(rb, "b")],
    metrics, hubs_ms: hubsMs, hub_wins: wins, lower_global_avg_latency: metrics.global_hub_avg_ms.winner,
    hub_comparison: { hubs, winner: wins.provider_a === wins.provider_b ? (hubs.length ? "tie" : null)
      : wins.provider_a > wins.provider_b ? na : nb },
    score_comparison: {
      overall_score: overall, winner: overall.winner,
      dimension_scores: Object.fromEntries(dims.map((k) => [k, versus(da[k], db[k], true, na, nb)])),
      coverage: versus(ra.coverage ?? ra.dimension_coverage_pct, rb.coverage ?? rb.dimension_coverage_pct, true, na, nb),
    },
  };
}

export async function compareProviders({ baseUrl, source, providerA, providerB } = {}) {
  const src = sourceOf({ baseUrl, source });
  if (!slugify(providerA) || !slugify(providerB)) throw new Error("two provider names are required");
  if (slugify(providerA) === slugify(providerB)) throw new Error("provider_a and provider_b must differ");
  const { doc, apiUrl: boardUrl } = await loadBoard(src, "public");
  let rx, ry;
  try { [rx, ry] = [findProvider(doc, providerA), findProvider(doc, providerB)]; } catch {
    return compareCommercialPair({ src, fetchJson, HttpError, doc, boardUrl, providerA, providerB });
  }
  if (rx === ry) throw new Error(`"${providerA}" and "${providerB}" resolve to the same provider`);
  // Site rule (render_ai.compare_slug): slugs sorted alphabetically -> one URL and one a/b order per pair.
  const [ra, rb] = slugify(rx.slug || rx.provider) <= slugify(ry.slug || ry.provider) ? [rx, ry] : [ry, rx];
  const slug = `${slugify(ra.slug || ra.provider)}-vs-${slugify(rb.slug || rb.provider)}`;
  const path = `/api/v1/compare/${slug}.json`;
  let published = null;
  let reason = null;
  try { published = await fetchJson(src, path); } catch (err) {
    if (!(err instanceof HttpError && err.status === 404)) throw err;
    reason = `no published comparison (${err.url} -> HTTP 404); assembled from the public leaderboard`;
  }
  return {
    ...assembleCompare(doc, ra, rb),
    mode: published ? "published" : "assembled-from-leaderboard", api_url: published ? `${src.base}${path}` : boardUrl,
    pair: { slug, a: ra.provider, b: rb.provider, requested: [providerA, providerB], html_url: `/compare/${slug}/` },
    comparison: published,
    source: { compare_url: `${src.base}${path}`, leaderboard_url: boardUrl, fallback_reason: reason },
  };
}

// ---------- workloads: chain-aware filtering over the real dict-shaped multichain_matrix ----------
const CHAIN_SEP = /[|:/@,]+/;
const keyChain = (k, known) => (known.has(norm(k)) ? norm(k) : String(k).split(CHAIN_SEP).map(norm).find((p) => known.has(p)));

export function workloadChains(doc) {
  const found = new Map(); // norm -> display name, first-seen order
  const add = (c) => { if (typeof c === "string" && norm(c) && !found.has(norm(c))) found.set(norm(c), c); };
  const m = isObj(doc) ? doc.multichain_matrix : null;
  if (isObj(m)) {
    if (Array.isArray(m.chains)) m.chains.forEach((c) => add(isObj(c) ? c.chain ?? c.name ?? c.id : c));
    else if (isObj(m.chains)) Object.keys(m.chains).forEach(add);
    else if (isObj(m.providers)) Object.values(m.providers).forEach((p) => isObj(p) && Object.keys(isObj(p.chains) ? p.chains : p).forEach(add));
    else if (isObj(m.cells)) Object.keys(m.cells).forEach((k) => add(String(k).split(CHAIN_SEP).pop()));
    else for (const [k, v] of Object.entries(m)) if (isObj(v)) add(k);
  }
  const walk = (v) => {
    if (Array.isArray(v)) v.forEach(walk);
    else if (isObj(v)) { if (typeof v.chain === "string") add(v.chain); Object.values(v).forEach(walk); }
  };
  walk(doc);
  return found;
}

function keepChains(v, allowed, known) {
  if (Array.isArray(v)) {
    if (v.length && v.every((x) => typeof x === "string" && known.has(norm(x)))) return v.filter((x) => allowed.has(norm(x)));
    return v.filter((x) => !(isObj(x) && typeof x.chain === "string") || allowed.has(norm(x.chain))).map((x) => keepChains(x, allowed, known));
  }
  if (!isObj(v)) return v;
  const entries = Object.entries(v);
  const chainKeyed = entries.filter(([k]) => keyChain(k, known)).length;
  const keyed = chainKeyed >= 2 || (chainKeyed === 1 && entries.length === 1);
  const out = {};
  for (const [k, x] of entries) {
    const kc = keyed ? keyChain(k, known) : undefined;
    if (kc && !allowed.has(kc)) continue;
    if (isObj(x) && typeof x.chain === "string" && known.has(norm(x.chain)) && !allowed.has(norm(x.chain))) continue;
    out[k] = keepChains(x, allowed, known);
  }
  return out;
}

// Restricts a workloads document to `chains` (names or slugs); `selected_chains` lists what was kept.
export function restrictWorkloads(doc, chains) {
  const known = workloadChains(doc);
  const allowed = new Set(chains.map(norm));
  for (const c of chains) {
    if (!known.has(norm(c))) throw new Error(`chain "${c}" not found; available: ${[...known.values()].join(", ") || "(none)"}`);
  }
  return { ...keepChains(doc, allowed, known), selected_chains: [...known].filter(([k]) => allowed.has(k)).map(([, d]) => d) };
}

export async function getWorkloads({ baseUrl, source, chain } = {}) {
  const src = sourceOf({ baseUrl, source });
  const doc = await fetchJson(src, "/api/v1/workloads.json");
  if (!isObj(doc)) return withUrl(`${src.base}/api/v1/workloads.json`, doc, "workloads");
  const all = [...workloadChains(doc).values()];
  const view = chain ? restrictWorkloads(doc, [chain]) : { ...doc, selected_chains: all };
  return { api_url: `${src.base}/api/v1/workloads.json`, chain_filter: chain ? view.selected_chains[0] : null, available_chains: all, ...view };
}

export async function getProbes({ baseUrl, source } = {}) {
  const src = sourceOf({ baseUrl, source });
  return withUrl(`${src.base}/api/v1/probes.json`, await fetchJson(src, "/api/v1/probes.json"), "probes");
}

export async function getVerify({ baseUrl, provider } = {}) {
  const { doc, apiUrl } = await loadBoard(httpSource(baseUrl), "public");
  const r = findProvider(doc, provider);
  const note = r.verify_curl ? "Run locally to reproduce a real JSON-RPC POST; check the body has \"result\" and no \"error\"."
    : "No keyless public endpoint is published for this provider in this tier.";
  return { api_url: apiUrl, provider: r.provider, tier: r.tier ?? doc.tier ?? "public", rank: r.rank ?? null, verify_curl: r.verify_curl || null, note };
}

const SECRET_KEYS = /^(api[_-]?key|apikey|token|access[_-]?token|secret|password|authorization)$/i;
function redact(v) {
  if (typeof v === "string") return v.replace(/([?&](?:api[_-]?key|apikey|key|token|access[_-]?token|auth)=)[^&\s'"]+/gi, "$1***")
    .replace(/(bearer\s+)[A-Za-z0-9._~+/-]+=*/gi, "$1***");
  if (Array.isArray(v)) return v.map(redact);
  if (isObj(v)) return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, SECRET_KEYS.test(k) ? "***" : redact(x)]));
  return v;
}

export async function getEvidence({ baseUrl, source, limit } = {}) {
  const [src, n] = [sourceOf({ baseUrl, source }), clampLimit(limit)];
  const path = "/api/v1/evidence/latest.jsonl";
  const records = [];
  let invalid = 0;
  for (const line of (await src.text(path)).split("\n")) {
    if (!line.trim()) continue;
    try { records.push(redact(JSON.parse(line))); } catch { invalid += 1; }
  }
  return { api_url: `${src.base}${path}`, total_records: records.length, skipped_invalid_lines: invalid, records: records.slice(-n) };
}

export async function getPricing({ baseUrl, source, profile, monthlyRequestsM, paidOnly = false, method, group, limit } = {}) {
  const [src, n, path] = [sourceOf({ baseUrl, source }), clampLimit(limit, 20), "/api/v1/pricing.json"];
  return buildPricingResult(await fetchJson(src, path), `${src.base}${path}`, { profile, monthlyRequestsM, paidOnly, method, group, limit: n });
}
export async function recommendProvider({ baseUrl, source, chain, region, profile, monthlyRequestsM, priority = "balanced", requirePaidSla = false, limit = 5 } = {}) {
  const [src, n] = [sourceOf({ baseUrl, source }), clampLimit(limit, 5)];
  const [{ doc: lb, apiUrl: boardUrl }, pricingDoc, wlDoc] = await Promise.all([loadBoard(src, "public"), fetchJson(src, "/api/v1/pricing.json").catch(() => null), fetchJson(src, "/api/v1/workloads.json").catch(() => null)]);
  return buildRecommendationResult({ base: src.base, boardUrl, lb, pricingDoc, wlDoc, hubs: hubsOf(lb), chainsMap: workloadChains(wlDoc || {}), chain, region, profile, monthlyRequestsM, priority, requirePaidSla, limit: n });
}

// ---------- text rendering ----------
// Every remote-derived value goes through fmt()/clean() (single line, no control/bidi chars).
const fmt = (v) => clean(v === null || v === undefined ? "-" : typeof v === "object" ? JSON.stringify(v) : String(v));
const json = (v, indent) => jsonSafe(JSON.stringify(v, null, indent));
function table(rows, cols, labels = cols) {
  const head = labels.map(fmt);
  const cells = rows.map((r) => cols.map((c) => fmt(r[c])));
  const w = head.map((h, i) => cells.reduce((m, x) => Math.max(m, x[i].length), h.length));
  return [head, ...cells].map((l) => l.map((v, i) => v.padEnd(w[i])).join("  ").trimEnd()).join("\n");
}
function renderDoc(doc) {
  if (!isObj(doc)) return json(doc, 2);
  const out = [];
  for (const [k, v] of Object.entries(doc)) {
    if (Array.isArray(v) && v.length && v.every(isObj)) {
      const cols = [...new Set(v.flatMap((x) => Object.keys(x).filter((c) => !isObj(x[c]) && !Array.isArray(x[c]))))];
      out.push(`\n[${fmt(k)}]`, table(v, cols.slice(0, 10)));
    } else out.push(`${fmt(k)}: ${fmt(v)}`);
  }
  return out.join("\n");
}
// Objects collapse to one cell: a lone value prints bare, several print as k=v pairs.
const compact = (v) => {
  if (!isObj(v)) return v;
  const kv = Object.entries(v).filter(([, x]) => x !== null && x !== undefined);
  return kv.length === 1 && Object.keys(v).length === 1 ? kv[0][1] : kv.map(([k, x]) => `${k}=${fmt(x)}`).join(" ") || null;
};
function renderTop(r) {
  const head = `RPCVitals leaderboard | tier=${fmt(r.tier)} | sorted by ${fmt(r.sorted_by)} | snapshot ${fmt(r.snapshot_timestamp_utc)}`;
  const dims = [...new Set(r.providers.flatMap((p) => Object.keys(p.dimension_scores || {})))];
  const rows = r.providers.map((p) => ({ ...p, coverage: compact(p.coverage), freshness: compact(p.freshness),
    reliability: compact(p.reliability), ...Object.fromEntries(dims.map((d) => [`dim:${d}`, p.dimension_scores?.[d]])) }));
  const cols = ["position", "global_rank", "provider", "rank_status", "provisional", "overall_score",
    ...(r.region ? ["region_ms"] : []), "global_hub_avg_ms", "global_hub_p50_ms", "coverage", "freshness", "reliability",
    ...dims.map((d) => `dim:${d}`)];
  return `${head}\n${table(rows, cols)}\norder: ${fmt(r.sort_description)}\nsource: ${fmt(r.api_url)}`;
}
function renderCompare(r) {
  const [a, b] = [r.pair.a, r.pair.b];
  const sc = r.score_comparison;
  const sections = [["overall_score", sc.overall_score], ["coverage", sc.coverage],
    ...Object.entries(sc.dimension_scores).map(([k, m]) => [`dim:${k}`, m]),
    ...Object.entries(r.metrics), ...Object.entries(r.hubs_ms).map(([k, m]) => [`hub:${k}`, m])];
  const rows = sections.map(([metric, m]) => ({ metric, a: m.a, b: m.b, delta: m.delta_a_minus_b, winner: m.winner }));
  const w = r.hub_wins;
  return `${fmt(a)} vs ${fmt(b)} | ${fmt(r.pair.slug)} | mode=${fmt(r.mode)} | tier=${fmt(r.tier)}\n` +
    `${table(rows, ["metric", "a", "b", "delta", "winner"], ["metric", `a=${a}`, `b=${b}`, "delta(a-b)", "winner"])}\n` +
    `higher overall score: ${fmt(sc.winner)} | lower global avg latency: ${fmt(r.lower_global_avg_latency)} | ` +
    `hub wins: ${fmt(a)}=${fmt(w.provider_a)} ${fmt(b)}=${fmt(w.provider_b)} tie=${fmt(w.tie)}\nsource: ${fmt(r.api_url)}` +
    (r.source.fallback_reason ? `\nnote: ${fmt(r.source.fallback_reason)}` : "");
}
const renderVerify = (r) => `# ${fmt(r.provider)} (tier=${fmt(r.tier)}, rank=${fmt(r.rank)})\n${r.verify_curl ? fmt(r.verify_curl) : `# ${fmt(r.note)}`}`;
const renderEvidence = (r) => `${r.records.map((x) => json(x)).join("\n")}\n# ${r.records.length}/${r.total_records} records from ${fmt(r.api_url)}`;
const renderPricing = (r) => `RPCVitals pricing | profile=${fmt(r.profile_key)} (${fmt(r.monthly_requests_m)}M/mo) | verified=${fmt(r.verified_at)}\n` +
  `${table(r.providers, ["provider", "billing_unit", "effective_usd_per_1m_mix", "usd_per_1m_getlogs", "estimated_monthly_usd", "has_paid_tier"])}\nsource: ${fmt(r.api_url)}`;
const renderRecommend = (r) => `RPCVitals recommend | priority=${fmt(r.priority)} | ${fmt(r.monthly_requests_m)}M/mo | paid_sla=${fmt(r.require_paid_sla)}\n` +
  `${table(r.recommendations, ["provider", "recommendation_score", "effective_usd_per_1m_mix", "estimated_monthly_usd", "overall_score", "global_hub_p50_ms"])}\nsource: ${fmt(r.api_url)}`;

const USAGE = `rpcvitals ${VERSION} - read-only CLI for the independent RPCVitals benchmark

Usage: rpcvitals [--base-url <url>] [--json] <command> [options]
Commands:
  top [--region <city>] [--tier public|paid] [--limit 10]   Leaderboard by overall_score (or region:<city>)
  compare <providerA> <providerB>                           Head-to-head (pair order is alphabetical by slug)
  workloads [--chain <name>]                                Real-Workload benchmarks (one chain only)
  pricing [--profile <name>] [--monthly-m <M>] [--paid-only] Normalized $/1M pricing & monthly bill estimates
  recommend [--priority balanced|cost|latency|freshness]    Deterministic provider recommendation with evidence
  probes                                                    Third-party probe hub health
  verify <provider>                                         Local curl self-verify command
  evidence [--limit 10]                                     Latest redacted raw probe evidence
Global: --base-url <url> (default $RPCVITALS_BASE_URL or ${DEFAULT_BASE_URL})  --json  -h/--help  -v/--version`;

const COMMANDS = { top: [0, ["region", "tier", "limit"]], compare: [2, []], workloads: [0, ["chain"]], probes: [0, []],
  pricing: [0, ["profile", "monthly-m", "paid-only", "limit"]], recommend: [0, ["priority", "chain", "region", "profile", "monthly-m", "paid-sla", "limit"]],
  verify: [1, []], evidence: [0, ["limit"]] };
const CMD_OPTIONS = ["region", "tier", "limit", "chain", "profile", "monthly-m", "paid-only", "priority", "paid-sla"];

export async function main(argv) {
  const { parseArgs } = await import("node:util");
  let parsed;
  try {
    parsed = parseArgs({ args: argv, allowPositionals: true, options: {
      "base-url": { type: "string" }, json: { type: "boolean" }, region: { type: "string" }, tier: { type: "string" },
      limit: { type: "string" }, chain: { type: "string" }, profile: { type: "string" }, "monthly-m": { type: "string" },
      "paid-only": { type: "boolean" }, priority: { type: "string" }, "paid-sla": { type: "boolean" },
      help: { type: "boolean", short: "h" }, version: { type: "boolean", short: "v" },
    } });
  } catch (err) { process.stderr.write(`rpcvitals: ${err.message}\n\n${USAGE}\n`); return 2; }
  const { values: o, positionals: [cmd, ...rest] } = parsed;
  if (o.version) { process.stdout.write(`${VERSION}\n`); return 0; }
  if (o.help || !cmd) { process.stdout.write(`${USAGE}\n`); return o.help ? 0 : 2; }
  const spec = Object.hasOwn(COMMANDS, cmd) ? COMMANDS[cmd] : null;
  if (!spec || rest.length !== spec[0]) {
    process.stderr.write(`rpcvitals: ${spec ? `"${cmd}" expects ${spec[0]} argument(s)` : `unknown command "${clean(cmd)}"`}\n\n${USAGE}\n`);
    return 2;
  }
  const unsupported = CMD_OPTIONS.find((k) => o[k] !== undefined && !spec[1].includes(k));
  if (unsupported) {
    process.stderr.write(`rpcvitals: --${unsupported} is not supported by "${cmd}"\n\n${USAGE}\n`);
    return 2;
  }
  const baseUrl = o["base-url"];
  const run = {
    top: async () => [await getLeaderboard({ baseUrl, region: o.region, tier: o.tier || "public", limit: o.limit }), renderTop],
    compare: async () => [await compareProviders({ baseUrl, providerA: rest[0], providerB: rest[1] }), renderCompare],
    workloads: async () => [await getWorkloads({ baseUrl, chain: o.chain }), renderDoc],
    pricing: async () => [await getPricing({ baseUrl, profile: o.profile, monthlyRequestsM: o["monthly-m"] !== undefined ? Number(o["monthly-m"]) : undefined, paidOnly: Boolean(o["paid-only"]), limit: o.limit }), renderPricing],
    recommend: async () => [await recommendProvider({ baseUrl, priority: o.priority || "balanced", chain: o.chain, region: o.region, profile: o.profile, monthlyRequestsM: o["monthly-m"] !== undefined ? Number(o["monthly-m"]) : undefined, requirePaidSla: Boolean(o["paid-sla"]), limit: o.limit || 5 }), renderRecommend],
    probes: async () => [await getProbes({ baseUrl }), renderDoc],
    verify: async () => [await getVerify({ baseUrl, provider: rest[0] }), renderVerify],
    evidence: async () => [await getEvidence({ baseUrl, limit: o.limit }), renderEvidence],
  }[cmd];
  try {
    const [result, render] = await run();
    process.stdout.write(`${o.json ? json(result, 2) : render(result)}\n`);
    return 0;
  } catch (err) { process.stderr.write(`rpcvitals: error: ${clean(err?.message || err)}\n`); return 1; }
}

// True when `metaUrl` is the script Node was started with (symlinked npm bins included); always false elsewhere.
export async function isEntrypoint(metaUrl) {
  if (!globalThis.process?.argv?.[1]) return false;
  const [{ realpathSync }, { fileURLToPath }] = await Promise.all([import("node:fs"), import("node:url")]);
  try { return realpathSync(process.argv[1]) === realpathSync(fileURLToPath(metaUrl)); } catch { return false; }
}

if (globalThis.process?.argv?.[1]) {
  isEntrypoint(import.meta.url).then((yes) => {
    if (!yes) return;
    process.stdout.on("error", (err) => { if (err.code !== "EPIPE") throw err; });
    main(process.argv.slice(2)).then((code) => { process.exitCode = code; });
  });
}
