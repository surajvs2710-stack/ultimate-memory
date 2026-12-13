#!/usr/bin/env python3
"""UMEM Apex v3 — slot-based contradiction engine (Wave-1 Agent 5 spec).

Replaces v2's fuzzy sim>0.18 flagger (expected precision ~5-15%) with exact
slot matching:

    slot = (subject, attribute, scope)
    contradiction = same slot_key + different NORMALISED value + both facts active

Slot catalogue (domain-fixed, from MEMORY.md):
  - rs_code            of Acme Enterprises            (scope: current | legacy)
  - smn_code           per person  /  person per EMP code (handover detection)
  - email, phone       per person
  - moc_secondary_target per salesman + RS total         (scope: CYCLE n)
  - definition_threshold METRIC-E / METRIC-R / METRIC-W / BP            (scope: per_outlet|per_asset|per_bill)
  - moc_window, moc_length_days per CYCLE

Normalisation: money -> paise int (Decimal, Indian grouping commas stripped,
lakh/crore expanded), codes upper-cased, dates -> ISO, phones -> last 10 digits,
emails lower-cased. Superseded facts never participate (status='active' only).

Stdlib only. Read-only: scan() opens the DB with mode=ro, safe against the
live WAL DB even while an ingest is writing.

Usage:
    python3 slots.py [db_path] [--json] [--slots]
    from slots import scan, extract_slots
"""
import re, sqlite3, sys
from decimal import Decimal, ROUND_HALF_UP

DEFAULT_DB = "data/umem.db"

# ---------------------------------------------------------------- people ----
# Canonical name -> aliases (Wave-1 Agent 7: scoped, collision-aware).
# Bare "Alice" is deliberately NOT an alias: it is ambiguous (Singh vs Bob).
PEOPLE = {
    "Alice Example":        [],
    "Carol Example":       ["Carol", "Carol"],
    "Dave Example":         ["Dave"],
    "Erin Example":      ["Erin"],
    "Frank Example":      ["Frank"],
    "Grace Example": ["Grace", "Grace"],
    "Heidi Example":      ["Heidi"],
    "Ivan Example":    ["Ivan", "Ivan"],
    "Judy Example": ["Judy", "Judy", "Judy"],
    "Karl Example":    ["Karl"],
    "Liam Example":        ["Liam", "Liam"],
    "Mia Example": ["Mia Example", "Mia"],
    "Bob Example":       ["Bob"],
    "Nina Example":   ["Nina"],
    "Omar Example":     ["Omar"],
}
_PERSON_RX = []
for _canon, _aliases in PEOPLE.items():
    for _name in [_canon] + _aliases:
        _PERSON_RX.append((len(_name), re.compile(r"\b" + re.escape(_name) + r"\b", re.I), _canon))
_PERSON_RX.sort(key=lambda t: -t[0])  # longest surface first

def find_people(text):
    """Return [(start, end, canonical)] non-overlapping, longest-match first."""
    hits = []
    for _, rx, canon in _PERSON_RX:
        for m in rx.finditer(text):
            if any(m.start() < e and m.end() > s for s, e, _ in hits):
                continue
            hits.append((m.start(), m.end(), canon))
    return sorted(hits)

def person_key(canon):
    return "person:" + canon.lower().replace(" ", "_")

# ---------------------------------------------------------------- money -----
_MONEY_RX = re.compile(
    r"₹\s?[\d,]+(?:\.\d+)?"
    r"|(?:Rs\.?|INR)\s?[\d,]+(?:\.\d+)?"
    r"|\d[\d,]*(?:\.\d+)?\s*(?:lakh|crore|cr)\b"
    r"|\b\d{1,3}(?:,\d{2})+,\d{3}(?:\.\d+)?\b"      # bare Indian-grouped: 4,20,000 / 70,00,000
    r"|\b\d{4,}(?:\.\d+)?\b",                        # bare plain: 7000000 (only used in gated contexts)
    re.I)

