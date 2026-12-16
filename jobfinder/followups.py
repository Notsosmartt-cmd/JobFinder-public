from __future__ import annotations

import base64
import calendar
import json
import re
import time
from urllib.parse import urlsplit

from . import mail as M
from .normalize import norm_company

KINDS = (M.KIND_FOLLOWUP, M.KIND_INTERVIEW, M.KIND_OFFER)
ITEM_GAP = 14 * 86400
OPEN, DONE, DISMISSED, CLOSED = "open", "done", "dismissed", "closed"

SCHEMA = """
CREATE TABLE IF NOT EXISTS mail_task_state (
  key TEXT PRIMARY KEY, done_at INTEGER, dismissed_at INTEGER, note TEXT);
"""

_VERIFY = re.compile(r"(verify|confirm) your e-?mail", re.I)
_SUBJECT_NOISE = re.compile(r"\b(reminder|re|fwd?|action (required|needed))\b|[\[\]():!|–—-]", re.I)


def ensure_schema(store) -> None:
    M.ensure_schema(store)
    store.db.executescript(SCHEMA)


def _posting(r) -> str | None:
    """The posting an email is on, unless it is the untitled placeholder where unplaced mail goes."""
    if not r["matched_job_id"] or not r["job_title"]:
        return None
    if r["job_source"] == M.PLACEHOLDER_SOURCE and r["job_title"] == M.PLACEHOLDER_TITLE:
        return None
    return r["matched_job_id"]


def _employer(r) -> str:
    name = r["job_company"] or M.clean_company_guess(r["company_guess"])[0]
    return name or (M.sender_company_hints(r["from_addr"]) or [r["from_addr"] or "Unknown employer"])[0]


# Words that do not tell one role from another at the same employer.
_ANY_ROLE = frozenset("""software engineer engineering developer development intern internship co op coop summer spring
    fall winter program programs interns internships new grad graduate university associate junior senior entry level the and for of in to at a an
    i ii iii iv application applications role position remote hybrid onsite us usa january february march april may
    june july august september october november december""".split())


def _role_words(title: str | None) -> frozenset:
    return frozenset(w for w in re.findall(r"[a-z0-9]+", (title or "").lower())
                     if w not in _ANY_ROLE and not w.isdigit())


def _other_role(said: str | None, posting_title: str | None) -> bool:
    a, b = _role_words(said), _role_words(posting_title)
    return bool(a and b and not (a & b))


_AFTER_TALKING = re.compile(
    r"\b(taking the time to (interview|speak|meet|chat|talk)|(after|following) your (interview|conversation|phone screen)|"
    r"(enjoyed|appreciated) (speaking|meeting|talking|chatting|getting to know you)|your (recent )?interview)\b", re.I)


def _turns_down(rejection, role: str) -> bool:
    """Whether a rejection is about this interview: it names the role interviewed for, or speaks of the interview."""
    text = f"{rejection['subject']}\n{rejection['snippet'] or ''}"
    words = set(re.findall(r"[a-z0-9]+", text.lower()))
    return _role_words(role) <= words or bool(_AFTER_TALKING.search(text))


def _thread(r) -> str:
    if _VERIFY.search(f"{r['subject']}\n{r['snippet'] or ''}"):
        return "verify-email"
    if r["kind"] == M.KIND_INTERVIEW and _role_words(r["title_guess"]):
        # An invite, its update, the confirmation and the reminder name one role and need not be on one posting.
        return "role:" + " ".join(sorted(_role_words(r["title_guess"])))
    posting = _posting(r)
    if posting:
        return posting
    return " ".join(_SUBJECT_NOISE.sub(" ", r["subject"] or "").lower().split())


def _links(rows) -> list[dict]:
    """The emails' own links, newest email first, no address twice."""
    out, seen = [], set()
    for r in sorted(rows, key=lambda r: -(r["received_at"] or 0)):
        for link in json.loads(r["links"] or "[]"):
            if link.get("url") not in seen:
                seen.add(link.get("url"))
                out.append(link)
    return out[:6]


