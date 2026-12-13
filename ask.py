#!/usr/bin/env python3
"""
ask.py — UMEM Wave 4: one command that answers a question from memory.

    python3 ask.py "What is the METRIC-E definition?" [--k 5]

EXTRACTIVE by design (no external LLM — business data never leaves this
box): the answer is the top facts quoted VERBATIM with citations, never a
paraphrase, never a generated sentence.

Pipeline:
  1. Route via corerank.recall4 (recall3 RRF + standing-rules leg + rerank).
  2. Relevance floor — recall4's rerank always scores pooled facts > 0
     (entity/category bonuses), so a positive score alone does not mean the
     memory answers the question. A hit counts as ANSWERING only if it
     shares a hard token (money/pct/date/code) with the question, or shares
     >= min(2, len(q_content)) of the question's content stems (non-entity,
     non-person, non-qualifier stems — 'current'/'latest' are qualifiers,
     facts express them as 'NEW'/'from now on', never literally), or shares
     >= 1 content stem AND is a standing fact (core-memory/user category or
     importance >= 8). If nothing answers (or no hits / top score4 <= 0),
     the output is exactly:  UNVERIFIED — nothing in memory answers this.
  3. Compose: answering hits rendered as
         [fact <id8>] <content> (source: <source>)
     most relevant first, deduplicated by id and by normalised content.
  4. VERIFY GATE (umem3.verify semantics): one claim per statement, text =
     the quoted fact content, cited fact = that fact, pack = all cited ids.
     Every hard token in the composed answer must be supported by the cited
     facts. An extractive quote passes by construction; a failure is a bug
     and is surfaced, not hidden: the answer is printed under a bold
     **UNVERIFIED** header.
  5. Historical questions ('used to', 'before', 'earlier', 'old'):
     superseded facts are included with a [SUPERSEDED] marker, and older
     records carrying a previous value of a code named in the question
     (same code family, different value, e.g. ORG-OLD-001 vs ORG-NEW-001) are
     included with an [OLDER RMETRIC-ERD] marker. Facts that mention both the
     old and the current code (migration records) stay unmarked — they are
     current knowledge about the change. In non-historical mode superseded
     facts are excluded entirely.

Reads only: this module issues SELECTs against the live DB; it never writes.
Stdlib only.
"""
import argparse
import re
import sys

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

from umem3 import UMEM3, hard_tokens, CODE_RX
import corerank
from corerank import recall4

UNVERIFIED_LINE = "UNVERIFIED — nothing in memory answers this."
_HIST_WORDS = re.compile(r"\b(before|earlier|old)\b")


def is_historical(question):
    ql = question.lower()
    return "used to" in ql or bool(_HIST_WORDS.search(ql))


# ---------------------------------------------------------------- relevance
def _person_stems(m):
    """Stemmed name tokens of every person in the registry (incl. the
    user). A bare first name ('Alice') is not topical content — without
    this, any fact mentioning the person 'answers' any question about
    them (entity extraction only fires on full names, so _entity_names
    misses the bare form)."""
    out = set()
    for canon, info in m.persons().items():
        for name in [canon] + list(info.get("aliases", [])):
            out |= {corerank._stem(t) for t in re.split(r"\s+", name.lower()) if t}
    return out


def _content_stems(question, person_stems=frozenset()):
    """Question stems that carry topical content: minus question words
    (corerank._q_stems already drops those), minus entity-name stems,
    minus person-name stems, minus code tokens (codes are checked via
    hard tokens)."""
    stems = corerank._q_stems(question)
    ent_stems = set()
    for name in corerank._entity_names(question):
        ent_stems |= {corerank._stem(t) for t in re.split(r"\s+", name.lower()) if t}
    code_stems = {c.lower() for c in CODE_RX.findall(question)}
    qualifiers = {corerank._stem(w) for w in
                  ("current", "currently", "latest", "recent", "recently", "present")}
    return stems - ent_stems - set(person_stems) - code_stems - qualifiers


