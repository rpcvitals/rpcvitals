"""Wave B site fixes: scoring admission pass-through, endpoint_kind exclusion, Real-Workload status fidelity,
provenance, shlex-quoted verify, atomic build, 404/SEO materialization and the evidence whitelist."""

from __future__ import annotations

import json
import pathlib
import shlex
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

import build_site as site_gen  # noqa: E402
import leaderboard  # noqa: E402
import sanitizer  # noqa: E402
import scoring  # noqa: E402
from quorum_fixtures import online_probes  # noqa: E402

HUBS = ["Frankfurt", "Ashburn", "San Jose", "Singapore", "Tokyo", "Seoul", "Sydney", "Sao Paulo"]
CONTINENTS = ["EU", "NA", "NA", "AS", "AS", "AS", "OC", "SA"]
# Fake secrets are assembled at runtime so no literal ever looks like a credential.
FAKE_KEY = "k_" + "secret_wave_b_987654"
FAKE_BEARER = "tok" + "en_wave_b_abcdef123456"


def _url(host: str) -> str:
    return f"https://{host}.example.invalid/eth"


def _cfg() -> dict:
    providers = [
        {"name": "Alpha Node", "slug": "alpha", "public_eth_url": _url("alpha"), "endpoint_kind": "product"},
        {"name": "Beta Mesh", "slug": "beta", "public_eth_url": _url("beta")},  # undeclared + valid URL -> product
        {"name": "Gamma Grid", "slug": "gamma", "public_eth_url": _url("gamma")},  # latency only -> low coverage
        {"name": "Delta Demo", "slug": "delta", "public_eth_url": _url("delta"), "endpoint_kind": "demo",
         "endpoint_note": f"shared demo key, rate limited ?api_key={FAKE_KEY}"},
        {"name": "Epsilon Keyed", "slug": "epsilon", "public_eth_url": ""},  # no keyless endpoint -> none
        {"name": "Zeta Down", "slug": "zeta", "public_eth_url": _url("zeta")},  # probed, every probe failed
        {"name": "Eta Quiet", "slug": "eta", "public_eth_url": _url("eta")},  # configured, never probed
    ]
    return {"probe_regions": [{"id": f"r{i}", "city": c, "continent": CONTINENTS[i]} for i, c in enumerate(HUBS)],
            "providers": providers}


def _snapshot(tier: str = "public") -> dict:
    base = {"Alpha Node": 100.0, "Beta Mesh": 100.0, "Gamma Grid": 150.0, "Delta Demo": 20.0}
    matrix = {c: {**{p: b + i for p, b in base.items()}, "Zeta Down": None} for i, c in enumerate(HUBS)}
    race = [{"block": 100 + i, "leader": "Delta Demo", "region_id": "r0",
             "deltas_ms": {"Alpha Node": 200.0, "Beta Mesh": 200.0, "Delta Demo": 0.0}} for i in range(3)]
    tail = {"samples": 40, "success_rate": 1.0, "error_rate": 0.0, "p95_ms": 160.0, "region_p95_ms": {"r0": 130.0},
            "tail_source": "exact_pooled_samples"}
    return {
        "tier": tier, "timestamp_utc": "2026-12-18T00:00:00Z", "collection_mode": "probe_fleet_aggregate",
        "observed_at": "2026-12-18T00:00:00Z", "window_hours": 24,
        "probes_status": online_probes(_cfg(), "2026-12-18T00:00:00Z"),
        "competitor_8hub_post_p50_ms": matrix, "freshness_race_eu": {"eth_mainnet_samples": race},
        "reliability_24h": {"Alpha Node": tail, "Beta Mesh": tail, "Zeta Down": {
            "samples": 8, "request_attempts": 32, "request_successes": 0, "success_rate": 0.0, "error_rate": 1.0}},
        "real_workload": {"deep_archive": {
            "Alpha Node": {"success_pct": 100.0, "oldest_block": 1, "supported_depths": 0, "total_depths": 3,
                           "inconclusive_depths": 2, "unverified_depths": 1,
                           "depth_status": {"d1": "inconclusive", "d2": "inconclusive", "d3": "unverified"}},
            "Beta Mesh": {"success_pct": 100.0, "oldest_block": 5,
                          "depth_status": {"d1": "supported", "d2": "supported"}}},
            "get_logs": {"Alpha Node": {"max_block_span": 1000, "status": "censored", "max_span_censored": True}}},
    }


