"""Offline contract tests for the v2 static site (HTML/SVG) and AI-first renderers."""

from __future__ import annotations

import gzip
import html
import json
import pathlib
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import build_site as site_gen  # noqa: E402
import check_neutrality as gate  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
import serve_preview  # noqa: E402

HUBS = ["Frankfurt", "Ashburn", "San Jose", "Singapore", "Tokyo", "Seoul", "Sydney", "Sao Paulo"]
XSS_NAME = 'Evil</script><img src=x onerror=alert(1)>|Co'


def _cmd(host: str) -> str:
    return (
        "curl -sS -w ' total=%{time_total}s\\n' -H 'Content-Type: application/json' "
        f"-d '{{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_blockNumber\",\"params\":[]}}' 'https://{host}/eth'"
    )


def _row(rank: int, name: str, base: float, score: float, cost: float | None, host: str) -> dict:
    hubs = {c: round(base + i * 13.0, 1) for i, c in enumerate(HUBS)}
    vals = sorted(hubs.values())
    return {
        "rank": rank,
        "provider": name,
        "tier": "public",
        "score_6d": score,
        "scores": {"latency": score + 2, "freshness": score - 1, "total_freshness": score, "consistency": score - 3,
                   "reliability": score + 1, "efficiency": score - 2},
        "global_hub_avg_ms": round(sum(vals) / len(vals), 1),
        "global_hub_p50_ms": round((vals[3] + vals[4]) / 2, 1),
        "total_data_freshness_ms": base * 3,
        "reliability_pct": 99.95 - rank / 10,
        "cost_usd_per_1m_cu": cost,
        "hubs_ms": hubs,
        "verify_curl": _cmd(host),
    }


def build_lb() -> dict:
    providers = [
        _row(1, "Alpha Nodes", 8.0, 91.4, 12.0, "rpc.alpha.example.com"),
        _row(2, "Bravo RPC", 15.0, 84.2, 4.0, "rpc.bravo.example.com"),
        _row(3, "Charlie Cloud", 30.0, 71.0, 9.0, "rpc.charlie.example.com"),
        _row(4, XSS_NAME, 60.0, 55.5, 2.5, "rpc.evil.example.com"),
    ]
    return {
        "schema_version": 1,
        "tier": "public",
        "generated_at_utc": "2026-12-18T06:00:00Z",
        "snapshot_timestamp_utc": "2026-12-18T05:43:00Z",
        "methodology": {"hubs": HUBS, "probe_policy": "zero provider-colocated probes"},
        "providers": providers,
        "real_workload": {
            "deep_archive": {"Alpha Nodes": {"success_pct": 99.6, "oldest_block": 46147, "samples": 240},
                             "Bravo RPC": {"success_pct": 87.5, "oldest_block": 12000000, "samples": 240}},
            "get_logs": {"Alpha Nodes": {"max_block_span": 10000, "backfill_1m_seconds": 812.4, "backfill_1m_usd": 1.85},
                         "Bravo RPC": {"max_block_span": 2000, "backfill_1m_seconds": 2410.0, "backfill_1m_usd": 0.6}},
            "chain_coverage": {"Alpha Nodes": {"eth": True, "base": True, "arbitrum": True},
                               "Bravo RPC": {"eth": True, "base": False, "arbitrum": True}},
        },
        "freshness_race_eu": {"eth_mainnet_samples": [
            {"block": 26655273, "leader": "Bravo RPC", "deltas_ms": {"Bravo RPC": 0, "Alpha Nodes": 9, "Charlie Cloud": 2060}},
            {"block": 26655274, "leader": "Alpha Nodes", "deltas_ms": {"Alpha Nodes": 0, "Bravo RPC": 14}, "slot_timestamp": 1797000000},
        ]},
        "probes_status": [
            {"city": c, "cloud": "DigitalOcean" if i % 2 else "Vultr", "region": f"r-{i}", "asn": f"AS{14061 + i}",
             "last_heartbeat_utc": "2026-12-18T05:42:30Z", "ntp_drift_ms": [0.4, -1.2, 3.1, 7.5, 0.9, -0.3, 62.0, 1.1][i],
             "status": "degraded" if c == "Sydney" else "healthy"}
            for i, c in enumerate(HUBS)
        ],
    }


