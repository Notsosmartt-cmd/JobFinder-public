"""People search for referrals and recruiter outreach.

LinkedIn has no public people API, and its rules forbid software that reads or
acts on its pages - crawlers, bots and browser extensions included. So the
search is split where the rules split it:

- JobFinder builds the searches. For each posting it makes LinkedIn search links that open in your own browser,
where you read the results yourself. - You add the people you pick, by pasting a name, title and profile link. That
is the only way anyone gets into the list, apart from the LinkedIn connections export, which is your own data. -
JobFinder ranks who is warmest for each company and drafts a connection note (under LinkedIn's 300-character limit)
and a follow-up message for each person. You edit and send them yourself. Nothing here sends anything."""
from __future__ import annotations

import csv
import io
import re
import time
from urllib.parse import parse_qs, quote_plus, urlparse

from . import settings
from .normalize import norm_company
from .score import role_family

SCHEMA = """
CREATE TABLE IF NOT EXISTS people (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  name         TEXT NOT NULL,
  title        TEXT,
  company      TEXT,
  company_norm TEXT,
  profile_url  TEXT,
  email        TEXT,
  relation     TEXT NOT NULL DEFAULT 'employee',
  source       TEXT NOT NULL DEFAULT 'manual',
  notes        TEXT,
  added_at     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_people_company ON people(company_norm);
CREATE UNIQUE INDEX IF NOT EXISTS idx_people_url ON people(profile_url) WHERE profile_url IS NOT NULL;

CREATE TABLE IF NOT EXISTS outreach_log (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  person_id   INTEGER NOT NULL,
  job_id      TEXT,
  channel     TEXT NOT NULL,
  status      TEXT NOT NULL,
  note        TEXT,
  updated_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outreach_person ON outreach_log(person_id);
"""

# How warm a path is, highest first. A first-degree connection or someone you
# know can refer you; an alumnus will often take a call; a recruiter can look
# at the application but rarely refers.
RELATIONS = {
    "professor": ("Professor or mentor", 5),
    "maintainer": ("Open-source maintainer", 4),
    "counselor": ("Career office or counselor", 3),
    "event": ("Met at a fair or event", 3),
    "known": ("Someone you know", 5),
    "connection": ("1st-degree connection", 4),
    "second_degree": ("2nd-degree connection", 3),
    "alumni": ("Alumni of your school", 3),
    "hiring_manager": ("Hiring or engineering manager", 2),
    "employee": ("Works there", 2),
    "recruiter": ("Recruiter", 1),
}
STATUSES = ("drafted", "sent", "accepted", "replied", "referred", "declined")
NOTE_LIMIT = 300       # LinkedIn's limit for a connection-request note

ROLE_WORDS = {
    "security": "security engineer", "ai_ml": "machine learning engineer",
    "data_eng": "data engineer", "infra": "site reliability engineer",
    "hardware": "embedded engineer", "qa_test": "test engineer",
    "swe": "software engineer",
}


def _about(key: str) -> str:
    return str(settings.get(f"outreach.{key}", "") or "")


def _fact(title: str) -> str:
    """The sentence about you for this kind of role (settings outreach.facts), else the general one, else nothing."""
    facts = settings.get("outreach.facts", {}) or {}
    return str(facts.get(_family(title)) or facts.get("swe") or "")


def _intro() -> str:
    school = _about("school_name")
    return f"{_about('intro') or 'I am a student'}{' at ' + school if school else ''}, graduating {settings.graduation_text()}."


JOB_STATUSES = {"messaged": "Messaged someone", "none_found": "Nobody found", "skipped": "Skipped"}
FOLLOW_UP_DAYS = 7          # a note sent this long ago with no reply is due a follow-up
REACH_LIMIT = 12

JOB_SCHEMA = """
CREATE TABLE IF NOT EXISTS job_outreach (
  job_id     TEXT PRIMARY KEY,
  status     TEXT NOT NULL,
  note       TEXT,
  updated_at INTEGER NOT NULL
);
"""


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    if "knows" not in {r[1] for r in store.db.execute("PRAGMA table_info(people)")}:
        store.db.execute("ALTER TABLE people ADD COLUMN knows TEXT")
    store.db.executescript(JOB_SCHEMA)
    store.db.commit()


def _employer_norm(company: str | None) -> str:
    from .rank import employer
    return norm_company(employer(company or ""))


