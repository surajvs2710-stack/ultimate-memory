#!/usr/bin/env python3
"""UMEM Apex v3 — fast batch writer + O(N) fail-closed audit.

remember_many(umem, items): writes many facts in ONE BEGIN IMMEDIATE
transaction with ONE commit. Chain hashes are computed in memory, in order,
using v1's exact formula:

    hash = sha256(f"{prev_hash}|{id}|{created_at}|{content}")

so a batch-written chain verifies under v1's audit(). The chain head is read
ONCE per call (single last-row query, optionally cached into the `meta`
table when it exists) — no per-insert _last_hash() scan. Timestamps are NOT a reliable ordering: created_at carries mixed UTC offsets
(+00:00 vs +05:30), so string ordering does NOT reproduce insertion order.
Insertion order is rowid — head lookups and audits use ORDER BY rowid only.
(2026-12-03 fix: mixed offsets made audit_fast flag 3 healthy facts.)

Every item passes gate.check() BEFORE the transaction opens:
REJECT / QUARANTINE items are skipped and reported, never stored.
ALLOW / REDACT_TAG items are stored (original content, exactly as v1 stores).

audit_fast(conn): O(N) audit using enumerate (v1's audit() is O(N^2) via
rows.index) and FAIL-CLOSED: any prev_hash mismatch or hash mismatch puts
the fact id in chain_broken_ids and chain_ok is False. (v1 audit() is
fail-open on prev_hash mismatch; this function fixes that locally —
umem.py is not modified.)

Stdlib only. Items are dicts:
  {"content": str, "category": "fact", "importance": 5,
   "source": "user", "supersedes": <fact id or None>, "origin": "user-direct"}
Missing keys fall back to v1 remember() defaults. `origin` is only used for
the gate (external origins get instruction-like content quarantined).

Returns:
  {"stored":  [{"id","hash","created_at"}...],          # in chain order
   "skipped": [{"index","gate","detail"}...],          # gate-skipped items
   "count_stored": int, "count_skipped": int,
   "head": <hash of last stored fact, or previous head if none stored>}
"""
import hashlib, json, sqlite3, uuid
from datetime import datetime, timedelta

import gate as _gate

_ONE_MS = timedelta(milliseconds=1)


def _parse_ts(s):
    try:
        return datetime.fromisoformat(s)
    except Exception:
        return None


def _head_and_ts(conn):
    """Single query: current chain head hash + its created_at (or GENESIS)."""
    r = conn.execute(
        "SELECT hash, created_at FROM facts ORDER BY rowid DESC LIMIT 1"
    ).fetchone()
    if r is None:
        return "GENESIS", None
    return r[0], r[1]


def _cache_head(conn):
    """Best-effort chain-head cache in the meta table, when it exists.
    Returns the facts-table column set for reuse."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    return cols, ("meta" in tables)


def remember_many(umem, items):
    conn = umem.c

    # ---- Phase 1: gate every item BEFORE opening the transaction ----
    accepted, skipped = [], []
    for i, it in enumerate(items):
        content = it["content"]
        origin = it.get("origin", "user-direct")
        verdict, detail = _gate.check(content, origin)
        if verdict in ("REJECT", "QUARANTINE"):
            skipped.append({"index": i, "gate": verdict, "detail": detail})
        else:
            accepted.append((it, verdict))

    if not accepted:
        head, _ = _head_and_ts(conn)
        return {"stored": [], "skipped": skipped, "count_stored": 0,
                "count_skipped": len(skipped), "head": head}

    # ---- Phase 2: read chain head ONCE; prepare all rows in memory ----
    prev_hash, last_ts = _head_and_ts(conn)
    head = prev_hash
    cursor = _parse_ts(last_ts) if last_ts else None

    from umem import now_iso  # v1's exact timestamp format
    rows, events, supersede_ops = [], [], []
    stored = []
    for it, _verdict in accepted:
        fid = str(uuid.uuid4())
        dt = datetime.fromisoformat(now_iso())
        if cursor is not None and dt <= cursor:
            dt = cursor + _ONE_MS
        cursor = dt
        ts = dt.isoformat()
        content = it["content"]
        h = hashlib.sha256(f"{prev_hash}|{fid}|{ts}|{content}".encode()).hexdigest()
        chash = hashlib.sha256(content.encode()).hexdigest()
        rows.append((fid, content, it.get("category", "fact"),
                     max(1, min(10, int(it.get("importance", 5)))),
                     it.get("source", "user"), ts,
                     it.get("supersedes"), prev_hash, h, chash))
        events.append((str(uuid.uuid4()), "remember",
                       json.dumps({"fact": fid, "supersedes": it.get("supersedes"),
                                   "batch": True}),
                       ts, h))
        if it.get("supersedes"):
            supersede_ops.append((fid, it["supersedes"]))
        stored.append({"id": fid, "hash": h, "created_at": ts})
        prev_hash = h
        head = h

    # ---- Phase 3: ONE BEGIN IMMEDIATE transaction, ONE commit ----
    cols, has_meta = _cache_head(conn)
    if "content_hash" in cols:
        fact_sql = ("INSERT INTO facts(id,content,category,importance,source,"
                    "created_at,supersedes,prev_hash,hash,content_hash) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)")
        fact_rows = rows
    else:
        fact_sql = ("INSERT INTO facts(id,content,category,importance,source,"
                    "created_at,supersedes,prev_hash,hash) "
                    "VALUES(?,?,?,?,?,?,?,?,?)")
        fact_rows = [r[:9] for r in rows]

    prev_isolation = conn.isolation_level
    conn.isolation_level = None  # explicit transaction control
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(fact_sql, fact_rows)
        conn.executemany(
            "INSERT INTO events(id,kind,detail,created_at,hash) VALUES(?,?,?,?,?)",
            events)
        for new_id, old_id in supersede_ops:
            conn.execute(
                "UPDATE facts SET status='superseded', superseded_by=? WHERE id=?",
                (new_id, old_id))
        if has_meta:
            conn.execute(
                "INSERT INTO meta(key,value) VALUES('chain_head',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (head,))
            conn.execute(
                "INSERT INTO meta(key,value) VALUES('chain_head_at',?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (stored[-1]["created_at"],))
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.isolation_level = prev_isolation

    return {"stored": stored, "skipped": skipped,
            "count_stored": len(stored), "count_skipped": len(skipped),
            "head": head}


def audit_fast(conn):
    """O(N), fail-closed chain audit. `conn` is a sqlite3 connection to a
    UMEM db (a UMEM instance's .c works). Mirrors v1 audit()'s result shape,
    plus 'first_broken_id'. Any prev_hash mismatch OR recomputed-hash
    mismatch marks the fact broken — no fail-open pass."""
    rows = conn.execute(
        "SELECT id, content, created_at, prev_hash, hash, status FROM facts "
        "ORDER BY rowid").fetchall()
    prev = "GENESIS"
    broken = []
    active = 0
    for _i, r in enumerate(rows):  # enumerate: O(N), no rows.index scans
        fid, content, created_at, prev_hash, h, status = r[0], r[1], r[2], r[3], r[4], r[5]
        if status == "active":
            active += 1
        expect = hashlib.sha256(
            f"{prev}|{fid}|{created_at}|{content}".encode()).hexdigest()
        if prev_hash != prev or expect != h:
            broken.append(fid)
        prev = h  # continue on the stored hash so one break doesn't cascade
    total = len(rows)
    return {"total_facts": total, "active": active,
            "superseded": total - active,
            "chain_broken_ids": broken,
            "first_broken_id": broken[0] if broken else None,
            "chain_ok": len(broken) == 0}
