#!/usr/bin/env python3
"""Third-party multi-cloud RPCVitals probe daemon (Python 3 stdlib only).

One daemon per third-party cloud probe region. Every ``--interval-secs``: one heartbeat per tier (cloud / ASN / NTP
drift), real JSON-RPC POST latency samples (``run_http_pool_bench``, shared with the Lambda probes) and a
head-freshness race per configured provider of the selected tier(s); every
``--workload-every`` rounds: Real-Workload samples (Deep Archive read + 1,000-block ``eth_getLogs``) whose targets come
from the ``config/workloads.json`` SSOT (``--workloads``), identical for every provider. Records are redacted before
they touch disk/network, written atomically as ``.jsonl`` (``--sink-dir``) and/or pushed over TLS 1.3 (``--sink-url``).
``--auxiliary-only`` runs beside the region's primary probe: no Public heartbeat, Ethereum latency or head race.
Endpoints come only from ``config/providers*.json`` (paid ones from env vars); tokens are never printed or persisted.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import datetime as dt
import hashlib
import http.client
import json
import os
import pathlib
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.append(str(SCRIPT_DIR))

import freshness_engine  # noqa: E402
import http_pool  # noqa: E402
import probe_lib as lib  # noqa: E402
import sanitizer as _ext_sanitizer  # noqa: E402  - hard dependency (NR-06): missing sanitizer = refuse to start

DAEMON_VERSION = "1.0.0"
REDACTED = "<redacted>"
TIERS = ("public", "paid")
DEFAULT_ENV = "rpcvitals-prod"
GETLOGS_SPAN = 1000
BACKFILL_TARGET_BLOCKS = 1_000_000
DEFAULT_WORKLOADS_PATH = SCRIPT_DIR.parent / "config" / "workloads.json"
# Fallback only (no/invalid workloads SSOT): neutral protocol-level targets (beacon deposit contract, block 1,000,000).
WORKLOAD_ADDRESS = "0x00000000219ab540356cbb839cbe05303d7705fa"
DEEP_ARCHIVE_BLOCK = hex(1_000_000)
MAX_RPC_RESP_BYTES = 8 * 1024 * 1024
BENCH_PACE_SECS = 0.35
BENCH_TRANSPORT = "http_pool"
REGION_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,31}")
TOKEN_ENV_RE = re.compile(r"RPCVITALS_[A-Z0-9_]*TOKEN")
# One flaky connection (truncated body, read timeout, reset) is a failed sample, never a lost round.
_TRANSPORT_ERRORS = (http.client.IncompleteRead, http.client.HTTPException, TimeoutError, OSError, ValueError)
_HEX_RE = re.compile(r"0x[0-9a-fA-F]{1,64}")
RpcResult = tuple[bool, Any, "str | None", float]  # (ok, result, error, rtt_ms)
RpcFn = Callable[[str, str, list[Any]], RpcResult]
RpcVerdict = tuple[bool, Any, "str | None"]  # (ok, result, error)
BenchRpcFn = Callable[[str, str, Any], "tuple[Any, ...]"]  # RpcResult, optionally followed by ``reused``

_SECRET_KEY_RE = re.compile(r"(?i)(api[_-]?key|apikey|token|secret|password|passwd|authorization|auth|bearer|private[_-]?key)")
# Defence in depth behind the shared sanitizer: header-shaped secrets first, then URL/token shapes.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\b((?:proxy-)?authorization[\"']?\s*[:=]\s*[\"']?)[^\"'\r\n,;}]+"), r"\1" + REDACTED),
    (re.compile(r"(?i)\b(x-api-key[\"']?\s*[:=]\s*[\"']?)[^\"'\s,;}]+"), r"\1" + REDACTED),
    (re.compile(r"(?i)\b(api[_-]?key|apikey|access[_-]?token|auth[_-]?token|token|key|dkey|secret|password|passwd"
                r"|sig|signature|x-amz-signature|x-amz-credential)=[^&\s\"'#<>]+"), r"\1=" + REDACTED),
    (re.compile(r"(/v[23]/)[A-Za-z0-9_\-]{6,}"), r"\1" + REDACTED),
    (re.compile(r"(/)[0-9a-fA-F]{32,}(?=[/?#\s\"'<>]|$)"), r"\1" + REDACTED),
    (re.compile(r"(/)[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}(?=[/?#\s\"'<>]|$)"), r"\1" + REDACTED),
    (re.compile(r"\bk_[A-Za-z0-9_\-]{6,}"), "k_" + REDACTED),
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=\-]{6,}"), r"\1" + REDACTED),
    (re.compile(r"\b(ghp_|gh[osu]_|sk-)[A-Za-z0-9_\-]{12,}"), r"\1" + REDACTED),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@\"'<>]+@"), r"\1" + REDACTED + "@"),
    (re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}\b"),
     REDACTED),
]
_SECRET_DETECT_RE = re.compile(
    r"(?i)\b(api[_-]?key|apikey|access[_-]?token)=(?!<redacted>)[^&\s\"'#]+"
    r"|/v[23]/(?!<redacted>)[A-Za-z0-9_\-]{6,}"
    r"|\bk_(?!<redacted>)[A-Za-z0-9_\-]{6,}"
    r"|\bbearer\s+(?!<redacted>)[A-Za-z0-9._~+/=\-]{6,}"
)
# One C-level pre-scan: strict superset of ``_SECRET_PATTERNS``, the shared sanitizer (``/rpc/``, ``x-amz-credential``,
# its marker) and every sensitive key name, so a miss proves both redactors are a no-op for that string.
_FAST_SECRET_HINT_RE = re.compile(
    r"(?i)api|key|token|secret|pass|auth|bearer|cred|sig|/v[23]/|/rpc/|\bk_|\bgh[opsu]_|\bsk-|@|://"
    r"|/[0-9a-f]{32}|/[0-9a-f]{8}-|(?-i:" + re.escape(_ext_sanitizer.REDACTED) + ")"
)


def utc_iso(epoch: float | None = None) -> str:
    moment = dt.datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=dt.timezone.utc)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _redact_str(text: str) -> str:
    if not _FAST_SECRET_HINT_RE.search(text):
        return text
    text = text.replace(_ext_sanitizer.REDACTED, REDACTED)  # one stable marker in evidence/wire format
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _redact_builtin(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for k, v in obj.items():
            key = str(k)
            if _SECRET_KEY_RE.search(key) and isinstance(v, str) and v:
                out[key] = REDACTED
            else:
                out[key] = _redact_builtin(v)
        return out
    if isinstance(obj, (list, tuple)):
        return [_redact_builtin(v) for v in obj]
    if isinstance(obj, str):
        return _redact_str(obj)
    return obj


def _redact_obj(obj: Any) -> Any:
    """Shared NR-06 sanitizer (fail-closed: errors propagate, nothing written), then the built-in redactor."""
    return _redact_builtin(_ext_sanitizer.sanitize_record(obj))


def contains_secret(text: str) -> bool:
    return bool(_SECRET_DETECT_RE.search(text or ""))


def make_record_id(*parts: Any) -> str:
    raw = "|".join("" if p is None else str(p) for p in parts)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def read_ntp_offset_ms(runner: Callable[[list[str]], str] | None = None) -> float | None:
    """Return ``chronyc tracking`` system-clock offset in ms (+fast / -slow), or None when unavailable."""
    if runner is None and shutil.which("chronyc") is None:
        return None
    try:
        if runner is None:
            proc = subprocess.run(["chronyc", "tracking"], capture_output=True, text=True, timeout=5, check=False)
            out = proc.stdout if proc.returncode == 0 else ""
        else:
            out = runner(["chronyc", "tracking"])
        m = re.search(r"System time\s*:\s*([0-9.eE+-]+)\s+seconds\s+(fast|slow)", out or "")
        return round(float(m.group(1)) * (-1000.0 if m.group(2) == "slow" else 1000.0), 3) if m else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def _scrub_error(err: Any, urls: list[str]) -> str | None:
    """Scrub every fragment of the probed URLs (and any URL) before both redactors: no truncated echo leaks."""
    if err is None:
        return None
    text = lib.scrub_endpoint_text(str(err), urls)
    return _redact_str(_ext_sanitizer.sanitize_text(text))[:160]


def _http_endpoint_ok(url: str) -> bool:
    """https only (loopback http for offline tests); anything else is never probed."""
    return lib.endpoint_transport_ok(url) and urllib.parse.urlsplit(url).scheme in ("http", "https")


def _response_verdict(status: int, raw: str) -> RpcVerdict:
    """NR-07 success rule of every probe: exactly HTTP 200 (no other 2xx) carrying a valid JSON-RPC result."""
    if status != 200:
        return False, None, f"http_{status}"
    ok, result, err = lib.parse_and_validate_jsonrpc(raw)
    return ok, result, err


def _rpc_post(url: str, method: str, params: list[Any], timeout: float = 20.0) -> RpcResult:
    """One real JSON-RPC POST with NR-07 validation (``"result": null`` fails). Transport policy: https only (loopback http for
    offline tests), TLS 1.3, no env proxies, 3xx never followed; bounded Keep-Alive pool with 64 KiB streaming reads."""
    t0 = time.monotonic()
    try:
        if not _http_endpoint_ok(url):
            return False, None, "plaintext_endpoint_forbidden", 0.0
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
        status, raw, err_kind, _timed_out, rtt = http_pool.get_default_pool().post_json(
            url, body, timeout=timeout, user_agent=lib.USER_AGENT, max_body_bytes=MAX_RPC_RESP_BYTES,
        )
    except _TRANSPORT_ERRORS as exc:
        return False, None, f"transport:{type(exc).__name__}", (time.monotonic() - t0) * 1000.0
    if err_kind == "response_too_large":
        return False, None, "response_too_large", rtt
    if err_kind is not None or status is None:
        return False, None, f"transport:{err_kind or 'unknown'}", rtt
    return (*_response_verdict(status, raw), rtt)


def _safe_rpc(rpc_fn: RpcFn, url: str, method: str, params: list[Any]) -> RpcResult:
    """``rpc_fn`` that never raises a transport error into the round; a null result is a failure."""
    t0 = time.monotonic()
    try:
        ok, res, err, ms = rpc_fn(url, method, params)
    except _TRANSPORT_ERRORS as exc:
        return False, None, f"transport:{type(exc).__name__}", (time.monotonic() - t0) * 1000.0
    return (False, None, err or "null_result", ms) if ok and res is None else (ok, res, err, ms)


def load_workloads(path: str | pathlib.Path | None = None) -> dict[str, Any]:
    """``config/workloads.json`` SSOT (NR-03); a missing/broken file falls back to the built-in neutral targets."""
    with contextlib.suppress(OSError, ValueError):
        doc = json.loads(pathlib.Path(path or DEFAULT_WORKLOADS_PATH).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    return {}


def workload_plan(workloads: dict[str, Any], chain: str = "eth") -> tuple[dict[str, Any], dict[str, Any]]:
    """(archive probe, fixed 1,000-block getLogs filter) for ``chain``, identical for every provider. The archive probe
    is the oldest block with a non-zero ``expected_result`` (verifiable), else the oldest, else the fallback."""
    probes = [p for p in ((workloads.get("deep_archive_probes") or {}).get(chain) or []) if isinstance(p, dict)
              and isinstance(p.get("params"), list) and _HEX_RE.fullmatch(str(p.get("block_hex"))) and p.get("method")]
    probes.sort(key=lambda p: (not str(p.get("expected_result") or "").lower().lstrip("0x"), int(p["block_hex"], 16)))
    archive = {"method": "eth_getBalance", "params": [WORKLOAD_ADDRESS, DEEP_ARCHIVE_BLOCK], "expected": None,
               "block_int": int(DEEP_ARCHIVE_BLOCK, 16)}
    if probes:
        best = probes[0]
        archive = {"method": str(best["method"]), "expected": best.get("expected_result"),
                   "params": [best["block_hex"] if v == "{block}" else v for v in best["params"]],
                   "block_int": int(best["block_hex"], 16)}
    spec = ((workloads.get("getlogs_backfill") or {}).get("chains") or {}).get(chain) or {}
    if not (_HEX_RE.fullmatch(str(spec.get("end_block_hex"))) and _HEX_RE.fullmatch(str(spec.get("address")))):
        spec = {"end_block_hex": DEEP_ARCHIVE_BLOCK, "address": WORKLOAD_ADDRESS}
    end = int(spec["end_block_hex"], 16)
    topics = {"topics": spec["topics"]} if isinstance(spec.get("topics"), list) else {}
    return archive, {"fromBlock": hex(max(0, end - GETLOGS_SPAN + 1)), "toBlock": hex(end),
                     "address": spec["address"], **topics}


def getlogs_ladder(workloads: dict[str, Any]) -> list[int]:
    """Descending getLogs spans to try (largest first), capped at ``GETLOGS_SPAN``; default [1000, 500, 100, 10]."""
    raw = (workloads.get("getlogs_backfill") or {}).get("span_ladder")
    spans = {s for s in (raw if isinstance(raw, list) else []) if isinstance(s, int) and not isinstance(s, bool) and 0 < s <= GETLOGS_SPAN}
    return sorted(spans, reverse=True) or [1000, 500, 100, 10]


def detect_egress_asn(timeout: float = 3.0) -> int:
    """Egress ASN via ``https://ipinfo.io/org`` (TLS 1.3, stdlib only); any failure / timeout returns 0 silently."""
    req = urllib.request.Request("https://ipinfo.io/org", headers={"User-Agent": f"rpcvitals-probe-daemon/{DAEMON_VERSION}"})
    try:
        with lib.build_safe_opener().open(req, timeout=timeout) as resp:  # TLS 1.3, no proxies, no redirects
            text = resp.read(256).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - ASN is best-effort metadata, never a startup failure
        return 0
    m = re.match(r"\s*AS(\d{1,10})\b", text)
    return int(m.group(1)) if m else 0


