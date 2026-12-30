#!/usr/bin/env python3
"""Anti-false-green contracts of the global ranking quorum: when it may rank, what a paused site must not say, and which
records may (not) vouch for a region. Pure in-memory / temp-dir tests, no network."""

from __future__ import annotations

import argparse
import contextlib
import copy
import gzip
import json
import pathlib
import random
import re
import sys
import tempfile
import unittest
from typing import Any, Iterator
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for sub in ("", "collector", "site", "scripts", "tests"):
    sys.path.insert(0, str(REPO_ROOT / sub))

import build_site  # noqa: E402
import check_seo  # noqa: E402
import invoke_lambda_probes as invoker  # noqa: E402
import leaderboard  # noqa: E402
import og_png  # noqa: E402
import probe_daemon as daemon  # noqa: E402
import render_html as rh  # noqa: E402
import render_seo_pages as seo  # noqa: E402
import scoring  # noqa: E402
from aggregator import run_aggregator as agg  # noqa: E402
from aggregator import store  # noqa: E402
from quorum_fixtures import online_probes  # noqa: E402

CONFIG_PATH = REPO_ROOT / "config" / "providers.example.json"
CFG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
CITY = {r["id"]: r["city"] for r in CFG["probe_regions"]}
ALL = list(CITY)
# Provider names come from the config SSOT, never hardcoded (NR-03).
PROVS = [p["name"] for p in CFG["providers"] if p.get("endpoint_kind") == "product"]
PA, PB = PROVS[0], PROVS[1]
DEMO = next(p["name"] for p in CFG["providers"] if p.get("endpoint_kind") == "demo")
NOW = 1_800_000_000.0
FIVE_THREE = ["eu-fra", "na-ewr", "na-sjc", "ap-sin", "ap-nrt"]  # EU, NA, AS
FIVE_TWO = ["na-ewr", "na-sjc", "ap-sin", "ap-nrt", "ap-sel"]  # NA, AS
SEVEN_FOUR = [*FIVE_THREE, "ap-sel", "oc-syd"]  # EU, NA, AS, OC


def _doc(measured: list[str], online: list[str] | None = None, tier: str = "public",
         providers: list[str] | None = None) -> dict[str, Any]:
    """Fully covered snapshot: every product provider measured in ``measured``, the first one always the quickest."""
    names = providers if providers is not None else PROVS
    rel = {"samples": 40, "success_rate": 1.0, "error_rate": 0.0, "p95_ms": 160.0, "jitter_p99_p50": 1.5,
           "region_p95_ms": {rid: 90.0 for rid in measured}, "tail_source": "exact_pooled_samples"}
    return {
        "kind": "aggregate_snapshot", "tier": tier, "window_hours": 24, "timestamp_utc": "2026-12-30T00:00:00Z",
        "observed_at": "2026-12-30T00:00:00Z", "build_timestamp_utc": "2026-12-30T00:05:00Z",
        "competitor_8hub_post_p50_ms": {CITY[rid]: {p: 40.0 + 10 * i + j for i, p in enumerate(names)}
                                        for j, rid in enumerate(measured)},
        "post_p50_ms": {"eu_vantage": {p: {"eth_blockNumber": 40.0, "eth_call": 44.0} for p in names}, "apac_vantage": {}},
        "method_reliability": {p: {"eth_blockNumber": 1.0, "eth_call": 1.0} for p in names},
        "reliability_24h": {p: dict(rel) for p in names},
        "multichain_matrix": {"eth": {p: 40.0 + i for i, p in enumerate(names)}, "base": {p: 30.0 + i for i, p in enumerate(names)}},
        "real_workload": {p: {"getlogs_1000": {"samples": 2, "success_rate": 1.0, "block_span": 1000 - 100 * i,
                                               "est_1m_backfill_secs": 90.0 + i},
                              "deep_archive": {"samples": 2, "success_rate": 1.0, "p50_ms": 40.0}} for i, p in enumerate(names)},
        "freshness_race_eu": {"eth_mainnet_samples": [
            {"block": 21000000 + i, "leader": names[0], "region_id": measured[0], "deltas_ms": {p: 5.0 * j for j, p in enumerate(names)}}
            for i in range(3)] if measured else []},
        "probes_status": online_probes(CFG, "2026-12-30T00:00:00Z", measured if online is None else online)}


def _lb(doc: dict[str, Any]) -> dict[str, Any]:
    return leaderboard.compute_leaderboard(copy.deepcopy(doc), cfg=CFG)


def _row(lb: dict[str, Any], name: str) -> dict[str, Any]:
    return next(r for r in lb["providers"] if r["provider"] == name)


