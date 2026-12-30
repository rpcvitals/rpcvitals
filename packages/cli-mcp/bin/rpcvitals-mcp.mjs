#!/usr/bin/env node
// rpcvitals-mcp: zero-dependency, read-only MCP server (JSON-RPC 2.0 over stdio, newline-delimited JSON)
// exposing the independent RPCVitals public benchmark API. Logs go to stderr only; stdout carries protocol frames.
// Also exports the transport-agnostic MCP core (tools, argument validation, structured pagination, envelope rules,
// dispatch) shared with the Hosted /mcp Pages Function (functions/mcp.js); stdio only starts when run as a script.
import { compareProviders, getEvidence, getLeaderboard, getPricing, getProbes, getWorkloads, httpSource, isEntrypoint,
  recommendProvider, restrictWorkloads, VERSION } from "./rpcvitals.mjs";

// 2025-03-26 is deliberately absent: it mandates JSON-RPC batching, which this server does not implement.
export const PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2024-11-05"];
const ANNOTATIONS = { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: true };
const MAX_LINE_BYTES = 1024 * 1024; // one inbound JSON-RPC message
const MAX_RESULT_BYTES = 512 * 1024; // one tool result: pages shrink to fit, JSON is never cut mid-document
const MAX_ITEMS = 1000;
const MAX_OFFSET = 1_000_000;
const MAX_CONCURRENCY = 8;
const MAX_QUEUED = 64;

const LIMIT = (what, def) => ({ type: "integer", minimum: 1, maximum: MAX_ITEMS, description: `Page size: max ${what} (default ${def}).` });
const OFFSET = (what) => ({ type: "integer", minimum: 0, maximum: MAX_OFFSET, description: `Page start: ${what} to skip (default 0).` });

