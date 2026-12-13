#!/usr/bin/env python3
"""
UMEM Apex v3 — contextual + incremental indexing (Wave-1 Agent 6 spec).

What this replaces: umem2.index_all() rebuilds TF-IDF vectors, entities and
relations for ALL facts on every run and bakes IDF into the stored vectors,
so every new fact silently changes the meaning of every stored vector, and
recall runs over raw content only.

What this module does instead:
 1. Contextual indexing — indexed_content =
        "[category | source_file | date | section-heading | entities] " + raw content
    is what FTS and vectors see. The facts table is NEVER rewritten and the
    stored hash stays over raw content; the contextual form lives only in
    the side table `facts_ctx`.
 2. Incremental indexing — index_new() touches only facts not yet indexed
    (tracked by a rowid watermark in meta + NOT EXISTS guards). No rebuilds.
 3. IDF at query time — `vectors_tf` stores RAW term counts per fact and
    `term_df` stores per-term document frequency. IDF is computed from the
    current df when a query vector (or doc vector) is built, so adding facts
    never invalidates stored data.
 4. BM25 leg v3 — standalone FTS5 table `facts_fts_ctx` over indexed_content.

Compatibility: the v2 `vectors` table is left completely untouched; all new
index data goes to facts_ctx / vectors_tf / term_df / facts_fts_ctx.
Stdlib only, offline. Importing this module has no side effects.
"""
import hashlib, json, math, re, sqlite3, sys, time, uuid
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem2 import DIM, entities, toks  # reuse v2 tokeniser + entity extractor verbatim

ROOT = Path(__file__).resolve().parent
DB = ROOT / "data" / "umem.db"

# ---------------------------------------------------------------- schema

SCHEMA = """
CREATE TABLE IF NOT EXISTS facts_ctx(
    fact_id TEXT PRIMARY KEY,
    indexed_content TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS vectors_tf(
    fact_id TEXT PRIMARY KEY,
    tf TEXT NOT NULL            -- JSON {term: raw_count} over indexed_content tokens
);
CREATE TABLE IF NOT EXISTS term_df(
    term TEXT PRIMARY KEY,
    df INTEGER NOT NULL         -- number of indexed docs containing the term
);
CREATE VIRTUAL TABLE IF NOT EXISTS facts_fts_ctx
    USING fts5(fact_id UNINDEXED, indexed_content);
"""


def ensure_schema(conn):
    """Create all index3 tables if missing. Idempotent; touches nothing else."""
    conn.executescript(SCHEMA)
    conn.commit()


# ------------------------------------------------------- contextual content

_HEADING_BOLD = re.compile(r"^\s*\*\*(.+?)\*\*", re.S)
_HEADING_LABEL = re.compile(r"^\s*([A-Za-z0-9][^*\n:]{0,58}):\*\*")  # 'METRIC-E:** ...' label style
_HEADING_MD = re.compile(r"^\s*#{1,6}\s*(.+)$", re.M)


def _section_heading(content):
    """Deterministic heading extraction: a leading **bold lead**, a leading
    'Label:**' lead, or a markdown heading inside the content;
    '' when the fact carries none of these."""
    m = _HEADING_BOLD.match(content) or _HEADING_LABEL.match(content)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()[:60]
    m = _HEADING_MD.search(content)
    if m:
        return re.sub(r"\s+", " ", m.group(1)).strip()[:60]
    return ""


def _source_file(source):
    """'MEMORY.md#L20' -> 'MEMORY.md'; a bare path is kept as-is."""
    if not source:
        return ""
    return source.split("#")[0].strip()


def build_indexed_content(fact_row):
    """Compose the contextual indexed form of one fact.

    fact_row: mapping (sqlite3.Row or dict) with keys
    content, category, source, created_at.
    Returns: '[category | source_file | date | heading | ent, ent, ...] ' + content
    The raw content is appended verbatim; nothing is summarised or altered.
    """
    content = fact_row["content"] or ""
    category = fact_row["category"] or ""
    src = _source_file(fact_row["source"])
    date = (fact_row["created_at"] or "")[:10]
    heading = _section_heading(content)
    ents = [name for _kind, name in entities(content)]
    prefix = "[" + " | ".join([category, src, date, heading, ", ".join(ents)]) + "] "
    return prefix + content


# ------------------------------------------------------------- raw TF + DF

def store_raw_tf(conn, fact_id, indexed_content):
    """Store raw term counts for one fact in vectors_tf and bump term_df.
    Returns the counts dict, or None if the fact was already stored
    (df is only ever bumped once per fact — re-runs are no-ops)."""
    counts = Counter(toks(indexed_content))
    cur = conn.execute(
        "INSERT OR IGNORE INTO vectors_tf(fact_id, tf) VALUES(?,?)",
        (fact_id, json.dumps(counts)),
    )
    if cur.rowcount == 0:
        return None
    conn.executemany(
        "INSERT INTO term_df(term, df) VALUES(?,1) "
        "ON CONFLICT(term) DO UPDATE SET df = df + 1",
        [(t,) for t in counts],
    )
    return counts


