"""Offline tests: scripts/check_seo.py blocks each mutated mini dist/ with the exact SEO-xx id; indexnow --dry-run."""

from __future__ import annotations

import json
import pathlib
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
CHECK_SEO = REPO_ROOT / "scripts" / "check_seo.py"
INDEXNOW = REPO_ROOT / "scripts" / "indexnow_notify.py"
ORIGIN = "https://rpcvitals.com"
# url path -> (title, minimum body words)
PAGES = {
    "/": ("RPCVitals fixture home page for the SEO gate", 220),
    "/status/": ("RPCVitals fixture status page for SEO gate", 120),
    "/providers/": ("RPCVitals fixture provider index for SEO gate", 120),
    "/providers/alpha/": ("RPCVitals fixture provider alpha detail page", 220),
}


def png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")


def page_html(path: str, title: str, words: int, og: str, head: str = "", body: str = "") -> str:
    url = ORIGIN + path
    desc = f"Fixture description for {title}: independent multi-region RPC latency, freshness and uptime metrics."
    ld = json.dumps({"@context": "https://schema.org", "@type": "WebPage", "url": url})
    return (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8" /><title>{title}</title>'
            f'<meta name="description" content="{desc}" /><link rel="canonical" href="{url}" />'
            f'<meta property="og:image" content="{og}" />'
            f'<meta name="twitter:card" content="summary_large_image" />'
            f'<script type="application/ld+json">{ld}</script>{head}</head><body>'
            f'<svg viewBox="0 0 1 1"><title>Logo</title></svg><h1>{title}</h1>'
            f'<p>{" ".join(f"metric{i}" for i in range(words))}</p><a href="/">Home</a> <a href="/status/#top">Status</a> <a href="/mcp">MCP</a> '
            f'<a href="/api/v1/leaderboard.json">API</a> <a href="#main">Skip</a>{body}</body></html>')


class SeoGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dist = pathlib.Path(self._tmp.name) / "dist"
        self.og = ORIGIN + "/og/site.png"
        self.build()

    def write(self, rel: str, content: str | bytes) -> None:
        target = self.dist / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        (target.write_bytes if isinstance(content, bytes) else target.write_text)(content)

    def build(self, overrides: dict | None = None) -> None:
        overrides = overrides or {}
        for path, (title, words) in PAGES.items():
            kw = {"title": title, "words": words, "og": self.og, **overrides.get(path, {})}
            self.write(f"{path.lstrip('/')}index.html", page_html(path, **kw))
        locs = "".join(f"<url><loc>{ORIGIN}{p}</loc></url>" for p in PAGES)
        self.write("sitemap.xml", f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/'
                                  f'sitemap/0.9">{locs}</urlset>')
        ai_bots = "\n".join(
            f"User-agent: {b}\nAllow: /\n"
            for b in ("GPTBot", "OAI-SearchBot", "ChatGPT-User", "gpt-actions", "Claude-SearchBot", "Claude-User",
                      "PerplexityBot", "ExaSearchBot", "Meta-WebIndexer", "Amazonbot", "GoogleOther", "Google-Extended")
        )
        for rel, content in {"og/site.png": png(1200, 630), "api/v1/leaderboard.json": "{}", "llms.txt": "# R\n",
                             "llms-full.txt": "# R full\n",
                             "robots.txt": f"{ai_bots}\nUser-agent: *\nAllow: /\nSitemap: {ORIGIN}/sitemap.xml\n",
                             "404.html": '<head><meta name="robots" content="noindex" /></head><p>404</p>'}.items():
            self.write(rel, content)

    def run_gate(self) -> tuple[int, set[str], list[dict]]:
        proc = subprocess.run([sys.executable, str(CHECK_SEO), "--dist", str(self.dist), "--origin", ORIGIN,
                               "--json"], capture_output=True, text=True, timeout=60)
        report = json.loads(proc.stdout)
        return proc.returncode, {v["check"] for v in report["violations"]}, report["violations"]

    def assert_blocked(self, check: str) -> None:
        code, checks, violations = self.run_gate()
        self.assertEqual(code, 1, violations)
        self.assertEqual(checks, {check}, violations)

    def test_valid_dist_passes(self) -> None:
        code, _, violations = self.run_gate()
        self.assertEqual((code, violations), (0, []))

    def test_missing_svg_or_wrong_size_og_image_blocked(self) -> None:
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630"/>'
        for case, og, file, content in (("missing", "/og/site.png", None, None),
                                         ("svg", "/og/site.svg", "og/site.svg", svg),
                                         ("not-png", "/og/site.png", "og/site.png", svg),
                                         ("1200x600", "/og/site.png", "og/site.png", png(1200, 600))):
            with self.subTest(case=case):
                self.og = ORIGIN + og
                self.build()
                (self.dist / "og" / "site.png").unlink()
                if file:
                    self.write(file, content)
                self.assert_blocked("SEO-05")

    def test_duplicate_title_blocked(self) -> None:
        self.build({"/status/": {"title": PAGES["/"][0]}})
        dup = {v["path"] for v in self.run_gate()[2] if v["check"] == "SEO-02"}
        self.assertEqual(dup, {"index.html", "status/index.html"})

    def test_blocking_script_blocked(self) -> None:
        self.build({"/providers/": {"head": '<script src="/a.js"></script><script defer src="/b.js"></script>'
                                            '<script type="module" src="/c.js"></script>'
                                            '<script async src="/cdn-cgi/challenge.js"></script>'}})
        _, checks, violations = self.run_gate()
        self.assertEqual(checks, {"SEO-07"}, violations)
        self.assertEqual(sorted(v["detail"].rsplit(" ", 1)[-1] for v in violations), ["/a.js", "/cdn-cgi/challenge.js"])

    def test_broken_link_blocked(self) -> None:
        self.build({"/providers/alpha/": {"body": '<a href="/providers/missing/">x</a>'}})
        self.assert_blocked("SEO-08")

    def test_thin_page_blocked(self) -> None:
        self.build({"/providers/alpha/": {"words": 150}})
        self.assert_blocked("SEO-09")

    def test_sitemap_orphan_and_404_noindex(self) -> None:
        self.write("extra/index.html", (self.dist / "status" / "index.html").read_text())
        self.write("404.html", "<html><body>404</body></html>")
        self.assertTrue({"SEO-01", "SEO-10"} <= self.run_gate()[1])

    def test_dataset_jsonld_license_description_creator_enforced(self) -> None:
        base_ds = {
            "@context": "https://schema.org",
            "@type": "Dataset",
            "name": "RPCVitals Fixture Dataset",
            "description": "Independent multi-region Web3 RPC latency and freshness benchmark dataset.",
            "license": "https://creativecommons.org/licenses/by/4.0/",
            "creator": {"@type": "Organization", "name": "RPCVitals", "url": ORIGIN + "/"},
        }
        for case, mutate in (
            ("missing_license", lambda d: d.pop("license")),
            ("non_url_license", lambda d: d.__setitem__("license", "CC-BY-4.0")),
            ("missing_creator", lambda d: d.pop("creator")),
            ("short_description", lambda d: d.__setitem__("description", "Too short")),
        ):
            with self.subTest(case=case):
                ds = dict(base_ds)
                mutate(ds)
                self.build({"/": {"head": f'<script type="application/ld+json">{json.dumps(ds)}</script>'}})
                self.assert_blocked("SEO-06")
        self.build({"/": {"head": f'<script type="application/ld+json">{json.dumps(base_ds)}</script>'}})
        self.assertEqual((self.run_gate()[0], self.run_gate()[2]), (0, []))

    def test_render_html_fallback_datasets_include_license_and_creator(self) -> None:
        sys.path.insert(0, str(REPO_ROOT / "site"))
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
        import check_seo as seo_gate  # noqa: E402
        import render_html as rh  # noqa: E402

        ld = rh._json_ld({"providers": [], "tier": "public", "snapshot_timestamp_utc": "2026-12-26T00:00:00Z"})
        ds = next(n for n in ld["@graph"] if n.get("@type") == "Dataset")
        self.assertEqual(ds["license"], "https://creativecommons.org/licenses/by/4.0/")
        self.assertEqual(ds["creator"]["@type"], "Organization")
        self.assertEqual(seo_gate.check_ldjson_block(json.dumps(ld), 1), [])

    def test_indexnow_dry_run(self) -> None:
        key = "fixture-indexnow-key-0001"
        proc = subprocess.run([sys.executable, str(INDEXNOW), "--dist", str(self.dist), "--host", "rpcvitals.com",
                               "--key", key, "--dry-run"], capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn(f"{len(PAGES)} URL(s) in 1 request(s)", proc.stdout)
        self.assertIn("keyLocation=https://rpcvitals.com/<key>.txt", proc.stdout)
        self.assertNotIn(key, proc.stdout)


if __name__ == "__main__":
    unittest.main()
