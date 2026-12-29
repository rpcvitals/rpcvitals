#!/usr/bin/env python3
"""Offline tests for the full-panorama Web3 RPC pricing, CU math, and monthly TCO model & page."""

from __future__ import annotations

import gzip
import pathlib
import sys
import tempfile
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import build_site  # noqa: E402
import leaderboard  # noqa: E402
import pricing_model  # noqa: E402
import render_html as rh  # noqa: E402
import render_pricing_page  # noqa: E402
import render_seo_pages as seo  # noqa: E402
from quorum_fixtures import online_probes  # noqa: E402


class TestPricingPanorama(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = leaderboard.load_config()
        self.workloads = leaderboard.load_workloads()
        baseline = leaderboard.load_json(REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json")
        # Weight presets only exist while the global ranking is active.
        baseline["probes_status"] = online_probes(self.cfg, baseline["timestamp_utc"])
        self.lb = leaderboard.compute_leaderboard(baseline, cfg=self.cfg, workloads=self.workloads)
        self.pricing = pricing_model.compute_pricing_catalog(self.lb, self.cfg, self.workloads)

    def test_exact_cu_multiplier_math_and_honest_unpriced_handling(self) -> None:
        by_slug = {p["slug"]: p for p in self.pricing["providers"]}
        self.assertEqual(len(by_slug), 8)

        # BlockVectra: $0.10/1M CU -> 1 CU blockNumber ($0.10), 15 CU eth_call ($1.50), 30 CU getLogs ($3.00)
        bv = by_slug["blockvectra"]
        self.assertTrue(bv["verified"])
        self.assertAlmostEqual(bv["usd_per_1m_block_number"], 0.10, places=4)
        self.assertAlmostEqual(bv["usd_per_1m_eth_call"], 1.50, places=4)
        self.assertAlmostEqual(bv["usd_per_1m_getlogs"], 3.00, places=4)
        self.assertAlmostEqual(bv["effective_usd_per_1m_mix"], 1.38, places=4)

        # Infura: $0.11/1M cr * 255 = $28.05 / 1M eth_getLogs; entry base $50/mo
        inf = by_slug["infura"]
        self.assertAlmostEqual(inf["usd_per_1m_getlogs"], 28.05, places=4)
        self.assertGreaterEqual(inf["preset_monthly_usd"]["wallet_app"], 50.0)

        # QuickNode: $0.50/1M cr * 20 = $10.00 / 1M eth_getLogs; entry base $49/mo
        qn = by_slug["quicknode"]
        self.assertAlmostEqual(qn["usd_per_1m_getlogs"], 10.00, places=4)
        self.assertGreaterEqual(qn["preset_monthly_usd"]["wallet_app"], 49.0)

        # PublicNode: community public-only (no commercial paid tier or SLA), sorted last as reference
        pn = by_slug["publicnode"]
        self.assertFalse(pn["has_paid_tier"])
        self.assertIsNone(pn["preset_monthly_usd"]["defi_bot"])
        paid_rows = [r for r in self.pricing["providers"] if r["has_paid_tier"]]
        priced_mix = [r["effective_usd_per_1m_mix"] for r in paid_rows if r["effective_usd_per_1m_mix"] is not None]
        self.assertEqual(priced_mix, sorted(priced_mix))
        unpriced_idx = [i for i, r in enumerate(paid_rows) if r["effective_usd_per_1m_mix"] is None]
        if unpriced_idx:
            self.assertEqual(unpriced_idx, list(range(len(priced_mix), len(paid_rows))))
        self.assertEqual(self.pricing["providers"][-1]["slug"], "publicnode")

        # Tenderly: no public $/1M TU list price -> honestly None, verified=False
        tn = by_slug["tenderly"]
        self.assertFalse(tn["verified"])
        self.assertIsNone(tn["usd_per_1m_cu"])
        self.assertIsNone(tn["effective_usd_per_1m_mix"])
        self.assertIsNone(tn["preset_monthly_usd"]["defi_bot"])

    def test_pricing_svg_and_markdown_clean(self) -> None:
        svg = render_pricing_page.render_pricing_bars_svg(self.pricing["providers"])
        self.assertIn("<svg", svg)
        self.assertIn("pricing-svg", svg)
        self.assertNotIn("style=", svg)
        self.assertIn("Quote", svg)
        self.assertIn("Public-only (No Paid SLA)", svg)
        self.assertIn("Not plotted (no public $/1M list rate)", svg)
        self.assertIn(">$30<", svg)
        self.assertNotIn(">$40<", svg)

        md = pricing_model.render_pricing_md(self.pricing)
        self.assertIn("BlockVectra", md)
        self.assertIn("Infura", md)
        self.assertNotIn("sponsorship", md.lower())

    def test_pricing_page_and_whole_site_build_wiring(self) -> None:
        page = render_pricing_page.render_pricing_html(self.lb, self.pricing)
        self.assertIn("id='tco-table'", page)
        self.assertIn("id='tco-vol'", page)
        self.assertIn("class='tco-preset'", page)
        self.assertIn("No Paid SLA", page)
        self.assertIn("Public-only ($0)", page)
        self.assertNotIn("sponsorship", page.lower())
        self.assertLessEqual(len(gzip.compress(page.encode("utf-8"))), 28 * 1024)

        with tempfile.TemporaryDirectory() as td:
            out = pathlib.Path(td) / "dist"
            build_site.build_site(
                REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json",
                out,
                REPO_ROOT / "config" / "providers.example.json",
            )
            self.assertTrue((out / "pricing" / "index.html").is_file())
            self.assertTrue((out / "og" / "pricing.png").is_file())
            self.assertTrue((out / "api" / "v1" / "pricing.json").is_file())
            self.assertTrue((out / "api" / "v1" / "pricing.md").is_file())
            self.assertIn("/pricing/", (out / "sitemap.xml").read_text(encoding="utf-8"))
            self.assertIn("/api/v1/pricing.json", (out / "llms.txt").read_text(encoding="utf-8"))
            self.assertIn('href="/pricing/"', (out / "index.html").read_text(encoding="utf-8"))

        # Compare and provider detail pages include published pricing sections
        cmp_html = rh.render_compare_html(self.lb, self.lb["providers"][0], self.lb["providers"][1])
        self.assertIn("Published Pricing", cmp_html)
        prov_html = seo.render_provider_detail_html(self.lb, "blockvectra")
        self.assertIn("Published Pricing", prov_html)

        # Commercial-only compare & excluded provider pages put verified pricing first without empty charts
        alch_inf = rh.render_compare_html(self.lb, {"provider": "Alchemy"}, {"provider": "Infura"})
        self.assertIn("Alchemy vs Infura RPC Pricing &amp; Cost per 1M", alch_inf)
        self.assertIn("Published Pricing", alch_inf)
        self.assertNotIn("6-Dim Butterfly", alch_inf)
        self.assertLess(alch_inf.index("Published Pricing"), alch_inf.index("<section class='vs'>"))
        alch_detail = seo.render_provider_detail_html(self.lb, "alchemy")
        self.assertIn("Alchemy RPC Pricing &amp; Capabilities", alch_detail)
        self.assertNotIn("benchmarked by RPCVitals with exactly the same probes", alch_detail)
        self.assertNotIn("6-Dim Score Breakdown", alch_detail)

    def test_homepage_showcases_pricing_kpi_column_bar_chart_and_6dim_efficiency(self) -> None:
        home = rh.render_index_html(self.lb)
        self.assertIn("Lowest Paid $/1M Mix", home)
        self.assertIn("$1.38", home)
        self.assertIn("Paid $/1M Mix", home)
        self.assertIn("Cost-Optimized", home)
        self.assertIn('class="chart-svg pricing-svg"', home)
        self.assertLess(home.index("pricing-overview"), home.index("Regional Latency Heatmap"))
        self.assertIn("Efficiency &amp; Value 10%", home)
        by_slug = {r["slug"]: r for r in self.lb["providers"]}
        bv_eff = by_slug["blockvectra"]["scores"]["efficiency"]
        drpc_eff = by_slug["drpc"]["scores"]["efficiency"]
        pn_eff = by_slug["publicnode"]["scores"]["efficiency"]
        self.assertIsNotNone(bv_eff)
        self.assertIsNotNone(drpc_eff)
        self.assertGreater(bv_eff, drpc_eff)
        # PublicNode (has_paid_tier=False) must NOT receive an artificial $0 = 100 efficiency score.
        self.assertTrue(pn_eff is None or pn_eff < bv_eff)


if __name__ == "__main__":
    unittest.main()
