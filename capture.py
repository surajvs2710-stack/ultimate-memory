#!/usr/bin/env python3
"""UMEM Apex v3 — real-time capture layer (Wave-2 Agent 15 design).

Source of truth = append-only, hash-chained JSONL spill log.
Facts in umem.db are a rebuildable PROJECTION of the spill.

Design rules:
- capture() is spill-first: ONE O_APPEND write of one JSON line, <5 ms,
  never blocks on the DB. If capture of a P0 event fails, it fails LOUD
  (raises) — P0 loss is never silent.
- drain() is a separate step: reads the spill from a persisted watermark,
  converts events to facts through a caller-supplied remember_fn inside
  ONE batch transaction, dedups on event_id (drained_events table),
  advances the watermark only after a successful commit, and routes
  unconvertible events to a dead-letter file (kept, never dropped).
- replay_verify() rebuilds a shadow DB from the spill alone and compares
  fact count + order-independent Merkle root (sorted fact hashes) against
  a target DB.
- gap_audit() lists expected event_ids (e.g. from a transcript listing)
  that are missing from the spill.

Stdlib only. No writes to the live UMEM DB happen in this module except
through the remember_fn / connection the CALLER passes to drain().
"""
import hashlib
import json
import os
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

# Priority classes (Agent 15 taxonomy). P0 = capture-or-fail-loud.
P0_KINDS = {
    "user_message",
    "correction",
    "approval",
    "decision",
    "supersession",
    "compaction_summary",
}
PRIORITIES = ("P0", "P1", "P2", "P3")
GENESIS = "GENESIS"


def now_ist():
    return datetime.now(IST).isoformat()


def _line_hash(prev_hash, event_id, ts, kind, priority, payload):
    canon = json.dumps(
        {"event_id": event_id, "ts": ts, "kind": kind,
         "priority": priority, "payload": payload},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"),
    )
    return hashlib.sha256((prev_hash + "|" + canon).encode("utf-8")).hexdigest()


def _tail_hash(spill_path):
    """Hash of the last well-formed spill line, or GENESIS."""
    if not os.path.exists(spill_path):
        return GENESIS
    last = GENESIS
    with open(spill_path, "rb") as fh:
        for raw in fh:
            raw = raw.strip()
            if not raw:
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
                last = rec["spill_hash"]
            except Exception:
                continue  # torn/corrupt tail line: keep last good hash
    return last


