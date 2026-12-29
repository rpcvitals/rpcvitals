#!/usr/bin/env python3
"""RPCVitals barrier-free block-freshness race engine: one thread + one keep-alive HTTP/1.1 connection per
provider (a slow provider never stalls the others) plus a pure-stdlib RFC 6455 ``newHeads`` client
(``mode="ws"``/``"dual"``). Endpoints always come from the caller (``config/providers*.json``).
"""

from __future__ import annotations

import base64, contextlib, hashlib, http.client, json, os, pathlib, selectors, socket, ssl  # noqa: E401
import statistics, struct, subprocess, sys, threading, time, urllib.parse  # noqa: E401
from typing import Any, Callable

try:
    from . import probe_lib  # type: ignore[attr-defined]
except ImportError:  # flat sys.path layout (tests, CLI, remote `python3 -` bootstrap)
    _here = str(pathlib.Path(__file__).resolve().parent)
    if _here not in sys.path:
        sys.path.append(_here)
    import probe_lib  # type: ignore[no-redef]

MODES = ("http", "ws", "dual")
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_MAX_FRAME_BYTES = 16 * 1024 * 1024
WS_MAX_BUF_BYTES = WS_MAX_FRAME_BYTES + 65536
MAX_ZOMBIE_WORKERS = 64
_ZOMBIE_WORKERS: list[threading.Thread] = []
_ACTIVE_WORKERS_RESERVED = 0
_ZOMBIE_WORKERS_LOCK = threading.Lock()
OP_CONT, OP_TEXT, OP_BINARY, OP_CLOSE, OP_PING, OP_PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
BLOCK_NUMBER_BODY = b'{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}'
SUBSCRIBE_BODY = b'{"jsonrpc":"2.0","id":1,"method":"eth_subscribe","params":["newHeads"]}'
MAX_SLOT_LOOKUPS = 64
MAX_HTTP_RESP_BYTES = 2 * 1024 * 1024  # JSON-RPC head/slot replies are tiny; cap memory a hostile peer can pin
# A provider whose first-round head deviates from the cross-provider median by more than this is an outlier:
# its absurd height must never become the baseline that silently filters out every honest provider's new blocks.
OUTLIER_BLOCK_DELTA = 1000
_STALE_KEEPALIVE = (http.client.RemoteDisconnected, BrokenPipeError, ConnectionResetError)

