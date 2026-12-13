#!/usr/bin/env python3
"""
embed.py — UMEM Apex v4 dense local embeddings.

Replaces umem2's 512-dim hashed TF-IDF vectors stored as JSON text in
`vectors` (slow to parse, hash-collision-prone, zero synonym/paraphrase
matching) with dense embeddings stored as float32 BLOBs in `vectors2`.

PRIVACY: all embedding runs 100% locally (fastembed / ONNX Runtime on this
machine). Business text NEVER leaves this machine. The only network use is
downloading the public model files themselves, once, by fastembed.

Primary embedder : BAAI/bge-small-en-v1.5 via fastembed (384-dim, ONNX).
Fallback embedder: if fastembed/onnxruntime are not importable, the existing
                   TF-IDF vectors from `vectors` are converted to float32
                   BLOBs (model_id 'tfidf-hash512-blob') — no semantic gain,
                   but search becomes a fast numpy brute-force over BLOBs
                   instead of JSON parsing per query.

Usage:
    from embed import ensure_schema, embed_facts, search, embed_query
    ensure_schema(conn)
    n = embed_facts(conn)                 # incremental; skips done facts
    hits = search(conn, "Bob email", k=5)   # [(fact_id, score), ...]

CLI:
    python3 embed.py --db PATH embed [--limit N]
    python3 embed.py --db PATH search "query text" [-k 5]
    python3 embed.py --db PATH info
"""

import json
import math
import sqlite3
import struct
import sys
import time

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

DENSE_MODEL = "BAAI/bge-small-en-v1.5"
DENSE_MODEL_ID = "bge-small-en-v1.5"
FALLBACK_MODEL_ID = "tfidf-hash512-blob"

_embedder = None
_embedder_failed = False


# --------------------------------------------------------------------------
# Embedder loading (lazy, cached)
# --------------------------------------------------------------------------

def _sanitize_proxy_env():
    """httpx (used by huggingface_hub) crashes parsing bracketed IPv6
    entries like '[::1]' in NO_PROXY ('Invalid port: ':1]''). Strip those
    entries while the model downloads; the proxy itself stays in use."""
    import os
    saved = {}
    for key in ("no_proxy", "NO_PROXY"):
        if key in os.environ:
            saved[key] = os.environ[key]
            kept = [e for e in os.environ[key].split(",")
                    if e.strip() and not e.strip().startswith("[")
                    and "::" not in e]
            os.environ[key] = ",".join(kept) if kept else "localhost"
    return saved


def _load_embedder():
    """Return a fastembed TextEmbedding instance or None (fallback mode)."""
    global _embedder, _embedder_failed
    if _embedder is not None:
        return _embedder
    if _embedder_failed:
        return None
    import os
    saved = _sanitize_proxy_env()
    try:
        try:
            from fastembed import TextEmbedding
        except ImportError:
            # This VM's python3 has ENABLE_USER_SITE=False, so packages pip
            # installed with --user (PEP 668 box) are invisible by default.
            # Add the user site-packages dir explicitly and retry once.
            import site, sys
            usp = site.getusersitepackages()
            if usp not in sys.path:
                sys.path.insert(0, usp)
            from fastembed import TextEmbedding
        # fastembed's default cache (/tmp/fastembed_cache) is unusable here:
        # /tmp is a small tmpfs and the httpx download of the 66 MB model
        # stalls through the egress proxy. Prefer an existing populated
        # cache on the big disk; the model there was fetched once via curl
        # and SHA-256-verified against the repo manifest.
        cache_dir = os.environ.get("FASTEMBED_CACHE_PATH")
        if not cache_dir:
            for cand in (os.environ.get("UMEM_EMBED_CACHE", ".fastembed_cache"),
                         os.path.expanduser("~/.cache/fastembed")):
                if os.path.isdir(cand) and os.listdir(cand):
                    cache_dir = cand
                    break
        kwargs = {"model_name": DENSE_MODEL}
        if cache_dir:
            kwargs["cache_dir"] = cache_dir
        _embedder = TextEmbedding(**kwargs)
        return _embedder
    except Exception:
        _embedder_failed = True
        return None
    finally:
        for key, val in saved.items():
            os.environ[key] = val


def active_model_id():
    """model_id that embed_facts() will write right now."""
    return DENSE_MODEL_ID if _load_embedder() is not None else FALLBACK_MODEL_ID


# --------------------------------------------------------------------------
# Vector (de)serialisation
# --------------------------------------------------------------------------

