#!/usr/bin/env python3
"""UMEM Apex v4 — context-pack cache with dependency-tracked invalidation.

Wave-2 Agent 24 design, implemented:
  * Hot/warm/cold reality: the same packs get rebuilt every session. Cache them.
  * Invalidation is DEPENDENCY-TRACKED, never TTL-only: a cached pack dies the
    moment (a) any fact it contains stops being status='active' (superseded /
    deleted), or (b) any NEW active fact appears that shares one of the pack's
    entities and was created after the pack was built.
  * Canonical stable rendering: the cache key is a normalised form of
    (query, task_type, budget) so the same question always maps to one entry.
  * Token budgets per task type (TASK_BUDGETS). Budgets are in TOKENS;
    umem3.pack3() takes a CHAR budget, so chars = tokens * 4.
  * Value-per-token telemetry: every served pack can be logged with the tokens
    actually cited downstream; utilisation target >= 0.6 (see stats()).

TOKEN COUNTING: tokens are ESTIMATED as chars/4 (the usual ~4 chars/token
rule of thumb for English text). No real tokenizer is used — every token
figure this module returns is an approximation and is labelled as such.

Stdlib only. This module never writes to the facts table; it owns only the
pack_cache / pack_log tables (plus one additive index on facts.created_at).
Validation instant-compares timestamps in Python (the store mixes +05:30
and +00:00 offsets, so string comparison would be wrong); the scan it needs
is over the narrow (id, created_at) columns only.
"""
import hashlib, json, re, sqlite3
from datetime import datetime, timezone

try:  # share the engine's timestamp format so string comparisons line up
    from umem import now_iso
except Exception:  # pragma: no cover - standalone fallback
    def now_iso():
        return datetime.now(timezone.utc).astimezone().isoformat()

try:
    from umem2 import entities as _entities
except Exception:  # pragma: no cover
    def _entities(text):
        return []

# Token budgets per task type (tokens, chars/4 approximation).
TASK_BUDGETS = {"quick_lookup": 500, "standard": 2000, "report": 4000, "deep_rd": 8000}

DDL = """
CREATE TABLE IF NOT EXISTS pack_cache(
  cache_key TEXT PRIMARY KEY,
  query TEXT,
  pack TEXT,
  fact_ids TEXT,
  entities TEXT,
  token_est INT,
  created_at TEXT,
  hits INT DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pack_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT,
  query TEXT,
  task_type TEXT,
  tokens_served INT,
  tokens_used_est INT,
  fact_ids TEXT
);
CREATE INDEX IF NOT EXISTS idx_packcache_facts_created ON facts(created_at);
"""


