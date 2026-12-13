#!/usr/bin/env python3
"""UMEM Apex v4 — user-model layer (Wave-2 Agent 22 design).

A structured layer ABOVE flat facts: goals, goal events, preferences,
patterns and open loops. Facts stay the source of truth; every row here
carries the fact id(s) it was extracted from, and every extracted value
is a VERBATIM quote of its source fact — nothing is paraphrased and no
business number is ever invented by this layer.

Epistemic tiers (enforced in code, not by convention):
  stated   — Alice said it himself (directive/rule facts). May drive behaviour.
  observed — promoted only from >= 3 independent episodes (distinct source
             files). May inform, labelled with its evidence.
  inferred — model guess. Confidence hard-capped at 0.6, value carries a
             'claimed:' label, and it must NEVER drive behaviour
             (drives_behaviour() returns False for it, always).

Stdlib only. Read/write functions take a caller-passed sqlite connection;
this module never opens the live DB itself.
"""
import json, re, sqlite3, uuid
from datetime import datetime, timezone

TIERS = ("stated", "observed", "inferred")
INFERRED_CONF_CAP = 0.6
OBSERVED_MIN_EPISODES = 3

DDL = """
CREATE TABLE IF NOT EXISTS goals(
  id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT DEFAULT 'active',
  created_from_fact TEXT, created_at TEXT);
CREATE TABLE IF NOT EXISTS goal_events(
  id TEXT PRIMARY KEY, goal_id TEXT, ts TEXT, kind TEXT, detail TEXT, fact_id TEXT);
CREATE TABLE IF NOT EXISTS preferences(
  id TEXT PRIMARY KEY, subject TEXT, attribute TEXT, value TEXT,
  tier TEXT CHECK(tier IN ('stated','observed','inferred')),
  confidence REAL, evidence_fact_ids TEXT, updated_at TEXT);
CREATE TABLE IF NOT EXISTS patterns(
  id TEXT PRIMARY KEY, description TEXT, episodes INTEGER DEFAULT 0,
  evidence_fact_ids TEXT, tier TEXT CHECK(tier IN ('stated','observed','inferred')),
  updated_at TEXT);
CREATE TABLE IF NOT EXISTS open_loops(
  id TEXT PRIMARY KEY, title TEXT, detail TEXT,
  status TEXT DEFAULT 'open' CHECK(status IN ('open','done','stale')),
  last_fact_id TEXT, updated_at TEXT);
CREATE INDEX IF NOT EXISTS idx_goal_events_goal ON goal_events(goal_id);
CREATE INDEX IF NOT EXISTS idx_prefs_subject ON preferences(subject, attribute);
"""

def now_iso():
    return datetime.now(timezone.utc).isoformat()

def ensure_schema(conn):
    conn.executescript(DDL); conn.commit()

def drives_behaviour(tier):
    """Only stated facts may drive behaviour. Observed informs; inferred never."""
    return tier == "stated"

def _cap(tier, confidence, n_evidence):
    """Tier arithmetic: inferred capped at 0.6; observed requires >=3 episodes,
    otherwise it is demoted to inferred (and capped)."""
    if tier == "inferred":
        return "inferred", min(float(confidence), INFERRED_CONF_CAP)
    if tier == "observed" and n_evidence < OBSERVED_MIN_EPISODES:
        return "inferred", min(float(confidence), INFERRED_CONF_CAP)
    return tier, float(confidence)

def add_preference(conn, subject, attribute, value, tier, confidence, evidence_fact_ids):
    tier, confidence = _cap(tier, confidence, len(evidence_fact_ids))
    if tier == "inferred" and not str(value).startswith("claimed:"):
        value = "claimed: " + str(value)
    pid = str(uuid.uuid4())
    conn.execute("INSERT INTO preferences VALUES(?,?,?,?,?,?,?,?)",
                 (pid, subject, attribute, value, tier, confidence,
                  json.dumps(list(evidence_fact_ids)), now_iso()))
    conn.commit()
    return pid