def _attempt_of(run, attempt_links: dict) -> str | None:
    """The submission this run of emails is about, when any of them is linked to one."""
    return next((a for a in (attempt_links.get(r["id"]) for r in run) if a), None)


def build(store, now: int | None = None) -> dict:
    """Every item, open ones first, newest first, and how many are open."""
    now = now or int(time.time())
    ensure_schema(store)
    from . import config
    marks = ",".join("?" * len(KINDS))
    rows = store.db.execute(
        "SELECT e.id, e.kind, e.mailbox, e.from_addr, e.subject, e.snippet, e.received_at, e.links, e.company_guess, "
        "e.title_guess, e.matched_job_id, j.company AS job_company, j.title AS job_title, j.source AS job_source, j.url AS job_url "
        f"FROM email_events e LEFT JOIN jobs j ON j.id = e.matched_job_id WHERE e.kind IN ({marks}) "
        "ORDER BY e.received_at", KINDS).fetchall()
    from .submission_mail import visible_links
    attempt_links = visible_links(store.db)
    groups: dict[tuple, list[list]] = {}
    for r in rows:
        if config.mentions_banned(r["company_guess"], r["subject"], r["from_addr"]):
            continue
        key = (norm_company(_employer(r)).replace(" ", ""), r["kind"], _thread(r))
        runs = groups.setdefault(key, [])
        # Only mail linked to two different submissions is split; an email linked to none stays with its thread.
        attempt = attempt_links.get(r["id"])
        run = next((x for x in reversed(runs)
                    if not attempt or _attempt_of(x, attempt_links) in (None, attempt)), None)
        if run and (r["received_at"] or 0) - (run[-1]["received_at"] or 0) <= ITEM_GAP:
            run.append(r)
        else:
            runs.append([r])
    state = {r["key"]: r for r in store.db.execute("SELECT * FROM mail_task_state")}
    rejected: dict[str, int] = {}
    unattached: dict[str, int] = {}           # rejections that name no one submission: they close the whole posting
    rejected_attempts: dict[str, int] = {}
    rejections: list = []                     # read for their words, when a card's role is not its posting's
    for r in store.db.execute(
            "SELECT e.id, e.matched_job_id, e.received_at, e.kind, e.from_addr, e.subject, e.snippet, e.company_guess, "
            "j.company AS job_company FROM email_events e LEFT JOIN jobs j ON j.id = e.matched_job_id WHERE e.kind=?",
            (M.KIND_REJECTED,)):
        rejections.append(r)
        if r["matched_job_id"] is None:
            continue
        at, job, attempt = r["received_at"] or 0, r["matched_job_id"], attempt_links.get(r["id"])
        rejected[job] = max(rejected.get(job, 0), at)
        if attempt:
            rejected_attempts[attempt] = max(rejected_attempts.get(attempt, 0), at)
        else:
            unattached[job] = max(unattached.get(job, 0), at)
    # A rejection stored as a receipt, because its wording was no rule yet, closes the posting's items too.
    for r in store.db.execute(
            "SELECT e.matched_job_id, e.from_addr, e.subject, e.snippet, e.received_at, e.company_guess, "
            "j.company AS job_company FROM email_events e LEFT JOIN jobs j ON j.id = e.matched_job_id "
            "WHERE e.kind=? AND e.matched_job_id IS NOT NULL AND e.received_at >= ?",
            (M.KIND_APPLIED, now - 180 * 86400)):
        if (r["received_at"] or 0) > rejected.get(r["matched_job_id"], 0) and M.refiled_as_rejection(
                r["from_addr"], r["subject"], r["snippet"], r["received_at"]):
            rejected[r["matched_job_id"]] = unattached[r["matched_job_id"]] = r["received_at"]
            rejections.append(r)
    items = []
    for runs in groups.values():
        for run in runs:
            first, last = run[0], run[-1]
            kept = [state[r["id"]] for r in run if r["id"] in state]
            done = max((s["done_at"] or 0 for s in kept), default=0)
            dismissed = any(s["dismissed_at"] for s in kept)
            posting = next((p for p in (_posting(r) for r in run) if p), None)
            attempt_id = _attempt_of(run, attempt_links)
            turned_down = (max(rejected_attempts.get(attempt_id, 0), unattached.get(posting, 0)) if attempt_id
                           else rejected.get(posting))
            titled = next((r for r in run if _posting(r)), None)
            role_said = next((r["title_guess"] for r in reversed(run) if _role_words(r["title_guess"])), None) \
                if first["kind"] in (M.KIND_INTERVIEW, M.KIND_OFFER) else None
            another = bool(role_said and titled and _other_role(role_said, titled["job_title"]))
            if another:
                # A rejection for the posting says nothing about an interview for some other role.
                employer = norm_company(_employer(titled)).replace(" ", "")
                turned_down = max((x["received_at"] or 0 for x in rejections
                                   if norm_company(_employer(x)).replace(" ", "") == employer
                                   and _turns_down(x, role_said)), default=0)
            if dismissed:
                status = DISMISSED
            elif done and done >= (last["received_at"] or 0):
                status = DONE
            elif turned_down and turned_down >= (last["received_at"] or 0):
                status = CLOSED
            else:
                status = OPEN
            items.append({
                "key": first["id"], "kind": first["kind"], "status": status, "attempt_id": attempt_id,
                "company": _employer(titled or last),
                "role": role_said if another else titled["job_title"] if titled else role_said,
                "url": (titled["job_url"] or "") if titled and not another else "",
                "first_at": first["received_at"], "last_at": last["received_at"],
                "subject": last["subject"],
                "spam": any((r["mailbox"] or "INBOX") != "INBOX" for r in run),
                "closed_at": turned_down if status == CLOSED else done or None,
                "events": [{"id": r["id"], "subject": r["subject"], "from_addr": r["from_addr"],
                            "received_at": r["received_at"]} for r in run],
                "links": _links(run),
            })
    items.sort(key=lambda i: (i["status"] != OPEN, -(i["last_at"] or 0)))
    items = [describe(store, i) for i in items]
    return {"items": items, "open": sum(1 for i in items if i["status"] == OPEN), "now": now}