// Every tool result is one complete JSON document with a structured page contract:
// { ...payload, items, total_count, limit, offset, truncated, next_offset }. `page.get` returns the pageable list
// and `page.set` writes one page back as [payload, items]. `run(source, args)` reads through a data source
// ({ base, text(path) }: HTTP for stdio, same-origin static assets for the Hosted endpoint).
const TOOLS = [
  {
    name: "get_rpc_leaderboard",
    title: "RPCVitals leaderboard",
    description: "Independent third-party Web3 RPC leaderboard measured with real JSON-RPC POST from multi-region third-party " +
      "cloud hubs, ordered by overall_score (6-dimension score) or, with region, by that hub city latency. Each row keeps " +
      "dimension_scores, coverage, rank_status, provisional, freshness and reliability. Public and Paid tiers are " +
      "strictly separated and never mixed.",
    inputSchema: {
      type: "object",
      properties: {
        region: { type: "string", description: "Hub city to sort by, e.g. \"Seoul\". Omit for the global ranking." },
        tier: { type: "string", enum: ["public", "paid"], description: "Tier view (default \"public\")." },
        limit: LIMIT("rows", 10),
        offset: OFFSET("rows"),
      },
      additionalProperties: false,
    },
    defaultLimit: 10,
    run: (source, a) => getLeaderboard({ source, region: a.region, tier: a.tier || "public", limit: MAX_ITEMS }),
    page: { get: (d) => d.providers, set: (d, p) => [{ ...d, providers: p }, p] },
  },
  {
    name: "compare_rpc_providers",
    title: "Compare two RPC providers",
    description: "Head-to-head comparison of two providers (global avg/P50/best/worst and per-hub latency deltas). " +
      "Uses the published comparison when available, otherwise assembles it from the public leaderboard.",
    inputSchema: {
      type: "object",
      properties: {
        provider_a: { type: "string", description: "First provider name or slug." },
        provider_b: { type: "string", description: "Second provider name or slug." },
      },
      required: ["provider_a", "provider_b"],
      additionalProperties: false,
    },
    defaultLimit: 2,
    run: (source, a) => compareProviders({ source, providerA: a.provider_a, providerB: a.provider_b }),
    page: { get: (d) => d.providers, set: (d, p) => [{ ...d, providers: p }, p] },
  },
  {
    name: "get_real_workload_benchmarks",
    title: "Real-Workload benchmarks",
    description: "Real-Workload results: Deep Archive reads, eth_getLogs 1M-block backfill cost, and multi-chain " +
      "coverage. Optionally restrict to one chain; results are paged by chain (items = chains on this page).",
    inputSchema: {
      type: "object",
      properties: {
        chain: { type: "string", description: "Keep only this chain, e.g. \"base\"." },
        limit: LIMIT("chains", 50),
        offset: OFFSET("chains"),
      },
      additionalProperties: false,
    },
    defaultLimit: 50,
    run: (source, a) => getWorkloads({ source, chain: a.chain }),
    page: { get: (d) => d.selected_chains, set: (d, p) => [{ ...restrictWorkloads(d, p), available_chains: d.available_chains }, p] },
  },
  {
    name: "get_probe_evidence",
    title: "Probe evidence & hub health",
    description: "Latest redacted raw probe evidence records (JSONL samples) for independent re-computation, plus " +
      "best-effort third-party probe hub health. Paged newest-first (offset 0 = latest records).",
    inputSchema: {
      type: "object",
      properties: { limit: LIMIT("records", 10), offset: OFFSET("newest records") },
      additionalProperties: false,
    },
    defaultLimit: 10,
    page: {
      get: (d) => [...d.evidence.records].reverse(),
      set: (d, p) => { const recs = [...p].reverse(); return [{ ...d, evidence: { ...d.evidence, records: recs } }, recs]; },
    },
    run: async (source) => {
      const [evidence, probes] = await Promise.all([
        getEvidence({ source, limit: MAX_ITEMS }),
        getProbes({ source }).catch((err) => ({ error: err.message })),
      ]);
      return { evidence, probes };
    },
  },
  {
    name: "get_rpc_pricing", title: "Normalized Web3 RPC pricing & monthly TCO",
    description: "Normalized USD per 1M requests (Standard Mix, eth_getLogs, eth_call, eth_blockNumber) and deterministic monthly bill estimates across workload profiles or custom monthly request volumes (in millions).",
    inputSchema: {
      type: "object", additionalProperties: false,
      properties: {
        profile: { type: "string", description: "Workload profile key or label (e.g. \"standard_mix\", \"defi_bot\")." },
        monthly_requests_m: { type: "number", minimum: 0, maximum: 100000, description: "Custom monthly volume in millions (e.g. 50)." },
        method: { type: "string", description: "Optional RPC method ID for per-method comparison (e.g. \"eth_getBlockReceipts\", \"debug_traceTransaction\")." },
        group: { type: "string", description: "Optional method group filter (e.g. \"block_logs\", \"trace_sim_ws\")." },
        paid_only: { type: "boolean", description: "Exclude community public-only endpoints without a paid SLA." },
        limit: LIMIT("providers", 20), offset: OFFSET("providers"),
      },
    },
    defaultLimit: 20,
    run: (source, a) => getPricing({ source, profile: a.profile, monthlyRequestsM: a.monthly_requests_m, paidOnly: Boolean(a.paid_only), method: a.method, group: a.group, limit: MAX_ITEMS }),
    page: { get: (d) => d.providers, set: (d, p) => [{ ...d, providers: p }, p] },
  },
  {
    name: "recommend_rpc_provider", title: "Recommend Web3 RPC providers by constraints",
    description: "Deterministic provider ranking combining published effective pricing, monthly bills, and keyless public telemetry by priority (balanced, cost, latency, freshness), chain, region, and paid SLA.",
    inputSchema: {
      type: "object", additionalProperties: false,
      properties: {
        priority: { type: "string", enum: ["balanced", "cost", "latency", "freshness"], description: "Ranking objective (default \"balanced\")." },
        chain: { type: "string", description: "Optional chain slug (e.g. \"eth\", \"base\")." },
        region: { type: "string", description: "Optional hub city (e.g. \"Frankfurt\", \"Newark\")." },
        profile: { type: "string", description: "Optional workload profile for monthly bill calculation." },
        monthly_requests_m: { type: "number", minimum: 0, maximum: 100000, description: "Monthly volume in millions (default 50)." },
        require_paid_sla: { type: "boolean", description: "Exclude community public-only endpoints without a paid SLA." },
        limit: LIMIT("recommendations", 5), offset: OFFSET("recommendations"),
      },
    },
    defaultLimit: 5,
    run: (source, a) => recommendProvider({ source, priority: a.priority || "balanced", chain: a.chain, region: a.region, profile: a.profile, monthlyRequestsM: a.monthly_requests_m, requirePaidSla: Boolean(a.require_paid_sla), limit: MAX_ITEMS }),
    page: { get: (d) => d.recommendations, set: (d, p) => [{ ...d, recommendations: p }, p] },
  },
];