def knows_norms(knows: str | None) -> set:
    """The employers named in a person's "knows people at" line, normalized. Split on commas and semicolons."""
    return {n for n in (_employer_norm(x) for x in re.split(r"[;,]", knows or "")) if n}


def contact_companies(store) -> set:
    ensure_schema(store)
    out = set()
    for company, knows in store.db.execute("SELECT company, knows FROM people"):
        if (company or "").strip():
            out.add(_employer_norm(company))
        out |= knows_norms(knows)
    out.discard("")
    return out


def refresh_rank(store) -> set:
    """Tell rank.py which employers have a contact, so its small bonus is current. Returns the set."""
    from . import rank
    try:
        rank.CONTACTS = frozenset(contact_companies(store))
    except Exception:  # noqa: BLE001 - ranking must never fail on the contact list
        rank.CONTACTS = frozenset()
    return set(rank.CONTACTS)


# --------------------------------------------------------------------------
# searches
# --------------------------------------------------------------------------

def _family(title: str) -> str:
    fam = role_family(title or "")
    return fam if fam in ROLE_WORDS else "swe"


def search_links(company: str, title: str = "") -> list[dict]:
    """LinkedIn and web searches for people at `company`, for you to open, warmest path first."""
    people = "https://www.linkedin.com/search/results/people/?keywords="
    first, second = "&network=%5B%22F%22%5D", "&network=%5B%22S%22%5D"
    role = ROLE_WORDS[_family(title)]
    q = quote_plus
    school, slug = _about("school_name"), _about("school_slug")
    short = _about("school_short") or school
    links = [
        {"label": "People you know there", "relation": "connection", "url": people + q(company) + first,
         "why": "Your 1st-degree connections who work there: they can refer you."},
        {"label": f"{short} alumni there", "relation": "alumni",
         "url": f"https://www.linkedin.com/school/{slug}/people/?keywords={q(company)}",
         "why": f"{short} graduates who work there: the likeliest to take a call."},
        {"label": f"{role.title()}s you share a connection with", "relation": "second_degree",
         "url": people + q(f"{company} {role}") + second,
         "why": "People in the role you want whom one of your connections knows."},
        {"label": "University recruiters", "relation": "recruiter", "url": people + q(f"{company} university recruiter"),
         "why": "The people who screen new-grad and intern applications."},
        {"label": "Engineering managers", "relation": "hiring_manager",
         "url": people + q(f"{company} engineering manager"), "why": "The people who hire for the team."},
        {"label": f"{short} alumni (Google)", "relation": "alumni",
         "url": "https://www.google.com/search?q=" + q(f'site:linkedin.com/in "{company}" "{school}"'),
         "why": "Finds alumni LinkedIn's own search misses."},
    ]
    return [x for x in links if x["relation"] != "alumni" or (school and (slug or "google" in x["url"]))]


# --------------------------------------------------------------------------
# the list
# --------------------------------------------------------------------------

def _clean_url(url: str | None) -> str | None:
    if not url:
        return None
    url = url.strip()
    m = re.search(r"linkedin\.com/in/([^/?#\s]+)", url)
    return f"https://www.linkedin.com/in/{m.group(1)}/" if m else url


def add_person(store, name: str, company: str, title: str = "", profile_url: str = "",
               relation: str = "employee", source: str = "manual", notes: str = "",
               email: str = "", knows: str = "") -> dict:
    ensure_schema(store)
    knows = re.sub(r"\s+", " ", knows or "").strip()[:500]
    name = (name or "").strip()
    if not name:
        return {"error": "a name is required"}
    if relation not in RELATIONS:
        return {"error": f"relation must be one of {', '.join(RELATIONS)}"}
    url = _clean_url(profile_url)
    existing = None
    if url:
        existing = store.db.execute("SELECT id FROM people WHERE profile_url=?", (url,)).fetchone()
    if not existing:
        existing = store.db.execute(
            "SELECT id FROM people WHERE lower(name)=lower(?) AND company_norm=?",
            (name, norm_company(company or ""))).fetchone()
    if existing:
        store.db.execute(
            "UPDATE people SET title=COALESCE(NULLIF(?,''), title), company=COALESCE(NULLIF(?,''), company), "
            "company_norm=COALESCE(NULLIF(?,''), company_norm), profile_url=COALESCE(?, profile_url), "
            "relation=?, notes=COALESCE(NULLIF(?,''), notes), knows=COALESCE(NULLIF(?,''), knows) WHERE id=?",
            (title, company, norm_company(company or ""), url, relation, notes, knows, existing["id"]))
        pid = existing["id"]
    else:
        cur = store.db.execute(
            "INSERT INTO people (name, title, company, company_norm, profile_url, email, relation, "
            "source, notes, added_at, knows) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (name, title, company, norm_company(company or ""), url, email or None, relation,
             source, notes, int(time.time()), knows or None))
        pid = cur.lastrowid
    store.db.commit()
    return {"ok": True, "id": pid}


