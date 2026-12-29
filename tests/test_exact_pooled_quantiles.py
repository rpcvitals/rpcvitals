"""Anti-false-green contracts of the exact pooled quantiles: raw request samples in, one population per figure, sample
gates, strict ingest, same-region freshness, and a leaderboard anyone can recompute from the published evidence alone."""

from __future__ import annotations

import json
import math
import pathlib
import statistics
import sys
import tempfile
import unittest
from fractions import Fraction
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for sub in ("", "collector", "site", "tests"):
    sys.path.insert(0, str(REPO_ROOT / sub))

import leaderboard  # noqa: E402
import og_png  # noqa: E402
import probe_daemon as daemon  # noqa: E402
import probe_lib as lib  # noqa: E402
import render_seo_pages as seo  # noqa: E402
import scoring  # noqa: E402
from aggregator import run_aggregator as agg  # noqa: E402
from aggregator import store  # noqa: E402
from quorum_fixtures import online_probes  # noqa: E402

CONFIG_PATH = REPO_ROOT / "config" / "providers.example.json"
CFG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
# These cases score one or two hubs on purpose; the regional quorum itself is covered by test_global_ranking_quorum.
CFG["ranking_quorum"] = {"min_regions": 1, "min_continents": 1, "min_provider_regions": 1}
REGIONS = CFG["probe_regions"]
R0, R1 = REGIONS[0], REGIONS[1]
# Provider names come from the config SSOT, never hardcoded (NR-03).
PA, PB, PC = [p["name"] for p in CFG["providers"] if p.get("endpoint_kind") == "product"][:3]
NOW = 1_800_000_000.0
METHODS = ("eth_blockNumber", "eth_call")
# 36 batches / 108 requests: 5 batches carry one 1000 ms and 1 batch one 5000 ms outlier.
COUNTEREXAMPLE = [[10, 10, 10]] * 30 + [[10, 10, 1000]] * 5 + [[10, 10, 5000]]


def _rec(samples: list, *, provider: str = PA, chain: str = "eth", region: dict = R0, method: str = METHODS[0],
         failed: int = 0, ts: float = NOW - 60, tag: object = "", **over: object) -> dict:
    """One stored batch: warmup plus every measured request succeeded, except ``failed`` of them."""
    ok = failed == 0
    p50, p95, p99 = lib.exact_quantiles(samples)
    rec = {
        "schema_version": 1, "kind": "latency", "ts_epoch": ts, "ts_utc": store.utc_iso(ts), "env": store.DEFAULT_ENV,
        "region_id": region["id"], "city": region["city"], "continent": region["continent"], "tier": "public",
        "provider": provider, "chain": chain, "method": method, "ok": ok, "error": None if ok else "http_503",
        "p50_ms": p50, "p95_ms": p95, "p99_ms": p99, "samples": len(samples), "raw_samples_ms": samples,
        "attempted_count": 1 + len(samples) + failed, "success_count": 1 + len(samples), "transport": "http_pool",
    }
    rec.update(over)
    rec["record_id"] = daemon.make_record_id("t", provider, chain, region["id"], method, ts, json.dumps(samples), failed, tag)
    return rec


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.tmp = pathlib.Path(self._td.name)
        self.conn = store.connect(self.tmp / "db.sqlite")
        self.addCleanup(self.conn.close)

    def ingest(self, *recs: dict) -> None:
        with self.conn:
            for rec in recs:
                self.assertEqual(store.ingest_record(self.conn, rec, now=NOW, env=store.DEFAULT_ENV), "inserted")

    def snapshot(self) -> dict:
        return agg.build_tier_snapshot(self.conn, CFG, "public", now=NOW, window_hours=24, env=store.DEFAULT_ENV, probes=[])


