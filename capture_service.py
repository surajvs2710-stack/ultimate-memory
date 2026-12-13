#!/usr/bin/env python3
"""capture_service — LIVE wiring for the UMEM Apex capture layer.

capture.py gives the primitives (spill-first hash-chained JSONL capture +
a drainer with watermark / inbox-dedup / dead-letter). This module is the
service-facing glue that turns them into a running loop:

  capture_event(kind, payload, priority)
      -> appends ONE event to the production spill
         (./data/capture_spill.jsonl).
         Spill-first: a single O_APPEND write, never touches the DB,
         so a caller (chat hook, compaction hook, CLI) can record a
         user message / correction / compaction summary in <5 ms and
         NEVER lose it, even if the DB is locked, corrupt, or absent.

  drain_once(db_path, spill_path)
      -> opens UMEM on db_path and runs capture.drain() over the spill:
         every not-yet-drained event becomes a fact in umem.db, inside
         ONE transaction whose commit also advances the watermark.
         Safe to run repeatedly (cron / systemd timer): a second run
         over the same spill converts +0.

Event-kind -> fact mapping (converter):
  user_message       -> category "user",            importance 5
  correction         -> category "core-memory",     importance 9
  decision           -> category "core-memory",     importance 8
  approval           -> category "core-memory",     importance 7
  supersession       -> category "core-memory",     importance 9
  compaction_summary -> category "episodic-session", importance 5
  anything else      -> category "episodic-session", importance 5
A payload may override "importance" (clamped 1..10) and "category"
explicitly; the kind mapping is the default. Payload content is taken
from payload["content"] or payload["text"]; a plain-string payload is
treated as the content itself. Fact source is "capture:<event_id>", so
every drained fact traces back to its spill line.

Transaction contract — why NOT batch.remember_many:
  capture.drain() wraps ALL conversions in ONE explicit BEGIN IMMEDIATE
  transaction on the caller's connection and advances the watermark in
  that same transaction (a crash can never leave the watermark ahead of
  the data). batch.remember_many(umem, items) opens its OWN
  BEGIN IMMEDIATE and commits independently, so it cannot run inside
  drain's transaction (SQLite: "cannot start a transaction within a
  transaction" — and its separate commit would break the watermark
  guarantee anyway). UMEM.remember() has the same problem: it commits
  internally. drain_once therefore uses the commit-free twin insert —
  the exact approach bin/umem-capture already uses: insert the fact row
  (+ the events audit row) directly on UMEM's own connection, computing
  the chain hash with UMEM's formula sha256(prev|id|created_at|content)
  and prev = UMEM._last_hash(), all inside drain's transaction.
  remember_many's other safeguard — the ingest gate — is preserved in
  the converter: every event's content passes gate.check() first, and a
  REJECT / QUARANTINE verdict makes the converter return None, which
  drain routes to the dead-letter file (preserved, never stored, never
  silently dropped; drain records the reason only as "unconvertible" —
  run gate.check() on the dead-lettered content to see the rule).

Stdlib only. This module never enables or starts any service; the
companion umem-capture-drain.service / .timer draft is inert until a
human installs it (see that file's comments).

CLI:
  python3 capture_service.py capture <kind> <text> [--spill PATH]
  python3 capture_service.py drain   [--db PATH] [--spill PATH]
  python3 capture_service.py verify-chain [--spill PATH]
"""
import argparse
import hashlib
import json
import os
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import capture as cap  # noqa: E402
import gate as _gate  # noqa: E402

BASE = os.environ.get("UMEM_HOME", os.path.dirname(os.path.abspath(__file__)))
DEFAULT_SPILL = os.path.join(BASE, "data", "capture_spill.jsonl")
DEFAULT_DB = os.path.join(BASE, "data", "umem.db")

# kind -> (category, default importance)
KIND_MAP = {
    "user_message": ("user", 5),
    "correction": ("core-memory", 9),
    "decision": ("core-memory", 8),
    "approval": ("core-memory", 7),
    "supersession": ("core-memory", 9),
    "compaction_summary": ("episodic-session", 5),
}
DEFAULT_KIND = ("episodic-session", 5)


# ---------------------------------------------------------------- capture

def capture_event(kind, payload, priority=None, spill_path=None):
    """Append one event to the spill. Returns the spill record dict.

    payload: dict ({"content": ...} / {"text": ...}, optional
    "importance" / "category" / "origin" overrides) or a plain string
    (treated as the content). Spill-first: this never opens the DB.
    P0 kinds (user_message, correction, approval, decision, supersession,
    compaction_summary) default to priority P0 and raise on failure —
    P0 loss is never silent.
    """
    if isinstance(payload, str):
        payload = {"content": payload}
    writer = cap.Capture(spill_path or DEFAULT_SPILL)
    return writer.capture(kind, payload, priority=priority)


