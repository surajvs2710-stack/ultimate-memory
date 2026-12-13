#!/usr/bin/env python3
"""UMEM Apex v4 — classification-as-assertion ontology layer (Wave-2 Agent 17 design).

Problem: facts.category conflates source (episodic-daily), topic (people),
kind (core-memory) and tier in one string. You cannot reclassify 23k facts by
rewriting rows — that would break provenance and the hash chain's meaning.

Design: classification is an ASSERTION stored in side tables, versioned.
  - fact rows are NEVER rewritten by this module (read-only on facts).
  - every classification belongs to an ontology VERSION; reads pin a version.
  - migration = crosswalk (deterministic rules below) + dual-read: new reads
    go through fact_classifications, old reads keep using category, and a
    shadow check compares the two before anyone trusts the new layer.
  - rollback = point reads at the previous version. Nothing is deleted.

Apex ontology (6 domains x orthogonal facets):
  domain:          business | people | goals | procedures | personal | system
  kind:            rule | event | state | definition | report | note
  entity_type:     person | org | place | concept | system | none
  epistemic_status: verified | reported | claimed | unverified
  sensitivity:     normal | pii | restricted
  temporal_scope:  standing | moc12 | moc11 | dated | timeless

Stdlib only. Live DB is never opened for writing by the test path — tests run
on a clone. classify() writes ONLY the ontology side tables on the conn given.
"""
import re, sqlite3, sys, uuid
from datetime import datetime, timezone

DOMAINS = ["business", "people", "goals", "procedures", "personal", "system"]
FACETS = {
    "kind": ["rule", "event", "state", "definition", "report", "note"],
    "entity_type": ["person", "org", "place", "concept", "system", "none"],
    "epistemic_status": ["verified", "reported", "claimed", "unverified"],
    "sensitivity": ["normal", "pii", "restricted"],
    "temporal_scope": ["standing", "moc12", "moc11", "dated", "timeless"],
}

DDL = """
CREATE TABLE IF NOT EXISTS ontology_versions(
  id TEXT PRIMARY KEY, created_at TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS ontology_nodes(
  id TEXT PRIMARY KEY, version TEXT, domain TEXT,
  facet_kind TEXT, facet_entity_type TEXT, label TEXT,
  UNIQUE(version, facet_kind, label));
CREATE TABLE IF NOT EXISTS fact_classifications(
  fact_id TEXT, version TEXT, domain TEXT, kind TEXT, entity_type TEXT,
  epistemic_status TEXT, sensitivity TEXT, temporal_scope TEXT,
  PRIMARY KEY(fact_id, version));
CREATE INDEX IF NOT EXISTS idx_fc_version_domain ON fact_classifications(version, domain);
CREATE INDEX IF NOT EXISTS idx_fc_version_kind ON fact_classifications(version, kind);
"""

# ---------------------------------------------------------------- crosswalk --
# Deterministic rules, applied in the order written. Each facet is decided
# independently. Rule list (also the migration contract):
#
# DOMAIN (by legacy category first):
#   user            -> personal      (the user's own profile/preferences)
#   people          -> people        (index entries)
#   people-detail   -> people        (per-person pages)
#   groups          -> people        (collectives of people; entity_type=org)
#   goal            -> goals
#   core-memory     -> procedures if the text carries a rule signal
#                      (always/never/must/HARD RULE/directive/standing order),
#                      else business (settled business definitions/facts)
#   episodic-daily  -> business      (daily business episodes)
#   consolidation   -> system        (machine-generated rollups)
#   test            -> system
#   anything else   -> business      (documented default)
#
# KIND:
#   core-memory     -> rule (rule signal) | definition (definition signal:
#                      "X is ...", "defined", "=") | note
#   episodic-daily  -> event
#   goal            -> state         (a goal is a desired-state assertion)
#   people/people-detail/groups/user -> state (profile/state of a subject)
#   consolidation   -> report
#   test            -> note
#
# ENTITY_TYPE (content signals, precedence person > org > system > concept):
#   people categories -> person; groups -> org
#   org names (Acme Enterprises, Acme Holdings, ORG, ExamplePortal as org,
#     ExampleGroup) -> org
#   system names (ExampleTracker, ExampleHost, ExampleProto, ExampleGraph, ExampleJournal, UMEM,
#     ExampleTickets portal) -> system
#   business concepts (METRIC-E, METRIC-W, METRIC-R, TAG, CYCLE, BP, KPI-A, PRP, manday) -> concept
#   else -> none
#
# EPISTEMIC_STATUS:
#   content contains 'UNVERIFIED'        -> unverified
#   content contains 'claimed'           -> claimed
#   category in (core-memory, user)      -> verified (Alice-settled standing
#                                           facts / the user's own statements)
#   everything else                      -> reported (it was reported in a
#                                           log/page; not independently
#                                           verified by this layer)
#
# SENSITIVITY (precedence restricted > pii > normal):
#   credential signals (password, credential, vault, secret, api key, OTP
#     discussion) -> restricted  (the ingest gate blocks real secrets; this
#     tags facts that DISCUSS them)
#   email address OR Indian mobile OR PAN OR GSTIN -> pii
#   else -> normal
#
# TEMPORAL_SCOPE (precedence moc12 > moc11 > standing > dated > timeless):
#   'CYCLE 12' / 'CYCLE12' in content -> moc12 ; 'CYCLE 11' -> moc11
#   category in (core-memory, user) -> standing
#   category episodic-daily, or an explicit date in content -> dated
#   else -> timeless