class TestExactPooledQuantiles(_StoreCase):
    def test_108_request_counterexample(self) -> None:
        self.ingest(*(_rec(batch, tag=i, ts=NOW - 60 - i) for i, batch in enumerate(COUNTEREXAMPLE)))
        rel = self.snapshot()["reliability_24h"][PA]
        self.assertEqual((rel["pooled_samples"], rel["p50_ms"], rel["p95_ms"], rel["p99_ms"]), (108, 10.0, 1000.0, 1000.0))
        self.assertEqual((rel["tail_source"], rel["jitter_p99_p50"]), ("exact_pooled_samples", 100.0))
        # What the batch-of-batches estimators reported: a P95 of 10 ms and a P99 of 5000 ms.
        maxima = sorted(max(b) for b in COUNTEREXAMPLE)
        self.assertEqual((statistics.median(maxima), maxima[-1]), (10, 5000))

    def test_quantiles_ignore_batch_boundaries_and_order(self) -> None:
        flat = [float(i % 37 + i / 7) for i in range(240)]
        want = lib.exact_quantiles([round(v, 1) for v in flat])
        for size in (1, 7, 60, 240):
            rows = [{"provider": PA, "chain": "eth", "ok": 1, "error": None, "city": R0["city"], "continent": "EU",
                     "method": METHODS[0], "region_id": R0["id"], "attempted_count": size + 1, "success_count": size + 1,
                     "raw_samples_json": json.dumps([round(v, 1) for v in flat[i:i + size]])} for i in range(0, 240, size)]
            rel = agg.aggregate_latency(rows[::-1], [R0["city"]], [PA])["reliability_24h"][PA]
            self.assertEqual((rel["p50_ms"], rel["p95_ms"], rel["p99_ms"]), want, size)

    def test_sample_gates_19_20_99_100(self) -> None:
        for n, has95, has99 in ((0, False, False), (1, False, False), (19, False, False), (20, True, False),
                                (99, True, False), (100, True, True)):
            with self.subTest(n=n):
                samples = [float(v) for v in range(1, n + 1)]
                p50, p95, p99 = lib.exact_quantiles(samples)
                self.assertEqual(p50, statistics.median(samples) if n else None)
                self.assertEqual((p95 is not None, p99 is not None), (has95, has99))
                row = {"provider": PA, "chain": "eth", "ok": 1, "error": None, "city": R0["city"], "continent": "EU",
                       "method": METHODS[0], "region_id": R0["id"], "attempted_count": n + 1, "success_count": n + 1,
                       "raw_samples_json": json.dumps(samples)}
                rel = agg.aggregate_latency([row], [R0["city"]], [PA])["reliability_24h"][PA]
                self.assertEqual((rel["p50_ms"], rel["p95_ms"], rel["p99_ms"]), (p50, p95, p99))
                self.assertEqual(rel["region_p95_ms"], {R0["id"]: p95} if has95 else {})
                self.assertEqual(rel["tail_source"], "exact_pooled_samples" if has95 else None)
        self.assertEqual(lib.exact_quantiles([float(v) for v in range(1, 21)])[1], 19.0)
        self.assertEqual(lib.exact_quantiles([float(v) for v in range(1, 101)])[1:], (95.0, 99.0))

    def test_nearest_rank_has_no_float_drift(self) -> None:
        for n in range(20, 3000):
            _p50, p95, p99 = lib.exact_quantiles(list(range(1, n + 1)))
            self.assertEqual(p95, math.ceil(Fraction(95 * n, 100)), n)
            self.assertEqual(p99, math.ceil(Fraction(99 * n, 100)) if n >= 100 else None, n)

    def test_region_p95_is_gated_and_pooled_per_region(self) -> None:
        self.ingest(*(_rec([10, 10, 10, 90], region=R0, tag=i, ts=NOW - 60 - i) for i in range(5)),
                    *(_rec([300, 300, 300], region=R1, tag=i, ts=NOW - 60 - i) for i in range(6)))
        rel = self.snapshot()["reliability_24h"][PA]
        self.assertEqual((rel["pooled_samples"], rel["region_p95_ms"]), (38, {R0["id"]: 90.0}))

    def test_other_chains_never_enter_the_ranking_population(self) -> None:
        eth = [_rec([20, 20, 20, 20], tag=i, ts=NOW - 60 - i) for i in range(5)]
        self.ingest(*eth)
        alone = self.snapshot()
        self.ingest(*(_rec([900] * 40, chain=chain, tag=chain) for chain in ("base", "solana")),
                    _rec([], chain="base", failed=9, tag="down"), _rec([700] * 30, chain="base", provider=PB))
        mixed = self.snapshot()
        for key in ("reliability_24h", "competitor_8hub_post_p50_ms", "post_p50_ms", "method_reliability", "providers_coverage"):
            self.assertEqual(mixed[key], alone[key], key)
        self.assertEqual((mixed["reliability_24h"][PA]["p95_ms"], mixed["reliability_24h"][PA]["success_rate"]), (20.0, 1.0))
        self.assertEqual(mixed["multichain_matrix"], {"base": {PA: 900.0, PB: 700.0}, "eth": {PA: 20.0}, "solana": {PA: 900.0}})

    def test_partial_batches_keep_samples_and_attempts(self) -> None:
        self.ingest(*(_rec([30, 30], failed=1, tag=i, ts=NOW - 60 - i) for i in range(10)))
        snap = self.snapshot()
        rel = snap["reliability_24h"][PA]
        self.assertEqual((rel["request_attempts"], rel["request_successes"], rel["success_rate"], rel["error_rate"]),
                         (40, 30, 0.75, 0.25))
        self.assertEqual((rel["pooled_samples"], rel["p95_ms"], rel["error_breakdown"]), (20, 30.0, {"http_503": 10}))
        self.assertEqual(snap["competitor_8hub_post_p50_ms"], {R0["city"]: {PA: 30.0}})
        self.assertEqual(snap["method_reliability"][PA], {METHODS[0]: 0.75}, "not 0.0: requests count, not whole batches")
        self.assertEqual(snap["providers_coverage"][PA], {"records": 10, "ok_records": 0, "status": "measured"})

    def test_one_row_without_counts_never_degrades_the_provider(self) -> None:
        bare = _rec([], failed=1, tag="bare")
        for key in ("raw_samples_ms", "attempted_count", "success_count"):
            del bare[key]
        self.ingest(_rec([30, 30, 30]), _rec([30, 30], failed=1), bare)
        rel = self.snapshot()["reliability_24h"][PA]
        self.assertEqual((rel["samples"], rel["request_attempts"], rel["success_rate"]), (3, 8, 0.875))

    def test_batch_quantile_columns_are_never_an_input(self) -> None:
        self.ingest(_rec([], p50_ms=1.0, p95_ms=2.0, p99_ms=3.0, tag="decoy"))
        snap = self.snapshot()
        self.assertEqual(snap["competitor_8hub_post_p50_ms"], {R0["city"]: {PA: None}})
        self.assertEqual([snap["reliability_24h"][PA][k] for k in ("p50_ms", "p95_ms", "p99_ms")], [None] * 3)

    def test_methodology_states_the_real_rule(self) -> None:
        text = json.dumps(self.snapshot()["methodology"])
        for needle in ("raw_samples_ms", "n>=20", "n>=100", "1 warmup + N", "Ethereum only"):
            self.assertIn(needle, text)

    def test_daily_rollup_is_the_pooled_median(self) -> None:
        # Medians per batch: 10, 10, 100 -> median of medians 10; the pooled median of all 11 requests is 100.
        self.ingest(_rec([10, 10], tag="a"), _rec([10, 10], tag="b"), _rec([100] * 7, failed=2, tag="c"),
                    _rec([5] * 50, chain="base"))
        store.refresh_daily_rollups(self.conn, now=NOW)
        rows = {r["chain"]: tuple(r)[1:] for r in self.conn.execute(
            "SELECT chain, p50_ms, ok_count, total_count FROM daily_rollups")}
        self.assertEqual(rows, {"eth": (100.0, 2, 3), "base": (5.0, 1, 1)})


