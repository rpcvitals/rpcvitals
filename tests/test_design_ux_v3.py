"""Offline contract tests for the v3 site UX: brand SSOT, human/machine nav, verify drawer, sticky column, compare & SEO pages."""

from __future__ import annotations

import html
import json
import pathlib
import re
import sys
import types
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import assets  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
from test_site_full import build_lb  # noqa: E402

OLD_BRANDS = re.compile(r"(?!)")
LD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)


def ld_types(page: str) -> set[str]:
    doc = json.loads(LD_RE.search(page).group(1))
    return {n["@type"] for n in doc.get("@graph", [doc])}


def preview_lb() -> dict:
    lb = build_lb()
    del lb["probes_status"]  # zero heartbeating probes => baseline preview
    return lb


class SiteCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.object(rh.sc, "_site_file", lambda: {})  # isolate from any local config/site.json
        patcher.start()
        self.addCleanup(patcher.stop)
        self.lb = build_lb()
        self.a, self.b = self.lb["providers"][0], self.lb["providers"][1]

    def pages(self, lb: dict | None = None) -> dict[str, str]:
        lb = lb or self.lb
        a, b = lb["providers"][0], lb["providers"][1]
        return {"index": rh.render_index_html(lb), "compare": rh.render_compare_html(lb, a, b), "status": rh.render_status_html(lb),
                "404": rh.render_404_html(lb), "providers": rh.render_providers_index_html(lb),
                "provider": rh.render_provider_html(lb, a), "chains": rh.render_chains_index_html(lb),
                "chain": rh.render_chain_html(lb, "eth")}


class TestBrandSsot(SiteCase):
    def test_defaults(self) -> None:
        cfg = rh.site_cfg({})
        self.assertEqual(cfg["brand_name"], "RPCVitals")
        self.assertEqual(cfg["tagline"], "Core RPC Vitals")
        self.assertEqual(cfg["site_origin"], "https://rpcvitals.com")
        self.assertEqual(cfg["public_repo_url"], "https://github.com/rpcvitals/rpcvitals")
        self.assertEqual(cfg["contact_email"], "submit" + "@" + "rpcvitals.com")

    def test_lb_site_overrides_config_file_which_overrides_defaults(self) -> None:
        with mock.patch.object(rh.sc, "_site_file", lambda: {"brand_name": "FileBrand", "site_origin": "https://file.test/"}):
            self.assertEqual(rh.site_cfg({})["brand_name"], "FileBrand")
            self.assertEqual(rh.site_cfg({})["site_origin"], "https://file.test")
            cfg = rh.site_cfg({"site": {"brand_name": "LbBrand", "tagline": "  "}})
        self.assertEqual(cfg["brand_name"], "LbBrand")
        self.assertEqual(cfg["tagline"], "Core RPC Vitals")  # blank strings never override
        self.assertEqual(cfg["contact_email"], "submit" + "@" + "file.test")  # derived from the origin host

    def test_brand_flows_into_pages(self) -> None:
        lb = dict(self.lb, site={"brand_name": "AcmeVitals", "site_origin": "https://acme.test"})
        page = rh.render_index_html(lb)
        self.assertIn("<h1>AcmeVitals — Core RPC Vitals</h1>", page)
        self.assertIn('rel="canonical" href="https://acme.test/"', page)
        self.assertIn('content="AcmeVitals"', page)

    def test_no_old_brand_anywhere(self) -> None:
        for name, page in self.pages().items():
            self.assertIsNone(OLD_BRANDS.search(page), name)
        for path in ("site/assets.py", "site/render_html.py", "tests/test_design_ux_v3.py"):
            self.assertIsNone(OLD_BRANDS.search((REPO_ROOT / path).read_text(encoding="utf-8")), path)