def doc_count(conn):
    """N for IDF: number of facts carrying a raw-TF row."""
    row = conn.execute("SELECT value FROM meta WHERE key='idx3_doc_count'").fetchone()
    if row:
        return int(row[0])
    return conn.execute("SELECT COUNT(*) FROM vectors_tf").fetchone()[0]


def _idf(df, n):
    return math.log((n + 1) / (df + 0.5)) + 1.0


def _hashed_vec(term_weights):
    """{term: weight} -> normalised DIM-dim hashed vector (same bucketing as umem2.vec)."""
    v = [0.0] * DIM
    for t, w in term_weights.items():
        idx = int.from_bytes(hashlib.sha256(t.encode()).digest()[:4], "big") % DIM
        v[idx] += w
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


def query_vector(query, conn):
    """Build the query's DIM-dim vector using CURRENT idf from term_df.
    Mirrors umem2.vec weighting: (1 + log(tf)) * idf per term, L2-normalised."""
    terms = list(dict.fromkeys(toks(query)))
    if not terms:
        return [0.0] * DIM
    n = doc_count(conn)
    df = dict(conn.execute(
        "SELECT term, df FROM term_df WHERE term IN (%s)" % ",".join("?" * len(terms)),
        terms,
    ).fetchall())
    counts = Counter(toks(query))
    weights = {t: (1 + math.log(c)) * _idf(df.get(t, 0), n) for t, c in counts.items()}
    return _hashed_vec(weights)


def doc_vector(fact_id, conn):
    """Build a fact's vector from its STORED raw TF with CURRENT idf.
    This is the payoff of not baking idf in: the doc vector is always
    consistent with the query vector, however many facts arrived since."""
    row = conn.execute("SELECT tf FROM vectors_tf WHERE fact_id=?", (fact_id,)).fetchone()
    if not row:
        return None
    counts = json.loads(row[0])
    n = doc_count(conn)
    df = dict(conn.execute(
        "SELECT term, df FROM term_df WHERE term IN (%s)" % ",".join("?" * len(counts)),
        list(counts),
    ).fetchall()) if counts else {}
    weights = {t: (1 + math.log(c)) * _idf(df.get(t, 0), n) for t, c in counts.items()}
    return _hashed_vec(weights)


def vector_search(query, conn, k=5):
    """Brute-force cosine over vectors_tf (same O(N) posture as v2 recall).
    Returns [(fact_id, cosine), ...] best first."""
    qv = query_vector(query, conn)
    out = []
    for fact_id, tf_json in conn.execute("SELECT fact_id, tf FROM vectors_tf"):
        counts = json.loads(tf_json)
        if not counts:
            continue
        n = doc_count(conn)
        df = dict(conn.execute(
            "SELECT term, df FROM term_df WHERE term IN (%s)" % ",".join("?" * len(counts)),
            list(counts),
        ).fetchall())
        weights = {t: (1 + math.log(c)) * _idf(df.get(t, 0), n) for t, c in counts.items()}
        dv = _hashed_vec(weights)
        out.append((fact_id, sum(a * b for a, b in zip(qv, dv))))
    out.sort(key=lambda x: -x[1])
    return out[:k]


# ------------------------------------------------------- incremental indexer

def _watermark(conn):
    row = conn.execute("SELECT value FROM meta WHERE key='idx3_watermark_rowid'").fetchone()
    return int(row[0]) if row else 0