RULE_SIGNAL = re.compile(r"(?i)\b(always|never|must|hard rule|directive|standing order|standing rule|hardcoded|only when|no exceptions)\b")
DEF_SIGNAL = re.compile(r"(?i)(\bdefined\b|\bis\b.{0,40}(per outlet|per asset|the|a)\b|:=|= ₹|= Rs)")
EMAIL_RX = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b")
PHONE_RX = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{4}[\s-]?\d{5}(?!\d)")
PAN_RX = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
GSTIN_RX = re.compile(r"\b\d{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z]\b")
RESTRICTED_RX = re.compile(r"(?i)\b(password|credentials?|vault|secret|api[_ -]?key|otp)\b")
ORG_RX = re.compile(r"(?i)\b(Acme Enterprises|Acme Holdings|Example Consumer Group|ExampleGroup|ExampleFoods)\b")
SYSTEM_RX = re.compile(r"(?i)\b(ExampleTracker|ExampleHost|ExampleGraph|ExampleJournal|UMEM|ExampleProtocol|Example ?Tickets|ExamplePortal)\b")
CONCEPT_RX = re.compile(r"\b(METRIC-E|METRIC-W|METRIC-R|TAG|CYCLE|KPI-A|PRP|manday|Manday|BP)\b")
DATE_RX = re.compile(r"\b(20\d\d-\d\d-\d\d|\d{1,2}[-/]\d{1,2}[-/]\d{2,4}|\d{1,2} (?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec))\b")
CYCLE12_RX = re.compile(r"(?i)\bCYCLE\s?12\b")
CYCLE11_RX = re.compile(r"(?i)\bCYCLE\s?11\b")

def classify_fact(category, content):
    """Pure deterministic crosswalk: (category, content) -> facet dict."""
    c = content or ""
    cat = category or ""
    # domain + kind by category
    if cat == "user":
        domain, kind = "personal", "state"
    elif cat in ("people", "people-detail"):
        domain, kind = "people", "state"
    elif cat == "groups":
        domain, kind = "people", "state"
    elif cat == "goal":
        domain, kind = "goals", "state"
    elif cat == "core-memory":
        if RULE_SIGNAL.search(c):
            domain, kind = "procedures", "rule"
        elif DEF_SIGNAL.search(c):
            domain, kind = "business", "definition"
        else:
            domain, kind = "business", "note"
    elif cat == "episodic-daily":
        domain, kind = "business", "event"
    elif cat == "consolidation":
        domain, kind = "system", "report"
    elif cat == "test":
        domain, kind = "system", "note"
    else:
        domain, kind = "business", "note"
    # entity_type
    if cat in ("people", "people-detail"):
        entity_type = "person"
    elif cat == "groups":
        entity_type = "org"
    elif ORG_RX.search(c):
        entity_type = "org"
    elif SYSTEM_RX.search(c):
        entity_type = "system"
    elif CONCEPT_RX.search(c):
        entity_type = "concept"
    else:
        entity_type = "none"
    # epistemic_status
    if "UNVERIFIED" in c:
        epistemic = "unverified"
    elif re.search(r"(?i)\bclaimed\b", c):
        epistemic = "claimed"
    elif cat in ("core-memory", "user"):
        epistemic = "verified"
    else:
        epistemic = "reported"
    # sensitivity
    if RESTRICTED_RX.search(c):
        sensitivity = "restricted"
    elif EMAIL_RX.search(c) or PHONE_RX.search(c) or PAN_RX.search(c) or GSTIN_RX.search(c):
        sensitivity = "pii"
    else:
        sensitivity = "normal"
    # temporal_scope
    if CYCLE12_RX.search(c):
        temporal = "moc12"
    elif CYCLE11_RX.search(c):
        temporal = "moc11"
    elif cat in ("core-memory", "user"):
        temporal = "standing"
    elif cat == "episodic-daily" or DATE_RX.search(c):
        temporal = "dated"
    else:
        temporal = "timeless"
    return {"domain": domain, "kind": kind, "entity_type": entity_type,
            "epistemic_status": epistemic, "sensitivity": sensitivity,
            "temporal_scope": temporal}

