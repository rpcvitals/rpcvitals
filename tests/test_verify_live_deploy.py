#!/usr/bin/env python3
"""Offline tests for two-layer post-deploy verification and Parquet batch timestamp consistency."""

from __future__ import annotations

import contextlib
import datetime as dt
import http.client
import io
import json
import pathlib
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
for _d in (ROOT / "scripts", ROOT / "site"):
    if str(_d) not in sys.path:
        sys.path.append(str(_d))

import build_site  # noqa: E402
import export_parquet_dataset as epd  # noqa: E402
import verify_live_deploy as vld  # noqa: E402


class _MockSiteServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, routes: dict[str, bytes]) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.routes = routes
        self.hits = 0
        self.flip_after: int | None = None
        self.alt_routes: dict[str, bytes] = {}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args: Any) -> None:
        return

    def do_GET(self) -> None:  # noqa: N802
        srv: _MockSiteServer = self.server  # type: ignore[assignment]
        srv.hits += 1
        table = srv.alt_routes if (srv.flip_after is not None and srv.hits > srv.flip_after) else srv.routes
        body = table.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _sample_routes(ts: str) -> dict[str, bytes]:
    evidence = {"schema_version": 1, "kind": "latency", "ts_utc": ts, "provider": "A"}
    return {
        "/api/v1/leaderboard.json": json.dumps({"snapshot_timestamp_utc": ts, "providers": [{"provider": "A"}]}).encode(),
        "/api/v1/pricing.json": json.dumps({"snapshot_timestamp_utc": ts, "providers": [{"provider": "A"}]}).encode(),
        "/api/v1/workloads.json": json.dumps(
            {"snapshot_timestamp_utc": ts, "real_workload": {"deep_archive": {"A": {"success_pct": 100.0}}}}).encode(),
        "/api/v1/probes.json": json.dumps({"snapshot_timestamp_utc": ts, "probes": [{"city": "Frankfurt"}]}).encode(),
        "/api/citable.json": json.dumps({"snapshot_timestamp_utc": ts, "asOf": ts, "stats": [{"slug": "s1"}]}).encode(),
        "/api/v1/evidence/latest.jsonl": (json.dumps(evidence) + "\n").encode(),
    }


BASE, DEPLOY = "http://domain.test", "http://abc123.deploy.test"
EVIDENCE = vld.EVIDENCE_PATH
Site = Callable[[str, int], "bytes | Exception"]


def _raw(body: bytes = b"", *, status: str = "200 OK", length: int | None = None, headers: str = "") -> bytes:
    size = len(body) if length is None else length
    return f"HTTP/1.1 {status}\r\nContent-Length: {size}\r\n{headers}\r\n".encode() + body


def _serve(routes: dict[str, bytes]) -> Site:
    return lambda path, _n: _raw(routes[path]) if path in routes else _raw(status="404 Not Found")


def _ago(hours: float) -> str:
    then = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    return then.replace(microsecond=0).isoformat().replace("+00:00", "Z")


class _Wire(urllib.request.HTTPHandler):
    """Socket-free transport: raw HTTP/1.1 bytes go through the real urllib + http.client response stack."""

    def __init__(self, sites: dict[str, Site]) -> None:
        super().__init__()
        self.sites = {urllib.parse.urlsplit(url).netloc: site for url, site in sites.items()}
        self.hits: Counter[tuple[str, str]] = Counter()

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        key = (req.host, req.selector)
        reply = self.sites[req.host](req.selector, self.hits[key])  # n-th request for this path, from 0
        self.hits[key] += 1
        if isinstance(reply, Exception):
            raise reply
        sock = mock.Mock(makefile=lambda *_a, **_k: io.BytesIO(reply))
        resp = http.client.HTTPResponse(sock, method="GET")
        resp.begin()
        resp.msg = resp.reason  # what AbstractHTTPHandler.do_open does
        return resp


