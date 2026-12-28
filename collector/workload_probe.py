#!/usr/bin/env python3
"""Real-Workload probes for RPCVitals: deep archive, getLogs backfill span, multichain matrix.

Zero third-party dependencies (Python 3 stdlib only). Every request is a real
JSON-RPC POST validated by `probe_lib.validate_jsonrpc_payload` (NR-07). Providers,
chains, heights, contracts, and pricing are 100% driven by `config/providers*.json`
and `config/workloads.json` (NR-03). All outputs pass through `sanitizer` (NR-06).
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import json
import math
import os
import pathlib
import ssl
import statistics
import sys
import time
import urllib.parse
from typing import Any

SCRIPT_DIR = pathlib.Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import http_pool  # noqa: E402
import probe_lib as lib  # noqa: E402
import sanitizer  # noqa: E402

DEFAULT_WORKLOADS_PATH = SCRIPT_DIR.parent / "config" / "workloads.json"
DEFAULT_SPAN_LADDER = [10, 100, 500, 1000, 2000, 5000, 10000]
MAX_BODY_BYTES = http_pool.MAX_BODY_BYTES
DEFAULT_BUDGET_SECS = 25.0
ERROR_MESSAGE_MAX = 160

STATE_WINDOW_HINTS = ("state window", "window exceeded", "beyond the state window", "outside the state window")
PRUNED_HINTS = (
    "missing trie node", "pruned", "header not found", "unknown block", "historical state",
    "state not available", "state unavailable", "state histories", "archive",
)
RATE_HINTS = ("rate limit", "rate-limit", "ratelimit", "too many requests", "throttl", "quota", "capacity exceeded")
RANGE_HINTS = ("block range", "blocks range", "range too", "max block", "maximum block", "too many blocks", "range limit", "span")
RESULT_HINTS = ("more than", "too many results", "response size", "result set", "too large", "logs limit", "results limit")
# Transient failures are retried with exponential backoff; if they persist the probe is ``inconclusive``
# (treated as *not measured* by scoring), never as a provider failure or a smaller supported span.
TRANSIENT_REASONS = frozenset({"timeout", "rate_limited", "network_error"})
TRANSIENT_RETRIES = 2
RETRY_BACKOFF_S = 0.25
# A successful reply whose result is unusable (null, wrong shape, wrong value) is a provider failure, never a
# refusal: getLogs search stops on it and the probe is ``failed``.
INVALID_RESULT_REASONS = frozenset({"result_mismatch", "null_result", "non_list_result"})


def _tls13_context() -> ssl.SSLContext:
    """TLS security baseline: verified default trust store, hostname checks on, TLS 1.3 minimum (shared with the pool)."""
    return http_pool.tls13_context()


def _clip(msg: Any, url: str | None = None) -> str:
    return sanitizer.sanitize_error_text(str(msg or "").strip(), [url] if url else None)[:ERROR_MESSAGE_MAX]


def _parse_error_obj(raw: str) -> tuple[int | None, str]:
    try:
        obj = json.loads(raw)
    except Exception:
        return None, raw[:ERROR_MESSAGE_MAX]
    err = obj.get("error") if isinstance(obj, dict) else None
    if isinstance(err, dict):
        code = err.get("code")
        return (int(code) if isinstance(code, int) else None), str(err.get("message") or "")
    if err is not None:
        return None, str(err)
    return None, ""


def _blank_response() -> dict[str, Any]:
    return {
        "ok": False, "result": None, "error": None, "error_code": None,
        "error_message": "", "http_status": None, "latency_ms": None, "timed_out": False,
    }


def _jsonrpc_post(url: str, method: str, params: list[Any], timeout: float = 10.0) -> dict[str, Any]:
    """Send one real JSON-RPC POST over a pooled TLS 1.3 keep-alive connection and validate semantics (NR-07).

    This pool is the only transport in this module: 3xx answers are returned as-is and fail as ``http_3xx``;
    a redirect is never followed (no downgrade to plaintext or GET, no credentials shipped to another host)."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8")
    out = _blank_response()
    status, raw, err_kind, timed_out, latency = http_pool.get_default_pool().post_json(url, body, timeout, lib.USER_AGENT)
    out["http_status"], out["latency_ms"] = status, round(latency, 1)
    if timed_out:
        out["timed_out"], out["error"] = True, "timeout"
        return out
    if err_kind:
        # TLS 1.3-only policy: handshake refusals are disclosed as ``tls_policy``, not as latency.
        out["error"], out["error_message"] = err_kind, _clip(raw, url)
        return out

    ok, err = lib.validate_jsonrpc_payload(raw)
    status = status or 0
    if ok and 200 <= status < 300:
        out["ok"] = True
        out["result"] = json.loads(raw).get("result")
        return out
    code, message = _parse_error_obj(raw) if raw.strip() else (None, "")
    out["error"] = err if (err and err.startswith("jsonrpc_error")) or 200 <= status < 300 else f"http_{status}"
    out["error_code"] = code
    out["error_message"] = _clip(message, url)
    return out


