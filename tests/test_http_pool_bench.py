"""Anti-false-green contracts of the shared latency benchmark: full-response timing, honest reconnects, 1+N denominator.

The wire tests run the real ``http.client`` / ``JsonRpcPool`` code over in-memory ``socketpair`` connections, so nothing here
binds a port or touches the network."""

from __future__ import annotations

import concurrent.futures
import contextlib
import http.client
import json
import pathlib
import socket
import subprocess
import sys
import threading
import time
import unittest
from typing import Callable
from unittest import mock

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "collector"))

import http_pool  # noqa: E402
import lambda_probe as lp  # noqa: E402
import probe_daemon as daemon  # noqa: E402

URL = "https://rpc.example.invalid/eth"
BODY = '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}'
OK_BODY = b'{"jsonrpc":"2.0","id":1,"result":"0x10"}'
Reply = Callable[[socket.socket, int, int], bool]  # (socket, connection number, request index) -> keep the connection


def _http(body: bytes, status: int = 200) -> bytes:
    return b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\n\r\n" % (status, len(body)) + body


def _always(payload: bytes) -> Reply:
    def reply(sock: socket.socket, _conn: int, _idx: int) -> bool:
        sock.sendall(payload)
        return True
    return reply


class _Wire:
    """HTTP/1.1 keep-alive server where every accepted connection is one end of a ``socketpair``."""

    def __init__(self, reply: Reply) -> None:
        self.reply, self.lock = reply, threading.Lock()
        self.requests: list[bytes] = []
        self.connections = 0
        self.threads: list[threading.Thread] = []

    def new_conn(self, _pool: http_pool.JsonRpcPool, _key: tuple, timeout: float) -> http.client.HTTPConnection:
        client, server = socket.socketpair()
        conn = http.client.HTTPConnection("rpc.example.invalid", timeout=timeout)
        conn.connect = lambda: setattr(conn, "sock", client)  # type: ignore[method-assign]
        with self.lock:
            self.connections += 1
            thread = threading.Thread(target=self._serve, args=(server, self.connections), daemon=True)
            self.threads.append(thread)
        thread.start()
        return conn

    def _serve(self, sock: socket.socket, conn_no: int) -> None:
        with sock, sock.makefile("rb") as rd, contextlib.suppress(OSError):
            while line := rd.readline():
                length = 0
                while line.strip():
                    name, _, value = line.partition(b":")
                    length = int(value) if name.lower() == b"content-length" else length
                    line = rd.readline()
                body = rd.read(length)
                with self.lock:
                    idx = len(self.requests)
                    self.requests.append(body)
                if not self.reply(sock, conn_no, idx):
                    return


