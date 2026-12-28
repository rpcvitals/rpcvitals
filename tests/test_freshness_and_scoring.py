#!/usr/bin/env python3
"""Offline tests for the barrier-free freshness engine (HTTP + WS newHeads) and the 6-dim scoring."""

from __future__ import annotations

import contextlib
import json
import pathlib
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "collector"))

import freshness_engine as fe  # noqa: E402
import scoring  # noqa: E402

BLOCK_PERIOD = 0.03
SLOW_SLEEP = 0.35  # longer than RACE_SECS: the race must abort it, never wait for it
RACE_SECS = 0.25
SHORT_RACE_SECS = 0.1
POLL_SECS = 0.015
FAST_BACKOFF = 0.01


class _QuietServerMixin:
    daemon_threads = True
    block_on_close = False

    def handle_error(self, request, client_address):  # noqa: D401 - silence aborted sockets
        pass


class _MockRpcServer(_QuietServerMixin, ThreadingHTTPServer):
    pass


class _MockRpcHandler(BaseHTTPRequestHandler):
    """``/fast`` advances one block every 30 ms, ``/slow`` parks 350 ms (released at tearDown), ``/err`` is
    HTTP 200 + error."""

    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(length) or b"{}")
        head = 1000 + int((time.monotonic() - self.server.t0) / BLOCK_PERIOD)
        if self.path == "/slow":
            self.server.slow_gate.wait(SLOW_SLEEP)
        if self.path == "/err":
            reply = {"jsonrpc": "2.0", "id": req.get("id"), "result": "0x99999", "error": {"code": -32005}}
        elif req.get("method") == "eth_getBlockByNumber":
            blk = int(req["params"][0], 16)
            reply = {"jsonrpc": "2.0", "id": req.get("id"), "result": {"number": hex(blk), "timestamp": hex(blk)}}
        else:
            reply = {"jsonrpc": "2.0", "id": req.get("id"), "result": hex(head)}
        body = json.dumps(reply).encode()
        with contextlib.suppress(OSError):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)


class _MockWsServer(_QuietServerMixin, socketserver.ThreadingTCPServer):
    allow_reuse_address = True


class _MockWsHandler(socketserver.BaseRequestHandler):
    """Minimal RFC 6455 server: upgrade, ack eth_subscribe, ping, push heads, then close. Each connection
    records its client frames in ``server.sessions`` as ``(frames, done_event)``."""

    def _read_frame(self, buf: bytearray) -> dict | None:
        while True:
            dec = fe.decode_ws_frame(bytes(buf))
            if dec is not None:
                del buf[: dec[1]]
                return dec[0]
            chunk = self.request.recv(65536)
            if not chunk:
                return None
            buf += chunk

    def _send(self, payload: bytes, opcode: int = fe.OP_TEXT) -> None:
        self.request.sendall(fe.encode_ws_frame(payload, opcode, masked=False))

    def handle(self):
        srv, frames, done = self.server, [], threading.Event()
        with srv.lock:
            srv.sessions.append((frames, done))
        self.request.settimeout(3.0)
        try:
            with contextlib.suppress(OSError):
                self._serve(srv, frames)
        finally:
            done.set()

    def _serve(self, srv, frames: list) -> None:
        raw = b""
        while b"\r\n\r\n" not in raw:
            chunk = self.request.recv(4096)
            if not chunk:
                return
            raw += chunk
        hdrs = {}
        for line in raw.decode("latin-1").split("\r\n")[1:]:
            key, _, val = line.partition(":")
            hdrs[key.strip().lower()] = val.strip()
        accept = fe.ws_accept_key(hdrs["sec-websocket-key"])
        self.request.sendall(
            ("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
             f"Sec-WebSocket-Accept: {accept}\r\n\r\n").encode()
        )
        buf = bytearray()
        frames.append(self._read_frame(buf))
        self._send(b'{"jsonrpc":"2.0","id":1,"result":"0xfeed"}')
        self._send(b"hb", fe.OP_PING)
        for _ in range(srv.heads_per_conn):
            with srv.lock:
                srv.next_block += 1
                blk = srv.next_block
            note = {"jsonrpc": "2.0", "method": "eth_subscription",
                    "params": {"subscription": "0xfeed", "result": {"number": hex(blk)}}}
            self._send(json.dumps(note).encode())
            srv.stop_heads.wait(srv.head_gap)
        frames.append(self._read_frame(buf))  # pong
        self._send(struct.pack("!H", 1000), fe.OP_CLOSE)
        frames.append(self._read_frame(buf))  # close echo


