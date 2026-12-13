#!/usr/bin/env python3
"""
UMEM Apex v3 — federation sync (Autobase pattern).

Design (Wave-2 Agent 18):
  A single linear hash chain cannot merge across two writers. So we do NOT
  merge chains — we merge SETS of per-origin chains:
    * Every fact belongs to exactly one origin chain (origin_node, origin_seq).
    * A node only ever appends to its OWN origin chain; its linkage stays a
      simple auditable line, verified with the v1 hash formula:
          hash = sha256(f"{prev_hash}|{id}|{created_at}|{content}")
    * Imported facts are stored verbatim (original hash / prev / timestamps).
      Never re-hashed, never re-chained. Storage is a set; global order is a
      deterministic VIEW (linearized_view), identical on every node holding
      the same set.
    * Convergence proof = same set_merkle + same fact count + same
      heads_vector on both nodes.
    * A node seeded by restoring another node's backup MUST register a fork
      (register_fork) before writing, so its new origin chain branches off the
      shared head under its own identity.

Stdlib only. This module never opens the live DB by itself; callers pass a
sqlite3 connection (row_factory=sqlite3.Row expected but not required).
"""
import hashlib, json, logging, sqlite3, uuid
from datetime import datetime, timezone

log = logging.getLogger("umem.sync")

GENESIS = "GENESIS"
DEFAULT_NODE = "muse-vm"

FACT_COLUMNS = ["id", "content", "category", "importance", "source",
                "created_at", "status", "supersedes", "superseded_by",
                "prev_hash", "hash",
                "origin_node", "origin_seq", "parents", "hlc", "branch_id"]


def fact_hash(prev_hash, fid, created_at, content):
    """The v1 hash formula — the ONLY formula sync ever verifies against."""
    return hashlib.sha256(f"{prev_hash}|{fid}|{created_at}|{content}".encode()).hexdigest()


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat()


def _ms(ts):
    try:
        return int(datetime.fromisoformat(ts).timestamp() * 1000)
    except Exception:
        return 0


def _hlc(ts, seq, node):
    """Hybrid Logical Clock stamp: wall-ms + per-origin seq + node id.
    Lexicographically sortable; deterministic for backfilled rows."""
    return f"{_ms(ts):013d}-{seq:08d}-{node}"


# --------------------------------------------------------------------------
# (1) Migration: additive columns + backfill of existing single-node rows
# --------------------------------------------------------------------------

def migration_statements(existing_columns=None):
    """Additive ALTER statements for the federation columns on `facts`.
    If existing_columns (iterable of column names) is given, statements for
    columns already present are omitted, making the result safe to apply."""
    cols = [
        ("origin_node", "ALTER TABLE facts ADD COLUMN origin_node TEXT"),
        ("origin_seq",  "ALTER TABLE facts ADD COLUMN origin_seq INTEGER"),
        ("parents",     "ALTER TABLE facts ADD COLUMN parents TEXT"),
        ("hlc",         "ALTER TABLE facts ADD COLUMN hlc TEXT"),
        ("branch_id",   "ALTER TABLE facts ADD COLUMN branch_id TEXT"),
    ]
    have = set(existing_columns or [])
    return [sql for name, sql in cols if name not in have]