class TestTwoLayerVerification(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dist = pathlib.Path(tmp.name)
        self.new, self.old = _sample_routes(_ago(0.1)), _sample_routes(_ago(2.1))
        self._write_dist(self.new)

    def _write_dist(self, routes: dict[str, bytes]) -> None:
        for rel, body in routes.items():
            path = self.dist / rel.lstrip("/")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(body)

    @contextlib.contextmanager
    def _wire(self, sites: dict[str, Site]):
        wire = _Wire(sites)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), vld._SameOriginRedirect(), wire)
        with mock.patch.object(vld, "_OPENER", opener):
            yield wire

    def _run(self, sites: dict[str, Site], *, retries: int = 1, **kw: Any) -> dict[str, Any]:
        with self._wire(sites):
            return vld.verify_live_deploy(BASE, retries=retries, interval=0.0, **kw)

    def _fails(self, needle: str, sites: dict[str, Site], *, retries: int = 1, **kw: Any) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            self._run(sites, retries=retries, **kw)
        self.assertIn(needle, str(ctx.exception))

    # ---------------------------------------------------------------- layer 1: atomic deploy
    def test_real_build_output_verifies_byte_for_byte(self) -> None:
        build_site.build_site(ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json", self.dist / "out",
                              ROOT / "config" / "providers.example.json")
        out = self.dist / "out"
        res = self._run({BASE: lambda path, _n: _raw((out / path.lstrip("/")).read_bytes())}, dist=out)
        self.assertEqual((res["public_readback"], res["endpoints_verified"], res["dist_verified"]), ("success", 6, True))
        self.assertEqual(res["checksums"], vld.dist_checksums(out))
        self.assertTrue(all(len(digest) == 64 for digest in res["checksums"].values()))
        self.assertGreater(res["counts"]["evidence_lines"], 10)

    def test_hollow_or_partial_evidence_records_never_pass(self) -> None:
        ts = _ago(0.1)
        good = {"schema_version": 1, "kind": "latency", "ts_utc": ts}
        bad = [{}, [], {**good, "schema_version": True}, {**good, "schema_version": "1"}, {**good, "kind": " "},
               {**good, "ts_utc": "yesterday"}, *({k: v for k, v in good.items() if k != gone} for gone in good)]
        for rec in bad:
            with self.subTest(rec=rec):
                body = (json.dumps(good) + "\n" + json.dumps(rec) + "\n").encode()
                self._fails(f"{EVIDENCE} line 2", {BASE: _serve({**self.new, EVIDENCE: body})})
        self._fails("empty NDJSON", {BASE: _serve({**self.new, EVIDENCE: b"\n"})})

    def test_hollow_workloads_shell_is_rejected(self) -> None:
        path = "/api/v1/workloads.json"
        ts = json.loads(self.new[path])["snapshot_timestamp_utc"]
        for extra in ({}, {"real_workload": {}}, {"real_workload": {"deep_archive": {}}}, {"real_workload": [1]}):
            with self.subTest(extra=extra):
                body = json.dumps({"snapshot_timestamp_utc": ts, **extra}).encode()
                self._fails("hollow shell", {BASE: _serve({**self.new, path: body})})

    def test_same_timestamp_with_different_bytes_is_a_deploy_mismatch(self) -> None:
        for rel, body in self.new.items():
            with self.subTest(rel=rel):
                served = {**self.new, rel: body.replace(b'"A"', b'"B"').replace(b"Frankfurt", b"Sydney").replace(b"s1", b"s2")}
                self.assertNotEqual(served[rel], body)
                self.assertEqual(self._run({BASE: _serve(served)})["public_readback"], "success")  # invisible without dist
                self._fails(f"deploy_mismatch: SHA-256 differs from dist for {rel}", {BASE: _serve(served)}, dist=self.dist)

    def test_immutable_deploy_mismatch_fails_fast_but_domain_target_is_retried(self) -> None:
        path = "/api/v1/leaderboard.json"
        with self._wire({BASE: _serve(self.new), DEPLOY: _serve(self.old)}) as wire:
            with self.assertRaisesRegex(RuntimeError, "after 1 attempts: deploy_mismatch"):
                vld.verify_live_deploy(BASE, retries=4, interval=0.0, dist=self.dist, deploy_url=DEPLOY)
            self.assertEqual(wire.hits, Counter({("abc123.deploy.test", rel): 1 for rel in self.new}))
        res = self._run({BASE: lambda p, n: _raw((self.new if n else self.old)[p])}, retries=3, dist=self.dist)
        self.assertEqual((res["attempts"], res["checksums"][path]), (2, vld.dist_checksums(self.dist)[path]))

    def test_transport_failures_are_retried_then_succeed(self) -> None:
        path = "/api/v1/pricing.json"
        faults = {
            "IncompleteRead": _raw(self.new[path], length=len(self.new[path]) + 7),
            "BadStatusLine": http.client.BadStatusLine("junk"), "URLError": urllib.error.URLError("dns"),
            "TimeoutError": TimeoutError("slow"), "ConnectionResetError": ConnectionResetError("rst"),
            "HTTPError": _raw(status="503 Service Unavailable"),
        }
        for name, fault in faults.items():
            with self.subTest(fault=name):
                site: Site = lambda p, n, fault=fault: fault if (p == path and n == 0) else _raw(self.new[p])
                self.assertEqual(self._run({BASE: site}, retries=2, dist=self.dist)["attempts"], 2)
                self._fails(name, {BASE: lambda p, _n, fault=fault: fault if p == path else _raw(self.new[p])}, retries=2)

    def test_truncation_on_a_line_boundary_is_detected_without_dist(self) -> None:
        line = self.new[EVIDENCE]
        site: Site = lambda p, _n: _raw(line, length=2 * len(line)) if p == EVIDENCE else _raw(self.new[p])
        self._fails("IncompleteRead", {BASE: site})

    def test_redirects_stay_on_origin_and_bodies_are_bounded(self) -> None:
        path = "/api/citable.json"
        moved = {**self.new, "/moved.json": self.new[path]}
        for target, needle in ((f"{DEPLOY}/moved.json", "cross-origin redirect refused"), ("/moved.json", "")):
            hop = _raw(status="302 Found", headers=f"Location: {target}\r\n")
            sites: dict[str, Site] = {DEPLOY: _serve(moved),
                                      BASE: lambda p, _n, hop=hop: hop if p == path else _raw(moved[p])}
            with self.subTest(target=target):
                if needle:
                    self._fails(needle, sites)
                else:
                    self.assertEqual(self._run(sites)["public_readback"], "success")
        with mock.patch.object(vld, "MAX_BODY_BYTES", 16):
            self._fails("response exceeds 16 bytes", {BASE: _serve(self.new)})

    # ---------------------------------------------------------------- layer 2: public domain
    def _two(self, domain: Site, *, retries: int = 2) -> dict[str, Any]:
        return self._run({DEPLOY: _serve(self.new), BASE: domain}, retries=retries, dist=self.dist, deploy_url=DEPLOY)

    def _two_fail(self, needle: str, domain: Site, *, retries: int = 2) -> None:
        self._fails(needle, {DEPLOY: _serve(self.new), BASE: domain}, retries=retries, dist=self.dist, deploy_url=DEPLOY)

    def test_domain_converged_immediately_or_after_retry(self) -> None:
        res = self._two(_serve(self.new))
        self.assertEqual((res["domain_status"], res["domain_attempts"], res["target"]), ("converged", 1, DEPLOY))
        res = self._two(lambda p, n: _raw((self.new if n else self.old)[p]))
        self.assertEqual((res["domain_status"], res["domain_attempts"], res["public_readback"]), ("converged", 2, "success"))

    def test_domain_serving_complete_previous_batch_is_pending_not_failed(self) -> None:
        res = self._two(_serve(self.old))
        self.assertEqual((res["domain_status"], res["public_readback"]), ("propagation_pending", "pending"))
        self.assertLess(res["domain_snapshot_timestamp_utc"], res["snapshot_timestamp_utc"])

    def test_domain_mixed_batch_or_outage_fails(self) -> None:
        mixed = {**self.old, "/api/v1/pricing.json": self.new["/api/v1/pricing.json"]}
        self._two_fail("snapshot_timestamp_mismatch", _serve(mixed))
        self._two_fail("HTTP Error 500", lambda _p, _n: _raw(status="500 Internal Server Error"))
        self._two_fail("invalid JSON", _serve({**self.old, "/api/citable.json": b"<html>"}))
        # A healthy first read must not mask an outage that lasts for the rest of the window.
        self._two_fail("HTTP Error 500", lambda p, n: _raw(status="500 Internal Server Error") if n else _raw(self.old[p]),
                       retries=3)

    def test_domain_mixed_read_while_flipping_is_tolerated_only_before_the_final_round(self) -> None:
        flip = "/api/v1/pricing.json"
        res = self._two(lambda p, n: _raw((self.new if n == 0 and p == flip else self.old)[p]))
        self.assertEqual((res["domain_status"], res["domain_attempts"]), ("propagation_pending", 2))
        self._two_fail("snapshot_timestamp_mismatch",
                       lambda p, n: _raw((self.new if n == 1 and p == flip else self.old)[p]))

    def _cli(self, domain: Site, *, retries: int) -> tuple[int, str, str, Counter[tuple[str, str]]]:
        out, err = io.StringIO(), io.StringIO()
        argv = ["--base-url", BASE, "--deploy-url", DEPLOY, "--dist", str(self.dist), "--retries", str(retries), "--interval", "0"]
        with self._wire({DEPLOY: _serve(self.new), BASE: domain}) as wire, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = vld.main(argv)
        return code, out.getvalue(), err.getvalue(), wire.hits

    def test_domain_evidence_must_be_served_and_match_before_converged(self) -> None:
        ts = json.loads(self.new[EVIDENCE])["ts_utc"]
        self.new[EVIDENCE] += (json.dumps({"schema_version": 1, "kind": "heartbeat", "ts_utc": ts}) + "\n").encode()
        self._write_dist(self.new)
        code, out, _err, hits = self._cli(_serve(self.new), retries=1)
        self.assertEqual((code, json.loads(out)["domain_status"]), (0, "converged"))
        self.assertEqual({path for host, path in hits if host == "domain.test"}, set(self.new))
        first_line = self.new[EVIDENCE].splitlines(keepends=True)[0]
        ancient = _sample_routes(_ago(vld.MAX_PENDING_AGE_SECS / 3600 + 1))[EVIDENCE]
        for batch, evidence, needle in (
            (self.new, None, "HTTP Error 404"), (self.new, self.old[EVIDENCE], "content differs"),
            (self.new, first_line, "content differs"), (self.new, b"<html>", "invalid JSON"),
            (self.new, b"{}\n", f"{EVIDENCE} line 1"), (self.new, b"\n", "empty NDJSON"),
            (self.old, None, "HTTP Error 404"), (self.old, self.new[EVIDENCE], "mixed batch"),
            (self.old, ancient, "expired snapshot"),
        ):
            with self.subTest(new=batch is self.new, evidence=evidence):
                routes = {k: v for k, v in {**batch, EVIDENCE: evidence}.items() if v is not None}
                code, out, err, _hits = self._cli(_serve(routes), retries=2)
                self.assertEqual((code, out), (1, ""))
                self.assertIn(needle, err)

    def test_final_round_failure_is_never_masked_by_earlier_pending_rounds(self) -> None:
        down = _raw(status="500 Internal Server Error")
        foreign = {rel: body.replace(b'"A"', b'"Z"') for rel, body in self.new.items()}
        expired = _sample_routes(_ago(vld.MAX_PENDING_AGE_SECS / 3600 + 1))
        finals: dict[str, Site] = {
            "HTTP Error 500": lambda _p, _n: down, "content differs": _serve(foreign), "expired snapshot": _serve(expired),
            "HTTP Error 404": _serve({k: v for k, v in self.old.items() if k != EVIDENCE}),
            "mixed batch": _serve({**self.old, EVIDENCE: self.new[EVIDENCE]}),
        }
        leaderboard = ("domain.test", "/api/v1/leaderboard.json")
        for needle, final in finals.items():
            with self.subTest(final=needle):
                code, out, err, hits = self._cli(lambda p, n, final=final: final(p, n) if n == 5 else _raw(self.old[p]), retries=6)
                self.assertEqual((code, out, hits[leaderboard]), (1, "", 6))
                self.assertIn(needle, err)
        # The reverse order is fine: the final round itself is a complete, unexpired previous batch.
        code, out, _err, _hits = self._cli(
            lambda p, n: down if n < 5 and p == leaderboard[1] else _raw(self.old[p]), retries=6)
        self.assertEqual((code, json.loads(out)["domain_status"], json.loads(out)["domain_attempts"]), (0, "propagation_pending", 6))

    def test_domain_expired_or_same_age_foreign_batch_fails(self) -> None:
        self._two_fail("expired snapshot", _serve(_sample_routes(_ago(vld.MAX_PENDING_AGE_SECS / 3600 + 1))))
        foreign = {rel: body.replace(b'"A"', b'"Z"') for rel, body in self.new.items()}
        self._two_fail("content differs", _serve(foreign))

    def test_cli_exit_codes_and_single_layer_when_urls_match(self) -> None:
        argv = ["--base-url", BASE, "--dist", str(self.dist), "--retries", "1", "--interval", "0"]
        for extra, domain, code, status in ((["--deploy-url", DEPLOY], self.old, 0, "propagation_pending"),
                                            (["--deploy-url", BASE + "/"], self.new, 0, None),
                                            ([], self.old, 1, None)):
            out, err = io.StringIO(), io.StringIO()
            with self.subTest(extra=extra), self._wire({DEPLOY: _serve(self.new), BASE: _serve(domain)}), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(vld.main(argv + extra), code)
            if code:
                self.assertIn("deploy_mismatch", err.getvalue())
            else:
                self.assertEqual(json.loads(out.getvalue()).get("domain_status"), status)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(vld.main(["--base-url", BASE, "--dist", str(self.dist / "missing")]), 1)