def index_new(conn, since_id_or_watermark=0, limit=None):
    """Index only facts not yet indexed. Accepts a starting point as:
      - int rowid watermark (facts with rowid > watermark are candidates), or
      - a fact id string (its rowid becomes the watermark), or
      - None -> resume from the stored watermark in meta.
    A fact is a candidate only if it has no facts_ctx row AND no vectors_tf
    row, so re-runs and overlapping ranges are safe no-ops.
    Per fact: facts_ctx row, facts_fts_ctx row, raw TF + df, entities +
    relations (same id derivation as umem2.index_all). The v2 `vectors`
    table is NOT written. Commits once at the end; advances the watermark.
    Returns a stats dict."""
    ensure_schema(conn)
    if since_id_or_watermark is None:
        wm = _watermark(conn)
    elif isinstance(since_id_or_watermark, str):
        row = conn.execute("SELECT rowid FROM facts WHERE id=?", (since_id_or_watermark,)).fetchone()
        wm = row[0] if row else 0
    else:
        wm = int(since_id_or_watermark)

    sql = ("SELECT f.rowid AS _rid, f.id, f.content, f.category, f.source, f.created_at "
           "FROM facts f "
           "WHERE f.rowid > ? "
           "AND NOT EXISTS (SELECT 1 FROM facts_ctx c WHERE c.fact_id = f.id) "
           "AND NOT EXISTS (SELECT 1 FROM vectors_tf v WHERE v.fact_id = f.id) "
           "ORDER BY f.rowid")
    params = [wm]
    if limit:
        sql += " LIMIT ?"
        params.append(int(limit))

    t0 = time.time()
    n = ent_n = rel_n = 0
    max_rid = wm
    for r in conn.execute(sql, params):
        rid, fid = r[0], r[1]
        fact = {"content": r[2], "category": r[3], "source": r[4], "created_at": r[5]}
        indexed = build_indexed_content(fact)
        conn.execute("INSERT OR IGNORE INTO facts_ctx(fact_id, indexed_content) VALUES(?,?)",
                     (fid, indexed))
        conn.execute("INSERT INTO facts_fts_ctx(fact_id, indexed_content) VALUES(?,?)",
                     (fid, indexed))
        store_raw_tf(conn, fid, indexed)
        for kind, name in entities(fact["content"]):
            eid = hashlib.sha256(f"{kind}:{name}".encode()).hexdigest()[:32]
            conn.execute("INSERT OR IGNORE INTO entities VALUES(?,?,?)", (eid, kind, name))
            ent_n += 1
            cur = conn.execute("INSERT OR IGNORE INTO relations VALUES(?,?,?)",
                               (str(uuid.uuid4()), fid, eid))
            rel_n += cur.rowcount
        n += 1
        max_rid = max(max_rid, rid)

    if n:
        conn.execute("INSERT OR REPLACE INTO meta VALUES('idx3_watermark_rowid',?)", (str(max_rid),))
        total = conn.execute("SELECT COUNT(*) FROM vectors_tf").fetchone()[0]
        conn.execute("INSERT OR REPLACE INTO meta VALUES('idx3_doc_count',?)", (str(total),))
        conn.execute("INSERT OR REPLACE INTO meta VALUES('idx3_indexed_at',?)",
                     (time.strftime("%Y-%m-%dT%H:%M:%S%z"),))
    conn.commit()
    return {"indexed": n, "entities_seen": ent_n, "relations_new": rel_n,
            "watermark": max_rid, "elapsed_s": round(time.time() - t0, 3)}


# ---------------------------------------------------------------- FTS ctx

def rebuild_fts_ctx(conn):
    """Rebuild facts_fts_ctx from facts_ctx (the only FTS rebuild in v3 —
    needed only if facts_ctx was populated by another path). Returns row count."""
    ensure_schema(conn)
    conn.execute("DELETE FROM facts_fts_ctx")
    conn.execute("INSERT INTO facts_fts_ctx(fact_id, indexed_content) "
                 "SELECT fact_id, indexed_content FROM facts_ctx")
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM facts_fts_ctx").fetchone()[0]


def bm25_ctx(conn, query, k=10):
    """BM25 over contextual content. Returns [(fact_id, bm25_score), ...]."""
    terms = list(dict.fromkeys(toks(query)))
    if not terms:
        return []
    match = " OR ".join('"%s"' % t for t in terms)
    rows = conn.execute(
        "SELECT fact_id, bm25(facts_fts_ctx) FROM facts_fts_ctx "
        "WHERE facts_fts_ctx MATCH ? ORDER BY bm25(facts_fts_ctx) LIMIT ?",
        (match, k),
    ).fetchall()
    return [(r[0], r[1]) for r in rows]


# -------------------------------------------------------------------- CLI

def main(argv):
    import argparse
    ap = argparse.ArgumentParser(description="UMEM Apex v3 contextual incremental indexer")
    ap.add_argument("--db", default=str(DB))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_new = sub.add_parser("index-new")
    p_new.add_argument("--since", default=None, help="rowid watermark or fact id; default: stored watermark")
    p_new.add_argument("--limit", type=int, default=None)
    sub.add_parser("rebuild-fts")
    p_q = sub.add_parser("bm25")
    p_q.add_argument("query")
    p_q.add_argument("--k", type=int, default=10)
    p_v = sub.add_parser("vec")
    p_v.add_argument("query")
    p_v.add_argument("--k", type=int, default=5)
    args = ap.parse_args(argv)

    conn = sqlite3.connect(args.db)
    ensure_schema(conn)
    if args.cmd == "index-new":
        since = args.since
        if since is not None and since.isdigit():
            since = int(since)
        print(json.dumps(index_new(conn, since, args.limit), indent=1))
    elif args.cmd == "rebuild-fts":
        print(json.dumps({"facts_fts_ctx_rows": rebuild_fts_ctx(conn)}, indent=1))
    elif args.cmd == "bm25":
        print(json.dumps(bm25_ctx(conn, args.query, args.k), indent=1))
    elif args.cmd == "vec":
        print(json.dumps(vector_search(args.query, conn, args.k), indent=1))
    conn.close()


if __name__ == "__main__":
    main(sys.argv[1:])