class Capture:
    """Spill-first capture writer. One instance per spill file."""

    def __init__(self, spill_path):
        self.spill_path = spill_path
        d = os.path.dirname(os.path.abspath(spill_path))
        os.makedirs(d, exist_ok=True)
        self._prev = _tail_hash(spill_path)

    def capture(self, kind, payload, priority=None, event_id=None):
        """Append ONE hash-chained JSON line. Returns the record dict.

        Single O_APPEND write; the in-process prev-hash cache keeps it O(1).
        P0 kinds default to priority P0; P0 capture failure raises.
        """
        if priority is None:
            priority = "P0" if kind in P0_KINDS else "P2"
        if priority not in PRIORITIES:
            raise ValueError("bad priority: %r" % (priority,))
        event_id = event_id or str(uuid.uuid4())
        ts = now_ist()
        h = _line_hash(self._prev, event_id, ts, kind, priority, payload)
        rec = {
            "event_id": event_id,
            "ts": ts,
            "kind": kind,
            "priority": priority,
            "payload": payload,
            "prev_spill_hash": self._prev,
            "spill_hash": h,
        }
        line = (json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8")
        fd = os.open(self.spill_path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line)  # single write syscall
        finally:
            os.close(fd)
        self._prev = h
        return rec

    def verify_chain(self):
        """Recompute the spill hash chain. Returns (ok, n_lines, first_bad)."""
        prev = GENESIS
        n = 0
        with open(self.spill_path, "rb") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                n += 1
                try:
                    rec = json.loads(raw.decode("utf-8"))
                except Exception:
                    return (False, n, n)
                expect = _line_hash(prev, rec["event_id"], rec["ts"],
                                    rec["kind"], rec["priority"], rec["payload"])
                if rec.get("prev_spill_hash") != prev or rec.get("spill_hash") != expect:
                    return (False, n, n)
                prev = rec["spill_hash"]
        return (True, n, None)


# ---------------------------------------------------------------- drainer

def _ensure_drain_schema(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS drained_events("
        " event_id TEXT PRIMARY KEY, drained_at TEXT, fact_ref TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS capture_meta("
        " key TEXT PRIMARY KEY, value TEXT)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS dead_events("
        " line INTEGER PRIMARY KEY, event_id TEXT, error TEXT, ts TEXT)")


def _get_watermark(conn):
    row = conn.execute(
        "SELECT value FROM capture_meta WHERE key='spill_watermark'").fetchone()
    return int(row[0]) if row else 0


def _set_watermark(conn, n):
    conn.execute(
        "INSERT INTO capture_meta(key,value) VALUES('spill_watermark',?)"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(n),))


def default_fact_kwargs(event):
    """Default event -> remember() kwargs mapping. None = unconvertible."""
    payload = event.get("payload") or {}
    content = payload.get("content") or payload.get("text")
    if not content:
        return None
    return {
        "content": content,
        "category": payload.get("category", "capture-" + event.get("kind", "event")),
        "importance": payload.get("importance", 5),
        "source": payload.get("source", "capture:" + event.get("event_id", "")),
    }


def drain(spill_path, conn, remember_fn, converter=None, deadletter_path=None):
    """Drain new spill lines into facts via remember_fn(**kwargs).

    - Reads from the watermark stored in conn (capture_meta).
    - remember_fn is called with the caller's connection expected to be in
      a transaction: this function wraps ALL conversions in ONE explicit
      transaction and commits once; the watermark advances in the same
      transaction, so a crash never leaves the watermark ahead of data.
      remember_fn signature: remember_fn(conn, **kwargs) -> fact ref/id.
      (If your remember_fn manages its own connection, pass an adapter.)
    - Inbox dedup: event_ids already in drained_events are skipped.
    - Malformed lines and unconvertible events go to the dead-letter file
      (JSONL) and are counted; the watermark still advances past them so
      one poison line cannot wedge the drainer forever — the event is
      preserved in the dead-letter file, never silently dropped.
    Returns stats dict.
    """
    converter = converter or default_fact_kwargs
    if deadletter_path is None:
        deadletter_path = spill_path + ".deadletter.jsonl"
    _ensure_drain_schema(conn)
    conn.commit()
    watermark = _get_watermark(conn)

    with open(spill_path, "rb") as fh:
        lines = fh.readlines()

    stats = {"seen": 0, "converted": 0, "duplicates": 0,
             "deadletter": 0, "from_watermark": watermark, "to_watermark": watermark}
    dead = []

    conn.execute("BEGIN IMMEDIATE")
    try:
        for idx in range(watermark, len(lines)):
            raw = lines[idx].strip()
            if not raw:
                continue
            stats["seen"] += 1
            try:
                event = json.loads(raw.decode("utf-8"))
                event_id = event["event_id"]
            except Exception as exc:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO dead_events(line,event_id,error,ts)"
                    " VALUES(?,?,?,?)", (idx + 1, None, "malformed: %s" % exc, now_ist()))
                if cur.rowcount:
                    dead.append({"line": idx + 1, "error": "malformed: %s" % exc,
                                 "raw": raw.decode("utf-8", "replace")[:500]})
                stats["deadletter"] += 1
                continue
            seen = conn.execute(
                "SELECT 1 FROM drained_events WHERE event_id=?", (event_id,)).fetchone()
            if seen:
                stats["duplicates"] += 1
                continue
            kwargs = converter(event)
            if kwargs is None:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO dead_events(line,event_id,error,ts)"
                    " VALUES(?,?,?,?)", (idx + 1, event_id, "unconvertible", now_ist()))
                if cur.rowcount:
                    dead.append({"line": idx + 1, "event_id": event_id,
                                 "error": "unconvertible", "event": event})
                stats["deadletter"] += 1
                continue
            ref = remember_fn(conn, **kwargs)
            conn.execute(
                "INSERT INTO drained_events(event_id, drained_at, fact_ref)"
                " VALUES(?,?,?)", (event_id, now_ist(), str(ref)))
            stats["converted"] += 1
        _set_watermark(conn, len(lines))
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    stats["to_watermark"] = len(lines)

    if dead:
        with open(deadletter_path, "a", encoding="utf-8") as fh:
            for d in dead:
                fh.write(json.dumps(d, ensure_ascii=False) + "\n")
    return stats


