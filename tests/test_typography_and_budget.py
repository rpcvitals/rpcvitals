#!/usr/bin/env python3
"""Offline contract tests for typography hierarchy and pricing-only asset splitting."""

from __future__ import annotations

import gzip
import json
import pathlib
import re
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))

import assets  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
import render_pricing_page as rpp  # noqa: E402
import render_seo_pages as seo  # noqa: E402

BASELINE = REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"


class TestTypographyAndBudget(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = json.loads(BASELINE.read_text(encoding="utf-8"))

    def test_p0_typography_rules_in_site_css(self) -> None:
        css = assets.SITE_CSS
        for needle in (
            "font-size:15px",
            "line-height:1.2",
            "max-width:65ch",
            "max-width:72ch",
            "text-wrap:balance",
            "text-wrap:pretty",
            "h2 + .note",
            ":not(pre) > code",
            "font-size:0.875em",
            "section > p:not(.note)",
            ".wrap > p:not(.note)",
            "slashed-zero",
            "font-variant-ligatures:none",
            "-webkit-font-smoothing:antialiased",
            "--body:#c8d6ea",
        ):
            self.assertIn(needle, css)
        faq_rule = re.search(r"\.faq-item\s*\{[^}]+\}", css)
        self.assertIsNotNone(faq_rule)
        self.assertNotIn("border-bottom", faq_rule.group(0))

    def test_pricing_only_assets_split_cleanly(self) -> None:
        self.assertNotIn(".pm-tbl", assets.SITE_CSS)
        self.assertNotIn(".tco-controls", assets.SITE_CSS)
        self.assertNotIn("function tcoCalc", assets.SITE_JS)
        self.assertIn(".pm-tbl", assets.PRICING_CSS)
        self.assertIn(".tco-controls", assets.PRICING_CSS)
        self.assertIn(".pm-k code", assets.PRICING_CSS)
        self.assertIn("function tcoCalc", assets.PRICING_JS)

    def test_single_style_script_csp_hashes_and_gzip_budget(self) -> None:
        csp = ai.content_security_policy()
        home = rh.render_index_html(self.lb)
        pricing = rpp.render_pricing_html(self.lb, rpp._home_pricing_doc(self.lb))
        methodology = seo.render_methodology_html(self.lb)

        for name, page, expect_pricing in (("index", home, False), ("pricing", pricing, True), ("methodology", methodology, False)):
            styles = re.findall(r"<style>(.*?)</style>", page, re.DOTALL)
            scripts = re.findall(r"<script>(.*?)</script>", page, re.DOTALL)
            self.assertEqual(len(styles), 1, name)
            self.assertEqual(len(scripts), 1, name)
            self.assertNotIn(" style=", page, name)
            self.assertIn(ai.csp_hash(styles[0]), csp, name)
            self.assertIn(ai.csp_hash(scripts[0]), csp, name)
            self.assertEqual(".pm-tbl" in styles[0], expect_pricing, name)
            self.assertEqual("function tcoCalc" in scripts[0], expect_pricing, name)
            self.assertLessEqual(len(gzip.compress(page.encode("utf-8"), 9)), 28 * 1024, name)
        self.assertIn("10,000&nbsp;blocks", methodology)
        self.assertEqual(seo._nbsp_units("19.7 ms, 8 hubs, 30 CU"), "19.7&nbsp;ms, 8&nbsp;hubs, 30&nbsp;CU")
        ld = re.search(r'<script type="application/ld\+json">(.*?)</script>', methodology, re.S)
        self.assertIsNotNone(ld)
        self.assertNotIn("&nbsp;", ld.group(1))


if __name__ == "__main__":
    unittest.main()