class TestStrictIngest(_StoreCase):
    def _verdict(self, **over: object) -> str:
        with self.conn:
            return store.ingest_record(self.conn, _rec([10.0, 11.0, 12.0], tag=str(over), **over), now=NOW, env=store.DEFAULT_ENV)

    def test_contradictory_request_metrics_are_rejected(self) -> None:
        for over in ({"raw_samples_ms": None}, {"raw_samples_ms": "[10]"}, {"raw_samples_ms": {"0": 10.0}},
                     {"raw_samples_ms": [10.0, True, 12.0]}, {"raw_samples_ms": [10.0, "11", 12.0]},
                     {"raw_samples_ms": [10.0, None]}, {"raw_samples_ms": [-0.1]}, {"raw_samples_ms": [[10.0]]},
                     {"raw_samples_ms": [10**400]}, {"success_count": 2}, {"success_count": 5}, {"success_count": -1},
                     {"attempted_count": 3}, {"attempted_count": -1, "success_count": -1, "raw_samples_ms": []},
                     {"attempted_count": 4.0}, {"attempted_count": True, "success_count": True, "raw_samples_ms": []},
                     {"attempted_count": None}, {"success_count": None}, {"attempted_count": "4"}):
            with self.subTest(over=str(over)[:80]):
                self.assertEqual(self._verdict(**over), "skipped:invalid_metrics")
        for bad in (math.nan, math.inf):
            self.assertEqual(self._verdict(raw_samples_ms=[10.0, bad]), "skipped:non_finite")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM latency_samples").fetchone()[0], 0)

    def test_consistent_request_metrics_are_accepted(self) -> None:
        for over in ({}, {"raw_samples_ms": []}, {"raw_samples_ms": [0, 7]}, {"attempted_count": 9},
                     {"attempted_count": 0, "success_count": 0, "raw_samples_ms": []}):
            with self.subTest(over=over):
                self.assertEqual(self._verdict(**over), "inserted")


