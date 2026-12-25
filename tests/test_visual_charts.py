"""RPCVitals visual layer: brand / provider / chain icons and the stacked, butterfly, dumbbell, OG and Pareto SVGs.

Every output must be well-formed, self-contained XML (no external refs, no scripts, no ``style=``), escape hostile
labels, reject NaN / Infinity / negatives, and never hardcode a provider domain (NR-03).
"""

from __future__ import annotations

import math
import pathlib
import re
import sys
import unittest
import xml.etree.ElementTree as ET
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))

import charts  # noqa: E402
import icons  # noqa: E402
import scoring  # noqa: E402

SVG_NS = "{http://www.w3.org/2000/svg}"
HUBS = ["Frankfurt", "Newark", "San Jose", "Singapore", "Tokyo", "Seoul", "Sydney", "Sao Paulo"]
XSS = '<script>alert("x")</script>&\'"'
RETIRED: tuple[str, ...] = ()
KNOWN_SLUGS = ("publicnode", "tenderly", "drpc", "blockvectra", "alchemy", "quicknode", "ankr", "infura")
CHAINS = ("eth", "base", "arbitrum", "optimism", "bsc", "polygon", "avalanche", "solana", "zksync", "linea", "scroll")


def parse(svg: str) -> ET.Element:
    if svg.startswith("<?xml"):
        svg = svg.split("?>", 1)[1]
    return ET.fromstring(svg)


def dims(**kw: float | None) -> dict[str, float | None]:
    return {**dict.fromkeys(scoring.DIMENSION_WEIGHTS), **kw}


def prov(name: str, score: float | None, p50: float | None, ds: dict, hubs: dict | None = None) -> dict:
    return {"provider": name, "overall_score": score, "global_hub_p50_ms": p50, "dimension_scores": ds,
            "hubs_ms": hubs or {}}


A = prov("Alpha", 81.25, 42.0, dims(global_latency=90, block_freshness=70, method_consistency=88,
                                     reliability_ws=95, efficiency_value=40),
         {"Frankfurt": 12.0, "Tokyo": 350.0, "Seoul": float("nan"), "Sydney": -5})
B = prov("Beta", 77.0, 55.0, {"latency": 80, "freshness": 75, "total_freshness": 60, "consistency": 88,
                              "reliability": 91},
         {"Frankfurt": 20.0, "Tokyo": 120.0, "Seoul": 30.0, "Sydney": float("inf")})


class SvgHygiene(unittest.TestCase):
    """Shared invariants for every renderer output."""

    def assert_clean(self, svg: str) -> ET.Element:
        root = parse(svg)
        self.assertEqual(root.tag, SVG_NS + "svg")
        low = svg.lower()
        for bad in ("<script", "javascript:", "style=", "href=", "@import", "<foreignobject", "onload", "onclick"):
            self.assertNotIn(bad, low)
        for retired in RETIRED:
            self.assertNotIn(retired.lower(), low)
        self.assertNotIn("nan", re.findall(r'="([^"]*)"', low))
        for attr in re.findall(r'\b(?:x|y|cx|cy|x1|x2|y1|y2|width|height|r)="([^"]*)"', svg):
            self.assertTrue(math.isfinite(float(attr)), attr)
        urls = re.findall(r"https?://[^\s\"'<]+", svg)
        self.assertTrue(all(u.startswith("http://www.w3.org/2000/svg") for u in urls), urls)
        return root