class TestNavigation(SiteCase):
    def test_topbar_order_and_current(self) -> None:
        page = rh.render_index_html(self.lb)
        nav = re.search(r'<nav class="primary-nav" aria-label="Primary">(.*?)</nav>', page).group(1)
        self.assertEqual(re.findall(r'href="([^"]+)"', nav),
                         ["/", "/compare/", "/real-workload/", "/providers/", "/pricing/", "/chains/", "/methodology/", "/status/"])
        self.assertIn('<a href="/" aria-current="page">Leaderboard</a>', nav)
        self.assertIn(f">Probes ({ai.online_probes(self.lb)}/{len(ai.hubs_of(self.lb))})</a>", nav)
        self.assertIn('class="brand" href="/"', page)

    def test_api_menu_and_developer_dock(self) -> None:
        page = rh.render_index_html(self.lb)
        menu = re.search(r'<details class="api-menu">(.*?)</details>', page).group(1)
        self.assertIn("API / AI &#9662;", menu)
        for href, label in (("/llms.txt", "llms.txt"), ("/llms-full.txt", "llms-full.txt"), ("/mcp", "Hosted MCP (/mcp)"),
                            ("/api/v1/leaderboard.json", "JSON API"), ("/api/v1/leaderboard.md", "Markdown API"),
                            ("/api/v1/workloads.json", "Workloads API"), ("/api/v1/evidence/latest.jsonl", "Evidence JSONL")):
            self.assertIn(f'<a href="{href}">{label}</a>', menu)
        dock = re.search(r"<nav class='dev-dock' aria-label='Developer Dock'>(.*?)</nav>", page).group(1)
        self.assertEqual(dock.count("<a href="), len(rh.API_LINKS))

    def test_baseline_preview_status_pill(self) -> None:
        page = rh.render_index_html(preview_lb())
        self.assertIn('<a class="status-pill" href="/status/"', page)
        self.assertIn('<span class="pill-seg">BASELINE PREVIEW</span>', page)
        self.assertIn(f'<span class="pill-seg">0/{len(ai.hubs_of(self.lb))} Hubs Online</span>', page)
        self.assertIn('<span class="pill-seg">Details &rarr;</span>', page)
        live = rh.render_index_html(self.lb)
        self.assertIn('class="status-pill live" href="/status/"', live)
        self.assertNotIn("BASELINE PREVIEW", live)

    def test_status_is_always_directory_url_and_404_has_no_paid_compare(self) -> None:
        pages = self.pages()
        for name, page in pages.items():
            self.assertNotIn("/status.html", page, name)
        self.assertIn('rel="canonical" href="https://rpcvitals.com/status/"', pages["status"])
        self.assertNotIn("/paid/compare/", pages["404"])
        self.assertIn('<meta name="robots" content="noindex" />', pages["404"])
        for href in ("/providers/", "/chains/", "/status/", "/llms.txt", "/sitemap.xml"):
            self.assertIn(f'href="{href}"', pages["404"])

    def test_footer_disclosure_repo_and_contact(self) -> None:
        page = rh.render_index_html(self.lb)
        self.assertIn(html.escape(ai.DISCLOSURE), page)
        self.assertIn('href="https://github.com/rpcvitals/rpcvitals/pulls"', page)
        self.assertIn('href="mailto:' + "submit" + "@" + 'rpcvitals.com"', page)


class TestVisualBasics(SiteCase):
    def test_favicon_font_stack_and_tabular_numbers(self) -> None:
        for name, page in self.pages().items():
            self.assertIn('<link rel="icon" type="image/svg+xml" href="/favicon.svg" />', page, name)
            self.assertNotIn(" style=", page, name)  # CSP pins inline style/script by hash
            self.assertEqual(page.count("<script>"), 1, name)
            self.assertIn(f"<style>{assets.SITE_CSS}</style>", page, name)
        self.assertIn('Inter, "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif', assets.SITE_CSS)
        self.assertIn("font-variant-numeric:tabular-nums", assets.SITE_CSS)
        self.assertTrue(rh.render_favicon_svg().startswith("<svg"))

    def test_win_pill_style_and_check_mark(self) -> None:
        m = re.search(r"\.win-pill\s*\{([^}]+)\}", assets.SITE_CSS)
        self.assertIsNotNone(m, ".win-pill rule missing")
        decls = {k.strip().lower(): v.strip().lower() for part in m.group(1).split(";") if ":" in part for k, v in [part.split(":", 1)]}
        self.assertIn("background", decls)
        self.assertIn("border-left", decls)
        page = rh.render_compare_html(self.lb, self.a, self.b)
        self.assertIn("class='win-pill'", page)
        self.assertIn("✓", page)

    def test_enum_and_timestamp_labels(self) -> None:
        self.assertEqual(rh.human("baseline_preview"), "Baseline Preview")
        self.assertEqual(rh.human("demo_endpoint_not_production"), "Docs demo endpoint (not production tier)")
        self.assertEqual(rh.human("no_keyless_public_endpoint"), "Requires API key (no keyless public endpoint)")
        self.assertEqual(rh.human("Free text stays"), "Free text stays")
        self.assertEqual(rh.fmt_ts(1797000000), "2026-12-11 14:40:00 UTC")
        self.assertEqual(rh.fmt_ts("2026-12-18T05:43:00Z"), "2026-12-18 05:43:00 UTC")
        self.assertIn("Mode: Baseline Preview", rh.render_index_html(preview_lb()))
        lb = dict(self.lb, excluded_providers={"Delta Docs": {"endpoint_kind": "demo", "reason": "demo_endpoint_not_production"},
                                               "Echo Keyed": "no_keyless_public_endpoint"})
        page = rh.render_index_html(lb)
        self.assertIn("Docs demo endpoint (not production tier)", page)
        self.assertIn("Requires API key (no keyless public endpoint)", page)
        self.assertNotIn(">no_keyless_public_endpoint<", page)


