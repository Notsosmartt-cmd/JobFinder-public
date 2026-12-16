"""Local web UI.

python -m jobfinder serve     ->  http://127.0.0.1:8765"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import area as area_mod
from .. import config, rank, score
from .. import focus as focus_mod
from .. import tag as tag_mod
from ..render import gaps as gaps_render
from ..render import tracker as tracker_render
from ..resumes import file_stem
from ..score import FRESH_72H, best_tier
from ..store import NEW_BOARD_GRACE, TODAY_WHERE, Store, today_args

HERE = Path(__file__).resolve().parent
APP_HTML = HERE / "app.html"
PACKAGE_DIR = HERE.parent
STARTED_AT = time.time()
# True when this process is the supervisor's child (serve --child): the supervisor restarts it after a code change,
# once no command it started is running.
SUPERVISED = False


def _log_error(path: str, exc: Exception) -> None:
    import traceback
    print(f"[serve] {path} failed: {type(exc).__name__}: {exc}", file=sys.stderr)
    traceback.print_exception(exc, file=sys.stderr)


def code_changed_since_start() -> int | None:
    """The newest modification time of any jobfinder source file that is later than this process's start, else None."""
    try:
        newest = max(p.stat().st_mtime for p in PACKAGE_DIR.rglob("*.py"))
    except (OSError, ValueError):
        return None
    return int(newest) if newest > STARTED_AT + 1 else None
DEFAULT_PORT = 8765

# memo ---------------------------------------------------------------------- Every tab switch fetched /api/summary
# and then the view, and each was computed from scratch.
MEMO_TTL = 900.0
_MEMO: dict = {}
_MEMO_LOCK = threading.Lock()


def _file_stamp(path) -> tuple:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return (0, 0)


def db_stamp(store_or_path) -> tuple:
    """Changes whenever anything writes the database. It runs in rollback-journal
    mode, so a commit rewrites the main file, and a write in flight leaves a
    -journal beside it."""
    path = getattr(store_or_path, "path", store_or_path)
    return tuple(_file_stamp(str(path) + ext) for ext in ("", "-journal", "-wal"))


def memo(key, stamp, compute, ttl: float = MEMO_TTL):
    """compute() unless the same key was computed against the same stamp less
    than ttl seconds ago. The value is shared between requests: do not edit it."""
    now = time.time()
    with _MEMO_LOCK:
        hit = _MEMO.get(key)
        if hit and hit[0] == stamp and now - hit[1] < ttl:
            return hit[2]
    value = compute()
    with _MEMO_LOCK:
        _MEMO[key] = (stamp, now, value)
        if len(_MEMO) > 300:                       # a search box can mint keys
            for k, _ in sorted(_MEMO.items(), key=lambda kv: kv[1][1])[:100]:
                del _MEMO[k]
    return value


def _params_key(params: dict) -> tuple:
    """A blank value means the same as none (list_jobs reads it that way), so
    "tier=&variant=" and no query at all share a key."""
    return tuple(sorted((k, tuple(v)) for k, v in params.items() if any(v)))

# Long-running commands are run as subprocesses so a slow poll cannot block the
# UI thread. Output is kept in memory and tailed by the page.
TASKS: dict[str, dict] = {}
TASK_LOCK = threading.Lock()

RUNNABLE = {
    # One scan action. `poll` now renders the brief, gap report and tracker
    # itself, so the old poll/daily split had nothing left to distinguish it.
    "scan": ["-m", "jobfinder", "poll"],
    "scan_llm": ["-m", "jobfinder", "poll", "--llm"],
    "scan_full": ["-m", "jobfinder", "poll", "--jobspy"],
    "brief": ["-m", "jobfinder", "brief"],
    "watches": ["-m", "jobfinder", "watches", "check"],
    "tag": ["-m", "jobfinder", "tag"],
    "verify": ["scripts/verify_sources.py", "--against", "jobs.db"],
    "mailscan": ["-m", "jobfinder", "mailscan"],
    "mailscan_llm": ["-m", "jobfinder", "mailscan", "--llm"],
    "mailscan_all": ["-m", "jobfinder", "mailscan", "--all"],
    "mailscan_all_llm": ["-m", "jobfinder", "mailscan", "--all", "--llm"],
    "mailreapply": ["-m", "jobfinder", "mailscan", "--reapply-rules"],
    # Reads the application forms behind tracked postings for the answer bank.
    "questions": ["-m", "jobfinder", "questions", "harvest"],
    # The application bot (Bot tab).
    "apply_test": ["-m", "jobfinder", "apply", "batch", "--dry-run"],
    "apply_run": ["-m", "jobfinder", "apply", "batch"],
    "apply_walk": ["-m", "jobfinder", "apply", "batch", "--walk"],
    "apply_mail": ["-m", "jobfinder", "accounts", "mail"],
    "apply_chrome": ["-m", "jobfinder", "apply", "chrome", "--url", "https://www.workatastartup.com/"],
}

# Names this server used to expose. app.html is read from disk on every
# request while RUNNABLE is fixed at process start, so a page can legitimately
# be newer or older than the process serving it. Accepting the old spellings
# costs nothing and removes one whole class of confusing failure.
LEGACY_COMMANDS = {
    "poll": "scan", "daily": "scan",
    "poll_llm": "scan_llm", "daily_llm": "scan_llm",
    "daily_full": "scan_full",
}

VARIANT_FILE = {
    "SWE": "Resume", "SEC": "Resume_Security", "AII": "Resume_AI", "SRE": "Resume", "DCH": "Resume",
}


# ---------------------------------------------------------------------------
# background tasks
# ---------------------------------------------------------------------------

# A "scan now" button invites double-clicking. Two guards:
#  - only one command runs at a time, so a second click joins the first
#  - a per-command cooldown, because the ATS endpoints are cheap but not free
#    and re-polling 30 seconds later cannot return anything new
COOLDOWN = {"scan": 240, "scan_llm": 240, "scan_full": 900, "watches": 900,
            "brief": 0, "tag": 0, "verify": 600,
            "mailscan": 240, "mailscan_llm": 240,
            "mailscan_all": 1800, "mailscan_all_llm": 1800, "mailreapply": 0,
            # Form pages are read once per posting; a rerun only picks up new ones.
            "questions": 900, "apply_test": 0, "apply_run": 0, "apply_walk": 0, "apply_mail": 120,
            "apply_chrome": 0}
LAST_RUN: dict[str, float] = {}


def claim_slot(key: str = "new-mail scan"):
    """The one-command-at-a-time slot, for work this process starts by itself (mailwatch.py): release(line) when the
    work is done, or None while a command runs. While it is held the page shows it, a second scan waits and the
    supervisor does not restart the server."""
    with TASK_LOCK:
        if any(t["state"] == "running" for t in TASKS.values()):
            return None
        task_id = uuid.uuid4().hex[:12]
        TASKS[task_id] = {"key": key, "state": "running", "lines": ["Reading new mail ..."],
                          "started": time.time(), "finished": None, "code": None}

    def release(line: str = "") -> None:
        with TASK_LOCK:
            TASKS[task_id]["lines"].append(line)
            TASKS[task_id].update(state="done", code=0, finished=time.time())

    return release


def batch_flags(limit=None, per_company=None, opts: dict | None = None, walk: bool = False) -> list[str]:
    """The `apply batch` flags the Bot tab's options stand for. Every value is clamped or checked: the page is not
    trusted with a command line. A real run's "Postings per run" is the number to submit: it goes on choosing
    postings until that many are sent, with no cap on postings tried."""
    import re as _re
    opts = opts or {}
    n = max(1, min(500, int(limit or 10)))
    out = ["--limit", str(n),
           "--per-company", str(max(0, min(50, int(2 if per_company is None else per_company))))]
    if opts.get("workers") not in (None, ""):
        out += ["--workers", str(max(1, min(4, int(opts["workers"]))))]
    if opts.get("min_score") not in (None, ""):
        out += ["--min-score", str(max(0.0, min(1.0, float(opts["min_score"]))))]
    plats = str(opts.get("platforms") or "").strip().lower().replace(" ", "")
    if plats and _re.fullmatch(r"[a-z0-9_]+(,[a-z0-9_]+)*", plats):
        out += ["--platforms", plats]
    if opts.get("wait") not in (None, ""):
        out += ["--wait", str(max(0.0, min(120.0, float(opts["wait"]))))]
    if opts.get("accounts") is False:
        out.append("--no-accounts")
    if not walk:
        out += ["--until-submitted", str(n)]
    if opts.get("prefer_days") not in (None, ""):
        out += ["--prefer-days", str(max(0, min(365, int(opts["prefer_days"]))))]
    if opts.get("retry"):
        out.append("--retry")
    if opts.get("no_scan"):
        out.append("--no-scan")
    return out