def _to_blob(vec):
    """Normalise a vector and serialise as little-endian float32 BLOB."""
    if np is not None:
        a = np.asarray(vec, dtype=np.float32)
        n = float(np.linalg.norm(a))
        if n > 0:
            a = a / n
        return a.tobytes(), int(a.shape[0])
    vals = [float(x) for x in vec]
    n = math.sqrt(sum(x * x for x in vals)) or 1.0
    vals = [x / n for x in vals]
    return struct.pack("<%df" % len(vals), *vals), len(vals)


def _from_blob(blob, dim):
    if np is not None:
        return np.frombuffer(blob, dtype=np.float32, count=dim)
    return list(struct.unpack("<%df" % dim, blob[: 4 * dim]))


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

def ensure_schema(conn):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS vectors2 (
            fact_id  TEXT NOT NULL,
            model_id TEXT NOT NULL,
            dim      INTEGER NOT NULL,
            blob     BLOB NOT NULL,
            PRIMARY KEY (fact_id, model_id)
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_vectors2_model ON vectors2(model_id)")
    conn.commit()


# --------------------------------------------------------------------------
# Embedding facts (incremental)
# --------------------------------------------------------------------------

def embed_facts(conn, ids=None, batch_size=256, verbose=False):
    """
    Embed facts that don't yet have a vectors2 row for the active model.
    If `ids` is given, restricts to those fact ids (still incremental).
    Returns number of facts embedded in this call.
    """
    ensure_schema(conn)
    model_id = active_model_id()
    if ids is None:
        rows = conn.execute(
            "SELECT f.id, f.content FROM facts f "
            "LEFT JOIN vectors2 v ON v.fact_id = f.id AND v.model_id = ? "
            "WHERE v.fact_id IS NULL",
            (model_id,),
        ).fetchall()
    else:
        rows = []
        for fid in ids:
            r = conn.execute(
                "SELECT id, content FROM facts WHERE id = ?", (fid,)
            ).fetchone()
            if r is None:
                continue
            done = conn.execute(
                "SELECT 1 FROM vectors2 WHERE fact_id = ? AND model_id = ?",
                (fid, model_id),
            ).fetchone()
            if not done:
                rows.append(r)
    if not rows:
        return 0

    done_count = 0
    if model_id == DENSE_MODEL_ID:
        emb = _load_embedder()
        for i in range(0, len(rows), batch_size):
            chunk = rows[i : i + batch_size]
            texts = [r[1] for r in chunk]
            vecs = list(emb.embed(texts, batch_size=batch_size))
            for (fid, _content), vec in zip(chunk, vecs):
                blob, dim = _to_blob(vec)
                conn.execute(
                    "INSERT OR REPLACE INTO vectors2 VALUES (?,?,?,?)",
                    (fid, model_id, dim, blob),
                )
            conn.commit()
            done_count += len(chunk)
            if verbose:
                print(f"  embedded {done_count}/{len(rows)}", flush=True)
    else:
        # Fallback: convert existing TF-IDF JSON vectors to BLOBs.
        for fid, _content in rows:
            r = conn.execute(
                "SELECT vec FROM vectors WHERE fact_id = ?", (fid,)
            ).fetchone()
            if r is None:
                continue
            blob, dim = _to_blob(json.loads(r[0]))
            conn.execute(
                "INSERT OR REPLACE INTO vectors2 VALUES (?,?,?,?)",
                (fid, FALLBACK_MODEL_ID, dim, blob),
            )
            done_count += 1
            if done_count % batch_size == 0:
                conn.commit()
        conn.commit()
    return done_count


# --------------------------------------------------------------------------
# Query embedding + search
# --------------------------------------------------------------------------

def embed_query(text, model_id=None):
    """Embed one query string with the given (or active) model. Returns
    a normalised float32 numpy array (or list if numpy is unavailable)."""
    model_id = model_id or active_model_id()
    if model_id == DENSE_MODEL_ID:
        emb = _load_embedder()
        if emb is None:
            raise RuntimeError("dense model requested but fastembed unavailable")
        try:
            vec = list(emb.query_embed([text]))[0]
        except Exception:
            vec = list(emb.embed([text]))[0]
        blob, _dim = _to_blob(vec)
        return _from_blob(blob, len(blob) // 4)
    # Fallback: build the TF-IDF query vector exactly like umem2.vec().
    raise RuntimeError(
        "fallback model has no standalone query embedder; "
        "use search_fallback_tfidf() which mirrors umem2.recall2's vector leg"
    )


def search(conn, query, candidate_ids=None, k=10, model_id=None):
    """
    Cosine search over vectors2 BLOBs. Returns [(fact_id, score), ...]
    sorted by score desc. If candidate_ids is given, only those facts are
    scored. Vectors are stored L2-normalised, so cosine == dot product.
    """
    ensure_schema(conn)
    model_id = model_id or active_model_id()
    if model_id != DENSE_MODEL_ID:
        hits = search_fallback_tfidf(conn, query, k=max(k, 50) if candidate_ids else k)
        if candidate_ids:
            keep = set(candidate_ids)
            hits = [h for h in hits if h[0] in keep][:k]
        return hits
    q = embed_query(query, model_id=model_id)
    if candidate_ids is not None:
        if not candidate_ids:
            return []
        ph = ",".join("?" * len(candidate_ids))
        rows = conn.execute(
            f"SELECT fact_id, dim, blob FROM vectors2 "
            f"WHERE model_id = ? AND fact_id IN ({ph})",
            (model_id, *candidate_ids),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT fact_id, dim, blob FROM vectors2 WHERE model_id = ?",
            (model_id,),
        ).fetchall()
    if not rows:
        return []
    return _rank(rows, q, k)


def _rank(rows, q, k):
    if np is not None and hasattr(q, "shape"):
        dim = rows[0][1]
        mat = np.empty((len(rows), dim), dtype=np.float32)
        ids = []
        for i, (fid, d, blob) in enumerate(rows):
            ids.append(fid)
            mat[i] = np.frombuffer(blob, dtype=np.float32, count=d)
        scores = mat @ q
        order = np.argsort(-scores)[:k]
        return [(ids[i], float(scores[i])) for i in order]
    # Pure-python path (array module / lists).
    ql = list(q)
    scored = []
    for fid, d, blob in rows:
        v = _from_blob(blob, d)
        s = sum(a * b for a, b in zip(ql, v))
        scored.append((fid, s))
    scored.sort(key=lambda x: -x[1])
    return scored[:k]


def search_fallback_tfidf(conn, query, k=10):
    """Fallback-mode search: identical scoring to umem2's TF-IDF vector leg,
    but reading float32 BLOBs from vectors2 instead of JSON from vectors."""
    import os
    import sys as _sys
    _sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from umem2 import vec as tfidf_vec  # noqa: E402  (512-dim hashed TF-IDF)

    row = conn.execute("SELECT value FROM meta WHERE key='idf'").fetchone()
    idf = json.loads(row[0]) if row else {}
    qv = tfidf_vec(query, idf)
    rows = conn.execute(
        "SELECT fact_id, dim, blob FROM vectors2 WHERE model_id = ?",
        (FALLBACK_MODEL_ID,),
    ).fetchall()
    if not rows:
        return []
    blob, _ = _to_blob(qv)
    q = _from_blob(blob, 512)
    return _rank(rows, q, k)


# --------------------------------------------------------------------------
# Info
# --------------------------------------------------------------------------

def info(conn):
    ensure_schema(conn)
    out = {}
    for model_id, n, avg_dim, total_bytes in conn.execute(
        "SELECT model_id, COUNT(*), AVG(dim), SUM(LENGTH(blob)) "
        "FROM vectors2 GROUP BY model_id"
    ):
        out[model_id] = {
            "facts": n,
            "dim": avg_dim,
            "bytes_per_fact": (total_bytes / n) if n else 0,
            "total_mb": (total_bytes or 0) / 1e6,
        }
    out["active_model"] = active_model_id()
    return out


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _main(argv):
    import argparse

    p = argparse.ArgumentParser(description="UMEM Apex v4 dense embeddings")
    p.add_argument("--db", required=True)
    sub = p.add_subparsers(dest="cmd", required=True)
    pe = sub.add_parser("embed")
    pe.add_argument("--limit", type=int, default=None)
    pe.add_argument("--batch", type=int, default=256)
    ps = sub.add_parser("search")
    ps.add_argument("query")
    ps.add_argument("-k", type=int, default=5)
    sub.add_parser("info")
    a = p.parse_args(argv)

    conn = sqlite3.connect(a.db)
    if a.cmd == "embed":
        ids = None
        if a.limit:
            ids = [
                r[0]
                for r in conn.execute(
                    "SELECT id FROM facts LIMIT ?", (a.limit,)
                ).fetchall()
            ]
        t0 = time.time()
        n = embed_facts(conn, ids=ids, batch_size=a.batch, verbose=True)
        dt = time.time() - t0
        print(f"embedded {n} facts in {dt:.1f}s "
              f"({(n / dt if dt else 0):.1f} facts/s), model={active_model_id()}")
    elif a.cmd == "search":
        for fid, score in search(conn, a.query, k=a.k):
            r = conn.execute(
                "SELECT substr(content,1,120) FROM facts WHERE id = ?", (fid,)
            ).fetchone()
            print(f"{score:.4f}  {fid[:8]}  {r[0] if r else ''}")
    elif a.cmd == "info":
        print(json.dumps(info(conn), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
