#!/usr/bin/env python3
"""RPCVitals inline SVG icon set: brand mark, favicon, provider badges and chain badges.

Pure stdlib, self-contained XML: no CDN, no web fonts, no ``id`` attributes (any number of copies can share one
page) and no ``style=`` attributes (the CSP stays hash-pinned). Provider badges are keyed by config slug only --
never by domain or URL (NR-03) -- and every provider gets the same badge geometry; an unknown slug gets a stable
hash-derived color, so a newly configured provider needs no code change.
"""

from __future__ import annotations

import colorsys
import hashlib
import html
import re
from typing import Any

BRAND_NAME = "RPCVitals"
BRAND_TAGLINE = "Core RPC Vitals"
FONT = 'font-family="system-ui,-apple-system,Segoe UI,Roboto,sans-serif"'
XMLNS = 'xmlns="http://www.w3.org/2000/svg"'

# Brand mark: rounded dark base, cyan heartbeat trace, emerald block nodes at both ends.
LOGO_BASE, LOGO_EDGE, LOGO_PULSE, LOGO_NODE = "#0b1220", "#1e2b44", "#22d3ee", "#10b981"
LOGO_PULSE_POINTS = "6.4,17.5 10.2,17.5 13,9.5 17,24 20,13.5 22.4,17.5 25.6,17.5"

# slug -> (badge color, monogram). Identical geometry for every provider; color only aids recognition and the
# monogram is the primary (non-color) identity cue. All colors keep white text >= 4.5:1.
PROVIDER_BADGES: dict[str, tuple[str, str]] = {
    "alchemy": ("#4f46e5", "Al"),
    "ankr": ("#1d6fd8", "An"),
    "blockvectra": ("#0e7490", "BV"),
    "drpc": ("#c2410c", "dR"),
    "infura": ("#be123c", "In"),
    "publicnode": ("#15803d", "PN"),
    "quicknode": ("#a21caf", "QN"),
    "tenderly": ("#6d28d9", "Te"),
}
FALLBACK_BADGE = "#475569"

_W = "#ffffff"
# chain -> (background, glyph markup on a 24x24 canvas).
CHAIN_BADGES: dict[str, tuple[str, str]] = {
    "eth": ("#627eea", f'<path d="M12 3.6 17 12.2 12 15.1 7 12.2Z" fill="{_W}"/>'
                       f'<path d="M12 16.3 17 13.4 12 20.4 7 13.4Z" fill="{_W}" fill-opacity="0.75"/>'),
    "base": ("#0052ff", f'<circle cx="12" cy="12" r="6.6" fill="{_W}"/>'
                        '<path d="M5.4 12H13.6" stroke="#0052ff" stroke-width="2.2"/>'),
    "arbitrum": ("#1b4add", f'<path d="M7 17.5 12 6 17 17.5" fill="none" stroke="{_W}" stroke-width="2.4" '
                            'stroke-linecap="round" stroke-linejoin="round"/>'
                            '<path d="M9.4 13.4H14.6" stroke="#28a0f0" stroke-width="2"/>'),
    "optimism": ("#ff0420", f'<text x="12" y="15.6" font-size="9.5" font-weight="800" text-anchor="middle" '
                            f'fill="{_W}" {FONT}>OP</text>'),
    "bsc": ("#f0b90b", '<path d="M12 5.2 18.8 12 12 18.8 5.2 12Z" fill="none" stroke="#1e1a0f" stroke-width="2"/>'
                       '<path d="M12 9.6 14.4 12 12 14.4 9.6 12Z" fill="#1e1a0f"/>'),
    "polygon": ("#7b3fe4", f'<path d="M12 5.5 17.6 8.75V15.25L12 18.5 6.4 15.25V8.75Z" fill="none" stroke="{_W}" '
                           'stroke-width="2.2" stroke-linejoin="round"/>'),
    "avalanche": ("#e84142", f'<path d="M12 5.6 18.4 17.4H5.6Z" fill="{_W}"/>'
                             '<path d="M10.2 17.4 12 14.2 13.8 17.4Z" fill="#e84142"/>'),
    "solana": ("#141327", '<path d="M8.2 7H18.4L15.8 9.4H5.6Z M5.6 10.8H15.8L18.4 13.2H8.2Z M8.2 14.6H18.4L15.8 17H5.6Z" '
                          'fill="#14f195"/>'),
    "zksync": ("#3e4396", f'<path d="M5.5 12 10 7.6V10.4H15V12Z M18.5 12 14 16.4V13.6H9V12Z" fill="{_W}"/>'),
    "linea": ("#121212", '<path d="M8.6 6.4V17.4H16.4" fill="none" stroke="#61dfff" stroke-width="2.6"/>'
                         '<circle cx="16.4" cy="7.6" r="1.8" fill="#61dfff"/>'),
    "scroll": ("#ffdbb0", '<text x="12" y="15.8" font-size="10" font-weight="800" text-anchor="middle" '
                          f'fill="#3c2a10" {FONT}>Sc</text>'),
}
CHAIN_ALIASES: dict[str, str] = {
    "ethereum": "eth", "mainnet": "eth", "arb": "arbitrum", "arbitrum-one": "arbitrum", "op": "optimism",
    "bnb": "bsc", "bnb-chain": "bsc", "matic": "polygon", "pol": "polygon", "avax": "avalanche",
    "sol": "solana", "zksync-era": "zksync", "zk-sync": "zksync",
}


