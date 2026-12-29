"""High-density SEO landing pages (methodology, real-workload, provider, chain) and the home Schema.org @graph.

Every number comes from the published snapshot or the scoring / workload SSOT (no provider is hardcoded, NR-03).
Every FAQ answer is plain text rendered once into a visible ``<details class='faq-item'>`` and once into FAQPage
JSON-LD from the same string, so the visible text and the structured data can never drift apart.
No aggregateRating is ever emitted: ranks are measurements, not reviews.
"""

from __future__ import annotations

import functools
import json
import re
import statistics
from typing import Any

try:
    import render_ai as ai
    import page_shell as rh
    import site_config as sc
except ImportError:  # package-style import
    from . import page_shell as rh, render_ai as ai, site_config as sc  # type: ignore[no-redef]

import scoring  # noqa: E402  (collector/ is put on sys.path by render_ai)

TITLE_RANGE, DESC_RANGE = (35, 60), (115, 158)
# Neutral, always-true padding clauses used only when a data-driven description is too short.
_PADS = ("Same rules for every provider.", "Open data and reproducible.", "Real JSON-RPC POST probes.", "Independent third-party benchmark.")
_FILLER = "Open data, published anchors and identical rules for every benchmarked provider"
_DIM_INTENT = { "global_latency": "Real JSON-RPC POST round-trip per hub; responses carrying an error object count as failed.",
    "block_freshness": "Head-block arrival lag versus the first-seen block; exposes endpoints that serve cached heads.",
    "total_data_freshness": "Head lag plus RPC P95 of the same probe region: the full time from an on-chain fact to a usable response.",
    "method_consistency": "Balance across head, state, call, log and archive methods; catches head-only routing.",
    "reliability_ws": "Unavailability, JSON-RPC / HTTP error rate, P99/P50 jitter and WebSocket newHeads drops.",
    "efficiency_value": "Verified published effective $/1M Standard Mix requests, eth_getLogs $/1M and chain breadth."}
_NR = [("NR-01", "No internal infrastructure or private-repository traces in code, data or published pages."),
       ("NR-02", "Only objective, verifiable capability labels (WebSocket, Full History, getLogs span, measured P50/P95/P99) "
                 "are shown; internal routing or topology vocabulary is never published."),
       ("NR-03", "Zero hardcoded provider domains, URLs or privileged columns in collector or site code; every provider, hub "
                 "and method is driven by the public provider configuration and rendered by one uniform rule."),
       ("NR-04", "No selective publishing: release gates are objective (probe precision, tier isolation, reproducible "
                 "commands and redacted evidence), never a provider's position on the board."),
       ("NR-05", "Production probes run on mainstream third-party public clouds in eight cities and never inside any "
                 "benchmarked provider's own facility; Paid and Public tiers stay strictly separated."),
       ("NR-06", "No API keys, tokens or personal data are committed, printed or published; self-verify buttons pass "
                 "commands through a safe data attribute."),
       ("NR-07", "Ranking uses real JSON-RPC POST only (never HTTP OPTIONS); a response must be a JSON object with a result "
                 "and no error, so rate-limit or out-of-sync errors can never produce a fake fast time."),
       ("NR-08", "Independent brand domain, DNS account and public organization; methodology and disclosure are visible on "
                 "every page and every provider gets the same correction and test-key channel.")]

