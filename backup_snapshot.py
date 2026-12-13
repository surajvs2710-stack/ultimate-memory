import sqlite3, json, hashlib, datetime, pathlib
src=sqlite3.connect("data/umem.db")
ts=datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
out=f"./backups/staging/umem-{ts}.db"
dst=sqlite3.connect(out); src.backup(dst)
n=dst.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
ok=dst.execute("PRAGMA integrity_check").fetchone()[0]
dst.close(); src.close()
h=hashlib.sha256(pathlib.Path(out).read_bytes()).hexdigest()
man={"file":out,"sha256":h,"fact_count":n,"integrity":ok,"ts":ts,"method":"sqlite-online-backup-api"}
pathlib.Path(out+".manifest.json").write_text(json.dumps(man,indent=2))
print(json.dumps(man,indent=2))
