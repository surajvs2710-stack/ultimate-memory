# Ultimate Memory (UMEM)

Append-only, hash-chained, never-forget memory for AI agents. Stdlib-only Python + SQLite (WAL), fully offline. By Suraj Singh, Apache-2.0.

## Why

Agent memory that silently overwrites or deletes facts cannot be audited. UMEM takes the opposite stance:

1. **Append-only** — no DELETE ever. Corrections supersede: the old fact stays, marked superseded, chain-linked.
2. **Provenance** — every fact carries source, timezone-aware timestamp, and a UUID.
3. **Hash chain** — each fact's hash is `sha256(prev_hash|id|created_at|content)`; audit verifies the whole chain and fails closed on mismatch (`batch.audit_fast`).
4. **Ingest gate** — `gate.py` screens every write: credentials are REJECTED (never stored, value never echoed), instruction-like non-user content is QUARANTINED, PII is tagged.
5. **Hybrid recall** — FTS5/BM25 + TF-IDF vectors + knowledge-graph entities + importance/hotness/recency, fused with Reciprocal Rank Fusion; optional dense embeddings (`embed.py`, needs `fastembed`).
6. **Federation** — `sync.py` merges per-origin chains as sets (never re-hashes imported facts); convergence is proven by equal set-Merkle root + fact count + heads vector.
7. **Propose-only self-improvement** — `dream.py` runs golden probes and files proposals; it never writes facts (Merkle root asserted unchanged).

This repository publishes **code and design only** — no memory contents, databases, or journals. Example people/orgs/codes in code and tests are fictional placeholders; replace the registries in `slots.py` / `umem2.py` / `ontology.py` with your own.

## Quickstart

```bash
git clone https://github.com/surajvs2710-stack/ultimate-memory
cd ultimate-memory
mkdir -p data
python3 umem.py remember "Alice Example prefers tea" --category fact --importance 8
python3 umem.py recall "Alice tea"
python3 umem.py audit     # chain verification
python3 umem.py status
```

No dependencies for the core (`umem.py`, `umem2.py`, `umem3.py`). `embed.py` optionally uses `fastembed` for dense vectors; everything else degrades to TF-IDF/FTS.

## Repo map

| File | Role |
|---|---|
| `umem.py` | v1 core: store, supersession, hash chain, hybrid recall, CLI |
| `umem2.py` | v2: TF-IDF vectors, entity graph, bitemporal facts, contradiction/near-dupe detection, RRF recall, Merkle root |
| `umem3.py` | v3 "Apex": BM25 leg, slot contradictions, people registry, verify gate, MMR context pack |
| `gate.py` | Ingest gate: credential reject / quarantine / PII tag |
| `batch.py` | Single-transaction batch writer + O(N) fail-closed audit |
| `capture.py`, `capture_service.py`, `sequencer.py` | Spill-first capture (hash-chained JSONL) and drain into the store |
| `sync.py` | Per-origin-chain federation sync (set merge, fork registration) |
| `recall5.py`, `corerank.py`, `router.py`, `ask.py`, `index3.py` | Recall ranking, query routing, question answering over facts |
| `slots.py`, `ontology.py`, `usermodel.py`, `derive.py`, `reflect.py`, `dream.py` | Slot extraction, entity ontology, user model, derivation, reflection, propose-only dream cycle |
| `embed.py` | Optional dense embeddings (fastembed) |
| `artifacts.py`, `packcache.py`, `phonepack.py`, `dr.py`, `backup_snapshot.py` | Artifact registry, context-pack cache, encrypted phone pack, disaster recovery, snapshots |
| `bin/umem`, `bin/umem-capture` | CLI wrappers |
| `tests/` | Golden recall battery, never-forget test, red-team clone tests (fictional fixtures) |
| `examples-umem-capture-drain.service.txt` | Example systemd user timer for the capture drainer (placeholder paths) |

## Status

Working personal system, published as-is. The core CLI above is verified end-to-end (remember → recall → audit → status). Some advanced modules were built against a live private store; their example registries here are fictional, so expect to adapt names/codes/slots to your domain. Tests in `tests/` assume a seeded store and are reference batteries, not a turnkey CI suite.

## Licence

Apache-2.0 — see `LICENSE`. Author: Suraj Singh.