def apply_migration(conn):
    """Apply any missing federation columns (idempotent)."""
    existing = [r[1] for r in conn.execute("PRAGMA table_info(facts)")]
    for sql in migration_statements(existing):
        conn.execute(sql)
    conn.execute("""CREATE TABLE IF NOT EXISTS sync_meta(
                      key TEXT PRIMARY KEY, value TEXT)""")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_facts_origin_seq
                    ON facts(origin_node, origin_seq)""")
    conn.commit()


def backfill(conn, node_id=DEFAULT_NODE):
    """Assign federation fields to existing single-node rows (origin_node
    IS NULL), in chain order (created_at, rowid — the v1 audit order):
      origin_node = node_id, origin_seq = 1..N in chain order,
      parents = [prev_hash], hlc derived deterministically from created_at.
    Returns the number of rows backfilled. Idempotent."""
    rows = conn.execute(
        "SELECT id, prev_hash, created_at FROM facts "
        "WHERE origin_node IS NULL ORDER BY created_at, rowid").fetchall()
    for i, r in enumerate(rows, start=1):
        prev = r["prev_hash"] if r["prev_hash"] is not None else GENESIS
        conn.execute(
            "UPDATE facts SET origin_node=?, origin_seq=?, parents=?, hlc=? "
            "WHERE id=?",
            (node_id, i, json.dumps([prev]), _hlc(r["created_at"], i, node_id),
             r["id"]))
    conn.commit()
    return len(rows)


def ensure_migrated(conn, node_id=DEFAULT_NODE):
    """One-call setup for an existing single-node DB."""
    apply_migration(conn)
    return backfill(conn, node_id)


# --------------------------------------------------------------------------
# Node identity / fork registration
# --------------------------------------------------------------------------

def _meta_get(conn, key):
    row = conn.execute("SELECT value FROM sync_meta WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def _meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO sync_meta(key, value) VALUES(?,?)",
                 (key, value))


def node_id(conn):
    return _meta_get(conn, "node_id") or DEFAULT_NODE


def current_head_hash(conn):
    row = conn.execute(
        "SELECT hash FROM facts ORDER BY created_at DESC, rowid DESC "
        "LIMIT 1").fetchone()
    return row[0] if row else GENESIS


def register_fork(conn, new_node_id):
    """Register this DB as a fork of the shared prefix, under a NEW node
    identity. Mandatory first step after restoring another node's backup,
    before writing anything: the branch_id is derived from the current
    shared head, and this node's future facts form their own origin chain
    whose first fact has parents=[shared_head].
    Returns {"node_id", "branch_id", "fork_point"}."""
    apply_migration(conn)
    head = current_head_hash(conn)
    branch_id = hashlib.sha256(f"fork:{head}:{new_node_id}".encode()).hexdigest()
    _meta_set(conn, "node_id", new_node_id)
    _meta_set(conn, "branch_id", branch_id)
    _meta_set(conn, "fork_point", head)
    conn.commit()
    return {"node_id": new_node_id, "branch_id": branch_id, "fork_point": head}


# --------------------------------------------------------------------------
# Appending to this node's own origin chain
# --------------------------------------------------------------------------

def origin_head(conn, origin):
    """(max_seq, head_hash) for one origin chain, or (0, None)."""
    row = conn.execute(
        "SELECT origin_seq, hash FROM facts WHERE origin_node=? "
        "ORDER BY origin_seq DESC LIMIT 1", (origin,)).fetchone()
    if row is None:
        return (0, None)
    return (row[0], row[1])


def append_fact(conn, origin, content, category="fact", importance=5,
                source="sync-local", supersedes=None):
    """Append a fact to `origin`'s own chain (the only legal write path for
    a federated node). prev = the origin chain's head, or — for a forked
    node's first fact — the shared head it forked from, or GENESIS.
    Returns {"id", "hash", "origin_seq", "created_at"}."""
    apply_migration(conn)
    seq, head = origin_head(conn, origin)
    if head is None:
        head = _meta_get(conn, "fork_point") or GENESIS
    fid = str(uuid.uuid4())
    ts = _now_iso()
    h = fact_hash(head, fid, ts, content)
    branch = _meta_get(conn, "branch_id") if origin != DEFAULT_NODE else None
    conn.execute(
        "INSERT INTO facts(id,content,category,importance,source,created_at,"
        "supersedes,prev_hash,hash,origin_node,origin_seq,parents,hlc,branch_id)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (fid, content, category, max(1, min(10, importance)), source, ts,
         supersedes, head, h, origin, seq + 1, json.dumps([head]),
         _hlc(ts, seq + 1, origin), branch))
    if supersedes:
        conn.execute("UPDATE facts SET status='superseded', superseded_by=? "
                     "WHERE id=?", (fid, supersedes))
    conn.commit()
    return {"id": fid, "hash": h, "origin_seq": seq + 1, "created_at": ts}


# --------------------------------------------------------------------------
# (2) Set Merkle root — order-independent, over sorted fact hashes
# --------------------------------------------------------------------------

def _leaf(h):
    return hashlib.sha256(b"leaf:" + h.encode()).digest()


def _node(left, right):
    return hashlib.sha256(b"node:" + left + right).digest()


def set_merkle(conn):
    """Merkle root over the SET of fact hashes: hashes sorted ascending,
    domain-separated leaves, pairwise combination, odd element promoted
    unchanged. Same fact set => same root, regardless of storage order."""
    hashes = sorted(r[0] for r in conn.execute("SELECT hash FROM facts"))
    if not hashes:
        return hashlib.sha256(b"umem-empty-set").hexdigest()
    level = [_leaf(h) for h in hashes]
    while len(level) > 1:
        nxt = []
        for i in range(0, len(level) - 1, 2):
            nxt.append(_node(level[i], level[i + 1]))
        if len(level) % 2 == 1:
            nxt.append(level[-1])
        level = nxt
    return level[0].hex()


# --------------------------------------------------------------------------
# (3) Heads vector
# --------------------------------------------------------------------------

def heads_vector(conn):
    """{origin_node: (max_origin_seq, head_hash)} for every known origin."""
    out = {}
    for origin, seq, h in conn.execute(
            "SELECT f.origin_node, f.origin_seq, f.hash FROM facts f "
            "WHERE f.origin_node IS NOT NULL AND f.origin_seq = "
            "(SELECT MAX(origin_seq) FROM facts WHERE origin_node = f.origin_node)"):
        out[origin] = (seq, h)
    return out


# --------------------------------------------------------------------------
# Deterministic global view
# --------------------------------------------------------------------------

def linearized_view(conn):
    """Deterministic linearization of the fact set: topological by parents
    (a fact appears only after the fact its chain links to), ties broken by
    (hlc, origin_node, origin_seq). Two nodes holding the same set produce
    the identical view. Returns a list of fact ids."""
    rows = conn.execute(
        "SELECT id, hash, parents, hlc, origin_node, origin_seq FROM facts"
    ).fetchall()
    by_hash = {r["hash"]: r for r in rows}
    children = {}
    indeg = {}
    for r in rows:
        deps = []
        for p in json.loads(r["parents"] or "[]"):
            if p in by_hash and p != r["hash"]:
                deps.append(by_hash[p]["id"])
        indeg[r["id"]] = len(deps)
        for d in deps:
            children.setdefault(d, []).append(r["id"])
    def key(fid):
        r = next(x for x in rows if x["id"] == fid)
        return (r["hlc"] or "", r["origin_node"] or "", r["origin_seq"] or 0, fid)
    ready = sorted([fid for fid, d in indeg.items() if d == 0], key=key)
    out = []
    while ready:
        fid = ready.pop(0)
        out.append(fid)
        for ch in children.get(fid, []):
            indeg[ch] -= 1
            if indeg[ch] == 0:
                ready.append(ch)
        ready.sort(key=key)
    if len(out) != len(rows):  # cycle / dangling parent — fall back to pure sort
        out = [r["id"] for r in sorted(rows, key=lambda r: (
            r["hlc"] or "", r["origin_node"] or "", r["origin_seq"] or 0, r["id"]))]
    return out


# --------------------------------------------------------------------------
# (4) Export delta — per-origin contiguous ranges the peer lacks
# --------------------------------------------------------------------------

def _peer_seq(peer_heads, origin):
    if not peer_heads or origin not in peer_heads:
        return 0
    v = peer_heads[origin]
    if isinstance(v, (list, tuple)):
        return int(v[0])
    return int(v)


def export_delta(conn, peer_heads):
    """NDJSON string of every fact the peer lacks: for each origin, the
    contiguous origin_seq range (peer's seq, local max]. Facts serialised
    verbatim — all columns needed to reconstruct and verify them."""
    lines = []
    origins = [r[0] for r in conn.execute(
        "SELECT DISTINCT origin_node FROM facts WHERE origin_node IS NOT NULL "
        "ORDER BY origin_node")]
    for origin in origins:
        pseq = _peer_seq(peer_heads, origin)
        rows = conn.execute(
            "SELECT %s FROM facts WHERE origin_node=? AND origin_seq>? "
            "ORDER BY origin_seq" % ",".join(FACT_COLUMNS), (origin, pseq))
        for r in rows:
            lines.append(json.dumps({c: r[c] for c in FACT_COLUMNS},
                                    ensure_ascii=False))
    return "\n".join(lines) + ("\n" if lines else "")


# --------------------------------------------------------------------------
# (5) Import delta — verify, then INSERT OR IGNORE. Idempotent.
# --------------------------------------------------------------------------

def _verify_fact(conn, rec, expected_prev):
    """Returns None if the fact is acceptable, else a rejection reason.
    Checks, in order: hash recomputation (v1 formula), parents linkage,
    chain linkage against the expected predecessor hash."""
    if rec.get("hash") != fact_hash(rec.get("prev_hash"), rec.get("id"),
                                    rec.get("created_at"), rec.get("content")):
        return "hash_mismatch"
    try:
        parents = json.loads(rec.get("parents") or "[]")
    except Exception:
        return "bad_parents"
    if not parents or parents[0] != rec.get("prev_hash"):
        return "parents_mismatch"
    if expected_prev is not None and rec.get("prev_hash") != expected_prev:
        return "chain_link_broken"
    if expected_prev is None:
        # First fact of an origin we have no predecessor for: its prev must
        # be GENESIS or a hash already present locally (a fork point).
        prev = rec.get("prev_hash")
        if prev != GENESIS:
            row = conn.execute("SELECT 1 FROM facts WHERE hash=?",
                               (prev,)).fetchone()
            if row is None:
                return "unknown_fork_point"
    return None


def import_delta(conn, ndjson):
    """Import an NDJSON delta produced by export_delta.
    Per origin, facts are applied in origin_seq order; each is verified
    (hash + parents + chain linkage within its origin) BEFORE insert.
    Unverifiable facts are rejected and logged, never inserted; the rest of
    the delta still applies. INSERT OR IGNORE makes re-importing the same
    delta a no-op. Returns stats:
      {"received", "inserted", "duplicates", "rejected": [{id, reason}]}"""
    apply_migration(conn)
    stats = {"received": 0, "inserted": 0, "duplicates": 0, "rejected": []}
    by_origin = {}
    for line in (ndjson or "").splitlines():
        line = line.strip()
        if not line:
            continue
        stats["received"] += 1
        try:
            rec = json.loads(line)
        except Exception:
            stats["rejected"].append({"id": None, "reason": "bad_json"})
            continue
        by_origin.setdefault(rec.get("origin_node"), []).append(rec)
    def _attempt(rec):
        """Returns 'inserted' | 'duplicate' | ('retry', reason) | ('reject', reason)."""
        fid = rec.get("id")
        if conn.execute("SELECT 1 FROM facts WHERE id=?", (fid,)).fetchone():
            return "duplicate"
        seq = rec.get("origin_seq") or 0
        expected_prev = None
        if seq > 1:
            pred = conn.execute(
                "SELECT hash FROM facts WHERE origin_node=? AND origin_seq=?",
                (rec.get("origin_node"), seq - 1)).fetchone()
            if pred is None:
                return ("retry", "gap_predecessor_missing")
            expected_prev = pred[0]
        reason = _verify_fact(conn, rec, expected_prev)
        if reason:
            if reason == "unknown_fork_point":
                return ("retry", reason)
            return ("reject", reason)
        conn.execute(
            "INSERT OR IGNORE INTO facts(%s) VALUES(%s)" % (
                ",".join(FACT_COLUMNS), ",".join("?" * len(FACT_COLUMNS))),
            tuple(rec.get(c) for c in FACT_COLUMNS))
        return "inserted"

    pending = []
    for origin, recs in by_origin.items():
        recs.sort(key=lambda r: r.get("origin_seq") or 0)
        for rec in recs:
            res = _attempt(rec)
            if res == "inserted":
                stats["inserted"] += 1
            elif res == "duplicate":
                stats["duplicates"] += 1
            elif res[0] == "retry":
                pending.append((rec, res[1]))
            else:
                stats["rejected"].append({"id": rec.get("id"), "reason": res[1]})
                log.warning("sync reject %s: %s", rec.get("id"), res[1])
    # Retry pass: a fork-point / predecessor may land later in the same delta
    # (origins are processed independently). Loop until no progress.
    while pending:
        progressed = False
        still = []
        for rec, _prev_reason in pending:
            res = _attempt(rec)
            if res == "inserted":
                stats["inserted"] += 1
                progressed = True
            elif res == "duplicate":
                stats["duplicates"] += 1
                progressed = True
            elif res[0] == "retry":
                still.append((rec, res[1]))
            else:
                stats["rejected"].append({"id": rec.get("id"), "reason": res[1]})
                log.warning("sync reject %s: %s", rec.get("id"), res[1])
        pending = still
        if not progressed:
            for rec, reason in pending:
                stats["rejected"].append({"id": rec.get("id"), "reason": reason})
                log.warning("sync reject %s: %s", rec.get("id"), reason)
            break
    conn.commit()
    return stats


def sync_with_peer(local_conn, peer_conn):
    """Full two-way sync between two open connections (used by tests and by
    the SSH transport wrapper, which proxies the peer side). Returns
    (stats_local_import, stats_peer_import)."""
    to_peer = export_delta(local_conn, heads_vector(peer_conn))
    stats_peer = import_delta(peer_conn, to_peer)
    to_local = export_delta(peer_conn, heads_vector(local_conn))
    stats_local = import_delta(local_conn, to_local)
    return stats_local, stats_peer


def converged(conn_a, conn_b):
    """Convergence proof: same set root, same count, same heads vector."""
    na = conn_a.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    nb = conn_b.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    return (na == nb
            and set_merkle(conn_a) == set_merkle(conn_b)
            and heads_vector(conn_a) == heads_vector(conn_b))
