"""SQLite (WAL) rolling evidence store for RPCVitals (Python 3 stdlib only).

Idempotent ingest keyed on ``record_id``; every record is type-checked, redacted and re-checked for secrets before
it is written, and a malformed record is counted and skipped (never a poison pill). With an ``env`` every record
must carry exactly that label (untagged / DEV rows never reach a PROD snapshot); negative or non-monotone latency
quantiles and contradictory request counts / ``raw_samples_ms`` are rejected. Every published quantile is recomputed
from those individual request samples, never from per-batch quantiles.
Files are ingested incrementally: the consumed byte offset of every ``.jsonl`` is persisted in
``ingested_files`` together with a SHA-256 fingerprint of the consumed region, so historic files are never re-parsed
while a same-inode rewrite is detected and fully re-read; records older than the retention floor are dropped so
pruned rows can never resurrect, and late rows mark their (frozen) day for a rollup recompute.
``enforce_disk_guard`` applies the 7x24 HA policy on the ``df`` Use% basis: 80% = warn and keep serving,
>=95% = hard prune (raw retention shrinks to 3 days, batched deletes, VACUUM only when free space allows);
every guard verdict carries the ``env`` isolation label.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import pathlib
import shutil
import sqlite3
import sys
import time
from typing import Any, BinaryIO, Callable

_COLLECTOR_DIR = pathlib.Path(__file__).resolve().parent.parent / "collector"
if str(_COLLECTOR_DIR) not in sys.path:
    sys.path.append(str(_COLLECTOR_DIR))

from http_pool import BENCH_TIMEOUT_SECS  # noqa: E402
from probe_daemon import _FAST_SECRET_HINT_RE, _redact_obj, contains_secret, make_record_id  # noqa: E402
from probe_lib import exact_quantiles  # noqa: E402

DEFAULT_ENV = "rpcvitals-prod"
TIERS = ("public", "paid")
HARD_PRUNE_RETENTION_DAYS = 3
ROLLUP_REFRESH_DAYS = 2
RAW_TABLES = ("probe_heartbeats", "latency_samples", "freshness_samples", "workload_samples")
KIND_TABLES = {"heartbeat": "probe_heartbeats", "latency": "latency_samples", "freshness": "freshness_samples",
               "workload": "workload_samples"}
MAX_FUTURE_SKEW_SECS = 300.0
# No request outlives the benchmark's own hard deadline, so a longer sample (1e308 included) is fabricated or corrupt.
MAX_SAMPLE_MS = BENCH_TIMEOUT_SECS * 1000.0
REQUEST_FIELDS = frozenset({"raw_samples_ms", "attempted_count", "success_count", "warmup_ok", "reused_count"})
HEAD_HASH_BYTES = 4096
MAX_LINE_BYTES = 1 << 20
MAX_TEXT_CHARS = 512
PRUNE_BATCH = 5000
JOURNAL_SIZE_LIMIT = 64 * 1024 * 1024
PRUNE_FLOOR_KEY = "prune_floor_epoch"
_I64_MIN, _I64_MAX = -(1 << 63), (1 << 63) - 1
# Per-record data errors are skipped; sqlite3.OperationalError (disk full, locked) is environmental and propagates.
RECORD_ERRORS = (ValueError, TypeError, OverflowError, RecursionError, sqlite3.InterfaceError,
                 sqlite3.ProgrammingError, sqlite3.DataError, sqlite3.IntegrityError)

SCHEMA = """
CREATE TABLE IF NOT EXISTS probe_heartbeats (
  record_id TEXT PRIMARY KEY, ts_epoch REAL NOT NULL, ts_utc TEXT NOT NULL, env TEXT,
  region_id TEXT NOT NULL, city TEXT, country TEXT, continent TEXT,
  tier TEXT NOT NULL CHECK (tier IN ('public','paid')), cloud_provider TEXT, asn INTEGER,
  ntp_offset_ms REAL, raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_hb_tier_region_ts ON probe_heartbeats(tier, region_id, ts_epoch);
CREATE TABLE IF NOT EXISTS latency_samples (
  record_id TEXT PRIMARY KEY, ts_epoch REAL NOT NULL, ts_utc TEXT NOT NULL, env TEXT,
  region_id TEXT NOT NULL, city TEXT, continent TEXT, tier TEXT NOT NULL CHECK (tier IN ('public','paid')),
  provider TEXT NOT NULL, chain TEXT NOT NULL, method TEXT NOT NULL, ok INTEGER NOT NULL,
  p50_ms REAL, p95_ms REAL, p99_ms REAL, samples INTEGER, error TEXT, raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_lat_tier_ts ON latency_samples(tier, ts_epoch);
CREATE INDEX IF NOT EXISTS ix_lat_ts ON latency_samples(ts_epoch);
CREATE INDEX IF NOT EXISTS ix_lat_tier_chain_ts ON latency_samples(tier, chain, ts_epoch);
CREATE TABLE IF NOT EXISTS freshness_samples (
  record_id TEXT PRIMARY KEY, ts_epoch REAL NOT NULL, ts_utc TEXT NOT NULL, env TEXT,
  region_id TEXT NOT NULL, city TEXT, continent TEXT, tier TEXT NOT NULL CHECK (tier IN ('public','paid')),
  chain TEXT NOT NULL, block INTEGER NOT NULL, leader TEXT, slot_timestamp INTEGER,
  deltas_json TEXT NOT NULL, raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_fr_tier_ts ON freshness_samples(tier, ts_epoch);
CREATE TABLE IF NOT EXISTS workload_samples (
  record_id TEXT PRIMARY KEY, ts_epoch REAL NOT NULL, ts_utc TEXT NOT NULL, env TEXT,
  region_id TEXT NOT NULL, city TEXT, continent TEXT, tier TEXT NOT NULL CHECK (tier IN ('public','paid')),
  provider TEXT NOT NULL, chain TEXT NOT NULL, workload TEXT NOT NULL, ok INTEGER NOT NULL,
  latency_ms REAL, block_span INTEGER, est_1m_backfill_secs REAL, error TEXT, raw TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_wl_tier_ts ON workload_samples(tier, ts_epoch);
CREATE TABLE IF NOT EXISTS daily_rollups (
  day TEXT NOT NULL, env TEXT NOT NULL, tier TEXT NOT NULL CHECK (tier IN ('public','paid')), provider TEXT NOT NULL,
  chain TEXT NOT NULL, p50_ms REAL, ok_count INTEGER NOT NULL, total_count INTEGER NOT NULL,
  updated_at_utc TEXT NOT NULL, PRIMARY KEY (day, env, tier, provider, chain)
);
CREATE TABLE IF NOT EXISTS ingested_files (
  path TEXT PRIMARY KEY, file_id TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
  ctime_ns INTEGER NOT NULL, offset INTEGER NOT NULL, head_sha256 TEXT NOT NULL, updated_at_utc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def utc_iso(epoch: float | None = None) -> str:
    moment = dt.datetime.fromtimestamp(time.time() if epoch is None else epoch, tz=dt.timezone.utc)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_day(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, tz=dt.timezone.utc).strftime("%Y-%m-%d")


def connect(db_path: str | pathlib.Path) -> sqlite3.Connection:
    path = pathlib.Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)  # busy timeout 30s (no PRAGMA override)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(f"PRAGMA journal_size_limit={JOURNAL_SIZE_LIMIT};")
    conn.execute("PRAGMA cache_size=-32000;")  # 32 MiB page cache
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute("PRAGMA mmap_size=134217728;")  # 128 MiB memory-mapped reads
    conn.executescript(SCHEMA)
    conn.commit()
    return conn


# ---------- strict field coercion (P0-1: never trust probe input types) ----------
def _num(val: Any) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    try:
        out = float(val)
    except OverflowError:
        return None
    return out if math.isfinite(out) else None


def _s(val: Any, limit: int | None = None) -> str | None:
    if not isinstance(val, str):
        return None
    return val[:limit] if limit else val


def _i(val: Any) -> int | None:
    if isinstance(val, int) and not isinstance(val, bool) and _I64_MIN <= val <= _I64_MAX:
        return val
    return None


def _ts_epoch(rec: dict[str, Any]) -> float | None:
    val = _num(rec.get("ts_epoch"))
    if val is None:
        raw = rec.get("ts_utc")
        if not isinstance(raw, str) or not raw:
            return None
        try:
            parsed = dt.datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            val = parsed.timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    return val if 0.0 <= val < 1e11 else None


def _clean_deltas(deltas: dict[Any, Any]) -> dict[str, int | float | None]:
    out: dict[str, int | float | None] = {}
    for key, val in deltas.items():
        if isinstance(key, str):
            out[key] = val if _i(val) is not None else _num(val)
    return out


def _valid_quantiles(*vals: float | None) -> bool:
    """Present values are non-negative and monotone (p50 <= p95 <= p99); ``None`` = not reported."""
    seen = [v for v in vals if v is not None]
    return all(v >= 0 for v in seen) and all(a <= b for a, b in zip(seen, seen[1:]))


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-finite JSON constant {name}")


def _valid_request_metrics(rec: dict[str, Any]) -> bool:
    """``attempted_count >= success_count >= 0`` and at most one ``raw_samples_ms`` entry in ``[0, MAX_SAMPLE_MS]`` per
    successful measured request: the warmup (``warmup_ok``) is never a sample, nor is a request off the warm connection
    (``reused_count``). Reporting no ``REQUEST_FIELDS`` at all is valid (such a row simply carries no request evidence)."""
    if not rec.keys() & REQUEST_FIELDS:
        return True
    attempted, success = _i(rec.get("attempted_count")), _i(rec.get("success_count"))
    if attempted is None or success is None or not attempted >= success >= 0:
        return False
    max_samples = success
    if "warmup_ok" in rec:
        if not isinstance(rec["warmup_ok"], bool):
            return False
        max_samples = success - rec["warmup_ok"]
        if not 0 <= max_samples <= max(0, attempted - 1):  # one attempt is always the warmup, whatever its outcome
            return False
    if "reused_count" in rec:
        reused = _i(rec["reused_count"])
        if reused is None or not 0 <= reused <= success:
            return False
        max_samples = min(max_samples, reused)
    raw = rec.get("raw_samples_ms", [])
    return isinstance(raw, list) and len(raw) <= max_samples and all(
        (v := _num(x)) is not None and 0 <= v <= MAX_SAMPLE_MS for x in raw)


def request_samples(raw_samples_json: str | None) -> list[float]:
    """Individual request latencies of one stored batch (validated at ingest); ``[]`` when it has none."""
    return [float(v) for v in json.loads(raw_samples_json)] if raw_samples_json else []


def get_meta_float(conn: sqlite3.Connection, key: str) -> float | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    try:
        return float(row[0]) if row else None
    except ValueError:
        return None


def set_meta(conn: sqlite3.Connection, key: str, value: Any) -> None:
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, str(value)))


def ingest_min_ts(conn: sqlite3.Connection, now: float, retention_days: float) -> float:
    """Oldest ts still accepted: the retention floor, raised to the last hard-prune cutoff (no resurrection)."""
    floor = get_meta_float(conn, PRUNE_FLOOR_KEY)
    base = now - retention_days * 86400
    return max(base, floor) if floor is not None else base


def ingest_record(conn: sqlite3.Connection, record: Any, *, now: float | None = None, min_ts: float | None = None,
                  env: str | None = None, parsed_json: bool = False, late_days: set[str] | None = None) -> str:
    """Validate + redact + idempotently insert one probe record.

    ``parsed_json=True`` marks a fresh, caller-owned ``json.loads`` result (str keys, lists only): when its canonical
    serialization misses ``_FAST_SECRET_HINT_RE`` (no sensitive key name, no secret shape) the redactors are provably
    an identity copy and are skipped; any hint hit takes the full ``_redact_obj`` path. ``contains_secret`` always runs.
    With ``env`` set, a record without that exact ``env`` label is ``skipped:env_mismatch``. Inserted latency rows
    older than ``ROLLUP_REFRESH_DAYS`` add their UTC day to ``late_days`` (frozen rollups to recompute).
    Every kind, heartbeats included, must name its tier: a probe is only ever online in the tier it reported for.
    Returns ``inserted`` | ``duplicate`` | ``conflict`` | ``skipped:<reason>``.
    """
    if not isinstance(record, dict):
        return "skipped:not_object"
    try:
        raw = json.dumps(record, ensure_ascii=False, sort_keys=True, allow_nan=False) if parsed_json else None
        rec = record if raw is not None and not _FAST_SECRET_HINT_RE.search(raw) else _redact_obj(record)
        if rec is not record:
            raw = json.dumps(rec, ensure_ascii=False, sort_keys=True, allow_nan=False)
    except ValueError:
        return "skipped:non_finite"
    if contains_secret(raw):
        return "skipped:secret_detected"
    rec_env = rec.get("env")
    if (env is not None and rec_env != env) or (rec_env is not None and not isinstance(rec_env, str)):
        return "skipped:env_mismatch"  # strict data identity: no untagged / foreign-env row in this snapshot
    now = time.time() if now is None else now
    kind = rec.get("kind")
    ts = _ts_epoch(rec)
    region = _s(rec.get("region_id"))
    if ts is None or not region:
        return "skipped:missing_ts_or_region"
    if ts > now + MAX_FUTURE_SKEW_SECS:
        return "skipped:future_ts"
    if min_ts is not None and ts < min_ts:
        return "skipped:expired"
    tier = rec.get("tier")
    if tier not in TIERS:
        return "skipped:invalid_tier"
    rid = _s(rec.get("record_id"))
    if not rid:
        rid = make_record_id("auto", raw)
        rec["record_id"] = rid
        raw = json.dumps(rec, ensure_ascii=False, sort_keys=True, allow_nan=False)
    common = (rid, ts, utc_iso(ts), rec_env, region, _s(rec.get("city")))
    chain = _s(rec.get("chain")) or "eth"
    ok = 1 if rec.get("ok") is True else 0
    error = _s(rec.get("error"), MAX_TEXT_CHARS)
    if kind == "heartbeat":
        params: tuple[Any, ...] = common + (
            _s(rec.get("country")), _s(rec.get("continent")), tier, _s(rec.get("cloud_provider")), _i(rec.get("asn")),
            _num(rec.get("ntp_offset_ms")), raw,
        )
    elif kind == "latency":
        provider, method = _s(rec.get("provider")), _s(rec.get("method"))
        if not provider or not method:
            return "skipped:missing_provider"
        p50, p95, p99 = _num(rec.get("p50_ms")), _num(rec.get("p95_ms")), _num(rec.get("p99_ms"))
        if not _valid_quantiles(p50, p95, p99) or not _valid_request_metrics(rec):
            return "skipped:invalid_metrics"
        params = common + (
            _s(rec.get("continent")), tier, provider, chain, method, ok, p50, p95, p99,
            _i(rec.get("samples")) or 0, error, raw,
        )
    elif kind == "freshness":
        deltas, block = rec.get("deltas_ms"), _i(rec.get("block"))
        if not isinstance(deltas, dict) or block is None or not deltas:
            return "skipped:invalid_freshness"
        cleaned = _clean_deltas(deltas)
        if not cleaned or any(v is None or v < 0 for v in cleaned.values()):
            return "skipped:invalid_freshness"
        params = common + (
            _s(rec.get("continent")), tier, chain, block, _s(rec.get("leader")), _i(rec.get("slot_timestamp")),
            json.dumps(cleaned, sort_keys=True, allow_nan=False), raw,
        )
    elif kind == "workload":
        provider, workload = _s(rec.get("provider")), _s(rec.get("workload"))
        if not provider or not workload:
            return "skipped:missing_provider"
        lat_ms, est = _num(rec.get("latency_ms")), _num(rec.get("est_1m_backfill_secs"))
        if not (_valid_quantiles(lat_ms) and _valid_quantiles(est)):
            return "skipped:invalid_metrics"
        params = common + (
            _s(rec.get("continent")), tier, provider, chain, workload, ok, lat_ms, _i(rec.get("block_span")), est,
            error, raw,
        )
    else:
        return "skipped:unknown_kind"
    table = KIND_TABLES[kind]
    cur = conn.execute(f"INSERT OR IGNORE INTO {table} VALUES ({','.join('?' * len(params))})", params)
    if cur.rowcount == 1:
        if late_days is not None and kind == "latency" and ts < now - ROLLUP_REFRESH_DAYS * 86400:
            late_days.add(utc_day(ts))
        return "inserted"
    row = conn.execute(f"SELECT raw FROM {table} WHERE record_id = ?", (rid,)).fetchone()
    if row is None:
        return "skipped:constraint"
    return "duplicate" if row[0] == raw else "conflict"


def _new_stats() -> dict[str, int]:
    return {"lines": 0, "inserted": 0, "duplicate": 0, "conflict": 0, "skipped": 0, "invalid_json": 0,
            "oversize": 0}


def _ingest_text(conn: sqlite3.Connection, text: str, stats: dict[str, int], **kw: Any) -> None:
    try:
        obj = json.loads(text, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        stats["invalid_json"] += 1
        return
    try:
        verdict = ingest_record(conn, obj, parsed_json=True, **kw)
    except RECORD_ERRORS:
        verdict = "skipped:malformed"
    stats[verdict if verdict in ("inserted", "duplicate", "conflict") else "skipped"] += 1


def _ingest_stream(conn: sqlite3.Connection, fh: BinaryIO, start: int, stats: dict[str, int], **kw: Any) -> int:
    """Ingest complete lines from byte ``start``; returns the new consumed offset.

    A trailing line without ``\\n`` is consumed only when it is a complete JSON document (writer may still be
    appending otherwise). Lines above ``MAX_LINE_BYTES`` are skipped without being buffered whole.
    """
    fh.seek(start)
    offset = start
    while True:
        chunk = fh.readline(MAX_LINE_BYTES + 1)
        if not chunk:
            return offset
        if len(chunk) > MAX_LINE_BYTES and not chunk.endswith(b"\n"):
            while chunk and not chunk.endswith(b"\n"):
                chunk = fh.readline(MAX_LINE_BYTES + 1)
            if not chunk:
                return offset  # unterminated oversize tail: revisit when the writer finishes the line
            stats["lines"] += 1
            stats["oversize"] += 1
            offset = fh.tell()
            continue
        text = chunk.decode("utf-8", errors="replace").strip()
        if not chunk.endswith(b"\n"):
            try:
                json.loads(text, parse_constant=_reject_constant)
            except (ValueError, RecursionError):
                return offset  # partial tail: not consumed yet
        offset = fh.tell()
        if not text:
            continue
        stats["lines"] += 1
        _ingest_text(conn, text, stats, **kw)


def ingest_jsonl_file(conn: sqlite3.Connection, path: str | pathlib.Path, *, start: int = 0,
                      now: float | None = None, min_ts: float | None = None, env: str | None = None,
                      late_days: set[str] | None = None) -> dict[str, int]:
    stats = _new_stats()
    with conn, open(path, "rb") as fh:
        stats["offset"] = _ingest_stream(conn, fh, start, stats, now=now, min_ts=min_ts, env=env, late_days=late_days)
    return stats


def _file_id(st: os.stat_result) -> str:
    return f"{st.st_dev}:{st.st_ino}"


def _head_sha256(fh: BinaryIO, offset: int) -> str:
    """SHA-256 of the first and last ``HEAD_HASH_BYTES`` of the consumed ``[0, offset)`` region."""
    fh.seek(0)
    digest = hashlib.sha256(fh.read(min(offset, HEAD_HASH_BYTES)))
    if offset > HEAD_HASH_BYTES:
        tail = max(HEAD_HASH_BYTES, offset - HEAD_HASH_BYTES)
        fh.seek(tail)
        digest.update(fh.read(offset - tail))
    return digest.hexdigest()


def ingest_file_incremental(conn: sqlite3.Connection, path: pathlib.Path, *, now: float, min_ts: float | None,
                            env: str | None, late_days: set[str] | None = None) -> dict[str, int] | None:
    """Ingest only bytes appended since the last run (offset persisted atomically with the inserted rows).

    Returns ``None`` when size, mtime and ctime are all unchanged (one ``stat``). Resuming from the stored offset
    additionally requires the same inode and an identical ``head_sha256`` of the consumed region, so a replaced,
    truncated or same-inode overwritten file (even one now larger than the old offset) is re-read from 0;
    ``record_id`` dedup plus ``min_ts`` keep that idempotent and resurrection-free.
    """
    key = str(path.resolve())
    st = path.stat()
    row = conn.execute("SELECT file_id, size, mtime_ns, ctime_ns, offset, head_sha256 FROM ingested_files "
                       "WHERE path = ?", (key,)).fetchone()
    same = row is not None and row["file_id"] == _file_id(st)
    if same and (st.st_size, st.st_mtime_ns, st.st_ctime_ns) == (row["offset"], row["mtime_ns"], row["ctime_ns"]) \
            and st.st_size == row["size"]:
        return None
    stats = _new_stats()
    with conn, open(path, "rb") as fh:
        resumable = same and (st.st_size > row["offset"] or (st.st_size, st.st_mtime_ns) == (row["offset"],
                                                                                             row["mtime_ns"]))
        start = int(row["offset"]) if resumable and _head_sha256(fh, row["offset"]) == row["head_sha256"] else 0
        offset = _ingest_stream(conn, fh, start, stats, now=now, min_ts=min_ts, env=env, late_days=late_days)
        after = os.fstat(fh.fileno())
        head = _head_sha256(fh, offset)
        conn.execute("INSERT OR REPLACE INTO ingested_files VALUES (?,?,?,?,?,?,?,?)",
                     (key, _file_id(after), after.st_size, after.st_mtime_ns, after.st_ctime_ns, offset, head,
                      utc_iso(now)))
    stats["resumed_from_offset"] = 1 if start else 0
    stats["rewrite_reset"] = 1 if (row is not None and not start and row["offset"]) else 0
    return stats


def forget_missing_files(conn: sqlite3.Connection, seen: set[str]) -> int:
    gone = [(p,) for (p,) in conn.execute("SELECT path FROM ingested_files") if p not in seen]
    if gone:
        with conn:
            conn.executemany("DELETE FROM ingested_files WHERE path = ?", gone)
    return len(gone)


def prune_older_than(conn: sqlite3.Connection, cutoff_epoch: float, batch: int = PRUNE_BATCH) -> dict[str, int]:
    """Batched deletes (one short transaction per batch) so the WAL never balloons on a full disk."""
    out: dict[str, int] = {}
    for table in RAW_TABLES:
        # ``tier IN (...)`` lets the (tier, ts_epoch) index serve the range on the tiered tables.
        where = "ts_epoch < ?" if table in ("probe_heartbeats", "latency_samples") else \
            "tier IN ('public','paid') AND ts_epoch < ?"
        total = 0
        while True:
            with conn:
                n = conn.execute(f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {where} "
                                 "LIMIT ?)", (cutoff_epoch, batch)).rowcount
            total += n
            if n < batch:
                break
        out[table] = total
    return out


def prune_rollups_older_than(conn: sqlite3.Connection, cutoff_epoch: float) -> int:
    with conn:
        return conn.execute("DELETE FROM daily_rollups WHERE day < ?", (utc_day(cutoff_epoch),)).rowcount


def refresh_daily_rollups(conn: sqlite3.Connection, now: float | None = None, refresh_days: int = ROLLUP_REFRESH_DAYS,
                          *, env: str = DEFAULT_ENV, affected_days: set[str] | frozenset[str] = frozenset()) -> int:
    """Recompute per-day/env/tier/provider/chain rollups of ``env`` for recent days, days not yet rolled up and
    ``affected_days`` (days that received late rows since their rollup was frozen). ``p50_ms`` is the exact median of
    all pooled request samples of the day (partially successful batches included), never a median of batch medians.

    Other older days that already have rollups are frozen, so a later raw-data prune never degrades the 7d trend.
    Every day is an indexed ``ts_epoch`` range scan (no per-row ``strftime``).
    """
    now = time.time() if now is None else now
    bounds = conn.execute("SELECT MIN(ts_epoch), MAX(ts_epoch) FROM latency_samples").fetchone()
    if bounds[0] is None:
        return 0
    recent_floor = utc_day(now - refresh_days * 86400)
    have = {r[0] for r in conn.execute("SELECT DISTINCT day FROM daily_rollups WHERE env = ?", (env,))}
    stamp = utc_iso(now)
    written = 0
    with conn:
        for day_idx in range(math.floor(bounds[0] / 86400), math.floor(bounds[1] / 86400) + 1):
            start = day_idx * 86400.0
            day = utc_day(start)
            if day in have and day < recent_floor and day not in affected_days:
                continue
            buckets: dict[tuple[str, str, str], tuple[list[float], list[int]]] = {}
            for row in conn.execute("SELECT tier, provider, chain, ok, json_extract(raw, '$.raw_samples_ms') AS "
                                    "raw_samples_json FROM latency_samples "
                                    "WHERE ts_epoch >= ? AND ts_epoch < ? AND env = ?", (start, start + 86400.0, env)):
                samples, oks = buckets.setdefault((row["tier"], row["provider"], row["chain"]), ([], []))
                samples += request_samples(row["raw_samples_json"])
                oks.append(row["ok"])
            if not buckets:
                continue
            conn.execute("DELETE FROM daily_rollups WHERE day = ? AND env = ?", (day, env))
            for (tier, prov, chain), (samples, oks) in buckets.items():
                conn.execute(
                    "INSERT INTO daily_rollups VALUES (?,?,?,?,?,?,?,?,?)",
                    (day, env, tier, prov, chain, exact_quantiles(samples)[0], sum(oks), len(oks), stamp),
                )
                written += 1
    return written


def _disk_usage(path: pathlib.Path, disk_usage_fn: Callable[[Any], Any] | None) -> tuple[float, float, float]:
    usage = (disk_usage_fn or shutil.disk_usage)(path)
    total, used, free = (usage.total, usage.used, usage.free) if hasattr(usage, "total") else usage
    return float(total), float(used), float(free)


def disk_used_pct(path: pathlib.Path, disk_usage_fn: Callable[[Any], Any] | None = None) -> tuple[float, float]:
    """``df`` Use% semantics: used / (used + avail); root-reserved blocks count as unavailable. Returns (pct, free)."""
    _total, used, free = _disk_usage(path, disk_usage_fn)
    denom = used + free
    return ((used / denom) * 100.0 if denom > 0 else 0.0), free


def _db_bytes(db_path: pathlib.Path) -> int:
    paths = (db_path.with_name(db_path.name + suffix) for suffix in ("", "-wal", "-shm"))
    return sum(p.stat().st_size for p in paths if p.exists())


def error_tag(stage: str, exc: BaseException) -> str:
    return f"{stage}:{type(exc).__name__}:{str(exc)[:120]}"


def _checkpoint(conn: sqlite3.Connection) -> None:
    conn.commit()
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchall()


def enforce_disk_guard(
    db_path: pathlib.Path,
    warn_pct: float = 80.0,
    stop_pct: float = 95.0,
    retention_days: int = 30,
    disk_usage_fn: Callable[[Any], Any] | None = None,
    *,
    env: str = DEFAULT_ENV,
    now: float | None = None,
) -> dict[str, Any]:
    """80% warn (keep serving) / >=95% hard prune to 3 days (+ VACUUM if free space allows); always applies
    ``retention_days``. Never raises on SQLITE_FULL: failures are reported in ``errors``."""
    db_path = pathlib.Path(db_path)
    now = time.time() if now is None else now
    db_path.parent.mkdir(parents=True, exist_ok=True)
    used_pct, _free = disk_used_pct(db_path.parent, disk_usage_fn)
    errors: list[str] = []
    verdict: dict[str, Any] = {
        "status": "ok", "used_pct": round(used_pct, 2), "warn_pct": warn_pct, "stop_pct": stop_pct, "env": env,
        "labels": {"env": env, "service": "rpcvitals-aggregator", "check": "sqlite_disk_guard"},
        "retention_days": retention_days, "action": "serve", "vacuumed": False,
    }
    pruned: dict[str, int] = {}
    conn = connect(db_path)
    try:
        cutoff = now - retention_days * 86400
        try:
            pruned = prune_older_than(conn, cutoff)
            pruned["daily_rollups"] = prune_rollups_older_than(conn, cutoff)
        except sqlite3.OperationalError as exc:
            errors.append(error_tag("prune", exc))
        if used_pct >= stop_pct:
            hard_cutoff = now - HARD_PRUNE_RETENTION_DAYS * 86400
            try:
                _checkpoint(conn)  # reclaim WAL bytes before writing more
                for table, n in prune_older_than(conn, hard_cutoff).items():
                    pruned[table] = pruned.get(table, 0) + n
                set_meta(conn, PRUNE_FLOOR_KEY, max(hard_cutoff, get_meta_float(conn, PRUNE_FLOOR_KEY) or 0.0))
                _checkpoint(conn)
            except sqlite3.OperationalError as exc:
                errors.append(error_tag("hard_prune", exc))
            _pct, free_now = disk_used_pct(db_path.parent, disk_usage_fn)
            vacuumed = False
            if free_now > 2 * _db_bytes(db_path):
                try:
                    conn.execute("VACUUM;")
                    vacuumed = True
                except sqlite3.OperationalError as exc:
                    errors.append(error_tag("vacuum", exc))
                try:
                    _checkpoint(conn)
                except sqlite3.OperationalError as exc:
                    errors.append(error_tag("checkpoint", exc))
            else:
                verdict["vacuum_skipped"] = "insufficient_free_space"
            verdict.update({
                "status": "hard_prune", "alert": "disk_usage_critical", "severity": "critical",
                "retention_days": HARD_PRUNE_RETENTION_DAYS, "action": "hard_prune_then_serve", "vacuumed": vacuumed,
            })
        elif used_pct >= warn_pct:
            verdict.update({"status": "warn", "alert": "disk_usage_high", "severity": "warning",
                            "action": "serve_with_alert"})
        verdict["pruned_rows"] = pruned
    finally:
        conn.close()
    verdict["used_pct_after"] = round(disk_used_pct(db_path.parent, disk_usage_fn)[0], 2)
    verdict["db_bytes"] = _db_bytes(db_path)
    verdict["checked_at_utc"] = utc_iso(now)
    if errors:
        verdict["errors"] = errors
    return verdict
