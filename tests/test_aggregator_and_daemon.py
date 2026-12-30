"""Offline end-to-end tests: probe daemon redaction/atomic sink -> SQLite aggregator -> tier-isolated snapshots."""

from __future__ import annotations

import argparse
import contextlib
import http.server
import json
import os
import pathlib
import random
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "collector"))

import probe_daemon as daemon  # noqa: E402
import sanitizer as ext_sanitizer  # noqa: E402
from aggregator import run_aggregator as agg  # noqa: E402
from aggregator import store  # noqa: E402

CONFIG_PATH = REPO_ROOT / "config" / "providers.example.json"
CFG = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
REGIONS = CFG["probe_regions"]
# Runtime-concatenated fake secrets (never a static literal in source).
FAKE_KEY = "k_" + "secret_demo_123456"
FAKE_PATH_SECRET = "pathsecret" + "0123456789abcdef"
FAKE_BEARER = "tok" + "en_demo_abcdef123456"
SECRETS = (FAKE_KEY, FAKE_PATH_SECRET, FAKE_BEARER)
# Provider names come from the config SSOT (those with a public verify URL), never hardcoded.
PROVIDERS = tuple(p["name"] for p in CFG["providers"] if p.get("public_eth_url"))[:3]
PA, PB = PROVIDERS[0], PROVIDERS[1]
# Public tier ~100-200ms, paid tier ~5-30ms: any cross-tier leakage is numerically obvious.
TIER_BASE = {"public": 100.0, "paid": 5.0}


