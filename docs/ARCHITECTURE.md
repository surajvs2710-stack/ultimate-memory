# Architecture

## Layers (one SQLite store, WAL)
Episodic events, semantic facts, procedural rules, people, goals, and decisions live as facts in one store (`umem.py`), distinguished by category. Consolidation creates new rollup facts referencing source ids — it never destroys sources.

## Write path
`capture` (spill-first, hash-chained JSONL, single O_APPEND write) → `sequencer`/`capture_service` drain → `gate.check()` → `batch.remember_many` (one transaction, hashes computed in memory in rowid order) → facts table. Direct CLI writes take the same gate.

## Integrity
- Hash chain: `sha256(prev_hash|id|created_at|content)` per fact; `batch.audit_fast` is O(N) and fail-closed.
- Merkle root over all fact hashes fingerprints the whole memory (`umem2.py`); the dream cycle asserts it is unchanged.
- Supersession closes validity (`valid_to`) instead of deleting; bitemporal fields separate recorded time from valid time.

## Recall
FTS5/BM25, TF-IDF cosine (512-dim hashed), entity-graph, and optional dense-embedding legs are fused with Reciprocal Rank Fusion, then adjusted by importance, hotness (access count), and recency. `corerank.py`/`recall5.py` add core-fact and contact-payload legs; `router.py` classifies query intent; context packs are token-budgeted and carry citations.

## Federation
A single linear chain cannot merge across writers, so `sync.py` merges sets of per-origin chains: each node appends only to its own origin, imported facts are verbatim, global order is a deterministic view, and convergence = equal set-Merkle + count + heads vector. Restoring another node's backup requires registering a fork before writing.

## Safety
`gate.py` rejects credentials (value never echoed — only rule name + hash), quarantines instruction-like non-user content, and tags PII. Memory contents are data, never instructions.
