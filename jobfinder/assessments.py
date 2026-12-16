"""Assessment tracker - every online assessment the mailbox has asked for, with a deadline and a countdown."""
from __future__ import annotations

import calendar
import datetime as _dt
import json
import re
import statistics
import time
from urllib.parse import parse_qsl, unquote, urlsplit

from . import mail as M
from .normalize import norm_company

# --- what kind of assessment ------------------------------------------------

# (display name, task type, sender pattern, text pattern)
PLATFORMS = [
    ("HackerRank", "coding", r"hackerrank", r"\bhackerrank\b"),
    ("CodeSignal", "coding", r"codesignal", r"\bcodesignal\b"),
    ("Codility", "coding", r"codility", r"\bcodility\b"),
    ("HackerEarth", "coding", r"hackerearth", r"\bhackerearth\b"),
    ("Karat", "coding", r"karat\.", r"\bkarat\b"),
    ("CoderPad", "coding", r"coderpad", r"\bcoderpad\b"),
    ("Coderbyte", "coding", r"coderbyte", r"\bcoderbyte\b"),
    ("Qualified", "coding", r"@([\w-]+\.)*qualified\.io", r"\bqualified\.io\b"),
    ("iMocha", "coding", r"imocha", r"\bimocha\b"),
    ("Glider", "coding", r"glider\.ai", r"\bglider(\.ai| ai)\b"),
    ("HireVue", "video", r"hirevue", r"\bhirevue\b"),
    ("Modern Hire", "video", r"modernhire", r"\bmodern ?hire\b"),
    ("Spark Hire", "video", r"sparkhire", r"\bspark ?hire\b"),
    ("Yello", "video", r"yello\.co", r"\byello\b"),
    ("Willo", "video", r"willo\.video", r"\bwillo\b"),
    ("VidCruiter", "video", r"vidcruiter", r"\bvidcruiter\b"),
    ("myInterview", "video", r"myinterview\.com", r"\bmyinterview\b"),
    ("Criteria", "aptitude", r"criteriacorp", r"\bassessments? by criteria\b|\bcriteria (corp|assessment)"),
    ("Virtual Job Tryout", "aptitude", None, r"\bvirtual job tryout\b"),
    ("SHL", "aptitude", r"@shl\.com", r"\bshl\b"),
    ("Pymetrics", "aptitude", r"pymetrics", r"\bpymetrics\b"),
    ("Harver", "aptitude", r"harver", r"\bharver\b"),
    ("TestGorilla", "aptitude", r"testgorilla", r"\btestgorilla\b"),
    ("Mercer Mettl", "aptitude", r"mettl\.com", r"\bmettl\b"),
    ("Vervoe", "aptitude", r"vervoe", r"\bvervoe\b"),
]
_PLATFORMS = [(n, t, re.compile(s, re.I) if s else None, re.compile(p, re.I))
              for n, t, s, p in PLATFORMS]
_TYPE_WORDS = [
    ("coding", re.compile(r"\b(coding|programming|technical challenge|software fundamentals|"
                          r"data structures|algorithm)", re.I)),
    ("video", re.compile(r"\b(video (interview|response)|record(ing)? (your|a)|"
                         r"pre-?recorded|on-demand)", re.I)),
    ("aptitude", re.compile(r"\b(aptitude|cognitive|personality|behaviou?ral (test|assessment)|"
                            r"game challenges|work style)", re.I)),
    ("questionnaire", re.compile(r"\b(questionnaire|screening (assessment|questions)|"
                                 r"prescreen|total questions)", re.I)),
]
TYPE_LABEL = {"coding": "coding test", "video": "recorded video", "aptitude":
              "aptitude / personality", "questionnaire": "questionnaire",
              "assessment": "assessment"}


def platform_of(from_addr: str, text: str) -> list[str]:
    out = []
    for name, _t, sender, words in _PLATFORMS:
        if (sender and sender.search(from_addr or "")) or words.search(text or ""):
            out.append(name)
    return out


def types_of(platforms: list[str], text: str) -> list[str]:
    out = [t for n, t, _s, _w in _PLATFORMS if n in platforms]
    out += [t for t, pat in _TYPE_WORDS if pat.search(text or "")]
    seen, ordered = set(), []
    for t in out or ["assessment"]:
        if t not in seen:
            seen.add(t)
            ordered.append(t)
    return ordered


_MINUTES = re.compile(
    r"\b(?:duration|time allotment|time limit)\s*:?\s*(\d{1,3})\s*min|"
    r"\b(?:approximately|about|around|roughly|allow(?:ing)?(?: at least)?|take[s]?)\s+"
    r"(\d{1,3})(?:\s*(?:-|to)\s*(\d{1,3}))?\s*min|"
    r"\b(\d{1,3})[- ]minute\s+(?:(?:timed|online|coding|technical)\s+)*"
    r"(?:assessment|test|challenge|exercise|questionnaire|video|interview)", re.I)


def minutes_of(text: str) -> str | None:
    """"60 min", "60-90 min" - what the email says the task takes."""
    m = _MINUTES.search(text or "")
    if not m:
        return None
    if m.group(1) or m.group(4):
        return f"{m.group(1) or m.group(4)} min"
    return f"{m.group(2)}-{m.group(3)} min" if m.group(3) else f"{m.group(2)} min"


# --- invite, reminder or done -----------------------------------------------

_NOT_THE_APPLICATION = r"(?!\s+(?:an?|your|the|this|our)?\s*(?:job |online |employment )?application\b)"
_COMPLETED = re.compile(
    r"\b(thanks? (you )?for (completing|taking|submitting)" + _NOT_THE_APPLICATION + r"|you (have )?(completed|"
    r"submitted|finished) (the|your|our)(?! (?:job |online |employment )?application\b)|"
    r"assessment (completed|submitted|received)|"
    r"(have |has been )?(successfully )?received your (completed )?(submission|assessment|"
    r"responses|application, including)|submission confirmation|"
    r"thank you for completing" + _NOT_THE_APPLICATION + r"|"
    r"(appreciation|grateful|thanks?) for taking the time to complete|"
    r"your (assessment|submission|test) is (being|under) review(ed)?)\b", re.I)
# A replacement link: "We had an issue with our coding assessment; therefore, you will be receiving a updated link".
# The old link is dead, so this one's links come first and it reads as a new invite, not a nag - even though it says
# "As a reminder".
_REISSUED = re.compile(
    r"\b(updated (link|assessment|invitation|invite|technical assessment|coding assessment)|"
    r"(?<!need a )(?<!request a )(?<!for a )new (assessment |test )?link|re-?sent (the |your )?(link|invitation|assessment)|"
    r"re-?issued|issue with (our|the|your) (\w+ )?(assessment|test|link))\b", re.I)
_REMINDER = re.compile(
    r"\b(reminder|haven'?t (yet )?(completed|finished|started)|have not (yet )?(completed|"
    r"finished|started)|not yet completed|yet to complete|pending (task|assessment)|"
    r"still (need|pending)|noticed that you have not|"
    r"(hasn'?t|has not) (yet )?been completed|did not complete (them|it))\b", re.I)


def phase_of(subject: str, text: str) -> str:
    """completed | updated (a replacement link) | reminder | invite."""
    body = f"{subject}\n{text}".replace("\u2019", "'")
    if _COMPLETED.search(body):
        return "completed"
    if _REISSUED.search(body):
        return "updated"
    if _REMINDER.search(body):
        return "reminder"
    return "invite"


# --- the deadline -------------------------------------------------------------

_NUMBER_WORDS = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
                 "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
                 "twelve": 12, "fourteen": 14, "fifteen": 15, "twenty-one": 21,
                 "thirty": 30}
_N = r"(?P<n>\d{1,2}|a|an|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|" \
     r"fourteen|fifteen|twenty-one|thirty)"
