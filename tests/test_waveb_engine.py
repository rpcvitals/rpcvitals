"""Wave B engine guards: env/metric validation, same-inode rewrite, late re-rollup, survivor bias, scoring failures."""

from __future__ import annotations

import http.client
import json
import math
import os
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "collector"))

import probe_daemon as daemon  # noqa: E402
import scoring  # noqa: E402
from aggregator import run_aggregator as agg  # noqa: E402
from aggregator import store  # noqa: E402

CFG = json.loads((REPO_ROOT / "config" / "providers.example.json").read_text(encoding="utf-8"))
REGION = CFG["probe_regions"][0]
# Provider names come from the config SSOT, never hardcoded (NR-03).
PROVIDERS = tuple(p["name"] for p in CFG["providers"] if p.get("public_eth_url"))[:3]
PA, PB, PC = PROVIDERS
PROD = store.DEFAULT_ENV
DEV = "rpcvitals-" + "dev"
# Runtime-concatenated fake secret (never a static literal in source).
FAKE_KEY = "k_" + "waveb_demo_654321"
NOW = 1_800_000_000.0


def _lat(ts: float, provider: str = PA, *, env: str | None = PROD, ok: bool = True, p50: float | None = 40.0,
         p95: float | None = 50.0, p99: float | None = 60.0, city: str | None = None, tag: str = "") -> dict:
    raw = [p50] * 4 if ok and p50 is not None and p50 >= 0 else []
    rec = {"schema_version": 1, "kind": "latency", "ts_epoch": ts, "ts_utc": store.utc_iso(ts),
           "region_id": REGION["id"], "city": city or REGION["city"], "continent": REGION["continent"],
           "tier": "public", "provider": provider, "chain": "eth", "method": "eth_blockNumber", "ok": ok,
           "p50_ms": p50, "p95_ms": p95, "p99_ms": p99, "samples": len(raw), "error": None if ok else "timeout",
           "raw_samples_ms": raw, "attempted_count": 5, "success_count": 5 if ok else 0}
    if env is not None:
        rec["env"] = env
    rec["record_id"] = daemon.make_record_id("latency", ts, provider, ok, p50, p95, p99, env, tag)
    return rec


def _ctx(*extra: str) -> daemon.ProbeContext:
    args = daemon.build_parser().parse_args(["--region-id", REGION["id"], "--sink-dir", "unused", *extra])
    return daemon.ProbeContext(CFG, args)


class TestStoreGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._td.name)
        self.conn = store.connect(self.tmp / "db.sqlite")

    def tearDown(self) -> None:
        self.conn.close()
        self._td.cleanup()

    def _ingest(self, rec: dict, **kw) -> str:
        with self.conn:
            return store.ingest_record(self.conn, rec, now=NOW, env=PROD, **kw)

    def test_env_none_and_dev_rejected_from_prod(self) -> None:
        self.assertEqual(self._ingest(_lat(NOW - 10, env=None)), "skipped:env_mismatch")
        self.assertEqual(self._ingest(_lat(NOW - 10, env=DEV)), "skipped:env_mismatch")
        self.assertEqual(self._ingest(_lat(NOW - 10)), "inserted")
        bad_type = _lat(NOW - 11)
        bad_type["env"] = ["x"]
        with self.conn:
            self.assertEqual(store.ingest_record(self.conn, bad_type, now=NOW, env=None), "skipped:env_mismatch")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM latency_samples").fetchone()[0], 1)

    def test_negative_and_misordered_quantiles_rejected(self) -> None:
        for kw in ({"p50": -1.0}, {"p95": -5.0}, {"p50": 90.0, "p99": 80.0}, {"p50": 70.0, "p95": 60.0},
                   {"p95": 90.0, "p99": 70.0}, {"p50": 80.0, "p95": None, "p99": 70.0}):
            self.assertEqual(self._ingest(_lat(NOW - 10, tag=str(kw), **kw)), "skipped:invalid_metrics", kw)
        wl = {"schema_version": 1, "kind": "workload", "ts_epoch": NOW - 5, "env": PROD, "region_id": REGION["id"],
              "tier": "public", "provider": PA, "chain": "eth", "workload": "getlogs_1000", "ok": True,
              "latency_ms": -3.0, "block_span": 1000, "record_id": "wl-neg"}
        self.assertEqual(self._ingest(wl), "skipped:invalid_metrics")
        self.assertEqual(self._ingest(_lat(NOW - 10, p50=40.0, p95=None, p99=None)), "inserted")
        self.assertEqual(self._ingest(_lat(NOW - 10, p50=40.0, p95=40.0, p99=40.0, tag="eq")), "inserted")

    def test_same_inode_overwrite_is_reread(self) -> None:
        path = self.tmp / "probe.jsonl"
        first = [_lat(NOW - 100 - i, tag=f"a{i}") for i in range(5)]
        path.write_text("".join(json.dumps(r) + "\n" for r in first), encoding="utf-8")
        ino = path.stat().st_ino
        stats = store.ingest_file_incremental(self.conn, path, now=NOW, min_ts=None, env=PROD)
        self.assertEqual(stats["inserted"], 5)
        self.assertIsNone(store.ingest_file_incremental(self.conn, path, now=NOW, min_ts=None, env=PROD))
        # Overwrite in place (same inode), new content larger than the old offset: a naive resume would skip it.
        second = [_lat(NOW - 200 - i, provider=PB, tag=f"b{i}") for i in range(8)]
        with open(path, "r+b") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in second).encode())
            fh.truncate()
        self.assertEqual(path.stat().st_ino, ino)
        stats = store.ingest_file_incremental(self.conn, path, now=NOW, min_ts=None, env=PROD)
        self.assertEqual((stats["rewrite_reset"], stats["resumed_from_offset"], stats["inserted"]), (1, 0, 8))
        # A genuine append still resumes from the stored offset.
        with open(path, "ab") as fh:
            fh.write((json.dumps(_lat(NOW - 300, provider=PC)) + "\n").encode())
        stats = store.ingest_file_incremental(self.conn, path, now=NOW, min_ts=None, env=PROD)
        self.assertEqual((stats["resumed_from_offset"], stats["rewrite_reset"], stats["inserted"]), (1, 0, 1))

    def test_late_data_rerolls_frozen_day(self) -> None:
        old = NOW - 5 * 86400
        day = store.utc_day(old)
        late: set[str] = set()
        self.assertEqual(self._ingest(_lat(old, p50=10.0, p95=None, p99=None), late_days=late), "inserted")
        store.refresh_daily_rollups(self.conn, now=NOW, env=PROD)
        total = lambda: self.conn.execute(  # noqa: E731
            "SELECT total_count, p50_ms FROM daily_rollups WHERE day = ? AND env = ?", (day, PROD)).fetchone()
        self.assertEqual(tuple(total()), (1, 10.0))
        late.clear()
        self.assertEqual(self._ingest(_lat(old + 60, p50=30.0, p95=None, p99=None, tag="late"), late_days=late),
                         "inserted")
        self.assertEqual(late, {day})
        store.refresh_daily_rollups(self.conn, now=NOW, env=PROD)  # frozen day: unchanged without affected_days
        self.assertEqual(tuple(total()), (1, 10.0))
        store.refresh_daily_rollups(self.conn, now=NOW, env=PROD, affected_days=late)
        self.assertEqual(tuple(total()), (2, 20.0))
        recent: set[str] = set()
        self._ingest(_lat(NOW - 60, tag="recent"), late_days=recent)
        self.assertEqual(recent, set())

    def test_all_failed_provider_stays_with_true_denominator(self) -> None:
        for i, prov in enumerate(PROVIDERS):
            for j in range(4):
                ok = prov != PC and j != 3
                self._ingest(_lat(NOW - 100 - j, prov, ok=ok, p50=40.0 + i if ok else None,
                                  p95=None if not ok else 50.0 + i, p99=None if not ok else 60.0 + i, tag=str(j)))
        snap = agg.build_tier_snapshot(self.conn, CFG, "public", now=NOW, window_hours=24, env=PROD, probes=[])
        cov = snap["providers_coverage"]
        self.assertEqual(cov[PC], {"records": 4, "ok_records": 0, "status": "all_failed"})
        self.assertEqual(cov[PA]["status"], "measured")
        configured = agg.configured_providers(CFG, "public")
        self.assertEqual(list(cov), configured)
        no_data = [p for p in configured if p not in PROVIDERS]
        self.assertTrue(all(cov[p]["status"] == "no_data" for p in no_data))
        hub = snap["competitor_8hub_post_p50_ms"][REGION["city"]]
        self.assertIn(PC, hub)
        self.assertIsNone(hub[PC])
        rel = snap["reliability_24h"]
        self.assertEqual((rel[PC]["samples"], rel[PC]["success_rate"]), (4, 0.0))
        self.assertEqual(rel[PA]["success_rate"], 0.75)
        self.assertEqual((rel[PA]["request_attempts"], rel[PA]["request_successes"]), (20, 15))
        # 3 good batches = 12 pooled requests: below the P95 gate, and batch-level p95_ms values are never a substitute.
        self.assertEqual((rel[PA]["p50_ms"], rel[PA]["p95_ms"], rel[PA]["tail_source"]), (40.0, None, None))
        self.assertEqual((rel[PC]["p95_ms"], rel[PC]["p99_ms"], rel[PC]["tail_source"]), (None, None, None))

    def test_unconfigured_provider_never_ranked(self) -> None:
        rows = [{"provider": "unlisted-" + "x", "chain": "eth", "ok": 1, "p50_ms": 5.0, "p95_ms": 6.0,
                 "p99_ms": 7.0, "error": None, "city": REGION["city"], "continent": REGION["continent"],
                 "method": "eth_blockNumber"}]
        out = agg.aggregate_latency(rows, [REGION["city"]], [PA])
        self.assertEqual(out["reliability_24h"], {})
        self.assertEqual(out["providers_coverage"], {PA: {"records": 0, "ok_records": 0, "status": "no_data"}})

    def test_coverage_status_follows_request_counts(self) -> None:
        for att, succ, samples, status in ((3, 2, [], "no_warm_samples"), (3, 3, [], "no_warm_samples"), (3, 0, [], "all_failed"),
                                           (0, 0, [], "no_data"), (None, None, [], "no_data"), (3, 2, [9.0], "measured")):
            for ok in (0, 1):
                with self.subTest(att=att, succ=succ, samples=samples, ok=ok):
                    row = {"provider": PA, "chain": "eth", "ok": ok, "error": "http_503", "city": REGION["city"],
                           "continent": REGION["continent"], "method": "eth_blockNumber", "attempted_count": att,
                           "success_count": succ, "raw_samples_json": json.dumps(samples)}
                    out = agg.aggregate_latency([row], [REGION["city"]], [PA])
                    self.assertEqual(out["providers_coverage"][PA], {"records": 1, "ok_records": ok, "status": status})
                    self.assertEqual(out["method_reliability"], {PA: {"eth_blockNumber": round(succ / att, 4)} if att else {}})

    def test_build_out_overlapping_out_dir_rejected(self) -> None:
        def runner(*_a, **_k):
            raise AssertionError("must not build when build_out overlaps out_dir")
        res = agg.run_gate(self.tmp / "out" / "site", self.tmp / "out", REPO_ROOT / "config", runner=runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["steps"][0]["returncode"], "build_out_overlaps_out_dir")


