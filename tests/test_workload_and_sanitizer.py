"""Offline tests for Real-Workload probes and the secret/PII sanitizer.

All secret-like samples are built via runtime string concatenation so the NR-06
static scan never sees a literal key, bearer token, or personal email.
"""

from __future__ import annotations

import collections
import concurrent.futures
import json
import pathlib
import ssl
import sys
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "collector"))

import http_pool  # noqa: E402
import sanitizer as san  # noqa: E402
import workload_probe as wp  # noqa: E402

R = san.REDACTED
WORKLOADS = json.loads((REPO_ROOT / "config" / "workloads.json").read_text(encoding="utf-8"))
PRICING = {"usd_per_1m_cu": 0.45, "getlogs_cu_per_call": 75, "archive_cu_multiplier": 1.0, "verified": False}
CHAIN_IDS = {"/eth": "0x1", "/base": "0x2105", "/bsc": "0x1"}  # /bsc deliberately reports the wrong chain
ARCHIVE_BAL, ARCHIVE_CALL = "0x1bc16d674ec80000", "0x" + "0" * 48 + "000036ab7168c880"
MOCK_TIMEOUT_S = 0.05
DROP_METHOD = "test_dropConnection"  # mock replies, then silently closes the keep-alive socket


def honest_probes() -> list[dict[str, Any]]:
    """Config eth probes with expected values matching the mock archive state (non-zero -> verifiable)."""
    return [dict(p, expected_result=ARCHIVE_BAL if p["method"] == "eth_getBalance" else ARCHIVE_CALL)
            for p in WORKLOADS["deep_archive_probes"]["eth"]]


