"""Shared fixture: a probe fleet that is online and freshly measured, so a hand-written snapshot can meet the ranking quorum."""

from __future__ import annotations

from typing import Any, Collection


def online_probes(cfg: dict[str, Any], at: str, region_ids: Collection[str] | None = None) -> list[dict[str, Any]]:
    """``probes_status`` rows for every configured region; only ``region_ids`` (default: all of them) are online. Every
    configured provider has a valid Ethereum sample dated ``at``; it still counts only where the snapshot holds its latency."""
    return [{"region_id": r["id"], "city": r["city"], "status": "online" if region_ids is None or r["id"] in region_ids else "stale",
             "last_eth_sample_utc": at, "eth_sample_utc_by_provider": {p["name"]: at for p in cfg["providers"]}}
            for r in cfg["probe_regions"]]
