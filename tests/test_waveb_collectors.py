"""Offline regression tests for collector reliability, freshness-race, workload-probe, and sanitizer invariants.

Covers per-request NR-07 validation in the curl bench (local + SSH), complete parsing of > 4 KiB JSON,
``"result": null`` rejection, outlier-head isolation and monotonic ordering in the freshness race, ``abort()``
waking a blocked socket, repeat-window verdicts and verified-only pricing in workload probes, and the
percent-encoding / ``Proxy-Authorization`` / error-text sanitizer leaks. Secret-like samples are assembled at
runtime so the NR-06 static scan never sees a literal key.
"""

from __future__ import annotations

import collections
import json
import os
import pathlib
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "collector"))

import freshness_engine as fe  # noqa: E402
import http_pool  # noqa: E402
import probe_daemon as daemon  # noqa: E402
import probe_lib as lib  # noqa: E402
import sanitizer as san  # noqa: E402
import workload_probe as wp  # noqa: E402

R = san.REDACTED
FAKE_KEY = "wb" + "k3y" + "0123456789abcdef"
Route = Callable[[dict[str, Any], int], tuple[int, Any, dict[str, str]]]


def _ok(result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "result": result}


def _err(code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}}


def _big_result() -> list[dict[str, str]]:
    return [{"logIndex": hex(i), "data": "0x" + "ab" * 16} for i in range(600)]  # ~40 KiB of JSON


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args: Any) -> None:
        return

    def do_POST(self) -> None:  # noqa: N802
        srv: _Server = self.server  # type: ignore[assignment]
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            req = json.loads(raw or b"{}")
        except ValueError:
            req = {}
        with srv.lock:
            idx = srv.hits[self.path]
            srv.hits[self.path] += 1
        route = srv.routes.get(self.path)
        status, payload, headers = route(req, idx) if route else (404, _err(-32601, "no route"), {})
        body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        try:
            self.send_response(status)
            for k, v in {"Content-Type": "application/json", **headers}.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.lock = threading.Lock()
        self.hits: collections.Counter[str] = collections.Counter()
        self.routes: dict[str, Route] = {}


