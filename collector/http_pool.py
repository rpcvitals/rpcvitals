#!/usr/bin/env python3
"""RPCVitals thread-safe persistent HTTP/1.1 keep-alive pool for JSON-RPC POSTs (Python 3 stdlib only).

One verified TLS 1.3 session per ``(scheme, host, port)`` is reused across probes, so after the first request
the measured latency reflects the RPC endpoint instead of a fresh TCP + TLS handshake. Environment proxies
are never consulted (``http.client`` has no proxy support), 3xx responses are returned as-is (never
followed), and response bodies are capped at ``MAX_BODY_BYTES``. No endpoint is hard-coded here (NR-03).
"""

from __future__ import annotations

import collections
import http.client
import ssl
import threading
import time
import urllib.parse

MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_IDLE_PER_HOST = 8
READ_CHUNK_BYTES = 64 * 1024
DEFAULT_USER_AGENT = "rpcvitals-probe/1.0"
# A server silently closing an idle keep-alive connection surfaces as one of these on the next request;
# only a *reused* connection is transparently rebuilt and retried, and only once.
STALE_ERRORS = (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError, http.client.BadStatusLine)

PoolKey = tuple[str, str, int]
PostResult = tuple["int | None", str, "str | None", bool, float]


def tls13_context() -> ssl.SSLContext:
    """TLS security baseline: verified default trust store, hostname checks on, TLS 1.3 minimum."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx


def _split(url: str) -> tuple[PoolKey, str]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("invalid_url")
    port = parts.port or (443 if scheme == "https" else 80)
    path = (parts.path or "/") + ("?" + parts.query if parts.query else "")
    return (scheme, parts.hostname, port), path


def _elapsed_ms(t0: float) -> float:
    return (time.monotonic() - t0) * 1000.0


class JsonRpcPool:
    """Per-host LIFO queues of idle keep-alive connections; a connection is owned by one thread at a time."""

    def __init__(self, max_idle_per_host: int = MAX_IDLE_PER_HOST, ssl_context: ssl.SSLContext | None = None) -> None:
        self.max_idle_per_host = max(0, int(max_idle_per_host))
        self._ctx = ssl_context or tls13_context()
        self._idle: dict[PoolKey, collections.deque[http.client.HTTPConnection]] = {}
        self._lock = threading.Lock()
        self.connections_opened = 0

    def _new_conn(self, key: PoolKey, timeout: float) -> http.client.HTTPConnection:
        scheme, host, port = key
        conn: http.client.HTTPConnection
        if scheme == "https":
            conn = http.client.HTTPSConnection(host, port, timeout=timeout, context=self._ctx)
        else:
            conn = http.client.HTTPConnection(host, port, timeout=timeout)
        with self._lock:
            self.connections_opened += 1
        return conn

    def _acquire(self, key: PoolKey, timeout: float, fresh: bool) -> tuple[http.client.HTTPConnection, bool]:
        conn = None
        if not fresh:
            with self._lock:
                idle = self._idle.get(key)
                conn = idle.pop() if idle else None
        if conn is None or conn.sock is None:
            if conn is not None:
                conn.close()
            return self._new_conn(key, timeout), False
        conn.timeout = timeout
        conn.sock.settimeout(timeout)
        return conn, True

    def _release(self, key: PoolKey, conn: http.client.HTTPConnection) -> None:
        with self._lock:
            idle = self._idle.setdefault(key, collections.deque())
            if len(idle) < self.max_idle_per_host:
                idle.append(conn)
                return
        conn.close()

    @staticmethod
    def _roundtrip(conn: http.client.HTTPConnection, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes, bool]:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.length is not None and resp.length <= MAX_BODY_BYTES:
            data = resp.read()
        else:
            # Unknown or oversized length: bounded chunked reads, never one MAX_BODY_BYTES allocation.
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_BODY_BYTES:
                chunk = resp.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            data = b"".join(chunks)
        # A truncated or close-delimited body leaves the stream in an unknown state: never pool it.
        reusable = resp.isclosed() and not resp.will_close and len(data) <= MAX_BODY_BYTES
        return int(resp.status), data[:MAX_BODY_BYTES], reusable

    def post_json(
        self, url: str, body_bytes: bytes, timeout: float = 10.0, user_agent: str = DEFAULT_USER_AGENT,
    ) -> PostResult:
        """POST ``body_bytes``; return ``(http_status, raw_body, err_kind, timed_out, latency_ms)``.

        ``err_kind`` is ``None``, ``"timeout"``, ``"tls_policy"`` (TLS 1.3-only refusals) or
        ``"network_error"``; when it is set ``raw_body`` carries the exception text instead of a body.
        """
        t0 = time.monotonic()
        try:
            key, path = _split(url)
        except ValueError:
            return None, "invalid_url", "network_error", False, _elapsed_ms(t0)
        headers = {
            "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": user_agent, "Connection": "keep-alive",
        }
        for attempt in (0, 1):
            conn, reused = self._acquire(key, timeout, fresh=attempt > 0)
            try:
                status, data, reusable = self._roundtrip(conn, path, body_bytes, headers)
            except STALE_ERRORS as exc:
                conn.close()
                if reused and attempt == 0:
                    t0 = time.monotonic()  # the stale attempt is connection churn, not endpoint latency
                    continue
                return None, str(exc), "network_error", False, _elapsed_ms(t0)
            except TimeoutError:
                conn.close()
                return None, "timed out", "timeout", True, _elapsed_ms(t0)
            except ssl.SSLError as exc:
                conn.close()
                return None, str(exc), "tls_policy", False, _elapsed_ms(t0)
            except (OSError, ValueError, http.client.HTTPException) as exc:
                conn.close()
                return None, str(exc), "network_error", False, _elapsed_ms(t0)
            latency = _elapsed_ms(t0)
            if reusable:
                self._release(key, conn)
            else:
                conn.close()
            return status, data.decode("utf-8", errors="replace"), None, False, latency
        raise AssertionError("unreachable")  # pragma: no cover

    def idle_count(self) -> int:
        with self._lock:
            return sum(len(q) for q in self._idle.values())

    def close_all(self) -> None:
        with self._lock:
            conns = [c for q in self._idle.values() for c in q]
            self._idle.clear()
        for conn in conns:
            conn.close()


_DEFAULT_POOL: JsonRpcPool | None = None
_DEFAULT_LOCK = threading.Lock()


def get_default_pool() -> JsonRpcPool:
    global _DEFAULT_POOL
    with _DEFAULT_LOCK:
        if _DEFAULT_POOL is None:
            _DEFAULT_POOL = JsonRpcPool()
        return _DEFAULT_POOL


def post_json(url: str, body_bytes: bytes, timeout: float = 10.0, user_agent: str = DEFAULT_USER_AGENT) -> PostResult:
    return get_default_pool().post_json(url, body_bytes, timeout, user_agent)


def close_all() -> None:
    with _DEFAULT_LOCK:
        pool = _DEFAULT_POOL
    if pool is not None:
        pool.close_all()
