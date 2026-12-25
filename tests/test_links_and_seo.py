"""End-to-end zero-404 internal-link, SEO and local MCP audit over the materialized static site (pure stdlib).

Builds dist/ from the committed baseline, launches ``scripts/serve_preview.py`` on an ephemeral 127.0.0.1 port and
issues real HTTP requests: every internal ``href``, ``<link rel="canonical">``, ``sitemap.xml`` ``<loc>`` and
``llms.txt`` site path must answer HTTP 200; canonical/sitemap/llms.txt must share the https://rpcvitals.com origin
with ``.html``-free directory routes; section pages must carry WebPage + BreadcrumbList JSON-LD; unknown paths must
return a real 404; and ``POST /mcp`` must speak JSON-RPC 2.0 (initialize, tools/list, tools/call).
"""

from __future__ import annotations

import concurrent.futures
import html.parser
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
ORIGIN = "https://rpcvitals.com"
SITE_HOST = urllib.parse.urlsplit(ORIGIN).netloc
SECTIONS = ("compare", "providers", "chains")
FORBIDDEN_ROUTE = "/paid/compare/"
NON_HTTP_SCHEMES = frozenset({"mailto", "tel", "javascript", "data", "blob"})
# Absolute site URLs, and bare/backticked/markdown-linked root-relative paths in llms.txt prose.
LLMS_ABS_RE = re.compile(r"https?://(?:[a-z0-9-]+\.)*rpcvitals\.com[^\s`'\"()<>\[\]]*", re.IGNORECASE)
LLMS_PATH_RE = re.compile(r"(?<![\w.:/~-])/[^\s`'\"()<>\[\]]*")
# Local preview is plain HTTP on loopback: never route it through an inherited proxy.
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class _PageParser(html.parser.HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []
        self.canonicals: list[str] = []
        self.jsonld: list[str] = []
        self._ld: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        a = {k.lower(): (v or "") for k, v in attrs}
        if a.get("href"):
            self.hrefs.append(a["href"].strip())
        if tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonicals.append(a.get("href", "").strip())
        if tag == "script" and a.get("type", "").strip().lower() == "application/ld+json":
            self._ld = []

    def handle_data(self, data: str) -> None:
        if self._ld is not None:
            self._ld.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._ld is not None:
            self.jsonld.append("".join(self._ld))
            self._ld = None


def _route_of(rel: str) -> str:
    """dist-relative file -> served route (``x/index.html`` -> ``/x/``)."""
    return "/" + (rel[: -len("index.html")] if rel == "index.html" or rel.endswith("/index.html") else rel)


def _site_route(url: str, base: str = "/") -> str | None:
    """Internal route for a site URL/href (query kept, fragment dropped); None for external or non-HTTP targets."""
    parts = urllib.parse.urlsplit(urllib.parse.urljoin(ORIGIN + base, url))
    if parts.scheme in NON_HTTP_SCHEMES or parts.netloc.lower() != SITE_HOST:
        return None
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def _is_site_url(url: str) -> bool:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host == SITE_HOST or host.endswith("." + SITE_HOST)


def _jsonld_types(node: object) -> set[str]:
    found: set[str] = set()
    if isinstance(node, dict):
        t = node.get("@type")
        found.update([t] if isinstance(t, str) else [x for x in t if isinstance(x, str)] if isinstance(t, list) else [])
        for value in node.values():
            found |= _jsonld_types(value)
    elif isinstance(node, list):
        for value in node:
            found |= _jsonld_types(value)
    return found


def _jsonld_nodes(node: object, wanted: str) -> list[dict]:
    if isinstance(node, list):
        return [n for v in node for n in _jsonld_nodes(v, wanted)]
    if not isinstance(node, dict):
        return []
    t = node.get("@type")
    hit = [node] if t == wanted or (isinstance(t, list) and wanted in t) else []
    return hit + [n for v in node.values() for n in _jsonld_nodes(v, wanted)]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TestLinksSeoAndMcp(unittest.TestCase):
    dist: pathlib.Path
    base: str
    pages: dict[str, _PageParser]  # dist-relative html path -> parsed page

    @classmethod
    def setUpClass(cls) -> None:
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="rpcvitals-links-"))
        cls.addClassCleanup(shutil.rmtree, tmp, True)
        cls.dist = tmp / "dist"
        baselines = sorted((REPO_ROOT / "data" / "baselines").glob("*.json"))
        if not baselines:
            raise unittest.SkipTest("no committed baseline under data/baselines/")
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        build = subprocess.run(
            [sys.executable, "site/build_site.py", "--input", str(baselines[-1]),
             "--config", "config/providers.example.json", "--out", str(cls.dist)],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, timeout=300,
        )
        if build.returncode != 0:
            raise AssertionError(f"site build failed ({build.returncode}):\n{build.stdout}\n{build.stderr}")

        port = _free_port()
        log = (tmp / "serve.log").open("wb")
        cls.addClassCleanup(log.close)
        proc = subprocess.Popen(
            [sys.executable, "scripts/serve_preview.py", "--dir", str(cls.dist), "--host", "127.0.0.1",
             "--port", str(port)],
            cwd=REPO_ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        cls.addClassCleanup(cls._stop, proc)  # only ever the PID this test started
        cls.base = f"http://127.0.0.1:{port}"
        deadline = time.monotonic() + 20
        while True:
            if proc.poll() is not None:
                raise AssertionError(f"serve_preview.py exited early ({proc.returncode})")
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    break
            except OSError:
                if time.monotonic() > deadline:
                    raise AssertionError("serve_preview.py did not start listening within 20s")
                time.sleep(0.1)

        cls.pages = {}
        for path in sorted(cls.dist.rglob("*.html")):
            parser = _PageParser()
            parser.feed(path.read_text(encoding="utf-8"))
            cls.pages[path.relative_to(cls.dist).as_posix()] = parser

    @staticmethod
    def _stop(proc: subprocess.Popen) -> None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)

    def _request(self, route: str, payload: dict | None = None) -> tuple[int, str, bytes]:
        """Real HTTP round trip (redirects followed, loopback only) -> (status, content type, body)."""
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self.base + route, data=data, method="GET" if data is None else "POST")
        if data is not None:
            req.add_header("Content-Type", "application/json")
            req.add_header("Accept", "application/json, text/event-stream")
        try:
            with OPENER.open(req, timeout=15) as resp:
                self.assertTrue(resp.geturl().startswith(self.base + "/"), f"{route} redirected off-site")
                return resp.status, resp.headers.get("Content-Type", ""), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.headers.get("Content-Type", ""), exc.read()

    def _text(self, rel: str) -> str:
        return (self.dist / rel).read_text(encoding="utf-8")

    def _sitemap_locs(self) -> list[str]:
        root = ET.fromstring(self._text("sitemap.xml"))
        return [(el.text or "").strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "loc"]

    def _llms_urls(self) -> tuple[list[str], list[str]]:
        """(absolute site URLs, root-relative paths) referenced by llms.txt; templated paths are skipped."""
        text = self._text("llms.txt")
        abs_urls = [u.rstrip(".,;:") for u in LLMS_ABS_RE.findall(text)]
        paths = [p.rstrip(".,;:") for p in LLMS_PATH_RE.findall(LLMS_ABS_RE.sub(" ", text))]
        return abs_urls, [p for p in paths if p and not any(ch in p for ch in "{}*")]

    def _breadcrumb_urls(self, parser: _PageParser) -> list[str]:
        urls = []
        for block in parser.jsonld:
            for crumb in _jsonld_nodes(json.loads(block), "BreadcrumbList"):
                for item in crumb.get("itemListElement") or []:
                    target = item.get("item") if isinstance(item, dict) else None
                    target = target.get("@id") if isinstance(target, dict) else target
                    if isinstance(target, str):
                        urls.append(target)
        return urls

    def test_zero_404_across_all_internal_links(self) -> None:
        self.assertIn("index.html", self.pages)
        sources: dict[str, str] = {}
        for rel, parser in self.pages.items():
            base = _route_of(rel)
            for href in parser.hrefs + parser.canonicals + self._breadcrumb_urls(parser):
                if (route := _site_route(href, base)) is not None:
                    sources.setdefault(route, f"dist/{rel}")
        locs = self._sitemap_locs()
        self.assertTrue(locs, "sitemap.xml has no <loc>")
        for loc in locs:
            if (route := _site_route(loc)) is not None:
                sources.setdefault(route, "sitemap.xml")
        abs_urls, paths = self._llms_urls()
        self.assertTrue(abs_urls or paths, "llms.txt references no site paths")
        for url in abs_urls + paths:
            if (route := _site_route(url)) is not None:
                sources.setdefault(route, "llms.txt")
        self.assertGreaterEqual(len(sources), 10, "suspiciously few internal routes discovered")

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            statuses = dict(zip(sources, pool.map(lambda r: self._request(r)[0], sources)))
        dead = sorted(f"{status} {route} (from {sources[route]})" for route, status in statuses.items() if status != 200)
        self.assertEqual(dead, [], f"{len(dead)}/{len(statuses)} internal links are not HTTP 200")

    def test_status_routes_and_no_paid_compare_leak(self) -> None:
        self.assertTrue((self.dist / "status" / "index.html").is_file(), "missing dist/status/index.html")
        for route in ("/status", "/status/"):
            status, ctype, _ = self._request(route)
            self.assertEqual(status, 200, route)
            self.assertIn("text/html", ctype, route)
        for rel in [*self.pages, "llms.txt"]:
            self.assertNotIn(FORBIDDEN_ROUTE, self._text(rel), f"{rel} links {FORBIDDEN_ROUTE}")

    def test_canonical_sitemap_and_llms_share_origin_and_directory_routes(self) -> None:
        locs = self._sitemap_locs()
        self.assertEqual(len(locs), len(set(locs)), "duplicate sitemap <loc>")
        for loc in locs:
            self.assertTrue(loc == ORIGIN + "/" or loc.startswith(ORIGIN + "/"), f"sitemap off-origin: {loc}")
            self.assertNotIn(".html", loc, f"sitemap must use directory routes: {loc}")

        canonicals: dict[str, str] = {}
        for rel, parser in self.pages.items():
            if rel == "404.html":
                continue
            self.assertEqual(len(parser.canonicals), 1, f"dist/{rel} needs exactly one canonical")
            canon = parser.canonicals[0]
            self.assertTrue(canon.startswith(ORIGIN + "/"), f"dist/{rel} canonical off-origin: {canon}")
            self.assertNotIn(".html", canon, f"dist/{rel} canonical must be a directory route")
            self.assertEqual(urllib.parse.urlsplit(canon).path.rstrip("/"), _route_of(rel).rstrip("/"),
                             f"dist/{rel} canonical does not point at itself")
            self.assertIn(canon, locs, f"dist/{rel} canonical missing from sitemap.xml")
            canonicals[canon] = rel
        page_locs = {loc for loc in locs if not os.path.splitext(urllib.parse.urlsplit(loc).path)[1]}
        self.assertEqual(page_locs, set(canonicals), "sitemap page <loc> set != canonical set")

        abs_urls, paths = self._llms_urls()
        for url in abs_urls:
            self.assertTrue(url.startswith(ORIGIN + "/") or url == ORIGIN, f"llms.txt off-origin URL: {url}")
        for ref in abs_urls + paths:
            self.assertNotIn(".html", ref, f"llms.txt must use directory routes: {ref}")
        for rel, parser in self.pages.items():
            for href in parser.hrefs:
                if _is_site_url(href):
                    self.assertTrue(href.startswith(ORIGIN + "/") or href == ORIGIN, f"dist/{rel}: {href}")

    def test_section_pages_carry_webpage_and_breadcrumb_jsonld(self) -> None:
        for section in SECTIONS:
            pages = [rel for rel in self.pages if rel.startswith(f"{section}/") and rel != f"{section}/index.html"]
            self.assertTrue(pages, f"no /{section}/* pages were generated")
            for rel in pages:
                parser = self.pages[rel]
                self.assertTrue(parser.jsonld, f"dist/{rel} has no JSON-LD")
                docs = []
                for block in parser.jsonld:
                    try:
                        docs.append(json.loads(block))
                    except json.JSONDecodeError as exc:
                        self.fail(f"dist/{rel} invalid JSON-LD: {exc}")
                types = _jsonld_types(docs)
                self.assertTrue({"WebPage", "BreadcrumbList"} <= types, f"dist/{rel} JSON-LD types {sorted(types)}")
                for crumb in _jsonld_nodes(docs, "BreadcrumbList"):
                    items = crumb.get("itemListElement")
                    self.assertTrue(isinstance(items, list) and items, f"dist/{rel} empty BreadcrumbList")
                    self.assertEqual([i.get("position") for i in items], list(range(1, len(items) + 1)), rel)
                    self.assertTrue(all(i.get("name") for i in items), f"dist/{rel} unnamed breadcrumb")
                for url in self._breadcrumb_urls(parser):
                    self.assertTrue(url.startswith(ORIGIN + "/") or url == ORIGIN, f"dist/{rel} crumb {url}")

    def test_unknown_paths_return_real_404(self) -> None:
        for route in (f"/no-such-page-{os.getpid()}/", "/compare/no-such-pair-vs-nothing/", "/status/nope"):
            status, _, _ = self._request(route)
            self.assertEqual(status, 404, route)

    def _rpc(self, req_id: int, method: str, params: dict | None = None) -> dict:
        payload = {"jsonrpc": "2.0", "id": req_id, "method": method, **({"params": params} if params is not None else {})}
        status, ctype, body = self._request("/mcp", payload)
        self.assertEqual(status, 200, f"POST /mcp {method}")
        self.assertIn("json", ctype.lower(), f"POST /mcp {method} content type")
        msg = json.loads(body)
        self.assertEqual((msg.get("jsonrpc"), msg.get("id")), ("2.0", req_id), method)
        self.assertNotEqual("result" in msg, "error" in msg, f"{method}: exactly one of result/error")
        return msg

    def test_local_mcp_endpoint_speaks_jsonrpc(self) -> None:
        init = self._rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                            "clientInfo": {"name": "links-seo-audit", "version": "1"}})
        result = init.get("result") or {}
        self.assertIsInstance(result.get("protocolVersion"), str)
        self.assertTrue((result.get("serverInfo") or {}).get("name"))
        self.assertIn("tools", result.get("capabilities") or {})

        tools = (self._rpc(2, "tools/list", {}).get("result") or {}).get("tools")
        self.assertTrue(isinstance(tools, list) and tools, "tools/list returned no tools")
        for tool in tools:
            self.assertTrue(isinstance(tool.get("name"), str) and tool["name"], tool)
            self.assertEqual((tool.get("inputSchema") or {}).get("type"), "object", tool.get("name"))
        argless = [t["name"] for t in tools if not (t.get("inputSchema") or {}).get("required")]
        self.assertTrue(argless, "need at least one tool callable without required arguments")

        call = self._rpc(3, "tools/call", {"name": argless[0], "arguments": {}})
        out = call.get("result") or {}
        self.assertIsNot(out.get("isError"), True, f"tools/call {argless[0]} reported isError")
        content = out.get("content")
        self.assertTrue(isinstance(content, list) and content, "tools/call returned no content")
        self.assertTrue(any(c.get("type") == "text" and c.get("text") for c in content), "no text content")

        unknown = self._rpc(4, "no/such/method", {})
        self.assertIsInstance((unknown.get("error") or {}).get("code"), int, "unknown method must yield an error")


if __name__ == "__main__":
    unittest.main()
