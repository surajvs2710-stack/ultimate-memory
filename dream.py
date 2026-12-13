#!/usr/bin/env python3
"""UMEM Apex v3 — dream.py: self-improvement / reflective-memory harness.

Design (Wave-2 Agent 13 spec, the operator propose-only governance):
  telemetry -> probes -> reflect -> verify -> PROPOSE. The dream cycle NEVER
  writes facts: it only reads memory, runs deterministic golden probes,
  detects recall failures, and files *proposals* for a human/standing-rule
  decision. Hard invariant, asserted by dream_cycle(): the facts-table Merkle
  root is identical before and after a dream run.

Components:
  1. DDL()                 - SQL string for the telemetry/proposal tables
                             (recall_log, probes, probe_runs, proposals,
                             dream_runs). Returned, NOT executed here, so
                             integration decides when to apply it.
  2. SEED_PROBES + run_probes(umem, probes, k=5)
                           - golden canary probes against any object with
                             recall3(query, k=...) -> [{id, content, ...}].
  3. detect_stale_hits()   - F2: superseded / expired fact in a recall result.
     detect_dead_critical()- F8: importance>=8 fact never recalled in 30 days.
                             Both are pure functions over provided rows.
  4. Proposal store        - create_proposal / list_proposals /
                             expire_proposals over a passed sqlite3 conn.
  5. dream_cycle(conn, umem) - orchestrator skeleton: audit gate -> probes ->
                             F2/F8 scans -> maintenance proposals only.

Stdlib only. No import of umem/umem2/umem3: the caller passes the engine
object in (duck-typed), which keeps this module testable on a scratch DB.

CLI is guarded: it refuses to run against the live DB path unless --force.
"""
import argparse
import hashlib
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timedelta, timezone

LIVE_DB = "data/umem.db"
PROPOSAL_TTL_DAYS = 14

# --------------------------------------------------------------------------
# 1. Schema (returned as a string; integration applies it when ready)
# --------------------------------------------------------------------------

def DDL():
    """SQL for the dream/telemetry plane. Deliberately NOT part of the fact
    hash chain: instrumentation must never be able to corrupt memory."""
    return """
CREATE TABLE IF NOT EXISTS recall_log(
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, query TEXT,
  returned_ids TEXT,            -- JSON list, rank order
  scores TEXT,                  -- JSON list, aligned with returned_ids
  top1_margin REAL,             -- score[0]-score[1]; low = fragile recall
  zero_hit INTEGER DEFAULT 0,
  pack_id TEXT, session TEXT);
CREATE TABLE IF NOT EXISTS probes(
  id TEXT PRIMARY KEY, question TEXT NOT NULL,
  expect_substr TEXT NOT NULL,  -- JSON list; ANY match in top-k = pass
  expect_fact_id TEXT, category TEXT,
  created_from TEXT,            -- 'golden' | 'failure' | 'user'
  active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS probe_runs(
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, probe_id TEXT NOT NULL,
  dream_run TEXT, pass INTEGER NOT NULL,
  rank_of_expected INTEGER,     -- 1-based rank of first matching hit, NULL on miss
  detail TEXT);
CREATE TABLE IF NOT EXISTS proposals(
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, dream_run TEXT,
  kind TEXT NOT NULL,           -- ADD_REFLECTION | SUPERSEDE_SUGGEST |
                                -- IMPORTANCE_BUMP | ALIAS_LINK |
                                -- CONTRADICTION_RESOLVE | PROBE_ADD | INDEX_NOTE
  payload TEXT,                 -- JSON
  derived_from TEXT,            -- JSON list of fact ids (evidence)
  confidence REAL, dreamer_conf REAL, depth INTEGER,
  gate_result TEXT,             -- fidelity-gate verdict + reason codes
  status TEXT DEFAULT 'pending',-- pending | approved | rejected | expired
  decided_by TEXT, decided_at TEXT, applied_fact_id TEXT);
CREATE TABLE IF NOT EXISTS dream_runs(
  id TEXT PRIMARY KEY, ts TEXT NOT NULL, trigger_reason TEXT,
  pre_merkle TEXT, post_merkle TEXT,
  probes_before INTEGER, probes_after INTEGER,
  proposals_made INTEGER DEFAULT 0, proposals_auto_rejected INTEGER DEFAULT 0,
  failures TEXT,                -- JSON: F-code counts for the run
  status TEXT);                 -- ok | aborted_chain | maintenance_only
CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status);
CREATE INDEX IF NOT EXISTS idx_probe_runs_probe ON probe_runs(probe_id);
CREATE INDEX IF NOT EXISTS idx_recall_log_ts ON recall_log(ts);
"""


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _new_id():
    return str(uuid.uuid4())


