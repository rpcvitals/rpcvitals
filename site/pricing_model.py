#!/usr/bin/env python3
"""Pricing panorama: per-method $/1M requests, standard-mix effective cost and workload-preset monthly bills.

Pure stdlib. Every provider name, price, unit weight and preset comes from the config SSOT (``config/providers*.json``
+ ``config/workloads.json`` -> ``pricing_catalog``), never from code (NR-03). Live performance columns (score, hub
P50, rank, chain coverage) are joined from the same ``lb`` snapshot under identical rules for every provider.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import math
import re
from typing import Any

# Mix key -> per-provider unit field (archive_cu is derived: eth_call_cu * archive_cu_multiplier).
MIX_UNIT_FIELDS: dict[str, str] = {"eth_call": "eth_call_cu", "eth_blockNumber": "block_number_cu",
                                   "eth_getLogs": "getlogs_cu_per_call", "archive_read": "archive_cu"}
DEFAULT_MIX: dict[str, float] = {"eth_call": 0.40, "eth_blockNumber": 0.30, "eth_getLogs": 0.20, "archive_read": 0.10}
PASSTHROUGH_FIELDS = ("billing_unit", "billing_model", "usd_per_1m_cu", "entry_usd_per_1m_cu", "entry_base_usd_mo",
                      "block_number_cu", "eth_call_cu", "getlogs_cu_per_call", "archive_cu_multiplier",
                      "method_units", "method_status",
                      "free_allowance", "free_included_units", "free_rate_limit", "paid_rate_limit", "getlogs_free_cap",
                      "archive_policy", "ws_policy", "failed_req_policy", "onboarding", "verified", "verified_at",
                      "public_pricing_note")
DISCLOSURE = ("Reference list prices transcribed from each provider's own public pricing page as of verified_at "
              "(verified=false entries are unconfirmed). Effective cost = list $/1M units x weighted units per request "
              "for a published method mix; monthly bills = max(entry plan base fee, (requests x weighted units - free "
              "included units) x list rate). These are deterministic estimates, never invoices. Every provider is "
              "priced under the same formula and any provider may correct its own entry by pull request to "
              "config/workloads.json.")


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or v is None:
        return None
    try:
        n = float(v)
    except (TypeError, ValueError):
        return None
    return n if math.isfinite(n) else None


def _key(v: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(v or "").lower())


def _mul(a: float | None, b: float | None, digits: int = 4) -> float | None:
    return None if a is None or b is None else round(a * b, digits)


_MILLION = Decimal("1000000")
_CENT = Decimal("0.01")
_ZERO = Decimal("0")


def _dec(v: Any) -> Decimal | None:
    """Exact non-negative finite Decimal parser (rejects bool, NaN, Inf, negative)."""
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, Decimal):
        return v if v.is_finite() and v >= _ZERO else None
    if isinstance(v, (int, float)):
        if isinstance(v, float) and not math.isfinite(v):
            return None
        d = Decimal(str(v))
        return d if d.is_finite() and d >= _ZERO else None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            d = Decimal(s)
        except InvalidOperation:
            return None
        return d if d.is_finite() and d >= _ZERO else None
    return None


def _units_per_request_dec(units: dict[str, Any], mix: dict[str, Any]) -> Decimal | None:
    """Exact weighted billing units per request for ``mix``; ``None`` on invalid weight or missing unit."""
    total = _ZERO
    for method, weight in (mix or {}).items():
        w = _dec(weight)
        if w is None:
            return None
        if w == _ZERO:
            continue
        field = MIX_UNIT_FIELDS.get(method, "")
        u = _dec(units.get(field)) if field else None
        if u is None:
            return None
        total += w * u
    return total


def units_per_request(units: dict[str, float | None], mix: dict[str, Any]) -> float | None:
    """Weighted billing units per request for ``mix``; ``None`` if any non-zero-weight method has no unit cost."""
    total = _units_per_request_dec(units, mix)
    return None if total is None else round(float(total), 4)


def monthly_usd(usd_per_1m: float | Decimal | None, units_per_req: float | Decimal | None,
                monthly_reqs_m: float | Decimal | None, free_units: float | Decimal | None,
                entry_base: float | Decimal | None) -> float | None:
    """Exact decimal monthly bill rounded half-up to cents; identical across Python, browser JS and CLI."""
    usd = _dec(usd_per_1m)
    upr = _dec(units_per_req)
    reqs = _dec(monthly_reqs_m)
    if usd is None or upr is None or reqs is None:
        return None
    free = _ZERO if free_units is None else _dec(free_units)
    base = _ZERO if entry_base is None else _dec(entry_base)
    if free is None or base is None:
        return None
    billable = max(_ZERO, reqs * _MILLION * upr - free)
    overage = (billable * usd) / _MILLION
    total = max(base, overage).quantize(_CENT, rounding=ROUND_HALF_UP)
    return float(total)


def _perf_index(lb: dict[str, Any]) -> dict[str, dict[str, Any]]:
    coverage = (lb.get("real_workload") or {}).get("chain_coverage") or {}
    out: dict[str, dict[str, Any]] = {}
    for row in lb.get("providers") or []:
        if not isinstance(row, dict) or not row.get("provider"):
            continue
        name = str(row["provider"])
        score = _num(row.get("score_6d"))
        score = _num(row.get("overall_score")) if score is None else score
        chains = row.get("chains_covered")
        if chains is None and isinstance(coverage.get(name), dict):
            chains = sum(1 for v in coverage[name].values() if v)
        perf = {"overall_score": None if score is None else round(score, 1),
                "global_hub_p50_ms": _num(row.get("global_hub_p50_ms")), "rank": row.get("rank"),
                "chains_covered": chains}
        for k in (name, row.get("slug")):
            if k:
                out.setdefault(_key(k), perf)
    return out


def _provider_entries(cfg: dict[str, Any], catalog: dict[str, Any]) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
    """(pricing_key, config row, catalog row) for every configured provider, then catalog-only extras."""
    seen: set[str] = set()
    out: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for p in cfg.get("providers") or []:
        if not isinstance(p, dict):
            continue
        pk = str(p.get("pricing_key") or p.get("slug") or p.get("name") or "").strip()
        if pk and pk not in seen:
            seen.add(pk)
            out.append((pk, p, catalog.get(pk) or {}))
    out += [(pk, {}, row) for pk, row in catalog.items() if pk not in seen and isinstance(row, dict)]
    return out


def compute_pricing_catalog(lb: dict[str, Any], cfg: dict[str, Any] | None = None,
                            workloads: dict[str, Any] | None = None) -> dict[str, Any]:
    if cfg is None or workloads is None:
        import site_config as sc
        cfg = sc.load_config() if cfg is None else cfg
        workloads = sc.load_workloads() if workloads is None else workloads
    pc = (workloads or {}).get("pricing_catalog") or {}
    mix = pc.get("standard_mix_weights") or dict(DEFAULT_MIX)
    presets = pc.get("workload_presets") or {}
    perf = _perf_index(lb or {})
    rows: list[dict[str, Any]] = []
    for pk, conf, price in _provider_entries(cfg or {}, pc.get("providers") or {}):
        name = str(conf.get("name") or pk)
        usd = _num(price.get("usd_per_1m_cu"))
        raw_paid = price.get("has_paid_tier")
        has_paid = bool(raw_paid) if isinstance(raw_paid, bool) else not (conf.get("paid_env_var") is None and usd == 0.0)
        raw_mu = price.get("method_units")
        mu: dict[str, Any] = raw_mu if isinstance(raw_mu, dict) else {}
        for top_k, mu_k in (("block_number_cu", "eth_blockNumber"), ("eth_call_cu", "eth_call"),
                            ("getlogs_cu_per_call", "eth_getLogs")):
            tv, mv = _num(price.get(top_k)), _num(mu.get(mu_k))
            if tv is not None and mv is not None and tv != mv:
                raise ValueError(f"pricing_catalog[{pk}]: {top_k}={tv} conflicts with method_units[{mu_k}]={mv}")
        call = _num(mu.get("eth_call")) if _num(mu.get("eth_call")) is not None else _num(price.get("eth_call_cu"))
        bn = _num(mu.get("eth_blockNumber")) if _num(mu.get("eth_blockNumber")) is not None else _num(price.get("block_number_cu"))
        logs = _num(mu.get("eth_getLogs")) if _num(mu.get("eth_getLogs")) is not None else _num(price.get("getlogs_cu_per_call"))
        mult = _num(price.get("archive_cu_multiplier"))
        archive = _mul(call, 1.0 if mult is None else mult)
        units = {"eth_call_cu": call, "block_number_cu": bn, "getlogs_cu_per_call": logs, "archive_cu": archive}
        eff_units = units_per_request(units, mix)
        free_units, base = _num(price.get("free_included_units")), _num(price.get("entry_base_usd_mo"))
        preset_bills = {key: (monthly_usd(usd, _units_per_request_dec(units, (p or {}).get("mix") or {}),
                                          _num((p or {}).get("monthly_reqs_m")), free_units, base) if has_paid else None)
                        for key, p in presets.items()}
        p_perf = perf.get(_key(name)) or perf.get(_key(conf.get("slug"))) or perf.get(_key(pk)) or {}
        pricing_url = conf.get("pricing_url")
        rows.append({
            "provider": name, "slug": conf.get("slug") or pk, "pricing_key": pk, "has_paid_tier": has_paid,
            "pricing_url": pricing_url if isinstance(pricing_url, str) and pricing_url.startswith("https://") else None,
            **{k: price.get(k) for k in PASSTHROUGH_FIELDS if k in price},
            "archive_cu": archive,
            "usd_per_1m_block_number": _mul(usd, bn), "usd_per_1m_eth_call": _mul(usd, call),
            "usd_per_1m_getlogs": _mul(usd, logs), "effective_units_per_req": eff_units,
            "effective_usd_per_1m_mix": _mul(usd, eff_units), "preset_monthly_usd": preset_bills,
            "overall_score": p_perf.get("overall_score"), "global_hub_p50_ms": p_perf.get("global_hub_p50_ms"),
            "rank": p_perf.get("rank"), "chains_covered": p_perf.get("chains_covered")})
    rows.sort(key=lambda r: (not r["has_paid_tier"], r["effective_usd_per_1m_mix"] is None, r["effective_usd_per_1m_mix"] or 0.0, r["provider"]))
    matrix = compute_method_matrix(rows, pc)
    out = {"schema_version": 1, "kind": "pricing_panorama",
           "snapshot_timestamp_utc": (lb or {}).get("snapshot_timestamp_utc"), "verified_at": pc.get("verified_at"),
           "standard_mix_weights": mix, "workload_presets": presets, "providers": rows, "disclosure": DISCLOSURE}
    if matrix is not None:
        out["method_matrix"] = matrix
    return out


def compute_method_matrix(rows: list[dict[str, Any]], pc: dict[str, Any] | None) -> dict[str, Any] | None:
    """Pure config-driven per-method pricing matrix (methods as rows, providers as columns)."""
    catalog = [m for m in ((pc or {}).get("method_catalog") or []) if isinstance(m, dict) and m.get("id")]
    if not catalog or not rows:
        return None
    groups = [{"id": str(g["id"]), "label": str(g.get("label") or g["id"])}
              for g in ((pc or {}).get("method_groups") or []) if isinstance(g, dict) and g.get("id")]
    provs = [{"key": r["pricing_key"], "provider": r["provider"], "slug": r["slug"],
              "billing_unit": r.get("billing_unit"), "usd_per_1m_cu": _num(r.get("usd_per_1m_cu")),
              "has_paid_tier": bool(r.get("has_paid_tier", True)), "verified": bool(r.get("verified"))} for r in rows]
    methods: list[dict[str, Any]] = []
    max_spread: dict[str, Any] | None = None
    max_mult: dict[str, Any] | None = None
    for m in catalog:
        mid = str(m["id"])
        mlabel = str(m.get("label") or mid)
        mgroup = str(m.get("group") or "other")
        cells: list[dict[str, Any]] = []
        paid_prices: list[float] = []
        for r in rows:
            paid = bool(r.get("has_paid_tier", True))
            raw_mu = r.get("method_units")
            mu: dict[str, Any] = raw_mu if isinstance(raw_mu, dict) else {}
            raw_ms = r.get("method_status")
            ms: dict[str, Any] = raw_ms if isinstance(raw_ms, dict) else {}
            units = _num(mu.get(mid))
            base_u = _num(mu.get("eth_blockNumber"))
            if base_u is None:
                base_u = _num(r.get("block_number_cu"))
            mult = round(units / base_u, 2) if (paid and units is not None and base_u is not None and base_u > 0) else None
            rate = _num(r.get("usd_per_1m_cu"))
            if not paid:
                usd_1m = 0.0 if units is not None else None
            else:
                usd_1m = _mul(rate, units)
                if usd_1m is not None and usd_1m > 0:
                    paid_prices.append(usd_1m)
            note = ms.get(mid)
            cells.append({
                "provider": r["provider"], "key": r["pricing_key"], "has_paid_tier": paid,
                "units": units, "usd_per_1m": usd_1m, "mult_vs_base": mult,
                "is_lowest_paid": False, "is_high_mult": False,
                "status_note": str(note) if note else None,
            })
            if paid and r.get("verified") is True and mult is not None and (max_mult is None or mult > max_mult["mult_vs_base"]):
                max_mult = {"method_id": mid, "method_label": mlabel, "provider": r["provider"],
                            "mult_vs_base": mult, "units": units, "billing_unit": r.get("billing_unit")}
        if len(paid_prices) >= 2:
            lo = min(paid_prices)
            hi = max(paid_prices)
            spread = round(hi / lo, 1) if lo > 0 else None
        else:
            lo = hi = spread = None
        for c in cells:
            if spread is not None and lo is not None and c["has_paid_tier"] and c["usd_per_1m"] is not None:
                if abs(c["usd_per_1m"] - lo) <= 1e-9:
                    c["is_lowest_paid"] = True
                elif lo > 0 and c["usd_per_1m"] >= lo * 10.0 - 1e-9:
                    c["is_high_mult"] = True
        if spread is not None and (max_spread is None or spread > max_spread["spread_x"]):
            max_spread = {"method_id": mid, "method_label": mlabel, "spread_x": spread,
                          "lowest_paid_usd": lo, "highest_paid_usd": hi}
        methods.append({
            "id": mid, "label": mlabel, "group": mgroup, "note": str(m.get("note") or ""),
            "lowest_paid_usd": lo, "highest_paid_usd": hi, "spread_x": spread, "cells": cells,
        })
    return {"groups": groups, "providers": provs, "methods": methods,
            "max_spread": max_spread, "max_multiplier": max_mult}


def _md(v: Any) -> str:
    return "-" if v is None or v == "" else str(v).replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def _usd(v: Any, digits: int = 4) -> str:
    n = _num(v)
    if n is None:
        return "-"
    return "$0" if n == 0 else "$" + f"{n:,.{digits}f}".rstrip("0").rstrip(".")


def _n(v: Any, unit: str = "") -> str:
    n = _num(v)
    return "-" if n is None else (f"{int(n):,}" if n.is_integer() else f"{n:,.1f}") + unit


def _mix_label(mix: dict[str, Any]) -> str:
    return " / ".join(f"{_md(k)} {_n((_num(w) or 0.0) * 100, '%')}" for k, w in (mix or {}).items())


def render_pricing_md(pricing_doc: dict[str, Any]) -> str:
    rows, presets = pricing_doc.get("providers") or [], pricing_doc.get("workload_presets") or {}
    lines = [f"# Web3 RPC Pricing Panorama (`{_md(pricing_doc.get('snapshot_timestamp_utc'))}`)", "",
             f"> verified_at=`{_md(pricing_doc.get('verified_at'))}` · standard mix: "
             f"{_mix_label(pricing_doc.get('standard_mix_weights') or {})}", "",
             f"_{_md(pricing_doc.get('disclosure'))}_", "",
             "## 1. Effective $/1M Requests (Standard Mix)", "",
             "| Provider | Billing Unit | $/1M Units | eth_blockNumber $/1M | eth_call $/1M | eth_getLogs $/1M | "
             "Units / Req (mix) | Effective $/1M Req (mix) | Entry Base $/mo | Verified | 6-Dim Score | Hub P50 | Rank |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|"]
    for r in rows:
        paid = r.get("has_paid_tier", True)
        pu = lambda v, d=4: "Public-only ($0, no SLA)" if not paid else _usd(v, d)  # noqa: E731
        lines.append(
            f"| **{_md(r.get('provider'))}** | {_md(r.get('billing_unit'))} | {pu(r.get('usd_per_1m_cu'))} | "
            f"{pu(r.get('usd_per_1m_block_number'))} | {pu(r.get('usd_per_1m_eth_call'))} | "
            f"{pu(r.get('usd_per_1m_getlogs'))} | {_n(r.get('effective_units_per_req'))} | "
            f"{pu(r.get('effective_usd_per_1m_mix'))} | {'No Paid SLA' if not paid else _usd(r.get('entry_base_usd_mo'), 2)} | "
            f"{'yes' if r.get('verified') else 'no'} | {_n(r.get('overall_score'))} | "
            f"{_n(r.get('global_hub_p50_ms'), ' ms')} | {'#' + str(r['rank']) if r.get('rank') is not None else '-'} |")
    mm = pricing_doc.get("method_matrix") if isinstance(pricing_doc.get("method_matrix"), dict) else None
    if mm and mm.get("methods") and mm.get("providers"):
        mp = mm["providers"]
        lines += ["", "## 2. Per-Method Pricing Matrix (USD per 1M Requests)", "",
                  "| Method | Group | Spread | " + " | ".join(_md(p.get("provider")) for p in mp) + " |",
                  "|---|---|---:|" + "|".join(["---:"] * len(mp)) + "|"]
        for m in mm["methods"]:
            sp = f"{_n(m.get('spread_x'))}x" if m.get("spread_x") is not None else "-"
            vals = []
            for c in m.get("cells") or []:
                if not c.get("has_paid_tier", True):
                    vals.append("Free ($0)" if c.get("units") is not None else (c.get("status_note") or "N/A"))
                elif c.get("usd_per_1m") is not None:
                    u = _n(c.get("units"))
                    vals.append(f"{_usd(c.get('usd_per_1m'), 2)} ({u})")
                elif c.get("units") is not None:
                    vals.append(f"Quote ({_n(c.get('units'))})")
                else:
                    vals.append(_md(c.get("status_note") or "-"))
            lines.append(f"| `{_md(m.get('label'))}` | {_md(m.get('group'))} | {sp} | " + " | ".join(vals) + " |")
    if presets:
        keys = list(presets)
        sec = "3" if mm else "2"
        lines += ["", f"## {sec}. Monthly Bill by Workload Scenario (estimated)", "",
                  "| Provider | " + " | ".join(
                      f"{_md((presets[k] or {}).get('label') or k)} ({_n((presets[k] or {}).get('monthly_reqs_m'))}M req/mo)"
                      for k in keys) + " |", "|---|" + "|".join(["---:"] * len(keys)) + "|"]
        lines += [f"| **{_md(r.get('provider'))}** | "
                  + " | ".join("No Paid SLA" if not r.get("has_paid_tier", True) else _usd((r.get("preset_monthly_usd") or {}).get(k), 2) for k in keys) + " |" for r in rows]
        lines += ["", "Scenario method mixes:", ""]
        lines += [f"- `{_md(k)}` {_md((presets[k] or {}).get('label') or k)}: {_mix_label((presets[k] or {}).get('mix') or {})}"
                  for k in keys]
    lines += ["", "## 3. Billing & Capability Panorama", "",
              "| Provider | Billing Model | Free Allowance | Free Rate Limit | Paid Rate Limit | getLogs Free Cap | "
              "Archive | WebSocket | Failed Requests | Onboarding | Verified At |",
              "|---|---|---|---|---|---|---|---|---|---|---|"]
    lines += [f"| **{_md(r.get('provider'))}** | " + " | ".join(_md(r.get(k)) for k in (
        "billing_model", "free_allowance", "free_rate_limit", "paid_rate_limit", "getlogs_free_cap", "archive_policy",
        "ws_policy", "failed_req_policy", "onboarding", "verified_at")) + " |" for r in rows]
    return "\n".join(lines).rstrip("\n") + "\n"