def _doc(**rel: object) -> dict:
    """Aggregate snapshot whose PA head deltas are 10 / 20 / 30 ms in R0 (most races) and 990 ms twice in R1."""
    base = {"samples": 9, "success_rate": 1.0, "error_rate": 0.0, "p50_ms": 20.0, "p95_ms": 45.0, "error_breakdown": {}}
    return {"kind": "aggregate_snapshot", "tier": "public", "timestamp_utc": "2026-12-30T00:00:00Z",
            "probes_status": online_probes(CFG, "2026-12-30T00:00:00Z"),
            "competitor_8hub_post_p50_ms": {R0["city"]: {PA: 20.0, PB: 30.0, PC: None}, R1["city"]: {PA: 200.0, PB: 40.0, PC: None}},
            "reliability_24h": {PA: {**base, **rel}, PB: base, PC: {**base, "success_rate": 0.0, "p50_ms": None, "p95_ms": None,
                                                                   "request_attempts": 36, "request_successes": 0}},
            "freshness_race_eu": {"eth_mainnet_samples": [
                {"block": i, "region_id": region["id"], "deltas_ms": {PA: delta, PB: 0.0}}
                for i, (region, delta) in enumerate(((R0, 10.0), (R1, 990.0), (R0, 20.0), (R1, 990.0), (R0, 30.0)))]}}