def tls13_context() -> ssl.SSLContext:
    """TLS security baseline: verified chain + hostname check (defaults kept), TLS 1.3 floor."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx

def _parse_quantity(value: Any) -> int | None:
    with contextlib.suppress(ValueError):
        return int(value, 16) if isinstance(value, str) and value[:2].lower() == "0x" else None
    return None

def _split_url(url: str) -> tuple[bool, str, int, str]:
    p = urllib.parse.urlsplit(url)
    if p.scheme.lower() not in ("http", "https", "ws", "wss") or not p.hostname:
        raise ValueError("unsupported_endpoint")
    if not probe_lib.endpoint_transport_ok(url):  # transport policy: key-bearing URLs never ride plaintext off-host
        raise ValueError("plaintext_endpoint_forbidden")
    secure = p.scheme.lower() in ("https", "wss")
    path = (p.path or "/") + (f"?{p.query}" if p.query else "")
    return secure, p.hostname, p.port or (443 if secure else 80), path

def derive_ws_url(http_url: str) -> str:
    """Map an HTTP(S) endpoint onto the same path over WS(S)."""
    p = urllib.parse.urlsplit(http_url)
    scheme = {"https": "wss", "http": "ws"}.get(p.scheme.lower(), p.scheme.lower())
    return urllib.parse.urlunsplit((scheme, p.netloc, p.path, p.query, p.fragment))

def _mask(payload: bytes, key: bytes) -> bytes:
    n = len(payload)
    stream = (key * (n // 4 + 1))[:n]
    return (int.from_bytes(payload, "big") ^ int.from_bytes(stream, "big")).to_bytes(n, "big")

def encode_ws_frame(payload: bytes, opcode: int = OP_TEXT, masked: bool = True, fin: bool = True,
                    mask_key: bytes | None = None) -> bytes:
    """Encode one frame (7-bit, 16-bit or 64-bit length). Clients MUST mask (RFC 6455 §5.3)."""
    payload, b0, mbit = bytes(payload), (0x80 if fin else 0x00) | (opcode & 0x0F), 0x80 if masked else 0x00
    n = len(payload)
    if n < 126:
        header = bytes([b0, mbit | n])
    elif n < 0x10000:
        header = bytes([b0, mbit | 126]) + struct.pack("!H", n)
    else:
        header = bytes([b0, mbit | 127]) + struct.pack("!Q", n)
    key = (mask_key or os.urandom(4)) if masked else b""
    return header + key + (_mask(payload, key) if masked else payload)

def decode_ws_frame(data: bytes, allow_masked: bool = True) -> tuple[dict[str, Any], int] | None:
    """``({"fin","opcode","masked","payload"}, consumed)``; ``None`` = need more bytes; ``ValueError`` = violation.
    Clients pass ``allow_masked=False``: a masked server frame is a protocol error (RFC 6455 §5.1)."""
    if len(data) < 2:
        return None
    b0, b1 = data[0], data[1]
    if b0 & 0x70:
        raise ValueError("ws_rsv_bits_set")
    fin, opcode, masked, n, pos = bool(b0 & 0x80), b0 & 0x0F, bool(b1 & 0x80), b1 & 0x7F, 2
    if masked and not allow_masked:
        raise ValueError("ws_server_masked")
    if n >= 126:
        width = 2 if n == 126 else 8
        if len(data) < 2 + width:
            return None
        (n,) = struct.unpack("!H" if width == 2 else "!Q", bytes(data[2 : 2 + width]))
        pos += width
        if n >> 63:
            raise ValueError("ws_length_msb_set")
    if opcode >= 0x8 and (n > 125 or not fin):
        raise ValueError("ws_bad_control_frame")
    if n > WS_MAX_FRAME_BYTES:
        raise ValueError("ws_frame_too_large")
    key = bytes(data[pos : pos + 4]) if masked else b""
    pos += 4 if masked else 0
    if len(data) < pos + n:
        return None
    payload = _mask(bytes(data[pos : pos + n]), key) if masked else bytes(data[pos : pos + n])
    return {"fin": fin, "opcode": opcode, "masked": masked, "payload": payload}, pos + n

def ws_accept_key(key: str) -> str:
    # RFC 6455 §4.2.2 fixes SHA-1 for the upgrade token; it is a protocol checksum, not a security primitive.
    digest = hashlib.sha1((key + WS_GUID).encode("ascii"), usedforsecurity=False).digest()
    return base64.b64encode(digest).decode("ascii")

class WsProtocolError(Exception):
    """Handshake / subscription / framing failure; ``str(exc)`` is a short non-sensitive kind."""

def _connect_cancellable_socket(
    host: str,
    port: int,
    secure: bool,
    timeout: float,
    set_sock: Callable[[socket.socket | None], None],
    is_stopped: Callable[[], bool],
) -> socket.socket:
    """Connect TCP (+ TLS 1.3 when ``secure``) while exposing the live socket before blocking syscalls
    so ``abort()`` / ``stop()`` wakes a stalled connect or TLS handshake immediately."""
    infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    sock: socket.socket | None = None
    last_err: OSError | None = None
    for af, stype, proto, _, sa in infos:
        if is_stopped():
            raise ConnectionAbortedError("stopped")
        raw = socket.socket(af, stype, proto)
        raw.settimeout(timeout)
        set_sock(raw)
        if is_stopped():
            set_sock(None)
            with contextlib.suppress(OSError):
                raw.close()
            raise ConnectionAbortedError("stopped")
        try:
            raw.connect(sa)
            sock = raw
            break
        except OSError as exc:
            last_err = exc
            set_sock(None)
            with contextlib.suppress(OSError):
                raw.close()
            if is_stopped():
                raise ConnectionAbortedError("stopped") from exc
    if sock is None:
        raise last_err or OSError("connect_failed")
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    if secure:
        tls_sock = tls13_context().wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
        tls_sock.settimeout(timeout)
        set_sock(tls_sock)
        if is_stopped():
            set_sock(None)
            with contextlib.suppress(OSError):
                tls_sock.close()
            raise ConnectionAbortedError("stopped")
        tls_sock.do_handshake()
        sock = tls_sock
    return sock


class JsonRpcHttpSession:
    """One persistent HTTP/1.1 keep-alive connection; transparently reconnects after failures."""

    def __init__(self, url: str, timeout: float = 4.0) -> None:
        self.secure, self.host, self.port, self.path = _split_url(url)
        self.timeout, self.aborted = timeout, False
        self.headers = {"Content-Type": "application/json", "Accept": "application/json",
                        "Connection": "keep-alive", "User-Agent": probe_lib.USER_AGENT}
        self.conn: http.client.HTTPConnection | None = None
        # The raw socket is tracked separately: on ``Connection: close`` http.client detaches ``conn.sock`` before
        # the body is read, and ``abort()`` must still be able to wake a thread blocked in connect/TLS/read.
        self._sock: socket.socket | None = None
        self._sock_lock = threading.Lock()

    def _set_sock(self, sock: socket.socket | None) -> None:
        with self._sock_lock:
            self._sock = sock

    def call(self, body: bytes) -> tuple[Any, str | None, float]:
        """POST one JSON-RPC body -> ``(result, error_kind, rtt_ms)``; NR-07 semantic check enforced."""
        for attempt in (0, 1):
            reused, t0 = self.conn is not None, time.perf_counter()
            if self.aborted:
                return None, "aborted", 0.0
            try:
                if self.conn is None and self.secure:
                    self.conn = http.client.HTTPSConnection(self.host, self.port, timeout=self.timeout,
                                                            context=tls13_context())
                elif self.conn is None:
                    self.conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout)
                if self.conn.sock is None:
                    self.conn.sock = _connect_cancellable_socket(
                        self.host, self.port, self.secure, self.timeout, self._set_sock, lambda: self.aborted
                    )
                else:
                    self._set_sock(self.conn.sock)
                if self.aborted:  # abort() raced the connect
                    raise ConnectionAbortedError("aborted")
                self.conn.request("POST", self.path, body=body, headers=self.headers)
                resp = self.conn.getresponse()
                raw, status = resp.read(MAX_HTTP_RESP_BYTES + 1), resp.status
                if len(raw) > MAX_HTTP_RESP_BYTES:
                    self.close()  # unread remainder poisons keep-alive; drop the socket
                    return None, "response_too_large", (time.perf_counter() - t0) * 1000.0
                if resp.will_close:
                    self.close()
            except (OSError, http.client.HTTPException) as exc:
                self.close()
                if attempt == 0 and reused and not self.aborted and isinstance(exc, _STALE_KEEPALIVE):
                    continue  # server dropped an idle keep-alive socket; retry once on a fresh one
                return None, type(exc).__name__, (time.perf_counter() - t0) * 1000.0
            rtt_ms = (time.perf_counter() - t0) * 1000.0
            if status != 200:
                return None, f"http_{status}", rtt_ms
            text = raw.decode("utf-8", "replace")
            ok, result, err = probe_lib.parse_and_validate_jsonrpc(text)
            return (result, None, rtt_ms) if ok else (None, err, rtt_ms)
        raise AssertionError("unreachable: attempt 1 always returns")

    def abort(self) -> None:
        """Unblock an in-flight request from another thread at the race deadline: ``shutdown`` wakes any
        ``connect()`` / ``do_handshake()`` / ``recv()`` / ``getresponse()`` immediately."""
        self.aborted = True
        with self._sock_lock:
            socks = [s for s in (self._sock, getattr(self.conn, "sock", None)) if s is not None]
        for sock in {id(s): s for s in socks}.values():
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(OSError):
                sock.close()

    def close(self) -> None:
        with self._sock_lock:
            conn, self.conn, self._sock = self.conn, None, None
        if conn is not None:
            conn.close()

class WssNewHeadsClient(threading.Thread):
    """RFC 6455 ``eth_subscribe("newHeads")`` client over ``ws://`` / ``wss://`` (TLS 1.3); calls
    ``on_head(provider, block, wall_ts, mono_ts, header)``. Reconnects with capped exponential backoff (starting
    at ``reconnect_backoff_secs``) until ``stop()``; each established session ending before ``stop()`` counts
    as one disconnect."""

    def __init__(self, provider: str, url: str, on_head: Callable[[str, int, float, float, dict], None],
                 stop_event: threading.Event | None = None, timeout: float = 4.0, max_backoff: float = 5.0,
                 reconnect_backoff_secs: float = 0.25) -> None:
        super().__init__(name="ws-newheads", daemon=True)
        self.provider, self.url, self.on_head = provider, url, on_head
        self.stop_event = stop_event or threading.Event()
        self.timeout, self.max_backoff, self.reconnect_backoff = timeout, max_backoff, reconnect_backoff_secs
        self.connects = self.disconnects = self.errors = self.heads = self.pongs_sent = 0
        self.error_kinds: dict[str, int] = {}
        self.handshake_ms: list[float] = []
        self.first_frame_ts: float | None = None  # wall ts of the first post-upgrade data frame
        self.first_head_ts: float | None = None
        self._sock: socket.socket | None = None
        self._sock_lock = threading.Lock()
        self._send_lock, self._established = threading.Lock(), False

    def _note_error(self, kind: str) -> None:
        self.errors += 1
        self.error_kinds[kind] = self.error_kinds.get(kind, 0) + 1

    def run(self) -> None:
        backoff = self.reconnect_backoff
        while not self.stop_event.is_set():
            self._established = False
            try:
                self._session()
                backoff = self.reconnect_backoff
            except (WsProtocolError, OSError, ValueError) as exc:
                if not self.stop_event.is_set():
                    self._note_error(probe_lib.safe_kind(exc) if isinstance(exc, WsProtocolError) else type(exc).__name__)
            finally:
                with self._sock_lock:
                    sock, self._sock = self._sock, None
                with contextlib.suppress(OSError, AttributeError):
                    sock.close()  # type: ignore[union-attr]
            if self.stop_event.is_set():
                break
            self.disconnects += int(self._established)
            self.stop_event.wait(backoff)
            backoff = min(self.max_backoff, backoff * 2)

    def _handshake(self, sock: socket.socket, host: str, port: int, secure: bool, path: str) -> bytes:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        host_hdr = (f"[{host}]" if ":" in host else host) + ("" if port == (443 if secure else 80) else f":{port}")
        hdrs = {"Host": host_hdr, "Upgrade": "websocket", "Connection": "Upgrade", "Sec-WebSocket-Key": key,
                "Sec-WebSocket-Version": "13", "User-Agent": probe_lib.USER_AGENT}
        sock.sendall((f"GET {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in hdrs.items()) + "\r\n").encode())
        buf = bytearray()
        deadline = time.monotonic() + self.timeout
        sock.settimeout(min(0.05, self.timeout))
        try:
            while b"\r\n\r\n" not in buf:
                if self.stop_event.is_set():
                    raise ConnectionAbortedError("stopped")
                if time.monotonic() >= deadline:
                    raise TimeoutError("ws_handshake_timeout")
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk or len(buf) > 16384:
                    raise WsProtocolError("handshake_eof" if not chunk else "handshake_too_large")
                buf += chunk
        finally:
            with contextlib.suppress(OSError):
                sock.settimeout(self.timeout)
        head, _, rest = bytes(buf).partition(b"\r\n\r\n")
        status_line, *hdr_lines = head.decode("latin-1").split("\r\n")
        parts = status_line.split(" ", 2)
        if len(parts) < 2 or parts[1] != "101":
            raise WsProtocolError(f"upgrade_status_{probe_lib.safe_kind(parts[1], 16) if len(parts) > 1 else 'none'}")
        got = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in hdr_lines)}
        if got.get("sec-websocket-accept") != ws_accept_key(key):
            raise WsProtocolError("bad_accept_key")
        return rest

    def _connect_socket(self, host: str, port: int, secure: bool) -> socket.socket:
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        if not infos:
            raise OSError("getaddrinfo returned empty list")
        last_err: OSError | None = None
        sock: socket.socket | None = None
        for af, socktype, proto, _canon, sa in infos:
            if self.stop_event.is_set():
                raise ConnectionAbortedError("stopped")
            raw = socket.socket(af, socktype, proto)
            raw.settimeout(self.timeout)
            with self._sock_lock:
                self._sock = raw
            if self.stop_event.is_set():
                raise ConnectionAbortedError("stopped")
            try:
                raw.connect(sa)
                sock = raw
                break
            except OSError as exc:
                last_err = exc
                with self._sock_lock:
                    if self._sock is raw:
                        self._sock = None
                with contextlib.suppress(OSError):
                    raw.close()
                if self.stop_event.is_set():
                    raise ConnectionAbortedError("stopped") from exc
        if sock is None:
            raise last_err or OSError("connect_failed")
        if secure:
            tls_sock = tls13_context().wrap_socket(sock, server_hostname=host, do_handshake_on_connect=False)
            tls_sock.settimeout(self.timeout)
            with self._sock_lock:
                self._sock = tls_sock
            if self.stop_event.is_set():
                raise ConnectionAbortedError("stopped")
            self._do_tls_handshake(tls_sock)
            sock = tls_sock
        return sock

    def _do_tls_handshake(self, tls_sock: ssl.SSLSocket) -> None:
        """Drive TLS 1.3 handshake via non-blocking selectors so stop() cancels promptly
        without racing cross-thread SSLSocket.close()."""
        deadline = time.monotonic() + self.timeout
        tls_sock.setblocking(False)
        try:
            with selectors.DefaultSelector() as sel:
                while True:
                    if self.stop_event.is_set():
                        raise ConnectionAbortedError("stopped")
                    try:
                        tls_sock.do_handshake()
                        return
                    except ssl.SSLWantReadError:
                        events = selectors.EVENT_READ
                    except ssl.SSLWantWriteError:
                        events = selectors.EVENT_WRITE
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("tls_handshake_timeout")
                    sel.register(tls_sock, events)
                    try:
                        sel.select(timeout=min(0.05, remaining))
                    finally:
                        sel.unregister(tls_sock)
        finally:
            with contextlib.suppress(OSError):
                tls_sock.settimeout(self.timeout)

    def _session(self) -> None:
        secure, host, port, path = _split_url(self.url)
        t0 = time.perf_counter()
        sock = self._connect_socket(host, port, secure)
        rest = self._handshake(sock, host, port, secure, path)
        self.handshake_ms.append((time.perf_counter() - t0) * 1000.0)
        self.connects += 1
        self._established = True
        self._send(SUBSCRIBE_BODY, OP_TEXT)
        sock.settimeout(0.25)
        self._read_loop(sock, bytearray(rest))

    def _read_loop(self, sock: socket.socket, buf: bytearray) -> None:
        if len(buf) > WS_MAX_BUF_BYTES:
            raise WsProtocolError("ws_buffer_too_large")
        frag_op, frag = None, bytearray()
        while not self.stop_event.is_set():
            while True:
                try:
                    dec = decode_ws_frame(buf, allow_masked=False)
                except ValueError as exc:
                    raise WsProtocolError(str(exc)) from exc
                if dec is None:
                    break
                frame, used = dec
                del buf[:used]
                op, payload = frame["opcode"], frame["payload"]
                if op == OP_PING:
                    self._send(payload, OP_PONG)
                    self.pongs_sent += 1
                elif op == OP_CLOSE:
                    with contextlib.suppress(OSError):
                        self._send(payload[:2], OP_CLOSE)
                    return
                elif op in (OP_TEXT, OP_BINARY) and not frame["fin"]:
                    frag_op, frag = op, bytearray(payload)
                elif op in (OP_TEXT, OP_BINARY):
                    self._handle_message(payload)
                elif op == OP_CONT:
                    if frag_op is None or len(frag) + len(payload) > WS_MAX_FRAME_BYTES:
                        raise WsProtocolError("bad_continuation")
                    frag += payload
                    if frame["fin"]:
                        self._handle_message(bytes(frag))
                        frag_op, frag = None, bytearray()
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                return
            if len(buf) + len(chunk) > WS_MAX_BUF_BYTES:
                raise WsProtocolError("ws_buffer_too_large")
            buf += chunk

    def _handle_message(self, payload: bytes) -> None:
        wall, mono = time.time(), time.monotonic()
        self.first_frame_ts = self.first_frame_ts or wall
        text = payload.decode("utf-8", "replace")
        try:
            obj = json.loads(text)
        except ValueError:
            obj = None
        if not isinstance(obj, dict) or obj.get("method") != "eth_subscription":
            ok, err = probe_lib.validate_jsonrpc_payload(text)  # subscribe ack / any reply (NR-07)
            if not ok:
                raise WsProtocolError(f"reply_{probe_lib.safe_kind(err)}")
            return None
        params = obj.get("params")
        header = params.get("result") if isinstance(params, dict) else None
        blk = _parse_quantity(header.get("number")) if isinstance(header, dict) else None
        if obj.get("error") is not None or blk is None or header is None:
            return self._note_error("bad_notification")
        self.heads += 1
        self.first_head_ts = self.first_head_ts or wall
        return self.on_head(self.provider, blk, wall, mono, header)

    def _send(self, payload: bytes, opcode: int) -> None:
        with self._send_lock:
            if self._sock is None:
                raise WsProtocolError("not_connected")
            self._sock.sendall(encode_ws_frame(payload, opcode, masked=True))

    def stop(self) -> None:
        self.stop_event.set()
        if self._established:
            with contextlib.suppress(OSError, WsProtocolError):
                self._send(struct.pack("!H", 1000), OP_CLOSE)
        with self._sock_lock:
            sock = self._sock
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)
            if not isinstance(sock, ssl.SSLSocket):
                with contextlib.suppress(OSError):
                    sock.close()

class _RaceState:
    def __init__(self, names: list[str], duration_secs: float, baseline_secs: float) -> None:
        now = time.monotonic()
        self.lock, self.stop, self.t0_wall = threading.Lock(), threading.Event(), time.time()
        self.deadline, self.baseline_until = now + duration_secs, now + baseline_secs
        # Highest head each provider reported inside the baseline window (consensus input, see consensus_baseline).
        self.baseline: dict[str, int] = {}
        # blk -> provider -> (mono_ts, rtt_ms, wall_ts); the monotonic clock alone orders arrivals.
        self.seen: dict[int, dict[str, tuple[float, float, float]]] = {}
        self.via: dict[tuple[int, str], str] = {}
        self.stats = {n: {"polls": 0, "ok_polls": 0, "errors": 0, "error_kinds": {}, "rtts": []} for n in names}

    def record(self, name: str, blk: int, wall_ts: float, mono_ts: float, rtt_ms: float, transport: str) -> None:
        with self.lock:
            if mono_ts > self.deadline:
                return
            if not self.baseline:  # nobody answered inside the window: first answer opens the baseline
                self.baseline_until = max(self.baseline_until, mono_ts)
            if mono_ts <= self.baseline_until:
                self.baseline[name] = max(self.baseline.get(name, blk), blk)
            bucket = self.seen.setdefault(blk, {})
            if name not in bucket or mono_ts < bucket[name][0]:
                bucket[name] = (mono_ts, rtt_ms, wall_ts)
                self.via[(blk, name)] = transport

    def note_poll(self, name: str, rtt_ms: float | None, err: str | None) -> None:
        with self.lock:
            st = self.stats[name]
            st["polls"] += 1
            if err is None and rtt_ms is not None:
                st["ok_polls"] += 1
                st["rtts"].append(rtt_ms)
            else:
                st["errors"] += 1
                st["error_kinds"][err or "unknown"] = st["error_kinds"].get(err or "unknown", 0) + 1

def _http_poller(state: _RaceState, name: str, session: JsonRpcHttpSession, interval: float) -> None:
    try:
        while not state.stop.is_set() and time.monotonic() < state.deadline:
            started = time.monotonic()
            res, err, rtt = session.call(BLOCK_NUMBER_BODY)
            wall, mono = time.time(), time.monotonic()
            if session.aborted:
                break  # torn down at the deadline mid-flight: not a provider failure
            blk = _parse_quantity(res) if err is None else None
            state.note_poll(name, rtt, err if err is not None or blk is not None else "bad_block_number")
            if blk is not None:
                state.record(name, blk, wall, mono, rtt, "http")
            if mono >= state.deadline:
                break  # window closed: no trailing sleep
            state.stop.wait(max(0.0, min(started + interval, state.deadline) - time.monotonic()))
    finally:
        session.close()

def _lookup_slot_timestamps(url: str | None, blocks: list[int], timeout: float) -> dict[int, int]:
    try:
        session = JsonRpcHttpSession(url or "", timeout)
    except ValueError:
        return {}
    out: dict[int, int] = {}
    budget_end = time.monotonic() + max(2.0, 2.0 * timeout)
    try:
        for blk in sorted(blocks)[-MAX_SLOT_LOOKUPS:]:
            if time.monotonic() > budget_end:
                break
            body = {"jsonrpc": "2.0", "id": 1, "method": "eth_getBlockByNumber", "params": [hex(blk), False]}
            res, _err, _rtt = session.call(json.dumps(body).encode())
            if isinstance(res, dict) and (ts := _parse_quantity(res.get("timestamp"))) is not None:
                out[blk] = ts
    finally:
        session.close()
    return out

def build_remote_script(race_kwargs: dict[str, Any]) -> str:
    """Self-contained ``python3 -`` program: inlines probe_lib + this module, runs once, prints JSON."""
    fe_src = pathlib.Path(__file__).read_text(encoding="utf-8")
    pl_src = pathlib.Path(probe_lib.__file__).read_text(encoding="utf-8")
    return (
        "import json, sys, types\n"
        f"for _n, _s in (('probe_lib', {pl_src!r}), ('freshness_engine', {fe_src!r})):\n"
        "    _m = sys.modules[_n] = types.ModuleType(_n)\n"
        "    _m.__file__ = _n + '.py'\n"
        "    exec(compile(_s, _m.__file__, 'exec'), _m.__dict__)\n"
        f"_a = json.loads({json.dumps(race_kwargs)!r})\n"
        "_a.update({k: [tuple(x) for x in _a[k]] for k in ('providers', 'ws_providers') if _a.get(k) is not None})\n"
        "print(json.dumps(sys.modules['freshness_engine'].run_async_freshness_race(**_a)))\n"
    )

def _run_over_ssh(ssh_host: str, race_kwargs: dict[str, Any]) -> dict[str, Any]:
    if not ssh_host or ssh_host.startswith("-") or any(c.isspace() for c in ssh_host):
        raise ValueError("invalid ssh_host")
    empty = {"init_max_block": 0, "blocks": [], "transport": race_kwargs["mode"], "provider_stats": {}}
    # Endpoints (possibly carrying paid keys) travel over stdin, never argv; one SSH handshake per race.
    # StrictHostKeyChecking=yes: an unknown/changed host key aborts instead of shipping keys to an impostor.
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
            "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=2", "--", ssh_host, "python3", "-"]
    budget = race_kwargs["duration_secs"] + 4.0 * race_kwargs["request_timeout"] + 30.0
    try:
        proc = subprocess.run(argv, input=build_remote_script(race_kwargs), capture_output=True, text=True,
                              timeout=budget, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {**empty, "error": f"ssh_{type(exc).__name__}"}
    if proc.returncode != 0:
        return {**empty, "error": f"ssh_exit_{proc.returncode}"}
    try:
        doc = json.loads(proc.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        doc = None
    return {**doc, "executed_on": "remote"} if isinstance(doc, dict) else {**empty, "error": "remote_invalid_json"}

def consensus_baseline(baseline: dict[str, int], delta: int = OUTLIER_BLOCK_DELTA) -> tuple[int, int | None, set[str]]:
    """``(init_max_block, median_block, outlier_providers)`` from each provider's first-round head.

    The median (``median_low``: always a real observation) is the majority anchor; providers further than
    ``delta`` blocks from it are outliers and excluded. Returning ``median`` prevents a single slightly
    ahead provider from raising the starting line and filtering out normal providers' blocks."""
    if not baseline:
        return 0, None, set()
    median = statistics.median_low(baseline.values())
    outliers = {n for n, blk in baseline.items() if abs(blk - median) > delta}
    return median, median, outliers


