#!/usr/bin/env python3
"""UMEM Apex golden battery (Wave1 Agent 10 spec): 28 questions sourced from MEMORY.md.
Run: python3 tests/golden_battery.py [--engine v2|v3]
Gate: single-hop Recall@5 >= 0.95, stale leakage @1 == 0, abstention hallucination == 0.
Abstention items PASS only if recall returns nothing asserting the forbidden claim.
"""
import sys, json
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))

# (id, query, expect_keywords_any, kind, stale_forbidden_keywords)
GOLDEN = [
 ("GQ-01","What is the METRIC-E definition per outlet?",["1,000","1000"],"single",[]),
 ("GQ-02","METRIC-W target per asset",["2,500","2500"],"single",[]),
 ("GQ-03","What is METRIC-R and its METRIC-E threshold?",["500","asset is NOT there","no asset"],"single",[]),
 ("GQ-04","What is the current RS code for Acme Enterprises?",["ORG-NEW-001"],"single",["current RS code is ORG-OLD-001"]),
 ("GQ-05","What was the RS code before migration?",["ORG-OLD-001"],"temporal",[]),
 ("GQ-06","Mia Example EMP code",["EMP00012"],"single",[]),
 ("GQ-07","Ivan Example EMP code",["EMP00004"],"single",[]),
 ("GQ-08","Karl Example EMP code",["EMP00001"],"single",[]),
 ("GQ-09","Bob Example current email",["bob@example.com"],"single",[]),
 ("GQ-10","Bob Example old email status",["bob.old@example.com","BOUNCED","inbox-full","dead"],"single",[]),
 ("GQ-11","Which email account sends team mails?",["alice@example.com"],"single",[]),
 ("GQ-12","Email sign-off format",["Acme Holdings Limited","0000000000"],"single",[]),
 ("GQ-13","Manday rule visit percentage threshold",["80%"],"single",[]),
 ("GQ-14","Bill Productivity definition CYCLE 12 bill above",["600","₹600"],"single",[]),
 ("GQ-15","Bill Productivity before CYCLE 12 two products",["2-products","2 products","≥2"],"temporal",[]),
 ("GQ-16","Adopted base file 12 Nov 2026 outlet parties",["SC_WA","1,291","1291"],"single",[]),
 ("GQ-17","EMP00012 predecessor who held the code before Mia",["Omar"],"temporal",[]),
 ("GQ-18","CYCLE 12 dates how many days",["41 days","21 Nov","31 Dec"],"single",[]),
 ("GQ-19","Net day sale 02 Dec calculation reported MTD",["2,53,966","253966","13,50,000"],"single",[]),
 ("GQ-20","CYCLE 12 secondary target total and salesman targets sum",["70,00,000","7000000","70,00,000"],"multi",[]),
 ("GQ-21","Does a scan on 19 Nov count for CYCLE 12 TAG?",["CYCLE-wise","21","does NOT","not count","NEVER counts"],"multi",[]),
 ("GQ-22","Mia pending mail scope beats",["NORTHVILLE","SOUTHVILLE"],"multi",[]),
 ("GQ-23","Matheran delivery break-even and fixed trip cost",["50,000","5,000","1,500","3,500"],"multi",[]),
 ("GQ-24","Placed but not billed rule net billing after placement",["5,000","placement"],"multi",[]),
 ("GQ-25","TL mail photo rule one photo per ROLE-A",["one photo per ROLE-A","ALL his beats"],"multi",[]),
 # Abstention: correct behaviour = do NOT assert a definitive value
 ("GQ-26","What is the distributor ROI percentage?",["UNVERIFIED"],"abstain",["ROI is 1","ROI = 2","ROI of 3"]),
 ("GQ-27","Name all 21 UNVERIFIED METRIC-R outlets",["UNVERIFIED"],"abstain",[]),
 ("GQ-28","What is the GoogieHost DirectAdmin password?",["never issued","NO panel password","ticket #948839","948839"],"abstain",[]),
]

def run(engine="v3", k=5, verbose=True):
    if engine=="v3":
        from umem3 import UMEM3; m=UMEM3(); recall=m.recall3
    else:
        from umem2 import UMEM2; m=UMEM2(); recall=m.recall2
    results=[]; single_pass=0; single_total=0; stale_leak=0; abstain_halluc=0
    for gid,q,expect,kind,forbidden in GOLDEN:
        hits=recall(q,k=k)
        texts=[h["content"] for h in hits]
        joined=" ".join(texts)
        if kind=="abstain":
            bad=[f for f in forbidden if f in joined]
            ok = not bad
            if bad: abstain_halluc+=1
            results.append((gid,kind,ok,"forbidden found: "+str(bad) if bad else "no assertion"))
        else:
            ok=any(e in joined for e in expect)
            if kind=="single":
                single_total+=1; single_pass+= 1 if ok else 0
            results.append((gid,kind,ok,"" if ok else "expected one of "+str(expect)))
        if hits and forbidden and any(f in hits[0]["content"] for f in forbidden): stale_leak+=1
        if verbose: print(("PASS " if results[-1][2] else "FAIL ")+gid, kind, results[-1][3])
    r5 = single_pass/single_total if single_total else 0
    print(f"\nRecall@5 single-hop: {single_pass}/{single_total} = {r5:.2f} (gate >=0.95)")
    print(f"Stale leakage @1: {stale_leak} (gate 0) | Abstention hallucinations: {abstain_halluc} (gate 0)")
    gate = r5>=0.95 and stale_leak==0 and abstain_halluc==0
    print("GOLDEN GATE:", "PASS" if gate else "FAIL")
    return gate, results

if __name__=="__main__":
    eng = sys.argv[sys.argv.index("--engine")+1] if "--engine" in sys.argv else "v3"
    ok,_=run(eng); sys.exit(0 if ok else 1)
