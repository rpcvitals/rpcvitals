#!/usr/bin/env python3
"""Zero-dependency deterministic SEO + performance gate over the static build artifacts (dist/).

10 deterministic offline checks, non-zero exit on any violation: SEO-01 sitemap<->dist bidirectional,
SEO-02 head title 25..65 unique (inline <svg><title> ignored), SEO-03 meta description 90..165 unique,
SEO-04 single <h1> + self canonical, SEO-05 og:image 1200x630 PNG + twitter summary_large_image, SEO-06 valid
JSON-LD, SEO-07 no render-blocking / /cdn-cgi/ scripts, SEO-08 no broken internal links, SEO-09 anti thin
content + gzip <= 28 KB, SEO-10 robots.txt / llms.txt / llms-full.txt / 404.html (noindex) present.
"""

from __future__ import annotations

import argparse
import gzip
import html.parser
import json
import pathlib
import re
import struct
import sys
import urllib.parse
import xml.etree.ElementTree as ET
from typing import NamedTuple

DEFAULT_ORIGIN = "https://rpcvitals.com"
TITLE_LEN, DESC_LEN = (25, 65), (90, 165)
CORE_MIN_WORDS, INDEX_MIN_WORDS = 200, 100
MAX_GZIP_BYTES = 28 * 1024
OG_SIZE = (1200, 630)
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
NOT_FOUND_PAGE = "404.html"
REQUIRED_FILES = ("robots.txt", "llms.txt", "llms-full.txt", NOT_FOUND_PAGE)
REQUIRED_AI_CRAWLERS = (
    "GPTBot", "OAI-SearchBot", "ChatGPT-User", "gpt-actions",
    "Claude-SearchBot", "Claude-User", "PerplexityBot",
    "ExaSearchBot", "Meta-WebIndexer", "Amazonbot", "GoogleOther", "Google-Extended",
)
DYNAMIC_ROUTES = frozenset({"/mcp"})  # edge-served Pages Functions routes with no static file in dist/
SKIP_TEXT_TAGS = frozenset({"script", "style", "template", "noscript"})
WORD_RE = re.compile(r"[^\W_]+(?:['’-][^\W_]+)*")


class Violation(NamedTuple):
    check: str
    path: str
    detail: str


class PageParser(html.parser.HTMLParser):
    """Single-pass extractor of the SEO-relevant signals of one HTML document."""

    def __init__(self, raw: str) -> None:
        super().__init__(convert_charrefs=True)
        self.titles, self.canonicals, self.ldjson, self.hrefs, self.text = [], [], [], [], []
        self.metas: dict[str, list[str]] = {}
        self.scripts: list[dict[str, str]] = []
        self.h1 = self._svg = self._skip = 0
        self._in_head = False
        self._title: list[str] | None = None
        self._ld: list[str] | None = None
        self.feed(raw)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "svg":
            self._svg += 1
        if self._svg:
            return
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag in ("head", "body"):
            self._in_head = tag == "head"
        elif tag == "title" and self._in_head:
            self._title = []
        elif tag == "meta" and (a.get("name") or a.get("property")):
            key = (a.get("name") or a.get("property")).lower()
            self.metas.setdefault(key, []).append(a.get("content", "").strip())
        elif tag == "link" and "canonical" in a.get("rel", "").lower().split():
            self.canonicals.append(a.get("href", "").strip())
        elif tag == "h1":
            self.h1 += 1
        elif tag == "a" and a.get("href"):
            self.hrefs.append(a["href"].strip())
        if tag == "script":
            self.scripts.append(a)
            if a.get("type", "").lower() == "application/ld+json":
                self._ld = []
        self._skip += tag in SKIP_TEXT_TAGS

    def handle_endtag(self, tag: str) -> None:
        if self._svg:
            self._svg -= tag == "svg"
            return
        if tag == "head":
            self._in_head = False
        elif tag == "title" and self._title is not None:
            self.titles.append(" ".join("".join(self._title).split()))
            self._title = None
        elif tag == "script" and self._ld is not None:
            self.ldjson.append("".join(self._ld))
            self._ld = None
        if tag in SKIP_TEXT_TAGS and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._svg:
            return
        if self._title is not None:
            self._title.append(data)
        elif self._ld is not None:
            self._ld.append(data)
        elif not self._skip and not self._in_head:
            self.text.append(data)


