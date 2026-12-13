#!/usr/bin/env python3
"""UMEM Apex v4 — deterministic reflection proposal generator.

Sits on top of dream.py's propose-only substrate: this module NEVER writes
facts. It clusters existing facts, drafts candidate reflection statements
from fixed templates (no LLM — business-data restriction forbids external
routes, and deterministic templates cannot invent phrasing), then runs every
candidate through a deterministic fidelity gate. Survivors are filed as
ADD_REFLECTION proposals via dream.create_proposal(); a human (or a
pre-approved rule) is the only path from proposal to fact, through the
normal remember() path — so a dream/reflect run never changes the fact
Merkle root.

Fidelity gate (the load-bearing part — a candidate is auto-REJECTED if):
  * any money/pct/date/code token in it (normalised via umem3.hard_tokens)
    does not appear in at least one cited source fact  -> TOKEN_NOT_IN_SOURCES
  * any bare number in it does not appear in a cited source -> NUMBER_NOT_IN_SOURCES
  * it cites < 2 source facts                            -> TOO_FEW_SOURCES
  * < 50% of cited sources are raw (non-reflection)      -> REFLECTION_MAJORITY
  * its depth (1 + max source depth) would exceed 2      -> DEPTH_EXCEEDED

Generation is conservative by construction: a "(since <date>)" clause is
only emitted when that exact date token already appears in the cited
fact's own content, so templates never mint tokens the gate would have
to reject — but the gate re-verifies everything independently regardless.

Stdlib only. Fact rows are plain dicts with keys:
  id, content, category, source, created_at [, status, superseded_by, depth]
"""
import re
import sys
from collections import Counter, defaultdict

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem2 import entities as _entities, toks as _toks
from umem3 import hard_tokens, MONEY_RX, PCT_RX, CODE_RX, DATE_RX
import dream as _dream

MAX_CANDIDATES_PER_CLUSTER = 6
REFLECTION_CATEGORY = "reflection"

# Deterministic source-tier by category (authority of the evidence).
SOURCE_TIER = {
    "core-memory": 1.0, "user": 1.0,
    "people-detail": 0.9, "people": 0.9,
    "goal": 0.85, "groups": 0.8,
    "episodic-daily": 0.6, "consolidation": 0.5,
    "reflection": 0.4,
}
DEFAULT_TIER = 0.5

_ENTITY_PRIORITY = ["person", "rs_code", "smn", "moc", "email", "org_concept"]
_CHANNEL_LABEL = {"money": "value", "pct": "percentage", "codes": "code"}


# --------------------------------------------------------------------------
# Clustering
# --------------------------------------------------------------------------

def primary_entity(content):
    """First entity by kind priority from umem2.entities(); None if none."""
    ents = _entities(content or "")
    if not ents:
        return None
    for kind in _ENTITY_PRIORITY:
        for k, name in ents:
            if k == kind:
                return name
    return ents[0][1]


def cluster_facts(rows):
    """Group fact dicts by (primary entity, category).

    Returns {(entity_or_None, category): [rows sorted by created_at]}.
    """
    clusters = defaultdict(list)
    for r in rows:
        ent = primary_entity(r.get("content", ""))
        clusters[(ent, r.get("category", ""))].append(r)
    for key in clusters:
        clusters[key].sort(key=lambda r: r.get("created_at") or "")
    return dict(clusters)


# --------------------------------------------------------------------------
# Surface-form token extraction (verbatim surface + normalised value)
# --------------------------------------------------------------------------

def _surface_tokens(text):
    """{channel: {normalised_value: surface}} using umem3's own regexes."""
    ht = hard_tokens(text)
    out = {"money": {}, "pct": {}, "codes": {}, "dates": {}}
    # money: rebuild surface->normalised by re-running the regexes
    from umem3 import norm_money
    from decimal import Decimal
    for m in MONEY_RX.finditer(text):
        v = norm_money(m.group(0))
        if v:
            out["money"].setdefault(v, m.group(0).rstrip(","))
    for m in PCT_RX.finditer(text):
        out["pct"].setdefault(Decimal(m.group(1)), m.group(0))
    for m in CODE_RX.finditer(text):
        out["codes"].setdefault(m.group(0), m.group(0))
    for m in DATE_RX.finditer(text):
        out["dates"].setdefault(m.group(0).lower(), m.group(0))
    return out


