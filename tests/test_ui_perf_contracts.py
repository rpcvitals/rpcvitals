#!/usr/bin/env python3
"""Performance invariant contracts for SITE_CSS, SITE_JS, and SPECULATION_RULES (pure stdlib)."""

from __future__ import annotations

import json
import pathlib
import re
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))

import assets  # noqa: E402
import render_ai as ai  # noqa: E402


class TestUiPerfContracts(unittest.TestCase):
    def test_passive_scroll_resize_and_raf_batched_popovers(self) -> None:
        js = assets.SITE_JS
        self.assertIn("openPops = new Set()", js)
        self.assertIn('{ capture: true, passive: true }', js)
        self.assertIn('{ passive: true }', js)
        self.assertIn("requestAnimationFrame(placeOpenPops)", js)
        # Phase 1 reads before Phase 2 writes inside placeOpenPops (no read-after-write layout thrash)
        fn = js.split("function placeOpenPops()", 1)[1].split("function schedulePlacePops()", 1)[0]
        self.assertLess(fn.index("getBoundingClientRect()"), fn.index("pop.style.maxWidth"))
        self.assertLess(fn.index("pop.offsetHeight"), fn.index("pop.style.maxWidth"))

    def test_fragment_batch_commit_and_cached_sort_preset_filter(self) -> None:
        js = assets.SITE_JS
        self.assertIn("document.createDocumentFragment()", js)
        self.assertIn("commitRows(body, rows)", js)
        self.assertIn("row._cv", js)
        self.assertIn("r._d", js)
        self.assertIn("r._cs", js)
        self.assertIn("el._q", js)

    def test_optimistic_copy_and_deferred_non_urgent_work(self) -> None:
        js = assets.SITE_JS
        copy_fn = js.split("function copyText(", 1)[1].split("function el(", 1)[0]
        self.assertLess(copy_fn.index('done("Copied")'), copy_fn.index("navigator.clipboard.writeText(cmd)"))
        self.assertIn("requestIdleCallback", js)
        self.assertIn("matchMedia", js)

    def test_css_perf_isolation_without_trapping_fixed_popovers(self) -> None:
        css = assets.SITE_CSS
        self.assertIn("touch-action:manipulation;", css)
        # Never introduce contain:layout or content-visibility that could shift subpixels or clip position:fixed .score-pop
        self.assertNotIn("contain:layout", css)
        self.assertNotIn("content-visibility:", css)

    def test_speculation_rules_prefetch_and_prerender_csp_pinned(self) -> None:
        rules = json.loads(assets.SPECULATION_RULES)
        self.assertIn("prefetch", rules)
        self.assertIn("prerender", rules)
        self.assertEqual(rules["prefetch"][0]["eagerness"], "eager")
        self.assertEqual(rules["prerender"][0]["eagerness"], "moderate")
        csp = ai.content_security_policy()
        self.assertIn(ai.csp_hash(assets.SPECULATION_RULES), csp)
        self.assertIn(ai.csp_hash(assets.SITE_JS), csp)
        self.assertIn(ai.csp_hash(assets.SITE_CSS), csp)


if __name__ == "__main__":
    unittest.main()