def add_open_loop(conn, title, detail, last_fact_id, status="open"):
    lid = str(uuid.uuid4())
    conn.execute("INSERT INTO open_loops VALUES(?,?,?,?,?,?)",
                 (lid, title, detail, status, last_fact_id, now_iso()))
    conn.commit()
    return lid

def log_goal_event(conn, goal_id, kind, detail, fact_id):
    if fact_id and conn.execute(
            "SELECT 1 FROM goal_events WHERE goal_id=? AND kind=? AND fact_id=?",
            (goal_id, kind, fact_id)).fetchone():
        return None  # already logged — seeding stays idempotent
    eid = str(uuid.uuid4())
    conn.execute("INSERT INTO goal_events VALUES(?,?,?,?,?,?)",
                 (eid, goal_id, now_iso(), kind, detail, fact_id))
    conn.commit()
    return eid

# ---------------------------------------------------------------- seeding
_SLUG_RX = re.compile(r'^Goal slug:\s*(\S+)')
_STATUS_RX = re.compile(r'(?i)^\s*(?:status|state)\s*[:\-]\s*(.+)$')
_DIRECTIVE_WORDS = ("directive", "rule", "always", "never")
_LOOP_WORDS = ("pending", "blocked", "waiting", "todo", "open:")

def seed_from_sources(conn):
    """Deterministic, conservative extraction from the fact store.
    - goals: category='goal' facts (per-line GOAL.md ingest). Goals are keyed
      by their 'Goal slug:' fact; '#L1' title facts are paired to a slug by
      token overlap (>=60% of slug tokens, unique best) and replace the
      provisional slug-derived title. Pairing is order-independent because
      ingest dedup breaks per-file line consecutiveness in the fact store.
    - preferences: category='core-memory' facts containing directive/rule/
      always/never -> tier='stated', subject='user', attribute='standing-rule',
      value = the fact content VERBATIM, evidence = [fact id].
    - open_loops: goal facts containing pending/blocked/waiting/todo ->
      open loop quoting the fact verbatim, last_fact_id set.
    Idempotent: existing rows (matched on created_from_fact / evidence) are
    not duplicated. Returns counts.
    """
    ensure_schema(conn)
    counts = {"goals": 0, "preferences": 0, "open_loops": 0, "goal_events": 0}
    have_goals = {r[0] for r in conn.execute("SELECT created_from_fact FROM goals")}
    have_prefs = set()
    for (ev,) in conn.execute("SELECT evidence_fact_ids FROM preferences"):
        have_prefs.update(json.loads(ev or "[]"))
    have_loops = {r[0] for r in conn.execute("SELECT last_fact_id FROM open_loops")}

    # ---- goals. NOTE: per-line ingest dedup means one file's lines are NOT
    # reliably consecutive in the fact store, so goals are keyed by their
    # 'Goal slug:' fact and titles are paired by token overlap, never by
    # walk order (order-based pairing demonstrably cross-attached slugs).
    rows = conn.execute(
        "SELECT id, content, source FROM facts WHERE category='goal' AND status='active' "
        "ORDER BY rowid").fetchall()
    fact2goal = {r[1]: r[0] for r in conn.execute("SELECT id, created_from_fact FROM goals")}
    slug_facts, title_facts, other = [], [], []
    for fid, content, source in rows:
        text = (content or "").strip()
        m = _SLUG_RX.match(text)
        if m: slug_facts.append((m.group(1), fid, text))
        elif source and source.endswith("#L1"): title_facts.append((fid, text))
        else: other.append((fid, text))

    def slug_tokens(slug): return {t for t in slug.split("-") if len(t) >= 3}
    def title_tokens(title): return {t for t in re.findall(r'[a-z0-9]+', title.lower()) if len(t) >= 3}

    slug2goal = {}
    for slug, fid, text in slug_facts:
        if fid in fact2goal:
            slug2goal[slug] = fact2goal[fid]; continue
        gid = str(uuid.uuid4())
        conn.execute("INSERT INTO goals VALUES(?,?,?,?,?)",
                     (gid, slug.replace("-", " ").strip(), "active", fid, now_iso()))
        if log_goal_event(conn, gid, "seeded", text, fid): counts["goal_events"] += 1
        if log_goal_event(conn, gid, "slug", text, fid): counts["goal_events"] += 1
        counts["goals"] += 1; fact2goal[fid] = gid; slug2goal[slug] = gid
    # pair each title fact to the best-overlapping slug goal (unique best, >=60%)
    used_titles = set()
    for fid, text in title_facts:
        title = text.lstrip("# ").strip() or text
        tt = title_tokens(title)
        best, best_score = None, 0.0
        for slug, gid in slug2goal.items():
            st = slug_tokens(slug)
            if not st: continue
            score = len(st & tt) / len(st)
            if score > best_score: best, best_score = (slug, gid), score
        if best and best_score >= 0.6:
            gid = best[1]
            conn.execute("UPDATE goals SET title=? WHERE id=?", (title, gid))
            if log_goal_event(conn, gid, "title", text, fid): counts["goal_events"] += 1
            used_titles.add(fid)
    for fid, text in title_facts:
        if fid in used_titles or fid in fact2goal: continue
        title = text.lstrip("# ").strip() or text
        gid = str(uuid.uuid4())
        conn.execute("INSERT INTO goals VALUES(?,?,?,?,?)",
                     (gid, title, "active", fid, now_iso()))
        if log_goal_event(conn, gid, "seeded", text, fid): counts["goal_events"] += 1
        counts["goals"] += 1; fact2goal[fid] = gid
    # remaining lines: status lines attach only on a strong token match to a
    # goal title/slug; loop lines become open loops (no goal link needed)
    goal_keys = []
    for slug, gid in slug2goal.items():
        goal_keys.append((gid, slug_tokens(slug)))
    for gid, title in conn.execute("SELECT id, title FROM goals"):
        goal_keys.append((gid, title_tokens(title)))
    for fid, text in other:
        low = text.lower()
        ms = _STATUS_RX.match(text)
        if ms:
            tt = title_tokens(text)
            scored = sorted(((len(k & tt), gid) for gid, k in goal_keys), reverse=True)
            if scored and scored[0][0] >= 2:
                gid = scored[0][1]
                conn.execute("UPDATE goals SET status=? WHERE id=?",
                             (ms.group(1).strip()[:40], gid))
                if log_goal_event(conn, gid, "status", text, fid): counts["goal_events"] += 1
            continue
        if any(w in low for w in _LOOP_WORDS) and len(text) >= 20 and fid not in have_loops:
            add_open_loop(conn, text[:110], text, fid)
            counts["open_loops"] += 1; have_loops.add(fid)

    # ---- preferences from stated directives
    for fid, content in conn.execute(
            "SELECT id, content FROM facts WHERE category='core-memory' AND status='active' "
            "ORDER BY rowid"):
        low = (content or "").lower()
        if any(w in low for w in _DIRECTIVE_WORDS) and fid not in have_prefs:
            add_preference(conn, "user", "standing-rule", content, "stated", 1.0, [fid])
            counts["preferences"] += 1; have_prefs.add(fid)
    conn.commit()
    return counts

