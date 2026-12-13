#!/usr/bin/env python3
"""UMEM Apex v4 — router: intent-routed recall.

Different question types need different recall mixes. corerank.recall4 is
type-blind: it always applies the same standing-rules leg + feature weights.
router adds a deterministic intent layer on top:

  classify(question) -> one of {rule, person, temporal, aggregate, general}
  recall_routed(engine, question, k)
      = recall4(engine, question, k=40) + a small type-specific score
        adjustment, re-sorted, top-k. Each returned hit gains "route_type"
        and "route_boost" fields so the adjustment is auditable.

CLASSIFICATION SIGNALS (all case-insensitive phrase matches on the question;
checked in this priority order — first match wins):

  1. temporal (word markers): before, previous, previously, predecessor,
     earlier, "prior to", "used to", "was the", "were the", "last moc",
     "last month", yesterday, "history of". A question explicitly about a
     superseded/earlier state is temporal regardless of who/what it names
     (e.g. "EMP00012 predecessor..." is about the predecessor, not Mia).
  2. rule: rule, definition, define, threshold, "target per", "per outlet",
     "per asset", "per unit", policy, format, norm, criteria, "count for",
     "counts for", qualify, eligible. Standing definitions/conventions.
  3. aggregate: "how many", "how much", total, sum, "number of", "count of",
     calculation, calculate, percentage, cost, "break-even", average.
     The question demands a figure. (Checked after rule: "Manday rule ...
     percentage threshold" is a rule question that happens to name a
     percentage; "secondary target total and sum" has no rule phrase and
     lands here.)
  4. person: a canonical name, alias or first name from the umem3 persons
     registry (memory/people/INDEX.md, parsed the same way UMEM3.persons
     parses it) appears in the question, or umem2.entities() extracts a
     person entity from it.
  5. temporal (date fallback): the question pins an explicit day-month
     date ("02 Dec", "19 Nov 2026") and nothing above matched — it is
     anchored to a point in time.
  6. general: fallback. No adjustment.

TYPE ADJUSTMENTS (added to corerank's score4; deliberately SMALL — recall4
top hits score ~5-15, so these nudge ordering inside the pool, they do not
manufacture hits; the candidate pool itself is unchanged):

  B_CAT    = 1.0   rule:    category in (core-memory, user)
                   person:  category in (people, people-detail)
  B_IMP    = 0.3   rule:    importance >= 8 (on top of B_CAT eligibility —
                            either condition earns it, not both)
  B_NAME   = 1.0   person:  a resolved person name/alias appears in the
                            fact's content
  B_PERIOD = 0.8   temporal: the fact carries a date inside the period
                            parsed from the question (see below); if no
                            period can be parsed, NO boost at all
  B_FIG    = 0.8   aggregate: the fact contains a money token or a bare
                            number AND shares >= 1 entity (umem2.entities
                            name, any kind) with the question — i.e. a
                            figure about the asked subject, not any figure
  general: no adjustment.

PERIOD PARSING (conservative; used only for the temporal boost):
  - "before <period>" makes the period open-ended: (None, period_start - 1d)
  - "DD Mon [YYYY]" -> that single day
  - "Mon [YYYY]"    -> that calendar month
  - "CYCLE N"         -> the CYCLE window, anchored on the known CYCLE 12 window
                       (21 Nov 2026 - 31 Dec 2026, the extended cycle) and
                       stepped back in 21st->20th monthly windows for
                       N < 12. Documented approximation, not a lookup of
                       any specific question's answer.
  - A missing year resolves to the most recent such month/day that is not
    in the future relative to today.
  Fact dates are read from the fact's content (ISO dates and "DD Mon
  [YYYY]" forms) plus its created_at date. A fact earns B_PERIOD if ANY
  of its dates falls inside the period (open ends allowed).

Stdlib only. Read-only against the DB (recall paths are SELECT-only).
"""
import re
import sys
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem2 import entities as _entities, toks as _toks
from corerank import recall4

# ---------------------------------------------------------------- constants
B_CAT = 1.0
B_IMP = 0.3
B_NAME = 1.0
B_PERIOD = 0.8
B_FIG = 0.8

TEMPORAL_WORDS = ("before", "previous", "previously", "predecessor",
                  "earlier", "prior to", "used to", "was the", "were the",
                  "last moc", "last month", "yesterday", "history of")
RULE_PHRASES = ("rule", "definition", "define", "threshold", "target per",
                "per outlet", "per asset", "per unit", "policy", "format",
                "norm", "criteria", "count for", "counts for", "qualify",
                "eligible")