class TestQuorumVerdict(unittest.TestCase):
    def assert_paused(self, lb: dict[str, Any], regions: int, continents: int) -> None:
        got = {k: lb["global_ranking"][k] for k in ("status", "reason", "verified_regions", "distinct_continents",
                                                    "required_regions", "required_continents")}
        self.assertEqual(got, {"status": "paused", "reason": "insufficient_regional_coverage", "verified_regions": regions,
                               "distinct_continents": continents, "required_regions": 5, "required_continents": 3})
        self.assertEqual({r["provider"] for r in lb["providers"]}, set(PROVS))
        for r in lb["providers"]:
            self.assertEqual((r["rank"], r["rankable"], r["provisional"], r["overall_score"], r["score_6d"], r["is_pareto_optimal"],
                              r["rank_status"]), (None, False, True, None, None, False, "paused_insufficient_coverage"))
            leftovers = [r["score_lo"], r["score_hi"], *r["scores"].values(), *r["dimension_scores"].values()]
            self.assertEqual(set(leftovers), {None}, "a composite must not be recomputable from the published row")
        self.assertEqual([r["provider"] for r in lb["providers"]], sorted(PROVS, key=str.casefold))

    def test_all_seven_and_five_regions_on_three_continents_rank(self) -> None:
        for regions, continents in ((ALL, 5), (SEVEN_FOUR, 4), (FIVE_THREE, 3)):
            with self.subTest(regions=regions):
                lb = _lb(_doc(regions))
                g = lb["global_ranking"]
                self.assertEqual((g["status"], g["verified_regions"], g["distinct_continents"]), ("active", len(regions), continents))
                self.assertEqual([r["rank"] for r in lb["providers"]], [1, 2, 3, 4])
                self.assertEqual({r["rank_status"] for r in lb["providers"]}, {"ranked"})
                self.assertTrue(all(r["overall_score"] is not None and r["rankable"] for r in lb["providers"]))

    def test_two_continents_four_regions_or_europe_only_pause(self) -> None:
        for regions, continents in ((FIVE_TWO, 2), (["eu-fra", "na-ewr", "ap-sin", "oc-syd"], 4), (["eu-fra"], 1), ([], 0)):
            with self.subTest(regions=regions):
                self.assert_paused(_lb(_doc(regions)), len(regions), continents)

    def test_a_region_needs_both_a_live_probe_and_a_valid_measurement(self) -> None:
        self.assert_paused(_lb(_doc(["eu-fra"], online=ALL)), 1, 1)  # every probe beats, only one measures
        self.assert_paused(_lb(_doc(ALL, online=["eu-fra"])), 1, 1)  # old measurements of probes that went away
        doc = _doc(ALL)
        for rid in ALL[1:]:
            doc["competitor_8hub_post_p50_ms"][CITY[rid]] = dict.fromkeys(PROVS)  # probed, every provider failed
        self.assert_paused(_lb(doc), 1, 1)

    def test_a_fresh_heartbeat_never_revives_an_old_ethereum_sample(self) -> None:
        for stamp, status in (("2026-12-29T23:59:00Z", "active"), ("2026-12-29T02:00:00Z", "paused"), (None, "paused")):
            doc = _doc(ALL)
            for p in doc["probes_status"]:
                p.update(last_heartbeat_utc="2026-12-30T00:04:45Z", eth_sample_utc_by_provider=dict.fromkeys(PROVS, stamp))
            self.assertEqual(_lb(doc)["global_ranking"]["status"], status, stamp)

    def test_only_dated_evidence_of_a_production_endpoint_verifies_a_region(self) -> None:
        fresh, old = "2026-12-30T00:00:00Z", "2026-12-29T06:00:00Z"
        for dated in ({DEMO: fresh}, {DEMO: fresh, **dict.fromkeys(PROVS, old)}, {}, None, [PA], {PA: ""}, {PA: 5}, {"Unlisted": fresh}):
            doc = _doc(ALL)
            for p in doc["probes_status"]:  # the region-level date stays fresh: it says nothing about who was measured
                p.update(last_eth_sample_utc=fresh, eth_sample_utc_by_provider=dated)
            for cells in doc["competitor_8hub_post_p50_ms"].values():
                cells[DEMO] = 5.0
            with self.subTest(dated=dated):
                self.assert_paused(_lb(doc), 0, 0)

    def test_region_and_provider_admission_read_the_same_fresh_samples(self) -> None:
        """A provider with a 24h latency in every hub but fresh samples in only two of them gets no global rank."""
        for fresh_regions, ranked in ((2, False), (3, True)):
            doc = _doc(ALL)
            for p in doc["probes_status"][fresh_regions:]:
                p["eth_sample_utc_by_provider"][PA] = "2026-12-29T06:00:00Z"
            lb = _lb(doc)
            row = _row(lb, PA)
            with self.subTest(fresh_regions=fresh_regions):
                self.assertEqual((lb["global_ranking"]["status"], lb["global_ranking"]["verified_regions"], row["sample_n"]),
                                 ("active", len(ALL), len(ALL)))
                self.assertEqual((row["rank"] is not None, row["rank_status"]),
                                 (ranked, "ranked" if ranked else "unranked_insufficient_regions"))
                self.assertEqual(sum(r["rank"] is not None for r in lb["providers"]), len(PROVS) - (not ranked))

    def test_an_unknown_region_cannot_borrow_a_configured_city(self) -> None:
        doc = _doc(FIVE_THREE)
        doc["probes_status"][0]["region_id"] = "xx-new"  # still reports city Frankfurt
        self.assertEqual(_lb(doc)["global_ranking"]["verified_regions"], 4)

    def test_malformed_quorum_config_never_weakens_the_gate(self) -> None:
        for bad in (None, [], {}, {"min_regions": 0}, {"min_regions": "1"}, {"min_regions": True}, {"min_regions": -3}):
            self.assertEqual(leaderboard.ranking_quorum({"ranking_quorum": bad}), leaderboard.DEFAULT_RANKING_QUORUM)
        self.assertEqual(CFG["ranking_quorum"], leaderboard.DEFAULT_RANKING_QUORUM)

    def test_provider_measured_in_two_regions_gets_no_global_rank(self) -> None:
        doc = _doc(ALL)
        for rid in ALL[2:]:
            del doc["competitor_8hub_post_p50_ms"][CITY[rid]][PA]
        lb = _lb(doc)
        self.assertEqual(lb["global_ranking"]["status"], "active")
        row = _row(lb, PA)
        self.assertEqual((row["rank"], row["rankable"], row["provisional"], row["rank_status"], row["is_pareto_optimal"]),
                         (None, False, True, "unranked_insufficient_regions", None))
        self.assertIsNotNone(row["overall_score"], "the measured score stays disclosed")
        self.assertEqual([r["rank"] for r in lb["providers"]], [1, 2, 3, None], "no gap where the provider would have been")