def page_url(origin: str, rel: str) -> str:
    """Canonical directory-style URL for a dist-relative HTML path (Pages strips index.html / .html)."""
    is_index = rel == "index.html" or rel.endswith("/index.html")
    return f"{origin}/{rel[: -len('index.html' if is_index else '.html')]}"


def resolves(dist: pathlib.Path, path: str) -> bool:
    """True when a URL path is served by a real static file in dist/ (Pages routing semantics)."""
    rel = urllib.parse.unquote(path).lstrip("/")
    if ".." in pathlib.PurePosixPath(rel).parts:
        return False
    base = dist / rel
    if path.endswith("/"):
        return (base / "index.html").is_file()
    return base.is_file() or (dist / f"{rel}.html").is_file() or (base / "index.html").is_file()


def redirect_sources(dist: pathlib.Path) -> set[str]:
    file = dist / "_redirects"
    lines = file.read_text(encoding="utf-8").splitlines() if file.is_file() else []
    return {ln.split()[0] for ln in lines if ln.strip() and not ln.lstrip().startswith("#")}


def check_sitemap(dist: pathlib.Path, origin: str, pages: dict[str, str]) -> list[Violation]:
    def fail(detail: str, path: str = "sitemap.xml") -> Violation:
        return Violation("SEO-01", path, detail)

    try:
        root = ET.parse(dist / "sitemap.xml").getroot()
    except (OSError, ET.ParseError) as exc:
        return [fail(f"missing or invalid sitemap.xml: {exc}")]
    locs = [(el.text or "").strip() for el in root.iter() if el.tag.rsplit("}", 1)[-1] == "loc"]
    out = [] if locs else [fail("sitemap has no <loc> entries")]
    seen: set[str] = set()
    for loc in locs:
        if loc in seen:
            out.append(fail(f"duplicate <loc> {loc}"))
        seen.add(loc)
        if not loc.startswith(origin + "/"):
            out.append(fail(f"<loc> outside origin {origin}: {loc}"))
        elif not resolves(dist, urllib.parse.urlsplit(loc).path):
            out.append(fail(f"<loc> has no file in dist/ (404): {loc}"))
    out += [fail(f"page missing from sitemap.xml: {url}", rel) for rel, url in pages.items() if url not in seen]
    return out


def check_og(dist: pathlib.Path, origin: str, doc: PageParser) -> list[str]:
    errors = [] if "summary_large_image" in doc.metas.get("twitter:card", []) else [
        "missing <meta name=\"twitter:card\" content=\"summary_large_image\">"]
    og = doc.metas.get("og:image", [])
    if len(og) != 1:
        return errors + [f"expected exactly 1 og:image, found {len(og)}"]
    path = urllib.parse.urlsplit(og[0]).path
    if not (og[0].startswith(origin + "/og/") and path.lower().endswith(".png")):
        return errors + [f"og:image must be an absolute {origin}/og/....png URL: {og[0]}"]
    file = dist / urllib.parse.unquote(path).lstrip("/")
    if not resolves(dist, path) or not file.is_file():
        return errors + [f"og:image file missing in dist/: {path}"]
    with file.open("rb") as fh:
        head = fh.read(24)
    if len(head) < 24 or head[:8] != PNG_MAGIC or head[12:16] != b"IHDR":
        return errors + [f"og:image is not a valid PNG (magic/IHDR): {path}"]
    size = struct.unpack(">II", head[16:24])
    if size != OG_SIZE:
        return errors + [f"og:image is {size[0]}x{size[1]}, must be {OG_SIZE[0]}x{OG_SIZE[1]}: {path}"]
    return errors


def ldjson_ok(block: str) -> bool:
    try:
        data = json.loads(block)
    except json.JSONDecodeError:
        return False
    nodes = data if isinstance(data, list) else [data]
    return bool(nodes) and all(isinstance(n, dict) and "@context" in n and ("@type" in n or "@graph" in n)
                               for n in nodes)