class TestVerifyDrawerAndStickyColumn(SiteCase):
    def test_verify_button_uses_data_cmd_without_inline_preview(self) -> None:
        page = rh.render_index_html(self.lb)
        cmd = html.escape(self.a["verify_curl"], quote=True)
        self.assertIn(f'<button class="verify-btn" type="button" data-cmd="{cmd}" onclick="copyCmd(this)" aria-expanded="false">'
                      "Verify</button>", page)
        self.assertNotIn("<pre", page)
        self.assertNotIn("copyCmd('", page)

    def test_drawer_script_contract(self) -> None:
        js = assets.SITE_JS
        for needle in ('el("tr", "verify-drawer")', 'el("div", "drawer-inner")', "td.colSpan = row.cells.length",
                       'el("pre", "cmd-preview", cmd)', '"Copy again"', '"Close"'):
            self.assertIn(needle, js)
        self.assertIn(".cmd-preview {", assets.SITE_CSS)
        self.assertIn("overflow-x:auto", assets.SITE_CSS[assets.SITE_CSS.index(".cmd-preview {"):])

    def test_only_first_column_sticky(self) -> None:
        css = assets.SITE_CSS
        m = re.search(r"th:first-child\s*,\s*td:first-child\s*\{([^}]+)\}", css)
        self.assertIsNotNone(m, "sticky first-column rule missing")
        decls = {k.strip().lower(): v.strip().lower() for part in m.group(1).split(";") if ":" in part for k, v in [part.split(":", 1)]}
        self.assertEqual(decls.get("position"), "sticky")
        self.assertEqual(decls.get("left"), "0")
        self.assertEqual(len(re.findall(r"td:nth-child|th:nth-child", css)), 0)

    def test_topbar_is_sticky_without_overflow_hidden_trap(self) -> None:
        css = assets.SITE_CSS
        topbar = re.search(r"\.topbar\s*\{[^}]+\}", css).group(0)
        body = re.search(r"body\s*\{[^}]+\}", css).group(0)
        html_rule = re.search(r"html\s*\{[^}]+\}", css).group(0)
        for needle in ("position:sticky", "top:0", "z-index:70"):
            self.assertIn(needle, topbar)
        self.assertIn("overflow-x:clip", body)
        self.assertNotIn("overflow-x:hidden", body)
        self.assertIn("scroll-padding-top:", html_rule)

    def test_first_column_rank_icon_name_and_neutral_docs(self) -> None:
        lb = build_lb()
        lb["providers"][0]["docs_url"] = "https://docs.alpha.example.com/"
        page = rh.render_index_html(lb)
        cell = re.search(r"<div class='prov'>(.*?)</div>", page).group(1)
        self.assertIn("<span class='rank-badge top'>#1</span>", cell)
        self.assertIn("<span class='prov-icon' aria-hidden='true'><svg", cell)
        self.assertIn("<a href='/providers/alpha-nodes/'><strong>Alpha Nodes</strong></a>", cell)
        self.assertIn("class='docs-link' href='https://docs.alpha.example.com/' rel='nofollow noopener noreferrer'", cell)
        self.assertIn("Official Docs</a>", rh.render_provider_html(lb, "alpha-nodes"))