def start_task(key: str, root: Path, model: str | None = None, limit: int | None = None,
               per_company: int | None = None, opts: dict | None = None) -> str | dict:
    """Returns a task id, or a dict explaining why it was refused."""
    with TASK_LOCK:
        running = [tid for tid, t in TASKS.items() if t["state"] == "running"]
        if running:
            return {"busy": True, "task": running[0],
                    "message": f"{TASKS[running[0]]['key']} is already running"}
        since = time.time() - LAST_RUN.get(key, 0)
        wait = COOLDOWN.get(key, 0) - since
        if wait > 0:
            return {"cooldown": int(wait),
                    "message": f"{key} ran {int(since)}s ago - nothing new to "
                               f"find yet. Try again in {int(wait)}s."}
        LAST_RUN[key] = time.time()

    argv = list(RUNNABLE[key])
    if key.startswith("apply_") and "batch" in argv:
        argv += batch_flags(limit, per_company, opts, walk="--walk" in argv)
    if model and "--llm" in argv:
        argv += ["--llm-model", model]
    task_id = uuid.uuid4().hex[:12]
    with TASK_LOCK:
        TASKS[task_id] = {"key": key, "state": "running", "lines": [],
                          "started": time.time(), "finished": None, "code": None}

    def run():
        try:
            proc = subprocess.Popen(
                # "-u": a piped (non-tty) stdout is fully block-buffered by
                # default, so every print() sat in the CHILD's own buffer
                # until it filled or the process exited - the log panel saw
                # nothing until then no matter how often the child printed.
                [sys.executable, "-u", *argv], cwd=str(root),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1)
            for line in proc.stdout:
                with TASK_LOCK:
                    TASKS[task_id]["lines"].append(line.rstrip())
                    # A whole poll's output is not worth holding in memory.
                    if len(TASKS[task_id]["lines"]) > 400:
                        del TASKS[task_id]["lines"][:100]
            proc.wait()
            code = proc.returncode
        except Exception as exc:  # noqa: BLE001
            with TASK_LOCK:
                TASKS[task_id]["lines"].append(f"failed to start: {exc}")
            code = -1
        with TASK_LOCK:
            TASKS[task_id]["state"] = "done"
            TASKS[task_id]["code"] = code
            TASKS[task_id]["finished"] = time.time()

    threading.Thread(target=run, daemon=True).start()
    return task_id


# ---------------------------------------------------------------------------
# data helpers
# ---------------------------------------------------------------------------

def _row_to_job(r, full: bool = False, now: int | None = None) -> dict:
    now = now or int(time.time())
    out = {
        "id": r["id"],
        # First harvest of a board added this week. The card says "2h old"
        # because that is when we found it, not when the company posted it.
        "new_board": bool(r["backlog"]) and (now - r["first_seen"]) < NEW_BOARD_GRACE,
        "company": r["company"],
        "title": r["title"],
        "location": r["location"],
        "url": r["url"],
        "score": round(r["score"] or 0, 3),
        "tier": best_tier(r["tier"]),
        "tiers": r["tier"],
        "variant": r["variant"] or "SWE",
        "variant_file": file_stem(r["variant"], r["title"]),
        "status": r["status"],
        "referral": r["referral"],
        "notes": r["notes"] or "",
        "first_seen": r["first_seen"],
        "posted_at": r["posted_at"],
        "verified_at": r["verified_at"] if "verified_at" in r.keys() else None,
        # A first strike from the job site (stale.py): shown as "may be closed", still clickable (it is asked again).
        "suspect": bool(r["gone_checks"]) if "gone_checks" in r.keys() else False,
        "sources": json.loads(r["sources"] or "[]"),
        "mirror": json.loads(r["mirror_terms"] or "[]")[:tag_mod.MAX_MIRROR],
        "gaps": json.loads(r["gaps"] or "[]")[:tag_mod.MAX_GAPS],
        "knockouts": json.loads(r["knockouts"] or "[]"),
        "has_jd": bool((r["description"] or "").strip()),
        "family": score.role_family(r["title"]),
        "priority": round(rank.priority(r, now), 3),
        "focus": [focus_mod.LABEL[s] for s in focus_mod.segments(r)],
        "has_contact": rank.has_contact(r),      # someone saved on the People tab works there or knows people there
    }
    if full:
        out["description"] = (r["description"] or "")[:40000]
    return out


VIEWS = {
    # Matches the brief exactly: new since seeding, cleared the bar, no knockouts.
    "today": TODAY_WHERE,
    "watchlist": "status='new' AND score >= ?",
    "queued": "status='queued'",
    "applied": "status='applied'",
    "skipped": "status='skipped'",
    "closed": "status='closed'",
    "all": "1=1",
}


FIT_VIEWS = ("offcycle", "campus", "finance", "hr", "robotics")


def list_jobs(store, params: dict) -> dict:
    view = (params.get("view", ["today"])[0] or "today").lower()
    tier = params.get("tier", [""])[0]
    variant = params.get("variant", [""])[0]
    query = (params.get("q", [""])[0] or "").strip()
    level = params.get("level", [""])[0]
    family = params.get("family", [""])[0]
    area = (params.get("area", [""])[0] or "").lower()
    limit = min(int(params.get("limit", ["150"])[0] or 150), 1000)
    newest = (params.get("sort", [""])[0] or "") == "newest"
    min_score = float(params.get("min_score", ["0"])[0] or 0)

    seeded = int(store.get_meta("seeded_at") or 0)
    now = int(time.time())

    where, args = [], []
    if view == "today":
        where.append(VIEWS["today"])
        args += list(today_args(max(seeded, now - FRESH_72H), min_score or 0.55, now))
    elif view == "watchlist":
        where.append(VIEWS["watchlist"])
        args.append(min_score or 0.30)
    elif view in FIT_VIEWS:
        # Co-ops and Winter/Spring 2027 internships (offcycle.py), and campus roles at quant and trading firms and at
        # banks, fintechs and crypto firms (campus.py): ranked by fit with no freshness term. The stored score
        # includes freshness, so min_score does not apply to any of them.
        where.append("1=1")
    else:
        where.append(VIEWS.get(view, "1=1"))
        if min_score:
            where.append("score >= ?")
            args.append(min_score)

    tiers = [t.strip() for t in tier.split(",") if t.strip()]
    if tiers:                              # any selected tier; a row can carry several
        where.append("(" + " OR ".join("tier LIKE ?" for _ in tiers) + ")")
        args += [f"%{t}%" for t in tiers]
    if variant:
        where.append("variant = ?")
        args.append(variant)
    if query:
        where.append("(company LIKE ? OR title LIKE ?)")
        args += [f"%{query}%", f"%{query}%"]
    # The scorer's own readings, so a filter can never disagree with a score.
    store.db.create_function("entry_title", 1, score.is_entry_level_title,
                             deterministic=True)
    store.db.create_function("role_family", 1, score.role_family, deterministic=True)
    if family:
        where.append("role_family(title) = ?")
        args.append(family)
    if area == "hr":
        store.db.create_function("is_local", 2, area_mod.is_local, deterministic=True)
        where.append("is_local(location, url)")
    if level == "early":
        # Explicit entry-level and internship postings only. The scorer already
        # ranks these first; this is for when you want nothing else at all.
        # It used to be a hand-kept LIKE list that missed "Junior", "Jr.",
        # "Engineer I" mid-title, "Co-op_Spring", "Early Careers" and more.
        where.append("entry_title(title)")
    elif level == "nosenior":
        where.append("title NOT LIKE '%senior%' AND title NOT LIKE '%staff%' "
                     "AND title NOT LIKE '%principal%' AND title NOT LIKE '%lead%' "
                     "AND title NOT LIKE '%manager%' AND title NOT LIKE '%director%'")

    if view in FIT_VIEWS:
        from .. import campus, offcycle
        jobs = []
        # The chip is the work term for a co-op, the kind of role for a campus one.
        listing = {"offcycle": offcycle.candidates, "campus": campus.candidates,
                   "finance": campus.finance_candidates,
                   "hr": campus.local_candidates,
                   "robotics": campus.robotics_candidates}[view]
        key = "term" if view == "offcycle" else "kind"
        for c in listing(store, " AND ".join(where), tuple(args),
                         limit=limit * 3, dedupe=False):
            j = _row_to_job(c["row"], now=now)
            j["score"], j["term"] = round(c["fit"], 3), c[key]
            if view == "campus" and "E" in (j["tiers"] or "").split(","):
                j["tier"] = "E"          # "C,E" ties at 0.20 and would show as C
            jobs.append(j)
        if newest:
            jobs.sort(key=lambda j: -(j.get("posted_at") or j.get("first_seen") or 0))
        jobs = collapse_duplicates(jobs)[:limit]
        return {"jobs": jobs, "count": len(jobs), "view": view, "seeded_at": seeded}

    # Over-fetch, because collapsing per-city duplicates shrinks the result.
    # Apply today reads everything that cleared the bar and orders it the way
    # the brief does within a score (rank.py: JD read first, then resume fit).
    # It does not apply the brief's per-employer cap: this tab is where the
    # brief sends you for the rows the cap held back.
    order = ("COALESCE(posted_at, first_seen) DESC, score DESC" if newest
             else "COALESCE(applied_at, 0) DESC, score DESC" if view == "applied"       # newest application first
             else "score DESC, first_seen DESC")
    sql = ("SELECT * FROM jobs WHERE " + " AND ".join(where) + f" ORDER BY {order} LIMIT ?")
    rows = store.db.execute(sql, (*args, 5000 if view == "today" else limit * 3)).fetchall()
    if view == "today" and not newest:
        from .. import people
        people.refresh_rank(store)          # employers with a saved contact rank a little higher
        rows = rank.ranked(rows)
    jobs = collapse_duplicates([_row_to_job(r, now=now) for r in rows])[:limit]
    if view == "applied":
        # Email-only applications show the job their emails name.
        from .. import applications
        titles = applications.placeholder_titles(store)
        heard = applications.heard_from(store, {j["id"]: [j["id"], *j.get("also", [])] for j in jobs})
        for j in jobs:
            j["email_titles"] = titles.get(j["id"], [])
            j["heard"] = heard.get(j["id"]) or {}
    return {"jobs": jobs, "count": len(jobs),
            "view": view, "seeded_at": seeded}


