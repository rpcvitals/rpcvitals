#!/usr/bin/env python3
"""Pure backfill cost estimator shared by collector workload probes and static leaderboard builder.

Zero network, threading, or filesystem dependencies.
"""

from __future__ import annotations

from typing import Any


def estimate_backfill_cost(
    requests: int | None,
    pricing_entry: dict[str, Any] | None,
    blocks: int | None = None,
    logs: int | None = None,
) -> tuple[float | None, float | None]:
    """Return (total_cu, usd) for a getLogs backfill; (None, None) whenever the bill cannot be computed.

    Supports per-call (``getlogs_cu_per_call`` x ``archive_cu_multiplier``), per-block (``getlogs_cu_per_block``)
    and per-log (``getlogs_cu_per_log``) billing so span-sized or result-sized pricing is not mis-modelled.
    """
    if not requests or not pricing_entry:
        return None, None
    usd_per_1m = pricing_entry.get("usd_per_1m_cu")
    per_call = pricing_entry.get("getlogs_cu_per_call")
    per_block, per_log = pricing_entry.get("getlogs_cu_per_block"), pricing_entry.get("getlogs_cu_per_log")
    if usd_per_1m is None or (per_call is None and per_block is None and per_log is None):
        return None, None
    if (per_block is not None and blocks is None) or (per_log is not None and logs is None):
        return None, None
    mult = pricing_entry.get("archive_cu_multiplier")
    mult = 1.0 if mult is None else float(mult)
    total_cu = float(requests) * float(per_call or 0) * mult
    total_cu += float(blocks or 0) * float(per_block or 0) + float(logs or 0) * float(per_log or 0)
    return round(total_cu, 1), round(total_cu * float(usd_per_1m) / 1_000_000.0, 6)
