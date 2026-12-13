#!/usr/bin/env python3
"""UMEM Apex v4 — swarm sequencer: the ONLY write path for subagents.

Wave-2 Agent 16 rule: subagents must NEVER write umem.db directly. UMEM's
integrity model is a single linear hash chain — if two writers read the same
head and both append, the chain forks and one branch's facts become
unverifiable. So writers never touch the DB at all:

  writer ──submit()──► inbox/<writer>.jsonl   (append-only, one O_APPEND write)
                              │
  Sequencer (single process) ─┘ drain(): deterministic order
      (filename, then line no) → per envelope: batch.remember_many()
      (the fast committer) → record idem_key in sequencer_committed_keys.

Envelope = {"idem_key": str, "writer": str, "ts": iso8601,
            "items": [{"content","category","importance","source","origin"}]}
Items are committed via batch.remember_many, which runs gate.py on every
item first: gate-REJECT/QUARANTINE items are skipped and reported in the
drain stats, never stored; the envelope still counts as committed (a replay
would hit the same gate verdicts).

IDEMPOTENCY & THE CRASH WINDOW (honest version)
-----------------------------------------------
remember_many commits the facts in its own transaction; the idem_key is
recorded in sequencer_committed_keys IMMEDIATELY after, in a second small
commit. A crash between the two loses the key record but not the facts.
On restart the envelope replays, and drain() catches the replay BEFORE
storing: if every item's content is already present in facts (matched on
content_hash when that column exists, else exact content), the envelope is
treated as already-committed — the key is recorded and nothing is stored
twice. Known limitation of that catch: if two DIFFERENT envelopes
legitimately carry byte-identical item contents, the second can be
mistaken for a replay of the first — its facts already exist (the memory
content is correct) but its distinct source/provenance lines are not
stored separately. If the presence check is bypassed, a replay simply
appends duplicate facts under fresh ids: the chain stays valid
(append-only), never forks — duplicates are recall noise, not corruption.

FORK DETECTOR
-------------
audit_chain(conn) wraps batch.audit_fast (O(N), fail-closed). A forked
write shows up as a prev_hash mismatch (two facts chained onto the same
parent cannot both verify in chain order). Sequencer.drain() audits BEFORE
starting, verifies the chain head read-back after EVERY envelope (cheap),
optionally runs the full audit after every envelope (strict_audit=True),
and audits again at the end. Any break raises ChainForkError and STOPS the
drain — later envelopes are left untouched in the inbox.

SNAPSHOT ISOLATION (approximation, documented)
----------------------------------------------
snapshot_seq(conn) returns the current max fact rowid. build_pack_at()
builds a context pack as of that seq by running UMEM3.recall3 live and
filtering the returned hits to facts with rowid <= seq. This is an
APPROXIMATION: candidate generation (FTS / graph / vector legs and the
importance prior) runs over the live index, so post-seq facts can
influence which pre-seq facts get ranked in — but no post-seq fact is
ever EMITTED in the pack. Scores are live scores, not at-seq scores.

Stdlib only. CLI refuses the live DB path unless --force.
"""
import json, os, re, sqlite3, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import batch as _batch
from umem import now_iso

COMMITTED_KEYS_DDL = """
CREATE TABLE IF NOT EXISTS sequencer_committed_keys(
  idem_key TEXT PRIMARY KEY,
  writer TEXT,
  envelope_file TEXT,
  line_no INTEGER,
  committed_at TEXT,
  facts_stored INTEGER DEFAULT 0
);
"""

_WRITER_SAFE = re.compile(r"[^A-Za-z0-9_.-]+")


class ChainForkError(RuntimeError):
    """Raised when the hash chain fails audit — drain halts immediately."""
    def __init__(self, message, audit=None):
        super().__init__(message)
        self.audit = audit


# --------------------------------------------------------------------------
# Inbox
# --------------------------------------------------------------------------

def _writer_file(inbox_dir, writer):
    name = _WRITER_SAFE.sub("_", str(writer)).strip("._") or "writer"
    return Path(inbox_dir) / f"{name}.jsonl"


def submit(inbox_dir, envelope):
    """Append one envelope to the writer's inbox file with a single
    O_APPEND write. Returns the file path written to.
    The envelope is stored verbatim (plus a filled ts if absent)."""
    if not isinstance(envelope, dict) or not envelope.get("idem_key"):
        raise ValueError("envelope must be a dict with a non-empty 'idem_key'")
    if not envelope.get("writer"):
        raise ValueError("envelope must name its 'writer'")
    if not isinstance(envelope.get("items"), list):
        raise ValueError("envelope 'items' must be a list")
    env = dict(envelope)
    env.setdefault("ts", now_iso())
    line = (json.dumps(env, ensure_ascii=False) + "\n").encode("utf-8")
    path = _writer_file(inbox_dir, env["writer"])
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(fd, line)          # single write: atomic vs other appenders
        os.fsync(fd)
    finally:
        os.close(fd)
    return path