class IconTests(SvgHygiene):
    def test_brand_logo_is_square_and_clamped(self) -> None:
        root = self.assert_clean(icons.brand_logo_svg())
        self.assertEqual((root.get("width"), root.get("height"), root.get("viewBox")), ("24", "24", "0 0 32 32"))
        self.assertEqual(root.get("aria-label"), "RPCVitals")
        self.assertEqual(parse(icons.brand_logo_svg(16)).get("width"), "16")
        self.assertEqual(parse(icons.brand_logo_svg(1)).get("width"), "8")
        self.assertEqual(parse(icons.brand_logo_svg(10_000)).get("width"), "512")
        self.assertEqual(parse(icons.brand_logo_svg(True)).get("width"), "24")  # type: ignore[arg-type]
        self.assertNotIn(" id=", icons.brand_logo_svg())  # inline-safe: no id collisions across copies

    def test_favicon_is_complete_32px_document(self) -> None:
        fav = icons.favicon_svg()
        self.assertTrue(fav.startswith('<?xml version="1.0" encoding="UTF-8"?>'))
        root = self.assert_clean(fav)
        self.assertEqual((root.get("width"), root.get("height"), root.get("viewBox")), ("32", "32", "0 0 32 32"))
        self.assertEqual(root.find(SVG_NS + "title").text, "RPCVitals")

    def test_known_provider_badges_are_distinct_and_monogrammed(self) -> None:
        colors = set()
        for slug in KNOWN_SLUGS:
            root = self.assert_clean(icons.provider_badge_svg(slug.title(), slug))
            self.assertEqual(root.get("width"), "18")
            self.assertEqual(root.get("data-slug"), slug)
            rect = root.find(SVG_NS + "rect")
            colors.add(rect.get("fill"))
            self.assertEqual(len(root.find(SVG_NS + "text").text), 2)
        self.assertEqual(len(colors), len(KNOWN_SLUGS))
        self.assertIn(">PN<", icons.provider_badge_svg("PublicNode", "publicnode"))

    def test_slug_is_derived_from_name_when_missing(self) -> None:
        self.assertEqual(icons.provider_badge_svg("PublicNode"), icons.provider_badge_svg("PublicNode", "publicnode"))

    def test_unknown_provider_gets_stable_hash_color(self) -> None:
        a, b = icons.provider_badge_svg("Nova Chain RPC", "nova"), icons.provider_badge_svg("Nova Chain RPC", "nova")
        self.assertEqual(a, b)
        self.assertNotEqual(icons.provider_badge_color("x", "nova"), icons.provider_badge_color("x", "orbit"))
        self.assertRegex(icons.provider_badge_color("x", "nova"), r"^#[0-9a-f]{6}$")
        self.assertIn(">NC<", a)
        self.assertEqual(icons.provider_badge_color("", ""), icons.FALLBACK_BADGE)
        self.assert_clean(icons.provider_badge_svg("", ""))

    def test_provider_badge_escapes_hostile_name(self) -> None:
        svg = icons.provider_badge_svg(XSS, XSS)
        self.assert_clean(svg)
        self.assertNotIn("<script>", svg)
        self.assertIn("&lt;script&gt;", svg)

    def test_badge_ink_has_contrast(self) -> None:
        for color, _mono in icons.PROVIDER_BADGES.values():
            self.assertEqual(icons._text_on(color), "#ffffff")
        self.assertEqual(icons._text_on("#f0f0f0"), "#111111")

    def test_chain_badges_known_aliases_and_fallback(self) -> None:
        fills = set()
        for chain in CHAINS:
            root = self.assert_clean(icons.chain_badge_svg(chain))
            self.assertEqual((root.get("width"), root.get("data-chain")), ("18", chain))
            fills.add(root.find(SVG_NS + "circle").get("fill"))
        self.assertEqual(len(fills), len(CHAINS))
        self.assertEqual(icons.chain_badge_svg("Ethereum"), icons.chain_badge_svg("eth"))
        self.assertEqual(icons.chain_badge_svg("AVAX", 24), icons.chain_badge_svg("avalanche", 24))
        fb = self.assert_clean(icons.chain_badge_svg("fantom"))
        self.assertEqual(fb.get("data-chain"), "fantom")
        self.assertIn(">FA<", icons.chain_badge_svg("fantom"))
        self.assert_clean(icons.chain_badge_svg(""))
        self.assertNotIn("<script>", icons.chain_badge_svg(XSS))
        self.assert_clean(icons.chain_badge_svg(XSS))


