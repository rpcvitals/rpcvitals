// Hosted read-only MCP endpoint (Cloudflare Pages Function at /mcp): stateless Streamable HTTP, JSON responses only.
// Tools, input schemas, argument validation (-32602), structured pagination and JSON-RPC envelope rules are imported
// from the stdio server, so both transports answer identically. Data comes only from the same-origin static
// /api/v1/* artifacts via env.ASSETS: zero dependencies, zero secrets, no outbound requests.
import { classify, dispatch, listResources, listTools, PROTOCOL_VERSIONS, RpcError } from "../packages/cli-mcp/bin/rpcvitals-mcp.mjs";
import { HttpError, MAX_RESPONSE_BYTES, VERSION } from "../packages/cli-mcp/bin/rpcvitals.mjs";

const MAX_BODY_BYTES = 1024 * 1024; // one inbound JSON-RPC message (same cap as one stdio line)
const ALLOW = "GET, POST, OPTIONS";
const HEADERS = {
  "access-control-allow-origin": "*",
  "access-control-allow-methods": ALLOW,
  "access-control-allow-headers": "content-type, accept, mcp-protocol-version, mcp-session-id, last-event-id",
  "access-control-max-age": "86400",
  "x-content-type-options": "nosniff",
  "cache-control": "no-store",
};
const METHODS = ["initialize", "notifications/initialized", "ping", "tools/list", "tools/call", "resources/list", "resources/read"];

const json = (body, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { ...HEADERS, "content-type": "application/json; charset=utf-8" } });
const rpcError = (id, code, message) => ({ jsonrpc: "2.0", id: id ?? null, error: { code, message } });

// Data source over the deployment's own static assets. Non-2xx (404, or a 3xx from _redirects) becomes HttpError and
// is never followed, mirroring the CLI's `redirect: "error"` fetch.
function assetSource({ request, env }) {
  const base = new URL(request.url).origin;
  return {
    base,
    async text(path) {
      const url = `${base}${path}`;
      const res = await env.ASSETS.fetch(new Request(new URL(path, request.url)));
      if (!res.ok) {
        await res.body?.cancel().catch(() => {});
        throw new HttpError(res.status, url);
      }
      const tooLarge = () => new Error(`response from ${url} exceeds ${MAX_RESPONSE_BYTES} bytes`);
      if (Number(res.headers.get("content-length")) > MAX_RESPONSE_BYTES) {
        await res.body?.cancel().catch(() => {});
        throw tooLarge();
      }
      const body = await res.arrayBuffer();
      if (body.byteLength > MAX_RESPONSE_BYTES) throw tooLarge();
      return new TextDecoder().decode(body);
    },
  };
}

export async function onRequestPost(context) {
  const { request } = context;
  const oversize = () => json(rpcError(null, -32600, `Invalid Request: message exceeds ${MAX_BODY_BYTES} bytes`), 413);
  if (Number(request.headers.get("content-length")) > MAX_BODY_BYTES) return oversize();
  const raw = await request.arrayBuffer();
  if (raw.byteLength > MAX_BODY_BYTES) return oversize();
  let msg;
  try {
    msg = JSON.parse(new TextDecoder().decode(raw));
  } catch {
    return json(rpcError(null, -32700, "Parse error"));
  }
  const m = classify(msg);
  // Notifications (incl. notifications/initialized) and client responses: accepted, no body (Streamable HTTP).
  if (m.kind === "response" || m.kind === "notification") return new Response(null, { status: 202, headers: HEADERS });
  if (m.kind === "invalid") return json(rpcError(m.id, m.code, m.message));
  // Stateless: every POST stands alone, so there is no session and no initialize-first gate.
  let reply;
  try {
    reply = { jsonrpc: "2.0", id: m.id, result: await dispatch(assetSource(context), m.method, m.params) };
  } catch (err) {
    if (err instanceof RpcError) reply = rpcError(m.id, err.code, err.message);
    else reply = rpcError(m.id, -32603, `Internal error: ${err?.message || String(err)}`);
  }
  recordCall(context, m, !reply.error);
  return json(reply);
}

// First-party usage counter. Without an ANALYTICS_DB binding it is skipped at zero cost; with one, the contract module
// is loaded lazily and the write runs after the reply via waitUntil, so it can never alter or delay the MCP response.
function recordCall(context, m, ok) {
  const { request, env } = context;
  if (!env?.ANALYTICS_DB) return;
  try {
    const rawTarget = m.method === "tools/call" && typeof m.params?.name === "string" ? m.params.name : m.method;
    const target = !ok && !METHODS.includes(m.method) ? "invalid_method" : rawTarget;
    const meta = { country: request.cf?.country, ua: request.headers.get("user-agent") || "" };
    context.waitUntil(import("../analytics/event_contract.mjs").then(({ sanitizeEvent, recordAnalyticsEvent }) => {
      const event = sanitizeEvent({ event: "mcp_call", path: "/mcp", target, utm_medium: ok ? "ok" : "err" }, meta);
      return event && recordAnalyticsEvent(env.ANALYTICS_DB, event);
    }).catch(() => {}));
  } catch {
    // analytics must never affect the MCP transport
  }
}

export function onRequestGet({ request }) {
  // This server never pushes: a GET asking for an SSE stream gets 405 as Streamable HTTP requires.
  if (/text\/event-stream/i.test(request.headers.get("accept") || "")) {
    return new Response(null, { status: 405, headers: { ...HEADERS, allow: ALLOW } });
  }
  return json({
    name: "rpcvitals-mcp",
    title: "RPCVitals",
    version: VERSION,
    description: "Read-only MCP endpoint for the independent third-party RPCVitals Web3 RPC benchmark (multi-region third-party " +
      "cloud hubs, real JSON-RPC POST, strict Public vs Paid tier separation). No API keys are needed or accepted.",
    endpoint: new URL(request.url).pathname,
    homepage: "https://rpcvitals.com",
    repository: "https://github.com/rpcvitals/rpcvitals",
    transport: { type: "streamable-http", request: "POST application/json (one JSON-RPC 2.0 message, no batching)",
      response: "application/json", sessions: false, server_push: false },
    protocol_versions: PROTOCOL_VERSIONS,
    methods: METHODS,
    capabilities: { tools: { listChanged: false }, resources: { listChanged: false } },
    tools: listTools().tools,
    resources: listResources().resources,
    pagination: "every tool result is one complete JSON document: { ...payload, items, total_count, limit, offset, " +
      "truncated, next_offset }; continue with offset = next_offset",
    data_sources: ["/api/v1/leaderboard.json", "/api/v1/leaderboard.md", "/api/v1/paid/leaderboard.json",
      "/api/v1/pricing.json", "/api/v1/pricing.md", "/api/v1/compare/{a}-vs-{b}.json", "/api/v1/compare/{a}-vs-{b}.md",
      "/api/v1/workloads.json", "/api/v1/workloads.md", "/api/v1/probes.json", "/api/v1/evidence/latest.jsonl"],
  });
}

export const onRequestOptions = () => new Response(null, { status: 204, headers: HEADERS });