def _shared_stems(q_stems, content):
    return q_stems & corerank._stem_set(content)


def _shares_hard_token(q_hard, content):
    ht = hard_tokens(content)
    return any(q_hard[k] & ht[k] for k in ("money", "pct", "codes", "dates"))


def _is_answering(hit, q_stems, q_hard):
    if _shares_hard_token(q_hard, hit["content"]):
        return True
    if q_stems:
        shared = len(_shared_stems(q_stems, hit["content"]))
        if shared >= min(2, len(q_stems)):
            return True
        # standing facts (the curated core) answer on a single topical stem
        if shared >= 1 and (hit.get("category") in corerank.CORE_CATEGORIES
                            or (hit.get("importance") or 0) >= corerank.CORE_MIN_IMPORTANCE):
            return True
    return False


# ---------------------------------------------------------------- historical
def _code_family(code):
    if re.fullmatch(r"I10[AC]\d+", code):
        return "rs"
    if code.startswith("EMP"):
        return "smn"
    if code.startswith("ORG-"):
        return "hul"
    return "other"


def _migration_old_codes(answering_hits, q_codes):
    """Codes that current facts name alongside a question code (migration
    records: 'migrated from ORG-OLD-001 to ORG-NEW-001') — these identify the true
    previous value, as opposed to another entity's code in the same family
    (Paul's ORG-OTHER-001 is NOT Acme's old code)."""
    fams = {_code_family(c) for c in q_codes}
    found = set()
    for h in answering_hits:
        for c in CODE_RX.findall(h["content"]):
            if c not in q_codes and _code_family(c) in fams:
                found.add(c)
    return found


def _old_facts(conn, question, q_stems, limit=5, restrict_codes=None):
    """Superseded facts and older records for historical questions.
    Returns (superseded_hits, older_record_hits) as recall-style dicts.
    When restrict_codes is non-empty, older records are limited to those
    codes (the migration-identified previous values)."""
    q_ents = corerank._entity_names(question)
    cols = "rowid,id,content,category,source,importance,created_at,status"

    superseded = []
    for r in conn.execute(f"SELECT {cols} FROM facts WHERE status='superseded' ORDER BY rowid"):
        d = dict(r)
        if _shared_stems(q_stems, d["content"]) or (q_ents & corerank._entity_names(d["content"])):
            d["score"] = 0.0
            superseded.append(d)
            if len(superseded) >= limit:
                break

    older = []
    q_codes = set(CODE_RX.findall(question))
    if q_codes:
        q_fams = {_code_family(c) for c in q_codes}
        for r in conn.execute(f"SELECT {cols} FROM facts ORDER BY rowid"):
            d = dict(r)
            codes = set(CODE_RX.findall(d["content"]))
            old_codes = {c for c in codes
                         if c not in q_codes and _code_family(c) in q_fams}
            if restrict_codes:
                old_codes &= restrict_codes
            # an older record carries ONLY an old value (a fact naming the
            # current code too is a migration record — current knowledge)
            if old_codes and not (codes & q_codes):
                if len(_shared_stems(q_stems, d["content"])) >= 2:
                    d["score"] = 0.0
                    older.append(d)
                    if len(older) >= limit:
                        break
    return superseded, older