def esc(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _size(v: Any, default: int, lo: int = 8, hi: int = 512) -> int:
    """Integer pixel size clamped to [lo, hi]; bools / non-ints fall back to ``default``."""
    if isinstance(v, bool) or not isinstance(v, int):
        return default
    return max(lo, min(hi, v))


def _norm_slug(slug: Any, name: Any = "") -> str:
    return re.sub(r"[^a-z0-9]+", "", str(slug or name or "").lower())


def _hash_color(key: str) -> str:
    """Stable mid-dark color from SHA-256 of ``key`` (white text stays readable on every hue)."""
    hue = int.from_bytes(hashlib.sha256(key.encode("utf-8")).digest()[:4], "big") % 360
    r, g, b = colorsys.hls_to_rgb(hue / 360.0, 0.36, 0.62)
    return "#{:02x}{:02x}{:02x}".format(round(r * 255), round(g * 255), round(b * 255))


def _text_on(bg: str) -> str:
    """Black or white ink, whichever has the higher WCAG contrast against ``bg``."""
    def lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (int(bg[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lum = 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)
    return "#111111" if (lum + 0.05) / 0.05 > 1.05 / (lum + 0.05) else _W


def _monogram(name: str, slug: str) -> str:
    """Two-letter monogram: initials of the first two words, else first letter + next capital, else 2 letters."""
    words = re.findall(r"[A-Za-z0-9]+", name or slug)
    if not words:
        return "?"
    if len(words) >= 2:
        return (words[0][0] + words[1][0]).upper()
    w = words[0]
    caps = re.findall(r"[A-Z]", w[1:])
    return (w[0] + caps[0]).upper() if caps else w[:2].capitalize()


def _badge(cls: str, data: str, size: int, label: str, inner: str) -> str:
    t = esc(label)
    return (f'<svg class="{cls}" {data} {XMLNS} width="{size}" height="{size}" viewBox="0 0 24 24" '
            f'role="img" aria-label="{t}"><title>{t}</title>{inner}</svg>')


def _logo_body() -> str:
    return (f'<rect x="1" y="1" width="30" height="30" rx="7" fill="{LOGO_BASE}" stroke="{LOGO_EDGE}"/>'
            f'<polyline points="{LOGO_PULSE_POINTS}" fill="none" stroke="{LOGO_PULSE}" stroke-width="2.4" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
            f'<rect x="2.6" y="15.9" width="3.2" height="3.2" rx="0.6" fill="{LOGO_NODE}"/>'
            f'<rect x="26.2" y="15.9" width="3.2" height="3.2" rx="0.6" fill="{LOGO_NODE}"/>'
            f'<circle cx="13" cy="9.5" r="1.5" fill="{LOGO_NODE}"/>')


def brand_logo_svg(size: int = 24) -> str:
    """Inline brand mark (square), crisp from 16px up; ``size`` is clamped to 8..512 px."""
    s = _size(size, 24)
    return (f'<svg class="brand-logo" {XMLNS} width="{s}" height="{s}" viewBox="0 0 32 32" role="img" '
            f'aria-label="{BRAND_NAME}"><title>{BRAND_NAME}</title>{_logo_body()}</svg>')


def favicon_svg() -> str:
    """Complete standalone 32x32 ``favicon.svg`` document."""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<svg {XMLNS} width="32" height="32" viewBox="0 0 32 32">'
            f'<title>{BRAND_NAME}</title>{_logo_body()}</svg>\n')


def provider_badge_color(name: str, slug: str = "") -> str:
    """Badge color for a provider: curated for known slugs, stable SHA-256 hue otherwise."""
    key = _norm_slug(slug, name)
    if not key:
        return FALLBACK_BADGE
    return PROVIDER_BADGES[key][0] if key in PROVIDER_BADGES else _hash_color(key)


def provider_badge_svg(name: str, slug: str = "", size: int = 18) -> str:
    """Rounded-square monogram badge; identical geometry for every provider (NR-03: slug-keyed, no domains)."""
    key = _norm_slug(slug, name)
    label = str(name or slug or "Unknown provider")
    mono = PROVIDER_BADGES[key][1] if key in PROVIDER_BADGES else _monogram(str(name or ""), key)
    bg = provider_badge_color(str(name or ""), key)
    inner = (f'<rect x="0.5" y="0.5" width="23" height="23" rx="6" fill="{bg}"/>'
             f'<text x="12" y="16" font-size="10.5" font-weight="700" text-anchor="middle" '
             f'fill="{_text_on(bg)}" {FONT}>{esc(mono)}</text>')
    return _badge("provider-badge", f'data-slug="{esc(key)}"', _size(size, 18), label, inner)


def chain_badge_svg(chain: str, size: int = 18) -> str:
    """Circular chain badge with a geometric glyph; unknown chains get a neutral slate monogram badge."""
    raw = str(chain or "").strip().lower()
    key = CHAIN_ALIASES.get(raw, raw)
    if key in CHAIN_BADGES:
        bg, glyph = CHAIN_BADGES[key]
        label = key
    else:
        letters = re.sub(r"[^a-z0-9]", "", raw)[:2].upper() or "?"
        bg, label = FALLBACK_BADGE, raw or "unknown chain"
        glyph = (f'<text x="12" y="15.6" font-size="9.5" font-weight="700" text-anchor="middle" '
                 f'fill="{_W}" {FONT}>{esc(letters)}</text>')
    inner = f'<circle cx="12" cy="12" r="11.5" fill="{bg}"/>{glyph}'
    return _badge("chain-badge", f'data-chain="{esc(key or "unknown")}"', _size(size, 18), label, inner)