# --------------------------------------------------------------------------
# 2. Golden seed probes (data only) + probe runner
# --------------------------------------------------------------------------
# Expected substrings are checked case-insensitively against the concatenated
# top-k recall contents. ANY one substring present = probe passes (mirrors the
# golden battery's expect-any semantics).

SEED_PROBES = [
    {"id": "probe-eco", "category": "definition",
     "question": "What is the METRIC-E definition per outlet?",
     "expect_substr": ["1,000", "1000"]},
    {"id": "probe-woa", "category": "definition",
     "question": "METRIC-W target per asset",
     "expect_substr": ["2,500", "2500"]},
    {"id": "probe-roc", "category": "definition",
     "question": "What is METRIC-R and its METRIC-E threshold?",
     "expect_substr": ["500"]},
    {"id": "probe-rs-code", "category": "identity",
     "question": "What is the current RS code for Acme Enterprises?",
     "expect_substr": ["ORG-NEW-001"]},
    {"id": "probe-smn00012", "category": "people",
     "question": "Mia Example EMP code",
     "expect_substr": ["EMP00012"]},
    {"id": "probe-bob-email", "category": "people",
     "question": "Bob Example current email",
     "expect_substr": ["bob@example.com"]},
    {"id": "probe-moc12-window", "category": "moc",
     "question": "CYCLE 12 dates how many days",
     "expect_substr": ["41 days", "41-day"]},
    {"id": "probe-net-day", "category": "rule",
     "question": "Net day sale 02 Dec calculation reported MTD",
     "expect_substr": ["2,53,966", "253966"]},
    {"id": "probe-bp", "category": "definition",
     "question": "Bill Productivity definition CYCLE 12 bill above",
     "expect_substr": ["600"]},
    {"id": "probe-manday", "category": "rule",
     "question": "Manday rule visit percentage threshold",
     "expect_substr": ["80%"]},
]


def run_probes(umem, probes=None, k=5, dream_run=None):
    """Run probes against any object exposing recall3(query, k=...).

    Returns a list of per-probe result dicts:
      {probe_id, question, pass, rank_of_expected, hit_id, detail}
    Pure with respect to memory: it only reads via recall3. Recording the
    results into probe_runs is the caller's job (record_probe_runs)."""
    probes = SEED_PROBES if probes is None else probes
    results = []
    for p in probes:
        expect = p["expect_substr"]
        if isinstance(expect, str):
            try:
                expect = json.loads(expect)
            except (ValueError, TypeError):
                expect = [expect]
        try:
            hits = umem.recall3(p["question"], k=k) or []
        except Exception as exc:  # a recall crash is a probe failure, not a dream crash
            results.append({"probe_id": p["id"], "question": p["question"],
                            "pass": False, "rank_of_expected": None,
                            "hit_id": None, "detail": f"recall_error: {exc}"})
            continue
        rank, hit_id = None, None
        for i, h in enumerate(hits):
            content = (h.get("content") or "").lower()
            if any(str(e).lower() in content for e in expect):
                rank, hit_id = i + 1, h.get("id")
                break
        results.append({"probe_id": p["id"], "question": p["question"],
                        "pass": rank is not None,
                        "rank_of_expected": rank, "hit_id": hit_id,
                        "detail": "ok" if rank is not None
                                  else f"none of {expect} in top-{k}"})
    return results


def record_probe_runs(conn, results, dream_run=None):
    """Persist probe results (telemetry plane only — never touches facts)."""
    ts = now_iso()
    for r in results:
        conn.execute(
            "INSERT INTO probe_runs(id, ts, probe_id, dream_run, pass,"
            " rank_of_expected, detail) VALUES(?,?,?,?,?,?,?)",
            (_new_id(), ts, r["probe_id"], dream_run,
             1 if r["pass"] else 0, r["rank_of_expected"], r["detail"]))
    conn.commit()
    return len(results)