class TestScoringAndPages(unittest.TestCase):
    def _row(self, provider: str = PA, **rel: object) -> dict:
        lb = leaderboard.compute_leaderboard(_doc(**rel), cfg=CFG)
        return next(r for r in lb["providers"] if r["provider"] == provider)

    def test_total_freshness_uses_one_region_for_both_parts(self) -> None:
        row = self._row(region_p95_ms={R0["id"]: 30.0, R1["id"]: 400.0})
        self.assertEqual(row["total_data_freshness_ms"], 50.0, "R0 median delta 20 + R0 P95 30; R1 (990 / 400) never mixes in")
        for region_p95 in ({}, {R1["id"]: 400.0}):
            row = self._row(region_p95_ms=region_p95)
            self.assertIsNone(row["total_data_freshness_ms"], "no fallback to another region or to the global P95")
            self.assertIsNone(row["scores"]["total_freshness"])
            self.assertIsNotNone(row["scores"]["freshness"])

    def test_scoring_treats_a_declared_missing_region_p95_as_unmeasured(self) -> None:
        base = {"freshness_delta_ms": 10.0, "latency_p95_ms": 45.0}
        self.assertEqual(scoring.extract_metrics({**base, "freshness_rpc_p95_ms": 30.0})["total_data_freshness_ms"], 40.0)
        self.assertIsNone(scoring.extract_metrics({**base, "freshness_rpc_p95_ms": None})["total_data_freshness_ms"])

    def test_too_few_tail_samples_is_unmeasured_not_failed(self) -> None:
        measured, thin, down = self._row(), self._row(p95_ms=None), self._row(PC)
        self.assertIsNone(thin["request_p95_ms"])
        # The unmeasured P95 (sub-weight 0.4) shrinks to the neutral prior instead of scoring 0 like a failure.
        p50_part = 0.6 * scoring.anchor_score(110.0, *scoring.ANCHORS["latency_p50_ms"])
        self.assertAlmostEqual(thin["dimension_scores"]["global_latency"], p50_part + 0.4 * scoring.NEUTRAL_PRIOR, places=1)
        self.assertLess(thin["coverage"], measured["coverage"])
        self.assertEqual((down["measurement_status"], down["dimension_scores"]["global_latency"]), ("all_probes_failed", 0.0))

    def test_answered_without_keep_alive_is_not_reported_as_failed(self) -> None:
        doc = _doc()
        doc["reliability_24h"][PC] = {"samples": 3, "request_attempts": 12, "request_successes": 12, "success_rate": 1.0,
                                      "error_rate": 0.0, "error_breakdown": {"no_warm_samples": 3}}
        row = next(r for r in leaderboard.compute_leaderboard(doc, cfg=CFG)["providers"] if r["provider"] == PC)
        self.assertEqual((row["measurement_status"], row["scores"]["latency"], row["reliability_pct"]), ("not_measured", None, 100.0))

    def test_hub_p50_spread_is_never_published_as_a_p95(self) -> None:
        lb = leaderboard.compute_leaderboard(_doc(p95_ms=None), cfg=CFG)
        row = next(r for r in lb["providers"] if r["provider"] == PA)
        self.assertNotIn("global_hub_p95_ms", json.dumps(lb))
        self.assertEqual((row["worst_hub_ms"], row["request_p95_ms"]), (200.0, None))
        for r, label, value in ((row, "Worst hub", "200"), ({**row, "request_p95_ms": 45.0}, "Request P95", "45")):
            drawn: list[str] = []
            real = og_png.Canvas.text

            def spy(cv, x, y, s, *a, _real=real, _drawn=drawn, **k):
                _drawn.append(str(s))
                return _real(cv, x, y, s, *a, **k)
            with mock.patch.object(og_png.Canvas, "text", spy):
                og_png.render_provider_og_png(lb["site"], r)
            line = next(s for s in drawn if s.startswith(label))
            self.assertIn(value, line)
            self.assertFalse([s for s in drawn if "Global P95" in s])
            page = seo.render_provider_detail_html({**lb, "providers": [r]}, r)
            self.assertIn(label, page)
            self.assertNotIn("and P95 200", page)

    def test_verify_commands_time_the_full_response_and_say_so(self) -> None:
        lb = leaderboard.compute_leaderboard(_doc(), cfg=CFG)
        row = next(r for r in lb["providers"] if r["provider"] == PA)
        chain = seo.render_chain_detail_html(lb, "eth")
        for text in (row["verify_curl"], chain):
            self.assertIn("%{time_total}", text)
            self.assertIn("incl. connection setup", text)
            self.assertNotIn("time_starttransfer", text)
        self.assertIn("DNS, TCP and TLS setup", seo.render_provider_detail_html(lb, row))