def _start(server) -> threading.Thread:
    th = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    th.start()
    return th


class _ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rpc = _MockRpcServer(("127.0.0.1", 0), _MockRpcHandler)
        cls.rpc.t0 = time.monotonic()
        cls.rpc_thread = _start(cls.rpc)
        cls.base = f"http://127.0.0.1:{cls.rpc.server_address[1]}"

    def setUp(self):
        self.rpc.slow_gate = threading.Event()

    def tearDown(self):
        self.rpc.slow_gate.set()  # release any parked /slow handler instantly

    @classmethod
    def tearDownClass(cls):
        cls.rpc.shutdown()
        cls.rpc.server_close()
        cls.rpc_thread.join(timeout=2)


class TestBarrierFreeHttpRace(_ServerCase):
    def test_fast_provider_not_blocked_by_slow_one(self):
        providers = [("Fast", f"{self.base}/fast"), ("Slow", f"{self.base}/slow"), ("Broken", f"{self.base}/err")]
        t0 = time.monotonic()
        out = fe.run_async_freshness_race(providers, duration_secs=RACE_SECS, interval_secs=POLL_SECS,
                                          request_timeout=0.45)
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, RACE_SECS + 1.5 + 2.5, "deadline abort + join budget must bound the race")
        stats = out["provider_stats"]
        self.assertGreaterEqual(stats["Fast"]["polls"], 4)
        self.assertGreaterEqual(stats["Fast"]["new_blocks_seen"], 3)
        self.assertLessEqual(stats["Slow"]["polls"], 2)
        self.assertEqual(out["transport"], "http")
        self.assertGreaterEqual(out["init_max_block"], 1000)

        fast_blocks = [b for b in out["blocks"] if any(r["provider"] == "Fast" for r in b["rankings"])]
        self.assertGreaterEqual(len(fast_blocks), 3)
        self.assertEqual(len({b["block"] for b in fast_blocks}), len(fast_blocks))
        self.assertTrue(all(b["block"] > out["init_max_block"] for b in out["blocks"]))
        self.assertTrue(any(b["slot_timestamp"] == b["block"] for b in fast_blocks), "slot ts via ref provider")
        self.assertEqual(stats["Fast"]["first_seen_blocks"], len(fast_blocks))
        self.assertEqual(stats["Fast"]["arrivals_via"]["http"], len(fast_blocks))

        # NR-07: HTTP 200 carrying "error" never counts as a block, every poll is an error.
        self.assertFalse(any(r["provider"] == "Broken" for b in out["blocks"] for r in b["rankings"]))
        self.assertGreaterEqual(stats["Broken"]["polls"], 1)
        self.assertEqual(stats["Broken"]["errors"], stats["Broken"]["polls"])
        self.assertEqual(stats["Broken"]["ok_polls"], 0)
        self.assertEqual(set(stats["Broken"]["error_kinds"]), {"jsonrpc_error:-32005"})

        self.assertNotIn("127.0.0.1", json.dumps(out), "endpoints must never leak into the report")

    def test_session_rejects_error_payload_and_keeps_alive(self):
        session = fe.JsonRpcHttpSession(f"{self.base}/err", timeout=2.0)
        try:
            res, err, rtt = session.call(fe.BLOCK_NUMBER_BODY)
            self.assertIsNone(res)
            self.assertEqual(err, "jsonrpc_error:-32005")
            self.assertGreaterEqual(rtt, 0.0)
        finally:
            session.close()
        ok = fe.JsonRpcHttpSession(f"{self.base}/fast", timeout=2.0)
        try:
            first, _, _ = ok.call(fe.BLOCK_NUMBER_BODY)
            conn = ok.conn
            second, err2, _ = ok.call(fe.BLOCK_NUMBER_BODY)
            self.assertIsNone(err2)
            self.assertIs(ok.conn, conn, "keep-alive connection must be reused")
            self.assertGreaterEqual(int(second, 16), int(first, 16))
        finally:
            ok.close()

    def test_invalid_mode_and_endpoint(self):
        with self.assertRaises(ValueError):
            fe.run_async_freshness_race([("A", f"{self.base}/fast")], mode="grpc")
        with self.assertRaises(ValueError):
            fe.JsonRpcHttpSession("ftp://127.0.0.1/x")
        with self.assertRaises(ValueError):
            fe.run_async_freshness_race([("A", f"{self.base}/fast")], ssh_host="-oProxyCommand=x")
        self.assertEqual(fe.derive_ws_url("https://h.test/v1"), "wss://h.test/v1")
        self.assertEqual(fe.derive_ws_url("http://h.test:8545"), "ws://h.test:8545")

    def test_tls_context_is_tls13_and_verifying(self):
        import ssl

        ctx = fe.tls13_context()
        self.assertEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_3)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_remote_script_runs_in_single_python_process(self):
        kwargs = {"providers": [["Fast", f"{self.base}/fast"]], "duration_secs": max(SHORT_RACE_SECS, 0.35),
                  "interval_secs": POLL_SECS, "mode": "http", "ws_providers": None, "ref_url": None,
                  "request_timeout": 2.0, "reconnect_backoff_secs": FAST_BACKOFF}
        proc = subprocess.run([sys.executable, "-"], input=fe.build_remote_script(kwargs), capture_output=True,
                              text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
        doc = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertGreaterEqual(doc["provider_stats"]["Fast"]["polls"], 4)

    def test_ssh_host_mode_uses_one_stdin_driven_call(self):
        # Spawn-boundary shim instead of a fresh ``ssh`` file on PATH: macOS security-scans every newly written
        # executable on first exec (~0.4 s). The real ``python3 -`` still runs the stdin-shipped program.
        real_run, calls = subprocess.run, []

        def fake_ssh(argv, **kwargs):
            calls.append(list(argv))
            return real_run([sys.executable, "-"], **kwargs)

        with mock.patch.object(fe.subprocess, "run", side_effect=fake_ssh):
            out = fe.run_async_freshness_race([("Fast", f"{self.base}/fast")], duration_secs=max(SHORT_RACE_SECS, 0.35),
                                              interval_secs=POLL_SECS, ssh_host="probe-test", request_timeout=2.0,
                                              reconnect_backoff_secs=FAST_BACKOFF)
        self.assertEqual(len(calls), 1, "one SSH handshake per race")
        self.assertEqual(calls[0][0], "ssh")
        argv = " ".join(calls[0])
        self.assertEqual(out.get("executed_on"), "remote", out.get("error"))
        self.assertGreaterEqual(out["provider_stats"]["Fast"]["polls"], 4)
        self.assertIn("BatchMode=yes", argv)
        self.assertNotIn("127.0.0.1", argv, "endpoints must travel over stdin, not argv")

class TestWsFrames(unittest.TestCase):
    def test_short_frame_roundtrip_masked_and_unmasked(self):
        for masked in (True, False):
            raw = fe.encode_ws_frame(b"hello", masked=masked)
            self.assertEqual(raw[1] & 0x7F, 5)
            self.assertEqual(bool(raw[1] & 0x80), masked)
            frame, used = fe.decode_ws_frame(raw)
            self.assertEqual(used, len(raw))
            self.assertEqual((frame["fin"], frame["opcode"], frame["masked"]), (True, fe.OP_TEXT, masked))
            self.assertEqual(frame["payload"], b"hello")

    def test_masking_is_applied_on_the_wire(self):
        raw = fe.encode_ws_frame(b"A" * 32, masked=True)
        self.assertNotIn(b"A" * 32, raw)

    def test_extended_126_and_127_lengths(self):
        for size, marker, hdr in ((300, 126, 4), (70000, 127, 10)):
            payload = bytes(range(256)) * (size // 256) + b"x" * (size % 256)
            raw = fe.encode_ws_frame(payload, opcode=fe.OP_BINARY, masked=False)
            self.assertEqual(raw[1] & 0x7F, marker)
            self.assertEqual(len(raw), hdr + size)
            frame, used = fe.decode_ws_frame(raw + b"tail")
            self.assertEqual(used, hdr + size)
            self.assertEqual(frame["payload"], payload)
            masked = fe.encode_ws_frame(payload, opcode=fe.OP_BINARY, masked=True)
            self.assertEqual(len(masked), hdr + 4 + size)
            self.assertEqual(fe.decode_ws_frame(masked)[0]["payload"], payload)

    def test_boundary_125_stays_short(self):
        raw = fe.encode_ws_frame(b"z" * 125, masked=False)
        self.assertEqual(raw[1], 125)
        self.assertEqual(fe.encode_ws_frame(b"z" * 126, masked=False)[1], 126)

    def test_ping_pong_close_opcodes(self):
        for op in (fe.OP_PING, fe.OP_PONG, fe.OP_CLOSE):
            frame, _ = fe.decode_ws_frame(fe.encode_ws_frame(b"\x03\xe8", opcode=op))
            self.assertEqual(frame["opcode"], op)
            self.assertEqual(frame["payload"], b"\x03\xe8")

    def test_incomplete_input_returns_none(self):
        raw = fe.encode_ws_frame(b"x" * 300, masked=True)
        for cut in (0, 1, 3, 7, len(raw) - 1):
            self.assertIsNone(fe.decode_ws_frame(raw[:cut]))

    def test_protocol_violations_raise(self):
        with self.assertRaises(ValueError):
            fe.decode_ws_frame(bytes([0x80 | 0x40 | fe.OP_TEXT, 0]))  # RSV1 without extension
        with self.assertRaises(ValueError):
            fe.decode_ws_frame(bytes([fe.OP_PING, 0]))  # fragmented control frame
        with self.assertRaises(ValueError):
            fe.decode_ws_frame(bytes([0x80 | fe.OP_PING, 126]) + struct.pack("!H", 200) + b"p" * 200)
        with self.assertRaises(ValueError):
            fe.decode_ws_frame(bytes([0x80 | fe.OP_BINARY, 127]) + struct.pack("!Q", 1 << 63))

    def test_accept_key_rfc_example(self):
        self.assertEqual(fe.ws_accept_key("dGhlIHNhbXBsZSBub25jZQ=="), "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")


class TestWssNewHeadsClient(unittest.TestCase):
    def setUp(self):
        self.srv = _MockWsServer(("127.0.0.1", 0), _MockWsHandler)
        self.srv.lock, self.srv.next_block, self.srv.sessions = threading.Lock(), 0x100, []
        self.srv.heads_per_conn, self.srv.head_gap, self.srv.stop_heads = 3, 0.005, threading.Event()
        self.thread = _start(self.srv)
        self.url = f"ws://127.0.0.1:{self.srv.server_address[1]}/"

    def tearDown(self):
        self.srv.stop_heads.set()  # cut any in-flight head-gap wait short
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=2)

    def test_subscribe_heads_ping_close_and_reconnect(self):
        got: list[int] = []
        reconnected = threading.Event()  # head #4 can only arrive on the second session

        def on_head(_p, blk, *_rest):
            got.append(blk)
            if len(got) > self.srv.heads_per_conn:
                reconnected.set()

        client = fe.WssNewHeadsClient("W", self.url, on_head, timeout=2.0, max_backoff=0.25,
                                      reconnect_backoff_secs=FAST_BACKOFF)
        client.start()
        self.assertTrue(reconnected.wait(8.0), "client never reconnected after the server close")
        client.stop()
        client.join(timeout=3.0)
        self.assertFalse(client.is_alive(), "client thread must not linger after stop()")
        self.assertGreaterEqual(client.heads, 3)
        self.assertEqual(got[:3], [0x101, 0x102, 0x103])
        self.assertGreaterEqual(client.pongs_sent, 1)
        self.assertGreaterEqual(client.disconnects, 1)
        self.assertGreaterEqual(client.connects, 2)
        self.assertEqual(client.errors, 0, client.error_kinds)
        self.assertIsNotNone(client.first_frame_ts)
        self.assertIsNotNone(client.first_head_ts)
        frames, done = self.srv.sessions[0]
        self.assertTrue(done.wait(3.0), "first session never finished its close handshake")
        sub, pong, close = frames[:3]
        self.assertTrue(sub["masked"])
        self.assertEqual(json.loads(sub["payload"])["params"], ["newHeads"])
        self.assertEqual((pong["opcode"], pong["payload"]), (fe.OP_PONG, b"hb"))
        self.assertEqual((close["opcode"], close["payload"]), (fe.OP_CLOSE, struct.pack("!H", 1000)))

    def test_race_ws_mode_records_push_arrivals(self):
        self.srv.heads_per_conn, self.srv.head_gap = 12, 0.007
        out = fe.run_async_freshness_race([], duration_secs=SHORT_RACE_SECS, interval_secs=POLL_SECS, mode="ws",
                                          ws_providers=[("W", self.url)], request_timeout=2.0,
                                          reconnect_backoff_secs=FAST_BACKOFF)
        stats = out["provider_stats"]["W"]
        self.assertEqual(out["transport"], "ws")
        self.assertGreaterEqual(stats["ws_heads"], 5)
        self.assertGreaterEqual(stats["new_blocks_seen"], 3)
        self.assertEqual(stats["arrivals_via"]["ws"], stats["new_blocks_seen"])
        self.assertEqual(stats["polls"], 0)
        self.assertIsNotNone(stats["ws_handshake_ms"])
        self.assertTrue(all(r["req_rtt_ms"] == 0.0 for b in out["blocks"] for r in b["rankings"]))

    def test_bad_handshake_counts_error(self):
        dead = socket.socket()
        dead.bind(("127.0.0.1", 0))
        port = dead.getsockname()[1]
        dead.close()
        failed = threading.Event()

        class _Client(fe.WssNewHeadsClient):
            def _note_error(self, kind):
                super()._note_error(kind)
                failed.set()

        client = _Client("W", f"ws://127.0.0.1:{port}/", lambda *_a: None, timeout=0.5, max_backoff=0.25,
                         reconnect_backoff_secs=FAST_BACKOFF)
        client.start()
        self.assertTrue(failed.wait(5.0), "refused handshake must be recorded as an error")
        client.stop()
        client.join(timeout=2.0)
        self.assertFalse(client.is_alive())
        self.assertGreaterEqual(client.errors, 1)
        self.assertEqual(client.heads, 0)
        self.assertEqual(client.disconnects, 0, "never-established sessions are errors, not disconnects")

    def test_slow_handshake_stop_exits_promptly_without_thread_leak(self):
        # Accept TCP connection and stall forever during HTTP/WS upgrade handshake.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        accepted = threading.Event()
        release = threading.Event()

        def _stall_server():
            try:
                conn, _ = listener.accept()
                accepted.set()
                release.wait(5.0)
                conn.close()
            except OSError:
                pass
            finally:
                listener.close()

        srv_thread = threading.Thread(target=_stall_server, daemon=True)
        srv_thread.start()
        try:
            client = fe.WssNewHeadsClient(
                "Slow", f"ws://127.0.0.1:{port}/", lambda *_a: None,
                timeout=10.0, max_backoff=1.0, reconnect_backoff_secs=FAST_BACKOFF,
            )
            client.start()
            self.assertTrue(accepted.wait(3.0), "client never connected to slow handshake server")
            t0 = time.monotonic()
            client.stop()
            client.join(timeout=1.5)
            elapsed = time.monotonic() - t0
            self.assertFalse(client.is_alive(), "slow-handshake client must exit promptly on stop()")
            self.assertLess(elapsed, 1.5)
        finally:
            release.set()
            srv_thread.join(timeout=2.0)

    def test_read_loop_rejects_oversized_buffer_fail_closed(self):
        class _FakeSock:
            def __init__(self, chunks):
                self._chunks = list(chunks)

            def recv(self, _n):
                return self._chunks.pop(0) if self._chunks else b""

        client = fe.WssNewHeadsClient("W", self.url, lambda *_a: None, timeout=1.0)
        # An incomplete WS frame header claiming 16 MiB payload plus chunks pushing buffer over WS_MAX_BUF_BYTES.
        orig_cap = fe.WS_MAX_BUF_BYTES
        try:
            fe.WS_MAX_BUF_BYTES = 1024
            # Unmasked server frame header: FIN=1, TEXT, 16-bit len=2048 -> decode_ws_frame returns None (needs more)
            hdr = bytes([0x81, 126]) + struct.pack("!H", 2048)
            fake = _FakeSock([hdr + b"a" * 600, b"b" * 600])
            with self.assertRaises(fe.WsProtocolError) as ctx:
                client._read_loop(fake, bytearray())
            self.assertEqual(str(ctx.exception), "ws_buffer_too_large")
        finally:
            fe.WS_MAX_BUF_BYTES = orig_cap

    def test_zombie_worker_cap_blocks_unbounded_spawning(self):
        blocker = threading.Event()
        fake_zombies = [threading.Thread(target=blocker.wait, args=(5.0,), daemon=True) for _ in range(fe.MAX_ZOMBIE_WORKERS)]
        for t in fake_zombies:
            t.start()
        try:
            with fe._ZOMBIE_WORKERS_LOCK:
                fe._ZOMBIE_WORKERS.extend(fake_zombies)
            out = fe.run_async_freshness_race(
                [], duration_secs=0.05, interval_secs=0.02, mode="ws",
                ws_providers=[("W", self.url)], request_timeout=0.5,
            )
            stats = out["provider_stats"]["W"]
            self.assertEqual(stats["ws_connects"], 0)
            self.assertIn("ws_zombie_worker_limit", stats["error_kinds"])
        finally:
            blocker.set()
            for t in fake_zombies:
                t.join(timeout=2.0)
            fe._prune_zombie_workers()

    def test_zombie_worker_cap_enforced_per_worker_in_batch(self):
        blocker = threading.Event()
        fake_zombies = [
            threading.Thread(target=blocker.wait, args=(5.0,), daemon=True)
            for _ in range(fe.MAX_ZOMBIE_WORKERS - 1)
        ]
        for t in fake_zombies:
            t.start()
        try:
            with fe._ZOMBIE_WORKERS_LOCK:
                fe._ZOMBIE_WORKERS.extend(fake_zombies)
            batch = [(f"W{i}", self.url) for i in range(5)]
            out = fe.run_async_freshness_race(
                [], duration_secs=0.05, interval_secs=0.02, mode="ws",
                ws_providers=batch, request_timeout=0.5,
            )
            limited = [
                name for name, _ in batch
                if "ws_zombie_worker_limit" in out["provider_stats"][name]["error_kinds"]
            ]
            allowed = [
                name for name, _ in batch
                if "ws_zombie_worker_limit" not in out["provider_stats"][name]["error_kinds"]
            ]
            self.assertEqual(len(allowed), 1, f"expected at most 1 allowed worker, got {allowed}")
            self.assertEqual(len(limited), 4, f"expected 4 rate-limited workers, got {limited}")
            self.assertLessEqual(fe._prune_zombie_workers(), fe.MAX_ZOMBIE_WORKERS)
        finally:
            blocker.set()
            for t in fake_zombies:
                t.join(timeout=2.0)
            fe._prune_zombie_workers()


class TestScoring(unittest.TestCase):
    FULL = {
        "latency_p50_ms": 40.0, "latency_p95_ms": 120.0, "freshness_delta_ms": 150.0,
        "method_p50_ms": {"eth_call": 40, "eth_getLogs": 55, "eth_blockNumber": 35},
        "method_success_rate": {"eth_call": 1.0, "eth_getLogs": 0.99},
        "uptime_pct": 99.95, "error_rate": 0.001, "jitter_ratio": 2.0, "ws_disconnects_per_hour": 0.5,
        "cost_usd_per_1m_cu": 0.5, "backfill_cost_usd": 20.0, "chains_supported": 30,
    }

    def test_total_data_freshness(self):
        self.assertEqual(scoring.compute_total_data_freshness(150.0, 120.0), 270.0)
        self.assertEqual(scoring.compute_total_data_freshness(0, 0), 0.0)
        for bad in ((None, 10), (10, None), (float("nan"), 1), (1, float("inf")), (-5, 1), (True, 1), ("1", 2)):
            self.assertIsNone(scoring.compute_total_data_freshness(*bad), bad)

    def test_ranking_order_and_ties(self):
        weak = {**self.FULL, "latency_p50_ms": 400.0, "latency_p95_ms": 1500.0, "freshness_delta_ms": 1200.0}
        rows = scoring.compute_six_dim_scores([
            {"provider": "Zeta", **self.FULL}, {"provider": "Weak", **weak},
            {"provider": "Alpha", **self.FULL}, {"provider": "Empty"},
        ])
        self.assertEqual([r["provider"] for r in rows], ["Alpha", "Zeta", "Weak", "Empty"])
        self.assertEqual([r["rank"] for r in rows], [1, 1, 3, None])  # competition ranking: ties share a rank
        self.assertEqual(rows[0]["overall_score"], rows[1]["overall_score"])
        self.assertGreater(rows[1]["overall_score"], rows[2]["overall_score"])
        self.assertIsNone(rows[3]["overall_score"])
        self.assertEqual(rows[3]["dimension_coverage_pct"], 0.0)
        top = rows[0]
        self.assertEqual(top["dimension_coverage_pct"], 100.0)
        self.assertEqual(set(top["dimension_scores"]), set(scoring.DIMENSION_WEIGHTS))
        self.assertTrue(all(0.0 <= s <= 100.0 for s in top["dimension_scores"].values()))
        self.assertEqual(top["total_data_freshness_ms"], 270.0)
        self.assertAlmostEqual(sum(top["effective_weights"].values()), 1.0, places=3)

    def test_missing_dimensions_shrink_to_neutral_prior(self):
        only_fresh = scoring.compute_six_dim_scores([{"provider": "F", "freshness_deltas_ms": [100, 300, 200]}])[0]
        self.assertEqual(only_fresh["dimension_scores"]["block_freshness"], 90.0)
        # 0.2 * 90 measured + 0.8 * NEUTRAL_PRIOR(50) -- never renormalised up to 90
        self.assertEqual(only_fresh["overall_score"], 58.0)
        self.assertEqual((only_fresh["score_lo"], only_fresh["score_hi"]), (18.0, 98.0))
        self.assertEqual(only_fresh["dimension_coverage_pct"], 20.0)
        self.assertIsNone(only_fresh["rank"])
        self.assertTrue(only_fresh["provisional"])
        self.assertIsNone(only_fresh["dimension_scores"]["global_latency"])
        self.assertIsNone(only_fresh["total_data_freshness_ms"])
        two = scoring.score_provider({"provider": "T", "freshness_delta_ms": 0, "latency_p50_ms": 800})
        # latency p50 (sub 0.6 of 0.25 -> 0 pts) + block_freshness (0.20 -> 100 pts); c = 0.35, K = 20
        self.assertEqual(two["dimension_scores"]["global_latency"], 20.0)
        self.assertEqual(two["overall_score"], 52.5)
        self.assertEqual(two["dimension_coverage_pct"], 35.0)
        failed = scoring.score_provider({"provider": "X", "freshness_deltas_ms": scoring.FAILED, "latency_p50_ms": 800})
        self.assertEqual(failed["dimension_scores"]["block_freshness"], 0.0)
        self.assertLess(failed["overall_score"], two["overall_score"])

    def test_anchor_clamping_and_bad_inputs_are_missing(self):
        best = scoring.score_provider({"latency_p50_ms": 1.0, "latency_p95_ms": 0.0, "error_rate": 0.0})
        self.assertEqual(best["dimension_scores"]["global_latency"], 100.0)
        # only error_rate (sub-weight 0.3) measured: 0.3 * 100 + 0.7 * NEUTRAL_PRIOR
        self.assertEqual(best["dimension_scores"]["reliability_ws"], 65.0)
        worst = scoring.score_provider({"latency_p50_ms": 1e6, "latency_p95_ms": 1e6})
        self.assertEqual(worst["dimension_scores"]["global_latency"], 0.0)
        bad = scoring.score_provider({"latency_p50_ms": "fast", "uptime_pct": 120, "error_rate": float("nan"),
                                      "chains_supported": True, "cost_usd_per_1m_cu": -1})
        self.assertIsNone(bad["overall_score"])
        cities = scoring.extract_metrics({"city_latency_ms": {"a": {"p50": 10, "p95": 30},
                                                              "b": {"p50": 30, "p95": 90},
                                                              "c": {"p50": 20, "p95": None}}})
        self.assertEqual((cities["latency_p50_ms"], cities["latency_p95_ms"]), (20, 60.0))

    def test_custom_weights_validation(self):
        rows = scoring.compute_six_dim_scores([{"provider": "A", **self.FULL}],
                                              weights={"efficiency_value": 0.0})
        self.assertNotIn("efficiency_value", rows[0]["effective_weights"])
        with self.assertRaises(ValueError):
            scoring.compute_six_dim_scores([{"provider": "A"}], weights={"vibes": 1.0})
        with self.assertRaises(ValueError):
            scoring.compute_six_dim_scores([{"provider": "A"}], weights={d: 0 for d in scoring.DIMENSION_WEIGHTS})

    def test_pareto_frontier(self):
        pts = [
            {"provider": "A", "latency_ms": 10, "cost_usd": 100},  # cheapest-latency extreme
            {"provider": "B", "latency_ms": 50, "cost_usd": 20},
            {"provider": "C", "latency_ms": 60, "cost_usd": 30},  # dominated by B
            {"provider": "D", "latency_ms": 200, "cost_usd": 5},
            {"provider": "E", "latency_ms": 50, "cost_usd": 20},  # identical to B: both kept
            {"provider": "F", "latency_ms": 10, "cost_usd": 150},  # same x as A, worse y: dominated
            {"provider": "G", "latency_ms": 300, "cost_usd": 5},  # same y as D, worse x: dominated
            {"provider": "H", "latency_ms": None, "cost_usd": 1},  # missing -> ignored
            {"provider": "I", "cost_usd": 0.1},
            {"latency_ms": 1, "cost_usd": 1},
            {"provider": "J", "latency_ms": "1", "cost_usd": 1},
        ]
        self.assertEqual(scoring.compute_pareto_frontier(pts), ["A", "B", "E", "D"])
        self.assertEqual(scoring.compute_pareto_frontier([]), [])
        self.assertEqual(scoring.compute_pareto_frontier([{"provider": "S", "latency_ms": 1, "cost_usd": 1}]), ["S"])
        custom = [{"id": "p", "x": 1, "y": 2}, {"id": "q", "x": 2, "y": 1}, {"id": "r", "x": 2, "y": 2}]
        self.assertEqual(scoring.compute_pareto_frontier(custom, x_key="x", y_key="y", id_key="id"), ["p", "q"])


if __name__ == "__main__":
    unittest.main()
