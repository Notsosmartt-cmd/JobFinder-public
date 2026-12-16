"""Posting snapshots, stored once and compressed with xz."""
from __future__ import annotations

import atexit
import hashlib
import json
import lzma
import os
import queue as _queue
import re
import shutil
import sqlite3
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LEGACY_DIR = ROOT / "logs" / "snapshots"          # run._snapshot's plain files (last page only)

MANIFEST_PRESET = 9 | lzma.PRESET_EXTREME
BLOB_PRESET = 6
BIG_BLOB = 256 * 1024                             # bytes: a blob at least this large gets BLOB_PRESET


def root() -> Path:
    return Path(os.environ.get("JF_REPLAYS_DIR") or (ROOT / "logs" / "replays"))


def blob_path(h: str) -> Path:
    return root() / "blobs" / h[:2] / f"{h}.xz"


def manifest_path(snapshot_id: str) -> Path:
    return root() / "snapshots" / f"{snapshot_id}.json.xz"


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def has_blob(h: str) -> bool:
    return blob_path(h).exists()


def put_blob(data: bytes) -> tuple[str, int]:
    """Store bytes once; returns (hash, bytes on disk). A blob already stored costs a hash and a file check."""
    h = digest(data)
    p = blob_path(h)
    if p.exists():
        return h, p.stat().st_size
    p.parent.mkdir(parents=True, exist_ok=True)
    packed = lzma.compress(data, preset=BLOB_PRESET if len(data) >= BIG_BLOB else MANIFEST_PRESET)
    tmp = p.with_suffix(f".tmp{threading.get_ident()}")
    tmp.write_bytes(packed)
    os.replace(tmp, p)
    return h, len(packed)


def get_blob(h: str) -> bytes | None:
    p = blob_path(h)
    if not p.exists():
        return None
    return lzma.decompress(p.read_bytes())


def write_manifest(manifest: dict) -> tuple[Path, int]:
    p = manifest_path(manifest["id"])
    p.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    packed = lzma.compress(raw, preset=MANIFEST_PRESET)
    tmp = p.with_suffix(".tmp")
    tmp.write_bytes(packed)
    os.replace(tmp, p)
    return p, len(packed)


def read_manifest(snapshot_id: str) -> dict:
    return json.loads(lzma.decompress(manifest_path(snapshot_id).read_bytes()).decode("utf-8"))


def new_id(company: str | None, when: float | None = None) -> str:
    when = when or time.time()
    slug = re.sub(r"[^A-Za-z0-9]+", "-", company or "x").strip("-")[:40] or "x"
    tail = digest(f"{when}{slug}{threading.get_ident()}{os.getpid()}".encode())[:6]
    return f"{time.strftime('%Y%m%d-%H%M%S', time.localtime(when))}-{slug}-{tail}"


# ---------------------------------------------------------------------------------------------------------------------
# index (jobs.db)
# ---------------------------------------------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
  id TEXT PRIMARY KEY, job_id TEXT, company TEXT, title TEXT, platform TEXT, url TEXT, mode TEXT, kind TEXT,
  outcome TEXT, reason TEXT, at INTEGER, pages INTEGER, requests INTEGER, bodies INTEGER, missing_bodies INTEGER,
  has_submit INTEGER, raw_bytes INTEGER, stored_bytes INTEGER, replay_score REAL, replay_outcome TEXT,
  replayed_at INTEGER);