class ProbeContext:
    """Static probe identity shared by every record emitted in one daemon process."""

    def __init__(self, cfg: dict[str, Any], args: argparse.Namespace) -> None:
        if not REGION_ID_RE.fullmatch(str(args.region_id)):  # lands in file names and object keys
            raise SystemExit("[fatal] bad --region-id: must match [a-z0-9][a-z0-9-]{1,31}")
        region = next((r for r in cfg.get("probe_regions") or [] if r.get("id") == args.region_id), None)
        if region is None:
            raise SystemExit(f"[fatal] unknown --region-id {args.region_id!r}; must be one of config probe_regions")
        self.cfg = cfg
        self.region_id = str(args.region_id)
        self.city, self.country, self.continent = (str(region.get(k) or "") for k in ("city", "country", "continent"))
        self.cloud_provider = str(args.cloud_provider)
        self.asn = int(args.asn)
        self.env = str(args.env)
        # Published with every record; an auxiliary collector shares its region with the primary Public probe.
        self.collector_role = "auxiliary" if getattr(args, "auxiliary_only", False) else "primary"
        wl = load_workloads(getattr(args, "workloads", None))
        self.archive_probe, self.getlogs_filter = workload_plan(wl)
        self.getlogs_ladder = getlogs_ladder(wl)
        self.getlogs_end_block = int(self.getlogs_filter["toBlock"], 16)  # spec["end_block_hex"] (or fallback)
        raw_exp = (((wl.get("getlogs_backfill") or {}).get("chains") or {}).get("eth") or {}).get("expected_log_counts")
        self.getlogs_expected_counts: dict[int, int] = (
            {int(k): int(v) for k, v in raw_exp.items()} if isinstance(raw_exp, dict) else {}
        )

    def base(self, kind: str, tier: str | None, ts: float) -> dict[str, Any]:
        rec: dict[str, Any] = {
            "schema_version": lib.SCHEMA_VERSION, "kind": kind, "ts_utc": utc_iso(ts), "ts_epoch": round(ts, 3),
            "env": self.env, "region_id": self.region_id, "city": self.city, "country": self.country,
            "continent": self.continent, "cloud_provider": self.cloud_provider, "asn": self.asn,
            "collector_role": self.collector_role,
        }
        if tier is not None:
            rec["tier"] = tier
        return rec


