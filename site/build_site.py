#!/usr/bin/env python3
"""Static site & AI-first artifact orchestrator: scores a snapshot against the neutral provider config SSOT and
materializes atomically (staging dir + swap) every page as a canonical directory route (``/``, ``/status/``,
``/providers/<slug>/``, ``/chains/<chain>/``, ``/compare/<a-vs-b>/``) plus 404, favicon, OG cards, robots.txt, sitemap.xml
(exactly the materialized routes), llms txt and api/v1 JSON/MD/JSONL (evidence whitelisted + sanitized). --paid-input
is published only under its own prefixes (api/v1/paid/..., paid/compare/...)."""

from __future__ import annotations

import argparse
import html
import functools
import importlib.util
import itertools
import json
import os
import pathlib
import re
import shutil
import sys
from typing import Any, Callable

SITE_DIR = pathlib.Path(__file__).resolve().parent
if str(SITE_DIR) not in sys.path:
    sys.path.insert(0, str(SITE_DIR))

import leaderboard  # noqa: E402  (also puts collector/ on sys.path)
import render_agent as ag  # noqa: E402
import render_ai as ai  # noqa: E402
import render_html as rh  # noqa: E402
import sanitizer  # noqa: E402


# Renderer modules landing on parallel branches; ``None`` until they exist (``_hook`` then uses fallbacks).
icons, charts, og_png = (importlib.import_module(n) if importlib.util.find_spec(n) else None for n in ("icons", "charts", "og_png"))
DEFAULT_CONFIG_PATH = leaderboard.DEFAULT_CONFIG_PATH
COMPARE_TOP_N = 12
# Only these evidence fields are ever published; anything else (URLs, headers, payloads, keys) is dropped.
EVIDENCE_FIELDS = frozenset({
    "schema_version", "kind", "ts_utc", "ts_epoch", "env", "tier", "tiers", "region", "region_id", "city", "country",
    "continent", "cloud_provider", "asn", "daemon_version", "ntp_offset_ms", "round", "provider", "chain", "method",
    "workload", "ok", "latency_ms", "p50_ms", "p95_ms", "p99_ms", "samples", "http_codes", "error", "block",
    "block_span", "est_1m_backfill_secs", "deltas_ms", "leader", "slot_timestamp", "metric", "value", "redacted", "source"})
EVIDENCE_SOURCES = ("probe_raw", "snapshot_reconstruction")
PREVIOUS_BUILD_MARKERS = ("index.html", "llms.txt")
# Internal links rewritten to the canonical directory routes / real API paths actually materialized below.
LINK_FIXES = (('href="/status.html"', 'href="/status/"'), ('href="/status"', 'href="/status/"'),
              ('"/api/v1/leaderboard-paid.json"', '"/api/v1/paid/leaderboard.json"'))
CANONICAL_RE = re.compile(r'(rel="canonical" href="|property="og:url" content=")[^"]*"')
FAVICON_FALLBACK = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" '
                    'fill="#121826"/><circle cx="16" cy="16" r="6" fill="#3987e5"/></svg>\n')