def _provider_stats(st: dict[str, Any], ws: WssNewHeadsClient | None, t0_wall: float) -> dict[str, Any]:
    ws_kinds = dict(ws.error_kinds) if ws else {}
    kinds = {**st["error_kinds"], **{f"ws_{k}": v for k, v in ws_kinds.items()}}
    alive = st["ok_polls"] > 0 or bool(ws and ws.heads)
    return {
        "status": "ok" if alive else "failed", "baseline_block": None, "outlier_blocks": 0,
        "polls": st["polls"], "ok_polls": st["ok_polls"], "errors": st["errors"] + (ws.errors if ws else 0),
        "error_kinds": kinds, "error_breakdown": {"http": dict(st["error_kinds"]), "ws": ws_kinds, "outlier_block": 0},
        "median_rtt_ms": round(statistics.median(st["rtts"]), 1) if st["rtts"] else None,
        "first_seen_blocks": 0, "new_blocks_seen": 0, "arrivals_via": {"http": 0, "ws": 0},
        "ws_connects": ws.connects if ws else 0, "ws_disconnects": ws.disconnects if ws else 0,
        "ws_heads": ws.heads if ws else 0,
        "ws_handshake_ms": round(statistics.median(ws.handshake_ms), 1) if ws and ws.handshake_ms else None,
        "ws_first_frame_ts": ws.first_frame_ts if ws else None,
        "ws_first_head_ms": round((ws.first_head_ts - t0_wall) * 1000.0, 1) if ws and ws.first_head_ts else None,
    }