def _lb(tier: str = "public", doc: dict | None = None) -> dict:
    return leaderboard.compute_leaderboard(doc or _snapshot(tier), cfg=_cfg(), workloads={})


def _rows(lb: dict) -> dict[str, dict]:
    return {r["provider"]: r for r in lb["providers"]}


class TestScoringAdmission(unittest.TestCase):
    def test_low_coverage_is_unranked_and_ties_share_rank(self) -> None:
        rows = _rows(_lb())
        gamma = rows["Gamma Grid"]
        self.assertLess(gamma["coverage"], scoring.MIN_RANK_COVERAGE)
        self.assertEqual((gamma["rank"], gamma["rankable"], gamma["rank_status"]),
                         (None, False, "unranked_low_coverage"))
        self.assertTrue(gamma["provisional"])
        alpha, beta = rows["Alpha Node"], rows["Beta Mesh"]
        self.assertEqual((alpha["rank"], beta["rank"]), (1, 1), "identical metrics must share a competition rank")
        self.assertEqual(alpha["rank_status"], "ranked")
        for key in ("score_lo", "score_hi", "coverage", "effective_weights", "provisional", "rankable"):
            self.assertIn(key, alpha)
        self.assertLessEqual(alpha["score_lo"], alpha["overall_score"])
        self.assertLessEqual(alpha["overall_score"], alpha["score_hi"])

    def test_public_and_paid_tiers_both_apply_efficiency_weight(self) -> None:
        lb = _lb()
        self.assertEqual(lb["methodology"]["scoring"]["weights"]["efficiency_value"], 0.10)
        self.assertTrue(all(r["is_pareto_optimal"] is None for r in lb["providers"]))
        paid = _lb("paid")
        self.assertGreater(paid["methodology"]["scoring"]["weights"]["efficiency_value"], 0.0)

    def test_paid_pareto_uses_verified_prices_only(self) -> None:
        workloads = {"pricing_catalog": {"providers": {
            "alpha": {"usd_per_1m_cu": 1.0, "verified": True}, "beta": {"usd_per_1m_cu": 0.1, "verified": False}}}}
        lb = leaderboard.compute_leaderboard(_snapshot("paid"), cfg=_cfg(), workloads=workloads)
        rows = _rows(lb)
        self.assertTrue(rows["Alpha Node"]["price_verified"])
        self.assertTrue(rows["Alpha Node"]["is_pareto_optimal"])
        self.assertIsNone(rows["Beta Mesh"]["is_pareto_optimal"], "unverified price never enters the frontier")

    def test_methodology_ranking_text(self) -> None:
        text = _lb()["methodology"]["scoring"]["ranking"]
        self.assertIn("prior shrinkage", text)
        self.assertIn("MIN_RANK_COVERAGE=0.60", text)
        self.assertNotIn("reweight", text.lower())


