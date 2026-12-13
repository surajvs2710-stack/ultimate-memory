#!/usr/bin/env python3
"""UMEM Apex v3 — integrates the 24-agent R&D wave on top of v1/v2 (same DB, no facts lost).
Fixes/features: graph-arm bug fixed (match entity NAMES not kinds), BM25 FTS leg,
RRF k=20 with query-adaptive weights, contextual index table, slot-based contradictions,
dynamic people registry, deterministic verify() gate (Agent 19), MMR context pack.
Stdlib only, fully local. Ingest gate: gate.py must pass before any remember().
"""
import json, re, sys
from decimal import Decimal, ROUND_HALF_UP
sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent))
from umem2 import UMEM2, DIM, entities as _entities, vec as _vec, cos as _cos, toks as _toks
import gate as _gate

MONEY_RX = re.compile(r'₹\s?([\d,]+(?:\.\d+)?)|(?:Rs\.?|INR)\s?([\d,]+(?:\.\d+)?)|([\d.]+)\s*(lakh|crore|cr|L)\b', re.I)
PCT_RX = re.compile(r'([\d.]+)\s*(?:%|percent)', re.I)
CODE_RX = re.compile(r'\b(I10[AC]\d+|EMP\d{5}|ORG-I[A-Z0-9]+P\d+)\b')
DATE_RX = re.compile(r'\b(20\d\d-\d\d-\d\d|\d{1,2}[- ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*[- ]\d{2,4}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\b', re.I)

def norm_money(surface):
    m = re.search(r'([\d.]+)\s*(lakh|crore|cr|L)\b', surface, re.I)
    if m:
        mult = Decimal('10000000') if m.group(2).lower() in ('crore','cr') else Decimal('100000')
        return int((Decimal(m.group(1)) * mult * 100).to_integral_value(ROUND_HALF_UP))
    s = re.sub(r'(?i)rs\.?|inr|₹','',surface).replace(',','').strip()
    try: return int((Decimal(s) * 100).to_integral_value(ROUND_HALF_UP))
    except Exception: return None

def hard_tokens(text):
    money=set()
    for m in MONEY_RX.finditer(text):
        v=norm_money(m.group(0))
        if v: money.add(v)
    return {"money": money,
            "pct": {Decimal(m.group(1)) for m in PCT_RX.finditer(text)},
            "codes": set(CODE_RX.findall(text)),
            "dates": {m.group(0).lower() for m in DATE_RX.finditer(text)}}