def _prune_zombie_workers() -> int:
    with _ZOMBIE_WORKERS_LOCK:
        _ZOMBIE_WORKERS[:] = [t for t in _ZOMBIE_WORKERS if t.is_alive()]
        return len(_ZOMBIE_WORKERS)


def _try_reserve_worker_slot() -> bool:
    global _ACTIVE_WORKERS_RESERVED
    with _ZOMBIE_WORKERS_LOCK:
        _ZOMBIE_WORKERS[:] = [t for t in _ZOMBIE_WORKERS if t.is_alive()]
        if len(_ZOMBIE_WORKERS) + _ACTIVE_WORKERS_RESERVED >= MAX_ZOMBIE_WORKERS:
            return False
        _ACTIVE_WORKERS_RESERVED += 1
        return True


def _record_zombie_workers(workers: list[threading.Thread], reserved: int = 0) -> None:
    global _ACTIVE_WORKERS_RESERVED
    alive = [w for w in workers if w.is_alive()]
    with _ZOMBIE_WORKERS_LOCK:
        if reserved:
            _ACTIVE_WORKERS_RESERVED = max(0, _ACTIVE_WORKERS_RESERVED - reserved)
        _ZOMBIE_WORKERS[:] = [t for t in _ZOMBIE_WORKERS if t.is_alive()]
        if alive:
            _ZOMBIE_WORKERS.extend(alive)


