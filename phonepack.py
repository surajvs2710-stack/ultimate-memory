#!/usr/bin/env python3
"""UMEM Apex v3 — iPhone offline phone pack generator.

Builds ONE self-contained HTML file (RS WebUI precedent: single-file HTML on
iPhone) holding the T0 tier of memory only:
  categories core-memory / user / people / goal  +  any active fact with
  importance >= 8.
The pack has client-side bigram search (no network, no server) and
precomputed sections: Standing Rules, People & Contacts, CYCLE 12 Targets,
Team Emails. Header shows as_of timestamp + fact count (+ shed count).

Size budget: 3 MB. If the rendered file exceeds it, lowest-importance facts
are shed first (importance >= 9 are never shed before lower tiers) and the
shed count is printed in the header.

Password locking uses the SETUP-PAGE pattern: lock_html() returns a page
that carries the pack as a base64 payload; Alice types a password ON HIS
PHONE, the page encrypts the payload in-browser via WebCrypto
(PBKDF2-HMAC-SHA256, 200k iterations -> AES-256-GCM) and downloads the
locked file. The locked file's unlock page decrypts with the same
WebCrypto path. The password never touches this machine or this code.

Stdlib only. The source DB is opened READ-ONLY.
"""
import base64, html as _html, json, re, sqlite3
from datetime import datetime, timezone, timedelta

SIZE_BUDGET = 3 * 1024 * 1024  # 3 MB
T0_CATEGORIES = ("core-memory", "user", "people", "goal")
IST = timezone(timedelta(hours=5, minutes=30))

# ---------------------------------------------------------------- data ----

def load_t0(db_path):
    """Active T0 facts, best first (importance desc, newest first)."""
    con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True)
    con.row_factory = sqlite3.Row
    cats = ",".join("?" * len(T0_CATEGORIES))
    rows = con.execute(
        "SELECT id, content, category, importance, source, created_at "
        "FROM facts WHERE status='active' AND (category IN (%s) OR importance>=8) "
        "ORDER BY importance DESC, created_at DESC" % cats,
        T0_CATEGORIES).fetchall()
    con.close()
    return [dict(r) for r in rows]

def _sections(facts):
    """Precomputed views over the T0 set (same facts, grouped for the phone)."""
    rules = [f for f in facts if f["category"] == "core-memory"]
    people = [f for f in facts if f["category"] == "people"]
    targets = [f for f in facts
               if re.search(r"CYCLE\s?12", f["content"]) and
               re.search(r"target|₹|Rs\.?\s?\d", f["content"], re.I)]
    emails = [f for f in facts if "@" in f["content"]]
    return [("Standing Rules", rules), ("People & Contacts", people),
            ("CYCLE 12 Targets", targets), ("Team Emails", emails)]

# ------------------------------------------------------------- rendering ----

_CSS = """
body{font-family:-apple-system,system-ui,sans-serif;margin:0;background:#0b0e14;color:#e6e9ef}
header{position:sticky;top:0;background:#12161f;padding:12px 14px;border-bottom:1px solid #232a38;z-index:2}
header h1{font-size:17px;margin:0 0 4px} header .meta{font-size:12px;color:#8b93a5}
input{width:100%;box-sizing:border-box;padding:11px;border-radius:10px;border:1px solid #2a3242;
background:#171c28;color:#e6e9ef;font-size:16px;margin-top:9px}
main{padding:10px 14px 40px} h2{font-size:15px;color:#7cc4ff;margin:20px 0 8px}
.card{background:#151a26;border:1px solid #232a38;border-radius:10px;padding:10px 12px;margin:7px 0}
.card p{margin:0;font-size:14px;line-height:1.45;white-space:pre-wrap}
.card .tag{font-size:11px;color:#8b93a5;margin-top:6px}
.hidden{display:none}
"""