# ---------------------------------------------------------------- replay

def merkle_sorted(hashes):
    """Order-independent Merkle root over a set of hashes (sorted leaves,
    domain-separated, RFC-9162-style odd-leaf promotion)."""
    if not hashes:
        return hashlib.sha256(b"EMPTY").hexdigest()
    level = [hashlib.sha256(b"leaf:" + h.encode()).digest()
             for h in sorted(hashes)]
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level) - 1, 2):
            nxt.append(hashlib.sha256(b"node:" + level[i] + level[i + 1]).digest())
        if len(level) % 2 == 1:
            nxt.append(level[-1])
        level = nxt
    return level[0].hex()


def _fact_hash(content, category, source):
    canon = json.dumps({"content": content, "category": category, "source": source},
                       sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def replay_verify(spill_path, scratch_db, target_db=None, converter=None):
    """Rebuild a shadow DB from the spill alone and compare against target.

    The shadow uses the same event->fact conversion as drain() with a
    deterministic fact hash, so its Merkle root is comparable to any DB
    whose facts carry the same (content, category, source) triples.
    If target_db is None, only the shadow build is reported.
    Returns a report dict.
    """
    converter = converter or default_fact_kwargs
    if os.path.exists(scratch_db):
        os.remove(scratch_db)
    conn = sqlite3.connect(scratch_db)
    conn.execute("CREATE TABLE facts(content TEXT, category TEXT, source TEXT, fact_hash TEXT)")
    seen = set()
    n_events = n_facts = n_dup = n_dead = 0

    def _remember(c, **kw):
        fh = _fact_hash(kw["content"], kw["category"], kw["source"])
        c.execute("INSERT INTO facts VALUES(?,?,?,?)",
                  (kw["content"], kw["category"], kw["source"], fh))
        return fh

    # Reuse drain() against a fresh spill-side state: emulate by pointing
    # drain at the scratch DB (it keeps its own watermark there).
    stats = drain(spill_path, conn, _remember, converter=converter,
                  deadletter_path=scratch_db + ".deadletter.jsonl")
    rows = conn.execute("SELECT fact_hash FROM facts").fetchall()
    shadow_hashes = [r[0] for r in rows]
    shadow = {"facts": len(shadow_hashes), "merkle": merkle_sorted(shadow_hashes)}
    conn.close()

    report = {"shadow": shadow, "drain_stats": stats, "match": None}
    if target_db is not None:
        tconn = sqlite3.connect(target_db)
        try:
            trows = tconn.execute("SELECT content, category, source FROM facts").fetchall()
            thashes = [_fact_hash(c, cat, s) for (c, cat, s) in trows]
        except sqlite3.Error:
            thashes = []
        tconn.close()
        target = {"facts": len(thashes), "merkle": merkle_sorted(thashes)}
        report["target"] = target
        report["match"] = (target == shadow)
    return report


# ---------------------------------------------------------------- gap audit

def gap_audit(expected_ids_path, spill_path):
    """List expected event_ids missing from the spill.

    expected_ids_path: text file, one event_id per line (a transcript
    listing export). Returns {"expected": n, "present": n, "missing": [...]}.
    """
    expected = []
    with open(expected_ids_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                expected.append(line)
    present = set()
    if os.path.exists(spill_path):
        with open(spill_path, "rb") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    present.add(json.loads(raw.decode("utf-8"))["event_id"])
                except Exception:
                    continue
    missing = [e for e in expected if e not in present]
    return {"expected": len(expected), "present": len(expected) - len(missing),
            "missing": missing}


if __name__ == "__main__":
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "verify-chain":
        ok, n, bad = Capture(sys.argv[2]).verify_chain()
        print(json.dumps({"chain_ok": ok, "lines": n, "first_bad_line": bad}))
    elif cmd == "gaps":
        print(json.dumps(gap_audit(sys.argv[2], sys.argv[3]), indent=1))
    else:
        print("usage: capture.py verify-chain <spill> | gaps <expected.txt> <spill>")
