#!/usr/bin/env python3
"""Byte-exact inline CSS / JS for every site HTML page (pure stdlib, zero external CDN/JS).

``render_ai.content_security_policy`` pins ``SITE_CSS``, ``SITE_JS`` and each ``INLINE_HANDLERS`` entry by
SHA-256, so any edit here automatically re-hashes the Cloudflare ``_headers`` CSP. Interactivity (sorting,
filtering, score popovers, verify drawers, compare picks, weight presets) is wired through event delegation inside ``SITE_JS``: no extra inline handlers and
no ``style`` attributes (only CSSOM positioning, which CSP permits). Verify buttons read ``data-cmd`` (NR-06).
"""

from __future__ import annotations

INLINE_HANDLERS = ("copyCmd(this)", "showTier(this)")
SPECULATION_RULES = (
    '{"prefetch":[{"where":{"and":[{"href_matches":"/*"},{"not":{"href_matches":"/api/*"}},'
    '{"not":{"href_matches":"/mcp"}},{"not":{"href_matches":"/llms*"}},'
    '{"not":{"href_matches":"/robots.txt"}},{"not":{"href_matches":"/sitemap.xml"}}]},"eagerness":"eager"}],'
    '"prerender":[{"where":{"and":[{"href_matches":"/*"},{"not":{"href_matches":"/api/*"}},'
    '{"not":{"href_matches":"/mcp"}},{"not":{"href_matches":"/llms*"}},'
    '{"not":{"href_matches":"/robots.txt"}},{"not":{"href_matches":"/sitemap.xml"}}]},"eagerness":"moderate"}]}'
)