_JS = """
const FACTS = JSON.parse(document.getElementById('facts').textContent);
function bigrams(s){s=' '+s.toLowerCase()+' ';const o={};for(let i=0;i<s.length-1;i++){const g=s.substr(i,2);o[g]=(o[g]||0)+1}return o}
function score(q,qb,t){const tb=bigrams(t);let s=0;for(const g in qb){if(tb[g])s+=Math.min(qb[g],tb[g])}
 const ql=q.toLowerCase();for(const w of ql.split(/\\s+/)){if(w.length>2&&t.toLowerCase().includes(w))s+=3}return s}
const cards=[...document.querySelectorAll('#all .card')];
function doSearch(){const q=document.getElementById('q').value.trim();
 const res=document.getElementById('results');const secs=document.getElementById('all');
 if(!q){res.classList.add('hidden');secs.classList.remove('hidden');return}
 secs.classList.add('hidden');res.classList.remove('hidden');
 const qb=bigrams(q);const ranked=FACTS.map(f=>[score(q,qb,f.content),f]).filter(x=>x[0]>0)
   .sort((a,b)=>b[0]-a[0]).slice(0,40);
 res.innerHTML='<h2>Search results ('+ranked.length+')</h2>'+(ranked.map(([s,f])=>
   '<div class="card"><p></p><div class="tag"></div></div>').join('')||'<p>No matches.</p>');
 [...res.querySelectorAll('.card')].forEach((el,i)=>{el.querySelector('p').textContent=ranked[i][1].content;
   el.querySelector('.tag').textContent=ranked[i][1].category+' · imp '+ranked[i][1].importance+' · '+ranked[i][1].created_at.slice(0,10)});}
document.getElementById('q').addEventListener('input',doSearch);
"""

def render(facts, shed, as_of):
    payload = json.dumps(
        [{"content": f["content"], "category": f["category"],
          "importance": f["importance"], "created_at": f["created_at"]}
         for f in facts], ensure_ascii=False)
    sec_html = []
    for title, items in _sections(facts):
        cards = "".join(
            '<div class="card"><p>%s</p><div class="tag">%s · imp %s · %s</div></div>'
            % (_html.escape(f["content"]), _html.escape(f["category"]),
               f["importance"], _html.escape(str(f["created_at"])[:10]))
            for f in items)
        sec_html.append("<h2>%s (%d)</h2>%s" % (title, len(items), cards or "<p>—</p>"))
    shed_note = " · %d shed to fit 3 MB" % shed if shed else ""
    return (
        "<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>UMEM Phone Pack</title><style>%s</style></head><body>"
        "<header><h1>UMEM Phone Pack — T0</h1>"
        "<div class='meta'>As of %s · %d facts%s · offline copy — verify against live memory when online</div>"
        "<input id='q' type='search' placeholder='Search memory…'></header>"
        "<main><div id='results' class='hidden'></div><div id='all'>%s</div></main>"
        "<script id='facts' type='application/json'>%s</script>"
        "<script>%s</script></body></html>"
        % (_CSS, as_of, len(facts), shed_note, "".join(sec_html),
           payload.replace("</", "<\\/"), _JS))