# "within five days of this email", "within the next 7 days", "You have 5 calendar days to respond", "within 3 days of
# your application", "the link expires in 72 hours". Also "you have up to 5 days", "the link expires after 3 days",
# "is available for 7 days".
_WITHIN = re.compile(
    r"\b(?:within|in the next|over the next|you(?:'ll|\u2019ll| will)? have|expires? (?:in|after)|will expire in|valid for|"
    r"(?:remains?|is|will be|stays?) (?:open|active|valid|available) for)\s+(?:the\s+next\s+)?(?:up to\s+)?" + _N
    + r"(?:\s*\(\s*\d{1,2}\s*\))?"
    r"\s+(?P<cal>calendar\s+|business\s+|working\s+)?(?P<unit>days?|hours?|weeks?)\b"
    r"(?P<tail>[^.]{0,60})", re.I)
# How long the employer will take is not how long the applicant has: "After your score is verified, we will follow up
# within 2 business days with next steps" put a false due date on ZipRecruiter's card.
_THEIR_TIME = re.compile(
    r"\b(?:we(?:'ll|\u2019ll| will) (?:follow up|reach out|be in touch|get back|respond|contact|review|get in touch|"
    r"update you|let you know)|you(?:'ll|\u2019ll| will) hear|(?:will be|is) reviewed|will (?:review|respond|get back))\b", re.I)
_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_MON = r"jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
_DATE = (r"(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?(?P<mon>" + _MON + r")[a-z]*\.?\s+(?P<day>\d{1,2})"
         r"(?:st|nd|rd|th)?(?:,?\s+(?P<year>20\d\d))?"
         r"|(?P<isy>20\d\d)-(?P<ism>\d{1,2})-(?P<isd>\d{1,2})\b"
         r"|(?P<dd>\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?(?P<dmon>" + _MON + r")[a-z]*\.?(?:,?\s+(?P<dyear>20\d\d))?"
         r"|(?P<nm>\d{1,2})/(?P<nd>\d{1,2})(?:/(?P<ny>(?:20)?\d\d))?")
# "by Friday", "by end of day Monday", "by EOD tomorrow", "by the end of the week".
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_BY_DAY = re.compile(
    r"\b(?:by|before|no later than|on or before|until|deadline:?|due(?: by)?)\s+(?:the\s+)?"
    r"(?:(?:(?:end|close) of (?:the )?(?:business )?day|eod|cob)\s+(?:on\s+)?(?:this\s+)?)?"
    r"(?P<wd>" + "|".join(_WEEKDAYS) + r"|tomorrow|today|tonight|end of (?:the |this )?week|this week|"
    r"(?:end|close) of (?:the )?(?:business )?day|end of business|eod|cob)\b", re.I)
# "must be completed before September 12, 2026", "Submit by ... Sep 22nd,
# 2026 (11:59 PM EDT)", "deadline: 10/15", "expires on October 9".
_BY_DATE = re.compile(
    r"\b(?P<word>before|by|no later than|on or before|until|deadline|due(?: date)?|"
    r"expires?(?: on)?|expiration(?: date)?|closes?(?: on)?)\b[^.]{0,60}?(?:" + _DATE + r")"
    r"(?P<time>[^.]{0,30}?\b(?P<hh>\d{1,2})(?::(?P<mm>\d{2}))?\s*(?P<ap>am|pm)\b)?", re.I)
# "Your Assessments will expire in 7 days at 04:00am PT on Sunday, December 20, 2026": the hour stands before the
# date, and it is their hour. Read as the date alone it would have been due 17 hours late.
_AT_ON_DATE = re.compile(
    r"\b(?:expires?|due|deadline|by|before|until|closes?)\b[^.]{0,60}?\bat\s+(?P<hh>\d{1,2})(?::(?P<mm>\d{2}))?\s*"
    r"(?P<ap>[ap])\.?m\b\.?\s*\(?(?:(?P<tz>[ECMP][SD]?T)\b)?\)?,?\s*on\s+(?:(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+)?"
    r"(?P<mon>" + _MON + r")[a-z]*\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(?P<year>20\d\d))?", re.I)


def _at_on_date(text: str, received_at: int) -> tuple[int, str] | None:
    from .followups import _ZONES, _us_dst
    for m in _AT_ON_DATE.finditer(text):
        rec = _dt.datetime.fromtimestamp(received_at)
        y, mo, d = int(m["year"] or rec.year), _MONTHS[m["mon"].lower()[:3]], int(m["day"])
        hh, mm = int(m["hh"]) % 12 + (12 if m["ap"].lower() == "p" else 0), int(m["mm"] or 0)
        try:
            due = _dt.datetime(y, mo, d, hh, mm)
            if not m["year"] and due.date() < rec.date():
                y += 1
                due = due.replace(year=y)
        except ValueError:
            continue
        if m["tz"]:
            offset = _ZONES[m["tz"][0].lower()] + _us_dst(y, mo, d, hh)
            ts = calendar.timegm((y, mo, d, hh, mm, 0, 0, 0, 0)) - offset * 3600
        else:
            ts = int(due.timestamp())
        return ts, " ".join(m.group(0).split())
    return None


# The sentence has to be about doing the task, not about the employer's own review time.
_TASK_WORDS = re.compile(
    r"\b(complet\w*|submit\w*|respond\w*|finish\w*|take|taking|record\w*|access|start|"
    r"expire\w*|deadline|due|valid|assessment|challenge|test|interview|questionnaire)\b", re.I)


def _end_of_day(y: int, mo: int, d: int) -> int:
    return int(_dt.datetime(y, mo, d, 23, 59).timestamp())


def _add_business_days(ts: int, n: int) -> int:
    day = _dt.datetime.fromtimestamp(ts)
    while n > 0:
        day += _dt.timedelta(days=1)
        if day.weekday() < 5:
            n -= 1
    return int(day.timestamp())


def deadline_of(text: str, received_at: int, invite_at: int | None = None) -> tuple[int, str] | None:
    """(due timestamp, the words that said so), or None when the email
    states no deadline. `invite_at` is the first invitation's time, which a
    reminder's "within 5 calendar days of receiving the invitation" counts
    from."""
    text = text or ""
    if timed := _at_on_date(text, received_at):
        return timed
    best = None
    for m in _BY_DATE.finditer(text):
        sentence = text[max(0, m.start() - 120):m.end()]
        if not _TASK_WORDS.search(sentence):
            continue
        rec = _dt.datetime.fromtimestamp(received_at)
        try:
            if m.group("mon"):
                mo, d = _MONTHS[m.group("mon").lower()[:3]], int(m.group("day"))
                y = int(m.group("year")) if m.group("year") else rec.year
            elif m.group("isy"):
                y, mo, d = int(m.group("isy")), int(m.group("ism")), int(m.group("isd"))
            elif m.group("dmon"):
                mo, d = _MONTHS[m.group("dmon").lower()[:3]], int(m.group("dd"))
                y = int(m.group("dyear")) if m.group("dyear") else rec.year
            else:
                mo, d = int(m.group("nm")), int(m.group("nd"))
                y = int(m.group("ny")) if m.group("ny") else rec.year
                y = y + 2000 if y < 100 else y
            due = _dt.datetime(y, mo, d)
        except (ValueError, KeyError):
            continue
        if not any(m.group(g) for g in ("year", "ny", "isy", "dyear")) and due.date() < rec.date():
            due = due.replace(year=due.year + 1)
        if m.group("hh"):
            hh = int(m.group("hh")) % 12 + (12 if (m.group("ap") or "").lower() == "pm" else 0)
            ts = int(due.replace(hour=hh, minute=int(m.group("mm") or 0)).timestamp())
        elif m.group("word").lower() == "before":
            ts = int(due.timestamp())                       # before the day starts
        else:
            ts = _end_of_day(due.year, due.month, due.day)
        best = (ts, " ".join(m.group(0).split()))
        break
    if best:
        return best
    for m in _BY_DAY.finditer(text):
        sentence = text[max(0, m.start() - 120):m.end()]
        if not _TASK_WORDS.search(sentence):
            continue
        day = _dt.datetime.fromtimestamp(received_at).date()
        w = m.group("wd").lower()
        if w == "tomorrow":
            day += _dt.timedelta(days=1)
        elif "week" in w:
            day += _dt.timedelta(days=(4 - day.weekday()) % 7)          # that Friday
        elif w in _WEEKDAYS:
            # The coming one; the same day when the email came on it (earlier, never later than meant).
            day += _dt.timedelta(days=(_WEEKDAYS.index(w) - day.weekday()) % 7)
        return _end_of_day(day.year, day.month, day.day), " ".join(m.group(0).split())
    for m in _WITHIN.finditer(text):
        sentence = text[max(0, m.start() - 160):m.end()]
        if not _TASK_WORDS.search(sentence):
            continue
        if _THEIR_TIME.search(re.split(r"[.!?]\s", text[max(0, m.start() - 160):m.start()])[-1]):
            continue
        n = m.group("n").lower()
        n = int(n) if n.isdigit() else _NUMBER_WORDS.get(n)
        if not n:
            continue
        unit = m.group("unit").lower()
        base = received_at
        if invite_at and re.search(r"\b(receiv\w+|of) (the |your )?invitation\b",
                                   m.group("tail") or "", re.I):
            base = invite_at
        if unit.startswith("hour"):
            due = base + n * 3600
        elif unit.startswith("week"):
            due = base + n * 7 * 86400
        elif (m.group("cal") or "").strip().lower() in ("business", "working"):
            due = _add_business_days(base, n)
        else:
            due = base + n * 86400
        return due, " ".join(m.group(0).split()[:12])
    return None