SITE_CSS = """
:root { --bg:#0b0f17; --card:#121826; --card-2:#0f1522; --border:#243047; --fg:#e6edf7; --body:#c8d6ea; --muted:#8fa1bd; --accent:#38bdf8;
  --win:#10b981; --sans:Inter, "Plus Jakarta Sans", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --mono:ui-monospace, SFMono-Regular, "JetBrains Mono", Menlo, Consolas, monospace; }
* { box-sizing:border-box; }
[hidden] { display:none !important; }
html { -webkit-text-size-adjust:100%; scroll-padding-top:72px; }
body { margin:0; font-family:var(--sans); font-size:15px; background:var(--bg); color:var(--fg); line-height:1.55; overflow-x:clip; -webkit-font-smoothing:antialiased; -moz-osx-font-smoothing:grayscale; }
.wrap { max-width:1280px; margin:0 auto; padding:0 20px 88px; }
h1 { margin:0; font-size:26px; font-weight:700; line-height:1.2; letter-spacing:-0.02em; }
h2 { margin:0 0 8px; font-size:17px; font-weight:650; line-height:1.3; color:#dce7f7; letter-spacing:-0.015em; }
h3 { margin:20px 0 6px; font-size:15px; font-weight:650; line-height:1.35; color:#dce7f7; }
h1, h2, h3, .verdict { text-wrap:balance; }
h2 + .note, h2 + p, h3 + p, h3 + ul { margin-top:0; }
a { color:var(--accent); text-decoration:none; }
a:hover { text-decoration:underline; text-underline-offset:3px; }
:focus-visible { outline:2px solid var(--accent); outline-offset:2px; }
.meta, .note, .empty { color:var(--muted); font-size:13px; }
.mono, time, .num { font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; }
.topbar { position:sticky; top:0; z-index:70; display:flex; flex-wrap:wrap; align-items:center; gap:8px 18px; margin:0 -20px; padding:12px 20px; background:rgba(11,15,23,0.88); backdrop-filter:blur(10px); -webkit-backdrop-filter:blur(10px); border-bottom:1px solid var(--border); }
.brand { display:inline-flex; align-items:center; gap:8px; color:var(--fg); font-weight:750; font-size:17px; letter-spacing:-0.02em; }
.brand:hover { text-decoration:none; }
.brand svg { width:26px; height:26px; flex:none; }
nav { display: flex; flex-wrap: wrap; gap: 8px 14px; }
nav a { white-space: nowrap; margin-left: 0; font-size: 13px; }
.primary-nav { flex:1 1 auto; align-items:center; min-width:0; max-width:100%; }
.primary-nav a { color:var(--muted); padding:4px 2px; }
nav a[aria-current="page"] { color:var(--fg); font-weight:700; }
.api-menu { position:relative; flex:none; margin-left:auto; font-size:13px; }
.api-menu > summary { list-style:none; cursor:pointer; white-space:nowrap; border:1px solid var(--border); border-radius:8px; padding:4px 10px; color:var(--fg); }
.api-menu > summary::-webkit-details-marker { display:none; }
.api-menu[open] > summary { border-color:var(--accent); }
.api-list { position:absolute; right:0; top:calc(100% + 6px); z-index:70; margin:0; padding:6px; list-style:none; min-width:230px;
  background:var(--card-2); border:1px solid var(--border); border-radius:10px; box-shadow:0 12px 32px rgba(0,0,0,0.5); }
.api-list a { display:block; padding:7px 10px; border-radius:6px; color:var(--fg); font-family:var(--mono); font-size:12px; }
.api-list a:hover { background:#1a2336; text-decoration:none; }
.status-pill { display:inline-flex; align-items:center; gap:8px; margin:10px 0 0; padding:3px 12px; border-radius:999px; font-size:12px;
  letter-spacing:0.02em; border:1px solid rgba(234,179,8,0.35); background:rgba(234,179,8,0.08); color:#fcd34d; }
.status-pill.live { border-color:rgba(16,185,129,0.35); background:rgba(16,185,129,0.08); color:#6ee7b7; }
.status-pill { flex-wrap:wrap; row-gap:2px; }
.status-pill .pill-seg { display:inline-flex; align-items:center; gap:8px; white-space:nowrap; }
.pill-dot { width:8px; height:8px; border-radius:50%; background:currentColor; flex:none; }
.page-head { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:flex-end; gap:10px; margin:18px 0 18px; }
.page-head h1 { margin-bottom:6px; }
.page-head .meta { display:flex; flex-wrap:wrap; align-items:center; gap:4px 12px; }
.pair-nav { display:flex; flex-wrap:wrap; align-items:center; gap:4px 12px; margin:0 0 18px; font-size:13px; }
.kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(220px, 1fr)); gap:12px; margin:0 0 18px; }
.kpi { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:14px 16px; }
.kpi-label { color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:0.08em; }
.kpi-value { font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; font-size:26px; font-weight:700; line-height:1.15; letter-spacing:-0.02em; margin:2px 0; }
.kpi-sub { display:flex; align-items:center; gap:6px; font-size:13px; color:#cfe0f7; }
.tiers, .toolbar { display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; margin-bottom:14px; }
.tier-btn, .preset-btn, .pick-btn { background:var(--card); color:var(--muted); border:1px solid var(--border); border-radius:8px;
  padding:6px 14px; cursor:pointer; font:inherit; font-size:13px; }
.tier-btn[aria-pressed="true"], .preset-btn[aria-pressed="true"] { color:#fff; border-color:var(--accent); }
.chain-select { background:var(--card-2); color:var(--fg); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font:inherit; font-size:13px; }
.preset-note { flex-basis:100%; margin:0; }
section { background:var(--card); border:1px solid var(--border); border-radius:12px; padding:18px; margin-bottom:22px; }
.tbl-wrap, .chart-wrap { overflow-x:auto; -webkit-overflow-scrolling:touch; }
.scroll-hint { display:none; color:var(--muted); font-size:12px; margin:0 0 6px; }
.tbl-filter { background:var(--card-2); color:var(--fg); border:1px solid var(--border); border-radius:8px; padding:6px 10px; font:inherit; font-size:13px; width:100%; max-width:320px; margin:0 0 10px; }
table { width:100%; border-collapse:collapse; font-size:13px; }
th, td { padding:8px 10px; border-bottom:1px solid rgba(36,48,71,0.55); text-align:right; white-space:nowrap; }
td { font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; }
td.l, td:first-child { font-family:var(--sans); }
th:first-child, td:first-child { position: sticky; left: 0; background: var(--card); z-index: 2; }
th:first-child, td:first-child, .l { text-align:left; }
th { color:var(--muted); font-weight:600; }
.sort-btn { background:none; border:0; color:inherit; font:inherit; cursor:pointer; padding:0; white-space:nowrap; }
.sort-ind::after { content:"\\2195"; opacity:0.45; margin-left:4px; }
th[aria-sort="ascending"] .sort-ind::after { content:"\\25B2"; opacity:1; }
th[aria-sort="descending"] .sort-ind::after { content:"\\25BC"; opacity:1; }
.prov { display:flex; align-items:center; gap:8px; }
.prov-icon { display:inline-flex; flex:none; }
.prov-icon svg { width:18px; height:18px; }
.rank-badge { display:inline-flex; align-items:center; justify-content:center; min-width:30px; padding:0 6px; border-radius:999px;
  background:#1a2336; border:1px solid var(--border); font-family:var(--mono); font-size:12px; color:#cfe0f7; }
.rank-badge.top { border-color:var(--accent); color:#fff; }
.docs-link { font-size:11px; color:var(--muted); border:1px solid var(--border); border-radius:999px; padding:0 7px; }
.cell-green { background:rgba(16,185,129,0.14); color:#86efac; font-weight:600; }
.cell-yellow { background:rgba(234,179,8,0.13); color:#fde047; }
.cell-red { background:rgba(239,68,68,0.14); color:#fca5a5; }
.cell-na { color:var(--muted); cursor:help; }
.win-pill { display:inline-flex; align-items:center; gap:4px; background:rgba(16,185,129,0.14); border-left:2px solid #10b981;
  border-radius:6px; padding:1px 8px; color:#a7f3d0; font-weight:650; }
.badge { display:inline-block; border:1px solid var(--border); border-radius:999px; padding:0 7px; margin-left:6px; font-size:11px; color:var(--muted); font-weight:400; font-family:var(--sans); }
.score-cell { display:inline-flex; align-items:center; gap:8px; }
.stack-svg { width:96px; height:8px; flex:none; }
.pv { font-size:11px; color:var(--accent); }
.score-pop { display:inline-block; text-align:left; }
.score-pop > summary { cursor:help; list-style:none; text-decoration:underline dashed var(--muted); text-underline-offset:4px; font-weight:700; }
.score-pop > summary::-webkit-details-marker { display:none; }
.pop { margin-top:6px; background:var(--card-2); border:1px solid var(--border); border-radius:8px; padding:10px 12px; font-size:12px; white-space:normal; min-width:240px; max-width:320px; box-shadow:0 8px 24px rgba(0,0,0,0.45); }
.js .score-pop[open] > .pop { position:fixed; z-index:50; margin-top:0; }
.pop dl { display:grid; grid-template-columns:auto auto; gap:2px 14px; margin:0; }
.pop dt { color:var(--muted); font-family:var(--sans); }
.pop dd { margin:0; text-align:right; }
.verify-btn, .drawer-actions button { background:#1d2b44; color:#cfe0f7; border:1px solid #32476b; border-radius:8px; padding:4px 10px; cursor:pointer; font:inherit; font-size:12px; }
.verify-btn:hover, .verify-btn[aria-expanded="true"], .drawer-actions button:hover { border-color:var(--accent); color:#fff; }
.verify-drawer > td { position:static; padding:0; background:#0a0e15; white-space:normal; }
.drawer-inner { position:sticky; left:0; display:grid; gap:8px; padding:12px 14px; max-width:min(920px, calc(100vw - 48px)); text-align:left; }
.drawer-title { margin:0; color:var(--muted); font-size:12px; font-family:var(--sans); }
.cmd-preview { margin:0; padding:8px 10px; background:#05080d; border:1px solid var(--border); border-radius:6px; color:#cfe0f7;
  font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; font-size:12px; text-align:left; white-space:pre; overflow-x:auto; }
.drawer-actions { display:flex; gap:8px; }
.pick { display:inline-flex; align-items:center; gap:6px; cursor:pointer; color:var(--muted); font-family:var(--sans); }
input.pick-cb, input.compare-pick { appearance:none; -webkit-appearance:none; flex:none; width:18px; height:18px; margin:0; border-radius:4px;
  border:1px solid #354764; background:#101726 center / 12px no-repeat; cursor:pointer; }
input.pick-cb:hover, input.compare-pick:hover { border-color:var(--accent); }
input.pick-cb:checked, input.compare-pick:checked { border-color:#38bdf8; background-color:#0e7490; background-image:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 12 12'%3E%3Cpath d='M2.5 6.2l2.3 2.3 4.7-5' fill='none' stroke='%23fff' stroke-width='2'/%3E%3C/svg%3E"); }
.compare-bar { position:fixed; left:50%; bottom:16px; transform:translateX(-50%); z-index:60; display:flex; flex-wrap:wrap; align-items:center;
  gap:10px 14px; background:var(--card-2); border:1px solid var(--accent); border-radius:12px; padding:10px 14px; box-shadow:0 12px 32px rgba(0,0,0,0.55); max-width:calc(100vw - 24px); }
.cb-go { font-weight:700; }
.cb-clear { background:transparent; color:var(--muted); border:1px solid var(--border); border-radius:8px; padding:4px 10px; cursor:pointer; font:inherit; font-size:12px; }
.cb-clear:hover { border-color:var(--accent); color:var(--fg); }
.compare-bar.above-footer { position:static; transform:none; margin:16px auto 0; max-width:100%; }
.pareto-svg { display:block; width:100%; max-width:960px; height:auto; min-width:700px; }
.chart-svg { display:block; width:100%; max-width:760px; height:auto; min-width:560px; }
.chart-wrap svg.chart-svg { width:100%; max-width:760px; margin:0 auto; min-width:0; height:auto; display:block; }
.chart-wrap ~ .chart-wrap { margin-top:16px; }
.vs-hero { display:grid; grid-template-columns:1fr minmax(220px, 1.3fr) 1fr; gap:16px; align-items:center; }
.vs-side { text-align:center; display:grid; gap:4px; justify-items:center; }
.vs-side .prov-icon svg { width:32px; height:32px; }
.vs-name { font-size:18px; font-weight:700; }
.vs-score { font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; font-size:44px; font-weight:750; line-height:1.1; letter-spacing:-0.03em; }
.vs-mid { text-align:center; }
.vs-tag { display:inline-block; font-weight:800; letter-spacing:0.1em; color:var(--muted); border:1px solid var(--border); border-radius:999px; padding:2px 12px; }
.verdict { margin:10px 0 0; font-size:14px; color:var(--body); }
.legend { display:flex; flex-wrap:wrap; gap:6px 16px; font-size:12px; color:var(--muted); margin:0 0 8px; }
.swatch { display:inline-block; width:10px; height:10px; border-radius:3px; margin-right:6px; vertical-align:-1px; }
.sw-a { background:#3987e5; } .sw-b { background:#d95926; }
.th-short { display:none; }
.cards { display:grid; grid-template-columns:repeat(auto-fit, minmax(240px, 1fr)); gap:12px; }
.prose, .wrap > p:not(.note):not(.scroll-hint):not(.empty), section > p:not(.note):not(.scroll-hint):not(.empty), section > ul { line-height:1.65; }
.prose h3 { margin:24px 0 6px; }
.prose p, .prose li, .wrap > p:not(.note):not(.scroll-hint):not(.empty), section > p:not(.note):not(.scroll-hint):not(.empty), section > ul > li { max-width:65ch; color:var(--body); }
.note, .verdict, .faq-item > :not(summary), footer p { max-width:72ch; }
.prose p, .note, .faq-item > p, .wrap > p:not(.scroll-hint), section > p:not(.scroll-hint) { text-wrap:pretty; }
section > p, section > ul { margin:0 0 12px; }
section > ul { padding-left:20px; }
section > ul > li { margin:4px 0; }
section > p:last-child, section > ul:last-child { margin-bottom:0; }
:not(pre) > code { font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; font-size:0.875em; background:#05080d; border:1px solid var(--border); border-radius:6px; padding:1px 5px; }
.prose pre { font-family:var(--mono); font-variant-numeric:tabular-nums slashed-zero; font-variant-ligatures:none; font-size:12.5px; line-height:1.5; background:#05080d; border:1px solid var(--border); border-radius:6px; padding:10px 12px; overflow-x:auto; }
.faq-item { background:var(--card-2); border:1px solid rgba(36,48,71,0.6); border-radius:10px; padding:12px 14px; margin:0 0 10px; }
.faq-item:last-child { margin-bottom:0; }
.faq-item > summary { cursor:pointer; font-weight:650; color:var(--fg); }
.faq-item > summary::marker { color:var(--accent); }
.faq-item > :not(summary) { color:var(--body); margin:6px 0 0; line-height:1.6; }
.hub-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:12px; }
.hub-card { display:grid; gap:4px; background:var(--card-2); border:1px solid var(--border); border-radius:12px; padding:14px 16px; color:var(--fg); }
a.hub-card:hover { border-color:var(--accent); text-decoration:none; }
.hub-card p { margin:0; color:var(--muted); font-size:13px; }
footer { color:var(--muted); font-size:12px; margin-top:24px; border-top:1px solid var(--border); padding-top:14px; }
button, a, summary, input, select, label { touch-action:manipulation; }
.dev-dock { display:flex; flex-wrap:wrap; gap:6px 14px; margin:10px 0; }
.dev-dock a { font-family:var(--mono); font-size:12px; }
@media (max-width: 768px) {
  html { scroll-padding-top:112px; }
  .wrap { padding:0 12px 96px; }
  .topbar { margin:0 -12px; padding:8px 12px; }
  h1 { font-size:21px; line-height:1.25; }
  th, td { padding:6px 8px; }
  section { padding:14px 12px; }
  .scroll-hint { display:block; }
  .primary-nav { flex-wrap:nowrap; overflow-x:auto; order:3; flex-basis:100%; -webkit-overflow-scrolling:touch; scrollbar-width:none;
    padding-right:28px; -webkit-mask-image:linear-gradient(to right, #000 0, #000 calc(100% - 28px), transparent 100%);
    mask-image:linear-gradient(to right, #000 0, #000 calc(100% - 28px), transparent 100%); }
  .primary-nav.at-end { -webkit-mask-image:none; mask-image:none; }
  .chart-wrap svg.chart-svg { min-width:620px; max-width:none; margin:0; }
  .chart-wrap ~ .scroll-hint { margin-top:16px; }
  .scroll-hint + .chart-wrap { margin-top:0; }
  .brand { min-width:0; }
  .primary-nav a, .api-menu > summary, .tier-btn, .preset-btn, .score-pop > summary, .verify-btn, .drawer-actions button, .pick,
  .chain-select, .dev-dock a, .cb-go, .cb-clear { display:inline-flex; align-items:center; min-height: 44px; }
  .primary-nav a { padding:0 8px; }
  .compare-pick { width:22px; height:22px; }
  .vs-hero { grid-template-columns:1fr 1fr; }
  .vs-mid { grid-column:1 / -1; order:3; }
  .vs-score { font-size:34px; }
  .th-full { display:none; }
  .th-short { display:inline; }
}
@media (max-width: 640px) {
  input[type="search"], .tbl-filter { min-height: 44px; }
  .page-head a, .meta a, .pair-nav a, .toolbar button, .toolbar select, footer a, .api-list a, .faq-item > summary {
    display:inline-flex; align-items:center; min-height: 44px; }
  .api-list a { display:flex; }
  .hub-grid { grid-template-columns:1fr; }
}
"""

