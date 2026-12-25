"""RPCVitals aggregator package (Python 3 stdlib only).

- ``store``: SQLite (WAL) rolling store, idempotent redacted ingest, and the 80% warn / >=95% hard-prune
  disk guard tagged ``env="rpcvitals-prod"``.
- ``run_aggregator``: ingests probe-daemon ``.jsonl`` evidence, aggregates strictly per tier
  (``public`` and ``paid`` are never mixed), and materializes snapshots plus the neutrality-gated static site.
"""