def load_probes(conn):
    """Active probes from the probes table; falls back to SEED_PROBES."""
    try:
        rows = conn.execute(
            "SELECT id, question, expect_substr, category FROM probes"
            " WHERE active=1").fetchall()
    except sqlite3.Error:
        return list(SEED_PROBES)
    if not rows:
        return list(SEED_PROBES)
    out = []
    for r in rows:
        d = dict(r) if not isinstance(r, dict) else r
        out.append({"id": d["id"], "question": d["question"],
                    "expect_substr": d["expect_substr"],
                    "category": d.get("category")})
    return out


def seed_probes(conn):
    """Insert SEED_PROBES into the probes table (idempotent). Telemetry only."""
    for p in SEED_PROBES:
        conn.execute(
            "INSERT OR IGNORE INTO probes(id, question, expect_substr,"
            " category, created_from) VALUES(?,?,?,?, 'golden')",
            (p["id"], p["question"], json.dumps(p["expect_substr"]),
             p["category"]))
    conn.commit()
    return len(SEED_PROBES)


# --------------------------------------------------------------------------
# 3. Failure detectors — pure functions over provided rows
# --------------------------------------------------------------------------

def detect_stale_hits(recall_rows, fact_index):
    """F2 — stale hit: a recall result that is superseded, or whose valid_to
    is earlier than the query's as_of.

    recall_rows: iterable of dicts with at least {"id": ...} and optionally
                 "as_of" (the temporal anchor the recall was run with).
    fact_index:  {fact_id: {"status": ..., "valid_to": ...}} — provided by
                 the caller so this stays pure and testable.
    Returns a list of {"fact_id", "reason"} findings."""
    findings = []
    for row in recall_rows:
        fid = row.get("id")
        fact = fact_index.get(fid)
        if fact is None:
            continue
        if fact.get("status") == "superseded":
            findings.append({"fact_id": fid, "reason": "superseded_in_recall"})
            continue
        valid_to = fact.get("valid_to")
        as_of = row.get("as_of")
        if valid_to and as_of and valid_to < as_of:
            findings.append({"fact_id": fid,
                             "reason": f"valid_to {valid_to} < as_of {as_of}"})
    return findings


def detect_dead_critical(facts, recalled_ids, days=30, now=None,
                         min_importance=8):
    """F8 — dead critical fact: importance >= min_importance and not recalled
    once in the last `days` days.

    facts: iterable of dicts with id, importance, last_accessed (ISO or None),
           status.
    recalled_ids: set of fact ids seen in recall_log within the window
                  (caller-supplied; may be empty).
    A fact counts as recently recalled if it is in recalled_ids OR its
    last_accessed timestamp falls inside the window.
    Returns the list of offending fact dicts (id, importance, last_accessed)."""
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=days)
    dead = []
    for f in facts:
        if f.get("status") not in (None, "active"):
            continue
        if (f.get("importance") or 0) < min_importance:
            continue
        if f.get("id") in recalled_ids:
            continue
        last = f.get("last_accessed")
        recent = False
        if last:
            try:
                ts = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                recent = ts >= cutoff
            except ValueError:
                recent = False
        if not recent:
            dead.append({"fact_id": f.get("id"),
                         "importance": f.get("importance"),
                         "last_accessed": last})
    return dead


# --------------------------------------------------------------------------
# 4. Proposal store (operates on a caller-passed sqlite3 connection)
# --------------------------------------------------------------------------

AUTO_APPROVABLE_KINDS = {"PROBE_ADD", "ALIAS_LINK", "INDEX_NOTE"}
ALWAYS_MANUAL_KINDS = {"SUPERSEDE_SUGGEST", "CONTRADICTION_RESOLVE"}


def create_proposal(conn, kind, payload, derived_from=None, dream_run=None,
                    confidence=None, dreamer_conf=None, depth=0,
                    gate_result=None):
    """File a proposal. This is the ONLY write path the dream cycle uses,
    and it writes to the proposals table — never to facts."""
    pid = _new_id()
    conn.execute(
        "INSERT INTO proposals(id, ts, dream_run, kind, payload, derived_from,"
        " confidence, dreamer_conf, depth, gate_result, status)"
        " VALUES(?,?,?,?,?,?,?,?,?,?, 'pending')",
        (pid, now_iso(), dream_run, kind,
         json.dumps(payload) if not isinstance(payload, str) else payload,
         json.dumps(derived_from or []), confidence, dreamer_conf, depth,
         gate_result))
    conn.commit()
    return pid