def collapse_duplicates(jobs: list[dict]) -> list[dict]:
    """One card per requisition, however many cities it was posted in.

    Keeps the highest-scoring row as the face of the group and hangs the
    other locations and row ids off it. Order is preserved, so the caller's
    sort still holds.
    """
    groups: dict = {}
    order: list = []
    for j in jobs:
        # rank.req_key: a city repeated in the title ("... - Jersey City, NJ")
        # and a second board of one employer ("(campus)") are the same req.
        key = rank.req_key(j["company"], j["title"], j.get("location"))
        if key not in groups:
            groups[key] = dict(j, also=[], locations=[])
            order.append(key)
            head = groups[key]
            head["locations"] = [j["location"]] if j["location"] else []
            continue
        head = groups[key]
        head["also"].append(j["id"])
        if j["location"] and j["location"] not in head["locations"]:
            head["locations"].append(j["location"])
        # A sibling may carry the JD the first one lacked.
        if j.get("has_jd") and not head.get("has_jd"):
            for f in ("has_jd", "mirror", "gaps", "id", "url"):
                head[f] = j[f]
    out = []
    for key in order:
        g = groups[key]
        g["dupes"] = len(g["also"])
        out.append(g)
    return out


def brief_snapshots(store) -> dict:
    """The list of rendered briefs. Each .md on disk stays untouched."""
    out = []
    for b in store.briefs(30):
        try:
            counts = json.loads(b["counts"] or "{}")
            ids = json.loads(b["job_ids"] or "[]")
        except ValueError:
            continue
        out.append({"id": b["id"], "day": b["day"], "path": b["path"],
                    "created_at": b["created_at"], "counts": counts,
                    "size": len(ids)})
    return {"briefs": out}


def brief_jobs(store, brief_id: int, sort: str = "score",
               show: str = "all") -> dict:
    """The postings a given brief covered, as reviewable rows.

    Reads the snapshot index, not the markdown - so decisions made here never
    touch the file, and the file stays the permanent record of what was
    surfaced on that day.
    """
    row = store.db.execute("SELECT * FROM briefs WHERE id=?",
                           (brief_id,)).fetchone()
    if not row:
        return {"error": "no such brief"}
    ids = json.loads(row["job_ids"] or "[]")
    if not ids:
        return {"brief": {"day": row["day"], "path": row["path"]}, "jobs": []}

    marks = ",".join("?" for _ in ids)
    rows = store.db.execute(
        f"SELECT * FROM jobs WHERE id IN ({marks})", ids).fetchall()
    jobs = [_row_to_job(r) for r in rows]

    if show == "undecided":
        jobs = [j for j in jobs if j["status"] == "new"]
    elif show == "decided":
        jobs = [j for j in jobs if j["status"] != "new"]

    keys = {
        "score": lambda j: -j["score"],
        "company": lambda j: j["company"].lower(),
        "newest": lambda j: -(j["first_seen"] or 0),
        "tier": lambda j: (j["tier"], -j["score"]),
        "variant": lambda j: (j["variant"], -j["score"]),
        "status": lambda j: (j["status"], -j["score"]),
    }
    jobs.sort(key=keys.get(sort, keys["score"]))

    return {"brief": {"id": row["id"], "day": row["day"], "path": row["path"],
                      "counts": json.loads(row["counts"] or "{}"),
                      "size": len(ids)},
            "jobs": jobs,
            "missing": [i for i in ids if i not in {j["id"] for j in jobs}]
                       if show == "all" else []}