class _ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.srv = _Server()
        cls.thread = threading.Thread(target=cls.srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        http_pool.close_all()
        cls.srv.shutdown()
        cls.srv.server_close()
        cls.thread.join(timeout=2)

    def route(self, path: str, fn: Route) -> str:
        self.srv.routes[path] = fn
        return self.base + path


# --------------------------------------------------------------------------------------- probe_lib (NR-07)
class TestPayloadValidation(unittest.TestCase):
    def test_null_result_is_never_success(self) -> None:
        self.assertEqual(lib.validate_jsonrpc_payload('{"jsonrpc":"2.0","id":1,"result":null}'), (False, "null_result"))
        self.assertEqual(lib.validate_jsonrpc_payload('{"jsonrpc":"2.0","id":1}'), (False, "missing_result"))
        self.assertEqual(lib.validate_jsonrpc_payload('{"jsonrpc":"2.0","id":1,"result":"0x0"}'), (True, None))
        self.assertEqual(lib.validate_jsonrpc_payload('{"jsonrpc":"2.0","id":1,"result":[]}'), (True, None))

    def test_parse_and_validate_jsonrpc_rejects_nonstandard_constants(self) -> None:
        for bad in (
            '{"jsonrpc":"2.0","id":1,"result":NaN}',
            '{"jsonrpc":"2.0","id":1,"result":Infinity}',
            '{"jsonrpc":"2.0","id":1,"result":-Infinity}',
        ):
            ok, obj, err = lib.parse_and_validate_jsonrpc(bad)
            self.assertIsNone(obj, bad)
            self.assertFalse(ok, bad)
            self.assertEqual(err, "invalid_json", bad)
        ok, res, err = lib.parse_and_validate_jsonrpc('{"jsonrpc":"2.0","id":1,"result":"0x10"}')
        self.assertTrue(ok)
        self.assertIsNone(err)
        self.assertEqual(res, "0x10")

    def test_large_json_parses_whole(self) -> None:
        text = json.dumps(_ok(_big_result()))
        self.assertGreater(len(text), 4096)
        self.assertEqual(lib.validate_jsonrpc_payload(text), (True, None))
        self.assertEqual(lib.validate_jsonrpc_payload(text[:4096])[1], "invalid_json")  # what truncation did

    def test_bench_output_marker_split(self) -> None:
        marker = b"f" * 32
        out = b'{"a":1}\n' + marker + b" 200 0.1 0.2 0.3 0.4 7\n" + b"x\n" + marker + b" 429 0 0 0 0 1\n"
        pairs = lib._parse_bench_output(out, marker)
        self.assertEqual([(p[0][0], p[1]) for p in pairs], [("200", b'{"a":1}'), ("429", b"x")])


class TestCurlBenchPerRequest(_ServerCase):
    def test_every_request_is_validated_and_counted(self) -> None:
        seq = [(200, _ok("0x1")), (200, _err(-32005, "limit")), (200, _ok(None)), (200, _ok(_big_result())),
               (429, _err(-32005, "rate limit")), (200, _ok("0x2"))]
        url = self.route("/bench/mixed", lambda _req, i: (*seq[i % len(seq)], {}))
        res = lib.run_curl_h2_bench(url, "POST", '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}',
                                    count=6, rate="200/s", timeout=5)
        self.assertEqual((res["success_count"], res["total_count"], res["success_rate"]), (3, 6, 0.5))
        self.assertEqual(res["warm_ttfb"]["count"], 2, "only semantically successful warm requests are timed")
        self.assertEqual(res["error_breakdown"], {"http_429": 1, "jsonrpc_error:-32005": 1, "null_result": 1})
        self.assertEqual(res["http_codes"], {"200": 5, "429": 1})
        self.assertFalse(res["ok"])
        self.assertTrue(res["polluted"])

    def test_large_json_bodies_are_not_truncated_and_count_3_sends_1_plus_3(self) -> None:
        url = self.route("/bench/big", lambda _req, _i: (200, _ok(_big_result()), {}))
        with mock.patch.object(daemon, "BENCH_PACE_SECS", 0):
            res = daemon.run_http_pool_bench(url, '{"jsonrpc":"2.0","id":1,"method":"eth_getLogs","params":[]}', 3)
        self.assertTrue(res["ok"], res["error_breakdown"])
        self.assertEqual(self.srv.hits["/bench/big"], 4, "1 warmup + 3 measured requests on the wire")
        self.assertEqual((res["success_count"], res["attempted_count"], len(res["raw_samples_ms"])), (4, 4, 3))
        self.assertEqual((res["reused_count"], res["reconnected_count"]), (3, 0))
        self.assertIsNone(res["error"])

    def test_ssh_mode_validates_each_body_and_keeps_url_off_argv(self) -> None:
        url = "https://rpc.h.test/v9/" + FAKE_KEY
        seen: dict[str, Any] = {}

        def fake_run(cmd: list[str], input: bytes, **_kw: Any) -> subprocess.CompletedProcess:  # noqa: A002
            seen["cmd"], seen["input"] = cmd, input
            marker = re.search(r"([0-9a-f]{32}) %\{http_code\}", cmd[-1]).group(1).encode()  # type: ignore[union-attr]
            bodies = [json.dumps(_ok("0x1")), json.dumps(_ok(None)), json.dumps(_ok(_big_result()))]
            out = b"".join(b.encode() + b"\n" + marker + b" 200 0.01 0.02 0.03 0.04 %d\n" % len(b) for b in bodies)
            return subprocess.CompletedProcess(cmd, 0, out, b"")

        with mock.patch.object(lib.subprocess, "run", side_effect=fake_run):
            res = lib.run_curl_h2_bench(url, "POST", "{}", count=3, ssh_host="probe-host")
        self.assertEqual(seen["cmd"][0], "ssh")
        self.assertNotIn(FAKE_KEY, " ".join(seen["cmd"]))
        self.assertIn(FAKE_KEY.encode(), seen["input"])
        self.assertEqual((res["success_count"], res["total_count"]), (2, 3))
        self.assertEqual(res["error_breakdown"], {"null_result": 1})
        self.assertEqual(res["warm_ttfb"]["count"], 1)


# --------------------------------------------------------------------------------------- freshness engine
class TestFreshnessMonotonicAndOutliers(unittest.TestCase):
    def test_consensus_baseline_isolates_absurd_head(self) -> None:
        init, median, outliers = fe.consensus_baseline({"A": 20_000_000, "B": 20_000_001, "C": 10**12})
        self.assertEqual((init, median, outliers), (20_000_001, 20_000_001, {"C"}))
        # Single slightly ahead provider (205 vs three at 200) must not raise baseline to 205.
        self.assertEqual(fe.consensus_baseline({"A": 200, "B": 200, "C": 200, "D": 205}), (200, 200, set()))
        self.assertEqual(fe.consensus_baseline({}), (0, None, set()))
        self.assertEqual(fe.consensus_baseline({"A": 100})[0], 100)

    def test_monotonic_order_survives_wall_clock_step_back(self) -> None:
        state = fe._RaceState(["A", "B"], 30.0, 0.0)
        t = state.baseline_until
        state.record("A", 100, 1000.0, t - 0.01, 5.0, "http")
        state.record("B", 100, 1000.0, t - 0.01, 5.0, "http")
        # B arrives 200 ms *after* A on the monotonic clock, but NTP stepped the wall clock back 1 s in between.
        state.record("A", 101, 2000.0, t + 0.1, 4.0, "http")
        state.record("B", 101, 1999.0, t + 0.3, 6.0, "http")
        init, _median, _out = fe.consensus_baseline(state.baseline)
        ranked = lib.compute_freshness_rankings(state.seen, init, slot_timestamps={101: 1999})
        self.assertEqual(len(ranked), 1)
        rows = ranked[0]["rankings"]
        self.assertEqual([r["provider"] for r in rows], ["A", "B"])
        self.assertAlmostEqual(rows[1]["delta_ms"], 200.0, places=1)
        self.assertEqual((rows[0]["vs_slot_ms"], rows[1]["vs_slot_ms"]), (1000.0, 0.0))  # wall clock only here

    def test_earlier_monotonic_arrival_wins_per_provider(self) -> None:
        state = fe._RaceState(["A"], 30.0, 0.0)
        t = state.baseline_until
        state.record("A", 7, 50.0, t + 0.5, 1.0, "http")
        state.record("A", 7, 99.0, t + 0.2, 1.0, "ws")
        self.assertEqual(state.seen[7]["A"][0], t + 0.2)
        self.assertEqual(state.via[(7, "A")], "ws")


class TestFreshnessRace(_ServerCase):
    def test_outlier_isolated_and_every_provider_reported(self) -> None:
        t0 = time.monotonic()

        def head(offset: int) -> Route:
            def fn(req: dict[str, Any], _i: int) -> tuple[int, Any, dict[str, str]]:
                if req.get("method") == "eth_getBlockByNumber":
                    return 200, _ok({"timestamp": "0x1"}), {}
                return 200, _ok(hex(offset + 5000 + int((time.monotonic() - t0) / 0.15))), {}
            return fn

        providers = [("Good1", self.route("/fresh/good1", head(0))), ("Good2", self.route("/fresh/good2", head(0))),
                     ("Bad", self.route("/fresh/bad", head(10**12))),
                     ("Dead", self.route("/fresh/dead", lambda _r, _i: (200, _err(-32603, "internal"), {})))]
        out = fe.run_async_freshness_race(providers, duration_secs=1.2, interval_secs=0.05, request_timeout=0.5)
        stats = out["provider_stats"]
        self.assertEqual(set(stats), {"Good1", "Good2", "Bad", "Dead"}, "no participant may silently vanish")
        self.assertLess(out["init_max_block"], 10**6, "the outlier head must not become the baseline")
        self.assertEqual(out["outlier_providers"], ["Bad"])
        self.assertEqual(stats["Bad"]["status"], "outlier")
        self.assertGreaterEqual(stats["Bad"]["error_breakdown"]["outlier_block"], 1)
        self.assertEqual(stats["Dead"]["status"], "failed")
        self.assertGreaterEqual(stats["Dead"]["polls"], 1)
        self.assertEqual(stats["Dead"]["errors"], stats["Dead"]["polls"])
        self.assertEqual(set(stats["Dead"]["error_breakdown"]["http"]), {"jsonrpc_error:-32603"})
        self.assertEqual((stats["Good1"]["status"], stats["Good2"]["status"]), ("ok", "ok"))
        self.assertTrue(out["blocks"], "honest providers' new blocks must still be ranked")
        ranked = {r["provider"] for b in out["blocks"] for r in b["rankings"]}
        self.assertNotIn("Bad", ranked)
        self.assertTrue(ranked <= {"Good1", "Good2"})


class TestSessionAbort(unittest.TestCase):
    def test_abort_wakes_thread_blocked_on_connection_close_body(self) -> None:
        lsock = socket.create_server(("127.0.0.1", 0))
        sent, release = threading.Event(), threading.Event()

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    buf += conn.recv(4096)
                # Close-delimited body (no Content-Length): http.client detaches conn.sock before the read.
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n\r\n{\"jsonrpc\"")
                sent.set()
                release.wait(10)

        server = threading.Thread(target=serve, daemon=True)
        server.start()
        session = fe.JsonRpcHttpSession(f"http://127.0.0.1:{lsock.getsockname()[1]}/", timeout=10.0)
        result: dict[str, Any] = {}
        worker = threading.Thread(target=lambda: result.update(out=session.call(fe.BLOCK_NUMBER_BODY)), daemon=True)
        try:
            worker.start()
            self.assertTrue(sent.wait(5))
            time.sleep(0.1)
            t0 = time.monotonic()
            session.abort()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive(), "abort() must wake a thread blocked in a socket read")
            self.assertLess(time.monotonic() - t0, 2.0)
            self.assertIsNone(result["out"][0])
            self.assertIsNotNone(result["out"][1])
            self.assertEqual(session.call(fe.BLOCK_NUMBER_BODY)[1], "aborted")
        finally:
            release.set()
            session.close()
            lsock.close()
            server.join(timeout=2)

    def test_connect_cancellable_socket_enables_tcp_nodelay(self) -> None:
        lsock = socket.create_server(("127.0.0.1", 0))
        port = lsock.getsockname()[1]
        accepted: list[socket.socket] = []

        def accept_one() -> None:
            try:
                c, _ = lsock.accept()
                accepted.append(c)
            except OSError:
                pass

        t = threading.Thread(target=accept_one, daemon=True)
        t.start()
        sock = None
        try:
            sock = fe._connect_cancellable_socket("127.0.0.1", port, False, 2.0, lambda _s: None, lambda: False)
            self.assertTrue(bool(sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)))
        finally:
            if sock is not None:
                sock.close()
            for c in accepted:
                c.close()
            lsock.close()
            t.join(timeout=2)


