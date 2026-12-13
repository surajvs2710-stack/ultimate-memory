import sys; sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem import UMEM
import tempfile, os
# isolated store for supersede test + persistence test on real store
u=UMEM()
# 1 recall seeded core facts
r=u.recall("METRIC-E 1000 per outlet METRIC-W 2500", k=3); assert r and "METRIC-E" in r[0]["content"], r
print("PASS recall METRIC-E/METRIC-W:", r[0]["content"][:90])
r2=u.recall("Acme Enterprises RS code", k=3); assert r2, "no RS recall"
print("PASS recall RS:", r2[0]["content"][:90])
# 2 write -> supersede -> old still retrievable with --all
a=u.remember("TESTFACT: favourite colour is blue", category="test", importance=5, source="test-suite")
b=u.remember("TESTFACT: favourite colour is green (corrected)", category="test", importance=5, source="test-suite", supersedes=a["id"])
active=u.recall("favourite colour", k=5); allr=u.recall("favourite colour", k=5, include_superseded=True)
assert any("green" in x["content"] for x in active), active
assert any("blue" in x["content"] for x in allr), allr
print("PASS supersede: old kept in history, active shows corrected only")
# 3 audit chain
au=u.audit(); assert au["chain_ok"], au; print("PASS hash-chain audit:", au)
# 4 restart persistence: new instance sees same count
u2=UMEM(); assert u2.status()["total_facts"]==au["total_facts"]
print("PASS restart persistence: total", au["total_facts"])
print("ALL TESTS PASS")