class StackedBarTests(SvgHygiene):
    def test_six_segments_weighted_and_filled(self) -> None:
        svg = charts.render_stacked_bar_svg(A["dimension_scores"])
        root = self.assert_clean(svg)
        self.assertEqual(root.get("viewBox"), "0 0 108 10")
        segs = root.findall(SVG_NS + "g")
        self.assertEqual([g.get("data-dim") for g in segs], list(scoring.DIMENSION_WEIGHTS))
        states = {g.get("data-dim"): g.get("data-state") for g in segs}
        self.assertEqual(states["total_data_freshness"], "missing")
        self.assertEqual(states["global_latency"], "measured")
        lat = segs[0].findall(SVG_NS + "rect")
        self.assertEqual(lat[1].get("fill"), charts.DIM_COLORS["global_latency"])
        self.assertAlmostEqual(float(lat[1].get("width")), float(lat[0].get("width")) * 0.9, delta=0.02)
        total = sum(float(g.find(SVG_NS + "rect").get("width")) for g in segs) + 2.0 * 5
        self.assertAlmostEqual(total, 108, delta=0.05)
        self.assertIn("Data Freshness not measured", root.find(SVG_NS + "title").text)

    def test_missing_and_invalid_values_render_light_track(self) -> None:
        bad = {"global_latency": float("nan"), "block_freshness": float("inf"), "method_consistency": -3,
               "reliability_ws": True, "efficiency_value": "90"}
        root = self.assert_clean(charts.render_stacked_bar_svg(bad))
        self.assertTrue(all(g.get("data-state") == "missing" for g in root.findall(SVG_NS + "g")))
        self.assertIn(charts.MISSING_TRACK, charts.render_stacked_bar_svg({}))
        self.assert_clean(charts.render_stacked_bar_svg(None))  # type: ignore[arg-type]

    def test_over_100_is_clamped_and_zero_draws_no_fill(self) -> None:
        root = parse(charts.render_stacked_bar_svg({"global_latency": 250, "block_freshness": 0}, width=200))
        g = root.findall(SVG_NS + "g")
        lat = g[0].findall(SVG_NS + "rect")
        self.assertEqual(lat[0].get("width"), lat[1].get("width"))
        self.assertEqual(len(g[1].findall(SVG_NS + "rect")), 1)

    def test_colors_are_fixed_per_dimension(self) -> None:
        self.assertEqual(len(set(charts.DIM_COLORS.values())), 6)
        self.assertEqual(tuple(charts.DIM_COLORS), tuple(scoring.DIMENSION_WEIGHTS))


class ButterflyTests(SvgHygiene):
    def test_six_rows_values_and_missing_dash(self) -> None:
        svg = charts.render_butterfly_svg(A, B)
        root = self.assert_clean(svg)
        self.assertEqual(root.get("viewBox").split()[2], "720")
        rows = [g for g in root.iter(SVG_NS + "g") if g.get("class") == "bf-row"]
        self.assertEqual(len(rows), 6)
        by_dim = {g.get("data-dim"): g for g in rows}
        self.assertEqual(by_dim["global_latency"].get("data-lead"), "a")
        self.assertEqual(by_dim["block_freshness"].get("data-lead"), "b")
        self.assertEqual(by_dim["method_consistency"].get("data-lead"), "none")
        texts = [t.text for t in by_dim["total_data_freshness"].iter(SVG_NS + "text")]
        self.assertEqual(texts[:2], ["-", "60.0"])
        self.assertIn("Data Freshness", texts)
        self.assertEqual([t.text for t in by_dim["efficiency_value"].iter(SVG_NS + "text")][:2], ["40.0", "-"])

    def test_bars_grow_outward_from_centre_axis(self) -> None:
        root = parse(charts.render_butterfly_svg(A, B))
        row = next(g for g in root.iter(SVG_NS + "g") if g.get("data-dim") == "global_latency")
        paths = [p.get("d") for p in row.iter(SVG_NS + "path")]
        self.assertEqual(len(paths), 2)
        a_start, b_start = (float(re.match(r"M([\d.]+)", d).group(1)) for d in paths)
        self.assertLess(a_start, 360)
        self.assertGreater(b_start, 360)
        a_ends = [float(v) for v in re.findall(r"H([\d.]+)", paths[0])]
        self.assertTrue(min(a_ends) < a_start)

    def test_responsive_width_and_garbage_inputs(self) -> None:
        self.assertEqual(parse(charts.render_butterfly_svg(A, B, width=1000)).get("viewBox").split()[2], "1000")
        root = self.assert_clean(charts.render_butterfly_svg(None, "junk"))  # type: ignore[arg-type]
        self.assertIn("Provider A", root.get("aria-label"))

    def test_escapes_names(self) -> None:
        svg = charts.render_butterfly_svg({**A, "provider": XSS}, B)
        self.assert_clean(svg)
        self.assertNotIn("<script>", svg)


