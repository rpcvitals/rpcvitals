#!/usr/bin/env python3
"""Behavior-based performance & UX contracts for SITE_CSS, SITE_JS, and SPECULATION_RULES (pure stdlib + Node)."""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import unittest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "site") not in sys.path:
    sys.path.append(str(REPO_ROOT / "site"))

import assets  # noqa: E402
import render_ai as ai  # noqa: E402


class TestUiPerfContracts(unittest.TestCase):
    def test_passive_scroll_resize_and_raf_batched_popovers_behavior(self) -> None:
        """Verify SITE_JS attaches passive scroll/resize listeners and keeps only one score-pop open at a time."""
        harness = (
            "const winListeners = [];\n"
            "const docListeners = {};\n"
            "let rafCount = 0;\n"
            "globalThis.window = {\n"
            "  innerWidth: 1280, innerHeight: 800,\n"
            "  addEventListener(ev, fn, opts) { winListeners.push({ ev, opts }); },\n"
            "  matchMedia: () => ({ matches: false }),\n"
            "  requestAnimationFrame(fn) { rafCount++; fn(); },\n"
            "};\n"
            "globalThis.requestAnimationFrame = globalThis.window.requestAnimationFrame;\n"
            "globalThis.matchMedia = globalThis.window.matchMedia;\n"
            "globalThis.location = { search: '', pathname: '/', hash: '' };\n"
            "globalThis.history = { replaceState() {} };\n"
            "globalThis.document = {\n"
            "  referrer: '', prerendering: false,\n"
            "  documentElement: { classList: { add() {} } },\n"
            "  addEventListener(ev, fn, opts) { (docListeners[ev] ||= []).push({ fn, opts }); },\n"
            "  querySelectorAll: () => [],\n"
            "  querySelector: () => null,\n"
            "  getElementById: () => null,\n"
            "};\n"
            + assets.SITE_JS
            + "\n"
            "const mkPop = () => {\n"
            "  const pop = { style: {}, offsetHeight: 80 };\n"
            "  const det = {\n"
            "    open: false, dataset: {},\n"
            "    getBoundingClientRect: () => ({ top: 200, bottom: 220, left: 100, right: 200 }),\n"
            "    classList: { contains: (c) => c === 'score-pop' },\n"
            "    querySelector: (s) => s === '.pop' ? pop : null,\n"
            "  };\n"
            "  return det;\n"
            "};\n"
            "const a = mkPop(), b = mkPop();\n"
            "a.open = true; (docListeners.toggle || []).forEach(x => x.fn({ target: a }));\n"
            "b.open = true; (docListeners.toggle || []).forEach(x => x.fn({ target: b }));\n"
            "const allL = [...winListeners, ...Object.entries(docListeners).flatMap(([ev, xs]) => xs.map(x => ({ ev, opts: x.opts })))];\n"
            "const passiveScroll = allL.some(l => l.ev === 'scroll' && l.opts && l.opts.passive === true);\n"
            "const passiveResize = allL.some(l => l.ev === 'resize' && l.opts && l.opts.passive === true);\n"
            "console.log(JSON.stringify({ aOpen: a.open, bOpen: b.open, passiveScroll, passiveResize, rafCount }));\n"
        )
        out = json.loads(subprocess.check_output(["node", "-e", harness], text=True))
        self.assertFalse(out["aOpen"], "opening a second score-pop must close the first")
        self.assertTrue(out["bOpen"])
        self.assertTrue(out["passiveScroll"])
        self.assertTrue(out["passiveResize"])
        self.assertGreaterEqual(out["rafCount"], 1)

    def test_sort_by_column_behavior_numeric_and_missing_values(self) -> None:
        """Verify table sorting orders numeric values asc/desc and keeps missing values at the end."""
        harness = (
            "const docListeners = {};\n"
            "const rafQ = [];\n"
            "const flushRaf = () => { while (rafQ.length) rafQ.shift()(); };\n"
            "globalThis.window = { addEventListener() {}, matchMedia: () => ({ matches: false }) };\n"
            "globalThis.requestAnimationFrame = (fn) => { rafQ.push(fn); return rafQ.length; };\n"
            "globalThis.matchMedia = globalThis.window.matchMedia;\n"
            "globalThis.location = { search: '', pathname: '/', hash: '' };\n"
            "globalThis.history = { replaceState() {} };\n"
            "globalThis.document = {\n"
            "  referrer: '', prerendering: false,\n"
            "  documentElement: { classList: { add() {} } },\n"
            "  addEventListener(ev, fn) { (docListeners[ev] ||= []).push(fn); },\n"
            "  querySelectorAll: () => [], querySelector: () => null, getElementById: () => null,\n"
            "  createDocumentFragment() { const items = []; return { appendChild(x) { items.push(x); }, _items: items }; },\n"
            "};\n"
            + assets.SITE_JS
            + "\n"
            "const mkRow = (name, v) => ({\n"
            "  name, classList: { contains: () => false },\n"
            "  cells: [\n"
            "    { getAttribute: () => '', textContent: name },\n"
            "    { getAttribute: (k) => k === 'data-v' ? v : '', textContent: v },\n"
            "  ],\n"
            "});\n"
            "const body = { rows: [mkRow('Mid', '50'), mkRow('Empty', ''), mkRow('Fast', '10'), mkRow('Slow', '90')] };\n"
            "body.appendChild = (frag) => { body.rows = frag._items.slice(); };\n"
            "const th0 = { setAttribute(k, v) { this[k] = v; }, getAttribute(k) { return this[k] || 'none'; } };\n"
            "const th1 = { setAttribute(k, v) { this[k] = v; }, getAttribute(k) { return this[k] || 'none'; } };\n"
            "const hdrRow = { cells: [th0, th1] };\n"
            "th0.parentNode = hdrRow; th1.parentNode = hdrRow;\n"
            "const table = { tBodies: [body], querySelectorAll: () => [th0, th1] };\n"
            "th1.closest = (s) => s === 'table' ? table : null;\n"
            "const btn1 = { closest: (s) => s === 'th' ? th1 : null };\n"
            "sortBy(btn1); flushRaf();\n"
            "const firstPass = body.rows.map(r => r.name);\n"
            "sortBy(btn1); flushRaf();\n"
            "const secondPass = body.rows.map(r => r.name);\n"
            "console.log(JSON.stringify({ firstPass, secondPass }));\n"
        )
        out = json.loads(subprocess.check_output(["node", "-e", harness], text=True))
        self.assertEqual(out["firstPass"], ["Fast", "Mid", "Slow", "Empty"])
        self.assertEqual(out["secondPass"], ["Slow", "Mid", "Fast", "Empty"])

    def test_css_perf_isolation_without_trapping_fixed_popovers(self) -> None:
        css = assets.SITE_CSS
        self.assertRegex(css, r"touch-action\s*:\s*manipulation")
        # Never introduce contain:layout or content-visibility that could shift subpixels or clip position:fixed .score-pop
        self.assertNotRegex(css, r"contain\s*:\s*layout")
        self.assertNotRegex(css, r"content-visibility\s*:")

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