def _jsonrpc_batch(url: str, body: bytes, size: int, timeout: float) -> list[dict[str, Any]] | None:
    """One POST carrying ``size`` calls with ids ``1..size``; ``None`` unless every reply has a result and no error."""
    status, raw, err_kind, timed_out, latency = http_pool.get_default_pool().post_json(url, body, timeout, lib.USER_AGENT)
    if err_kind or timed_out or not status or not 200 <= status < 300:
        return None
    try:
        replies = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(replies, list) or len(replies) != size:
        return None
    by_id = {r.get("id"): r for r in replies if isinstance(r, dict)}
    out: list[dict[str, Any]] = []
    for call_id in range(1, size + 1):
        reply = by_id.get(call_id)
        if reply is None or reply.get("error") is not None or reply.get("result") is None:
            return None
        out.append(dict(_blank_response(), ok=True, result=reply["result"], http_status=status, latency_ms=round(latency, 1)))
    return out


def _has_hint(msg: str, hints: tuple[str, ...]) -> bool:
    return any(h in msg for h in hints)


def _transport_reason(resp: dict[str, Any]) -> str | None:
    if resp.get("timed_out"):
        return "timeout"
    if resp.get("error") in ("tls_policy", "network_error"):
        return str(resp["error"])
    return None


def classify_archive_error(resp: dict[str, Any]) -> str:
    """Map a failed historical-state response to a neutral, comparable reason bucket."""
    transport = _transport_reason(resp)
    if transport:
        return transport
    if resp.get("error") == "null_result":
        return "null_result"
    msg = str(resp.get("error_message") or "").lower()
    code = resp.get("error_code")
    if resp.get("http_status") == 429 or _has_hint(msg, RATE_HINTS) or code == -32005:
        return "rate_limited"
    if _has_hint(msg, STATE_WINDOW_HINTS) or code == -32011:
        return "state_window"
    if _has_hint(msg, PRUNED_HINTS):
        return "pruned_or_missing_trie"
    return "other_error"


def classify_getlogs_error(resp: dict[str, Any]) -> str:
    """Map a failed eth_getLogs response to range/result/rate/timeout/other buckets."""
    transport = _transport_reason(resp)
    if transport:
        return transport
    if resp.get("error") == "null_result":
        return "null_result"
    msg = str(resp.get("error_message") or "").lower()
    if resp.get("http_status") == 429 or _has_hint(msg, RATE_HINTS):
        return "rate_limited"
    if _has_hint(msg, RANGE_HINTS):
        return "range_limit"
    if _has_hint(msg, RESULT_HINTS):
        return "result_limit"
    if resp.get("error_code") == -32005:
        return "rate_limited"
    return "other_error"


def _post_retry(url: str, method: str, params: list[Any], timeout: float, classify: Any) -> dict[str, Any]:
    """``_jsonrpc_post`` with exponential-backoff retries for transient failures only."""
    resp = _jsonrpc_post(url, method, params, timeout)
    for attempt in range(TRANSIENT_RETRIES):
        if resp["ok"] or classify(resp) not in TRANSIENT_REASONS:
            break
        time.sleep(RETRY_BACKOFF_S * (2 ** attempt))
        resp = _jsonrpc_post(url, method, params, timeout)
    return resp