# ------------------------------------------------------------------- engine --
def ensure_schema(conn):
    conn.executescript(DDL)
    conn.commit()

def create_version(conn, note=""):
    ensure_schema(conn)
    vid = "apex-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
    conn.execute("INSERT INTO ontology_versions VALUES(?,?,?)",
                 (vid, datetime.now(timezone.utc).isoformat(), note))
    # node registry for this version: one node per domain + per facet value
    nodes = []
    for d in DOMAINS:
        nodes.append((uuid.uuid4().hex, vid, d, "domain", None, d))
    for facet, values in FACETS.items():
        for v in values:
            nodes.append((uuid.uuid4().hex, vid, None, facet,
                          v if facet == "entity_type" else None, v))
    conn.executemany("INSERT OR IGNORE INTO ontology_nodes VALUES(?,?,?,?,?,?)", nodes)
    conn.commit()
    return vid

def classify(conn, version):
    """Populate fact_classifications for ALL facts under `version`.
    Facts table is only read. Returns count classified."""
    ensure_schema(conn)
    if not conn.execute("SELECT 1 FROM ontology_versions WHERE id=?", (version,)).fetchone():
        raise ValueError(f"unknown ontology version: {version}")
    rows = conn.execute("SELECT id, category, content FROM facts").fetchall()
    out = []
    for fid, cat, content in rows:
        f = classify_fact(cat, content)
        out.append((fid, version, f["domain"], f["kind"], f["entity_type"],
                    f["epistemic_status"], f["sensitivity"], f["temporal_scope"]))
    conn.executemany(
        "INSERT OR REPLACE INTO fact_classifications VALUES(?,?,?,?,?,?,?,?)", out)
    conn.commit()
    return len(out)

def dual_read(conn, version, domain=None, kind=None, limit=20):
    """Read facts through the classification layer, pinned to `version`."""
    q = ("SELECT f.id, f.content, f.category, f.source, f.importance, f.created_at, "
         "fc.domain, fc.kind, fc.entity_type, fc.epistemic_status, fc.sensitivity, fc.temporal_scope "
         "FROM fact_classifications fc JOIN facts f ON f.id = fc.fact_id "
         "WHERE fc.version = ?")
    args = [version]
    if domain: q += " AND fc.domain = ?"; args.append(domain)
    if kind: q += " AND fc.kind = ?"; args.append(kind)
    q += " ORDER BY f.importance DESC, f.created_at DESC LIMIT ?"; args.append(limit)
    cols = ["id", "content", "category", "source", "importance", "created_at",
            "domain", "kind", "entity_type", "epistemic_status", "sensitivity", "temporal_scope"]
    return [dict(zip(cols, r)) for r in conn.execute(q, args).fetchall()]

def distribution(conn, version):
    d = {}
    for col in ("domain", "kind", "entity_type", "epistemic_status", "sensitivity", "temporal_scope"):
        d[col] = conn.execute(
            f"SELECT {col}, COUNT(*) FROM fact_classifications WHERE version=? GROUP BY {col} ORDER BY 2 DESC",
            (version,)).fetchall()
    return d

if __name__ == "__main__":
    import argparse, json
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("cmd", choices=["classify", "dual-read", "distribution"])
    ap.add_argument("--note", default="")
    ap.add_argument("--version", default=None)
    ap.add_argument("--domain", default=None)
    ap.add_argument("--kind", default=None)
    ap.add_argument("--limit", type=int, default=20)
    a = ap.parse_args()
    conn = sqlite3.connect(a.db)
    if a.cmd == "classify":
        v = a.version or create_version(conn, a.note)
        print(json.dumps({"version": v, "classified": classify(conn, v)}))
    elif a.cmd == "dual-read":
        print(json.dumps(dual_read(conn, a.version, a.domain, a.kind, a.limit), indent=1, ensure_ascii=False))
    else:
        print(json.dumps(distribution(conn, a.version), indent=1))