class TestRequestEvidenceVerdicts(unittest.TestCase):
    """Pure in-memory chain: probe record -> strict ingest -> aggregate snapshot -> leaderboard verdict."""

    def setUp(self) -> None:
        self.conn = store.connect(":memory:")
        self.addCleanup(self.conn.close)

    def _verdict(self, **over: object) -> str:
        rec = {**_rec([], tag=json.dumps(over, sort_keys=True)), **over}
        return store.ingest_record(self.conn, rec, now=NOW, env=store.DEFAULT_ENV)

    def _publish(self) -> tuple[dict, dict]:
        snap = agg.build_tier_snapshot(self.conn, CFG, "public", now=NOW, window_hours=24, env=store.DEFAULT_ENV, probes=[])
        # Fresh heads plus the other measured dimensions: a latency wrongly scored 0 would lift coverage above 60%.
        snap["freshness_race_eu"] = {"eth_mainnet_samples": [
            {"block": i, "region_id": R0["id"], "deltas_ms": {PA: 0.0, PB: 5.0}} for i in range(3)]}
        # The hub itself is healthy: it is online and answered another provider.
        snap["probes_status"] = online_probes(CFG, store.utc_iso(NOW))
        snap["competitor_8hub_post_p50_ms"].setdefault(R0["city"], {})[PB] = 30.0
        lb = leaderboard.compute_leaderboard(snap, cfg=CFG)
        json.dumps([snap, lb], allow_nan=False)  # exactly how the publisher serializes: must never raise
        return snap, next(r for r in lb["providers"] if r["provider"] == PA)

    def test_answers_without_a_warm_sample_are_unmeasured_and_never_buy_a_rank(self) -> None:
        self.assertEqual(self._verdict(ok=False, error="http_503", attempted_count=3, success_count=2, warmup_ok=False,
                                       reused_count=0), "inserted")
        snap, row = self._publish()
        self.assertEqual(snap["providers_coverage"][PA]["status"], "no_warm_samples")
        self.assertEqual((row["measurement_status"], row["scores"]["latency"]), ("not_measured", None))
        self.assertNotIn("global_latency", row["effective_weights"])
        self.assertLess(row["coverage"], scoring.MIN_RANK_COVERAGE)
        self.assertEqual((row["rank"], row["rank_status"], row["reliability_pct"]), (None, "unranked_low_coverage", 66.67))

    def test_batches_without_a_real_attempt_stay_unmeasured(self) -> None:
        bare = _rec([], tag="bare")
        for key in ("raw_samples_ms", "attempted_count", "success_count"):
            del bare[key]
        zero = _rec([], tag="zero", ok=False, attempted_count=0, success_count=0, warmup_ok=False, reused_count=0)
        for rec in (zero, bare):
            self.assertEqual(store.ingest_record(self.conn, rec, now=NOW, env=store.DEFAULT_ENV), "inserted")
            snap, row = self._publish()
            self.assertEqual((snap["providers_coverage"][PA]["status"], snap["method_reliability"]), ("no_data", {PA: {}}))
            self.assertEqual(row["measurement_status"], "not_measured")
            self.assertEqual([row["scores"][k] for k in ("latency", "consistency", "reliability")], [None] * 3)

    def test_keep_alive_provider_failing_every_request_is_stored_and_scored_as_failed(self) -> None:
        # Every refusal arrives on a healthy warm connection; dropping such a batch at ingest would hide the outage.
        replies = iter([(False, None, "http_429", 5.0, False)] + [(False, None, "http_429", 1.0, True)] * 3)
        with mock.patch.object(daemon, "BENCH_PACE_SECS", 0):
            res = daemon.run_http_pool_bench("https://rpc.example.invalid/", '{"method":"eth_blockNumber"}', 3,
                                             rpc_fn=lambda *_a: next(replies))
        self.assertEqual(self._verdict(**{k: res[k] for k in (
            "ok", "error", "attempted_count", "success_count", "warmup_ok", "reused_count", "raw_samples_ms")}), "inserted")
        snap, row = self._publish()
        self.assertEqual(snap["providers_coverage"][PA]["status"], "all_failed")
        self.assertEqual((row["measurement_status"], row["scores"]["latency"]), ("all_probes_failed", 0.0))

    def test_samples_never_exceed_successful_warm_requests(self) -> None:
        good = {"attempted_count": 4, "success_count": 4, "warmup_ok": True, "reused_count": 3, "raw_samples_ms": [9.0] * 3}
        for over in ({}, {"raw_samples_ms": []}, {"reused_count": 2, "raw_samples_ms": [9.0] * 2},
                     {"warmup_ok": False, "success_count": 3}, {"attempted_count": 9}):
            with self.subTest(over=over):
                self.assertEqual(self._verdict(**{**good, **over}), "inserted")
        for over in ({"raw_samples_ms": [9.0] * 4}, {"raw_samples_ms": [9.0] * 4, "reused_count": 4}, {"reused_count": 2},
                     {"warmup_ok": False, "reused_count": 4, "raw_samples_ms": [9.0] * 4}, {"reused_count": 5},
                     {"success_count": 2}, {"success_count": 0, "reused_count": 0, "raw_samples_ms": []},
                     {"reused_count": True, "raw_samples_ms": [9.0]}, {"reused_count": -1, "raw_samples_ms": []},
                     {"reused_count": 3.0}, {"reused_count": "3"}, {"reused_count": None}, {"warmup_ok": 1}, {"warmup_ok": None}):
            with self.subTest(over=over):
                self.assertEqual(self._verdict(**{**good, **over}), "skipped:invalid_metrics")

    def test_samples_beyond_the_request_deadline_are_rejected(self) -> None:
        self.assertEqual(store.MAX_SAMPLE_MS, 12_000.0)
        for bad in (12_000.1, 60_000, 1e308):
            with self.subTest(bad=bad):
                self.assertEqual(self._verdict(attempted_count=3, success_count=3, raw_samples_ms=[bad, bad]), "skipped:invalid_metrics")
        self.assertEqual(self._verdict(attempted_count=3, success_count=3, raw_samples_ms=[12_000.0, 12_000]), "inserted")
        self.assertEqual(self._publish()[1]["best_hub_ms"], 12_000.0)

    def test_medians_of_huge_finite_values_never_overflow(self) -> None:
        self.assertEqual((lib.exact_quantiles([1e308, 1e308])[0], agg._median([1e308, 1e308])), (1e308, 1e308))
        self.assertEqual((lib.median_sorted([]), lib.median_sorted([7.0]), lib.median_sorted([1.0, 2.0])), (None, 7.0, 1.5))
        for i in range(2):  # workload latencies have no request deadline, so only the midpoint formula protects them
            self.assertEqual(store.ingest_record(self.conn, {
                "kind": "workload", "ts_epoch": NOW - 5 - i, "env": store.DEFAULT_ENV, "region_id": R0["id"], "tier": "public",
                "provider": PA, "chain": "eth", "workload": "getlogs_1000", "ok": True, "latency_ms": 1e308, "block_span": 1000,
                "est_1m_backfill_secs": 1e308, "record_id": f"wl-{i}"}, now=NOW, env=store.DEFAULT_ENV), "inserted")
        wl = self._publish()[0]["real_workload"][PA]["getlogs_1000"]
        self.assertEqual((wl["p50_ms"], wl["est_1m_backfill_secs"]), (1e308, 1e308))