def _parse_block(value: Any) -> int:
    """Block number from an ``int`` or a ``0x`` hex string; anything else (``"latest"``, decimal text) is rejected."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    if isinstance(value, str) and value.lower().startswith("0x"):
        return int(value, 16)
    raise ValueError(f"block must be an int or 0x-hex string, got {value!r}")


def _nontrivial(expected: Any) -> bool:
    return bool(str(expected).lower().removeprefix("0x").strip("0"))


def _same_result(result: Any, expected: Any) -> bool:
    if isinstance(result, str) and isinstance(expected, str):
        return result.lower() == expected.lower()
    return result == expected


def _substitute_block(value: Any, block: str) -> Any:
    if isinstance(value, str):
        return block if value == "{block}" else value
    if isinstance(value, list):
        return [_substitute_block(v, block) for v in value]
    if isinstance(value, dict):
        return {k: _substitute_block(v, block) for k, v in value.items()}
    return value


def _p50(values: list[float]) -> float | None:
    return round(float(statistics.median(values)), 1) if values else None


def probe_deep_archive(url: str, probes: list[dict[str, Any]], timeout: float = 10.0) -> dict[str, Any]:
    """Probe configured historical heights and check each answer against its ``expected_result``.

    A depth is ``supported`` only if every probe at it returns the expected on-chain value and at least one
    expected value is non-zero (all-zero answers cannot tell real archive state from a fabricated reply).
    Wrong values are ``result_mismatch`` failures; persistent transient errors make the depth
    ``inconclusive``; depths without a non-zero expectation stay ``unverified``. Neither is ever counted.
    Outcomes are pooled per ``depth`` (across every block and method probed at it), so a single failure at a
    depth is never overwritten by a later success; ``"result": null`` is a failure (``null_result``).
    """
    details: list[dict[str, Any]] = []
    latencies: list[float] = []
    outcomes: dict[str, list[tuple[bool, str | None, bool]]] = {}
    reasons: collections.Counter[str] = collections.Counter()
    plan: list[tuple[str, str, str, list[Any], Any]] = []
    for probe in probes or []:
        method = str(probe.get("method") or "eth_getBalance")
        block = str(probe.get("block_hex") or "latest")
        params = probe.get("params")
        if not isinstance(params, list):
            params = ["0x" + "0" * 40, "{block}"] if method == "eth_getBalance" else ["{block}"]
        plan.append((str(probe.get("depth") or block), block, method, _substitute_block(params, block), probe.get("expected_result")))
    resps: list[dict[str, Any]] = []
    if plan:
        # Independent heights go out concurrently over the provider's pooled keep-alive connections.
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(plan))) as ex:
            resps = list(ex.map(lambda item: _post_retry(url, item[2], item[3], timeout, classify_archive_error), plan))
    for (depth, block, method, _params, expected), resp in zip(plan, resps):
        match = None if not resp["ok"] or expected is None else _same_result(resp["result"], expected)
        ok = bool(resp["ok"]) and match is not False
        reason = None if ok else ("result_mismatch" if resp["ok"] else classify_archive_error(resp))
        outcomes.setdefault(depth, []).append((ok, reason, bool(match) and _nontrivial(expected)))
        if resp["ok"]:
            latencies.append(float(resp["latency_ms"]))
        if reason:
            reasons[reason] += 1
        details.append({
            "depth": depth, "block_hex": block, "method": method, "ok": ok, "expected_match": match,
            "latency_ms": resp["latency_ms"], "reason": reason, "error": resp["error"],
            "error_message": resp["error_message"] or None,
        })
    status: dict[str, str] = {}
    for depth, outs in outcomes.items():
        if any(not ok and r not in TRANSIENT_REASONS for ok, r, _v in outs):
            status[depth] = "failed"
        elif any(not ok for ok, _r, _v in outs):
            status[depth] = "inconclusive"
        else:
            status[depth] = "supported" if any(v for _ok, _r, v in outs) else "unverified"
    conclusive = [d for d in details if d["reason"] not in TRANSIENT_REASONS]
    return {
        "supported_depths": sum(1 for v in status.values() if v == "supported"),
        "total_depths": len(status),
        "unverified_depths": sum(1 for v in status.values() if v == "unverified"),
        "inconclusive_depths": sum(1 for v in status.values() if v == "inconclusive"),
        "supported_depth_labels": [d for d, v in status.items() if v == "supported"],
        "depth_status": status,
        "success_rate_pct": round(100.0 * sum(1 for d in conclusive if d["ok"]) / len(conclusive), 1) if conclusive else None,
        "p50_ms": _p50(latencies),
        "failure_reasons": dict(sorted(reasons.items())),
        "details": details,
    }


def estimate_backfill_cost(
    requests: int | None, pricing_entry: dict[str, Any] | None, blocks: int | None = None, logs: int | None = None,
) -> tuple[float | None, float | None]:
    """Return (total_cu, usd) for a getLogs backfill; (None, None) whenever the bill cannot be computed.

    Supports per-call (``getlogs_cu_per_call`` x ``archive_cu_multiplier``), per-block (``getlogs_cu_per_block``)
    and per-log (``getlogs_cu_per_log``) billing so span-sized or result-sized pricing is not mis-modelled.
    """
    if not requests or not pricing_entry:
        return None, None
    usd_per_1m = pricing_entry.get("usd_per_1m_cu")
    per_call = pricing_entry.get("getlogs_cu_per_call")
    per_block, per_log = pricing_entry.get("getlogs_cu_per_block"), pricing_entry.get("getlogs_cu_per_log")
    if usd_per_1m is None or (per_call is None and per_block is None and per_log is None):
        return None, None
    if (per_block is not None and blocks is None) or (per_log is not None and logs is None):
        return None, None
    mult = pricing_entry.get("archive_cu_multiplier")
    mult = 1.0 if mult is None else float(mult)
    total_cu = float(requests) * float(per_call or 0) * mult
    total_cu += float(blocks or 0) * float(per_block or 0) + float(logs or 0) * float(per_log or 0)
    return round(total_cu, 1), round(total_cu * float(usd_per_1m) / 1_000_000.0, 6)


def validate_getlogs_result(
    result: Any,
    span: int,
    expected_counts: dict[int, int] | None = None,
) -> tuple[bool, str | None]:
    """Validate an ``eth_getLogs`` JSON-RPC result: must be a list and match expected log count when configured."""
    if not isinstance(result, list):
        return False, "non_list_result"
    if expected_counts and span in expected_counts and len(result) != expected_counts[span]:
        return False, "result_mismatch"
    return True, None


def probe_getlogs_span(
    url: str,
    logs_spec: dict[str, Any],
    pricing_entry: dict[str, Any] | None = None,
    target_blocks: int = 1_000_000,
    timeout: float = 12.0,
    search_mode: str = "binary",
    budget_secs: float | None = DEFAULT_BUDGET_SECS,
) -> dict[str, Any]:
    """Find the max single-call getLogs span on the sorted ladder, then estimate a 1M-block backfill.

    ``search_mode="binary"`` bisects the ladder (7 rungs -> at most 3 probes; assumes a provider that accepts
    a span accepts every smaller one); ``"ladder"`` climbs rung by rung. ``end_block_hex`` is mandatory and must
    leave room for every rung *and* every shifted repeat sample, so the effective span always equals the
    nominal span. Optional ``expected_log_counts`` ({span: count}) turn silently truncated answers into
    ``result_mismatch`` failures. ``status`` is ``ok`` / ``failed`` / ``inconclusive`` (persistent transient
    errors or ``budget_exceeded``: scored as not measured, never as a smaller span).
    """
    if search_mode not in ("binary", "ladder"):
        raise ValueError(f"unknown getlogs search_mode {search_mode!r}")
    if "end_block_hex" not in logs_spec:
        raise ValueError("getlogs spec requires end_block_hex (a fixed, finalized height)")
    ladder = sorted({int(s) for s in (logs_spec.get("span_ladder") or DEFAULT_SPAN_LADDER) if int(s) > 0})
    if not ladder:
        raise ValueError("getlogs span ladder is empty")
    end_block = _parse_block(logs_spec["end_block_hex"])
    samples = max(1, int(logs_spec.get("samples_at_max_span") or 3))
    if end_block + 1 < ladder[-1] * samples:
        raise ValueError("end_block_hex too low: every span rung and shifted sample window must fit above block 0")
    expected_counts = {int(k): int(v) for k, v in (logs_spec.get("expected_log_counts") or {}).items()}
    base_filter: dict[str, Any] = {}
    if logs_spec.get("address"):
        base_filter["address"] = logs_spec["address"]
    if logs_spec.get("topics"):
        base_filter["topics"] = list(logs_spec["topics"])
    deadline = None if budget_secs is None else time.monotonic() + float(budget_secs)

    def _remaining() -> float:
        return math.inf if deadline is None else deadline - time.monotonic()

    def _query(span: int, end: int) -> dict[str, Any]:
        flt = dict(base_filter, fromBlock=hex(end - span + 1), toBlock=hex(end))
        return _post_retry(url, "eth_getLogs", [flt], timeout, classify_getlogs_error)

    tried: dict[int, dict[str, Any]] = {}

    def _rung(span: int) -> str:
        """Probe one rung, record its detail; return ``ok`` or the failure reason."""
        resp = _query(span, end_block)
        if resp["ok"]:
            valid, bad_reason = validate_getlogs_result(resp["result"], span, expected_counts)
            if valid:
                count = len(resp["result"])
                tried[span] = {"span": span, "ok": True, "log_count": count, "latency_ms": resp["latency_ms"]}
                return "ok"
            if bad_reason == "result_mismatch":
                tried[span] = {"span": span, "ok": False, "reason": "result_mismatch", "log_count": len(resp["result"]),
                               "expected_log_count": expected_counts[span], "latency_ms": resp["latency_ms"]}
                return "result_mismatch"
        reason = classify_getlogs_error(resp) if not resp["ok"] else "non_list_result"
        tried[span] = {
            "span": span, "ok": False, "reason": reason, "error": resp["error"],
            "error_message": resp["error_message"] or None, "latency_ms": resp["latency_ms"],
        }
        return reason

    # Invariant: ladder[lo] is the largest accepted rung (-1: none yet), ladder[hi] the smallest refused one.
    lo, hi = -1, len(ladder)
    stop_reason: str | None = None
    while hi - lo > 1:
        if _remaining() <= 0:
            stop_reason = "budget_exceeded"
            break
        mid = (lo + hi) // 2 if search_mode == "binary" else lo + 1
        verdict = _rung(ladder[mid])
        if verdict == "ok":
            lo = mid
        elif verdict in INVALID_RESULT_REASONS or verdict in TRANSIENT_REASONS:
            stop_reason = verdict
            break
        else:
            hi = mid
    if stop_reason is None and hi < len(ladder):
        stop_reason = tried[ladder[hi]]["reason"]
    max_span = ladder[lo] if lo >= 0 else 0
    logs_at_max: int | None = tried[max_span]["log_count"] if max_span else None
    span_latencies: list[float] = [float(tried[max_span]["latency_ms"])] if max_span else []

    if stop_reason in INVALID_RESULT_REASONS:
        status = "failed"
    elif stop_reason in TRANSIENT_REASONS or stop_reason == "budget_exceeded":
        status = "inconclusive"
    else:
        status = "ok" if max_span else "failed"
    samples_detail: list[dict[str, Any]] = []
    if status == "ok" and samples > 1:
        # Each repeat sample uses a fresh, non-overlapping window so provider caches cannot flatter the P50.
        ends = [end_block - k * max_span for k in range(1, samples)]
        if _remaining() >= timeout:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(ends)) as ex:
                sample_resps = list(ex.map(lambda end: _query(max_span, end), ends))
        else:
            sample_resps = []
            for end in ends:
                if _remaining() <= 0:
                    break
                sample_resps.append(_query(max_span, end))
        samples_detail = [_sample_verdict(max_span, end, r) for end, r in zip(ends, sample_resps)]
        span_latencies += [float(d["latency_ms"]) for d in samples_detail if d["ok"]]
        status, stop_reason = _judge_samples(samples_detail, status, stop_reason)

    if status == "failed":
        logs_at_max, span_latencies = None, []
    span_p50 = _p50(span_latencies)
    est_requests = math.ceil(target_blocks / max_span) if max_span and status == "ok" else None
    dur_1x = round(est_requests * span_p50 / 1000.0, 1) if est_requests and span_p50 is not None else None
    dur_8x = round(math.ceil(est_requests / 8) * span_p50 / 1000.0, 1) if est_requests and span_p50 is not None else None
    est_logs = est_requests * logs_at_max if est_requests and logs_at_max is not None else None
    est_cu, est_cost = estimate_backfill_cost(est_requests, pricing_entry, int(target_blocks), est_logs)
    return {
        "label": logs_spec.get("label"), "end_block_hex": hex(end_block), "status": status,
        "supported": status == "ok", "search_mode": search_mode,
        "max_block_span": (max_span or None) if status != "failed" else None,
        "max_span_censored": status == "ok" and stop_reason is None,
        "ladder_max_tested": ladder[-1],
        "stop_reason": stop_reason, "logs_at_max_span": logs_at_max,
        "count_verified": "config" if expected_counts else None,
        "span_p50_ms": span_p50, "span_samples": len(span_latencies),
        "target_blocks": int(target_blocks), "est_requests_1m": est_requests,
        "est_duration_1m_s_1x": dur_1x, "est_duration_1m_s_8x": dur_8x,
        "est_cu_1m": est_cu, "est_cost_1m_usd": est_cost,
        "pricing_verified": bool(pricing_entry.get("verified")) if pricing_entry else None,
        "ladder": [tried[span] for span in sorted(tried)],
        "samples": samples_detail,
    }


def _sample_verdict(span: int, end: int, resp: dict[str, Any]) -> dict[str, Any]:
    """One repeat window at the max span: ``ok`` only for a valid list result (NR-07, never ``null``)."""
    if resp["ok"] and isinstance(resp["result"], list):
        return {"end_block_hex": hex(end), "span": span, "ok": True, "log_count": len(resp["result"]),
                "latency_ms": resp["latency_ms"]}
    reason = "result_mismatch" if resp["ok"] else classify_getlogs_error(resp)
    return {"end_block_hex": hex(end), "span": span, "ok": False, "reason": reason, "error": resp["error"],
            "error_message": resp["error_message"] or None, "latency_ms": resp["latency_ms"]}


def _judge_samples(details: list[dict[str, Any]], status: str, stop_reason: str | None) -> tuple[str, str | None]:
    """Repeat windows take part in the verdict: an invalid result or a refusal of a span the provider just
    accepted fails the probe; if every repeat window failed transiently (rate limit / timeout) it is
    ``inconclusive``. Partial transient failures keep ``ok`` and stay visible in ``samples``."""
    failed = [d["reason"] for d in details if not d["ok"]]
    hard = [r for r in failed if r not in TRANSIENT_REASONS]
    if hard:
        return "failed", "result_mismatch" if "result_mismatch" in hard else f"sample_{hard[0]}"
    if details and len(failed) == len(details):
        return "inconclusive", failed[0]
    return status, stop_reason


_GETLOGS_ESTIMATES = ("max_block_span", "est_requests_1m", "est_duration_1m_s_1x", "est_duration_1m_s_8x",
                      "est_cu_1m", "est_cost_1m_usd")


def apply_log_count_consensus(results: list[dict[str, Any]], min_reporters: int = 3) -> None:
    """In place: with >= ``min_reporters`` answers for the same (window, span) and a strict majority log count,
    any provider returning a different count is marked ``result_mismatch`` (failed); its estimates are voided."""
    by_span: dict[tuple[Any, int], list[tuple[int, int]]] = {}
    for idx, r in enumerate(results):
        gl = r.get("getlogs") or {}
        for step in gl.get("ladder") or []:
            if isinstance(step.get("log_count"), int):
                by_span.setdefault((gl.get("end_block_hex"), int(step["span"])), []).append((idx, step["log_count"]))
    for (_end, span), reports in sorted(by_span.items(), key=lambda kv: kv[0][1]):
        if len(reports) < min_reporters:
            continue
        value, votes = collections.Counter(c for _i, c in reports).most_common(1)[0]
        if votes * 2 <= len(reports):
            continue
        for idx, count in reports:
            gl = results[idx]["getlogs"]
            if count == value:
                gl["count_verified"] = gl.get("count_verified") or "consensus"
            elif gl.get("status") != "failed" or gl.get("stop_reason") != "result_mismatch":
                gl.update({k: None for k in _GETLOGS_ESTIMATES})
                gl.update({"status": "failed", "supported": False, "stop_reason": "result_mismatch",
                           "max_span_censored": False, "count_verified": None,
                           "consensus_mismatch": {"span": span, "log_count": count, "majority_log_count": value}})


def _chain_endpoint(provider: dict[str, Any], chain: str, tier: str) -> str | None:
    if tier == "paid":
        env_name = (
            (provider.get("paid_chains_env") or {}).get(chain)
            or provider.get(f"paid_{chain}_env_var")
            or (provider.get("paid_env_var") if chain == "eth" else None)
        )
        url = os.environ.get(str(env_name)) if env_name else None
    else:
        url = provider.get(f"public_{chain}_url") or (provider.get("public_chains") or {}).get(chain)
    return str(url).strip() if url else None


def _endpoint_label(url: str, tier: str) -> str:
    # Paid endpoints expose only the host; credentials never leave the process.
    if tier == "paid":
        return urllib.parse.urlsplit(url).hostname or "-"
    return sanitizer.sanitize_url(url)


def _hex_to_int(value: Any) -> int | None:
    try:
        return _parse_block(value)
    except (TypeError, ValueError):
        return None


_CELL_BATCH = json.dumps([
    {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []},
    {"jsonrpc": "2.0", "id": 2, "method": "eth_blockNumber", "params": []},
]).encode("utf-8")


def _probe_chain_cell(url: str, expected_hex: str | None, timeout: float) -> dict[str, Any]:
    """``ok`` requires a matching configured chain ID; without one the cell is ``unverified`` (never counted).

    One JSON-RPC batch (eth_chainId + eth_blockNumber) saves a round trip; any reply that is not a clean
    2-element success falls back to two single calls (with transient retries) on the same keep-alive pool.
    """
    batch = _jsonrpc_batch(url, _CELL_BATCH, 2, timeout)
    cid = batch[0] if batch else _post_retry(url, "eth_chainId", [], timeout, classify_archive_error)
    if not cid["ok"]:
        reason = classify_archive_error(cid)
        status = "inconclusive" if reason in TRANSIENT_REASONS else "error"
        return {"status": status, "reason": reason, "error": cid["error"], "latency_ms": None}
    observed = _hex_to_int(cid["result"])
    observed_hex = hex(observed) if observed is not None else None
    expected = _hex_to_int(expected_hex) if expected_hex else None
    if expected is not None and observed != expected:
        return {"status": "chain_id_mismatch", "observed_chain_id": observed_hex, "latency_ms": None}
    head = batch[1] if batch else _post_retry(url, "eth_blockNumber", [], timeout, classify_archive_error)
    if not head["ok"] or _hex_to_int(head["result"]) is None:
        reason = classify_archive_error(head) if not head["ok"] else "invalid_result"
        status = "inconclusive" if reason in TRANSIENT_REASONS else "error"
        return {"status": status, "reason": reason, "error": head["error"], "observed_chain_id": observed_hex, "latency_ms": None}
    return {
        "status": "ok" if expected is not None else "unverified", "observed_chain_id": observed_hex,
        "chain_id_verified": expected is not None, "head_block": _hex_to_int(head["result"]),
        "latency_ms": head["latency_ms"], "batched": batch is not None,
    }


def probe_multichain_matrix(
    providers_cfg: dict[str, Any],
    workloads_cfg: dict[str, Any],
    tier: str = "public",
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Probe every configured (provider, chain) endpoint in parallel: eth_chainId match + eth_blockNumber."""
    catalog = [c for c in workloads_cfg.get("multichain_catalog") or [] if c.get("chain")]
    chains = [str(c["chain"]) for c in catalog]
    providers = [p for p in providers_cfg.get("providers") or [] if p.get("name")]
    rows: list[dict[str, Any]] = []
    jobs: list[tuple[int, str, str, str | None]] = []
    for idx, p in enumerate(providers):
        cells: dict[str, Any] = {}
        for c in catalog:
            chain = str(c["chain"])
            url = _chain_endpoint(p, chain, tier)
            if url:
                jobs.append((idx, chain, url, c.get("chain_id_hex")))
            else:
                cells[chain] = {"status": "not_configured", "latency_ms": None}
        rows.append({"name": str(p["name"]), "slug": str(p.get("slug") or ""), "cells": cells})

    if jobs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(32, len(jobs))) as ex:
            futs = {ex.submit(_probe_chain_cell, url, exp, timeout): (idx, chain) for idx, chain, url, exp in jobs}
            for fut in concurrent.futures.as_completed(futs):
                idx, chain = futs[fut]
                try:
                    rows[idx]["cells"][chain] = fut.result()
                except Exception as exc:  # defensive: never let one endpoint abort the matrix
                    rows[idx]["cells"][chain] = {"status": "error", "reason": "other_error", "error": _clip(exc), "latency_ms": None}

    chain_totals = {chain: 0 for chain in chains}
    for row in rows:
        row["cells"] = {chain: row["cells"][chain] for chain in chains}
        ok = [chain for chain in chains if row["cells"][chain]["status"] == "ok"]
        configured = [chain for chain in chains if row["cells"][chain]["status"] != "not_configured"]
        for chain in ok:
            chain_totals[chain] += 1
        row["supported_chains"] = len(ok)
        row["configured_chains"] = len(configured)
        row["available_pct"] = round(100.0 * len(ok) / len(configured), 1) if configured else None
        row["p50_ms"] = _p50([float(row["cells"][c]["latency_ms"]) for c in ok])
    rows.sort(key=lambda r: (-r["supported_chains"], -(r["available_pct"] or 0.0), r["name"].lower()))
    return {"tier": tier, "chains": chains, "chain_totals": chain_totals, "providers": rows}