class TestHomepage(SiteCase):
    def test_kpi_cards(self) -> None:
        page = rh.render_index_html(self.lb)
        kpis = re.findall(r"<div class='kpi-label'>(.*?)</div><div class='kpi-value'>(.*?)</div>", page)
        self.assertEqual([k for k, _ in kpis][:4],
                         ["Lowest Paid $/1M Mix", "Fastest Global P50", "Freshest Block Data", "Top Core Vitals"])
        self.assertEqual(kpis[3][1], "91.4 / 100")
        empty = rh._kpis(dict(self.lb, providers=[]))
        self.assertEqual(empty.count("title='Not measured yet'"), 3)

    def test_six_segment_stacked_bar(self) -> None:
        svg = rh._stack_svg(self.a["scores"])
        self.assertEqual(svg.count("<rect x="), 6)
        for color in rh.DIM_COLORS:
            self.assertIn(f'fill="{color}"', svg)
        self.assertEqual(rh._stack_svg({}).count("<rect x="), 0)

    def test_compare_pick_and_floating_bar(self) -> None:
        page = rh.render_index_html(self.lb)
        self.assertEqual(page.count("class='compare-pick'"), 4)
        self.assertIn("data-slug='alpha-nodes' data-name='Alpha Nodes' data-base='/compare/'", page)
        self.assertIn('<div id="compare-bar" class="compare-bar" role="region"', page)
        self.assertIn('<a class="cb-go" href="/compare/" hidden>Compare A vs B &rarr;</a>', page)
        for needle in ('"-vs-"', "compare-pick", "cb-go"):
            self.assertIn(needle, assets.SITE_JS)

    def test_chain_selector_presets_and_preview_note(self) -> None:
        page = rh.render_index_html(self.lb)
        self.assertIn("<select id='chain-lb-public' class='chain-select'><option value='all'>All chains</option>", page)
        for chain, label in (("arbitrum", "Arbitrum"), ("base", "Base"), ("eth", "ETH")):
            self.assertIn(f"<option value='{chain}'>{label}</option>", page)
        for key, label in (("balanced", "Balanced (Official)"), ("low-latency", "Low-Latency Trading"),
                           ("archive", "Archive &amp; Indexer")):
            self.assertIn(f'data-preset="{key}"', page)
            self.assertIn(f">{label}</button>", page)
        self.assertIn("Preview only &mdash; official ranking unchanged.", page)
        self.assertIn('data-chains="arbitrum eth"', page)  # Bravo: base unsupported
        for preset in rh.PRESETS:
            self.assertEqual(sum(preset[2].values()), 100, preset[0])
        for needle in ('"preset"', '"chain"', "history.replaceState"):
            self.assertIn(needle, assets.SITE_JS)

    def test_index_json_ld_and_escaping(self) -> None:
        page = rh.render_index_html(self.lb)
        raw = LD_RE.search(page).group(1)
        self.assertNotIn("</script><img", raw)
        self.assertIn("\\u003c/script\\u003e", raw)
        self.assertTrue({"Organization", "WebSite", "Dataset", "ItemList", "SoftwareApplication", "FAQPage"} <= ld_types(page))


class TestEmptyValues(SiteCase):
    def test_not_measured_vs_unsupported_tooltips(self) -> None:
        page = rh.render_index_html(self.lb)
        self.assertIn("<span class='cell-na' title='Unsupported' aria-label='Unsupported'>-</span>", page)
        self.assertIn("<span class='cell-na' title='Not measured yet' aria-label='Not measured yet'>-</span>", page)
        self.assertNotIn(">N/A<", page)
        self.assertIs(rh._chain_support(self.lb, "Bravo RPC", "base"), False)
        self.assertIsNone(rh._chain_support(self.lb, "Charlie Cloud", "base"))

    def test_race_leader_and_slot_time(self) -> None:
        lb = build_lb()
        lb["freshness_race_eu"]["eth_mainnet_samples"][0]["leader"] = ""
        page = rh.render_index_html(lb)
        self.assertIn("Leader (#1)", page)
        self.assertIn("<td class='l'><span class='cell-na' title='Not measured yet'", page)
        self.assertIn('<time datetime="1797000000">2026-12-11 14:40:00 UTC</time>', page)