class TestSurvivorshipBias(unittest.TestCase):
    SENT = {"request_attempts": 40, "request_successes": 0}

    def _pair(self, regions: list[str], sydney: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        """PA and PB answer identically everywhere except Sydney, where PB needs 360 ms and PA returns ``sydney`` (``None``:
        every request it was sent there failed)."""
        doc = _doc(regions)
        for city, cells in doc["competitor_8hub_post_p50_ms"].items():
            cells[PA] = cells[PB] = 50.0
            if city == CITY["oc-syd"]:
                cells[PA], cells[PB] = sydney, 360.0
        if sydney is None:
            doc["hub_requests"] = {CITY["oc-syd"]: {PA: self.SENT}}
        lb = _lb(doc)
        return _row(lb, PA), _row(lb, PB)

    def test_failing_a_far_hub_never_beats_answering_it(self) -> None:
        for regions in (ALL, SEVEN_FOUR, ["eu-fra", "na-ewr", "ap-sin", "oc-syd", "sa-gru"]):
            down, up = self._pair(regions, None)
            with self.subTest(regions=len(regions)):
                self.assertEqual((down["penalized_hubs"], up["penalized_hubs"]), ([CITY["oc-syd"]], []))
                self.assertLess(down["dimension_scores"]["global_latency"], up["dimension_scores"]["global_latency"])
                self.assertLess(down["overall_score"], up["overall_score"])
                self.assertIsNone(down["hubs_ms"][CITY["oc-syd"]], "the penalty is never published as a measurement")
                self.assertEqual([down[k] for k in ("global_hub_p50_ms", "global_hub_avg_ms", "best_hub_ms", "worst_hub_ms")], [50.0] * 4)
                self.assertEqual(down["sample_n"], len(regions) - 1)

    def test_penalty_is_the_worst_latency_anchor(self) -> None:
        self.assertEqual(scoring.HUB_FAILURE_PENALTY_MS, 2000.0)
        self.assertGreater(1 / len(ALL), 0.05, "one lost hub owns the scored P95 only while it is over 5% of the fleet")
        down, _ = self._pair(["eu-fra", "na-ewr", "ap-sin", "oc-syd", "sa-gru"], None)
        # Scored hub P50 is the median of 50, 50, 50, 50 and 2000 ms; the lost hub owns the scored P95, which is worth 0.
        self.assertAlmostEqual(down["dimension_scores"]["global_latency"],
                               0.6 * scoring.anchor_score(50.0, *scoring.ANCHORS["latency_p50_ms"]), places=1)

    def _mostly_down(self, regions: list[str], up: int) -> dict[str, Any]:
        """PB is the quickest endpoint in the first ``up`` hubs and fails every request in all the others."""
        doc = _doc(regions)
        for i, rid in enumerate(regions):
            doc["competitor_8hub_post_p50_ms"][CITY[rid]][PB] = 10.0 if i < up else None
        doc["hub_requests"] = {CITY[rid]: {PB: self.SENT} for rid in regions[up:]}
        return _lb(doc)

    def test_the_penalty_is_scored_but_never_shown_as_a_measured_latency(self) -> None:
        for regions, up, status in ((ALL, 3, "active"), (["eu-fra", "na-ewr", "ap-sin"], 1, "paused")):
            lb = self._mostly_down(regions, up)
            row = _row(lb, PB)
            with self.subTest(status=status):
                self.assertEqual(lb["global_ranking"]["status"], status)
                self.assertEqual([row[k] for k in ("global_hub_p50_ms", "global_hub_avg_ms", "best_hub_ms", "worst_hub_ms")], [10.0] * 4)
                self.assertEqual(row["penalized_hubs"], [CITY[r] for r in regions[up:]] if status == "active" else [])
                drawn: list[str] = []
                real = og_png.Canvas.text

                def spy(cv: Any, x: int, y: int, s: Any, *a: Any, _drawn: list[str] = drawn, **k: Any) -> int:
                    _drawn.append(str(s))
                    return real(cv, x, y, s, *a, **k)
                with mock.patch.object(og_png.Canvas, "text", spy):
                    og_png.render_provider_og_png(lb["site"], row)
                p50 = next(s for s in drawn if s.startswith("Region P50" if status == "paused" else "Global P50"))
                self.assertRegex(p50, r" 10(\.0)? ms$")
                page = seo.render_provider_detail_html(lb, row)
                self.assertIn("hub P50 is 10 ms, average 10 ms", page)
                self.assertFalse([s for s in [*drawn, page] if re.search(r"\b2,?000(\.0)? ms", s)])
        active = _row(self._mostly_down(ALL, 3), PB)
        self.assertEqual(active["dimension_scores"]["global_latency"], 0.0, "most hubs lost: scored P50 and P95 are both 2000 ms")

    def test_a_lost_hub_buys_no_place_on_the_pareto_frontier(self) -> None:
        """Its measured P50 is the quickest of all, so a frontier over measured latencies would wrongly admit it."""
        lb = self._mostly_down(ALL, 3)
        row = _row(lb, PB)
        self.assertEqual(min(r["global_hub_p50_ms"] for r in lb["providers"]), row["global_hub_p50_ms"])
        self.assertEqual((row["price_verified"], row["is_pareto_optimal"]), (True, False))
        svg = rh.render_pareto_svg(lb["providers"])
        dots = {n: kind for kind, n in re.findall(r'data-pareto="(\w+)">.*?<title>(.*?): P50', svg)}
        self.assertEqual(dots[PB], "dominated")
        self.assertIn("front", dots.values())

    def test_a_hub_where_everyone_failed_is_a_probe_fault(self) -> None:
        doc = _doc(ALL)
        want = {r["provider"]: r["global_hub_p50_ms"] for r in _lb(_doc([r for r in ALL if r != "oc-syd"]))["providers"]}
        doc["competitor_8hub_post_p50_ms"][CITY["oc-syd"]] = dict.fromkeys(PROVS)
        for i, rid in enumerate(r for r in ALL if r != "oc-syd"):
            doc["competitor_8hub_post_p50_ms"][CITY[rid]] = {p: 40.0 + 10 * k + i for k, p in enumerate(PROVS)}
        lb = _lb(doc)
        self.assertEqual({r["provider"]: r["global_hub_p50_ms"] for r in lb["providers"]}, want)
        self.assertTrue(all(r["penalized_hubs"] == [] for r in lb["providers"]))

    def test_a_provider_never_probed_at_a_hub_is_not_blamed_for_it(self) -> None:
        doc = _doc(ALL)
        del doc["competitor_8hub_post_p50_ms"][CITY["oc-syd"]][PA]
        self.assertEqual(_row(_lb(doc), PA)["penalized_hubs"], [])

    def test_a_null_hub_is_a_failure_only_with_real_failed_requests(self) -> None:
        for counts, failed in (({"request_attempts": 0, "request_successes": 0}, False), ({"request_attempts": 12, "request_successes": 12}, False),
                               ({"request_attempts": 12, "request_successes": 1}, False), (None, False), ({}, False), (self.SENT, True)):
            doc = _doc(ALL)
            doc["competitor_8hub_post_p50_ms"][CITY["oc-syd"]][PA] = None
            doc["hub_requests"] = {CITY["oc-syd"]: {PA: counts}}
            with self.subTest(counts=counts):
                self.assertEqual(_row(_lb(doc), PA)["penalized_hubs"], [CITY["oc-syd"]] if failed else [])


class TestFullFleetPageBudget(unittest.TestCase):
    def test_home_of_a_fully_measured_active_fleet_stays_inside_the_gzip_budget(self) -> None:
        """Every configured hub measured with noisy values and the ranking active."""
        rng, doc = random.Random(17), _doc(ALL)
        for cells in doc["competitor_8hub_post_p50_ms"].values():
            cells.update({p: round(rng.uniform(5, 400), 1) for p in cells})
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "full.json").write_text(json.dumps(doc), encoding="utf-8")
            lb = build_site.build_site(root / "full.json", root / "dist", CONFIG_PATH)
            self.assertEqual((lb["global_ranking"]["status"], lb["global_ranking"]["verified_regions"]), ("active", len(ALL)))
            home = (root / "dist" / "index.html").read_bytes()
            self.assertIn(f"{len(ALL)}-Hub Avg / P50".encode(), home)
            self.assertLessEqual(len(gzip.compress(home, 9)), 27_800)

    def test_full_history_both_tiers_and_all_chains_fit_on_every_page(self) -> None:
        rng = random.Random(19)
        chains = [c["chain"] for c in leaderboard.load_workloads(CONFIG_PATH)["multichain_catalog"]]
        paid = [p["name"] for p in CFG["providers"] if p.get("paid_env_var")]
        snapshot = 1_798_588_800  # 2026-12-30T00:00:00Z, the observation time in _doc
        days = [store.utc_day(snapshot - i * 86400) for i in reversed(range(agg.TREND_DAYS))]

        def ms() -> float:
            return round(rng.uniform(5, 1200), 1)

        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            dist = root / "dist"
            for tier, names in (("public", PROVS), ("paid", paid)):
                doc = _doc(ALL, tier=tier, providers=names)
                for cells in doc["competitor_8hub_post_p50_ms"].values():
                    cells.update({p: ms() for p in names})
                doc["multichain_matrix"] = {ch: {p: ms() for p in names} for ch in chains}
                doc["trend_7d"] = {"chain": "eth", "days": days, "p50_ms": {p: [ms() for _ in days] for p in names}}
                samples = []
                for i in range(agg.FRESHNESS_SAMPLES_MAX):
                    leader = rng.choice(names)
                    samples.append({"block": 22000000 + i * 300, "slot_timestamp": snapshot - (agg.FRESHNESS_SAMPLES_MAX - i) * 3600,
                                    "leader": leader, "region_id": "eu-fra" if i % 2 else "na-ewr",
                                    "deltas_ms": {p: 0 if p == leader else ms() for p in names}})
                doc["freshness_race_eu"]["eth_mainnet_samples"] = samples
                (root / f"{tier}.json").write_text(json.dumps(doc), encoding="utf-8")
            build_site.build_site(root / "public.json", dist, CONFIG_PATH, paid_input=root / "paid.json")
            pages = list(dist.rglob("*.html"))
            self.assertGreater(len(pages), 60)
            for path in pages:
                raw = path.read_bytes()
                limit = 27_800 if path == dist / "index.html" else check_seo.MAX_GZIP_BYTES
                self.assertLessEqual(len(gzip.compress(raw, 9)), limit, path.relative_to(dist))
            for path in (dist / "index.html", dist / "paid/index.html"):
                page = path.read_text(encoding="utf-8")
                self.assertIn(f"{len(ALL)}-Hub Avg / P50", page)
                self.assertIn('class="chart-svg trend-svg"', page)
                self.assertIn("Multi-Chain Coverage Matrix", page)