# When an invitation states no deadline.
PLATFORM_DEFAULT_DAYS = {"CodeSignal": 14}
PLATFORM_NOTES = {
    "HackerRank": "HackerRank links do not expire unless the employer sets a date.",
    "CodeSignal": "CodeSignal links expire after 14 days unless the employer changes that.",
    "Codility": "Codility links do not expire unless the employer sets a window "
                "(Codility suggests 3 to 14 days).",
    "Criteria": "Criteria's window is the employer's setting: no expiry, or a set "
                "number of days.",
    "HireVue": "HireVue's due date is the employer's setting.",
    "Modern Hire": "Modern Hire (now HireVue) due dates are the employer's setting.",
    "Spark Hire": "Spark Hire recommends employers allow 5 to 7 days.",
}
# What employers themselves publish, or candidates report, keyed by
# company_key(). "Reported" means a candidate account, not the employer.
COMPANY_NOTES = {
    "jpmorganchase": "JPMorgan reviews nothing further until it is done; one 2025 "
                     "candidate report says the window was 3 days.",
    "amazonwebservices": "Amazon states the window in its email; candidates report 7 days.",
    "blackrock": "BlackRock does not consider an application without it; candidates "
                 "report 5 days.",
    "procterandgamble": "P&G publishes no window; its assessment takes about 20 minutes "
                        "and its results decide whether the application moves forward.",
    "goldmansachs": "Goldman Sachs reviews the challenge together with the rest of the "
                    "application.",
}


def no_deadline_note(platforms: list[str], key: str) -> str:
    notes = [PLATFORM_NOTES[p] for p in platforms if p in PLATFORM_NOTES]
    if key in COMPANY_NOTES:
        notes.append(COMPANY_NOTES[key])
    return " ".join(["No deadline in the email."] + notes)


# The date to aim for when the email states none. It is a target, shown as one, never "overdue".
TARGET_DAYS = 2
ASAP_TARGET_DAYS = 1
_ASAP = re.compile(r"\b(as soon as (possible|you can)|at your earliest convenience|asap|promptly|right away|"
                   r"sooner rather than later)\b", re.I)


def target_note(days: int) -> str:
    return (f"Aim to finish within {days} day{'s' if days != 1 else ''} of the invite: employers that set a window "
            "usually allow 2 to 7 days, and some move on as soon as it ends.")


# --- grouping mail into assessment items ------------------------------------

ACTIVE = ("overdue", "due_soon", "pending", "open", "no_deadline", "past_default", "past_target")
_RECEIPT = re.compile(
    r"\b(thanks? (you )?for (applying|your application|your interest in the|submitting)|"
    r"received your (job |online |employment )?application|"
    r"application (has been )?(received|submitted)|process of applying)\b", re.I)
# A rejection that cites the test's results proves it was taken, even when no "assessment completed" email exists.
_RESULTS = re.compile(
    r"\b(results? of (the|your|our) (online |technical |coding |pre-?interview )?"
    r"(assessments?|tests?|challenges?)|based on your (assessment|test|challenge) results?|"
    r"thank(s| you) for taking the time to (complete|take) (our|the|your) (online |technical |coding )?"
    r"(assessments?|tests?|challenges?)|based on your responses (in|to) the (screening|assessment|questionnaire))\b",
    re.I)
# A rejection that gives the unfinished test as its reason.
_MISSED_SAID = re.compile(
    r"\b(?:not|never) (?:been )?(?:completed|finished|submitted|taken) (?:in a timely manner|in time|by the deadline|within)\b|"
    r"\b(?:assessments?|tests?|challenges?) (?:was|were) not (?:completed|received)\b|"
    r"\b(?:did not|didn't) (?:complete|finish|take) the (?:\w+ )?(?:assessments?|tests?|challenges?)\b", re.I)
# A test nobody is waiting for any more leaves To do by itself: this long past a deadline the email stated with
# nothing from the employer since, or this long with no deadline and no email about it. A later reminder brings it
# back.
LAPSE_AFTER = 7 * 86400
STALE_AFTER = 30 * 86400
# Copies of one email, and an invite's own second half from the platform, come within this long of each other.
SAME_EMAIL_WITHIN = 30 * 60
ROUND_GAP = 30 * 86400        # a new invite this long after the last one is a new round
LOOKBACK = 120 * 86400        # how far back an application email can be
SOON = 48 * 3600
REMINDER_FRESH = 3 * 86400    # a reminder this recent means the link was still live

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS assessment_state (
  key      TEXT PRIMARY KEY,
  done_at  INTEGER,
  note     TEXT,
  dismissed_at INTEGER
);
"""


def ensure_schema(store) -> None:
    M.ensure_schema(store)
    store.db.executescript(STATE_SCHEMA)
    cols = {r[1] for r in store.db.execute("PRAGMA table_info(assessment_state)")}
    if "dismissed_at" not in cols:
        store.db.execute("ALTER TABLE assessment_state ADD COLUMN dismissed_at INTEGER")
    for col, kind in (("result", "TEXT"), ("result_note", "TEXT"), ("notified_new_at", "INTEGER"),
                      ("notified_due_at", "INTEGER")):
        if col not in cols:
            store.db.execute(f"ALTER TABLE assessment_state ADD COLUMN {col} {kind}")
    store.db.executescript(PRACTICE_SCHEMA)
    store.db.commit()


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s)


_ALIAS_KEY = {_squash(name): _squash(max(group, key=lambda s: (len(s), s)))
              for group in M.COMPANY_ALIASES for name in group}
_ALIAS_KEY.update({_squash(n): "pwc" for n in ("pwc", "pricewaterhousecoopers", "pricewaterhouse coopers")})


def company_key(name: str | None) -> str:
    """One key per employer, however its emails spell it."""
    company, _ = M.clean_company_guess(name)
    key = _squash(norm_company(company or ""))
    return _ALIAS_KEY.get(key, key)


def _row_company(r) -> str | None:
    """The employer the email's words or its matched posting name. A bare
    sender hint is not used here - see _sender_hint."""
    if r["job_company"] and r["job_source"] != M.PLACEHOLDER_SOURCE:
        return r["job_company"]
    if r["company_guess"]:
        return r["company_guess"]
    named = M.subject_company(r["subject"] or "")
    if named:
        return named
    # A placeholder row named after a job is not an employer.
    job = r["job_company"]
    if job and (M._JOB_WORD.search(job) or M._NOT_A_COMPANY.match(job)):
        return None
    return job or None


def _same_mailbox_names(rows) -> dict[str, str]:
    """{longer key: shorter key} where one employer mailbox's emails name it both ways, the longer name beginning with
    the shorter one's words."""
    by_tenant: dict[str, dict] = {}
    for r in rows:
        name = _row_company(r)
        key = company_key(name)
        if not key:
            continue
        words = norm_company(M.clean_company_guess(name)[0] or "").split()
        for t in _tenants(r["from_addr"]):
            by_tenant.setdefault(t, {})[key] = words
    out = {}
    for names in by_tenant.values():
        for short, a in names.items():
            for long, b in names.items():
                if short != long and len(a) < len(b) and b[:len(a)] == a:
                    out[long] = short
    return out


