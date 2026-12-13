# AGENTS.md — Ultimate Memory

Instructions for AI coding agents working in this repo.

## Map
- Core store/recall/CLI: `umem.py` (v1), `umem2.py` (vectors/graph/RRF), `umem3.py` (Apex ranking/slots).
- Safety: `gate.py` (ingest gate), `batch.py` (batch writer + fail-closed audit).
- Capture: `capture.py`, `capture_service.py`, `sequencer.py`, `bin/umem-capture`.
- Federation: `sync.py`. Ranking/routing: `recall5.py`, `corerank.py`, `router.py`, `ask.py`.
- Semantics: `slots.py`, `ontology.py`, `usermodel.py`, `derive.py`, `reflect.py`, `dream.py`.
- Optional dense embeddings: `embed.py` (fastembed). Docs: `docs/ARCHITECTURE.md`.

## Commands
```bash
mkdir -p data
python3 umem.py remember "<fact>" --category fact --importance 8
python3 umem.py recall "<query>" --k 5
python3 umem.py audit
python3 umem.py status
python3 -m compileall -q .   # syntax check
```

## Invariants (do not break)
1. Append-only: never DELETE facts; corrections supersede.
2. Hash formula is fixed: `sha256(f"{prev_hash}|{id}|{created_at}|{content}")`. Changing it invalidates every existing chain.
3. Insertion order is SQLite `rowid`, never `created_at` string order (mixed UTC offsets).
4. Every write path passes `gate.check()` first; rejected secret values are never stored, returned, or logged.
5. Imported/federated facts are stored verbatim — never re-hashed or re-chained; a node appends only to its own origin chain.
6. `dream.py` is propose-only: it must never write facts.
7. Never commit memory contents: `data/`, `*.db`, spill JSONL, logs, and backups are gitignored. Example names/orgs/codes are fictional placeholders — keep them that way.

## Verification
- After changes: `python3 -m compileall -q .`, then the README quickstart in a scratch copy (remember → recall → audit must show `chain_ok: true`).
- `tests/` batteries need a seeded store; treat them as reference, and say so rather than claiming they pass unseeded.
