#!/usr/bin/env python3
"""Vertical per-method RPC pricing matrix renderer (methods as rows, providers as columns).

Pure stdlib; zero hardcoded provider names or prices (NR-03). Designed for compact HTML/gzip
footprint (<= 28 KB page budget) and zero-layout-shift mode switching via CSS ``data-mode``.
"""

from __future__ import annotations

from typing import Any

import render_ai as ai
import render_html as rh


def _fmt_usd(v: float) -> str:
    if v == 0:
        return "$0"
    if v >= 100:
        return f"${v:,.0f}"
    return f"${v:,.2f}"


def _fmt_num(v: Any) -> str:
    n = ai.num(v)
    if n is None:
        return "-"
    return f"{int(n):,}" if float(n).is_integer() else f"{n:,.1f}"


def _fmt_x(v: Any) -> str:
    n = ai.num(v)
    if n is None:
        return ""
    return f"{int(round(n))}x" if n >= 10 or float(n).is_integer() else f"{n:.1f}x"


def _cell_html(c: dict[str, Any], unit_lbl: str) -> str:
    paid = bool(c.get("has_paid_tier", True))
    u = ai.num(c.get("units"))
    usd = ai.num(c.get("usd_per_1m"))
    note = str(c.get("status_note") or "").strip()
    cls = ["mc"]
    if c.get("is_lowest_paid"):
        cls.append("lo")
    elif c.get("is_high_mult"):
        cls.append("hi")
    elif not paid:
        cls.append("pub")
    if not paid:
        if u is None:
            return f"<td class='{' '.join(cls)}'><span class='na'>{rh.esc(note or 'N/A')}</span></td>"
        return f"<td class='{' '.join(cls)}'><b>Free</b><small>Public</small></td>"
    if usd is not None:
        u_txt = f"{_fmt_num(u)} {rh.esc(unit_lbl)}" if u is not None else "-"
        return f"<td class='{' '.join(cls)}'><b>{_fmt_usd(usd)}</b><small>{u_txt}</small></td>"
    if u is not None:
        mult = ai.num(c.get("mult_vs_base"))
        m_tag = f" ({_fmt_x(mult)})" if mult is not None and mult >= 4 else ""
        sub = f"{_fmt_num(u)} {rh.esc(unit_lbl)}{m_tag}"
        return f"<td class='{' '.join(cls)}'><b>Quote</b><small>{sub}</small></td>"
    return f"<td class='{' '.join(cls)}'><span class='na'>{rh.esc(note or '-')}</span></td>"


def _short_unit(unit: Any) -> str:
    s = str(unit or "").strip()
    low = s.lower()
    if "credit" in low:
        return "cr"
    if "none" in low or not s:
        return "Pub"
    return s