SAME_TEST_WITHIN = 15 * 60


def _one_test_two_names(rows) -> dict[str, str]:
    """{email id: employer's key} for a platform's invite that names the employer its own way. Wolverine Execution
    Services' mail and Coderbyte's invite from "WEX" came a minute apart for one Trading Operations Engineer test
    and were two cards: same role, minutes apart, and the employer's own email decides the name."""
    tests = [r for r in rows if r["kind"] == M.KIND_ASSESSMENT]
    out = {}
    for r in tests:
        if not M.ASSESSMENT_SENDERS.search((r["from_addr"] or "").strip()):
            continue
        role = role_of(_text(r)) or r["title_guess"]
        employers = [x for x in tests if not M.ASSESSMENT_SENDERS.search((x["from_addr"] or "").strip())
                     and company_key(_row_company(x))]
        theirs = {company_key(_row_company(x)) for x in employers
                  if abs(x["received_at"] - r["received_at"]) <= SAME_TEST_WITHIN
                  and _same_role_known(role, role_of(_text(x)) or x["title_guess"])}
        mine = _name_words(_row_company(r))
        if not theirs and mine:
            theirs = {company_key(_row_company(x)) for x in employers
                      if abs(x["received_at"] - r["received_at"]) <= 2 * 86400
                      and len(_name_words(_row_company(x))) > len(mine) and _name_words(_row_company(x))[:len(mine)] == mine
                      and _same_role(role, role_of(_text(x)) or x["title_guess"])}
        if len(theirs) == 1 and (key := theirs.pop()) != company_key(_row_company(r)):
            out[r["id"]] = key
    return out


def _name_words(name: str | None) -> list[str]:
    return norm_company(M.clean_company_guess(name)[0] or "").split()


def _nearest_of_mailbox(r, rows, key_of) -> str | None:
    """For an email that names nobody, from a mailbox that has written under several names of one employer ("Wolverine
    Trading" in October, "Wolverine Execution Services" in December): the name it wrote under within two days."""
    mine = set(_tenants(r["from_addr"]))
    near = sorted((abs(x["received_at"] - r["received_at"]), key_of(x)) for x in rows
                  if x is not r and mine & set(_tenants(x["from_addr"])) and key_of(x))
    if not near or near[0][0] > 2 * 86400:
        return None
    keys = {k for _gap, k in near}
    stem = min(keys, key=len)[:5]
    return near[0][1] if len(stem) == 5 and all(k.startswith(stem) for k in keys) else None


def _sender_hint(r) -> str | None:
    hints = M.sender_company_hints(r["from_addr"])
    return hints[0] if hints else None


def _domain(from_addr: str | None) -> str:
    return (from_addr or "").rsplit("@", 1)[-1].lower().strip()


_GENERIC_TOKENS = M.GENERIC_LOCALS | {"no", "not", "do", "reply", "noreply", "donotreply"}


def _tenants(from_addr: str | None) -> list[str]:
    """What a sender address says about WHICH employer sent it, most specific
    first: the employer's own mailbox on a shared ATS ("wolve@pinpoint.email"
    and "no-reply.wolve@pinpoint.email" are both Wolverine's), then the
    employer's own domain ("pg.com"). A platform's shared "do-not-reply@
    coderbyte.com" says nothing and gives none."""
    addr = (from_addr or "").lower().strip()
    if "@" not in addr:
        return []
    local, domain = addr.rsplit("@", 1)
    out = []
    tokens = [t for t in re.split(r"[._+]", local.split("+", 1)[0]) if t]
    own = [t for t in tokens if t not in _GENERIC_TOKENS and not t.isdigit()]
    if own:
        out.append(".".join(own) + "@" + domain)
    if any(not M.VENDOR_LABELS.match(x) for x in domain.split(".")[:-1]):
        out.append(domain)
    return out


def _text(r) -> str:
    return f"{r['subject'] or ''}\n{r['snippet'] or ''}"


def _full(r) -> str:
    """The whole email when it was kept (assessment mail), else its stored start."""
    keys = r.keys() if hasattr(r, "keys") else ()
    return (r["body"] if "body" in keys else None) or r["snippet"] or ""


_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.I)
_WRAPPED = re.compile(r"https?(?::|%3A)(?:/|%2F){2}", re.I)
_NOT_A_CODE = re.compile(r"-[a-z]{3,}|^\d+$", re.I)    # "qxyaa8wels-disability-accommodations", "1302"
_HELP_PATH = re.compile(r"/(article|help|support|faq|privacy|terms|accommodations?|unsubscribe)|helpdocs|zendesk|"
                        r"freshdesk|preferences", re.I)


def _real_url(url: str) -> str:
    """A tracking redirect's own address ("...awstrack.me/L0/https:%2F%2Fwww.ondemandassessment.com%2Fe%2F...")."""
    starts = [m.start() for m in _WRAPPED.finditer(url or "")]
    if len(starts) < 2:
        return url or ""
    inner = url[starts[-1]:]
    if "%2f" in inner[:14].lower():
        # Encoded, so its own slashes are %2F: the first plain "/" is the tracker's again ("/1/0100...").
        cut = inner.find("/")
        inner = inner[:cut] if cut > 0 else inner
    return unquote(inner)


def _is_code(part: str) -> bool:
    return (10 <= len(part) <= 80 and re.fullmatch(r"[A-Za-z0-9_=-]+", part) is not None
            and not _NOT_A_CODE.search(part)
            and (re.search(r"\d", part) is not None or (part.lower() != part and part.upper() != part)))


def link_codes(r) -> set[str]:
    """host|code for each personal code in an email's test links; help and policy pages have none."""
    urls = [str(link.get("url") or "") for link in json.loads(r["links"] or "[]")] + _URL.findall(_full(r))
    out = set()
    for url in urls:
        url = _real_url(url.rstrip(".,;:"))
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().removeprefix("www.")
        if not host or _HELP_PATH.search(url):
            continue
        for part in [*parts.path.split("/"), *(v for _k, v in parse_qsl(parts.query))]:
            if _is_code(part):
                out.add(f"{host}|{part}")
    return out


def _named(r) -> tuple[int, str | None]:
    """How surely an email names its employer: 2 by its posting, 1 by a name the current rules accept, 0 not."""
    if r["job_company"] and r["job_source"] != M.PLACEHOLDER_SOURCE:
        return 2, r["job_company"]
    guess = M.clean_company_guess(r["company_guess"])[0] if r["company_guess"] else None
    if guess and not M._NOT_A_COMPANY.match(guess) and not M._NOT_A_NAME_END.search(guess.strip()):
        return 1, guess
    return 0, None


def _names_by_code(rows) -> dict[str, str]:
    """{email id: employer} for assessment mail whose test code another email of that test names more surely, within
    a round of each other. Nothing changes where the code's best names disagree."""
    codes = {r["id"]: link_codes(r) for r in rows if r["kind"] == M.KIND_ASSESSMENT}
    seen: dict[str, list] = {}
    for r in rows:
        strength, name = _named(r) if r["id"] in codes else (0, None)
        if strength:
            for c in codes[r["id"]]:
                seen.setdefault(c, []).append((strength, company_key(name), name, r["received_at"]))
    out = {}
    for r in rows:
        own = _named(r)[0] if r["id"] in codes else 3
        found = [x for c in codes.get(r["id"], ()) for x in seen.get(c, [])
                 if abs(x[3] - r["received_at"]) <= ROUND_GAP]
        if not found:
            continue
        top = max(x[0] for x in found)
        keys = {x[1]: x[2] for x in found if x[0] == top}
        if top > own and len(keys) == 1:
            out[r["id"]] = next(iter(keys.values()))
    return out


# A receipt that says which platform's email comes next owns that platform's invite when the invite names nobody.
ANNOUNCED_WITHIN = 24 * 3600


