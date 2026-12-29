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
# Hard limits of the ranked latency benchmark, identical for every provider, region and probe runtime.
BENCH_TIMEOUT_SECS = 12.0
BENCH_MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_IDLE_PER_HOST = 8
MAX_IDLE_TOTAL = 64
MAX_ACTIVE_PER_HOST = 16
MAX_ACTIVE_TOTAL = 128
IDLE_TTL_SECS = 60.0
READ_CHUNK_BYTES = 64 * 1024
DEFAULT_USER_AGENT = "rpcvitals-probe/1.0"
# A server silently closing an idle keep-alive connection surfaces as one of these on the next request;
# only a *reused* connection is transparently rebuilt and retried, and only once.
STALE_ERRORS = (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError, http.client.BadStatusLine)

PoolKey = tuple[str, str, int]
PostResult = tuple["int | None", str, "str | None", bool, float]
MetaResult = tuple["int | None", str, float, bool]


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

    def __init__(
        self,
        max_idle_per_host: int = MAX_IDLE_PER_HOST,
        ssl_context: ssl.SSLContext | None = None,
        max_idle_total: int = MAX_IDLE_TOTAL,
        idle_ttl_secs: float = IDLE_TTL_SECS,
        max_active_per_host: int = MAX_ACTIVE_PER_HOST,
        max_active_total: int = MAX_ACTIVE_TOTAL,
    ) -> None:
        self.max_idle_per_host = max(0, int(max_idle_per_host))
        self.max_idle_total = max(0, int(max_idle_total))
        self.max_active_per_host = max(1, int(max_active_per_host))
        self.max_active_total = max(1, int(max_active_total))
        self.idle_ttl_secs = max(0.0, float(idle_ttl_secs))
        self._ctx = ssl_context or tls13_context()
        self._idle: dict[PoolKey, collections.deque[tuple[http.client.HTTPConnection, float]]] = {}
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._in_flight_total = 0
        self._in_flight_per_host: dict[PoolKey, int] = {}
        self._generation = 0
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

    def _evict_expired_locked(self, now: float) -> list[http.client.HTTPConnection]:
        expired: list[http.client.HTTPConnection] = []
        empty_keys: list[PoolKey] = []
        for k, q in self._idle.items():
            while q and (now - q[0][1]) > self.idle_ttl_secs:
                expired.append(q.popleft()[0])
            if not q:
                empty_keys.append(k)
        for k in empty_keys:
            self._idle.pop(k, None)
        return expired

    def _acquire_slot(self, key: PoolKey, deadline: float) -> int:
        with self._cond:
            while (
                self._in_flight_total >= self.max_active_total
                or self._in_flight_per_host.get(key, 0) >= self.max_active_per_host
            ):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("pool_active_limit")
                self._cond.wait(timeout=rem)
            self._in_flight_total += 1
            self._in_flight_per_host[key] = self._in_flight_per_host.get(key, 0) + 1
            return self._generation

    def _release_slot(self, key: PoolKey) -> None:
        with self._cond:
            self._in_flight_total = max(0, self._in_flight_total - 1)
            cur = self._in_flight_per_host.get(key, 0) - 1
            if cur > 0:
                self._in_flight_per_host[key] = cur
            else:
                self._in_flight_per_host.pop(key, None)
            self._cond.notify_all()

    def _acquire(self, key: PoolKey, timeout: float, fresh: bool) -> tuple[http.client.HTTPConnection, bool]:
        conn = None
        stale_conns: list[http.client.HTTPConnection] = []
        if not fresh:
            now = time.monotonic()
            with self._lock:
                stale_conns = self._evict_expired_locked(now)
                idle = self._idle.get(key)
                while idle:
                    cand, ts = idle.pop()
                    if (now - ts) > self.idle_ttl_secs:
                        stale_conns.append(cand)
                        continue
                    conn = cand
                    break
                if idle is not None and not idle:
                    self._idle.pop(key, None)
        for dead in stale_conns:
            dead.close()
        if conn is None or conn.sock is None:
            if conn is not None:
                conn.close()
            return self._new_conn(key, timeout), False
        conn.timeout = timeout
        conn.sock.settimeout(timeout)
        return conn, True

    def _release(self, key: PoolKey, conn: http.client.HTTPConnection, generation: int | None = None) -> None:
        if self.max_idle_per_host == 0 or self.max_idle_total == 0:
            conn.close()
            return
        now = time.monotonic()
        to_close: list[http.client.HTTPConnection] = []
        pooled = False
        with self._lock:
            to_close.extend(self._evict_expired_locked(now))
            if generation is not None and generation != self._generation:
                to_close.append(conn)
            else:
                idle = self._idle.get(key)
                if idle is not None and len(idle) >= self.max_idle_per_host:
                    to_close.append(conn)
                else:
                    total = sum(len(q) for q in self._idle.values())
                    while total >= self.max_idle_total and self._idle:
                        oldest_key = min(self._idle, key=lambda k: self._idle[k][0][1])
                        to_close.append(self._idle[oldest_key].popleft()[0])
                        if not self._idle[oldest_key]:
                            self._idle.pop(oldest_key, None)
                        total -= 1
                    self._idle.setdefault(key, collections.deque()).append((conn, now))
                    pooled = True
        for dead in to_close:
            dead.close()
        if not pooled and conn not in to_close:
            conn.close()

    @staticmethod
    def _roundtrip(
        conn: http.client.HTTPConnection,
        path: str,
        body: bytes,
        headers: dict[str, str],
        max_body_bytes: int = MAX_BODY_BYTES,
        deadline: float | None = None,
    ) -> tuple[int, bytes, bool, bool]:
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("request_deadline_exceeded")
            conn.timeout = rem
            if conn.sock is not None:
                conn.sock.settimeout(rem)
        conn.request("POST", path, body=body, headers=headers)
        if deadline is not None:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("request_deadline_exceeded")
            if conn.sock is not None:
                conn.sock.settimeout(rem)
        resp = conn.getresponse()
        # Always stream in bounded 64 KiB chunks to prevent single large allocations and enforce max_body_bytes.
        chunks: list[bytes] = []
        total = 0
        too_large = False
        while True:
            if deadline is not None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("request_deadline_exceeded")
                raw_sock = getattr(resp.fp, "raw", None)
                sock_obj = getattr(raw_sock, "_sock", None) or conn.sock
                if sock_obj is not None:
                    sock_obj.settimeout(rem)
            chunk = resp.read1(READ_CHUNK_BYTES)
            if not chunk:
                break
            total += len(chunk)
            if total > max_body_bytes:
                too_large = True
                break
            chunks.append(chunk)
        if not too_large and resp.length is not None and resp.length > 0:
            raise http.client.IncompleteRead(b"".join(chunks), resp.length)
        data = b"" if too_large else b"".join(chunks)
        # A truncated or close-delimited body leaves the stream in an unknown state: never pool it.
        reusable = (not too_large) and resp.isclosed() and not resp.will_close
        return int(resp.status), data, reusable, too_large

    def post_json(
        self,
        url: str,
        body_bytes: bytes,
        timeout: float = 10.0,
        user_agent: str = DEFAULT_USER_AGENT,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> PostResult:
        """POST ``body_bytes``; return ``(http_status, raw_body, err_kind, timed_out, latency_ms)``.

        ``err_kind`` is ``None``, ``"timeout"``, ``"tls_policy"`` (TLS 1.3-only refusals),
        ``"response_too_large"`` or ``"network_error"``; when it is set ``raw_body`` carries the
        exception text instead of a body.
        """
        return self._post(url, body_bytes, timeout, user_agent, max_body_bytes)[0]

    def post_json_with_meta(
        self,
        url: str,
        body_bytes: bytes,
        timeout: float = BENCH_TIMEOUT_SECS,
        user_agent: str = DEFAULT_USER_AGENT,
        max_body_bytes: int = BENCH_MAX_BODY_BYTES,
    ) -> MetaResult:
        """POST ``body_bytes``; return ``(http_status, raw_body, rtt_ms, reused)`` of one logical request.

        ``rtt_ms`` spans the whole request up to the last body byte, including a stale-socket reconnect and retry.
        Without a complete response ``http_status`` is ``None`` and ``raw_body`` is the ``err_kind`` of ``post_json``,
        so a truncated or over-cap body can never pass as an answer. ``reused`` is ``True`` only when an already
        established connection served the request (a reconnect reports ``False``).
        """
        (status, raw, err_kind, _timed_out, rtt), reused = self._post(url, body_bytes, timeout, user_agent, max_body_bytes)
        return (status, raw, rtt, reused) if err_kind is None else (None, err_kind, rtt, reused)

    def _post(
        self, url: str, body_bytes: bytes, timeout: float, user_agent: str, max_body_bytes: int,
    ) -> tuple[PostResult, bool]:
        """One logical request: ``t0`` is set once and never reset, so every retry stays inside the measured latency."""
        t0 = time.monotonic()
        deadline = t0 + max(0.001, float(timeout))
        try:
            key, path = _split(url)
        except ValueError:
            return (None, "invalid_url", "network_error", False, _elapsed_ms(t0)), False
        headers = {
            "Content-Type": "application/json", "Accept": "application/json",
            "User-Agent": user_agent, "Connection": "keep-alive",
        }
        try:
            gen = self._acquire_slot(key, deadline)
        except TimeoutError:
            return (None, "timed out", "timeout", True, _elapsed_ms(t0)), False
        try:
            for attempt in (0, 1):
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return (None, "timed out", "timeout", True, _elapsed_ms(t0)), False
                conn, reused = self._acquire(key, rem, fresh=attempt > 0)
                try:
                    status, data, reusable, too_large = self._roundtrip(
                        conn, path, body_bytes, headers, max_body_bytes, deadline=deadline
                    )
                except STALE_ERRORS as exc:
                    conn.close()
                    if reused and attempt == 0 and (deadline - time.monotonic()) > 0:
                        continue
                    return (None, str(exc), "network_error", False, _elapsed_ms(t0)), reused
                except TimeoutError:
                    conn.close()
                    return (None, "timed out", "timeout", True, _elapsed_ms(t0)), reused
                except ssl.SSLError as exc:
                    conn.close()
                    return (None, str(exc), "tls_policy", False, _elapsed_ms(t0)), reused
                except (OSError, ValueError, http.client.HTTPException) as exc:
                    conn.close()
                    return (None, str(exc), "network_error", False, _elapsed_ms(t0)), reused
                now = time.monotonic()
                latency = (now - t0) * 1000.0  # full body read and size-checked; decoding / JSON parsing is never timed
                if now > deadline:  # socket timeouts restart on every byte: a trickled chunk tail / trailer can outlive them
                    conn.close()
                    return (None, "timed out", "timeout", True, latency), reused
                if too_large:
                    conn.close()
                    return (status, "", "response_too_large", False, latency), reused
                if reusable:
                    self._release(key, conn, generation=gen)
                else:
                    conn.close()
                return (status, data.decode("utf-8", errors="replace"), None, False, latency), reused
        finally:
            self._release_slot(key)
        raise AssertionError("unreachable")  # pragma: no cover

    def idle_count(self) -> int:
        with self._lock:
            return sum(len(q) for q in self._idle.values())

    def dedicated(self) -> JsonRpcPool:
        """Private single-connection pool sharing this pool's TLS context: no other thread can take its warm socket."""
        return JsonRpcPool(max_idle_per_host=1, ssl_context=self._ctx)

    def close_all(self) -> None:
        with self._lock:
            self._generation += 1
            conns = [c for q in self._idle.values() for c, _ in q]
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