LD_RE = re.compile(r'<script type="application/ld\+json">(.*?)</script>', re.S)
CLAIMS = {
    "numbered rank badge": re.compile(r"rank-badge[^>]*>\s*#\d"),
    "numbered row": re.compile(r"data-rank=.\d"),
    "markdown rank": re.compile(r"\| #\d{1,3} \||^- #\d", re.M),
    "headline champion": re.compile(r"Fastest Global P50|Fastest Head P50|Freshest Block Data|Top Core Vitals|Top measured|"
                                    r"Current Top 3|Leader \(#1\)|fastest measured|leads on|\brank #\d", re.I),
    "pareto claim": re.compile(r"data-pareto=.front|Pareto-optimal</text>"),
    "global latency figure": re.compile(r"Global (?:Hub )?P50(?! - ms)|Global hub P50 is"),
}


def _ld_nodes(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
    for child in node.values() if isinstance(node, dict) else node if isinstance(node, list) else ():
        yield from _ld_nodes(child)


def ranking_claims(root: pathlib.Path) -> dict[str, set[str]]:
    """Every global rank / champion claim in the text files and JSON-LD of a built site, by kind."""
    hits: dict[str, set[str]] = {}
    for path in sorted(p for p in root.rglob("*") if p.suffix in (".html", ".txt", ".md", ".json", ".svg")):
        body, rel = path.read_text(encoding="utf-8"), path.relative_to(root).as_posix()
        for kind, pat in CLAIMS.items():
            if pat.search(body):
                hits.setdefault(kind, set()).add(rel)
        for raw in LD_RE.findall(body) if path.suffix == ".html" else ():
            if any(n.get("@type") == "ItemList" for n in _ld_nodes(json.loads(raw))):
                hits.setdefault("json-ld ItemList", set()).add(rel)
        if path.suffix == ".json":
            for n in _ld_nodes(json.loads(body)):
                if isinstance(n.get("rank"), int) or n.get("rankable") is True or n.get("is_pareto_optimal") is True:
                    hits.setdefault("json rank", set()).add(rel)
                if str(n.get("evidence_scope")).endswith("_telemetry") and any(
                        n["value"].get(k) for k in ("min_provider", "max_provider")):
                    hits.setdefault("citable champion", set()).add(rel)
    return hits


class TestPausedSite(unittest.TestCase):
    """One real build per state. The active build proves that the scanner sees every claim it later finds absent."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls._tmp.cleanup)
        root = pathlib.Path(cls._tmp.name)
        cls.drawn: dict[str, list[str]] = {}
        cls.lb: dict[str, dict[str, Any]] = {}
        real = og_png.Canvas.text
        for state, regions in (("active", ALL), ("paused", ["eu-fra"])):
            texts = cls.drawn[state] = []

            def spy(cv: Any, x: int, y: int, s: Any, *a: Any, _texts: list[str] = texts, **k: Any) -> int:
                _texts.append(str(s))
                return real(cv, x, y, s, *a, **k)
            for tier in ("public", "paid"):
                (root / f"{state}_{tier}.json").write_text(json.dumps(_doc(regions, tier=tier)), encoding="utf-8")
            with mock.patch.object(og_png.Canvas, "text", spy):
                cls.lb[state] = build_site.build_site(root / f"{state}_public.json", root / state, CONFIG_PATH,
                                                      paid_input=root / f"{state}_paid.json")
        cls.active, cls.paused = root / "active", root / "paused"

    def test_scanner_detects_every_claim_on_an_active_site(self) -> None:
        self.assertEqual(self.lb["active"]["global_ranking"]["status"], "active")
        hits = ranking_claims(self.active)
        self.assertEqual(set(hits), {*CLAIMS, "json-ld ItemList", "json rank", "citable champion"})
        for rel in ("index.html", "paid/index.html"):
            self.assertIn(rel, hits["json-ld ItemList"])
        self.assertIn("llms.txt", hits["headline champion"])
        self.assertIn("api/citable.json", hits["citable champion"])

    def test_paused_site_has_zero_ranks_and_zero_champions(self) -> None:
        self.assertEqual(self.lb["paused"]["global_ranking"]["status"], "paused")
        self.assertEqual(ranking_claims(self.paused), {})

    def test_paused_og_cards_draw_no_position(self) -> None:
        def positions(state: str) -> list[str]:
            return [s for s in self.drawn[state] if re.match(r"#\d", s)]
        self.assertTrue(positions("active"))
        self.assertEqual(positions("paused"), [])
        self.assertIn("Global ranking paused", self.drawn["paused"])
        self.assertNotIn("Global ranking paused", self.drawn["active"])

    def test_every_paused_page_says_so_and_stays_in_budget(self) -> None:
        pages = sorted(self.paused.rglob("*.html"))
        self.assertGreater(len(pages), 40)
        for page in pages:
            rel, raw = page.relative_to(self.paused).as_posix(), page.read_bytes()
            self.assertLessEqual(len(gzip.compress(raw, 9)), check_seo.MAX_GZIP_BYTES, rel)
            if rel not in ("404.html", "pricing/index.html"):
                self.assertIn("Global ranking paused: insufficient probe coverage (1/5 regions, 1/3 continents verified)",
                              raw.decode("utf-8"), rel)
        for name in ("llms.txt", "llms-full.txt", "api/v1/leaderboard.md"):
            self.assertIn("Only per-region measurements are shown.", (self.paused / name).read_text(encoding="utf-8"))

    def test_paused_site_still_publishes_regional_measurements(self) -> None:
        lb = json.loads((self.paused / "api/v1/leaderboard.json").read_text(encoding="utf-8"))
        self.assertEqual({r["provider"]: r["hubs_ms"][CITY["eu-fra"]] for r in lb["providers"]},
                         {p: 40.0 + 10 * i for i, p in enumerate(PROVS)})
        self.assertIn("40 ms", (self.paused / "index.html").read_text(encoding="utf-8"))
        stat = json.loads((self.paused / "api/stat/rpc-public-latency-p50.json").read_text(encoding="utf-8"))
        self.assertEqual(set(stat["value"]["regional_p50_ms"]), {CITY["eu-fra"]})
        self.assertEqual((stat["value"]["min_p50_ms"], stat["value"]["max_p50_ms"]), (None, None))
        slug = rh.ai.compare_slug(PA, PB)
        cmp_doc = json.loads((self.paused / f"api/v1/compare/{slug}.json").read_text(encoding="utf-8"))
        self.assertEqual(cmp_doc["benchmark_scope"], "full_benchmark", "a withheld score is not a missing measurement")
        self.assertEqual({m["winner"] for m in cmp_doc["summary"] + cmp_doc["dimensions"]}, {None})
        self.assertNotIn("not measured for", cmp_doc["answer_summary"])

    def test_active_ranking_without_any_ranked_row_promotes_nobody(self) -> None:
        lb = _lb(_doc(ALL))
        for r in lb["providers"]:
            r.update(rank=None, rankable=False, provisional=True, rank_status="unranked_low_coverage")
        self.assertEqual(rh._kpis(lb).count("title='Not measured yet'"), 3)
        self.assertNotIn("Top measured", rh.render_index_html(_lb(_doc(ALL)), paid_lb=lb))


def _rec(kind: str, ts: float, rid: str, tier: str | None, **extra: Any) -> dict[str, Any]:
    region = next(r for r in CFG["probe_regions"] if r["id"] == rid)
    rec = {"kind": kind, "ts_epoch": ts, "ts_utc": store.utc_iso(ts), "env": store.DEFAULT_ENV, "region_id": rid,
           "city": region["city"], "country": region["country"], "continent": region["continent"], **extra}
    return rec if tier is None else {**rec, "tier": tier}


def _eth(ts: float, rid: str, tier: str = "public", provider: str = PA, ms: float = 40.0, **extra: Any) -> dict[str, Any]:
    return _rec("latency", ts, rid, tier, **{
        "provider": provider, "chain": "eth", "method": "eth_blockNumber", "ok": True, "raw_samples_ms": [ms] * 3,
        "attempted_count": 4, "success_count": 4, **extra})


class TestTierAndRegionIdentity(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)

    def ingest(self, *recs: dict[str, Any]) -> list[str]:
        with self.conn:
            return [store.ingest_record(self.conn, r, now=NOW, env=store.DEFAULT_ENV) for r in recs]

    def snap(self, tier: str = "public") -> dict[str, Any]:
        return agg.build_tier_snapshot(self.conn, CFG, tier, now=NOW, window_hours=24, env=store.DEFAULT_ENV, stale_secs=9000)

    def test_fresh_paid_heartbeats_never_refresh_an_old_public_snapshot(self) -> None:
        old, fresh = NOW - 22 * 3600, NOW - 15
        verdicts = self.ingest(*[r for rid in ALL for r in (
            *(_eth(old, rid, provider=p) for p in PROVS), _rec("heartbeat", old, rid, "public"), _rec("heartbeat", fresh, rid, "paid"))])
        self.assertEqual(set(verdicts), {"inserted"})
        pub = self.snap()
        self.assertEqual((pub["observed_at"], pub["timestamp_utc"]), (store.utc_iso(old), store.utc_iso(old)))
        self.assertEqual({p["status"] for p in pub["probes_status"]}, {"stale"})
        self.assertEqual({p["last_heartbeat_utc"] for p in pub["probes_status"]}, {store.utc_iso(old)})
        lb = _lb(pub)
        self.assertEqual((lb["snapshot_timestamp_utc"], lb["global_ranking"]["status"]), (store.utc_iso(old), "paused"))
        paid = self.snap("paid")
        self.assertEqual({p["status"] for p in paid["probes_status"]}, {"online"})
        self.assertEqual(_lb(paid)["global_ranking"]["verified_regions"], 0, "heartbeats alone verify nothing")
        for tier in store.TIERS:
            lines = agg.export_evidence(self.conn, NOW - 86400, NOW, tier)[0].splitlines()
            self.assertEqual({json.loads(ln)["tier"] for ln in lines}, {tier})

    def test_same_records_in_the_right_tier_do_rank(self) -> None:
        self.ingest(*[r for rid in ALL for r in (*(_eth(NOW - 60, rid, provider=p) for p in PROVS),
                                                 _rec("heartbeat", NOW - 15, rid, "public"))])
        lb = _lb(self.snap())
        self.assertEqual((lb["global_ranking"]["status"], lb["global_ranking"]["verified_regions"]), ("active", len(ALL)))

    def test_heartbeat_without_a_tier_is_rejected(self) -> None:
        self.assertEqual(self.ingest(_rec("heartbeat", NOW - 5, "eu-fra", None), _rec("heartbeat", NOW - 5, "eu-fra", "gold")),
                         ["skipped:invalid_tier"] * 2)

    def test_auxiliary_records_never_date_the_ranked_measurements(self) -> None:
        aux = _eth(NOW - 15, "eu-fra", chain="base", collector_role="auxiliary")
        self.ingest(aux)
        self.assertEqual(self.snap()["observed_at"], store.utc_iso(NOW - 15), "alone it is honestly dated")
        self.ingest(_eth(NOW - 22 * 3600, "eu-fra"))
        self.assertEqual(self.snap()["observed_at"], store.utc_iso(NOW - 22 * 3600))

    def test_a_fresh_demo_endpoint_never_vouches_for_old_production_measurements(self) -> None:
        old, fresh = NOW - 18 * 3600, NOW - 60
        self.ingest(*[r for rid in ALL for r in (*(_eth(old, rid, provider=p) for p in PROVS), _eth(fresh, rid, provider=DEMO),
                                                 _rec("heartbeat", NOW - 15, rid, "public"))])
        snap = self.snap()
        self.assertEqual({p["status"] for p in snap["probes_status"]}, {"online"})
        self.assertEqual({p["last_eth_sample_utc"] for p in snap["probes_status"]}, {store.utc_iso(old)})
        self.assertEqual({n for p in snap["probes_status"] for n in p["eth_sample_utc_by_provider"]}, set(PROVS))
        self.assertEqual((snap["observed_at"], snap["latest_valid_eth_utc"]), (store.utc_iso(old),) * 2)
        ranking = _lb(snap)["global_ranking"]
        self.assertEqual((ranking["status"], ranking["verified_regions"]), ("paused", 0))

    def test_a_paid_endpoint_is_a_product_whatever_the_public_entry_point(self) -> None:
        self.ingest(*(_eth(NOW - 60, rid, tier="paid", provider=DEMO) for rid in ALL))
        self.assertEqual(self.snap("paid")["latest_valid_eth_utc"], store.utc_iso(NOW - 60))
        self.assertIsNone(self.snap()["latest_valid_eth_utc"], "and never evidence for the public tier")

    def test_two_fresh_regions_of_one_provider_are_two_whatever_the_24h_matrix_holds(self) -> None:
        self.ingest(*[r for i, rid in enumerate(ALL) for r in (
            _eth(NOW - (60 if i < 2 else 18 * 3600), rid, provider=PA), *(_eth(NOW - 60, rid, provider=p) for p in PROVS[1:]),
            _rec("heartbeat", NOW - 15, rid, "public"))])
        snap = self.snap()
        self.assertEqual(sum(cells[PA] is not None for cells in snap["competitor_8hub_post_p50_ms"].values()), len(ALL))
        fresh = leaderboard.fresh_eth_providers(snap, CFG, snap["competitor_8hub_post_p50_ms"])
        self.assertEqual({p: sum(p in names for names in fresh.values()) for p in PROVS}, {PA: 2, **dict.fromkeys(PROVS[1:], len(ALL))})
        lb = _lb(snap)
        self.assertEqual((lb["global_ranking"]["status"], _row(lb, PA)["rankable"], _row(lb, PA)["rank"]), ("active", False, None))

    def test_only_a_valid_production_ethereum_sample_dates_the_snapshot(self) -> None:
        old, fresh = NOW - 22 * 3600, NOW - 15
        failure = {"ok": False, "error": "http_503", "raw_samples_ms": [], "success_count": 0}
        self.ingest(_eth(fresh, "eu-fra", chain="base"), _eth(fresh, "eu-fra", **failure), _eth(fresh, "eu-fra", provider=DEMO),
                    _eth(fresh, "eu-fra", tier="paid"), _rec("workload", fresh, "eu-fra", "public", provider=PA, chain="eth",
                                                             workload="getlogs_1000", ok=True, latency_ms=9.0))
        snap = self.snap()
        self.assertEqual((snap["latest_valid_eth_utc"], _lb(snap)["latest_valid_eth_utc"]), (None, None))
        self.ingest(_eth(old, "eu-fra"))
        snap = self.snap()
        self.assertEqual((snap["latest_valid_eth_utc"], snap["observed_at"], snap["timestamp_utc"]), (store.utc_iso(old),) * 3)
        lb = _lb(snap)
        self.assertEqual((lb["latest_valid_eth_utc"], lb["snapshot_timestamp_utc"]), (store.utc_iso(old),) * 2)

    def test_hub_penalty_needs_requests_that_were_sent_and_all_failed(self) -> None:
        cases = {
            "nothing sent": ({"ok": False, "attempted_count": 0, "success_count": 0}, (0, 0), False),
            "answered, no warm sample": ({"ok": True, "attempted_count": 4, "success_count": 4, "reused_count": 0}, (4, 4), False),
            "every request failed": ({"ok": False, "error": "http_503", "attempted_count": 4, "success_count": 0}, (4, 0), True)}
        for label, (over, counts, failed) in cases.items():
            with self.subTest(label), contextlib.closing(store.connect(":memory:")) as self.conn:
                recs = [r for rid in ALL for r in (*(_eth(NOW - 60, rid, provider=p) for p in PROVS if (p, rid) != (PA, "oc-syd")),
                                                   _rec("heartbeat", NOW - 15, rid, "public"))]
                self.assertEqual(set(self.ingest(*recs, _eth(NOW - 60, "oc-syd", raw_samples_ms=[], **over))), {"inserted"})
                snap = self.snap()
                self.assertIsNone(snap["competitor_8hub_post_p50_ms"][CITY["oc-syd"]][PA], "the cell looks the same in every case")
                self.assertEqual(tuple(snap["hub_requests"][CITY["oc-syd"]][PA].values()), counts)
                row = _row(_lb(snap), PA)
                self.assertEqual((row["penalized_hubs"], row["global_hub_avg_ms"]), ([CITY["oc-syd"]] if failed else [], 40.0))

    def test_city_and_continent_come_from_the_configured_region(self) -> None:
        self.ingest(_eth(NOW - 60, "na-ewr", city="Newark", continent="NA"), _rec("heartbeat", NOW - 15, "na-ewr", "public", city="Newark"))
        snap = self.snap()
        self.assertEqual(snap["competitor_8hub_post_p50_ms"], {"N. Virginia": {PA: 40.0}})
        self.assertNotIn("Newark", json.dumps(snap))
        probe = next(p for p in snap["probes_status"] if p["region_id"] == "na-ewr")
        self.assertEqual((probe["city"], probe["status"]), ("N. Virginia", "online"))
        lb = _lb(snap)
        self.assertEqual(_row(lb, PA)["hubs_ms"]["N. Virginia"], 40.0)
        self.assertEqual(lb["global_ranking"]["verified_region_ids"], ["na-ewr"])

    def test_each_continent_has_its_own_vantage(self) -> None:
        ids = {"eu-fra": 10.0, "na-ewr": 20.0, "ap-sin": 30.0, "sa-gru": 50.0}
        self.ingest(*(_eth(NOW - 60, rid, ms=ms) for rid, ms in ids.items()))
        post = {k: v.get(PA) for k, v in self.snap()["post_p50_ms"].items()}
        self.assertEqual(post, {v: {"eth_blockNumber": ms} for v, ms in (
            ("eu_vantage", 10.0), ("na_vantage", 20.0), ("apac_vantage", 30.0), ("sa_vantage", 50.0))})


class TestProbeBoundaries(unittest.TestCase):
    def test_invoker_rejects_records_of_another_region(self) -> None:
        good, alien = _eth(NOW, "eu-fra"), _eth(NOW, "ap-sin")
        replies = {"eu-fra": [good], "na-ewr": [good], "ap-sin": [alien, good], "oc-syd": [{"kind": "heartbeat"}], "sa-gru": ["x"]}
        with tempfile.TemporaryDirectory() as td:
            sink = pathlib.Path(td)
            got = invoker.run_all({rid: "https://probe.example/" for rid in replies}, "tok", sink,
                                  invoker=lambda rid, *_a: (rid, replies[rid], None))
            self.assertEqual(got, (1, 4))
            self.assertEqual([p.name[:6] for p in sink.glob("*.jsonl")], ["eu-fra"], "a mixed response is dropped as a whole")

    def test_invoke_one_checks_the_echoed_region(self) -> None:
        for echoed, rid, want in (("eu-fra", "eu-fra", None), ("na-ewr", "eu-fra", "region_mismatch"),
                                  ("eu-fra", "na-ewr", "region_mismatch"), (None, "eu-fra", "region_mismatch")):
            body = json.dumps({"ok": True, "region_id": echoed, "records": [_eth(NOW, rid)]}).encode()
            resp = mock.MagicMock()
            resp.__enter__.return_value.read.return_value = body
            with mock.patch.object(invoker.urllib.request, "urlopen", return_value=resp):
                _rid, records, err = invoker.invoke_one("eu-fra", "https://probe.example/", "tok")
            self.assertEqual((err, records is None), (want, want is not None), (echoed, rid))

    def _round(self, *flags: str, all_chains: bool = True) -> list[dict[str, Any]]:
        args = daemon.build_parser().parse_args(["--region-id", "eu-fra", *flags])
        paid_env = {p["paid_env_var"]: "https://paid.example.invalid/rpc" for p in CFG["providers"] if p.get("paid_env_var")}
        with mock.patch.dict("os.environ", paid_env):
            return daemon.run_round(
                daemon.ProbeContext(CFG, args), ["public", "paid"], 0, 1, samples=2, freshness_secs=5.0, ts=NOW, all_chains=all_chains,
                bench_fn=lambda _u, _b, n: {"ok": True, "raw_samples_ms": [20.0] * n, "attempted_count": 1 + n, "success_count": 1 + n,
                                            "warmup_ok": True, "reused_count": n},
                race_fn=lambda provs, _s: {"blocks": [{"block": 7, "rankings": [
                    {"provider": p, "delta_ms": 1.0 * i} for i, (p, _u) in enumerate(provs)]}]},
                rpc_fn=lambda *_a: (True, "0x1", None, 9.0), ntp_fn=lambda: 0.1)

    @staticmethod
    def _families(recs: list[dict[str, Any]], tier: str) -> set[str]:
        return {r["kind"] + (f":{'eth' if r['chain'] == 'eth' else 'other'}" if r["kind"] == "latency" else "")
                for r in recs if r["tier"] == tier}

    def test_auxiliary_collector_never_speaks_for_its_region_on_the_public_tier(self) -> None:
        full = {"heartbeat", "latency:eth", "freshness", "workload"}
        for all_chains in (True, False):
            with self.subTest(all_chains=all_chains):
                aux, primary = self._round("--auxiliary-only", all_chains=all_chains), self._round(all_chains=all_chains)
                self.assertEqual(self._families(aux, "public"), {"latency:other", "workload"})
                self.assertEqual(self._families(aux, "paid"), full)
                self.assertEqual(self._families(primary, "public"), full | {"latency:other"})
                self.assertEqual(({r["collector_role"] for r in aux}, {r["collector_role"] for r in primary}), ({"auxiliary"}, {"primary"}))
                self.assertFalse({r["record_id"] for r in aux if r["tier"] == "public"} & {r["record_id"] for r in primary},
                                 "both collectors may run in the same second without shadowing each other")

    def test_probe_context_defaults_to_primary(self) -> None:
        ns = argparse.Namespace(region_id="eu-fra", cloud_provider="c", asn=0, env="e")  # the regional function passes no role
        self.assertEqual(daemon.ProbeContext(CFG, ns).collector_role, "primary")


if __name__ == "__main__":
    unittest.main()