def list_proposals(conn, status="pending", limit=100):
    rows = conn.execute(
        "SELECT * FROM proposals WHERE status=? ORDER BY ts LIMIT ?",
        (status, limit)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        for key in ("payload", "derived_from"):
            try:
                d[key] = json.loads(d[key]) if d.get(key) else d.get(key)
            except (ValueError, TypeError):
                pass
        out.append(d)
    return out


def expire_proposals(conn, ttl_days=PROPOSAL_TTL_DAYS, now=None):
    """Mark pending proposals older than the TTL as expired. Expired rows are
    kept forever (calibration statistics); they are never deleted."""
    now = now or datetime.now(timezone.utc)
    cutoff = (now - timedelta(days=ttl_days)).isoformat()
    cur = conn.execute(
        "UPDATE proposals SET status='expired'"
        " WHERE status='pending' AND ts < ?", (cutoff,))
    conn.commit()
    return cur.rowcount


# --------------------------------------------------------------------------
# 5. Dream cycle orchestrator (skeleton)
# --------------------------------------------------------------------------

def _facts_merkle(conn):
    """Order-independent set-Merkle over fact hashes stored in the DB.
    Used only as a before/after invariant check inside dream_cycle; the
    engine's own merkle() remains authoritative for reporting."""
    try:
        rows = conn.execute("SELECT hash FROM facts ORDER BY hash").fetchall()
    except sqlite3.Error:
        return None
    h = hashlib.sha256()
    for r in rows:
        h.update((r[0] or "").encode())
    return h.hexdigest()


def _engine_merkle(umem):
    m = getattr(umem, "merkle", None)
    if callable(m):
        try:
            root = m()
            return root.get("root", str(root)) if isinstance(root, dict) else str(root)
        except Exception:
            return None
    return None


def dream_cycle(conn, umem, trigger_reason="scheduled", session=None):
    """One dream run. Phases:
      0. Snapshot   - engine audit(); chain broken -> abort, report only.
      1. Probes     - golden canaries via recall3 (top-5).
      2. Detectors  - F2 stale hits across probe recalls, F8 dead criticals.
      3. Proposals  - maintenance only: PROBE_ADD for each failing probe,
                      IMPORTANCE_BUMP suggestions for F8 facts. NO fact
                      writes of any kind.
      4. Seal       - assert the facts Merkle root is unchanged; record the
                      run in dream_runs.

    conn: sqlite3 connection (row_factory=Row recommended) holding the dream
          tables (apply DDL() first) — in production this is the UMEM DB;
          in tests, a scratch DB.
    umem: duck-typed engine with audit(), recall3(), and optionally merkle().
          Its `c` attribute, if present, is used read-only for fact lookups.
    """
    run_id = _new_id()
    ts = now_iso()
    result = {"dream_run": run_id, "ts": ts, "status": None,
              "probes_passed": 0, "probes_total": 0, "failures": {},
              "proposals_made": 0, "pre_merkle": None, "post_merkle": None}

    # Phase 0 — snapshot / chain gate
    pre = _engine_merkle(umem) or _facts_merkle(conn)
    result["pre_merkle"] = pre
    audit = None
    if callable(getattr(umem, "audit", None)):
        try:
            audit = umem.audit()
        except Exception as exc:
            audit = {"chain_ok": False, "error": str(exc)}
    if audit is not None and not audit.get("chain_ok", False):
        result["status"] = "aborted_chain"
        _record_run(conn, run_id, ts, trigger_reason, pre, pre, result)
        return result

    # Phase 1 — canary probes
    probes = load_probes(conn)
    probe_results = run_probes(umem, probes, k=5, dream_run=run_id)
    record_probe_runs(conn, probe_results, dream_run=run_id)
    passed = sum(1 for r in probe_results if r["pass"])
    result["probes_passed"], result["probes_total"] = passed, len(probe_results)
    failures = {"F1": sum(1 for r in probe_results if not r["pass"])}

    # Phase 2 — deterministic detectors (read-only)
    fact_conn = getattr(umem, "c", None) or conn
    f2 = []
    try:
        hits = umem.recall3("memory standing rules definitions", k=10) or []
        idx = {}
        for h in hits:
            row = fact_conn.execute(
                "SELECT status, valid_to FROM facts WHERE id=?",
                (h.get("id"),)).fetchone()
            if row:
                d = dict(row)
                idx[h.get("id")] = {"status": d.get("status"),
                                    "valid_to": d.get("valid_to")}
        f2 = detect_stale_hits(hits, idx)
    except Exception:
        f2 = []
    failures["F2"] = len(f2)

    f8 = []
    try:
        rows = fact_conn.execute(
            "SELECT id, importance, last_accessed, status FROM facts"
            " WHERE status='active' AND importance>=8").fetchall()
        facts = [dict(r) for r in rows]
        recalled = set()
        try:
            since = (datetime.now(timezone.utc)
                     - timedelta(days=30)).isoformat()
            log_rows = conn.execute(
                "SELECT returned_ids FROM recall_log WHERE ts>=?",
                (since,)).fetchall()
            for lr in log_rows:
                try:
                    recalled.update(json.loads(lr[0]) or [])
                except (ValueError, TypeError):
                    pass
        except sqlite3.Error:
            recalled = set()
        f8 = detect_dead_critical(facts, recalled)
    except Exception:
        f8 = []
    failures["F8"] = len(f8)
    result["failures"] = failures

    # Phase 3 — maintenance proposals ONLY (no fact writes, ever)
    made = 0
    for r in probe_results:
        if not r["pass"]:
            create_proposal(
                conn, "PROBE_ADD",
                {"reason": "probe_failure", "probe_id": r["probe_id"],
                 "question": r["question"], "detail": r["detail"]},
                derived_from=[], dream_run=run_id,
                gate_result="auto: failure-driven regression probe")
            made += 1
    for d in f8[:25]:  # cap the nightly queue; the rest wait for tomorrow
        create_proposal(
            conn, "IMPORTANCE_BUMP",
            {"reason": "F8_dead_critical", "fact_id": d["fact_id"],
             "importance": d["importance"],
             "suggestion": "review: resurface or confirm still critical"},
            derived_from=[d["fact_id"]], dream_run=run_id,
            gate_result="auto: deterministic F8 detector")
        made += 1
    result["proposals_made"] = made
    expire_proposals(conn)

    # Phase 4 — seal: the dream must not have changed a single fact
    post = _engine_merkle(umem) or _facts_merkle(conn)
    result["post_merkle"] = post
    if pre is not None and post is not None and pre != post:
        result["status"] = "INVARIANT_VIOLATED"  # a dream changed facts: bug
    else:
        result["status"] = "maintenance_only" if failures.get("F1") else "ok"
    _record_run(conn, run_id, ts, trigger_reason, pre, post, result)
    return result


def _record_run(conn, run_id, ts, trigger_reason, pre, post, result):
    try:
        conn.execute(
            "INSERT INTO dream_runs(id, ts, trigger_reason, pre_merkle,"
            " post_merkle, probes_before, probes_after, proposals_made,"
            " failures, status) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (run_id, ts, trigger_reason, pre, post, None,
             result.get("probes_passed"), result.get("proposals_made", 0),
             json.dumps(result.get("failures", {})), result.get("status")))
        conn.commit()
    except sqlite3.Error:
        pass  # dream tables not applied yet: the run still reports via return