def mock_logs_spec(chain_spec: dict[str, Any], ladder: list[int]) -> dict[str, Any]:
    """Config getLogs spec whose expected_log_counts match the mock chain (``span // 10`` logs per window).

    The config counts are mainnet facts the mock cannot reproduce; count verification stays active.
    """
    return dict(chain_spec, expected_log_counts={str(s): s // 10 for s in ladder})


def _span(params: list[Any]) -> int:
    flt = params[0]
    return int(flt["toBlock"], 16) - int(flt["fromBlock"], 16) + 1


def _err(code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}}


def _ok(result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def node_a(method: str, params: list[Any], path: str) -> tuple[int, dict[str, Any]]:
    """Full archive node; eth_getLogs accepts spans up to 2,000 blocks."""
    if method in ("eth_getBalance", "eth_call"):
        return 200, _ok(ARCHIVE_BAL if method == "eth_getBalance" else ARCHIVE_CALL)
    if method == "eth_getLogs":
        span = _span(params)
        if span > 2000:
            return 200, _err(-32602, "block range too large, max 2000")
        return 200, _ok([{"logIndex": hex(i)} for i in range(span // 10)])
    if method == "eth_chainId":
        return 200, _ok(CHAIN_IDS.get(path, "0x1"))
    if method == "eth_blockNumber":
        return 200, _ok("0x1312d00")
    return 200, _err(-32601, "method not found")


def node_b(method: str, params: list[Any], path: str) -> tuple[int, dict[str, Any]]:
    """Recent-state window node; eth_getLogs only accepts spans <= 100 blocks."""
    if method in ("eth_getBalance", "eth_call"):
        if int(str(params[-1]), 16) < 0x900000:
            return 200, _err(-32011, "state window exceeded")
        return 200, _ok(ARCHIVE_BAL if method == "eth_getBalance" else ARCHIVE_CALL)
    if method == "eth_getLogs":
        span = _span(params)
        if span > 100:
            return 200, _err(-32602, "query exceeds max block range 100")
        return 200, _ok([{"logIndex": hex(i)} for i in range(span // 10)])
    if path == "/arbitrum":
        return 429, _err(-32005, "rate limit reached")
    if method == "eth_chainId":
        return 200, _ok("0x1")
    if method == "eth_blockNumber":
        return 200, _ok("0x1312d00")
    return 200, _err(-32601, "method not found")


def node_slow(method: str, params: list[Any], path: str) -> tuple[int, dict[str, Any]]:
    time.sleep(0.3)
    return 200, _ok("0x0")


def node_lim(method: str, params: list[Any], path: str) -> tuple[int, dict[str, Any]]:
    """``/lim/<n>``: eth_getLogs accepts spans up to ``n`` blocks; everything else answers like node_a."""
    if method == "eth_getLogs":
        span, limit = _span(params), int(path.rsplit("/", 1)[-1])
        if span > limit:
            return 200, _err(-32602, f"block range too large, max {limit}")
        return 200, _ok([{"logIndex": hex(i)} for i in range(span // 10)])
    return node_a(method, params, path)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive, like production RPC endpoints

    def log_message(self, *args: Any) -> None:  # keep test output clean
        return

    def do_POST(self) -> None:  # noqa: N802
        srv: _MockServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        path = urllib.parse.urlsplit(self.path).path
        calls = req if isinstance(req, list) else [req]
        srv.record(path, [str(c.get("method")) for c in calls])
        if isinstance(req, list) and not srv.batch:
            status, obj = 200, {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "batch not supported"}}
        else:
            status, replies = 200, []
            for c in calls:
                status, reply = srv.profile(c.get("method"), c.get("params") or [], path)
                if status != 200:  # a throttled batch is refused as a whole
                    break
                replies.append(dict(reply, id=c.get("id", 1)))
            obj = reply if status != 200 else (replies if isinstance(req, list) else replies[0])
        self.close_connection = self.close_connection or any(c.get("method") == DROP_METHOD for c in calls)
        body = json.dumps(obj).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _MockServer(ThreadingHTTPServer):
    """Threaded JSON-RPC mock that counts TCP accepts, POSTs and per-path JSON-RPC methods."""

    daemon_threads = True
    request_queue_size = 64
    allow_reuse_address = True

    def __init__(self, profile: Callable[..., tuple[int, dict[str, Any]]], batch: bool) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.profile, self.batch = profile, batch
        self.lock = threading.Lock()
        self.accepts = self.posts = 0
        self.methods: collections.Counter[tuple[str, str]] = collections.Counter()

    def get_request(self) -> Any:
        conn = super().get_request()
        with self.lock:
            self.accepts += 1
        return conn

    def record(self, path: str, methods: list[str]) -> None:
        with self.lock:
            self.posts += 1
            self.methods.update((path, m) for m in methods)


def _start(profile: Callable[..., tuple[int, dict[str, Any]]], batch: bool = True) -> tuple[_MockServer, str]:
    srv = _MockServer(profile, batch)
    # A short poll interval keeps shutdown() from stalling 0.5 s per server.
    threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.002}, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class TestWorkloadProbes(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._backoff = wp.RETRY_BACKOFF_S
        wp.RETRY_BACKOFF_S = 0.005
        cls.srv_a, cls.url_a = _start(node_a)
        cls.srv_b, cls.url_b = _start(node_b, batch=False)
        cls.srv_slow, cls.url_slow = _start(node_slow)
        cls.srv_lim, cls.url_lim = _start(node_lim)

    @classmethod
    def tearDownClass(cls) -> None:
        wp.RETRY_BACKOFF_S = cls._backoff
        http_pool.close_all()
        for srv in (cls.srv_a, cls.srv_b, cls.srv_slow, cls.srv_lim):
            srv.shutdown()
            srv.server_close()

    def _calls(self, srv: _MockServer, path: str, method: str = "eth_getLogs") -> int:
        with srv.lock:
            return srv.methods[(path, method)]

    def _logs_spec(self, samples: int = 3) -> dict[str, Any]:
        ladder = WORKLOADS["getlogs_backfill"]["span_ladder"]
        spec = mock_logs_spec(WORKLOADS["getlogs_backfill"]["chains"]["eth"], ladder)
        spec["span_ladder"] = ladder
        spec["samples_at_max_span"] = samples
        return spec

    def test_tls13_context_baseline(self) -> None:
        ctx = wp._tls13_context()
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_3)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        pool_ctx = http_pool.get_default_pool()._ctx
        self.assertEqual((pool_ctx.minimum_version, pool_ctx.verify_mode), (ssl.TLSVersion.TLSv1_3, ssl.CERT_REQUIRED))

    def test_jsonrpc_post_rejects_http200_error(self) -> None:
        resp = wp._jsonrpc_post(self.url_b + "/eth", "eth_getBalance", ["0x" + "0" * 40, "0x10000"], 3.0)
        self.assertFalse(resp["ok"])
        self.assertEqual(resp["http_status"], 200)
        self.assertEqual(resp["error"], "jsonrpc_error:-32011")
        ok = wp._jsonrpc_post(self.url_a + "/eth", "eth_blockNumber", [], 3.0)
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["result"], "0x1312d00")

    def test_deep_archive_full_vs_state_window(self) -> None:
        probes = honest_probes()
        a = wp.probe_deep_archive(self.url_a + "/eth", probes, 3.0)
        self.assertEqual((a["supported_depths"], a["total_depths"]), (3, 3))
        self.assertEqual(a["success_rate_pct"], 100.0)
        self.assertIsNotNone(a["p50_ms"])
        self.assertEqual(a["failure_reasons"], {})

        b = wp.probe_deep_archive(self.url_b + "/eth", probes, 3.0)
        self.assertEqual((b["supported_depths"], b["total_depths"]), (1, 3))
        self.assertEqual(b["supported_depth_labels"], ["deep_history"])
        self.assertEqual(b["failure_reasons"], {"state_window": 5})
        self.assertEqual(b["success_rate_pct"], 28.6)
        failed = [d for d in b["details"] if not d["ok"]]
        self.assertTrue(all(d["reason"] == "state_window" for d in failed))
        self.assertEqual({d["block_hex"] for d in failed}, {"0x10000", "0x4c4b40"})

    def test_getlogs_span_and_backfill_estimates(self) -> None:
        a = wp.probe_getlogs_span(self.url_a + "/eth", self._logs_spec(), PRICING, 1_000_000, 3.0)
        self.assertEqual(a["max_block_span"], 2000)
        self.assertEqual(a["logs_at_max_span"], 200)
        self.assertEqual(a["stop_reason"], "range_limit")
        self.assertEqual(a["span_samples"], 3)
        self.assertEqual(a["est_requests_1m"], 500)
        self.assertEqual(a["est_cu_1m"], 37500.0)
        self.assertAlmostEqual(a["est_cost_1m_usd"], 0.016875, places=9)
        self.assertEqual(a["est_duration_1m_s_1x"], round(500 * a["span_p50_ms"] / 1000.0, 1))
        self.assertEqual(a["est_duration_1m_s_8x"], round(63 * a["span_p50_ms"] / 1000.0, 1))

        self.assertEqual(a["search_mode"], "binary")
        self.assertEqual([s["span"] for s in a["ladder"]], [1000, 2000, 5000])

        b = wp.probe_getlogs_span(self.url_b + "/eth", self._logs_spec(), PRICING, 1_000_000, 3.0, search_mode="ladder")
        self.assertEqual(b["max_block_span"], 100)
        self.assertEqual(b["logs_at_max_span"], 10)
        self.assertEqual(b["stop_reason"], "range_limit")
        self.assertEqual(b["est_requests_1m"], 10000)
        self.assertEqual(b["est_cu_1m"], 750000.0)
        self.assertAlmostEqual(b["est_cost_1m_usd"], 0.3375, places=9)
        self.assertEqual([s["span"] for s in b["ladder"]], [10, 100, 500])
        bb = wp.probe_getlogs_span(self.url_b + "/eth", self._logs_spec(), PRICING, 1_000_000, 3.0)
        self.assertEqual((bb["max_block_span"], bb["stop_reason"], bb["est_requests_1m"]), (100, "range_limit", 10000))
        self.assertEqual([s["span"] for s in bb["ladder"]], [100, 500, 1000])
        # Real mainnet config counts never match the mock: a truncated/foreign answer fails, never "ok".
        real = dict(WORKLOADS["getlogs_backfill"]["chains"]["eth"], span_ladder=WORKLOADS["getlogs_backfill"]["span_ladder"])
        bad = wp.probe_getlogs_span(self.url_a + "/eth", real, PRICING, 1_000_000, 3.0)
        self.assertEqual((bad["status"], bad["stop_reason"], bad["max_block_span"]), ("failed", "result_mismatch", None))
        self.assertEqual(bad["ladder"][0]["expected_log_count"], WORKLOADS["getlogs_backfill"]["chains"]["eth"]["expected_log_counts"]["1000"])

    def test_backfill_cost_unknown_pricing_is_never_guessed(self) -> None:
        self.assertEqual(wp.estimate_backfill_cost(500, None), (None, None))
        self.assertEqual(wp.estimate_backfill_cost(500, {"usd_per_1m_cu": None, "getlogs_cu_per_call": 75}), (None, None))
        self.assertEqual(wp.estimate_backfill_cost(10, {"usd_per_1m_cu": 1.0, "getlogs_cu_per_call": 100, "archive_cu_multiplier": 2}), (2000.0, 0.002))

    def test_error_classifiers_and_timeout(self) -> None:
        self.assertEqual(wp.classify_archive_error({"error_message": "missing trie node abc"}), "pruned_or_missing_trie")
        self.assertEqual(wp.classify_archive_error({"http_status": 429}), "rate_limited")
        self.assertEqual(wp.classify_archive_error({"error_code": -32000, "error_message": "boom"}), "other_error")
        self.assertEqual(wp.classify_getlogs_error({"error_message": "query returned more than 10000 results"}), "result_limit")
        slow = wp.probe_deep_archive(self.url_slow + "/eth", [{"block_hex": "0x10000", "method": "eth_getBalance"}], MOCK_TIMEOUT_S)
        self.assertEqual(slow["failure_reasons"], {"timeout": 1})
        self.assertEqual(slow["supported_depths"], 0)

    def _providers_cfg(self, secret: str) -> dict[str, Any]:
        return {
            "providers": [
                {
                    "slug": "node-b",
                    "name": "Node B",
                    "public_eth_url": self.url_b + "/eth",
                    "public_arbitrum_url": self.url_b + "/arbitrum",
                },
                {
                    "slug": "node-a",
                    "name": "Node A",
                    "public_eth_url": self.url_a + "/eth?api_key=" + secret,
                    "public_chains": {"base": self.url_a + "/base", "bsc": self.url_a + "/bsc"},
                },
            ]
        }

    def test_multichain_matrix(self) -> None:
        mc = wp.probe_multichain_matrix(self._providers_cfg("x" * 12), WORKLOADS, "public", 3.0)
        self.assertEqual(len(mc["chains"]), 11)
        rows = {r["slug"]: r for r in mc["providers"]}
        self.assertEqual([r["slug"] for r in mc["providers"]], ["node-a", "node-b"])
        self.assertEqual(rows["node-a"]["supported_chains"], 2)
        self.assertEqual(rows["node-a"]["configured_chains"], 3)
        self.assertEqual(rows["node-a"]["cells"]["bsc"]["status"], "chain_id_mismatch")
        self.assertEqual(rows["node-a"]["cells"]["arbitrum"]["status"], "not_configured")
        self.assertEqual(rows["node-b"]["available_pct"], 50.0)
        self.assertEqual(rows["node-b"]["cells"]["arbitrum"]["reason"], "rate_limited")
        self.assertEqual(mc["chain_totals"]["eth"], 2)

    def test_suite_is_sanitized_and_renders(self) -> None:
        secret = "k_" + "live_demo_9876543210"
        workloads = dict(WORKLOADS)
        backfill = dict(WORKLOADS["getlogs_backfill"])
        backfill["chains"] = dict(backfill["chains"], eth=mock_logs_spec(backfill["chains"]["eth"], backfill["span_ladder"]))
        workloads["getlogs_backfill"] = backfill
        workloads["pricing_catalog"] = {"providers": {"node-a": PRICING, "node-b": PRICING}}
        doc = wp.run_real_workload_suite(self._providers_cfg(secret), workloads, "eth", "public", True, 3.0)
        dumped = json.dumps(doc)
        self.assertNotIn(secret, dumped)
        self.assertFalse(san.contains_secret(dumped))
        names = [p["name"] for p in doc["providers"]]
        self.assertEqual(names, ["Node A", "Node B"])
        self.assertIn("api_key=" + R, doc["providers"][0]["endpoint"])
        self.assertEqual(doc["providers"][0]["getlogs"]["max_block_span"], 2000)
        self.assertEqual(doc["providers"][1]["getlogs"]["max_block_span"], 100)
        # real config expectations: the mock's archive state is not mainnet state -> result_mismatch, never "ok"
        self.assertEqual(doc["providers"][1]["deep_archive"]["failure_reasons"]["state_window"], 5)
        self.assertIn("result_mismatch", doc["providers"][0]["deep_archive"]["failure_reasons"])
        self.assertIsNone(doc["providers"][0]["getlogs"]["est_cost_1m_usd"])  # public tier: no list prices
        md = wp.render_workload_markdown(doc)
        self.assertIn("### Deep Archive", md)
        self.assertIn("| Node A | 2,000 |", md)
        self.assertIn("| Node B | 100 |", md)
        self.assertIn("id-mismatch", md)
        self.assertNotIn(secret, md)

    def test_keepalive_pool_reuses_connections(self) -> None:
        srv, url = _start(node_a)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        pool = http_pool.JsonRpcPool()
        self.addCleanup(pool.close_all)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}).encode()
        for _ in range(10):
            status, raw, err, timed_out, latency = pool.post_json(url + "/eth", body, 1.0)
            self.assertEqual((status, err, timed_out), (200, None, False))
            self.assertEqual(json.loads(raw)["result"], "0x1312d00")
            self.assertGreaterEqual(latency, 0.0)
        self.assertEqual((srv.posts, srv.accepts, pool.connections_opened, pool.idle_count()), (10, 1, 1, 1))
        # The server silently drops the idle socket: the stale reuse is rebuilt and retried once, transparently.
        drop = json.dumps({"jsonrpc": "2.0", "id": 1, "method": DROP_METHOD, "params": []}).encode()
        self.assertIsNone(pool.post_json(url + "/eth", drop, 1.0)[2])
        status, raw, err, _t, _l = pool.post_json(url + "/eth", body, 1.0)
        self.assertEqual((status, err, json.loads(raw)["result"]), (200, None, "0x1312d00"))
        self.assertEqual(srv.accepts, 2)
        self.assertEqual(pool.post_json("ftp://x.invalid/", body, 1.0)[:3], (None, "invalid_url", "network_error"))
        # Concurrent callers each own a connection; at most MAX_IDLE_PER_HOST stay pooled afterwards.
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
            codes = list(ex.map(lambda _i: pool.post_json(url + "/eth", body, 1.0)[0], range(48)))
        self.assertEqual(codes, [200] * 48)
        self.assertLessEqual(pool.idle_count(), http_pool.MAX_IDLE_PER_HOST)
        self.assertLess(srv.accepts, srv.posts)

    def test_binary_span_search_matches_ladder_with_fewer_probes(self) -> None:
        for limit in (5, 10, 50, 100, 500, 1000, 2000, 5000, 10000, 20000):
            path = f"/lim/{limit}"
            before = self._calls(self.srv_lim, path)
            fast = wp.probe_getlogs_span(self.url_lim + path, self._logs_spec(1), None, 1_000_000, 1.0)
            binary_calls = self._calls(self.srv_lim, path) - before
            slow = wp.probe_getlogs_span(self.url_lim + path, self._logs_spec(1), None, 1_000_000, 1.0, search_mode="ladder")
            ladder_calls = self._calls(self.srv_lim, path) - before - binary_calls
            for key in ("status", "max_block_span", "stop_reason", "max_span_censored", "logs_at_max_span"):
                self.assertEqual(fast[key], slow[key], (limit, key))
            self.assertLessEqual(binary_calls, 3, limit)
            self.assertEqual(fast["ladder"], sorted(fast["ladder"], key=lambda d: d["span"]))
            if limit >= 1000:
                self.assertLess(binary_calls, ladder_calls, limit)
        self.assertEqual(fast["max_block_span"], 10000)
        self.assertTrue(fast["max_span_censored"])
        with self.assertRaises(ValueError):
            wp.probe_getlogs_span(self.url_lim + "/lim/10", self._logs_spec(1), search_mode="linear")

    def test_repeat_samples_are_concurrent_and_non_overlapping(self) -> None:
        end = int(self._logs_spec()["end_block_hex"], 16)
        gate = threading.Barrier(2, timeout=0.5)  # both repeat windows must be in flight at once to pass
        windows: list[tuple[int, int]] = []

        def node_gate(method: str, params: list[Any], path: str) -> tuple[int, dict[str, Any]]:
            if method == "eth_getLogs" and int(params[0]["toBlock"], 16) != end and _span(params) <= 2000:
                windows.append((int(params[0]["fromBlock"], 16), int(params[0]["toBlock"], 16)))
                try:
                    gate.wait()
                except threading.BrokenBarrierError:
                    return 200, _err(-32000, "sequential sample")
            return node_a(method, params, path)

        srv, url = _start(node_gate)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        res = wp.probe_getlogs_span(url + "/eth", self._logs_spec(3), None, 1_000_000, 1.0)
        self.assertEqual((res["max_block_span"], res["span_samples"]), (2000, 3))
        spans = sorted(windows + [(end - 1999, end)])
        self.assertEqual(spans, [(end - 6000 + 1, end - 4000), (end - 3999, end - 2000), (end - 1999, end)])

    def test_jsonrpc_batch_and_transparent_fallback(self) -> None:
        before = (self.srv_a.posts, self._calls(self.srv_a, "/base", "eth_chainId"))
        cell = wp._probe_chain_cell(self.url_a + "/base", "0x2105", 1.0)
        self.assertEqual((cell["status"], cell["batched"], cell["head_block"]), ("ok", True, 0x1312D00))
        self.assertEqual((self.srv_a.posts - before[0], self._calls(self.srv_a, "/base", "eth_chainId") - before[1]), (1, 1))
        mismatch = wp._probe_chain_cell(self.url_a + "/bsc", "0x38", 1.0)
        self.assertEqual((mismatch["status"], mismatch["observed_chain_id"]), ("chain_id_mismatch", "0x1"))

        accepts, posts = self.srv_b.accepts, self.srv_b.posts
        cell_b = wp._probe_chain_cell(self.url_b + "/eth", "0x1", 1.0)
        self.assertEqual((cell_b["status"], cell_b["batched"]), ("ok", False))
        self.assertEqual(self.srv_b.posts - posts, 3)  # refused batch + 2 single calls
        self.assertLessEqual(self.srv_b.accepts - accepts, 1)  # all on one keep-alive connection
        limited = wp._probe_chain_cell(self.url_b + "/arbitrum", "0xa4b1", 1.0)
        self.assertEqual((limited["status"], limited["reason"]), ("inconclusive", "rate_limited"))

    def test_budget_guard(self) -> None:
        before = self._calls(self.srv_a, "/eth")
        res = wp.probe_getlogs_span(self.url_a + "/eth", self._logs_spec(), PRICING, 1_000_000, 1.0, budget_secs=0.0)
        self.assertEqual(self._calls(self.srv_a, "/eth"), before)
        self.assertEqual((res["status"], res["stop_reason"], res["supported"]), ("inconclusive", "budget_exceeded", False))
        self.assertEqual((res["max_block_span"], res["est_requests_1m"], res["ladder"]), (None, None, []))
        # Budget left but below one timeout: repeat samples still complete, sequentially.
        tight = wp.probe_getlogs_span(self.url_a + "/eth", self._logs_spec(), PRICING, 1_000_000, 30.0, budget_secs=5.0)
        self.assertEqual((tight["status"], tight["max_block_span"], tight["span_samples"]), ("ok", 2000, 3))
        free = wp.probe_getlogs_span(self.url_a + "/eth", self._logs_spec(), PRICING, 1_000_000, 1.0, budget_secs=None)
        self.assertEqual((free["status"], free["max_block_span"]), ("ok", 2000))


class TestSanitizer(unittest.TestCase):
    def test_query_parameter_secrets(self) -> None:
        val = "abcDEF" + "1234567890"
        for name in ("api_key", "apikey", "key", "token", "secret"):
            url = "https://rpc.node.invalid/eth?chain=1&" + name + "=" + val + "&x=1"
            self.assertEqual(san.sanitize_url(url), "https://rpc.node.invalid/eth?chain=1&" + name + "=" + R + "&x=1")

    def test_path_segment_secrets(self) -> None:
        v2 = "Zx9" + "kLmNoPqRsTuVwXyZ0123456789ab"
        self.assertEqual(san.sanitize_url("https://eth.node.invalid/v2/" + v2), "https://eth.node.invalid/v2/" + R)
        v3 = "0f" * 16
        self.assertEqual(san.sanitize_url("https://eth.node.invalid/v3/" + v3), "https://eth.node.invalid/v3/" + R)
        rpc = "tokn" + "AbCdEf0123456789xyz"
        self.assertEqual(san.sanitize_url("https://gw.node.invalid/rpc/" + rpc), "https://gw.node.invalid/rpc/" + R)
        hexkey = "ab12" * 16
        self.assertEqual(san.sanitize_url("https://n.node.invalid/eth/" + hexkey + "/"), "https://n.node.invalid/eth/" + R + "/")

    def test_public_demo_and_config_urls_preserved(self) -> None:
        demo = "https://eth.node.invalid/v2/demo"
        self.assertEqual(san.sanitize_url(demo), demo)
        self.assertFalse(san.contains_secret(demo))
        cfg = json.loads((REPO_ROOT / "config" / "providers.example.json").read_text(encoding="utf-8"))
        for p in cfg["providers"]:
            for k in ("public_eth_url", "public_base_url"):
                if p.get(k):
                    self.assertEqual(san.sanitize_url(p[k]), p[k], p[k])

    def test_token_shapes(self) -> None:
        samples = [
            "k_" + "live_demo_9876543210",
            "ghp_" + "abcdefghijKLMNOPQRST1234",
            "sk-" + "proj" + "abcdefghijklmnopqrstuvwx",
        ]
        for s in samples:
            out = san.sanitize_text("cfg value=" + s + " end")
            self.assertEqual(out, "cfg value=" + R + " end")
            self.assertTrue(san.contains_secret(s))

    def test_bearer_and_authorization(self) -> None:
        tok = "tok_" + "abcdef1234567890"
        self.assertEqual(san.sanitize_text("Bearer " + tok), "Bearer " + R)
        self.assertEqual(san.sanitize_text("bearer " + tok + " trailing"), "bearer " + R + " trailing")
        hdr = "Authorization: " + "Basic " + "dXNlcjpwYXNzd29yZA=="
        self.assertEqual(san.sanitize_text(hdr), "Authorization: " + R)
        js = '{"Authorization": "' + "Bearer " + tok + '"}'
        self.assertNotIn(tok, san.sanitize_text(js))
        self.assertEqual(san.sanitize_text("X-Api-Key: " + "abc" + "def123456"), "X-Api-Key: " + R)

    def test_url_userinfo(self) -> None:
        url = "https://user:" + "pw12345" + "@host.node.invalid/x"
        self.assertEqual(san.sanitize_url(url), "https://" + R + "@host.node.invalid/x")

    def test_personal_email_redacted_neutral_kept(self) -> None:
        for redact_me in (
            "alice" + "@" + "personal-mail.invalid",
            "x" + "@" + "rpcvitals.com",
            "dev" + "@" + "example.com",
            "user" + "@" + "sub.rpcvitals.com",
        ):
            self.assertEqual(san.sanitize_text("contact " + redact_me + "."), "contact " + R + ".")
            self.assertTrue(san.contains_secret(redact_me), redact_me)
        for keep in ("ops@rpcvitals.com", "submit@rpcvitals.com"):
            self.assertEqual(san.sanitize_text("mail " + keep), "mail " + keep)

    def test_benign_text_untouched(self) -> None:
        benign = [
            "0xdac17f958d2ee523a2206206994597c13d831ec7",
            "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef",
            "https://api.node.invalid/v1/eth_mainnet/public",
            "monkey=banana&primary_key=1",
            "block_height=0x989680 state window exceeded",
        ]
        for text in benign:
            self.assertEqual(san.sanitize_text(text), text)
            self.assertFalse(san.contains_secret(text))

    def test_sanitize_record_recursive(self) -> None:
        tok = "tok_" + "abcdef1234567890"
        rec = {
            "api_key": "plain" + "value",
            "nested": [{"url": "https://e.node.invalid/v2/" + "S3cr3tS3cr3tS3cr3t"}, ("Bearer " + tok, 7)],
            "PAID_TOKEN": "x" + "y",
            "count": 3,
            "empty_token": None,
            "ok": True,
        }
        out = san.sanitize_record(rec)
        self.assertEqual(out["api_key"], R)
        self.assertEqual(out["PAID_TOKEN"], R)
        self.assertEqual(out["nested"][0]["url"], "https://e.node.invalid/v2/" + R)
        self.assertEqual(out["nested"][1], ("Bearer " + R, 7))
        self.assertEqual((out["count"], out["empty_token"], out["ok"]), (3, None, True))
        self.assertNotIn(tok, json.dumps(out))


if __name__ == "__main__":
    unittest.main()