def read_envelopes(inbox_dir):
    """Yield (filename, line_no, envelope|None, raw_line) in deterministic
    order: filename sorted, then line number. envelope is None when the
    line is not parseable JSON / not an object."""
    inbox = Path(inbox_dir)
    if not inbox.exists():
        return
    for path in sorted(inbox.glob("*.jsonl"), key=lambda p: p.name):
        with open(path, encoding="utf-8", errors="ignore") as fh:
            for line_no, raw in enumerate(fh, 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    env = json.loads(raw)
                    if not isinstance(env, dict):
                        env = None
                except Exception:
                    env = None
                yield (path.name, line_no, env, raw)


# --------------------------------------------------------------------------
# Chain audit / fork detector
# --------------------------------------------------------------------------

def ensure_tables(conn):
    conn.executescript(COMMITTED_KEYS_DDL)
    conn.commit()


def audit_chain(conn):
    """Fork detector: batch.audit_fast (O(N), fail-closed).
    Returns the audit dict; chain_ok False means forked/tampered."""
    return _batch.audit_fast(conn)


def snapshot_seq(conn):
    """Current snapshot sequence = max fact rowid (0 when empty)."""
    r = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM facts").fetchone()
    return int(r[0])


def _head_hash(conn):
    r = conn.execute(
        "SELECT hash FROM facts ORDER BY created_at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    return r[0] if r else "GENESIS"


def _content_present(conn, items, has_content_hash):
    """Replay catch: True only if EVERY item's content is already in facts.
    Matches on content_hash when the column exists, else exact content."""
    import hashlib
    for it in items:
        content = it.get("content")
        if content is None:
            return False
        if has_content_hash:
            # Match on EITHER signal: rows written before the content_hash
            # column existed (or by a writer that didn't fill it) carry NULL
            # there, so a hash-only check would miss them and re-store.
            ch = hashlib.sha256(content.encode()).hexdigest()
            row = conn.execute(
                "SELECT 1 FROM facts WHERE content_hash=? OR content=? LIMIT 1",
                (ch, content)).fetchone()
        else:
            row = conn.execute(
                "SELECT 1 FROM facts WHERE content=? LIMIT 1", (content,)).fetchone()
        if row is None:
            return False
    return len(items) > 0


# --------------------------------------------------------------------------
# Snapshot-isolated pack (approximation — see module docstring)
# --------------------------------------------------------------------------

def build_pack_at(umem3, query, seq, k=60):
    """Recall as of snapshot seq: run UMEM3.recall3 live, keep only hits
    whose fact rowid <= seq. Returns hit dicts (recall3 shape + 'rowid').
    APPROXIMATION: ranking/candidate generation use the live index; only
    emission is filtered. No post-seq fact can appear in the result."""
    hits = umem3.recall3(query, k=k)
    if not hits:
        return []
    ids = [h["id"] for h in hits]
    rowids = {}
    for r in umem3.c.execute(
            "SELECT id, rowid FROM facts WHERE id IN (%s)"
            % ",".join("?" * len(ids)), ids):
        rowids[r["id"]] = r["rowid"]
    out = []
    for h in hits:
        rid = rowids.get(h["id"])
        if rid is not None and rid <= seq:
            hh = dict(h)
            hh["rowid"] = rid
            out.append(hh)
    return out


# --------------------------------------------------------------------------
# Sequencer
# --------------------------------------------------------------------------

class Sequencer:
    """Single-writer drainer. One Sequencer process owns DB writes;
    every other agent only submit()s envelopes to the inbox."""

    def __init__(self, inbox_dir, umem, strict_audit=False):
        self.inbox_dir = Path(inbox_dir)
        self.umem = umem
        self.conn = umem.c
        self.strict_audit = strict_audit
        ensure_tables(self.conn)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(facts)")}
        self._has_content_hash = "content_hash" in cols

    # -- internals ---------------------------------------------------------
    def _is_committed(self, idem_key):
        return self.conn.execute(
            "SELECT 1 FROM sequencer_committed_keys WHERE idem_key=?",
            (idem_key,)).fetchone() is not None

    def _record_key(self, idem_key, writer, filename, line_no, facts_stored):
        self.conn.execute(
            "INSERT OR IGNORE INTO sequencer_committed_keys"
            "(idem_key, writer, envelope_file, line_no, committed_at, facts_stored)"
            " VALUES(?,?,?,?,?,?)",
            (idem_key, writer, filename, line_no, now_iso(), facts_stored))
        self.conn.commit()

    def _audit_or_raise(self, where):
        audit = audit_chain(self.conn)
        if not audit["chain_ok"]:
            raise ChainForkError(
                f"hash chain broken ({where}); first broken fact "
                f"{audit['first_broken_id']} — drain halted, "
                f"{len(audit['chain_broken_ids'])} broken id(s)",
                audit=audit)
        return audit

    # -- main entry --------------------------------------------------------
    def drain(self):
        """Process every uncommitted envelope in deterministic order.
        Returns a stats dict. Raises ChainForkError on any chain break —
        envelopes after the break point are NOT processed."""
        stats = {"envelopes_seen": 0, "envelopes_committed": 0,
                 "envelopes_duplicate": 0, "envelopes_replayed_caught": 0,
                 "envelopes_error": 0, "items_stored": 0,
                 "items_gate_skipped": 0, "errors": [],
                 "head_before": _head_hash(self.conn),
                 "head_after": None, "chain_ok": None}

        self._audit_or_raise("pre-drain audit")

        for filename, line_no, env, _raw in read_envelopes(self.inbox_dir):
            stats["envelopes_seen"] += 1
            where = f"{filename}#{line_no}"
            if env is None or not env.get("idem_key") \
                    or not isinstance(env.get("items"), list):
                stats["envelopes_error"] += 1
                stats["errors"].append({"where": where,
                                         "error": "malformed envelope"})
                continue
            idem_key = env["idem_key"]
            if self._is_committed(idem_key):
                stats["envelopes_duplicate"] += 1
                continue

            items = env["items"]
            # Crash-window replay catch: key record lost but facts landed.
            if items and _content_present(self.conn, items,
                                          self._has_content_hash):
                self._record_key(idem_key, env.get("writer"), filename,
                                 line_no, 0)
                stats["envelopes_replayed_caught"] += 1
                stats["envelopes_committed"] += 1
                continue

            result = _batch.remember_many(self.umem, items)
            # Cheap per-envelope fork check: the live head must be exactly
            # the head remember_many says it chained to.
            if result["count_stored"] > 0:
                live_head = _head_hash(self.conn)
                if live_head != result["head"]:
                    raise ChainForkError(
                        f"head mismatch after {where}: sequencer head "
                        f"{result['head']} != live head {live_head} — "
                        f"another writer may have appended; drain halted")
            self._record_key(idem_key, env.get("writer"), filename,
                             line_no, result["count_stored"])
            stats["envelopes_committed"] += 1
            stats["items_stored"] += result["count_stored"]
            stats["items_gate_skipped"] += result["count_skipped"]
            if self.strict_audit:
                self._audit_or_raise(f"post-envelope audit at {where}")

        final = self._audit_or_raise("post-drain audit")
        stats["chain_ok"] = final["chain_ok"]
        stats["head_after"] = _head_hash(self.conn)
        return stats


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _main(argv):
    import argparse
    from umem import UMEM, DB as LIVE_DB
    ap = argparse.ArgumentParser(description="UMEM Apex swarm sequencer")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("drain", "audit", "snapshot-seq"):
        p = sub.add_parser(name)
        p.add_argument("--db", default=str(LIVE_DB))
        p.add_argument("--inbox", default=str(
            Path(__file__).resolve().parent / "inbox"))
        p.add_argument("--force", action="store_true",
                       help="allow operating on the live DB")
        p.add_argument("--strict-audit", action="store_true")
    args = ap.parse_args(argv)
    if Path(args.db).resolve() == Path(LIVE_DB).resolve() and not args.force:
        print(f"REFUSED: {args.db} is the live UMEM DB; pass --force to proceed",
              file=sys.stderr)
        return 2
    umem = UMEM(db=args.db)
    if args.cmd == "audit":
        print(json.dumps(audit_chain(umem.c), indent=1))
    elif args.cmd == "snapshot-seq":
        print(snapshot_seq(umem.c))
    else:
        seq = Sequencer(args.inbox, umem, strict_audit=args.strict_audit)
        try:
            print(json.dumps(seq.drain(), indent=1))
        except ChainForkError as e:
            print(f"CHAIN FORK DETECTED: {e}", file=sys.stderr)
            return 3
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
