#!/usr/bin/env python3
"""Contract tests for Agent-Friendly SEO, discovery manifests, decision MCP tools,
Markdown content negotiation, and full 28-pair commercial comparison matrix."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site"))

import build_site  # noqa: E402
import render_ai as ai  # noqa: E402


class TestAgentSeoDiscovery(unittest.TestCase):
    def test_full_site_build_emits_agent_manifests_and_28_compare_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "dist"
            build_site.build_site(ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json", out, None)

            # 1. Discovery manifests
            mcp_doc = json.loads((out / ".well-known" / "mcp.json").read_text("utf-8"))
            self.assertEqual(mcp_doc["auth"]["type"], "none")
            self.assertEqual(len(mcp_doc["tools"]), 6)
            self.assertEqual(len(mcp_doc["resources"]), 4)
            self.assertTrue(mcp_doc["endpoint"].endswith("/mcp"))

            agent_doc = json.loads((out / ".well-known" / "agent.json").read_text("utf-8"))
            self.assertEqual(agent_doc["authentication"]["schemes"], ["none"])
            self.assertGreaterEqual(len(agent_doc["skills"]), 4)

            openapi = json.loads((out / "openapi.json").read_text("utf-8"))
            self.assertEqual(openapi["openapi"], "3.1.0")
            for p in ("/api/v1/leaderboard.json", "/api/v1/pricing.json", "/api/v1/compare/{slug}.md", "/mcp"):
                self.assertIn(p, openapi["paths"])

            # 2. llms.txt & llms-full.txt inline pricing table
            llms = (out / "llms.txt").read_text("utf-8")
            self.assertIn("## Published Effective Pricing & Monthly TCO", llms)
            self.assertIn("Standard Mix (USD per 1M)", llms)
            self.assertIn("/.well-known/mcp.json", llms)
            self.assertIn("/openapi.json", llms)
            self.assertIn("Accept: text/markdown", llms)

            # 3. robots.txt explicit AI crawler allow + _headers RFC 8288 Link
            robots = (out / "robots.txt").read_text("utf-8")
            for bot in ("OAI-SearchBot", "ChatGPT-User", "Claude-SearchBot", "PerplexityBot", "Google-Extended"):
                self.assertIn(f"User-agent: {bot}", robots)
            self.assertIn("User-agent: *\nAllow: /", robots)

            headers = (out / "_headers").read_text("utf-8")
            self.assertIn('rel="describedby"; type="text/markdown"', headers)
            self.assertIn('rel="service-desc"; type="application/json"', headers)
            self.assertIn("/.well-known/*", headers)
            h_body = "\n".join(line for line in headers.splitlines() if not line.startswith("#"))
            h_blocks = {b.strip("\n").split("\n", 1)[0]: b.strip("\n") for b in h_body.split("\n\n") if b.strip()}
            for p in ("/", "/index.html", "/pricing/*", "/real-workload/*", "/compare/*"):
                self.assertIn("Cloudflare-CDN-Cache-Control: no-store", h_blocks[p], p)
                self.assertIn("Vary: Accept", h_blocks[p], p)

            # 4. Full 28-pair comparison matrix (HTML + JSON + MD + OG PNG)
            cmp_dirs = [p for p in (out / "compare").iterdir() if p.is_dir()]
            self.assertEqual(len(cmp_dirs), 28)
            for d in cmp_dirs:
                slug = d.name
                self.assertTrue((d / "index.html").is_file())
                self.assertTrue((out / "api" / "v1" / "compare" / f"{slug}.json").is_file())
                self.assertTrue((out / "api" / "v1" / "compare" / f"{slug}.md").is_file())
                self.assertTrue((out / "og" / "compare" / f"{slug}.png").is_file())

            # Spot-check a commercial-only pair: never fabricates keyless latency, includes pricing + FAQPage
            commercial_slug = next(
                d.name for d in cmp_dirs
                if json.loads((out / "api" / "v1" / "compare" / f"{d.name}.json").read_text("utf-8"))["benchmark_scope"]
                == "pricing_and_capabilities"
            )
            cj = json.loads((out / "api" / "v1" / "compare" / f"{commercial_slug}.json").read_text("utf-8"))
            self.assertTrue(cj["answer_summary"])
            self.assertTrue(cj["markdown_url"].endswith(".md"))
            md = (out / "api" / "v1" / "compare" / f"{commercial_slug}.md").read_text("utf-8")
            self.assertIn("Published Pricing & Monthly TCO Comparison", md)
            html_doc = (out / "compare" / commercial_slug / "index.html").read_text("utf-8")
            self.assertIn("Key Takeaway (Citation-Ready)", html_doc)
            self.assertIn('"@type":"FAQPage"', html_doc.replace(" ", ""))

            # 5. L1 SEO Gate (SEO-01..SEO-10) must pass with 0 violations on the full 28-pair build
            proc = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "check_seo.py"), "--dist", str(out)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)

    def test_mcp_pricing_recommend_resources_and_markdown_middleware(self) -> None:
        script = r"""