PRICING_CSS = """
.tco-controls { display:flex; flex-wrap:wrap; align-items:center; gap:8px 12px; margin:0 0 14px; }
.tco-preset, .pm-btn { background:var(--card-2); color:var(--muted); border:1px solid var(--border); border-radius:8px; padding:6px 12px; cursor:pointer; font:inherit; font-size:13px; }
.tco-preset[aria-pressed="true"], .pm-btn[aria-pressed="true"] { color:#fff; border-color:var(--accent); }
.pm-callout { background:var(--card-2); border:1px solid var(--border); border-left:3px solid var(--accent); border-radius:8px; padding:10px 14px; margin:0 0 12px; font-size:13.5px; color:var(--fg); max-width:72ch; }
.pm-bar { display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:8px 12px; margin:0 0 12px; }
.pm-filters, .pm-mode { display:flex; flex-wrap:wrap; gap:6px; }
.pm-scroll { overflow-x:auto; -webkit-overflow-scrolling:touch; max-width:100%; }
.pm-tbl { table-layout:fixed; width:1160px; min-width:100%; border-collapse:separate; border-spacing:0; font-variant-numeric:tabular-nums; }
.pm-tbl col.pm-ck { width:264px; }
.pm-tbl col.pm-cp { width:112px; }
.pm-tbl th small { display:block; font-weight:400; font-size:11px; color:var(--muted); margin-top:2px; }
.pm-tbl .pm-k { position:sticky; left:0; z-index:2; background:var(--card); width:264px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; border-right:1px solid var(--border); }
.pm-tbl thead .pm-k { z-index:3; background:var(--card-2); }
.pm-k code { background:none; border:0; padding:0; font-size:12.5px; }
.pm-sp { display:inline-block; margin-left:6px; padding:1px 6px; border-radius:99px; font-size:11px; font-weight:600; background:rgba(148,163,184,.16); color:var(--muted); }
.pm-sp.hi { background:rgba(245,158,11,.18); color:#fbbf24; }
.pm-tbl td.mc { text-align:right; vertical-align:middle; padding:8px 10px; white-space:nowrap; }
.pm-tbl td.mc b { display:block; font-weight:600; font-size:13px; line-height:1.25; }
.pm-tbl td.mc small { display:block; font-size:11px; color:var(--muted); line-height:1.25; }
.pm-tbl td.mc.lo { background:rgba(16,185,129,.12); }
.pm-tbl td.mc.lo b { color:#34d399; }
.pm-tbl td.mc.hi { background:rgba(245,158,11,.10); }
.pm-tbl td.mc.hi b { color:#fbbf24; }
.pm-tbl td.mc.pub b { color:var(--muted); }
.pm-wrap[data-mode="units"] td.mc b { font-size:11px; font-weight:400; color:var(--muted); }
.pm-wrap[data-mode="units"] td.mc small { font-size:13px; font-weight:600; color:var(--fg); }
.pm-wrap[data-mode="units"] td.mc.lo small { color:#34d399; }
.pm-wrap[data-mode="units"] td.mc.hi small { color:#fbbf24; }
.tco-vol { background:var(--card-2); color:var(--fg); border:1px solid var(--border); border-radius:8px; padding:6px 10px; width:96px; font-family:var(--mono); font-size:13px; }
@media (max-width: 768px) {
  .tco-preset, .tco-vol, .pm-btn { min-height:44px; }
  .pm-tbl { width:856px; }
  .pm-tbl col.pm-ck, .pm-tbl .pm-k { width:152px; font-size:12px; }
  .pm-tbl col.pm-cp { width:88px; }
}
"""