def norm_money(surface):
    """-> paise int, or None."""
    s = surface.strip()
    m = re.search(r"([\d.]+)\s*(lakh|crore|cr)\b", s, re.I)
    if m:
        mult = Decimal("10000000") if m.group(2).lower() in ("crore", "cr") else Decimal("100000")
        return int((Decimal(m.group(1)) * mult * 100).to_integral_value(ROUND_HALF_UP))
    s = re.sub(r"(?i)rs\.?|inr|₹", "", s).replace(",", "").strip()
    try:
        return int((Decimal(s) * 100).to_integral_value(ROUND_HALF_UP))
    except Exception:
        return None

def money_mentions(text, bare_ok=False):
    """[(start, end, paise)] — bare (symbol-less) numbers only when bare_ok.
    Bare 4-digit years (1900-2099) are never money."""
    out = []
    for m in _MONEY_RX.finditer(text):
        surf = m.group(0)
        if not bare_ok and not re.search(r"₹|Rs|INR|lakh|crore", surf, re.I) and "," not in surf:
            continue
        if re.fullmatch(r"(?:19|20)\d\d", surf.strip()):
            continue
        v = norm_money(surf)
        if v:
            out.append((m.start(), m.end(), v))
    return out

# ---------------------------------------------------------------- dates -----
_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}

def _iso(y, mon, d):
    try:
        y, mon, d = int(y), int(mon), int(d)
        if not (1 <= mon <= 12 and 1 <= d <= 31):
            return None
        return "%04d-%02d-%02d" % (y, mon, d)
    except Exception:
        return None

def norm_date(surface):
    """-> ISO date string or None. Handles ISO, DD-Mon-YYYY, DD Mon YYYY, DD/MM/YYYY."""
    s = surface.strip()
    m = re.match(r"(20\d\d)-(\d\d)-(\d\d)$", s)
    if m:
        return _iso(m.group(1), m.group(2), m.group(3))
    m = re.match(r"(\d{1,2})[- ]([A-Za-z]{3,9})[- ](\d{2,4})$", s)
    if m:
        mon = _MONTHS.get(m.group(2).lower()[:3])
        y = int(m.group(3)); y = y + 2000 if y < 100 else y
        return _iso(y, mon, m.group(1)) if mon else None
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})$", s)
    if m:
        return _iso(m.group(3), m.group(2), m.group(1))
    return None

_DATE_RX = re.compile(
    r"\b20\d\d-\d\d-\d\d\b"
    r"|\b\d{1,2}[- ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[- ]\d{2,4}\b"
    r"|\b\d{1,2}/\d{1,2}/\d{4}\b", re.I)
_RANGE_RX = re.compile(
    r"(\d{1,2})\s+([A-Za-z]{3,9})\.?\s*(?:→|->|–|—|-|\bto\b)\s*(\d{1,2})\s+([A-Za-z]{3,9})\.?\s*,?\s*(20\d\d)")

# ---------------------------------------------------------------- codes -----
_RSC_RX = re.compile(r"\bI10[AC]\d{3,4}\b")
_EMP_RX = re.compile(r"\bEMP\d{4,5}\b", re.I)
_EMAIL_RX = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
_PHONE_RX = re.compile(r"(?<!\d)(?:\+91[\s-]?)?([6-9]\d{4})[\s-]?(\d{5})(?!\d)")
_CYCLE_RX = re.compile(r"\bCYCLE\s?(\d{1,2})\b", re.I)
_CLAUSE_SPLIT = re.compile(r"[·;•\n]|(?<=[.!?])\s+")

def _clauses(text):
    parts, pos = [], 0
    for m in _CLAUSE_SPLIT.finditer(text):
        parts.append((pos, text[pos:m.start()]))
        pos = m.end()
    parts.append((pos, text[pos:]))
    return [(s, t) for s, t in parts if t.strip()]

def _moc_scope(text, pos=None):
    ms = list(_CYCLE_RX.finditer(text))
    if not ms:
        return "moc:unspecified"
    if pos is None:
        return "moc:" + ms[0].group(1)
    best = min(ms, key=lambda m: abs(m.start() - pos))
    return "moc:" + best.group(1)

