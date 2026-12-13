#!/usr/bin/env python3
"""UMEM Apex v4 — recall5: recall4 + contact-payload leg (fixes GQ-12).

Diagnosis (GQ-12 "Email sign-off format", measured on the live store):
the sign-off payload lives in two kinds of facts —
  (a) line-fragments of USER.md: the header fact ("Email sign-off for all
      team mails ... never use Acme Enterprises:", user, imp 9) matches
      the query lexically but carries NO payload; the payload fragments
      ("Acme Holdings Limited.", user, imp 9) share ZERO tokens with
      the query and are unreachable by any content-based leg.
  (b) episodic-daily facts that quote the full block (Alice Example / CSO /
      Acme Holdings Limited. / 0000000000).
recall3's fusion keeps an episodic needle in its top-5 (vector/BM25 judge
the whole text). corerank.rerank then DEMOTES every needle below payload-
free facts, because its features all reward *discussing* the topic:
  - containment / fact-coverage count query stems (sign-off, email,
    format); the needles' stems are mostly payload (names, org, phone),
    which earns nothing — hard_tokens only fires when the value is also
    in the QUERY, and a sign-off query cannot contain the phone it asks
    for;
  - pool-local IDF dilutes "sign-off" (dozens of pool facts mention it);
  - category prior gives episodic-daily 0.0 while core-memory "format"
    noise (report/PPT format rules) collects 1.5 + importance 1.2.
Measured recall4 ranks of the payload facts: 6, 7, 15, 23, 38 — the
battery needs one inside the top-5.

Fix — payload-type matching, the same principle as hard_tokens extended
to data the query cannot contain. For a contact-intent query (sign-off /
signature / contact / phone / address), the answer fact must itself BE a
contact block: it must carry structured contact data (a phone or email
pattern, via umem2.entities kinds) attached to an identity (a person
entity). Facts merely discussing sign-offs carry no payload and get
nothing. Two parts, mirroring the standing-rules leg's architecture:
  1. contact_candidates(): gated candidate leg — active facts with
     payload + person that are also topical (for sign-off/signature
     queries: the fact itself contains a sign-off/signature token; for
     other contact queries: >= 2 shared query stems). Admits payload
     facts the fusion legs missed.
  2. W_CONTACT = 2.5 added to score4 for payload+person facts in the
     pool when the gate fires. Just below an exact hard-token match
     (3.0): a full contact block is near-proof for a contact-format
     query, but its values are not query-verified the way an exact
     money/code match is.
The gate is intent-based, not question-based: it fires on the query's
contact vocabulary, so on the 28-question golden battery it fires ONLY
for GQ-12 — every other question's ranking is bit-identical to recall4.

recall5(conn_or_umem3, query, k): recall3(k=40) ∪ core_candidates ∪
contact_candidates, scored by corerank.rerank plus the contact feature,
top-k in the recall3 hit shape with added "score5" (and "contact": True
on hits that carry a contact payload under a fired gate).

Stdlib only. Read-only against the DB (SELECTs only).
"""
import re
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem2 import entities as _entities
from umem3 import UMEM3
import corerank
from corerank import _q_stems, _stem_set

# Contact-intent vocabulary: a query carrying any of these asks for a
# contact block / signature / how to reach someone — i.e. for payload,
# not for discussion of the topic.
CONTACT_GATE = ("sign-off", "sign off", "signoff", "signature",
                "contact", "phone", "address", "letterhead")
W_CONTACT = 2.5
PAYLOAD_KINDS = ("phone", "email")
SIGNOFF_STEMS = {"sign-off", "signoff", "signature"}


def contact_gate(query):
    """True when the query asks for a contact block / sign-off format."""
    ql = query.lower()
    return any(tok in ql for tok in CONTACT_GATE)


def has_contact_payload(content):
    """Fact carries structured contact data attached to an identity:
    a phone or email pattern AND a person entity (umem2.entities)."""
    kinds = {kind for kind, _name in _entities(content)}
    return ("person" in kinds) and any(k in kinds for k in PAYLOAD_KINDS)


def contact_candidates(conn, query):
    """Gated leg: payload+person facts that are topical for this query.
    Returns [] unless the contact gate fires."""
    if not contact_gate(query):
        return []
    q_stems = _q_stems(query)
    sig_query = bool(SIGNOFF_STEMS & q_stems) or "sign off" in query.lower()
    rows = conn.execute(
        "SELECT id,content,category,source,importance,created_at,status "
        "FROM facts WHERE status='active'").fetchall()
    out = []
    for r in rows:
        content = r["content"]
        # Cheap payload pre-filter before the entity scan: umem2's phone
        # kind is a bare 10-digit run, its email kind an @-pattern.
        if "@" not in content and not re.search(r"\d{10}", content):
            continue
        if not has_contact_payload(content):
            continue
        if sig_query:
            topical = (bool(SIGNOFF_STEMS & _stem_set(content))
                       or "sign off" in content.lower())
        else:
            topical = len(q_stems & _stem_set(content)) >= 2
        if topical:
            out.append({"id": r["id"], "content": content,
                        "category": r["category"], "source": r["source"],
                        "importance": r["importance"],
                        "created_at": r["created_at"], "status": r["status"],
                        "score": 0.0, "contact": True})
    return out


def rerank5(query, hits):
    """corerank.rerank + the contact-payload feature (gated)."""
    ranked = corerank.rerank(query, hits)
    if not contact_gate(query):
        for h in ranked:
            h["score5"] = h["score4"]
        return ranked
    scored = []
    for idx, h in enumerate(ranked):
        s = h["score4"]
        if has_contact_payload(h["content"]):
            s += W_CONTACT
            h["contact"] = True
        h["score5"] = round(s, 4)
        scored.append((-s, idx, h))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [h for _ns, _i, h in scored]


def recall5(conn_or_umem3, query, k=5):
    """recall4 pipeline + contact-payload leg, reranked to top-k."""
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
    for cand in corerank.core_candidates(conn, query):
        if cand["id"] not in seen:
            pool.append(cand)
            seen.add(cand["id"])
    for cand in contact_candidates(conn, query):
        if cand["id"] not in seen:
            pool.append(cand)
            seen.add(cand["id"])
    return rerank5(query, pool)[:k]


if __name__ == "__main__":
    q = " ".join(sys.argv[1:]) or "Email sign-off format"
    m = UMEM3()
    for h in recall5(m, q, k=5):
        print(f'{h["score5"]:7.3f} [{h["category"]}] {h["content"][:110]}')
