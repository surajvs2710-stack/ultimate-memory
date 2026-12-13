#!/usr/bin/env python3
"""UMEM Apex v4 — corerank: standing-rules leg + deterministic feature reranker.

Problem (golden battery v3): single-hop Recall@5 = 12/16. All 4 misses were
core standing facts (Bob's current email, the mail-sending account, the
email sign-off, the Manday 80% rule) drowned by ~23.7k episodic-daily facts
in the RRF fusion — a core fact that the BM25/vector/graph legs rank at
position 60+ never reaches the top-5, however important it is.

Fix, in two parts:
1. core_candidates(): a "standing-rules leg". Facts in the standing-rule
   categories (core-memory, user) OR with importance >= 8 ALWAYS enter the
   candidate pool when they share >= 1 extracted entity with the query or
   >= 2 content tokens with it. They can no longer be crowded out before
   scoring.
2. rerank(): a deterministic feature scorer over the union pool. Every
   weight is a simple documented constant (below); no learned model, no
   randomness, stable tie-break on original pool order.

Feature weights (score units are arbitrary; only ordering matters):
  W_BASE    = 4.0   x the hit's original recall3 RRF score (~0.05-0.25),
                      so recall3's own ordering still counts (~0.2-1.0).
                      Core candidates not returned by recall3 get base 0.
  W_ENTITY  = 2.0   per entity (umem2.entities name) shared by query & fact,
                      capped at 3 entities (max +6.0).
  W_HARD    = 3.0   per exact hard-token match: a money value (normalised
                      to paise via umem3.hard_tokens) or a code (RS / EMP /
                      ORG) present in BOTH query and fact, capped at 2
                      (max +6.0). An exact code/money hit is near-proof
                      the fact is the one asked about.
  W_CONTAIN = 2.0   x token containment: |query toks ∩ fact toks| /
                      |query toks| (umem2.toks), in [0, 1] (max +2.0).
  W_CAT     = 1.5   x category prior: core-memory 1.0, user 0.9,
                      people-detail 0.7, people 0.6, goal 0.5, groups 0.4,
                      anything else 0.2, episodic-daily 0.0. Standing
                      rules outrank day-log noise on otherwise-equal hits.
  W_IMP     = 0.15  x importance (1-10) (max +1.5).
  W_RECENCY = 0.3   x 1/(1 + age_days/365) from created_at, in (0, 1]
                      (max +0.3). A gentle tie-breaker only — standing
                      rules must not expire just for being old.
  W_POOL    = 2.0   x (1 - pool_rank/pool_size) for hits that came from
                      recall3 (max +2.0). Preserves recall3's semantic
                      ordering — the reranker promotes standing facts
                      into contention, it does not flatten the vector
                      leg's judgement. Core-leg candidates get 0 here;
                      they earn their place via category/importance/
                      entity features.

  W_DIST    = 3.0   x sum over query stems shared with the fact of
                      1/(1 + pool_df), where pool_df = number of hits in
                      the rerank pool containing that stem. This is
                      pool-local IDF: a rare shared token ("account",
                      shared by 2 pool facts) is evidence; a common one
                      ("email", shared by 30) is nearly none.
  W_FCOV    = 2.0   x fact-side coverage: |shared stems| / |fact stems|.
                      The precision twin of containment (which is the
                      recall side): a short fact that is entirely about
                      the query ("Mail sending account: ALWAYS ...",
                      coverage 3/5) beats a long mail-round log that
                      merely mentions the same words (coverage ~3/40).

Token overlap (core-leg filter and containment) uses light stemming —
strip a trailing "ing" (len>6) or trailing "s" (len>3) — so "sends" /
"sending" / "mail" / "mails" match. Without it the mail-account fact
("Mail sending account: ALWAYS ...") shared only 1 raw token with the
query "Which email account sends team mails?" and was missed by the leg.
Query-side overlap also drops question words (which/what/who/how/...)
that umem2's STOP list lacks — they carry no topical signal.

recall4(conn_or_umem3, query, k): UMEM3.recall3(query, k=40) ∪
core_candidates, reranked, top-k returned in the same hit-dict shape as
recall3, with an added "score4" field (and "core": True on candidates that
entered via the standing-rules leg).

Stdlib only. Read-only against the DB (SELECTs only).
"""
import sys
from datetime import datetime, timezone

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem2 import entities as _entities, toks as _toks
from umem3 import UMEM3, hard_tokens

CORE_CATEGORIES = ("core-memory", "user")
CORE_MIN_IMPORTANCE = 8
MIN_SHARED_TOKENS = 2

W_BASE = 4.0
W_ENTITY = 2.0
ENTITY_CAP = 3
W_HARD = 3.0
HARD_CAP = 2
W_CONTAIN = 2.0
W_CAT = 1.5
CAT_PRIOR = {
    "core-memory": 1.0,
    "user": 0.9,
    "people-detail": 0.7,
    "people": 0.6,
    "goal": 0.5,
    "groups": 0.4,
    "episodic-daily": 0.0,
}
CAT_PRIOR_DEFAULT = 0.2
W_IMP = 0.15
W_RECENCY = 0.3
W_POOL = 2.0
W_DIST = 3.0
W_FCOV = 2.0
QSTOP = {"which", "what", "who", "whom", "how", "when", "where", "why",
         "does", "do", "did"}