import assert from "node:assert/strict";
import { dispatch, listTools, listResources } from "./packages/cli-mcp/bin/rpcvitals-mcp.mjs";
import { onRequest, wantsMarkdown, markdownAssetForPath } from "./functions/_middleware.js";

const lb = {
  tier: "public",
  snapshot_timestamp_utc: "2026-12-20T00:00:00Z",
  methodology: { hubs: ["Frankfurt", "Newark"] },
  providers: [
    { provider: "Alpha", slug: "alpha", rank: 1, score_6d: 88.0, global_hub_p50_ms: 25.0, total_data_freshness_ms: 80.0, hubs_ms: { Frankfurt: 20.0, Newark: 30.0 } },
    { provider: "Beta", slug: "beta", rank: 2, score_6d: 72.0, global_hub_p50_ms: 45.0, total_data_freshness_ms: 140.0, hubs_ms: { Frankfurt: 40.0, Newark: 50.0 } },
  ],
};
const pricing = {
  snapshot_timestamp_utc: "2026-12-20T00:00:00Z",
  verified_at: "2026-12-20",
  standard_mix_weights: { eth_call: 0.4, eth_blockNumber: 0.3, eth_getLogs: 0.2, archive_read: 0.1 },
  workload_presets: {
    defi_bot: { label: "DeFi Bot", monthly_reqs_m: 50, mix: { eth_call: 0.5, eth_blockNumber: 0.3, eth_getLogs: 0.15, archive_read: 0.05 } },
  },
  providers: [
    { provider: "Alpha", slug: "alpha", has_paid_tier: false, verified: true, billing_unit: "None", usd_per_1m_cu: 0, effective_usd_per_1m_mix: 0, preset_monthly_usd: { defi_bot: null } },
    { provider: "Beta", slug: "beta", has_paid_tier: true, verified: true, billing_unit: "CU", usd_per_1m_cu: 0.1, eth_call_cu: 15, block_number_cu: 1, getlogs_cu_per_call: 30, archive_cu: 15, effective_usd_per_1m_mix: 1.38, usd_per_1m_getlogs: 3.0, free_included_units: 100000000, entry_base_usd_mo: 0, preset_monthly_usd: { defi_bot: 58.5 } },
    { provider: "Gamma", slug: "gamma", has_paid_tier: true, verified: true, billing_unit: "CU", usd_per_1m_cu: 0.45, eth_call_cu: 26, block_number_cu: 10, getlogs_cu_per_call: 60, archive_cu: 26, effective_usd_per_1m_mix: 12.6, usd_per_1m_getlogs: 27.0, free_included_units: 30000000, entry_base_usd_mo: 49, preset_monthly_usd: { defi_bot: 540 } },
  ],
};
const workloads = { multichain_matrix: { eth: { Alpha: 25.0, Beta: 45.0 } }, real_workload: { chain_coverage: { Beta: { eth: true } } } };
const assets = {
  "/api/v1/leaderboard.json": JSON.stringify(lb),
  "/api/v1/pricing.json": JSON.stringify(pricing),
  "/api/v1/workloads.json": JSON.stringify(workloads),
  "/api/v1/leaderboard.md": "# Leaderboard MD\n",
  "/api/v1/pricing.md": "# Pricing MD\n",
  "/api/v1/workloads.md": "# Workloads MD\n",
  "/llms.txt": "# LLMs\n",
  "/api/v1/compare/alpha-vs-beta.md": "# Alpha vs Beta MD\n",
};
const source = {
  base: "https://rpcvitals.com",
  async text(p) {
    if (!Object.hasOwn(assets, p)) throw new Error(`404 ${p}`);
    return assets[p];
  },
};

assert.equal(listTools().tools.length, 6);
assert.equal(listResources().resources.length, 4);

const pr = await dispatch(source, "tools/call", { name: "get_rpc_pricing", arguments: { profile: "defi_bot", paid_only: true } });
const prBody = JSON.parse(pr.content[0].text);
assert.equal(prBody.providers.length, 2);
assert.equal(prBody.providers[0].provider, "Beta");
assert.equal(prBody.providers[0].estimated_monthly_usd, 58.5);