# What each card says first: the thing to do, one button to the right place, and how to get in.
_QUESTIONS = re.compile(r"\bwe have (?:a few |a couple of |some )?(?:short |quick )?follow-?up questions\b", re.I)
_QUESTIONNAIRE = re.compile(r"Complete Questionnaire ['\u2018]([^'\u2019]{4,120})['\u2019]", re.I)
_TASK = re.compile(r"A Task Awaits You:\s*(.+?)(?=\s+[-–]\s+(?:Job Application|Review Candidate|Candidate\b)|"
                   r"\s+[-–]\s+[A-Z]{2,}\d|\s+Business Process\b|\n|$)", re.I)
_VERB = re.compile(r"^(acknowledge|answer|change|complete|confirm|fill|provide|review|schedule|sign|submit|take|"
                   r"update|upload|verify)\b", re.I)
_CAREERS_URL = re.compile(r"https://[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com(?:/[\w%.-]+)*/?", re.I)
_WORKDAY_MAIL = re.compile(r"@(?:[\w.-]+\.)?myworkday\.com|myworkday(?:jobs)?\.com", re.I)


def careers_home(url: str) -> str | None:
    """The candidate's own sign-in page of a Workday careers site:
    https://<tenant>.wd5.myworkdayjobs.com/<site>/userHome from any address on that site."""
    parts = urlsplit(url or "")
    host = (parts.hostname or "").lower()
    if not host.endswith(".myworkdayjobs.com"):
        return None
    path = [x.rstrip(".,;:)") for x in parts.path.split("/") if x.strip(".,;:)")]
    for stop in ("job", "details", "login", "userHome", "apply"):
        if stop in path:
            path = path[:path.index(stop)]
    return f"https://{host}/{'/'.join(path[:2])}/userHome" if path else f"https://{host}/"