# --------------------------------------------------------------------------
# CLI — guarded against the live DB
# --------------------------------------------------------------------------

def main(argv=None):
    p = argparse.ArgumentParser(prog="umem-dream",
                                description="UMEM Apex dream cycle (propose-only)")
    p.add_argument("--db", default=":memory:",
                   help="scratch/telemetry DB path (default: in-memory)")
    p.add_argument("--force", action="store_true",
                   help="required to run against the live UMEM DB path")
    p.add_argument("--apply-ddl", action="store_true",
                   help="apply DDL() to --db before running")
    p.add_argument("--ddl", action="store_true",
                   help="print DDL() and exit")
    args = p.parse_args(argv)

    if args.ddl:
        print(DDL())
        return 0
    if args.db == LIVE_DB and not args.force:
        print("REFUSED: dream.py will not run against the live UMEM DB "
              "without --force.", file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    conn.row_factory = sqlite3.Row
    if args.apply_ddl:
        conn.executescript(DDL())
        seed_probes(conn)
    print(json.dumps({"db": args.db, "seed_probes": len(SEED_PROBES),
                      "note": "engine-backed dream_cycle is invoked by the "
                              "integrator with a live UMEM3 object; the CLI "
                              "only prepares a scratch telemetry DB."},
                     indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
