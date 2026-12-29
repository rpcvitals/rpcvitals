"""RPCVitals core library for deterministic global RPC latency, competitor, and freshness benchmarks.

Zero third-party dependencies (Python 3 stdlib + system curl).
Strictly read-only probes; never logs or persists authentication tokens.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import math
import os
import pathlib
import re
import shlex
import ssl
import statistics
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

SCHEMA_VERSION = 1
GLOBALPING_API = "https://api.globalping.io/v1"
USER_AGENT = "rpcvitals-probe/1.0"
MAX_API_RESP_BYTES = 8 * 1024 * 1024
# Per-response cap for curl benches: large but legitimate JSON (full blocks, logs) is parsed whole, never truncated.
MAX_BODY_BYTES = 4 * 1024 * 1024
# A tail quantile is published only from this many pooled request samples on; below the gate it is ``None``.
MIN_P95_SAMPLES = 20
MIN_P99_SAMPLES = 100

CONTINENT_ORDER = {"EU": 0, "NA": 1, "AS": 2, "OC": 3, "SA": 4, "AF": 5}

DEFAULT_LOCATIONS_24: list[dict[str, str]] = [
    {"city": "Frankfurt", "country": "DE"},
    {"city": "Munich", "country": "DE"},
    {"city": "Amsterdam", "country": "NL"},
    {"city": "London", "country": "GB"},
    {"city": "Paris", "country": "FR"},
    {"city": "Helsinki", "country": "FI"},
    {"city": "New York", "country": "US"},
    {"city": "Ashburn", "country": "US"},
    {"city": "Chicago", "country": "US"},
    {"city": "Dallas", "country": "US"},
    {"city": "Los Angeles", "country": "US"},
    {"city": "San Jose", "country": "US"},
    {"city": "Toronto", "country": "CA"},
    {"city": "Singapore", "country": "SG"},
    {"city": "Tokyo", "country": "JP"},
    {"city": "Seoul", "country": "KR"},
    {"city": "Hong Kong", "country": "HK"},
    {"city": "Taipei", "country": "TW"},
    {"city": "Mumbai", "country": "IN"},
    {"city": "Sydney", "country": "AU"},
    {"city": "Sao Paulo", "country": "BR"},
    {"city": "Dubai", "country": "AE"},
    {"city": "Istanbul", "country": "TR"},
    {"city": "Johannesburg", "country": "ZA"},
]

HUB_LOCATIONS_9: list[dict[str, str]] = [
    {"city": "Frankfurt", "country": "DE"},
    {"city": "London", "country": "GB"},
    {"city": "New York", "country": "US"},
    {"city": "Ashburn", "country": "US"},
    {"city": "San Jose", "country": "US"},
    {"city": "Singapore", "country": "SG"},
    {"city": "Tokyo", "country": "JP"},
    {"city": "Sydney", "country": "AU"},
    {"city": "Sao Paulo", "country": "BR"},
]

COMPETITOR_HUBS_7: list[dict[str, str]] = [
    {"city": "Frankfurt", "country": "DE"},
    {"city": "Ashburn", "country": "US"},
    {"city": "San Jose", "country": "US"},
    {"city": "Singapore", "country": "SG"},
    {"city": "Tokyo", "country": "JP"},
    {"city": "Sydney", "country": "AU"},
    {"city": "Sao Paulo", "country": "BR"},
]

EXPECTED_POPS: dict[str, set[str]] = {
    "Frankfurt": {"FRA"},
    "Munich": {"MUC", "FRA"},
    "Amsterdam": {"AMS"},
    "London": {"LHR"},
    "Paris": {"CDG"},
    "Helsinki": {"HEL"},
    "New York": {"EWR", "JFK", "LGA"},
    "Ashburn": {"IAD"},
    "Chicago": {"ORD"},
    "Dallas": {"DFW"},
    "Los Angeles": {"LAX"},
    "San Jose": {"SJC", "SFO"},
    "Toronto": {"YYZ"},
    "Singapore": {"SIN"},
    "Tokyo": {"NRT", "HND"},
    "Seoul": {"ICN"},
    "Hong Kong": {"HKG"},
    "Taipei": {"TPE", "KHH"},
    "Mumbai": {"BOM"},
    "Sydney": {"SYD"},
    "Sao Paulo": {"GRU"},
    "Dubai": {"DXB"},
    "Istanbul": {"IST"},
    "Johannesburg": {"JNB"},
}

DEFAULT_CONFIG_PATH = pathlib.Path(__file__).resolve().parent.parent / "config" / "providers.example.json"

DEFAULT_POST_METHODS: list[tuple[str, str]] = [
    ("eth_blockNumber", '{"jsonrpc":"2.0","id":1,"method":"eth_blockNumber","params":[]}'),
    (
        "latestBlock",
        '{"jsonrpc":"2.0","id":1,"method":"eth_getBlockByNumber","params":["latest",false]}',
    ),
    (
        "eth_getBalance",
        '{"jsonrpc":"2.0","id":1,"method":"eth_getBalance","params":["0x00000000219ab540356cbb839cbe05303d7705fa","latest"]}',
    ),
    (
        "eth_call",
        '{"jsonrpc":"2.0","id":1,"method":"eth_call","params":[{"to":"0xdac17f958d2ee523a2206206994597c13d831ec7","data":"0x18160ddd"},"latest"]}',
    ),
]


_JSONRPC_CODE_RE = re.compile(r"-?[0-9]{1,6}")
SAFE_KIND_RE = re.compile(r"[^a-z0-9_:\-]")


def safe_kind(value: Any, limit: int = 48) -> str:
    """Collapse server-controlled text into a short ``[a-z0-9_:-]`` error kind (no log/data injection)."""
    return SAFE_KIND_RE.sub("", str(value).lower())[:limit] or "unknown"


def tls13_context() -> ssl.SSLContext:
    """TLS security baseline: verified chain + hostname check (defaults kept), TLS 1.3 floor."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Never follow 3xx: a redirect could downgrade to plaintext or carry credentials to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, D102
        return None


