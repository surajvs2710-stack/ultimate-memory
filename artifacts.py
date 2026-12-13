#!/usr/bin/env python3
"""UMEM Apex v4 — multimodal artifact layer (Wave-2 Agent 14 design).

Three layers:
  1. BlobStore      — immutable, content-addressed bytes on disk (sha256 id,
                      dedup on re-put, prefix-sharded layout). Blobs are never
                      modified or deleted by this module.
  2. Artifact records — one row per blob in the `artifacts` table (kind, mime,
                      size, origin), plus `artifact_refs` linking artifacts to
                      UMEM facts.
  3. Derivations    — versioned extraction outputs (spreadsheet text, PDF text,
                      OCR, ASR, ...). Every derivation records method + version
                      so a better extractor tomorrow adds a NEW derivation row;
                      old ones are kept. Derived content is UNVERIFIED by
                      construction: it is never auto-promoted to a fact, and
                      search results carry the UNVERIFIED marker.

Extractors (stdlib + openpyxl / pdftotext only, each used only if present):
  spreadsheet -> openpyxl, values only (data_only=True), per-sheet text
  pdf         -> pdftotext CLI if installed, else derivation 'unsupported'
  text        -> UTF-8 decode
  image       -> tesseract CLI ONLY if installed, else 'ocr-unavailable'
  audio       -> whisper.cpp binary ONLY if present, else 'asr-unavailable'

NO facial recognition. No network. Nothing here writes to the UMEM facts table.
"""

import hashlib
import io
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import uuid
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
    _TZ = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    _TZ = timezone.utc


def _now_iso():
    return datetime.now(_TZ).isoformat()


# --------------------------------------------------------------------------
# 1. Blob store
# --------------------------------------------------------------------------

class BlobStore:
    """Immutable content-addressed store. Layout: <dir>/<ab>/<cd>/<sha256>."""

    def __init__(self, directory):
        self.dir = os.path.abspath(directory)
        os.makedirs(self.dir, exist_ok=True)

    def _path(self, blob_id):
        return os.path.join(self.dir, blob_id[:2], blob_id[2:4], blob_id)

    def put(self, data: bytes) -> str:
        """Store bytes, return sha256 id. Re-put of identical bytes dedups."""
        if not isinstance(data, (bytes, bytearray)):
            raise TypeError("BlobStore.put expects bytes")
        blob_id = hashlib.sha256(bytes(data)).hexdigest()
        path = self._path(blob_id)
        if not os.path.exists(path):
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp = path + ".tmp-" + uuid.uuid4().hex[:8]
            with open(tmp, "wb") as f:
                f.write(bytes(data))
            os.replace(tmp, path)  # atomic; blobs are immutable once placed
        return blob_id

    def get(self, blob_id: str) -> bytes:
        with open(self._path(blob_id), "rb") as f:
            return f.read()

    def exists(self, blob_id: str) -> bool:
        return os.path.exists(self._path(blob_id))

    def path(self, blob_id: str) -> str:
        return self._path(blob_id)


# --------------------------------------------------------------------------
# 2. Schema + artifact records
# --------------------------------------------------------------------------

DDL = """
CREATE TABLE IF NOT EXISTS artifacts(
  id TEXT PRIMARY KEY,               -- sha256 of the blob
  kind TEXT NOT NULL,                -- image|spreadsheet|pdf|audio|text
  mime TEXT,
  bytes INTEGER NOT NULL,
  created_at TEXT NOT NULL,
  origin TEXT
);
CREATE TABLE IF NOT EXISTS artifact_refs(
  artifact_id TEXT NOT NULL,
  fact_id TEXT NOT NULL,
  relation TEXT NOT NULL,            -- e.g. 'source-of', 'photo-of', 'scan-of'
  PRIMARY KEY(artifact_id, fact_id, relation)
);
CREATE TABLE IF NOT EXISTS derivations(
  id TEXT PRIMARY KEY,
  artifact_id TEXT NOT NULL,
  method TEXT NOT NULL,              -- 'openpyxl' | 'pdftotext' | 'decode-utf8'
                                     -- | 'tesseract' | 'ocr-unavailable'
                                     -- | 'whisper.cpp' | 'asr-unavailable'
                                     -- | 'unsupported'
  version TEXT,
  text TEXT NOT NULL DEFAULT '',
  confidence REAL NOT NULL DEFAULT 0.0,  -- extraction confidence; derived
                                         -- content is UNVERIFIED regardless
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deriv_art ON derivations(artifact_id);
CREATE INDEX IF NOT EXISTS idx_refs_fact ON artifact_refs(fact_id);
"""

_KIND_BY_EXT = {
    ".xlsx": "spreadsheet", ".xlsm": "spreadsheet",
    ".pdf": "pdf",
    ".png": "image", ".jpg": "image", ".jpeg": "image", ".webp": "image",
    ".gif": "image", ".bmp": "image", ".tif": "image", ".tiff": "image",
    ".wav": "audio", ".mp3": "audio", ".m4a": "audio", ".ogg": "audio",
    ".txt": "text", ".md": "text", ".csv": "text", ".json": "text",
    ".log": "text",
}