def _bench_http_code(ok: bool, err: str | None) -> str:
    """HTTP code of one benched request; ``000`` = no complete response, a JSON-RPC level failure was still a 200."""
    code = re.fullmatch(r"http_(\d{3})", err or "")
    if code:
        return code.group(1)
    return "000" if not ok and (err or "").startswith(("transport:", "response_too_large")) else "200"


def run_http_pool_bench(url: str, body: str, count: int, rpc_fn: BenchRpcFn | None = None) -> dict[str, Any]:
    """The one ranked latency benchmark (local daemon and Lambda): 1 warmup + ``N = max(2, count)`` paced requests.

    Reliability counts all ``1 + N`` requests, so a failed warmup is an error like any other. ``raw_samples_ms`` holds
    the full-response time of every measured request that succeeded on the warm connection (``reused_count``, so it never
    exceeds ``success_count``): a failed neighbour never discards it, and a measured request that was not served by the
    warm connection only counts in ``reconnected_count``. The connection is private
    to this call, so parallel benches of one host cannot take each other's warm socket. An injected ``rpc_fn`` may
    append ``reused`` to its result (assumed ``True`` when absent)."""
    try:
        req = json.loads(body)
        method, params = str(req["method"]), req.get("params") or []
        refused = None if rpc_fn is not None or _http_endpoint_ok(url) else "plaintext_endpoint_forbidden"
    except (ValueError, KeyError, TypeError, AttributeError):
        refused = "invalid_request_body"
    if refused:  # nothing was sent: no attempt enters the reliability denominator
        return {"ok": False, "polluted": True, "error": refused, "attempted_count": 0, "success_count": 0,
                "raw_samples_ms": [], "transport": BENCH_TRANSPORT}
    payload, pool = body.encode("utf-8"), http_pool.get_default_pool().dedicated()

    def _send() -> tuple[bool, str | None, float, bool]:
        t0 = time.monotonic()
        try:
            if rpc_fn is not None:
                ok, _res, err, rtt, *meta = rpc_fn(url, method, params)
                return bool(ok), err, float(rtt), bool(meta[0]) if meta else True
            status, raw, rtt, reused = pool.post_json_with_meta(url, payload, user_agent=lib.USER_AGENT)
        except _TRANSPORT_ERRORS as exc:
            return False, f"transport:{type(exc).__name__}", (time.monotonic() - t0) * 1000.0, False
        if status is None:
            return False, raw if raw == "response_too_large" else f"transport:{raw}", rtt, reused
        ok, _res, err = _response_verdict(status, raw)
        return ok, err, rtt, reused

    measured = max(2, int(count))
    raw_samples: list[float] = []
    http_codes: dict[str, int] = {}
    errors: dict[str, int] = {}
    success = reused_count = reconnected_count = 0
    warmup_ok = False
    try:
        for i in range(1 + measured):
            if i > 1:
                time.sleep(BENCH_PACE_SECS)
            ok, err, rtt_ms, reused = _send()
            code = _bench_http_code(ok, err)
            http_codes[code] = http_codes.get(code, 0) + 1
            success += ok
            if not ok:
                kind = str(err or "rpc_failed")[:60]
                errors[kind] = errors.get(kind, 0) + 1
            if i == 0:
                warmup_ok = ok
                continue
            reconnected_count += not reused
            if ok and reused:
                reused_count += 1
                raw_samples.append(round(rtt_ms, 1))
    finally:
        pool.close_all()
    attempted = 1 + measured
    return {
        "ok": success == attempted,
        "polluted": success < attempted,
        "error": max(errors.items(), key=lambda kv: (kv[1], kv[0]))[0] if errors else None,
        "error_breakdown": dict(sorted(errors.items())),
        "http_codes": http_codes,
        "attempted_count": attempted,
        "success_count": success,
        "failure_count": attempted - success,
        "success_rate": round(success / attempted, 4),
        "warmup_ok": warmup_ok,
        "reused_count": reused_count,
        "reconnected_count": reconnected_count,
        "raw_samples_ms": raw_samples,
        "transport": BENCH_TRANSPORT,
    }


