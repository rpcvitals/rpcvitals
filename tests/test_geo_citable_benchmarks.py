#!/usr/bin/env python3
"""Offline tests for /api/citable.json, /api/stat/<slug>.json, /benchmarks/<slug>/,
robots.txt AI crawlers, OpenAPI 3.1.0 schemas, optional DOI wiring, and middleware negotiation.
"""

from __future__ import annotations

import gzip
import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "site"))
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "tests"))

import build_site
import check_seo
import leaderboard
import pricing_model
import render_ai
import render_benchmarks
import render_citable
import site_config
from quorum_fixtures import online_probes

BASELINE = ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
CONFIG = ROOT / "config" / "providers.example.json"
CONCEPT_DOI, VERSION_DOI = "10.5281/zenodo.25637282", "10.5281/zenodo.25637283"


class GeoCitableBenchmarksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory(prefix="rpcvitals-geo-test-")
        cls.out = pathlib.Path(cls._tmp.name) / "dist"
        # The baseline measurements with a live fleet behind them: citations and spotlight charts of an active ranking.
        live = pathlib.Path(cls._tmp.name) / "live.json"
        doc = json.loads(BASELINE.read_text(encoding="utf-8"))
        fleet = online_probes(leaderboard.load_config(CONFIG), doc["timestamp_utc"])
        live.write_text(json.dumps({**doc, "probes_status": fleet}), encoding="utf-8")
        cls.lb = build_site.build_site(live, cls.out, CONFIG)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def test_citable_and_atomic_stat_endpoints(self) -> None:
        citable_path = self.out / "api" / "citable.json"
        v1_path = self.out / "api" / "v1" / "citable.json"
        self.assertTrue(citable_path.is_file())
        self.assertTrue(v1_path.is_file())
        doc = json.loads(citable_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["kind"], "citable")
        self.assertEqual(doc["license"], "CC-BY-4.0")
        self.assertEqual(doc["doi"], CONCEPT_DOI)
        self.assertEqual(doc["doi_url"], f"https://doi.org/{CONCEPT_DOI}")
        self.assertEqual(doc["asOf"], self.lb["snapshot_timestamp_utc"])
        self.assertEqual(doc["count"], 8)
        expected_slugs = {
            "rpc-standard-mix-cost", "rpc-getlogs-cost", "rpc-defi-bot-monthly-tco",
            "rpc-indexer-monthly-tco", "rpc-free-tier-coverage", "rpc-public-latency-p50",
            "rpc-ws-head-freshness", "rpc-getlogs-max-span",
        }
        self.assertEqual(set(doc["by_slug"]), expected_slugs)
        for slug in expected_slugs:
            p = self.out / "api" / "stat" / f"{slug}.json"
            self.assertTrue(p.is_file(), slug)
            st = json.loads(p.read_text(encoding="utf-8"))
            self.assertEqual(st["slug"], slug)
            self.assertTrue(st["headline"])
            self.assertTrue(st["quote"])
            self.assertEqual(st["cite"]["doi"], CONCEPT_DOI)
            self.assertEqual(st["cite"]["asOf"], self.lb["snapshot_timestamp_utc"])
            self.assertIn(f"Snapshot {st['asOf']}. DOI: https://doi.org/{CONCEPT_DOI}.", st["cite"]["text"])
            self.assertEqual(st["cite"]["license"], "CC-BY-4.0")

    def test_concept_doi_is_the_only_doi_in_the_whole_dist(self) -> None:
        site = json.loads((ROOT / "config" / "site.json").read_text(encoding="utf-8"))
        self.assertEqual((site["zenodo_concept_doi"], site["zenodo_doi"]), (CONCEPT_DOI, VERSION_DOI))
        files = [p for p in self.out.rglob("*") if p.is_file()]
        self.assertGreater(len(files), 100)
        leaks = [p.relative_to(self.out).as_posix() for p in files if VERSION_DOI.encode() in p.read_bytes()]
        self.assertEqual(leaks, [])
        for rel in ("index.html", "methodology/index.html", "compare/drpc-vs-publicnode/index.html", "llms.txt",
                    "llms-full.txt", "api/citable.json", "api/v1/citable.json", "api/v1/leaderboard.json"):
            self.assertIn(CONCEPT_DOI, (self.out / rel).read_text(encoding="utf-8"), rel)
        home = (self.out / "index.html").read_text(encoding="utf-8")
        self.assertRegex(home, rf'"identifier": ?"https://doi\.org/{CONCEPT_DOI}"')

    def test_concept_doi_prefers_concept_and_falls_back_to_version(self) -> None:
        self.assertEqual(site_config.concept_doi({"zenodo_concept_doi": f" {CONCEPT_DOI} ", "zenodo_doi": VERSION_DOI}), CONCEPT_DOI)
        for blank in ({}, {"zenodo_concept_doi": None}, {"zenodo_concept_doi": "  "}):
            self.assertEqual(site_config.concept_doi({**blank, "zenodo_doi": VERSION_DOI}), VERSION_DOI)
            self.assertEqual(site_config.concept_doi(blank), "")

    def test_optional_doi_lights_up_when_configured(self) -> None:
        cfg = leaderboard.load_config(CONFIG)
        wl = leaderboard.load_workloads(CONFIG)
        pdoc = pricing_model.compute_pricing_catalog(self.lb, cfg=cfg, workloads=wl)
        lb_with_doi = {**self.lb, "site": {**self.lb["site"], "zenodo_concept_doi": "10.5281/zenodo.9999999"}}
        citable_doc, stats = render_citable.build_citable_bundle(lb_with_doi, pricing_doc=pdoc)
        self.assertEqual(citable_doc["doi"], "10.5281/zenodo.9999999")
        self.assertEqual(citable_doc["doi_url"], "https://doi.org/10.5281/zenodo.9999999")
        self.assertIn("https://doi.org/10.5281/zenodo.9999999", stats["rpc-standard-mix-cost"]["cite"]["text"])
        self.assertIn("10.5281/zenodo.9999999", render_ai.footer_doi_html(lb_with_doi["site"]))
        self.assertEqual(render_ai.footer_doi_html({**self.lb["site"], "zenodo_concept_doi": ""}), "")

    def test_benchmarks_pages_md_og_sitemap_and_headers(self) -> None:
        sitemap = (self.out / "sitemap.xml").read_text(encoding="utf-8")
        headers = (self.out / "_headers").read_text(encoding="utf-8")
        self.assertIn("/benchmarks/\n", headers.replace("/*", "/"))
        self.assertIn("Cloudflare-CDN-Cache-Control: no-store", headers)
        self.assertTrue((self.out / "benchmarks" / "index.html").is_file())
        self.assertTrue((self.out / "og" / "benchmarks.png").is_file())
        self.assertIn("https://rpcvitals.com/benchmarks/", sitemap)
        for slug in ("rpc-cost", "rpc-free-tier", "getlogs-latency", "ws-head-freshness"):
            html_file = self.out / "benchmarks" / slug / "index.html"
            md_file = self.out / "api" / "v1" / "benchmarks" / f"{slug}.md"
            og_file = self.out / "og" / "benchmarks" / f"{slug}.png"
            self.assertTrue(html_file.is_file(), slug)
            self.assertTrue(md_file.is_file(), slug)
            self.assertTrue(og_file.is_file(), slug)
            self.assertIn(f"https://rpcvitals.com/benchmarks/{slug}/", sitemap)
            self.assertIn("Key Takeaway (Citation-Ready)", html_file.read_text(encoding="utf-8"))
            self.assertIn(f"/benchmarks/{slug}/", md_file.read_text(encoding="utf-8"))

    def test_robots_ai_crawlers_and_seo_gate_regression_guard(self) -> None:
        robots = (self.out / "robots.txt").read_text(encoding="utf-8")
        for bot in check_seo.REQUIRED_AI_CRAWLERS:
            self.assertIn(f"User-agent: {bot}", robots)
        count, violations = check_seo.audit(self.out, "https://rpcvitals.com")
        self.assertGreater(count, 40)
        self.assertEqual(violations, [])
        home_gz = len(gzip.compress((self.out / "index.html").read_bytes(), 9))
        self.assertLessEqual(home_gz, check_seo.MAX_GZIP_BYTES)
        # Regression check: removing GPTBot must fail SEO-10
        with tempfile.TemporaryDirectory() as td:
            d = pathlib.Path(td)
            (d / "robots.txt").write_text("User-agent: *\nAllow: /\nSitemap: https://rpcvitals.com/sitemap.xml\n", encoding="utf-8")
            (d / "llms.txt").write_text("ok", encoding="utf-8")
            (d / "llms-full.txt").write_text("ok", encoding="utf-8")
            (d / "404.html").write_text('<meta name="robots" content="noindex">', encoding="utf-8")
            errs = check_seo.check_required(d)
            self.assertTrue(any("GPTBot" in v.detail for v in errs))

    def test_openapi_directory_grade_schemas_and_citable_paths(self) -> None:
        spec = json.loads((self.out / "openapi.json").read_text(encoding="utf-8"))
        self.assertEqual(spec["openapi"], "3.1.0")
        self.assertEqual(spec["info"]["license"]["name"], "CC-BY-4.0")
        self.assertIn("externalDocs", spec)
        self.assertGreaterEqual(len(spec.get("tags") or []), 4)
        self.assertIn("/api/citable.json", spec["paths"])
        self.assertIn("/api/stat/{slug}.json", spec["paths"])
        self.assertIn("/api/v1/benchmarks/{slug}.md", spec["paths"])
        schemas = spec["components"]["schemas"]
        for name in ("LeaderboardResponse", "PricingResponse", "CitableResponse", "CitableStat", "CompareResponse"):
            self.assertIn(name, schemas)

    def test_middleware_negotiates_benchmarks_markdown(self) -> None:
        script = (
            "import { markdownAssetForPath } from './functions/_middleware.js';"
            "console.log(JSON.stringify(["
            "  markdownAssetForPath('/benchmarks/rpc-cost/'),"
            "  markdownAssetForPath('/benchmarks/ws-head-freshness'),"
            "  markdownAssetForPath('/benchmarks/')"
            "]));"
        )
        res = subprocess.run(["node", "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(res.stdout), [
            "/api/v1/benchmarks/rpc-cost.md",
            "/api/v1/benchmarks/ws-head-freshness.md",
            None,
        ])

    def test_render_html_line_budget(self) -> None:
        lines = len((ROOT / "site" / "render_html.py").read_text(encoding="utf-8").splitlines())
        self.assertLessEqual(lines, 1000)

    def test_compare_index_shows_visual_charts_above_the_fold(self) -> None:
        cmp_html = (self.out / "compare" / "index.html").read_text(encoding="utf-8")
        self.assertIn("USD per 1M requests", cmp_html)
        self.assertIn('class="bf-axis"', cmp_html)
        self.assertIn('class="db-row"', cmp_html)
        self.assertLessEqual(len(gzip.compress(cmp_html.encode("utf-8"), 9)), check_seo.MAX_GZIP_BYTES)

    def test_citable_single_provider_span_and_plural_grammar(self) -> None:
        import render_citable  # noqa: E402
        lb = {
            "snapshot_timestamp_utc": "2026-12-24T05:30:01Z",
            "site_config": {"brand_name": "RPCVitals", "site_origin": "https://rpcvitals.com"},
            "probes_status": [{"city": "Frankfurt", "status": "online"}],
            "providers": [
                {"provider": "SoloRPC", "global_hub_p50_ms": 42.0, "total_data_freshness_ms": 180.0},
            ],
            "real_workload": {
                "get_logs": {"SoloRPC": {"max_block_span": 500, "backfill_1m_seconds": 520.2}},
            },
        }
        pdoc = {
            "verified_at": "2026-12-21",
            "workload_presets": {
                "defi_bot": {"label": "DeFi / MEV Bot", "monthly_reqs_m": 50},
                "indexer": {"label": "Indexer / Log Backfill", "monthly_reqs_m": 20},
            },
            "providers": [{
                "provider": "SoloRPC", "has_paid_tier": True, "verified": True,
                "effective_usd_per_1m_mix": 1.38, "usd_per_1m_getlogs": 3.0,
                "free_allowance": "30M CU / mo", "free_included_units": 30_000_000,
                "preset_monthly_usd": {"defi_bot": 58.5, "indexer": 24.0},
            }],
        }
        _, by_slug = render_citable.build_citable_bundle(lb, pricing_doc=pdoc)
        span = by_slug["rpc-getlogs-max-span"]
        self.assertEqual(span["sample_n"], 1)
        self.assertNotIn(" vs ", span["headline"])
        self.assertNotIn("range from", span["quote"])
        self.assertIn("1 measured provider.", span["headline"])
        self.assertIn("1 measured keyless Public provider", span["quote"])
        free_stat = by_slug["rpc-free-tier-coverage"]
        self.assertIn("1 commercial RPC provider publishes a free tier", free_stat["headline"])
        self.assertIn("1 commercial provider lists explicit free allowances", free_stat["quote"])
        for slug, doc in by_slug.items():
            combined = doc["headline"] + " " + doc["quote"]
            for bad in ("1 measured providers", "1 keyless Public providers", "1 verified commercial providers",
                        "1 verified providers", "1 commercial providers", "endpoint(s)", "provider(s)"):
                self.assertNotIn(bad, combined, f"{slug}: {combined}")

    def test_online_hubs_are_counted_from_live_probes_never_from_measurements(self) -> None:
        cfg = leaderboard.load_config(CONFIG)
        pdoc = pricing_model.compute_pricing_catalog(self.lb, cfg=cfg, workloads=leaderboard.load_workloads(CONFIG))
        hubs = render_ai.measured_hubs_of(self.lb)
        m, n = len(hubs), len(cfg["probe_regions"])
        self.assertEqual(render_ai.hubs_of(self.lb), [r["city"] for r in cfg["probe_regions"]])
        self.assertTrue(0 < m < n, "the baseline measured only some of the configured hubs, so both counts must stay distinct")
        for online in (0, 1, n):
            probes = [{**p, "status": "online" if i < online else "stale"} for i, p in enumerate(self.lb["probes_status"])]
            lb = {**self.lb, "probes_status": probes}
            paused = {**lb, "global_ranking": {**lb["global_ranking"], "status": "paused"}}
            for state in (lb, paused):
                with self.subTest(online=online, status=state["global_ranking"]["status"]):
                    index, stats = render_citable.build_citable_bundle(state, pricing_doc=pdoc)
                    stat = stats["rpc-public-latency-p50"]
                    self.assertIn(f"{m} measured hubs ({', '.join(hubs)}), {online}/{n} online hubs", stat["quote"])
                    self.assertEqual((stat["value"]["online_hubs"], stat["value"]["total_hubs"], stat["value"]["measured_hubs"]),
                                     (online, n, hubs))
                    page = render_benchmarks.render_benchmark_html(state, "ws-head-freshness", pdoc, index)
                    self.assertIn(f"{online}/{n} online hubs", page)
                    if online != n:
                        self.assertNotIn(f"{n}/{n} online hub", page + json.dumps(stat))
        self.assertEqual(render_ai.hub_scope_text({**self.lb, "hub_matrix_ms": {}, "probes_status": []}), f"0 measured hubs, 0/{n} online hubs")

    def test_citable_monthly_tco_quote_matches_free_included_units_formula(self) -> None:
        for slug in ("rpc-defi-bot-monthly-tco", "rpc-indexer-monthly-tco"):
            doc = json.loads((self.out / "api" / "stat" / f"{slug}.json").read_text(encoding="utf-8"))
            self.assertNotIn("Free-tier credits", doc["quote"])
            self.assertIn("free included units", doc["quote"])
            self.assertIn("enterprise volume discounts are excluded", doc["quote"])

    def test_apis_json_discovery_manifest_and_cors(self) -> None:
        apis_path = self.out / "apis.json"
        self.assertTrue(apis_path.is_file())
        doc = json.loads(apis_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["specificationVersion"], "0.16")
        self.assertEqual(doc["url"], "https://rpcvitals.com/apis.json")
        self.assertEqual(doc["image"], "https://rpcvitals.com/og/home.png")
        props = {p["type"]: p["url"] for p in doc["apis"][0]["properties"]}
        self.assertEqual(props["OpenAPI"], "https://rpcvitals.com/openapi.json")
        self.assertEqual(props["Citable"], "https://rpcvitals.com/api/citable.json")
        self.assertEqual(props["MCP"], "https://rpcvitals.com/.well-known/mcp.json")
        headers = (self.out / "_headers").read_text(encoding="utf-8")
        self.assertIn("/apis.json\n", headers)

    def test_citable_free_tier_excludes_zero_free_units_and_apis_include_stewardship(self) -> None:
        citable = json.loads((self.out / "api" / "citable.json").read_text(encoding="utf-8"))
        free_stat = next(s for s in citable["stats"] if s["slug"] == "rpc-free-tier-coverage")
        # Tenderly ("No Node RPC on Free", free_included_units=0) must not be counted as a commercial free tier.
        self.assertEqual(free_stat["value"]["commercial_with_free_tier"], 6)
        for rel in ("api/citable.json", "api/v1/pricing.json", "api/v1/workloads.json", "api/v1/probes.json"):
            doc = json.loads((self.out / rel).read_text(encoding="utf-8"))
            self.assertTrue(doc.get("stewardship_disclosure"), f"missing stewardship_disclosure in {rel}")

    def test_paid_tier_full_site_build_passes_seo_and_28k_gzip_budget_with_7_providers(self) -> None:
        cfg = leaderboard.load_config(CONFIG)
        base = json.loads(BASELINE.read_text(encoding="utf-8"))
        paid_provs = [p["name"] for p in cfg["providers"] if p.get("paid_env_var")][:7]
        self.assertEqual(len(paid_provs), 7)
        hubs = [r["city"] for r in cfg["probe_regions"]]
        paid_snap = {
            **base,
            "kind": "aggregate_snapshot", "tier": "paid",
            "competitor_8hub_post_p50_ms": {c: {p: 12.0 + i for i, p in enumerate(paid_provs)} for c in hubs},
            "reliability_24h": {p: {"samples": 50, "success_rate": 0.999, "error_rate": 0.001, "p50_ms": 14.0 + i,
                                    "p95_ms": 22.0 + i, "p99_ms": 30.0 + i, "region_p95_ms": {"eu-fra": 20.0 + i},
                                    "tail_source": "exact_pooled_samples"}
                                for i, p in enumerate(paid_provs)},
            "freshness_race_eu": {"eth_mainnet_samples": [
                {"block": 27000000 + b, "region_id": "eu-fra",
                 "deltas_ms": {p: float(i * 5) for i, p in enumerate(paid_provs)}} for b in range(5)
            ]},
        }
        with tempfile.TemporaryDirectory() as td:
            p_path = pathlib.Path(td) / "paid.json"
            p_path.write_text(json.dumps(paid_snap), encoding="utf-8")
            dist = pathlib.Path(td) / "dist"
            build_site.build_site(BASELINE, dist, CONFIG, paid_input=p_path)
            count, violations = check_seo.audit(dist, "https://rpcvitals.com")
            self.assertGreater(count, 60)
            self.assertEqual(violations, [], f"Paid full-site SEO violations: {violations[:5]}")
            for page in dist.rglob("*.html"):
                gz = len(gzip.compress(page.read_bytes(), 9))
                self.assertLessEqual(gz, check_seo.MAX_GZIP_BYTES, f"{page.relative_to(dist)} gzip={gz}")
            pc = json.loads((dist / "api" / "v1" / "paid" / "citable.json").read_text(encoding="utf-8"))
            self.assertEqual(pc["tier"], "paid")
            self.assertEqual({s["evidence_scope"] for s in pc["stats"]}, {"paid_production_telemetry"})
            self.assertNotIn("Keyless Public Web3 RPC", json.dumps(pc))
            self.assertNotIn("keyless_public_telemetry", json.dumps(pc))


if __name__ == "__main__":
    unittest.main()
