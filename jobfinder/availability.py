"""Is a posting still open? The order to ask in, the checks around a batch and a click, the weekly audit."""
from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from . import stale

TOP_N = 200            # the postings Apply today and the bot reach first
TOP_DAYS = 1           # asked again once the site last confirmed them a day ago
BAR_DAYS = 3           # every other posting above the bot's score bar: three days
PRIORITY_CAP = 600     # asked per run; the rest wait for the next
POOL_LIMIT = 6000      # ranked per run (the pool above the bar is about 4,000)
RUN_QUIET = 180        # seconds a bot run's log must have been still before the verifier writes
EVERY = 6 * 3600       # the server's verifier runs this often


def run_active(root: Path | None = None, now: float | None = None) -> bool:
    """A bot batch (any apply_*.log written lately) is running: nothing else writes the database meanwhile."""
    root = Path(root or Path(__file__).resolve().parent.parent)
    now = now or time.time()
    logs = root / "logs"
    try:
        return any(now - f.stat().st_mtime < RUN_QUIET for f in logs.glob("apply_*.log"))
    except OSError:
        return False


def poll_running(store, now: float | None = None) -> bool:
    """A scan started in the last two hours and has not finished."""
    now = now or time.time()
    try:
        row = store.db.execute("SELECT started, finished FROM runs WHERE kind='poll' ORDER BY id DESC LIMIT 1").fetchone()
    except Exception:  # noqa: BLE001
        return False
    return bool(row and row["finished"] is None and now - (row["started"] or 0) < 7200)


def _pool(store) -> list:
    """Open untouched postings above the bot's score bar in a family the bot takes, in Apply today's order."""
    from . import focus, rank
    skip = focus.bot_skip_families()
    rows = store.db.execute(
        f"SELECT * FROM jobs WHERE us=1 AND gone_at IS NULL AND {stale.UNTOUCHED} AND score >= ? "
        "ORDER BY score DESC LIMIT ?", (focus.bot_min_score(), POOL_LIMIT)).fetchall()
    return rank.ranked([r for r in rows if focus.family(r) not in skip])


def priority_rows(store, now: int | None = None, top_n: int = TOP_N, cap: int | None = PRIORITY_CAP) -> list[tuple[str, str]]:
    """(id, url) to ask, most important first: postings on a first strike that a second can now close, then the top
    `top_n` ranked postings not confirmed in TOP_DAYS, then the rest of the pool not confirmed in BAR_DAYS. A posting
    a complete board listed within the window needs no question: the board vouches for it."""
    now = int(now or time.time())
    out, seen = [], set()
    for r in store.db.execute(
            f"SELECT id, url FROM jobs WHERE {stale.UNTOUCHED} AND gone_checks >= 1 AND gone_first_at <= ? "
            "ORDER BY gone_first_at", (now - stale.GONE_GAP,)):
        if stale.checkable(r["url"]) and r["id"] not in seen:
            seen.add(r["id"])
            out.append((r["id"], r["url"]))
    for i, r in enumerate(_pool(store)):
        if r["id"] in seen or not stale.checkable(r["url"]):
            continue
        window = (TOP_DAYS if i < top_n else BAR_DAYS) * stale.DAY
        if r["verified_at"] and now - r["verified_at"] < window:
            continue
        if (r["last_seen"] or 0) >= now - window and not stale.only_lists(r["sources"]):
            continue
        seen.add(r["id"])
        out.append((r["id"], r["url"]))
        if cap is not None and len(out) >= cap:
            break
    return out


def _controls(store, host: str, now: int, days: int = 3) -> list[tuple[str, str]]:
    """Up to two postings on `host` its site called live in the last `days`: the spike guard asks them again to learn whether
    a site's run of gone answers is real or a probe that broke."""
    rows = store.db.execute(
        "SELECT id, url FROM jobs WHERE verified_at >= ? AND COALESCE(gone_checks, 0) = 0 AND status='new' "
        "AND url LIKE ? ORDER BY verified_at DESC LIMIT 2", (now - days * stale.DAY, f"%//{host}/%")).fetchall()
    return [(r["id"], r["url"]) for r in rows]


def run_priority(store, now: int | None = None, log=print, concurrency: int = stale.SCAN_CONCURRENCY,
                 root: Path | None = None, ignore_poll: bool = False) -> dict:
    """Ask the priority postings and record the answers. Skipped while a bot batch or a scan is running (a scan that
    asks for it itself, after writing its results, sets `ignore_poll`)."""
    now = int(now or time.time())
    if run_active(root) or (not ignore_poll and poll_running(store)):
        log("availability: a batch or a scan is running; not asking now")
        return {"skipped": True}
    rows = priority_rows(store, now)
    detail = stale.check_detail(rows, concurrency, spike_guard=True, controls=lambda host: _controls(store, host, now)) \
        if rows else {}
    res = stale.apply(store, detail, run_start=now, now=now)
    spikes = sorted({why for _v, why in detail.values() if why.startswith("spike")})
    out = {"asked": len(rows), "closed": res[0], "live": res[1], "unknown": res[2], "suspect": res.suspect,
           "spikes": spikes}
    log(f"availability: asked {len(rows)}: {res[1]} up, {res.suspect} may be closed, {res[0]} closed, {res[2]} no answer"
        + (f"; {len(spikes)} site(s) answered 'gone' for too many to believe" if spikes else ""))
    return out