def run_real_workload_suite(
    providers_cfg: dict[str, Any],
    workloads_cfg: dict[str, Any],
    chain: str = "eth",
    tier: str = "public",
    include_multichain: bool = True,
    timeout: float = 10.0,
    budget_secs: float = DEFAULT_BUDGET_SECS,
) -> dict[str, Any]:
    """Run deep-archive, getLogs-backfill, and (optionally) multichain probes; return a sanitized doc."""
    deep_probes = (workloads_cfg.get("deep_archive_probes") or {}).get(chain) or []
    backfill = workloads_cfg.get("getlogs_backfill") or {}
    chain_spec = (backfill.get("chains") or {}).get(chain)
    logs_spec = None
    if chain_spec:
        logs_spec = dict(chain_spec)
        logs_spec.setdefault("span_ladder", backfill.get("span_ladder") or DEFAULT_SPAN_LADDER)
        logs_spec.setdefault("samples_at_max_span", backfill.get("samples_at_max_span") or 3)
    target_blocks = int(backfill.get("target_blocks") or 1_000_000)
    # Public endpoints are free: list prices never apply to them (Paid/Public strictly separated), and a paid
    # bill is only estimated from a catalog entry explicitly marked ``"verified": true`` (never guessed).
    pricing = (((workloads_cfg.get("pricing_catalog") or {}).get("providers")) or {}) if tier == "paid" else {}
    pricing = {k: v for k, v in pricing.items() if isinstance(v, dict) and v.get("verified") is True}

    targets: list[tuple[dict[str, Any], str]] = []
    for p in providers_cfg.get("providers") or []:
        url = _chain_endpoint(p, chain, tier)
        if p.get("name") and url:
            targets.append((p, url))

    def _run_one(p: dict[str, Any], url: str) -> dict[str, Any]:
        slug = str(p.get("slug") or "")
        price = pricing.get(str(p.get("pricing_key") or slug))
        getlogs = None
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as side:
            # Deep archive and getLogs for the same provider run concurrently over its pooled connections.
            logs_fut = side.submit(probe_getlogs_span, url, logs_spec, price, target_blocks, timeout * 1.2,
                                   "binary", budget_secs) if logs_spec else None
            deep = probe_deep_archive(url, deep_probes, timeout) if deep_probes else None
            if logs_fut is not None:
                getlogs = logs_fut.result()
        return {"name": str(p["name"]), "slug": slug, "endpoint": _endpoint_label(url, tier),
                "deep_archive": deep, "getlogs": getlogs}

    results: list[dict[str, Any]] = []
    if targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(targets))) as ex:
            results = list(ex.map(lambda t: _run_one(*t), targets))
    results.sort(key=lambda r: r["name"].lower())
    apply_log_count_consensus(results)

    doc: dict[str, Any] = {
        "schema_version": 1, "suite": "real_workload", "timestamp_utc": lib.utc_now_iso(),
        "chain": chain, "tier": tier, "target_blocks": target_blocks,
        "methodology": (
            "Identical JSON-RPC POST workloads for every configured provider; responses must contain result, no "
            "error, and match the configured on-chain expected value (archive) or log count (config or a strict "
            "cross-provider majority). Transient errors are retried with backoff, then reported as inconclusive "
            "(not measured). TLS 1.3 only; handshake refusals are disclosed as tls_policy. Requests reuse "
            "persistent HTTP/1.1 keep-alive connections per endpoint (no proxy, no redirects), so only the first "
            "request per connection includes the TCP+TLS handshake. The max getLogs span is found by binary search "
            "over the configured span ladder within a per-provider time budget (budget overruns are inconclusive); "
            "repeat samples use concurrent, non-overlapping windows and take part in the verdict (invalid results "
            "fail, all-transient repeats are inconclusive). A null result is never a success. Multichain cells "
            "send one eth_chainId + eth_blockNumber batch and fall back to single calls if batching is refused. "
            "Cost estimates (paid tier only) come from verified entries of the PR-correctable pricing_catalog."
        ),
        "providers": results,
        "multichain": probe_multichain_matrix(providers_cfg, workloads_cfg, tier, min(timeout, 8.0)) if include_multichain else None,
    }
    return sanitizer.sanitize_record(doc)


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None or value == "":
        return "-"
    if isinstance(value, float):
        if 0 < abs(value) < 1:
            return f"{value:.6f}".rstrip("0").rstrip(".") + suffix
        return f"{value:,.1f}{suffix}"
    if isinstance(value, int):
        return f"{value:,}{suffix}"
    return f"{value}{suffix}"