class TestScoringFailures(unittest.TestCase):
    def test_failed_method_propagates(self) -> None:
        m = scoring.extract_metrics({"method_success_rate": [1.0, scoring.FAILED]})
        self.assertEqual(m["method_success_rate"], 0.5)
        m = scoring.extract_metrics({"method_success_rate": {"a": 1.0, "b": scoring.INCONCLUSIVE, "c": None}})
        self.assertEqual(m["method_success_rate"], 1.0)
        m = scoring.extract_metrics({"method_success_rate": [scoring.FAILED]})
        self.assertEqual(m["method_success_rate"], 0.0)

    def test_failed_hub_counts_at_worst_anchor(self) -> None:
        good = {"p50": 20.0, "p95": 50.0}
        m = scoring.extract_metrics({"city_latency_ms": {"a": good, "b": good, "c": scoring.FAILED}})
        self.assertEqual(m["latency_p50_ms"], 20.0)
        m = scoring.extract_metrics({"city_latency_ms": {"a": good, "b": scoring.FAILED, "c": scoring.FAILED}})
        self.assertEqual(m["latency_p50_ms"], scoring.ANCHORS["latency_p50_ms"][1])
        m = scoring.extract_metrics({"city_latency_ms": {"a": scoring.FAILED}})
        self.assertEqual(m["latency_p50_ms"], scoring.FAILED)
        self.assertEqual(scoring.score_provider({"city_latency_ms": {"a": scoring.FAILED}})["score_lo"], 0.0)

    def test_constants_shrinkage_and_ties(self) -> None:
        self.assertEqual(scoring.MIN_RANK_COVERAGE, 0.60)
        self.assertEqual(scoring.TIER_WEIGHTS["public"]["efficiency_value"], 0.10)
        only = scoring.score_provider({"freshness_delta_ms": 0.0})
        self.assertEqual(only["overall_score"], round(20.0 + 0.8 * scoring.NEUTRAL_PRIOR, 2))
        self.assertFalse(only["rankable"])
        full = {"latency_p50_ms": 20.0, "latency_p95_ms": 50.0, "freshness_delta_ms": 0.0,
                "total_data_freshness_ms": 50.0, "method_cv": 0.0, "method_success_rate": 1.0}
        rows = scoring.compute_six_dim_scores([{**full, "provider": PB}, {**full, "provider": PA},
                                               {**full, "provider": PC, "method_success_rate": [1.0, "failed"]}])
        self.assertEqual([r["rank"] for r in rows], [1, 1, 3])
        self.assertEqual(rows[2]["provider"], PC)

    def test_pareto_rejects_non_finite_and_negative(self) -> None:
        pts = [{"provider": PA, "latency_ms": 10.0, "cost_usd": 5.0},
               {"provider": PB, "latency_ms": math.nan, "cost_usd": 0.0},
               {"provider": PC, "latency_ms": -1.0, "cost_usd": 0.0},
               {"provider": "inf", "latency_ms": 1.0, "cost_usd": math.inf},
               {"provider": "tie", "latency_ms": 10.0, "cost_usd": 5.0}]
        self.assertEqual(scoring.compute_pareto_frontier(pts), [PA, "tie"])


