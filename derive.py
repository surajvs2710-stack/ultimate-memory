#!/usr/bin/env python3
"""UMEM Apex v3 — deterministic RE-DERIVATION layer (Wave-2 Agent 19, item #2).

verify() in umem3.py proves the atoms exist. This module proves the MATH:
arithmetic claims in a draft are recomputed in code from their operands and
compared — the model never computes. Stdlib only, fully local, read-only.

    check_derived(claim_text, cited_facts_texts, slots=None) -> dict
        {kind, status, claimed, recomputed, detail}

    kind:   ach_pct | net_day | total | run_rate | duration | none
    status: PASS | FAIL | UNSUPPORTED (operands missing/ambiguous) | NA
    claimed / recomputed: rupees for money kinds (int when whole),
                          percent strings (2dp) for ach_pct, days for duration.

Slots (all money in RUPEES, plain numbers) — when present they are the
authoritative operands; inference from cited facts is only a fallback:
    ach_pct : {sales, target}
    net_day : {mtd_today, mtd_yesterday_reported}   # REPORTED MTD — standing
                                                     # net-day rule, never file-true
    total   : {rows: [..]}
    run_rate: {target, mtd, days_remaining}         # days incl. today

Money normalisation reuses umem3.norm_money (Indian grouping 13,50,000 and
lakh/crore words both handled; values are paise internally).
"""
import re, sys
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem3 import hard_tokens, norm_money

PCT_TOL = Decimal("0.01")          # re-presentation rounding only
RR_TOL_PAISE = 100                 # run-rate division: allow ₹1 rounding
DAYS_RX = re.compile(r'(\d+)\s*days?\b', re.I)
MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}


def _paise(rupees):
    return int((Decimal(str(rupees)) * 100).to_integral_value(ROUND_HALF_UP))


def _rupees(paise):
    r = Decimal(paise) / 100
    return int(r) if r == r.to_integral_value() else float(r)


def _fmt_money(paise):
    return f"₹{_rupees(paise):,}" if paise is not None else "—"


def _claimed_money_paise(claim_text):
    return hard_tokens(claim_text)["money"]


def _pick_claimed(candidates_paise, recomputed_paise):
    """Deterministic claimed-value pick: exact match wins, else nearest."""
    if not candidates_paise:
        return None
    if recomputed_paise in candidates_paise:
        return recomputed_paise
    return min(candidates_paise, key=lambda v: (abs(v - recomputed_paise), v))


def _money_verdict(kind, claim_text, recomputed_paise, detail, tol_paise=0):
    claimed_paise = _pick_claimed(_claimed_money_paise(claim_text), recomputed_paise)
    if claimed_paise is None:
        return {"kind": kind, "status": "UNSUPPORTED", "claimed": None,
                "recomputed": _rupees(recomputed_paise),
                "detail": detail + " — no money value found in claim"}
    ok = abs(claimed_paise - recomputed_paise) <= tol_paise
    return {"kind": kind, "status": "PASS" if ok else "FAIL",
            "claimed": _rupees(claimed_paise), "recomputed": _rupees(recomputed_paise),
            "detail": detail + f" — claimed {_fmt_money(claimed_paise)}, recomputed {_fmt_money(recomputed_paise)}"}


_MON = r'(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)'
def _parse_dates(text):
    out = []
    for m in re.finditer(r'(\d{1,2})[- ]' + _MON + r'[- ](\d{2,4})', text, re.I):
        mon = MONTHS.get(m.group(2).lower()[:3])
        if not mon:
            continue
        y = int(m.group(3)); y += 2000 if y < 100 else 0
        try: out.append(date(y, mon, int(m.group(1))))
        except ValueError: pass
    for m in re.finditer(r'\b(20\d\d)-(\d\d)-(\d\d)\b', text):
        try: out.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError: pass
    for m in re.finditer(r'\b(\d{1,2})/(\d{1,2})/(20\d\d)\b', text):
        try: out.append(date(int(m.group(3)), int(m.group(2)), int(m.group(1))))
        except ValueError: pass
    return sorted(set(out))