def task_title(subject: str, body: str) -> str:
    """The thing an email asks for, in a few words."""
    text = f"{subject}\n{body}" if "daily digest" not in (subject or "").lower() else body
    if _QUESTIONS.search(text or ""):
        return "Answer a few follow-up questions"
    if m := _QUESTIONNAIRE.search(text or ""):
        return "Complete: " + " ".join(m.group(1).split())
    if m := _TASK.search(text or ""):
        what = " ".join(m.group(1).split()).strip(" .:-")
        return what if _VERB.match(what) else f"Complete: {what}"
    if _VERIFY.search(subject or ""):
        return "Verify your email address"
    return " ".join((subject or "").split())[:90] or "Read the email"


def _sign_in(store, url: str, company: str) -> dict | None:
    """The account on record for the site a link opens: which address, which password (by name only), who made it.
    `recorded` False: none is on record (destination adds `create` when the employer's mail asks for a new one)."""
    host = (urlsplit(url or "").hostname or "").lower()
    if not host or not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='site_accounts'").fetchone():
        return None
    for r in store.db.execute("SELECT key, hosts, login_hint, credential_ref, evidence FROM site_accounts"):
        if host not in [str(h).lower() for h in json.loads(r["hosts"] or "[]")]:
            continue
        made = next((e.get("at") for e in json.loads(r["evidence"] or "[]")
                     if "account created by the filler" in str(e.get("what"))), None)
        ref = str(r["credential_ref"] or "")
        if r["login_hint"] or ref or made or _signed_in(store, r["key"]):
            return {"email": r["login_hint"] or "", "made_by_bot": made,
                    "password": "your shared Workday password" if ref.endswith("workday:shared")
                    else f"the password saved in Windows Credential Manager as {ref}" if ref else ""}
        # A record with no login on it is only a guess from mail: the same as no record.
        break
    if not host.endswith(".myworkdayjobs.com"):
        return None
    from . import answers
    email = str(answers.get(answers.load_profile(), "identity.email") or "")
    return {"email": email, "password": "your shared Workday password", "made_by_bot": None,
            "recorded": False} if email else None


def _signed_in(store, key: str) -> bool:
    if not key or not store.db.execute("SELECT 1 FROM sqlite_master WHERE name='account_events'").fetchone():
        return False
    return store.db.execute("SELECT 1 FROM account_events WHERE key=? AND event IN ('created','signed_in') LIMIT 1",
                            (key,)).fetchone() is not None


# "Please use the link below to create your account. When creating your account, use the email address that this
# message was sent to": the application went in without an account, so there is none to sign in to yet.
_CREATE_ACCOUNT = re.compile(r"\b(create (your|an) account|creating your account)\b", re.I)


def _create_request(store, rows: list):
    """The email asking for a new account: one of the item's, or the same sender's in the 30 days before the newest."""
    hit = next((r for r in rows if _CREATE_ACCOUNT.search(r["body"] or "")), None)
    if hit:
        return hit
    senders = {r["from_addr"] for r in rows if r["from_addr"]}
    newest = max((r["received_at"] or 0 for r in rows), default=0)
    for sender in senders:
        for r in store.db.execute("SELECT body, received_at FROM email_events WHERE from_addr=? AND received_at "
                                  "BETWEEN ? AND ?", (sender, newest - 30 * 86400, newest)):
            if _CREATE_ACCOUNT.search(r["body"] or ""):
                return r
    return None


def _asks_to_create(store, rows: list) -> bool:
    return _create_request(store, rows) is not None


# The careers-site address the request writes out, query and all: Genuine Parts'
# "/Careers/login?Job_Application_ID=..." ties the new account to the application made without one.
_SITE_LINK = re.compile(r"https://[a-z0-9-]+\.wd\d+\.myworkdayjobs\.com/[^\s<>\"')\]]+", re.I)
_NOT_THE_APPLICATION = re.compile(r"/activate/|password|verify|unsubscribe", re.I)
# Workday's mail once the account exists: "Verify your candidate account" (from <tenant>@otp.workday.com).
_ACCOUNT_MADE = re.compile(r"\bverify your candidate account\b|\bcomplete setup for your candidate account\b|"
                           r"\byour candidate account (?:has been|was) created\b", re.I)