def run_async_freshness_race(
    providers: list[tuple[str, str]], duration_secs: float = 16.0, interval_secs: float = 0.35, mode: str = "http",
    ws_providers: list[tuple[str, str]] | None = None, ssh_host: str | None = None, ref_url: str | None = None,
    request_timeout: float = 4.0, reconnect_backoff_secs: float = 0.25, outlier_block_delta: int = OUTLIER_BLOCK_DELTA,
) -> dict[str, Any]:
    """Race all providers with zero cross-provider barriers; ``blocks`` matches ``compute_freshness_rankings``.

    ``dual`` keeps each provider's earliest arrival across transports (``arrivals_via``); omitted
    ``ws_providers`` are derived from ``providers`` via scheme swap. Arrivals are ordered by ``time.monotonic()``
    (wall clock only for ``vs_slot_ms``); the baseline is the median-anchored consensus of first-round heads and
    any head more than ``outlier_block_delta`` away is dropped as ``outlier_block``. Every participating provider
    keeps a ``provider_stats`` row with ``status`` ``ok`` / ``failed`` / ``outlier``."""
    if mode not in MODES:
        raise ValueError(f"mode must be one of {MODES}")
    providers = [(str(n), str(u)) for n, u in (providers or [])]
    if ssh_host:
        return _run_over_ssh(ssh_host, {
            "providers": providers, "duration_secs": float(duration_secs), "interval_secs": float(interval_secs),
            "mode": mode, "ws_providers": [list(x) for x in ws_providers] if ws_providers is not None else None,
            "ref_url": ref_url, "request_timeout": float(request_timeout),
            "reconnect_backoff_secs": float(reconnect_backoff_secs), "outlier_block_delta": int(outlier_block_delta)})

    http_targets = providers if mode in ("http", "dual") else []
    ws_targets = [] if mode == "http" else (
        [(str(n), str(u)) for n, u in ws_providers] if ws_providers is not None
        else [(n, derive_ws_url(u)) for n, u in providers])
    names = list(dict.fromkeys([n for n, _ in http_targets] + [n for n, _ in ws_targets]))
    if not names:
        raise ValueError("no providers to race")
    # The baseline never eats more than a quarter of the window, else a short race has no new blocks at all.
    baseline = min(request_timeout, max(0.5, 3.0 * interval_secs), duration_secs / 4.0)
    state = _RaceState(names, duration_secs, baseline)
    sessions: list[JsonRpcHttpSession] = []
    clients: dict[str, WssNewHeadsClient] = {}
    workers: list[threading.Thread] = []
    reserved = 0
    try:
        for name, url in http_targets:
            try:
                session = JsonRpcHttpSession(url, request_timeout)
            except ValueError as exc:
                state.note_poll(name, None, probe_lib.safe_kind(exc))
                continue
            if not _try_reserve_worker_slot():
                state.note_poll(name, None, "zombie_worker_limit")
                continue
            reserved += 1
            sessions.append(session)
            workers.append(threading.Thread(target=_http_poller, args=(state, name, session, interval_secs),
                                            name="http-poller", daemon=True))

        def _on_head(name: str, blk: int, wall: float, mono: float, _header: dict) -> None:
            state.record(name, blk, wall, mono, 0.0, "ws")  # push transport: no request RTT

        for name, url in ws_targets:
            try:
                _split_url(url)  # refuse plaintext / malformed endpoints up front instead of reconnect-looping
            except ValueError as exc:
                state.note_poll(name, None, f"ws_{probe_lib.safe_kind(exc)}")
                continue
            if not _try_reserve_worker_slot():
                state.note_poll(name, None, "ws_zombie_worker_limit")
                continue
            reserved += 1
            clients[name] = WssNewHeadsClient(name, url, _on_head, stop_event=state.stop, timeout=request_timeout,
                                              reconnect_backoff_secs=reconnect_backoff_secs)
            workers.append(clients[name])
        for w in workers:
            w.start()
        state.stop.wait(max(0.0, state.deadline - time.monotonic()))
    finally:
        state.stop.set()
        for s in sessions:
            s.abort()
        for c in clients.values():
            c.stop()
        join_until = time.monotonic() + 1.5
        for w in workers:
            if w.is_alive():
                w.join(timeout=max(0.0, join_until - time.monotonic()))
        _record_zombie_workers(workers, reserved=reserved)
    with state.lock:
        baseline_heads = dict(state.baseline)
        seen = {blk: dict(bucket) for blk, bucket in state.seen.items()}
        via = dict(state.via)
        raw = {n: dict(st, rtts=list(st["rtts"]), error_kinds=dict(st["error_kinds"])) for n, st in state.stats.items()}

    init_max, median, outliers = consensus_baseline(baseline_heads, outlier_block_delta)
    provider_stats = {n: _provider_stats(raw[n], clients.get(n), state.t0_wall) for n in names}
    for n, blk in baseline_heads.items():
        provider_stats[n]["baseline_block"] = blk
    for blk in [b for b in seen if b - init_max > outlier_block_delta]:
        for n in seen.pop(blk):  # implausibly far ahead of the consensus head: isolate, never rank
            provider_stats[n]["outlier_blocks"] += 1
            provider_stats[n]["error_breakdown"]["outlier_block"] += 1
    for n, row in provider_stats.items():
        if n in outliers or row["outlier_blocks"]:
            row["status"] = "outlier"
    new_blocks = [b for b in seen if b > init_max]
    slot_ts = _lookup_slot_timestamps(ref_url or (providers[0][1] if providers else None), new_blocks, request_timeout)
    for blk in new_blocks:
        bucket = seen[blk]
        provider_stats[min(bucket.items(), key=lambda kv: kv[1][0])[0]]["first_seen_blocks"] += 1
        for n in bucket:
            provider_stats[n]["new_blocks_seen"] += 1
            provider_stats[n]["arrivals_via"][via[(blk, n)]] += 1
    return {
        "schema_version": probe_lib.SCHEMA_VERSION, "generated_at_utc": probe_lib.utc_now_iso(),
        "transport": mode, "executed_on": "local", "duration_secs": duration_secs, "interval_secs": interval_secs,
        "init_max_block": init_max, "baseline_median_block": median, "outlier_block_delta": outlier_block_delta,
        "outlier_providers": sorted(n for n, row in provider_stats.items() if row["status"] == "outlier"),
        "provider_stats": provider_stats,
        "blocks": probe_lib.compute_freshness_rankings(seen, init_max, slot_timestamps=slot_ts),
    }