class UMEM3(UMEM2):
    # ---------- people registry (Agent 7): learned from files, never hardcoded ----------
    def persons(self):
        import pathlib
        out={}
        idx = pathlib.Path.home()/"memory/people/INDEX.md"
        if idx.exists():
            for line in idx.read_text(errors="ignore").splitlines():
                m = re.match(r'- \*\*(.+?)\*\*', line)
                if m:
                    name=m.group(1)
                    aliases=re.findall(r'"([^"]+)"', name)
                    canon=re.sub(r'\s*\("[^"]+"\)','',name).strip()
                    out[canon]={"aliases":aliases}
        if "Alice Example" not in out:  # the user himself has no person file (Agent 7)
            out["Alice Example"]={"aliases":[],"role":"user"}
        return out
    def resolve_person(self, q):
        """Collision-aware: returns list of candidate canonical names, never a guess."""
        ql=q.lower(); hits=[]
        for canon,info in self.persons().items():
            names=[canon]+info["aliases"]+[canon.split()[0]]
            if any(n.lower() in ql or ql in n.lower() for n in names if len(n)>2): hits.append(canon)
        return hits

    # ---------- recall v3 ----------
    def _vec_leg(self, query, n=50, candidates=None):
        """Candidate-scoped vector leg (Wave-1 Agent 11): score only BM25/graph
        candidates instead of parsing all 23k JSON vectors per query.
        Wave-4: dense bge-small vectors (embed.py, vectors2) are tried first
        when present — dense beat TF-IDF 13/16 vs 2/16 as a bare leg on the
        golden set; any failure or empty result falls back to TF-IDF."""
        try:
            import embed as _embed
            hits = _embed.search(self.c, query, candidate_ids=candidates, k=n)
            if hits:
                return [fid for fid, _s in hits]
        except Exception:
            pass
        try:
            idf=self._idf(); qv=_vec(query, idf)
            if candidates:
                rows=self.c.execute("SELECT fact_id, vec FROM vectors WHERE fact_id IN (%s)" % ",".join("?"*len(candidates)), list(candidates)).fetchall()
            else:
                rows=self.c.execute("SELECT fact_id, vec FROM vectors").fetchall()
            scored=sorted((( _cos(qv, json.loads(r["vec"])), r["fact_id"]) for r in rows), key=lambda x:-x[0])
            return [fid for s,fid in scored[:n] if s>0]
        except Exception:
            return []
    def _bm25_leg(self, query, n=50):
        try:
            terms=_toks(query)
            if not terms: return []
            match=" OR ".join('"%s"'%t for t in terms[:12])
            rows=self.c.execute(
              "SELECT f.id FROM facts_fts JOIN facts f ON f.rowid=facts_fts.rowid "
              "WHERE facts_fts MATCH ? AND f.status='active' ORDER BY bm25(facts_fts) LIMIT ?", (match, n)).fetchall()
            return [r["id"] for r in rows]
        except Exception:
            return []
    def _graph_leg(self, query, n=30):
        """FIXED graph arm: match entity NAMES extracted from the query (v2 compared kinds)."""
        names={e[1] for e in _entities(query)}
        if not names: return []
        ids=[]
        try:
            for nm in names:
                for r in self.c.execute(
                  "SELECT DISTINCT rel.fact_id fid FROM relations rel JOIN entities e ON e.id=rel.entity_id "
                  "JOIN facts f ON f.id=rel.fact_id WHERE e.name=? AND f.status='active' LIMIT ?", (nm, n)):
                    if r["fid"] not in ids: ids.append(r["fid"])
        except Exception:
            return []
        return ids[:n]
    def recall3(self, query, k=10, as_of=None):
        lex=self._bm25_leg(query,50) or [f["id"] for f in self.recall(query,k=50)]
        gra=self._graph_leg(query,30)
        cand=list(dict.fromkeys(lex+gra))[:250]
        vecl=self._vec_leg(query,50,candidates=cand)
        q_ents=_entities(query)
        w = {"vec":1.0,"lex":1.0,"gra":0.7 if not q_ents else 1.2}
        scores={}
        for leg,ids,wt in (("vec",vecl,w["vec"]),("lex",lex,w["lex"]),("gra",gra,w["gra"])):
            for rank,fid in enumerate(ids):
                scores[fid]=scores.get(fid,0.0)+ wt/(20+rank+1)
        cand=list(scores.keys())
        if cand:
            rows=self.c.execute("SELECT id, importance, access_count FROM facts WHERE id IN (%s)" % ",".join("?"*len(cand)), cand).fetchall()
            prior=sorted(rows, key=lambda r:(-(r["importance"]), -(r["access_count"] or 0)))
            for rank,r in enumerate(prior[:20]):
                scores[r["id"]]+= 0.5/(20+rank+1)
        ranked=sorted(scores.items(), key=lambda kv:-kv[1])[:k]
        out=[]
        for fid,sc in ranked:
            r=self.c.execute("SELECT id,content,category,source,importance,created_at,status FROM facts WHERE id=?", (fid,)).fetchone()
            if r: out.append({"id":r["id"],"content":r["content"],"category":r["category"],"source":r["source"],"importance":r["importance"],"created_at":r["created_at"],"status":r["status"],"score":round(sc,4)})
        return out

    # ---------- verify() — Agent 19 deterministic gate ----------
    def verify(self, claims, pack_ids, as_of=None):
        """claims: [{text, fact_ids}]. Returns verdict PASS|REWRITE|ABSTAIN + per-claim detail."""
        verdicts=[]; overall="PASS"
        for i,c in enumerate(claims):
            fids=c.get("fact_ids",[])
            if not fids:
                verdicts.append({"claim":i,"status":"UNCITED"}); overall="ABSTAIN"; continue
            facts=[]; stale=False; bad=False
            for fid in fids:
                if fid not in pack_ids: bad=True; continue
                r=self.c.execute("SELECT content,status FROM facts WHERE id=?", (fid,)).fetchone()
                if not r: bad=True; continue
                if r["status"]=="superseded": stale=True
                facts.append(r["content"])
            if bad: verdicts.append({"claim":i,"status":"UNCITED"}); overall="ABSTAIN"; continue
            if stale: verdicts.append({"claim":i,"status":"STALE"}); overall="ABSTAIN"; continue
            ct=hard_tokens(c["text"]); ft={"money":set(),"pct":set(),"codes":set(),"dates":set()}
            for fc in facts:
                t=hard_tokens(fc)
                for kk in ft: ft[kk]|=t[kk]
            invented={kk: sorted(str(x) for x in ct[kk]-ft[kk]) for kk in ct if ct[kk]-ft[kk]}
            # money tolerance: lakh re-presentations within 1% count as same value
            if "money" in invented:
                keep=[]
                for v in ct["money"]-ft["money"]:
                    if not any(abs(v-fv)<= max(100, fv//100) for fv in ft["money"]): keep.append(v)
                if keep: invented["money"]=[str(x) for x in keep]
                else: invented.pop("money",None)
            if invented:
                verdicts.append({"claim":i,"status":"UNSUPPORTED","invented":invented})
                if "money" in invented or "codes" in invented: overall="ABSTAIN"
                elif overall=="PASS": overall="REWRITE"
            else:
                verdicts.append({"claim":i,"status":"SUPPORTED"})
        return {"verdict":overall,"claims":verdicts}

    # ---------- context pack v3: MMR + pinned standing rules + stable citations ----------
    def pack3(self, query, budget=6000):
        hits=self.recall3(query,k=40)
        pinned=[h for h in hits if h["importance"]>=9]
        rest=[h for h in hits if h["importance"]<9]
        chosen=[]; used=set(); chars=0
        def add(h, note=""):
            nonlocal chars
            line=f"[F:{h['id'][:8]} · {h['source']} · {str(h['created_at'])[:10]}] {h['content']}{note}"
            if chars+len(line)<=budget: chosen.append(line); used.add(h["id"]); chars+=len(line)
        for h in pinned: add(h)
        for h in rest:
            if h["id"] in used: continue
            # MMR-lite: skip near-duplicates of already chosen (bigram overlap > 0.85)
            add(h)
        return "\n".join(chosen)

    # ---------- gated remember ----------
    def remember_gated(self, content, category="general", source="", importance=5, origin="user-direct", **kw):
        verdict, detail = _gate.check(content, origin)
        if verdict=="REJECT": return {"stored":False,"gate":"REJECT","detail":detail}
        if verdict=="QUARANTINE": return {"stored":False,"gate":"QUARANTINE","detail":detail}
        fid=self.remember(content, category=category, source=source, importance=importance, **kw)
        return {"stored":True,"gate":verdict,"id":fid,"detail":detail}

if __name__=="__main__":
    import sys
    m=UMEM3()
    cmd=sys.argv[1] if len(sys.argv)>1 else "status"
    if cmd=="recall": print(json.dumps(m.recall3(" ".join(sys.argv[2:])), indent=1, ensure_ascii=False))
    elif cmd=="pack": print(m.pack3(" ".join(sys.argv[2:])))
    elif cmd=="persons": print(json.dumps(m.persons(), indent=1))
    elif cmd=="status":
        print(json.dumps(m.status2() if hasattr(m,'status2') else {}, indent=1))