def _off_loop(fn, *args):
    """Call fn in a thread of its own when this thread already runs an event loop. A batch worker's thread holds
    Playwright's loop, and the check's asyncio.run() refused to start there: "Could not choose more postings:
    RuntimeError: asyncio.run() cannot be called from a running event loop" ended the refill of an until-N batch.
    The store stays in the caller's thread."""
    import asyncio
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return fn(*args)
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(1) as ex:
        return ex.submit(fn, *args).result()


def precheck_batch(store, jobs: list[dict], log=print, concurrency: int = 4) -> tuple[list[dict], int]:
    """Ask the sites about the postings a batch chose, before any tab opens. Returns (the ones to apply to, how many
    were dropped). A closed posting is struck like any other answer, and is dropped for this batch either way."""
    if os.environ.get("JF_PRECHECK") == "0":       # the tests: no question goes to a real job site
        return jobs, 0
    now = int(time.time())
    # A posting a site confirmed in the last ten minutes (an earlier round of this batch) is not asked again.
    fresh = {r["id"] for r in store.db.execute(
        f"SELECT id FROM jobs WHERE id IN ({','.join('?' * len(jobs))}) AND verified_at >= ?",
        [j["id"] for j in jobs] + [now - 600])} if jobs else set()
    rows = [(j["id"], j.get("url") or "") for j in jobs if stale.checkable(j.get("url")) and j["id"] not in fresh]
    if not rows:
        return jobs, 0
    detail = _off_loop(stale.check_detail, rows, concurrency)
    stale.apply(store, detail, run_start=now, now=now)
    gone = {jid for jid, (v, _w) in detail.items() if v == stale.GONE}
    for j in jobs:
        if j["id"] in gone:
            log(f"   skipped before opening: {j.get('company')}: {str(j.get('title'))[:60]} - its site says it is closed "
                f"({detail[j['id']][1]})")
    return [j for j in jobs if j["id"] not in gone], len(gone)


def state_of(row) -> str:
    """closed, suspect (a first strike: may be closed), or live."""
    if row["status"] == "closed":
        return "closed"
    return "suspect" if (row["gone_checks"] or 0) >= 1 else "live"


def check_one(store, job_id: str, now: int | None = None) -> dict:
    now = int(now or time.time())
    row = store.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None:
        return {"error": "not found"}
    if not stale.checkable(row["url"]):
        return {"id": job_id, "verdict": stale.UNKNOWN, "state": state_of(row), "block": False, "checked": False,
                "note": "no way to ask this site", "url": row["url"]}
    detail = stale.check_detail([(job_id, row["url"])], 1)
    verdict, note = detail[job_id]
    stale.apply(store, {job_id: (verdict, note)}, run_start=now, now=now)
    row = store.db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    return {"id": job_id, "verdict": verdict, "state": state_of(row), "block": verdict == stale.GONE, "checked": True,
            "note": note, "url": row["url"]}


def audit(store, n: int = 40, days: int = 30, now: int | None = None, log=print) -> dict:
    """Re-ask a random sample of the postings checks closed in the last `days`. Any the site now says is up is reopened
    (stale.apply); the share that came back is the false-closure rate."""
    now = int(now or time.time())
    rows = store.db.execute(
        "SELECT id, url FROM jobs WHERE status='closed' AND check_note IS NOT NULL AND gone_at >= ? "
        "ORDER BY RANDOM() LIMIT ?", (now - days * stale.DAY, n)).fetchall()
    rows = [(r["id"], r["url"]) for r in rows if stale.checkable(r["url"])]
    detail = stale.check_detail(rows, stale.SWEEP_CONCURRENCY) if rows else {}
    res = stale.apply(store, detail, run_start=now, now=now)
    gone = sum(1 for v, _w in detail.values() if v == stale.GONE)
    live = res[1]
    rate = live / (live + gone) if live + gone else 0.0
    log(f"audit: re-asked {len(rows)} postings checks closed: {gone} still gone, {live} up again (reopened), "
        f"{res[2]} no answer; false-closure rate {rate:.0%}")
    return {"asked": len(rows), "still_gone": gone, "reopened": live, "unknown": res[2], "rate": rate}


def start_verifier(db_path: str, every: float = EVERY, first_delay: float = 900.0, root: Path | None = None) -> threading.Thread:
    """The server's own schedule: ask the priority postings a quarter of an hour after start and every six hours
    after, never while a batch or a scan is running, with a connection of its own."""
    from .store import Store

    def run():
        time.sleep(first_delay)
        while True:
            try:
                store = Store(db_path)
                try:
                    run_priority(store, log=lambda m: _note(root, m), root=root)
                finally:
                    store.db.close()
            except Exception as exc:  # noqa: BLE001 - the page must not depend on this
                _note(root, f"availability: failed: {type(exc).__name__}: {str(exc)[:120]}")
            time.sleep(every)

    t = threading.Thread(target=run, name="jobfinder-verifier", daemon=True)
    t.start()
    return t


def _note(root: Path | None, message: str) -> None:
    root = Path(root or Path(__file__).resolve().parent.parent)
    try:
        (root / "logs").mkdir(exist_ok=True)
        with open(root / "logs" / "availability.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
    except OSError:
        pass