class TestDaemonResilience(unittest.TestCase):
    bench = staticmethod(lambda _u, _b, _n: {"ok": True, "raw_samples_ms": [9.0] * 3, "attempted_count": 4,
                                             "success_count": 4, "warmup_ok": True, "reused_count": 3})

    def test_heartbeat_survives_incomplete_read(self) -> None:
        def rpc(_url, _method, _params):
            raise http.client.IncompleteRead(b"partial")
        recs = daemon.run_round(_ctx(), ["public"], 0, 1, bench_fn=self.bench, rpc_fn=rpc, ntp_fn=lambda: None,
                                ts=NOW)
        self.assertEqual(recs[0]["kind"], "heartbeat")
        wl = [r for r in recs if r["kind"] == "workload"]
        self.assertTrue(wl and all(not r["ok"] and r["error"] == "transport:IncompleteRead" for r in wl))

        def bench(_u, _b, _n):
            raise http.client.IncompleteRead(b"x")
        def race(_provs, _secs):
            raise http.client.IncompleteRead(b"y")
        recs = daemon.run_round(_ctx(), ["public"], 1, 15, freshness_secs=1.0, bench_fn=bench, race_fn=race,
                                ntp_fn=lambda: 1 / 0, ts=NOW)
        self.assertEqual(recs[0]["kind"], "heartbeat")
        self.assertIsNone(recs[0]["ntp_offset_ms"])
        lat = [r for r in recs if r["kind"] == "latency"]
        self.assertTrue(lat and all(r["error"] == "bench_exception:IncompleteRead" for r in lat))
        with mock.patch.object(daemon, "probe_freshness", side_effect=http.client.IncompleteRead(b"z")):
            recs = daemon.run_round(_ctx(), ["public"], 1, 15, bench_fn=self.bench, ntp_fn=lambda: None, ts=NOW)
        self.assertEqual((recs[0]["kind"], recs[0]["probe_errors"]), ("heartbeat", ["public:IncompleteRead"]))
        self.assertTrue(any(r["kind"] == "latency" and r["ok"] for r in recs))

    def test_null_result_is_failure(self) -> None:
        ok, res, err, _ms = daemon._safe_rpc(lambda *_a: (True, None, None, 5.0), "u", "eth_getBalance", [])
        self.assertEqual((ok, res, err), (False, None, "null_result"))
        recs = daemon.run_round(_ctx(), ["public"], 0, 1, bench_fn=self.bench,
                                rpc_fn=lambda *_a: (True, None, None, 5.0), ntp_fn=lambda: None, ts=NOW)
        wl = [r for r in recs if r["kind"] == "workload"]
        self.assertTrue(wl and not any(r["ok"] for r in wl))

    def test_workloads_from_config(self) -> None:
        doc = {"deep_archive_probes": {"eth": [{"depth": "d", "block_hex": "0x10", "method": "eth_getBalance",
                                                "params": ["0x" + "11" * 20, "{block}"], "expected_result": "0x5"}]},
               "getlogs_backfill": {"chains": {"eth": {"end_block_hex": "0x7d0", "address": "0x" + "22" * 20}}}}
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "workloads.json"
            path.write_text(json.dumps(doc), encoding="utf-8")
            ctx = _ctx("--workloads", str(path))
        self.assertEqual(ctx.archive_probe["params"], ["0x" + "11" * 20, "0x10"])
        self.assertEqual(ctx.getlogs_filter["fromBlock"], hex(0x7d0 - daemon.GETLOGS_SPAN + 1))
        calls: list[tuple[str, list]] = []

        def rpc(_url, method, params):
            calls.append((method, params))
            return (True, "0x6" if method == "eth_getBalance" else [], None, 4.0)
        recs = daemon.probe_workload(ctx, "public", [(PA, "https://rpc.invalid/" + FAKE_KEY)], NOW, rpc)
        arc = next(r for r in recs if r["workload"] == "deep_archive")
        self.assertEqual((arc["ok"], arc["error"]), (False, "archive_result_mismatch"))
        self.assertEqual(calls[1][1][0]["address"], "0x" + "22" * 20)
        self.assertNotIn(FAKE_KEY, json.dumps(recs))
        default = daemon.ProbeContext(CFG, daemon.build_parser().parse_args(
            ["--region-id", REGION["id"], "--sink-dir", os.devnull]))
        self.assertTrue(default.archive_probe["method"])


if __name__ == "__main__":
    unittest.main()