def _md_cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_workload_markdown(doc: dict[str, Any]) -> str:
    """Render a sanitized GFM report covering all providers with uniform rules."""
    lines = [
        f"## Real-Workload Probe (`{doc.get('chain', '-')}` / `{doc.get('tier', '-')}` @ `{doc.get('timestamp_utc', '-')}`)",
        "", "### Deep Archive", "",
        "| Provider | Supported Depths | Success % | P50 ms | Failure Reasons |",
        "|---|---:|---:|---:|---|",
    ]
    providers = doc.get("providers") or []
    for p in providers:
        da = p.get("deep_archive") or {}
        reasons = ", ".join(f"{k}x{v}" for k, v in (da.get("failure_reasons") or {}).items()) or "-"
        depth = f"{da.get('supported_depths', '-')}/{da.get('total_depths', '-')}" if da else "-"
        lines.append(
            f"| {_md_cell(p.get('name', '-'))} | {depth} | {_fmt(da.get('success_rate_pct'))} "
            f"| {_fmt(da.get('p50_ms'))} | {_md_cell(reasons)} |"
        )
    lines += [
        "", f"### eth_getLogs Backfill ({_fmt(doc.get('target_blocks'))} blocks)", "",
        "| Provider | Max Span | Logs @ Max | Span P50 ms | Est Requests | Est 1x s | Est 8x s | Est Cost USD | Stop Reason |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for p in providers:
        gl = p.get("getlogs") or {}
        lines.append(
            f"| {_md_cell(p.get('name', '-'))} | {('>=' if gl.get('max_span_censored') else '') + _fmt(gl.get('max_block_span'))} "
            f"| {_fmt(gl.get('logs_at_max_span'))} "
            f"| {_fmt(gl.get('span_p50_ms'))} | {_fmt(gl.get('est_requests_1m'))} | {_fmt(gl.get('est_duration_1m_s_1x'))} "
            f"| {_fmt(gl.get('est_duration_1m_s_8x'))} | {_fmt(gl.get('est_cost_1m_usd'))} | {_md_cell(gl.get('stop_reason') or gl.get('status') or '-')} |"
        )
    mc = doc.get("multichain") or {}
    chains = mc.get("chains") or []
    if chains:
        lines += [
            "", "### Multichain Coverage (eth_chainId match + eth_blockNumber, ms)", "",
            "| Provider | Supported | Avail % | " + " | ".join(_md_cell(c) for c in chains) + " |",
            "|---|---:|---:|" + "---:|" * len(chains),
        ]
        marks = {"not_configured": "-", "chain_id_mismatch": "id-mismatch", "error": "fail",
                 "unverified": "unverified", "inconclusive": "n/a"}
        for row in mc.get("providers") or []:
            cells = []
            for c in chains:
                cell = (row.get("cells") or {}).get(c) or {}
                status = cell.get("status")
                cells.append(_fmt(cell.get("latency_ms")) if status == "ok" else marks.get(str(status), "-"))
            lines.append(
                f"| {_md_cell(row.get('name', '-'))} | {row.get('supported_chains', 0)}/{row.get('configured_chains', 0)} "
                f"| {_fmt(row.get('available_pct'))} | " + " | ".join(cells) + " |"
            )
    lines += ["", "> Cost estimates use the public, PR-correctable `pricing_catalog`; unknown pricing is shown as `-`, never guessed."]
    return sanitizer.sanitize_text("\n".join(lines) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="RPCVitals Real-Workload probes (deep archive, getLogs, multichain).")
    parser.add_argument("--config", default=None, help="Provider config (defaults to config/providers.example.json).")
    parser.add_argument("--workloads", default=str(DEFAULT_WORKLOADS_PATH), help="Workload config JSON.")
    parser.add_argument("--chain", default="eth")
    parser.add_argument("--tier", choices=("public", "paid"), default="public")
    parser.add_argument("--no-multichain", action="store_true")
    parser.add_argument("--timeout", type=float, default=10.0)
    parser.add_argument("--budget-secs", type=float, default=DEFAULT_BUDGET_SECS, help="Per-provider getLogs search budget.")
    parser.add_argument("--out", default=None, help="Write sanitized JSON here.")
    parser.add_argument("--markdown", action="store_true", help="Print GFM report instead of JSON.")
    args = parser.parse_args(argv)

    providers_cfg = lib.load_provider_config(args.config)
    workloads_cfg = json.loads(pathlib.Path(args.workloads).read_text(encoding="utf-8"))
    doc = run_real_workload_suite(providers_cfg, workloads_cfg, args.chain, args.tier, not args.no_multichain, args.timeout,
                                  args.budget_secs)
    payload = json.dumps(doc, indent=2, ensure_ascii=False)
    if args.out:
        pathlib.Path(args.out).write_text(payload + "\n", encoding="utf-8")
    print(render_workload_markdown(doc) if args.markdown else payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