const RESOURCES = [
  { uri: "rpcvitals://leaderboard", name: "Global Web3 RPC Leaderboard (Markdown)", mimeType: "text/markdown", path: "/api/v1/leaderboard.md" },
  { uri: "rpcvitals://pricing", name: "Normalized Web3 RPC Pricing & Monthly TCO (Markdown)", mimeType: "text/markdown", path: "/api/v1/pricing.md" },
  { uri: "rpcvitals://workloads", name: "Real-Workload & Multi-Chain Benchmarks (Markdown)", mimeType: "text/markdown", path: "/api/v1/workloads.md" },
  { uri: "rpcvitals://llms", name: "RPCVitals LLM Digest (llms.txt)", mimeType: "text/markdown", path: "/llms.txt" },
];

export class RpcError extends Error {
  constructor(code, message) {
    super(message);
    this.code = code;
  }
}

export const isPlainObject = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

function validateArgs(schema, args) {
  const out = Object.create(null); // no prototype: "__proto__"/"constructor" can never alter it
  for (const [key, value] of Object.entries(args ?? {})) {
    if (!Object.hasOwn(schema.properties, key)) throw new Error(`unknown argument "${key.slice(0, 64)}"`);
    const prop = schema.properties[key];
    if (value === undefined || value === null) continue;
    if (prop.type === "string" && (typeof value !== "string" || !value.trim())) {
      throw new Error(`argument "${key}" must be a non-empty string`);
    }
    if (prop.type === "integer") {
      const n = typeof value === "string" && /^\d+$/.test(value) ? Number(value) : value;
      if (!Number.isInteger(n) || n < prop.minimum || n > prop.maximum) {
        throw new Error(`argument "${key}" must be an integer in [${prop.minimum}, ${prop.maximum}]`);
      }
      out[key] = n;
      continue;
    }
    if (prop.type === "number") {
      const n = typeof value === "string" && value.trim() !== "" ? Number(value) : value;
      if (typeof n !== "number" || !Number.isFinite(n) || n < prop.minimum || n > prop.maximum) {
        throw new Error(`argument "${key}" must be a finite number in [${prop.minimum}, ${prop.maximum}]`);
      }
      out[key] = n;
      continue;
    }
    if (prop.type === "boolean") {
      if (typeof value !== "boolean") throw new Error(`argument "${key}" must be a boolean`);
      out[key] = value;
      continue;
    }
    if (prop.enum && !prop.enum.includes(value)) throw new Error(`argument "${key}" must be one of: ${prop.enum.join(", ")}`);
    out[key] = value;
  }
  for (const key of schema.required || []) {
    if (out[key] === undefined) throw new Error(`missing required argument "${key}"`);
  }
  return out;
}

const UTF8 = new TextEncoder();
// Structured pagination: the page shrinks until the whole document fits MAX_RESULT_BYTES, so the text is always
// complete, parseable JSON; `truncated`/`next_offset` tell the caller how to fetch the rest.
function paginate(tool, data, args) {
  const all = tool.page.get(data) || [];
  const [limit, offset] = [args.limit ?? tool.defaultLimit, args.offset ?? 0];
  let take = Math.min(limit, Math.max(0, all.length - offset));
  for (;;) {
    const [payload, items] = tool.page.set(data, all.slice(offset, offset + take));
    const truncated = offset + take < all.length;
    const text = JSON.stringify({ ...payload, items, total_count: all.length, limit, offset, truncated,
      next_offset: truncated ? offset + take : null });
    if (UTF8.encode(text).length <= MAX_RESULT_BYTES) return text;
    if (take === 0) {
      return JSON.stringify({ items: [], total_count: all.length, limit, offset, truncated: true, next_offset: offset,
        error: `result exceeds ${MAX_RESULT_BYTES} bytes even with zero items; narrow the query (region, chain)` });
    }
    take = Math.floor(take / 2);
  }
}

export async function callTool(source, params) {
  if (!isPlainObject(params)) throw new RpcError(-32602, "Invalid params: tools/call requires a params object");
  const { name } = params;
  const tool = typeof name === "string" ? TOOLS.find((t) => t.name === name) : undefined;
  if (!tool) throw new RpcError(-32602, `Unknown tool: ${String(name).slice(0, 100)}`);
  if (Object.hasOwn(params, "arguments") && !isPlainObject(params.arguments)) {
    throw new RpcError(-32602, "Invalid params: arguments must be a JSON object");
  }
  try {
    const args = validateArgs(tool.inputSchema, params.arguments);
    return { content: [{ type: "text", text: paginate(tool, await tool.run(source, args), args) }] };
  } catch (err) {
    return { isError: true, content: [{ type: "text", text: `${name} failed: ${err?.message || String(err)}` }] };
  }
}

