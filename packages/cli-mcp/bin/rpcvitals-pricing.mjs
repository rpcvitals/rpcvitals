// Normalized Web3 RPC pricing & deterministic provider recommendation helpers.
// Zero dependencies, no top-level node: imports (runs in Node CLI, stdio MCP, and Cloudflare Workers).

const MIX_FIELDS = { eth_call: "eth_call_cu", eth_blockNumber: "block_number_cu", eth_getLogs: "getlogs_cu_per_call", archive_read: "archive_cu" };
const DEFAULT_MIX = { eth_call: 0.4, eth_blockNumber: 0.3, eth_getLogs: 0.2, archive_read: 0.1 };
const norm = (s) => String(s ?? "").toLowerCase().replace(/[^a-z0-9]+/g, "");
const slugify = (s) => String(s ?? "").normalize("NFKD").replace(/[^\x00-\x7f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");
const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const logScore = (v, lo, hi) => {
  const x = num(v);
  return x === null || x <= 0 ? 50 : Math.max(0, Math.min(100, (1 - (Math.log(Math.max(lo, Math.min(hi, x))) - Math.log(lo)) / (Math.log(hi) - Math.log(lo))) * 100));
};

const DEC_ZERO = [0n, 0];
const DEC_MILLION = [1000000n, 0];
function toDec(v) {
  if (typeof v === "boolean" || v === null || v === undefined) return null;
  let s;
  if (typeof v === "number") {
    if (!Number.isFinite(v) || v < 0) return null;
    s = String(v);
  } else if (typeof v === "string") {
    s = v.trim();
    if (!s || s.startsWith("-")) return null;
  } else {
    return null;
  }
  const m = /^(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(s);
  if (!m) return null;
  const digits = m[1] + (m[2] || "");
  const exp = (m[3] ? parseInt(m[3], 10) : 0) - (m[2] ? m[2].length : 0);
  if (exp >= 0) return [BigInt(digits) * (10n ** BigInt(exp)), 0];
  return [BigInt(digits), -exp];
}
function decAdd(a, b) {
  const s = Math.max(a[1], b[1]);
  return [a[0] * (10n ** BigInt(s - a[1])) + b[0] * (10n ** BigInt(s - b[1])), s];
}
function decSubPos(a, b) {
  const s = Math.max(a[1], b[1]);
  const d = a[0] * (10n ** BigInt(s - a[1])) - b[0] * (10n ** BigInt(s - b[1]));
  return d > 0n ? [d, s] : DEC_ZERO;
}
function decMul(a, b) { return [a[0] * b[0], a[1] + b[1]]; }
function decMax(a, b) {
  const s = Math.max(a[1], b[1]);
  return a[0] * (10n ** BigInt(s - a[1])) >= b[0] * (10n ** BigInt(s - b[1])) ? a : b;
}
function decCentsHalfUp(d) {
  let n = d[0], s = d[1];
  if (s <= 2) return Number(n * (10n ** BigInt(2 - s))) / 100;
  const div = 10n ** BigInt(s - 2);
  const q = n / div, r = n % div;
  const cents = r * 2n >= div ? q + 1n : q;
  return Number(cents) / 100;
}

export function computeScenarioBill(row, monthlyReqsM, mixWeights = DEFAULT_MIX) {
  if (!isObj(row) || row.has_paid_tier === false) return null;
  const usd = toDec(row.usd_per_1m_cu);
  const reqs = toDec(monthlyReqsM);
  if (usd === null || reqs === null) return null;
  const freeUnits = row.free_included_units == null ? DEC_ZERO : toDec(row.free_included_units);
  const baseFee = row.entry_base_usd_mo == null ? DEC_ZERO : toDec(row.entry_base_usd_mo);
  if (freeUnits === null || baseFee === null) return null;
  let unitsPerReq = DEC_ZERO;
  for (const [m, wRaw] of Object.entries(mixWeights || DEFAULT_MIX)) {
    const w = toDec(wRaw);
    if (w === null) return null;
    if (w[0] === 0n) continue;
    const field = MIX_FIELDS[m];
    if (!field) return null;
    let u = toDec(row[field]);
    if (u === null && m === "archive_read") {
      const ec = toDec(row.eth_call_cu);
      const mult = row.archive_cu_multiplier == null ? [1n, 0] : toDec(row.archive_cu_multiplier);
      u = ec !== null && mult !== null ? decMul(ec, mult) : null;
    }
    if (u === null) return null;
    unitsPerReq = decAdd(unitsPerReq, decMul(w, u));
  }
  const billable = decSubPos(decMul(decMul(reqs, DEC_MILLION), unitsPerReq), freeUnits);
  const overage = [decMul(billable, usd)[0], decMul(billable, usd)[1] + 6];
  return decCentsHalfUp(decMax(baseFee, overage));
}

function resolveProfile(doc, profile, monthlyRequestsM) {
  const presets = isObj(doc?.workload_presets) ? doc.workload_presets : {};
  const key = profile ? Object.keys(presets).find((k) => norm(k) === norm(profile) || norm(presets[k]?.label) === norm(profile)) : null;
  if (profile && norm(profile) !== "standardmix" && !key) {
    throw new Error(`unknown profile "${profile}"; available: standard_mix, ${Object.keys(presets).join(", ")}`);
  }
  const preset = key ? presets[key] : null;
  const mix = preset?.mix || doc?.standard_mix_weights || DEFAULT_MIX;
  const monthlyM = num(monthlyRequestsM) ?? num(preset?.monthly_reqs_m) ?? 50;
  return { profile_key: key || "standard_mix", profile_label: preset?.label || "Standard Mix", monthly_requests_m: monthlyM, mix };
}

function buildMethodMatrixView(doc, { method, group, paidOnly } = {}) {
  const mm = isObj(doc?.method_matrix) && Array.isArray(doc.method_matrix.methods) ? doc.method_matrix : null;
  if (!mm) return {};
  const all = mm.methods;
  if (method) {
    const target = norm(method);
    const hit = all.find((m) => norm(m.id) === target || norm(m.label) === target);
    if (!hit) {
      throw new Error(`unknown method "${method}"; available: ${all.map((m) => m.id).join(", ")}`);
    }
    const cells = (hit.cells || []).filter((c) => !paidOnly || c.has_paid_tier !== false);
    const lowest = cells.filter((c) => c.is_lowest_paid).map((c) => c.provider);
    return {
      selected_method: {
        id: hit.id, label: hit.label, group: hit.group, note: hit.note || null,
        lowest_paid_usd: num(hit.lowest_paid_usd), highest_paid_usd: num(hit.highest_paid_usd),
        spread_x: num(hit.spread_x), lowest_paid_providers: lowest, cells,
      },
    };
  }
  const filtered = group
    ? all.filter((m) => norm(m.group) === norm(group) || norm((mm.groups || []).find((g) => g.id === m.group)?.label) === norm(group))
    : all;
  if (group && !filtered.length) {
    throw new Error(`unknown method group "${group}"; available: ${(mm.groups || []).map((g) => g.id).join(", ")}`);
  }
  return {
    method_groups: mm.groups || [],
    max_spread: mm.max_spread || null,
    max_multiplier: mm.max_multiplier || null,
    method_matrix_summary: filtered.map((m) => ({
      id: m.id, label: m.label, group: m.group,
      lowest_paid_usd: num(m.lowest_paid_usd), highest_paid_usd: num(m.highest_paid_usd),
      spread_x: num(m.spread_x),
      lowest_paid_providers: (m.cells || []).filter((c) => c.is_lowest_paid).map((c) => c.provider),
    })),
  };
}

export function buildPricingResult(doc, apiUrl, { profile, monthlyRequestsM, paidOnly = false, method, group, limit = 20 } = {}) {
  if (!isObj(doc) || !Array.isArray(doc.providers)) throw new Error(`unexpected pricing schema at ${apiUrl}`);
  const prof = resolveProfile(doc, profile, monthlyRequestsM);
  const matrixView = buildMethodMatrixView(doc, { method, group, paidOnly });
  const rows = doc.providers
    .filter((r) => !paidOnly || r.has_paid_tier !== false)
    .map((r) => {
      const paid = r.has_paid_tier !== false;
      const est = paid ? (monthlyRequestsM === undefined && prof.profile_key !== "standard_mix" && num(r.preset_monthly_usd?.[prof.profile_key]) !== null
        ? num(r.preset_monthly_usd[prof.profile_key]) : computeScenarioBill(r, prof.monthly_requests_m, prof.mix)) : null;
      return {
        provider: r.provider, slug: r.slug || slugify(r.provider), has_paid_tier: paid, verified: Boolean(r.verified),
        billing_unit: r.billing_unit ?? null, billing_model: r.billing_model ?? null,
        effective_usd_per_1m_mix: num(r.effective_usd_per_1m_mix), usd_per_1m_getlogs: num(r.usd_per_1m_getlogs),
        usd_per_1m_eth_call: num(r.usd_per_1m_eth_call), usd_per_1m_block_number: num(r.usd_per_1m_block_number),
        entry_base_usd_mo: paid ? num(r.entry_base_usd_mo) : null, estimated_monthly_usd: est,
        free_allowance: r.free_allowance ?? null, paid_rate_limit: r.paid_rate_limit ?? null,
        overall_score: num(r.overall_score), global_hub_p50_ms: num(r.global_hub_p50_ms),
        rank: r.rank ?? null, pricing_url: r.pricing_url ?? null,
      };
    });
  rows.sort((a, b) => Number(!a.has_paid_tier) - Number(!b.has_paid_tier)
    || Number(a.estimated_monthly_usd === null) - Number(b.estimated_monthly_usd === null)
    || (a.estimated_monthly_usd ?? Infinity) - (b.estimated_monthly_usd ?? Infinity)
    || (a.effective_usd_per_1m_mix ?? Infinity) - (b.effective_usd_per_1m_mix ?? Infinity)
    || a.provider.localeCompare(b.provider));
  return {
    api_url: apiUrl, snapshot_timestamp_utc: doc.snapshot_timestamp_utc ?? null,
    verified_at: doc.verified_at ?? null, ...prof, paid_only: Boolean(paidOnly),
    available_profiles: ["standard_mix", ...Object.keys(doc.workload_presets || {})],
    ...matrixView,
    total_providers: rows.length, providers: rows.slice(0, limit), disclosure: doc.disclosure ?? null,
  };
}

export function buildRecommendationResult({
  base, boardUrl, lb, pricingDoc, wlDoc, hubs, chainsMap,
  chain, region, profile, monthlyRequestsM, priority = "balanced", requirePaidSla = false, limit = 5,
}) {
  if (!["balanced", "cost", "latency", "freshness"].includes(priority)) {
    throw new Error(`priority must be one of: balanced, cost, latency, freshness (got ${priority})`);
  }
  const city = region ? hubs.find((h) => norm(h) === norm(region)) : null;
  if (region && !city) throw new Error(`region "${region}" not found; available hubs: ${hubs.join(", ")}`);
  const prof = pricingDoc ? resolveProfile(pricingDoc, profile, monthlyRequestsM)
    : { profile_key: profile || "standard_mix", profile_label: "Standard Mix", monthly_requests_m: num(monthlyRequestsM) ?? 50, mix: DEFAULT_MIX };
  const byKey = new Map();
  const put = (name, patch) => {
    const k = norm(name);
    if (k) byKey.set(k, { ...(byKey.get(k) || { provider: name, slug: slugify(name) }), ...patch });
  };
  for (const r of lb.providers || []) {
    put(r.provider, {
      provider: r.provider, slug: r.slug || slugify(r.provider), measured_in_public_tier: true,
      overall_score: num(r.overall_score) ?? num(r.score_6d), rank: r.rank ?? null,
      global_hub_p50_ms: num(r.global_hub_p50_ms), region_ms: city ? num(r.hubs_ms?.[city]) : null,
      total_data_freshness_ms: num(r.total_data_freshness_ms), reliability_pct: num(r.reliability_pct),
      docs_url: r.docs_url ?? null, pricing_url: r.pricing_url ?? null,
    });
  }
  for (const r of pricingDoc?.providers || []) {
    const paid = r.has_paid_tier !== false;
    const est = paid ? (monthlyRequestsM === undefined && prof.profile_key !== "standard_mix" && num(r.preset_monthly_usd?.[prof.profile_key]) !== null
      ? num(r.preset_monthly_usd[prof.profile_key]) : computeScenarioBill(r, prof.monthly_requests_m, prof.mix)) : null;
    put(r.provider, {
      provider: r.provider, slug: r.slug || slugify(r.provider), has_paid_tier: paid, verified_pricing: Boolean(r.verified),
      effective_usd_per_1m_mix: num(r.effective_usd_per_1m_mix), usd_per_1m_getlogs: num(r.usd_per_1m_getlogs),
      estimated_monthly_usd: est, pricing_url: r.pricing_url ?? byKey.get(norm(r.provider))?.pricing_url ?? null,
    });
  }
  const chainKey = chain ? [...chainsMap.entries()].find(([k]) => k === norm(chain))?.[1] || chain : null;
  const chainP50 = chainKey ? (wlDoc?.multichain_matrix?.[chainKey] || {}) : {};
  const chainCov = wlDoc?.real_workload?.chain_coverage || {};
  const weights = {
    cost: { cost: 0.7, perf: 0.3, lat: 0, fresh: 0 }, latency: { cost: 0.15, perf: 0.15, lat: 0.7, fresh: 0 },
    freshness: { cost: 0.15, perf: 0.15, lat: 0, fresh: 0.7 }, balanced: { cost: 0.35, perf: 0.45, lat: 0.1, fresh: 0.1 },
  }[priority];
  const scored = [...byKey.values()].filter((r) => !requirePaidSla || r.has_paid_tier !== false).map((r) => {
    const measured = Boolean(r.measured_in_public_tier);
    const hasPaid = r.has_paid_tier !== false;
    const costS = hasPaid ? logScore(r.effective_usd_per_1m_mix, 1.0, 30.0) : 50;
    const perfS = num(r.overall_score) ?? 50;
    const latS = logScore(city ? r.region_ms : r.global_hub_p50_ms, 15.0, 400.0);
    const freshS = logScore(r.total_data_freshness_ms, 50.0, 5000.0);
    const total = Math.round((weights.cost * costS + weights.perf * perfS + weights.lat * latS + weights.fresh * freshS) * 10) / 10;
    const reasons = [
      hasPaid && r.effective_usd_per_1m_mix !== null ? `Standard Mix $${r.effective_usd_per_1m_mix}/1M`
        : !hasPaid ? "Community public-only ($0, no paid SLA)" : "Quote/console commercial pricing",
      ...(r.estimated_monthly_usd !== null ? [`${prof.monthly_requests_m}M/mo est. $${r.estimated_monthly_usd}/mo`] : []),
      ...(measured && r.overall_score !== null ? [`Public 6-dim ${r.overall_score}/100`] : []),
      ...(city && r.region_ms !== null ? [`${city} P50 ${r.region_ms}ms`] : r.global_hub_p50_ms !== null ? [`Global P50 ${r.global_hub_p50_ms}ms`] : []),
      ...(!measured ? ["No keyless public endpoint measured (commercial pricing & terms only)"] : []),
    ];
    const cP50 = chainKey ? num(chainP50[r.provider]) : null;
    const cOk = chainKey ? Boolean(chainCov[r.provider]?.[chainKey] || cP50 !== null) : null;
    return {
      provider: r.provider, slug: r.slug, recommendation_score: total, priority, has_paid_tier: hasPaid,
      measured_in_public_tier: measured, effective_usd_per_1m_mix: r.effective_usd_per_1m_mix ?? null,
      usd_per_1m_getlogs: r.usd_per_1m_getlogs ?? null, estimated_monthly_usd: r.estimated_monthly_usd ?? null,
      overall_score: r.overall_score ?? null, global_hub_p50_ms: r.global_hub_p50_ms ?? null,
      ...(city ? { region: city, region_ms: r.region_ms ?? null } : {}),
      ...(chainKey ? { chain: chainKey, chain_supported: cOk, chain_p50_ms: cP50 } : {}),
      reasons, docs_url: r.docs_url ?? null, pricing_url: r.pricing_url ?? null, provider_url: `${base}/providers/${r.slug}/`,
    };
  });
  scored.sort((a, b) => {
    if (priority === "cost") {
      const ca = a.has_paid_tier && a.effective_usd_per_1m_mix !== null;
      const cb = b.has_paid_tier && b.effective_usd_per_1m_mix !== null;
      if (ca !== cb) return Number(cb) - Number(ca);
    }
    if ((priority === "latency" || priority === "freshness") && a.measured_in_public_tier !== b.measured_in_public_tier) {
      return Number(b.measured_in_public_tier) - Number(a.measured_in_public_tier);
    }
    return b.recommendation_score - a.recommendation_score || a.provider.localeCompare(b.provider);
  });
  return {
    api_url: boardUrl, pricing_api_url: pricingDoc ? `${base}/api/v1/pricing.json` : null,
    snapshot_timestamp_utc: lb.snapshot_timestamp_utc ?? null, priority, region: city, chain: chainKey,
    require_paid_sla: Boolean(requirePaidSla), ...prof, weights,
    total_candidates: scored.length, recommendations: scored.slice(0, limit),
  };
}

export async function compareCommercialPair({ src, fetchJson, HttpError, doc, boardUrl, providerA, providerB }) {
  const pubRows = Array.isArray(doc?.providers) ? doc.providers : [];
  let pricingDoc = null;
  const loadPricing = async () => {
    if (pricingDoc !== null) return pricingDoc;
    try { pricingDoc = await fetchJson(src, "/api/v1/pricing.json"); } catch { pricingDoc = {}; }
    return pricingDoc;
  };
  const resolveSlug = async (q) => {
    const k = norm(q);
    const hitPub = pubRows.find((r) => norm(r.provider) === k || norm(r.slug) === k);
    if (hitPub) return slugify(hitPub.slug || hitPub.provider);
    const pd = await loadPricing();
    const hitPr = (pd?.providers || []).find((r) => norm(r.provider) === k || norm(r.slug) === k || norm(r.pricing_key) === k);
    return hitPr ? slugify(hitPr.slug || hitPr.provider) : slugify(q);
  };
  const [sa, sb] = await Promise.all([resolveSlug(providerA), resolveSlug(providerB)]);
  if (!sa || !sb) throw new Error("two provider names are required");
  if (sa === sb) throw new Error(`"${providerA}" and "${providerB}" resolve to the same provider`);
  const slug = sa <= sb ? `${sa}-vs-${sb}` : `${sb}-vs-${sa}`;
  const path = `/api/v1/compare/${slug}.json`;
  let published = null;
  try {
    published = await fetchJson(src, path);
  } catch (err) {
    if (!(err instanceof HttpError && err.status === 404)) throw err;
    const pd = await loadPricing();
    const avail = [...new Set([...pubRows.map((r) => r.provider), ...(pd?.providers || []).map((r) => r.provider)].filter(Boolean))];
    throw new Error(`comparison "${slug}" not found; available providers: ${avail.join(", ")}`);
  }
  const provs = (Array.isArray(published.providers) ? published.providers : []).slice(0, 2).map((p, idx) => ({
    role: idx === 0 ? "a" : "b", provider: p.name || p.provider, slug: p.slug || slugify(p.name || p.provider),
    rank: p.rank ?? null, rank_status: p.rank_status ?? "provisional", provisional: Boolean(p.provisional),
  }));
  return {
    schema_version: published.schema_version ?? 1, tier: published.tier ?? doc?.tier ?? "public",
    benchmark_scope: published.benchmark_scope ?? "pricing_and_capabilities",
    generated_at_utc: published.generated_at_utc ?? doc?.generated_at_utc ?? null,
    snapshot_timestamp_utc: published.snapshot_timestamp_utc ?? doc?.snapshot_timestamp_utc ?? null,
    providers: provs, answer_summary: published.answer_summary ?? null,
    pricing: published.pricing ?? null, markdown_url: published.markdown_url ?? `/api/v1/compare/${slug}.md`,
    mode: "published", api_url: `${src.base}${path}`,
    pair: { slug, a: provs[0]?.provider ?? sa, b: provs[1]?.provider ?? sb, requested: [providerA, providerB], html_url: `/compare/${slug}/` },
    comparison: published,
    source: { compare_url: `${src.base}${path}`, leaderboard_url: boardUrl, fallback_reason: null },
  };
}