def _batch(ms: float | None, n: int = 15) -> dict:
    """Request-level fields of one batch: 1 warmup + ``n`` measured requests with median ``ms``, all failed for ``None``."""
    raw = [] if ms is None else [ms] * (n - n // 3) + [ms + 4] * (n // 3)
    return {"ok": ms is not None, "p50_ms": ms, "samples": len(raw), "raw_samples_ms": raw, "attempted_count": 1 + n,
            "success_count": 1 + n if raw else 0, "warmup_ok": bool(raw), "reused_count": len(raw), "transport": "http_pool"}


def _rec(kind: str, ts: float, region: dict, tier: str | None = None, **extra) -> dict:
    rec = {
        "schema_version": 1, "kind": kind, "ts_utc": store.utc_iso(ts), "ts_epoch": ts, "env": "rpcvitals-prod",
        "region_id": region["id"], "city": region["city"], "country": region["country"],
        "continent": region["continent"], "cloud_provider": "third-party-vps", "asn": 64500 + REGIONS.index(region),
    }
    if tier:
        rec["tier"] = tier
    rec.update(extra)
    rec["record_id"] = daemon.make_record_id(kind, ts, region["id"], tier, json.dumps(extra, sort_keys=True))
    return rec


def build_probe_files(ingest: pathlib.Path, now: float) -> None:
    for ri, region in enumerate(REGIONS):
        recs = [_rec("heartbeat", now - 30, region, tier, ntp_offset_ms=0.25 * (ri + 1), daemon_version="test")
                for tier in TIER_BASE]
        for tier, base in TIER_BASE.items():
            for pi, prov in enumerate(PROVIDERS):
                p50 = base + ri * 5 + pi  # narrow enough that no paid hub ever reaches the public value range
                for day in range(7):
                    ts = now - 60 - day * 86400
                    recs.append(_rec("latency", ts, region, tier, provider=prov, chain="eth",
                                     method="eth_blockNumber", **_batch(p50 + day)))
                recs.append(_rec("latency", now - 50, region, tier, provider=prov, chain="eth", method="eth_call",
                                 **_batch(None),
                                 error=f"jsonrpc_error:-32005 at /v2/{FAKE_PATH_SECRET} key {FAKE_KEY}",
                                 endpoint=f"https://paid.invalid/rpc?api_key={FAKE_KEY}",
                                 note="Bearer " + FAKE_BEARER))
                recs.append(_rec("latency", now - 40, region, tier, provider=prov, chain="base",
                                 method="eth_blockNumber", **_batch(p50 + 1)))
                recs.append(_rec("workload", now - 45, region, tier, provider=prov, chain="eth",
                                 workload="getlogs_1000", ok=True, latency_ms=base * 3, block_span=1000,
                                 est_1m_backfill_secs=base * 3))
                recs.append(_rec("workload", now - 45, region, tier, provider=prov, chain="eth",
                                 workload="deep_archive", ok=True, latency_ms=base * 2, block_span=None))
            if region["continent"] == "EU":
                recs.append(_rec("freshness", now - 35, region, tier, chain="eth", block=21_000_000 + ri,
                                 leader=PA, deltas_ms={PA: 0, PB: base}))
        daemon.write_jsonl_atomic(ingest / f"{region['id']}-test.jsonl", recs)


def _args(tmp: pathlib.Path, **over) -> argparse.Namespace:
    argv = ["--db", str(tmp / "rpcvitals.sqlite"), "--ingest-dir", str(tmp / "ingest"), "--config", str(CONFIG_PATH),
            "--out-dir", str(tmp / "out")]
    args = agg.build_parser().parse_args(argv)
    for key, val in over.items():
        setattr(args, key, val)
    return args


def _usage(pct: float, total: int = 1000):
    used = int(total * pct / 100)
    return lambda _path: (total, used, total - used)


class TestAggregatorEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        # Anchor at today's UTC noon so day buckets never straddle midnight.
        self.now = (int(time.time()) // 86400) * 86400 + 43200.0
        build_probe_files(self.tmp / "ingest", self.now)
        self.result = agg.run(_args(self.tmp), now=self.now, disk_usage_fn=_usage(50))
        self.out = self.tmp / "out"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _snap(self, tier: str) -> dict:
        return json.loads((self.out / f"snapshot_{tier}.json").read_text(encoding="utf-8"))

    def test_public_and_paid_snapshots_strictly_isolated(self) -> None:
        pub, paid = self._snap("public"), self._snap("paid")
        self.assertEqual((pub["tier"], paid["tier"]), ("public", "paid"))
        for snap, lo, hi in ((pub, 100, 200), (paid, 5, 100)):
            hub = snap["competitor_8hub_post_p50_ms"]
            self.assertEqual(set(hub), {r["city"] for r in REGIONS})
            vals = [v for row in hub.values() for v in row.values()]
            self.assertTrue(vals and all(lo <= v < hi for v in vals), vals)
            for prov, rel in snap["reliability_24h"].items():
                self.assertTrue(lo <= rel["p50_ms"] < hi, (prov, rel))
                # Ethereum only: per region 1 good + 1 failed batch of 1+15 requests; its good Base batch never dilutes it.
                self.assertEqual((rel["request_attempts"], rel["success_rate"]), (len(REGIONS) * 2 * 16, 0.5))
                self.assertEqual((rel["pooled_samples"], rel["tail_source"]), (len(REGIONS) * 15, "exact_pooled_samples"))
                self.assertGreaterEqual(rel["jitter_p99_p50"], 1.0)
            self.assertEqual(set(snap["multichain_matrix"]), {"eth", "base"})
            wl = snap["real_workload"][PA]
            self.assertEqual(wl["getlogs_1000"]["block_span"], 1000)
            self.assertEqual(wl["deep_archive"]["p50_ms"], TIER_BASE[snap["tier"]] * 2)
        self.assertEqual(pub["freshness_race_eu"]["eth_mainnet_samples"][0]["deltas_ms"][PB], 100)
        self.assertEqual(paid["freshness_race_eu"]["eth_mainnet_samples"][0]["deltas_ms"][PB], 5)
        self.assertEqual(pub["sample_counts"]["latency"], paid["sample_counts"]["latency"])

    def test_evidence_has_zero_secret_residue(self) -> None:
        self.assertFalse((self.out / "evidence_latest.jsonl").exists())
        for tier in ("public", "paid"):
            text = (self.out / f"evidence_{tier}.jsonl").read_text(encoding="utf-8")
            for secret in SECRETS:
                self.assertNotIn(secret, text)
            lines = [json.loads(ln) for ln in text.splitlines()]
            self.assertTrue(lines)
            self.assertEqual({ln.get("tier") for ln in lines}, {tier}, "heartbeats are tier-bound like every other record")
            self.assertTrue(any(ln["kind"] == "heartbeat" for ln in lines))
            self.assertIn("<redacted>", text)
        for name in ("snapshot_public.json", "snapshot_paid.json"):
            snap_text = (self.out / name).read_text(encoding="utf-8")
            self.assertFalse(any(s in snap_text for s in SECRETS))
        with contextlib.closing(store.connect(self.tmp / "rpcvitals.sqlite")) as conn:
            for table in store.RAW_TABLES:
                for (raw,) in conn.execute(f"SELECT raw FROM {table}"):
                    self.assertFalse(any(s in raw for s in SECRETS))

    def test_probes_status_covers_every_configured_city_with_ntp(self) -> None:
        probes = self._snap("public")["probes_status"]
        self.assertEqual([p["city"] for p in probes], [r["city"] for r in REGIONS])
        self.assertIn("Seoul", {p["city"] for p in probes})
        for p in probes:
            self.assertEqual(p["status"], "online")
            self.assertIsNotNone(p["ntp_offset_ms"])
            self.assertIsNotNone(p["last_heartbeat_utc"])
            self.assertEqual(p["cloud_provider"], "third-party-vps")
        self.assertEqual(self.result["probes_online"], len(REGIONS))

    def test_trend_7d_generated_per_tier(self) -> None:
        for tier in ("public", "paid"):
            trend = self._snap(tier)["trend_7d"]
            self.assertEqual(len(trend["days"]), 7)
            self.assertEqual(set(trend["p50_ms"]), set(PROVIDERS))
            series = trend["p50_ms"][PA]
            self.assertTrue(all(v is not None for v in series), series)
            self.assertGreater(series[0], series[-1])  # older days carry +day offset
            if tier == "paid":
                self.assertTrue(all(v < 100 for v in series))

    def test_ingest_is_idempotent(self) -> None:
        again = agg.run(_args(self.tmp), now=self.now, disk_usage_fn=_usage(50))
        # Persisted offsets: unchanged files are not re-parsed at all.
        self.assertEqual((again["ingest"]["files"], again["ingest"]["files_unchanged"]), (0, len(REGIONS)))
        self.assertEqual(again["ingest"].get("inserted", 0), 0)
        # A forced full re-read is still idempotent via record_id.
        with contextlib.closing(store.connect(self.tmp / "rpcvitals.sqlite")) as conn:
            path = sorted((self.tmp / "ingest").glob("*.jsonl"))[0]
            stats = store.ingest_jsonl_file(conn, path, now=self.now)
        self.assertEqual(stats["inserted"], 0)
        self.assertEqual(stats["duplicate"], stats["lines"])

        # Same record_id with modified content MUST be classified as 'conflict' and never overwrite original row.
        with tempfile.TemporaryDirectory() as td:
            conn = store.connect(pathlib.Path(td) / "conflict.sqlite3")
            try:
                base_rec = {
                    "record_id": "rec-conflict-001", "kind": "latency", "ts_epoch": self.now,
                    "env": "rpcvitals-prod", "region_id": "eu-fra", "city": "Frankfurt", "continent": "EU",
                    "tier": "public", "provider": PA, "chain": "eth", "method": "eth_blockNumber",
                    "ok": True, "p50_ms": 20.0, "p95_ms": 30.0, "p99_ms": 40.0, "samples": 3,
                }
                self.assertEqual(store.ingest_record(conn, base_rec, now=self.now, env="rpcvitals-prod"), "inserted")
                self.assertEqual(store.ingest_record(conn, base_rec, now=self.now, env="rpcvitals-prod"), "duplicate")
                mutated = dict(base_rec, p50_ms=25.0)
                self.assertEqual(store.ingest_record(conn, mutated, now=self.now, env="rpcvitals-prod"), "conflict")
                row = conn.execute("SELECT COUNT(*), MIN(p50_ms) FROM latency_samples WHERE record_id = ?",
                                   ("rec-conflict-001",)).fetchone()
                self.assertEqual(tuple(row), (1, 20.0))
            finally:
                conn.close()

    def test_disk_guard_80_warn_95_hard_prune(self) -> None:
        guard = json.loads((self.out / "disk_guard.json").read_text(encoding="utf-8"))
        self.assertEqual((guard["status"], guard["env"]), ("ok", "rpcvitals-prod"))
        db = self.tmp / "rpcvitals.sqlite"

        def count_old() -> int:
            with contextlib.closing(store.connect(db)) as conn:
                return conn.execute("SELECT COUNT(*) FROM latency_samples WHERE ts_epoch < ?",
                                    (self.now - 3 * 86400,)).fetchone()[0]

        self.assertGreater(count_old(), 0)
        ok = store.enforce_disk_guard(db, disk_usage_fn=_usage(50), now=self.now)
        self.assertEqual((ok["status"], ok["env"], ok["used_pct"]), ("ok", "rpcvitals-prod", 50.0))
        self.assertNotIn("alert", ok)
        warn = store.enforce_disk_guard(db, disk_usage_fn=_usage(85), now=self.now)
        self.assertEqual((warn["status"], warn["alert"], warn["env"]), ("warn", "disk_usage_high", "rpcvitals-prod"))
        self.assertEqual(warn["action"], "serve_with_alert")
        self.assertGreater(count_old(), 0, "80% warn must never prune or stop serving")
        hard = store.enforce_disk_guard(db, disk_usage_fn=_usage(96, total=10**12), now=self.now)
        self.assertEqual((hard["status"], hard["alert"], hard["env"]),
                         ("hard_prune", "disk_usage_critical", "rpcvitals-prod"))
        self.assertTrue(hard["vacuumed"])
        self.assertEqual(hard["retention_days"], 3)
        self.assertGreater(hard["pruned_rows"]["latency_samples"], 0)
        self.assertEqual(count_old(), 0)
        # Frozen daily rollups keep the 7d trend intact after a hard prune.
        res = agg.run(_args(self.tmp), now=self.now, disk_usage_fn=_usage(50))
        self.assertTrue(res["ok"])
        series = self._snap("public")["trend_7d"]["p50_ms"][PA]
        self.assertTrue(all(v is not None for v in series), series)

    def test_build_out_runs_site_and_neutrality_gate(self) -> None:
        build = self.tmp / "dist"
        res = agg.run(_args(self.tmp, build_out=str(build)), now=self.now, disk_usage_fn=_usage(50))
        self.assertTrue(res["ok"], res.get("gate"))
        self.assertTrue((build / "index.html").is_file())
        self.assertTrue((build / "paid" / "api" / "v1" / "leaderboard.json").is_file())
        for dest, tier in ((build, "public"), (build / "paid", "paid")):
            evidence = (dest / "api" / "v1" / "evidence" / "latest.jsonl").read_text(encoding="utf-8")
            self.assertFalse(any(s in evidence for s in SECRETS))
            recs = [json.loads(ln) for ln in evidence.splitlines()]
            self.assertEqual({r.get("tier") for r in recs}, {tier})
        lb = json.loads((build / "api" / "v1" / "leaderboard.json").read_text(encoding="utf-8"))
        self.assertEqual(lb["tier"], "public")
        measured = [r for r in lb["providers"] if r["global_hub_p50_ms"] is not None]
        self.assertTrue(measured)
        self.assertTrue(all(r["global_hub_p50_ms"] >= 100 for r in measured))  # no paid-tier (~5 ms) leakage
        # Configured providers without fixture data keep their true (zero) denominator and are never ranked.
        for r in lb["providers"]:
            if r["global_hub_p50_ms"] is None:
                self.assertEqual((r["sample_n"], r["rank"], r["rank_status"]), (0, None, "unranked_low_coverage"))


class TestProbeDaemon(unittest.TestCase):
    def test_redact_obj_scrubs_all_secret_shapes(self) -> None:
        dirty = {
            "url": f"https://paid.invalid/v3/{FAKE_PATH_SECRET}?api_key={FAKE_KEY}",
            "nested": [f"Authorization: Bearer {FAKE_BEARER}", {"msg": f"bad {FAKE_KEY}"}],
            "api_key": "plain" + "value_secret",
            "provider": "ProviderA",
        }
        clean = daemon._redact_obj(dirty)
        text = json.dumps(clean)
        for secret in SECRETS + ("plainvalue_secret",):
            self.assertNotIn(secret, text)
        self.assertEqual(clean["provider"], "ProviderA")
        self.assertFalse(daemon.contains_secret(text))
        self.assertTrue(daemon.contains_secret(json.dumps(dirty)))

    def test_write_jsonl_atomic_leaves_no_temp_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "sink" / "eu-fra-x.jsonl"
            daemon.write_jsonl_atomic(path, [{"kind": "heartbeat", "note": "Bearer " + FAKE_BEARER}, {"n": 2}])
            daemon.write_jsonl_atomic(path, [{"kind": "heartbeat", "n": 3}])
            self.assertEqual([p.name for p in path.parent.iterdir()], [path.name])
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(lines, [json.dumps({"kind": "heartbeat", "n": 3}, sort_keys=True)])

    def test_read_ntp_offset_ms(self) -> None:
        fast = "Reference ID    : A\nSystem time     : 0.000123456 seconds fast of NTP time\n"
        slow = "System time     : 0.002500000 seconds slow of NTP time\n"
        self.assertAlmostEqual(daemon.read_ntp_offset_ms(lambda _c: fast), 0.123, places=3)
        self.assertAlmostEqual(daemon.read_ntp_offset_ms(lambda _c: slow), -2.5, places=3)
        self.assertIsNone(daemon.read_ntp_offset_ms(lambda _c: "garbage"))
        with mock.patch.object(daemon.shutil, "which", return_value=None):
            self.assertIsNone(daemon.read_ntp_offset_ms())

    def test_push_requires_https_and_tls13(self) -> None:
        ok, status = daemon.push_records("http://ingest.invalid/x", [{"n": 1}], "RPCVITALS_PROBE_TOKEN")
        self.assertEqual((ok, status), (False, "sink_url_must_be_https"))
        ctx = daemon.build_tls13_context()
        self.assertEqual(ctx.minimum_version, daemon.ssl.TLSVersion.TLSv1_3)
        self.assertTrue(ctx.check_hostname)
        self.assertEqual(ctx.verify_mode, daemon.ssl.CERT_REQUIRED)

    def test_run_round_redacts_and_isolates_tiers(self) -> None:
        paid_url = f"https://paid.invalid/v2/{FAKE_PATH_SECRET}"
        env_var = next(p["paid_env_var"] for p in CFG["providers"] if p.get("paid_env_var"))
        args = daemon.build_parser().parse_args(["--region-id", "ap-sel", "--sink-dir", "unused", "--asn", "64512"])
        ctx = daemon.ProbeContext(CFG, args)

        def bench(url, _body, _n):
            return {"ok": False, "error": f"curl: (6) failed {url}", "polluted": True} if "paid" in url else {
                "ok": True, "raw_samples_ms": [41.0, 42.0, 42.0, 55.0], "attempted_count": 5, "success_count": 5,
                "warmup_ok": True, "reused_count": 4, "transport": "http_pool", "http_codes": {"200": 5}}

        def rpc(url, method, params):
            if method == "eth_getLogs":
                f = params[0]
                span = int(f["toBlock"], 16) - int(f["fromBlock"], 16) + 1
                return True, [{}] * ctx.getlogs_expected_counts.get(span, 0), None, 30.0
            if method == ctx.archive_probe["method"] and ctx.archive_probe.get("expected") is not None:
                return True, ctx.archive_probe["expected"], None, 12.0
            return (True, "0x10", None, 12.0) if method == "eth_blockNumber" else (True, "0x0", None, 30.0)

        race = lambda provs, _s: {"blocks": [{"block": 16, "rankings": [
            {"provider": provs[0][0], "delta_ms": 0.0}, {"provider": provs[1][0], "delta_ms": 8.0}]}]}
        with mock.patch.dict(os.environ, {env_var: paid_url}):
            recs = daemon.run_round(ctx, ["public", "paid"], 0, 15, freshness_secs=1.0, bench_fn=bench,
                                    race_fn=race, rpc_fn=rpc, ntp_fn=lambda: 0.4, ts=self_ts())
        text = json.dumps(recs)
        self.assertNotIn(FAKE_PATH_SECRET, text)
        self.assertNotIn("paid.invalid", text)
        hb = recs[0]
        self.assertEqual((hb["kind"], hb["city"], hb["ntp_offset_ms"], hb["asn"]), ("heartbeat", "Seoul", 0.4, 64512))
        paid = [r for r in recs if r.get("tier") == "paid" and r["kind"] == "latency"]
        self.assertTrue(paid and all(not r["ok"] for r in paid))
        public = [r for r in recs if r.get("tier") == "public" and r["kind"] == "latency"]
        self.assertTrue(public and all(r["p50_ms"] == 42.0 for r in public))
        for rec in public:  # one batch never carries a tail quantile (its max is not a P99)
            self.assertEqual((rec["p95_ms"], rec["p99_ms"], rec["samples"]), (None, None, 4))
            self.assertEqual((rec["raw_samples_ms"], rec["attempted_count"], rec["success_count"], rec["warmup_ok"],
                              rec["reused_count"], rec["transport"]), ([41.0, 42.0, 42.0, 55.0], 5, 5, True, 4, "http_pool"))
        self.assertIn("base", {r["chain"] for r in public})
        kinds = {(r.get("tier"), r["kind"]) for r in recs}
        self.assertTrue({("public", "workload"), ("public", "freshness"), ("paid", "workload")} <= kinds)
        wl = next(r for r in recs if r["kind"] == "workload" and r["workload"] == "getlogs_1000")
        self.assertEqual(wl["est_1m_backfill_secs"], 30.0)
        self.assertEqual(len({r["record_id"] for r in recs}), len(recs))
        no_wl = daemon.run_round(ctx, ["public"], 1, 15, bench_fn=bench, rpc_fn=rpc, ntp_fn=lambda: None)
        self.assertFalse(any(r["kind"] == "workload" for r in no_wl))

    def test_daemon_records_roundtrip_through_store(self) -> None:
        args = daemon.build_parser().parse_args(["--region-id", "eu-fra", "--sink-dir", "unused"])
        ctx = daemon.ProbeContext(CFG, args)
        bench = lambda _u, _b, _n: _batch(9.0, 3)
        recs = daemon.run_round(ctx, ["public"], 1, 15, bench_fn=bench, ntp_fn=lambda: None, ts=self_ts())
        with tempfile.TemporaryDirectory() as td:
            path = daemon.write_jsonl_atomic(pathlib.Path(td) / "r.jsonl", recs)
            conn = store.connect(pathlib.Path(td) / "db.sqlite")
            try:
                stats = store.ingest_jsonl_file(conn, path)
                self.assertEqual((stats["inserted"], stats["skipped"]), (len(recs), 0))
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            finally:
                conn.close()


def _dirty_extra() -> dict:
    return {"error": f"jsonrpc_error:-32005 at /v2/{FAKE_PATH_SECRET} key {FAKE_KEY}",
            "endpoint": f"https://paid.invalid/rpc?api_key={FAKE_KEY}", "note": "Bearer " + FAKE_BEARER}


class TestIngestFastPath(unittest.TestCase):
    N_ROWS = 5000

    def test_bulk_ingest_5k_throughput(self) -> None:
        now = (int(time.time()) // 86400) * 86400 + 43200.0
        lines, n_dirty = [], 0
        for i in range(self.N_ROWS):
            region, tier, prov = REGIONS[i % len(REGIONS)], ("public", "paid")[i % 2], PROVIDERS[i % len(PROVIDERS)]
            ts = now - 3600 + i * 0.5
            if i % 50 == 0:  # 2% carry secret shapes: these must take the full redaction path
                n_dirty += 1
                rec = _rec("latency", ts, region, tier, provider=prov, chain="eth", method="eth_call", ok=False,
                           p50_ms=None, samples=i, **_dirty_extra())
            elif i % 10 == 1:
                rec = _rec("workload", ts, region, tier, provider=prov, chain="eth", workload="getlogs_1000", ok=True,
                           latency_ms=300.0 + i % 7, block_span=1000, est_1m_backfill_secs=300.0, seq=i)
            elif i % 10 == 3:
                rec = _rec("heartbeat", ts, region, tier, ntp_offset_ms=0.1, daemon_version="test", seq=i)
            else:
                rec = _rec("latency", ts, region, tier, provider=prov, chain="eth", method="eth_blockNumber", ok=True,
                           p50_ms=100.0 + i % 13, p95_ms=115.0, p99_ms=120.0, samples=5, seq=i)
            lines.append(json.dumps(rec, sort_keys=True) + "\n")
        with tempfile.TemporaryDirectory() as td:
            ingest = pathlib.Path(td) / "ingest"
            ingest.mkdir()
            (ingest / "bulk.jsonl").write_text("".join(lines), encoding="utf-8")  # raw, NOT pre-redacted
            with contextlib.closing(store.connect(pathlib.Path(td) / "db.sqlite")) as conn:
                spy = mock.patch.object(store, "_redact_obj", wraps=store._redact_obj)
                with spy as redact:
                    t0 = time.perf_counter()
                    first = agg.ingest_dir(conn, ingest, now=now, env="rpcvitals-prod", min_ts=now - 86400)
                    elapsed = time.perf_counter() - t0
                print(f"\n[bench] first full ingest: {self.N_ROWS} rows in {elapsed * 1000:.1f} ms "
                      f"({self.N_ROWS / elapsed:,.0f} rows/s); full-redaction path {redact.call_count}x")
                self.assertEqual((first["inserted"], first["skipped"]), (self.N_ROWS, 0))
                self.assertGreaterEqual(redact.call_count, n_dirty)  # every secret-bearing record fully redacted
                self.assertLess(redact.call_count, self.N_ROWS // 2)  # clean records take the fast path
                t1 = time.perf_counter()
                second = agg.ingest_dir(conn, ingest, now=now, env="rpcvitals-prod", min_ts=now - 86400)
                elapsed2 = time.perf_counter() - t1
                print(f"[bench] unchanged incremental re-scan: {elapsed2 * 1000:.2f} ms")
                self.assertEqual((second["files"], second["files_unchanged"], second.get("inserted", 0), second.get("duplicate", 0)), (0, 1, 0, 0))
                for table in store.RAW_TABLES:
                    for (raw,) in conn.execute(f"SELECT raw FROM {table}"):
                        self.assertFalse(any(s in raw for s in SECRETS), raw)

    def test_fast_path_is_byte_identical_to_full_redaction(self) -> None:
        now = time.time()
        recs = [_rec("latency", now - 10, REGIONS[0], "public", provider=PA, chain="eth", method="eth_blockNumber",
                     ok=True, p50_ms=12.5, samples=3),
                _rec("latency", now - 9, REGIONS[1], "paid", provider=PB, chain="eth", method="eth_call", ok=False,
                     **_dirty_extra()),
                {k: v for k, v in _rec("heartbeat", now - 8, REGIONS[2], "public", ntp_offset_ms=0.2).items() if k != "record_id"},
                _rec("workload", now - 7, REGIONS[3], "public", provider=PA, workload="deep_archive", ok=True,
                     latency_ms=1e400)]
        out = []
        for parsed in (False, True):
            with contextlib.closing(store.connect(":memory:")) as conn:
                verdicts = [store.ingest_record(conn, json.loads(json.dumps(r)), now=now, parsed_json=parsed)
                            for r in recs]
                rows = sorted(raw for t in store.RAW_TABLES for (raw,) in conn.execute(f"SELECT raw FROM {t}"))
                out.append((verdicts, rows))
        self.assertEqual(out[0], out[1])
        self.assertEqual(out[1][0], ["inserted", "inserted", "inserted", "skipped:non_finite"])
        self.assertFalse(any(s in raw for raw in out[1][1] for s in SECRETS))


class TestFastSecretHint(unittest.TestCase):
    HINT = daemon._FAST_SECRET_HINT_RE

    @staticmethod
    def _full_chain(text: str) -> str:
        """Both redactors without the pre-scan short-circuit."""
        text = ext_sanitizer.sanitize_text(text).replace(ext_sanitizer.REDACTED, daemon.REDACTED)
        for pat, repl in daemon._SECRET_PATTERNS:
            text = pat.sub(repl, text)
        return text

    def test_plain_labels_return_same_object(self) -> None:
        for label in ("Frankfurt", "eth_blockNumber", "public", "Sao Paulo", "getlogs_1000", "rpcvitals-prod"):
            self.assertIs(daemon._redact_str(label), label)

    def test_every_secret_shape_hits_the_hint_and_is_redacted(self) -> None:
        hexs, uuid = "ab" * 16, "12345678-1234-1234-1234-123456789abc"
        shapes = [f"https://x.invalid/v3/{FAKE_PATH_SECRET}", f"/v2/{FAKE_PATH_SECRET}", "/rpc/" + "a1" * 10,
                  f"/{hexs}", f"/{uuid}", "x-amz-credential=" + "AK" + "IA0123", "x-goog-signature=" + "deadbeef",
                  "dkey=" + "v4lue", "client_secret=" + "v4lue", "sig=" + "v4lue", FAKE_KEY, "Bearer " + FAKE_BEARER,
                  "gho_" + "a1" * 12, "ghs_" + "a1" * 12, "ghp_" + "a1" * 12, "sk-" + "a1" * 12,
                  "Authorization: Basic " + "zz9", "X-Api-Key: " + "v4lue", "https://u:" + "pw" + "@h.invalid/x",
                  "dev" + "@" + "corp.test.io", "marker " + ext_sanitizer.REDACTED]
        for text in shapes:
            self.assertTrue(self.HINT.search(text), text)
            self.assertNotEqual(daemon._redact_str(ext_sanitizer.sanitize_text(text)), text, text)
        keys = set(ext_sanitizer.SENSITIVE_KEY_NAMES) | {"private_key", "x_api_key", "db_password", "apikey"}
        for key in keys:
            self.assertTrue(self.HINT.search(json.dumps({key: "v"})), key)
            self.assertNotEqual(daemon._redact_obj({key: "v"}), {key: "v"}, key)

    def test_fuzz_hint_miss_implies_redactors_are_identity(self) -> None:
        rng = random.Random(20261218)
        atoms = ["a", "B", "k", "_", "-", "/", ":", "=", ".", " ", "@", "0", "f", "9", "v2", "v3", "sk", "gh", "o",
                 "rpc", "ey", "to", "ken", "x-", "bear", "er", "<", ">", "REDACTED", "?", "&", "#", "deadbeef"]
        misses = 0
        for _ in range(6000):
            text = "".join(rng.choice(atoms) for _ in range(rng.randint(1, 40)))
            if self.HINT.search(text):
                continue
            misses += 1
            self.assertEqual(self._full_chain(text), text, text)
            self.assertEqual(daemon._redact_obj({text: text}), {text: text}, text)
        self.assertGreater(misses, 500)


class _RpcHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # Keep-Alive
    connections = 0
    drop_after_next = False

    def setup(self) -> None:
        type(self).connections += 1
        super().setup()

    def log_message(self, *_args) -> None:  # keep test output clean
        return

    def do_POST(self) -> None:  # noqa: N802
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        code = 429 if self.path == "/limited" else 200
        body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": "0x10"}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        if type(self).drop_after_next:  # silently close an idle keep-alive socket (no Connection: close)
            type(self).drop_after_next = False
            self.close_connection = True
            if type(self).closed_event is not None:
                type(self).closed_event.set()


class TestRpcKeepAlive(unittest.TestCase):
    def setUp(self) -> None:
        _RpcHandler.connections, _RpcHandler.drop_after_next = 0, False
        _RpcHandler.closed_event = threading.Event()
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RpcHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/"

    def tearDown(self) -> None:
        daemon.http_pool.close_all()
        self.server.shutdown()
        self.server.server_close()

    def test_connection_reused_and_stale_socket_retried_once(self) -> None:
        for _ in range(3):
            self.assertEqual(daemon._rpc_post(self.url, "eth_blockNumber", [])[:3], (True, "0x10", None))
        self.assertEqual(_RpcHandler.connections, 1)
        _RpcHandler.drop_after_next = True
        self.assertTrue(daemon._rpc_post(self.url, "eth_blockNumber", [])[0])
        self.assertTrue(_RpcHandler.closed_event.wait(2.0))
        self.assertEqual(daemon._rpc_post(self.url, "eth_blockNumber", [])[:3], (True, "0x10", None))
        self.assertEqual(_RpcHandler.connections, 2)
        self.assertEqual(daemon._rpc_post(self.url + "limited", "eth_blockNumber", [])[:3], (False, None, "http_429"))
        self.assertEqual(daemon._rpc_post("http://paid.invalid/x", "eth_blockNumber", [])[2],
                         "plaintext_endpoint_forbidden")

    def test_streaming_64k_rejects_oversized_response_and_drops_socket(self) -> None:
        orig_limit = daemon.MAX_RPC_RESP_BYTES
        try:
            # Server returns a body > 128 KiB (> two 64 KiB chunks) while cap is 96 KiB.
            daemon.MAX_RPC_RESP_BYTES = 96 * 1024
            big_body = b'{"jsonrpc":"2.0","id":1,"result":"0x' + (b"a" * (140 * 1024)) + b'"}'

            class _BigHandler(http.server.BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                def log_message(self, *_a):
                    return
                def do_POST(self):
                    self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(big_body)))
                    self.end_headers()
                    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                        self.wfile.write(big_body)

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _BigHandler)
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                url = f"http://127.0.0.1:{srv.server_address[1]}/"
                daemon.http_pool.close_all()
                ok, res, err, _rtt = daemon._rpc_post(url, "eth_getLogs", [])
                self.assertFalse(ok)
                self.assertIsNone(res)
                self.assertEqual(err, "response_too_large")
                self.assertEqual(daemon.http_pool.get_default_pool().idle_count(), 0)
            finally:
                srv.shutdown()
                srv.server_close()
                t.join(timeout=2.0)
        finally:
            daemon.MAX_RPC_RESP_BYTES = orig_limit


class TestDaemonConcurrency(unittest.TestCase):
    def test_round_runs_tier_probes_concurrently_in_stable_order(self) -> None:
        args = daemon.build_parser().parse_args(["--region-id", "eu-fra", "--sink-dir", "unused"])
        ctx = daemon.ProbeContext(CFG, args)
        overlap_gate = threading.Event()
        lock = threading.Lock()
        active = 0
        max_active = 0

        def _track_overlap() -> None:
            nonlocal active, max_active
            with lock:
                active += 1
                if active > max_active:
                    max_active = active
                if active >= 2:
                    overlap_gate.set()
            overlap_gate.wait(2.0)
            with lock:
                active -= 1

        def bench(_u, _b, _n):
            _track_overlap()
            return _batch(9.0, 3)

        def rpc(_url, method, _params):
            return (True, "0x10", None, 5.0) if method == "eth_blockNumber" else (True, "0x0", None, 7.0)

        def race(provs, _secs):
            _track_overlap()
            return {"blocks": [{"block": 16, "rankings": [{"provider": p, "delta_ms": 0.0} for p, _ in provs]}]}

        recs = daemon.run_round(ctx, ["public"], 0, 15, freshness_secs=1.0, bench_fn=bench, race_fn=race, rpc_fn=rpc,
                                ntp_fn=lambda: None, ts=self_ts())
        self.assertGreaterEqual(max_active, 2, "probes must execute concurrently rather than sequentially")
        order = [(r["kind"], r.get("chain")) for r in recs[1:]]
        self.assertEqual(order, sorted(order, key=[("latency", "eth"), ("latency", "base"), ("freshness", "eth"),
                                                   ("workload", "eth")].index))
        eth = [name for name, _url in daemon.lib.get_providers_for_chain(CFG, "eth", "public")]
        wl = [r["provider"] for r in recs if r["kind"] == "workload"]
        self.assertEqual(wl, [p for p in eth for _ in range(2)])

    def test_deployed_database_never_reopens_a_tierless_one(self) -> None:
        """An older file has no tier on its heartbeats and is refused as a whole, so the host must start from a versioned one."""
        script = (REPO_ROOT / "deploy" / "scripts" / "bootstrap-aggregator.sh").read_text(encoding="utf-8")
        self.assertEqual(re.findall(r'^DB_PATH="\$VITALS_STATE/rpcvitals-(v\d+)\.sqlite3"$', script, re.M), ["v3"])
        with tempfile.TemporaryDirectory() as td:
            old = pathlib.Path(td) / "rpcvitals.sqlite3"
            with contextlib.closing(sqlite3.connect(old)) as conn:
                conn.execute("CREATE TABLE probe_heartbeats (record_id TEXT PRIMARY KEY, ts_epoch REAL, region_id TEXT)")
            with self.assertRaisesRegex(sqlite3.OperationalError, "tier"):
                store.connect(old)
            store.connect(old.with_name("rpcvitals-v3.sqlite3")).close()

    def test_disk_critical_fails_closed_without_ok(self) -> None:
        import argparse, shutil
        with tempfile.TemporaryDirectory() as td:
            root = pathlib.Path(td)
            (root / "ingest").mkdir()
            ns = argparse.Namespace(
                db=str(root / "rv.sqlite3"), ingest_dir=str(root / "ingest"),
                config=str(REPO_ROOT / "config" / "providers.example.json"), out_dir=str(root / "out"),
                window_hours=24.0, build_out=None, env="rpcvitals-prod",
                retention_days=30, warn_pct=80.0, stop_pct=95.0, stale_secs=300.0,
            )
            full_disk = lambda _p: shutil._ntuple_diskusage(10**10, int(9.6 * 10**9), int(0.4 * 10**9))
            res = agg.run(ns, now=self_ts(), disk_usage_fn=full_disk)
            self.assertFalse(res["ok"])
            self.assertEqual(res["ingest"], {"skipped": "disk_critical"})
            self.assertIn("ingest_skipped:disk_critical", res.get("errors") or [])

    def test_wave2_getlogs_rejects_malformed_and_store_rejects_negative_freshness(self) -> None:
        args = daemon.build_parser().parse_args(["--region-id", "eu-fra", "--sink-dir", "unused"])
        ctx = daemon.ProbeContext(CFG, args)
        for bad_res in ([], {}, False, [{}]):
            def bad_rpc(_u, method, _p, _val=bad_res):
                if method == "eth_getLogs":
                    return True, _val, None, 15.0
                return True, ctx.archive_probe["expected"], None, 10.0
            recs = daemon.probe_workload(ctx, "public", [("Alpha", "https://alpha.example/")], self_ts(), bad_rpc)
            gl = next(r for r in recs if r["workload"] == "getlogs_1000")
            self.assertFalse(gl["ok"], f"must reject malformed getLogs result {bad_res!r}")
            self.assertIsNone(gl["block_span"])

        with tempfile.TemporaryDirectory() as td:
            conn = store.connect(pathlib.Path(td) / "neg.sqlite3")
            try:
                verdict = store.ingest_record(conn, {
                    "kind": "freshness", "ts_epoch": self_ts(), "env": "rpcvitals-prod",
                    "region_id": "eu-fra", "tier": "public", "chain": "eth", "block": 999,
                    "leader": "A", "deltas_ms": {"A": -200.0, "B": 10.0},
                }, env="rpcvitals-prod")
                self.assertEqual(verdict, "skipped:invalid_freshness")
            finally:
                conn.close()

    def test_wave2_request_p95_method_reliability_and_multi_region_freshness(self) -> None:
        # The per-batch p50/p95/p99 columns are decoys: only the pooled request samples may produce a quantile.
        fra, syd = [20.0] * 18 + [45.0] * 2, [360.0] * 19 + [900.0]
        rows = [
            {"provider": PA, "chain": "eth", "ok": 1, "p50_ms": 1.0, "p95_ms": 2.0, "p99_ms": 3.0,
             "error": None, "city": "Frankfurt", "continent": "EU", "method": "eth_blockNumber",
             "region_id": "eu-fra", "attempted_count": 21, "success_count": 21, "raw_samples_json": json.dumps(fra)},
            {"provider": PA, "chain": "eth", "ok": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None,
             "error": "http_503", "city": "Frankfurt", "continent": "EU", "method": "eth_call",
             "region_id": "eu-fra", "attempted_count": 21, "success_count": 0, "raw_samples_json": "[]"},
            {"provider": PA, "chain": "eth", "ok": 1, "p50_ms": 1.0, "p95_ms": 2.0, "p99_ms": 3.0,
             "error": None, "city": "Sydney", "continent": "OC", "method": "eth_blockNumber",
             "region_id": "oc-syd", "attempted_count": 21, "success_count": 21, "raw_samples_json": json.dumps(syd)},
        ]
        lat = agg.aggregate_latency(rows, ["Frankfurt", "Sydney"], [PA])
        self.assertEqual(lat["method_reliability"][PA], {"eth_blockNumber": 1.0, "eth_call": 0.0})
        rel = lat["reliability_24h"][PA]
        self.assertEqual((rel["pooled_samples"], rel["p50_ms"], rel["p95_ms"], rel["p99_ms"]), (40, 202.5, 360.0, None))
        self.assertEqual(rel["region_p95_ms"], {"eu-fra": 45.0, "oc-syd": 360.0})
        self.assertAlmostEqual(rel["success_rate"], 42 / 63, places=3)
        self.assertEqual(lat["competitor_8hub_post_p50_ms"], {"Frankfurt": {PA: 20.0}, "Sydney": {PA: 360.0}})

        # Multi-region freshness keeps both EU and NA regions and drops single-provider blocks.
        f_rows = [
            {"continent": "EU", "chain": "eth", "block": 100, "leader": PA,
             "deltas_json": json.dumps({PA: 0.0, PB: 25.0}), "region_id": "eu-fra", "slot_timestamp": 1000},
            {"continent": "NA", "chain": "eth", "block": 101, "leader": PB,
             "deltas_json": json.dumps({PA: 15.0, PB: 0.0}), "region_id": "na-ewr", "slot_timestamp": 1012},
            {"continent": "NA", "chain": "eth", "block": 102, "leader": PA,
             "deltas_json": json.dumps({PA: 0.0}), "region_id": "na-ewr", "slot_timestamp": 1024},
        ]
        fr = agg.aggregate_freshness(f_rows)["eth_mainnet_samples"]
        self.assertEqual([(s["block"], s["region_id"]) for s in fr], [(100, "eu-fra"), (101, "na-ewr")])


def self_ts() -> float:
    return round(time.time(), 3)


if __name__ == "__main__":
    unittest.main()
