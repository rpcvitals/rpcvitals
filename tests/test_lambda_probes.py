#!/usr/bin/env python3
"""Offline unit tests for AWS Lambda probe handler, TLS 1.3 orchestrator, and honest hub-count labels."""

from __future__ import annotations

import http.client
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
for sub in ("collector", "site"):
    p = str(REPO_ROOT / sub)
    if p not in sys.path:
        sys.path.insert(0, p)

import invoke_lambda_probes as invoker  # noqa: E402
import lambda_probe as lp  # noqa: E402
import leaderboard  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402


class TestLambdaProbeAndHonestLabels(unittest.TestCase):
    def test_lambda_handler_enforces_constant_time_bearer_auth(self) -> None:
        tok = "-".join(("test", "probe", "auth", "0001"))
        with mock.patch.dict(os.environ, {"RPCVITALS_LAMBDA_TOKEN": tok, "REGION_ID": "eu-fra"}, clear=False):
            r_missing = lp.handler({"headers": {}})
            self.assertEqual(r_missing["statusCode"], 403)
            r_wrong = lp.handler({"headers": {"Authorization": "Bearer " + "bad"}})
            self.assertEqual(r_wrong["statusCode"], 403)

            def fake_bench(_u: str, _b: str, count: int) -> dict:
                return {"ok": True, "raw_samples_ms": [18.5] * count, "attempted_count": 1 + count, "success_count": 1 + count,
                        "warmup_ok": True, "reused_count": count, "transport": "http_pool", "http_codes": {"200": 1 + count}}

            r_ok = lp.handler(
                {"headers": {"authorization": "Bearer " + tok}},
                bench_fn=fake_bench,
            )
            self.assertEqual(r_ok["statusCode"], 200)
            body = json.loads(r_ok["body"])
            self.assertTrue(body["ok"])
            self.assertEqual(body["region_id"], "eu-fra")
            kinds = {rec["kind"] for rec in body["records"]}
            self.assertTrue({"heartbeat", "latency"} <= kinds)
            hb = next(rec for rec in body["records"] if rec["kind"] == "heartbeat")
            self.assertIsNone(hb["ntp_offset_ms"])
            self.assertNotIn(tok, r_ok["body"])

    def test_invoker_runs_the_whole_configured_fleet_in_one_wave(self) -> None:
        rids = [r["id"] for r in leaderboard.load_config()["probe_regions"] if r["cloud_hint"] == "third-party-cloud"]
        self.assertEqual(len(rids), 17)
        barrier = threading.Barrier(len(rids))  # breaks unless every region is in flight at the same time

        def meet(rid: str, _url: str, _tok: str, _to: float):
            barrier.wait(timeout=10)
            return rid, [{"kind": "heartbeat", "region_id": rid, "ts_utc": "2026-12-30T00:00:00Z"}], None

        with tempfile.TemporaryDirectory() as td:
            got = invoker.run_all({rid: f"https://{rid}.example/" for rid in rids}, "tok", pathlib.Path(td), invoker=meet)
            self.assertEqual(got, (len(rids), 0))
            self.assertEqual(len(list(pathlib.Path(td).glob("*.jsonl"))), len(rids))

    def test_invoker_isolates_incomplete_read_and_all_failed_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sink = pathlib.Path(td)
            urls = {f"r{i}": f"https://r{i}.example/" for i in range(8)}

            def flaky_invoke(rid: str, _url: str, _tok: str, _to: float):
                if rid == "r0":
                    raise http.client.IncompleteRead(b"partial")
                return rid, [{"kind": "heartbeat", "region_id": rid, "ts_utc": "2026-12-27T22:00:00Z"}], None

            ok_n, fail_n = invoker.run_all(urls, "tok", sink, invoker=flaky_invoke)
            self.assertEqual((ok_n, fail_n), (7, 1))
            self.assertEqual(len(list(sink.glob("*.jsonl"))), 7)

            with mock.patch.dict(os.environ, {
                "RPCVITALS_LAMBDA_URLS": json.dumps({"r0": "https://r0.example/"}),
                "RPCVITALS_LAMBDA_TOKEN": "tok",
            }, clear=False), mock.patch.object(invoker, "invoke_one", return_value=("r0", None, "TimeoutError")):
                self.assertEqual(invoker.main(["--sink-dir", td]), 2)
                self.assertEqual(invoker.main(["--sink-dir", td, "--allow-all-failed"]), 0)

    def test_invoker_rejects_oversized_response(self) -> None:
        class _BigResp:
            def __enter__(self):
                return self
            def __exit__(self, *_a):
                return False
            def read(self, n: int = -1) -> bytes:
                return b"x" * (n if n > 0 else 1024)

        with mock.patch.object(invoker.urllib.request, "urlopen", return_value=_BigResp()), \
             mock.patch.object(invoker, "MAX_RESPONSE_BYTES", 64):
            rid, recs, err = invoker.invoke_one("eu-fra", "https://lambda.example/", "tok")
        self.assertEqual((rid, recs, err), ("eu-fra", None, "response_too_large"))

    def test_lambda_stdlib_bench_partial_failure_is_not_ok(self) -> None:
        seq = iter([
            (True, "0x1", None, 12.0),   # warmup
            (True, "0x1", None, 20.0),   # warm 1
            (False, None, "http_503", 5.0),
            (False, None, "http_503", 5.0),
        ])
        with mock.patch.object(lp.daemon, "BENCH_PACE_SECS", 0):
            res = lp._stdlib_bench("https://rpc.example/", '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}',
                                   3, rpc_fn=lambda *_a: next(seq))
        self.assertFalse(res["ok"])
        self.assertTrue(res["polluted"])
        self.assertEqual((res["attempted_count"], res["success_count"], res["failure_count"]), (4, 2, 2))
        self.assertEqual(res["raw_samples_ms"], [20.0], "the valid measured request of a partly failed batch is kept")
        self.assertEqual(res["transport"], "http_pool")

    def test_wave2_leaderboard_request_p95_single_race_and_no_call_price_backfill_sub(self) -> None:
        cfg = leaderboard.load_config()
        snap = {
            "kind": "aggregate_snapshot", "tier": "public", "timestamp_utc": "2026-12-27T22:00:00Z",
            "competitor_8hub_post_p50_ms": {
                "Frankfurt": {"BlockVectra": 20.0, "PublicNode": 18.0},
                "Sydney": {"BlockVectra": 360.0, "PublicNode": 180.0},
            },
            "reliability_24h": {
                "BlockVectra": {"samples": 10, "success_rate": 1.0, "error_rate": 0.0, "p50_ms": 25.0,
                                "p95_ms": 45.0, "region_p95_ms": {"eu-fra": 30.0}, "tail_source": "exact_pooled_samples"},
                "PublicNode": {"samples": 10, "success_rate": 1.0, "error_rate": 0.0, "p50_ms": 20.0,
                               "p95_ms": 40.0, "region_p95_ms": {"eu-fra": 28.0}, "tail_source": "exact_pooled_samples"},
            },
            "method_reliability": {"BlockVectra": {"eth_blockNumber": 1.0, "eth_call": 0.0}},
            "freshness_race_eu": {"eth_mainnet_samples": [
                {"block": 100, "region_id": "eu-fra", "deltas_ms": {"BlockVectra": 10.0, "PublicNode": 0.0}},
                # Single-provider block for dRPC must never grant freshness score/coverage.
                {"block": 101, "region_id": "eu-fra", "deltas_ms": {"dRPC": 0.0}},
            ]},
        }
        lb = leaderboard.compute_leaderboard(snap, cfg=cfg)
        by_p = {r["provider"]: r for r in lb["providers"]}
        # BlockVectra total_data_freshness_ms = 10.0 + same-region request P95 (30.0) = 40.0, NOT 10 + 360 (Sydney P50).
        self.assertEqual(by_p["BlockVectra"]["request_p95_ms"], 45.0)
        self.assertEqual(by_p["BlockVectra"]["cross_hub_p50_p95_ms"], 360.0)
        self.assertEqual(by_p["BlockVectra"]["total_data_freshness_ms"], 40.0)
        # Missing backfill cost must NOT fall back to usd_per_1m_getlogs ($3.00).
        self.assertIsNone(by_p["BlockVectra"]["backfill_1m_usd"])
        # Single-provider freshness block for dRPC must not produce a freshness score.
        self.assertIsNone(by_p["dRPC"]["scores"]["freshness"])

    def test_invoker_skips_when_unconfigured_and_isolates_region_failures(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sink = pathlib.Path(td)
            ok, fail = invoker.run_all({}, "tok", sink)
            self.assertEqual((ok, fail), (0, 0))

            def fake_invoke(rid: str, _url: str, _tok: str, _to: float):
                if rid == "sa-gru":
                    return rid, None, "http_504"
                return rid, [{"kind": "heartbeat", "region_id": rid, "ts_utc": "2026-12-19T17:00:00Z"}], None

            ok2, fail2 = invoker.run_all(
                {"eu-fra": "https://a.example/", "sa-gru": "https://b.example/"},
                "tok", sink, invoker=fake_invoke,
            )
            self.assertEqual((ok2, fail2), (1, 1))
            files = list(sink.glob("*.jsonl"))
            self.assertEqual(len(files), 1)
            self.assertIn("eu-fra", files[0].name)

    def test_honest_hub_count_headers_for_1_4_and_all_hubs(self) -> None:
        cfg = leaderboard.load_config()
        cities = [r["city"] for r in cfg["probe_regions"]]
        n = len(cities)
        base_doc = json.loads((REPO_ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json").read_text(encoding="utf-8"))
        full_lb = leaderboard.compute_leaderboard(dict(base_doc, competitor_8hub_post_p50_ms={
            c: {"dRPC": 20.0 + i, "PublicNode": 35.0 + i} for i, c in enumerate(cities)}), cfg=cfg)
        full_html = rh.render_index_html(full_lb)
        self.assertIn(f"{n}-Hub Avg / P50", full_html)
        self.assertNotIn(f"/{n}-Hub", full_html, "a fully measured fleet carries no m/n fraction")
        self.assertIn(f"{n}-Hub Avg | {n}-Hub P50", ai.render_leaderboard_md(full_lb))

        # 1 measured hub -> honest 1/n-Hub (N. Virginia) P50, no fake "n-Hub" and no duplicated "19.7 / 19.7 ms"
        one_hub_doc = dict(base_doc, kind="aggregate_snapshot", collection_mode="probe_fleet_aggregate",
                           competitor_8hub_post_p50_ms={"N. Virginia": {"dRPC": 19.7, "PublicNode": 39.5}})
        one_hub_doc["probes_status"] = [
            {"city": "N. Virginia", "status": "online"},
            *[{"city": c, "status": "stale"} for c in cities if c != "N. Virginia"],
        ]
        one_lb = leaderboard.compute_leaderboard(one_hub_doc, cfg=cfg)
        one_html = rh.render_index_html(one_lb)
        self.assertIn(f"1/{n}-Hub (N. Virginia) P50", one_html)
        self.assertIn("SINGLE-HUB", one_html)
        self.assertNotIn("19.7 / 19.7 ms", one_html)
        self.assertIn(f"1/{n}-Hub Avg | 1/{n}-Hub P50", ai.render_leaderboard_md(one_lb))

        # 4 measured hubs -> honest 4/n-Hub Avg / P50
        four_hub_doc = dict(one_hub_doc, competitor_8hub_post_p50_ms={
            c: {"dRPC": 20.0 + i, "PublicNode": 35.0 + i} for i, c in enumerate(("Frankfurt", "N. Virginia", "Singapore", "Tokyo"))
        })
        four_lb = leaderboard.compute_leaderboard(four_hub_doc, cfg=cfg)
        self.assertIn(f"4/{n}-Hub Avg / P50", rh.render_index_html(four_lb))
        self.assertIn(f"4/{n}-Hub Avg | 4/{n}-Hub P50", ai.render_leaderboard_md(four_lb))

        # 0 measured hubs -> never mislabel as "n-Hub Avg / P50"
        zero_hub_doc = dict(one_hub_doc, competitor_8hub_post_p50_ms={})
        zero_lb = leaderboard.compute_leaderboard(zero_hub_doc, cfg=cfg)
        zero_html = rh.render_index_html(zero_lb)
        self.assertNotIn(f"{n}-Hub Avg / P50", zero_html)
        self.assertIn("Latency P50", zero_html)
        self.assertNotIn(f"{n}-Hub Avg | {n}-Hub P50", ai.render_leaderboard_md(zero_lb))

    def test_lambda_zip_bundle_imports_cleanly_in_isolated_env(self) -> None:
        packager = REPO_ROOT / "scripts" / "package_lambda.py"
        self.assertTrue(packager.is_file(), "scripts/package_lambda.py must exist in both private and public repos")

        with tempfile.TemporaryDirectory() as td:
            td_path = pathlib.Path(td)
            zip_path = td_path / "rpcvitals-lambda.zip"
            isolated_dir = td_path / "isolated"
            isolated_dir.mkdir()

            pack_proc = subprocess.run(
                [sys.executable, str(packager), str(REPO_ROOT), str(zip_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(pack_proc.returncode, 0, msg=f"pack failed: {pack_proc.stderr}")
            self.assertTrue(zip_path.is_file())

            with zipfile.ZipFile(zip_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("collector/http_pool.py", names)
                self.assertIn("collector/workload_probe.py", names)
                zf.extractall(isolated_dir)

            env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(isolated_dir),
            }
            import_proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    (
                        "import lambda_probe, probe_daemon, probe_lib, http_pool, freshness_engine, sanitizer, workload_probe; "
                        "assert lambda_probe.handler({'headers': {}})['statusCode'] == 403"
                    ),
                ],
                cwd=str(isolated_dir),
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                import_proc.returncode,
                0,
                msg=f"isolated import failed:\nstdout={import_proc.stdout}\nstderr={import_proc.stderr}",
            )
            self.assertNotIn("ModuleNotFoundError", import_proc.stderr)

    def test_lambda_zip_isolated_e2e_concurrent_real_handler(self) -> None:
        packager = REPO_ROOT / "scripts" / "package_lambda.py"
        self.assertTrue(packager.is_file(), "scripts/package_lambda.py must exist in both private and public repos")

        req_count = 0
        req_lock = threading.Lock()

        class _LocalRpcHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_POST(self):
                nonlocal req_count
                length = int(self.headers.get("Content-Length") or 0)
                req = json.loads(self.rfile.read(length) or b"{}")
                method = req.get("method")
                with req_lock:
                    req_count += 1
                if method == "eth_getLogs":
                    result = []
                elif method == "eth_blockNumber":
                    result = "0x123456"
                else:
                    result = "0x01"
                body = json.dumps({"jsonrpc": "2.0", "id": req.get("id", 1), "result": result}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                self.wfile.write(body)

        class _LocalRpcServer(ThreadingHTTPServer):
            daemon_threads = True
            block_on_close = False

            def handle_error(self, request, client_address):
                pass

        server = _LocalRpcServer(("127.0.0.1", 0), _LocalRpcHandler)
        srv_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        srv_thread.start()
        try:
            rpc_url = f"http://127.0.0.1:{server.server_address[1]}/rpc"
            with tempfile.TemporaryDirectory() as td:
                td_path = pathlib.Path(td)
                zip_path = td_path / "rpcvitals-lambda.zip"
                isolated_dir = td_path / "isolated"
                isolated_dir.mkdir()

                pack_proc = subprocess.run(
                    [sys.executable, str(packager), str(REPO_ROOT), str(zip_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(pack_proc.returncode, 0, msg=f"pack failed: {pack_proc.stderr}")

                with zipfile.ZipFile(zip_path, "r") as zf:
                    zf.extractall(isolated_dir)

                # Point the unpacked Lambda config exclusively at our real local JSON-RPC server.
                local_cfg = {
                    "probe_regions": [
                        {"id": "eu-fra", "city": "Frankfurt", "country": "DE", "continent": "EU"},
                    ],
                    "default_post_methods": [
                        {
                            "name": "eth_blockNumber",
                            "body": '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}',
                        }
                    ],
                    "providers": [
                        {
                            "name": "LocalA",
                            "slug": "local-a",
                            "public_eth_url": rpc_url,
                        },
                        {
                            "name": "LocalB",
                            "slug": "local-b",
                            "public_eth_url": rpc_url,
                        },
                    ],
                }
                (isolated_dir / "config" / "providers.example.json").write_text(
                    json.dumps(local_cfg), encoding="utf-8"
                )
                local_workloads = {
                    "deep_archive_probes": {
                        "eth": [
                            {
                                "depth": "1m",
                                "block_hex": "0xf4240",
                                "method": "eth_getBalance",
                                "params": ["0x00000000219ab540356cbb839cbe05303d7705fa", "{block}"],
                                "expected_result": "0x01",
                            }
                        ]
                    },
                    "getlogs_backfill": {
                        "span_ladder": [1000, 100],
                        "chains": {
                            "eth": {
                                "end_block_hex": "0xf4240",
                                "address": "0x00000000219ab540356cbb839cbe05303d7705fa",
                            }
                        },
                    },
                }
                (isolated_dir / "config" / "workloads.json").write_text(
                    json.dumps(local_workloads), encoding="utf-8"
                )

                tok = "-".join(("iso", "e2e", "token", "0001"))
                runner_code = """
import concurrent.futures
import json
import os
import pathlib
import sys
import threading

isolated = pathlib.Path(sys.argv[1]).resolve()
repo_root = pathlib.Path(sys.argv[2]).resolve()
tok = sys.argv[3]

# Under python3 -I, neither cwd nor PYTHONPATH is on sys.path; add only the unpacked ZIP dir.
assert all(str(repo_root) not in str(pathlib.Path(p).resolve()) for p in sys.path if p), sys.path
sys.path.insert(0, str(isolated))

import lambda_probe
import http_pool
import workload_probe

for mod in (lambda_probe, http_pool, workload_probe):
    mod_path = pathlib.Path(mod.__file__).resolve()
    assert str(mod_path).startswith(str(isolated)), f"{mod.__name__} loaded from outside zip: {mod_path}"

def _fd_count() -> int:
    for p in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(p):
            return len(os.listdir(p))
    return -1

base_threads = threading.active_count()
base_fds = _fd_count()

def _invoke(_idx: int) -> dict:
    return lambda_probe.handler({"headers": {"Authorization": "Bearer " + tok}})

with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
    results = list(ex.map(_invoke, range(3)))

http_pool.close_all()

assert len(results) == 3
for r in results:
    assert r["statusCode"] == 200, r
    body = json.loads(r["body"])
    assert body["ok"] is True, body
    assert body["region_id"] == "eu-fra", body
    kinds = {rec["kind"] for rec in body["records"]}
    assert {"heartbeat", "latency", "workload"} <= kinds, kinds
    lat_recs = [rec for rec in body["records"] if rec["kind"] == "latency"]
    assert len(lat_recs) >= 2 and all(rec["ok"] and rec["samples"] == 2 for rec in lat_recs), lat_recs
    wl_recs = [rec for rec in body["records"] if rec["kind"] == "workload"]
    assert len(wl_recs) >= 4 and all(rec["ok"] for rec in wl_recs), wl_recs

assert threading.active_count() == base_threads, (
    f"thread leak: before={base_threads}, after={threading.active_count()}"
)
after_fds = _fd_count()
if base_fds >= 0:
    assert after_fds <= base_fds, f"fd leak: before={base_fds}, after={after_fds}"
"""
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "RPCVITALS_LAMBDA_TOKEN": tok,
                    "REGION_ID": "eu-fra",
                    "SAMPLES": "2",
                    "FRESHNESS_SECS": "0",
                    "RUN_WORKLOAD": "1",
                }
                proc = subprocess.run(
                    [sys.executable, "-I", "-c", runner_code, str(isolated_dir), str(REPO_ROOT), tok],
                    cwd=str(isolated_dir),
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode,
                    0,
                    msg=f"isolated -I e2e failed:\nstdout={proc.stdout}\nstderr={proc.stderr}",
                )
                self.assertNotIn("ImportError", proc.stderr)
                self.assertNotIn("ModuleNotFoundError", proc.stderr)
                self.assertGreaterEqual(req_count, 12, "expected real JSON-RPC HTTP traffic from _stdlib_bench + workload")
        finally:
            server.shutdown()
            server.server_close()
            srv_thread.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