def _default_bench(url: str, body: str, count: int) -> dict[str, Any]:
    return run_http_pool_bench(url, body, count)


def probe_latency(
    ctx: ProbeContext, tier: str, chain: str, providers: list[tuple[str, str]], methods: list[tuple[str, str]],
    ts: float, samples: int, bench_fn: Callable[[str, str, int], dict[str, Any]], *, pace_per_provider: bool = False,
) -> list[dict[str, Any]]:
    if not providers or not methods:
        return []

    def _one_job(name: str, url: str, m_name: str, m_body: str) -> dict[str, Any]:
        try:
            res = bench_fn(url, m_body, samples)
        except Exception as exc:  # noqa: BLE001 - one provider must never kill the round
            res = {"ok": False, "error": f"bench_exception:{type(exc).__name__}"}
        raw = [float(v) for v in res.get("raw_samples_ms") or []]
        p50, p95, p99 = lib.exact_quantiles(raw)  # this batch only; published quantiles are pooled by the aggregator
        rec = ctx.base("latency", tier, ts)
        rec.update({
            "provider": name, "chain": chain, "method": m_name, "ok": bool(res.get("ok")),
            "p50_ms": p50, "p95_ms": p95, "p99_ms": p99, "samples": len(raw), "raw_samples_ms": raw,
            "attempted_count": int(res.get("attempted_count") or 0), "success_count": int(res.get("success_count") or 0),
            "warmup_ok": bool(res.get("warmup_ok")), "reused_count": int(res.get("reused_count") or 0),
            "transport": res.get("transport"), "http_codes": res.get("http_codes") or {},
            "error": _scrub_error(res.get("error"), [url]),
        })
        rec["record_id"] = make_record_id("latency", rec["ts_utc"], ctx.region_id, tier, name, chain, m_name, ctx.collector_role)
        return rec

    if pace_per_provider:
        def _one_provider(prov: tuple[str, str]) -> list[dict[str, Any]]:
            return [_one_job(prov[0], prov[1], m_name, m_body) for m_name, m_body in methods]
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(12, len(providers))) as pool:
            return [rec for recs in pool.map(_one_provider, providers) for rec in recs]

    jobs = [(name, url, m_name, m_body) for name, url in providers for m_name, m_body in methods]
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(24, len(jobs))) as pool:
        return list(pool.map(lambda j: _one_job(*j), jobs))


