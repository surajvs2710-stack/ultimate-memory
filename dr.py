#!/usr/bin/env python3
"""UMEM Apex v3 — disaster-recovery toolkit (dr.py).

Stdlib only. Built on the Wave-1 DR findings:
  * NEVER tar/copy a live WAL-mode DB — snapshots go through the SQLite
    Online Backup API (consistent even while ingest is writing).
  * Integrity evidence must live OUTSIDE the DB it protects -> ANCHOR.log.
  * Restores are DRILLS into a scratch DB only. This module never opens
    the live DB for writing and never deletes anything.

Merkle root here is ORDER-INDEPENDENT (set root): fact hashes are sorted
lexicographically, then reduced pairwise (sha256 of concatenated hex,
odd leaf duplicated) — so two nodes holding the same fact SET compute
the same root regardless of chain/insertion order. This differs from
umem2.merkle() (chain-order root) on purpose: DR compares sets.

Chain spot check uses the v1 link formula:
  hash = sha256(f"{prev_hash}|{id}|{created_at}|{content}")
with chain order = ORDER BY rowid (NEVER created_at strings: timestamps mix
+00:00 and +05:30 offsets, so lexicographic order is not chain order —
2026-12-06 drill flagged two healthy facts on exactly that bug).
"""
import hashlib
import json
import re
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

ENGINE_VERSION = "dr.py/1.0 umem-apex-v3"
BASE = Path.home() / "workspace/ultimate-memory"
DEFAULT_DB = BASE / "data/umem.db"
DEFAULT_STAGING = BASE / "backups/staging"
ANCHOR_LOG = BASE / "backups/ANCHOR.log"
GENESIS = "GENESIS"


def _now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def merkle_root_sorted(hashes):
    """Order-independent set-Merkle root over fact hashes."""
    layer = sorted(hashes)
    if not layer:
        return "EMPTY"
    while len(layer) > 1:
        nxt = []
        for i in range(0, len(layer), 2):
            a = layer[i]
            b = layer[i + 1] if i + 1 < len(layer) else a
            nxt.append(hashlib.sha256(f"{a}{b}".encode()).hexdigest())
        layer = nxt
    return layer[0]


def _fact_stats(conn):
    n = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    hs = [r[0] for r in conn.execute("SELECT hash FROM facts")]
    return n, merkle_root_sorted(hs)


def _manifest_path(snapshot_path):
    return Path(str(snapshot_path) + ".manifest.json")


def _load_manifest(snapshot_path):
    mp = _manifest_path(snapshot_path)
    if mp.exists():
        return json.loads(mp.read_text())
    return None


