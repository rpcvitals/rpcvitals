#!/usr/bin/env python3
"""Single owner for pairwise provider comparison enumeration, canonical ordering, and route generation.

Pure stdlib; depends only on ``site_config``. Eliminates reverse imports from HTML renderers into ``build_site``.
"""

from __future__ import annotations

import itertools
from typing import Any

import site_config as sc

COMPARE_TOP_N = 12


def _excluded_rows(lb: dict[str, Any]) -> list[dict[str, Any]]:
    raw = lb.get("excluded_providers")
    if isinstance(raw, list):
        return [r for r in raw if isinstance(r, dict) and r.get("provider")]
    if isinstance(raw, dict):
        out: list[dict[str, Any]] = []
        for name, info in raw.items():
            if isinstance(info, dict):
                out.append({"provider": str(name), **info})
            else:
                out.append({"provider": str(name), "reason": str(info)})
        return out
    return []


def top_pairs(lb: dict[str, Any], top_n: int = COMPARE_TOP_N) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """Top-N pairwise combinations plus every pair the dashboard links to (each row vs. its first rival)."""
    rows = lb.get("providers") or []
    pos = {id(r): i for i, r in enumerate(rows)}  # display order; unranked rows (rank=None) sort last
    pairs = list(itertools.combinations(rows[:top_n], 2))
    for row in rows:
        rival = next((r for r in rows if r.get("provider") != row.get("provider")), None)
        if rival is not None:
            pairs.append((rival, row) if pos[id(rival)] < pos[id(row)] else (row, rival))
    out: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for a, b in pairs:
        out.setdefault(sc.compare_slug(str(a.get("provider")), str(b.get("provider"))), (a, b))
    return list(out.values())


def all_pairs(lb: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """All pairwise combinations across benchmarked + commercial-only providers (never fabricates latency)."""
    base = top_pairs(lb)
    if sc.is_paid(lb.get("tier")):
        return base
    seen_names = {str(r.get("provider")) for r in (lb.get("providers") or []) if isinstance(r, dict)}
    extras = [
        {
            "provider": e["provider"],
            "slug": sc.slugify_provider(e["provider"]),
            "docs_url": e.get("docs_url"),
            "pricing_url": e.get("pricing_url"),
            "endpoint_kind": e.get("endpoint_kind"),
            "endpoint_note": e.get("endpoint_note"),
            "reason": e.get("reason"),
        }
        for e in _excluded_rows(lb)
        if e["provider"] not in seen_names
    ]
    all_rows = list(lb.get("providers") or []) + extras
    out: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
        sc.compare_slug(str(a.get("provider")), str(b.get("provider"))): (a, b) for a, b in base
    }
    for a, b in itertools.combinations(all_rows, 2):
        a, b = sc.canonical_pair(a, b)
        out.setdefault(sc.compare_slug(str(a.get("provider")), str(b.get("provider"))), (a, b))
    return list(out.values())