const rec = await dispatch(source, "tools/call", { name: "recommend_rpc_provider", arguments: { priority: "cost", require_paid_sla: true, monthly_requests_m: 50, chain: "eth" } });
const recBody = JSON.parse(rec.content[0].text);
assert.equal(recBody.recommendations[0].provider, "Beta");
assert.equal(recBody.recommendations.every((r) => typeof r.recommendation_score === "number" && Number.isFinite(r.recommendation_score)), true);
assert.equal(recBody.recommendations.some((r) => r.provider === "Alpha"), false);

const res = await dispatch(source, "resources/read", { uri: "rpcvitals://pricing" });
assert.equal(res.contents[0].mimeType, "text/markdown");
assert.match(res.contents[0].text, /Pricing MD/);

// Middleware Accept: text/markdown negotiation
assert.equal(markdownAssetForPath("/"), "/api/v1/leaderboard.md");
assert.equal(markdownAssetForPath("/pricing/"), "/api/v1/pricing.md");
assert.equal(markdownAssetForPath("/compare/alpha-vs-beta/"), "/api/v1/compare/alpha-vs-beta.md");
assert.equal(wantsMarkdown(new Request("https://rpcvitals.com/", { headers: { accept: "text/html,application/xhtml+xml" } }), new URL("https://rpcvitals.com/")), false);
assert.equal(wantsMarkdown(new Request("https://rpcvitals.com/", { headers: { accept: "text/markdown, */*;q=0.5" } }), new URL("https://rpcvitals.com/")), true);

const ctxMd = {
  request: new Request("https://rpcvitals.com/pricing/", { headers: { accept: "text/markdown" } }),
  env: {
    ASSETS: {
      async fetch(req) {
        const p = new URL(req.url).pathname;
        return Object.hasOwn(assets, p) ? new Response(assets[p], { status: 200 }) : new Response("not found", { status: 404 });
      },
    },
  },
  async next() { return new Response("<html></html>", { headers: { "content-type": "text/html" } }); },
};
const mdRes = await onRequest(ctxMd);
assert.equal(mdRes.status, 200);
assert.match(mdRes.headers.get("content-type"), /text\/markdown/);
assert.equal(mdRes.headers.get("cloudflare-cdn-cache-control"), "no-store");
assert.equal(mdRes.headers.get("vary"), "Accept");
assert.equal(mdRes.headers.get("x-markdown-source"), "/api/v1/pricing.md");
assert.match(await mdRes.text(), /Pricing MD/);

// HTML on negotiated route also emits Cloudflare-CDN-Cache-Control: no-store + Vary: Accept
const htmlRes = await onRequest({ ...ctxMd, request: new Request("https://rpcvitals.com/pricing/", { headers: { accept: "text/html" } }) });
assert.equal(htmlRes.status, 200);
assert.equal(htmlRes.headers.get("cloudflare-cdn-cache-control"), "no-store");
assert.equal(htmlRes.headers.get("vary"), "Accept");

// MCP compare_rpc_providers supports commercial-only pairs published at /api/v1/compare/<slug>.json
assets["/api/v1/compare/delta-vs-gamma.json"] = JSON.stringify({
  schema_version: 1, kind: "compare", tier: "public", benchmark_scope: "pricing_and_capabilities",
  slug: "delta-vs-gamma", html_url: "/compare/delta-vs-gamma/", markdown_url: "/api/v1/compare/delta-vs-gamma.md",
  answer_summary: "Delta vs Gamma pricing summary",
  providers: [{ name: "Delta", slug: "delta", rank: null, rank_status: "provisional", provisional: true },
              { name: "Gamma", slug: "gamma", rank: null, rank_status: "provisional", provisional: true }],
  pricing: { Delta: { effective_usd_per_1m_mix: 10 }, Gamma: { effective_usd_per_1m_mix: 12 } },
});
const cmpRes = await dispatch(source, "tools/call", { name: "compare_rpc_providers", arguments: { provider_a: "Gamma", provider_b: "Delta" } });
assert.equal(cmpRes.isError, undefined, cmpRes.content?.[0]?.text);
const cmpBody = JSON.parse(cmpRes.content[0].text);
assert.equal(cmpBody.mode, "published");
assert.equal(cmpBody.pair.slug, "delta-vs-gamma");
assert.equal(cmpBody.providers.length, 2);
console.log("NODE_AGENT_SEO_OK");
"""
        proc = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("NODE_AGENT_SEO_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