def summary(store) -> dict:
    counts = store.counts()
    seeded = int(store.get_meta("seeded_at") or 0)
    now = int(time.time())
    fresh_cut = max(seeded, now - FRESH_72H)
    today = store.db.execute(
        f"SELECT COUNT(*) c FROM jobs WHERE {TODAY_WHERE}",
        today_args(fresh_cut, 0.55, now)).fetchone()["c"]
    last = store.db.execute(
        "SELECT * FROM runs WHERE finished IS NOT NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()
    # The last full scan (collect, rescore every open posting, tag, brief), shown beside the Scan now button.
    scan = store.db.execute(
        "SELECT started, finished, seen, new, closed FROM runs "
        "WHERE kind='poll' AND finished IS NOT NULL ORDER BY id DESC LIMIT 1").fetchone()
    watches = store.db.execute(
        "SELECT last_status, COUNT(*) n FROM watch_state GROUP BY last_status"
    ).fetchall() if _has_table(store, "watch_state") else []
    return {
        # What THIS process can run. The page compares it against what its
        # buttons intend to send and warns if the process is stale.
        "commands": sorted(RUNNABLE),
        "server_started": int(STARTED_AT),
        "code_changed_at": code_changed_since_start(),
        "counts": counts,
        "total": sum(counts.values()),
        "today": today,
        "seeded": bool(seeded),
        "seeded_at": seeded,
        "last_run": ({"started": last["started"], "finished": last["finished"],
                      "seen": last["seen"], "new": last["new"],
                      "closed": last["closed"],
                      "errors": json.loads(last["errors"] or "[]")}
                     if last else None),
        "last_scan": dict(scan) if scan else None,
        "watches": {r["last_status"]: r["n"] for r in watches},
        "applied": counts.get("applied", 0),
        "assessments_todo": _assessments_todo(store),
        "followups_open": _followups_open(store),
    }


def _assessments_todo(store) -> int:
    try:
        return assessments_data(store)["stats"].get("todo", 0)
    except Exception:  # noqa: BLE001 - a summary must never fail on the tracker
        return 0


def _followups_open(store) -> int:
    try:
        return followups_data(store)["open"]
    except Exception:  # noqa: BLE001 - a summary must never fail on the list
        return 0


def followups_data(store) -> dict:
    """The "To do" list (followups.py)."""
    from .. import followups
    if not _has_table(store, "email_events"):
        return {"items": [], "open": 0, "now": int(time.time())}
    return followups.build(store)


def followup_state(store, body: dict) -> dict:
    from .. import followups
    if not body.get("key") or not ({"done", "dismissed"} & set(body)):
        return {"error": "a key, and done or dismissed"}
    return followups.set_state(store, body["key"], done=bool(body["done"]) if "done" in body else None,
                               dismissed=bool(body["dismissed"]) if "dismissed" in body else None)


def maybe_data(store) -> dict:
    """The "Possibly missed" list (second_opinion.py)."""
    from .. import second_opinion
    if not _has_table(store, "email_events"):
        return {"items": [], "total": 0, "available": second_opinion.available()}
    items = second_opinion.candidates(store, limit=None)
    return {"items": items[:100], "total": len(items), "available": second_opinion.available()}


def mail_review(store, body: dict) -> dict:
    from .. import second_opinion
    return second_opinion.review(store, body.get("id", ""), body.get("kind", ""))


def _has_table(store, name: str) -> bool:
    return bool(store.db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone())


def sources_data(store) -> dict:
    cfg = config.load()
    counts = {r["source"]: r["n"] for r in store.db.execute(
        "SELECT source, COUNT(*) n FROM jobs GROUP BY source")}
    companies = []
    for c in cfg.get("companies", []):
        key_guess = [k for k in counts
                     if k.endswith(":" + str(c.get("slug", "")))
                     or k.endswith(":" + str(c.get("tenant", "")))]
        companies.append({
            "name": c["name"], "platform": c.get("platform"),
            "tiers": c.get("tiers", []), "variant": c.get("variant"),
            "note": c.get("note", ""),
            "rows": counts.get(key_guess[0], 0) if key_guess else 0,
        })
    watches = []
    if _has_table(store, "watch_state"):
        watches = [{"name": r["name"], "url": r["url"],
                    "status": r["last_status"],
                    "links": len(json.loads(r["links"] or "{}")),
                    "last_checked": r["last_checked"]}
                   for r in store.db.execute(
                       "SELECT * FROM watch_state ORDER BY name")]
    return {"companies": companies, "unresolved": cfg.get("unresolved", []),
            "watches": watches}


def queue_clear(store) -> dict:
    """Send every queued card back to "new". Recoverable - it changes a
    status column, nothing is deleted - but still bulk, so the page asks for
    confirmation before calling this."""
    cur = store.db.execute("UPDATE jobs SET status='new' WHERE status='queued'")
    store.db.commit()
    return {"ok": True, "cleared": cur.rowcount}


def mail_data(store, params: dict) -> dict:
    """The Mail tab's list, a page at a time and with true totals: linked postings (a timeline per application), job
    mail linked to nothing, and the other mail linked to nothing."""
    if not _has_table(store, "email_events"):
        return {"configured": False, "groups": [], "unmatched": [], "other": [],
                "counts": {"linked": 0, "unmatched": 0, "other": 0}, "next": {},
                "checkpoint": None, "tally": _empty_tally()}
    one = lambda k: ((params.get(k) or [""])[0] or "").strip()  # noqa: E731
    # Clicking a tally chip (applied/rejected/interview/offer) filters down
    # to just that kind. Validated against the real set rather than trusted
    # blind, even though the query below is parameterized either way.
    from ..mail import KINDS
    kind = one("kind") if one("kind") in KINDS else None
    q = one("q")[:100]
    section, after = one("section"), one("after")
    if section in ("linked", "job", "other"):
        items, more = (_linked_page(store, kind, q, after) if section == "linked"
                       else _unlinked_page(store, section, kind, q, after))
        return {"configured": True, "section": section, "items": items, "next": more}
    only = one("only")
    tally = mail_tally(store)
    groups, linked_next = _linked_page(store, kind, q, "")
    unmatched, job_next = ([], None) if only == "matched" else _unlinked_page(store, "job", kind, q, "")
    where, args = _mail_filter(kind, q)
    count = lambda sql: store.db.execute(sql, args).fetchone()[0]  # noqa: E731
    counts = {
        "linked": count("SELECT COUNT(DISTINCT e.matched_job_id) FROM email_events e JOIN jobs j ON "
                        "j.id = e.matched_job_id WHERE 1=1" + where),
        "unmatched": count("SELECT COUNT(*) FROM email_events e WHERE e.matched_job_id IS NULL AND "
                           "e.kind <> 'unknown'" + where),
        "other": count("SELECT COUNT(*) FROM email_events e WHERE e.matched_job_id IS NULL AND "
                       "e.kind = 'unknown'" + where),
    }
    cp = store.db.execute(
        "SELECT mailbox, last_scanned_at FROM mail_checkpoint ORDER BY mailbox <> 'INBOX'").fetchall()
    return {"configured": True, "groups": groups, "unmatched": unmatched, "counts": counts,
            "next": {"linked": linked_next, "job": job_next},
            "checkpoint": [dict(r) for r in cp], "tally": tally, "kind": kind, "q": q}


LINKED_PAGE, MAIL_PAGE = 30, 50


def _mail_filter(kind: str | None, q: str) -> tuple[str, list]:
    sql, args = "", []
    if kind:
        sql += " AND e.kind = ?"
        args.append(kind)
    if q:
        sql += " AND (e.from_addr LIKE ? OR e.subject LIKE ?)"
        args += [f"%{q}%"] * 2
    return sql, args


def _cursor(after: str) -> tuple[int, str] | None:
    at, _, key = (after or "").partition("|")
    return (int(at), key) if key and at.lstrip("-").isdigit() else None


def _unlinked_page(store, section: str, kind: str | None, q: str, after: str) -> tuple[list, str | None]:
    """Unlinked emails, newest first, continuing after the last one shown. COALESCE keeps undated emails; the id
    separates the ones that share a time."""
    where, args = _mail_filter(kind, q)
    where += " AND e.kind " + ("<>" if section == "job" else "=") + " 'unknown'"
    cur = _cursor(after)
    if cur:
        where += (" AND COALESCE(e.received_at, 0) <= ? AND (COALESCE(e.received_at, 0) < ? OR e.id < ?)")
        args += [cur[0], cur[0], cur[1]]
    rows = store.db.execute(
        "SELECT * FROM email_events e WHERE e.matched_job_id IS NULL" + where
        + " ORDER BY COALESCE(e.received_at, 0) DESC, e.id DESC LIMIT ?", (*args, MAIL_PAGE + 1)).fetchall()
    more = None
    if len(rows) > MAIL_PAGE:
        rows = rows[:MAIL_PAGE]
        more = f"{rows[-1]['received_at'] or 0}|{rows[-1]['id']}"
    return [_row_to_event(r) for r in rows], more


def _linked_page(store, kind: str | None, q: str, after: str) -> tuple[list, str | None]:
    """Postings with mail, the newest email first, continuing after the last posting shown."""
    where, args = _mail_filter(kind, q)
    having, hargs = "", []
    cur = _cursor(after)
    if cur:
        having = " HAVING (latest < ? OR (latest = ? AND e.matched_job_id < ?))"
        hargs = [cur[0], cur[0], cur[1]]
    found = store.db.execute(
        "SELECT e.matched_job_id, MAX(COALESCE(e.received_at, 0)) AS latest FROM email_events e JOIN jobs j ON "
        "j.id = e.matched_job_id WHERE 1=1" + where + " GROUP BY e.matched_job_id" + having
        + " ORDER BY latest DESC, e.matched_job_id DESC LIMIT ?", (*args, *hargs, LINKED_PAGE + 1)).fetchall()
    more = None
    if len(found) > LINKED_PAGE:
        found = found[:LINKED_PAGE]
        more = f"{found[-1][1]}|{found[-1][0]}"
    if not found:
        return [], None
    marks = ",".join("?" * len(found))
    rows = store.db.execute(
        "SELECT e.*, j.company AS job_company, j.title AS job_title, j.source AS job_source, j.url AS job_url "
        f"FROM email_events e JOIN jobs j ON j.id = e.matched_job_id WHERE e.matched_job_id IN ({marks})" + where
        + " ORDER BY e.received_at DESC", (*[r[0] for r in found], *args)).fetchall()
    groups: dict[str, dict] = {r[0]: None for r in found}
    for r in rows:
        g = groups[r["matched_job_id"]]
        if g is None:
            g = groups[r["matched_job_id"]] = {
                "job_id": r["matched_job_id"], "company": r["job_company"], "title": r["job_title"],
                "source": r["job_source"], "url": r["job_url"], "events": []}
        g["events"].append(_row_to_event(r))
    return [g for g in groups.values() if g], more


def _empty_tally() -> dict:
    return {"applied": 0, "rejected": 0, "interview": 0, "offer": 0, "assessment": 0, "followup": 0,
            "emails": {"applied": 0, "rejected": 0, "interview": 0, "offer": 0,
                       "assessment": 0, "followup": 0, "unknown": 0},
            "response_rate": None}


def assessments_data(store) -> dict:
    """The Assessments tab: every assessment round with its countdown."""
    from .. import assessments
    if not _has_table(store, "email_events"):
        return {"items": [], "stats": {"todo": 0}, "now": int(time.time())}
    return enrich_assessments(store, assessments.build(store))


def _posting_card(store, r, how: str | None = None) -> dict:
    """What you need to prepare for one posting an email is about: its title and link, when and how it was applied
    to, and the skills its description asks for, split into the ones your fact base backs and the ones it does not."""
    out = {"id": r["id"], "title": r["title"], "company": r["company"], "url": r["url"] or "",
           "applied_at": r["applied_at"], "by": how or "you", "tracked": r["status"] == "applied",
           "have": [], "lack": [], "other": []}
    try:
        from .. import factbase
        for term, _ in factbase.get().find(r["description"] or ""):
            bucket = "have" if term.status in ("safe", "cert") else "lack" if term.status == "forbidden" else "other"
            if term.canonical not in out[bucket] and len(out[bucket]) < 8:
                out[bucket].append(term.canonical)
    except Exception:  # noqa: BLE001
        pass
    return out


def enrich_assessments(store, data: dict) -> dict:
    """Each assessment round gets `postings`: the applications it is for, found from the emails' own links to postings
    first, then from the company's applied postings whose title matches a role the round names."""
    from difflib import SequenceMatcher
    from ..normalize import norm_company, norm_title
    by_bot = {r[0] for r in store.db.execute("SELECT job_id FROM apply_queue WHERE state IN ('submitted','unconfirmed')")} \
        if _has_table(store, "apply_queue") else set()
    for item in data.get("items", []):
        found: dict = {}
        ids = [e.get("id") for e in item.get("events", []) if e.get("id")]
        roles_n = [norm_title(x) for x in item.get("roles") or []]
        if ids:
            q = ",".join("?" * len(ids))
            for r in store.db.execute(
                    f"SELECT DISTINCT j.* FROM email_events e JOIN jobs j ON j.id = e.matched_job_id "
                    f"WHERE e.id IN ({q})", ids).fetchall():
                # An email-linked posting counts when its title fits a role the round names (or none is named).
                if not roles_n or any(SequenceMatcher(None, rn, r["title_norm"] or "").ratio() >= 0.5 for rn in roles_n):
                    found[r["id"]] = r
        cn = norm_company(item.get("company") or "")
        if cn:
            applied = store.db.execute(
                "SELECT * FROM jobs WHERE company_norm = ? AND status = 'applied' ORDER BY applied_at DESC LIMIT 40",
                (cn,)).fetchall()
            everything = None
            for role in item.get("roles") or []:
                rn = norm_title(role)
                best = max(applied, key=lambda r: SequenceMatcher(None, rn, r["title_norm"] or "").ratio(), default=None)
                if best is not None and SequenceMatcher(None, rn, best["title_norm"] or "").ratio() >= 0.6:
                    found.setdefault(best["id"], best)
                    continue
                # Not marked applied (an application made by hand and never recorded): the company's posting that
                # reads most like the role, so there is still a description and a link to prepare from.
                if everything is None:
                    everything = store.db.execute(
                        "SELECT * FROM jobs WHERE company_norm = ? AND COALESCE(source,'') != 'mail' LIMIT 600", (cn,)).fetchall()
                best = max(everything, key=lambda r: SequenceMatcher(None, rn, r["title_norm"] or "").ratio(), default=None)
                if best is not None and SequenceMatcher(None, rn, best["title_norm"] or "").ratio() >= 0.7:
                    found.setdefault(best["id"], best)
        item["postings"] = [_posting_card(store, r, "the bot" if r["id"] in by_bot else "you")
                            for r in found.values() if (r["source"] or "") != "mail"][:6]
    from .. import followups
    data["items"] = [followups.describe_assessment(store, i) for i in data.get("items", [])]
    return data


def mail_event(store, event_id: str) -> dict:
    """One email in full, for the dashboard's "Read the email": the stored
    text (the whole body when the scanner kept it, else the 2,000-character
    snippet) and its links, best first."""
    from .. import mail as mail_mod
    if not _has_table(store, "email_events"):
        return {"error": "no email archive yet"}
    mail_mod.ensure_schema(store)
    r = store.db.execute("SELECT * FROM email_events WHERE id=?", (event_id,)).fetchone()
    if not r:
        return {"error": "unknown email"}
    attempt = None
    if _has_table(store, "submission_mail"):
        link = store.db.execute(
            "SELECT a.id,a.submitted_at,a.time_source,m.evidence FROM submission_mail m "
            "JOIN submission_attempts a ON a.id=m.attempt_id "
            "WHERE m.mail_id=? AND a.job_id=? AND m.kind=?",
            (r["id"], r["matched_job_id"], r["kind"])).fetchone()
        attempt = dict(link) if link else None
    return {"id": r["id"], "subject": r["subject"], "from_addr": r["from_addr"],
            "received_at": r["received_at"], "kind": r["kind"], "attempt": attempt,
            "text": r["body"] or r["snippet"] or "", "full": bool(r["body"]),
            "links": json.loads(r["links"] or "[]")}


def assessment_done(store, key: str, done: bool) -> dict:
    from .. import assessments
    if not key:
        return {"error": "no assessment key"}
    return assessments.set_done(store, key, done)


def assessment_dismiss(store, key: str, dismissed: bool) -> dict:
    from .. import assessments
    if not key:
        return {"error": "no assessment key"}
    return assessments.set_dismissed(store, key, dismissed)


def assessment_result(store, body: dict) -> dict:
    from .. import assessments
    if not body.get("key"):
        return {"error": "no assessment key"}
    return assessments.set_result(store, body["key"], body.get("result") or None, body.get("note") or "")


def assessment_practice(store, body: dict) -> dict:
    """Log one timed practice set, or remove one by id."""
    from .. import assessments
    if body.get("remove") is not None:
        try:
            return assessments.remove_practice(store, int(body["remove"]))
        except (TypeError, ValueError):
            return {"error": "no practice id"}
    return assessments.add_practice(store, body.get("platform") or "", body.get("minutes"), body.get("solved"),
                                    body.get("total"), body.get("note") or "")


def mail_tally(store) -> dict:
    """Distinct applications, not raw email counts - one job that sends two
    "still under review" emails must not count as two applications, and a job
    that is both applied-to and later rejected genuinely belongs in both
    tallies at once (it WAS applied to, and it WAS rejected).

    An application is identified by its matched job when there is one, and by
    its normalized company guess otherwise - unmatched mail is still a real
    application, just not one linked to a specific posting.
    """
    from .. import mail as mail_mod
    from ..normalize import norm_company
    if not _has_table(store, "email_events"):
        return _empty_tally()
    mail_mod.ensure_schema(store)
    rows = store.db.execute(
        "SELECT id, matched_job_id, company_guess, kind FROM email_events "
        "WHERE kind != 'unknown'").fetchall()
    by_identity: dict[str, set] = {}
    for r in rows:
        # Diagnosed live: rows with neither a matched job nor a company guess
        # all normalized to the SAME identity ("guess:"), so 170 applied
        # emails collapsed into one application and the chip read 55. An
        # email nothing can be grouped by counts as its own application.
        if r["matched_job_id"]:
            identity = r["matched_job_id"]
        elif r["company_guess"] and norm_company(r["company_guess"]):
            identity = f"guess:{norm_company(r['company_guess'])}"
        else:
            identity = f"row:{r['id']}"
        by_identity.setdefault(identity, set()).add(r["kind"])

    # An assessment invitation is an application too - P&G's arrived a minute
    # after the application, and some invites are the only email a company
    # sends before its verdict.
    applied = sum(1 for kinds in by_identity.values() if kinds & {"applied", "assessment"})
    rejected = sum(1 for kinds in by_identity.values() if "rejected" in kinds)
    interview = sum(1 for kinds in by_identity.values() if "interview" in kinds)
    offer = sum(1 for kinds in by_identity.values() if "offer" in kinds)
    assessment = sum(1 for kinds in by_identity.values() if "assessment" in kinds)
    # Raw email counts per kind, alongside the distinct-application tally:
    # the chips show these, because clicking a chip lists emails, and the
    # number on it has to be the number of things that click shows.
    followup = sum(1 for kinds in by_identity.values() if "followup" in kinds)
    emails = {k: 0 for k in ("applied", "rejected", "interview", "offer", "assessment", "followup",
                             "unknown")}
    for r in store.db.execute(
            "SELECT kind, COUNT(*) n FROM email_events GROUP BY kind"):
        if r["kind"] in emails:
            emails[r["kind"]] = r["n"]
    return {"applied": applied, "rejected": rejected, "interview": interview,
            "offer": offer, "assessment": assessment, "followup": followup, "emails": emails,
            "response_rate": (round((rejected + interview + offer) / applied, 2)
                              if applied else None)}


def _row_to_event(r) -> dict:
    return {"id": r["id"], "from_addr": r["from_addr"], "subject": r["subject"],
            "received_at": r["received_at"], "snippet": (r["snippet"] or "")[:400],
            "kind": r["kind"], "classifier": r["classifier"],
            "confidence": r["confidence"], "company_guess": r["company_guess"],
            "title_guess": r["title_guess"], "match_status": r["match_status"]}


def mail_link(store, event_id: str, job_id: str | None) -> dict:
    """Manually attach (or detach, with job_id=None) an unmatched email."""
    if not _has_table(store, "email_events"):
        return {"error": "no email archive yet - run a mail scan first"}
    row = store.db.execute(
        "SELECT id FROM email_events WHERE id=?", (event_id,)).fetchone()
    if not row:
        return {"error": "unknown event"}
    if job_id:
        exists = store.db.execute(
            "SELECT 1 FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not exists:
            return {"error": "unknown job id"}
    from .. import submission_mail
    with store.db:
        submission_mail.ensure_schema(store.db)
        store.db.execute(
            "UPDATE email_events SET matched_job_id=?, match_status=? WHERE id=?",
            (job_id, "manual" if job_id else "none", event_id))
        if job_id:
            store.db.execute("DELETE FROM submission_mail_detached WHERE mail_id=?", (event_id,))
        else:
            store.db.execute("INSERT OR IGNORE INTO submission_mail_detached VALUES (?)", (event_id,))
        from .. import applications
        applications.sync_from_mail(store, commit=False)
    return {"ok": True}


def mail_dismiss(store, event_id: str) -> dict:
    if not _has_table(store, "email_events"):
        return {"error": "no email archive yet"}
    with store.db:
        cur = store.db.execute(
            "UPDATE email_events SET kind='unknown', classifier='manual', "
            "confidence=1.0, matched_job_id=NULL, match_confidence=NULL, "
            "match_status='none' WHERE id=?", (event_id,))
        if cur.rowcount:
            from .. import applications
            applications.sync_from_mail(store, commit=False)
    return {"ok": True} if cur.rowcount else {"error": "unknown event"}


def factbase_data() -> dict:
    from ..factbase import FactBase
    fb = FactBase()
    return {"counts": fb.counts(),
            "confirm": [{"term": t.canonical, "question": t.question}
                        for t in fb.terms if t.status == "confirm"]}


def resolve_confirm(term: str, decision: str, evidence: str) -> dict:
    """Move a `confirm` term into safe or forbidden, editing factbase.yaml."""
    if decision not in ("safe", "forbidden"):
        return {"ok": False, "error": "decision must be safe or forbidden"}

    path = config.ROOT / "factbase.yaml"
    if not path.is_file():
        return {"ok": False, "error": "run `python -m jobfinder init` first: there is no factbase.yaml yet"}
    raw = path.read_bytes().decode("utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")

    # Validate against the PARSED yaml, not a string search. Searching the raw
    # text for "confirm" near the match let forbidden terms through, which is
    # exactly the direction this must never fail in.
    import yaml as _yaml
    data = _yaml.safe_load(text) or {}
    awaiting = {e["term"] for e in (data.get("confirm") or [])}
    if term not in awaiting:
        known = any(term == e.get("term")
                    for key in ("safe", "cert", "forbidden")
                    for e in (data.get(key) or []))
        return {"ok": False,
                "error": (f"{term} is not awaiting confirmation"
                          if known else f"{term} not found in factbase.yaml")}

    m = re.search(r"^\s*-\s*\{term:\s*" + re.escape(term) + r"\b[^}]*\}",
                  text, re.M)
    if not m:
        return {"ok": False, "error": f"could not locate the {term} entry to move"}
    block = m.group(0)
    text = text.replace(block + "\n", "").replace(block, "")
    if decision == "safe":
        entry = (f'  - {{term: {term}, families: [B], '
                 f'evidence: "{evidence.strip() or "owner confirmed"}"}}')
        anchor = "\n# ---------------------------------------------------------------------------\n# CERT-BACKED"
    else:
        entry = (f'  - {{term: {term}, '
                 f'reason: "{evidence.strip() or "owner confirmed not applicable"}"}}')
        anchor = "\n# ---------------------------------------------------------------------------\n# TRACKED"
    idx = text.find(anchor)
    if idx == -1:
        text += "\n" + entry + "\n"
    else:
        text = text[:idx] + "\n" + entry + "\n" + text[idx:]

    path.write_bytes(text.replace("\n", nl).encode("utf-8"))
    return {"ok": True, "term": term, "decision": decision,
            "next": "Run 'tag' to re-apply the fact base to every posting."}


_MODELS_CACHE = {"at": 0.0, "models": []}


BOT_PAGE = 200


def bot_rows(store, params: dict) -> dict:
    """One page of the bot's attempts: ?state= one outcome, ?after=<next>."""
    from .. import applications
    one = lambda k: ((params.get(k) or [""])[0] or "").strip()  # noqa: E731
    return applications.tracker(store, limit=BOT_PAGE, bot_only=True, state=one("state") or None, after=one("after"))


# What the bot did not send, as the Bot tab's "Left for you" sub-tab lists it. Submitted and closed ones are not here.
LEFT_STATES = ("needs_answers", "trap", "human_check", "captcha", "signin", "unconfirmed", "not_received", "failed",
               "ineligible", "no_bots")
LEFT_PAGE = 50
_LEFT_FROM = ("FROM apply_queue q JOIN jobs j ON j.id = q.job_id WHERE q.state IN (%s) "
              "AND COALESCE(j.status, 'new') NOT IN ('applied', 'skipped', 'closed') AND j.gone_at IS NULL"
              % ",".join("?" * len(LEFT_STATES)))


def _left_questions(detail: str | None) -> list[dict]:
    """The questions a posting stopped on, as the queue recorded them."""
    try:
        rows = json.loads(detail or "[]")
    except ValueError:
        return []
    return [{"label": str(q.get("label") or ""), "why": str(q.get("why") or ""),
             "options": [str(o) for o in (q.get("options") or [])[:12]], "more": max(0, len(q.get("options") or []) - 12)}
            for q in (rows if isinstance(rows, list) else []) if isinstance(q, dict)]


def bot_left(store, params: dict) -> dict:
    """One card per posting the bot left: ?state= one outcome, ?q= company or title, ?sort=best (else the newest
    attempt first), ?limit= how many cards."""
    from ..filler import queue, run as frun
    queue.ensure_schema(store)
    one = lambda k: ((params.get(k) or [""])[0] or "").strip()  # noqa: E731
    try:
        limit = max(1, min(1000, int(one("limit") or LEFT_PAGE)))
    except ValueError:
        limit = LEFT_PAGE
    where, args = _LEFT_FROM, list(LEFT_STATES)
    if one("q"):
        where += " AND (j.company LIKE ? OR j.title LIKE ?)"
        args += [f"%{one('q')}%"] * 2
    counts = {r[0]: r[1] for r in store.db.execute(f"SELECT q.state, COUNT(*) {where} GROUP BY q.state", args)}
    if one("state") in LEFT_STATES:
        where += " AND q.state = ?"
        args.append(one("state"))
    rows = store.db.execute(
        "SELECT j.*, q.state AS q_state, q.reason AS q_reason, q.detail AS q_detail, q.tries AS q_tries, "
        f"q.updated_at AS q_at, q.url AS q_url {where} ORDER BY q.updated_at DESC, j.id", args).fetchall()
    now = int(time.time())
    if one("sort") == "best":
        rows = sorted(rows, key=lambda r: -rank.priority(r, now))
    jobs = []
    for r in rows[:limit]:
        card = _row_to_job(r, now=now)
        url = str(r["q_url"] or "")
        card["bot"] = {"state": r["q_state"], "reason": r["q_reason"] or "", "tries": r["q_tries"] or 0,
                       "at": r["q_at"], "url": url if url.lower().startswith(("http://", "https://")) else "",
                       "platform": frun.platform_of(url or r["url"] or ""),
                       "questions": _left_questions(r["q_detail"])}
        jobs.append(card)
    return {"jobs": jobs, "counts": counts, "total": len(rows), "more": max(0, len(rows) - limit)}


def bot_data(store, params: dict | None = None) -> dict:
    """The Bot tab: every application with what the employers' emails said, the systems the bot covers, and its
    accounts."""
    from .. import accounts
    from ..filler import run as frun
    out = bot_rows(store, params or {})
    out["coverage"] = memo("bot_coverage", db_stamp(store), lambda: frun.coverage(store), ttl=600)
    accounts.ensure_schema(store)
    out["accounts"] = {r[0]: r[1] for r in store.db.execute(
        "SELECT status, COUNT(*) FROM site_accounts WHERE platform='workday' GROUP BY status")}
    out["account_log"] = accounts.events(store, limit=15)
    from ..filler import greenhouse
    out["greenhouse_codes"] = greenhouse.code_asks(store)
    from .. import focus
    out["prefer_days_default"] = focus.bot_prefer_days()
    try:
        import keyring
        from ..answers import get, load_profile
        from ..filler.signin import shared_ref
        login = get(load_profile(), "accounts.workday_login") or get(load_profile(), "identity.email")
        out["workday_password_saved"] = bool(login and keyring.get_password(shared_ref("workday"), login))
    except Exception:  # noqa: BLE001
        out["workday_password_saved"] = None
    return out


def answers_data(store) -> dict:
    """The Answers tab: the editable profile and how much of the harvested
    forms it answers."""
    from .. import answers
    return {"profile": answers.profile_view(), "coverage": answers.coverage(store)}


def answers_save(updates: dict) -> dict:
    from .. import answers
    return answers.save_profile(updates)


def people_for_job(store, job_id: str) -> dict:
    from .. import people
    return people.for_job(store, job_id)


def people_all(store) -> dict:
    from .. import people
    return {**people.all_people(store), **people.overview(store)}


def people_job_outreach(store, body: dict) -> dict:
    from .. import people
    return people.set_job_outreach(store, body.get("job_id") or "", body.get("status") or None, body.get("note") or "")


def people_add(store, body: dict) -> dict:
    from .. import people
    company = body.get("company") or ""
    if not company and body.get("job_id"):
        row = store.db.execute("SELECT company FROM jobs WHERE id=?", (body["job_id"],)).fetchone()
        company = row["company"] if row else ""
    return people.add_person(store, body.get("name", ""), company, body.get("title", ""),
                             body.get("profile_url", ""), body.get("relation", "employee"),
                             notes=body.get("notes", ""), knows=body.get("knows", ""))


def people_log(store, body: dict) -> dict:
    from .. import people
    try:
        pid = int(body.get("person_id"))
    except (TypeError, ValueError):
        return {"error": "person_id is required"}
    return people.log_outreach(store, pid, body.get("status", ""), body.get("job_id") or None,
                               note=body.get("note", ""))


def people_import(store, body: dict) -> dict:
    from .. import people
    return people.import_connections(store, body.get("csv", ""))


def people_remove(store, body: dict) -> dict:
    from .. import people
    try:
        return people.remove_person(store, int(body.get("person_id")))
    except (TypeError, ValueError):
        return {"error": "person_id is required"}


def _cached_models(llm_mod, ttl: float = 30.0) -> list:
    """The page asks for the model list on every render; LM Studio answers
    in ~100ms when up but takes the full timeout when down. Cache it."""
    now = time.time()
    if now - _MODELS_CACHE["at"] > ttl:
        _MODELS_CACHE["models"] = llm_mod.available_models(timeout=3.0)
        _MODELS_CACHE["at"] = now
    return _MODELS_CACHE["models"]


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

# -- what the routes call: the same functions behind the memo ------------------
# summary(), list_jobs() and the rest stay uncached so they can be called and
# tested directly.

def cached_summary(store) -> dict:
    s = dict(memo(("summary",), db_stamp(store), lambda: summary(store)))
    # A stat of the source files and a 60-second tracker read: never stale.
    s["code_changed_at"] = code_changed_since_start()
    s["supervised"] = SUPERVISED
    with TASK_LOCK:
        s["busy_with"] = [t["key"] for t in TASKS.values() if t["state"] == "running"]
    try:
        s["assessments_todo"] = cached_assessments(store)["stats"].get("todo", 0)
    except Exception:  # noqa: BLE001 - a summary must never fail on the tracker
        s["assessments_todo"] = 0
    s["followups_open"] = _followups_open(store)
    return s


def cached_list_jobs(store, params: dict) -> dict:
    return memo(("jobs", _params_key(params)), db_stamp(store),
                lambda: list_jobs(store, params))


def cached_sources(store) -> dict:
    return memo(("sources",), (db_stamp(store), _file_stamp(config.SOURCES)),
                lambda: sources_data(store))


def cached_answers(store) -> dict:
    from .. import answers
    stamp = (db_stamp(store), _file_stamp(answers.PROFILE_LOCAL),
             _file_stamp(answers.PROFILE_EXAMPLE))
    return memo(("answers",), stamp, lambda: answers_data(store))


def cached_mail(store, params: dict) -> dict:
    return memo(("mail", _params_key(params)), db_stamp(store),
                lambda: mail_data(store, params))


def cached_assessments(store) -> dict:
    # Deadlines pass without the database changing, so this one expires sooner.
    return memo(("assessments",), db_stamp(store), lambda: assessments_data(store), ttl=60.0)


WARM_VIEWS = ("today", "watchlist", "offcycle", "campus", "finance", "hr", "robotics", "queued", "applied", "all")


def warm(store) -> int:
    """Compute what each tab asks for first, so the first click on it is a hit.
    Returns how many of them worked; one failing must not stop the rest."""
    jobs = [lambda v=v: cached_list_jobs(store, {"view": [v]}) for v in WARM_VIEWS]
    n = 0
    for fn in (lambda: cached_summary(store), *jobs, lambda: cached_sources(store),
               lambda: cached_mail(store, {}), lambda: cached_assessments(store),
               lambda: cached_answers(store)):
        try:
            fn()
            n += 1
        except Exception as exc:  # noqa: BLE001 - warming is best effort
            _log_error("warm-up", exc)
    return n


def start_warmer(db_path: str, every: float = 10.0, refresh: float = 600.0) -> threading.Thread:
    """Keep the memo warm: once at start, again after the database has changed
    and then held still for one interval (a poll writes for minutes, and warming
    during it would only compete with it), and every `refresh` seconds so what
    drifts with the clock does not go stale."""
    def run():
        warmed_stamp, warmed_at, prev = None, 0.0, None
        while True:
            try:
                stamp = db_stamp(db_path)
                if (warmed_stamp is None or (stamp != warmed_stamp and stamp == prev)
                        or time.time() - warmed_at > refresh):
                    warm(Store(db_path))
                    warmed_stamp, warmed_at = db_stamp(db_path), time.time()
                    prev = warmed_stamp
                else:
                    prev = stamp
            except Exception as exc:  # noqa: BLE001 - the page must not depend on this
                _log_error("warm-up", exc)
            time.sleep(every)

    t = threading.Thread(target=run, name="jobfinder-warmer", daemon=True)
    t.start()
    return t


def make_handler(db_path: str, root: Path):
    class Handler(BaseHTTPRequestHandler):
        server_version = "jobfinder"

        # -- plumbing ------------------------------------------------------
        def _send(self, code: int, body: bytes, ctype: str):
            # A browser that navigated away mid-response aborts the socket
            # (WinError 10053 / EPIPE). That is the client's business, not an
            # error, and trying to write a 500 to the same dead socket only
            # produces a second traceback.
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError,
                    BrokenPipeError):
                self.close_connection = True

        def _json(self, obj, code: int = 200):
            self._send(code, json.dumps(obj).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _store(self):
            return Store(db_path)

        def log_message(self, *args):
            pass

        # -- routes --------------------------------------------------------
        def do_GET(self):  # noqa: N802
            parsed = urlparse(self.path)
            path, params = parsed.path.rstrip("/") or "/", parse_qs(parsed.query)
            try:
                if path == "/":
                    return self._send(200, APP_HTML.read_bytes(),
                                      "text/html; charset=utf-8")
                if path == "/api/summary":
                    return self._json(cached_summary(self._store()))
                if path == "/api/jobs":
                    return self._json(cached_list_jobs(self._store(), params))
                if path.startswith("/api/job/"):
                    jid = path.rsplit("/", 1)[-1]
                    row = self._store().db.execute(
                        "SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
                    if not row:
                        return self._json({"error": "not found"}, 404)
                    return self._json(_row_to_job(row, full=True))
                if path == "/api/briefs":
                    return self._json(brief_snapshots(self._store()))
                if path.startswith("/api/brief/"):
                    bid = int(path.rsplit("/", 1)[-1])
                    return self._json(brief_jobs(
                        self._store(), bid,
                        sort=params.get("sort", ["score"])[0],
                        show=params.get("show", ["all"])[0]))
                if path == "/api/sources":
                    return self._json(cached_sources(self._store()))
                if path == "/api/models":
                    from .. import llm as llm_mod
                    models = _cached_models(llm_mod)
                    store = self._store()
                    cached = {}
                    if models:
                        try:
                            llm_mod.ensure_schema(store)
                            cached = {r["model"]: r["n"] for r in store.db.execute(
                                "SELECT model, COUNT(*) n FROM llm_verdicts "
                                "WHERE version=? GROUP BY model",
                                (llm_mod.PROMPT_VERSION,))}
                        except Exception:  # noqa: BLE001
                            cached = {}
                    return self._json({
                        "available": bool(models), "models": models,
                        "preferred": llm_mod.PREFERRED,
                        "picked": llm_mod.pick_model() if models else None,
                        "url": llm_mod.DEFAULT_URL, "cached": cached})
                if path == "/api/factbase":
                    return self._json(factbase_data())
                if path == "/api/mail":
                    return self._json(cached_mail(self._store(), params))
                if path == "/api/assessments":
                    return self._json(cached_assessments(self._store()))
                if path == "/api/followups":
                    return self._json(followups_data(self._store()))
                if path == "/api/mail/maybe":
                    return self._json(maybe_data(self._store()))
                if path == "/api/mail/event":
                    return self._json(mail_event(self._store(), (params.get("id") or [""])[0]))
                if path == "/api/pipeline":         # applications and the emails that answered them
                    from .. import pipeline
                    return self._json(pipeline.data(self._store(), params))
                if path == "/api/busy":           # for the supervisor: never restart mid-task
                    with TASK_LOCK:
                        running = [t["key"] for t in TASKS.values() if t["state"] == "running"]
                    return self._json({"busy": bool(running), "tasks": running})
                if path == "/api/bot":
                    from ..filler import run as _run
                    with TASK_LOCK:
                        live = [t["key"] for t in TASKS.values() if t["state"] == "running" and t["key"].startswith("apply_")]
                    return self._json({**bot_data(self._store(), params), "bot_running": live,
                                       "stop_asked": _run.stop_requested()})
                if path == "/api/bot/left":       # the "Left for you" cards
                    return self._json(bot_left(self._store(), params))
                if path == "/api/bot/rows":       # the next page of the attempts table
                    return self._json(bot_rows(self._store(), params))
                if path == "/api/bot/live":       # the current (or last) batch, read from its log as it is written
                    from ..filler import livelog
                    from ..filler import run as _run
                    return self._json({**livelog.parse(), "stop_asked": _run.stop_requested(),
                                       "stop_now": _run.stop_now_requested()})
                if path == "/api/answers":
                    return self._json(cached_answers(self._store()))
                if path == "/api/people":
                    job = (params.get("job") or [""])[0]
                    return self._json(people_for_job(self._store(), job) if job
                                      else people_all(self._store()))
                if path.startswith("/api/task/"):
                    tid = path.rsplit("/", 1)[-1]
                    with TASK_LOCK:
                        t = TASKS.get(tid)
                        return self._json(t or {"error": "unknown task"},
                                          200 if t else 404)
                if path == "/api/files":
                    out = {}
                    for name in ("daily_brief.md", "gaps.md"):
                        f = root / name
                        out[name] = f.read_text(encoding="utf-8") if f.exists() else ""
                    return self._json(out)
                return self._json({"error": "not found"}, 404)
            except Exception as exc:  # noqa: BLE001
                _log_error(self.path, exc)
                return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def do_POST(self):  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            length = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                body = {}
            try:
                if path.startswith("/api/job/") and path.endswith("/check"):
                    from .. import availability
                    return self._json(availability.check_one(self._store(), path.split("/")[-2]))
                if path.startswith("/api/job/"):
                    return self._json(self._update_job(path.rsplit("/", 1)[-1], body))
                if path == "/api/pipeline/export":  # exports/: the CSVs and a copy of each email
                    from .. import pipeline
                    return self._json(pipeline.export(self._store(), root))
                if path == "/api/run":
                    key = LEGACY_COMMANDS.get(body.get("cmd"), body.get("cmd"))
                    if key not in RUNNABLE:
                        return self._json({
                            "error": f"unknown command {body.get('cmd')}",
                            "message": (
                                f"This server process does not know "
                                f"'{body.get('cmd')}'. It is almost certainly "
                                f"running older code than the page - the page is "
                                f"read from disk on every request, the Python is "
                                f"not. Stop it with ctrl-c and start it again."),
                            "known": sorted(RUNNABLE)}, 400)
                    res = start_task(key, root, body.get("model"), body.get("limit"), body.get("per_company"),
                                     body.get("opts") if isinstance(body.get("opts"), dict) else None)
                    if isinstance(res, dict):
                        return self._json(res, 429)
                    return self._json({"task": res})
                if path == "/api/bot/stop":
                    # Asks a running apply batch (started here or from a terminal) to start no new posting; the
                    # applications already open finish, so nothing is cut off halfway through Submit.
                    from ..filler import run as _run
                    now = bool(body.get("now"))
                    _run.request_stop(now=now)
                    if now:
                        return self._json({"ok": True, "message": "Stop now requested. Pre-submit applications return to the pool "
                                           "at their next step (no try counted). An application whose "
                                           "Submit is already pressed finishes, so nothing is sent twice."})
                    return self._json({"ok": True, "message": "Stop asked for. The postings in progress finish "
                                       "(a minute or two); no new one is started."})
                if path == "/api/factbase/resolve":
                    return self._json(resolve_confirm(
                        body.get("term", ""), body.get("decision", ""),
                        body.get("evidence", "")))
                if path == "/api/mail/link":
                    return self._json(mail_link(
                        self._store(), body.get("event_id", ""),
                        body.get("job_id") or None))
                if path == "/api/mail/dismiss":
                    return self._json(mail_dismiss(self._store(),
                                                   body.get("event_id", "")))
                if path == "/api/followups/state":
                    return self._json(followup_state(self._store(), body))
                if path == "/api/mail/review":
                    return self._json(mail_review(self._store(), body))
                if path == "/api/assessments/done":
                    return self._json(assessment_done(
                        self._store(), body.get("key", ""), bool(body.get("done", True))))
                if path == "/api/assessments/dismiss":
                    return self._json(assessment_dismiss(
                        self._store(), body.get("key", ""), bool(body.get("dismissed", True))))
                if path == "/api/assessments/result":
                    return self._json(assessment_result(self._store(), body))
                if path == "/api/assessments/practice":
                    return self._json(assessment_practice(self._store(), body))
                if path == "/api/queue/clear":
                    return self._json(queue_clear(self._store()))
                if path == "/api/answers/profile":
                    return self._json(answers_save(body.get("updates") or {}))
                if path == "/api/people/add":
                    return self._json(people_add(self._store(), body))
                if path == "/api/people/log":
                    return self._json(people_log(self._store(), body))
                if path == "/api/people/import":
                    return self._json(people_import(self._store(), body))
                if path == "/api/people/joboutreach":
                    return self._json(people_job_outreach(self._store(), body))
                if path == "/api/people/remove":
                    return self._json(people_remove(self._store(), body))
                if path == "/api/export":
                    store = self._store()
                    note = tracker_render.render(store)
                    gaps_render.render(store, str(root / "gaps.md"))
                    return self._json({"ok": True, "note": note})
                return self._json({"error": "not found"}, 404)
            except Exception as exc:  # noqa: BLE001
                _log_error(self.path, exc)
                return self._json({"error": f"{type(exc).__name__}: {exc}"}, 500)

        def _update_job(self, jid: str, body: dict) -> dict:
            store = self._store()
            # A card can stand for several rows - the same requisition posted
            # in several cities. You applied once, so they all move together.
            ids = [jid] + [i for i in (body.get("also") or [])
                           if isinstance(i, str)][:40]
            sets, args = [], []
            if "status" in body:
                status = body["status"]
                if status not in ("new", "queued", "applied", "skipped", "closed"):
                    return {"error": "bad status"}
                sets.append("status=?")
                args.append(status)
                # Stamp the date the tracker CSV wants, without clobbering an
                # earlier one if the row is toggled twice.
                if status == "applied":
                    sets.append("applied_at=COALESCE(applied_at, ?)")
                    args.append(int(time.time()))
                elif status == "new":
                    # Reset undoes an applied mark: the date goes too, or "Have you applied to X before?" still reads
                    # Yes from it.
                    sets.append("applied_at=NULL")
            if "referral" in body:
                sets.append("referral=?")
                args.append(1 if body["referral"] else 0)
            if "notes" in body:
                sets.append("notes=?")
                args.append(str(body["notes"])[:4000])
            if not sets:
                return {"error": "nothing to update"}
            marks = ",".join("?" for _ in ids)
            store.db.execute(
                f"UPDATE jobs SET {', '.join(sets)} WHERE id IN ({marks})",
                (*args, *ids))
            store.db.commit()
            row = store.db.execute("SELECT * FROM jobs WHERE id=?",
                                   (jid,)).fetchone()
            return _row_to_job(row) if row else {"error": "not found"}

    return Handler


def serve(db_path: str = "jobs.db", port: int = DEFAULT_PORT,
          root: Path | None = None, open_browser: bool = True):
    root = root or Path.cwd()
    handler = make_handler(db_path, root)
    # A port that is taken, or that Windows has reserved (WinError 10013, Hyper-V/WinNAT ranges), moves on to the next
    # one; after 400 tries the system picks a free one.
    httpd = None
    for candidate in [*range(port, port + 400), 0]:
        try:
            httpd = ThreadingHTTPServer(("127.0.0.1", candidate), handler)
            break
        except OSError as e:
            if candidate == 0:
                raise
            if candidate == port:
                print(f"Port {port} is not available ({e.strerror or e}); looking for a free one.")
    actual = httpd.server_address[1]
    if actual != port:
        print(f"Using port {actual} instead of {port}.")
    port = actual
    url = f"http://127.0.0.1:{port}"
    print(f"JobFinder UI on {url}   (ctrl-c to stop)")
    print("Bound to loopback only - not reachable from the network.")
    start_warmer(db_path)          # the first click on each tab should not wait for a computation
    from .. import availability
    availability.start_verifier(db_path)   # asks the job sites about the postings that matter, every six hours
    from .. import discovery
    discovery.start_schedule(db_path)      # board discovery: list links weekly, the other finders monthly
    from .. import mailwatch
    if mailwatch.start(db_path, root, slot=claim_slot):   # JF_MAIL_WATCH=0 turns it off
        print("Watching the inbox: new mail is scanned as it arrives (JF_MAIL_WATCH=0 turns this off).")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        httpd.server_close()


# ---------------------------------------------------------------------------
# reload on code changes
# ---------------------------------------------------------------------------

def _code_stamp() -> float:
    try:
        return max(p.stat().st_mtime for p in PACKAGE_DIR.rglob("*.py"))
    except (OSError, ValueError):
        return 0.0


def _imports_ok() -> str:
    """'' when the changed code imports cleanly, else the error (a half-saved
    file must not take the dashboard down)."""
    r = subprocess.run([sys.executable, "-c", "import jobfinder.cli, jobfinder.web.server, jobfinder.filler.run"],
                       cwd=str(PACKAGE_DIR.parent), capture_output=True, text=True, timeout=120)
    return "" if r.returncode == 0 else (r.stderr.strip().splitlines() or ["import failed"])[-1]


def _busy(port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/busy", timeout=3) as r:
            return bool(json.loads(r.read().decode()).get("busy"))
    except Exception:  # noqa: BLE001 - not answering: not mid-task as far as anyone can tell
        return False


def supervise(db_path: str = "jobs.db", port: int = DEFAULT_PORT, root: Path | None = None,
              open_browser: bool = True, poll: float = 2.0) -> None:
    """Run the dashboard in a child process and restart it whenever a jobfinder .py file changes. A restart waits for a
    running command (a scan, an apply run) to finish, and is skipped while the new code does not import."""
    root = root or Path.cwd()
    argv = [sys.executable, "-m", "jobfinder", "--db", db_path, "serve", "--child", "--port", str(port)]

    def start(first: bool):
        return subprocess.Popen(argv + ([] if first and open_browser else ["--no-open"]), cwd=str(root))

    child = start(True)
    stamp, pending, last_err = _code_stamp(), False, ""
    print("Watching jobfinder/ for code changes; the dashboard restarts by itself after an update.")
    try:
        while True:
            time.sleep(poll)
            if child.poll() is not None:              # it stopped: start it again
                print("dashboard process ended; starting it again")
                time.sleep(1)
                child = start(False)
                continue
            now = _code_stamp()
            if now > stamp:
                stamp, pending = now, True
                time.sleep(1.5)                       # let an editor finish writing several files
                stamp = _code_stamp()
            if not pending:
                continue
            err = _imports_ok()
            if err:
                if err != last_err:
                    print(f"code changed but does not import yet, keeping the running dashboard: {err}")
                last_err = err
                continue
            if _busy(port):
                if not last_err.startswith("busy"):
                    print("code changed; restarting after the running command finishes")
                last_err = "busy"
                continue
            print("code changed; restarting the dashboard")
            child.terminate()
            try:
                child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                child.kill()
            child = start(False)
            pending, last_err = False, ""
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        if child.poll() is None:
            child.terminate()