# ---------------------------------------------------------------- kinds
def _ach_pct(claim_text, cited_facts_texts, slots):
    pcts = hard_tokens(claim_text)["pct"]
    if not pcts:
        return None
    sales = target = None; how = ""
    if slots and "sales" in slots and "target" in slots:
        sales, target = _paise(slots["sales"]), _paise(slots["target"]); how = "slots"
    else:
        money = set()
        for t in cited_facts_texts:
            money |= hard_tokens(t)["money"]
        if len(money) == 2:
            # direction: sales <= target, so smaller is sales, larger is target
            sales, target = min(money), max(money); how = "inferred from cited facts (smaller=sales, larger=target)"
        else:
            return {"kind": "ach_pct", "status": "UNSUPPORTED", "claimed": str(next(iter(pcts))),
                    "recomputed": None,
                    "detail": f"UNSUPPORTED:no_operands — need slots sales/target or exactly 2 distinct money values in cited facts, found {len(money)}"}
    if not target:
        return {"kind": "ach_pct", "status": "UNSUPPORTED", "claimed": str(next(iter(pcts))),
                "recomputed": None, "detail": "UNSUPPORTED:no_operands — target is zero/missing"}
    recomputed = (Decimal(sales) / Decimal(target) * 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    for claimed in sorted(pcts):
        if abs(claimed - recomputed) <= PCT_TOL:
            return {"kind": "ach_pct", "status": "PASS", "claimed": str(claimed),
                    "recomputed": str(recomputed),
                    "detail": f"sales/target*100 = {_fmt_money(sales)}/{_fmt_money(target)}*100 = {recomputed}% ({how})"}
    claimed = sorted(pcts)[0]
    return {"kind": "ach_pct", "status": "FAIL", "claimed": str(claimed),
            "recomputed": str(recomputed),
            "detail": f"pct_fail: claimed {claimed}% recomputed {recomputed}% = {_fmt_money(sales)}/{_fmt_money(target)}*100 ({how})"}


def _net_day(claim_text, slots):
    recomputed = _paise(slots["mtd_today"]) - _paise(slots["mtd_yesterday_reported"])
    return _money_verdict("net_day", claim_text, recomputed,
                          f"net = mtd_today − mtd_yesterday_REPORTED = {_fmt_money(_paise(slots['mtd_today']))} − {_fmt_money(_paise(slots['mtd_yesterday_reported']))}")


def _total(claim_text, slots):
    recomputed = sum(_paise(r) for r in slots["rows"])
    return _money_verdict("total", claim_text, recomputed,
                          f"total = sum of {len(slots['rows'])} rows, tolerance 0")


def _run_rate(claim_text, slots):
    days = Decimal(str(slots["days_remaining"]))
    if days <= 0:
        return {"kind": "run_rate", "status": "UNSUPPORTED", "claimed": None,
                "recomputed": None, "detail": "UNSUPPORTED:no_operands — days_remaining <= 0"}
    rr_rupees = ((Decimal(str(slots["target"])) - Decimal(str(slots["mtd"]))) / days
                 ).quantize(Decimal("1"), ROUND_HALF_UP)
    recomputed = int(rr_rupees * 100)
    return _money_verdict("run_rate", claim_text, recomputed,
                          f"RR = (target − mtd)/days_remaining = ({_fmt_money(_paise(slots['target']))} − {_fmt_money(_paise(slots['mtd']))})/{slots['days_remaining']}",
                          tol_paise=RR_TOL_PAISE)


def _duration(claim_text, cited_facts_texts):
    m = DAYS_RX.search(claim_text)
    if not m:
        return None
    dates = _parse_dates(claim_text)
    if len(dates) < 2:
        for t in cited_facts_texts:
            dates = _parse_dates(t)
            if len(dates) >= 2:
                break
    if len(dates) < 2:
        return None
    start, end = dates[0], dates[-1]
    recomputed = (end - start).days + 1  # inclusive day count
    claimed = int(m.group(1))
    ok = claimed == recomputed
    return {"kind": "duration", "status": "PASS" if ok else "FAIL",
            "claimed": claimed, "recomputed": recomputed,
            "detail": f"{start.isoformat()}..{end.isoformat()} inclusive = {recomputed} days, claimed {claimed}"}


# ---------------------------------------------------------------- entry
def check_derived(claim_text, cited_facts_texts, slots=None):
    """Recompute an arithmetic claim deterministically. Never guesses operands:
    missing/ambiguous operands -> UNSUPPORTED, no derivation pattern -> NA."""
    slots = slots or {}
    cited_facts_texts = cited_facts_texts or []
    if slots.get("mtd_today") is not None and slots.get("mtd_yesterday_reported") is not None:
        return _net_day(claim_text, slots)
    if slots.get("rows"):
        return _total(claim_text, slots)
    dur = _duration(claim_text, cited_facts_texts)
    if dur:
        return dur
    if slots.get("target") is not None and slots.get("mtd") is not None and slots.get("days_remaining") is not None:
        return _run_rate(claim_text, slots)
    pct = _ach_pct(claim_text, cited_facts_texts, slots)
    if pct:
        return pct
    return {"kind": "none", "status": "NA", "claimed": None, "recomputed": None,
            "detail": "no derivation pattern detected in claim"}


if __name__ == "__main__":
    import json
    print(json.dumps(check_derived(
        "Net day sale ₹2,53,966", [],
        {"mtd_today": 1603966, "mtd_yesterday_reported": 1350000}), indent=1))