# ---------------------------------------------------------------- snapshot
def snapshot(db_path=DEFAULT_DB, staging_dir=DEFAULT_STAGING):
    """Consistent snapshot of db_path via the Online Backup API.

    Writes staging_dir/umem-<ts>.db plus a <file>.manifest.json with
    {file, sha256, fact_count, merkle_root, integrity, engine_version, ts}.
    Never modifies or deletes any existing backup.
    """
    db_path = Path(db_path)
    staging_dir = Path(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = staging_dir / f"umem-{ts}.db"
    suffix = 1
    while out.exists():  # same-second collision: never overwrite
        out = staging_dir / f"umem-{ts}-{suffix}.db"
        suffix += 1

    src = sqlite3.connect(str(db_path))
    try:
        dst = sqlite3.connect(str(out))
        try:
            src.backup(dst)
            fact_count, root = _fact_stats(dst)
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()

    manifest = {
        "file": str(out),
        "sha256": _sha256_file(out),
        "fact_count": fact_count,
        "merkle_root": root,
        "integrity": integrity,
        "engine_version": ENGINE_VERSION,
        "ts": _now_iso(),
        "method": "sqlite-online-backup-api",
    }
    _manifest_path(out).write_text(json.dumps(manifest, indent=2))
    return manifest


# ------------------------------------------------------------------ verify
def verify_snapshot(path):
    """Open a snapshot read-only and check it against its manifest:
    file sha256, integrity_check, fact_count, recomputed Merkle root."""
    path = Path(path)
    man = _load_manifest(path)
    result = {"file": str(path), "manifest_found": man is not None, "checks": {}}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        fact_count, root = _fact_stats(conn)
    finally:
        conn.close()
    result["checks"]["integrity_check"] = integrity
    result["fact_count"] = fact_count
    result["merkle_root"] = root
    ok = integrity == "ok"
    if man:
        result["checks"]["sha256_match"] = _sha256_file(path) == man.get("sha256")
        result["checks"]["fact_count_match"] = fact_count == man.get("fact_count")
        result["checks"]["merkle_match"] = root == man.get("merkle_root")
        ok = ok and all(result["checks"].values())
    result["verdict"] = "PASS" if ok else "FAIL"
    return result


# ------------------------------------------------------------ restore drill
def _chain_window_check(conn, rows):
    """Recompute each sampled row's hash from its stored prev_hash and
    verify linkage to the previous row where the window is contiguous."""
    bad = []
    prev_hash = None
    for r in rows:
        expect = hashlib.sha256(
            f"{r['prev_hash']}|{r['id']}|{r['created_at']}|{r['content']}".encode()
        ).hexdigest()
        if expect != r["hash"]:
            bad.append(r["id"])
        if prev_hash is not None and r["prev_hash"] != prev_hash:
            bad.append(r["id"] + ":link")
        prev_hash = r["hash"]
    return bad


def restore_drill(snapshot_path, scratch_dir):
    """Restore a snapshot into a SCRATCH db and prove it: integrity,
    fact count + Merkle vs manifest, and a hash-chain spot check of the
    first and last 100 links. Never touches the live DB."""
    snapshot_path = Path(snapshot_path)
    scratch_dir = Path(scratch_dir)
    scratch_dir.mkdir(parents=True, exist_ok=True)
    drill_db = scratch_dir / "drill.db"
    shutil.copyfile(snapshot_path, drill_db)

    man = _load_manifest(snapshot_path)
    conn = sqlite3.connect(f"file:{drill_db}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        _, root = _fact_stats(conn)
        cols = "id,content,created_at,prev_hash,hash"
        first = conn.execute(
            f"SELECT {cols} FROM facts ORDER BY rowid LIMIT 100"
        ).fetchall()
        last = conn.execute(
            f"SELECT {cols} FROM facts ORDER BY rowid DESC LIMIT 100"
        ).fetchall()[::-1]
        bad_first = _chain_window_check(conn, first)
        bad_last = _chain_window_check(conn, last)
    finally:
        conn.close()

    checks = {
        "integrity_check": integrity,
        "chain_first100_bad": bad_first,
        "chain_last100_bad": bad_last,
        "links_checked": len(first) + len(last),
    }
    ok = integrity == "ok" and not bad_first and not bad_last
    if man:
        checks["fact_count_match"] = total == man.get("fact_count")
        checks["merkle_match"] = root == man.get("merkle_root")
        ok = ok and checks["fact_count_match"] and checks["merkle_match"]
    return {
        "snapshot": str(snapshot_path),
        "drill_db": str(drill_db),
        "fact_count": total,
        "merkle_root": root,
        "checks": checks,
        "verdict": "PASS" if ok else "FAIL",
    }


# ------------------------------------------------------------------ anchor
def anchor(path):
    """Append one evidence line for a snapshot to the EXTERNAL anchor log
    (backups/ANCHOR.log — outside the DB it protects). Append-only."""
    path = Path(path)
    man = _load_manifest(path)
    if man:
        entry = {
            "ts": _now_iso(),
            "file": man.get("file", str(path)),
            "sha256": man.get("sha256"),
            "merkle_root": man.get("merkle_root"),
            "fact_count": man.get("fact_count"),
        }
    else:  # no manifest: compute evidence directly, read-only
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            n, root = _fact_stats(conn)
        finally:
            conn.close()
        entry = {
            "ts": _now_iso(),
            "file": str(path),
            "sha256": _sha256_file(path),
            "merkle_root": root,
            "fact_count": n,
        }
    ANCHOR_LOG.parent.mkdir(parents=True, exist_ok=True)
    with open(ANCHOR_LOG, "a") as f:
        f.write(json.dumps(entry) + "\n")
    entry["anchor_log"] = str(ANCHOR_LOG)
    return entry


# --------------------------------------------------------------- retention
_NAME_TS = re.compile(r"(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})")


def _parse_ts(item):
    if isinstance(item, dict):
        raw = item.get("ts") or item.get("file", "")
        m = _NAME_TS.search(str(raw))
        if m:
            return datetime(*[int(x) for x in m.groups()])
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            return None
    m = _NAME_TS.search(str(item))
    if m:
        return datetime(*[int(x) for x in m.groups()])
    return None


def retention_plan(listing, now=None):
    """GFS classification ONLY — returns which files WOULD be kept /
    expired (daily 30, weekly 12, monthly 12). Deletes nothing.

    Keep rule: newest snapshot of its day within the last 30 days, OR
    newest of its ISO week within the last 12 weeks, OR newest of its
    month within the last 12 months, OR the newest file overall, OR any
    file whose timestamp cannot be parsed (fail-safe: keep).
    """
    now = now or datetime.now()
    items = []
    for it in listing:
        name = it.get("file") if isinstance(it, dict) else str(it)
        items.append((name, _parse_ts(it)))
    dated = [(n, t) for n, t in items if t is not None]
    undated = [n for n, t in items if t is None]

    def newest_per(keyfn, window_days):
        best = {}
        for n, t in dated:
            if (now - t).days >= window_days:
                continue
            k = keyfn(t)
            if k not in best or t > best[k][1]:
                best[k] = (n, t)
        return {n for n, _ in best.values()}

    keep = set(undated)
    keep |= newest_per(lambda t: (t.year, t.month, t.day), 30)          # daily 30
    keep |= newest_per(lambda t: (t.isocalendar()[0], t.isocalendar()[1]), 84)   # weekly 12
    keep |= newest_per(lambda t: (t.year, t.month), 366)                  # monthly 12
    if dated:
        keep.add(max(dated, key=lambda x: x[1])[0])                       # newest overall
    expire = [n for n, _ in dated if n not in keep]
    return {"keep": sorted(keep), "would_expire": sorted(expire), "policy": "GFS daily30/weekly12/monthly12 — classification only, nothing deleted"}


# --------------------------------------------------------------------- CLI
if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="UMEM Apex disaster-recovery toolkit")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("snapshot"); p.add_argument("--db", default=str(DEFAULT_DB)); p.add_argument("--staging", default=str(DEFAULT_STAGING))
    p = sub.add_parser("verify"); p.add_argument("path")
    p = sub.add_parser("drill"); p.add_argument("path"); p.add_argument("--scratch", default=str(BASE / "backups/drill"))
    p = sub.add_parser("anchor"); p.add_argument("path")
    p = sub.add_parser("retention"); p.add_argument("files", nargs="+")
    a = ap.parse_args()

    if a.cmd == "snapshot":
        print(json.dumps(snapshot(a.db, a.staging), indent=2))
    elif a.cmd == "verify":
        print(json.dumps(verify_snapshot(a.path), indent=2))
    elif a.cmd == "drill":
        print(json.dumps(restore_drill(a.path, a.scratch), indent=2))
    elif a.cmd == "anchor":
        print(json.dumps(anchor(a.path), indent=2))
    elif a.cmd == "retention":
        print(json.dumps(retention_plan(a.files), indent=2))