class _WireCase(unittest.TestCase):
    def wire(self, reply: Reply) -> _Wire:
        wire = _Wire(reply)
        for patcher in (mock.patch.object(http_pool.JsonRpcPool, "_new_conn", lambda *args: wire.new_conn(*args)),
                        mock.patch.object(daemon, "BENCH_PACE_SECS", 0)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(lambda: [t.join(timeout=2.0) for t in wire.threads])
        self.addCleanup(http_pool.close_all)
        return wire

    def pool(self) -> http_pool.JsonRpcPool:
        pool = http_pool.JsonRpcPool()
        self.addCleanup(pool.close_all)
        return pool


class TestPoolTiming(_WireCase):
    def test_slow_response_body_is_timed_to_the_last_byte(self) -> None:
        def reply(sock: socket.socket, _conn: int, _idx: int) -> bool:
            payload = _http(OK_BODY)
            sock.sendall(payload[:-10])  # headers and most of the body arrive at once: TTFB stays near zero
            time.sleep(0.15)
            sock.sendall(payload[-10:])
            return True

        self.wire(reply)
        status, raw, rtt_ms, reused = self.pool().post_json_with_meta(URL, BODY.encode())
        self.assertEqual((status, raw, reused), (200, OK_BODY.decode(), False))
        self.assertGreaterEqual(rtt_ms, 150.0)
        res = daemon.run_http_pool_bench(URL, BODY, 2)
        self.assertEqual(len(res["raw_samples_ms"]), 2)
        self.assertTrue(all(ms >= 150.0 for ms in res["raw_samples_ms"]), res["raw_samples_ms"])

    def _stale_then_fresh(self) -> _Wire:
        """Connection 1 answers once, then swallows the next request for 150 ms and drops; reconnects need 50 ms."""
        def reply(sock: socket.socket, conn: int, idx: int) -> bool:
            if conn == 1 and idx > 0:
                time.sleep(0.15)
                return False
            if conn > 1:
                time.sleep(0.05)
            sock.sendall(_http(OK_BODY))
            return True
        return self.wire(reply)

    def test_stale_socket_reconnect_never_resets_t0(self) -> None:
        wire, pool = self._stale_then_fresh(), self.pool()
        self.assertFalse(pool.post_json_with_meta(URL, BODY.encode())[3])
        status, raw, rtt_ms, reused = pool.post_json_with_meta(URL, BODY.encode())
        self.assertEqual((status, raw, reused), (200, OK_BODY.decode(), False), "a reconnected request is not a reuse")
        self.assertGreaterEqual(rtt_ms, 199.0, "the dropped attempt (150 ms) and the retry (50 ms) are one request")
        self.assertEqual((wire.connections, len(wire.requests)), (2, 3))
        self.assertTrue(pool.post_json_with_meta(URL, BODY.encode())[3])

    def test_post_json_keeps_its_shape_and_counts_the_retry(self) -> None:
        self._stale_then_fresh()
        pool = self.pool()
        pool.post_json(URL, BODY.encode())
        status, raw, err_kind, timed_out, latency = pool.post_json(URL, BODY.encode())
        self.assertEqual((status, raw, err_kind, timed_out), (200, OK_BODY.decode(), None, False))
        self.assertGreaterEqual(latency, 199.0)

    def test_retry_stays_inside_the_original_deadline(self) -> None:
        def reply(sock: socket.socket, conn: int, idx: int) -> bool:
            if conn == 1 and idx == 0:
                sock.sendall(_http(OK_BODY))
                return True
            time.sleep(0.15)
            return False if conn == 1 else (sock.sendall(_http(OK_BODY)) or True)

        self.wire(reply)
        pool = self.pool()
        pool.post_json_with_meta(URL, BODY.encode())
        status, kind, rtt_ms, _reused = pool.post_json_with_meta(URL, BODY.encode(), timeout=0.2)
        self.assertEqual((status, kind), (None, "timeout"))
        self.assertTrue(190.0 <= rtt_ms < 290.0, rtt_ms)

    def test_body_cap_is_exactly_4_mib_and_never_yields_a_truncated_answer(self) -> None:
        cap = 4 * 1024 * 1024
        self.assertEqual((http_pool.BENCH_TIMEOUT_SECS, http_pool.BENCH_MAX_BODY_BYTES), (12.0, cap))
        frame = b'{"jsonrpc":"2.0","id":1,"result":"%s"}'
        for size, want in ((cap, 200), (cap + 1, None)):
            with self.subTest(size=size):
                body = frame % (b"a" * (size - len(frame) + 2))
                self.assertEqual(len(body), size)
                self.wire(_always(_http(body)))
                status, raw, _rtt, _reused = self.pool().post_json_with_meta(URL, BODY.encode())
                self.assertEqual((status, len(raw) if status else raw), (want, size if want else "response_too_large"))

    def test_response_finished_after_the_deadline_is_a_timeout_even_if_complete(self) -> None:
        for total_secs, reusable, ok in ((12.0, True, True), (12.3009, True, False), (12.3009, False, False)):
            with self.subTest(total_secs=total_secs, reusable=reusable):
                clock, conn, pool = mock.Mock(), mock.Mock(), self.pool()
                clock.monotonic.return_value = 1000.0

                def roundtrip(*_a, _clock=clock, _secs=total_secs, _reusable=reusable, **_k):
                    _clock.monotonic.return_value = 1000.0 + _secs
                    return 200, OK_BODY, _reusable, False

                with mock.patch.object(http_pool, "time", clock), mock.patch.object(pool, "_new_conn", return_value=conn), \
                     mock.patch.object(pool, "_roundtrip", side_effect=roundtrip):
                    status, raw, rtt_ms, _reused = pool.post_json_with_meta(URL, BODY.encode())
                self.assertEqual((status, raw), (200, OK_BODY.decode()) if ok else (None, "timeout"))
                self.assertAlmostEqual(rtt_ms, total_secs * 1000.0, places=3)
                self.assertEqual((pool.idle_count(), conn.close.called), (1, False) if ok else (0, True))

    def test_trickled_chunk_trailer_past_the_deadline_never_becomes_a_sample(self) -> None:
        def reply(sock: socket.socket, _conn: int, idx: int) -> bool:
            # The whole JSON answer arrives at once; only the trailer section after the last chunk may still drag on.
            sock.sendall(b"HTTP/1.1 200 X\r\nTransfer-Encoding: chunked\r\n\r\n%x\r\n%s\r\n0\r\n" % (len(OK_BODY), OK_BODY))
            for byte in b"X:" if idx == 1 else b"":  # every byte restarts the socket timeout: no single recv ever expires
                time.sleep(0.2)
                sock.sendall(bytes([byte]))
            sock.sendall(b"1\r\n\r\n" if idx == 1 else b"\r\n")
            return True

        real = http_pool.JsonRpcPool.post_json_with_meta
        wire = self.wire(reply)
        with mock.patch.object(http_pool.JsonRpcPool, "post_json_with_meta",
                               lambda pool, *a, **k: real(pool, *a, timeout=0.3, **k)):
            res = daemon.run_http_pool_bench(URL, BODY, 3)
        self.assertEqual((res["attempted_count"], res["success_count"], res["error"]), (4, 3, "transport:timeout"))
        self.assertEqual((res["reused_count"], res["reconnected_count"], len(res["raw_samples_ms"])), (1, 1, 1))
        self.assertLess(res["raw_samples_ms"][0], 300.0)
        self.assertEqual((wire.connections, len(wire.requests)), (2, 4), "the late connection is closed, never pooled")

    def test_bench_uses_the_hard_limits_unchanged(self) -> None:
        with mock.patch.object(http_pool.JsonRpcPool, "post_json_with_meta", autospec=True,
                               return_value=(200, OK_BODY.decode(), 5.0, True)) as post, \
             mock.patch.object(daemon, "BENCH_PACE_SECS", 0):
            daemon.run_http_pool_bench(URL, BODY, 2)
        for call in post.call_args_list:
            self.assertEqual((call.args[1:], set(call.kwargs)), ((URL, BODY.encode()), {"user_agent"}))


class TestBenchPrimitive(_WireCase):
    def _run(self, seq: list[tuple], count: int = 3) -> dict:
        feed = iter(seq)
        with mock.patch.object(daemon, "BENCH_PACE_SECS", 0):
            res = daemon.run_http_pool_bench(URL, BODY, count, rpc_fn=lambda *_a: next(feed))
        self.assertIsNone(next(feed, None), "every scripted request must have been sent")
        self.assertEqual(res["success_count"] + res["failure_count"], res["attempted_count"])
        self.assertEqual(sum(res["http_codes"].values()), res["attempted_count"])
        self.assertEqual(sum(res["error_breakdown"].values()), res["failure_count"])
        return res

    def test_failed_warmup_enters_the_denominator(self) -> None:
        res = self._run([(False, None, "http_503", 5.0)] + [(True, "0x1", None, 20.04)] * 3)
        self.assertEqual((res["attempted_count"], res["success_count"], res["success_rate"]), (4, 3, 0.75))
        self.assertEqual((res["ok"], res["warmup_ok"], res["error"]), (False, False, "http_503"))
        self.assertEqual(res["raw_samples_ms"], [20.0, 20.0, 20.0])
        self.assertEqual(res["http_codes"], {"200": 3, "503": 1})

    def test_warmup_latency_is_never_a_sample(self) -> None:
        res = self._run([(True, "0x1", None, 900.0)] + [(True, "0x1", None, 20.0)] * 3)
        self.assertEqual((res["ok"], res["warmup_ok"], res["raw_samples_ms"]), (True, True, [20.0] * 3))

    def test_partial_success_keeps_its_valid_samples(self) -> None:
        res = self._run([(True, "0x1", None, 50.0), (True, "0x1", None, 21.0), (False, None, "jsonrpc_error:-32005", 1.0),
                         (False, None, "transport:timeout", 12000.0)])
        self.assertEqual((res["ok"], res["attempted_count"], res["success_count"]), (False, 4, 2))
        self.assertEqual(res["raw_samples_ms"], [21.0], "failures neither discard good samples nor add their own time")
        self.assertEqual(res["error_breakdown"], {"jsonrpc_error:-32005": 1, "transport:timeout": 1})
        self.assertEqual(res["http_codes"], {"200": 3, "000": 1})

    def test_reconnected_request_counts_as_success_but_not_as_warm_sample(self) -> None:
        res = self._run([(True, "0x1", None, 80.0, False), (True, "0x1", None, 20.0, True),
                         (True, "0x1", None, 300.0, False), (True, "0x1", None, 22.0)])
        self.assertEqual((res["ok"], res["success_count"]), (True, 4))
        self.assertEqual((res["reused_count"], res["reconnected_count"]), (2, 1))
        self.assertEqual(res["raw_samples_ms"], [20.0, 22.0])

    def test_reused_count_only_counts_successes_on_the_warm_connection(self) -> None:
        res = self._run([(True, "0x1", None, 50.0, False), (True, "0x1", None, 21.0, True), (False, None, "http_429", 1.0, True),
                         (False, None, "transport:timeout", 9.0, False)])
        self.assertEqual((res["success_count"], res["reused_count"], res["reconnected_count"], res["raw_samples_ms"]),
                         (2, 1, 1, [21.0]))
        res = self._run([(False, None, "http_429", 5.0, False)] + [(False, None, "http_429", 1.0, True)] * 3)
        self.assertEqual((res["success_count"], res["reused_count"], res["reconnected_count"]), (0, 0, 0))

    def test_reconnect_on_the_wire_is_excluded_from_warm_samples(self) -> None:
        def reply(sock: socket.socket, conn: int, idx: int) -> bool:
            if conn == 1 and idx == 2:
                return False  # the server drops the idle connection under the second measured request
            sock.sendall(_http(OK_BODY))
            return True

        wire = self.wire(reply)
        res = daemon.run_http_pool_bench(URL, BODY, 3)
        self.assertEqual((res["ok"], res["attempted_count"], res["success_count"]), (True, 4, 4))
        self.assertEqual((res["reused_count"], res["reconnected_count"], len(res["raw_samples_ms"])), (2, 1, 2))
        self.assertEqual((wire.connections, set(wire.requests)), (2, {BODY.encode()}))

    def test_only_http_200_with_a_valid_result_is_a_success(self) -> None:
        for status in (201, 202, 206, 429, 503):
            with self.subTest(status=status):
                self.wire(_always(_http(OK_BODY, status)))
                res = daemon.run_http_pool_bench(URL, BODY, 2)
                self.assertEqual((res["success_count"], res["raw_samples_ms"], res["error"]), (0, [], f"http_{status}"))
                self.assertEqual(res["http_codes"], {str(status): 3})
                self.assertEqual(daemon._rpc_post(URL, "eth_blockNumber", [])[:3], (False, None, f"http_{status}"))
                http_pool.close_all()
        for body, err in ((b'{"jsonrpc":"2.0","id":1,"result":null}', "null_result"), (b"", "empty_body"),
                          (b'{"jsonrpc":"2.0","id":1,"error":{"code":-32005}}', "jsonrpc_error:-32005")):
            with self.subTest(err=err):
                self.wire(_always(_http(body)))
                res = daemon.run_http_pool_bench(URL, BODY, 2)
                self.assertEqual((res["success_count"], res["raw_samples_ms"], res["error"]), (0, [], err))

    def test_json_parsing_is_not_network_latency(self) -> None:
        real = daemon.lib.parse_and_validate_jsonrpc

        def slow_parse(raw: str):
            time.sleep(0.2)
            return real(raw)

        self.wire(_always(_http(OK_BODY)))
        with mock.patch.object(daemon.lib, "parse_and_validate_jsonrpc", side_effect=slow_parse):
            res = daemon.run_http_pool_bench(URL, BODY, 2)
        self.assertTrue(res["ok"] and all(ms < 150.0 for ms in res["raw_samples_ms"]), res)

    def test_parallel_benches_of_one_host_keep_their_own_warm_connection(self) -> None:
        wire = self.wire(_always(_http(OK_BODY)))
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _i: daemon.run_http_pool_bench(URL, BODY, 5), range(12)))
        self.assertEqual({(r["reused_count"], r["reconnected_count"], len(r["raw_samples_ms"])) for r in results}, {(5, 0, 5)})
        self.assertEqual((wire.connections, len(wire.requests)), (12, 72))

    def test_sends_one_warmup_plus_n_paced_requests(self) -> None:
        for count, measured in ((0, 2), (1, 2), (3, 3), (10, 10)):
            with self.subTest(count=count), mock.patch.object(daemon.time, "sleep") as sleep:
                calls: list[tuple] = []
                res = daemon.run_http_pool_bench(URL, BODY, count,
                                                 rpc_fn=lambda *a: calls.append(a) or (True, "0x1", None, 9.0))
                self.assertEqual((len(calls), res["attempted_count"]), (1 + measured, 1 + measured))
                self.assertEqual(calls[0], (URL, "eth_blockNumber", []))
                self.assertEqual([c.args[0] for c in sleep.call_args_list], [0.35] * (measured - 1))

    def test_daemon_and_lambda_share_one_primitive_without_curl(self) -> None:
        with mock.patch.object(daemon, "run_http_pool_bench", return_value={"marker": 1}) as shared:
            self.assertEqual(daemon._default_bench(URL, BODY, 3), {"marker": 1})
            self.assertEqual(lp._stdlib_bench(URL, BODY, 3), {"marker": 1})
        self.assertEqual([c.args for c in shared.call_args_list], [(URL, BODY, 3)] * 2)
        self.wire(_always(_http(OK_BODY)))
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("ranked path must not spawn curl")):
            res = daemon._default_bench(URL, BODY, 2)
        self.assertEqual((res["ok"], res["transport"]), (True, "http_pool"))

    def test_refused_bench_sends_nothing_and_claims_no_attempt(self) -> None:
        wire = self.wire(_always(_http(OK_BODY)))
        for url, body, err in (("http://rpc.example.invalid/", BODY, "plaintext_endpoint_forbidden"),
                               (URL, "{}", "invalid_request_body"), (URL, "[1]", "invalid_request_body"),
                               (URL, "nope", "invalid_request_body")):
            res = daemon.run_http_pool_bench(url, body, 3)
            self.assertEqual((res["ok"], res["error"], res["attempted_count"], res["success_count"], res["raw_samples_ms"]),
                             (False, err, 0, 0, []))
        self.assertEqual(wire.requests, [])

    def test_transport_exception_is_a_counted_failure(self) -> None:
        def rpc(*_a):
            raise http.client.IncompleteRead(b"partial")
        with mock.patch.object(daemon, "BENCH_PACE_SECS", 0):
            res = daemon.run_http_pool_bench(URL, BODY, 2, rpc_fn=rpc)
        self.assertEqual((res["attempted_count"], res["success_count"], res["error"]), (3, 0, "transport:IncompleteRead"))
        self.assertEqual(json.loads(json.dumps(res, allow_nan=False)), res)


if __name__ == "__main__":
    unittest.main()
