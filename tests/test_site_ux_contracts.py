"""Offline UX / SEO / AI-contract tests for the static site."""

from __future__ import annotations

import html
import json
import math
import pathlib
import re
import sys
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import assets  # noqa: E402
import check_neutrality as gate  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
import scoring  # noqa: E402
from test_site_full import _non_pareto_svgs_only, build_lb  # noqa: E402

CIRCLE = re.compile(r'<circle cx="([^"]+)" cy="([^"]+)"')
BAD_NUM = ("nan", "inf", "NaN", "Infinity")


def _paid(lb: dict) -> dict:
    return dict(lb, tier="paid")


def _priced_rows(points: list[tuple[str, float | None, float | None]]) -> list[dict]:
    return [{"provider": n, "global_hub_p50_ms": x, "cost_usd_per_1m_cu": y} for n, x, y in points]


def _pages(lb: dict) -> list[str]:
    a, b = lb["providers"][0], lb["providers"][1]
    return [rh.render_index_html(lb), rh.render_status_html(lb), rh.render_compare_html(lb, a, b, pairs=[]),
            rh.render_404_html()]


class TestDisclosure(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()

    def test_no_sponsorship_claim_and_reproducible_pr_channel(self) -> None:
        txt = ai.render_llms_txt(self.lb)
        page = rh.render_index_html(self.lb)
        for out in (txt, page, ai.DISCLOSURE, ai.REPRODUCE, json.dumps(ai.render_compare_json(self.lb, *self.lb["providers"][:2]))):
            self.assertNotIn("sponsorship", out.lower())
        for needle in ("zero provider-colocated probes", "identical, published rules", ai.REPO_URL, f"{ai.REPO_URL}/pulls"):
            self.assertIn(needle, txt)
            self.assertIn(html.escape(needle), page)
        self.assertIn("Neutrality & Disclosure", txt)
        self.assertIn("Neutrality &amp; Disclosure", page)
        self.assertIn("Transparency Disclosure", page)
        self.assertNotIn("Click Verify on any row", page)
        self.assertNotIn("Click Verify on any row", rh.render_status_html(self.lb))


class TestPareto(unittest.TestCase):
    def test_pareto_front_delegates_to_scoring_ssot(self) -> None:
        pts = [{"name": "a", "x": 10.0, "y": 12.0}, {"name": "b", "x": 20.0, "y": 4.0}]
        with mock.patch.object(scoring, "compute_pareto_frontier", wraps=scoring.compute_pareto_frontier) as spy:
            self.assertEqual([p["name"] for p in rh.pareto_front(pts)], ["a", "b"])
        spy.assert_called_once_with(pts, x_key="x", y_key="y", id_key="name")
        self.assertFalse(hasattr(rh, "_pareto_points"))

    def test_public_tier_shows_note_only_paid_tier_draws(self) -> None:
        import render_seo_pages as seo  # noqa: E402
        lb = build_lb()
        paid_lb = _paid(build_lb())
        out = rh.render_index_html(lb, paid_lb=paid_lb)
        pub = out.split('id="tier-public"', 1)[1].split('id="tier-paid"', 1)[0]
        paid_summary = out.split('id="tier-paid"', 1)[1]
        _non_pareto_svgs_only(self, pub)
        self.assertIn("pareto-public-note", pub)
        self.assertIn("/pricing/", pub)
        self.assertIn("href='/paid/'", paid_summary)
        paid_page = seo.render_paid_index_html(paid_lb)
        self.assertIn("<svg", paid_page)
        self.assertIn('data-pareto="front"', paid_page)

    def test_unpriced_providers_are_labelled_not_plotted_on_frontier(self) -> None:
        svg = rh.render_pareto_svg(_priced_rows([("A", 10, 5), ("B", 20, 2), ("Free", 15, None), ("Neg", 12, -1.0)]))
        self.assertEqual(svg.count('data-pareto="unpriced"'), 2)
        self.assertIn(">Unpriced</text>", svg)
        self.assertIn('data-legend="unpriced"', svg)

    def test_axis_expands_to_fit_far_points(self) -> None:
        svg = rh.render_pareto_svg(_priced_rows([("Fast", 20, 3), ("Mid", 146, 1.5), ("Slow", 189.5, 0.5), ("NoPrice", 260, None)]))
        coords = [(float(x), float(y)) for x, y in CIRCLE.findall(svg) if 'data-legend' not in x]
        self.assertGreaterEqual(len(coords), 4)
        for cx, cy in coords:
            self.assertTrue(0 <= cx <= rh.SVG_W - 20 and 0 <= cy <= rh.SVG_H, (cx, cy))
        hi, ticks = rh._nice_axis(260 * 1.15)
        self.assertGreaterEqual(hi, 260 * 1.15)
        self.assertEqual(ticks[-1], hi)
        self.assertTrue(all(t == int(t) for t in ticks))

    def test_nan_inf_negative_and_huge_values_never_reach_svg(self) -> None:
        rows = _priced_rows([("Ok", 30, 2), ("Ok2", 60, 1), ("NaN", float("nan"), 1), ("Inf", float("inf"), 1),
                             ("NegX", -5, 1), ("Huge", 1e308, 1), ("CostNaN", 40, float("nan")), ("CostInf", 45, float("inf")),
                             ("Str", "abc", 1), ("Bool", True, 1)])
        svg = rh.render_pareto_svg(rows)
        for bad in BAD_NUM:
            self.assertNotIn(f'"{bad}', svg)
        for cx, cy in CIRCLE.findall(svg):
            self.assertTrue(math.isfinite(float(cx)) and float(cx) >= 0 and float(cy) >= 0, (cx, cy))
        for name in ("NaN", "Inf", "NegX", "Huge", "Str", "Bool"):
            self.assertNotIn(f">{name}</text>", svg)
        self.assertEqual(svg.count('data-pareto="unpriced"'), 2)  # CostNaN / CostInf keep their valid latency
        only_bad = rh.render_pareto_svg(_priced_rows([("NaN", float("nan"), float("inf")), ("Huge", 1e308, 1e308)]))
        self.assertIn("No latency/cost pairs in this snapshot yet", only_bad)
        self.assertIsNone(rh._plot_num(-0.1))
        self.assertIsNone(ai.num(float("nan")))
        self.assertEqual(ai.fmt(float("inf")), "-")

    def test_legend_matches_plotted_categories(self) -> None:
        for rows in (_priced_rows([("A", 10, 5), ("B", 20, 2), ("C", 30, 9)]), _priced_rows([("A", 10, 5)]),
                     _priced_rows([("A", 10, None), ("B", 20, None)])):
            svg = rh.render_pareto_svg(rows)
            self.assertEqual(set(re.findall(r'data-legend="(\w+)"', svg)), set(re.findall(r'data-pareto="(\w+)"', svg)))

    def test_responsive_viewbox_and_readable_text(self) -> None:
        svg = rh.render_pareto_svg(build_lb()["providers"])
        self.assertIn(f'viewBox="0 0 {rh.SVG_W} {rh.SVG_H}"', svg)
        self.assertNotRegex(svg.split(">", 1)[0], r'\s(width|height)=')
        for rule in ("width:100%", "max-width:960px", "height:auto"):
            self.assertIn(rule, assets.SITE_CSS.split(".pareto-svg", 1)[1].split("}", 1)[0])
        min_px = int(re.search(r"\.pareto-svg[^}]*min-width:(\d+)px", assets.SITE_CSS).group(1))
        for size in map(int, re.findall(r'font-size="(\d+)"', svg)):
            self.assertGreaterEqual(size * min_px / rh.SVG_W, 11)

    def test_labels_avoid_collisions_and_truncate(self) -> None:
        dots = [(300.0, 200.0, "Alpha Nodes"), (306.0, 204.0, "Bravo RPC"), (312.0, 196.0, "Charlie Cloud")]
        placed = rh._place_labels(dots, (4.0, 4.0, rh.SVG_W - 4.0, rh.SVG_H - 4.0))
        boxes = []
        for (lx, ly, anchor), (_, _, text) in zip(placed, dots):
            w = len(text) * rh.SVG_FONT * 0.56
            boxes.append(rh._label_box(lx - (w / 2 if anchor == "middle" else 0), ly, w, "start" if anchor == "middle" else anchor))
        for i, a in enumerate(boxes):
            for b in boxes[i + 1:]:
                self.assertFalse(rh._overlaps(a, b), (a, b))
        long_name = "Extremely Long Provider Name Incorporated"
        svg = rh.render_pareto_svg(_priced_rows([(long_name, 900, 1)]))
        self.assertIn(">" + long_name[: rh.LABEL_MAX - 1] + "…</text>", svg)
        self.assertIn(f"<title>{long_name}: P50", svg)


class TestInteraction(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()
        self.out = rh.render_index_html(self.lb)

    def test_sortable_and_filterable_tables(self) -> None:
        self.assertIn('class="sort-btn"', self.out)
        self.assertIn('aria-sort="none"', self.out)
        for tid in re.findall(r'class="tbl-filter"[^>]*aria-controls="([^"]+)"', self.out):
            self.assertIn(f"id='{tid}'", self.out)
        self.assertIn("id='heat-public' data-filter='cols'", self.out)
        for fn in ("function sortBy", "function applyFilter", 'aria-sort', "ascending", "descending"):
            self.assertIn(fn, assets.SITE_JS)
        for glyph in ("\\\\2195", "\\\\25B2", "\\\\25BC"):
            self.assertIn(glyph.replace("\\\\", "\\"), assets.SITE_CSS)

    def test_score_popover_details(self) -> None:
        self.assertIn("<details class='score-pop'><summary>91.4</summary>", self.out)
        pop = self.out.split("<details class='score-pop'>", 2)[1]
        # Full 6-dim scoring: Efficiency & Value (10%) is active on both Public and Paid tiers.
        for _, label, w in ai.tier_dimensions(self.lb):
            self.assertIn(f"{html.escape(label)} ({w}%)", pop)
        self.assertIn("Efficiency &amp; Value (10%)", pop)
        self.assertNotIn("N/A (Paid only)", pop)
        paid_out = rh.render_index_html(_paid(build_lb()))
        paid_pop = paid_out.split("<details class='score-pop'>", 2)[1]
        self.assertIn("Efficiency &amp; Value (10%)", paid_pop)
        self.assertNotIn("N/A (Paid only)", paid_pop)
        for label in ("Coverage", "Rank status", "Provisional", "Score range", "Sample N"):
            self.assertIn(f"<dt>{label}</dt>", pop)
        self.assertIn("underline dashed", assets.SITE_CSS)
        for evt in ('"mouseover"', '"toggle"', '"Escape"'):
            self.assertIn(evt, assets.SITE_JS)
        lb = build_lb()
        lb["providers"][0].update(score_lo=80.0, score_hi=95.5, dimension_coverage_pct=55.0, rank=None)
        out = rh.render_index_html(lb)
        self.assertIn("<dd>[80, 95.5]</dd>", out)
        self.assertIn("<span class='badge'>provisional</span>", out)

    def test_verify_preview_and_manual_copy_fallback(self) -> None:
        cmd = html.escape(self.lb["providers"][0]["verify_curl"], quote=True)
        # The preview <pre class="cmd-preview"> is materialized by the verify drawer from data-cmd (never inline args).
        self.assertIn(f'data-cmd="{cmd}" onclick="copyCmd(this)" aria-expanded="false">Verify</button>', self.out)
        self.assertNotIn("onclick=\"copyCmd('", self.out)
        for needle in ('el("pre", "cmd-preview", cmd)', "btn.dataset.cmd", "Manual copy", "isSecureContext",
                       "selectNodeContents", "pre.hidden = false"):
            self.assertIn(needle, assets.SITE_JS)

    def test_workload_rows_match_formal_leaderboard_and_exclusions_listed(self) -> None:
        names = [r["provider"] for r in self.lb["providers"]]
        self.assertEqual(ai.workload_providers(self.lb), names)
        rw = self.out.split("class='real-workload'", 1)[1].split("</section>", 1)[0]
        for name in names:
            self.assertIn(f"<strong>{html.escape(name)}</strong>", rw)
        lb = build_lb()
        lb["excluded_providers"] = [{"provider": "Keyed Kilo", "endpoint_kind": "keyed", "reason": "API key required"}, "Demo Delta"]
        out, md, txt = rh.render_index_html(lb), ai.render_leaderboard_md(lb), ai.render_llms_txt(lb)
        self.assertIn("Not Ranked (Excluded From This Tier)", out)
        self.assertIn("<strong>Keyed Kilo</strong></td><td class='l'>Keyed testing only</td>", out)
        self.assertIn("- Keyed Kilo: Keyed testing only — API key required", txt)
        self.assertIn("- Demo Delta: No keyless public endpoint", txt)
        self.assertNotIn("Keyed Kilo", md)  # only real benchmark participants appear in ranked tables
        self.assertNotIn("Keyed Kilo", out.split("class='excluded'", 1)[0])

    def test_baseline_preview_banner(self) -> None:
        self.assertNotIn("class='banner'", self.out)
        lb = build_lb()
        for p in lb["probes_status"]:
            p["status"] = "pending"
        for page in (rh.render_index_html(lb), rh.render_status_html(lb)):
            self.assertIn("Single-Vantage Baseline Preview", page)
        lb = build_lb()
        lb["collection_mode"] = "baseline_preview"
        self.assertTrue(ai.is_baseline_preview(lb))
        self.assertIn("Single-Vantage Baseline Preview", rh.render_index_html(lb))
        self.assertIn("Single-vantage baseline preview", ai.render_leaderboard_md(lb))

    def test_status_page_alignment_and_filter(self) -> None:
        out = rh.render_status_html(self.lb)
        self.assertIn("aria-controls=\"probes\"", out)
        for col in ("Cloud", "Region", "ASN", "Last Heartbeat (UTC)", "Health"):
            self.assertIn(f"<th class='l' aria-sort=\"none\"><button class=\"sort-btn\" type=\"button\">{col}", out)
        self.assertIn("<td class='l cell-green'>healthy</td>", out)


class TestCompare(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()
        self.a, self.b = self.lb["providers"][0], self.lb["providers"][1]

    def test_slug_h1_and_delta_header_follow_canonical_order(self) -> None:
        out = rh.render_compare_html(self.lb, self.b, self.a, pairs=[])
        self.assertIn("<h1>Alpha Nodes vs Bravo RPC</h1>", out)
        self.assertIn("Δ (Alpha Nodes − Bravo RPC)", html.unescape(out))
        self.assertNotIn("A&minus;B", out)
        self.assertIn(f'href="{ai.SITE_ORIGIN}/compare/alpha-nodes-vs-bravo-rpc/"', out)
        cj = ai.render_compare_json(self.lb, self.b, self.a)
        self.assertEqual([p["name"] for p in cj["providers"]], ["Alpha Nodes", "Bravo RPC"])
        self.assertEqual(cj["hubs"][0]["delta_ms"], -7.0)

    def test_pair_navigation(self) -> None:
        c = self.lb["providers"][2]
        out = rh.render_compare_html(self.lb, self.a, self.b, pairs=[(self.a, self.b), (c, self.a), (self.b, c)])
        nav = out.split("class='pair-nav'", 1)[1].split("</nav>", 1)[0]
        self.assertIn('href="/compare/alpha-nodes-vs-charlie-cloud/">Alpha Nodes vs Charlie Cloud</a>', nav)
        self.assertIn('href="/compare/bravo-rpc-vs-charlie-cloud/"', nav)
        self.assertNotIn("alpha-nodes-vs-bravo-rpc", nav)
        self.assertNotIn("class='pair-nav'", rh.render_compare_html(self.lb, self.a, self.b, pairs=[(self.a, self.b)]))

    def test_paid_compare_uses_paid_prefix(self) -> None:
        import render_seo_pages as seo  # noqa: E402
        paid = _paid(self.lb)
        c = self.lb["providers"][2]
        out = rh.render_compare_html(paid, self.a, self.b, pairs=[(self.a, c)])
        self.assertIn(f'rel="canonical" href="{ai.SITE_ORIGIN}/paid/compare/alpha-nodes-vs-bravo-rpc/"', out)
        self.assertIn('href="/paid/compare/alpha-nodes-vs-charlie-cloud/"', out)
        self.assertIn('href="/paid/"', out)
        self.assertIn('href="/api/v1/paid/compare/alpha-nodes-vs-bravo-rpc.json"', out)
        self.assertNotRegex(out, r'href="/compare/')
        cj = ai.render_compare_json(paid, self.a, self.b)
        self.assertEqual(cj["html_url"], "/paid/compare/alpha-nodes-vs-bravo-rpc/")
        self.assertEqual(cj["api_url"], "/api/v1/paid/compare/alpha-nodes-vs-bravo-rpc.json")
        paid_page = seo.render_paid_index_html(paid)
        self.assertIn('href="/paid/compare/', paid_page)
        idx = rh.render_index_html(self.lb, paid_lb=paid)
        self.assertNotIn('href="/paid/compare/', idx.split('id="tier-paid"', 1)[0])


class TestMobileAndSeo(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()

    def test_mobile_css_contract(self) -> None:
        css = assets.SITE_CSS
        self.assertRegex(css, r"nav\s*\{[^}]*display\s*:\s*flex[^}]*flex-wrap\s*:\s*wrap")
        self.assertRegex(css, r"nav\s+a\s*\{[^}]*white-space\s*:\s*nowrap")
        self.assertRegex(css, r"position\s*:\s*sticky[^}]*left\s*:\s*0")
        self.assertRegex(css, r"\.scroll-hint\s*\{[^}]*display\s*:\s*block")
        out = rh.render_index_html(self.lb)
        self.assertIn("class='scroll-hint'", out)
        self.assertIn("class='tbl-wrap' role='region' tabindex='0'", out)

    def test_open_graph_twitter_and_extensionless_canonical(self) -> None:
        pages = _pages(self.lb)
        for page in pages:
            for prop in ("og:title", "og:description", "og:type", "og:url"):
                self.assertIn(f'property="{prop}"', page)
            for name in ("twitter:card", "twitter:title", "twitter:description"):
                self.assertIn(f'name="{name}"', page)
            canon = re.findall(r'rel="canonical" href="([^"]+)"', page)
            for url in canon:
                self.assertFalse(url.endswith(".html"), url)
        self.assertIn(f'rel="canonical" href="{ai.SITE_ORIGIN}/status/"', pages[1])
        self.assertIn(f'property="og:url" content="{ai.SITE_ORIGIN}/status/"', pages[1])

    def test_404_robots_sitemap(self) -> None:
        page = rh.render_404_html()
        self.assertIn('<meta name="robots" content="noindex" />', page)
        self.assertNotIn('rel="canonical"', page)
        self.assertIn('href="/"', page)
        robots = rh.render_robots_txt()
        self.assertIn("User-agent: PerplexityBot\nAllow: /", robots)
        self.assertIn("User-agent: *\nAllow: /", robots)
        self.assertTrue(robots.endswith("Sitemap: https://rpcvitals.com/sitemap.xml\n"))
        self.assertIn("Sitemap: https://x.test/sitemap.xml", rh.render_robots_txt("https://x.test/"))
        xml = rh.render_sitemap_xml(["/index.html", "/", "status.html", "/compare/a-vs-b/index.html", "/compare/a-vs-b/",
                                     "/q?a=1&b=2", "/404.html"])
        locs = re.findall(r"<loc>([^<]+)</loc>", xml)
        self.assertEqual(locs, ["https://rpcvitals.com/", "https://rpcvitals.com/status", "https://rpcvitals.com/compare/a-vs-b/",
                                "https://rpcvitals.com/q?a=1&amp;b=2"])
        self.assertTrue(xml.startswith('<?xml version="1.0" encoding="UTF-8"?>'))

    def test_csp_hashes_stay_in_sync_for_every_page(self) -> None:
        hdr = ai.render_cf_headers()
        for page in _pages(self.lb):
            self.assertEqual(re.findall(r"<script>(.*?)</script>", page, re.DOTALL), [assets.SITE_JS])
            self.assertEqual(re.findall(r"<style>(.*?)</style>", page, re.DOTALL), [assets.SITE_CSS])
            self.assertNotIn(" style=", page)
            for handler in set(re.findall(r'onclick="([^"]+)"', page)):
                self.assertIn(handler, assets.INLINE_HANDLERS)
        for text in (assets.SITE_JS, assets.SITE_CSS, *assets.INLINE_HANDLERS):
            self.assertIn(ai.csp_hash(text), hdr)
        for path in ("/status", "/paid/*", "/robots.txt", "/sitemap.xml"):
            self.assertIn(f"\n{path}\n  Cache-Control:", hdr)


class TestAiContracts(unittest.TestCase):
    def setUp(self) -> None:
        self.lb = build_lb()
        self.lb.update(measurement_window="2026-12-18T05:00Z/05:43Z", observed_at="2026-12-18T05:43:00Z")
        self.lb["providers"][0].update(dimension_coverage_pct=95.5, score_lo=88.0, score_hi=93.0, sample_n=480)
        self.lb["providers"][3].update(dimension_coverage_pct=40.0, rank=None)

    def test_redirects_have_no_domain_rules(self) -> None:
        red = ai.render_cf_redirects()
        self.assertIn("Bulk Redirects", red)
        for line in red.splitlines():
            if line and not line.startswith("#"):
                self.assertTrue(line.startswith("/"), line)
                self.assertNotIn("://", line)

    def test_metadata_fields_everywhere(self) -> None:
        fields = ("coverage", "rank_status", "provisional", "sample_n", "observed_at", "measurement_window", "collection_mode")
        md = ai.render_leaderboard_md(self.lb)
        txt = ai.render_llms_txt(self.lb)
        full = ai.render_llms_full_txt(self.lb, md, ai.render_workloads_md(self.lb))
        for doc in (txt, full):
            for f in fields:
                self.assertIn(f, doc)
        for col in ("Coverage", "Rank Status", "Provisional", "Sample N", "Observed At", "Measurement Window"):
            self.assertIn(f"| {col} |", md)
        self.assertIn("collection_mode=`live_multi_cloud`", md)
        self.assertIn("| #1 | **Alpha Nodes** | 91.4 | [88, 93] | 95.5% | ranked | no | 480 | 2026-12-18T05:43:00Z |", md)
        self.assertIn("| — | **Evil", md)
        self.assertIn("coverage=95.5%, rank_status=ranked, provisional=false, sample_n=480", txt)
        self.assertIn("provisional=true", txt)
        cj = ai.render_compare_json(self.lb, self.lb["providers"][0], self.lb["providers"][3])
        self.assertEqual(cj["collection_mode"], "live_multi_cloud")
        self.assertEqual(cj["measurement_window"], "2026-12-18T05:00Z/05:43Z")
        alpha = next(p for p in cj["providers"] if p["name"] == "Alpha Nodes")
        evil = next(p for p in cj["providers"] if p["name"] != "Alpha Nodes")
        self.assertEqual((alpha["coverage_pct"], alpha["rank_status"], alpha["provisional"], alpha["sample_n"]),
                         (95.5, "ranked", False, 480))
        self.assertEqual((evil["rank"], evil["provisional"], evil["rank_status"]), (None, True, "provisional"))
        self.assertNotIn("Evil", " ".join(txt.split("Current Top 3", 1)[1].split("\n", 1)[0]))

    def test_workloads_estimates_labelled(self) -> None:
        wl = ai.render_workloads_md(self.lb)
        self.assertIn("1M-Block Backfill estimated (lower-bound)", wl)
        self.assertIn("Backfill Bill estimated (lower-bound)", wl)
        self.assertNotIn("measured end-to-end", wl.replace("not measured end-to-end", ""))
        labels = {r["key"]: r["label"] for r in ai.render_compare_json(self.lb, *self.lb["providers"][:2])["real_workload"]}
        self.assertIn("estimated (lower-bound)", labels["backfill_1m_seconds"])
        self.assertIn("estimated (lower-bound)", labels["backfill_1m_usd"])

    def test_no_privileged_headers_for_real_provider_names(self) -> None:
        lb = build_lb()
        lb["providers"][0]["provider"], lb["providers"][1]["provider"] = "QuickNode", "BlockVectra"
        lb["freshness_race_eu"]["eth_mainnet_samples"] = [
            {"block": 1, "leader": "QuickNode", "deltas_ms": {"QuickNode": 0, "BlockVectra": 12}}]
        pat = re.compile(r"BlockVectra\s*Δ|QuickNode\s*Δ")
        for doc in (ai.render_leaderboard_md(lb), html.unescape(rh.render_index_html(lb)), ai.render_llms_txt(lb)):
            self.assertIsNone(pat.search(doc))
        self.assertIn("| Δ BlockVectra | Δ QuickNode |", ai.render_leaderboard_md(lb))
        self.assertTrue(any("BlockVectra" in p for p in gate.PRIVILEGED_HEADER_PATTERNS) if hasattr(gate, "PRIVILEGED_HEADER_PATTERNS") else True)


if __name__ == "__main__":
    unittest.main()