class DumbbellTests(SvgHygiene):
    def test_rows_delta_and_faster_side(self) -> None:
        svg = charts.render_dumbbell_svg(HUBS, A, B)
        root = self.assert_clean(svg)
        rows = {g.get("data-city"): g for g in root.iter(SVG_NS + "g") if g.get("class") == "db-row"}
        self.assertEqual(list(rows), HUBS)
        self.assertEqual(rows["Frankfurt"].get("data-faster"), "a")
        self.assertEqual(rows["Tokyo"].get("data-faster"), "b")
        self.assertIn("Δ 8.0 ms", [t.text for t in rows["Frankfurt"].iter(SVG_NS + "text")])
        self.assertIn("Δ 230 ms", [t.text for t in rows["Tokyo"].iter(SVG_NS + "text")])
        self.assertIn("Beta faster by 230 ms", rows["Tokyo"].find(SVG_NS + "title").text)
        marker = [c for c in rows["Tokyo"].iter(SVG_NS + "circle")][-1]
        self.assertEqual(marker.get("fill"), charts.SERIES_B)

    def test_non_finite_and_negative_values_are_dropped(self) -> None:
        root = parse(charts.render_dumbbell_svg(HUBS, A, B))
        rows = {g.get("data-city"): g for g in root.iter(SVG_NS + "g") if g.get("class") == "db-row"}
        for city in ("Seoul", "Sydney"):  # Seoul: A is NaN; Sydney: A negative, B infinite
            self.assertEqual(rows[city].get("data-faster"), "none")
            self.assertIn("Δ -", [t.text for t in rows[city].iter(SVG_NS + "text")])
            self.assertEqual(len(list(rows[city].iter(SVG_NS + "line"))), 0)
        self.assertEqual(len([c for c in rows["Sydney"].iter(SVG_NS + "circle")]), 1)  # only the delta marker

    def test_axis_adapts_to_350ms_without_clipping(self) -> None:
        svg = charts.render_dumbbell_svg(["Tokyo"], A, B, width=720)
        root = parse(svg)
        ticks = [t.text for t in root.iter(SVG_NS + "text") if (t.text or "").isdigit()]
        self.assertGreaterEqual(int(ticks[-1]), 350)
        plot_right = 720 - 124
        for c in root.iter(SVG_NS + "circle"):
            if c.get("r") == "6" and c.get("stroke"):
                self.assertLessEqual(float(c.get("cx")), plot_right + 0.1)

    def test_empty_and_duplicate_hubs(self) -> None:
        self.assertIn("No per-city latency", charts.render_dumbbell_svg([], A, B))
        self.assert_clean(charts.render_dumbbell_svg([], A, B))
        self.assert_clean(charts.render_dumbbell_svg(["Mars"], {}, {}))
        root = parse(charts.render_dumbbell_svg(["Tokyo", "Tokyo", None, ""], A, B))  # type: ignore[list-item]
        self.assertEqual(len([g for g in root.iter(SVG_NS + "g") if g.get("class") == "db-row"]), 1)

    def test_escapes_city_and_names(self) -> None:
        svg = charts.render_dumbbell_svg([XSS], {**A, "hubs_ms": {XSS: 10}}, {**B, "hubs_ms": {XSS: 12}})
        self.assert_clean(svg)
        self.assertNotIn("<script>", svg)