def probe_freshness(
    ctx: ProbeContext, tier: str, providers: list[tuple[str, str]], ts: float, duration_secs: float,
    race_fn: Callable[[list[tuple[str, str]], float], dict[str, Any]],
) -> list[dict[str, Any]]:
    if duration_secs <= 0 or len(providers) < 2:
        return []
    try:
        race = race_fn(providers, duration_secs)
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] freshness race failed ({type(exc).__name__})", file=sys.stderr)
        return []
    expected = [name for name, _ in providers]
    out: list[dict[str, Any]] = []
    for blk in race.get("blocks") or []:
        ranks = blk.get("rankings") or []
        if len(ranks) < 2:
            continue
        rec = ctx.base("freshness", tier, ts)
        rec.update({
            "chain": "eth", "block": int(blk.get("block") or 0), "slot_timestamp": blk.get("slot_timestamp"),
            "leader": ranks[0].get("provider"),
            "expected_providers": expected,
            "deltas_ms": {str(r.get("provider")): r.get("delta_ms") for r in ranks},
        })
        rec["record_id"] = make_record_id("freshness", ctx.region_id, tier, "eth", rec["block"])
        out.append(rec)
    return out


def probe_workload(
    ctx: ProbeContext, tier: str, providers: list[tuple[str, str]], ts: float, rpc_fn: RpcFn,
) -> list[dict[str, Any]]:
    """Providers run concurrently; records keep the provider order of the config SSOT."""
    def _one(provider: tuple[str, str]) -> list[dict[str, Any]]:
        name, url = provider
        out: list[dict[str, Any]] = []

        def _emit(workload: str, ok: bool, err: str | None, ms: float, span: int | None,
                  **extra: Any) -> list[dict[str, Any]]:
            rec = ctx.base("workload", tier, ts)
            est = round((ms / 1000.0) * (BACKFILL_TARGET_BLOCKS / span), 1) if (ok and span) else None
            rec.update({
                "provider": name, "chain": "eth", "workload": workload, "ok": ok, "latency_ms": round(ms, 1),
                "block_span": span if ok else None, "est_1m_backfill_secs": est, "error": _scrub_error(err, [url]),
                **extra,
            })
            rec["record_id"] = make_record_id("workload", rec["ts_utc"], ctx.region_id, tier, name, workload, ctx.collector_role)
            out.append(rec)
            return out

        arc = ctx.archive_probe
        ok, res, err, ms = _safe_rpc(rpc_fn, url, arc["method"], arc["params"])
        if ok and arc["expected"] is not None and str(res).lower() != str(arc["expected"]).lower():
            ok, err = False, "archive_result_mismatch"  # wrong historical state is not archive support
        _emit("deep_archive", ok, err, ms, None, oldest_block=arc.get("block_int") if ok else None)
        # Span ladder, largest first: validate result shape + expected log count via workload_probe SSOT.
        import workload_probe as wp  # noqa: E402
        end = ctx.getlogs_end_block
        last_err: str | None = None
        last_ms = 0.0
        for span in ctx.getlogs_ladder:
            flt = {**ctx.getlogs_filter, "fromBlock": hex(max(0, end - span + 1)), "toBlock": hex(end)}
            ok, res, err, ms = _safe_rpc(rpc_fn, url, "eth_getLogs", [flt])
            last_ms = ms
            if ok:
                valid, bad_reason = wp.validate_getlogs_result(res, span, ctx.getlogs_expected_counts)
                if valid:
                    return _emit("getlogs_1000", True, None, ms, span)
                return _emit("getlogs_1000", False, bad_reason, ms, None)
            last_err = "collector_response_too_large" if err == "response_too_large" else err
        return _emit("getlogs_1000", False, last_err, last_ms, None)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, min(12, len(providers)))) as pool:
        return [rec for recs in pool.map(_one, providers) for rec in recs]