def ensure_schema(conn):
    conn.executescript(DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(pack_cache)")}
    if "max_rowid" not in cols:
        conn.execute("ALTER TABLE pack_cache ADD COLUMN max_rowid INT")
        conn.commit()
    conn.commit()


def est_tokens(text):
    """Token estimate: chars/4 approximation (NOT a real tokenizer)."""
    return len(text) // 4


def canonical_key(query, task_type):
    """Stable cache key: whitespace/case-normalised query (word order KEPT —
    word order carries meaning, so no token sorting) + task_type + budget."""
    if task_type not in TASK_BUDGETS:
        raise ValueError(f"unknown task_type {task_type!r}; valid: {sorted(TASK_BUDGETS)}")
    norm = re.sub(r"\s+", " ", (query or "").strip().lower())
    raw = f"{norm}|{task_type}|{TASK_BUDGETS[task_type]}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _entity_names(text):
    return sorted({name for _kind, name in _entities(text)})


def _pack_fact_ids(conn, pack):
    """Recover full fact ids from a pack3 pack: lines are prefixed
    '[F:<id[:8]> · ...]'. Resolve each 8-char prefix against the facts table;
    on the (unlikely) prefix collision, track ALL matches — tracking extra
    ids only makes invalidation more conservative, never less."""
    prefixes = re.findall(r"^\[F:([0-9a-f]{8}) ·", pack, flags=re.M)
    ids = []
    for p in prefixes:
        for (fid,) in conn.execute("SELECT id FROM facts WHERE id LIKE ?", (p + "%",)):
            if fid not in ids:
                ids.append(fid)
    return ids


def _validate(conn, row):
    """Dependency check for a cached pack. Returns (ok, reason).
    Dies if: a packed fact is gone or no longer active, or a newer active
    fact shares any of the pack's entities."""
    fact_ids = json.loads(row["fact_ids"] or "[]")
    ents = json.loads(row["entities"] or "[]")
    if fact_ids:
        ph = ",".join("?" * len(fact_ids))
        found = {r[0]: r[1] for r in conn.execute(
            f"SELECT id, status FROM facts WHERE id IN ({ph})", fact_ids)}
        for fid in fact_ids:
            if fid not in found:
                return False, f"missing:{fid[:8]}"
            if found[fid] != "active":
                return False, f"superseded:{fid[:8]}"
    if ents:
        cutoff = _parse_ts(row["created_at"])
        # Rowid watermark (Wave-4 pilot fix): the store is append-only, so any
        # fact that could invalidate this pack has rowid > the watermark taken
        # at build time. Legacy rows without a watermark fall back to the full
        # scan. This turns validation from O(all facts) into O(new facts).
        try:
            wm = row["max_rowid"]
        except Exception:
            wm = None
        cached = set(fact_ids)
        # Timestamps in this store carry MIXED utc offsets (+05:30 from the
        # phone-side env, +00:00 from the VM), so raw string comparison of
        # created_at is WRONG — always compare parsed instants. An
        # unparseable timestamp is treated as newer (fail-closed: rebuild).
        def newer(ts):
            t = _parse_ts(ts)
            return t is None or cutoff is None or t > cutoff
        # (a) indexed path: entity relations written by the indexer
        ph = ",".join("?" * len(ents))
        try:
            for fid, fts in conn.execute(
                    f"""SELECT f.id, f.created_at FROM relations rel
                        JOIN entities e ON e.id = rel.entity_id
                        JOIN facts f ON f.id = rel.fact_id
                        WHERE e.name IN ({ph}) AND f.status='active'
                        AND (? IS NULL OR f.rowid > ?)""", (*ents, wm, wm)):
                if fid not in cached and newer(fts):
                    return False, f"new_fact:{fid[:8]}"
        except sqlite3.OperationalError:
            pass  # relations/entities tables absent on a bare v1 DB — path (b) still applies
        # (b) direct path: narrow scan of (id, created_at) for active facts,
        #     instant-compared in Python; content fetched only for the few
        #     genuinely newer facts. Entity names matched on space-stripped
        #     lowercase text so 'CYCLE12' matches 'CYCLE 12' in raw content.
        needles = {e.lower().replace(" ", "") for e in ents}
        newer_ids = [fid for fid, fts in conn.execute(
            "SELECT id, created_at FROM facts WHERE status='active' "
            "AND (? IS NULL OR rowid > ?)", (wm, wm))
            if fid not in cached and newer(fts)]
        for fid in newer_ids:
            r = conn.execute("SELECT content FROM facts WHERE id=?", (fid,)).fetchone()
            hay = ((r[0] if r else "") or "").lower().replace(" ", "")
            if any(n and n in hay for n in needles):
                return False, f"new_fact:{fid[:8]}"
    return True, "ok"


def _parse_ts(ts):
    """Parse an ISO timestamp to an aware datetime; None if unparseable.
    Naive timestamps are assumed UTC."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def get_or_build(conn, umem3, query, task_type="standard"):
    """Return the cached pack for (query, task_type) if its dependencies are
    still valid; otherwise rebuild via umem3.pack3 and store.
    Returns dict: {cache_key, query, task_type, pack, fact_ids, entities,
    token_est, created_at, status} where status is 'hit', 'miss', or
    'rebuilt:<reason>'."""
    ensure_schema(conn)
    key = canonical_key(query, task_type)
    budget_chars = TASK_BUDGETS[task_type] * 4
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT * FROM pack_cache WHERE cache_key=?", (key,)).fetchone()
    status = "miss"
    if row is not None:
        ok, reason = _validate(conn, row)
        if ok:
            conn.execute("UPDATE pack_cache SET hits = hits + 1 WHERE cache_key=?", (key,))
            conn.commit()
            return {"cache_key": key, "query": query, "task_type": task_type,
                    "pack": row["pack"], "fact_ids": json.loads(row["fact_ids"] or "[]"),
                    "entities": json.loads(row["entities"] or "[]"),
                    "token_est": row["token_est"], "created_at": row["created_at"],
                    "status": "hit"}
        status = f"rebuilt:{reason}"
    pack = umem3.pack3(query, budget=budget_chars)
    fact_ids = _pack_fact_ids(conn, pack)
    ents = _entity_names(query + "\n" + pack)
    token_est = est_tokens(pack)
    ts = now_iso()
    wm = conn.execute("SELECT COALESCE(MAX(rowid),0) FROM facts").fetchone()[0]
    conn.execute(
        """INSERT OR REPLACE INTO pack_cache
           (cache_key, query, pack, fact_ids, entities, token_est, created_at, hits, max_rowid)
           VALUES (?,?,?,?,?,?,?,0,?)""",
        (key, query, pack, json.dumps(fact_ids), json.dumps(ents), token_est, ts, wm))
    conn.commit()
    return {"cache_key": key, "query": query, "task_type": task_type, "pack": pack,
            "fact_ids": fact_ids, "entities": ents, "token_est": token_est,
            "created_at": ts, "status": status}


def log_use(conn, query, task_type, tokens_served, cited_fact_ids=None, pack_fact_ids=None):
    """Telemetry: record a served pack and how much of it was actually used.
    tokens_used_est is estimated (chars/4) from the CONTENT of the cited
    facts — the facts the downstream answer actually cited. If the cited ids
    are not given, used = 0. Returns the inserted row as a dict."""
    ensure_schema(conn)
    cited = list(cited_fact_ids or [])
    used = 0
    if cited:
        ph = ",".join("?" * len(cited))
        total_chars = 0
        for (content,) in conn.execute(
                f"SELECT content FROM facts WHERE id IN ({ph})", cited):
            total_chars += len(content or "")
        used = total_chars // 4  # chars/4 approximation, as everywhere here
    ts = now_iso()
    cur = conn.execute(
        "INSERT INTO pack_log(ts, query, task_type, tokens_served, tokens_used_est, fact_ids) "
        "VALUES (?,?,?,?,?,?)",
        (ts, query, task_type, int(tokens_served), int(used),
         json.dumps(list(pack_fact_ids if pack_fact_ids is not None else cited))))
    conn.commit()
    return {"id": cur.lastrowid, "ts": ts, "query": query, "task_type": task_type,
            "tokens_served": int(tokens_served), "tokens_used_est": int(used),
            "fact_ids": cited}


def stats(conn):
    """Cache + telemetry summary. hit_rate = hits / (hits + builds) where
    builds is approximated by the number of pack_cache rows (a rebuilt row
    replaces itself, so rebuilds are undercounted — stated, not hidden).
    utilisation = tokens_used / tokens_served over pack_log; target >= 0.6."""
    ensure_schema(conn)
    conn.row_factory = sqlite3.Row
    entries, hits = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(hits),0) FROM pack_cache").fetchone()
    builds = entries or 0
    hit_rate = (hits / (hits + builds)) if (hits + builds) else 0.0
    row = conn.execute(
        """SELECT COUNT(*) n, COALESCE(AVG(tokens_served),0) avg_served,
                  COALESCE(SUM(tokens_served),0) sum_served,
                  COALESCE(SUM(tokens_used_est),0) sum_used
           FROM pack_log""").fetchone()
    utilisation = (row["sum_used"] / row["sum_served"]) if row["sum_served"] else 0.0
    return {"entries": entries, "total_hits": hits, "hit_rate": round(hit_rate, 4),
            "log_rows": row["n"], "avg_tokens_served": round(row["avg_served"], 1),
            "tokens_served": row["sum_served"], "tokens_used_est": row["sum_used"],
            "utilisation": round(utilisation, 4), "utilisation_target": 0.6,
            "token_counting": "chars/4 approximation"}


if __name__ == "__main__":
    import sys
    print("packcache: import and call get_or_build(conn, umem3, query, task_type).")
    print("TASK_BUDGETS:", TASK_BUDGETS)
