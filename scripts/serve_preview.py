#!/usr/bin/env python3
"""Zero-dependency threaded local preview server for the materialized static site (dist/).

Text artifacts are cached in memory with a pre-gzipped copy (gzip on ``Accept-Encoding: gzip``); other files fall back
to ``SimpleHTTPRequestHandler``. Routes follow Cloudflare Pages (``/x`` and ``/x/`` -> ``x/index.html`` or
``x.html``); unknown paths get a real HTTP 404 rendering ``404.html``. ``/mcp`` mirrors the Hosted read-only MCP
endpoint: each message runs through the repo's own MCP core (``node`` >= 20) over this server's cached ``/api/v1``.
Local preview only: binds 127.0.0.1 by default; Cloudflare Pages ``_headers``/``_redirects`` are not emulated.
"""

from __future__ import annotations

import argparse
import functools
import gzip
import http.server
import json
import os
import pathlib
import shutil
import subprocess
import sys
import urllib.parse
from typing import Any, NamedTuple

CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".json": "application/json; charset=utf-8",
                 ".md": "text/markdown; charset=utf-8", ".txt": "text/plain; charset=utf-8",
                 ".jsonl": "application/x-ndjson; charset=utf-8", ".svg": "image/svg+xml",
                 ".png": "image/png"}
_CLIENT_GONE = (BrokenPipeError, ConnectionResetError)
MCP_BIN = pathlib.Path(__file__).resolve().parents[1] / "packages" / "cli-mcp" / "bin" / "rpcvitals-mcp.mjs"
MCP_INIT_ID = "rpcvitals-preview-init"
MCP_MAX_BODY, MCP_TIMEOUT_S = 1024 * 1024, 30
MCP_ERRORS = (OSError, RuntimeError, ValueError, subprocess.SubprocessError)
CORS = {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "content-type, accept, mcp-protocol-version, mcp-session-id, last-event-id"}


class Entry(NamedTuple):
    content_type: str
    raw: bytes
    gz: bytes  # b"" -> never gzip


def build_cache(root: pathlib.Path) -> dict[str, Entry]:
    """Map URL path to raw + pre-gzipped bytes; ``x/index.html`` and ``x.html`` also answer ``x``/``x/``."""
    cache: dict[str, Entry] = {}
    aliases: dict[str, Entry] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(filenames):
            ctype = CONTENT_TYPES.get(os.path.splitext(name)[1].lower())
            if ctype is None:
                continue
            path = pathlib.Path(dirpath, name)
            raw = path.read_bytes()
            url = "/" + path.relative_to(root).as_posix()
            entry = cache[url] = Entry(ctype, raw, gzip.compress(raw, compresslevel=9, mtime=0))
            if name == "index.html":
                cache[url[: -len("index.html")]] = entry
                if url != "/index.html":
                    aliases.setdefault(url[: -len("/index.html")], entry)
            elif name.endswith(".html"):
                for alias in (url[: -len(".html")], url[: -len(".html")] + "/"):
                    aliases.setdefault(alias, entry)
    return {**aliases, **cache}  # a real file always wins over a pretty-URL alias


def accepts_gzip(header: str | None) -> bool:
    for part in (header or "").split(","):
        coding, _, params = part.strip().partition(";")
        if coding.strip().lower() == "gzip":
            q = params.strip().lower()
            try:
                return not q.startswith("q=") or float(q[2:]) > 0
            except ValueError:
                return False
    return False


def run_mcp(base_url: str, messages: list[Any]) -> list[dict[str, Any]]:
    """Runs one stateless exchange through the stdio MCP server (initialize first) and returns the reply frames."""
    if (node := shutil.which("node")) is None or not MCP_BIN.is_file():
        raise RuntimeError("the local /mcp endpoint needs node >= 20 and packages/cli-mcp")
    if not any(isinstance(m, dict) and m.get("method") == "initialize" for m in messages):
        messages = [{"jsonrpc": "2.0", "id": MCP_INIT_ID, "method": "initialize", "params": {}}, *messages]
    lines = "".join(json.dumps(m, ensure_ascii=False, separators=(",", ":")) + "\n" for m in messages)
    out = subprocess.run([node, str(MCP_BIN), "--base-url", base_url], input=lines.encode(), capture_output=True,
                         timeout=MCP_TIMEOUT_S, check=False).stdout.decode("utf-8")
    return [f for f in map(json.loads, filter(str.strip, out.splitlines())) if f.get("id") != MCP_INIT_ID]