def build_safe_opener() -> urllib.request.OpenerDirector:
    """urllib opener with TLS 1.3 floor, no environment proxies and no redirect following."""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({}), NoRedirectHandler(), urllib.request.HTTPSHandler(context=tls13_context()),
    )


def is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def endpoint_transport_ok(url: str) -> bool:
    """Transport policy: only https/wss on the wire; plaintext http/ws is allowed for loopback test servers only."""
    try:
        p = urllib.parse.urlsplit(url)
        host = p.hostname
    except ValueError:
        return False
    scheme = p.scheme.lower()
    if not host:
        return False
    return scheme in ("https", "wss") or (scheme in ("http", "ws") and is_loopback_host(host))


def scrub_endpoint_text(text: str, urls: list[str]) -> str:
    """Replace every recognisable fragment of ``urls`` (full URL, netloc, host, key-bearing path/query) and
    any other URL in ``text`` with ``<endpoint>``; callers still run the shared sanitizer afterwards."""
    frags: set[str] = set()
    for url in urls:
        if not url:
            continue
        frags.add(url)
        try:
            p = urllib.parse.urlsplit(url)
        except ValueError:
            continue
        for frag in (p.netloc, p.hostname or "", p.path if len(p.path.strip("/")) >= 6 else "", p.query):
            if frag and len(frag) >= 4:
                frags.add(frag)
    for frag in sorted(frags, key=len, reverse=True):
        text = text.replace(frag, "<endpoint>")
    return re.sub(r"(?i)\b[a-z][a-z0-9+.-]*://[^\s\"'<>]+", "<endpoint>", text)


def load_provider_config(config_path: str | pathlib.Path | None = None) -> dict[str, Any]:
    path = pathlib.Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    return json.loads(path.read_text(encoding="utf-8"))


def get_probe_locations(cfg: dict[str, Any]) -> list[dict[str, str]]:
    regions = cfg.get("probe_regions") or []
    return [{"city": r["city"], "country": r["country"]} for r in regions if r.get("city") and r.get("country")]


def get_post_methods(cfg: dict[str, Any]) -> list[tuple[str, str]]:
    methods = cfg.get("default_post_methods") or []
    parsed = [(str(m["name"]), str(m["body"])) for m in methods if m.get("name") and m.get("body")]
    return parsed or list(DEFAULT_POST_METHODS)


