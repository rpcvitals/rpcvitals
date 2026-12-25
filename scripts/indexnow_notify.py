#!/usr/bin/env python3
"""Zero-dependency IndexNow notifier: submit every sitemap.xml <loc> of dist/ to the IndexNow API.

Builds the spec payload {host, key, keyLocation, urlList} from dist/sitemap.xml (same-host URLs only,
<= 10,000 per request). ``--dry-run`` prints a summary and exits 0 without any network I/O. The key may
also come from the INDEXNOW_KEY environment variable; it is never echoed in full (only a masked hint).
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

ENDPOINT = "https://api.indexnow.org/indexnow"
MAX_URLS_PER_REQUEST = 10_000
TIMEOUT_S = 30
KEY_RE = re.compile(r"^[A-Za-z0-9-]{8,128}$")


def sitemap_urls(dist: pathlib.Path, host: str) -> list[str]:
    root = ET.parse(dist / "sitemap.xml").getroot()
    urls: list[str] = []
    for el in root.iter():
        loc = (el.text or "").strip()
        if el.tag.rsplit("}", 1)[-1] != "loc" or not loc:
            continue
        parts = urllib.parse.urlsplit(loc)
        if parts.scheme == "https" and parts.netloc == host and loc not in urls:
            urls.append(loc)
    return urls


def build_payloads(host: str, key: str, key_location: str, urls: list[str]) -> list[dict]:
    return [{"host": host, "key": key, "keyLocation": key_location,
             "urlList": urls[i:i + MAX_URLS_PER_REQUEST]}
            for i in range(0, len(urls), MAX_URLS_PER_REQUEST)]


def mask(key: str) -> str:
    return f"{key[:4]}…({len(key)} chars)"


def post(payload: dict) -> int:
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps(payload).encode("utf-8"), method="POST",
        headers={"Content-Type": "application/json; charset=utf-8", "User-Agent": "rpcvitals-indexnow/1"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=ctx) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Notify IndexNow of every URL listed in dist/sitemap.xml.")
    ap.add_argument("--dist", default="dist", help="static build output directory (default: dist)")
    ap.add_argument("--host", default="rpcvitals.com", help="site host (default: rpcvitals.com)")
    ap.add_argument("--key", default=os.environ.get("INDEXNOW_KEY", ""), help="IndexNow key (or env INDEXNOW_KEY)")
    ap.add_argument("--key-location", default="", help="public key file URL (default: https://<host>/<key>.txt)")
    ap.add_argument("--dry-run", action="store_true", help="print the payload summary only; no network I/O")
    args = ap.parse_args(argv)

    if not KEY_RE.fullmatch(args.key):
        print("indexnow: --key (or INDEXNOW_KEY) must be 8..128 chars of [A-Za-z0-9-]", file=sys.stderr)
        return 2
    key_location = args.key_location or f"https://{args.host}/{args.key}.txt"
    loc = urllib.parse.urlsplit(key_location)
    if loc.scheme != "https" or loc.netloc != args.host:
        print("indexnow: --key-location must be an https URL on --host", file=sys.stderr)
        return 2
    dist = pathlib.Path(args.dist)
    try:
        urls = sitemap_urls(dist, args.host)
    except (OSError, ET.ParseError) as exc:
        print(f"indexnow: cannot read {dist / 'sitemap.xml'}: {exc}", file=sys.stderr)
        return 2
    if not urls:
        print(f"indexnow: no https://{args.host} URLs in sitemap.xml", file=sys.stderr)
        return 2

    payloads = build_payloads(args.host, args.key, key_location, urls)
    print(f"indexnow: host={args.host} key={mask(args.key)} keyLocation={key_location.replace(args.key, '<key>')}")
    print(f"indexnow: {len(urls)} URL(s) in {len(payloads)} request(s) -> {ENDPOINT}")
    if args.dry_run:
        for url in urls[:5]:
            print(f"  {url}")
        if len(urls) > 5:
            print(f"  ... (+{len(urls) - 5} more)")
        print("indexnow: dry-run, nothing submitted")
        return 0

    failed = 0
    for i, payload in enumerate(payloads, 1):
        try:
            status = post(payload)
        except (urllib.error.URLError, OSError) as exc:
            print(f"indexnow: request {i}/{len(payloads)} network error: {exc}", file=sys.stderr)
            failed += 1
            continue
        ok = status in (200, 202)
        print(f"indexnow: request {i}/{len(payloads)} -> HTTP {status} {'OK' if ok else 'FAILED'}")
        failed += not ok
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