def _slot(out, fact_id, subject, attribute, scope, value):
    if value is None or value == "":
        return
    out.append({
        "slot_key": "%s|%s|%s" % (subject, attribute, scope),
        "subject": subject, "attribute": attribute, "scope": scope,
        "value": str(value), "fact_id": fact_id,
    })

# ------------------------------------------------------------- extractors ---
_ACME_CODES = {"ORG-OLD-001", "ORG-NEW-001"}  # the two codes Acme Enterprises has held (MEMORY.md)

def _ex_rs_code(fid, text, out):
    acme_fact = "acme" in text.lower()
    for m in _RSC_RX.finditer(text):
        code = m.group(0).upper()
        # Territory facts mention Paul (ORG-OTHER-001) / Quinn (ORG-OTHER-002) codes that are
        # NOT Acme's — only bind codes in a Acme fact or Acme's own codes.
        if not acme_fact and code not in _ACME_CODES:
            continue
        before = text[max(0, m.start() - 90):m.start()].lower()
        scope = "legacy" if re.search(
            r"migrated from|earlier|previous|prior|old code|was\s+(?:rs\s+)?i10|from i10", before) else "current"
        _slot(out, fid, "org:acme_enterprises", "rs_code", scope, code)

def _ex_smn(fid, text, out):
    # EMP codes are only unique WITHIN one RS — scope by the RS code(s) named
    # in the same fact, so the ORG-OLD-001-era numbering (EMP00026+) never collides
    # with the ORG-NEW-001 map (EMP00001-12).
    rs_here = {m.group(0).upper() for m in _RSC_RX.finditer(text)}
    scope = "rs:" + next(iter(rs_here)) if len(rs_here) == 1 else "rs:unspecified"
    for cstart, clause in _clauses(text):
        smns = [(m.start(), m.group(0).upper().replace(" ", "")) for m in _EMP_RX.finditer(clause)]
        ppl = find_people(clause)
        if not smns or not ppl:
            continue
        for spos, code in smns:
            _, _, canon = min(ppl, key=lambda p: abs(p[0] - spos))
            _slot(out, fid, person_key(canon), "smn_code", scope, code)
            _slot(out, fid, "smn:" + code, "person", scope, canon)

def _ex_email_phone(fid, text, out):
    for cstart, clause in _clauses(text):
        ppl = find_people(clause)
        if not ppl:
            continue
        # pair each email to its NEAREST person mention in the clause
        for m in _EMAIL_RX.finditer(clause):
            _, _, canon = min(ppl, key=lambda p: abs(p[0] - m.start()))
            _slot(out, fid, person_key(canon), "email", "current", m.group(0).lower())
        if re.search(r"\bphone\b|\bmobile\b|\bwhatsapp\b", clause, re.I):
            for m in _PHONE_RX.finditer(clause):
                _, _, canon = min(ppl, key=lambda p: abs(p[0] - m.start()))
                _slot(out, fid, person_key(canon), "phone", "current", m.group(1) + m.group(2))
    # possessive form anywhere: "Bob's new email: a@b.com" (clause may lack full name)
    for m in re.finditer(r"([A-Za-z][A-Za-z .]{2,40}?)'s\s+(?:new\s+)?email\b[^@]{0,30}?([\w.+-]+@[\w-]+\.[\w.]+)", text, re.I):
        ppl = find_people(m.group(1))
        if ppl:
            _slot(out, fid, person_key(ppl[0][2]), "email", "current", m.group(2).lower())

