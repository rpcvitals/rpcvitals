#!/usr/bin/env python3
"""Deterministic 1200x630 Open Graph PNG cards for RPCVitals (pure stdlib: zlib + struct, no fonts, no CDN).

Pixels live in one ``bytearray`` RGB buffer; every primitive (rect, rounded rect, bar, 5x7 bitmap text) is reduced
to horizontal-span slice assignments, so a full card renders in a few milliseconds. Every label comes from the
caller's snapshot (NR-03: no provider name or domain is hard-coded here), numbers pass ``_num`` (finite,
non-negative, bools rejected), and missing / ``None`` fields degrade to ``n/a`` instead of raising.
"""

from __future__ import annotations

import math
import re
import struct
import zlib
from typing import Any

import site_config as sc

W, H = 1200, 630
PNG_SIG = b"\x89PNG\r\n\x1a\n"
BG, CARD, BORDER = "#0b0f17", "#121826", "#22304a"
PRIMARY, SECONDARY, TEXT, MUTED = "#3987e5", "#2ec4a7", "#eef4ff", "#93a4bd"
PAD = 64

# 5x7 bitmap font: <char><7 rows, one base-32 digit per row, bit 4 = leftmost column>. Space is implicit.
_FONT_SRC = (
    "0ehjlphe 14c4444e 2eh1248v 3v2421he 426aiv22 5vgu11he 668guhhe 7v124888 8ehhehhe 9ehhf12c Aehhhvhh"
    " Buhhuhhu Cehggghe Dsihhhis Evgguggv Fvgguggg Gehgnhhf Hhhhvhhh Ie44444e J72222ic Khikokih Lggggggv"
    " Mhrllhhh Nhhpljhh Oehhhhhe Puhhuggg Qehhhlid Ruhhukih Sfgge11u Tv444444 Uhhhhhhe Vhhhhha4 Whhhllla"
    " Xhha4ahh Yhhha444 Zv1248gv a00e1fhf bggmphhu c00egghe d11djhhf e00ehvge f698s888 g0fhhf1e hggmphhh"
    " i40c444e j20622ic kggikoki lc44444e m00qllhh n00mphhh o00ehhhe p00uhugg q00djf11 r00mpggg s00ege1u"
    " t88s8896 u00hhhjd v00hhha4 w00hhlla x00ha4ah y00hhf1e z00v248v .00000cc ,0000c48 :0cc0cc0"
    " ;0cc0c48 -000v000 _000000v /01248g0 %op248j3 $4fke5u4 #aavavaa +044v440 (2488842 )8422248 &cik8lid"
    " |4444444 ?eh12404 !4444404 =00v0v00 >8421248 <248g842 *04lel40 'c480000 @eh1dlle"
)


def _glyph_spans(rows: str) -> tuple[tuple[tuple[int, int], ...], ...]:
    """Per row: the (start column, run length) of each lit run, so text draws as merged horizontal spans."""
    return tuple(tuple((m.start(), m.end() - m.start()) for m in re.finditer("1+", f"{int(ch, 32):05b}"))
                 for ch in rows)


FONT = {tok[0]: _glyph_spans(tok[1:]) for tok in _FONT_SRC.split()}
FONT[" "] = ((),) * 7
_TRANSLIT = str.maketrans({"·": "|", "…": "...", "–": "-", "—": "-", "×": "x", "\t": " ", "\n": " "})
DIMS = (("global_latency", "Latency"), ("block_freshness", "Block Fresh"), ("total_data_freshness", "Data Fresh"),
        ("method_consistency", "Consistency"), ("reliability_ws", "Reliability"), ("efficiency_value", "Efficiency"))
_ALIASES = {"latency": "global_latency", "freshness": "block_freshness", "total_freshness": "total_data_freshness",
            "consistency": "method_consistency", "reliability": "reliability_ws", "efficiency": "efficiency_value"}


def _rgb(hex_color: str) -> bytes:
    return bytes.fromhex(hex_color.lstrip("#"))