AGGREGATE_PHRASES = ("how many", "how much", "total", "sum", "number of",
                     "count of", "calculation", "calculate", "percentage",
                     "cost", "break-even", "breakeven", "average")

RULE_CATEGORIES = ("core-memory", "user")
PERSON_CATEGORIES = ("people", "people-detail")

MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
          "jul": 7, "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11,
          "dec": 12}
_MON = r"(jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*"
DMY_RX = re.compile(r"\b(\d{1,2})\s+" + _MON + r"(?:\s+(\d{4}))?\b", re.I)
MY_RX = re.compile(r"\b" + _MON + r"(?:\s+(\d{4}))\b", re.I)
ISO_RX = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
CYCLE_RX = re.compile(r"\bCYCLE\s?(\d{1,2})\b", re.I)
MONEY_RX = re.compile(r"(₹|\bRs\.?\s?|\bINR\s?)[\d,]+")
NUM_RX = re.compile(r"\b\d[\d,]*(\.\d+)?\b")


def _has_phrase(ql, phrases):
    return any(p in ql for p in phrases)


# ---------------------------------------------------------------- persons
_PERSONS_CACHE = None


def _load_persons():
    """Registry names + aliases + first names, parsed from
    memory/people/INDEX.md exactly as UMEM3.persons() parses it, plus
    the user himself. Read-only file read; cached."""
    global _PERSONS_CACHE
    if _PERSONS_CACHE is not None:
        return _PERSONS_CACHE
    import pathlib
    names = {}  # lowercase surface form -> canonical
    idx = pathlib.Path.home() / "memory/people/INDEX.md"
    if idx.exists():
        for line in idx.read_text(errors="ignore").splitlines():
            m = re.match(r"- \*\*(.+?)\*\*", line)
            if not m:
                continue
            raw = m.group(1)
            aliases = re.findall(r'"([^"]+)"', raw)
            canon = re.sub(r'\s*\("[^"]+"\)', "", raw).strip()
            for surf in [canon] + aliases + [canon.split()[0]]:
                if len(surf) > 2:
                    names[surf.lower()] = canon
    names.setdefault("alice singh", "Alice Example")
    _PERSONS_CACHE = names
    return names


def _persons_in(text):
    """Canonical person names whose surface form appears in text."""
    ql = " " + text.lower() + " "
    found = []
    for surf, canon in _load_persons().items():
        if (" " + surf + " ") in ql or ql.strip().startswith(surf + " ") \
                or ql.strip().endswith(" " + surf):
            if canon not in found:
                found.append(canon)
    # umem2's entity extractor as a second, independent signal
    for kind, name in _entities(text):
        if kind == "person":
            canon = _load_persons().get(name.lower(), name)
            if canon not in found:
                found.append(canon)
    return found


# ---------------------------------------------------------------- classify
def classify(question, persons=None):
    """question -> {rule, person, temporal, aggregate, general}.
    `persons`: optional pre-resolved canonical names (e.g. from
    UMEM3.resolve_person); when None, the file registry is used."""
    ql = question.lower()
    if _has_phrase(ql, TEMPORAL_WORDS):
        return "temporal"
    if _has_phrase(ql, RULE_PHRASES):
        return "rule"
    if _has_phrase(ql, AGGREGATE_PHRASES):
        return "aggregate"
    if persons is None:
        persons = _persons_in(question)
    if persons:
        return "person"
    if DMY_RX.search(question) or ISO_RX.search(question):
        return "temporal"
    return "general"


# ---------------------------------------------------------------- periods
def _infer_year(month, day=1):
    """Most recent year in which (month, day) is not in the future."""
    today = date.today()
    y = today.year
    if date(y, month, day) > today:
        y -= 1
    return y


def _moc_window(n):
    """CYCLE N window anchored on CYCLE 12 = 21 Nov 2026 - 31 Dec 2026
    (the extended 41-day cycle); earlier CYCLEs step back in regular
    21st->20th windows. Documented approximation."""
    if n == 12:
        return date(2026, 11, 21), date(2026, 12, 31)
    back = 12 - n
    y, m = 2026, 11
    for _ in range(back):
        m -= 1
        if m == 0:
            m, y = 12, y - 1
    start = date(y, m, 21)
    em, ey = (m + 1, y) if m < 12 else (1, y + 1)
    return start, date(ey, em, 20)