class TestEvidenceRecomputation(unittest.TestCase):
    def test_leaderboard_is_reproducible_from_published_evidence_alone(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            recs = []
            for pi, provider in enumerate((PA, PB)):
                for ri, region in enumerate((R0, R1)):
                    for i in range(12):
                        ms = [float(20 + 7 * pi + 40 * ri + (i * k) % 23) + 0.3 * k for k in range(1, 6)]
                        recs.append(_rec([round(v, 1) for v in ms], provider=provider, region=region, method=METHODS[i % 2],
                                         failed=i % 3, ts=NOW - 60 - i))
                recs.append(_rec([800.0] * 40, provider=provider, chain="base"))
            daemon.write_jsonl_atomic(tmp / "ingest" / "r.jsonl", recs)
            args = agg.build_parser().parse_args([
                "--db", str(tmp / "db.sqlite"), "--ingest-dir", str(tmp / "ingest"), "--config", str(CONFIG_PATH),
                "--out-dir", str(tmp / "out"), "--build-out", str(tmp / "dist")])
            res = agg.run(args, now=NOW, disk_usage_fn=lambda _p: (1000, 500, 500))
            self.assertTrue(res["ok"], res)
            api = tmp / "dist" / "api" / "v1"
            lb = json.loads((api / "leaderboard.json").read_text(encoding="utf-8"))
            evidence = [json.loads(ln) for ln in (api / "evidence" / "latest.jsonl").read_text(encoding="utf-8").splitlines()]

        def nearest_rank(vals: list[float], pct: int) -> float:
            return sorted(vals)[math.ceil(Fraction(pct * len(vals), 100)) - 1]

        batches = [e for e in evidence if e["kind"] == "latency"]
        self.assertEqual(len(batches), len(recs))
        self.assertTrue(all(b["transport"] == "http_pool" for b in batches))
        rows = {r["provider"]: r for r in lb["providers"]}
        for provider in (PA, PB):
            eth = [b for b in batches if b["provider"] == provider and b["chain"] == "eth"]
            pooled = [v for b in eth for v in b["raw_samples_ms"]]
            rel = lb["reliability_24h"][provider]
            self.assertEqual(len(pooled), 120)
            self.assertEqual((rel["p95_ms"], rel["p99_ms"]), (nearest_rank(pooled, 95), nearest_rank(pooled, 99)))
            self.assertEqual(rows[provider]["request_p95_ms"], rel["p95_ms"])
            rate = sum(b["success_count"] for b in eth) / sum(b["attempted_count"] for b in eth)
            self.assertAlmostEqual(rel["uptime_pct"], 100.0 * rate, places=1)
            self.assertLess(rel["uptime_pct"], 100.0)
            for region in (R0, R1):
                vals = [v for b in eth if b["region_id"] == region["id"] for v in b["raw_samples_ms"]]
                self.assertEqual(rel["region_p95_ms"][region["id"]], nearest_rank(vals, 95))
                self.assertEqual(rows[provider]["hubs_ms"][region["city"]], round(statistics.median(vals), 1))
            self.assertEqual(lb["multichain_matrix"]["base"][provider], 800.0)


if __name__ == "__main__":
    unittest.main()