# ---------------------------------------------------------------- small helpers
def _cfg(lb: dict[str, Any], cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    return {**rh.site_cfg(lb), **{k: v for k, v in (cfg or {}).items() if isinstance(v, str) and v.strip()}}
def _cli_command(cfg: dict[str, Any]) -> str:
    spec = cfg.get("cli_npx_spec") or "github:rpcvitals/rpcvitals"
    return f"npx -y -p {spec} rpcvitals"
def _workloads_command(lb: dict[str, Any], cli: str, chain: str = "eth") -> str:
    matrix = lb.get("multichain_matrix") or {}
    return f"{cli} workloads" + (f" --chain {chain}" if isinstance(matrix.get(chain), dict) else "")
def _t(v: Any, unit: str = "", digits: int = 1, missing: str = "not measured yet") -> str:
    """Plain-text number for FAQ / description copy (never HTML)."""
    return missing if ai.num(v) is None else ai.fmt(v, unit, digits)
def _fit(parts: list[str], lo: int = DESC_RANGE[0], hi: int = DESC_RANGE[1]) -> str:
    """Greedy-join clauses into ``lo..hi`` chars: overflowing clauses are skipped, neutral padding only when short."""
    out = ""
    for p in parts:
        if len(cand := f"{out} {p}".strip()) <= hi:
            out = cand
        elif not out:  # first clause alone is too long: cut at a word boundary
            out = p[:hi - 1].rsplit(" ", 1)[0].rstrip(",;:") + "."
    for p in (*_PADS, *_FILLER.split()):
        if len(out) >= lo:
            break
        if len(cand := f"{out} {p}".strip()) <= hi:
            out = cand
    return out
def _title(brand: str, *cands: str) -> str:
    lo, hi = TITLE_RANGE
    for c in cands:
        if lo <= len(t := f"{c} — {brand}") <= hi:
            return t
    head = cands[0][: max(1, hi - len(brand) - 3)].rstrip()
    t = f"{head} — {brand}"
    return t if len(t) >= lo else f"{head} Web3 RPC Benchmark — {brand}"[:hi]
def _og(lb: dict[str, Any], path: str) -> str:
    return rh.site_cfg(lb)["site_origin"] + path
def _pre(*lines: str) -> str:
    return f"<pre class='cmd-preview' tabindex='0'><code>{rh.esc(chr(10).join(lines))}</code></pre>"
_NBSP_UNIT_RE = re.compile(r"(?<=\d) (?=(?:ms|blocks?|hubs?|CU|reqs?|requests?|days?|cities)\b)")
def _nbsp_units(text: str) -> str:
    return _NBSP_UNIT_RE.sub("&nbsp;", text)
def _p(text: str) -> str:
    return f"<p>{_nbsp_units(text)}</p>"
def _ul(items: list[str], cls: str = "") -> str:
    c = f" class='{cls}'" if cls else ""
    return f"<ul{c}>{''.join(f'<li>{i}</li>' for i in items)}</ul>"
def _faq(items: list[tuple[str, str]], title: str = "Frequently Asked Questions") -> tuple[str, list[dict[str, Any]]]:
    """Visible FAQ + FAQPage mainEntity built from the *same* plain-text strings."""
    html = "".join(f"<details class='faq-item'><summary>{rh.esc(q)}</summary><p>{_nbsp_units(rh.esc(a))}</p></details>" for q, a in items)
    ld = [{"@type": "Question", "name": q, "acceptedAnswer": {"@type": "Answer", "text": a}} for q, a in items]
    return f"<section class='faq' id='faq'><h2>{rh.esc(title)}</h2>{html}</section>", ld
@functools.lru_cache(maxsize=1)
def _wl_cfg() -> dict[str, Any]:
    try:
        data = json.loads((rh.ROOT / "config" / "workloads.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}
def _catalog(chain: str) -> dict[str, Any]:
    return next((c for c in _wl_cfg().get("multichain_catalog") or [] if isinstance(c, dict) and c.get("chain") == chain), {})
def _chain_name(chain: str) -> str:
    return str(_catalog(chain).get("name") or rh.chain_label(chain))
def _scoring_meta(lb: dict[str, Any]) -> dict[str, Any]:
    """Snapshot-published scoring parameters win; the scoring module is the fallback SSOT."""
    s = (lb.get("methodology") or {}).get("scoring") or {}
    return {"tier_weights": s.get("tier_weights") or scoring.TIER_WEIGHTS, "anchors": s.get("anchors") or scoring.ANCHORS,
            "prior": s.get("neutral_prior", scoring.NEUTRAL_PRIOR), "min_cov": s.get("min_rank_coverage", scoring.MIN_RANK_COVERAGE),
            "version": s.get("methodology_version") or scoring.METHODOLOGY_VERSION}
def _dims() -> list[tuple[str, str, str]]:
    """(scoring key, published label, snapshot score key) in the shared published order."""
    return [(sk, label, k) for sk, (k, label, _) in zip(scoring.DIMENSION_WEIGHTS, ai.DIMENSIONS)]
def _pct(w: Any) -> str:
    n = ai.num(w)
    return "-" if n is None else ai.fmt(n * 100, "%")
def _weights_text(lb: dict[str, Any]) -> str:
    paid = _scoring_meta(lb)["tier_weights"].get("paid") or scoring.DIMENSION_WEIGHTS
    return ", ".join(f"{label} {_pct(paid.get(sk))}" for sk, label, _ in _dims())
def _mode(lb: dict[str, Any]) -> str:
    return rh.human(ai.collection_mode(lb))
def _quorum_rule(lb: dict[str, Any]) -> str:
    return str(((lb.get("methodology") or {}).get("ranking_quorum") or {}).get("rule") or "")
def _hub_scope(lb: dict[str, Any]) -> str:
    return "Measured" if ai.ranking_paused(lb) else "Global"  # too few regions never add up to a global figure
def _rows(lb: dict[str, Any]) -> list[dict[str, Any]]:
    return list(lb.get("providers") or [])
def _provider_commands(lb: dict[str, Any], cli: str, slug: str = "") -> list[str]:
    """Use actual slugs from the snapshot so shell redirection syntax never appears in examples."""
    rows = _rows(lb)
    if not rows:
        return []
    target = slug or rh.provider_slug(next((r for r in rows if r.get("verify_curl")), rows[0]))
    rival = next((s for s in map(rh.provider_slug, rows) if s != target), None)
    commands = [f"{cli} verify {target}"]
    if rival:
        commands.append(f"{cli} compare {target} {rival}")
    return commands
def _snap_text(lb: dict[str, Any]) -> str:
    return rh.fmt_ts(lb.get("snapshot_timestamp_utc")) or "latest"
def _org_same_as(cfg: dict[str, Any]) -> list[str]:
    org = str(cfg.get("public_org") or "").strip()
    cdoi = sc.concept_doi(cfg)
    urls = [f"https://github.com/{org}" if org else "", str(cfg.get("public_repo_url") or "").strip(),
            str(cfg.get("npm_package_url") or "").strip(), str(cfg.get("pypi_package_url") or "").strip(),
            str(cfg.get("hf_dataset_url") or "").strip(), f"https://doi.org/{cdoi}" if cdoi else ""]
    return list(dict.fromkeys(u for u in urls if u))


def _dataset(lb: dict[str, Any], name: str, desc: str, path: str, extra_dist: tuple[tuple[str, str], ...] = ()) -> dict[str, Any]:
    cfg = rh.site_cfg(lb)
    o = cfg["site_origin"]
    dist = [("application/json", "/api/v1/leaderboard.json"), ("text/markdown", "/api/v1/leaderboard.md"),
            ("text/plain", "/llms.txt"), *extra_dist]
    doi = sc.concept_doi(cfg)
    hf_url = str(cfg.get("hf_dataset_url") or "").strip()
    same_as = [u for u in (f"https://doi.org/{doi}" if doi else "", hf_url) if u]
    ds: dict[str, Any] = {
        "@type": "Dataset", "name": name, "description": desc, "url": o + path,
        "license": str(cfg.get("data_license_url") or "https://creativecommons.org/licenses/by/4.0/"),
        "creator": {"@type": "Organization", "@id": o + "/#organization", "name": cfg["brand_name"], "url": o + "/"},
        "isAccessibleForFree": True,
        "temporalCoverage": lb.get("snapshot_timestamp_utc") or lb.get("observed_at"), "dateModified": lb.get("generated_at_utc"),
        "variableMeasured": [label for _, label, _ in ai.DIMENSIONS],
        "distribution": [{"@type": "DataDownload", "encodingFormat": f, "contentUrl": o + u} for f, u in dist],
    }
    if doi:
        ds["identifier"] = f"https://doi.org/{doi}"
    if same_as:
        ds["sameAs"] = same_as
    return ds
def _render(lb: dict[str, Any], *, title: str, desc: str, path: str, h1: str, meta: str, parts: list[str],
            trail: list[tuple[str, str]], faq: list[tuple[str, str]], dataset: dict[str, Any], og: str, current: str) -> str:
    faq_html, faq_ld = _faq(faq)
    ld = rh._ld_page(lb, trail[-1][0], path, desc, [("Leaderboard", "/")] + trail, (dataset, {"@type": "FAQPage", "mainEntity": faq_ld}))
    body = "\n".join([rh._header(h1, meta), *[p for p in parts if p], faq_html])
    return rh._page(title, desc, path, body, ld, lb=lb, og_image=_og(lb, og), current=current)
def _compares(lb: dict[str, Any], routes: list[str] | None) -> list[tuple[str, str, str]]:
    """Materialized same-tier compare pages as (slug_a, slug_b, href); links never point at a missing page."""
    if routes is None:
        routes = [ai.compare_html_path(lb.get("tier"), ai.compare_slug(str(a.get("provider")), str(b.get("provider"))))
                  for a, b in rh._pairs(lb)]
    prefix, out = ai.compare_html_path(lb.get("tier"), "x")[:-2], []
    for r in routes:
        slug = str(r).strip("/").split("/")[-1]
        if str(r).startswith(prefix) and slug.count("-vs-") == 1:
            sa, sb = slug.split("-vs-")
            out.append((sa, sb, str(r)))
    return out
def _cmp_text(lb: dict[str, Any], sa: str, sb: str) -> str:
    names = {ai.slugify_provider(str(r.get("provider"))): str(r.get("provider")) for r in _rows(lb)}
    return f"{names.get(sa, sa)} vs {names.get(sb, sb)}"
def _nav(links: list[tuple[str, str]], label: str) -> str:
    return (f"<nav class='pair-nav' aria-label='{rh.esc(label)}'>"
            + "".join(f'<a href="{rh.esc(h)}">{t}</a>' for h, t in links) + "</nav>") if links else ""

# ---------------------------------------------------------------- published pricing (lazy, optional pricing_model)
# label -> (flat keys, nested keys, money?, nested-dict filter); every value comes from the PR-correctable pricing SSOT.
_METHODS = ("eth_blockNumber", "eth_call", "eth_getLogs")
_MONEY_DICT = ("usd", "cost", "price", "per_1m")
_PRICE_FIELDS: dict[str, tuple[tuple[str, ...], tuple[str, ...], bool, tuple[str, ...]]] = {
    "Billing Model": (("billing_model", "billing", "billing_unit"), (), False, ()),
    "Nominal $/1M Unit": (("usd_per_1m_cu", "nominal_usd_per_1m_unit", "usd_per_1m_unit"), (), True, ()),
    "eth_blockNumber /1M": (("usd_per_1m_block_number", "eth_blockNumber_usd_per_1m"), ("eth_blockNumber",), True, _MONEY_DICT),
    "eth_call /1M": (("usd_per_1m_eth_call", "eth_call_usd_per_1m"), ("eth_call",), True, _MONEY_DICT),
    "eth_getLogs /1M": (("usd_per_1m_getlogs", "eth_getLogs_usd_per_1m"), ("eth_getLogs",), True, _MONEY_DICT),
    "Standard Mix /1M": (("effective_usd_per_1m_mix", "standard_mix_usd_per_1m", "effective_usd_per_1m"), ("standard", "standard_mix"), True, ("mix",)),
    "Entry Base Fee": (("entry_base_usd_mo", "entry_base_fee_usd", "entry_base_fee"), (), True, ()),
    "Free Tier": (("free_allowance", "free_tier", "free_tier_note"), (), False, ()),
    "Paid Rate Limit": (("paid_rate_limit", "rate_limit", "paid_rps"), (), False, ()),
    "Archive Policy": (("archive_policy",), (), False, ()),
    "Onboarding": (("onboarding", "onboarding_note"), (), False, ())}
_CMP_PRICE = ("Billing Model", "Nominal $/1M Unit", "eth_call /1M", "eth_getLogs /1M", "Standard Mix /1M", "Entry Base Fee",
              "Free Tier", "Paid Rate Limit")
_DETAIL_PRICE = ("Billing Model", "Nominal $/1M Unit", *(f"{m} /1M" for m in _METHODS), "Standard Mix /1M", "Entry Base Fee",
                 "Free Tier", "Paid Rate Limit", "Archive Policy", "Onboarding")
_PRICING_MEMO: list[Any] = [None, None]  # (snapshot object, catalog): one catalog per snapshot, not one per page
def _pricing_rows(lb: dict[str, Any]) -> list[dict[str, Any]]:
    if _PRICING_MEMO[0] is not lb:
        try:
            import pricing_model  # lazy + optional: absent module => no pricing blocks, pages stay valid
            doc = pricing_model.compute_pricing_catalog(lb)
        except (ImportError, TypeError, ValueError, KeyError, AttributeError, OSError):
            doc = None
        _PRICING_MEMO[:] = [lb, doc]
    doc = _PRICING_MEMO[1]
    src = doc if isinstance(doc, list) else next((doc[k] for k in ("providers", "rows", "catalog") if doc.get(k)), None) \
        if isinstance(doc, dict) else None
    if isinstance(src, dict):
        src = [{"slug": k, **v} for k, v in src.items() if isinstance(v, dict)]
    return [x for x in src or [] if isinstance(x, dict)]
def pricing_row(lb: dict[str, Any], r: dict[str, Any]) -> dict[str, Any] | None:
    """This provider's published-pricing row (matched by slug / name), or None when absent or empty."""
    keys = {rh.provider_slug(r), str(r.get("provider") or "").lower(), ai.slugify_provider(str(r.get("provider")))} - {""}
    row = next((x for x in _pricing_rows(lb) if keys & {str(x.get(k) or "").lower() for k in ("slug", "provider", "name", "id")}), None)
    return row if row is not None and any(_pval(row, f) is not None for f in _CMP_PRICE) else None
def _pval(row: dict[str, Any], label: str) -> Any:
    flat, nested, _, only = _PRICE_FIELDS[label]
    hit = next((row[k] for k in flat if row.get(k) not in (None, "")), None)
    for nk, nv in row.items() if hit is None and nested else ():
        if isinstance(nv, dict) and (not only or any(t in str(nk).lower() for t in only)):
            hit = next((nv[k] for k in nested if nv.get(k) not in (None, "")), None)
            if hit is not None:
                break
    if isinstance(hit, dict):
        hit = next((hit[k] for k in ("usd_per_1m", "effective_usd_per_1m", "usd") if hit.get(k) is not None), None)
    return hit
def _pcell(row: dict[str, Any] | None, label: str) -> str:
    v = None if row is None else _pval(row, label)
    n = None if isinstance(v, bool) else ai.num(v)
    if v is None or v == "":
        return rh.NA
    if isinstance(v, bool):
        return "yes" if v else "no"
    if n is not None:
        return ("$" + f"{n:,.4f}".rstrip("0").rstrip(".")) if _PRICE_FIELDS[label][2] else rh.esc(ai.fmt(n))
    if isinstance(v, (list, tuple)):
        return rh.esc(", ".join(str(x) for x in v))
    if isinstance(v, dict):
        return rh.esc("; ".join(f"{k}: {x}" for k, x in v.items()))
    return rh.esc(rh.human(v))
_PRICE_NOTE = ("Published list prices normalised by one identical, open formula for every provider; an estimate, not a measured "
               "bill. Corrections are welcome via pull request with a public pricing reference.")
def pricing_compare_section(lb: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> str:
    """Compare-page pricing & monthly TCO block; empty when neither provider has published pricing data."""
    pa, pb = pricing_row(lb, a), pricing_row(lb, b)
    if pa is None and pb is None:
        return ""
    trs = [f"<tr><td>{rh.esc(f)}</td><td>{_pcell(pa, f)}</td><td>{_pcell(pb, f)}</td></tr>" for f in _CMP_PRICE]
    pdoc = _PRICING_MEMO[1] if isinstance(_PRICING_MEMO[1], dict) else {}
    presets = pdoc.get("workload_presets") or {}
    for k, meta in presets.items():
        lbl = f"Est. Monthly — {(meta or {}).get('label') or k} ({ai.fmt((meta or {}).get('monthly_reqs_m'))}M/mo)"
        def _mb(p: dict[str, Any] | None) -> str:
            if not p:
                return rh.NA
            if not p.get("has_paid_tier", True):
                return "No Paid SLA"
            v = ai.num((p.get("preset_monthly_usd") or {}).get(k))
            return rh.NA if v is None else "$" + f"{v:,.2f}".rstrip("0").rstrip(".")
        trs.append(f"<tr><td>{rh.esc(lbl)}</td><td>{_mb(pa)}</td><td>{_mb(pb)}</td></tr>")
    n = len(_pricing_rows(lb))
    return rh._section("Published Pricing &amp; Monthly TCO Comparison",
                       rh._table(["Metric", rh.esc(a.get("provider")), rh.esc(b.get("provider"))], trs),
                       _p(f"{rh.esc(_PRICE_NOTE)} <a href=\"/pricing/\">Full {n}-provider TCO calculator &rarr;</a>"), rh.NA_FOOTNOTE)


def compare_answer_box(lb: dict[str, Any], a: dict[str, Any], b: dict[str, Any]) -> str:
    import render_agent as ag
    _pricing_rows(lb)
    pdoc = _PRICING_MEMO[1] if isinstance(_PRICING_MEMO[1], dict) else lb.get("pricing_panorama")
    return ag.render_answer_box_html(ag.answer_first_compare_summary(lb, a, b, pdoc), "Key Takeaway (Citation-Ready)")


def compare_faq_ld(lb: dict[str, Any], a: dict[str, Any], b: dict[str, Any], cj: dict[str, Any]) -> dict[str, Any]:
    na, nb = str(a.get("provider")), str(b.get("provider"))
    summary = cj.get("answer_summary") or f"Independent comparison of {na} vs {nb} on {rh.site_cfg(lb)['brand_name']}."
    scope_ans = (f"Both {na} and {nb} are measured on keyless public endpoints under identical JSON-RPC POST probes."
                 if cj.get("benchmark_scope") == "full_benchmark"
                 else f"One or both of {na} and {nb} do not publish a keyless production endpoint, so this page compares "
                      "verified published list pricing, CU weights, monthly TCO scenarios, and documented capabilities without "
                      "fabricating keyless latency.")
    _, faq_ld = _faq([
        (f"How do {na} and {nb} compare on effective Web3 RPC pricing?", summary),
        (f"Are {na} and {nb} benchmarked under the same keyless public latency probe?", scope_ans),
    ])
    return {"@type": "FAQPage", "mainEntity": faq_ld}


def render_compare_index_body(lb: dict[str, Any]) -> tuple[int, list[str]]:
    import itertools
    measured_rows = [r for r in (lb.get("providers") or []) if isinstance(r, dict) and r.get("provider")]
    measured_names = {str(r.get("provider")) for r in measured_rows}
    all_rows = list(measured_rows) + [
        {"provider": e["provider"], "slug": ai.slugify_provider(e["provider"]), "docs_url": e.get("docs_url"),
         "pricing_url": e.get("pricing_url"), "endpoint_kind": e.get("endpoint_kind")}
        for e in ai.excluded_providers(lb) if e["provider"] not in measured_names]
    seen: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    for a, b in itertools.combinations(all_rows, 2):
        a, b = ai.canonical_pair(a, b)
        seen.setdefault(ai.compare_slug(str(a.get("provider")), str(b.get("provider"))), (a, b))

    def _usd_short(v: Any) -> str:
        n = ai.num(v)
        return "-" if n is None else ("$0" if n == 0 else "$" + f"{n:,.2f}".rstrip("0").rstrip("."))

    def _p_mix(r: dict[str, Any]) -> str:
        pr = pricing_row(lb, r)
        if not pr:
            return "-"
        return "Public-only" if not pr.get("has_paid_tier", True) else (_usd_short(pr.get("effective_usd_per_1m_mix")) if pr.get("effective_usd_per_1m_mix") is not None else "Quote")

    def _p_logs(r: dict[str, Any]) -> str:
        pr = pricing_row(lb, r)
        if not pr:
            return "-"
        return "Public-only" if not pr.get("has_paid_tier", True) else (_usd_short(pr.get("usd_per_1m_getlogs")) if pr.get("usd_per_1m_getlogs") is not None else "Quote")

    blocks: list[str] = []
    # 1. Above-the-fold pricing visual (zero clicks required)
    try:
        import render_agent as ag
        import render_pricing_page as rpp
        pdoc = rpp._home_pricing_doc(lb)
        provs_sorted = sorted((p for p in (pdoc.get("providers") or []) if isinstance(p, dict) and p.get("provider")), key=rpp._order)
        if provs_sorted:
            summary = ag.answer_first_pricing_summary(pdoc)
            blocks.append(rh._section(
                "1. Effective Cost Snapshot (Standard Mix vs eth_getLogs $/1M)",
                ag.render_answer_box_html(summary, "Price Spread at a Glance"),
                f"<div class='chart-wrap'>{rpp.render_pricing_bars_svg(provs_sorted)}</div>",
                _p("Every commercial provider normalized under one open formula in <code>config/workloads.json</code>. "
                   "<a href='/pricing/'>Open 15-method pricing matrix &amp; TCO calculator &rarr;</a> &middot; "
                   "<a href='/benchmarks/rpc-cost/'>RPC Cost Study</a>"),
            ))
    except Exception:
        pass

    # 2. Above-the-fold spotlight head-to-head charts (#1 vs #2 by official rank, so none while the ranking is paused)
    if ai.ranking_paused(lb):
        blocks.append(rh._section("2. Global Ranking Status", _p(rh.esc(ai.ranking_notice(lb)))))
    elif len(measured_rows) >= 2 and rh.charts is not None:
        sa, sb = ai.canonical_pair(measured_rows[0], measured_rows[1])
        na, nb = str(sa.get("provider")), str(sb.get("provider"))
        slug_top = ai.compare_slug(na, nb)
        href_top = ai.compare_html_path(lb.get("tier"), slug_top)
        try:
            bfly_fn = getattr(rh.charts, "render_butterfly_svg", None)
            dumb_fn = getattr(rh.charts, "render_dumbbell_svg", None)
            if callable(bfly_fn) and callable(dumb_fn):
                eff_zero = any(k == "efficiency" and w == 0 for k, _, w in rh._tier_dims(lb))
                bfly = bfly_fn(sa, sb, public_tier=eff_zero) if rh._accepts_kw(bfly_fn, "public_tier") else bfly_fn(sa, sb)
                dumb = dumb_fn(ai.hubs_of(lb), sa, sb)
                legend = "<p class='legend'>" + "".join(
                    f"<span><span class='swatch sw-{k}'></span>{rh.esc(n)}</span>" for k, n in (("a", na), ("b", nb))) + "</p>"
                blocks.append(rh._section(
                    f"2. Spotlight Head-to-Head: {rh.esc(na)} vs {rh.esc(nb)}",
                    legend,
                    f"<div class='chart-wrap'><h3>6-Dim Score Butterfly</h3>{bfly}</div>",
                    f"<div class='chart-wrap'><h3>{len(ai.hubs_of(lb))}-City Latency Dumbbell</h3>{dumb}</div>",
                    _p(f"<a href='{rh.esc(href_top)}'>Open full {rh.esc(na)} vs {rh.esc(nb)} breakdown, Real-Workload &amp; Verify commands &rarr;</a>"),
                ))
        except Exception:
            pass

    # 3. Full Benchmark + Pricing Pairs (expanded at-a-glance table)
    full_trs: list[str] = []
    price_pairs: list[tuple[float, dict[str, Any], dict[str, Any], str]] = []
    for a, b in seen.values():
        na, nb = str(a.get("provider")), str(b.get("provider"))
        href, link = rh._pair_link(lb, a, b)
        if na in measured_names and nb in measured_names:
            full_trs.append(
                f"<tr><td class='l'>{link}</td>"
                f"<td>{rh._val(ai.provider_score(a))} vs {rh._val(ai.provider_score(b))}</td>"
                f"<td>{rh._val(a.get('global_hub_p50_ms'), ' ms')} vs {rh._val(b.get('global_hub_p50_ms'), ' ms')}</td>"
                f"<td>{rh.esc(_p_mix(a))} vs {rh.esc(_p_mix(b))}</td>"
                f"<td>{rh.esc(_p_logs(a))} vs {rh.esc(_p_logs(b))}</td>"
                f"<td class='l'><a href='{rh.esc(href)}'>Compare &rarr;</a></td></tr>"
            )
        else:
            pa, pb = pricing_row(lb, a), pricing_row(lb, b)
            ma = ai.num((pa or {}).get("effective_usd_per_1m_mix")) if (pa or {}).get("has_paid_tier", True) else None
            mb = ai.num((pb or {}).get("effective_usd_per_1m_mix")) if (pb or {}).get("has_paid_tier", True) else None
            spread = (max(ma, mb) / min(ma, mb)) if (ma and mb and min(ma, mb) > 0) else 0.0
            price_pairs.append((spread, a, b, link))

    blocks.append(rh._section(
        f"3. Full Benchmark + Pricing Pairs ({len(full_trs)})",
        _p("Both providers expose keyless public endpoints measured under identical third-party JSON-RPC POST probes, "
           "plus normalized commercial list pricing."),
        rh._table(["<th class='l'>Pair</th>", "6-Dim Score", "Hub P50", "Paid $/1M Mix", "eth_getLogs $/1M",
                   "<th class='l'>Detail</th>"], full_trs),
    ))

    # 4. Commercial Pricing & TCO Pairs: Top 6 largest price spreads visible, remainder expandable
    price_pairs.sort(key=lambda x: (-x[0], str(x[1].get("provider")), str(x[2].get("provider"))))
    if price_pairs:
        top_n = 6
        top_trs = []
        for spread, a, b, link in price_pairs[:top_n]:
            href, _ = rh._pair_link(lb, a, b)
            sp_lbl = f"{spread:.1f}x" if spread >= 1.05 else "-"
            top_trs.append(
                f"<tr><td class='l'>{link}</td>"
                f"<td>{rh.esc(_p_mix(a))} vs {rh.esc(_p_mix(b))}</td>"
                f"<td>{rh.esc(_p_logs(a))} vs {rh.esc(_p_logs(b))}</td>"
                f"<td>{rh.esc(sp_lbl)}</td>"
                f"<td class='l'><a href='{rh.esc(href)}'>Compare &rarr;</a></td></tr>"
            )
        rest = price_pairs[top_n:]
        more_html = (
            f"<details class='faq-item'><summary>Show {len(rest)} more commercial pricing &amp; TCO pairs "
            f"(all {len(price_pairs)} commercial combinations)</summary>"
            f"<ul>{''.join(f'<li>{lnk}</li>' for _, _, _, lnk in rest)}</ul></details>"
            if rest else ""
        )
        blocks.append(rh._section(
            f"4. Commercial Pricing &amp; TCO Pairs ({len(price_pairs)})",
            _p("One or both providers require an API key or expose demo endpoints only; keyless latency is never fabricated. "
               "Top price-spread pairs are expanded below; expand more pairs on demand."),
            rh._table(["<th class='l'>Pair</th>", "Standard Mix $/1M", "eth_getLogs $/1M", "Price Spread",
                       "<th class='l'>Detail</th>"], top_trs),
            more_html,
        ))
    return len(full_trs) + len(price_pairs), blocks
def _pricing_detail_section(lb: dict[str, Any], r: dict[str, Any]) -> str:
    row = pricing_row(lb, r)
    if row is None:
        return ""
    trs = [f"<tr><td>{rh.esc(f)}</td><td>{_pcell(row, f)}</td></tr>" for f in _DETAIL_PRICE]
    return rh._section("Published Pricing, CU Weights &amp; Rate Limits", rh._table(["Metric", "Value"], trs),
                       _p(f"{rh.esc(_PRICE_NOTE)} Official pricing: {rh._pricing_link(r, 'Pricing') or rh.NA} &middot; "
                          "<a href=\"/pricing/\">Full Pricing &amp; TCO Calculator &rarr;</a>"))

# ---------------------------------------------------------------- home
def render_home_faq_section(lb: dict[str, Any], cfg: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    cfg, sm, hubs = _cfg(lb, cfg), _scoring_meta(lb), ai.hubs_of(lb)
    o, cli = cfg["site_origin"], _cli_command(cfg)
    examples = _provider_commands(lb, cli)
    provider_hint = f" For a specific provider, run {' or '.join(examples)}." if examples else ""
    items = [ (f"How is the {cfg['brand_name']} 6-dim score calculated?",
         f"Each raw metric is mapped onto 0-100 between fixed, published best and worst anchors (log scale for latency and "
         f"cost). Dimension weights: {_weights_text(lb)}. Efficiency & Value uses verified published effective $/1M requests "
         f"and chain breadth across both tiers; quote-only and community public-only endpoints shrink to a fixed neutral prior of "
         f"{ai.fmt(sm['prior'])} instead of being renormalised away, a failed metric scores 0, and only providers with at least "
         f"{ai.fmt(ai.num(sm['min_cov']) * 100)}% measured coverage are ranked. {_quorum_rule(lb)}".rstrip()), ("Where do the probes run and what exactly do they measure?",
         f"The probe network covers {len(hubs) or 8} cities ({', '.join(hubs) or 'eight global hubs'}) on mainstream third-party "
         "public clouds, never inside any benchmarked provider's own facility. Every sample is a real JSON-RPC POST whose body "
         "must be a JSON object with a result and no error; HTTP OPTIONS is never used for ranking. "
         f"Current snapshot mode: {_mode(lb)}."), ("Are Paid and Public endpoints ranked together?",
         "No. Paid / Production and Public / Free tiers are separate views measured under identical request rates and are never "
         "mixed or cross-ranked. Providers without a keyless public endpoint, or with only a documentation demo endpoint, are "
         "listed as not ranked rather than scored."), ("How can I reproduce or challenge a result?",
         f"Run {cli} top to see the leaderboard.{provider_hint} You can also query the read-only Hosted "
         f"MCP endpoint at {o}/mcp, or download the redacted evidence at {o}/api/v1/evidence/latest.jsonl. Corrections are "
         f"welcome via pull request at {cfg['public_repo_url']}; Paid-tier test keys go privately to {cfg['contact_email']} "
         "(never in a public PR).")]
    return _faq(items)
def build_home_json_ld(lb: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    cfg = _cfg(lb, cfg)
    o, brand, repo = cfg["site_origin"], cfg["brand_name"], cfg["public_repo_url"]
    org, site, src_id = {"@id": o + "/#organization"}, {"@id": o + "/#website"}, {"@id": o + "/#source-code"}
    free = {"@type": "Offer", "price": "0", "priceCurrency": "USD"}
    ds = _dataset(lb, f"{brand} Global Web3 RPC Latency, Freshness & Real-Workload Leaderboard",
                  "Independent multi-region Web3 RPC benchmark: 6-dim composite score on fixed published anchors, real JSON-RPC "
                  "POST latency per hub, head freshness, method consistency, reliability and Real-Workload (deep archive, "
                  "eth_getLogs span, estimated 1M-block backfill) under identical rules for every provider.", "/",
                  (("application/json", "/api/v1/pricing.json"), ("application/json", "/api/v1/workloads.json"),
                   ("application/x-ndjson", "/api/v1/evidence/latest.jsonl")))
    ds.update({"@id": o + "/#dataset", "creator": org, "publisher": org, "isBasedOn": src_id})
    items = [{"@type": "ListItem", "position": i, "name": str(r.get("provider")), "url": o + rh.provider_path(r)}
             for i, r in enumerate(_rows(lb), 1)]
    _, faq_ld = render_home_faq_section(lb, cfg)
    cli_node: dict[str, Any] = {
        "@type": "SoftwareApplication", "@id": o + "/#cli", "name": cfg.get("cli_package") or "@rpcvitals/cli",
        "applicationCategory": "DeveloperApplication",
        "operatingSystem": "Windows, macOS, Linux (Node.js)", "url": repo, "license": f"{repo}/blob/main/LICENSE",
        "offers": free, "publisher": org,
        "description": f"Open-source {brand} command line: top, compare, pricing, recommend, workloads, probes, verify and evidence.",
    }
    if npm_url := str(cfg.get("npm_package_url") or "").strip():
        cli_node["downloadUrl"] = npm_url
    return {"@context": "https://schema.org", "@graph": [
        {"@type": "Organization", **org, "name": brand, "url": o + "/", "logo": o + "/favicon.svg",
         "sameAs": _org_same_as(cfg), "email": cfg["contact_email"]},
        {"@type": "WebSite", **site, "name": brand, "alternateName": cfg.get("tagline") or brand, "url": o + "/",
         "inLanguage": "en", "publisher": org},
        {"@type": "SoftwareSourceCode", **src_id, "name": f"{brand} Open-Source Benchmark Engine",
         "codeRepository": repo, "license": f"{repo}/blob/main/LICENSE",
         "programmingLanguage": ["Python", "JavaScript"], "creator": org}, ds,
        *([] if ai.ranking_paused(lb) else [{"@type": "ItemList", "@id": o + "/#providers", "name": f"{brand} {lb.get('tier', 'public')} tier providers "
         "(published leaderboard order; provisional rows follow ranked rows)", "numberOfItems": len(items),
         "itemListOrder": "https://schema.org/ItemListOrderAscending", "itemListElement": items}]),
        cli_node,
        {"@type": "SoftwareApplication", "@id": o + "/#mcp", "name": f"{brand} Hosted MCP (/mcp)",
         "applicationCategory": "DeveloperApplication", "operatingSystem": "Any (HTTPS, JSON-RPC 2.0)", "url": o + "/mcp",
         "offers": free, "publisher": org, "description": "Read-only Model Context Protocol endpoint exposing leaderboard, "
         "compare, pricing, recommend, Real-Workload and evidence tools plus Markdown resources; no writes."},
        {"@type": "WebAPI", "@id": o + "/#api", "name": f"{brand} Public Telemetry & Pricing API", "url": o + "/openapi.json",
         "documentation": o + "/llms.txt", "provider": org,
         "description": "Unauthenticated read-only JSON, Markdown, and OpenAPI 3.1 endpoints for Web3 RPC benchmarks and TCO."},
        {"@type": "FAQPage", "@id": o + "/#faq", "mainEntity": faq_ld}]}

# ---------------------------------------------------------------- /methodology/
def render_methodology_html(lb: dict[str, Any]) -> str:
    cfg, sm, hubs = rh.site_cfg(lb), _scoring_meta(lb), ai.hubs_of(lb)
    brand, o, cli, wl = cfg["brand_name"], cfg["site_origin"], _cli_command(cfg), _wl_cfg()
    tw = sm["tier_weights"]
    prior, min_cov = ai.fmt(sm["prior"]), ai.fmt(ai.num(sm["min_cov"]) * 100)
    preview = ai.is_baseline_preview(lb)
    scope = _p(f"{brand} measures what a production Web3 workload actually experiences: real JSON-RPC POST latency from "
               f"{len(hubs) or 8} third-party cloud hubs, head-block freshness, the total time from an on-chain fact to a usable "
               "response, consistency across read methods, reliability, and Real-Workload tasks such as deep archive reads and "
               f"wide eth_getLogs ranges. Methodology version <code>{rh.esc(sm['version'])}</code>; snapshot mode "
               f"<strong>{rh.esc(_mode(lb))}</strong>." + (" This snapshot is a baseline preview from a limited vantage set, not "
               "live multi-region cloud telemetry; numbers are replaced automatically once the full probe fleet reports." if preview else ""))
    dim_rows = [f"<tr><td><strong>{rh.esc(label)}</strong></td><td>{_pct((tw.get('paid') or {}).get(sk))}</td>"
                f"<td>{_pct((tw.get('public') or {}).get(sk))}</td><td class='l'>"
                + rh.esc(", ".join(f"{m} ({ai.fmt(w * 100)}%)" for m, w in scoring.SUB_WEIGHTS.get(sk, {}).items()))
                + f"</td><td class='l'>{rh.esc(_DIM_INTENT.get(sk, ''))}</td></tr>" for sk, label, _ in _dims()]
    anchor_rows = [f"<tr><td class='l'><code>{rh.esc(m)}</code></td><td>{rh.esc(ai.fmt(a[0], digits=4))}</td>"
                   f"<td>{rh.esc(ai.fmt(a[1], digits=4))}</td><td>{rh.esc(a[2])}</td></tr>" for m, a in sm["anchors"].items()]
    scoring_sec = rh._section( "1. 6-Dim Composite Score: Weights &amp; Formulas",
        _p("Six dimensions are combined with fixed, published weights. Both Paid and Public tiers apply the full 6-dimension "
           "composite weights shown below (Efficiency &amp; Value 10% uses each provider's published commercial list rate under "
           "identical rules)."),
        rh._table(["Dimension", "Paid Weight", "Public Weight", "<th class='l'>Sub-metrics (sub-weight)</th>",
                   "<th class='l'>What it catches</th>"], dim_rows),
        _p("Each raw metric is mapped onto 0-100 between a fixed best anchor (scores 100) and worst anchor (scores 0). Anchors "
           "never depend on which other providers are in the cohort, so one provider's result cannot move another's score."),
        _pre("anchor(x) = 100 * clamp((worst - x) / (worst - best), 0, 1)                      # linear metrics",
             "anchor(x) = 100 * clamp((log10 worst - log10 x) / (log10 worst - log10 best), 0, 1)  # log metrics",
             "c_d = (measured sub-weight of dimension d) / (total sub-weight of d)", "k_d = sum(sub_weight * anchor) / (total sub-weight of d)",
             f"D_d = k_d + (1 - c_d) * {prior}                                 # dimension score",
             "K = sum(w_d * k_d) / W      c = sum(w_d * c_d) / W        # W = sum of tier weights",
             f"overall = K + (1 - c) * {prior}    score_lo = K    score_hi = K + (1 - c) * 100"),
        _p(f"A metric the provider failed (timeout, error object or refusal) is a measurement and scores 0. A metric that was not "
           f"measured shrinks to the fixed neutral prior of {prior} instead of being renormalised away, which would reward low "
           f"coverage. The interval [score_lo, score_hi] bounds the unmeasured share. Only providers with at least {min_cov}% "
           "measured coverage are ranked; the rest are published as provisional. Ranks are competition ranks: equal scores "
           f"share a rank and names never break ties. {rh.esc(_quorum_rule(lb))} "
           + rh.esc(str(((lb.get("methodology") or {}).get("scoring") or {}).get("hub_failure") or ""))),
        rh._table(["<th class='l'>Metric</th>", "Best (100)", "Worst (0)", "Scale"], anchor_rows))
    probes = [p for p in lb.get("probes_status") or [] if isinstance(p, dict)]
    probe_rows = [f"<tr><td><strong>{rh.esc(p.get('city'))}</strong></td>" + "".join(
        f"<td class='l'>{rh.esc(p.get(k)) or rh.NA}</td>" for k in ("cloud", "region", "asn", "status")) + "</tr>" for p in probes]
    probe_sec = rh._section( f"2. Probe Network: {len(hubs) or 8}-City Third-Party Cloud",
        _p(f"Hubs: {rh.esc(', '.join(hubs) or 'eight global cities')}. Every production probe runs on a mainstream third-party "
           "public cloud and never inside any benchmarked provider's own facility. Cloud, region and ASN are published so anyone "
           "can verify vantage independence, and NTP drift is tracked to bound freshness timing error. Requests are paced at the "
           "same rate for every provider over a warm keep-alive connection and timed until the last response byte. Success "
           "requires HTTP 200 and a JSON object that contains a result and no error; the warmup request and every failure stay "
           "in the reliability denominator. Quantiles are exact over all pooled requests: P95 needs at least 20, P99 100."),
        rh._table(["City", "<th class='l'>Cloud</th>", "<th class='l'>Region</th>", "<th class='l'>ASN</th>",
                   "<th class='l'>Status</th>"], probe_rows) if probe_rows else "",
        _p("Live heartbeat and drift per probe: <a href='/status/'>/status/</a>."))
    gl = wl.get("getlogs_backfill") or {}
    ladder = ", ".join(ai.fmt(x) for x in gl.get("span_ladder") or []) or "10 to 10,000"
    depths = sorted({str(p.get("depth")) for ps in (wl.get("deep_archive_probes") or {}).values() for p in ps or []
                     if isinstance(p, dict) and p.get("depth")})
    rw_sec = rh._section( "3. Real-Workload Deterministic Verification",
        _p("Deep Archive probes read historical balances and contract calls at fixed block heights "
           f"({rh.esc(', '.join(d.replace('_', ' ') for d in depths) or 'near genesis, mid history and deep history')}). Each expected "
           "result is a deterministic on-chain fact cross-checked against at least two independent archive endpoints, and a depth "
           "only counts as supported when every probe matches and at least one expected value is non-zero, because all-zero "
           "answers cannot distinguish real archive state from an empty response."),
        _p(f"eth_getLogs is probed over a span ladder of {rh.esc(ladder)} blocks against a fixed contract and topic with known log "
           f"counts; the largest accepted span is used to extrapolate a {rh.esc(ai.fmt(gl.get('target_blocks') or 1_000_000))}-block "
           f"backfill. {rh.esc(ai.ESTIMATE_NOTE)} Full tables: <a href='/real-workload/'>/real-workload/</a>."))
    nr_sec = rh._section("4. Neutrality Constitution (NR-01 .. NR-08)", _p(
        "Eight rules are enforced automatically in continuous integration on code, configuration, documentation and every "
        "generated page; any violation blocks the release, with no exemption for business code."),
        "<ol>" + "".join(f"<li><strong>{rh.esc(k)}</strong> &mdash; {rh.esc(v)}</li>" for k, v in _NR) + "</ol>")
    stew_fn = getattr(ai, "stewardship_text", None)
    stew = str(stew_fn(cfg) or "").strip() if callable(stew_fn) else ""
    gov_sec = rh._section("5. Governance &amp; Stewardship Disclosure", _p(rh.esc(stew)), _p(
        "Stewardship never changes weights, anchors, probe rules or publishing gates: every provider, including any related "
        "party, is measured and ranked under the identical, published rules above.")) if stew and "sponsorship" not in stew.lower() else ""
    repro_sec = rh._section( f"{6 if gov_sec else 5}. Reproduce Every Number",
        _p("Everything on this site is generated from the same published snapshot. The open-source CLI and the read-only Hosted "
           "MCP endpoint return exactly the data rendered here, and the redacted evidence log allows full recomputation."),
        _pre(f"{cli} top --limit 10", *_provider_commands(lb, cli), _workloads_command(lb, cli),
             f"{cli} evidence --limit 10",
             f"curl -sS -H 'Content-Type: application/json' -d '{{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"tools/list\"}}' {o}/mcp"),
        _ul([f"<a href='{rh.esc(u)}'>{rh.esc(u)}</a> &mdash; {rh.esc(d)}" for u, d in ai.MACHINE_ENDPOINTS if "{" not in u][:10]),
        _p(rh.esc(ai.reproduce_text(cfg))))
    doi = sc.concept_doi(cfg)
    hf_url = str(cfg.get("hf_dataset_url") or "").strip()
    cite_items = [
        f"Data License: <strong>{rh.esc(cfg.get('data_license') or 'CC-BY-4.0')}</strong> (code under repository LICENSE; "
        "benchmark snapshots and citation APIs under CC-BY-4.0).",
        "Atomic Citation API: <a href='/api/citable.json'>/api/citable.json</a> and <code>/api/stat/&lt;slug&gt;.json</code> "
        "(pre-formatted headlines, quotes, sample sizes and UTC timestamps).",
        "Single-Metric Studies: <a href='/benchmarks/'>/benchmarks/</a> (cost, free-tier, eth_getLogs, and WS head freshness).",
        (f"Permanent Academic DOI: <a href='https://doi.org/{rh.esc(doi)}' rel='noopener'>https://doi.org/{rh.esc(doi)}</a>"
         if doi else f"Academic Citation: <a href='{rh.esc(cfg['public_repo_url'])}/blob/main/CITATION.cff' rel='noopener'>CITATION.cff</a> "
         f"and <a href='{rh.esc(cfg['public_repo_url'])}/blob/main/.zenodo.json' rel='noopener'>.zenodo.json</a> are maintained "
         "in the public repository for archival DOI minting."),
        *(["Open Parquet Dataset: <a href='" + rh.esc(hf_url) + "' rel='noopener'>" + rh.esc(hf_url) + "</a>"] if hf_url else []),
    ]
    cite_sec = rh._section(f"{7 if gov_sec else 6}. Open Data Citation &amp; Archival", _ul(cite_items))
    faq = [("Why are unmeasured metrics not simply ignored?",
            f"Ignoring missing data would raise the score of providers that were measured less. Instead every unmeasured metric "
            f"shrinks to the fixed neutral prior of {prior}, and the published score range shows how far the score could move once "
            "the metric is measured."), ("How does Efficiency & Value score providers without a published commercial list price?",
            "Commercial providers with verified list prices are scored on normalized effective USD per 1M Standard Mix requests, "
            "eth_getLogs $/1M and multi-chain coverage. Quote-only and community public-only endpoints (no paid SLA) shrink neutrally "
            "to the fixed prior of 50 rather than receiving an artificial $0 score."),
           ("Is the 1M-block backfill measured end to end?",
            "No. It is an estimated lower bound extrapolated from the largest accepted eth_getLogs span and published list prices. "
            "The span itself is measured against fixed contracts with known log counts."), ("Can a provider pay to change its position?",
            "No. Weights, anchors and probe rules are identical and public for every provider. Any provider or reader may file a "
            "correction or submit Paid-tier test keys through the public repository, handled under the same rules.")]
    desc = _fit([f"How {brand} scores Web3 RPC providers: 6-dim weights and formulas, {len(hubs) or 8}-city third-party probes,",
                 "Real-Workload checks and NR-01..08 neutrality.", "Reproducible via CLI and /mcp."])
    return _render(lb, title=_title(brand, "RPC Benchmark Methodology & 6-Dim Scoring", "RPC Benchmark Methodology"),
                   desc=desc, path="/methodology/", h1=f"{brand} Benchmark Methodology",
                   meta=(f"<span class='meta-item'>{rh._snap(lb)}</span>"
                         f"<span class='meta-item'>Version {rh.esc(sm['version'])}</span>"
                         "<span class='meta-item'><a href='/'>&larr; Leaderboard</a></span>"),
                   parts=[scope, scoring_sec, probe_sec, rw_sec, nr_sec, gov_sec, repro_sec, cite_sec], trail=[("Methodology", "/methodology/")],
                   faq=faq, dataset=_dataset(lb, f"{brand} scoring methodology and leaderboard snapshot", desc, "/methodology/"),
                   og="/og/methodology.png", current="")

# ---------------------------------------------------------------- /real-workload/
def _coverage_matrix(lb: dict[str, Any], provs: list[str]) -> str:
    chains, p50 = rh.all_chains(lb), lb.get("multichain_matrix") or {}
    if not chains or not provs:
        return ""
    def cell(p: str, c: str) -> str:
        v, s = ((p50.get(c) or {}).get(p)), rh._chain_support(lb, p, c)
        return (f"<td class='{rh.heat_class(v, 80, 250)}'{rh._dv(v)}>{rh._val(v, ' ms')}</td>" if s and ai.num(v) is not None
                else rh._support_cell(s))
    rows = [f"<tr><td><strong>{rh.esc(p)}</strong></td>{''.join(cell(p, c) for c in chains)}</tr>" for p in provs]
    head = ["Provider"] + [f"<a href='{rh.esc(rh.chain_path(c))}'>{rh.esc(_chain_name(c))}</a>" for c in chains]
    return rh._table(head, rows)
def render_real_workload_html(lb: dict[str, Any]) -> str:
    cfg, wl = rh.site_cfg(lb), _wl_cfg()
    brand, cli = cfg["brand_name"], _cli_command(cfg)
    rows, provs = _rows(lb), ai.workload_providers(lb) or [str(r.get("provider")) for r in _rows(lb)]
    by_name = {str(r.get("provider")): r for r in rows}
    cols = [("success_pct", "%"), ("samples", ""), ("oldest_block", ""), ("max_block_span", ""), ("requests_1m", ""),
            ("backfill_1m_seconds", " s")]
    trs = []
    for p in provs:
        w, r = ai.workload_for(lb, p), by_name.get(p, {"provider": p})
        trs.append(f"<tr><td>{rh._prov_cell(lb, r)}</td>" + "".join(f"<td{rh._dv(w.get(k))}>{rh._val(w.get(k), u)}</td>" for k, u in cols)
                   + f"<td{rh._dv(w.get('backfill_1m_usd'))}>{rh.NA if ai.num(w.get('backfill_1m_usd')) is None else rh._usd(w.get('backfill_1m_usd'))}"
                   f"</td><td{rh._dv(w.get('chains_covered'))}>{rh._val(w.get('chains_covered'))}</td></tr>")
    head = [rh._sort_th(h) for h in ("Provider", "Deep Archive Success", "Archive Samples", "Oldest Block OK", "getLogs Max Span",
                                     "Requests for 1M Blocks", "1M Backfill estimated (lower-bound)",
                                     "Backfill Bill estimated (lower-bound)", "Chains Covered")]
    da = [ai.workload_for(lb, p) for p in provs]
    archive_ok = sum(1 for w in da if (ai.num(w.get("success_pct")) or 0) >= 100)
    spans = [ai.num(w.get("max_block_span")) for w in da if ai.num(w.get("max_block_span")) is not None]
    gl = wl.get("getlogs_backfill") or {}
    intro = _p(f"The Real-Workload track runs the same heavy tasks against every benchmarked provider: deep historical state "
               "reads, wide eth_getLogs ranges and multi-chain head checks. These are the calls indexers, analytics pipelines, "
               f"wallets and AI agents depend on, and they fail far more often than a simple head-block request. "
               f"{archive_ok} of {len(provs)} providers passed every cross-checked deep archive probe in this snapshot; the largest "
               + (f"accepted eth_getLogs span was {ai.fmt(max(spans))} blocks." if spans
                  else "accepted eth_getLogs span has not been measured yet."))
    track = rh._section( "1. Deep Archive &amp; eth_getLogs Backfill", _p(rh.esc(ai.ESTIMATE_NOTE)), rh._filter("rw-table", "Filter providers"),
        rh._table(head, trs, "rw-table"),
        _p("Deep Archive success is the share of fixed-height probes whose answer matched the cross-checked on-chain fact. "
           "getLogs max span is the widest range in the ladder "
           f"({rh.esc(', '.join(ai.fmt(x) for x in gl.get('span_ladder') or []) or '10 to 10,000')}) that returned the expected log "
           "count; requests and time for a 1M-block backfill follow directly from that span."), rh.NA_FOOTNOTE)
    matrix = rh._section("2. Multi-Chain Coverage Matrix (measured head P50)", _p(
        "Each cell is the measured head P50 for that provider on that chain after an eth_chainId check confirmed the endpoint "
        "serves the expected chain; a dash means unsupported or not measured yet (hover for which)."),
        _coverage_matrix(lb, provs) or "<p class='empty'>No per-chain samples in this snapshot yet.</p>")
    end_hex = ((gl.get("chains") or {}).get("eth") or {}).get("end_block_hex") or "0x1312d00"
    repro = rh._section( "3. Reproduce a Real-Workload Probe",
        _p("Set <code>RPC_URL</code> to any endpoint you want to test. The commands below are identical for every provider; the "
           "full probe definitions, expected results and cross-check dates live in the public workload configuration."),
        _pre(_workloads_command(lb, cli),
             "curl -sS -H 'Content-Type: application/json' -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_getLogs\","
             f"\"params\":[{{\"fromBlock\":\"{end_hex}\",\"toBlock\":\"{end_hex}\"}}]}}' \"$RPC_URL\"",
             "curl -sS -H 'Content-Type: application/json' -d '{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_getBalance\","
             "\"params\":[\"0x0000000000000000000000000000000000000000\",\"0x10000\"]}' \"$RPC_URL\""),
        _p("Machine-readable: <a href='/api/v1/workloads.json'>/api/v1/workloads.json</a> &middot; "
           "<a href='/api/v1/workloads.md'>/api/v1/workloads.md</a> &middot; method notes on <a href='/methodology/'>/methodology/</a>."))
    cmp_links = [(h, rh.esc(_cmp_text(lb, a, b))) for a, b, h in _compares(lb, None)]
    related = rh._section("4. Related Benchmarks, Comparisons &amp; Chains",
                          _nav([("/benchmarks/getlogs-latency/", "eth_getLogs Span &amp; Cost"),
                                ("/benchmarks/ws-head-freshness/", "WS Head Freshness"),
                                ("/benchmarks/", "All Benchmark Studies"),
                                ("/api/citable.json", "Citable Stats JSON")], "Benchmarks"),
                          _nav(cmp_links, "Comparisons"),
                          _nav([(rh.chain_path(c), rh._chain_icon(c) + rh.esc(_chain_name(c))) for c in rh.all_chains(lb)], "Chains"),
                          _nav([(rh.provider_path(r), rh.esc(r.get("provider"))) for r in rows], "Providers"))
    faq = [("What does Deep Archive success measure?",
            "The share of fixed-height historical balance and contract-call probes whose answer matched a deterministic on-chain "
            "value cross-checked against at least two independent archive endpoints. A depth with only all-zero answers is "
            "reported as unverified, never as supported."), ("Is the 1M-block backfill time a real end-to-end run?",
            "No. It is an estimated lower bound extrapolated from the largest accepted eth_getLogs span (number of requests times "
            "measured latency) and, in the Paid tier, published list prices."), ("Why do some providers show a dash?",
            "A dash means the chain or method is unsupported, or was not measured in this snapshot. Every provider receives the "
            "same probes at the same rate; nothing is hidden or selectively published."), ("How often is the Real-Workload track refreshed?",
            "Workload probes are designed to run every 15 minutes from the third-party probe fleet, and the static pages are "
            f"re-rendered from each published snapshot. The current snapshot mode is {_mode(lb)}.")]
    desc = _fit([f"Real-Workload RPC benchmark of {len(provs)} providers: Deep Archive success, eth_getLogs max span, estimated "
                 "1M-block backfill time and cost, plus multi-chain coverage."])
    return _render(lb, title=_title(brand, "Real-Workload RPC Benchmark: Archive & getLogs", "Real-Workload RPC Benchmark"),
                   desc=desc, path="/real-workload/", h1="Real-Workload RPC Benchmark",
                   meta=(f"<span class='meta-item'>{rh._snap(lb)}</span>"
                         "<span class='meta-item'><a href='/methodology/'>Methodology</a></span>"
                         "<span class='meta-item'><a href='/'>&larr; Leaderboard</a></span>"),
                   parts=[intro, track, matrix, repro, related], trail=[("Real-Workload", "/real-workload/")], faq=faq,
                   dataset=_dataset(lb, f"{brand} Real-Workload benchmark", desc, "/real-workload/",
                                    (("application/json", "/api/v1/workloads.json"),)), og="/og/real-workload.png", current="/real-workload/")

# ---------------------------------------------------------------- /providers/<slug>/
def render_provider_detail_html(lb: dict[str, Any], prov: Any, compare_routes: list[str] | None = None) -> str:
    cfg, r = rh.site_cfg(lb), rh._find_row(lb, prov)
    brand, cli, o = cfg["brand_name"], _cli_command(cfg), cfg["site_origin"]
    name, slug, path = str(r.get("provider")), rh.provider_slug(r), rh.provider_path(r)
    m, scores, hubs_ms, hubs = ai.provider_meta(lb, r), r.get("scores") or {}, r.get("hubs_ms") or {}, ai.hubs_of(lb)
    ranked = name in {str(x.get("provider")) for x in _rows(lb)}
    excl = next((e for e in ai.excluded_providers(lb) if e["provider"].lower() == name.lower()), None)
    if excl and not ranked:
        name = excl["provider"]
    score, p50, w = ai.provider_score(r), r.get("global_hub_p50_ms"), ai.workload_for(lb, name)
    req_p95 = r.get("request_p95_ms")  # request-level tail; without one the card shows the slowest hub as just that
    tail = f"Request P95 {rh._val(req_p95, ' ms')}" if req_p95 is not None else f"Worst hub {rh._val(r.get('worst_hub_ms'), ' ms')}"
    tw = (_scoring_meta(lb)["tier_weights"].get(str(lb.get("tier") or "public")) or scoring.DIMENSION_WEIGHTS)
    eff, raw = r.get("effective_weights") or {}, r.get("dimension_scores") or {}
    kpis = "".join(rh._card(h, v, s) for h, v, s in [
        ("6-Dim Score", rh._val(score), f"{rh.esc(ai.rank_label(m))} &middot; range {rh.esc(ai.score_range(m))}"),
        (f"{_hub_scope(lb)} Hub P50", rh._val(p50, " ms"), f"Avg {rh._val(r.get('global_hub_avg_ms'), ' ms')} &middot; {tail}"),
        ("Total Data Freshness", rh._val(r.get("total_data_freshness_ms"), " ms"), f"Coverage {rh._val(m['coverage_pct'], '%')}"),
        ("Deep Archive", rh._val(w.get("success_pct"), "%"), f"getLogs span {rh._val(w.get('max_block_span'))}")])
    status = (_p(f"<strong>Not ranked in the {rh.esc(lb.get('tier', 'public'))} tier:</strong> {rh.esc(rh.human(excl['kind_label']))}"
                 f"{' &mdash; ' + rh.esc(rh.human(excl['reason'])) if excl['reason'] else ''}. Listed for transparency only.")
              if excl and not ranked else "")
    pricing_only = not ranked and bool(excl)
    intro = (_p(f"{rh.esc(name)} is tracked on {rh.esc(brand)} for verified commercial pricing, per-method unit weights, "
                f"rate limits and Paid-tier comparison. Because {rh.esc(name)} does not expose a production keyless public "
                f"endpoint ({rh.esc(rh.human(excl['kind_label']))}), it is not ranked in the keyless Public tier; verified "
                "commercial pricing and side-by-side provider comparisons appear below.") if pricing_only else
             _p(f"{rh.esc(name)} is benchmarked by {rh.esc(brand)} with exactly the same probes, request rate, anchors and weights as "
                f"every other provider. This page breaks its {rh.esc(lb.get('tier', 'public'))}-tier result into the six scoring "
                f"dimensions, the per-city latency seen from {len(hubs) or 8} third-party cloud hubs, the Real-Workload track and "
                f"chain support, with head-to-head links and a command you can run to verify the numbers yourself. Snapshot mode: "
                f"{rh.esc(_mode(lb))}; rank status: {rh.esc(m['rank_status'])}."))
    na_paid = "<span class='cell-na' title='Weighted 0% in Public tier'>N/A (Paid only)</span>"
    dim_rows = [(f"<tr><td>{rh.esc(label)}</td><td>{_pct(tw.get(sk))}</td><td>0%</td><td data-v=''>{na_paid}</td>"
                 f"<td>{rh.NA}</td></tr>") if ai.num(tw.get(sk)) == 0 else
                (f"<tr><td>{rh.esc(label)}</td><td>{_pct(tw.get(sk))}</td><td>{_pct(eff.get(sk))}</td>"
                 f"<td{rh._dv(scores.get(k))}>{rh._val(scores.get(k))}</td><td>{rh._val(raw.get(sk))}</td></tr>")
                for sk, label, k in _dims()]
    dim_sec = rh._section("6-Dim Score Breakdown", f"<div class='score-cell'>{rh._stack_svg(scores, lb)}</div>",
                          rh._table(["Dimension", "Tier Weight", "Effective Weight", "Score", "Unrounded"], dim_rows),
                          _p(f"Effective weight is the measured share of each tier weight; the remaining "
                             f"{_pct(eff.get('neutral_prior'))} is held at the neutral prior. See "
                             "<a href='/methodology/'>methodology</a> for anchors and formulas."))
    hub_vals = [(c, ai.num(hubs_ms.get(c))) for c in hubs]
    meas = [(c, v) for c, v in hub_vals if v is not None]
    best, worst = (min(meas, key=lambda x: x[1]), max(meas, key=lambda x: x[1])) if meas else (None, None)
    hub_rows = [f"<tr><td><strong>{rh.esc(c)}</strong></td><td class='{rh.heat_class(v)}'{rh._dv(v)}>{rh._val(v, ' ms')}</td></tr>"
                for c, v in hub_vals]
    hub_sec = rh._section(f"{len(hubs)}-Hub Real POST Latency", rh._table([rh._sort_th("Hub City"), rh._sort_th("P50")], hub_rows),
                          _p("Green &le;20 ms, yellow &le;80 ms, red &gt;80 ms. Each value is a real JSON-RPC POST whose response "
                             "carried a result and no error.")) if hubs else ""
    wl_rows = [f"<tr><td>{rh.esc(lbl)}</td><td{rh._dv(w.get(k))}>{rh._val(w.get(k), u)}</td></tr>" for k, lbl, u in (
        ("success_pct", "Deep Archive Success", "%"), ("samples", "Archive Probes", ""), ("oldest_block", "Oldest Block OK", ""),
        ("p50_ms", "Archive Read P50", " ms"), ("max_block_span", "eth_getLogs Max Span", ""),
        ("requests_1m", "Requests for 1M Blocks (estimated)", ""),
        ("backfill_1m_seconds", "1M Backfill estimated (lower-bound)", " s"), ("chains_covered", "Chains Covered", ""))]
    wl_sec = rh._section("Real-Workload Detail", rh._table(["Metric", "Value"], wl_rows), _p(rh.esc(ai.ESTIMATE_NOTE)),
                         _p("All providers side by side: <a href='/real-workload/'>/real-workload/</a>."))
    p50m = lb.get("multichain_matrix") or {}
    chain_rows = [f"<tr><td>{rh._chain_icon(c)}<a href='{rh.esc(rh.chain_path(c))}'>{rh.esc(_chain_name(c))}</a></td>"
                  f"{rh._support_cell(rh._chain_support(lb, name, c))}<td>{rh._val((p50m.get(c) or {}).get(name), ' ms')}</td></tr>"
                  for c in rh.all_chains(lb)]
    chain_sec = rh._section("Supported Chains", rh._table(["Chain", "Supported", "Head P50"], chain_rows)) if chain_rows else ""
    mine = {(a, b): h for a, b, h in _compares(lb, compare_routes) if ai.slugify_provider(name) in (a, b)}
    vs_rows = []
    for x in (x for x in _rows(lb) if str(x.get("provider")) != name):
        pair = tuple(sorted((ai.slugify_provider(name), ai.slugify_provider(str(x.get("provider"))))))
        href = mine.get(pair)  # type: ignore[call-overload]
        link = (f'<a href="{rh.esc(href)}">{rh.esc(name)} vs {rh.esc(x.get("provider"))}</a>' if href
                else f'<a href="{rh.esc(rh.provider_path(x))}">{rh.esc(x.get("provider"))} detail</a>')
        vs_rows.append(f"<tr><td>{rh._prov_cell(lb, x)}</td><td>{rh._val(ai.provider_score(x))}</td>"
                       f"<td>{rh._val(x.get('global_hub_p50_ms'), ' ms')}</td><td class='l'>{link}</td></tr>")
    vs_sec = rh._section("Head-to-Head With Every Other Provider", rh._table(
        ["Provider", "6-Dim Score", f"{_hub_scope(lb)} P50", "<th class='l'>Comparison</th>"], vs_rows)) if vs_rows else ""
    cmd = r.get("verify_curl")
    examples = _provider_commands(lb, cli, slug) if ranked else [f"{cli} pricing"]
    verify_sec = rh._section("Verify Locally",
        _p("Sends one probe request; the response must contain a result and no error. Its <code>time_total</code> includes "
           "DNS, TCP and TLS setup, so it reads higher than the ranked samples, which are timed on a warm connection.") if cmd else "",
        _pre(cmd) if cmd else "", _p(rh._verify_btn(cmd)) if cmd else "", _pre(*examples, f"{cli} top --limit 10"),
        _p(f"Raw samples: <a href='/api/v1/evidence/latest.jsonl'>evidence JSONL</a> &middot; official docs: "
           f"{rh._docs_link(r, 'Official Docs') or rh.NA} &middot; official pricing: {rh._pricing_link(r, 'Pricing') or rh.NA} "
           f"&middot; <a href='{rh.esc(cfg['public_repo_url'])}/issues/new?template=challenge-benchmark.yml' rel='noopener'>Challenge or correct on GitHub</a>"),
        rh.NA_FOOTNOTE)
    hub_txt = (f"{_hub_scope(lb)} hub P50 is {_t(p50, ' ms')}, average {_t(r.get('global_hub_avg_ms'), ' ms')} and request-level P95 "
               f"{_t(req_p95, ' ms')}" + (f"; fastest hub {best[0]} at {ai.fmt(best[1], ' ms')}, slowest hub "
                                          f"{worst[0]} at {ai.fmt(worst[1], ' ms')}" if best and worst else ""))
    faq = [(f"What is {name}'s {brand} 6-dim score?",
            (f"In the {_snap_text(lb)} snapshot {name} scores {ai.fmt(score)} out of 100 (rank {ai.rank_label(m)}, status "
             f"{m['rank_status']}), with a score range of {ai.score_range(m)} and {_t(m['coverage_pct'], '%')} measured coverage."
             if score is not None else f"{name} has no measured score in the {_snap_text(lb)} snapshot"
             + (f" ({rh.human(excl['kind_label'])}), so it is listed for transparency and not ranked." if excl else "."))
            + (f" {ai.ranking_notice(lb)}" if ranked and ai.ranking_paused(lb) else "")
            + " The same anchors and weights apply to every provider."), (f"How fast is {name} across the {len(hubs) or 8} probe hubs?",
            f"{hub_txt}. Latency is measured with real JSON-RPC POST requests whose responses must carry a result and no error."),
           (f"Does {name} serve deep archive state and wide eth_getLogs ranges?",
            f"Deep Archive success is {_t(w.get('success_pct'), '%')} over {_t(w.get('samples'))} cross-checked probes; the largest "
            + (f"accepted eth_getLogs span is {_t(w.get('max_block_span'))} blocks" if ai.num(w.get("max_block_span")) is not None
               else "accepted eth_getLogs span is not measured yet")
            + f" and the estimated (lower-bound) 1M-block backfill time is {_t(w.get('backfill_1m_seconds'), ' s')}."), (f"How can I verify {name}'s results myself?",
            f"Run {' or '.join(examples)}. You can also recompute the results from the redacted evidence at "
            f"{o}/api/v1/evidence/latest.jsonl." if ranked else
            f"Run {cli} pricing to compare the published rates with the provider's pricing page.")]
    desc = _fit([f"{name} RPC benchmark: 6-dim score {ai.fmt(score)}/100, global P50 {_t(p50, ' ms')} across {len(hubs) or 8} "
                 f"third-party cloud hubs, freshness {_t(r.get('total_data_freshness_ms'), ' ms')}.", "Deep archive and chains."]
                if score is not None else [f"{name} Web3 RPC benchmark page: not scored in the {lb.get('tier', 'public')} tier of this snapshot"
                 + (f" ({rh.human(excl['kind_label'])})." if excl else "."), "Chain coverage, docs and verification steps."])
    meta = (f"<span class='meta-item'>{rh._snap(lb)}</span>"
            f"<span class='meta-item'>{rh._docs_link(r, 'Official Docs') or 'Official Docs: ' + rh.NA}</span>"
            f"<span class='meta-item'>{rh._pricing_link(r, 'Pricing') or 'Pricing: ' + rh.NA}</span>"
            "<span class='meta-item'><a href='/providers/'>&larr; All providers</a></span>")
    pricing_sec = _pricing_detail_section(lb, r)
    parts = ([status, intro, pricing_sec, chain_sec, vs_sec, verify_sec] if pricing_only
             else [status, f"<div class='kpis'>{kpis}</div>", intro, dim_sec, hub_sec, wl_sec, pricing_sec, chain_sec, vs_sec, verify_sec])
    title = (_title(brand, f"{name} RPC Pricing & Capabilities", f"{name} RPC Pricing", f"{name} RPC") if pricing_only
             else _title(brand, f"{name} RPC Benchmark & Latency", f"{name} RPC Benchmark", f"{name} RPC Latency"))
    return _render(lb, title=title, desc=desc, path=path, h1=f"{name} RPC Pricing & Capabilities" if pricing_only else f"{name} RPC Benchmark",
                   meta=meta, parts=parts, trail=[("Providers", "/providers/"), (name, path)], faq=faq,
                   dataset=_dataset(lb, f"{name} Web3 RPC benchmark ({brand})", desc, path), og=f"/og/providers/{slug}.png",
                   current="/providers/")

# ---------------------------------------------------------------- /chains/<chain>/
def _indef_article(word: str) -> str:
    """English indefinite article by first letter: 'an' before a vowel letter, otherwise 'a'."""
    first = str(word).strip()[:1].lower()
    return "an" if first and first in "aeiou" else "a"
def render_chain_detail_html(lb: dict[str, Any], chain: str, compare_routes: list[str] | None = None) -> str:
    cfg, chain = rh.site_cfg(lb), str(chain)
    brand, cli = cfg["brand_name"], _cli_command(cfg)
    label, path, cat, chains = _chain_name(chain), rh.chain_path(chain), _catalog(chain), rh.all_chains(lb)
    p50 = (lb.get("multichain_matrix") or {}).get(chain) or {}
    rows = _rows(lb)
    def v(r: dict[str, Any]) -> float | None:
        return ai.num(p50.get(r.get("provider")))
    paused = ai.ranking_paused(lb)  # leaderboard order is alphabetical then: no positions, no fastest provider
    ordered = rows if paused else sorted(rows, key=lambda r: (v(r) is None, v(r) or 0.0))
    support = {str(r.get("provider")): rh._chain_support(lb, str(r.get("provider")), chain) for r in rows}
    n_ok, vals = sum(1 for s in support.values() if s), [x for x in (v(r) for r in rows) if x is not None]
    fastest = None if paused else next((r for r in ordered if v(r) is not None), None)
    med = statistics.median(vals) if vals else None
    trs = []
    for i, r in enumerate(ordered, 1):
        name, x = str(r.get("provider")), v(r)
        pos = None if paused or x is None else i
        cov = sum(1 for c in chains if rh._chain_support(lb, name, c))
        trs.append(f"<tr><td{rh._dv(pos)}>{rh.NA if pos is None else pos}</td><td>{rh._prov_cell(lb, r)}</td>"
                   f"<td class='{rh.heat_class(x, 80, 250)}'{rh._dv(x)}>{rh._val(x, ' ms')}</td>{rh._support_cell(support[name])}"
                   f"<td{rh._dv(cov)}>{cov}/{len(chains)}</td><td{rh._dv(ai.provider_score(r))}>{rh._val(ai.provider_score(r))}</td>"
                   f"<td{rh._dv(r.get('global_hub_p50_ms'))}>{rh._val(r.get('global_hub_p50_ms'), ' ms')}</td></tr>")
    kpis = "".join(rh._card(h, val, s) for h, val, s in [ ("Providers Supporting", f"{n_ok} / {len(rows)}", "measured working in this snapshot"),
        ("Global Ranking", "Paused", "listed alphabetically") if paused else ("Fastest Head P50", rh._val(v(fastest), " ms") if fastest else rh.NA,
         rh._icon(str(fastest.get("provider"))) + rh.esc(fastest.get("provider")) if fastest else rh.NOT_MEASURED),
        ("Median Head P50", rh._val(med, " ms"), f"{len(vals)} measured {'provider' if len(vals) == 1 else 'providers'}"),
        ("Chain ID", rh.esc(cat.get("chain_id_hex") or "-"), rh.esc(cat.get("rpc_family") or "JSON-RPC").upper())])
    intro = _p(f"This page {'lists' if paused else 'ranks'} every benchmarked provider on {rh.esc(label)} by measured head-request P50 latency and shows "
               f"whether each endpoint actually serves the chain. Support is only counted after an eth_chainId check returns "
               f"the expected chain ID, so a misrouted or wrong-network endpoint can never appear as supported. {n_ok} of "
               f"{len(rows)} providers were measured working on {rh.esc(label)} in this snapshot; providers without a sample are "
               "shown with a dash rather than omitted, and the global 6-dim score and hub P50 are listed for context.")
    table = rh._section(f"{rh.esc(label)} Providers by Head P50", rh._filter("chain-tbl", "Filter providers"), rh._table(
        [rh._sort_th("Order"), rh._sort_th("Provider", "l"), rh._sort_th(f"{rh.esc(label)} P50"), "Supported",
         rh._sort_th("Chains Covered"), rh._sort_th("6-Dim Score"), rh._sort_th(f"{_hub_scope(lb)} Hub P50")], trs, "chain-tbl"),
        _p(("Providers are listed alphabetically while the global ranking is paused. " if paused else
            "Order follows measured P50 only (lower is better); providers without a measurement are listed last in leaderboard order. ")
           + "Green &le;80 ms, yellow &le;250 ms, red &gt;250 ms for single-vantage chain head probes."), rh.NA_FOOTNOTE)
    ok_slugs = {ai.slugify_provider(n) for n, s in support.items() if s}
    hot = [(h, rh.esc(_cmp_text(lb, a, b))) for a, b, h in _compares(lb, compare_routes) if a in ok_slugs and b in ok_slugs][:8]
    cmp_sec = rh._section(f"Popular {rh.esc(label)} Comparisons", _nav(hot, "Comparisons") if hot else
                          "<p class='empty'>No materialized comparison between two providers that both support this chain yet.</p>",
                          _p("Full head-to-head pages compare all six dimensions, hub latency and Real-Workload results."))
    evm = str(cat.get("rpc_family") or "evm").lower() == "evm"
    workloads = _workloads_command(lb, cli, chain)
    repro = rh._section( "Reproduce With Standard JSON-RPC",
        _p(f"Set <code>RPC_URL</code> to any {rh.esc(label)} endpoint. The first call must return "
           f"<code>{rh.esc(cat.get('chain_id_hex') or 'the chain ID')}</code>; the second returns the head block used for the "
           "latency sample and prints <code>time_total</code>, which for a single request includes connection setup. "
           "A response containing an error object is a failure, never a fast success." if evm else
           f"Use the standard head method of the {rh.esc(label)} JSON-RPC family; responses with an error object count as failures."),
        _pre("curl -sS -H 'Content-Type: application/json' -d "
             "'{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_chainId\",\"params\":[]}' \"$RPC_URL\"",
             f"curl -sS -w '{sc.VERIFY_WRITE_OUT}' -H 'Content-Type: application/json' -d "
             "'{\"jsonrpc\":\"2.0\",\"id\":1,\"method\":\"eth_blockNumber\",\"params\":[]}' \"$RPC_URL\"",
             workloads) if evm else _pre(workloads))
    others = rh._section("Other Benchmarked Chains", _nav(
        [(rh.chain_path(c), rh._chain_icon(c) + rh.esc(_chain_name(c))) for c in chains if c != chain], "Chains") or
        "<p class='empty'>No other chains in this snapshot.</p>", _p("<a href='/chains/'>&larr; All chains</a> &middot; "
                                                                      "<a href='/real-workload/'>Real-Workload matrix</a>"))
    names = sorted((n for n, s in support.items() if s), key=str.lower)
    faq = [(f"Which RPC providers support {label}?",
            f"{n_ok} of {len(rows)} benchmarked providers were measured working on {label} in this snapshot"
            + (f": {', '.join(names)}." if names else ".") + " Support requires an eth_chainId check that returns the expected "
            "chain ID."), (f"What is the measured {label} RPC latency?",
            (f"The fastest measured head P50 on {label} is {ai.fmt(v(fastest), ' ms')} ({fastest.get('provider')}) and the median "
             f"across {len(vals)} measured {'provider' if len(vals) == 1 else 'providers'} is {ai.fmt(med, ' ms')}." if fastest else
             f"The median head P50 across {len(vals)} measured providers on {label} is {ai.fmt(med, ' ms')}." if vals else
             f"No {label} latency sample was measured in this snapshot yet.") + f" Snapshot mode: {_mode(lb)}."),
           (f"How is {label} support verified?",
            "Every configured public endpoint receives the same eth_chainId-verified head probe at the same rate. A wrong chain ID, "
            "an error object or a timeout means the chain is not counted as supported for that provider."),
           (f"How can I test {_indef_article(label)} {label} endpoint myself?",
            f"Run {workloads} to fetch the published workload results. The JSON-RPC checks above let you test your own endpoint.")]
    desc = _fit([f"{label} RPC providers compared: {n_ok} of {len(rows)} measured working, head P50 "
                 f"{('from ' + ai.fmt(v(fastest), ' ms')) if fastest else ('median ' + ai.fmt(med, ' ms')) if vals else 'not measured yet'},",
                 "eth_chainId-verified support and reproducible curl commands."])
    return _render(lb, title=_title(brand, f"{label} RPC Providers & Latency", f"{label} RPC Providers", f"{label} RPC Latency"),
                   desc=desc, path=path, h1=f"{label} RPC Providers & Latency",
                   meta=(f"<span class='meta-item'>{rh._snap(lb)}</span>"
                         "<span class='meta-item'><a href='/chains/'>&larr; All chains</a></span>"),
                   parts=[f"<div class='kpis'>{kpis}</div>", intro, table, cmp_sec, repro, others],
                   trail=[("Chains", "/chains/"), (label, path)], faq=faq,
                   dataset=_dataset(lb, f"{label} Web3 RPC provider benchmark ({brand})", desc, path),
                   og=f"/og/chains/{ai.slugify_provider(chain)}.png", current="/chains/")


# ---------------------------------------------------------------- /paid/
def render_paid_index_html(paid_lb: dict[str, Any]) -> str:
    """Dedicated SEO-indexable Paid / Production Tier dashboard at ``/paid/`` (isolated from Public)."""
    lb = dict(paid_lb, tier="paid")
    cfg, hubs = rh.site_cfg(lb), ai.hubs_of(lb)
    brand = cfg["brand_name"]
    title = _title(brand, "Paid Production Web3 RPC Leaderboard", "Paid Web3 RPC Benchmark")
    desc = _fit([
        f"Independent Paid / Production Tier Web3 RPC benchmark across {len(hubs) or 8} third-party cloud hubs:",
        "6-dim composite score, Pareto latency-vs-cost frontier, head freshness and Real-Workload backfill.",
    ])
    meta = (f"{rh._snap(lb)} &middot; Strictly separate Paid / Production Tier &middot; "
            f"{ai.online_probes(lb)}/{len(hubs) or 8} third-party cloud hubs live &middot; "
            f"<a href='/'>&larr; Public / Free Tier</a>")
    ranked = [r for r in lb.get("providers") or [] if not ai.provider_meta(lb, r)["provisional"]]
    extra_dist = (("application/json", "/api/v1/paid/leaderboard.json"),
                  ("text/markdown", "/api/v1/paid/leaderboard.md"),
                  ("application/x-ndjson", "/api/v1/paid/evidence/latest.jsonl"))
    ds = _dataset(lb, f"{brand} Paid Production Web3 RPC Benchmark", desc, "/paid/", extra_dist)
    ld = {"@context": "https://schema.org", "@graph": [
        ds,
        *([] if ai.ranking_paused(lb) else [
            {"@type": "ItemList", "name": f"{brand} paid tier ranking (6-dim composite, ranked rows only)",
             "itemListOrder": "https://schema.org/ItemListOrderAscending",
             "itemListElement": [{"@type": "ListItem", "position": r["rank"], "name": str(r.get("provider"))} for r in ranked]}]),
    ]}
    import render_pricing_page as rpp
    import render_sections as rs
    body = "\n".join([
        rh._header(f"{brand} — Paid / Production Tier", meta),
        rs._kpis(lb, lowest_mix_kpi=rpp.lowest_paid_mix_kpi(lb)),
        f'    <div id="tier-paid">\n{rs._tier_sections(lb, anchors=True, pricing_sec=rpp.render_home_pricing_section(lb))}\n    </div>',
    ])
    return rh._page(title, desc, "/paid/", body, ld, lb=lb, og_image="/og/paid.png", current="/paid/")