def remove_person(store, person_id: int) -> dict:
    ensure_schema(store)
    store.db.execute("DELETE FROM outreach_log WHERE person_id=?", (person_id,))
    store.db.execute("DELETE FROM people WHERE id=?", (person_id,))
    store.db.commit()
    return {"ok": True}


def parse_connections_csv(text: str) -> list[dict]:
    """LinkedIn's Connections.csv. It opens with a few "Notes:" lines before
    the header row, which a plain csv reader would take as the header."""
    lines = text.lstrip("﻿").splitlines()
    start = next((i for i, l in enumerate(lines)
                  if "First Name" in l and "Last Name" in l), None)
    if start is None:
        return []
    out = []
    for row in csv.DictReader(io.StringIO("\n".join(lines[start:]))):
        name = f"{(row.get('First Name') or '').strip()} {(row.get('Last Name') or '').strip()}".strip()
        if not name:
            continue
        out.append({"name": name, "company": (row.get("Company") or "").strip(),
                    "title": (row.get("Position") or "").strip(),
                    "profile_url": (row.get("URL") or "").strip(),
                    "email": (row.get("Email Address") or "").strip()})
    return out


def import_connections(store, text: str) -> dict:
    rows = parse_connections_csv(text)
    added = 0
    for r in rows:
        res = add_person(store, r["name"], r["company"], r["title"], r["profile_url"],
                         relation="connection", source="linkedin_export", email=r["email"])
        added += 1 if res.get("ok") else 0
    return {"ok": True, "read": len(rows), "saved": added}


# --------------------------------------------------------------------------
# drafts
# --------------------------------------------------------------------------

def job_ref(url: str) -> str:
    """The requisition id a person can look up, when the URL carries one."""
    url = url or ""
    q = parse_qs(urlparse(url).query)
    if q.get("gh_jid"):
        return q["gh_jid"][0]
    m = re.search(r"_(R-?\d{4,}[\w-]*)", url) or re.search(r"/jobs?/(\d{6,})", url)
    return m.group(1) if m else ""


def _first(name: str) -> str:
    return (name or "").split()[0] if name else "there"


def _fit(text: str, limit: int = NOTE_LIMIT) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= limit else text[:limit - 1].rsplit(" ", 1)[0] + "."


def draft_note(person: dict, job: dict | None, company: str) -> str:
    """A connection-request note, at most 300 characters."""
    job = job or {}
    ref = job_ref(job.get("url", ""))
    role = (f"the {job['title']} role" + (f" ({ref})" if ref else "")) if job.get("title") else "a role"
    fact = _fact(job.get("title", ""))
    hi = f"Hi {_first(person['name'])},"
    rel = person.get("relation")
    if rel == "alumni":
        body = f"{_intro()} I'm applying for {role} at {company}. {fact} Would you be open to a quick chat about your team?"
    elif rel == "recruiter":
        body = f"I applied for {role} at {company}. {_intro()} {fact} I'd appreciate a look at my application."
    elif rel in ("known", "connection", "second_degree"):
        body = f"I'm applying for {role} at {company}. Would you be willing to refer me, or point me to the right person?"
    elif rel in ("professor", "counselor"):
        body = f"I'm applying for {role} at {company}. Do you know anyone there I could talk to, or would you be willing to introduce me?"
    elif rel == "maintainer":
        body = f"Thank you for reviewing my pull request. I'm applying for {role} at {company}. Do you know anyone there, or a team that is hiring?"
    elif rel == "event":
        body = f"It was good to meet you. I'm applying for {role} at {company}. {fact} Could I ask you a few questions about the team?"
    else:  # employee, hiring_manager
        body = f"I'm applying for {role} at {company} and would value 10 minutes to hear how your team works. {fact}"
    note = f"{hi} {body}"
    if len(note) > NOTE_LIMIT:              # the ask matters more than the fact
        note = f"{hi} {body.replace(' ' + fact, '')}"
    return _fit(note)