class CompareOgTests(SvgHygiene):
    CFG = {"brand_name": "RPCVitals", "site_origin": "https://vitals.example.org"}

    def test_card_size_brand_scores_and_summary(self) -> None:
        svg = charts.render_compare_og_svg(self.CFG, A, B)
        root = parse(svg)
        self.assertEqual((root.get("width"), root.get("height"), root.get("viewBox")), ("1200", "630", "0 0 1200 630"))
        texts = [t.text for t in root.iter(SVG_NS + "text")]
        for want in ("RPCVitals", "Core RPC Vitals", "Alpha", "Beta", "81.2", "77.0", "Global P50 42.0 ms",
                     "Global P50 55.0 ms", "https://vitals.example.org"):
            self.assertIn(want, texts)
        self.assertIn("Alpha leads 2 of 4 dimensions · Beta leads 1 · 1 tied", texts)
        for bad in ("<script", "style=", "javascript:"):
            self.assertNotIn(bad, svg.lower())

    def test_defaults_and_missing_values(self) -> None:
        svg = charts.render_compare_og_svg({}, {"provider": "X"}, {"provider": "Y", "overall_score": float("nan")})
        texts = [t.text for t in parse(svg).iter(SVG_NS + "text")]
        self.assertIn("RPCVitals", texts)
        self.assertIn("Core RPC Vitals", texts)
        self.assertIn("Global P50 - ms", texts)
        self.assertIn("No overlapping dimension scores in this snapshot", texts)
        self.assertEqual(texts.count("-"), 2)
        for retired in RETIRED:
            self.assertNotIn(retired.lower(), svg.lower())

    def test_escapes_hostile_config_and_names(self) -> None:
        svg = charts.render_compare_og_svg({"brand_name": XSS, "site_origin": XSS}, {**A, "provider": XSS}, B)
        parse(svg)
        self.assertNotIn("<script>", svg)