def _application_link(body: str) -> str | None:
    """The address on the careers site the employer asks the applicant to use, preferring one naming the application."""
    found = [u.rstrip(".,;:") for u in _SITE_LINK.findall(body or "") if not _NOT_THE_APPLICATION.search(u)]
    return next((u for u in found if "application" in u.lower()), found[0] if found else None)


def _account_made_since(store, host: str, since: int) -> bool:
    tenant = host.split(".", 1)[0]
    if not tenant:
        return False
    for r in store.db.execute("SELECT subject, body FROM email_events WHERE received_at > ? AND (from_addr LIKE ? OR "
                              "from_addr LIKE ?)", (since, f"{tenant}@%workday.com", f"{tenant}@%myworkday.com")):
        if _ACCOUNT_MADE.search(f"{r['subject']}\n{r['body'] or ''}"):
            return True
    return False


def destination(store, item: dict, rows: list) -> dict:
    """{"open": {url, label}, "email_link": {url, label} or None, "signin": ... or None} for a card."""
    links = [x for x in item.get("links") or [] if x.get("url")]
    first = links[0] if links else None
    said = " ".join(f"{r['from_addr']} {r['body'] or ''}" for r in rows) + " " + " ".join(x["url"] for x in links)
    home = None
    # An address on the employer's careers site, from the email first, then the posting applied to. Only for mail
    # that is Workday's own, and only to a *.myworkdayjobs.com host.
    if _WORKDAY_MAIL.search(said) and (not first or "myworkday" in (urlsplit(first["url"]).hostname or "")):
        found = [*_CAREERS_URL.findall(said), *[p.get("url") or "" for p in item.get("postings") or []],
                 item.get("url") or ""]
        home = next((h for h in map(careers_home, found) if h), None)
    if home:
        target = {"url": home, "label": f"Sign in at {item.get('company') or 'the careers site'}"}
    elif first:
        host = (urlsplit(first["url"]).hostname or "").removeprefix("www.")
        target = {"url": first["url"], "label": (first.get("text") or "").strip()[:40] or host}
    elif item.get("url"):
        target = {"url": item["url"], "label": "Open the posting"}
    else:
        target = None
    signin = _sign_in(store, target["url"], item.get("company") or "") if target else None
    asked = _create_request(store, rows) if signin and signin.get("recorded") is False else None
    if asked:
        company = item.get("company") or "the careers site"
        link = _application_link(asked["body"] or "")
        if link:
            target = {"url": link, "label": f"Create your account at {company}"}
        if _account_made_since(store, (urlsplit(target["url"]).hostname or "").lower(), asked["received_at"] or 0):
            # Made since the request: the same link signs in to it and opens the application.
            target["label"] = f"Sign in at {company} through the employer's link"
            signin["made_by_owner"] = True
        else:
            signin["create"] = True
            if target["label"].startswith("Sign in"):
                target["label"] = f"Create your account at {company}"
    # The employer's own Workday (www.myworkday.com/<tenant>) is where its staff sign in, not candidates; a card that
    # opens the careers site does not offer it as "Link in the email".
    if target and (urlsplit(target["url"]).hostname or "").endswith(".myworkdayjobs.com"):
        links = [x for x in links if not (urlsplit(x["url"]).hostname or "").endswith("myworkday.com")]
        first = links[0] if links else None
    other = first if first and target and first["url"] != target["url"] else None
    return {"open": target, "signin": signin,
            "email_link": {"url": other["url"], "label": "Link in the email"} if other else None}