def _ex_moc_target(fid, text, out):
    if not re.search(r"target", text, re.I):
        return
    scope = _moc_scope(text)
    for cstart, clause in _clauses(text):
        monies = money_mentions(clause, bare_ok=True)
        if not monies:
            continue
        ppl = find_people(clause)
        tm = re.search(r"target|tgt", clause, re.I)
        has_target_word = bool(tm)
        # genuine per-salesman target lists are Indian-comma numbers ("Carol 4,20,000");
        # otherwise the clause itself must say "target" — a bare achievement figure
        # in a short clause is NOT a target.
        comma_money = any("," in clause[s:e] for s, e, _ in monies)
        # when several money figures share a clause, the target is the one
        # NEAREST the "target" keyword (or the person mention)
        anchor = tm.start() if tm else (ppl[0][0] if ppl else 0)
        nearest = min(monies, key=lambda mm: abs(mm[0] - anchor))[2]
        if ppl and (has_target_word or comma_money):
            _slot(out, fid, person_key(ppl[0][2]), "moc_secondary_target", scope, nearest)
        if has_target_word and re.search(r"\btotal\b|\bsecondary target\b|\brs target\b", clause, re.I) and not ppl:
            _slot(out, fid, "org:acme_enterprises", "moc_secondary_target_total", scope, nearest)

_CONCEPT_RX = [
    ("concept:roc", re.compile(r"\broc\b", re.I)),
    ("concept:eco", re.compile(r"\beco\b", re.I)),
    ("concept:woa", re.compile(r"\bwoa\b", re.I)),
    ("concept:bp",  re.compile(r"bill productivity|\bbp\b", re.I)),
]

def _ex_thresholds(fid, text, out):
    seen = set()
    for start, end, paise in money_mentions(text):
        # definition thresholds in this domain are whole rupees of at least
        # Rs 100 — kills decimal fragments (Rs 37.15) and stray small numbers.
        if paise < 10000 or paise % 100 != 0:
            continue
        # bind to the NEAREST concept keyword preceding the money (mega-facts
        # state METRIC-E/METRIC-W/METRIC-R definitions side by side; a wide window mis-binds)
        best = None
        for subj, rx in _CONCEPT_RX:
            for m in rx.finditer(text, max(0, start - 45), start):
                if best is None or m.start() > best[1]:
                    best = (subj, m.start())
        if best is None:
            continue
        subj = best[0]
        win = text[max(0, start - 45):end + 30].lower()
        ok = (
            (subj == "concept:roc" and "eco" in win) or
            (subj == "concept:eco" and ("per outlet" in win or "above" in win or "threshold" in win)) or
            (subj == "concept:woa" and ("per asset" in win or "target" in win)) or
            (subj == "concept:bp" and re.search(r"bill\s+(?:above|over)|above\s*₹|≥\s*₹", win)))
        scope = {"concept:roc": "per_outlet", "concept:eco": "per_outlet",
                 "concept:woa": "per_asset", "concept:bp": "per_bill"}[subj]
        if ok and subj not in seen:
            seen.add(subj)
            _slot(out, fid, subj, "definition_threshold", scope, paise)

def _ex_moc_window(fid, text, out):
    mocs = list(_CYCLE_RX.finditer(text))
    if not mocs:
        return
    scope = "moc:" + mocs[0].group(1)
    subject = "moc:" + mocs[0].group(1)
    for m in _RANGE_RX.finditer(text):
        mon1, mon2 = _MONTHS.get(m.group(2).lower()[:3]), _MONTHS.get(m.group(4).lower()[:3])
        if mon1 and mon2:
            d1 = _iso(m.group(5), mon1, m.group(1))
            d2 = _iso(m.group(5), mon2, m.group(3))
            if d1 and d2:
                from datetime import date as _date
                if (_date.fromisoformat(d2) - _date.fromisoformat(d1)).days >= 28:
                    _slot(out, fid, subject, "moc_window", scope, "%s/%s" % (d1, d2))
                    return
    # fallback: first two date mentions IN TEXT ORDER count as a window only
    # when a range connector (arrow / dash / "to") sits between them — a fact
    # merely mentioning two dates is not stating a CYCLE window.
    dm = [(m.start(), m.end(), norm_date(m.group(0))) for m in _DATE_RX.finditer(text)]
    dm = [d for d in dm if d[2]]
    if len(dm) >= 2:
        between = text[dm[0][1]:dm[1][0]]
        if re.search(r"→|->|–|—|\bto\b|\btill\b|\buntil\b", between):
            lo, hi = sorted((dm[0][2], dm[1][2]))
            # a CYCLE window is a full business month (>= 28 days, non-degenerate);
            # shorter ranges are report periods ("data through X"), not windows
            from datetime import date as _date
            span = (_date.fromisoformat(hi) - _date.fromisoformat(lo)).days
            if span >= 28:
                _slot(out, fid, subject, "moc_window", scope, "%s/%s" % (lo, hi))
    m = re.search(r"\b(\d{2,3})\s*-?\s*days?\b", text)
    if m and re.search(r"extended|length|cycle|full", text, re.I):
        _slot(out, fid, subject, "moc_length_days", scope, int(m.group(1)))