def _strip_citation_furniture(text):
    """Remove the citation apparatus from a candidate before token checks:
    '(since <date>, source <file>#L<n>)' keeps its date (a real claim token)
    but loses the source file/line; '(source ...)' is dropped entirely.
    File names and #L line numbers are metadata, not statement content —
    without this, every candidate would fail on its own citation's line
    number, which appears in no source fact."""
    text = re.sub(r"\(since ([^,\)]+), source [^)]*\)", r"(since \1)", text or "")
    text = re.sub(r"\(source [^)]*\)", "", text)
    return re.sub(r"#L\d+", "", text)


def _bare_numbers(text):
    """Standalone numbers (counts, years, quantities) normalised by
    stripping commas — the channel hard_tokens does not cover."""
    return {m.group(0).replace(",", "")
            for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", text or "")}


def _is_reflection(fact):
    return (fact.get("category") == REFLECTION_CATEGORY
            or str(fact.get("source", "")).startswith("dream"))


def _fact_depth(fact):
    try:
        return int(fact.get("depth") or 0)
    except (TypeError, ValueError):
        return 0


# --------------------------------------------------------------------------
# Candidate generation (templates only — no LLM, no invented tokens)
# --------------------------------------------------------------------------

def _date_clause(fact):
    """'(since <date>, source <src>)' — the date is included ONLY if that
    exact ISO date token appears in the fact's own content; otherwise the
    clause degrades to source-only so the gate is never asked to pass a
    token the source does not contain."""
    src = fact.get("source", "")
    iso = (fact.get("created_at") or "")[:10]
    if iso and iso in hard_tokens(fact.get("content", ""))["dates"]:
        return f" (since {iso}, source {src})"
    return f" (source {src})"


def _candidates_for_cluster(entity, category, facts):
    label = entity if entity else category
    cands = []

    # Per-channel value -> facts containing it (normalised via hard_tokens)
    by_channel = {}
    for ch in ("money", "pct", "codes"):
        val_facts = defaultdict(list)
        surfaces = {}
        for f in facts:
            st = _surface_tokens(f.get("content", ""))
            for v in hard_tokens(f.get("content", ""))[ch]:
                val_facts[v].append(f)
                surfaces.setdefault(v, st[ch].get(v, str(v)))
        by_channel[ch] = (val_facts, surfaces)

    for ch in ("money", "pct", "codes"):
        val_facts, surfaces = by_channel[ch]
        if not val_facts:
            continue
        # latest-value: a value that repeats, stated from its newest fact
        for v in sorted(val_facts, key=lambda x: str(x)):
            fs = val_facts[v]
            if len(fs) >= 2:
                newest = fs[-1]
                text = (f"Current {_CHANNEL_LABEL[ch]} for {label} is "
                        f"{surfaces[v]}{_date_clause(newest)}.")
                cands.append({"text": text, "template": "latest",
                              "sources": list(fs)})
        # change: two distinct values, one newer (or superseding) than other
        if len(val_facts) >= 2:
            ordered = sorted(
                val_facts.items(),
                key=lambda kv: max(f.get("created_at") or "" for f in kv[1]))
            (v_old, fs_old), (v_new, fs_new) = ordered[0], ordered[-1]
            old_newest, new_newest = fs_old[-1], fs_new[-1]
            if (new_newest.get("created_at") or "") > (old_newest.get("created_at") or ""):
                text = (f"{_CHANNEL_LABEL[ch].capitalize()} for {label} changed "
                        f"from {surfaces[v_old]} to {surfaces[v_new]}"
                        f"{_date_clause(new_newest)}.")
                srcs = list({f["id"]: f for f in fs_old + fs_new}.values())
                cands.append({"text": text, "template": "change", "sources": srcs})

    # pattern: frequency + topic tokens over the whole cluster
    if len(facts) >= 3:
        counter = Counter()
        for f in facts:
            counter.update(set(_toks(f.get("content", ""))))
        ent_words = {w.lower() for w in re.findall(r"[A-Za-z]+", label or "")}
        top = [t for t, _ in counter.most_common(12)
               if t not in ent_words and not t.isdigit()][:4]
        content_dates = set()
        for f in facts:
            content_dates |= hard_tokens(f.get("content", ""))["dates"]
        span = ""
        if len(content_dates) >= 2:
            ds = sorted(content_dates)
            span = f" spanning {ds[0]} to {ds[-1]}"
        text = (f"{label} appears in {len(facts)} facts{span}; "
                f"most frequent topics: {', '.join(top) if top else 'n/a'}.")
        cands.append({"text": text, "template": "pattern", "sources": list(facts)})

    # deterministic order, deduped by text, capped
    seen, out = set(), []
    for c in sorted(cands, key=lambda c: (c["template"], c["text"])):
        if c["text"] not in seen:
            seen.add(c["text"])
            out.append(c)
    return out[:MAX_CANDIDATES_PER_CLUSTER]


# --------------------------------------------------------------------------
# Fidelity gate
# --------------------------------------------------------------------------

def fidelity_gate(text, sources):
    """Returns (ok, reasons[list], depth). Pure — no DB access."""
    reasons = []
    if len(sources) < 2:
        reasons.append("TOO_FEW_SOURCES")
    if sources:
        raw = sum(1 for f in sources if not _is_reflection(f))
        if raw / len(sources) < 0.5:
            reasons.append("REFLECTION_MAJORITY")
    depth = 1 + max((_fact_depth(f) for f in sources), default=0)
    if depth > 2:
        reasons.append("DEPTH_EXCEEDED")
    if sources:
        checked = _strip_citation_furniture(text)
        cand = hard_tokens(checked)
        union = {"money": set(), "pct": set(), "codes": set(), "dates": set()}
        src_numbers = set()
        for f in sources:
            ht = hard_tokens(f.get("content", ""))
            for ch in union:
                union[ch] |= ht[ch]
            src_numbers |= _bare_numbers(f.get("content", ""))
        for ch in union:
            missing = cand[ch] - union[ch]
            if missing:
                reasons.append(
                    f"TOKEN_NOT_IN_SOURCES:{ch}:{sorted(str(x) for x in missing)}")
        missing_nums = _bare_numbers(checked) - src_numbers
        if missing_nums:
            reasons.append(
                f"NUMBER_NOT_IN_SOURCES:{sorted(missing_nums)}")
    return (not reasons), reasons, depth


def _confidence(sources, contested_ids=None):
    """Computed, never self-declared:
    0.5*source_tier + 0.3*min(support/5, 1) - penalties."""
    tier = sum(SOURCE_TIER.get(f.get("category", ""), DEFAULT_TIER)
               for f in sources) / max(1, len(sources))
    conf = 0.5 * tier + 0.3 * min(len(sources) / 5.0, 1.0)
    if contested_ids and any(f["id"] in contested_ids for f in sources):
        conf -= 0.4
    if any(_is_reflection(f) for f in sources):
        conf -= 0.2
    return round(max(0.0, min(1.0, conf)), 3)


# --------------------------------------------------------------------------
# Generator: cluster -> candidates -> gate -> proposals (dream.py)
# --------------------------------------------------------------------------

def generate(conn, rows, dream_run=None, contested_ids=None, min_cluster=3):
    """Run the full pipeline over fact-row dicts. Survivors are filed as
    ADD_REFLECTION proposals on `conn` (which must carry dream.DDL()'s
    proposals table). Facts are never written. Returns a report dict."""
    clusters = cluster_facts(rows)
    report = {"clusters": 0, "candidates": 0, "survivors": 0,
              "rejects": [], "proposals": [], "samples": []}
    for (entity, category), facts in sorted(
            clusters.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])):
        if len(facts) < min_cluster:
            continue
        report["clusters"] += 1
        for cand in _candidates_for_cluster(entity, category, facts):
            report["candidates"] += 1
            sources = cand["sources"]
            ok, reasons, depth = fidelity_gate(cand["text"], sources)
            if not ok:
                report["rejects"].append(
                    {"text": cand["text"], "template": cand["template"],
                     "reasons": reasons})
                continue
            conf = _confidence(sources, contested_ids)
            pid = _dream.create_proposal(
                conn, "ADD_REFLECTION",
                {"content": cand["text"], "template": cand["template"],
                 "cluster": [entity, category]},
                derived_from=[f["id"] for f in sources],
                dream_run=dream_run, confidence=conf, depth=depth,
                gate_result="PASS")
            report["survivors"] += 1
            report["proposals"].append(pid)
            report["samples"].append(
                {"text": cand["text"], "confidence": conf, "depth": depth,
                 "sources": [f["id"] for f in sources]})
    return report


if __name__ == "__main__":
    print("reflect.py — import and call generate(conn, rows). "
          "See tests in /tmp for the clone harness.")