def _entity_names(text):
    return {name for _kind, name in _entities(text)}


def _stem(tok):
    if len(tok) > 6 and tok.endswith("ing"):
        return tok[:-3]
    if len(tok) > 3 and tok.endswith("s"):
        return tok[:-1]
    return tok


def _stem_set(text):
    return {_stem(t) for t in _toks(text)}


def _q_stems(text):
    """Query-side stem set with question words removed."""
    return {_stem(t) for t in _toks(text) if t not in QSTOP}


def core_candidates(conn, query):
    """Standing-rules leg: core-category or importance>=8 active facts that
    share >=1 entity or >=2 content tokens with the query. Always pooled."""
    q_ents = _entity_names(query)
    q_toks = _q_stems(query)
    rows = conn.execute(
        "SELECT id,content,category,source,importance,created_at,status "
        "FROM facts WHERE status='active' AND (category IN (?,?) OR importance>=?)",
        (CORE_CATEGORIES[0], CORE_CATEGORIES[1], CORE_MIN_IMPORTANCE)).fetchall()
    out = []
    for r in rows:
        content = r["content"]
        shared_ent = q_ents & _entity_names(content)
        shared_tok = q_toks & _stem_set(content)
        if len(shared_ent) >= 1 or len(shared_tok) >= MIN_SHARED_TOKENS:
            out.append({"id": r["id"], "content": content, "category": r["category"],
                        "source": r["source"], "importance": r["importance"],
                        "created_at": r["created_at"], "status": r["status"],
                        "score": 0.0, "core": True})
    return out


def _recency(created_at):
    if not created_at:
        return 0.0
    try:
        dt = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max(0.0, (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0)
    except Exception:
        return 0.0
    return 1.0 / (1.0 + age_days / 365.0)


def rerank(query, hits):
    """Deterministic feature rerank of recall3-style hit dicts."""
    q_ents = _entity_names(query)
    q_toks = _q_stems(query)
    q_hard = hard_tokens(query)
    pool_size = sum(1 for h in hits if h.get("_pool_rank") is not None) or 1
    fact_stems = [_stem_set(h["content"]) for h in hits]
    pool_df = {}
    for fs in fact_stems:
        for t in fs & q_toks:
            pool_df[t] = pool_df.get(t, 0) + 1
    scored = []
    for idx, h in enumerate(hits):
        content = h["content"]
        ent = min(len(q_ents & _entity_names(content)), ENTITY_CAP)
        ht = hard_tokens(content)
        hard = min(len(q_hard["money"] & ht["money"]) + len(q_hard["codes"] & ht["codes"]), HARD_CAP)
        shared = q_toks & fact_stems[idx]
        contain = (len(shared) / len(q_toks)) if q_toks else 0.0
        dist = sum(1.0 / (1 + pool_df.get(t, 0)) for t in shared)
        fcov = (len(shared) / len(fact_stems[idx])) if fact_stems[idx] else 0.0
        cat = CAT_PRIOR.get(h.get("category"), CAT_PRIOR_DEFAULT)
        pr = h.get("_pool_rank")
        pool_bonus = W_POOL * (1.0 - pr / pool_size) if pr is not None else 0.0
        s = (W_BASE * (h.get("score") or 0.0)
             + W_ENTITY * ent
             + W_HARD * hard
             + W_CONTAIN * contain
             + W_CAT * cat
             + W_IMP * (h.get("importance") or 0)
             + W_RECENCY * _recency(h.get("created_at"))
             + W_DIST * dist
             + W_FCOV * fcov
             + pool_bonus)
        nh = {k: v for k, v in h.items() if k != "_pool_rank"}
        nh["score4"] = round(s, 4)
        scored.append((-s, idx, nh))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [h for _ns, _i, h in scored]


def recall4(conn_or_umem3, query, k=5):
    """recall3(k=40) ∪ core_candidates, reranked to top-k."""
    if hasattr(conn_or_umem3, "recall3"):
        m = conn_or_umem3
        conn = m.c
    else:
        conn = conn_or_umem3
        m = UMEM3()
    pool = m.recall3(query, k=40)
    for i, h in enumerate(pool):
        h["_pool_rank"] = i
    seen = {h["id"] for h in pool}
    for cand in core_candidates(conn, query):
        if cand["id"] not in seen:
            pool.append(cand)
            seen.add(cand["id"])
    return rerank(query, pool)[:k]


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "Bob Example current email"
    m = UMEM3()
    for h in recall4(m, q, k=5):
        print(f'{h["score4"]:7.3f} [{h["category"]}] {h["content"][:110]}')