def _walk_datasets(obj: object) -> list[dict]:
    out: list[dict] = []
    if isinstance(obj, dict):
        kind = obj.get("@type")
        if kind == "Dataset" or (isinstance(kind, list) and "Dataset" in kind):
            out.append(obj)
        for v in obj.values():
            out.extend(_walk_datasets(v))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(_walk_datasets(v))
    return out


def _creator_ok(creator: object) -> bool:
    items = creator if isinstance(creator, list) else ([creator] if isinstance(creator, dict) else [])
    return any(isinstance(c, dict) and ((isinstance(c.get("name"), str) and c["name"].strip())
                                        or (isinstance(c.get("@id"), str) and c["@id"].strip())) for c in items)


def check_ldjson_block(block: str, idx: int) -> list[str]:
    if not ldjson_ok(block):
        return [f"JSON-LD block #{idx} is invalid JSON or lacks @context and (@type or @graph)"]
    data = json.loads(block)
    errors: list[str] = []
    for ds in _walk_datasets(data):
        lic = ds.get("license")
        if not (isinstance(lic, str) and lic.strip().startswith(("https://", "http://"))):
            errors.append(f"JSON-LD block #{idx} Dataset missing valid URL 'license'")
        desc = ds.get("description")
        if not (isinstance(desc, str) and len(desc.strip()) >= 20):
            errors.append(f"JSON-LD block #{idx} Dataset missing/short 'description'")
        if not _creator_ok(ds.get("creator")):
            errors.append(f"JSON-LD block #{idx} Dataset missing 'creator'")
    return errors


def check_page(dist: pathlib.Path, origin: str, rel: str, url: str, raw: bytes, doc: PageParser) -> list[Violation]:
    out: list[Violation] = []

    def fail(check: str, detail: str) -> None:
        out.append(Violation(check, rel, detail))

    for check, label, values, (lo, hi) in (("SEO-02", "<head><title>", doc.titles, TITLE_LEN),
                                           ("SEO-03", "meta description", doc.metas.get("description", []), DESC_LEN)):
        if len(values) != 1:
            fail(check, f"expected exactly 1 {label}, found {len(values)}")
        elif not lo <= len(values[0]) <= hi:
            fail(check, f"{label} length {len(values[0])} not in {lo}..{hi}")
    if doc.h1 != 1:
        fail("SEO-04", f"expected exactly 1 <h1>, found {doc.h1}")
    if doc.canonicals != [url]:
        fail("SEO-04", f"canonical must be exactly [{url}], found {doc.canonicals}")
    for detail in check_og(dist, origin, doc):
        fail("SEO-05", detail)
    if not doc.ldjson:
        fail("SEO-06", "no <script type=\"application/ld+json\"> block")
    for i, block in enumerate(doc.ldjson, 1):
        for detail in check_ldjson_block(block, i):
            fail("SEO-06", detail)
    for attrs in doc.scripts:
        src = attrs.get("src", "")
        if "/cdn-cgi/" in src:
            fail("SEO-07", f"injected /cdn-cgi/ script: {src}")
        elif src and not ({"async", "defer"} & attrs.keys() or attrs.get("type", "").lower() == "module"):
            fail("SEO-07", f"render-blocking external script (no async/defer): {src}")
    path = urllib.parse.urlsplit(url).path  # section index (/providers/) and /status/ get the lower floor
    need = INDEX_MIN_WORDS if path == "/status/" or (path.endswith("/") and path.count("/") == 2) else CORE_MIN_WORDS
    words = len(WORD_RE.findall(" ".join(doc.text)))
    if words < need:
        fail("SEO-09", f"thin content: {words} words < {need}")
    if (gz := len(gzip.compress(raw, 9))) > MAX_GZIP_BYTES:
        fail("SEO-09", f"gzip size {gz} B > {MAX_GZIP_BYTES} B")
    return out


def check_links(dist: pathlib.Path, origin: str, rel: str, doc: PageParser, redirects: set[str]) -> list[Violation]:
    out: list[Violation] = []
    for href in doc.hrefs:
        local = href[len(origin):] if href.startswith(origin + "/") else href
        if not local.startswith("/") or local.startswith("//"):
            continue
        path = urllib.parse.urlsplit(local).path
        if not (path in DYNAMIC_ROUTES or path in redirects or resolves(dist, path)):
            out.append(Violation("SEO-08", rel, f"broken internal link: {href}"))
    return out