class TestTouchTargets(SiteCase):
    def test_mobile_44px_targets(self) -> None:
        css = assets.SITE_CSS
        m = re.search(r"@media\s*\(\s*max-width\s*:\s*768px\s*\)", css)
        self.assertIsNotNone(m, "mobile 768px media query missing")
        block = css[m.start():]
        for sel in (".primary-nav a", ".api-menu > summary", ".tier-btn", ".preset-btn", ".score-pop > summary", ".verify-btn"):
            self.assertIn(sel, block)
        self.assertRegex(block, r"min-height\s*:\s*44px")

    def test_narrow_delta_header_keeps_full_label(self) -> None:
        page = rh.render_compare_html(self.lb, self.a, self.b)
        self.assertIn('<th aria-label="&Delta; (Alpha Nodes &minus; Bravo RPC)"><span class="th-full">&Delta; (Alpha Nodes '
                      '&minus; Bravo RPC)</span><span class="th-short" aria-hidden="true">&Delta;</span></th>', page)
        self.assertRegex(assets.SITE_CSS, r"\.th-full\s*\{[^}]*display\s*:\s*none")


class TestComparePage(SiteCase):
    def test_vs_hero_and_objective_verdict(self) -> None:
        page = rh.render_compare_html(self.lb, self.b, self.a)  # canonical order regardless of argument order
        self.assertIn("<h1>Alpha Nodes vs Bravo RPC</h1>", page)
        self.assertIn("<div class='vs-hero'>", page)
        self.assertIn("<p class='verdict'>Alpha Nodes leads on 6-Dim score, Global P50 latency and total data freshness.</p>", page)
        self.assertEqual(rh.verdict({"provider": "X"}, {"provider": "Y"}),
                         "Insufficient overlapping data for an objective verdict yet.")
        self.assertEqual(rh.verdict({"provider": "X", "score_6d": 50}, {"provider": "Y", "score_6d": 50}), "tied on 6-Dim score.")

    def test_butterfly_and_dumbbell_fallbacks(self) -> None:
        with mock.patch.object(rh, "charts", None):
            page = rh.render_compare_html(self.lb, self.a, self.b)
        self.assertIn('class="chart-svg butterfly-svg"', page)
        self.assertIn('class="chart-svg dumbbell-svg"', page)
        dumbbell = page[page.index("dumbbell-svg"):]
        for city in ("Frankfurt", "Sao Paulo"):
            self.assertIn(f">{city}</text>", dumbbell)

    def test_optional_charts_module_wins_and_bad_output_falls_back(self) -> None:
        fake = types.SimpleNamespace(render_butterfly_svg=lambda a, b: '<svg class="ext-butterfly"></svg>',
                                     render_dumbbell_svg=lambda h, a, b: "not svg")
        with mock.patch.object(rh, "charts", fake):
            page = rh.render_compare_html(self.lb, self.a, self.b)
        self.assertIn('<svg class="ext-butterfly"></svg>', page)
        self.assertIn('class="chart-svg dumbbell-svg"', page)
        self.assertNotIn("not svg", page)

    def test_og_image_and_json_ld(self) -> None:
        page = rh.render_compare_html(self.lb, self.a, self.b)
        og = "https://rpcvitals.com/og/compare/alpha-nodes-vs-bravo-rpc.png"
        self.assertIn(f'<meta property="og:image" content="{og}" />', page)
        self.assertIn('<meta property="og:image:type" content="image/png" />', page)
        self.assertIn('<meta name="twitter:card" content="summary_large_image" />', page)
        self.assertEqual(ld_types(page), {"WebPage", "BreadcrumbList", "Dataset", "FAQPage"})
        # Real butterfly & dumbbell SVGs render measured bars/lines/circles (not all '-')
        self.assertIn('class="bf-axis"', page)
        self.assertIn('data-lead="a"', page)
        self.assertIn('class="db-row"', page)
        card = rh.render_compare_og_svg(self.lb, self.a, self.b)
        self.assertTrue(card.startswith('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630"'))
        self.assertIn(">Alpha Nodes</text>", card)

    def test_two_verify_buttons_to_reproduce(self) -> None:
        page = rh.render_compare_html(self.lb, self.a, self.b)
        section = page[page.index("<h2>Reproduce Locally</h2>"):]
        self.assertEqual(section.count('class="verify-btn"'), 2)