def _configured_public_chains(cfg: dict[str, Any]) -> list[str]:
    chains: set[str] = set()
    for p in cfg.get("providers") or []:
        if not isinstance(p, dict):
            continue
        for ch, url in (p.get("public_chains") or {}).items():
            if ch and ch != "eth" and url:
                chains.add(str(ch))
    return sorted(chains) or ["base"]


def run_round(
    ctx: ProbeContext, tiers: list[str], round_idx: int, workload_every: int, *, samples: int = 5,
    freshness_secs: float = 0.0, ts: float | None = None, all_chains: bool = False,
    bench_fn: Callable[[str, str, int], dict[str, Any]] | None = None,
    race_fn: Callable[[list[tuple[str, str]], float], dict[str, Any]] | None = None,
    rpc_fn: RpcFn | None = None, ntp_fn: Callable[[], float | None] | None = None,
) -> list[dict[str, Any]]:
    """One round of every probe family per tier, led by one heartbeat per tier. An auxiliary collector never speaks for
    its region on the Public tier: it emits neither the heartbeat nor any ranked Ethereum latency / head-race record."""
    ts = time.time() if ts is None else ts
    bench_fn = bench_fn or _default_bench
    race_fn = race_fn or (lambda provs, secs: freshness_engine.run_async_freshness_race(provs, duration_secs=secs))
    rpc_fn = rpc_fn or _rpc_post
    try:
        ntp = (ntp_fn or read_ntp_offset_ms)()
    except Exception:  # noqa: BLE001 - a broken clock probe must never drop the heartbeat
        ntp = None
    primary = {tier: not (tier == "public" and ctx.collector_role == "auxiliary") for tier in tiers}
    heartbeats: dict[str, dict[str, Any]] = {}
    for tier in tiers:
        if primary[tier]:
            hb = heartbeats[tier] = ctx.base("heartbeat", tier, ts)
            hb.update({"ntp_offset_ms": ntp, "daemon_version": DAEMON_VERSION, "round": round_idx})
            hb["record_id"] = make_record_id("heartbeat", hb["ts_utc"], ctx.region_id, tier)
    records: list[dict[str, Any]] = list(heartbeats.values())

    def _probe_error(tier: str, exc: Exception) -> None:
        tag = f"{tier}:{type(exc).__name__}"
        if tier in heartbeats:
            heartbeats[tier].setdefault("probe_errors", []).append(tag)
        else:
            print(f"[warn] auxiliary probe failed ({tag})", file=sys.stderr)

    methods = lib.get_post_methods(ctx.cfg)
    sol_methods = [("getSlot", '{"jsonrpc":"2.0","id":1,"method":"getSlot","params":[]}')]
    if all_chains:
        extra_chains = _configured_public_chains(ctx.cfg)
        # In --all-chains mode, pace stages sequentially per tier (different providers stay parallel)
        # so no single public provider IP is hit with a 11-chain + freshness burst.
        for tier in tiers:
            eth = lib.get_providers_for_chain(ctx.cfg, "eth", tier)
            stages: list[Callable[[], list[dict[str, Any]]]] = []
            if primary[tier]:
                stages.append(lambda _t=tier, _e=eth: probe_latency(
                    ctx, _t, "eth", _e, methods, ts, samples, bench_fn, pace_per_provider=True))
            if tier == "public":
                for ch in extra_chains:
                    ch_provs = lib.get_providers_for_chain(ctx.cfg, ch, tier)
                    if ch_provs:
                        ch_methods = sol_methods if ch == "solana" else methods[:1]
                        stages.append(lambda _t=tier, _c=ch, _p=ch_provs, _m=ch_methods: probe_latency(
                            ctx, _t, _c, _p, _m, ts, samples, bench_fn, pace_per_provider=True))
            if primary[tier]:
                fresh_eth = lib.get_providers_for_chain(ctx.cfg, "eth", tier, exclude_demo=True)
                stages.append(lambda _t=tier, _e=fresh_eth: probe_freshness(ctx, _t, _e, ts, freshness_secs, race_fn))
            if workload_every > 0 and round_idx % workload_every == 0:
                stages.append(lambda _t=tier, _e=eth: probe_workload(ctx, _t, _e, ts, rpc_fn))
            for stage in stages:
                try:
                    records += stage()
                except Exception as exc:  # noqa: BLE001 - one failed probe family never drops the round
                    _probe_error(tier, exc)
    else:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:  # per tier concurrently, fixed record order
            for tier in tiers:
                eth = lib.get_providers_for_chain(ctx.cfg, "eth", tier)
                futs = [pool.submit(probe_latency, ctx, tier, "eth", eth, methods, ts, samples, bench_fn)] if primary[tier] else []
                if tier == "public":
                    base = lib.get_providers_for_chain(ctx.cfg, "base", tier)
                    futs.append(pool.submit(probe_latency, ctx, tier, "base", base, methods[:1], ts, samples, bench_fn))
                if primary[tier]:
                    fresh_eth = lib.get_providers_for_chain(ctx.cfg, "eth", tier, exclude_demo=True)
                    futs.append(pool.submit(probe_freshness, ctx, tier, fresh_eth, ts, freshness_secs, race_fn))
                if workload_every > 0 and round_idx % workload_every == 0:
                    futs.append(pool.submit(probe_workload, ctx, tier, eth, ts, rpc_fn))
                for fut in futs:
                    try:
                        records += fut.result()
                    except Exception as exc:  # noqa: BLE001 - one failed probe family never drops the round
                        _probe_error(tier, exc)
    return [_redact_obj(r) for r in records]