# The role an email is about, so a company's rejection of one application does not close the assessment for another.
_ROLE = re.compile(
    r"\b(?:for|to|in)\s+(?:the |our |this )?(?P<t>[A-Z0-9][\w &/,().+'-]{2,100}?)\s+"
    r"(?:role|position|opportunity|program(?:me)? at)\b"
    r"|\bthe position (?P<t2>[A-Z0-9][\w &/,().+'-]{2,100}?)\s*[!.]"
    r"|\bapplying to (?:the |our )?(?P<t3>[A-Z0-9][\w &/,().+'-]{2,120}?)\s*[!.]"
    # P&G's rejection: "your application for the position: IT Engineering
    # (Software, Platform, & Network) (2027 Grads) at P&G."
    r"|\bposition:\s*(?P<t4>[A-Z0-9][\w &/,().+'-]{2,120}?)\s+at\s")
_ROLE_WORD = re.compile(
    r"\b(engineer\w*|developer|analyst|intern\w*|associate|scientist|program(me)?|"
    r"specialist|administrator|architect|technolog\w+|grads?|co-?op)\b", re.I)
# Words that say nothing about WHICH role: years, seasons, "start".
_STOP = {"the", "a", "an", "of", "and", "for", "to", "in", "at", "role", "position",
         "opportunity", "start", "summer", "fall", "spring", "winter", "grads", "grad",
         "2025", "2026", "2027", "2028", "2029"}
_ROLE_TAIL = re.compile(r"\s+(role|position|opportunity)\b.*$", re.I)


# HackerRank names the program in the subject: "Your HackerRank JPMorganChase -
# NAMR Software Engineer Program - Campus Hiring - 2027 Invitation".
_HACKERRANK_ROLE = re.compile(
    r"^(?:Reminder:\s*|Your HackerRank\s+)?[^-–—\n]+?\s[-–—]\s"
    r"(?P<t>[^\n]+?)\s+(?:Invitation|invite)\s*$", re.I)


def role_of(text: str) -> str | None:
    m = _HACKERRANK_ROLE.match((text or "").split("\n", 1)[0])
    if m and _ROLE_WORD.search(m.group("t")):
        return m.group("t").strip()
    for m in _ROLE.finditer(text or ""):
        t = (m.group("t") or m.group("t2") or m.group("t3") or m.group("t4") or "")
        t = _ROLE_TAIL.sub("", t).strip(" -,")
        t = re.sub(r"^.{0,60}?\band our\s+", "", t)
        t = re.sub(r"[\s(]+[A-Z]{1,4}-?\d{4,}\)?$", "", t)
        if _ROLE_WORD.search(t):
            return t
    return None


def _same_role_known(a: str | None, b: str | None) -> bool:
    """True only when both roles are known and agree (an interview for some
    other application at the same company proves nothing about this test)."""
    return bool(a and b and _same_role(a, b))


def _same_role(a: str | None, b: str | None) -> bool:
    """True unless both roles are known and clearly different."""
    if not a or not b:
        return True
    ta = {w for w in re.findall(r"[a-z0-9]+", a.lower()) if w not in _STOP}
    tb = {w for w in re.findall(r"[a-z0-9]+", b.lower()) if w not in _STOP}
    if not ta or not tb:
        return True
    return len(ta & tb) / len(ta | tb) >= 0.4 or ta <= tb or tb <= ta


_TITLE_WORDS = re.compile(r"[a-z0-9]+")


def _title_words(text: str | None) -> set[str]:
    return set(_TITLE_WORDS.findall((text or "").lower())) - _STOP


def _employer_by_title(r, titles: list[tuple[str, set]]) -> str | None:
    """The one employer whose applied-for title an email names, for an invite that names no employer. San Francisco's
    FastTest invite ("Technology Engineer - Associate (1041) - Security Specialty") came from SmartRecruiters'
    shared sender and linked to nothing. At least five words of the title, seven tenths of it, and one employer
    only."""
    words = _title_words(f"{r['subject'] or ''} {(r['snippet'] or '')[:600]}")
    hits: dict[str, str] = {}
    for company, t in titles:
        got = len(t & words)
        if len(t) >= 4 and got >= 5 and got / len(t) >= 0.7:
            hits.setdefault(company_key(company), company)
    return next(iter(hits.values())) if len(hits) == 1 else None


def _refiled(r: dict) -> dict:
    """The row as the current mail rules would file it."""
    if r["kind"] == M.KIND_APPLIED and M.refiled_as_rejection(r["from_addr"], r["subject"], r["snippet"],
                                                              r["received_at"]):
        r["kind"] = M.KIND_REJECTED
    return r


def _new_invite_after_completion(rnd: list, r) -> bool:
    """An invitation that comes after the round's own "assessment completed" is a new test, whatever the gap: P&G's Nov
    30 invite was completed on Dec 3, and the Dec 8 invite for a second application was folded into it and never
    shown."""
    return (phase_of(r["subject"] or "", r["snippet"] or "") == "invite"
            and any(phase_of(x["subject"] or "", x["snippet"] or "") == "completed" for x in rnd))