export const listTools = () => ({
  tools: TOOLS.map(({ name, title, description, inputSchema }) => ({ name, title, description, inputSchema, annotations: ANNOTATIONS })),
});

export const listResources = () => ({
  resources: RESOURCES.map(({ uri, name, mimeType }) => ({ uri, name, mimeType })),
});

export async function readResource(source, params) {
  if (!isPlainObject(params) || typeof params.uri !== "string") {
    throw new RpcError(-32602, "Invalid params: resources/read requires a uri string");
  }
  const res = RESOURCES.find((r) => r.uri === params.uri);
  if (!res) throw new RpcError(-32602, `Unknown resource URI: ${params.uri.slice(0, 120)}`);
  const text = await source.text(res.path);
  return { contents: [{ uri: res.uri, mimeType: res.mimeType, text }] };
}

export function initialize(params) {
  const requested = params?.protocolVersion;
  return {
    protocolVersion: PROTOCOL_VERSIONS.includes(requested) ? requested : PROTOCOL_VERSIONS[0],
    capabilities: { tools: { listChanged: false }, resources: { listChanged: false } },
    serverInfo: { name: "rpcvitals-mcp", title: "RPCVitals", version: VERSION },
    instructions: "Read-only access to the independent third-party RPCVitals Web3 RPC benchmark & normalized pricing " +
      "panorama (multi-region third-party cloud hubs, real JSON-RPC POST, strict Public vs Paid tier separation). No API keys are needed or accepted.",
  };
}

const validId = (id) => typeof id === "string" || Number.isInteger(id);

// JSON-RPC 2.0 envelope rules shared by both transports: a client response to a server request -> { kind: "response" };
// otherwise { kind: "invalid", id, code, message } | { kind: "notification", method, params } | { kind: "request", id, method, params }.
export function classify(msg) {
  if (!isPlainObject(msg)) return { kind: "invalid", id: null, code: -32600, message: "Invalid Request: message must be a JSON object" };
  const has = (k) => Object.hasOwn(msg, k);
  if (!has("method") && has("id") && (has("result") || has("error"))) return { kind: "response" }; // none issued
  const id = has("id") && validId(msg.id) ? msg.id : null;
  const invalid = (code, message) => ({ kind: "invalid", id, code, message });
  if (msg.jsonrpc !== "2.0") return invalid(-32600, 'Invalid Request: "jsonrpc" must be "2.0"');
  if (typeof msg.method !== "string" || !msg.method) return invalid(-32600, 'Invalid Request: "method" must be a non-empty string');
  if (has("id") && id === null) return invalid(-32600, "Invalid Request: id must be a string or an integer");
  const { method, params } = msg;
  const badParams = has("params") && !isPlainObject(params); // MCP params are always by-name (a JSON object)
  if (!has("id")) return { kind: "notification", method, params: badParams ? undefined : params };
  if (badParams) return invalid(-32602, "Invalid params: params must be a JSON object");
  return { kind: "request", id, method, params };
}

// Runs one request method; `slot` wraps tools/call (stdio uses it for bounded concurrency).
export async function dispatch(source, method, params, slot = (fn) => fn()) {
  switch (method) {
    case "initialize": return initialize(params);
    case "ping": return {};
    case "tools/list": return listTools();
    case "tools/call": return slot(() => callTool(source, params));
    case "resources/list": return listResources();
    case "resources/read": return slot(() => readResource(source, params));
    default: throw new RpcError(-32601, `Method not found: ${method.slice(0, 100)}`);
  }
}

// ---------- stdio transport ----------
let SOURCE;
let initialized = false;
let outputBlocked = false;
const inflight = new Map(); // request id key -> { cancelled }
let active = 0;
const waiters = [];

function send(msg) {
  if (!process.stdout.write(`${JSON.stringify(msg)}\n`) && !outputBlocked) {
    outputBlocked = true; // backpressure: stop reading requests until the client drains our output
    process.stdin.pause();
    process.stdout.once("drain", () => { outputBlocked = false; process.stdin.resume(); });
  }
}
const replyError = (id, code, message) => send({ jsonrpc: "2.0", id: id ?? null, error: { code, message } });
const idKey = (id) => `${typeof id}:${id}`;