def check_required(dist: pathlib.Path) -> list[Violation]:
    out = [Violation("SEO-10", name, "required file missing or empty") for name in REQUIRED_FILES
           if not (dist / name).is_file() or (dist / name).stat().st_size == 0]
    not_found = dist / NOT_FOUND_PAGE
    if not_found.is_file() and not_found.stat().st_size:
        robots = PageParser(not_found.read_text(encoding="utf-8")).metas.get("robots", [])
        if not any("noindex" in r.lower() for r in robots):
            out.append(Violation("SEO-10", NOT_FOUND_PAGE, "404.html lacks <meta name=\"robots\" content=\"noindex\">"))
    robots_txt = dist / "robots.txt"
    if robots_txt.is_file() and robots_txt.stat().st_size:
        body = robots_txt.read_text(encoding="utf-8", errors="replace")
        for bot in REQUIRED_AI_CRAWLERS:
            if f"User-agent: {bot}" not in body:
                out.append(Violation("SEO-10", "robots.txt", f"missing explicit AI crawler allow entry: User-agent: {bot}"))
        if "Sitemap:" not in body:
            out.append(Violation("SEO-10", "robots.txt", "missing Sitemap directive"))
    return out


def audit(dist: pathlib.Path, origin: str) -> tuple[int, list[Violation]]:
    redirects = redirect_sources(dist)
    pages: dict[str, str] = {}
    violations: list[Violation] = []
    seen = {"SEO-02": {}, "SEO-03": {}}  # check -> value -> [rel]
    for file in sorted(p for p in dist.rglob("*.html") if p.is_file()):
        rel = file.relative_to(dist).as_posix()
        raw = file.read_bytes()
        doc = PageParser(raw.decode("utf-8", errors="replace"))
        violations += check_links(dist, origin, rel, doc, redirects)
        if rel == NOT_FOUND_PAGE:
            continue
        pages[rel] = page_url(origin, rel)
        violations += check_page(dist, origin, rel, pages[rel], raw, doc)
        for check, values in (("SEO-02", doc.titles), ("SEO-03", doc.metas.get("description", []))):
            for value in values[:1]:
                seen[check].setdefault(value, []).append(rel)
    for check, index in seen.items():
        label = "title" if check == "SEO-02" else "meta description"
        violations += [Violation(check, rel, f"duplicate {label} shared with {len(rels) - 1} other page(s)")
                       for rels in index.values() if len(rels) > 1 for rel in rels]
    violations = check_sitemap(dist, origin, pages) + violations + check_required(dist)
    return len(pages), sorted(violations, key=lambda v: (v.check, v.path, v.detail))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Deterministic SEO + performance gate over dist/ (SEO-01..SEO-10).")
    ap.add_argument("--dist", default="dist", help="static build output directory (default: dist)")
    ap.add_argument("--origin", default=DEFAULT_ORIGIN, help=f"canonical https origin (default: {DEFAULT_ORIGIN})")
    ap.add_argument("--json", action="store_true", help="emit a machine-readable JSON report")
    args = ap.parse_args(argv)
    origin, dist = args.origin.rstrip("/"), pathlib.Path(args.dist)
    bad_origin = not origin.startswith("https://") or urllib.parse.urlsplit(origin).path
    if bad_origin or not dist.is_dir():
        reason = f"--origin must be a bare https origin: {args.origin!r}" if bad_origin else f"no dist dir: {dist}"
        print(f"check_seo: {reason}", file=sys.stderr)
        return 2
    page_count, violations = audit(dist, origin)
    if args.json:
        print(json.dumps({"ok": not violations, "pages": page_count, "checks": 10,
                          "violations": [v._asdict() for v in violations]}, indent=2, ensure_ascii=False))
    else:
        for v in violations:
            print(f"FAIL [{v.check}] {v.path}: {v.detail}")
        print(f"check_seo: {page_count} page(s), 10 checks -> "
              + ("PASS" if not violations else f"FAIL ({len(violations)} violation(s))"))
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