def build(db_path, out_path):
    """Generate the phone pack. Returns {out, facts, shed, bytes, as_of}."""
    facts = load_t0(db_path)
    as_of = datetime.now(IST).strftime("%d %b %Y %H:%M IST")
    shed = 0
    while True:
        page = render(facts, shed, as_of)
        size = len(page.encode("utf-8"))
        if size <= SIZE_BUDGET or len(facts) <= 1:
            break
        # shed the lowest-importance tail (list is importance-desc sorted);
        # drop in chunks of 10% for speed, never below the imp>=9 core if avoidable
        drop = max(1, len(facts) // 10)
        facts = facts[:-drop]
        shed += drop
    with open(out_path, "w", encoding="utf-8") as fh:
        fh.write(page)
    return {"out": out_path, "facts": len(facts), "shed": shed,
            "bytes": len(page.encode("utf-8")), "as_of": as_of}

# ------------------------------------------------- password lock (setup) ----

_CRYPTO_JS = """
async function keyFrom(pw,salt){const km=await crypto.subtle.importKey('raw',new TextEncoder().encode(pw),'PBKDF2',false,['deriveKey']);
 return crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations:200000,hash:'SHA-256'},km,{name:'AES-GCM',length:256},false,['encrypt','decrypt'])}
function b64e(b){const u=new Uint8Array(b);let s='';for(let i=0;i<u.length;i+=8192){s+=String.fromCharCode(...u.subarray(i,i+8192))}return btoa(s)}
function b64d(s){return Uint8Array.from(atob(s),c=>c.charCodeAt(0))}
function download(name,text){const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([text],{type:'text/html'}));a.download=name;a.click()}
"""

_UNLOCK_TEMPLATE = (
    "<!DOCTYPE html><html><head><meta charset='utf-8'>"
    "<meta name='viewport' content='width=device-width,initial-scale=1'>"
    "<title>UMEM Pack — Locked</title></head>"
    "<body style='font-family:-apple-system;max-width:520px;margin:40px auto;padding:0 16px'>"
    "<h2>UMEM Phone Pack — locked</h2>"
    "<input id='pw' type='password' placeholder='Password' style='width:100%;padding:12px;font-size:16px;box-sizing:border-box'>"
    "<button id='go' style='width:100%;padding:12px;margin-top:10px;font-size:16px'>Unlock</button>"
    "<p id='err' style='color:#c00'></p>"
    "<script id='blob' type='text/plain'>__BLOB__</script>"
    "<script>__CRYPTO__"
    "async function go(){try{"
    "const o=JSON.parse(atob(document.getElementById('blob').textContent.trim()));"
    "const k=await keyFrom(document.getElementById('pw').value,b64d(o.salt));"
    "const pt=await crypto.subtle.decrypt({name:'AES-GCM',iv:b64d(o.iv)},k,b64d(o.ct));"
    "document.open();document.write(new TextDecoder().decode(pt));document.close();"
    "}catch(e){document.getElementById('err').textContent='Wrong password or damaged file.'}}"
    "document.getElementById('go').onclick=go;</script></body></html>")

def lock_html(html, password=None):
    """Setup-page pattern: returns a page Alice opens on his phone, types the
    password there, and the page encrypts the pack IN THE BROWSER (WebCrypto
    PBKDF2-HMAC-SHA256 200k -> AES-256-GCM) and downloads the locked file.
    `password` is accepted for API symmetry and deliberately IGNORED — the
    password never enters this machine's code path."""
    payload_b64 = base64.b64encode(html.encode("utf-8")).decode()
    unlock_b64 = base64.b64encode(
        _UNLOCK_TEMPLATE.replace("__CRYPTO__", _CRYPTO_JS).encode("utf-8")).decode()
    setup_js = """
document.getElementById('go').onclick=async()=>{
 const pw=document.getElementById('pw').value; if(!pw){alert('Enter a password first');return}
 const raw=b64d(document.getElementById('payload').textContent.trim());
 const salt=crypto.getRandomValues(new Uint8Array(16)), iv=crypto.getRandomValues(new Uint8Array(12));
 const k=await keyFrom(pw,salt);
 const ct=await crypto.subtle.encrypt({name:'AES-GCM',iv},k,raw);
 const blob=btoa(JSON.stringify({salt:b64e(salt),iv:b64e(iv),ct:b64e(ct)}));
 const tpl=new TextDecoder().decode(b64d(document.getElementById('tpl').textContent.trim()));
 download('UMEM_PhonePack_LOCKED.html', tpl.replace('__BLOB__',blob));};
"""
    return (
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>Lock UMEM Phone Pack</title></head>"
        "<body style='font-family:-apple-system;max-width:520px;margin:40px auto;padding:0 16px'>"
        "<h2>Set the pack password</h2>"
        "<p>Type a password here, on this device. It is never sent anywhere — "
        "encryption happens in this page. You will need the same password to open the pack.</p>"
        "<input id='pw' type='password' style='width:100%;padding:12px;font-size:16px;box-sizing:border-box'>"
        "<button id='go' style='width:100%;padding:12px;margin-top:10px;font-size:16px'>Encrypt &amp; download locked pack</button>"
        "<script id='payload' type='text/plain'>" + payload_b64 + "</script>"
        "<script id='tpl' type='text/plain'>" + unlock_b64 + "</script>"
        "<script>" + _CRYPTO_JS + setup_js + "</script></body></html>")

if __name__ == "__main__":
    import sys
    db = sys.argv[1] if len(sys.argv) > 1 else "data/umem.db"
    out = sys.argv[2] if len(sys.argv) > 2 else "./phone_pack.html"
    print(json.dumps(build(db, out), indent=1))