# ---------------------------------------------------------------- patterns
def _person_tokens(conn):
    """Person name tokens derived from people-detail source filenames
    (e.g. 'karl-example.md' -> {'karl','example', full name})."""
    persons = {}
    for (src,) in conn.execute(
            "SELECT DISTINCT source FROM facts WHERE category='people-detail'"):
        if not src: continue
        fname = src.split("#")[0]
        if not fname.endswith(".md"): continue
        slug = fname[:-3]
        parts = [p for p in slug.split("-") if len(p) >= 4]
        if not parts: continue
        persons[slug] = {"name": slug.replace("-", " "), "tokens": set(parts)}
    return persons

def promote_patterns(conn):
    """Group episodic facts by (person-entity, category). A person whose name
    tokens appear in facts from >= 3 DISTINCT daily files (distinct source
    filenames) within one category yields an 'observed' pattern candidate.
    Evidence = the fact ids (capped list); episodes = distinct-file count.
    Idempotent on description. Returns number created.
    """
    ensure_schema(conn)
    persons = _person_tokens(conn)
    have = {r[0] for r in conn.execute("SELECT description FROM patterns")}
    rows = conn.execute(
        "SELECT id, content, source, category FROM facts "
        "WHERE category LIKE 'episodic%' AND status='active'").fetchall()
    created = 0
    for slug, info in persons.items():
        by_cat = {}
        for fid, content, source, cat in rows:
            low = (content or "").lower()
            if any(t in low for t in info["tokens"]):
                by_cat.setdefault(cat, {}).setdefault(source.split("#")[0], []).append(fid)
        for cat, files in by_cat.items():
            if len(files) >= OBSERVED_MIN_EPISODES:
                desc = (f"{info['name']} appears in {cat} facts across "
                        f"{len(files)} distinct daily files")
                if desc in have: continue
                evidence = [fid for fids in files.values() for fid in fids[:2]][:20]
                conn.execute("INSERT INTO patterns VALUES(?,?,?,?,?,?)",
                             (str(uuid.uuid4()), desc, len(files),
                              json.dumps(evidence), "observed", now_iso()))
                created += 1; have.add(desc)
    conn.commit()
    return created