def _inline_js(source: str) -> str:
    """Keep line breaks for JavaScript parsing, but omit indentation and standalone comments."""
    lines = (line.lstrip() for line in source.split("\n"))
    return "\n".join(line for line in lines if not line.startswith("//"))


SITE_JS = _inline_js("""
document.documentElement.classList.add("js");
var openDrawers = 0, openMenus = 0, openPops = new Set(), popRaf = 0, picked = [], barRefs = null, warmed = new Set();
var deferIdle = window.requestIdleCallback ? function (fn) { requestIdleCallback(fn, { timeout: 1500 }); } : function (fn) { setTimeout(fn, 0); };
var queryTimer = 0;
function warmUrl(href) {
  if (!href || warmed.has(href) || (window.HTMLScriptElement && HTMLScriptElement.supports && HTMLScriptElement.supports("speculationrules"))) { return; }
  if (href.charAt(0) !== "/" || href.indexOf("/api/") === 0 || href === "/mcp" || href.indexOf("/llms") === 0) { return; }
  warmed.add(href);
  fetch(href, { credentials: "same-origin", priority: "low" }).catch(function () {});
}
function setBtnLabel(btn, label, reset) {
  if (btn.textContent !== label) { btn.textContent = label; }
  if (btn._ct) { clearTimeout(btn._ct); }
  btn._ct = setTimeout(function () { btn._ct = 0; btn.textContent = reset; }, 2500);
}
function copyText(cmd, pre, done) {
  function manual() {
    var ok = false;
    if (pre && window.getSelection && document.createRange) {
      var range = document.createRange();
      range.selectNodeContents(pre);
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
    }
    done(ok ? "Copied" : "Manual copy");
  }
  if (navigator.clipboard && window.isSecureContext) {
    done("Copied");
    navigator.clipboard.writeText(cmd).catch(manual);
  } else {
    manual();
  }
}
function el(tag, cls, text) {
  var n = document.createElement(tag);
  if (cls) { n.className = cls; }
  if (text) { n.textContent = text; }
  return n;
}
function closeDrawer(tr) {
  if (tr.srcBtn) { tr.srcBtn.setAttribute("aria-expanded", "false"); }
  if (tr.parentNode) { tr.parentNode.removeChild(tr); if (openDrawers > 0) { openDrawers--; } }
}
function closeDrawers(root) {
  if (!openDrawers) { return; }
  (root || document).querySelectorAll(".verify-drawer").forEach(closeDrawer);
}
function openDrawer(btn, row, cmd) {
  var tr = el("tr", "verify-drawer"), td = el("td"), box = el("div", "drawer-inner");
  td.colSpan = row.cells.length;
  var pre = el("pre", "cmd-preview", cmd);
  pre.tabIndex = 0;
  var acts = el("div", "drawer-actions"), again = el("button", "drawer-copy", "Copy again"), shut = el("button", "drawer-close", "Close");
  again.type = "button";
  shut.type = "button";
  shut.setAttribute("aria-label", "Close verify drawer");
  acts.appendChild(again);
  acts.appendChild(shut);
  box.appendChild(el("p", "drawer-title", "Reproduce this measurement yourself (read-only JSON-RPC call):"));
  box.appendChild(pre);
  box.appendChild(acts);
  td.appendChild(box);
  tr.appendChild(td);
  tr.srcBtn = btn;
  row.parentNode.insertBefore(tr, row.nextSibling);
  openDrawers++;
  return pre;
}
function copyCmd(btn) {
  var cmd = btn && btn.dataset ? btn.dataset.cmd : "";
  if (!cmd) { return; }
  var row = btn.closest ? btn.closest("tr") : null, pre = null;
  if (row && row.parentNode && !row.classList.contains("verify-drawer")) {
    var next = row.nextElementSibling;
    if (next && next.classList.contains("verify-drawer") && next.srcBtn === btn) { closeDrawer(next); return; }
    closeDrawers(row.closest("table"));
    pre = openDrawer(btn, row, cmd);
    btn.setAttribute("aria-expanded", "true");
  } else {
    pre = btn.nextElementSibling;
    if (pre && pre.classList.contains("cmd-preview")) {
      pre.hidden = false;
      btn.setAttribute("aria-expanded", "true");
    } else {
      pre = null;
    }
  }
  copyText(cmd, pre, function (label) { setBtnLabel(btn, label, "Verify"); });
}
var tierPanels = null, tierBtns = null;
function showTier(btn) {
  if (btn.getAttribute("aria-pressed") === "true") { return; }
  var tier = btn.dataset.tier;
  if (!tierPanels) {
    tierPanels = { public: document.getElementById("tier-public"), paid: document.getElementById("tier-paid") };
    tierBtns = Array.prototype.slice.call(document.querySelectorAll(".tier-btn"));
  }
  if (tierPanels.public) { tierPanels.public.hidden = tier !== "public"; }
  if (tierPanels.paid) { tierPanels.paid.hidden = tier !== "paid"; }
  for (var i = 0; i < tierBtns.length; i++) {
    tierBtns[i].setAttribute("aria-pressed", tierBtns[i] === btn ? "true" : "false");
  }
}
function cellVal(row, i) {
  var cv = row._cv;
  if (cv && i in cv) { return cv[i]; }
  var c = row.cells[i], out = null;
  if (c) {
    var v = c.getAttribute("data-v");
    if (v !== "") {
      if (v !== null) {
        var n = parseFloat(v);
        out = isNaN(n) ? v.toLowerCase() : n;
      } else {
        var t = c.textContent.trim();
        out = t === "" || t === "-" ? null : t.toLowerCase();
      }
    }
  }
  if (!cv) { cv = row._cv = {}; }
  cv[i] = out;
  return out;
}
function bodyRows(body) {
  var n = body.rows.length;
  if (body._rows && body._n === n) { return body._rows; }
  body._n = n;
  body._rows = Array.prototype.slice.call(body.rows);
  body._sc = null;
  body._pc = null;
  return body._rows;
}
function commitRows(body, rows) {
  var cur = body.rows, same = cur.length === rows.length;
  for (var i = 0; same && i < rows.length; i++) { if (cur[i] !== rows[i]) { same = false; } }
  if (same) { return; }
  var frag = document.createDocumentFragment();
  for (var j = 0; j < rows.length; j++) { frag.appendChild(rows[j]); }
  body.appendChild(frag);
}
function flushCommit(body) {
  body._raf = 0;
  var plan = body._pend;
  if (!plan) { return; }
  body._pend = null;
  if (plan.rows) { commitRows(body, plan.rows); }
  if (plan.pvs) {
    var rows = plan.rows, pvs = plan.pvs, official = plan.official;
    for (var m = 0; m < rows.length; m++) {
      var pv = rows[m]._pv;
      if (!pv) { continue; }
      var txt = pvs[m], hidePv = official || !txt;
      if (pv.hidden !== hidePv) { pv.hidden = hidePv; }
      if (!hidePv && pv.textContent !== txt) { pv.textContent = txt; }
    }
  }
}
function scheduleCommit(body, rows, pvs, official) {
  body._pend = { rows: rows, pvs: pvs, official: official };
  if (!body._raf) { body._raf = requestAnimationFrame(function () { flushCommit(body); }); }
}
function sortBy(btn) {
  var th = btn.closest("th"), table = th.closest("table"), body = table.tBodies[0];
  closeDrawers(table);
  var idx = th._ci;
  if (idx === undefined) { idx = th._ci = Array.prototype.indexOf.call(th.parentNode.cells, th); }
  var asc = th.getAttribute("aria-sort") !== "ascending";
  if (table._sortTh && table._sortTh !== th) { table._sortTh.setAttribute("aria-sort", "none"); }
  else if (!table._sortTh) { table.querySelectorAll("thead th[aria-sort]").forEach(function (h) { if (h !== th) { h.setAttribute("aria-sort", "none"); } }); }
  th.setAttribute("aria-sort", asc ? "ascending" : "descending");
  table._sortTh = th;
  var base = bodyRows(body), cache = body._sc || (body._sc = {}), key = idx + (asc ? "a" : "d");
  var rows = cache[key];
  if (!rows) {
    var dir = asc ? 1 : -1;
    rows = base.slice();
    for (var i = 0; i < rows.length; i++) { cellVal(rows[i], idx); }
    rows.sort(function (a, b) {
      var x = a._cv[idx], y = b._cv[idx];
      if (x === null || y === null) { return x === y ? 0 : (x === null ? 1 : -1); }
      if (typeof x !== typeof y) { x = String(x); y = String(y); }
      return x < y ? -dir : (x > y ? dir : 0);
    });
    cache[key] = rows;
  }
  scheduleCommit(body, rows, null, false);
}
function rowQuery(el) {
  var q = el._q;
  if (q === undefined) { q = el._q = (el.getAttribute("data-q") || el.textContent).toLowerCase(); }
  return q;
}
function applyFilter(input) {
  var table = input._tbl || (input._tbl = document.getElementById(input.getAttribute("aria-controls")));
  if (!table) { return; }
  closeDrawers(table);
  var q = input.value.trim().toLowerCase();
  if (input._lq === q) { return; }
  input._lq = q;
  if (table.getAttribute("data-filter") === "cols") {
    var heads = table.tHead.rows[0].cells, allRows = table.rows;
    for (var i = 1; i < heads.length; i++) {
      var hide = !!(q && rowQuery(heads[i]).indexOf(q) < 0);
      if (heads[i]._h === hide) { continue; }
      heads[i]._h = hide;
      for (var r = 0; r < allRows.length; r++) {
        var cell = allRows[r].cells[i];
        if (cell && cell.hidden !== hide) { cell.hidden = hide; }
      }
    }
  } else {
    var rows = table.tBodies[0].rows;
    for (var k = 0; k < rows.length; k++) {
      var row = rows[k], hideRow = !!(q && rowQuery(row).indexOf(q) < 0);
      if (row.hidden !== hideRow) { row.hidden = hideRow; }
    }
  }
}
function getBarRefs() {
  if (!barRefs) {
    var bar = document.getElementById("compare-bar");
    barRefs = bar ? { bar: bar, text: bar.querySelector(".cb-text"), go: bar.querySelector(".cb-go") } : { bar: null };
  }
  return barRefs;
}
function updateCompareBar() {
  var refs = getBarRefs(), bar = refs.bar;
  if (!bar) { return; }
  var n = picked.length, hideBar = n === 0;
  if (bar.hidden !== hideBar) { bar.hidden = hideBar; }
  if (n === 2) {
    var s0 = picked[0].dataset.slug, s1 = picked[1].dataset.slug;
    var href = (picked[0].dataset.base || "/compare/") + (s0 < s1 ? s0 + "-vs-" + s1 : s1 + "-vs-" + s0) + "/";
    if (refs.go.getAttribute("href") !== href) { refs.go.href = href; }
    var lbl = "Compare " + picked[0].dataset.name + " vs " + picked[1].dataset.name + " \\u2192";
    if (refs.go.textContent !== lbl) { refs.go.textContent = lbl; }
    if (refs.go.hidden) { refs.go.hidden = false; }
    if (refs.text.textContent !== "2 providers selected") { refs.text.textContent = "2 providers selected"; }
    warmUrl(href);
  } else {
    if (!refs.go.hidden) { refs.go.hidden = true; }
    var msg = n === 1 ? picked[0].dataset.name + " selected - pick one more to compare" : "";
    if (refs.text.textContent !== msg) { refs.text.textContent = msg; }
  }
}
function onPick(box) {
  var i = picked.indexOf(box);
  if (box.checked) {
    if (i < 0) {
      for (var k = picked.length - 1; k >= 0; k--) {
        if (picked[k].dataset.base !== box.dataset.base) { picked[k].checked = false; picked.splice(k, 1); }
      }
      while (picked.length >= 2) { picked.shift().checked = false; }
      picked.push(box);
    }
  } else if (i >= 0) {
    picked.splice(i, 1);
  }
  updateCompareBar();
}
function flushQuery() {
  queryTimer = 0;
  if (!window.URLSearchParams || !history.replaceState) { return; }
  var q = flushQuery._q, keys = Object.keys(q);
  if (!keys.length) { return; }
  flushQuery._q = {};
  var p = new URLSearchParams(location.search);
  for (var j = 0; j < keys.length; j++) {
    var key = keys[j], item = q[key];
    if (!item.val || item.val === item.dflt) { p.delete(key); } else { p.set(key, item.val); }
  }
  var qs = p.toString(), next = location.pathname + (qs ? "?" + qs : "") + location.hash;
  if (next !== location.pathname + location.search + location.hash) { history.replaceState(null, "", next); }
}
flushQuery._q = {};
function setQuery(key, val, dflt) {
  if (!window.URLSearchParams || !history.replaceState) { return; }
  flushQuery._q[key] = { val: val, dflt: dflt };
  if (!queryTimer) { queryTimer = setTimeout(flushQuery, 0); }
}
function previewTable(tb) { return tb._tbl || (tb._tbl = document.getElementById(tb.getAttribute("data-target") || "")); }
function applyPreset(btn) {
  var tb = btn._tb || (btn._tb = btn.closest(".toolbar")), table = tb && previewTable(tb);
  if (!table) { return; }
  closeDrawers(table);
  if (tb._ap && tb._ap !== btn) { tb._ap.setAttribute("aria-pressed", "false"); }
  else if (!tb._ap) { tb.querySelectorAll(".preset-btn").forEach(function (b) { if (b !== btn) { b.setAttribute("aria-pressed", "false"); } }); }
  btn.setAttribute("aria-pressed", "true");
  tb._ap = btn;
  var key = btn.dataset.preset, official = key === "balanced";
  var body = table.tBodies[0], base = bodyRows(body), cache = body._pc || (body._pc = {}), entry = cache[key];
  if (!entry) {
    var w = btn._w, wk = btn._wk;
    if (!w) {
      w = btn._w = JSON.parse(btn.dataset.weights || "{}");
      wk = btn._wk = Object.keys(w).filter(function (k) { return w[k] > 0; });
    }
    var rows = base.slice();
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      if (r._d === undefined) {
        r._d = JSON.parse(r.getAttribute("data-dims") || "{}");
        r._rk = parseFloat(r.dataset.rank || 1e9);
        r._pv = r.querySelector(".pv");
      }
      if (!official) {
        var d = r._d, s = 0, t = 0;
        for (var j = 0; j < wk.length; j++) {
          var k = wk[j], dv = d[k];
          if (typeof dv === "number") { s += dv * w[k]; t += w[k]; }
        }
        r.previewScore = t ? s / t : null;
      }
    }
    rows.sort(function (a, b) {
      if (official) { return a._rk - b._rk; }
      if (a.previewScore === null || b.previewScore === null) { return a.previewScore === b.previewScore ? 0 : (a.previewScore === null ? 1 : -1); }
      return b.previewScore - a.previewScore;
    });
    var pvs = new Array(rows.length);
    for (var m = 0; m < rows.length; m++) {
      var sc = rows[m].previewScore;
      pvs[m] = (!official && sc !== null && sc !== undefined) ? ("preview " + sc.toFixed(1) + " \\u00b7 #" + (m + 1)) : "";
    }
    entry = cache[key] = { rows: rows, pvs: pvs };
  }
  scheduleCommit(body, entry.rows, entry.pvs, official);
  var note = tb._note !== undefined ? tb._note : (tb._note = tb.querySelector(".preset-note"));
  if (note) { note.dataset.active = official ? "" : btn.textContent; }
  setQuery("preset", key, "balanced");
}
function applyChain(sel) {
  var tb = sel._tb || (sel._tb = sel.closest(".toolbar")), table = tb && previewTable(tb), chain = sel.value;
  if (!table || sel._lc === chain) { return; }
  sel._lc = chain;
  closeDrawers(table);
  var rows = table.tBodies[0].rows, all = chain === "all";
  for (var i = 0; i < rows.length; i++) {
    var r = rows[i];
    if (!r._cs) {
      var raw = r.getAttribute("data-chains");
      r._cs = new Set(raw ? raw.split(" ") : []);
    }
    var off = !all && !r._cs.has(chain);
    if (r.hidden !== off) {
      r.classList.toggle("chain-off", off);
      r.hidden = off;
    }
  }
  setQuery("chain", chain, "all");
}
function placeOpenPops() {
  popRaf = 0;
  if (!openPops.size) { return; }
  var vw = window.innerWidth, vh = window.innerHeight, w = Math.min(320, vw - 16), mw = w + "px", batch = [];
  openPops.forEach(function (d) {
    if (!d.open) { openPops.delete(d); return; }
    var pop = d._pop || (d._pop = d.querySelector(".pop"));
    if (!pop) { return; }
    batch.push([pop, d.getBoundingClientRect(), pop.offsetHeight]);
  });
  for (var i = 0; i < batch.length; i++) {
    var pop = batch[i][0], r = batch[i][1], h = batch[i][2];
    var left = Math.max(8, Math.min(r.left, vw - w - 8)) + "px";
    var topVal = r.bottom + 6;
    if (topVal + h > vh - 8 && r.top - h - 6 > 8) { topVal = r.top - h - 6; }
    var top = topVal + "px";
    if (pop._mw !== mw) { pop.style.maxWidth = pop._mw = mw; }
    if (pop._l !== left) { pop.style.left = pop._l = left; }
    if (pop._t !== top) { pop.style.top = pop._t = top; }
  }
}
function schedulePlacePops() {
  if (!openPops.size || popRaf) { return; }
  popRaf = requestAnimationFrame(placeOpenPops);
}
function eachOpenPop(fn) {
  if (!openPops.size) { return; }
  Array.from(openPops).forEach(fn);
}
document.addEventListener("toggle", function (e) {
  var t = e.target;
  if (!t.classList) { return; }
  if (t.classList.contains("score-pop")) {
    if (t.open) {
      eachOpenPop(function (other) { if (other !== t) { other.open = false; delete other.dataset.hover; openPops.delete(other); } });
      openPops.add(t);
      schedulePlacePops();
    } else {
      openPops.delete(t);
    }
  } else if (t.classList.contains("api-menu")) {
    var s = t._sum || (t._sum = t.querySelector("summary"));
    if (s) { s.setAttribute("aria-expanded", t.open ? "true" : "false"); }
    openMenus = Math.max(0, openMenus + (t.open ? 1 : -1));
  }
}, true);
document.addEventListener("scroll", function () { if (openPops.size) { schedulePlacePops(); } }, { capture: true, passive: true });
window.addEventListener("resize", function () { if (openPops.size) { schedulePlacePops(); } }, { passive: true });
document.addEventListener("mouseover", function (e) {
  var d = e.target.closest && e.target.closest(".score-pop");
  if (d && !d.open) { d.dataset.hover = "1"; d.open = true; }
}, { passive: true });
document.addEventListener("mouseout", function (e) {
  var d = e.target.closest && e.target.closest(".score-pop");
  if (d && d.dataset.hover && !(e.relatedTarget && d.contains(e.relatedTarget))) {
    d.open = false;
    delete d.dataset.hover;
  }
}, { passive: true });
document.addEventListener("pointerenter", function (e) {
  var a = e.target && e.target.closest && e.target.closest("a[href]");
  if (a) { warmUrl(a.getAttribute("href")); }
}, { capture: true, passive: true });
document.addEventListener("touchstart", function (e) {
  var a = e.target && e.target.closest && e.target.closest("a[href]");
  if (a) { warmUrl(a.getAttribute("href")); }
}, { capture: true, passive: true });
document.addEventListener("click", function (e) {
  var t = e.target;
  if (!t.closest) { return; }
  var s = t.closest(".score-pop > summary");
  if (s && s.parentNode.dataset.hover) { e.preventDefault(); delete s.parentNode.dataset.hover; }
  var b = t.closest(".sort-btn");
  if (b) { sortBy(b); }
  var p = t.closest(".preset-btn");
  if (p) { applyPreset(p); }
  var again = t.closest(".drawer-copy");
  if (again) {
    var dr = again.closest(".verify-drawer"), pre = dr.querySelector(".cmd-preview");
    copyText(pre.textContent, pre, function (label) { setBtnLabel(again, label, "Copy again"); });
  }
  if (t.closest(".cb-clear")) {
    document.querySelectorAll(".compare-pick:checked").forEach(function (cb) { cb.checked = false; });
    for (var pi = 0; pi < picked.length; pi++) { picked[pi].checked = false; }
    picked = [];
    updateCompareBar();
  }
  var shut = t.closest(".drawer-close");
  if (shut) {
    var drawer = shut.closest(".verify-drawer"), src = drawer.srcBtn;
    closeDrawer(drawer);
    if (src) { src.focus(); }
  }
  if (openMenus) {
    document.querySelectorAll(".api-menu[open]").forEach(function (m) { if (!m.contains(t)) { m.open = false; } });
  }
});
document.addEventListener("keydown", function (e) {
  if (e.key === "Escape") {
    eachOpenPop(function (d) { d.open = false; delete d.dataset.hover; });
    if (openMenus) {
      document.querySelectorAll(".api-menu[open]").forEach(function (m) { m.open = false; m.querySelector("summary").focus(); });
    }
    closeDrawers();
  }
});
document.addEventListener("input", function (e) {
  if (e.target.classList && e.target.classList.contains("tbl-filter")) { applyFilter(e.target); }
});
document.addEventListener("change", function (e) {
  var t = e.target;
  if (!t.classList) { return; }
  if (t.classList.contains("compare-pick")) { onPick(t); }
  if (t.classList.contains("chain-select")) { applyChain(t); }
});
if (location.hash === "#tier-paid") {
  var paidBtn = document.querySelector('.tier-btn[data-tier="paid"]');
  if (paidBtn) { showTier(paidBtn); }
}
if (location.search && window.URLSearchParams) {
  var qs = new URLSearchParams(location.search), qp = qs.get("preset"), qc = qs.get("chain");
  var presetBtn = qp && document.querySelector('.preset-btn[data-preset="' + qp.replace(/[^a-z-]/g, "") + '"]');
  if (presetBtn) { applyPreset(presetBtn); }
  var chainSel = document.querySelector(".chain-select");
  if (qc && chainSel && Array.prototype.some.call(chainSel.options, function (o) { return o.value === qc; })) {
    chainSel.value = qc;
    applyChain(chainSel);
  }
}
document.querySelectorAll(".status-pill").forEach(function (pill) {
  if (pill.querySelector(".pill-seg")) { return; }
  var dot = pill.querySelector(".pill-dot"), parts = pill.textContent.split("\\u00b7").map(function (s) { return s.trim(); }).filter(Boolean);
  if (parts.length < 2) { return; }
  pill.textContent = "";
  parts.forEach(function (s, i) {
    var seg = pill.appendChild(el("span", "pill-seg", i < parts.length - 1 ? s + " \\u00b7" : s));
    if (i === 0 && dot) { seg.insertBefore(dot, seg.firstChild); }
  });
});
document.querySelectorAll(".compare-pick:checked").forEach(function (cb) { picked.push(cb); });
updateCompareBar();
(function () {
  var nav = document.querySelector(".primary-nav");
  if (!nav) { return; }
  var navRaf = 0;
  function navEnd() {
    navRaf = 0;
    var end = nav.scrollLeft + nav.clientWidth >= nav.scrollWidth - 2;
    if (nav._end !== end) { nav._end = end; nav.classList.toggle("at-end", end); }
  }
  function queueNavEnd() { if (!navRaf) { navRaf = requestAnimationFrame(navEnd); } }
  nav.addEventListener("scroll", queueNavEnd, { passive: true });
  window.addEventListener("resize", queueNavEnd, { passive: true });
  queueNavEnd();
})();
(function () {
  var bar = document.getElementById("compare-bar"), foot = document.querySelector("footer");
  if (!bar || !foot || !window.IntersectionObserver) { return; }
  // Hysteresis: dock above the footer once it is visible, undock only after it is >240px below the fold, so the bar
  // entering / leaving the flow (and shifting the footer by its own height) can never make the two states oscillate.
  new IntersectionObserver(function (es) {
    if (es[es.length - 1].isIntersecting && !bar.classList.contains("above-footer")) { bar.classList.add("above-footer"); }
  }).observe(foot);
  new IntersectionObserver(function (es) {
    if (!es[es.length - 1].isIntersecting && bar.classList.contains("above-footer")) { bar.classList.remove("above-footer"); }
  }, { rootMargin: "0px 0px 240px 0px" }).observe(foot);
})();
(()=>{var n=navigator,l=location,d=document,U="/api/v1/collect",s="s"+(crypto.randomUUID?crypto.randomUUID().slice(0,7):Math.random().toString(36).slice(2,9)),p={ref_host:d.referrer.split("/")[2]},k,v,u,b,pvSent=0;
if(n.doNotTrack=="1"||n.globalPrivacyControl===true)return;
try{s=sessionStorage.rv_sid||=s}catch{}
if(l.search)for([k,v]of new URLSearchParams(l.search))/^(utm_(source|medium|campaign)|ref)$/.test(k)&&(p[k]=v);
try{if(p.utm_source||p.ref||(p.ref_host&&p.ref_host!==l.hostname))sessionStorage.rv_src=JSON.stringify(p);else if(sessionStorage.rv_src)p=JSON.parse(sessionStorage.rv_src)}catch{}
var mq=window.matchMedia?matchMedia("(max-width:767px)"):null,vp=mq?(mq.matches?"mobile":"desktop"):"desktop";
if(mq&&mq.addEventListener)mq.addEventListener("change",e=>{vp=e.matches?"mobile":"desktop"});
var RULES=[[".verify-btn","verify_open","",0],[".drawer-copy","verify_copy","",0],[".cb-go","compare_go","",1],[".preset-btn","preset_change","preset",0],[".tco-preset","tco_interact","preset",0],[".tier-btn","tier_switch","tier",0],["a.pricing-link[data-track-provider]","provider_pricing_click","trackProvider",1],["a[data-track-provider]","provider_docs_click","trackProvider",1],["a[href^='https://github.com/rpcvitals']","repo_click","",1],["a[href^='/api/'],a[href='/mcp'],a[href^='/llms']","api_link_click","",1]];
function track(e,t,o){var j=JSON.stringify({event:e,sid:s,path:l.pathname,vp:vp,target:t,...p,...o});
n.sendBeacon?.(U,new Blob([j],{type:"text/plain"}))||fetch(U,{method:"POST",body:j,keepalive:!0}).catch(()=>{})}
d.addEventListener("click",e=>{var t=e.target;if(!t||!t.closest)return;for(var i=0;i<RULES.length;i++){var r=RULES[i];b=t.closest(r[0]);if(b){var ev=r[1],tg=(r[2]&&b.dataset[r[2]])||b.getAttribute("href")||u;if(r[3])track(ev,tg);else setTimeout(()=>track(ev,tg),0);return}}},true);
d.addEventListener("change",e=>{b=e.target;if(!b.matches)return;if(b.matches(".chain-select"))setTimeout(()=>track("filter_chain",b.value),0);else if(b.matches(".compare-pick")&&b.checked)setTimeout(()=>track("compare_pick",b.dataset.slug||""),0)});
function sendPv(){if(!pvSent&&!d.prerendering){pvSent=1;track("pageview",u)}}
if(d.prerendering)d.addEventListener("prerenderingchange",sendPv,{once:true});else deferIdle(sendPv);
window.addEventListener("pagehide",sendPv,{once:true});})();
""")