class TestEndpointKind(unittest.TestCase):
    def test_demo_and_none_are_excluded_from_public(self) -> None:
        lb = _lb()
        excluded = {e["provider"]: e for e in lb["excluded_providers"]}
        self.assertEqual(set(excluded), {"Delta Demo", "Epsilon Keyed"})
        demo = excluded["Delta Demo"]
        self.assertEqual(set(demo), {"provider", "slug", "endpoint_kind", "docs_url", "endpoint_note", "reason"})
        self.assertTrue(demo["docs_url"] is None or str(demo["docs_url"]).startswith(("https://", "http://")))
        self.assertEqual((demo["endpoint_kind"], demo["slug"]), ("demo", "delta"))
        self.assertNotIn(FAKE_KEY, demo["endpoint_note"])
        self.assertEqual(excluded["Epsilon Keyed"]["endpoint_kind"], "none")
        self.assertNotIn("Delta Demo", _rows(lb))
        text = json.dumps(lb["providers"]) + json.dumps(lb["freshness_race_eu"]) + json.dumps(lb["hub_matrix_ms"])
        self.assertNotIn("Delta Demo", text, "excluded endpoints are scrubbed from every Public section")
        sample0 = lb["freshness_race_eu"]["eth_mainnet_samples"][0]
        self.assertEqual(sample0["leader"], "Alpha Node")
        self.assertEqual(sample0["deltas_ms"], {"Alpha Node": 0.0, "Beta Mesh": 0.0})

    def test_endpoint_kind_defaults(self) -> None:
        self.assertEqual(leaderboard.endpoint_kind({"public_eth_url": _url("x")}), "product")
        self.assertEqual(leaderboard.endpoint_kind({"public_eth_url": ""}), "none")
        self.assertEqual(leaderboard.endpoint_kind({"public_eth_url": "ftp://x.invalid/"}), "none")
        self.assertEqual(leaderboard.endpoint_kind({"public_eth_url": _url("x"), "endpoint_kind": "demo"}), "demo")

    def test_survivorship_keeps_every_configured_product(self) -> None:
        rows = _rows(_lb())
        self.assertEqual(set(rows), {"Alpha Node", "Beta Mesh", "Gamma Grid", "Zeta Down", "Eta Quiet"})
        self.assertEqual(rows["Zeta Down"]["measurement_status"], "all_probes_failed")
        self.assertEqual(rows["Eta Quiet"]["measurement_status"], "not_measured")
        self.assertIsNone(rows["Zeta Down"]["rank"])
        self.assertEqual(rows["Zeta Down"]["sample_n"], 0)

    def test_null_cells_without_a_real_attempt_are_unmeasured(self) -> None:
        for counts in ({}, {"request_attempts": 0, "request_successes": 0}, {"request_attempts": None, "request_successes": None}):
            for extra in ({}, {"method_reliability": {}}, {"method_reliability": {"Zeta Down": {}}}):
                with self.subTest(counts=counts, extra=extra):
                    doc = {**_snapshot(), "post_p50_ms": {"eu_vantage": {"Zeta Down": {"eth_call": None}}}, **extra}
                    doc["reliability_24h"]["Zeta Down"] = {"samples": 8, **counts}
                    row = _rows(_lb(doc=doc))["Zeta Down"]
                    self.assertEqual((row["measurement_status"], row["coverage"], row["rank"]), ("not_measured", 0.0, None))
                    self.assertEqual((row["scores"]["latency"], row["scores"]["consistency"]), (None, None))

    def test_supplied_method_reliability_is_never_replaced_by_p50_cells(self) -> None:
        post = {"eu_vantage": {"Alpha Node": {"eth_call": 9.0, "eth_getLogs": None}, "Zeta Down": {"eth_call": None}}}
        for method_rel in ({}, {"Beta Mesh": {"eth_call": 1.0}}, {"Alpha Node": {}}, {"Alpha Node": {"eth_call": None}}):
            with self.subTest(method_rel=method_rel):
                self.assertEqual(leaderboard._method_stats(post, "Alpha Node", method_rel), ({"eth_call": 9.0}, None))
        self.assertEqual(leaderboard._method_stats(post, "Alpha Node", {"Alpha Node": {"eth_call": 0.0}})[1], {"eth_call": 0.0},
                         "a measured 0% stays 0%")
        self.assertEqual(leaderboard._method_stats(post, "Alpha Node")[1], 0.5, "section absent: share of answered cells")
        self.assertIsNone(leaderboard._method_stats(post, "Zeta Down")[1])


class TestRealWorkloadAndProvenance(unittest.TestCase):
    def test_zero_supported_depths_never_reports_full_success(self) -> None:
        rw = _lb()["real_workload"]
        alpha = rw["deep_archive"]["Alpha Node"]
        self.assertEqual(alpha["supported_depths"], 0)
        self.assertNotEqual(alpha["success_pct"], 100.0)
        self.assertIsNone(alpha["oldest_block"])
        self.assertEqual((alpha["inconclusive_depths"], alpha["unverified_depths"]), (2, 1))
        self.assertEqual(alpha["status"], "inconclusive")
        self.assertEqual(alpha["depth_status"]["d3"], "unverified")
        self.assertEqual(rw["deep_archive"]["Beta Mesh"]["status"], "supported")
        logs = rw["get_logs"]["Alpha Node"]
        self.assertEqual((logs["status"], logs["max_span_censored"]), ("censored", True))

    def test_guard_keeps_explicit_failure(self) -> None:
        out = leaderboard.guard_deep_archive({"success_pct": 0.0, "supported_depths": 0, "total_depths": 2})
        self.assertEqual((out["success_pct"], out["status"]), (0.0, "failed"))

    def test_provenance_pass_through(self) -> None:
        lb = _lb()
        self.assertEqual(lb["collection_mode"], "probe_fleet_aggregate")
        self.assertEqual(lb["observed_at"], "2026-12-18T00:00:00Z")
        self.assertEqual(lb["measurement_window"], {"window_hours": 24.0})
        alpha = _rows(lb)["Alpha Node"]
        self.assertEqual(alpha["sample_n"], len(HUBS))
        self.assertEqual(alpha["collection_mode"], "probe_fleet_aggregate")
        self.assertEqual(lb["sample_n"], sum(r["sample_n"] for r in lb["providers"]))

    def test_verify_curl_is_shlex_quoted(self) -> None:
        url = "https://q.example.invalid/eth?a=1&b=it's"
        cmd = leaderboard.verify_curl(url)
        self.assertEqual(shlex.split(cmd)[-1], url)
        self.assertIn(shlex.quote(url), cmd)
        self.assertIn(shlex.quote(leaderboard.VERIFY_BODY), cmd)
        self.assertEqual(leaderboard.verify_curl("javascript:alert(1)"), "")
        self.assertEqual(leaderboard.verify_curl(_url("s") + f"?api_key={FAKE_KEY}"), "")