def draft_followup(person: dict, job: dict | None, company: str) -> str:
    """The message after they accept: longer, and the referral ask is explicit."""
    job = job or {}
    ref = job_ref(job.get("url", ""))
    link = job.get("url") or ""
    fact = _fact(job.get("title", ""))
    applied = (f"I applied for {job['title']} at {company}" + (f" (job {ref})" if ref else "") + "."
               if job.get("title") else f"I'm applying to {company}.")
    opening = ("thank you for getting back to me." if person.get("relation") in ("professor", "counselor", "maintainer", "event")
               else "thanks for connecting.")
    lines = [f"Hi {_first(person['name'])}, {opening}", applied,
             f"{_intro()} {fact}".strip()]
    if person.get("relation") == "recruiter":
        lines.append("If my background fits, I'd be grateful if you could take a look at my application.")
    else:
        lines.append("If you think I'd be a good fit, would you be willing to refer me? "
                     "I'm happy to send my resume or answer any questions first.")
    if link:
        lines.append(f"Posting: {link}")
    return "\n\n".join(lines)


# --------------------------------------------------------------------------
# views
# --------------------------------------------------------------------------

def _latest(store, person_id: int) -> dict | None:
    r = store.db.execute(
        "SELECT status, channel, job_id, updated_at FROM outreach_log WHERE person_id=? "
        "ORDER BY updated_at DESC, id DESC LIMIT 1", (person_id,)).fetchone()
    return dict(r) if r else None


def _person_dict(store, r, job, company) -> dict:
    d = dict(r)
    label, warmth = RELATIONS.get(d["relation"], (d["relation"], 0))
    d["relation_label"], d["warmth"] = label, warmth
    d["last"] = _latest(store, d["id"])
    if job is None and d["last"] and d["last"].get("job_id"):     # the People tab: the job you logged
        row = store.db.execute("SELECT id, company, title, url FROM jobs WHERE id=?",
                               (d["last"]["job_id"],)).fetchone()
        job = dict(row) if row else None
    d["note"] = draft_note(d, job, company or d.get("company") or "")
    d["followup"] = draft_followup(d, job, company or d.get("company") or "")
    return d


def for_job(store, job_id: str) -> dict:
    """Everything the People panel on a job card shows."""
    ensure_schema(store)
    job = store.db.execute("SELECT id, company, title, url, referral FROM jobs WHERE id=?",
                           (job_id,)).fetchone()
    if not job:
        return {"error": "unknown job"}
    job = dict(job)
    here = _employer_norm(job["company"])
    # People who work there, and people who know someone there (a professor, the career office).
    rows = [r for r in store.db.execute("SELECT * FROM people").fetchall()
            if r["company_norm"] == norm_company(job["company"])
            or (r["company"] and _employer_norm(r["company"]) == here) or here in knows_norms(r["knows"])]
    people = sorted((_person_dict(store, r, job, job["company"]) for r in rows),
                    key=lambda p: (-p["warmth"], p["name"]))
    return {"job": job, "company": job["company"], "links": search_links(job["company"], job["title"]),
            "people": people, "relations": {k: v[0] for k, v in RELATIONS.items()},
            "note_limit": NOTE_LIMIT, "outreach": job_outreach(store).get(job["id"]),
            "job_statuses": JOB_STATUSES}


def all_people(store) -> dict:
    ensure_schema(store)
    rows = store.db.execute("SELECT * FROM people ORDER BY company_norm, name").fetchall()
    people = [_person_dict(store, r, None, r["company"]) for r in rows]
    by_status = {}
    for p in people:
        s = (p["last"] or {}).get("status", "not contacted")
        by_status[s] = by_status.get(s, 0) + 1
    return {"people": people, "counts": by_status, "relations": {k: v[0] for k, v in RELATIONS.items()},
            "total": len(people)}


# Everything above existed for weeks and held nobody: 581 applications went in cold. Nothing asked for outreach, so
# none happened.

def set_job_outreach(store, job_id: str, status: str | None, note: str = "", now: int | None = None) -> dict:
    ensure_schema(store)
    if not job_id:
        return {"error": "no job"}
    if status is None or status == "":
        store.db.execute("DELETE FROM job_outreach WHERE job_id=?", (job_id,))
    elif status not in JOB_STATUSES:
        return {"error": f"status must be one of {', '.join(JOB_STATUSES)}"}
    else:
        store.db.execute(
            "INSERT INTO job_outreach(job_id, status, note, updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(job_id) DO UPDATE SET status=excluded.status, note=excluded.note, "
            "updated_at=excluded.updated_at", (job_id, status, (note or "")[:500] or None, now or int(time.time())))
    store.db.commit()
    return {"ok": True}