def write_jsonl_atomic(path: pathlib.Path, records: list[dict[str, Any]]) -> pathlib.Path:
    """Write redacted JSON lines to a temp file in the same dir, fsync, then ``os.replace`` atomically."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(_redact_obj(r), ensure_ascii=False, sort_keys=True) + "\n" for r in records)
    fd, tmp = tempfile.mkstemp(prefix=f".rpcvitals-{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    with contextlib.suppress(OSError):  # persist the rename itself across power loss
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    return path


def build_tls13_context() -> ssl.SSLContext:
    return lib.tls13_context()


def token_env_allowed(token_env: str | None) -> bool:
    """Only ``RPCVITALS_*TOKEN`` variables may be sent as the push credential (never e.g. R2 / CF secrets)."""
    return bool(token_env) and bool(TOKEN_ENV_RE.fullmatch(str(token_env)))


def push_records(sink_url: str, records: list[dict[str, Any]], token_env: str, timeout: float = 15.0) -> tuple[bool, str]:
    """POST NDJSON over TLS 1.3 HTTPS; returns (ok, short_status). The env-only token is an *unredirected* header
    (no env proxies, 3xx never followed), so it can only ever reach the configured https host; never logged."""
    try:
        parsed = urllib.parse.urlsplit(sink_url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return False, "sink_url_must_be_https"
    except ValueError:
        return False, "sink_url_must_be_https"
    if not token_env_allowed(token_env):
        return False, "token_env_not_allowed"
    body = "".join(json.dumps(_redact_obj(r), ensure_ascii=False, sort_keys=True) + "\n" for r in records).encode("utf-8")
    headers = {"Content-Type": "application/x-ndjson", "User-Agent": f"rpcvitals-probe-daemon/{DAEMON_VERSION}"}
    req = urllib.request.Request(sink_url, data=body, method="POST", headers=headers)
    token = os.environ.get(token_env, "")
    if token:
        req.add_unredirected_header("Authorization", "Bearer " + token)
    try:
        with lib.build_safe_opener().open(req, timeout=timeout) as resp:
            code = int(resp.status)
    except urllib.error.HTTPError as exc:
        exc.close()
        return False, f"http_{exc.code}"
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return False, f"transport:{type(exc).__name__}"
    return 200 <= code < 300, f"http_{code}"


def sink_file_name(region_id: str, ts: float, round_idx: int) -> str:
    stamp = dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{region_id}-{stamp}-r{round_idx:06d}.jsonl"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="RPCVitals third-party multi-cloud probe daemon (stdlib only).")
    p.add_argument("--region-id", required=True, help="probe_regions[].id from the provider config SSOT")
    p.add_argument("--config", default=str(lib.DEFAULT_CONFIG_PATH))
    p.add_argument("--workloads", default=str(DEFAULT_WORKLOADS_PATH), help="Real-Workload SSOT (archive/getLogs)")
    p.add_argument("--tier", choices=["public", "paid", "both"], default="public")
    p.add_argument("--interval-secs", type=float, default=60.0)
    p.add_argument("--workload-every", type=int, default=15, help="Run Real-Workload every N rounds (0 = never)")
    p.add_argument("--samples", type=int, default=5, help="Warm POST samples per provider/method per round")
    p.add_argument("--freshness-secs", type=float, default=12.0, help="Head-freshness race duration per tier (0 = off)")
    p.add_argument("--sink-dir", default=None)
    p.add_argument("--sink-url", default=None, help="HTTPS (TLS 1.3) aggregator ingest endpoint")
    p.add_argument("--token-env", default="RPCVITALS_PROBE_TOKEN", help="Env var holding the push auth token")
    p.add_argument("--cloud-provider", default="third-party-vps")
    p.add_argument("--asn", type=int, default=0)
    p.add_argument("--no-detect-asn", action="store_true", help="Do not auto-detect egress ASN; emit asn=0 (published as null)")
    p.add_argument("--env", default=DEFAULT_ENV)
    p.add_argument("--all-chains", action="store_true", help="Also probe all extra chains in public_chains")
    p.add_argument("--auxiliary-only", action="store_true",
                   help="Run beside the region's primary probe: extra chains, Real-Workload and Paid only; never writes a "
                        "Public heartbeat, Public Ethereum latency or a Public head race")
    p.add_argument("--once", action="store_true", help="Run a single round and exit")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not token_env_allowed(args.token_env):
        print("[fatal] --token-env must name an RPCVITALS_*TOKEN variable", file=sys.stderr)
        return 2
    if not args.sink_dir and not args.sink_url:
        print("[fatal] at least one of --sink-dir / --sink-url is required", file=sys.stderr)
        return 2
    if args.asn == 0 and not args.no_detect_asn:
        args.asn = detect_egress_asn()  # best effort; stays 0 (published as null) when undetectable
    ctx = ProbeContext(lib.load_provider_config(args.config), args)
    tiers = list(TIERS) if args.tier == "both" else [args.tier]
    round_idx = exit_code = 0
    while True:
        started, ts, ok = time.monotonic(), time.time(), True
        records = run_round(ctx, tiers, round_idx, args.workload_every, samples=args.samples,
                            freshness_secs=args.freshness_secs, ts=ts, all_chains=args.all_chains)
        if args.sink_dir:
            out = write_jsonl_atomic(pathlib.Path(args.sink_dir) / sink_file_name(ctx.region_id, ts, round_idx), records)
            print(f"[ok] round={round_idx} region={ctx.region_id} records={len(records)} file={out.name}")
        if args.sink_url:
            pushed, status = push_records(args.sink_url, records, args.token_env)
            ok = ok and pushed
            print(f"[{'ok' if pushed else 'warn'}] round={round_idx} push={status} records={len(records)}")
        if args.once:
            exit_code = 0 if ok else 1
            break
        round_idx += 1
        time.sleep(max(1.0, args.interval_secs - (time.monotonic() - started)))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