def get_providers_for_chain(
    cfg: dict[str, Any], chain: str = "eth", tier: str = "public", *, exclude_demo: bool = False
) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for p in cfg.get("providers") or []:
        name = str(p.get("name") or "")
        if not name:
            continue
        if tier == "public" and exclude_demo and str(p.get("endpoint_kind") or "product").lower() != "product":
            continue
        if tier == "paid":
            env_name = p.get("paid_env_var")
            url = os.environ.get(str(env_name)) if env_name else None
        else:
            key = "public_eth_url" if chain == "eth" else f"public_{chain}_url"
            url = p.get(key) or (p.get("public_chains") or {}).get(chain)
        if url:
            out.append((name, str(url)))
    return out


def _reject_json_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def parse_and_validate_jsonrpc(raw_body: str) -> tuple[bool, Any, str | None]:
    """Single-pass JSON-RPC 2.0 parse & semantic validation (rejects NaN/Inf, error objects, null result)."""
    text = (raw_body or "").strip()
    if not text:
        return False, None, "empty_body"
    try:
        obj = json.loads(text, parse_constant=_reject_json_constant)
    except Exception:
        return False, None, "invalid_json"
    if not isinstance(obj, dict):
        return False, None, "non_object_json"
    if "error" in obj and obj["error"] is not None:
        err = obj["error"]
        code = str(err.get("code")) if isinstance(err, dict) and not isinstance(err.get("code"), bool) else ""
        # The code is server-controlled: only a short integer survives into error kinds (no injection).
        return False, None, f"jsonrpc_error:{code if _JSONRPC_CODE_RE.fullmatch(code) else 'unknown'}"
    if "result" not in obj:
        return False, None, "missing_result"
    if obj["result"] is None:  # `"result": null` (unknown block, pruned state) is never a success
        return False, None, "null_result"
    return True, obj["result"], None


def validate_jsonrpc_payload(raw_body: str) -> tuple[bool, str | None]:
    """Validate that an HTTP 200 JSON-RPC response actually succeeded (non-null result, no error)."""
    ok, _res, err = parse_and_validate_jsonrpc(raw_body)
    return ok, err


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    idx = max(0, min(len(s) - 1, math.ceil((pct / 100.0) * len(s)) - 1))
    return float(s[idx])


def summarize_samples(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "min": None, "p50": None, "p95": None, "max": None}
    s = sorted(float(v) for v in values)
    return {
        "count": len(s),
        "min": round(s[0], 1),
        "p50": round(float(statistics.median(s)), 1),
        "p95": round(float(percentile(s, 95.0) or s[-1]), 1),
        "max": round(s[-1], 1),
    }


def median_sorted(ordered: list[float]) -> float | None:
    """Median of an ascending list (``None`` when empty); ``a + (b - a) / 2`` cannot overflow like ``(a + b) / 2``."""
    if not ordered:
        return None
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else ordered[mid - 1] + (ordered[mid] - ordered[mid - 1]) / 2.0