def render_method_matrix_section(pricing_doc: dict[str, Any], section_title: str = "2. Per-Method Pricing Matrix (15 RPC Methods)") -> str:
    mm = pricing_doc.get("method_matrix") if isinstance(pricing_doc.get("method_matrix"), dict) else None
    if not mm or not mm.get("methods") or not mm.get("providers"):
        return ""
    provs = mm["providers"]
    methods = mm["methods"]
    groups = mm.get("groups") or []
    ms = mm.get("max_spread") if isinstance(mm.get("max_spread"), dict) else None
    mx = mm.get("max_multiplier") if isinstance(mm.get("max_multiplier"), dict) else None

    # Dynamic neutral callout banner (Attention First Principles: dual data-driven anchors).
    bits: list[str] = []
    if ms and ai.num(ms.get("spread_x")) is not None:
        bits.append(
            f"<strong>Up to {_fmt_x(ms['spread_x'])} paid price spread</strong> on "
            f"<code>{rh.esc(ms.get('method_label') or ms.get('method_id'))}</code> "
            f"({_fmt_usd(float(ms['lowest_paid_usd']))} vs {_fmt_usd(float(ms['highest_paid_usd']))} / 1M)"
        )
    if mx and ai.num(mx.get("mult_vs_base")) is not None:
        bits.append(
            f"<strong>Up to {_fmt_x(mx['mult_vs_base'])} intra-provider weight jump</strong> on "
            f"<code>{rh.esc(mx.get('method_label') or mx.get('method_id'))}</code> "
            f"({rh.esc(mx.get('provider'))}: {_fmt_num(mx.get('units'))} {rh.esc(mx.get('billing_unit') or 'units')})"
        )
    callout = ("<p class='pm-callout'>" + " &middot; ".join(bits) +
               ". Green = lowest paid rate per row; amber = &ge;10x row minimum.</p>"
               if bits else "")

    # Controls: group filter pills + Effective $/1M vs Raw Units mode switch.
    counts: dict[str, int] = {}
    for m in methods:
        g = str(m.get("group") or "other")
        counts[g] = counts.get(g, 0) + 1
    f_btns = [f"<button class='pm-btn pm-f' type='button' data-g='all' aria-pressed='true'>All ({len(methods)})</button>"]
    for g in groups:
        gid = str(g.get("id") or "")
        if counts.get(gid):
            f_btns.append(
                f"<button class='pm-btn pm-f' type='button' data-g='{rh.esc(gid)}' aria-pressed='false'>"
                f"{rh.esc(g.get('label') or gid)} ({counts[gid]})</button>"
            )
    m_btns = (
        "<div class='pm-mode' role='group' aria-label='Display mode'>"
        "<button class='pm-btn pm-m' type='button' data-mode='usd' aria-pressed='true'>$/1M Reqs</button>"
        "<button class='pm-btn pm-m' type='button' data-mode='units' aria-pressed='false'>Raw Units</button>"
        "</div>"
    )
    controls = f"<div class='pm-bar'><div class='pm-filters' role='group' aria-label='Method group'>{''.join(f_btns)}</div>{m_btns}</div>"

    # Columns & header
    units_short = [_short_unit(p.get("billing_unit")) for p in provs]
    ths = ["<th class='l pm-k'>RPC Method &amp; Spread</th>"]
    for p, su in zip(provs, units_short):
        sub = "Public" if not p.get("has_paid_tier", True) else ("Quote" if ai.num(p.get("usd_per_1m_cu")) is None else f"${float(p['usd_per_1m_cu']):.2f}/1M {su}")
        ths.append(f"<th>{rh.esc(p.get('provider'))}<small>{rh.esc(sub)}</small></th>")

    # Body rows
    trs: list[str] = []
    for m in methods:
        gid = str(m.get("group") or "other")
        sp = ai.num(m.get("spread_x"))
        sp_tag = f" <span class='pm-sp{' hi' if sp >= 10 else ''}'>{_fmt_x(sp)}</span>" if sp is not None and sp >= 2 else ""
        cells_html = "".join(_cell_html(c, su) for c, su in zip(m.get("cells") or [], units_short))
        trs.append(
            f"<tr data-g='{rh.esc(gid)}'><td class='l pm-k'><code>{rh.esc(m.get('label') or m.get('id'))}</code>"
            f"{sp_tag}</td>{cells_html}</tr>"
        )

    cols = "<colgroup><col class='pm-ck'>" + "".join("<col class='pm-cp'>" for _ in provs) + "</colgroup>"
    tbl = (
        "<div class='pm-wrap' id='pm-wrap' data-mode='usd'>"
        f"{controls}"
        "<p class='scroll-hint' aria-hidden='true'>Swipe sideways to compare all providers &rarr;</p>"
        "<div class='tbl-wrap pm-scroll'><table class='pm-tbl' id='method-matrix'>"
        f"{cols}<thead><tr>{''.join(ths)}</tr></thead><tbody>{''.join(trs)}</tbody></table></div>"
        "<p class='note'>Unit weights come from each provider's published pricing schedule in "
        "<code>config/workloads.json</code>. Per-method USD rates exclude fixed monthly entry fees (see Section 3 TCO "
        "estimator below); Quote-only entries show published unit weights without fabricating USD rates (* marks a "
        "provider-specific simulation method); community public-only endpoints have no commercial SLA and are excluded "
        "from paid spread calculations.</p>"
        "</div>"
    )
    return rh._section(section_title, callout, tbl, attrs=" id='method-pricing-matrix'")