# ---------------------------------------------------------------- recall
_STOP = {"the", "a", "an", "of", "for", "to", "in", "on", "and", "did", "we", "i"}
def _tokens(s):
    return {t for t in re.findall(r'[a-z0-9][a-z0-9-]*', (s or "").lower())
            if len(t) >= 3 and t not in _STOP}

def _days_since(ts):
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
        if dt.tzinfo is None: dt = dt.replace(tzinfo=timezone.utc)
        return round((datetime.now(timezone.utc) - dt).total_seconds() / 86400, 1)
    except Exception:
        return None

def where_left_off(conn, topic):
    """Latest recorded state for a topic from goal_events + open_loops
    (goal titles included). Returns a dict; when nothing matches it says
    plainly {'found': False, 'message': 'no record'} — never a guess.
    """
    ensure_schema(conn)
    qt = _tokens(topic)
    if not qt:
        return {"found": False, "topic": topic, "message": "no record"}
    cands = []
    goals = {r[0]: r[1] for r in conn.execute("SELECT id, title FROM goals")}
    for gid, ts, kind, detail, fid in conn.execute(
            "SELECT goal_id, ts, kind, detail, fact_id FROM goal_events"):
        score = len(qt & _tokens((goals.get(gid, "") + " " + (detail or ""))))
        if score: cands.append((score, ts, "goal_event", goals.get(gid), detail, fid))
    for lid, title, detail, status, fid, upd in conn.execute(
            "SELECT id, title, detail, status, last_fact_id, updated_at FROM open_loops"):
        score = len(qt & _tokens((title or "") + " " + (detail or "")))
        if score: cands.append((score, upd, "open_loop:" + status, title, detail, fid))
    if not cands:
        return {"found": False, "topic": topic, "message": "no record"}
    cands.sort(key=lambda c: (c[0], str(c[1])), reverse=True)
    score, ts, kind, title, detail, fid = cands[0]
    stale_days = _days_since(ts)
    return {"found": True, "topic": topic, "kind": kind, "title": title,
            "detail": detail, "fact_id": fid, "updated_at": ts,
            "staleness_days": stale_days,
            "stale": (stale_days is not None and stale_days > 14),
            "matches": len(cands)}

def status(conn):
    ensure_schema(conn)
    out = {}
    for t in ("goals", "goal_events", "preferences", "patterns", "open_loops"):
        out[t] = conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
    out["preferences_by_tier"] = dict(conn.execute(
        "SELECT tier, COUNT(*) FROM preferences GROUP BY tier").fetchall())
    out["open_loops_open"] = conn.execute(
        "SELECT COUNT(*) FROM open_loops WHERE status='open'").fetchone()[0]
    return out

if __name__ == "__main__":
    import sys
    print("usermodel.py — import and call ensure_schema/seed_from_sources/"
          "promote_patterns/where_left_off with a sqlite connection.")
    sys.exit(0)