class ParetoTests(SvgHygiene):
    ROWS = [
        {"provider": "Far", "global_hub_p50_ms": 350.0, "cost_usd_per_1m_cu": 2.0},
        {"provider": "Fast", "global_hub_p50_ms": 30.0, "cost_usd_per_1m_cu": 5.0},
        {"provider": "Pricey", "global_hub_p50_ms": 40.0, "cost_usd_per_1m_cu": 9.0},
        {"provider": "NoPrice", "global_hub_p50_ms": 60.0},
    ]

    def kinds(self, svg: str) -> dict[str, str]:
        out = {}
        for g in parse(svg).iter(SVG_NS + "g"):
            if g.get("class") == "pareto-point":
                out[g.find(SVG_NS + "text").text] = g.get("data-pareto")
        return out

    def test_classifies_front_dominated_unpriced(self) -> None:
        svg = charts.render_pareto_svg(self.ROWS)
        self.assert_clean(svg)
        self.assertEqual(self.kinds(svg), {"Far": "front", "Fast": "front", "Pricey": "dominated",
                                           "NoPrice": "unpriced"})
        self.assertIn("pareto-front-line", svg)
        self.assertEqual(parse(svg).get("viewBox"), "0 0 760 300")

    def test_reuses_scoring_frontier_ssot(self) -> None:
        with mock.patch.object(scoring, "compute_pareto_frontier", wraps=scoring.compute_pareto_frontier) as spy:
            charts.render_pareto_svg(self.ROWS)
        spy.assert_called_once()
        self.assertNotIn("def compute_pareto_frontier", (REPO_ROOT / "site" / "charts.py").read_text())

    def test_dynamic_x_axis_has_no_80ms_cap(self) -> None:
        root = parse(charts.render_pareto_svg(self.ROWS))
        far = next(g for g in root.iter(SVG_NS + "g") if g.get("class") == "pareto-point"
                   and g.find(SVG_NS + "text").text == "Far")
        cx = float(far.find(SVG_NS + "circle").get("cx"))
        self.assertLess(cx, 760 - 22)
        self.assertGreater(cx, 500)
        ticks = [t.text for t in root.iter(SVG_NS + "text") if (t.text or "").replace(",", "").isdigit()]
        self.assertGreaterEqual(max(int(t.replace(",", "")) for t in ticks), 350)

    def test_rejects_nan_inf_negative_bool_and_duplicates(self) -> None:
        rows = self.ROWS + [
            {"provider": "NaN", "global_hub_p50_ms": float("nan"), "cost_usd_per_1m_cu": 1.0},
            {"provider": "Inf", "global_hub_p50_ms": 20.0, "cost_usd_per_1m_cu": float("inf")},
            {"provider": "Neg", "global_hub_p50_ms": -1.0, "cost_usd_per_1m_cu": 1.0},
            {"provider": "Bool", "global_hub_p50_ms": True, "cost_usd_per_1m_cu": 1.0},
            {"provider": "Huge", "global_hub_p50_ms": 1e12, "cost_usd_per_1m_cu": 1.0},
            {"provider": "BadX", "x": float("nan"), "global_hub_p50_ms": 10.0, "cost_usd_per_1m_cu": 0.1},
            {"provider": "Fast", "global_hub_p50_ms": 1.0, "cost_usd_per_1m_cu": 0.01},
            "junk", None,
        ]
        svg = charts.render_pareto_svg(rows)  # type: ignore[arg-type]
        self.assert_clean(svg)
        kinds = self.kinds(svg)
        for name in ("NaN", "Neg", "Bool", "Huge", "BadX"):
            self.assertNotIn(name, kinds)
        self.assertEqual(kinds["Inf"], "unpriced")  # latency valid, cost rejected -> never placed as priced
        self.assertEqual(kinds["Fast"], "front")  # first row with an ID wins; the later duplicate is ignored
        self.assertNotIn("1.0 ms", svg)

    def test_empty_inputs_render_placeholder(self) -> None:
        for rows in ([], None, [{"provider": "x"}], [{"global_hub_p50_ms": 5}]):
            svg = charts.render_pareto_svg(rows)  # type: ignore[arg-type]
            self.assert_clean(svg)
            self.assertIn("No latency/cost pairs", svg)

    def test_all_free_costs_and_single_point(self) -> None:
        svg = charts.render_pareto_svg([{"provider": "A", "x": 10, "y": 0}, {"provider": "B", "x": 12, "y": 0}])
        self.assert_clean(svg)
        self.assertEqual(self.kinds(svg), {"A": "front", "B": "dominated"})
        self.assertNotIn("pareto-front-line", charts.render_pareto_svg([{"provider": "A", "x": 10, "y": 1}]))

    def test_labels_avoid_collisions(self) -> None:
        rows = [{"provider": f"Provider-{i}", "x": 30.0 + i * 0.5, "y": 2.0 + i * 0.05} for i in range(6)]
        root = parse(charts.render_pareto_svg(rows))
        boxes = []
        for g in root.iter(SVG_NS + "g"):
            if g.get("class") != "pareto-point":
                continue
            t = g.find(SVG_NS + "text")
            x, y, w = float(t.get("x")), float(t.get("y")), len(t.text) * 17 * 0.56
            x0 = x - w if t.get("text-anchor") == "end" else x - w / 2 if t.get("text-anchor") == "middle" else x
            self.assertGreaterEqual(x0, 0)
            self.assertLessEqual(x0 + w, 760)
            boxes.append((x0, y - 13.6, x0 + w, y + 4.25))
        overlaps = sum(1 for i, a in enumerate(boxes) for b in boxes[i + 1:]
                       if a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3])
        self.assertLessEqual(overlaps, 1)

    def test_escapes_provider_names(self) -> None:
        svg = charts.render_pareto_svg([{"provider": XSS, "x": 10, "y": 1}])
        self.assert_clean(svg)
        self.assertNotIn("<script>", svg)


class SourceHygieneTests(unittest.TestCase):
    def test_sources_stay_small_stdlib_and_neutral(self) -> None:
        limits = {"site/icons.py": 240, "site/charts.py": 500}
        for rel, limit in limits.items():
            text = (REPO_ROOT / rel).read_text(encoding="utf-8")
            self.assertLessEqual(len(text.splitlines()), limit, rel)
            for retired in RETIRED:
                self.assertNotIn(retired.lower(), text.lower(), rel)
            self.assertIsNone(re.search(r"https?://(?!www\.w3\.org/2000/svg)", text), rel)
            imports = set(re.findall(r"^\s*(?:import|from)\s+([a-z_]+)", text, re.M))
            self.assertLessEqual(imports, {"__future__", "colorsys", "hashlib", "html", "re", "typing", "math",
                                           "pathlib", "sys", "scoring", "icons"}, rel)


if __name__ == "__main__":
    unittest.main()