class Canvas:
    """24-bit RGB canvas; all drawing is clipped, horizontal-span slice assignment."""

    def __init__(self, w: int = W, h: int = H, bg: str = BG) -> None:
        self.w, self.h = w, h
        self.buf = bytearray(_rgb(bg) * (w * h))

    def hline(self, x: int, y: int, n: int, rgb: bytes) -> None:
        x0, x1 = max(0, x), min(self.w, x + n)
        if 0 <= y < self.h and x1 > x0:
            off = (y * self.w + x0) * 3
            self.buf[off:off + (x1 - x0) * 3] = rgb * (x1 - x0)

    def rect(self, x: int, y: int, w: int, h: int, color: str) -> None:
        x0, x1 = max(0, x), min(self.w, x + w)
        row, stride = _rgb(color) * (x1 - x0), self.w * 3
        for yy in range(max(0, y), min(self.h, y + h)):
            off = yy * stride + x0 * 3
            self.buf[off:off + len(row)] = row

    def rrect(self, x: int, y: int, w: int, h: int, r: int, color: str) -> None:
        r, rgb = max(0, min(r, w // 2, h // 2)), _rgb(color)
        for dy in range(r):
            d = r - dy - 0.5
            inset = r - int(math.sqrt(max(0.0, r * r - d * d)) + 0.5)
            self.hline(x + inset, y + dy, w - 2 * inset, rgb)
            self.hline(x + inset, y + h - 1 - dy, w - 2 * inset, rgb)
        self.rect(x, y + r, w, h - 2 * r, color)

    def panel(self, x: int, y: int, w: int, h: int, r: int = 14, fill: str = CARD, edge: str = BORDER) -> None:
        self.rrect(x, y, w, h, r, edge)
        self.rrect(x + 2, y + 2, w - 4, h - 4, max(0, r - 2), fill)

    def bar(self, x: int, y: int, w: int, h: int, frac: float | None, color: str, rtl: bool = False) -> None:
        """Progress bar: rounded track + fill; ``None`` keeps only the track (never drawn as a 0 score)."""
        self.rrect(x, y, w, h, h // 2, BORDER)
        if frac is not None and frac > 0:
            fw = max(h, int(round(w * min(1.0, frac))))
            self.rrect(x + w - fw if rtl else x, y, fw, h, h // 2, color)

    def text(self, x: int, y: int, s: str, scale: int = 3, color: str = TEXT, align: str = "left") -> int:
        """Draw ``s`` with its top edge at ``y``; returns the drawn width in pixels."""
        tw, rgb = text_width(s, scale), _rgb(color)
        x -= {"right": tw, "center": tw // 2}.get(align, 0)
        for i, ch in enumerate(s):
            glyph, gx = FONT.get(ch) or FONT["?"], x + i * 6 * scale
            for gy, spans in enumerate(glyph):
                for c, n in spans:
                    for k in range(scale):
                        self.hline(gx + c * scale, y + gy * scale + k, n * scale, rgb)
        return tw

    def to_png(self) -> bytes:
        stride, mv = self.w * 3, memoryview(self.buf)
        comp = zlib.compressobj(6)
        parts: list[bytes] = []
        for i in range(0, len(self.buf), stride):
            parts.append(comp.compress(b"\x00"))
            parts.append(comp.compress(mv[i:i + stride]))
        parts.append(comp.flush())
        ihdr = struct.pack(">IIBBBBB", self.w, self.h, 8, 2, 0, 0, 0)
        return PNG_SIG + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", b"".join(parts)) + _chunk(b"IEND", b"")


def _chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def text_width(s: str, scale: int) -> int:
    return max(0, len(s) * 6 * scale - scale)


def parse_png_dimensions(data: bytes) -> tuple[int, int]:
    """(width, height) from the PNG signature + leading IHDR chunk; raises ``ValueError`` on anything else."""
    if not isinstance(data, (bytes, bytearray)) or len(data) < 24 or data[:8] != PNG_SIG or data[12:16] != b"IHDR":
        raise ValueError("not a PNG with a leading IHDR chunk")
    return struct.unpack(">II", bytes(data[16:24]))


def _d(v: Any) -> dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _num(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    n = float(v)
    return n if math.isfinite(n) and 0.0 <= n <= 1e9 else None


def _score(v: Any) -> float | None:
    n = _num(v)
    return None if n is None else min(n, 100.0)


def _f1(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1f}"


def _clean(v: Any, n: int) -> str:
    """Printable 5x7-font text, truncated to ``n`` chars with ``...``; unknown glyphs render as ``?``."""
    s = "" if v is None else " ".join(str(v).translate(_TRANSLIT).split())
    s = "".join(ch if ch in FONT else "?" for ch in s)
    return s if len(s) <= n else s[: max(0, n - 3)].rstrip() + "..."


def _fits(width: int, scale: int) -> int:
    return max(1, (width + scale) // (6 * scale))


def _wrap(s: str, n: int, max_lines: int) -> list[str]:
    lines: list[str] = []
    for word in s.split():
        if lines and len(lines[-1]) + 1 + len(word) <= n:
            lines[-1] += " " + word
        else:
            lines.append(word)
    if len(lines) > max_lines:
        lines = lines[: max_lines - 1] + [" ".join(lines[max_lines - 1:])]
    return [_clean(line, n) for line in lines]


def _dim_scores(raw: Any) -> dict[str, float | None]:
    out: dict[str, float | None] = {k: None for k, _ in DIMS}
    for k, v in _d(raw).items():
        dim = _ALIASES.get(k, k)
        if dim in out and out[dim] is None:
            out[dim] = _score(v)
    return out


def _name(p: dict[str, Any], default: str) -> str:
    return str(p.get("provider") or p.get("name") or default)


def _overall(p: dict[str, Any]) -> float | None:
    return next((v for v in (_score(p.get("overall_score")), _score(p.get("score_6d")),
                             _score(p.get("composite_score")), _score(p.get("score"))) if v is not None), None)


def _p50(p: dict[str, Any]) -> float | None:
    return next((v for v in (_num(p.get("global_hub_p50_ms")), _num(p.get("p50_ms"))) if v is not None), None)


def _ranked(rows: Any, limit: int) -> list[dict[str, Any]]:
    """Rows sorted by explicit rank, then by score desc, then name (deterministic for equal inputs)."""
    rs = [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)]
    rs.sort(key=lambda r: (_num(r.get("rank")) if _num(r.get("rank")) is not None else 1e9,
                           -(_overall(r) or -1.0), _name(r, "")))
    return rs[:limit]


def _chrome(site_cfg: Any, footer: str = "") -> Canvas:
    cfg = _d(site_cfg)
    cv = Canvas()
    cv.rect(0, 0, W * 2 // 3, 6, PRIMARY)
    cv.rect(W * 2 // 3, 0, W - W * 2 // 3, 6, SECONDARY)
    cv.rrect(PAD, 40, 56, 56, 12, PRIMARY)  # brand mark: three rising "vitals" bars
    for i, (hgt, col) in enumerate(((14, TEXT), (24, TEXT), (34, SECONDARY))):
        cv.rect(PAD + 12 + i * 12, 40 + 45 - hgt, 8, hgt, col)
    cv.text(PAD + 76, 42, _clean(cfg.get("brand_name") or "RPCVitals", 24), 4, TEXT)
    cv.text(PAD + 76, 78, _clean(cfg.get("tagline") or cfg.get("brand_tagline") or "Core RPC Vitals", 40), 2, MUTED)
    host = str(cfg.get("site_origin") or "").split("://", 1)[-1].rstrip("/")
    if host:
        cv.text(W - PAD, 58, _clean(host, 30), 3, MUTED, "right")
    cv.rect(PAD, 568, W - 2 * PAD, 2, BORDER)
    cv.text(PAD, 588, "Independent | Open-source | Reproducible", 2, MUTED)
    if footer:
        cv.text(W - PAD, 588, _clean(footer, 44), 2, MUTED, "right")
    return cv


def _stamp(v: Any) -> str:
    s = str(v or "")[:16].replace("T", " ")
    return f"Snapshot {s} UTC" if s else ""


def _rank_rows(cv: Canvas, rows: list[dict[str, Any]], y0: int, row_h: int) -> None:
    if not rows:
        cv.panel(PAD, y0, W - 2 * PAD, 120)
        cv.text(W // 2, y0 + 46, "No ranked providers in this snapshot", 3, MUTED, "center")
        return
    for i, r in enumerate(rows):
        y, score = y0 + i * row_h, _overall(r)
        cv.panel(PAD, y, W - 2 * PAD, row_h - 10, 10)
        mid = y + (row_h - 10) // 2
        rank = _num(r.get("rank"))
        rank_txt = f"#{int(rank)}" if rank is not None else ("Prov." if score is not None else "-")
        cv.text(PAD + 22, mid - 10, rank_txt, 3, SECONDARY if rank == 1 else MUTED)
        cv.text(PAD + 110, mid - 10, _clean(_name(r, "Unnamed provider"), 22), 3, TEXT)
        cv.bar(520, mid - 8, 300, 16, None if score is None else score / 100.0, SECONDARY if rank == 1 else PRIMARY)
        cv.text(924, mid - 10, _f1(score), 3, TEXT, "right")
        cv.text(W - PAD - 22, mid - 7, f"P50 {_f1(_p50(r))} ms", 2, MUTED, "right")


def _dim_bars(cv: Canvas, x: int, y: int, w: int, scores: dict[str, float | None], color: str) -> None:
    for i, (key, label) in enumerate(DIMS):
        yy, v = y + i * 52, scores[key]
        cv.text(x, yy, label, 2, MUTED)
        cv.text(x + w, yy, _f1(v), 2, TEXT, "right")
        cv.bar(x, yy + 22, w, 14, None if v is None else v / 100.0, color)


def render_home_og_png(site_cfg: dict, lb: dict) -> bytes:
    data = _d(lb)
    cv = _chrome(site_cfg, _stamp(data.get("snapshot_timestamp_utc")))
    cv.text(PAD, 132, "Global Web3 RPC Leaderboard", 5, TEXT)
    if sc.ranking_paused(data):
        g = data["global_ranking"]
        cv.panel(PAD, 186, W - 2 * PAD, 340)
        cv.text(W // 2, 250, "Global ranking paused", 6, TEXT, "center")
        for j, line in enumerate((
                "Insufficient probe coverage", f"{g.get('verified_regions')}/{g.get('required_regions')} regions verified",
                f"{g.get('distinct_continents')}/{g.get('required_continents')} continents verified",
                "Only per-region measurements are shown")):
            cv.text(W // 2, 340 + j * 40, _clean(line, 60), 3, MUTED, "center")
        return cv.to_png()
    cv.text(W - PAD, 146, "6-Dim Score / 100", 2, MUTED, "right")
    _rank_rows(cv, _ranked(data.get("providers") or data.get("rows"), 5), 186, 76)
    return cv.to_png()


def render_compare_og_png(site_cfg: dict, prov_a: dict, prov_b: dict) -> bytes:
    pa, pb = _d(prov_a), _d(prov_b)
    sa = _dim_scores(pa.get("dimension_scores") or pa.get("scores"))
    sb = _dim_scores(pb.get("dimension_scores") or pb.get("scores"))
    both = [k for k, _ in DIMS if sa[k] is not None and sb[k] is not None]
    wa = sum(1 for k in both if sa[k] > sb[k])  # type: ignore[operator]
    wb = sum(1 for k in both if sb[k] > sa[k])  # type: ignore[operator]
    paused = sc.PAUSED_RANK_STATUS in (pa.get("rank_status"), pb.get("rank_status"))
    cv = _chrome(site_cfg, f"Leads: {wa} vs {wb} of {len(both)} dims" if both else
                 "Global ranking paused" if paused else "No overlapping dimensions")
    for x0, p, color, default in ((PAD, pa, PRIMARY, "Provider A"), (W // 2 + 16, pb, SECONDARY, "Provider B")):
        cv.panel(x0, 124, W // 2 - PAD - 16, 166)
        cv.rect(x0 + 2, 126, W // 2 - PAD - 20, 6, color)
        cv.text(x0 + 26, 150, _clean(_name(p, default), 22), 4, TEXT)
        sw = cv.text(x0 + 26, 196, _f1(_overall(p)), 9, TEXT)
        cv.text(x0 + 42 + sw, 240, "/ 100", 3, MUTED)
        cv.text(x0 + W // 2 - PAD - 42, 252, f"P50 {_f1(_p50(p))} ms", 2, MUTED, "right")
    for i, (key, label) in enumerate(DIMS):
        yy = 312 + i * 42
        cv.text(W // 2, yy + 2, label, 2, MUTED, "center")
        cv.bar(140, yy, 360, 18, None if sa[key] is None else sa[key] / 100.0, PRIMARY, rtl=True)
        cv.bar(700, yy, 360, 18, None if sb[key] is None else sb[key] / 100.0, SECONDARY)
        cv.text(128, yy + 2, _f1(sa[key]), 2, TEXT, "right")
        cv.text(1072, yy + 2, _f1(sb[key]), 2, TEXT)
    return cv.to_png()


def render_provider_og_png(site_cfg: dict, row: dict) -> bytes:
    r = _d(row)
    cv = _chrome(site_cfg, _stamp(r.get("observed_at")))
    cv.panel(PAD, 124, 500, 428)
    tier = _clean(str(r.get("tier") or "").upper(), 10)
    rank = _num(r.get("rank"))
    badge = " | ".join(x for x in (f"#{int(rank)}" if rank is not None else "", tier) if x)
    if badge:
        bw = text_width(badge, 2) + 28
        cv.panel(PAD + 28, 148, bw, 32, 16, CARD, SECONDARY)
        cv.text(PAD + 42, 157, badge, 2, TEXT)
    for j, line in enumerate(_wrap(_clean(_name(r, "Unnamed provider"), 40), 13, 2)):
        cv.text(PAD + 28, 200 + j * 50, line, 6, TEXT)
    score = _overall(r)
    sw = cv.text(PAD + 28, 316, _f1(score), 10, TEXT)
    cv.text(PAD + 44 + sw, 362, "/ 100", 3, MUTED)
    lo, hi = _score(r.get("score_lo")), _score(r.get("score_hi"))
    if r.get("rank_status") == sc.PAUSED_RANK_STATUS:
        cv.text(PAD + 28, 404, "Global ranking paused", 2, MUTED)
    elif lo is not None and hi is not None:
        cv.text(PAD + 28, 404, f"Score range {_f1(lo)} - {_f1(hi)}", 2, MUTED)
    cv.bar(PAD + 28, 434, 444, 14, None if score is None else score / 100.0, SECONDARY)
    req_p95 = _num(r.get("request_p95_ms"))  # request-level tail; without one the slowest hub is shown as just that
    tail = ("Request P95", req_p95) if req_p95 is not None else ("Worst hub", _num(r.get("worst_hub_ms")))
    p50_label = "Region P50" if r.get("rank_status") == sc.PAUSED_RANK_STATUS else "Global P50"
    for j, (label, v) in enumerate(((p50_label, _p50(r)), tail, ("Best hub", _num(r.get("best_hub_ms"))))):
        cv.text(PAD + 28, 468 + j * 28, f"{label:<11} {_f1(v)} ms", 2, MUTED if j else TEXT)
    cv.panel(596, 124, W - PAD - 596, 428)
    cv.text(624, 146, "6-Dim Breakdown", 3, TEXT)
    _dim_bars(cv, 624, 194, W - PAD - 652, _dim_scores(r.get("dimension_scores") or r.get("scores")), PRIMARY)
    return cv.to_png()


def render_chain_og_png(site_cfg: dict, chain_label: str, rows: list[dict], paused: bool = False) -> bytes:
    """Measured providers of one chain, lowest P50 first; ``paused`` keeps the caller's order and shows no positions."""
    rs = [r for r in (rows if isinstance(rows, list) else []) if isinstance(r, dict)]
    measured = [r for r in rs if _p50(r) is not None]
    measured = (measured if paused else sorted(measured, key=lambda r: (_p50(r), _name(r, ""))))[:5]
    stamp = next((_stamp(r.get("observed_at")) for r in measured if r.get("observed_at")), "")
    cv = _chrome(site_cfg, stamp)
    cv.text(PAD, 132, _clean(f"{_clean(chain_label, 24) or 'Multichain'} RPC Latency", 34), 5, TEXT)
    cv.text(W - PAD, 146, "Global ranking paused" if paused else f"{len(measured)} measured (P50 asc)", 2, MUTED, "right")
    if not measured:
        cv.panel(PAD, 186, W - 2 * PAD, 120)
        cv.text(W // 2, 232, "No measured chain latency in this snapshot", 3, MUTED, "center")
        return cv.to_png()
    hi_ms = max(_p50(r) or 1.0 for r in measured)
    for i, r in enumerate(measured):
        y, ms = 186 + i * 76, _p50(r) or 0.0
        first = i == 0 and not paused
        cv.panel(PAD, y, W - 2 * PAD, 66, 10)
        mid = y + 33
        cv.text(PAD + 22, mid - 10, "-" if paused else f"#{i + 1}", 3, SECONDARY if first else MUTED)
        cv.text(PAD + 110, mid - 10, _clean(_name(r, "Unnamed provider"), 22), 3, TEXT)
        cv.bar(520, mid - 8, 360, 16, min(1.0, ms / hi_ms) if hi_ms > 0 else 0.0, SECONDARY if first else PRIMARY)
        cv.text(W - PAD - 22, mid - 10, f"{_f1(ms)} ms", 3, TEXT, "right")
    return cv.to_png()


def render_generic_og_png(site_cfg: dict, title: str, subtitle: str, badges: list[str] | None = None) -> bytes:
    cv = _chrome(site_cfg)
    cv.panel(PAD, 124, W - 2 * PAD, 428)
    cv.rect(PAD + 2, 144, 6, 388, PRIMARY)
    inner = W - 2 * PAD - 80
    y = 160
    for line in _wrap(_clean(title, 90) or "RPCVitals", _fits(inner, 6), 2):
        cv.text(PAD + 44, y, line, 6, TEXT)
        y += 58
    y += 12
    for line in _wrap(_clean(subtitle, 200), _fits(inner, 3), 3):
        cv.text(PAD + 44, y, line, 3, MUTED)
        y += 32
    x = PAD + 44
    for i, b in enumerate([s for s in (_clean(b, 22) for b in (badges or []) if b is not None) if s][:5]):
        bw = text_width(b, 2) + 32
        if x + bw > W - PAD - 24:
            break
        cv.panel(x, 482, bw, 40, 20, CARD, SECONDARY if i % 2 else PRIMARY)
        cv.text(x + 16, 495, b, 2, TEXT)
        x += bw + 14
    return cv.to_png()