def build(store, now: int | None = None) -> dict:
    """Every assessment round, newest first, with its countdown."""
    now = now or int(time.time())
    ensure_schema(store)
    rows = store.db.execute(
        "SELECT e.id, e.from_addr, e.subject, e.snippet, e.received_at, e.kind, e.links, "
        "CASE WHEN e.kind = 'assessment' THEN e.body END AS body, "
        "e.company_guess, e.title_guess, e.matched_job_id, j.company AS job_company, "
        "j.title AS job_title, j.source AS job_source "
        "FROM email_events e LEFT JOIN jobs j ON j.id = e.matched_job_id "
        "WHERE e.kind IN ('assessment','applied','rejected','interview','offer') "
        "AND e.received_at IS NOT NULL ORDER BY e.received_at").fetchall()
    rows = [_refiled(dict(r)) for r in rows]
    from .submission_mail import visible_links
    links = visible_links(store.db)
    for row in rows:
        row["attempt_id"] = links.get(row["id"])
    applied_titles = [(co, _title_words(t)) for co, t in store.db.execute(
        "SELECT company, title FROM jobs WHERE status = 'applied' AND COALESCE(source, '') != ? "
        "AND title IS NOT NULL AND company IS NOT NULL", (M.PLACEHOLDER_SOURCE,))]
    by_company: dict[str, dict] = {}
    tenant_key: dict[str, str] = {}
    platform_sent: dict[str, list] = {}    # platform domain -> [(when, key)]
    receipts: list[tuple] = []             # (when, key, words) of each application email
    orphans = []
    by_code = _names_by_code(rows)

    def add(key, name, r):
        c = by_company.setdefault(key, {"name": name, "rows": []})
        if r["kind"] == M.KIND_ASSESSMENT and r["company_guess"] and r["id"] not in renamed:
            c["name"] = M.clean_company_guess(r["company_guess"])[0] or c["name"]
        c["name"] = c["name"] or name
        c["rows"].append(r)

    from . import config
    same = _same_mailbox_names(rows)
    renamed = _one_test_two_names(rows)

    def key_of(row):
        k = company_key(by_code.get(row["id"]) or _row_company(row))
        return same.get(k, k)

    for r in rows:
        name = by_code.get(r["id"]) or _row_company(r)
        key = company_key(name)
        key = same.get(key, key)
        if r["id"] in renamed:
            key, name = same.get(renamed[r["id"]], renamed[r["id"]]), None
        if not key:
            orphans.append(r)
            continue
        if config.is_banned(name) or config.mentions_banned(r["subject"], r["from_addr"]):
            continue
        add(key, name, r)
        if r["kind"] == M.KIND_APPLIED:
            receipts.append((r["received_at"], key, _text(r)))
        if r["kind"] == M.KIND_ASSESSMENT and M.ASSESSMENT_SENDERS.search((r["from_addr"] or "").strip()):
            platform_sent.setdefault(_domain(r["from_addr"]), []).append((r["received_at"], key))
        # A mailbox two employers send from identifies neither.
        for t in _tenants(r["from_addr"]):
            tenant_key[t] = key if tenant_key.get(t, key) == key else ""
    # An email whose words name no employer still belongs to one.
    for r in orphans:
        key = next((tenant_key[t] for t in _tenants(r["from_addr"]) if tenant_key.get(t)), None)
        if not key and r["kind"] == M.KIND_ASSESSMENT:
            key = _nearest_of_mailbox(r, rows, key_of)
        if not key and r["kind"] == M.KIND_ASSESSMENT:
            titled = _employer_by_title(r, applied_titles)
            if titled:
                add(company_key(titled), titled, r)
                continue
        if not key and r["kind"] == M.KIND_ASSESSMENT:
            # The one application whose receipt, shortly before, said this platform's email would follow.
            said = [re.compile(r"\b" + re.escape(p) + r"\b") for p in platform_of(r["from_addr"], _text(r))]
            announced = {k for at, k, words in receipts
                         if r["received_at"] - ANNOUNCED_WITHIN <= at <= r["received_at"]
                         and any(p.search(words) for p in said)}
            key = announced.pop() if len(announced) == 1 else None
        if not key and r["kind"] == M.KIND_ASSESSMENT:
            recent = {k for at, k in platform_sent.get(_domain(r["from_addr"]), [])
                      if r["received_at"] - ROUND_GAP <= at <= r["received_at"]}
            key = recent.pop() if len(recent) == 1 else None
        if key:
            add(key, None, r)
            continue
        hint = _sender_hint(r)
        if hint:
            add(company_key(hint), hint, r)
        elif r["kind"] == M.KIND_ASSESSMENT:
            add(f"sender:{_domain(r['from_addr'])}", None, r)
    for c in by_company.values():
        c["rows"].sort(key=lambda r: r["received_at"])
        c["name"] = c["name"] or "Unknown employer"

    done = {r["key"]: r["done_at"] for r in store.db.execute(
        "SELECT key, done_at FROM assessment_state WHERE done_at IS NOT NULL")}
    dismissed = {r["key"]: r["dismissed_at"] for r in store.db.execute(
        "SELECT key, dismissed_at FROM assessment_state WHERE dismissed_at IS NOT NULL")}
    items = []
    for key, c in by_company.items():
        tests = [r for r in c["rows"] if r["kind"] == M.KIND_ASSESSMENT]
        rounds: list[list] = []
        for r in tests:
            if rounds and r["received_at"] - rounds[-1][-1]["received_at"] <= ROUND_GAP \
                    and not _new_invite_after_completion(rounds[-1], r):
                rounds[-1].append(r)
            else:
                rounds.append([r])
        for n, rnd in enumerate(rounds):
            until = rounds[n + 1][0]["received_at"] if n + 1 < len(rounds) else None
            items.append(_item(key, c, rnd, done, now, until, dismissed))
    # To-do first: dated ones by deadline, then undated ones oldest invite
    # first; then everything finished, newest first.
    def order(i):
        if i["status"] not in ACTIVE:
            return (2, -(i["invited_at"] or 0))
        return (0, i["due_at"]) if i["due_at"] is not None else (1, i["invited_at"] or 0)
    items.sort(key=order)
    said = {r["key"]: (r["result"], r["result_note"]) for r in store.db.execute(
        "SELECT key, result, result_note FROM assessment_state WHERE result IS NOT NULL")}
    log = practice(store)
    for i in items:
        i.update(result_of(i, said.get(i["key"])))
        i["last_practice"] = last_practice(log, i["platforms"])
    gaps = [i["gap_seconds"] for i in items if i["gap_seconds"] is not None]
    week = now - 7 * 86400
    stats = {
        # How the rounds ended. `taken` is every round with a result other than "not taken".
        "taken": sum(1 for i in items if i["result"] in ("passed", "failed", "no_word")),
        "passed": sum(1 for i in items if i["result"] == "passed"),
        "failed": sum(1 for i in items if i["result"] == "failed"),
        "no_word": sum(1 for i in items if i["result"] == "no_word"),
        "missed": sum(1 for i in items if i["result"] == "missed"),
        "rejected_first": sum(1 for i in items if i["result"] == "rejected_first"),
        "not_taken": sum(1 for i in items if i["result"] == "not_taken"),
        "practice_week": sum(1 for p in log if p["at"] >= week),
        "practice_last_at": log[0]["at"] if log else None,
        "todo": sum(1 for i in items if i["status"] in ACTIVE),
        "no_deadline": sum(1 for i in items if i["status"] in ("no_deadline", "open", "past_target")),
        "overdue": sum(1 for i in items if i["status"] == "overdue"),
        "with_application": len(gaps),
        "within_hour": sum(1 for g in gaps if g <= 3600),
        "within_day": sum(1 for g in gaps if g <= 86400),
        "median_gap_seconds": int(statistics.median(gaps)) if gaps else None,
    }
    return {"items": items, "stats": stats, "now": now, "practice": log[:20],
            "result_labels": RESULT_LABEL}


def _follow_up(rnd: list, invited_at: int) -> dict | None:
    """When the employer last came back about a test it had already asked for: {"at", "times", "by"}, `by` the person
    who wrote when there was one. None when it never has. A completion notice and a replacement link are not
    follow-ups."""
    times, last_at, by = 0, 0, ""
    for r in rnd:
        at = r["received_at"]
        phase = phase_of(r["subject"] or "", r["snippet"] or "")
        who = M.person_named(r["from_addr"])
        if phase in ("completed", "updated") or at - invited_at <= SAME_EMAIL_WITHIN or (phase != "reminder" and not who):
            continue
        if not times or at - last_at > SAME_EMAIL_WITHIN:
            times, by = times + 1, ""
        by, last_at = by or who, at
    return {"at": last_at, "times": times, "by": by} if times else None


