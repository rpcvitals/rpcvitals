// First-party, cookie-free analytics beacon (Cloudflare Pages Function at /api/v1/collect). Same-origin only, body
// <= 4096 bytes of JSON sent via fetch (application/json) or navigator.sendBeacon (text/plain). Events are
// allow-listed and PII-stripped by analytics/event_contract.mjs, then written to D1 (binding ANALYTICS_DB) off the
// response path via waitUntil. Without the binding the endpoint is a validated no-op. Accepted beacons answer 204.
import { recordAnalyticsEvent, sanitizeEvent } from "../../../analytics/event_contract.mjs";

export const MAX_BODY_BYTES = 4096;
const ALLOW = "POST, OPTIONS";
const HEADERS = { "cache-control": "no-store", "x-content-type-options": "nosniff" };
const CONTENT_TYPES = new Set(["", "application/json", "text/plain"]);

const reply = (status, extra = {}) => new Response(null, { status, headers: { ...HEADERS, ...extra } });

// Streams the body and stops at the first byte past `max` (null), so an oversized or chunked upload without a
// Content-Length header is never buffered in full.
async function readCapped(request, max) {
  if (!request.body) return new Uint8Array(0);
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > max) {
      await reader.cancel().catch(() => {});
      return null;
    }
    chunks.push(value);
  }
  const out = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    out.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return out;
}

// Anti cross-site & bare-script write: require explicit same-origin proof (Origin, Sec-Fetch-Site, or same-origin Referer).
function isCrossSite(request) {
  const sfs = request.headers.get("sec-fetch-site");
  if (sfs === "cross-site") return true;
  const selfOrigin = new URL(request.url).origin;
  const origin = request.headers.get("origin");
  if (origin !== null) return origin !== selfOrigin;
  if (sfs === "same-origin") return false;
  const ref = request.headers.get("referer") || "";
  return !(ref === selfOrigin || ref.startsWith(`${selfOrigin}/`));
}

export async function onRequestPost(context) {
  const { request, env } = context;
  if (isCrossSite(request)) return reply(403);
  const declared = request.headers.get("content-length");
  if (declared !== null && !(Number(declared) <= MAX_BODY_BYTES)) return reply(413);
  const type = (request.headers.get("content-type") || "").split(";")[0].trim().toLowerCase();
  if (!CONTENT_TYPES.has(type)) return reply(415);

  let body;
  try {
    body = await readCapped(request, MAX_BODY_BYTES);
  } catch {
    return reply(400);
  }
  if (body === null) return reply(413);

  let raw;
  try {
    raw = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(body));
  } catch {
    return reply(400);
  }
  const ev = sanitizeEvent(raw, { country: request.cf?.country, ua: request.headers.get("user-agent") });
  if (!ev) return reply(400);

  const host = new URL(request.url).hostname.toLowerCase();
  const db = host.endsWith(".pages.dev") ? null : env?.ANALYTICS_DB;
  if (db) {
    // Storage failures must never surface to the visitor or block the response.
    const write = Promise.resolve().then(() => recordAnalyticsEvent(db, ev)).catch(() => {});
    if (typeof context.waitUntil === "function") context.waitUntil(write);
  }
  return reply(204);
}

export function onRequestOptions() {
  return reply(204, { allow: ALLOW });
}