# ---------------------------------------------------------------- drain

def event_to_fact(event):
    """Converter for capture.drain: event -> remember kwargs, or None.

    None = unconvertible -> drain dead-letters the event (preserved).
    Returned for: no content in payload, or gate REJECT / QUARANTINE.
    """
    payload = event.get("payload") or {}
    if isinstance(payload, str):
        payload = {"content": payload}
    content = payload.get("content") or payload.get("text")
    if not content:
        return None
    verdict, _detail = _gate.check(content, payload.get("origin", "user-direct"))
    if verdict in ("REJECT", "QUARANTINE"):
        return None
    category, importance = KIND_MAP.get(event.get("kind"), DEFAULT_KIND)
    category = payload.get("category", category)
    try:
        importance = int(payload.get("importance", importance))
    except (TypeError, ValueError):
        importance = KIND_MAP.get(event.get("kind"), DEFAULT_KIND)[1]
    importance = max(1, min(10, importance))
    return {
        "content": content,
        "category": category,
        "importance": importance,
        "source": payload.get("source", "capture:" + event.get("event_id", "")),
    }


def drain_once(db_path=None, spill_path=None):
    """Drain all new spill events into the UMEM DB at db_path.

    Returns capture.drain()'s stats dict:
    {seen, converted, duplicates, deadletter, from_watermark, to_watermark}.
    If the spill file does not exist, returns a zero-stats dict WITHOUT
    opening (or creating) the DB.
    """
    db_path = db_path or DEFAULT_DB
    spill_path = spill_path or DEFAULT_SPILL
    if not os.path.exists(spill_path):
        return {"seen": 0, "converted": 0, "duplicates": 0, "deadletter": 0,
                "from_watermark": 0, "to_watermark": 0, "note": "no spill file"}

    from umem import UMEM, now_iso
    m = UMEM(db=db_path)
    conn = m.c  # UMEM's own connection; drain wraps ONE transaction on it

    def remember_fn(c, **kw):
        # Commit-free twin of UMEM.remember() — see module docstring for
        # why neither remember() nor batch.remember_many can be used here.
        # Runs entirely inside capture.drain's transaction on this conn.
        fid = str(uuid.uuid4())
        ts = now_iso()
        prev = m._last_hash()
        h = hashlib.sha256(
            ("%s|%s|%s|%s" % (prev, fid, ts, kw["content"])).encode()).hexdigest()
        imp = max(1, min(10, kw.get("importance", 5)))
        c.execute(
            "INSERT INTO facts(id,content,category,importance,source,"
            "created_at,supersedes,prev_hash,hash) VALUES(?,?,?,?,?,?,?,?,?)",
            (fid, kw["content"], kw.get("category", "fact"), imp,
             kw.get("source", "capture"), ts, None, prev, h))
        c.execute(
            "INSERT INTO events(id,kind,detail,created_at,hash) VALUES(?,?,?,?,?)",
            (str(uuid.uuid4()), "remember",
             json.dumps({"fact": fid, "supersedes": None}), ts, h))
        return fid

    return cap.drain(spill_path, conn, remember_fn, converter=event_to_fact)


# ---------------------------------------------------------------- CLI

def main(argv=None):
    p = argparse.ArgumentParser(prog="capture_service")
    sub = p.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("capture")
    pc.add_argument("kind")
    pc.add_argument("text")
    pc.add_argument("--priority", default=None, choices=list(cap.PRIORITIES))
    pc.add_argument("--spill", default=None)

    pd = sub.add_parser("drain")
    pd.add_argument("--db", default=None)
    pd.add_argument("--spill", default=None)

    pv = sub.add_parser("verify-chain")
    pv.add_argument("--spill", default=None)

    a = p.parse_args(argv)

    if a.cmd == "capture":
        rec = capture_event(a.kind, a.text, priority=a.priority,
                            spill_path=a.spill)
        print(rec["event_id"])
        return 0
    if a.cmd == "drain":
        print(json.dumps(drain_once(db_path=a.db, spill_path=a.spill), indent=1))
        return 0
    if a.cmd == "verify-chain":
        ok, n, bad = cap.Capture(a.spill or DEFAULT_SPILL).verify_chain()
        print(json.dumps({"chain_ok": ok, "lines": n, "first_bad_line": bad}))
        return 0 if ok else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