PRICING_JS = """
var tcoMix = null;
function tcoNum(d, keys) {
  for (var i = 0; i < keys.length; i++) {
    var v = d[keys[i]];
    v = typeof v === "string" ? parseFloat(v) : v;
    if (typeof v === "number" && isFinite(v)) { return v; }
  }
  return null;
}
function tcoParseMix(raw) {
  if (raw && typeof raw === "object") { return raw; }
  if (typeof raw === "string" && raw.charAt(0) === "{") { try { return JSON.parse(raw); } catch (e) {} }
  return { eth_call: 0.4, eth_blockNumber: 0.3, eth_getLogs: 0.2, archive_read: 0.1 };
}
function tcoUsd(n, dg) { return "$" + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: dg }); }
function tcoSet(c, n, dg, emptyTxt) {
  if (!c) { return; }
  var txt = n === null ? (emptyTxt || "Quote") : (n === 0 ? "$0" : tcoUsd(n, dg));
  if (c.textContent !== txt) { c.textContent = txt; }
  c.setAttribute("data-v", n === null ? "" : String(n));
}
function tcoDec(v) {
  if (typeof v === "boolean" || v === null || v === undefined) { return null; }
  var s = typeof v === "number" ? (isFinite(v) && v >= 0 ? String(v) : "") : (typeof v === "string" ? v.trim() : "");
  var m = /^(\\d+)(?:\\.(\\d+))?(?:[eE]([+-]?\\d+))?$/.exec(s);
  if (!m) { return null; }
  var d = m[1] + (m[2] || ""), e = (m[3] ? parseInt(m[3], 10) : 0) - (m[2] ? m[2].length : 0);
  return e >= 0 ? [BigInt(d) * (10n ** BigInt(e)), 0] : [BigInt(d), -e];
}
function tcoAdd(a, b) { var s = Math.max(a[1], b[1]); return [a[0] * (10n ** BigInt(s - a[1])) + b[0] * (10n ** BigInt(s - b[1])), s]; }
function tcoMul(a, b) { return [a[0] * b[0], a[1] + b[1]]; }
function tcoSubPos(a, b) {
  var s = Math.max(a[1], b[1]), d = a[0] * (10n ** BigInt(s - a[1])) - b[0] * (10n ** BigInt(s - b[1]));
  return d > 0n ? [d, s] : [0n, 0];
}
function tcoCents(a, b) {
  var s = Math.max(a[1], b[1]);
  var best = a[0] * (10n ** BigInt(s - a[1])) >= b[0] * (10n ** BigInt(s - b[1])) ? a : b;
  if (best[1] <= 2) { return Number(best[0] * (10n ** BigInt(2 - best[1]))) / 100; }
  var div = 10n ** BigInt(best[1] - 2), q = best[0] / div, r = best[0] % div;
  return Number(r * 2n >= div ? q + 1n : q) / 100;
}
function tcoBill(d, vDec, mix) {
  var unitRate = tcoDec(d.usd_per_1m_cu);
  if (unitRate === null || vDec === null) { return null; }
  var freeU = d.free_included_units == null ? [0n, 0] : tcoDec(d.free_included_units);
  var baseF = d.entry_base_usd_mo == null ? [0n, 0] : tcoDec(d.entry_base_usd_mo);
  if (freeU === null || baseF === null) { return null; }
  var fMap = { eth_call: "eth_call_cu", eth_blockNumber: "block_number_cu", eth_getLogs: "getlogs_cu_per_call", archive_read: "archive_cu" };
  var upr = [0n, 0], keys = Object.keys(mix);
  for (var k = 0; k < keys.length; k++) {
    var m = keys[k], w = tcoDec(mix[m]);
    if (w === null) { return null; }
    if (w[0] === 0n) { continue; }
    var fld = fMap[m];
    if (!fld) { return null; }
    var u = tcoDec(d[fld]);
    if (u === null && m === "archive_read") {
      var ec = tcoDec(d.eth_call_cu), am = d.archive_cu_multiplier == null ? [1n, 0] : tcoDec(d.archive_cu_multiplier);
      u = ec !== null && am !== null ? tcoMul(ec, am) : null;
    }
    if (u === null) { return null; }
    upr = tcoAdd(upr, tcoMul(w, u));
  }
  var billable = tcoSubPos(tcoMul(tcoMul(vDec, [1000000n, 0]), upr), freeU);
  var prod = tcoMul(billable, unitRate);
  return tcoCents(baseF, [prod[0], prod[1] + 6]);
}
function tcoCalc() {
  var table = document.getElementById("tco-table"), vol = document.getElementById("tco-vol");
  if (!table || !vol || !table.tBodies[0]) { return; }
  var vNum = parseFloat(vol.value), v = isFinite(vNum) && vNum >= 0 ? vNum : 0, vDec = tcoDec(v);
  var mix = tcoParseMix(tcoMix), body = table.tBodies[0], rows = [], best = null;
  for (var i = 0; i < body.rows.length; i++) {
    var r = body.rows[i], raw = r.getAttribute("data-pricing");
    if (!raw) { continue; }
    if (r._pd === undefined) { try { r._pd = JSON.parse(raw); } catch (err) { r._pd = null; } }
    var d = r._pd, noPaid = d && d.has_paid_tier === false;
    var bill = d && !noPaid ? tcoBill(d, vDec, mix) : null;
    var bc = r._bc || (r._bc = r.querySelector(".tco-bill")), ecCell = r._ec || (r._ec = r.querySelector(".tco-eff"));
    tcoSet(bc, bill, 2, noPaid ? "No Paid SLA" : "Quote");
    tcoSet(ecCell, bill !== null && v > 0 ? bill / v : null, 2, "-");
    r._cv = null;
    rows.push([r, bill]);
    if (bill !== null && bill >= 0 && (best === null || bill < best)) { best = bill; }
  }
  for (var j = 0; j < rows.length; j++) {
    var on = best !== null && rows[j][1] === best;
    if (rows[j][0]._bc) { rows[j][0]._bc.classList.toggle("cell-green", on); }
    if (rows[j][0]._ec) { rows[j][0]._ec.classList.toggle("cell-green", on); }
  }
  body._sc = null;
}
function tcoPreset(btn) {
  var box = btn.closest(".tco-controls") || document, vol = document.getElementById("tco-vol");
  box.querySelectorAll(".tco-preset").forEach(function (b) { b.setAttribute("aria-pressed", b === btn ? "true" : "false"); });
  if (vol && btn.dataset.vol) { vol.value = btn.dataset.vol; }
  if (btn.dataset.mix) { tcoMix = btn.dataset.mix; }
  tcoCalc();
}
document.addEventListener("click", function (e) {
  var t = e.target;
  if (!t.closest) { return; }
  var tp = t.closest(".tco-preset");
  if (tp) { tcoPreset(tp); }
  var pf = t.closest(".pm-f"), pm = t.closest(".pm-m"), pw = (pf || pm) && document.getElementById("pm-wrap");
  if (pf && pw) {
    var g = pf.dataset.g;
    pw.querySelectorAll(".pm-f").forEach(function (b) { b.setAttribute("aria-pressed", b === pf ? "true" : "false"); });
    pw.querySelectorAll("tbody tr").forEach(function (r) { r.hidden = g !== "all" && r.dataset.g !== g; });
  }
  if (pm && pw) {
    pw.dataset.mode = pm.dataset.mode || "usd";
    pw.querySelectorAll(".pm-m").forEach(function (b) { b.setAttribute("aria-pressed", b === pm ? "true" : "false"); });
  }
});
document.addEventListener("input", function (e) {
  if (e.target.id === "tco-vol") { tcoCalc(); }
});
if (document.getElementById("tco-table") && document.getElementById("tco-vol")) {
  var tcoOn = document.querySelector('.tco-preset[aria-pressed="true"]');
  if (tcoOn && tcoOn.dataset.mix) { tcoMix = tcoOn.dataset.mix; }
  tcoCalc();
}
"""