class TestVerifyLiveDeployAndParquetBatch(unittest.TestCase):
    def test_verify_live_deploy_all_six_apis_consistent(self) -> None:
        ts = "2026-12-28T12:00:00Z"
        srv = _MockSiteServer(_sample_routes(ts))
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            res = vld.verify_live_deploy(base, expected_ts=ts, retries=2, interval=0.01)
            self.assertEqual(res["public_readback"], "success")
            self.assertEqual(res["snapshot_timestamp_utc"], ts)
            self.assertEqual(res["endpoints_verified"], 6)
            self.assertEqual(res["counts"]["evidence_lines"], 1)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_verify_live_deploy_rejects_mismatched_timestamp(self) -> None:
        routes = _sample_routes("2026-12-28T12:00:00Z")
        routes["/api/v1/pricing.json"] = json.dumps(
            {"snapshot_timestamp_utc": "2026-12-27T00:00:00Z", "providers": [{"provider": "A"}]}
        ).encode()
        srv = _MockSiteServer(routes)
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            with self.assertRaises(RuntimeError) as ctx:
                vld.verify_live_deploy(base, retries=1, interval=0.01)
            self.assertIn("snapshot_timestamp_mismatch", str(ctx.exception))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_verify_live_deploy_retries_until_cdn_converges(self) -> None:
        old_ts, new_ts = "2026-12-28T10:00:00Z", "2026-12-28T12:00:00Z"
        srv = _MockSiteServer(_sample_routes(old_ts))
        srv.alt_routes = _sample_routes(new_ts)
        srv.flip_after = 6  # First full pass serves old_ts; second pass serves new_ts.
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            res = vld.verify_live_deploy(base, expected_ts=new_ts, retries=3, interval=0.01)
            self.assertEqual(res["snapshot_timestamp_utc"], new_ts)
            self.assertGreaterEqual(res["attempts"], 2)
        finally:
            srv.shutdown()
            srv.server_close()
            t.join(timeout=2)

    def test_parquet_exporter_rejects_mismatched_pricing_timestamp_and_missing_date(self) -> None:
        baseline = ROOT / "data" / "baselines" / "2026-12-18-baseline-v1.json"
        cfg = ROOT / "config" / "providers.example.json"
        with tempfile.TemporaryDirectory() as td:
            dist = pathlib.Path(td) / "dist"
            out_pq = pathlib.Path(td) / "pq"
            build_site.build_site(baseline, dist, cfg, generated_at_utc="2026-12-28T00:00:00Z")
            # Consistent batch succeeds and writes input_sha256 into croissant.json.
            summary = epd.export_dataset(dist / "api" / "v1", out_pq, metadata_only=True)
            self.assertEqual(len(summary["input_sha256"]), 4)
            croissant = json.loads((out_pq / "croissant.json").read_text(encoding="utf-8"))
            self.assertEqual(len(croissant.get("sourceChecksums") or {}), 4)

            # Mutating pricing.json snapshot_timestamp_utc MUST fail closed.
            pr_path = dist / "api" / "v1" / "pricing.json"
            pr = json.loads(pr_path.read_text(encoding="utf-8"))
            pr["snapshot_timestamp_utc"] = "2026-12-20T00:00:00Z"
            pr_path.write_text(json.dumps(pr), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                epd.extract_tables(dist / "api" / "v1")
            self.assertIn("snapshot_timestamp_mismatch", str(ctx.exception))

            # Missing timestamp in _partition_date MUST fail closed instead of defaulting to today.
            with self.assertRaises(ValueError):
                epd._partition_date("")


if __name__ == "__main__":
    unittest.main()