def parse_period(question):
    """-> (start_date|None, end_date|None) or None if no period is stated.
    'before X' yields (None, X_start - 1 day)."""
    q = question
    before = bool(re.search(r"\bbefore\b", q, re.I))
    m = CYCLE_RX.search(q)
    if m:
        s, e = _moc_window(int(m.group(1)))
        return (None, s - timedelta(days=1)) if before else (s, e)
    m = DMY_RX.search(q)
    if m:
        d = int(m.group(1))
        mon = MONTHS[[k for k in MONTHS if m.group(2).lower().startswith(k)][0]]
        y = int(m.group(3)) if m.group(3) else _infer_year(mon, d)
        s = date(y, mon, d)
        return (None, s - timedelta(days=1)) if before else (s, s)
    m = MY_RX.search(q)
    if m:
        mon = MONTHS[[k for k in MONTHS if m.group(1).lower().startswith(k)][0]]
        y = int(m.group(2)) if m.group(2) else _infer_year(mon)
        s = date(y, mon, 1)
        e = date(y + (mon == 12), (mon % 12) + 1, 1) - timedelta(days=1)
        return (None, s - timedelta(days=1)) if before else (s, e)
    return None


def _fact_dates(hit):
    """All dates a fact carries: content dates + created_at date."""
    out = set()
    content = hit.get("content") or ""
    for m in ISO_RX.finditer(content):
        try:
            out.add(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in DMY_RX.finditer(content):
        mon = MONTHS[[k for k in MONTHS if m.group(2).lower().startswith(k)][0]]
        d = int(m.group(1))
        y = int(m.group(3)) if m.group(3) else _infer_year(mon, d)
        try:
            out.add(date(y, mon, d))
        except ValueError:
            pass
    ca = hit.get("created_at")
    if ca:
        try:
            out.add(datetime.fromisoformat(ca).date())
        except (ValueError, TypeError):
            pass
    return out


def _in_period(d, period):
    s, e = period
    return (s is None or d >= s) and (e is None or d <= e)


# ---------------------------------------------------------------- routing
def _adjustment(qtype, question, hit, persons, period, q_ents):
    if qtype == "rule":
        b = 0.0
        if hit.get("category") in RULE_CATEGORIES:
            b += B_CAT
        elif (hit.get("importance") or 0) >= 8:
            b += B_IMP
        return b
    if qtype == "person":
        b = 0.0
        if hit.get("category") in PERSON_CATEGORIES:
            b += B_CAT
        content_l = (hit.get("content") or "").lower()
        surfaces = set()
        for canon in persons:
            surfaces.add(canon.lower())
            surfaces.add(canon.split()[0].lower())
            for surf, c in _load_persons().items():
                if c == canon:
                    surfaces.add(surf)
        if any(s in content_l for s in surfaces if len(s) > 2):
            b += B_NAME
        return b
    if qtype == "temporal":
        if period is None:
            return 0.0
        return B_PERIOD if any(_in_period(d, period)
                                for d in _fact_dates(hit)) else 0.0
    if qtype == "aggregate":
        content = hit.get("content") or ""
        if not (MONEY_RX.search(content) or NUM_RX.search(content)):
            return 0.0
        f_ents = {name for _k, name in _entities(content)}
        return B_FIG if (q_ents & f_ents) else 0.0
    return 0.0


def recall_routed(umem3_or_conn, question, k=5):
    """recall4(k=40) + type-specific adjustment, re-sorted, top-k.
    Hits gain 'route_type' and 'route_boost' fields."""
    persons = None
    if hasattr(umem3_or_conn, "resolve_person"):
        try:
            persons = umem3_or_conn.resolve_person(question)
        except Exception:
            persons = None
    if not persons:
        persons = _persons_in(question)
    qtype = classify(question, persons=persons)
    period = parse_period(question) if qtype == "temporal" else None
    q_ents = {name for _k, name in _entities(question)}
    pool = recall4(umem3_or_conn, question, k=40)
    scored = []
    for idx, h in enumerate(pool):
        b = _adjustment(qtype, question, h, persons, period, q_ents)
        nh = dict(h)
        nh["route_type"] = qtype
        nh["route_boost"] = b
        scored.append((-(h.get("score4", 0.0) + b), idx, nh))
    scored.sort(key=lambda t: (t[0], t[1]))
    return [h for _ns, _i, h in scored[:k]]


if __name__ == "__main__":
    from umem3 import UMEM3
    q = " ".join(sys.argv[1:]) or "Bob Example current email"
    m = UMEM3()
    print("type:", classify(q))
    for h in recall_routed(m, q, k=5):
        print(f'{h["score4"] + h["route_boost"]:7.3f} (+{h["route_boost"]:.1f} '
              f'{h["route_type"]}) [{h["category"]}] {h["content"][:100]}')