class TestBuildSite(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._td.name)
        self.cfg = self.tmp / "providers.json"
        self.cfg.write_text(json.dumps(_cfg()), encoding="utf-8")
        (self.tmp / "workloads.json").write_text("{}", encoding="utf-8")
        self.snap = self.tmp / "snap.json"
        self.snap.write_text(json.dumps(_snapshot()), encoding="utf-8")
        self.out = self.tmp / "dist"

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_atomic_build_removes_stale_files_and_staging(self) -> None:
        site_gen.build_site(self.snap, self.out, self.cfg)
        stale = self.out / "compare" / "gone-vs-old" / "index.html"
        stale.parent.mkdir(parents=True)
        stale.write_text("stale", encoding="utf-8")
        site_gen.build_site(self.snap, self.out, self.cfg)
        self.assertFalse(stale.exists())
        self.assertTrue((self.out / "index.html").is_file())
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir() if p.name.startswith(".dist-")), [])

    def test_refuses_to_replace_foreign_directory(self) -> None:
        self.out.mkdir()
        (self.out / "keep.txt").write_text("user data", encoding="utf-8")
        with self.assertRaises(ValueError):
            site_gen.build_site(self.snap, self.out, self.cfg)
        self.assertTrue((self.out / "keep.txt").is_file())

    def test_404_robots_sitemap_materialized(self) -> None:
        site_gen.build_site(self.snap, self.out, self.cfg)
        self.assertIn("404", (self.out / "404.html").read_text(encoding="utf-8"))
        robots = (self.out / "robots.txt").read_text(encoding="utf-8")
        self.assertIn("User-agent:", robots)
        self.assertIn("/sitemap.xml", robots)
        sitemap = (self.out / "sitemap.xml").read_text(encoding="utf-8")
        self.assertIn("<urlset", sitemap)
        self.assertIn("/compare/", sitemap)
        self.assertIn("<lastmod>2026-12-18</lastmod>", sitemap)

    def test_paid_outputs_use_separate_prefixes(self) -> None:
        paid = self.tmp / "paid.json"
        paid.write_text(json.dumps(_snapshot("paid")), encoding="utf-8")
        site_gen.build_site(self.snap, self.out, self.cfg, paid_input=paid)
        api = self.out / "api" / "v1"
        self.assertEqual(json.loads((api / "paid" / "leaderboard.json").read_text(encoding="utf-8"))["tier"], "paid")
        self.assertEqual(json.loads((api / "leaderboard.json").read_text(encoding="utf-8"))["tier"], "public")
        paid_pages = list((self.out / "paid" / "compare").glob("*/index.html"))
        self.assertTrue(paid_pages)
        for page in paid_pages:
            slug = page.parent.name
            doc = json.loads((api / "paid" / "compare" / f"{slug}.json").read_text(encoding="utf-8"))
            self.assertEqual((doc["tier"], doc["html_url"]), ("paid", f"/paid/compare/{slug}/"))
            self.assertIn(f"/paid/compare/{slug}/", page.read_text(encoding="utf-8"))
        # Paid index, Paid SEO (canonicals, titles, descriptions, sitemap, 28 KiB gzip), and Paid citable isolation.
        import gzip
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import check_seo  # noqa: E402
        self.assertTrue((self.out / "paid" / "index.html").is_file())
        self.assertFalse((self.out / "paid" / "paid").exists())
        count, violations = check_seo.audit(self.out, "https://rpcvitals.com")
        self.assertGreater(count, 40)
        non_bench_slug_errs = [v for v in violations if not (v.check == "SEO-08" and v.path.startswith("benchmarks/"))]
        self.assertEqual(non_bench_slug_errs, [], f"SEO violations with Paid active: {non_bench_slug_errs[:5]}")
        for rel in ("index.html", "paid/index.html"):
            gz = len(gzip.compress((self.out / rel).read_bytes(), 9))
            self.assertLessEqual(gz, check_seo.MAX_GZIP_BYTES, f"{rel} gzip {gz} > {check_seo.MAX_GZIP_BYTES}")
        paid_citable = json.loads((api / "paid" / "citable.json").read_text(encoding="utf-8"))
        self.assertEqual(paid_citable["tier"], "paid")
        self.assertEqual({s["evidence_scope"] for s in paid_citable["stats"]}, {"paid_production_telemetry"})
        raw_pc = json.dumps(paid_citable)
        self.assertNotIn("Keyless Public Web3 RPC", raw_pc)
        self.assertNotIn("keyless_public_telemetry", raw_pc)
        self.assertNotIn("benchmarked_keyless_providers", raw_pc)

    def test_without_evidence_lines_are_labelled_reconstruction(self) -> None:
        site_gen.build_site(self.snap, self.out, self.cfg)
        lines = (self.out / "api" / "v1" / "evidence" / "latest.jsonl").read_text(encoding="utf-8").splitlines()
        recs = [json.loads(ln) for ln in lines]
        self.assertTrue(recs)
        self.assertEqual({r["source"] for r in recs}, {"snapshot_reconstruction"})
        self.assertFalse(any(r["provider"] == "Delta Demo" for r in recs))

    def test_evidence_whitelist_and_sanitization(self) -> None:
        good = {"kind": "latency", "tier": "public", "provider": "Alpha Node", "latency_ms": 101.0, "ok": False,
                "error": f"jsonrpc_error:-32005 key={FAKE_KEY}", "url": _url("alpha") + f"?api_key={FAKE_KEY}",
                "headers": {"Authorization": "Bearer " + FAKE_BEARER}, "deltas_ms": {"Delta Demo": 1.0, "Beta Mesh": 2.0}}
        lines = [json.dumps(good), "not json", json.dumps([1, 2]),
                 json.dumps(dict(good, tier="paid")), json.dumps(dict(good, provider="Delta Demo")),
                 json.dumps({"kind": "heartbeat", "region": "r0"}), json.dumps({"kind": "heartbeat", "tier": "paid", "region": "r0"}),
                 json.dumps({"kind": "heartbeat", "tier": "public", "region": "r0", "source": "snapshot_reconstruction"})]
        ev = self.tmp / "evidence.jsonl"
        ev.write_text("\n".join(lines) + "\n", encoding="utf-8")
        site_gen.build_site(self.snap, self.out, self.cfg, evidence=ev)
        raw = (self.out / "api" / "v1" / "evidence" / "latest.jsonl").read_text(encoding="utf-8")
        self.assertNotIn(FAKE_KEY, raw)
        self.assertNotIn(FAKE_BEARER, raw)
        recs = [json.loads(ln) for ln in raw.splitlines()]
        self.assertEqual(len(recs), 2)
        probe, beat = recs
        self.assertEqual(probe["source"], "probe_raw")
        self.assertNotIn("url", probe)
        self.assertNotIn("headers", probe)
        self.assertEqual(probe["deltas_ms"], {"Beta Mesh": 2.0})
        self.assertTrue(set(probe) <= site_gen.EVIDENCE_FIELDS)
        self.assertEqual(beat["source"], "snapshot_reconstruction")

    def test_evidence_line_with_secret_residue_is_rejected(self) -> None:
        line = json.dumps({"kind": "latency", "tier": "public", "provider": "Alpha Node", "error": "Bearer " + FAKE_BEARER})
        self.assertIsNotNone(site_gen.sanitize_evidence_line(line, "public", set()))
        with mock.patch.object(sanitizer, "sanitize_record", side_effect=lambda rec: rec):
            self.assertIsNone(site_gen.sanitize_evidence_line(line, "public", set()))

    def test_evidence_keeps_every_request_level_field(self) -> None:
        for warmup_ok, reused in ((True, 2), (False, 0)):
            fields = {"raw_samples_ms": [20.0] * reused, "attempted_count": 4, "success_count": 3, "warmup_ok": warmup_ok,
                      "reused_count": reused, "transport": "http_pool"}
            line = json.dumps({"kind": "latency", "tier": "public", "provider": "Alpha Node", "url": "x", **fields})
            rec = site_gen.sanitize_evidence_line(line, "public", set())
            self.assertEqual({k: v for k, v in rec.items() if k in fields}, fields)
            self.assertNotIn("url", rec)


if __name__ == "__main__":
    unittest.main()
