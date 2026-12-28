"""Pure-stdlib HTTP client for RPCVitals read-only telemetry, pricing, and citation endpoints."""

from __future__ import annotations

import json
import re
import unicodedata
import urllib.error
import urllib.request
from typing import Any

DEFAULT_BASE_URL = "https://rpcvitals.com"
DEFAULT_USER_AGENT = "rpcvitals-python/0.1.0"


class RPCVitalsError(RuntimeError):
    """Raised when an HTTP or JSON decoding error occurs against an RPCVitals endpoint."""


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_name.lower()).strip("-")


def canonical_compare_slug(provider_a: str, provider_b: str) -> str:
    sa, sb = slugify(provider_a), slugify(provider_b)
    if not sa or not sb or sa == sb:
        raise ValueError("compare requires two distinct non-empty provider names or slugs")
    return "-vs-".join(sorted((sa, sb)))


class RPCVitalsClient:
    """Read-only synchronous client using only Python's standard library."""

    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 15.0,
                 user_agent: str = DEFAULT_USER_AGENT) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.user_agent = user_agent

    def _get_json(self, path: str) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        req = urllib.request.Request(
            url,
            headers={"Accept": "application/json", "User-Agent": self.user_agent},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
        except urllib.error.HTTPError as exc:
            raise RPCVitalsError(f"HTTP {exc.code} fetching {url}") from exc
        except urllib.error.URLError as exc:
            raise RPCVitalsError(f"network error fetching {url}: {exc.reason}") from exc
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RPCVitalsError(f"invalid JSON from {url}: {exc}") from exc
        if not isinstance(data, dict):
            raise RPCVitalsError(f"unexpected JSON payload type from {url}")
        return data

    def get_leaderboard(self, tier: str = "public") -> dict[str, Any]:
        t = str(tier).strip().lower()
        if t not in ("public", "paid"):
            raise ValueError(f"tier must be 'public' or 'paid', got {tier!r}")
        path = "/api/v1/paid/leaderboard.json" if t == "paid" else "/api/v1/leaderboard.json"
        return self._get_json(path)

    def get_pricing(self) -> dict[str, Any]:
        return self._get_json("/api/v1/pricing.json")

    def get_workloads(self) -> dict[str, Any]:
        return self._get_json("/api/v1/workloads.json")

    def get_probes(self) -> dict[str, Any]:
        return self._get_json("/api/v1/probes.json")

    def get_citable(self) -> dict[str, Any]:
        return self._get_json("/api/citable.json")

    def get_stat(self, slug: str) -> dict[str, Any]:
        clean = slugify(slug)
        if not clean:
            raise ValueError("stat slug must be non-empty")
        return self._get_json(f"/api/stat/{clean}.json")

    def compare(self, provider_a: str, provider_b: str) -> dict[str, Any]:
        slug = canonical_compare_slug(provider_a, provider_b)
        return self._get_json(f"/api/v1/compare/{slug}.json")

    def recommend(self, *, goal: str = "balanced", paid_only: bool = False,
                  max_usd_per_1m: float | None = None, limit: int = 5) -> list[dict[str, Any]]:
        """Deterministic client-side ranking from live /api/v1/pricing.json and /api/v1/leaderboard.json."""
        pricing = self.get_pricing()
        lb = self.get_leaderboard()
        lb_by_slug = {slugify(str(r.get("provider") or "")): r for r in lb.get("providers") or [] if isinstance(r, dict)}
        out: list[dict[str, Any]] = []
        for p in pricing.get("providers") or []:
            if not isinstance(p, dict) or not p.get("provider"):
                continue
            has_paid = bool(p.get("has_paid_tier", True))
            if paid_only and not has_paid:
                continue
            mix = p.get("effective_usd_per_1m_mix")
            if max_usd_per_1m is not None and (mix is None or float(mix) > float(max_usd_per_1m)):
                continue
            row = lb_by_slug.get(slugify(str(p.get("slug") or p["provider"]))) or {}
            out.append({
                "provider": p["provider"],
                "slug": p.get("slug") or slugify(str(p["provider"])),
                "has_paid_tier": has_paid,
                "effective_usd_per_1m_mix": mix,
                "usd_per_1m_getlogs": p.get("usd_per_1m_getlogs"),
                "overall_score": row.get("overall_score"),
                "global_hub_p50_ms": row.get("global_hub_p50_ms"),
                "total_data_freshness_ms": row.get("total_data_freshness_ms"),
            })
        def _snum(val: Any) -> float:
            return float("inf") if val is None else float(val)

        g = str(goal or "balanced").lower()
        if g == "cost":
            out.sort(key=lambda r: (not r["has_paid_tier"], r["effective_usd_per_1m_mix"] is None,
                                    _snum(r["effective_usd_per_1m_mix"]), r["provider"]))
        elif g == "latency":
            out.sort(key=lambda r: (r["global_hub_p50_ms"] is None, _snum(r["global_hub_p50_ms"]), r["provider"]))
        elif g == "freshness":
            out.sort(key=lambda r: (r["total_data_freshness_ms"] is None,
                                    _snum(r["total_data_freshness_ms"]), r["provider"]))
        else:
            out.sort(key=lambda r: (r["overall_score"] is None, -float(r["overall_score"]) if r["overall_score"] is not None else 1.0,
                                    r["effective_usd_per_1m_mix"] is None,
                                    _snum(r["effective_usd_per_1m_mix"]), r["provider"]))
        return out[: max(1, int(limit))]