def _write(path: pathlib.Path, body: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(body, (bytes, bytearray)):
        path.write_bytes(bytes(body))
        return
    path.write_text(body if isinstance(body, str) else json.dumps(body, indent=2, ensure_ascii=False) + "\n", "utf-8")


def compare_pairs(lb: dict[str, Any], top_n: int = COMPARE_TOP_N) -> list[tuple[dict[str, Any], dict[str, Any]]]:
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
        out.setdefault(ai.compare_slug(str(a.get("provider")), str(b.get("provider"))), (a, b))
    return list(out.values())


def workloads_doc(lb: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1, "kind": "real_workload", "tier": lb.get("tier", "public"),
        "snapshot_timestamp_utc": lb.get("snapshot_timestamp_utc"), "generated_at_utc": lb.get("generated_at_utc"),
        **{k: lb.get(k) or {} for k in ("real_workload", "multichain_matrix", "pricing_usd_per_1m_cu")},
        "methodology": {
            "deep_archive": "Historical eth_getBalance / eth_call at fixed depths; success requires a JSON-RPC result.",
            "get_logs": "Largest accepted eth_getLogs block span; 1M-block backfill time and bill extrapolated from it.",
            "pricing": "Estimates from the PR-correctable pricing_catalog in config/workloads.json; null means unknown.",
        }, "disclosure": ai.DISCLOSURE, "stewardship_disclosure": ai.site_config(lb).get("stewardship_disclosure")}


def probes_doc(lb: dict[str, Any]) -> dict[str, Any]:
    probes = lb.get("probes_status") or []
    healthy = sum(1 for p in probes if str(p.get("status") or "").lower() in {"healthy", "ok", "up", "online"})
    return {"schema_version": 1, "kind": "probes", "snapshot_timestamp_utc": lb.get("snapshot_timestamp_utc"),
            "generated_at_utc": lb.get("generated_at_utc"), "hubs": ai.hubs_of(lb), "probes": probes, "healthy": healthy,
            "probe_policy": (lb.get("methodology") or {}).get("probe_policy"), "disclosure": ai.DISCLOSURE,
            "stewardship_disclosure": ai.site_config(lb).get("stewardship_disclosure")}


def sanitize_evidence_line(raw: str, tier: str, excluded: set[str]) -> dict[str, Any] | None:
    """One ``--evidence`` line -> whitelisted, sanitized record; ``None`` rejects it (bad JSON, wrong tier, residue)."""
    try:
        obj = json.loads(raw)
    except ValueError:
        return None
    if (not isinstance(obj, dict) or obj.get("provider") in excluded
            or obj.get("kind") != "heartbeat" and obj.get("tier") != tier):
        return None  # strict tier isolation: a tier's evidence file only ever carries that tier
    rec = sanitizer.sanitize_record({k: v for k, v in obj.items() if k in EVIDENCE_FIELDS})
    if isinstance(rec.get("deltas_ms"), dict):
        rec["deltas_ms"] = {k: v for k, v in rec["deltas_ms"].items() if k not in excluded}
    rec["source"] = rec.get("source") if rec.get("source") in EVIDENCE_SOURCES else "probe_raw"
    return None if sanitizer.contains_secret(json.dumps(rec, ensure_ascii=False)) else rec


def evidence_lines(lb: dict[str, Any], evidence: pathlib.Path | None) -> list[dict[str, Any]]:
    if evidence is None:
        return leaderboard.evidence_sample_lines(lb)  # every record carries source=snapshot_reconstruction
    excluded, tier = {str(e.get("provider")) for e in lb.get("excluded_providers") or []}, str(lb.get("tier", "public"))
    with evidence.open(encoding="utf-8") as fh:
        return [r for ln in fh if ln.strip() for r in (sanitize_evidence_line(ln, tier, excluded),) if r is not None]


def _hook(mod: Any, name: str, fallback: Callable[..., str], *args: Any) -> str:
    """Use a renderer's own ``name`` when that branch has landed, else the minimal clean fallback."""
    fn = getattr(mod, name, None)
    return fn(*args) if callable(fn) else fallback(*args)


def _fix_links(body: str) -> str:
    return functools.reduce(lambda text, fix: text.replace(*fix), LINK_FIXES, body)


def _page_out(root: pathlib.Path, lb: dict[str, Any], route: str, body: str) -> str:
    """Write ``route/index.html`` with canonical + og:url pinned to that exact directory route; returns the route."""
    url = html.escape(ai.site_config(lb)["site_origin"] + route)
    _write(root / route.strip("/") / "index.html", CANONICAL_RE.sub(lambda m: f'{m.group(1)}{url}"', _fix_links(body)))
    return route


def _fallback_list(lb: dict[str, Any], route: str, title: str, desc: str, items: list[tuple[str, str, str]]) -> str:
    lis = "".join("<li>" + (f'<a href="{rh.esc(href)}">{rh.esc(text)}</a>' if href else rh.esc(text))
                  + (f" — {rh.esc(note)}" if note else "") + "</li>" for text, href, note in items)
    body = "\n".join([rh._header(title, rh._snap(lb)), f"    <p>{rh.esc(desc)}</p><section><ul>{lis}</ul></section>"])
    return rh._page(f"{title} | {ai.site_config(lb)['brand_name']}", desc, route, body)


def _fallback_provider(lb: dict[str, Any], row: dict[str, Any], compares: list[str]) -> str:
    name, slug, m = str(row.get("provider")), str(row.get("slug")), ai.provider_meta(lb, row)
    facts = ([("Public ranking", "", f"not ranked — {row.get('endpoint_note') or row.get('reason') or ''}")]
             if row.get("endpoint_kind") in ("demo", "none") else
             [("Rank", "", f"{ai.rank_label(m)} ({m['rank_status']}), 6-dim {ai.fmt(ai.provider_score(row))}, coverage "
               f"{ai.fmt(m['coverage_pct'], '%')}, hub P50 {ai.fmt(row.get('global_hub_p50_ms'), ' ms')}")])
    facts += [("Documentation", row["docs_url"], "")] if row.get("docs_url") else []
    facts += [(c.strip("/").split("/")[-1], c, "") for c in compares if slug in c.strip("/").split("/")[-1].split("-vs-")]
    return _fallback_list(lb, f"/providers/{slug}/", f"{name} RPC Benchmark", f"Independent Web3 RPC benchmark of {name}.",
                          facts + [("All providers", "/providers/", "")])


def _fallback_chain(lb: dict[str, Any], chain: str, label: str) -> str:
    p50 = (lb.get("multichain_matrix") or {}).get(chain) or {}
    cov = (lb.get("real_workload") or {}).get("chain_coverage") or {}
    items = [(str(r.get("provider")), f"/providers/{r.get('slug')}/",
              f"P50 {ai.fmt(p50[r.get('provider')], ' ms')}" if r.get("provider") in p50 else
              "covered" if (cov.get(r.get("provider")) or {}).get(chain) else "not measured") for r in lb.get("providers") or []]
    return _fallback_list(lb, f"/chains/{chain}/", f"{label} RPC Benchmark",
                          f"Independent {label} RPC latency and coverage benchmark.", items + [("All chains", "/chains/", "")])


def _fallback_og(lb: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> str:
    text = rh.esc(f"{a.get('provider')} vs {b.get('provider')}")
    return ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630"><rect width="1200" height="630" fill="#121826"/>'
            f'<text x="80" y="320" fill="#c3c2b7" font-size="64" font-family="sans-serif">{text}</text><text x="80" y="410" '
            f'fill="#8fa1bd" font-size="32" font-family="sans-serif">{rh.esc(ai.site_config(lb)["brand_name"])}</text></svg>\n')


def all_compare_pairs(lb: dict[str, Any]) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """All pairwise combinations across benchmarked + commercial-only providers (never fabricates latency)."""
    base = compare_pairs(lb)
    if ai.is_paid(lb.get("tier")):
        return base
    seen_names = {str(r.get("provider")) for r in (lb.get("providers") or []) if isinstance(r, dict)}
    extras = [
        {"provider": e["provider"], "slug": ai.slugify_provider(e["provider"]), "docs_url": e.get("docs_url"),
         "pricing_url": e.get("pricing_url"), "endpoint_kind": e.get("endpoint_kind"),
         "endpoint_note": e.get("endpoint_note"), "reason": e.get("reason")}
        for e in ai.excluded_providers(lb) if e["provider"] not in seen_names
    ]
    all_rows = list(lb.get("providers") or []) + extras
    out: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {
        ai.compare_slug(str(a.get("provider")), str(b.get("provider"))): (a, b) for a, b in base
    }
    for a, b in itertools.combinations(all_rows, 2):
        a, b = ai.canonical_pair(a, b)
        out.setdefault(ai.compare_slug(str(a.get("provider")), str(b.get("provider"))), (a, b))
    return list(out.values())


def _write_compare(root: pathlib.Path, lb: dict[str, Any], pricing_doc: dict[str, Any] | None = None) -> list[str]:
    """Compare page, JSON, Markdown and OG card (PNG + SVG) at the tier's own ``ai.compare_*_path`` routes."""
    routes, tier, cfg = [], lb.get("tier"), ai.site_config(lb)
    pairs = all_compare_pairs(lb)
    for a, b in pairs:
        slug = ai.compare_slug(str(a.get("provider")), str(b.get("provider")))
        routes.append(_page_out(root, lb, ai.compare_html_path(tier, slug), rh.render_compare_html(lb, a, b, pairs=pairs)))
        _write(root / ai.compare_api_path(tier, slug).lstrip("/"), ai.render_compare_json(lb, a, b, pricing_doc=pricing_doc))
        md_api = f"api/v1/paid/compare/{slug}.md" if ai.is_paid(tier) else f"api/v1/compare/{slug}.md"
        _write(root / md_api, ag.render_compare_md(lb, a, b, pricing_doc=pricing_doc))
        _write(root / f"og{routes[-1].rstrip('/')}.svg", _hook(charts, "render_compare_og_svg", _fallback_og, lb, a, b))
        if og_png is not None and hasattr(og_png, "render_compare_og_png"):
            _write(root / f"og{routes[-1].rstrip('/')}.png", og_png.render_compare_og_png(cfg, a, b))
    return routes


def _compare_index(root: pathlib.Path, lb: dict[str, Any], routes: list[str]) -> str:
    """``/compare/`` hub (static href of the compare bar): Public-tier pairs only, never Paid routes."""
    items = [(r.strip("/").split("/")[-1].replace("-vs-", " vs "), r, "") for r in routes]
    return _page_out(root, lb, "/compare/", _hook(rh, "render_compare_index_html", lambda _: _fallback_list(
        lb, "/compare/", "Head-to-Head Web3 RPC Comparisons", "Independent Web3 RPC comparisons.", items), lb))


def _section(root: pathlib.Path, lb: dict[str, Any], base: str, title: str, entries: list, page: Callable) -> list[str]:
    """``/<base>/`` index + one ``/<base>/<key>/`` page per ``(key, label, page_arg)`` entry."""
    routes = [_page_out(root, lb, f"/{base}/{key}/", page(arg)) for key, _, arg in entries]
    items = [(label, route, "") for (_, label, _), route in zip(entries, routes)]
    index = _hook(rh, f"render_{base}_index_html", lambda _: _fallback_list(lb, f"/{base}/", title, title + ".", items), lb)
    return [_page_out(root, lb, f"/{base}/", index)] + routes


def _optional(name: str) -> Any:
    """Lazy import of a renderer that may land on a parallel branch; ``None`` keeps the build valid without it."""
    return importlib.import_module(name) if importlib.util.find_spec(name) else None


def _materialize(root: pathlib.Path, lb: dict[str, Any], paid_lb: dict[str, Any] | None,
                 evidence: pathlib.Path | None, workloads: dict[str, Any], prov_cfg: dict[str, Any] | None = None,
                 paid_evidence: pathlib.Path | None = None) -> None:
    md, wl_md = ai.render_leaderboard_md(lb), ai.render_workloads_md(lb)
    pricing_model, pricing_page = _optional("pricing_model"), _optional("render_pricing_page")
    citable_mod, benchmarks_mod, seo_mod = _optional("render_citable"), _optional("render_benchmarks"), _optional("render_seo_pages")
    pricing_doc = (pricing_model.compute_pricing_catalog(lb, cfg=prov_cfg, workloads=workloads)
                   if pricing_model is not None and hasattr(pricing_model, "compute_pricing_catalog") else None)
    citable_doc, stat_docs = (citable_mod.build_citable_bundle(lb, pricing_doc=pricing_doc)
                              if citable_mod is not None and hasattr(citable_mod, "build_citable_bundle") else (None, {}))
    paid_citable_doc, paid_stat_docs = (
        citable_mod.build_citable_bundle(paid_lb, pricing_doc=pricing_doc)
        if paid_lb is not None and citable_mod is not None and hasattr(citable_mod, "build_citable_bundle") else (None, {})
    )
    public_compares = _write_compare(root, lb, pricing_doc=pricing_doc)
    compares = public_compares + (_write_compare(root, paid_lb, pricing_doc=pricing_doc) if paid_lb is not None else [])
    provs = list(lb.get("providers") or []) + list(lb.get("excluded_providers") or [])
    # Objective chain catalog (config/workloads.json), else the chains present in the snapshot matrix.
    chains = [(str(c["chain"]), str(c.get("name") or c["chain"]))
              for c in workloads.get("multichain_catalog") or [] if c.get("chain")]
    chains = chains or [(c, c) for c in sorted(lb.get("multichain_matrix") or {})]
    pages = [_page_out(root, lb, "/", rh.render_index_html(lb, paid_lb=paid_lb)),
             _page_out(root, lb, "/status/", rh.render_status_html(lb)),
             _page_out(root, lb, "/methodology/", rh.render_methodology_html(lb)),
             _page_out(root, lb, "/real-workload/", rh.render_real_workload_html(lb))]
    if paid_lb is not None:
        paid_html = (seo_mod.render_paid_index_html(paid_lb)
                     if seo_mod is not None and hasattr(seo_mod, "render_paid_index_html")
                     else rh.render_index_html(paid_lb))
        pages.append(_page_out(root, paid_lb, "/paid/", paid_html))
    has_pricing_page = pricing_doc is not None and pricing_page is not None and hasattr(pricing_page, "render_pricing_html")
    if has_pricing_page:  # -> sitemap.xml + llms.txt via ``pages``
        pages.append(_page_out(root, lb, "/pricing/", pricing_page.render_pricing_html(lb, pricing_doc)))
    has_benchmarks = benchmarks_mod is not None and hasattr(benchmarks_mod, "BENCHMARK_SPECS")
    if has_benchmarks:
        pages.append(_page_out(root, lb, "/benchmarks/", benchmarks_mod.render_benchmarks_index_html(lb, pricing_doc, citable_doc)))
        for spec in benchmarks_mod.BENCHMARK_SPECS:
            slug = spec["slug"]
            pages.append(_page_out(root, lb, f"/benchmarks/{slug}/",
                                   benchmarks_mod.render_benchmark_html(lb, slug, pricing_doc, citable_doc, public_compares)))
            _write(root / "api" / "v1" / "benchmarks" / f"{slug}.md",
                   benchmarks_mod.render_benchmark_md(lb, slug, pricing_doc, citable_doc))
    pages += _section(root, lb, "providers", "Benchmarked Web3 RPC Providers",
                      [(str(r.get("slug")), str(r.get("provider")), r) for r in provs],
                      lambda r: _hook(rh, "render_provider_html", lambda *_: _fallback_provider(lb, r, compares), lb, r, public_compares))
    pages += _section(root, lb, "chains", "Benchmarked Chains", [(c, label, c) for c, label in chains],
                      lambda c: _hook(rh, "render_chain_html", lambda *_: _fallback_chain(lb, c, dict(chains)[c]), lb, c, public_compares))
    pages += [_compare_index(root, lb, public_compares)] + compares
    if og_png is not None:
        cfg = ai.site_config(lb)
        _write(root / "og" / "home.png", og_png.render_home_og_png(cfg, lb))
        if paid_lb is not None:
            _write(root / "og" / "paid.png", og_png.render_home_og_png(cfg, paid_lb))
        _write(root / "og" / "status.png", og_png.render_generic_og_png(cfg, "Third-Party Cloud Probe Fleet", "8 third-party cloud hubs, ASN & NTP drift", ["8 Hubs", "Multi-Region", "Open Telemetry"]))
        _write(root / "og" / "methodology.png", og_png.render_generic_og_png(cfg, "Benchmark Methodology", "6-dim scoring weights, NR-01..08 neutrality & verify", ["6-Dim Score", "Open Source", "NR-01..08"]))
        _write(root / "og" / "real-workload.png", og_png.render_generic_og_png(cfg, "Real-Workload Track", "Deep Archive, eth_getLogs 1M backfill & multi-chain", ["Deep Archive", "eth_getLogs", "Multi-Chain"]))
        _write(root / "og" / "providers.png", og_png.render_generic_og_png(cfg, "Web3 RPC Providers", f"{len(provs)} benchmarked endpoints under identical probes", ["Neutral", "Reproducible"]))
        _write(root / "og" / "chains.png", og_png.render_generic_og_png(cfg, "Web3 RPC by Chain", f"Measured P50 latency & support across {len(chains)} chains", ["Multi-Chain", "P50 Latency"]))
        _write(root / "og" / "compare.png", og_png.render_generic_og_png(cfg, "Head-to-Head Comparisons", f"{len(public_compares)} pairwise RPC benchmarks", ["Butterfly", "Dumbbell", "Open JSON"]))
        if has_pricing_page:
            _write(root / "og" / "pricing.png", og_png.render_generic_og_png(cfg, "Web3 RPC Pricing & TCO", "Effective $/1M requests, CU math, rate limits & monthly bills", ["Effective $/1M", "CU Math", "Full TCO"]))
        if has_benchmarks:
            _write(root / "og" / "benchmarks.png", og_png.render_generic_og_png(cfg, "Web3 RPC Benchmark Studies", "Single-metric cost, free-tier, getLogs & WS freshness studies", ["CC-BY-4.0", "Open Data", "Citable API"]))
            for spec in benchmarks_mod.BENCHMARK_SPECS:
                _write(root / "og" / "benchmarks" / f"{spec['slug']}.png",
                       og_png.render_generic_og_png(cfg, spec["short"], spec["og_sub"], ["Open Data", "CC-BY-4.0", "Reproducible"]))
        for r in provs:
            _write(root / "og" / "providers" / f"{rh.provider_slug(r)}.png", og_png.render_provider_og_png(cfg, r))
        p50_all = lb.get("multichain_matrix") or {}
        for c, label in chains:
            c_rows = [{"provider": r.get("provider"), "p50_ms": (p50_all.get(c) or {}).get(r.get("provider"))} for r in (lb.get("providers") or [])]
            _write(root / "og" / "chains" / f"{ai.slugify_provider(c)}.png", og_png.render_chain_og_png(cfg, label, c_rows))
    pricing_md = pricing_model.render_pricing_md(pricing_doc) if pricing_doc is not None and hasattr(pricing_model, "render_pricing_md") else ""
    _write(root / "llms.txt", ai.render_llms_txt(lb, pages, paid_lb is not None, pricing_doc=pricing_doc))
    _write(root / "llms-full.txt", ai.render_llms_full_txt(lb, md, wl_md, pages, paid_lb is not None, pricing_doc=pricing_doc, pricing_md=pricing_md))
    _write(root / ".well-known" / "mcp.json", ag.render_well_known_mcp(lb))
    _write(root / ".well-known" / "agent.json", ag.render_well_known_agent(lb))
    scfg = ai.site_config(lb)
    _write(root / ".well-known" / "security.txt",
           f"Contact: mailto:{scfg.get('ops_email') or 'ops@rpcvitals.com'}\n"
           f"Policy: {scfg['public_repo_url']}/blob/main/SECURITY.md\n"
           f"Canonical: {scfg['site_origin']}/.well-known/security.txt\n"
           "Preferred-Languages: en\n"
           "Expires: 2027-12-31T00:00:00Z\n")
    _write(root / "openapi.json", ag.render_openapi_json(lb))
    _write(root / "apis.json", ag.render_apis_json(lb))
    lb_out = ({k: v for k, v in lb.items() if k != "pricing_panorama"} | {"pricing_api_url": "/api/v1/pricing.json"}
              if pricing_doc is not None else lb)
    docs = {"leaderboard.json": lb_out, "leaderboard.md": md, "workloads.json": workloads_doc(lb), "workloads.md": wl_md,
            "probes.json": probes_doc(lb), "evidence/latest.jsonl": "".join(
                json.dumps(ln, ensure_ascii=False, sort_keys=True) + "\n" for ln in evidence_lines(lb, evidence))}
    if pricing_doc is not None:
        docs["pricing.json"] = {**pricing_doc, "stewardship_disclosure": scfg.get("stewardship_disclosure")}
        if pricing_md:
            docs["pricing.md"] = pricing_md
    if citable_doc is not None:
        _write(root / "api" / "citable.json", citable_doc)
        docs["citable.json"] = citable_doc
        for s_slug, s_doc in stat_docs.items():
            _write(root / "api" / "stat" / f"{s_slug}.json", s_doc)
            docs[f"stat/{s_slug}.json"] = s_doc
    if paid_lb is not None:
        paid_md = ai.render_leaderboard_md(paid_lb)
        paid_ev_txt = "".join(
            json.dumps(ln, ensure_ascii=False, sort_keys=True) + "\n" for ln in evidence_lines(paid_lb, paid_evidence)
        )
        paid_api = {
            "leaderboard.json": paid_lb, "leaderboard.md": paid_md,
            "workloads.json": workloads_doc(paid_lb), "evidence/latest.jsonl": paid_ev_txt,
        }
        if paid_citable_doc is not None:
            paid_api["citable.json"] = paid_citable_doc
            for s_slug, s_doc in paid_stat_docs.items():
                paid_api[f"stat/{s_slug}.json"] = s_doc
        for name, body in paid_api.items():
            docs[f"paid/{name}"] = body
            _write(root / "paid" / "api" / "v1" / name, body)
    for name, body in docs.items():
        _write(root / "api" / "v1" / name, body)
    _write(root / "404.html", _fix_links(_hook(rh, "render_404_html", lambda _lb: _fallback_list(
        _lb, "/404/", "404 — Page Not Found", "This page does not exist in the current snapshot.",
        [("Leaderboard", "/", ""), ("Probe status", "/status/", ""), ("llms.txt", "/llms.txt", "")]), lb)))
    _write(root / "favicon.svg", _hook(icons, "favicon_svg", lambda *_: FAVICON_FALLBACK))
    _write(root / "robots.txt", ai.render_robots_txt(lb))
    _write(root / "sitemap.xml", ai.render_sitemap_xml(lb, pages))
    _write(root / "_headers", ai.render_cf_headers())
    _write(root / "_redirects", ai.render_cf_redirects())


def _check_out_dir(out_dir: pathlib.Path) -> None:
    """Refuse to replace anything that is not empty and not a previous site build (e.g. ``--out .``)."""
    if SITE_DIR.is_relative_to(out_dir):
        raise ValueError(f"refusing to replace {out_dir}: it contains the repository")
    if out_dir.exists() and (not out_dir.is_dir() or any(out_dir.iterdir()) and not all(
            (out_dir / m).is_file() for m in PREVIOUS_BUILD_MARKERS)):
        raise ValueError(f"refusing to replace {out_dir}: not an empty dir or a previous site build")


def _load_lb(path: pathlib.Path, cfg: dict[str, Any], workloads: dict[str, Any], tier: str | None = None) -> dict[str, Any]:
    doc = leaderboard.load_json(path)
    return leaderboard.compute_leaderboard({**doc, "tier": tier or doc.get("tier")}, cfg=cfg, workloads=workloads)


def build_site(input_path: pathlib.Path, out_dir: pathlib.Path, config_path: pathlib.Path | None = None,
               paid_input: pathlib.Path | None = None, evidence: pathlib.Path | None = None,
               indexnow_key: str | None = None, paid_evidence: pathlib.Path | None = None) -> dict[str, Any]:
    cfg, workloads = leaderboard.load_config(config_path), leaderboard.load_workloads(config_path)
    lb = _load_lb(input_path, cfg, workloads)
    paid_lb = _load_lb(paid_input, cfg, workloads, tier="paid") if paid_input is not None else None
    _check_out_dir(out_dir := out_dir.resolve())
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    stage, old = (out_dir.parent / f".{out_dir.name}-{kind}-{os.getpid()}" for kind in ("staging", "old"))
    try:
        for d in (stage, old):
            shutil.rmtree(d, ignore_errors=True)
        _materialize(stage, lb, paid_lb, evidence, workloads, cfg, paid_evidence=paid_evidence)
        key = (indexnow_key if indexnow_key is not None else os.environ.get("RPCVITALS_INDEXNOW_KEY", "")).strip()
        if key:
            if not re.fullmatch(r"[A-Za-z0-9-]{8,128}", key):
                raise ValueError("invalid indexnow key: must be 8..128 chars of [A-Za-z0-9-]")
            _write(stage / f"{key}.txt", key + "\n")
        if out_dir.exists():
            out_dir.rename(old)
        try:
            stage.rename(out_dir)
        except OSError:
            if old.exists():
                old.rename(out_dir)  # roll back: the previous build keeps serving
            raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        shutil.rmtree(old, ignore_errors=True)
    return lb


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Materialize the static site & AI-first endpoints.")
    parser.add_argument("--input", required=True, help="Public-tier baseline / aggregator snapshot JSON.")
    parser.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Neutral provider config JSON.")
    parser.add_argument("--out", default="dist", help="Output directory, replaced atomically on success.")
    parser.add_argument("--paid-input", help="Optional Paid-tier snapshot JSON (published under strictly separate paths).")
    parser.add_argument("--paid-evidence", help="Optional Paid-tier evidence JSONL (strictly isolated to paid paths).")
    parser.add_argument("--evidence", help="Optional evidence JSONL; field-whitelisted and sanitized line by line.")
    parser.add_argument("--indexnow-key", default=None, help="Optional IndexNow key; writes <key>.txt into dist.")
    args = parser.parse_args(argv)
    opt = {k: pathlib.Path(v) if v else None for k, v in (
        ("paid_input", args.paid_input), ("paid_evidence", args.paid_evidence), ("evidence", args.evidence))}
    lb = build_site(pathlib.Path(args.input), pathlib.Path(args.out), pathlib.Path(args.config),
                    indexnow_key=args.indexnow_key, **opt)
    print(f"[ok] materialized {len(lb['providers'])} providers into {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