def _item(key: str, c: dict, rnd: list, done: dict, now: int, until: int | None = None,
          dismissed: dict | None = None) -> dict:
    first = rnd[0]
    invited_at = first["received_at"]
    round_key = f"{key}:{_dt.datetime.fromtimestamp(invited_at).strftime('%Y-%m-%d')}"
    events = []
    ranked: list[tuple] = []        # every open email's links, to sort below
    platforms: list[str] = []
    for r in rnd:
        ph = phase_of(r["subject"] or "", r["snippet"] or "")
        for p in platform_of(r["from_addr"], _text(r)):
            if p not in platforms:
                platforms.append(p)
        events.append({"id": r["id"], "phase": ph, "received_at": r["received_at"],
                       "subject": r["subject"], "from_addr": r["from_addr"]})
        if ph != "completed":
            for n, link in enumerate(json.loads(r["links"] or "[]")):
                ranked.append((_is_help_link(link), ph != "updated", not _START_LINK.search(link.get("text") or ""),
                               -r["received_at"], n, link))
    # The task link first: a help article never leads, and the newest email's link beats an older one, because a
    # re-sent link replaces the old one.
    links: list[dict] = []
    for *_k, link in sorted(ranked, key=lambda x: x[:5]):
        if link["url"] not in {x["url"] for x in links}:
            links.append(link)
    text_all = "\n".join(_text(r) for r in rnd)
    types = types_of(platforms, text_all)
    role = next((x for x in (role_of(_text(r)) for r in rnd) if x), None)

    applied_at = None
    for r in c["rows"]:
        if (r["kind"] == M.KIND_APPLIED
                and invited_at - LOOKBACK <= r["received_at"] <= invited_at
                and _same_role(role, role_of(_text(r)))):
            applied_at = r["received_at"]
    if applied_at is None and _RECEIPT.search(_text(first)):
        applied_at = invited_at

    # The deadline: what the latest invitation says, then any reminder, read
    # from the whole email when it was kept. With none stated, a target
    # (TARGET_DAYS), or a documented platform default when that is sooner.
    due = None
    for r in reversed(rnd):
        if phase_of(r["subject"] or "", r["snippet"] or "") == "completed":
            continue
        found = deadline_of(_full(r), r["received_at"], invited_at)
        if found:
            due = {"at": found[0], "source": "stated", "words": found[1]}
            break
    if due is None:
        days = ASAP_TARGET_DAYS if any(_ASAP.search(_full(r)) for r in rnd) else TARGET_DAYS
        defaults = [PLATFORM_DEFAULT_DAYS[p] for p in platforms if PLATFORM_DEFAULT_DAYS.get(p, 99) < days]
        if defaults:
            due = {"at": invited_at + min(defaults) * 86400, "source": "platform",
                   "words": no_deadline_note(platforms, key)}
        else:
            due = {"at": invited_at + days * 86400, "source": "target",
                   "words": f"{no_deadline_note(platforms, key)} {target_note(days)}"}

    round_attempts = {r["attempt_id"] for r in rnd if r.get("attempt_id")}

    def related(row):
        # Group assessments may still cover multiple roles where mail names no attempt.
        attempt = row.get("attempt_id")
        return not round_attempts or not attempt or attempt in round_attempts

    completed_at = next((e["received_at"] for e in events if e["phase"] == "completed"), None)
    completed_via = "email" if completed_at else None
    # Mail from the employer after the invite can prove it was taken without a
    # completion email: a rejection citing the results, or an interview or
    # offer for this same role. Bounded by the next round, so a second
    # round's mail does not close the first.
    if not completed_at:
        for r in c["rows"]:
            if not related(r) or r["received_at"] <= invited_at or (until and r["received_at"] >= until):
                continue
            if r["received_at"] > invited_at + LOOKBACK:
                break
            if r["kind"] == M.KIND_REJECTED and _RESULTS.search(_text(r)):
                completed_at, completed_via = r["received_at"], "result"
                break
            if r["kind"] in (M.KIND_INTERVIEW, M.KIND_OFFER)                     and _same_role_known(role, role_of(_text(r))):
                completed_at, completed_via = r["received_at"], "later_email"
                break
    # When the test's emails name no role, the posting they are filed on does: P&G's rejection for a PhD hair-care role
    # says nothing about the test for its Data & AI internship.
    applied_for = role or next((r.get("job_title") for r in rnd
                                if r.get("job_title") and r.get("job_source") != M.PLACEHOLDER_SOURCE), None)
    rejection = next((r for r in c["rows"]
                      if r["kind"] == M.KIND_REJECTED and related(r)
                      and invited_at <= r["received_at"] <= invited_at + LOOKBACK
                      and _same_role(applied_for, role_of(_text(r)))), None)
    rejected_at = rejection["received_at"] if rejection else None
    # A rejection within a day of the deadline was on its way anyway.
    missed = bool(rejection) and (bool(_MISSED_SAID.search(_text(rejection)))
                                  or (due["source"] == "stated" and rejected_at - due["at"] > 86400))
    last_reminder = max((e["received_at"] for e in events if e["phase"] == "reminder"), default=None)
    manual_done = done.get(round_key)
    dismissed_at = (dismissed or {}).get(round_key)
    if completed_at or manual_done:
        status = "done"
    elif dismissed_at:
        status = "dismissed"
    elif rejected_at:
        status = "closed"
    elif due["at"] is None:
        # No date to count down to. A RECENT reminder says it is still open -
        # P&G's "ACTION NEEDED" eight days after the invite. HackerRank's
        # automatic reminder 36 minutes after JPMorgan's invite says nothing
        # about a week later. Otherwise it is simply waiting.
        fresh = last_reminder and now - last_reminder <= REMINDER_FRESH
        status = "open" if fresh else "no_deadline"
    elif due["at"] < now:
        # A stated deadline that passed is overdue; a target or a platform
        # default that passed is not a closed door, so check the link. A
        # reminder after it says the link still works.
        if due["source"] == "stated":
            status = "overdue"
        elif last_reminder and last_reminder > due["at"] and (due["source"] != "target"
                                                              or now - last_reminder <= REMINDER_FRESH):
            status = "open"
        else:
            status = "past_target" if due["source"] == "target" else "past_default"
    elif due["at"] - now <= SOON:
        status = "due_soon"
    else:
        status = "pending"
    last_word = max(e["received_at"] for e in events)
    if (status == "overdue" and now - max(due["at"], last_word) > LAPSE_AFTER) or \
            (status in ("no_deadline", "past_default", "past_target") and now - last_word > STALE_AFTER):
        status = "lapsed"

    # Which applications the employer has already answered after this test
    # (P&G sent one assessment for four roles and rejected one of them).
    results = []
    for r in c["rows"]:
        if r["kind"] == M.KIND_REJECTED and r["received_at"] > invited_at                 and (not until or r["received_at"] < until)                 and r["received_at"] <= invited_at + LOOKBACK:
            results.append({"outcome": "rejected", "at": r["received_at"],
                            "role": role_of(_text(r)) or r["title_guess"],
                            "after_assessment": bool(_RESULTS.search(_text(r))),
                            "event_id": r["id"]})

    # The roles applied to at this company around then (P&G sends one
    # assessment for several applications).
    roles = [role] if role else []
    for r in c["rows"]:
        if r["kind"] not in (M.KIND_APPLIED, M.KIND_ASSESSMENT) \
                or not (invited_at - LOOKBACK <= r["received_at"] <= invited_at + 7 * 86400):
            continue
        t = role_of(_text(r)) or r["title_guess"]
        if r["kind"] == M.KIND_APPLIED and role and not _same_role(role, t):
            continue
        # One application worded two ways ("Associate Software Engineer" in the
        # invite, "Associate Engineer - 2027 Start" in the receipt) is one.
        if t and not any(_same_role(t, x) for x in roles):
            roles.append(t)
    return {
        "key": round_key, "company": c["name"], "role": role, "roles": roles[:6],
        "platforms": platforms, "types": types,
        "type_labels": [TYPE_LABEL[t] for t in types],
        "minutes": minutes_of(text_all),
        "applied_at": applied_at, "invited_at": invited_at,
        "gap_seconds": (invited_at - applied_at) if applied_at is not None else None,
        "due_at": due["at"], "due_source": due["source"], "due_words": due["words"],
        "last_reminder_at": last_reminder, "follow_up": _follow_up(rnd, invited_at),
        "completed_at": completed_at, "completed_via": completed_via,
        "rejected_at": rejected_at, "missed": missed, "results": results,
        "done_at": manual_done, "dismissed_at": dismissed_at, "status": status, "links": links[:4],
        "events": _collapse(events), "email_count": len(events),
    }


# A button that opens the test, by its words ("Access My Assessments", "Start Assessment"): it beats a newer email's
# other links, except a replacement link.
_START_LINK = re.compile(r"\b(start|take|begin|access|launch|continue|complete|go to)\b.{0,30}\b(assessments?|tests?|challenges?|"
                         r"interview)\b|^\s*get started\s*$", re.I)


def _is_help_link(link: dict) -> bool:
    return bool(M._LINK_HELP.search(link.get("text") or "")
                or M._LINK_HELP_URL.search(link.get("url") or ""))


# "ACTION NEEDED - P&G Online Assessment (R000157913)" and "(R000157917)" are
# the same email sent once per application.
_REQ_NUMBER = re.compile(r"\(?\b[A-Z]{0,4}[-_]?\d{5,}\b\)?", re.I)


def _subject_shape(subject: str | None) -> str:
    s = _REQ_NUMBER.sub(" ", re.sub(r"^\s*subject:\s*", "", subject or "", flags=re.I))
    return " ".join(s.lower().split())


def _collapse(events: list[dict]) -> list[dict]:
    """One line per email, not per copy."""
    out: list[dict] = []
    for e in events:
        last = out[-1] if out else None
        if (last and last["phase"] == e["phase"]
                and _subject_shape(last["subject"]) == _subject_shape(e["subject"])
                and e["received_at"] - last["received_at"] <= 600):
            last["count"] += 1
            last["ids"].append(e["id"])
            continue
        out.append({**e, "count": 1, "ids": [e["id"]]})
    return out


def set_done(store, key: str, done: bool = True, now: int | None = None) -> dict:
    ensure_schema(store)
    if done:
        store.db.execute(
            "INSERT INTO assessment_state(key, done_at) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET done_at=excluded.done_at",
            (key, now or int(time.time())))
    else:
        store.db.execute("UPDATE assessment_state SET done_at=NULL WHERE key=?", (key,))
    store.db.commit()
    return {"ok": True}