_MIME_BY_KIND = {
    "spreadsheet": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pdf": "application/pdf",
    "image": "image/png",
    "audio": "audio/wav",
    "text": "text/plain",
}


def detect_kind(data: bytes, filename: str = "", mime: str = "") -> str:
    """Best-effort kind from magic bytes, then extension, then mime."""
    if data[:4] == b"%PDF":
        return "pdf"
    if data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff":
        return "image"
    if data[:4] == b"PK\x03\x04":  # zip container: xlsx/docx — treat as spreadsheet per UMEM use
        return "spreadsheet"
    if data[:4] in (b"RIFF", b"OggS") or data[:3] == b"ID3":
        return "audio"
    ext = os.path.splitext(filename or "")[1].lower()
    if ext in _KIND_BY_EXT:
        return _KIND_BY_EXT[ext]
    if mime:
        if "spreadsheet" in mime or "excel" in mime:
            return "spreadsheet"
        if mime == "application/pdf":
            return "pdf"
        if mime.startswith("image/"):
            return "image"
        if mime.startswith("audio/"):
            return "audio"
        if mime.startswith("text/"):
            return "text"
    try:
        data[:4096].decode("utf-8")
        return "text"
    except UnicodeDecodeError:
        return "text"


def ensure_schema(conn: sqlite3.Connection):
    conn.executescript(DDL)
    conn.commit()


def register_artifact(conn, store: BlobStore, data: bytes, kind: str = None,
                      mime: str = "", origin: str = "", filename: str = "") -> str:
    """Put bytes in the blob store and record the artifact. Returns sha256 id.
    Idempotent: re-registering the same bytes returns the same id, one row."""
    ensure_schema(conn)
    blob_id = store.put(data)
    kind = kind or detect_kind(data, filename=filename, mime=mime)
    mime = mime or _MIME_BY_KIND.get(kind, "application/octet-stream")
    conn.execute(
        "INSERT OR IGNORE INTO artifacts(id,kind,mime,bytes,created_at,origin)"
        " VALUES(?,?,?,?,?,?)",
        (blob_id, kind, mime, len(data), _now_iso(), origin))
    conn.commit()
    return blob_id


def link_to_fact(conn, artifact_id: str, fact_id: str, relation: str):
    """Link an artifact to a UMEM fact (e.g. relation='source-of')."""
    ensure_schema(conn)
    conn.execute(
        "INSERT OR IGNORE INTO artifact_refs(artifact_id,fact_id,relation)"
        " VALUES(?,?,?)", (artifact_id, fact_id, relation))
    conn.commit()


# --------------------------------------------------------------------------
# 3. Extraction -> versioned derivations (all output UNVERIFIED)
# --------------------------------------------------------------------------

def _store_derivation(conn, artifact_id, method, version, text, confidence):
    """Insert a derivation unless an identical method+version one exists."""
    row = conn.execute(
        "SELECT id FROM derivations WHERE artifact_id=? AND method=? AND version=?",
        (artifact_id, method, version)).fetchone()
    if row:
        return row[0]
    did = uuid.uuid4().hex
    conn.execute(
        "INSERT INTO derivations(id,artifact_id,method,version,text,confidence,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (did, artifact_id, method, version, text, confidence, _now_iso()))
    conn.commit()
    return did


def _extract_spreadsheet(data: bytes):
    import openpyxl  # guaranteed by caller check
    # ExamplePortal exports misreport sheet dimensions: read_only mode trusts the
    # declared bounds and yields headers only (verified in the Wave-4 pilot —
    # the sheet XML holds megabytes of data). Default mode reads the real
    # rows; fall back to read_only only if the default load fails.
    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True)
    except Exception:
        wb = openpyxl.load_workbook(io.BytesIO(data), data_only=True, read_only=True)
    parts = []
    for ws in wb.worksheets:
        lines = [f"## Sheet: {ws.title}"]
        for row in ws.iter_rows(values_only=True):
            cells = ["" if c is None else str(c) for c in row]
            if any(cells):
                lines.append("\t".join(cells))
        parts.append("\n".join(lines))
    wb.close()
    return "\n\n".join(parts)


def _extract_pdf(data: bytes):
    exe = shutil.which("pdftotext")
    if not exe:
        return None
    ver = ""
    try:
        ver = subprocess.run([exe, "-v"], capture_output=True, text=True,
                             timeout=10).stderr.strip().splitlines()[0]
    except Exception:
        pass
    with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tf:
        tf.write(data)
        tmp = tf.name
    try:
        out = subprocess.run([exe, "-layout", tmp, "-"], capture_output=True,
                             text=True, timeout=60)
        return (out.stdout or ""), ver
    finally:
        os.unlink(tmp)