# ---------------------------------------------------------------- verify gate
def _tokens_supported(text, fact_contents):
    """hard_tokens(text) must be a subset of the cited facts' tokens
    (same money tolerance as UMEM3.verify: lakh re-presentations within
    1% count as the same value). Returns list of invented tokens."""
    ct = hard_tokens(text)
    ft = {"money": set(), "pct": set(), "codes": set(), "dates": set()}
    for fc in fact_contents:
        t = hard_tokens(fc)
        for kk in ft:
            ft[kk] |= t[kk]
    invented = []
    for kk in ("pct", "codes", "dates"):
        invented += [str(x) for x in ct[kk] - ft[kk]]
    for v in ct["money"] - ft["money"]:
        if not any(abs(v - fv) <= max(100, fv // 100) for fv in ft["money"]):
            invented.append(str(v))
    return invented


def _verify_gate(m, statements, historical):
    """Run UMEM3.verify() per statement + a global token check over the
    composed body. Returns (ok, problems). STALE claims are accepted only
    in historical mode (the user asked for the old value and it is marked);
    their tokens are still checked explicitly because verify() short-
    circuits STALE before its token check."""
    pack_ids = {h["id"] for h in statements}
    claims = [{"text": h["content"], "fact_ids": [h["id"]]} for h in statements]
    res = m.verify(claims, pack_ids)
    problems = []
    for h, v in zip(statements, res["claims"]):
        st = v["status"]
        if st == "SUPPORTED":
            continue
        if st == "STALE" and historical:
            bad = _tokens_supported(h["content"], [h["content"]])
            if bad:
                problems.append({"fact": h["id"][:8], "invented": bad})
            continue
        problems.append({"fact": h["id"][:8], "status": st, "detail": v})
    body = "\n".join(h["content"] for h in statements)
    bad = _tokens_supported(body, [h["content"] for h in statements])
    if bad:
        problems.append({"scope": "composed-answer", "invented": bad})
    return (not problems), problems


# ---------------------------------------------------------------- compose
def _render(h, marker=None):
    tag = f" [{marker}]" if marker else ""
    return f"[fact {h['id'][:8]}]{tag} {h['content']} (source: {h['source']})"


def ask(m, question, k=5):
    """Returns the full text to print for this question."""
    historical = is_historical(question)
    q_stems = _content_stems(question, _person_stems(m))
    q_hard = hard_tokens(question)

    hits = recall4(m, question, k=k)
    hits = [h for h in hits if h.get("status") != "superseded"]
    answering = [h for h in hits if _is_answering(h, q_stems, q_hard)]

    superseded, older = ([], [])
    if historical:
        q_codes = set(CODE_RX.findall(question))
        restrict = _migration_old_codes(answering, q_codes) if q_codes else set()
        superseded, older = _old_facts(m.c, question, q_stems, limit=k,
                                        restrict_codes=restrict or None)

    top_score = hits[0].get("score4", 0.0) if hits else 0.0
    if not answering and not superseded and not older:
        return UNVERIFIED_LINE
    if not historical and (not hits or top_score <= 0):
        return UNVERIFIED_LINE

    # order: what was asked for first — old values lead a historical answer
    ordered = ([(h, "SUPERSEDED") for h in superseded]
               + [(h, "OLDER RMETRIC-ERD") for h in older]
               + [(h, None) for h in answering])
    deduped, seen_ids, seen_txt = [], set(), set()
    for h, marker in ordered:
        key = re.sub(r"\s+", " ", h["content"].strip().lower())
        if h["id"] in seen_ids or key in seen_txt:
            continue
        seen_ids.add(h["id"])
        seen_txt.add(key)
        deduped.append((h, marker))
    # --k bounds each section: current facts, and (historical only) old ones
    if historical:
        n_old = sum(1 for _, mk in deduped if mk is not None)
        statements = deduped[:n_old] + deduped[n_old:n_old + k]
    else:
        statements = deduped[:k]

    ok, problems = _verify_gate(m, [h for h, _ in statements], historical)
    lines = [_render(h, marker) for h, marker in statements]
    if not ok:
        return "**UNVERIFIED — verification gate failed: " + \
            "; ".join(str(p) for p in problems) + "**\n" + "\n".join(lines)
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Answer a question from UMEM, extractively, with citations.")
    ap.add_argument("question", nargs="+", help="the question to answer from memory")
    ap.add_argument("--k", type=int, default=5, help="max facts to cite (default 5)")
    ap.add_argument("--db", default=None, help="UMEM db path (default: the live store)")
    args = ap.parse_args(argv)
    m = UMEM3(args.db) if args.db else UMEM3()
    print(ask(m, " ".join(args.question), k=args.k))
    return 0


if __name__ == "__main__":
    sys.exit(main())