# --------------------------------------------------------------------------------------- workload probes
ADDR_A, ADDR_B = "0x" + "a" * 40, "0x" + "b" * 40
END_BLOCK = 100_000
LOGS_SPEC = {"end_block_hex": hex(END_BLOCK), "span_ladder": [10, 100, 1000], "samples_at_max_span": 3}


def _logs_route(repeat: Callable[[int], tuple[int, Any]]) -> Route:
    """Spans <= 100 accepted; the primary window answers a list, repeat windows answer ``repeat(to_block)``."""
    def fn(req: dict[str, Any], _i: int) -> tuple[int, Any, dict[str, str]]:
        flt = req["params"][0]
        to_blk = int(flt["toBlock"], 16)
        if to_blk - int(flt["fromBlock"], 16) + 1 > 100:
            return 200, _err(-32602, "block range too large, max 100"), {}
        if to_blk == END_BLOCK:
            return 200, _ok([{"logIndex": "0x0"}]), {}
        status, payload = repeat(to_blk)
        return status, payload, {}
    return fn


class TestWorkloadFixes(_ServerCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls._backoff = wp.RETRY_BACKOFF_S
        wp.RETRY_BACKOFF_S = 0.001

    @classmethod
    def tearDownClass(cls) -> None:
        wp.RETRY_BACKOFF_S = cls._backoff
        super().tearDownClass()

    def test_redirect_is_never_followed(self) -> None:
        target = self.route("/wl/target", lambda _r, _i: (200, _ok("0x1"), {}))
        url = self.route("/wl/redirect", lambda _r, _i: (302, b"", {"Location": target}))
        resp = wp._jsonrpc_post(url, "eth_blockNumber", [], 2.0)
        self.assertFalse(resp["ok"])
        self.assertEqual((resp["error"], resp["http_status"]), ("http_302", 302))
        self.assertEqual(self.srv.hits["/wl/target"], 0)

    def test_deep_archive_failure_at_depth_is_never_overwritten(self) -> None:
        def archive(req: dict[str, Any], _i: int) -> tuple[int, Any, dict[str, str]]:
            addr, blk = req["params"][0], req["params"][-1]
            if blk == "0x30":
                return 200, _ok(None), {}
            return 200, _ok("0x1" if addr == ADDR_A else "0x5"), {}

        url = self.route("/wl/archive", archive)
        probes = [
            {"depth": "d1", "block_hex": "0x10", "method": "eth_getBalance", "params": [ADDR_A, "{block}"], "expected_result": "0x5"},
            {"depth": "d1", "block_hex": "0x20", "method": "eth_getBalance", "params": [ADDR_B, "{block}"], "expected_result": "0x5"},
            {"depth": "d2", "block_hex": "0x30", "method": "eth_getBalance", "params": [ADDR_B, "{block}"], "expected_result": "0x5"},
            {"depth": "d3", "block_hex": "0x40", "method": "eth_getBalance", "params": [ADDR_B, "{block}"], "expected_result": "0x5"},
        ]
        res = wp.probe_deep_archive(url, probes, 2.0)
        self.assertEqual(res["depth_status"], {"d1": "failed", "d2": "failed", "d3": "supported"})
        self.assertEqual(res["supported_depth_labels"], ["d3"])
        self.assertEqual(res["failure_reasons"], {"null_result": 1, "result_mismatch": 1})

    def test_repeat_window_result_mismatch_fails(self) -> None:
        url = self.route("/wl/logs_mismatch", _logs_route(lambda _to: (200, _ok({"not": "a list"}))))
        res = wp.probe_getlogs_span(url, dict(LOGS_SPEC), None, 1_000_000, 2.0)
        self.assertEqual((res["status"], res["stop_reason"], res["supported"]), ("failed", "result_mismatch", False))
        self.assertIsNone(res["max_block_span"])
        self.assertIsNone(res["est_requests_1m"])
        self.assertEqual([s["reason"] for s in res["samples"]], ["result_mismatch", "result_mismatch"])

    def test_repeat_window_null_result_fails(self) -> None:
        url = self.route("/wl/logs_null", _logs_route(lambda _to: (200, _ok(None))))
        res = wp.probe_getlogs_span(url, dict(LOGS_SPEC), None, 1_000_000, 2.0)
        self.assertEqual((res["status"], res["stop_reason"]), ("failed", "sample_null_result"))

    def test_all_repeat_windows_rate_limited_is_inconclusive(self) -> None:
        url = self.route("/wl/logs_limited", _logs_route(lambda _to: (429, _err(-32005, "rate limit reached"))))
        res = wp.probe_getlogs_span(url, dict(LOGS_SPEC), None, 1_000_000, 2.0)
        self.assertEqual((res["status"], res["stop_reason"]), ("inconclusive", "rate_limited"))
        self.assertIsNone(res["est_requests_1m"])

    def test_partial_transient_repeat_failure_stays_ok(self) -> None:
        url = self.route("/wl/logs_partial", _logs_route(
            lambda to: (429, _err(-32005, "rate limit")) if to == END_BLOCK - 100 else (200, _ok([]))))
        res = wp.probe_getlogs_span(url, dict(LOGS_SPEC), None, 1_000_000, 2.0)
        self.assertEqual((res["status"], res["max_block_span"], res["span_samples"]), ("ok", 100, 2))
        self.assertEqual(sorted(s["ok"] for s in res["samples"]), [False, True])

    def test_paid_bill_only_from_verified_pricing(self) -> None:
        url = self.route("/wl/logs_ok", _logs_route(lambda _to: (200, _ok([]))))
        env = "RPCVITALS_TEST_PAID_URL"
        providers = {"providers": [{"name": "Node", "slug": "node", "paid_env_var": env, "public_eth_url": url}]}
        price = {"usd_per_1m_cu": 0.5, "getlogs_cu_per_call": 10, "archive_cu_multiplier": 1.0}

        def run(tier: str, verified: Any) -> dict[str, Any]:
            workloads = {"getlogs_backfill": {"target_blocks": 1_000_000, "samples_at_max_span": 1,
                                              "span_ladder": LOGS_SPEC["span_ladder"],
                                              "chains": {"eth": {"end_block_hex": LOGS_SPEC["end_block_hex"]}}},
                         "pricing_catalog": {"providers": {"node": dict(price, verified=verified)}}}
            doc = wp.run_real_workload_suite(providers, workloads, "eth", tier, include_multichain=False, timeout=2.0)
            return doc["providers"][0]["getlogs"]

        with mock.patch.dict(os.environ, {env: url}):
            unverified = run("paid", False)
            truthy_not_true = run("paid", "yes")
            verified = run("paid", True)
        public = run("public", True)
        self.assertEqual(unverified["est_requests_1m"], 10_000)
        self.assertIsNone(unverified["est_cost_1m_usd"])
        self.assertIsNone(truthy_not_true["est_cost_1m_usd"])
        self.assertIsNone(public["est_cost_1m_usd"], "public results are never billed at paid prices")
        self.assertEqual((verified["est_cu_1m"], verified["est_cost_1m_usd"]), (100_000.0, 0.05))
        self.assertTrue(verified["pricing_verified"])


# --------------------------------------------------------------------------------------- sanitizer
class TestSanitizerLeaks(unittest.TestCase):
    def test_percent_encoded_secret_params(self) -> None:
        cases = [
            "https://h.test/rpc?api%5Fkey=" + FAKE_KEY + "&x=1",
            "https://h.test/rpc?api%2Dkey=" + FAKE_KEY,
            "https://h.test/rpc?%74oken=" + FAKE_KEY,
            "https://h.test/rpc?q=1%26api%5Fkey%3D" + FAKE_KEY + "%26y=2",
            "https://h.test/rpc?api_key%3D" + FAKE_KEY,
            "https://h.test/rpc?u=1%2526api%255Fkey%253D" + FAKE_KEY,
            "url=https%3A%2F%2Fh.test%2Frpc%3Fapi%5Fkey%3D" + FAKE_KEY,
        ]
        for text in cases:
            out = san.sanitize_text(text)
            self.assertNotIn(FAKE_KEY, out, text)
            self.assertIn(R, out, text)
            self.assertTrue(san.contains_secret(text), text)
        for benign in ("https://h.test/p?q=%E4%B8%AD&lang=en", "rate=50%25&monkey=1", "a=b%2Ac&c=d"):
            self.assertEqual(san.sanitize_text(benign), benign)

    def test_proxy_authorization_header(self) -> None:
        cred = "Basic " + FAKE_KEY
        for text in ("Proxy-Authorization: " + cred, '{"proxy-authorization": "' + cred + '"}',
                     "proxy_authorization=" + cred):
            out = san.sanitize_text(text)
            self.assertNotIn(FAKE_KEY, out, text)
            self.assertIn(R, out)
        rec = san.sanitize_record({"headers": {"Proxy-Authorization": cred, "Accept": "application/json"}})
        self.assertEqual(rec["headers"], {"Proxy-Authorization": R, "Accept": "application/json"})

    def test_sanitize_error_text_strips_known_and_unknown_urls(self) -> None:
        known = "https://rpc.h.test/v9/" + FAKE_KEY + "?apikey=" + FAKE_KEY
        user = "us" + "er"
        text = (
            "Traceback (most recent call last):\n  urllib.error.URLError: <urlopen error for " + known + ">\n"
            "  POST /v9/" + FAKE_KEY + " failed via https://" + user + ":" + FAKE_KEY + "@other.h.test/deep/" + FAKE_KEY
            + "\n  Proxy-Authorization: Basic " + FAKE_KEY
        )
        out = san.sanitize_error_text(text, [known])
        self.assertNotIn(FAKE_KEY, out)
        self.assertNotIn("rpc.h.test", out)
        self.assertIn("<endpoint>", out)
        self.assertIn("https://other.h.test", out)
        self.assertNotIn(user + ":", out)
        self.assertEqual(san.sanitize_error_text("", [known]), "")
        self.assertNotIn(FAKE_KEY, san.sanitize_error_text("GET /x?api%5Fkey=" + FAKE_KEY))

    def test_curl_stderr_scrub_uses_error_sanitizer(self) -> None:
        url = "https://rpc.h.test/v9/" + FAKE_KEY
        out = lib._scrub_curl_stderr("curl: (6) Could not resolve host for " + url + " (proxy-authorization=" + FAKE_KEY + ")", url)
        self.assertNotIn(FAKE_KEY, out)
        self.assertNotIn("rpc.h.test", out)


class TestHttpPoolHardening(unittest.TestCase):
    def test_max_active_per_host_bounds_concurrency(self) -> None:
        lsock = socket.create_server(("127.0.0.1", 0))
        port = lsock.getsockname()[1]
        in_flight = 0
        max_seen = 0
        lock = threading.Lock()
        stop = threading.Event()
        lsock.settimeout(0.05)

        def handle_conn(conn: socket.socket) -> None:
            nonlocal in_flight, max_seen
            with conn:
                conn.settimeout(2.0)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                with lock:
                    in_flight += 1
                    if in_flight > max_seen:
                        max_seen = in_flight
                time.sleep(0.12)
                with lock:
                    in_flight -= 1
                body = b'{"jsonrpc":"2.0","id":1,"result":"0x1"}'
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )

        def accept_loop() -> None:
            while not stop.is_set():
                try:
                    c, _ = lsock.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                threading.Thread(target=handle_conn, args=(c,), daemon=True).start()

        srv_t = threading.Thread(target=accept_loop, daemon=True)
        srv_t.start()
        pool = http_pool.JsonRpcPool(max_active_per_host=2, max_active_total=2, max_idle_per_host=0)
        results: list[tuple[int | None, str, str | None, bool, float]] = []
        res_lock = threading.Lock()

        def worker() -> None:
            r = pool.post_json(f"http://127.0.0.1:{port}/", b'{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}', timeout=3.0)
            with res_lock:
                results.append(r)

        threads = [threading.Thread(target=worker) for _ in range(5)]
        try:
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5.0)
            self.assertEqual(len(results), 5)
            self.assertTrue(all(r[0] == 200 for r in results), results)
            self.assertLessEqual(max_seen, 2, f"active concurrency exceeded cap: {max_seen}")
        finally:
            stop.set()
            pool.close_all()
            lsock.close()
            srv_t.join(timeout=2.0)

    def test_absolute_deadline_enforced_across_slow_drip_chunks(self) -> None:
        lsock = socket.create_server(("127.0.0.1", 0))
        port = lsock.getsockname()[1]
        release = threading.Event()

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                # Drip 10 bytes every 0.1s; each read is under timeout=0.35s, but total exceeds deadline.
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 200\r\n\r\n")
                for _ in range(20):
                    if release.is_set():
                        break
                    try:
                        conn.sendall(b"0123456789")
                    except OSError:
                        break
                    time.sleep(0.1)

        srv_t = threading.Thread(target=serve, daemon=True)
        srv_t.start()
        pool = http_pool.JsonRpcPool()
        try:
            t0 = time.monotonic()
            status, _body, err, timed_out, _ms = pool.post_json(
                f"http://127.0.0.1:{port}/",
                b'{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}',
                timeout=0.35,
            )
            elapsed = time.monotonic() - t0
            self.assertIsNone(status)
            self.assertTrue(timed_out, f"expected timed_out=True, got err={err}")
            self.assertLess(elapsed, 1.0, f"slow drip escaped absolute deadline: {elapsed:.2f}s")
        finally:
            release.set()
            pool.close_all()
            lsock.close()
            srv_t.join(timeout=2.0)

    def test_truncated_content_length_rejected_not_200(self) -> None:
        lsock = socket.create_server(("127.0.0.1", 0))
        port = lsock.getsockname()[1]

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                # Advertise 100 bytes but close after 15 bytes.
                conn.sendall(b'HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n{"jsonrpc":"2.0')

        srv_t = threading.Thread(target=serve, daemon=True)
        srv_t.start()
        pool = http_pool.JsonRpcPool()
        try:
            status, _body, err, timed_out, _ms = pool.post_json(
                f"http://127.0.0.1:{port}/",
                b'{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}',
                timeout=2.0,
            )
            self.assertIsNone(status, "truncated response must never be returned as HTTP 200")
            self.assertFalse(timed_out)
            self.assertIsNotNone(err)
        finally:
            pool.close_all()
            lsock.close()
            srv_t.join(timeout=2.0)

    def test_close_all_generation_prevents_stale_return_to_idle(self) -> None:
        lsock = socket.create_server(("127.0.0.1", 0))
        port = lsock.getsockname()[1]
        req_seen = threading.Event()
        allow_reply = threading.Event()

        def serve() -> None:
            conn, _ = lsock.accept()
            with conn:
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = conn.recv(4096)
                    if not chunk:
                        return
                    buf += chunk
                req_seen.set()
                allow_reply.wait(3.0)
                body = b'{"jsonrpc":"2.0","id":1,"result":"0x1"}'
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n".encode()
                    + body
                )

        srv_t = threading.Thread(target=serve, daemon=True)
        srv_t.start()
        pool = http_pool.JsonRpcPool(max_idle_per_host=4)
        out: list[tuple[int | None, str, str | None, bool, float]] = []

        def worker() -> None:
            out.append(
                pool.post_json(
                    f"http://127.0.0.1:{port}/",
                    b'{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}',
                    timeout=3.0,
                )
            )

        wt = threading.Thread(target=worker)
        try:
            wt.start()
            self.assertTrue(req_seen.wait(2.0))
            pool.close_all()  # Bump generation while request is in flight.
            allow_reply.set()
            wt.join(timeout=3.0)
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0][0], 200)
            self.assertEqual(pool.idle_count(), 0, "in-flight connection from pre-close_all generation must not re-enter idle pool")
        finally:
            allow_reply.set()
            pool.close_all()
            lsock.close()
            srv_t.join(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
