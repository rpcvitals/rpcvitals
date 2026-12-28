#!/usr/bin/env python3
"""Real local TLS 1.3 slow-handshake cancellation, TLS 1.2 rejection, and malicious RFC 6455 WS server E2E tests."""

from __future__ import annotations

import contextlib
import os
import pathlib
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "collector"))

import freshness_engine as fe  # noqa: E402
import http_pool  # noqa: E402

FAST_BACKOFF = 0.01


def _open_fd_count() -> int:
    for p in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(p):
            return len(os.listdir(p))
    return -1


def _generate_test_ca_and_server_cert(td: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path, pathlib.Path]:
    """Generate a temporary P-384 self-signed CA and 127.0.0.1 leaf cert via local openssl."""
    ca_key = td / "ca.key"
    ca_crt = td / "ca.crt"
    srv_key = td / "srv.key"
    srv_csr = td / "srv.csr"
    srv_crt = td / "srv.crt"
    ext_cfg = td / "san.cnf"
    ext_cfg.write_text(
        "basicConstraints=CA:FALSE\n"
        "keyUsage=digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        "subjectAltName=IP:127.0.0.1,DNS:localhost\n",
        encoding="utf-8",
    )

    def _run(*args: str) -> None:
        proc = subprocess.run(["openssl", *args], capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"openssl {' '.join(args)} failed: {proc.stderr}")

    _run("ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", str(ca_key))
    _run("req", "-x509", "-new", "-key", str(ca_key), "-sha384", "-days", "1",
         "-subj", "/CN=rpcvitals-test-ca", "-out", str(ca_crt))
    _run("ecparam", "-name", "secp384r1", "-genkey", "-noout", "-out", str(srv_key))
    _run("req", "-new", "-key", str(srv_key), "-sha384",
         "-subj", "/CN=127.0.0.1", "-out", str(srv_csr))
    _run("x509", "-req", "-in", str(srv_csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
         "-CAcreateserial", "-out", str(srv_crt), "-days", "1", "-sha384",
         "-extfile", str(ext_cfg))
    return ca_crt, srv_crt, srv_key


@unittest.skipUnless(shutil.which("openssl"), "openssl binary required for real local TLS tests")
class TestRealTls13AndSlowHandshake(unittest.TestCase):
    def test_real_tls13_slow_handshake_stop_cancels_promptly_no_leak(self) -> None:
        """TCP accept followed by permanent stall during TLS 1.3 handshake (no ServerHello):
        cross-thread stop() must exit in < 1.0s with zero thread/FD leaks."""
        base_threads = threading.active_count()
        base_fds = _open_fd_count()

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        client_hello_seen = threading.Event()
        release = threading.Event()

        def _stall_tls_server() -> None:
            conn = None
            try:
                conn, _ = listener.accept()
                conn.settimeout(3.0)
                # Read ClientHello prefix to prove client entered real SSLSocket.do_handshake().
                first = conn.recv(5)
                if first and first[0] == 0x16:
                    client_hello_seen.set()
                # Never send ServerHello; hang until test releases.
                release.wait(10.0)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    if conn is not None:
                        conn.close()
                with contextlib.suppress(OSError):
                    listener.close()

        srv_thread = threading.Thread(target=_stall_tls_server, daemon=True)
        srv_thread.start()
        try:
            client = fe.WssNewHeadsClient(
                "SlowTLS",
                f"wss://127.0.0.1:{port}/",
                lambda *_a: None,
                timeout=10.0,
                max_backoff=1.0,
                reconnect_backoff_secs=FAST_BACKOFF,
            )
            client.start()
            self.assertTrue(
                client_hello_seen.wait(3.0),
                "client never sent TLS ClientHello to stalled TLS server",
            )
            t0 = time.monotonic()
            client.stop()
            client.join(timeout=1.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(client.is_alive(), "SSLSocket slow-handshake client did not exit on stop()")
            self.assertLess(elapsed, 1.0, f"stop() took {elapsed:.3f}s, expected < 1.0s")
        finally:
            release.set()
            srv_thread.join(timeout=2.0)

        self.assertEqual(threading.active_count(), base_threads, "thread leak after TLS slow-handshake stop()")
        if base_fds >= 0:
            self.assertLessEqual(_open_fd_count(), base_fds, "FD leak after TLS slow-handshake stop()")

    def test_jsonrpc_http_session_https_slow_handshake_abort(self) -> None:
        """JsonRpcHttpSession stalled in HTTPS TLS do_handshake() must abort in <= 0.5s with no leaks."""
        base_threads = threading.active_count()
        base_fds = _open_fd_count()

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        client_hello_seen = threading.Event()
        release = threading.Event()

        def _stall_tls_server() -> None:
            conn = None
            try:
                conn, _ = listener.accept()
                conn.settimeout(3.0)
                first = conn.recv(5)
                if first and first[0] == 0x16:
                    client_hello_seen.set()
                release.wait(10.0)
            except OSError:
                pass
            finally:
                with contextlib.suppress(OSError):
                    if conn is not None:
                        conn.close()
                with contextlib.suppress(OSError):
                    listener.close()

        srv_thread = threading.Thread(target=_stall_tls_server, daemon=True)
        srv_thread.start()
        session = fe.JsonRpcHttpSession(f"https://127.0.0.1:{port}/", timeout=10.0)
        result: dict[str, object] = {}
        worker = threading.Thread(target=lambda: result.update(out=session.call(fe.BLOCK_NUMBER_BODY)), daemon=True)
        try:
            worker.start()
            self.assertTrue(client_hello_seen.wait(3.0), "JsonRpcHttpSession never sent TLS ClientHello")
            t0 = time.monotonic()
            session.abort()
            worker.join(timeout=1.0)
            elapsed = time.monotonic() - t0
            self.assertFalse(worker.is_alive(), "JsonRpcHttpSession did not abort stalled HTTPS handshake")
            self.assertLess(elapsed, 0.5, f"HTTPS handshake abort took {elapsed:.3f}s, expected < 0.5s")
            self.assertIsNone(result["out"][0])
        finally:
            release.set()
            session.close()
            srv_thread.join(timeout=2.0)

        self.assertEqual(threading.active_count(), base_threads, "thread leak after HTTPS slow-handshake abort()")
        if base_fds >= 0:
            self.assertLessEqual(_open_fd_count(), base_fds, "FD leak after HTTPS slow-handshake abort()")

    def test_real_tls12_only_server_rejected_by_tls13_context(self) -> None:
        """A real local TLS 1.2-only server must be strictly rejected by tls13_context(),
        JsonRpcPool (returning tls_policy), and WssNewHeadsClient with zero leaks."""
        base_threads = threading.active_count()
        base_fds = _open_fd_count()

        with tempfile.TemporaryDirectory() as td:
            ca_crt, srv_crt, srv_key = _generate_test_ca_and_server_cert(pathlib.Path(td))
            srv_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            srv_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            srv_ctx.maximum_version = ssl.TLSVersion.TLSv1_2
            srv_ctx.load_cert_chain(certfile=str(srv_crt), keyfile=str(srv_key))

            listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            listener.settimeout(0.05)
            port = listener.getsockname()[1]
            stop_srv = threading.Event()

            def _tls12_server() -> None:
                try:
                    while not stop_srv.is_set():
                        try:
                            conn, _ = listener.accept()
                        except TimeoutError:
                            continue
                        except OSError:
                            break
                        try:
                            conn.settimeout(1.0)
                            with srv_ctx.wrap_socket(conn, server_side=True) as tls_conn:
                                tls_conn.recv(1024)
                        except (ssl.SSLError, OSError):
                            pass
                        finally:
                            with contextlib.suppress(OSError):
                                conn.close()
                finally:
                    with contextlib.suppress(OSError):
                        listener.close()

            srv_thread = threading.Thread(target=_tls12_server, daemon=True)
            srv_thread.start()
            try:
                # 1) Direct tls13_context() rejects TLS 1.2 handshake with SSLError.
                client_ctx = fe.tls13_context()
                client_ctx.load_verify_locations(cafile=str(ca_crt))
                with socket.create_connection(("127.0.0.1", port), timeout=2.0) as raw:
                    with self.assertRaises(ssl.SSLError):
                        with client_ctx.wrap_socket(raw, server_hostname="127.0.0.1"):
                            pass

                # 2) JsonRpcPool surfaces the refusal as err_kind == "tls_policy".
                pool = http_pool.JsonRpcPool(ssl_context=client_ctx)
                try:
                    status, _raw, err_kind, timed_out, _ms = pool.post_json(
                        f"https://127.0.0.1:{port}/",
                        fe.BLOCK_NUMBER_BODY,
                        timeout=2.0,
                    )
                    self.assertIsNone(status)
                    self.assertFalse(timed_out)
                    self.assertEqual(err_kind, "tls_policy")
                finally:
                    pool.close_all()

                # 3) WssNewHeadsClient rejects TLS 1.2 server and records SSLError.
                failed = threading.Event()

                class _ProbeClient(fe.WssNewHeadsClient):
                    def _note_error(self, kind: str) -> None:
                        super()._note_error(kind)
                        failed.set()

                with mock.patch.dict(os.environ, {"SSL_CERT_FILE": str(ca_crt)}, clear=False):
                    ws_client = _ProbeClient(
                        "TLS12",
                        f"wss://127.0.0.1:{port}/",
                        lambda *_a: None,
                        timeout=2.0,
                        max_backoff=0.2,
                        reconnect_backoff_secs=FAST_BACKOFF,
                    )
                    ws_client.start()
                    self.assertTrue(failed.wait(3.0), "WssNewHeadsClient did not reject TLS 1.2 server")
                    ws_client.stop()
                    ws_client.join(timeout=1.0)
                    self.assertFalse(ws_client.is_alive())
                    self.assertEqual(ws_client.connects, 0)
                    self.assertGreaterEqual(ws_client.errors, 1)
                    self.assertTrue(
                        any("SSL" in k for k in ws_client.error_kinds),
                        f"expected SSL error kind, got {ws_client.error_kinds}",
                    )
            finally:
                stop_srv.set()
                srv_thread.join(timeout=2.0)

        self.assertEqual(threading.active_count(), base_threads, "thread leak after TLS 1.2 rejection test")
        if base_fds >= 0:
            self.assertLessEqual(_open_fd_count(), base_fds, "FD leak after TLS 1.2 rejection test")


class TestRealMaliciousWsServer(unittest.TestCase):
    """Real local TCP RFC 6455 malicious WebSocket server tests (no _FakeSock mocking)."""

    def _run_malicious_ws_case(
        self,
        send_payload_fn,
        expected_error_kind: str,
    ) -> None:
        base_threads = threading.active_count()
        base_fds = _open_fd_count()

        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(4)
        listener.settimeout(0.05)
        port = listener.getsockname()[1]
        stop_srv = threading.Event()
        err_seen = threading.Event()

        def _read_ws_frame(conn: socket.socket) -> dict | None:
            buf = bytearray()
            while True:
                dec = fe.decode_ws_frame(bytes(buf))
                if dec is not None:
                    return dec[0]
                chunk = conn.recv(4096)
                if not chunk:
                    return None
                buf += chunk

        def _malicious_server() -> None:
            try:
                while not stop_srv.is_set():
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    except OSError:
                        break
                    try:
                        conn.settimeout(2.0)
                        raw = b""
                        while b"\r\n\r\n" not in raw:
                            chunk = conn.recv(4096)
                            if not chunk:
                                break
                            raw += chunk
                        if b"\r\n\r\n" not in raw:
                            continue
                        hdrs = {}
                        for line in raw.decode("latin-1").split("\r\n")[1:]:
                            k, _, v = line.partition(":")
                            hdrs[k.strip().lower()] = v.strip()
                        accept = fe.ws_accept_key(hdrs["sec-websocket-key"])
                        conn.sendall(
                            (
                                "HTTP/1.1 101 Switching Protocols\r\n"
                                "Upgrade: websocket\r\n"
                                "Connection: Upgrade\r\n"
                                f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                            ).encode("ascii")
                        )
                        _read_ws_frame(conn)  # consume client eth_subscribe frame
                        send_payload_fn(conn)
                    except OSError:
                        pass
                    finally:
                        with contextlib.suppress(OSError):
                            conn.close()
            finally:
                with contextlib.suppress(OSError):
                    listener.close()

        class _WatchClient(fe.WssNewHeadsClient):
            def _note_error(self, kind: str) -> None:
                super()._note_error(kind)
                if kind == expected_error_kind:
                    err_seen.set()

        srv_thread = threading.Thread(target=_malicious_server, daemon=True)
        srv_thread.start()
        try:
            client = _WatchClient(
                "EvilWS",
                f"ws://127.0.0.1:{port}/",
                lambda *_a: None,
                timeout=2.0,
                max_backoff=0.2,
                reconnect_backoff_secs=FAST_BACKOFF,
            )
            client.start()
            self.assertTrue(
                err_seen.wait(3.0),
                f"expected error_kind={expected_error_kind!r}, got {client.error_kinds}",
            )
            client.stop()
            client.join(timeout=1.5)
            self.assertFalse(client.is_alive())
            self.assertIn(expected_error_kind, client.error_kinds)
            self.assertGreaterEqual(client.connects, 1)
        finally:
            stop_srv.set()
            srv_thread.join(timeout=2.0)

        self.assertEqual(threading.active_count(), base_threads, f"thread leak in {expected_error_kind} test")
        if base_fds >= 0:
            self.assertLessEqual(_open_fd_count(), base_fds, f"FD leak in {expected_error_kind} test")

    def test_real_ws_server_fragmented_continuation_exceeds_max_frame_bytes(self) -> None:
        orig_frame = fe.WS_MAX_FRAME_BYTES
        orig_buf = fe.WS_MAX_BUF_BYTES
        try:
            fe.WS_MAX_FRAME_BYTES = 4096
            fe.WS_MAX_BUF_BYTES = 16384

            def _send_oversized_continuation(conn: socket.socket) -> None:
                conn.sendall(fe.encode_ws_frame(b"a" * 2000, opcode=fe.OP_TEXT, masked=False, fin=False))
                conn.sendall(fe.encode_ws_frame(b"b" * 2000, opcode=fe.OP_CONT, masked=False, fin=False))
                conn.sendall(fe.encode_ws_frame(b"c" * 2000, opcode=fe.OP_CONT, masked=False, fin=False))

            self._run_malicious_ws_case(_send_oversized_continuation, "bad_continuation")
        finally:
            fe.WS_MAX_FRAME_BYTES = orig_frame
            fe.WS_MAX_BUF_BYTES = orig_buf

    def test_real_ws_server_unclosed_oversized_frame_exceeds_max_buf_bytes(self) -> None:
        orig_frame = fe.WS_MAX_FRAME_BYTES
        orig_buf = fe.WS_MAX_BUF_BYTES
        try:
            fe.WS_MAX_FRAME_BYTES = 16384
            fe.WS_MAX_BUF_BYTES = 4096

            def _send_unclosed_oversized_stream(conn: socket.socket) -> None:
                # Header declares 8192-byte frame (<= WS_MAX_FRAME_BYTES), but never completes;
                # buffered bytes exceed WS_MAX_BUF_BYTES (4096).
                hdr = bytes([0x80 | fe.OP_TEXT, 126]) + struct.pack("!H", 8192)
                conn.sendall(hdr + b"x" * 2000)
                conn.sendall(b"y" * 2500)
                conn.sendall(b"z" * 1000)

            self._run_malicious_ws_case(_send_unclosed_oversized_stream, "ws_buffer_too_large")
        finally:
            fe.WS_MAX_FRAME_BYTES = orig_frame
            fe.WS_MAX_BUF_BYTES = orig_buf

    def test_real_ws_server_masked_frame_triggers_ws_server_masked(self) -> None:
        def _send_masked_server_frame(conn: socket.socket) -> None:
            conn.sendall(fe.encode_ws_frame(b"illegal-masked", opcode=fe.OP_TEXT, masked=True, fin=True))

        self._run_malicious_ws_case(_send_masked_server_frame, "ws_server_masked")


if __name__ == "__main__":
    unittest.main()