class TestSeoPages(SiteCase):
    def test_canonical_breadcrumbs_and_nav(self) -> None:
        cases = {"providers": ("/providers/", rh.render_providers_index_html(self.lb)),
                 "provider": ("/providers/alpha-nodes/", rh.render_provider_html(self.lb, self.a)),
                 "chains": ("/chains/", rh.render_chains_index_html(self.lb)),
                 "chain": ("/chains/eth/", rh.render_chain_html(self.lb, "eth"))}
        for name, (path, page) in cases.items():
            self.assertIn(f'rel="canonical" href="https://rpcvitals.com{path}"', page, name)
            self.assertNotIn('.html"', page.split("<body>")[0], name)
            self.assertTrue({"WebPage", "BreadcrumbList"} <= ld_types(page), name)
            self.assertIn('<nav class="primary-nav" aria-label="Primary">', page, name)
            crumbs = next(n for n in json.loads(LD_RE.search(page).group(1))["@graph"] if n["@type"] == "BreadcrumbList")
            self.assertEqual(crumbs["itemListElement"][0]["item"], "https://rpcvitals.com/", name)
            self.assertEqual(crumbs["itemListElement"][-1]["item"], "https://rpcvitals.com" + path, name)

    def test_provider_lookup_by_slug_and_page_content(self) -> None:
        page = rh.render_provider_html(self.lb, "bravo-rpc")
        self.assertIn("<h1>Bravo RPC", page)
        self.assertIn("6-Dim", page)
        self.assertIn("<a href='/chains/base/'>Base</a></td><td><span class='cell-na' title='Unsupported'", page)
        self.assertIn('href="/compare/alpha-nodes-vs-bravo-rpc/"', page)

    def test_chain_page_sorted_by_p50(self) -> None:
        lb = dict(self.lb, multichain_matrix={"eth": {"Alpha Nodes": 40.0, "Bravo RPC": 12.0}})
        page = rh.render_chain_html(lb, "eth")
        self.assertLess(page.index("<strong>Bravo RPC</strong>"), page.index("<strong>Alpha Nodes</strong>"))
        self.assertIn("<h1>Ethereum RPC Providers", page)

    def test_robots_and_sitemap_use_site_origin(self) -> None:
        robots = rh.render_robots_txt()
        self.assertIn("User-agent: OAI-SearchBot\nAllow: /", robots)
        self.assertIn("User-agent: *\nAllow: /", robots)
        self.assertTrue(robots.endswith("Sitemap: https://rpcvitals.com/sitemap.xml\n"))
        xml = rh.render_sitemap_xml(["index.html", "status/index.html", "providers/alpha-nodes/index.html", "404.html"])
        self.assertIn("<loc>https://rpcvitals.com/status/</loc>", xml)
        self.assertIn("<loc>https://rpcvitals.com/providers/alpha-nodes/</loc>", xml)
        self.assertNotIn("404", xml)


class TestNeutrality(SiteCase):
    def test_no_hardcoded_provider_domains_or_privileged_headers(self) -> None:
        src = (REPO_ROOT / "site" / "render_html.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"privileged[- ]provider\s*Δ", src, re.I))
        hosts = set(re.findall(r"https?://([a-z0-9.-]+)", src)) - {"www.w3.org", "schema.org", "www.sitemaps.org", "rpcvitals.com",
                                                                    "github.com"}
        self.assertEqual(hosts, set())

    def test_provider_icons_share_one_neutral_style(self) -> None:
        with mock.patch.object(rh.ps, "icons", None):
            a, b = rh._icon("Alpha Nodes"), rh._icon("Bravo RPC")
        self.assertEqual(a.replace(">A</text>", ">B</text>"), b)


if __name__ == "__main__":
    unittest.main()