_EXTRACTORS = (_ex_rs_code, _ex_smn, _ex_email_phone, _ex_moc_target, _ex_thresholds, _ex_moc_window)

def extract_slots(fact_id, content):
    """All slot assertions in one fact: [{slot_key, subject, attribute, scope, value, fact_id}]."""
    out = []
    for ex in _EXTRACTORS:
        try:
            ex(fact_id, content or "", out)
        except Exception:
            continue  # one extractor failing must never kill the scan
    # dedupe identical (slot_key, value, fact) repeats
    seen, uniq = set(), []
    for s in out:
        k = (s["slot_key"], s["value"], s["fact_id"])
        if k not in seen:
            seen.add(k); uniq.append(s)
    return uniq

# ------------------------------------------------------------------ scan ----
def scan(db_path=DEFAULT_DB):
    """-> [{slot_key, fact_ids, values:{value:[fact_id,...]}}] for slots whose
    ACTIVE facts disagree on the normalised value. Read-only."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT id, content FROM facts WHERE status='active'").fetchall()
    finally:
        con.close()
    slots = {}
    for r in rows:
        for s in extract_slots(r["id"], r["content"]):
            slots.setdefault(s["slot_key"], {}).setdefault(s["value"], set()).add(s["fact_id"])
    out = []
    for key in sorted(slots):
        vals = slots[key]
        if len(vals) > 1:
            out.append({
                "slot_key": key,
                "fact_ids": sorted({f for ids in vals.values() for f in ids}),
                "values": {v: sorted(ids) for v, ids in sorted(vals.items())},
            })
    return out

def scan_stats(db_path=DEFAULT_DB):
    """(n_active_facts, n_slot_assertions, n_distinct_slots, contradictions)."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute("SELECT id, content FROM facts WHERE status='active'").fetchall()
    finally:
        con.close()
    n_assert = 0; keys = set()
    for r in rows:
        ss = extract_slots(r["id"], r["content"])
        n_assert += len(ss); keys.update(s["slot_key"] for s in ss)
    return len(rows), n_assert, len(keys), scan(db_path)

# ------------------------------------------------------------------- CLI ----
if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    db = args[0] if args else DEFAULT_DB
    if "--slots" in sys.argv:
        con = sqlite3.connect("file:%s?mode=ro" % db, uri=True)
        con.row_factory = sqlite3.Row
        for r in con.execute("SELECT id, content FROM facts WHERE status='active'"):
            for s in extract_slots(r["id"], r["content"]):
                print("%s\t%s\t%s" % (s["fact_id"][:8], s["slot_key"], s["value"]))
        con.close()
        sys.exit(0)
    n_facts, n_assert, n_slots, contra = scan_stats(db)
    if "--json" in sys.argv:
        import json
        print(json.dumps({"db": db, "active_facts": n_facts, "slot_assertions": n_assert,
                          "distinct_slots": n_slots, "contradictions": contra}, indent=1, ensure_ascii=False))
    else:
        print("DB: %s" % db)
        print("active facts: %d | slot assertions: %d | distinct slots: %d" % (n_facts, n_assert, n_slots))
        print("SLOT CONTRADICTIONS: %d" % len(contra))
        for c in contra:
            print("\n%s" % c["slot_key"])
            for v, ids in c["values"].items():
                print("  %-28s <- %d fact(s): %s" % (v, len(ids), ", ".join(i[:8] for i in ids[:6])))