def job_outreach(store) -> dict:
    ensure_schema(store)
    return {r[0]: {"status": r[1], "label": JOB_STATUSES.get(r[1], r[1]), "note": r[2] or "", "updated_at": r[3]}
            for r in store.db.execute("SELECT job_id, status, note, updated_at FROM job_outreach")}


def outreach_answered(store) -> set:
    ensure_schema(store)
    done = {r[0] for r in store.db.execute("SELECT job_id FROM job_outreach")}
    done |= {r[0] for r in store.db.execute("SELECT DISTINCT job_id FROM outreach_log WHERE job_id IS NOT NULL")}
    return done


def follow_ups(store, now: int | None = None, days: int = FOLLOW_UP_DAYS) -> list[dict]:
    """People whose last logged step is a note sent `days` or more ago: write once more, or mark what happened."""
    ensure_schema(store)
    now = now or int(time.time())
    out = []
    for r in store.db.execute("SELECT * FROM people ORDER BY name").fetchall():
        last = _latest(store, r["id"])
        if last and last["status"] == "sent" and now - last["updated_at"] >= days * 86400:
            job = None
            if last.get("job_id"):
                row = store.db.execute("SELECT id, company, title, url FROM jobs WHERE id=?", (last["job_id"],)).fetchone()
                job = dict(row) if row else None
            out.append({"id": r["id"], "name": r["name"], "company": r["company"] or "",
                        "relation_label": RELATIONS.get(r["relation"], (r["relation"], 0))[0],
                        "sent_at": last["updated_at"], "days": (now - last["updated_at"]) // 86400, "job": job})
    return sorted(out, key=lambda x: -x["days"])


def weekly(store, now: int | None = None) -> dict:
    """The week's outreach: notes sent, replies (accepted or replied), referrals; and how many people are saved."""
    ensure_schema(store)
    now = now or int(time.time())
    c = dict(store.db.execute(
        "SELECT status, COUNT(*) FROM outreach_log WHERE updated_at >= ? GROUP BY status", (now - 7 * 86400,)).fetchall())
    return {"sent": c.get("sent", 0), "replies": c.get("accepted", 0) + c.get("replied", 0),
            "referred": c.get("referred", 0),
            "people": store.db.execute("SELECT COUNT(*) FROM people").fetchone()[0]}


def reach_out_first(store, limit: int = REACH_LIMIT, now: int | None = None) -> list[dict]:
    from . import focus, rank
    from .filler import queue
    ensure_schema(store)
    queue.ensure_schema(store)
    now = now or int(time.time())
    contacts = refresh_rank(store)
    answered = job_outreach(store)
    logged = {r[0] for r in store.db.execute("SELECT DISTINCT job_id FROM outreach_log WHERE job_id IS NOT NULL")}
    skip = focus.bot_skip_families()
    hold = focus.outreach_hold_hours() * 3600
    rows = store.db.execute(
        "SELECT j.* FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
        "WHERE j.us = 1 AND j.gone_at IS NULL AND COALESCE(j.status, 'new') NOT IN ('applied', 'closed') "
        "AND j.score >= ? AND (q.state IS NULL OR q.state NOT IN ('submitted', 'unconfirmed', 'gone', 'ineligible')) "
        "ORDER BY j.score DESC, j.first_seen DESC LIMIT 800", (focus.bot_min_score(),)).fetchall()
    people = store.db.execute("SELECT * FROM people").fetchall()
    out, seen = [], set()
    for r in rank.ranked(rows):
        segs = focus.segments(r)
        if not segs or focus.family(r) in skip:
            continue
        here = _employer_norm(r["company"])
        if here in seen or r["id"] in logged or (answered.get(r["id"]) or {}).get("status") in ("none_found", "skipped"):
            continue
        seen.add(here)
        who = [{"id": p["id"], "name": p["name"], "relation_label": RELATIONS.get(p["relation"], (p["relation"], 0))[0],
                "warmth": RELATIONS.get(p["relation"], (p["relation"], 0))[1]}
               for p in people if (p["company"] and _employer_norm(p["company"]) == here) or here in knows_norms(p["knows"])]
        age = now - (r["first_seen"] or now)
        out.append({"id": r["id"], "company": r["company"], "title": r["title"], "url": r["url"],
                    "location": r["location"] or "", "focus": [focus.LABEL[s] for s in segs],
                    "first_seen": r["first_seen"], "has_contact": here in contacts,
                    "people": sorted(who, key=lambda p: (-p["warmth"], p["name"])),
                    "outreach": answered.get(r["id"]),
                    "held_hours": max(0, int((hold - age) // 3600)) if hold and age < hold else 0,
                    "links": search_links(rank.employer(r["company"]), r["title"]),
                    "note": draft_note({"name": "", "relation": "alumni"}, {"title": r["title"], "url": r["url"]},
                                       rank.employer(r["company"]))})
        if len(out) >= limit:
            break
    return out


def applied_recent(store, days: int = 21, limit: int = REACH_LIMIT, now: int | None = None) -> list[dict]:
    """Employers applied to in the last `days` with no rejection yet, one per employer, newest first: a recruiter
    or an alumnus who knows an application is in can get it read. Employers already written to are left out."""
    from . import focus, rank
    ensure_schema(store)
    now = now or int(time.time())
    skip = focus.bot_skip_families()
    logged = {r[0] for r in store.db.execute("SELECT DISTINCT job_id FROM outreach_log WHERE job_id IS NOT NULL")}
    answered = job_outreach(store)
    rejected = {r[0] for r in store.db.execute(
        "SELECT DISTINCT matched_job_id FROM email_events WHERE kind='rejected' AND matched_job_id IS NOT NULL")} \
        if store.db.execute("SELECT 1 FROM sqlite_master WHERE name='email_events'").fetchone() else set()
    people = store.db.execute("SELECT * FROM people").fetchall()
    out, seen = [], set()
    for r in store.db.execute(
            "SELECT * FROM jobs WHERE status='applied' AND applied_at >= ? AND source != 'mail' "
            "ORDER BY applied_at DESC", (now - days * 86400,)):
        here = _employer_norm(r["company"])
        if focus.family(r) in skip:          # a CNC programmer or test role is not worth a connection request
            continue
        if here in seen or r["id"] in logged or r["id"] in rejected \
                or (answered.get(r["id"]) or {}).get("status") in ("none_found", "skipped"):
            continue
        seen.add(here)
        employer = rank.employer(r["company"])
        who = [{"id": p["id"], "name": p["name"], "relation_label": RELATIONS.get(p["relation"], (p["relation"], 0))[0]}
               for p in people if (p["company"] and _employer_norm(p["company"]) == here) or here in knows_norms(p["knows"])]
        links = [l for l in search_links(employer, r["title"]) if l["relation"] in ("connection", "alumni", "recruiter")]
        out.append({"id": r["id"], "company": r["company"], "title": r["title"], "url": r["url"],
                    "applied_days": int((now - (r["applied_at"] or now)) // 86400), "people": who,
                    "outreach": answered.get(r["id"]), "links": links,
                    "note": draft_note({"name": "", "relation": "recruiter"}, {"title": r["title"], "url": r["url"]},
                                       employer)})
        if len(out) >= limit:
            break
    return out


def overview(store, now: int | None = None) -> dict:
    """What the People tab and the brief show above the list of people."""
    from . import focus
    now = now or int(time.time())
    return {"reach": reach_out_first(store, now=now), "after": applied_recent(store, now=now),
            "follow_ups": follow_ups(store, now),
            "week": weekly(store, now), "hold_hours": focus.outreach_hold_hours(),
            "job_statuses": JOB_STATUSES}


def log_outreach(store, person_id: int, status: str, job_id: str | None = None,
                 channel: str = "linkedin", note: str = "") -> dict:
    ensure_schema(store)
    if status not in STATUSES:
        return {"error": f"status must be one of {', '.join(STATUSES)}"}
    if not store.db.execute("SELECT 1 FROM people WHERE id=?", (person_id,)).fetchone():
        return {"error": "unknown person"}
    store.db.execute(
        "INSERT INTO outreach_log (person_id, job_id, channel, status, note, updated_at) "
        "VALUES (?,?,?,?,?,?)", (person_id, job_id, channel, status, note[:2000], int(time.time())))
    store.db.commit()
    return {"ok": True}