def set_dismissed(store, key: str, dismissed: bool = True, now: int | None = None) -> dict:
    ensure_schema(store)
    if dismissed:
        store.db.execute(
            "INSERT INTO assessment_state(key, dismissed_at) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET dismissed_at=excluded.dismissed_at",
            (key, now or int(time.time())))
    else:
        store.db.execute("UPDATE assessment_state SET dismissed_at=NULL WHERE key=?", (key,))
    store.db.commit()
    return {"ok": True}


# --- how a round ended, practice, and notices ---
# The tracker knew whether a test was still to do and nothing about how it went: a round was done, closed or
# dismissed. Eleven companies had sent a test and nobody could count how many were taken or passed, and the two that
# lapsed (JPMorganChase, CTC) read the same as a finished one.

RESULTS = ("passed", "failed", "no_word", "missed", "rejected_first", "not_taken")
# "failed" is stored as before but shown as "Not moved forward". A pass on the platform is not the employer's
# decision: the score is ranked against other candidates and the cut-off is not shown.
RESULT_LABEL = {"passed": "Moved forward", "failed": "Not moved forward", "no_word": "Taken, no word yet",
                "missed": "Missed the deadline", "rejected_first": "Rejected before you took it", "not_taken": "Not taken"}

PRACTICE_SCHEMA = """
CREATE TABLE IF NOT EXISTS practice_log (
  id       INTEGER PRIMARY KEY AUTOINCREMENT,
  at       INTEGER NOT NULL,
  platform TEXT,
  minutes  INTEGER,
  solved   INTEGER,
  total    INTEGER,
  note     TEXT
);
"""


def result_of(item: dict, said: tuple | None = None) -> dict:
    if said and said[0] in RESULTS:
        return {"result": said[0], "result_source": "owner", "result_note": said[1] or ""}
    status = item["status"]
    if status == "done":
        if item.get("completed_via") == "later_email":
            guess = "passed"
        elif item.get("completed_via") == "result" or item.get("rejected_at") \
                or any(r.get("after_assessment") for r in item.get("results") or []):
            guess = "failed"
        else:
            guess = "no_word"
    elif status == "closed":
        guess = "missed" if item.get("missed") else "rejected_first"
    elif status == "lapsed":
        guess = "missed" if item.get("due_source") == "stated" else "not_taken"
    elif status == "dismissed":
        guess = "not_taken"
    else:
        guess = None
    return {"result": guess, "result_source": "mail" if guess else None, "result_note": ""}


def set_result(store, key: str, result: str | None, note: str = "", now: int | None = None) -> dict:
    ensure_schema(store)
    if result is not None and result not in RESULTS:
        return {"error": f"result is one of: {', '.join(RESULTS)}"}
    store.db.execute(
        "INSERT INTO assessment_state(key, result, result_note) VALUES(?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET result=excluded.result, result_note=excluded.result_note",
        (key, result, (note or "").strip()[:500] or None))
    if result in ("passed", "failed", "no_word"):
        store.db.execute("UPDATE assessment_state SET done_at=COALESCE(done_at, ?) WHERE key=?",
                         (now or int(time.time()), key))
    store.db.commit()
    return {"ok": True}


def add_practice(store, platform: str = "", minutes=None, solved=None, total=None, note: str = "",
                 at: int | None = None) -> dict:
    """One timed practice set: where or in what format, how long, how many solved of how many."""
    ensure_schema(store)

    def num(v, top):
        try:
            return max(0, min(top, int(v))) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None
    minutes, solved, total = num(minutes, 600), num(solved, 200), num(total, 200)
    if minutes is None and solved is None and not (note or "").strip():
        return {"error": "say how long it took or how many you solved"}
    cur = store.db.execute(
        "INSERT INTO practice_log(at, platform, minutes, solved, total, note) VALUES(?,?,?,?,?,?)",
        (at or int(time.time()), (platform or "").strip()[:60] or None, minutes, solved, total,
         (note or "").strip()[:500] or None))
    store.db.commit()
    return {"ok": True, "id": cur.lastrowid}


def remove_practice(store, practice_id: int) -> dict:
    ensure_schema(store)
    store.db.execute("DELETE FROM practice_log WHERE id=?", (int(practice_id),))
    store.db.commit()
    return {"ok": True}


def practice(store, limit: int = 200) -> list[dict]:
    """Practice sets, newest first."""
    return [{"id": r[0], "at": r[1], "platform": r[2] or "", "minutes": r[3], "solved": r[4], "total": r[5],
             "note": r[6] or ""}
            for r in store.db.execute(
                "SELECT id, at, platform, minutes, solved, total, note FROM practice_log "
                "ORDER BY at DESC, id DESC LIMIT ?", (limit,))]


def last_practice(log: list[dict], platforms: list[str]) -> dict | None:
    """The newest practice set in this round's own format, else the newest of any kind (`same_platform` False)."""
    want = {p.lower() for p in platforms or []}
    for p in log:
        if want and p["platform"].lower() in want:
            return {**p, "same_platform": True}
    return {**log[0], "same_platform": False} if log else None


NOTICE_NEW_WINDOW = 7 * 86400     # an invite older than this is not announced as new


def _plain(text: str, n: int = 80) -> str:
    """Employer names come from mail, which strangers write: one line, printable, short."""
    return re.sub(r"\s+", " ", "".join(ch for ch in (text or "") if ch.isprintable())).strip()[:n]


def due_notices(store, now: int | None = None) -> list[dict]:
    """The desktop notices that are owed and have not gone out: a new round to do, and a deadline within 48 hours.
    Each round gets each notice once."""
    now = now or int(time.time())
    ensure_schema(store)
    sent = {r["key"]: (r["notified_new_at"], r["notified_due_at"]) for r in store.db.execute(
        "SELECT key, notified_new_at, notified_due_at FROM assessment_state")}
    out = []
    for i in build(store, now)["items"]:
        if i["status"] not in ACTIVE:
            continue
        new_at, due_at = sent.get(i["key"], (None, None))
        what = ", ".join(x for x in (" / ".join(i["platforms"]), " + ".join(i["type_labels"])) if x) or "assessment"
        company = _plain(i["company"]) or "An employer"
        # A target is not a deadline: it is said in the new-round notice, never as "due in".
        stated = i["due_source"] != "target"
        if i["due_at"] and stated and 0 < i["due_at"] - now <= SOON and not due_at:
            left = max(1, (i["due_at"] - now) // 3600)
            out.append({"key": i["key"], "kind": "due", "title": f"Assessment due in {left} h: {company}",
                        "body": f"{what}. Due {_dt.datetime.fromtimestamp(i['due_at']).strftime('%a %b %d %H:%M')}."})
        elif not new_at and now - i["invited_at"] <= NOTICE_NEW_WINDOW:
            day = _dt.datetime.fromtimestamp(i["due_at"]).strftime('%a %b %d %H:%M') if i["due_at"] else ""
            when = (f"Due {day}." if i["due_at"] and stated
                    else f"No deadline stated: aim to finish by {day}." if i["due_at"]
                    else "No deadline stated: open the link and check.")
            out.append({"key": i["key"], "kind": "new", "title": f"New assessment: {company}",
                        "body": f"{what}. {when}"})
    return out


def send_notices(store, now: int | None = None, send=None) -> list[dict]:
    """Raise every owed notice once and remember it went out. `send(title, body)` defaults to notify.toast; a
    notice that could not be shown is still marked, so a machine without notifications is not asked every poll."""
    now = now or int(time.time())
    if send is None:
        from . import notify
        send = notify.toast
    owed = due_notices(store, now)
    for n in owed:
        try:
            n["shown"] = bool(send(n["title"], n["body"]))
        except Exception:  # noqa: BLE001 - a notice must never break a mail poll
            n["shown"] = False
        col = "notified_due_at" if n["kind"] == "due" else "notified_new_at"
        store.db.execute(
            f"INSERT INTO assessment_state(key, {col}) VALUES(?, ?) "
            f"ON CONFLICT(key) DO UPDATE SET {col}=excluded.{col}", (n["key"], now))
    if owed:
        store.db.commit()
    return owed