def exact_quantiles(samples: list[float]) -> tuple[float | None, float | None, float | None]:
    """Exact ``(p50, p95, p99)`` of individual request samples: the median plus nearest-rank tails in integer
    arithmetic, gated at ``MIN_P95_SAMPLES`` / ``MIN_P99_SAMPLES``. Never feed it per-batch quantiles."""
    s, n = sorted(samples), len(samples)

    def _tail(pct: int, min_n: int) -> float | None:
        return round(float(s[(pct * n + 99) // 100 - 1]), 1) if n >= min_n else None

    mid = median_sorted(s)
    return None if mid is None else round(float(mid), 1), _tail(95, MIN_P95_SAMPLES), _tail(99, MIN_P99_SAMPLES)


def detect_anycast_detour(city: str, pop: str | None) -> bool:
    if not pop or pop == "-":
        return False
    expected = EXPECTED_POPS.get(city)
    if not expected:
        return False
    return pop.upper() not in expected


def detect_origin_pool_suspect(
    api_fb_ms: float | None, console_fb_ms: float | None, ratio: float = 2.2
) -> bool:
    if api_fb_ms is None or console_fb_ms is None or api_fb_ms <= 0:
        return False
    return (console_fb_ms / api_fb_ms) >= ratio


def _gp_request(url: str, method: str, token: str | None = None, data: bytes | None = None) -> urllib.request.Request:
    req = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    tok = token if token is not None else os.environ.get("GLOBALPING_TOKEN")
    if tok:  # unredirected: never copied onto a 3xx target
        req.add_unredirected_header("Authorization", f"Bearer {tok}")
    return req


def globalping_limits(token: str | None = None, timeout: int = 12) -> dict[str, Any]:
    req = _gp_request(f"{GLOBALPING_API}/limits", "GET", token)
    with build_safe_opener().open(req, timeout=timeout) as resp:
        return json.loads(resp.read(MAX_API_RESP_BYTES).decode())


def globalping_create(
    payload: dict[str, Any], token: str | None = None, timeout: int = 20
) -> tuple[int, dict[str, Any]]:
    req = _gp_request(f"{GLOBALPING_API}/measurements", "POST", token, json.dumps(payload).encode())
    try:
        with build_safe_opener().open(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read(MAX_API_RESP_BYTES).decode())
    except urllib.error.HTTPError as err:
        raw = err.read(4096).decode(errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw[:300]}
        return err.code, body


def globalping_wait(
    mid: str, timeout: int = 45, poll_interval: float = 1.5, token: str | None = None
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(poll_interval)
        req = _gp_request(f"{GLOBALPING_API}/measurements/{urllib.parse.quote(str(mid), safe='')}", "GET", token)
        with build_safe_opener().open(req, timeout=20) as resp:
            data = json.loads(resp.read(MAX_API_RESP_BYTES).decode())
        if data.get("status") != "in-progress":
            return data
    return {"status": "timeout", "results": []}


def aggregate_probe_results(results: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    cities: dict[str, dict[str, Any]] = {}
    for key, data in results.items():
        for item in data.get("results", []):
            probe = item.get("probe") or {}
            res = item.get("result") or {}
            ck = f"{probe.get('continent', '')}|{probe.get('country', '')}|{probe.get('city', '')}"
            row = cities.setdefault(
                ck,
                {
                    "continent": probe.get("continent", "-"),
                    "country": probe.get("country", "-"),
                    "city": probe.get("city", "-"),
                    "asn": probe.get("asn"),
                    "network": probe.get("network", "-"),
                    "cf_pop": None,
                    "ping_min_ms": None,
                    "ping_avg_ms": None,
                    "tcp_samples": [],
                    "tls_samples": [],
                    "opt_fb_samples": [],
                    "status_fb_ms": None,
                    "status_dl_ms": None,
                    "chains_fb_ms": None,
                    "chains_dl_ms": None,
                    "console_fb_ms": None,
                },
            )
            if key == "ping":
                st = res.get("stats") or {}
                row["ping_min_ms"] = st.get("min")
                row["ping_avg_ms"] = st.get("avg")
            elif key.startswith("opt"):
                t = res.get("timings") or {}
                if res.get("statusCode") in (200, 204) and t.get("firstByte") is not None:
                    row["opt_fb_samples"].append(float(t["firstByte"]))
                    if t.get("tcp") is not None:
                        row["tcp_samples"].append(float(t["tcp"]))
                    if t.get("tls") is not None:
                        row["tls_samples"].append(float(t["tls"]))
                    ray = (res.get("headers") or {}).get("cf-ray", "")
                    if "-" in ray:
                        row["cf_pop"] = ray.split("-")[-1]
            elif key == "status":
                t = res.get("timings") or {}
                if res.get("statusCode") == 200:
                    row["status_fb_ms"] = t.get("firstByte")
                    row["status_dl_ms"] = t.get("download")
            elif key == "chains":
                t = res.get("timings") or {}
                if res.get("statusCode") == 200:
                    row["chains_fb_ms"] = t.get("firstByte")
                    row["chains_dl_ms"] = t.get("download")
            elif key == "console":
                t = res.get("timings") or {}
                if res.get("statusCode") == 200:
                    row["console_fb_ms"] = t.get("firstByte")

    out: list[dict[str, Any]] = []
    for row in cities.values():
        fb_stats = summarize_samples(row.pop("opt_fb_samples"))
        tcp_stats = summarize_samples(row.pop("tcp_samples"))
        tls_stats = summarize_samples(row.pop("tls_samples"))
        row["opt_fb_stats"] = fb_stats
        row["opt_fb_p50_ms"] = fb_stats["p50"]
        row["tcp_p50_ms"] = tcp_stats["p50"]
        row["tls_p50_ms"] = tls_stats["p50"]
        flags: list[str] = []
        if detect_anycast_detour(row["city"], row["cf_pop"]):
            flags.append(f"ANYCAST_DETOUR({row['cf_pop']})")
        if detect_origin_pool_suspect(row["opt_fb_p50_ms"], row["console_fb_ms"]):
            flags.append("ORIGIN_POOL_SUSPECT")
        row["flags"] = flags
        out.append(row)

    out.sort(
        key=lambda x: (
            CONTINENT_ORDER.get(x["continent"], 9),
            x["opt_fb_p50_ms"] if x["opt_fb_p50_ms"] is not None else 99999.0,
            x["city"],
        )
    )
    return out


def _curl_cfg_quote(value: str) -> str:
    """Quote one value for a curl ``-K`` config line (backslash, quote and control chars escaped)."""
    esc = value.replace("\\", "\\\\").replace('"', '\\"')
    esc = esc.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
    return f'"{esc}"'


def _scrub_curl_stderr(stderr: str, url: str) -> str:
    """Endpoint fragments -> ``<endpoint>`` then the shared NR-06 sanitizer (fail-closed import)."""
    try:
        from . import sanitizer  # type: ignore[attr-defined]
    except ImportError:  # flat sys.path layout (tests, CLI, daemon)
        import sanitizer  # type: ignore[no-redef]
    return sanitizer.sanitize_error_text(scrub_endpoint_text(stderr, [url]), [url])[:160]


def _parse_bench_output(out: bytes, marker: bytes) -> list[tuple[list[str], bytes]]:
    """Split curl stdout (``body`` + ``\n<marker> <metrics>\n`` per transfer) into ``(metrics, body)`` pairs.
    ``marker`` is a per-run random nonce, so a response body can never forge a metrics line."""
    chunks = out.split(b"\n" + marker + b" ")
    pairs: list[tuple[list[str], bytes]] = []
    body = chunks[0]
    for chunk in chunks[1:]:
        line, _, rest = chunk.partition(b"\n")
        pairs.append((line.decode("ascii", "replace").split(), body))
        body = rest
    return pairs


def _bench_sample_error(method: str, code: str, body: bytes) -> str | None:
    """Per-request NR-07 verdict: ``None`` = semantic success, else a short error kind."""
    if method == "OPTIONS":
        return None if code == "204" else f"http_{safe_kind(code, 8)}"
    if code != "200":
        return f"http_{safe_kind(code, 8)}"
    if len(body) > MAX_BODY_BYTES:
        return "response_too_large"
    return validate_jsonrpc_payload(body.decode("utf-8", errors="replace"))[1]


def run_curl_h2_bench(
    url: str,
    method: str,
    body: str | None,
    count: int = 6,
    rate: str = "2/s",
    ssh_host: str | None = None,
    timeout: int = 12,
) -> dict[str, Any]:
    """Paced curl benchmark of the manual CLI only; ranked latency comes from ``probe_daemon.run_http_pool_bench``.
    The endpoint (which may embed a paid key) travels via a ``-K -`` config on stdin, never argv;
    ``--proto =https --tlsv1.3``, no ``~/.curlrc`` (``-q``), no proxies, no redirects.

    Every request (local or over SSH) is validated on its own: HTTP status, complete (bounded) JSON body with a
    non-null ``result`` and no ``error`` (NR-07). Only semantically successful warm requests feed ``warm_ttfb``;
    failures still count in ``total_count`` / ``success_rate``."""
    if not endpoint_transport_ok(url) or urllib.parse.urlsplit(url).scheme.lower() not in ("http", "https"):
        return {"ok": False, "error": "plaintext_endpoint_forbidden", "polluted": True}
    if ssh_host is not None and (not ssh_host or ssh_host.startswith("-")):
        return {"ok": False, "error": "invalid_ssh_host", "polluted": True}
    loopback_http = urllib.parse.urlsplit(url).scheme.lower() == "http"
    marker = os.urandom(16).hex().encode("ascii")
    curl_args = [
        "curl", "-q", "-sS", "--noproxy", "*", "--proto", "=http" if loopback_http else "=https", "--tlsv1.3",
        "--max-time", str(timeout), "--max-filesize", str(MAX_BODY_BYTES), "--rate", rate,
        "-w", "\n" + marker.decode() + " %{http_code} %{time_connect} %{time_appconnect} %{time_starttransfer}"
        " %{time_total} %{size_download}\n",
    ]
    if method == "OPTIONS":
        curl_args += ["-X", "OPTIONS"]
    else:
        curl_args += ["-H", "Content-Type: application/json", "-d", body or ""]
    curl_args += ["-K", "-"]
    total_reqs = max(2, count)
    # Bodies go to stdout (local and SSH alike) so every single response is validated, not just a sample.
    curl_cfg = "".join(f"url = {_curl_cfg_quote(url)}\n" for _ in range(total_reqs))

    if ssh_host:
        remote_cmd = " ".join(shlex.quote(a) for a in curl_args)
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
               "--", ssh_host, remote_cmd]
    else:
        cmd = curl_args
    try:
        proc = subprocess.run(cmd, input=curl_cfg.encode("utf-8"), capture_output=True, check=False,
                              timeout=timeout * total_reqs + 30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": f"curl_{type(exc).__name__}", "polluted": True}
    pairs = [(m, b) for m, b in _parse_bench_output(proc.stdout or b"", marker) if len(m) >= 6]
    if not pairs:
        stderr = (proc.stderr or b"curl failed").decode("utf-8", errors="replace").strip()
        return {"ok": False, "error": _scrub_curl_stderr(stderr, url), "polluted": True}

    codes: dict[str, int] = {}
    errors: dict[str, int] = {}
    warm_ttfb: list[float] = []
    sizes: list[int] = []
    cold_tls = cold_tot = None
    success = 0
    for idx, (parts, resp_body) in enumerate(pairs[:total_reqs]):
        code = safe_kind(parts[0], 8)
        codes[code] = codes.get(code, 0) + 1
        try:
            tls_ms, ttfb_ms, tot_ms = (float(v) * 1000.0 for v in parts[2:5])
            sizes.append(int(parts[5]))
        except ValueError:
            errors["bad_metrics"] = errors.get("bad_metrics", 0) + 1
            continue
        if idx == 0:
            cold_tls, cold_tot = round(tls_ms, 1), round(tot_ms, 1)
        err = _bench_sample_error(method, code, resp_body)
        if err is not None:
            errors[err] = errors.get(err, 0) + 1
            continue
        success += 1
        if idx > 0:
            warm_ttfb.append(ttfb_ms)
    if len(pairs) < total_reqs:  # curl aborted mid-run: missing transfers are failures, never dropped
        errors["missing_transfer"] = total_reqs - len(pairs)

    polluted = success < total_reqs
    return {
        "ok": not polluted,
        "polluted": polluted,
        "jsonrpc_error": max(errors.items(), key=lambda kv: (kv[1], kv[0]))[0] if errors else None,
        "error_breakdown": dict(sorted(errors.items())),
        "http_codes": codes,
        "attempted_count": total_reqs,
        "success_count": success,
        "failure_count": total_reqs - success,
        "total_count": total_reqs,
        "success_rate": round(success / total_reqs, 4),
        "transport": "curl_h2",
        "bytes_p50": int(statistics.median(sizes)) if sizes else 0,
        "cold_tls_ms": cold_tls,
        "cold_total_ms": cold_tot,
        "warm_ttfb": summarize_samples(warm_ttfb),
    }


def compute_freshness_rankings(
    seen_blocks: dict[int, dict[str, tuple[float, ...]]],
    init_max_block: int,
    slot_timestamps: dict[int, int] | None = None,
    min_participants: int = 1,
) -> list[dict[str, Any]]:
    """Rank arrivals per new block. Entries are ``(order_ts, rtt_ms[, wall_ts])``: ``order_ts`` (a monotonic
    clock in the race engine) alone decides rank and ``delta_ms``, so an NTP step can never reorder providers;
    the wall clock (``wall_ts``, else ``order_ts``) is only compared with the PoS slot timestamp.
    Blocks observed by fewer than ``min_participants`` providers are skipped (single-provider reports cannot win)."""
    slot_timestamps = slot_timestamps or {}
    out: list[dict[str, Any]] = []
    for blk in sorted(seen_blocks.keys()):
        if blk <= init_max_block:
            continue
        entries = sorted(seen_blocks[blk].items(), key=lambda kv: kv[1][0])
        if len(entries) < min_participants:
            continue
        first_ts = entries[0][1][0]
        slot_ts = slot_timestamps.get(blk)
        ranks: list[dict[str, Any]] = []
        for rank, (prov, obs) in enumerate(entries, 1):
            order_ts, rtt_ms = obs[0], obs[1]
            wall_ts = obs[2] if len(obs) > 2 else order_ts
            ranks.append(
                {
                    "rank": rank,
                    "provider": prov,
                    "delta_ms": round((order_ts - first_ts) * 1000.0, 1),
                    "req_rtt_ms": round(rtt_ms, 1),
                    "vs_slot_ms": round((wall_ts - slot_ts) * 1000.0, 1) if slot_ts else None,
                }
            )
        out.append({"block": blk, "block_hex": hex(blk), "slot_timestamp": slot_ts, "rankings": ranks})
    return out


def _extract_city_map(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    rows = doc.get("cities")
    if not isinstance(rows, list):
        rows = (doc.get("probe") or {}).get("cities") or []
    return {str(r["city"]): r for r in rows if isinstance(r, dict) and r.get("city")}


def diff_snapshots(
    base_doc: dict[str, Any], cur_doc: dict[str, Any], regression_pct: float = 15.0
) -> dict[str, Any]:
    base_map = _extract_city_map(base_doc)
    cur_map = _extract_city_map(cur_doc)
    common = sorted(
        set(base_map.keys()) & set(cur_map.keys()),
        key=lambda c: (CONTINENT_ORDER.get(base_map[c].get("continent", ""), 9), c),
    )

    city_diffs: list[dict[str, Any]] = []
    by_cont: dict[str, list[tuple[float, float]]] = {}
    regressed_cities: list[str] = []

    for city in common:
        b_val = base_map[city].get("opt_fb_p50_ms")
        c_val = cur_map[city].get("opt_fb_p50_ms")
        if b_val is None or c_val is None or b_val <= 0:
            continue
        b_f, c_f = float(b_val), float(c_val)
        delta = round(c_f - b_f, 1)
        pct_change = round(((c_f - b_f) / b_f) * 100.0, 1)
        speedup = round(b_f / c_f, 2) if c_f > 0 else None
        regressed = pct_change > regression_pct
        if regressed:
            regressed_cities.append(city)
        cont = base_map[city].get("continent", "-")
        by_cont.setdefault(cont, []).append((b_f, c_f))
        city_diffs.append(
            {
                "continent": cont,
                "city": city,
                "base_p50_ms": round(b_f, 1),
                "cur_p50_ms": round(c_f, 1),
                "delta_ms": delta,
                "pct_change": pct_change,
                "speedup_x": speedup,
                "regressed": regressed,
            }
        )

    continent_summary: list[dict[str, Any]] = []
    for cont in sorted(by_cont.keys(), key=lambda x: CONTINENT_ORDER.get(x, 9)):
        pairs = by_cont[cont]
        b_med = statistics.median(p[0] for p in pairs)
        c_med = statistics.median(p[1] for p in pairs)
        continent_summary.append(
            {
                "continent": cont,
                "cities": len(pairs),
                "base_med_ms": round(b_med, 1),
                "cur_med_ms": round(c_med, 1),
                "delta_ms": round(c_med - b_med, 1),
                "speedup_x": round(b_med / c_med, 2) if c_med > 0 else None,
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "regression_threshold_pct": regression_pct,
        "has_regression": bool(regressed_cities),
        "regressed_cities": regressed_cities,
        "continents": continent_summary,
        "cities": city_diffs,
    }


def render_probe_markdown(doc: dict[str, Any]) -> str:
    lines = [
        f"## Global Latency Probe (`{doc.get('target', '-')}` @ `{doc.get('timestamp_utc', '-')}`)",
        "",
        "| Cont | City | PoP | PingMin | TCP | TLS | OptFB P50 (Min-Max) | Status FB/DL | Chains FB/DL | Console FB | Flags |",
        "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for c in doc.get("cities", []):
        st = c.get("opt_fb_stats") or {}
        fb_str = f"**{c.get('opt_fb_p50_ms', '-')}** ({st.get('min', '-')}-{st.get('max', '-')})"
        st_str = f"{c.get('status_fb_ms', '-')}/{c.get('status_dl_ms', '-')}"
        ch_str = f"{c.get('chains_fb_ms', '-')}/{c.get('chains_dl_ms', '-')}"
        flags = ", ".join(c.get("flags") or []) or "-"
        lines.append(
            f"| {c.get('continent','-')} | {c.get('city','-')} | {c.get('cf_pop') or '-'} "
            f"| {c.get('ping_min_ms') if c.get('ping_min_ms') is not None else '-'} "
            f"| {c.get('tcp_p50_ms') if c.get('tcp_p50_ms') is not None else '-'} "
            f"| {c.get('tls_p50_ms') if c.get('tls_p50_ms') is not None else '-'} "
            f"| {fb_str} | {st_str} | {ch_str} | {c.get('console_fb_ms') or '-'} | {flags} |"
        )
    return "\n".join(lines) + "\n"


def render_diff_markdown(diff_doc: dict[str, Any]) -> str:
    status = "REGRESSION DETECTED" if diff_doc.get("has_regression") else "PASS (No Regression)"
    lines = [
        f"## Global Latency A/B Diff — {status} (threshold: +{diff_doc.get('regression_threshold_pct')}%)",
        "",
        "### By Continent",
        "| Cont | Cities | Base Med (ms) | Cur Med (ms) | Delta (ms) | Speedup |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for c in diff_doc.get("continents", []):
        lines.append(
            f"| {c['continent']} | {c['cities']} | {c['base_med_ms']} | {c['cur_med_ms']} "
            f"| {c['delta_ms']:+.1f} | {c['speedup_x']}x |"
        )
    lines += [
        "",
        "### By City",
        "| Cont | City | Base P50 (ms) | Cur P50 (ms) | Delta (ms) | Change | Speedup | Status |",
        "|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for r in diff_doc.get("cities", []):
        tag = "REGRESSED" if r["regressed"] else "OK"
        lines.append(
            f"| {r['continent']} | {r['city']} | {r['base_p50_ms']} | {r['cur_p50_ms']} "
            f"| {r['delta_ms']:+.1f} | {r['pct_change']:+.1f}% | {r['speedup_x']}x | {tag} |"
        )
    return "\n".join(lines) + "\n"


def render_freshness_markdown(doc: dict[str, Any]) -> str:
    lines = [
        f"## Head Freshness Race (`{doc.get('chain', '-')}` @ `{doc.get('timestamp_utc', '-')}`, vantage=`{doc.get('vantage', 'local')}`)",
        "",
    ]
    blocks = doc.get("blocks") or []
    if not blocks:
        lines.append("_No new blocks observed within capture window._")
        return "\n".join(lines) + "\n"
    for b in blocks:
        lines.append(f"### Block `#{b['block']}` (`{b['block_hex']}`, slot_ts=`{b.get('slot_timestamp')}`)")
        lines.append("| Rank | Provider | Delta vs #1 (ms) | Req RTT (ms) | vs PoS Slot (ms) |")
        lines.append("|---:|---|---:|---:|---:|")
        for r in b["rankings"]:
            vs_slot = f"{r['vs_slot_ms']:+.1f}" if r.get("vs_slot_ms") is not None else "-"
            lines.append(
                f"| #{r['rank']} | {r['provider']} | +{r['delta_ms']:.1f} | {r['req_rtt_ms']:.1f} | {vs_slot} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"