# When an interview is, as invites write it: a calendar invite's subject ("@ Tue Jan 19, 2027 12:30pm - 1pm (CST)"),
# its body ("Tuesday Jan 19, 2027 ⋅ 12:30pm – 1pm Central Time - Chicago") and a confirmation's agenda ("Tuesday,
# December 15, 2026 - 1:30 PM - 2:00 PM (EST)").
_WHEN = re.compile(
    r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+(?P<mon>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+"
    r"(?P<day>\d{1,2}),?\s+(?P<year>20\d\d)[\s,@⋅·–—-]*(?:at\s+)?"
    r"(?P<h>\d{1,2})(?::(?P<m>\d{2}))?\s*(?P<ap>[ap])\.?m\b\.?"
    r"(?:[^()\n]{0,40}?(?:\((?P<abbr>[ECMP][SD]?T)\)|\b(?P<zone>Eastern|Central|Mountain|Pacific)\b|"
    r"\b(?P<bare>[ECMP][SD]?T)\b))?", re.I)
_MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
_ZONES = {"e": -5, "c": -6, "m": -7, "p": -8}


def _us_dst(year: int, month: int, day: int, hour: int) -> bool:
    def sunday(month_, nth):
        first = calendar.weekday(year, month_, 1)
        return 1 + (6 - first) % 7 + 7 * (nth - 1)
    return (3, sunday(3, 2), 2) <= (month, day, hour) < (11, sunday(11, 1), 2)


def interview_time(text: str) -> int | None:
    """When the text says the interview is, as a timestamp. A time with no zone is read as this computer's."""
    m = _WHEN.search(text or "")
    if not m:
        return None
    year, month, day = int(m["year"]), _MONTHS.index(m["mon"].lower()) + 1, int(m["day"])
    hour = int(m["h"]) % 12 + (12 if m["ap"].lower() == "p" else 0)
    minute = int(m["m"] or 0)
    if not (1 <= day <= calendar.monthrange(year, month)[1]) or hour > 23 or minute > 59:
        return None
    zone = m["abbr"] or m["zone"] or m["bare"]
    if not zone:
        return int(time.mktime((year, month, day, hour, minute, 0, 0, 0, -1)))
    offset = _ZONES[zone[0].lower()] + _us_dst(year, month, day, hour)
    return calendar.timegm((year, month, day, hour, minute, 0, 0, 0, 0)) - offset * 3600


def _said_when(at: int) -> str:
    t = time.localtime(at)
    return f"{time.strftime('%a %b', t)} {t.tm_mday}, {t.tm_hour % 12 or 12}:{t.tm_min:02d} {'PM' if t.tm_hour >= 12 else 'AM'}"


_PHONE = re.compile(r"\b(phone screen|recruiter screen|over the phone|phone (interview|call)|we will give you a call)\b", re.I)
_CHANGE_LINK = re.compile(r"\b(?:cancel|reschedul)\w*[^\n]{0,80}?<?(https?://[^\s<>\"']+)", re.I)
_CALENDAR_LINK = re.compile(r"https://calendar\.google\.com/calendar/event\?action=VIEW&[^\s<>\"']+", re.I)


def interview_card(rows: list, now: int) -> dict:
    """What an interview's emails (newest first) add up to: when it is, or that it is off, or that it wants booking.

    The newest email that says anything decides, so an update beats the invite and a cancellation beats both."""
    kind, at, state = "Interview", None, None
    texts = [f"{r['subject']}\n{r['body'] or ''}" for r in rows]
    if any(_PHONE.search(x) for x in texts):
        kind = "Phone screen"
    newest = None
    for text in texts:
        change = M.interview_change(text.replace("\u2019", "'"))
        if change == "cancelled":
            state, newest = "cancelled", text
            break
        when = interview_time(text)
        if when:
            state, at, newest = "booked", when, text
            break
        if change == "moved":
            state, newest = "moved", text
            break
    if state is None:
        return {}
    everything = "\n".join(texts)
    change_link = next((u.rstrip(".,;:)") for u in _CHANGE_LINK.findall(everything)), None)
    out = {"interview_at": at, "email_link": {"url": change_link, "label": "Cancel or reschedule"} if change_link else None}
    if state == "cancelled":
        return {**out, "action": f"{kind} canceled", "open": None}
    if state == "moved":
        return {**out, "action": f"{kind} moved: check the new time"}
    invite = _CALENDAR_LINK.search(newest) or _CALENDAR_LINK.search(everything)
    over = now > at + 3600
    return {**out, "action": f"{kind} was {_said_when(at)}" if over else f"{kind}, {_said_when(at)}",
            "open": {"url": invite.group(0), "label": "Open the calendar invite"} if invite else None}


def link_expiry(url: str | None) -> int | None:
    """When a Workable chat link stops working: its token says so."""
    parts = urlsplit(url or "")
    if (parts.hostname or "").lower() != "chat.workable.com":
        return None
    token = parts.path.rstrip("/").rsplit("/", 1)[-1].split(".")
    if len(token) != 3:
        return None
    try:
        payload = json.loads(base64.urlsafe_b64decode(token[1] + "=" * (-len(token[1]) % 4)))
        return int(payload["exp"])
    except (ValueError, TypeError, KeyError):
        return None


def event_rows(store, events: list) -> list:
    ids = [e["id"] for e in events if e.get("id")]
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return store.db.execute(f"SELECT from_addr, subject, body, received_at FROM email_events WHERE id IN ({marks}) "
                            "ORDER BY received_at DESC", ids).fetchall()


def describe(store, item: dict) -> dict:
    """An employer item with its headline, its button and its sign-in."""
    rows = event_rows(store, item["events"])
    newest = rows[0] if rows else None
    if item["kind"] == M.KIND_INTERVIEW:
        what = "Answer the interview request"
    elif item["kind"] == M.KIND_OFFER:
        what = "Review the job offer"
    else:
        # The email that names the task, newest first: Genuine Parts' "Follow up on your job application" came ten
        # minutes after the digest naming "GPC Intern Questionnaire" and headed the card with its own subject.
        named = next((r for r in rows if _TASK.search(r["body"] or "")), None)
        what = task_title(named["subject"], named["body"] or "") if named \
            else task_title(item["subject"], (newest["body"] or "") if newest else "")
    card = {**item, "action": what, **destination(store, item, rows)}
    if item["kind"] == M.KIND_INTERVIEW:
        card.update(interview_card(rows, int(time.time())))
    elif card["open"] and (expires := link_expiry(card["open"]["url"])):
        day = time.localtime(expires)
        day = f"{time.strftime('%b', day)} {day.tm_mday}"
        card["action"] += f" (the link expired {day})" if expires < time.time() else f" by {day}"
        card["open"]["label"] = "Open the link" if expires < time.time() else "Answer the questions"
    return card


def describe_assessment(store, item: dict) -> dict:
    """An assessment with its headline, its button and its sign-in."""
    rows = event_rows(store, item.get("events") or [])
    platform = " / ".join(item.get("platforms") or [])
    kinds = item.get("type_labels") or []
    kind = " and ".join(k for k in kinds if k != "assessment") or "online assessment"
    verb = "Record the" if "video" in kind else "Take the"
    what = " ".join(x for x in (verb, platform, kind) if x)
    where = destination(store, item, rows)
    if where["open"] and not where["open"]["label"].startswith("Sign in"):
        where["open"]["label"] = "Start the test" if "coding" in kind else "Open the assessment"
    return {**item, "action": what, **where}


def _event_ids(store, key: str) -> list[str]:
    for item in build(store)["items"]:
        if item["key"] == key:
            return [e["id"] for e in item["events"]]
    return []


def set_state(store, key: str, done: bool | None = None, dismissed: bool | None = None) -> dict:
    """Close an item or open it again. Written against every email of the item, so regrouping keeps it."""
    ids = _event_ids(store, key)
    if not ids:
        return {"error": "unknown item"}
    now = int(time.time())
    for eid in ids:
        store.db.execute("INSERT OR IGNORE INTO mail_task_state(key) VALUES (?)", (eid,))
        if done is not None:
            store.db.execute("UPDATE mail_task_state SET done_at=? WHERE key=?", (now if done else None, eid))
        if dismissed is not None:
            store.db.execute("UPDATE mail_task_state SET dismissed_at=? WHERE key=?", (now if dismissed else None, eid))
    store.db.commit()
    return {"ok": True}