class PreviewHandler(http.server.SimpleHTTPRequestHandler):
    server: PreviewServer
    cache_control = "public, max-age=60"

    def end_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", self.cache_control)
        super().end_headers()

    def _path(self) -> str:
        return urllib.parse.unquote(urllib.parse.urlsplit(self.path).path)

    def _send(self, status: int, entry: Entry, with_body: bool = True, headers: dict[str, str] | None = None) -> None:
        use_gzip = bool(entry.gz) and accepts_gzip(self.headers.get("Accept-Encoding"))
        body = entry.gz if use_gzip else entry.raw
        self.send_response(status)
        base = {"Content-Type": entry.content_type, "Content-Length": str(len(body)), "Vary": "Accept-Encoding"}
        for key, value in {**base, **({"Content-Encoding": "gzip"} if use_gzip else {}), **(headers or {})}.items():
            self.send_header(key, value)
        self.end_headers()
        if with_body:
            self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        page = self.server.cache.get("/404.html")
        if code == 404 and page is not None:  # a real 404 status that renders the site's own 404 page
            return self._send(404, page, with_body=self.command != "HEAD")
        super().send_error(code, message, explain)

    def list_directory(self, path: str | os.PathLike[str]) -> None:
        self.send_error(404)  # never expose directory listings

    def do_GET(self, with_body: bool = True) -> None:  # client disconnects are silenced in PreviewServer.handle_error
        if self._path() == "/mcp":
            self._mcp_describe(with_body)
        elif (entry := self.server.cache.get(self._path())) is not None:
            self._send(200, entry, with_body)
        else:
            (super().do_GET if with_body else super().do_HEAD)()

    def do_HEAD(self) -> None:
        self.do_GET(with_body=False)

    def _mcp_reply(self, status: int, doc: Any = None, with_body: bool = True, **headers: str) -> None:
        self.cache_control = "no-store"
        raw = b"" if doc is None else json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode()
        self._send(status, Entry("application/json; charset=utf-8", raw, b""), with_body, {**CORS, **headers})

    def _base_url(self) -> str:  # the MCP core reads this server's own cache over loopback
        host, port = self.server.server_address[:2]
        return f"http://{'127.0.0.1' if host in ('', '0.0.0.0') else host}:{port}"

    def _mcp_describe(self, with_body: bool) -> None:
        if "text/event-stream" in (self.headers.get("Accept") or "").lower():
            return self._mcp_reply(405, None, with_body, Allow="GET, POST, OPTIONS")  # no server push (Streamable HTTP)
        try:
            init, tools = run_mcp(self._base_url(), [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                                                     {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
        except MCP_ERRORS as exc:
            return self._mcp_reply(503, {"error": str(exc)}, with_body)
        info = {"endpoint": "/mcp", "transport": "streamable-http (JSON responses, stateless)"}
        self._mcp_reply(200, {**init["result"]["serverInfo"], **info, "capabilities": init["result"]["capabilities"],
                              "tools": tools["result"]["tools"]}, with_body)

    def do_POST(self) -> None:
        if self._path() == "/api/v1/collect":  # local stand-in for the analytics beacon: drain the body, 204 No Content
            length = int(raw) if (raw := self.headers.get("Content-Length") or "").isascii() and raw.isdigit() else 0
            if length > MCP_MAX_BODY:
                self.close_connection = True
            else:
                self.rfile.read(length)
            self.cache_control = "no-store"
            self.send_response(204)
            return self.end_headers()
        if self._path() != "/mcp":
            return self.send_error(405)
        error = lambda code, msg: {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": msg}}  # noqa: E731
        length = int(raw) if (raw := self.headers.get("Content-Length") or "").isascii() and raw.isdigit() else 0
        if length > MCP_MAX_BODY:
            self.close_connection = True  # the oversized body is never read
            return self._mcp_reply(413, error(-32600, f"Invalid Request: message exceeds {MCP_MAX_BODY} bytes"))
        try:
            msg = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError):
            return self._mcp_reply(200, error(-32700, "Parse error"))
        try:
            frames = run_mcp(self._base_url(), [msg])
        except MCP_ERRORS as exc:
            return self._mcp_reply(503, error(-32603, f"Internal error: {exc}"))
        # Notifications (incl. notifications/initialized) and client responses: accepted, no body (Streamable HTTP).
        self._mcp_reply(200, frames[-1]) if frames else self._mcp_reply(202)

    def do_OPTIONS(self) -> None:
        if self._path() != "/mcp":
            return self.send_error(405)
        self._mcp_reply(204)

    def log_message(self, format: str, *args: object) -> None:
        if not self.server.quiet:
            super().log_message(format, *args)


class PreviewServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, root: pathlib.Path, host: str, port: int, quiet: bool = False) -> None:
        root = root.resolve()
        self.cache = build_cache(root)
        self.quiet = quiet
        super().__init__((host, port), functools.partial(PreviewHandler, directory=str(root)))

    def handle_error(self, request: object, client_address: object) -> None:
        if not isinstance(sys.exc_info()[1], _CLIENT_GONE):
            super().handle_error(request, client_address)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Threaded gzip preview server for the RPCVitals static site.")
    parser.add_argument("--dir", default="dist", help="Materialized static site directory.")
    parser.add_argument("--host", default="127.0.0.1", help="Bind address (local preview only).")
    parser.add_argument("--port", type=int, default=8787, help="TCP port.")
    args = parser.parse_args(argv)
    root = pathlib.Path(args.dir)
    if not root.is_dir():
        print(f"[error] --dir {root} does not exist; run site/build_site.py first", file=sys.stderr)
        return 2
    with PreviewServer(root, args.host, args.port) as server:
        url = f"http://{args.host}:{server.server_address[1]}/"
        print(f"[ok] serving {root} on {url} ({len(server.cache)} cached routes; MCP at {url}mcp)", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
