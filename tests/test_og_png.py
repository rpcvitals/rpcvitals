"""RPCVitals OG PNG cards: valid PNG structure, exact 1200x630, deterministic, small, fast and None-tolerant."""

from __future__ import annotations

import pathlib
import struct
import sys
import time
import unittest
import zlib

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "site"))

import og_png  # noqa: E402

SITE = {"brand_name": "RPCVitals", "tagline": "Core RPC Vitals", "site_origin": "https://rpcvitals.com"}
DIMS = {"global_latency": 66.15, "block_freshness": 99.83, "total_data_freshness": 70.96,
        "method_consistency": 97.13, "reliability_ws": None, "efficiency_value": 68.74}
ROW_A = {"provider": "Provider Alpha", "tier": "public", "rank": 1, "overall_score": 78.07, "score_lo": 72.5,
         "score_hi": 83.6, "global_hub_p50_ms": 69.5, "global_hub_p95_ms": 175.0, "best_hub_ms": 16.0,
         "observed_at": "2026-12-18T10:00:13Z", "dimension_scores": DIMS}
ROW_B = {"provider": "Provider Beta (Paid) & Co | 100%?!", "tier": "paid", "rank": 2, "overall_score": 71.2,
         "global_hub_p50_ms": 88.0, "dimension_scores": {"latency": 80, "freshness": 60, "efficiency": 50}}
LB = {"snapshot_timestamp_utc": "2026-12-18T10:00:00Z", "providers": [ROW_B, ROW_A, {"provider": "Gamma"}]}
SAMPLES = {
    "home": lambda: og_png.render_home_og_png(SITE, LB),
    "compare": lambda: og_png.render_compare_og_png(SITE, ROW_A, ROW_B),
    "provider": lambda: og_png.render_provider_og_png(SITE, ROW_A),
    "chain": lambda: og_png.render_chain_og_png(SITE, "Ethereum", [ROW_A, ROW_B]),
    "generic": lambda: og_png.render_generic_og_png(
        SITE, "Methodology: how RPCVitals scores 6 dimensions", "Open, reproducible, 8 hubs; $0 to verify #1.",
        ["Open-source", "8 hubs", "6-Dim"]),
}
NASTY = {"provider": None, "rank": True, "overall_score": float("nan"), "global_hub_p50_ms": -5,
         "score_lo": "x", "dimension_scores": None, "observed_at": None}


def _chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    out, pos = [], 8
    while pos < len(data):
        (n,) = struct.unpack(">I", data[pos:pos + 4])
        kind, body = data[pos + 4:pos + 8], data[pos + 8:pos + 8 + n]
        (crc,) = struct.unpack(">I", data[pos + 8 + n:pos + 12 + n])
        assert crc == zlib.crc32(kind + body) & 0xFFFFFFFF, kind
        out.append((kind, body))
        pos += 12 + n
    return out


class OgPngTests(unittest.TestCase):
    def assertValidPng(self, data: bytes) -> None:
        self.assertIsInstance(data, bytes)
        self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
        self.assertEqual(og_png.parse_png_dimensions(data), (1200, 630))
        chunks = _chunks(data)
        self.assertEqual(chunks[0][0], b"IHDR")
        self.assertEqual(struct.unpack(">IIBBBBB", chunks[0][1]), (1200, 630, 8, 2, 0, 0, 0))
        self.assertEqual(chunks[-1], (b"IEND", b""))
        raw = zlib.decompress(b"".join(body for kind, body in chunks if kind == b"IDAT"))
        self.assertEqual(len(raw), 630 * (1 + 1200 * 3))
        self.assertEqual(raw[:: 1 + 1200 * 3], b"\x00" * 630)  # filter byte 0 on every scanline
        self.assertLess(len(data), 60 * 1024)

    def test_all_generators_valid_deterministic_and_fast(self) -> None:
        for name, fn in SAMPLES.items():
            with self.subTest(name):
                t0 = time.perf_counter()
                first = fn()
                elapsed = time.perf_counter() - t0
                self.assertValidPng(first)
                self.assertLess(elapsed, 0.5)
                self.assertEqual(first, fn())

    def test_missing_and_none_fields_do_not_crash(self) -> None:
        cases = [
            og_png.render_home_og_png(None, None), og_png.render_home_og_png({}, {"providers": [None, 1, NASTY]}),
            og_png.render_compare_og_png(None, None, None), og_png.render_compare_og_png({}, NASTY, {}),
            og_png.render_provider_og_png(None, None), og_png.render_provider_og_png({}, NASTY),
            og_png.render_chain_og_png(None, None, None), og_png.render_chain_og_png({}, "", [NASTY, "x"]),
            og_png.render_generic_og_png(None, None, None), og_png.render_generic_og_png({}, "", "", [None, "", "x" * 99]),
            og_png.render_generic_og_png(SITE, "café · title…" * 20, "w" * 500, ["b"] * 20),
        ]
        for data in cases:
            self.assertValidPng(data)

    def test_cards_differ_by_content(self) -> None:
        self.assertNotEqual(SAMPLES["home"](), og_png.render_home_og_png(SITE, {"providers": [ROW_A]}))
        self.assertNotEqual(og_png.render_chain_og_png(SITE, "Base", []), og_png.render_chain_og_png(SITE, "Eth", []))

    def test_parse_png_dimensions_rejects_garbage(self) -> None:
        for bad in (b"", b"GIF89a" + b"\x00" * 30, b"\x89PNG\r\n\x1a\n" + b"\x00" * 8, None):
            with self.assertRaises(ValueError):
                og_png.parse_png_dimensions(bad)  # type: ignore[arg-type]

    def test_font_covers_required_charset(self) -> None:
        import string
        for ch in string.ascii_letters + string.digits + " .,:;-_/%$#+()&|?!":
            self.assertIn(ch, og_png.FONT)
            self.assertEqual(len(og_png.FONT[ch]), 7)

    def test_unranked_provider_never_fabricates_rank_number(self) -> None:
        texts: list[str] = []
        orig_text = og_png.Canvas.text

        def spy_text(self_cv, x, y, text, scale, color, align="left"):
            texts.append(text)
            return orig_text(self_cv, x, y, text, scale, color, align)

        lb = {
            "snapshot_timestamp_utc": "2026-12-27T22:40:59Z",
            "providers": [
                {"provider": "Alpha", "rank": 1, "overall_score": 77.7, "global_hub_p50_ms": 84.3},
                {"provider": "ProvisionalRPC", "rank": None, "overall_score": 53.6, "global_hub_p50_ms": 65.3},
            ],
        }
        og_png.Canvas.text = spy_text  # type: ignore[method-assign]
        try:
            data = og_png.render_home_og_png(SITE, lb)
        finally:
            og_png.Canvas.text = orig_text  # type: ignore[method-assign]
        self.assertValidPng(data)
        self.assertIn("#1", texts)
        self.assertIn("Prov.", texts)
        self.assertNotIn("#2", texts)


if __name__ == "__main__":
    unittest.main()