def _extract_image_ocr(data: bytes):
    exe = shutil.which("tesseract")
    if not exe:
        return None
    ver = ""
    try:
        ver = subprocess.run([exe, "--version"], capture_output=True, text=True,
                             timeout=10).stdout.strip().splitlines()[0]
    except Exception:
        pass
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tf:
        tf.write(data)
        tmp = tf.name
    try:
        out = subprocess.run([exe, tmp, "stdout"], capture_output=True,
                             text=True, timeout=60)
        return (out.stdout or ""), ver
    finally:
        os.unlink(tmp)


_WHISPER_NAMES = ("whisper-cpp", "whisper.cpp", "whisper-cli", "main")


def _extract_audio_asr(store_path: str):
    exe = None
    for name in _WHISPER_NAMES:
        exe = shutil.which(name)
        if exe:
            break
    if not exe:
        return None
    out = subprocess.run([exe, "-f", store_path, "-nt"], capture_output=True,
                         text=True, timeout=300)
    return (out.stdout or ""), os.path.basename(exe)


def extract(conn, store: BlobStore, artifact_id: str):
    """Run the extractor for an artifact's kind; store derivation(s).
    Returns list of derivation ids created/found. Every derivation is a
    versioned record; derived text is UNVERIFIED and never promoted here."""
    ensure_schema(conn)
    row = conn.execute("SELECT kind FROM artifacts WHERE id=?",
                       (artifact_id,)).fetchone()
    if not row:
        raise KeyError(f"unknown artifact {artifact_id}")
    kind = row[0]
    data = store.get(artifact_id)
    made = []

    if kind == "spreadsheet":
        try:
            import openpyxl
            text = _extract_spreadsheet(data)
            made.append(_store_derivation(conn, artifact_id, "openpyxl",
                                          openpyxl.__version__, text, 1.0))
        except ImportError:
            made.append(_store_derivation(conn, artifact_id, "unsupported",
                                          "", "openpyxl not installed", 0.0))
    elif kind == "pdf":
        res = _extract_pdf(data)
        if res is None:
            made.append(_store_derivation(conn, artifact_id, "unsupported",
                                          "", "pdftotext not installed", 0.0))
        else:
            text, ver = res
            made.append(_store_derivation(conn, artifact_id, "pdftotext",
                                          ver, text, 1.0))
    elif kind == "text":
        text = data.decode("utf-8", errors="replace")
        made.append(_store_derivation(conn, artifact_id, "decode-utf8",
                                      "1", text, 1.0))
    elif kind == "image":
        res = _extract_image_ocr(data)
        if res is None:
            made.append(_store_derivation(conn, artifact_id, "ocr-unavailable",
                                          "", "", 0.0))
        else:
            text, ver = res
            made.append(_store_derivation(conn, artifact_id, "tesseract",
                                          ver, text, 0.7))
    elif kind == "audio":
        res = _extract_audio_asr(store.path(artifact_id))
        if res is None:
            made.append(_store_derivation(conn, artifact_id, "asr-unavailable",
                                          "", "", 0.0))
        else:
            text, ver = res
            made.append(_store_derivation(conn, artifact_id, "whisper.cpp",
                                          ver, text, 0.7))
    else:
        made.append(_store_derivation(conn, artifact_id, "unsupported",
                                      "", f"no extractor for kind={kind}", 0.0))
    return made


# --------------------------------------------------------------------------
# 4. Search over derivations — results are ALWAYS marked UNVERIFIED
# --------------------------------------------------------------------------

_TOKEN_RX = re.compile(r"[a-z0-9][a-z0-9._-]*")


def _tokens(s: str):
    return [t for t in _TOKEN_RX.findall((s or "").lower()) if len(t) > 1]


def search_derivations(conn, query: str, limit: int = 10):
    """Token match over derivation text. Returns a list of dicts:
    {artifact_id, derivation_id, method, version, snippet, score,
     unverified: True, marker: 'UNVERIFIED'}.
    Derived text (incl. any numbers in it) is UNVERIFIED — never cite it as a
    fact without independent confirmation against the source artifact."""
    ensure_schema(conn)
    qtoks = set(_tokens(query))
    if not qtoks:
        return []
    results = []
    for did, aid, method, version, text, conf in conn.execute(
            "SELECT id, artifact_id, method, version, text, confidence"
            " FROM derivations WHERE text != ''"):
        low = text.lower()
        hits = {t: low.count(t) for t in qtoks if t in low}
        if not hits:
            continue
        score = sum(hits.values())
        first = min(low.index(t) for t in hits)
        start = max(0, first - 60)
        snippet = text[start:first + 120].replace("\n", " ").strip()
        results.append({
            "artifact_id": aid,
            "derivation_id": did,
            "method": method,
            "version": version,
            "confidence": conf,
            "score": score,
            "snippet": snippet,
            "unverified": True,
            "marker": "UNVERIFIED",
        })
    results.sort(key=lambda r: -r["score"])
    return results[:limit]


if __name__ == "__main__":
    import sys
    print("artifacts.py — import and use BlobStore/register_artifact/extract/"
          "search_derivations. Args:", sys.argv[1:])
