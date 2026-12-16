from __future__ import annotations

import json
import time
from urllib.parse import urlparse

SCHEMA = """
CREATE TABLE IF NOT EXISTS apply_queue (
  job_id     TEXT PRIMARY KEY,
  url        TEXT,
  host       TEXT,
  company    TEXT,
  title      TEXT,
  state      TEXT NOT NULL,
  reason     TEXT,
  detail     TEXT,
  tries      INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS site_flags (
  host        TEXT PRIMARY KEY,
  captcha     INTEGER NOT NULL DEFAULT 0,
  human_check INTEGER NOT NULL DEFAULT 0,
  last_at     INTEGER
);
"""
WAITING = ("captcha", "human_check", "trap", "needs_answers", "signin")
DONE = ("submitted", "no_bots", "gone", "ineligible")


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


def host(url: str) -> str:
    return (urlparse(url or "").hostname or "").lower()


WALK = False


def label(store, job: dict, state: str, reason: str = "", detail=None, url: str | None = None,
          tries_inc: int = 1, submit_start: bool = False) -> None:
    """Record what happened to a posting. `tries_inc` is how many attempts this
    call counts for: 0 for the marker written just before Submit is pressed
    (the attempt is counted by the label that follows it)."""
    if WALK:
        return
    ensure_schema(store)
    key = job.get("id") or (url or job.get("url"))
    u = url or job.get("url") or ""
    if submit_start:
        from .. import submission_mail
        previous = job.get("_submission_attempt")
        if previous:
            submission_mail.finish(store.db, previous, "not_received")
        job["_submission_attempt"] = submission_mail.begin(store.db, key, u, int(time.time()))
    store.db.execute(
        "INSERT INTO apply_queue (job_id, url, host, company, title, state, reason, detail, tries, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(job_id) DO UPDATE SET url=excluded.url, host=excluded.host, "
        "state=excluded.state, reason=excluded.reason, detail=excluded.detail, tries=tries+?, "
        "updated_at=excluded.updated_at",
        (key, u, host(u), job.get("company"), job.get("title"), state, reason,
         json.dumps(detail) if detail is not None else None, tries_inc, int(time.time()), tries_inc))
    if state in ("captcha", "human_check"):
        store.db.execute(
            f"INSERT INTO site_flags (host, {state}, last_at) VALUES (?, 1, ?) "
            f"ON CONFLICT(host) DO UPDATE SET {state} = {state} + 1, last_at = excluded.last_at",
            (host(u), int(time.time())))
    store.db.commit()
    if state == "needs_answers" and job.get("id"):
        keep_in_pool(store, [job["id"]])


INCLUDE_KEY = "bot_include_ids"
INCLUDE_MAX = 2000              # run.select_jobs reads the first 2000


def keep_in_pool(store, job_ids) -> int:
    """Put postings in the bot's pool whatever their score (meta bot_include_ids, read by run.select_jobs)."""
    try:
        have = [str(x) for x in json.loads(store.get_meta(INCLUDE_KEY) or "[]")]
    except Exception:  # noqa: BLE001 - an unreadable list is started again
        have = []
    new = [str(j) for j in dict.fromkeys(job_ids) if j and str(j) not in have]
    if new:
        store.set_meta(INCLUDE_KEY, json.dumps((new + have)[:INCLUDE_MAX]))
    return len(new)


def tries_of(store, job: dict) -> int:
    """How many attempts the queue has counted for this posting."""
    ensure_schema(store)
    row = store.db.execute("SELECT tries FROM apply_queue WHERE job_id = ?",
                           (job.get("id") or job.get("url"),)).fetchone()
    return int(row[0] or 0) if row else 0


def clear(store, job: dict) -> None:
    """Forget a label (a failure that was the network's, not the posting's)."""
    if WALK:
        return
    ensure_schema(store)
    store.db.execute("DELETE FROM apply_queue WHERE job_id = ?", (job.get("id") or job.get("url"),))
    store.db.commit()


def answers_changed_at(store) -> float:
    latest = 0.0
    try:
        from .. import answers
        if answers.PROFILE_LOCAL.exists():
            latest = answers.PROFILE_LOCAL.stat().st_mtime
    except Exception:  # noqa: BLE001
        pass
    try:
        # The code that answers and fills forms changed (a fix after a run): stopped postings get another try.
        from pathlib import Path
        pkg = Path(__file__).resolve().parent.parent
        for f in [pkg / "answers.py", pkg / "drafts.py", pkg / "essays.py", *sorted((pkg / "filler").glob("*.py")),
                  pkg.parent / "essays" / "bank.yaml"]:
            if f.exists():
                latest = max(latest, f.stat().st_mtime)
    except Exception:  # noqa: BLE001
        pass
    try:
        row = store.db.execute("SELECT MAX(updated_at) FROM remembered_answers WHERE source = 'owner'").fetchone()
        latest = max(latest, float(row[0] or 0))
    except Exception:  # noqa: BLE001 - no remembered answers yet
        pass
    return latest


def entries(store, states=None) -> list[dict]:
    ensure_schema(store)
    q = "SELECT * FROM apply_queue"
    args = ()
    if states:
        q += f" WHERE state IN ({','.join('?' * len(states))})"
        args = tuple(states)
    rows = [dict(r) for r in store.db.execute(q + " ORDER BY updated_at DESC", args)]
    for r in rows:
        r["detail"] = json.loads(r["detail"]) if r.get("detail") else None
    return rows


def flags(store) -> list[dict]:
    ensure_schema(store)
    return [dict(r) for r in store.db.execute("SELECT * FROM site_flags ORDER BY captcha + human_check DESC")]


def state_of(store, job_id) -> str | None:
    ensure_schema(store)
    row = store.db.execute("SELECT state FROM apply_queue WHERE job_id = ?", (job_id,)).fetchone()
    return row["state"] if row else None