CREATE INDEX IF NOT EXISTS snapshots_job ON snapshots(job_id);
CREATE INDEX IF NOT EXISTS snapshots_company ON snapshots(company);
CREATE TABLE IF NOT EXISTS snapshot_blobs (hash TEXT PRIMARY KEY, raw_bytes INTEGER, stored_bytes INTEGER, refs INTEGER);
CREATE TABLE IF NOT EXISTS snapshot_refs (snapshot_id TEXT, hash TEXT, PRIMARY KEY (snapshot_id, hash));
"""


def ensure_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    db.commit()


def _connect(db_path: str) -> sqlite3.Connection:
    db = sqlite3.connect(db_path, timeout=120)
    ensure_schema(db)
    return db


def manifest_hashes(manifest: dict) -> set[str]:
    """Every blob a manifest points to."""
    out = set()
    for r in manifest.get("requests") or []:
        for k in ("body", "post"):
            if r.get(k):
                out.add(r[k])
    for pg in [*(manifest.get("pages") or []), manifest.get("final") or {}]:
        for k in ("html", "mhtml", "shot", "text", "readout"):
            if pg.get(k):
                out.add(pg[k])
    return out


def index(db: sqlite3.Connection, manifest: dict, sizes: dict[str, tuple[int, int]], stored_manifest: int) -> None:
    """One row per snapshot; blob rows and references, so a prune knows what nothing uses."""
    hashes = manifest_hashes(manifest)
    raw = sum(sizes.get(h, (0, 0))[0] for h in hashes)
    stored = stored_manifest
    for h in hashes:
        r, s = sizes.get(h, (0, 0))
        if not r and not s:
            p = blob_path(h)
            s = p.stat().st_size if p.exists() else 0
        new = db.execute("INSERT OR IGNORE INTO snapshot_refs (snapshot_id, hash) VALUES (?, ?)",
                         (manifest["id"], h)).rowcount
        cur = db.execute("SELECT refs FROM snapshot_blobs WHERE hash = ?", (h,)).fetchone()
        if cur is None:
            db.execute("INSERT INTO snapshot_blobs (hash, raw_bytes, stored_bytes, refs) VALUES (?, ?, ?, 1)", (h, r, s))
            stored += s
        elif new:
            db.execute("UPDATE snapshot_blobs SET refs = refs + 1 WHERE hash = ?", (h,))
    job = manifest.get("job") or {}
    st = manifest.get("stats") or {}
    db.execute(
        "INSERT OR REPLACE INTO snapshots (id, job_id, company, title, platform, url, mode, kind, outcome, reason, at, "
        "pages, requests, bodies, missing_bodies, has_submit, raw_bytes, stored_bytes) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (manifest["id"], job.get("id"), job.get("company"), job.get("title"), job.get("platform"), job.get("url"),
         manifest.get("mode"), manifest.get("kind"), manifest.get("outcome"), (manifest.get("reason") or "")[:300],
         int(manifest.get("started_at") or time.time()), len(manifest.get("pages") or []),
         len(manifest.get("requests") or []), st.get("bodies", 0), st.get("missing_bodies", 0),
         1 if manifest.get("submit_seq") is not None else 0, raw, stored))
    db.commit()


def save(db_path: str, manifest: dict, blobs: dict[str, bytes]) -> str:
    """Store a snapshot: its new blobs, its manifest, its index row. Returns the id."""
    sizes: dict[str, tuple[int, int]] = {}
    for h, data in blobs.items():
        got, stored = put_blob(data)
        sizes[got] = (len(data), stored)
    _, stored_manifest = write_manifest(manifest)
    db = _connect(db_path)
    try:
        index(db, manifest, sizes, stored_manifest)
    finally:
        db.close()
    return manifest["id"]


def record_replay(db_path: str, snapshot_id: str, score: float, outcome: str) -> None:
    db = _connect(db_path)
    try:
        db.execute("UPDATE snapshots SET replay_score = ?, replay_outcome = ?, replayed_at = ? WHERE id = ?",
                   (score, outcome, int(time.time()), snapshot_id))
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------------------------------------------------------------
# background writer
# ---------------------------------------------------------------------------------------------------------------------

_Q: "_queue.Queue" = _queue.Queue()
_WORKER: threading.Thread | None = None
_LOCK = threading.Lock()
_ERRORS: list[str] = []


def _work() -> None:
    while True:
        item = _Q.get()
        try:
            if item is None:
                return
            db_path, manifest, blobs, done = item
            try:
                save(db_path, manifest, blobs)
            except Exception as e:  # noqa: BLE001 - a snapshot never stops a run
                _ERRORS.append(f"{manifest.get('id')}: {type(e).__name__}: {e}"[:300])
            if done:
                done(manifest["id"])
        finally:
            _Q.task_done()


def submit(db_path: str, manifest: dict, blobs: dict[str, bytes], done=None) -> str:
    """Queue a snapshot for the background writer and return its id at once."""
    global _WORKER
    with _LOCK:
        if _WORKER is None or not _WORKER.is_alive():
            _WORKER = threading.Thread(target=_work, name="snapstore-writer", daemon=True)
            _WORKER.start()
    _Q.put((db_path, manifest, blobs, done))
    return manifest["id"]


def flush(timeout: float = 600.0) -> bool:
    """Wait for queued snapshots to be written. True when the queue emptied in time."""
    end = time.time() + timeout
    while _Q.unfinished_tasks:
        if time.time() > end:
            return False
        time.sleep(0.1)
    return True


def errors() -> list[str]:
    return list(_ERRORS)


atexit.register(flush, 300.0)


# ---------------------------------------------------------------------------------------------------------------------
# lookup, open, stats, prune, migrate
# ---------------------------------------------------------------------------------------------------------------------

def find(db_path: str, company: str | None = None, outcome: str | None = None, platform: str | None = None,
         since: float | None = None, kind: str | None = None, job_id: str | None = None, limit: int = 50) -> list[dict]:
    db = _connect(db_path)
    try:
        db.row_factory = sqlite3.Row
        where, args = [], []
        if company:
            where.append("company LIKE ?")
            args.append(f"{company}%")
        if outcome:
            where.append("outcome = ?")
            args.append(outcome)
        if platform:
            where.append("platform = ?")
            args.append(platform)
        if since:
            where.append("at >= ?")
            args.append(int(since))
        if kind:
            where.append("kind = ?")
            args.append(kind)
        if job_id:
            where.append("job_id = ?")
            args.append(job_id)
        sql = "SELECT * FROM snapshots" + (" WHERE " + " AND ".join(where) if where else "") + " ORDER BY at DESC LIMIT ?"
        return [dict(r) for r in db.execute(sql, (*args, limit))]
    finally:
        db.close()


def open_snapshot(snapshot_id: str, dest: Path | None = None) -> Path:
    m = read_manifest(snapshot_id)
    dest = dest or (root() / "open" / snapshot_id)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    (dest / "manifest.json").write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")
    for i, pg in enumerate([*(m.get("pages") or []), *([m["final"]] if m.get("final") else [])], 1):
        name = f"page{i:02d}" if i <= len(m.get("pages") or []) else "final"
        for key, ext in (("html", "html"), ("mhtml", "mhtml"), ("text", "txt"), ("shot", "jpg"), ("readout", "json")):
            if pg.get(key):
                data = get_blob(pg[key])
                if data is not None:
                    (dest / f"{name}.{ext}").write_bytes(data)
    net = dest / "responses"
    net.mkdir()
    for r in m.get("requests") or []:
        if r.get("body"):
            data = get_blob(r["body"])
            if data is not None:
                tail = re.sub(r"[^A-Za-z0-9._-]+", "_", (r.get("url") or "").split("?")[0].rsplit("/", 1)[-1])[:60]
                (net / f"{r['seq']:04d}-{r.get('status')}-{tail or 'index'}").write_bytes(data)
    return dest


def stats(db_path: str) -> dict:
    db = _connect(db_path)
    try:
        n, kinds = db.execute("SELECT COUNT(*), GROUP_CONCAT(DISTINCT kind) FROM snapshots").fetchone()
        # what the snapshots hold, each counting its own copy of a shared file (what storing it once saves)
        raw = db.execute("SELECT COALESCE(SUM(b.raw_bytes), 0) FROM snapshot_refs r JOIN snapshot_blobs b "
                         "ON b.hash = r.hash").fetchone()[0]
        b, braw, bstored = db.execute("SELECT COUNT(*), COALESCE(SUM(raw_bytes), 0), COALESCE(SUM(stored_bytes), 0) "
                                      "FROM snapshot_blobs").fetchone()
        by = db.execute("SELECT kind, outcome, COUNT(*) FROM snapshots GROUP BY kind, outcome ORDER BY 3 DESC").fetchall()
    finally:
        db.close()
    manifests = sum(p.stat().st_size for p in (root() / "snapshots").glob("*.json.xz")) if (root() / "snapshots").exists() else 0
    return {"snapshots": n, "blobs": b, "raw_bytes_referenced": raw, "blob_raw_bytes": braw,
            "blob_stored_bytes": bstored, "manifest_bytes": manifests, "on_disk_bytes": bstored + manifests,
            "by_kind_outcome": by, "kinds": kinds}


def delete(db_path: str, snapshot_id: str) -> int:
    """Remove one snapshot and every blob nothing else uses. Returns bytes freed."""
    db = _connect(db_path)
    freed = 0
    try:
        hashes = [r[0] for r in db.execute("SELECT hash FROM snapshot_refs WHERE snapshot_id = ?", (snapshot_id,))]
        db.execute("DELETE FROM snapshot_refs WHERE snapshot_id = ?", (snapshot_id,))
        for h in hashes:
            db.execute("UPDATE snapshot_blobs SET refs = refs - 1 WHERE hash = ?", (h,))
            left = db.execute("SELECT refs FROM snapshot_blobs WHERE hash = ?", (h,)).fetchone()
            if left is not None and left[0] <= 0:
                p = blob_path(h)
                if p.exists():
                    freed += p.stat().st_size
                    p.unlink()
                db.execute("DELETE FROM snapshot_blobs WHERE hash = ?", (h,))
        db.execute("DELETE FROM snapshots WHERE id = ?", (snapshot_id,))
        db.commit()
    finally:
        db.close()
    mp = manifest_path(snapshot_id)
    if mp.exists():
        freed += mp.stat().st_size
        mp.unlink()
    return freed


_PRUNE_ORDER = "CASE WHEN outcome = 'submitted' THEN 0 WHEN outcome IN ('walked', 'already_applied', 'gone') THEN 1 " \
               "WHEN outcome IN ('failed', 'unconfirmed') THEN 3 ELSE 2 END, at"


def prune(db_path: str, max_bytes: int) -> list[str]:
    """Only when asked (there is no cap by default): delete snapshots until the store fits in max_bytes."""
    removed = []
    while stats(db_path)["on_disk_bytes"] > max_bytes:
        db = _connect(db_path)
        try:
            row = db.execute(f"SELECT id FROM snapshots ORDER BY {_PRUNE_ORDER} LIMIT 1").fetchone()
        finally:
            db.close()
        if not row:
            break
        delete(db_path, row[0])
        removed.append(row[0])
    return removed


_LEGACY_NAME = re.compile(r"^(?P<md>\d{4})-(?P<hms>\d{6})-(?P<rest>.+)$")
_LEGACY_OUTCOMES = ("failed-first-try", "needs-answers", "human-check", "failed", "signin", "captcha", "trap",
                    "walked", "unconfirmed", "check", "answers")


def migrate_legacy(db_path: str, older_than_days: float = 7.0, src: Path | None = None) -> int:
    """Move run._snapshot's plain files (text, HTML, field readout of the last page) into the store as `kind=page`
    snapshots, then delete the plain copies once the stored ones read back the same. Recent files stay a week, for
    the audit and anyone reading logs/snapshots/ by hand."""
    src = src or LEGACY_DIR
    if not src.exists():
        return 0
    groups: dict[str, list[Path]] = {}
    cutoff = time.time() - older_than_days * 86400
    for p in src.glob("*.*"):
        if p.suffix in (".txt", ".html", ".json") and p.stat().st_mtime < cutoff:
            groups.setdefault(p.stem, []).append(p)
    moved = 0
    for stem, files in sorted(groups.items()):
        m = _LEGACY_NAME.match(stem)
        rest = m["rest"] if m else stem
        outcome = next((o for o in _LEGACY_OUTCOMES if rest.endswith("-" + o)), "")
        company = rest[: -len(outcome) - 1] if outcome else rest
        when = min(f.stat().st_mtime for f in files)
        page: dict = {"n": 1}
        blobs: dict[str, bytes] = {}
        url = None
        for f in files:
            data = f.read_bytes()
            key = {".txt": "text", ".html": "html", ".json": "readout"}[f.suffix]
            if key == "text":
                url = data.split(b"\n", 1)[0].decode("utf-8", "replace").strip()
            h = digest(data)
            blobs[h] = data
            page[key if key != "readout" else "text_readout"] = h
        manifest = {"version": 1, "id": new_id(company.replace("-", " "), when), "kind": "page", "mode": "legacy",
                    "job": {"company": company.replace("-", " "), "url": url},
                    "outcome": outcome.replace("-", "_").replace("failed_first_try", "failed"),
                    "reason": "", "started_at": when, "ended_at": when, "requests": [], "pages": [], "final": page,
                    "legacy_name": stem, "stats": {}}
        if page.get("text_readout"):
            manifest["final"]["readout"] = page.pop("text_readout")
        save(db_path, manifest, blobs)
        if all(get_blob(h) == d for h, d in blobs.items()):
            for f in files:
                f.unlink()
            moved += 1
    return moved