async function withSlot(fn) {
  if (active < MAX_CONCURRENCY) active += 1;
  else if (waiters.length >= MAX_QUEUED) throw new RpcError(-32000, "Server busy: too many concurrent requests");
  else await new Promise((resolve) => waiters.push(resolve)); // slot is handed over by the releasing call
  try {
    return await fn();
  } finally {
    const next = waiters.shift();
    if (next) next();
    else active -= 1;
  }
}

function onCancelled(params) {
  const entry = isPlainObject(params) && validId(params.requestId) ? inflight.get(idKey(params.requestId)) : undefined;
  if (entry) entry.cancelled = true; // the in-flight call finishes, but its response is never sent
}

async function handle(msg) {
  const m = classify(msg);
  if (m.kind === "response") return;
  if (m.kind === "invalid") return replyError(m.id, m.code, m.message);
  if (m.kind === "notification") {
    if (m.method === "notifications/cancelled") onCancelled(m.params);
    return; // notifications/initialized and any other notification: no reply
  }
  const { id, method, params } = m;
  if (!initialized && method !== "initialize" && method !== "ping") {
    return replyError(id, -32002, "Server not initialized: send initialize first");
  }
  const key = idKey(id);
  if (inflight.has(key)) return replyError(id, -32600, "Invalid Request: duplicate in-flight id");
  const entry = { cancelled: false };
  inflight.set(key, entry);
  try {
    const pending = dispatch(SOURCE, method, params, withSlot);
    if (method === "initialize") initialized = true; // synchronously: requests pipelined right behind it are accepted
    const result = await pending;
    if (!entry.cancelled) send({ jsonrpc: "2.0", id, result });
  } catch (err) {
    if (entry.cancelled) return;
    if (err instanceof RpcError) replyError(id, err.code, err.message);
    else replyError(id, -32603, `Internal error: ${err?.message || String(err)}`);
  } finally {
    inflight.delete(key);
  }
}

const fatal = (what) => (err) => {
  process.stderr.write(`rpcvitals-mcp: ${what}: ${err?.message || err}\n`);
  process.exit(1); // never linger in an unknown state
};

function onLine(line) {
  const text = line.trim();
  if (!text) return;
  let msg;
  try {
    msg = JSON.parse(text);
  } catch {
    replyError(null, -32700, "Parse error");
    return;
  }
  handle(msg).catch(fatal("handler"));
}

function baseUrlFromArgv(argv) {
  const i = argv.indexOf("--base-url");
  if (i >= 0) return argv[i + 1];
  const eq = argv.find((a) => a.startsWith("--base-url="));
  return eq ? eq.slice("--base-url=".length) : undefined;
}

function startStdio() {
  try {
    SOURCE = httpSource(baseUrlFromArgv(process.argv.slice(2))); // fail fast at startup, not on every call
  } catch (err) {
    process.stderr.write(`rpcvitals-mcp: ${err.message}\n`);
    process.exit(1);
  }
  process.on("uncaughtException", fatal("uncaught"));
  process.on("unhandledRejection", fatal("unhandled"));
  process.stdout.on("error", (err) => {
    if (err.code === "EPIPE") process.exit(0); // client went away
    fatal("stdout")(err);
  });
  // Newline-delimited framing with a hard per-message byte cap (an oversized line is never buffered whole).
  let parts = [];
  let partLen = 0;
  let discarding = false;
  const oversize = () => replyError(null, -32600, `Invalid Request: message exceeds ${MAX_LINE_BYTES} bytes`);
  const flushLine = () => {
    const line = Buffer.concat(parts, partLen).toString("utf8");
    parts = [];
    partLen = 0;
    onLine(line);
  };
  process.stdin.on("data", (chunk) => {
    let start = 0;
    for (;;) {
      const nl = chunk.indexOf(0x0a, start);
      const piece = chunk.subarray(start, nl === -1 ? chunk.length : nl);
      if (!discarding && partLen + piece.length > MAX_LINE_BYTES) {
        discarding = true;
        parts = [];
        partLen = 0;
      } else if (!discarding && piece.length) {
        parts.push(piece);
        partLen += piece.length;
      }
      if (nl === -1) return;
      if (discarding) {
        discarding = false;
        oversize();
      } else flushLine();
      start = nl + 1;
    }
  });
  process.stdin.on("end", () => {
    if (discarding) oversize();
    else if (partLen) flushLine();
  });
  process.stderr.write(`rpcvitals-mcp ${VERSION} ready (stdio, read-only)\n`);
}

if (globalThis.process?.argv?.[1]) {
  isEntrypoint(import.meta.url).then((yes) => { if (yes) startStdio(); });
}