def _non_pareto_svgs_only(test: unittest.TestCase, fragment: str) -> None:
    """Public view: no Pareto chart; the only SVGs allowed are 6-dim stacked bars and aria-hidden decorative icons."""
    for needle in ("data-pareto=", 'class="pareto-front-line"', 'class="pareto-svg"'):
        test.assertNotIn(needle, fragment, needle)
    for tag in re.findall(r"<svg\b[^>]*>", fragment):
        ok = any(k in tag for k in ('class="stack-svg"', 'class="brand-logo"', 'class="provider-badge"',
                                    'class="chain-badge"', 'class="chart-svg pricing-svg"', 'aria-hidden="true"'))
        test.assertTrue(ok, tag)


class TestRenderHtml(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()

    def test_heat_class_boundaries(self) -> None:
        self.assertEqual(rh.heat_class(None), "cell-na")
        self.assertEqual(rh.heat_class(20), "cell-green")
        self.assertEqual(rh.heat_class(20.1), "cell-yellow")
        self.assertEqual(rh.heat_class(80), "cell-yellow")
        self.assertEqual(rh.heat_class(80.5), "cell-red")

    def test_index_contract(self) -> None:
        import render_seo_pages as seo  # noqa: E402
        paid = build_lb()
        paid["tier"] = "paid"
        full = rh.render_index_html(self.lb, paid_lb=paid)
        pub, paid_div = full.split('id="tier-paid"', 1)[0], full.split('id="tier-paid"', 1)[1]
        # Public home keeps #tier-paid compact (linking to dedicated /paid/) so / stays under 28 KiB gzip.
        _non_pareto_svgs_only(self, pub)
        self.assertIn("pareto-public-note", pub)
        self.assertIn("href='/paid/'", paid_div)
        paid_page = seo.render_paid_index_html(paid)
        for needle in ("<svg", 'data-pareto="front"', "pareto-front-line"):
            self.assertIn(needle, paid_page, needle)
        out = rh.render_index_html(self.lb)
        for needle in ("real-workload", "Deep Archive Success",
                       "Multi-Chain Coverage Matrix", "application/ld+json", "ItemList", "data-cmd=",
                       'onclick="copyCmd(this)"', "Transparency Disclosure", "zero provider-colocated probes",
                       'id="tier-public"', 'id="tier-paid"', "Paid Tier is a strictly separate view",
                       "Live Head Freshness Race", "6-Dim Score", "/compare/"):
            self.assertIn(needle, out, needle)
        for href in ("/status/", "/llms.txt", "/llms-full.txt", "/api/v1/leaderboard.json", "/api/v1/leaderboard.md",
                     "/api/v1/workloads.json", "/api/v1/evidence/latest.jsonl"):
            self.assertIn(f'href="{href}"', out)
        self.assertNotIn('href="/status.html"', out)
        self.assertNotIn("onclick=\"copyCmd('", out)
        self.assertNotIn("<img src=x", out)
        self.assertIn("&lt;img src=x", out)
        self.assertIn(f'href="/compare/{ai.compare_slug("Alpha Nodes", "Bravo RPC")}/"', out)
        ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', out, re.DOTALL)
        assert ld is not None
        doc = json.loads(ld.group(1))
        types = {n["@type"] for n in doc["@graph"]}
        self.assertTrue({"Dataset", "ItemList", "Organization", "WebSite", "SoftwareApplication", "FAQPage"} <= types)
        item_list = next(n for n in doc["@graph"] if n.get("@type") == "ItemList")
        self.assertEqual(len(item_list["itemListElement"]), 4)
        for cmd in (r["verify_curl"] for r in self.lb["providers"]):
            self.assertIn(f'data-cmd="{html.escape(cmd, quote=True)}"', out)

    def test_reproduction_faq_matches_json_ld_and_keeps_package_identity(self) -> None:
        out = rh.render_index_html(self.lb)
        graph = json.loads(re.search(r'<script type="application/ld\+json">(.*?)</script>', out, re.S).group(1))["@graph"]
        app = next(n for n in graph if n.get("@id", "").endswith("/#cli"))
        self.assertEqual(app["name"], "@rpcvitals/cli")
        self.assertNotIn("downloadUrl", app)
        faq = next(n for n in graph if n["@type"] == "FAQPage")
        question = next(q for q in faq["mainEntity"] if "reproduce or challenge a result" in q["name"])
        answer = question["acceptedAnswer"]["text"]
        visible = re.search(rf'<summary>{re.escape(question["name"])}</summary><p>(.*?)</p>', out, re.S)
        self.assertIsNotNone(visible)
        self.assertEqual(html.unescape(visible.group(1)), answer)
        for cmd in ("top", "compare alpha-nodes bravo-rpc", "verify alpha-nodes"):
            self.assertIn(f"npx -y -p github:rpcvitals/rpcvitals rpcvitals {cmd}", answer)

    def test_github_cli_examples_across_seo_pages(self) -> None:
        prefix = "npx -y -p github:rpcvitals/rpcvitals rpcvitals "
        self.lb["multichain_matrix"] = {"eth": {"Alpha Nodes": 12}}
        pages = {
            "home": (rh.render_index_html(self.lb), ["top"]),
            "methodology": (rh.render_methodology_html(self.lb), [
                "top --limit 10", "compare alpha-nodes bravo-rpc", "workloads --chain eth",
                "verify alpha-nodes", "evidence --limit 10"]),
            "workloads": (rh.render_real_workload_html(self.lb), ["workloads --chain eth"]),
            "provider": (rh.render_provider_html(self.lb, self.lb["providers"][1]), ["verify bravo-rpc", "top --limit 10"]),
            "chain": (rh.render_chain_html(self.lb, "eth"), ["workloads --chain eth"]),
        }
        for name, (page, commands) in pages.items():
            with self.subTest(page=name):
                self.assertIsNone(re.search(r"\bnpx\b", page.replace(prefix, "")))
                for cmd in commands:
                    self.assertIn(prefix + cmd, page)

    def test_cli_examples_only_target_published_data(self) -> None:
        prefix = "npx -y -p github:rpcvitals/rpcvitals rpcvitals "
        excluded = {"provider": "Delta", "slug": "delta", "endpoint_kind": "keyed"}
        self.lb["excluded_providers"] = [excluded]
        page = rh.render_provider_html(self.lb, excluded)
        self.assertIn(prefix + "pricing", page)
        self.assertNotIn(prefix + "verify delta", page)
        self.assertNotIn(prefix + "compare delta", page)
        chain = rh.render_chain_html(self.lb, "eth")
        self.assertIn(prefix + "workloads", chain)
        self.assertNotIn(prefix + "workloads --chain", chain)

    def test_index_paid_tier_isolated(self) -> None:
        paid = build_lb()
        paid["tier"] = "paid"
        paid["providers"] = [dict(paid["providers"][0], provider="Paid Only Zulu")]
        out = rh.render_index_html(self.lb, paid_lb=paid)
        pub_div = out.split('id="tier-public"', 1)[1].split('id="tier-paid"', 1)[0]
        paid_div = out.split('id="tier-paid"', 1)[1]
        self.assertNotIn("Paid Only Zulu", pub_div)
        self.assertIn("Paid Only Zulu", paid_div)
        self.assertNotIn("Paid Tier is a strictly separate view", out)

    def test_index_empty_workload_state(self) -> None:
        import render_seo_pages as seo  # noqa: E402
        lb = build_lb()
        del lb["real_workload"]
        paid = build_lb()
        paid["tier"] = "paid"
        for r in paid["providers"]:
            r["cost_usd_per_1m_cu"] = None
        out = rh.render_index_html(lb, paid_lb=paid)
        self.assertIn("No Real-Workload samples in this snapshot yet", out.split('id="tier-paid"', 1)[0])
        paid_page = seo.render_paid_index_html(paid)
        # No verified price: every provider is labelled unpriced, none is placed on the frontier.
        self.assertEqual(paid_page.count('data-pareto="unpriced"'), len(paid["providers"]))
        self.assertNotIn('data-pareto="front"', paid_page)

    def test_pareto_front_and_svg(self) -> None:
        pts = [{"name": "a", "x": 10.0, "y": 12.0}, {"name": "b", "x": 20.0, "y": 4.0},
               {"name": "c", "x": 30.0, "y": 9.0}, {"name": "d", "x": 50.0, "y": 2.5}]
        self.assertEqual([p["name"] for p in rh.pareto_front(pts)], ["a", "b", "d"])
        svg = rh.render_pareto_svg(self.lb["providers"])
        self.assertTrue(svg.startswith("<svg") and svg.endswith("</svg>"))
        self.assertEqual(svg.count('data-pareto="front"'), 3)
        self.assertEqual(svg.count('data-pareto="dominated"'), 1)
        self.assertIn("$/1M CU", svg)
        for name in ("Alpha Nodes", "Bravo RPC", "Charlie Cloud"):
            self.assertIn(f">{name}</text>", svg)
        self.assertNotIn("<img", svg)

    def test_compare_page_escapes_and_highlights(self) -> None:
        a, evil = self.lb["providers"][0], self.lb["providers"][3]
        out = rh.render_compare_html(self.lb, a, evil)
        self.assertNotIn("<img src=x", out)
        self.assertNotIn("</script><img", out)
        self.assertIn("Evil&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;", out)
        self.assertIn("Alpha Nodes", out)
        self.assertIn("6-Dim Score Breakdown", out)
        self.assertIn("Real-Workload Comparison", out)
        self.assertIn("class='cell-green win'", out)
        self.assertEqual(out.count('onclick="copyCmd(this)"'), 2)
        self.assertIn(f'data-cmd="{html.escape(evil["verify_curl"], quote=True)}"', out)
        self.assertNotIn("onclick=\"copyCmd('", out)
        self.assertIn('href="/"', out)
        self.assertIn("Transparency Disclosure", out)
        self.assertIn("zero provider-colocated probes", out)
        for city in HUBS:
            self.assertIn(f"<strong>{city}</strong>", out)

    def test_status_page(self) -> None:
        out = rh.render_status_html(self.lb)
        for city in HUBS:
            self.assertIn(f"<strong>{city}</strong>", out)
        self.assertIn("Seoul", out)
        self.assertIn("NTP Drift", out)
        self.assertIn("+62 ms", out)
        self.assertIn("-1.2 ms", out)
        self.assertIn("AS14066", out)
        self.assertIn(f"{len(HUBS) - 1}/{len(HUBS)} probes healthy", out)
        self.assertIn("Transparency Disclosure", out)
        self.assertIn("zero provider-colocated probes", out)

    def test_status_page_without_probe_data_lists_hubs(self) -> None:
        lb = build_lb()
        del lb["probes_status"]
        out = rh.render_status_html(lb)
        self.assertIn(f"0/{len(HUBS)} probes healthy", out)
        self.assertIn("<strong>Seoul</strong>", out)


class TestRenderAi(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()

    def test_slugify_and_compare_slug(self) -> None:
        self.assertEqual(ai.slugify_provider("Bravo RPC"), "bravo-rpc")
        self.assertEqual(ai.slugify_provider("Ünïcode  Nodes!"), "unicode-nodes")
        self.assertEqual(ai.slugify_provider("***"), "provider")
        self.assertEqual(ai.compare_slug("Bravo RPC", "Alpha Nodes"), "alpha-nodes-vs-bravo-rpc")
        self.assertEqual(ai.compare_slug("Alpha Nodes", "Bravo RPC"), "alpha-nodes-vs-bravo-rpc")

    def test_leaderboard_md(self) -> None:
        md = ai.render_leaderboard_md(self.lb)
        self.assertIn("| #1 | **Alpha Nodes** | 91.4 |", md)
        self.assertIn("Global E2E Latency (score)", md)
        self.assertIn("| Seoul |", md)
        self.assertIn("## 3. Real-Workload Track", md)
        self.assertIn("## 4. Live Head Freshness Race", md)
        self.assertIn("\\|Co", md)
        self.assertNotIn("<img src=x onerror=alert(1)>|Co", md.replace("\\|", "#"))

    def test_workloads_md(self) -> None:
        md = ai.render_workloads_md(self.lb)
        self.assertIn("Real-Workload Track", md)
        self.assertIn("| Alpha Nodes | 99.6% | 46,147 | 10,000 | 812.4 s | $1.85 |", md)
        self.assertIn("| Provider | arbitrum | base | eth |", md)
        self.assertIn("| Bravo RPC | yes | - | yes |", md)
        empty = build_lb()
        del empty["real_workload"]
        self.assertIn("No Real-Workload samples", ai.render_workloads_md(empty))

    def test_llms_txt_and_full(self) -> None:
        txt = ai.render_llms_txt(self.lb)
        self.assertIn("Neutrality & Disclosure", txt)
        self.assertIn("zero provider-colocated probes", txt)
        for path, _ in ai.MACHINE_ENDPOINTS:
            self.assertIn(f"`{path}`", txt)
        self.assertIn("/api/v1/evidence/latest.jsonl", txt)
        full = ai.render_llms_full_txt(self.lb, ai.render_leaderboard_md(self.lb), ai.render_workloads_md(self.lb))
        self.assertTrue(full.startswith(txt))
        self.assertIn("Reproducible Local Verification Commands", full)
        self.assertIn("RPCVitals — Real-Workload Track", full)

    def test_compare_json(self) -> None:
        a, b = self.lb["providers"][0], self.lb["providers"][1]
        cj = ai.render_compare_json(self.lb, a, b)
        json.dumps(cj)
        self.assertEqual(cj["slug"], "alpha-nodes-vs-bravo-rpc")
        self.assertEqual(cj["html_url"], "/compare/alpha-nodes-vs-bravo-rpc/")
        self.assertEqual([p["name"] for p in cj["providers"]], ["Alpha Nodes", "Bravo RPC"])
        self.assertEqual(len(cj["hubs"]), len(HUBS))
        self.assertEqual(cj["hub_wins"], {"Alpha Nodes": len(HUBS), "Bravo RPC": 0})
        self.assertEqual(cj["hubs"][0]["delta_ms"], -7.0)
        self.assertEqual(len(cj["dimensions"]), 6)
        # Full 6-dim scoring is active on both Public and Paid tiers (Efficiency & Value 10%).
        self.assertEqual(sum(d["weight_pct"] for d in cj["dimensions"]), 100)
        eff = next(d for d in cj["dimensions"] if d["key"] == "efficiency")
        self.assertEqual(eff["weight_pct"], 10)
        self.assertNotIn("public_excluded", eff)
        self.assertEqual((eff["a"], eff["b"]), (a["scores"]["efficiency"], b["scores"]["efficiency"]))
        self.assertTrue(all("public_excluded" not in d for d in cj["dimensions"]))
        paid_cj = ai.render_compare_json(dict(self.lb, tier="paid"), a, b)
        self.assertEqual(sum(d["weight_pct"] for d in paid_cj["dimensions"]), 100)
        paid_eff = next(d for d in paid_cj["dimensions"] if d["key"] == "efficiency")
        self.assertEqual(paid_eff["weight_pct"], 10)
        self.assertNotIn("public_excluded", paid_eff)
        self.assertEqual(paid_eff["a"], a["scores"]["efficiency"])
        summary = {m["key"]: m["winner"] for m in cj["summary"]}
        self.assertEqual(summary["score_6d"], "Alpha Nodes")
        self.assertEqual(summary["global_hub_avg_ms"], "Alpha Nodes")
        wl = {m["key"]: m["winner"] for m in cj["real_workload"]}
        self.assertEqual(wl["success_pct"], "Alpha Nodes")
        self.assertEqual(wl["backfill_1m_usd"], "Bravo RPC")
        self.assertEqual(wl["chains_covered"], "Alpha Nodes")
        self.assertEqual(cj["verify"]["Bravo RPC"], b["verify_curl"])

    def test_cf_headers(self) -> None:
        hdr = ai.render_cf_headers()
        self.assertIn("Strict-Transport-Security: max-age=31536000; includeSubDomains; preload", hdr)
        self.assertIn("X-Content-Type-Options: nosniff", hdr)
        self.assertIn("Referrer-Policy: strict-origin-when-cross-origin", hdr)
        self.assertIn("default-src 'none'", hdr)
        self.assertIn("frame-ancestors 'none'", hdr)
        self.assertNotIn("'unsafe-inline'", hdr)
        self.assertNotIn("'unsafe-eval'", hdr)
        cache = "Cache-Control: public, max-age=60, s-maxage=300, stale-while-revalidate=300"
        body = "\n".join(line for line in hdr.splitlines() if not line.startswith("#"))
        blocks = {b.strip("\n").split("\n", 1)[0]: b.strip("\n") for b in body.split("\n\n") if b.strip()}
        for path in ("/", "/index.html", "/status/", "/compare/*", "/methodology/*", "/real-workload/*"):
            self.assertIn(cache, blocks[path], path)
        self.assertEqual(blocks["/api/*"].split("\n"), [
            "/api/*", "  Cache-Control: public, max-age=0, must-revalidate", "  Cloudflare-CDN-Cache-Control: no-store",
            "  Access-Control-Allow-Origin: *"])
        self.assertNotIn("Cache-Control", blocks["/api/v1/evidence/*"])  # inherits /api/*; Pages joins duplicates
        self.assertIn("max-age=86400", blocks["/og/*"])
        self.assertNotIn("Cache-Control", blocks["/*"].split("\n", 1)[1])

    def test_csp_hashes_match_rendered_inline_assets(self) -> None:
        import base64, hashlib

        def independent_sha256(content: str) -> str:
            return "'sha256-" + base64.b64encode(hashlib.sha256(content.encode("utf-8")).digest()).decode("ascii") + "'"

        hdr = ai.render_cf_headers()
        for page in (rh.render_index_html(self.lb), rh.render_status_html(self.lb),
                     rh.render_compare_html(self.lb, self.lb["providers"][0], self.lb["providers"][1])):
            scripts = re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
            styles = re.findall(r"<style>(.*?)</style>", page, re.DOTALL)
            self.assertEqual(len(scripts), 1)
            self.assertEqual(len(styles), 1)
            self.assertIn(independent_sha256(scripts[0]), hdr)
            self.assertIn(independent_sha256(styles[0]), hdr)
            specs = re.findall(r'<script type="speculationrules">(.*?)</script>', page, re.DOTALL)
            self.assertEqual(len(specs), 1)
            self.assertIn(independent_sha256(specs[0]), hdr)
            for handler in set(re.findall(r'onclick="([^"]*)"', page)):
                self.assertIn(independent_sha256(handler), hdr)
            self.assertNotIn(" style=", page)

    def test_cf_redirects(self) -> None:
        red = ai.render_cf_redirects()
        # Pages _redirects only matches paths: host canonicalization lives in Cloudflare Bulk Redirects.
        self.assertIn("Bulk Redirects", red)
        self.assertNotIn(":splat", red)
        for line in red.splitlines():
            if line and not line.startswith("#"):
                self.assertTrue(line.startswith("/"), line)
                parts = line.split()
                self.assertEqual(len(parts), 3, line)
                self.assertIn(parts[2], {"301", "302"})
                self.assertNotEqual(parts[0], parts[1])


class TestNeutralityGateOnArtifacts(unittest.TestCase):
    def test_rendered_dist_passes_gate(self) -> None:
        lb = build_lb()
        a, b = lb["providers"][0], lb["providers"][1]
        with tempfile.TemporaryDirectory() as td:
            dist = pathlib.Path(td)
            api = dist / "api" / "v1"
            cmp_dir = dist / "compare" / ai.compare_slug(a["provider"], b["provider"])
            for d in (api / "compare", cmp_dir, dist / "status"):
                d.mkdir(parents=True, exist_ok=True)
            md, wl = ai.render_leaderboard_md(lb), ai.render_workloads_md(lb)
            files = {
                dist / "index.html": rh.render_index_html(lb),
                dist / "status" / "index.html": rh.render_status_html(lb),
                cmp_dir / "index.html": rh.render_compare_html(lb, a, b),
                dist / "llms.txt": ai.render_llms_txt(lb),
                dist / "llms-full.txt": ai.render_llms_full_txt(lb, md, wl),
                api / "leaderboard.md": md,
                api / "workloads.md": wl,
                api / "compare" / f"{cmp_dir.name}.json": json.dumps(ai.render_compare_json(lb, a, b), indent=2),
                dist / "_headers": ai.render_cf_headers(),
                dist / "_redirects": ai.render_cf_redirects(),
            }
            for path, body in files.items():
                path.write_text(body, encoding="utf-8")
            violations: list = []
            gate._check_policy_and_dist_disclosure(REPO_ROOT, dist, violations)
            self.assertEqual([], [f"{v.rule_id} {v.path}:{v.line} {v.detail}" for v in violations])
            for page in (dist / "status" / "index.html", cmp_dir / "index.html"):
                txt = page.read_text(encoding="utf-8")
                self.assertIn("Transparency Disclosure", txt)
                self.assertIn("zero provider-colocated probes", txt)


class TestServePreview(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._td = tempfile.TemporaryDirectory()
        cls.dist = pathlib.Path(cls._td.name) / "dist"
        baseline = REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
        cls.lb = site_gen.build_site(baseline, cls.dist, REPO_ROOT / "config" / "providers.example.json")
        cls.server = serve_preview.PreviewServer(cls.dist, "127.0.0.1", 0, quiet=True)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        cls._td.cleanup()

    def _get(self, path: str, encoding: str | None = "gzip", method: str = "GET"):
        req = urllib.request.Request(self.base + path, method=method)
        if encoding is not None:
            req.add_header("Accept-Encoding", encoding)
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.headers, resp.read()

    def _assert_secure(self, headers) -> None:
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Cache-Control"], "public, max-age=60")

    def test_gzip_index_and_leaderboard_roundtrip(self) -> None:
        for path, disk, ctype in (("/", "index.html", "text/html"),
                                  ("/api/v1/leaderboard.json", "api/v1/leaderboard.json", "application/json")):
            status, headers, body = self._get(path)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Content-Encoding"], "gzip")
            self.assertEqual(headers["Vary"], "Accept-Encoding")
            self.assertTrue(headers["Content-Type"].startswith(ctype))
            self.assertEqual(int(headers["Content-Length"]), len(body))
            self._assert_secure(headers)
            self.assertEqual(gzip.decompress(body), (self.dist / disk).read_bytes())
        doc = json.loads(gzip.decompress(self._get("/api/v1/leaderboard.json")[2]))
        self.assertEqual(len(doc["providers"]), len(self.lb["providers"]))

    def test_identity_encoding_directory_index_and_head(self) -> None:
        a, b = site_gen.compare_pairs(self.lb)[0]
        slug = ai.compare_slug(str(a.get("provider")), str(b.get("provider")))
        status, headers, body = self._get(f"/compare/{slug}/", encoding=None)
        self.assertEqual(status, 200)
        self.assertIsNone(headers["Content-Encoding"])
        self._assert_secure(headers)
        self.assertEqual(body, (self.dist / "compare" / slug / "index.html").read_bytes())
        status, headers, body = self._get("/llms.txt", encoding="gzip;q=0", method="HEAD")
        self.assertEqual((status, body), (200, b""))
        self.assertIsNone(headers["Content-Encoding"])
        self.assertEqual(int(headers["Content-Length"]), (self.dist / "llms.txt").stat().st_size)

    def test_uncached_fallback_and_missing_path(self) -> None:
        status, headers, body = self._get("/_headers", encoding=None)
        self.assertEqual(status, 200)
        self._assert_secure(headers)
        self.assertEqual(body, (self.dist / "_headers").read_bytes())
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/does-not-exist.json")
        self.assertEqual(ctx.exception.code, 404)
        ctx.exception.close()

    def test_accepts_gzip_parsing(self) -> None:
        self.assertTrue(serve_preview.accepts_gzip("br, GZIP;q=0.5"))
        self.assertTrue(serve_preview.accepts_gzip("gzip"))
        self.assertFalse(serve_preview.accepts_gzip("gzip;q=0"))
        self.assertFalse(serve_preview.accepts_gzip("deflate, br"))
        self.assertFalse(serve_preview.accepts_gzip(None))

if __name__ == "__main__":
    unittest.main()
