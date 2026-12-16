"""Order "Apply today" within a score, and keep one employer from filling it."""
from __future__ import annotations

import json
import re
import time
from collections import Counter

from .normalize import norm_company, norm_title

JD_MIN = 200            # same floor as store.BOARD_JD_MIN and the enrich passes
PER_COMPANY = 2         # rows one employer may hold in the brief's Apply today

_BOARD_SUFFIX = re.compile(r"\s*\([^)]*\)\s*$")
_BOARD_WORD = re.compile(r"^(\S+\s+\S+.*?)\s+(?:university|campus|students?|early careers?|graduates?|internships?)\s*$",
                         re.I)


def employer(company: str | None) -> str:
    name = _BOARD_SUFFIX.sub("", company or "").strip()
    m = _BOARD_WORD.match(name)
    return m.group(1).strip() if m else name


# Some boards post one requisition per city and put the city in the title: BNY's "2027 BNY Summer Internship Program -
# Engineering (Data Science) - Jersey City, NJ" and "... - Lake Mary, FL" took both of BNY's brief slots; Goldman's
# "... - Software Engineering - Associate - Dallas".
_SEGMENT = re.compile(r"\s*[-–—|,(/@]\s*")


_WORK_MODE = re.compile(r"(?:fully |100 )?(?:remote|hybrid|on ?site)(?: us| usa| united states)?|(?:us|usa) remote")


def req_title(title: str | None, location: str | None) -> str:
    """The normalized title with trailing segments that only repeat the
    row's own location removed, so a req posted in five cities is one key."""
    t = (title or "").strip()
    loc = f" {norm_title(location or '')} "
    for _ in range(3):
        cuts = list(_SEGMENT.finditer(t))
        if not cuts or cuts[-1].start() == 0:
            break
        tail = norm_title(t[cuts[-1].end():].rstrip(") "))
        if len(tail) < 2 or (f" {tail} " not in loc and not _WORK_MODE.fullmatch(tail)):
            break
        t = t[:cuts[-1].start()]
    return norm_title(t)


def req_key(company: str | None, title: str | None, location: str | None) -> tuple:
    """One requisition: same employer, same title once its city is set aside."""
    return norm_company(employer(company)), req_title(title, location)


def has_jd(row) -> bool:
    return len((row["description"] or "").strip()) >= JD_MIN


def _load(raw) -> list:
    try:
        out = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return out if isinstance(out, list) else []


def resume_fit(row) -> float | None:
    """Share of the JD's tracked terms the resume answers, 0 to 1.

    A term already on the page counts 1, a true term not yet on the page 0.5
    (it can go on the skills line), a gap 0. None when there is no JD to
    measure. A JD that names no tracked term at all gets 0: it was read, but
    nothing in it says the resume fits.
    """
    if not has_jd(row):
        return None
    mirror = _load(row["mirror_terms"])
    gaps = _load(row["gaps"])
    total = len(mirror) + len(gaps)
    if not total:
        return 0.0
    got = sum(1.0 if m.get("action") == "present" else 0.5 for m in mirror)
    return round(got / total, 4)


FIT_PRIOR_TERMS = 4      # pseudo-terms at fit 0.5 added before measuring
FIT_LOW, FIT_HIGH = 0.85, 1.15
NO_JD_FACTOR = 0.92
# (days since the employer posted it, multiplier); only where the board says.
AGE_STEPS = ((180, 0.80), (60, 0.90))


def fit_estimate(row) -> float | None:
    """resume_fit shrunk toward 0.5 by FIT_PRIOR_TERMS pseudo-terms (additive
    smoothing), so a JD that names two tracked terms cannot read as a perfect
    or a hopeless fit. None when there is no JD."""
    if not has_jd(row):
        return None
    mirror = _load(row["mirror_terms"])
    gaps = _load(row["gaps"])
    got = sum(1.0 if m.get("action") == "present" else 0.5 for m in mirror)
    total = len(mirror) + len(gaps)
    return (got + 0.5 * FIT_PRIOR_TERMS) / (total + FIT_PRIOR_TERMS)


def fit_factor(row) -> float:
    est = fit_estimate(row)
    if est is None:
        return NO_JD_FACTOR
    return FIT_LOW + (FIT_HIGH - FIT_LOW) * est


def age_factor(row, now: float | None = None) -> float:
    try:
        posted = row["posted_at"]
    except (KeyError, IndexError, TypeError):
        posted = None
    if not posted:
        return 1.0
    days = ((now or time.time()) - posted) / 86400
    for limit, factor in AGE_STEPS:
        if days > limit:
            return factor
    return 1.0


CONTACTS: frozenset = frozenset()
CONTACT_BONUS = 1.05


def has_contact(row) -> bool:
    return bool(CONTACTS) and norm_company(employer(_field(row, "company"))) in CONTACTS


def priority(row, now: float | None = None) -> float:
    """The ordering key: score x fit x focus x age."""
    from . import focus
    return ((row["score"] or 0) * fit_factor(row) * focus.boost(row)
            * age_factor(row, now) * (CONTACT_BONUS if has_contact(row) else 1.0))


# Postings whose own words say they are for students or new graduates come first, whatever their priority. A title
# that names no level, such as a plain "Software Engineer", follows all of them. False orders by priority alone, as
# before.
STATED_LEVEL_FIRST = True


def _field(row, name: str):
    try:
        return row[name]
    except (KeyError, IndexError, TypeError):
        return None


def states_level(row) -> bool:
    from .score import says_entry_level
    return says_entry_level(_field(row, "title") or "", _field(row, "description") or "")


def rank_key(row):
    fit = resume_fit(row)
    return (0 if (not STATED_LEVEL_FIRST or states_level(row)) else 1,
            -round(priority(row), 4),
            0 if fit is not None else 1,
            -(fit or 0.0),
            -(row["first_seen"] or 0))


def ranked(rows) -> list:
    return sorted(rows, key=rank_key)


def _days_old(row, now: float) -> float | None:
    when = _field(row, "posted_at") or _field(row, "first_seen")
    return (now - when) / 86400.0 if when else None


def fresh_factor(row, boosts: dict, now: float | None = None) -> float:
    """The largest boost whose window holds the posting's age (posted, else first seen); 1.0 outside them all."""
    days = _days_old(row, now or time.time())
    if days is None:
        return 1.0
    return max((b for d, b in boosts.items() if days <= d), default=1.0)


def bot_priority(row, boosts: dict | None = None, level_boost: float | None = None, now: float | None = None) -> float:
    """score x resume fit x focus boost x freshness x stated level (x the contact bonus). No age penalty."""
    from . import focus
    boosts = focus.bot_fresh_boost() if boosts is None else boosts
    level_boost = focus.bot_level_boost() if level_boost is None else level_boost
    return ((row["score"] or 0) * fit_factor(row) * focus.boost(row) * fresh_factor(row, boosts, now)
            * (level_boost if states_level(row) else 1.0) * (CONTACT_BONUS if has_contact(row) else 1.0))


def bot_ranked(rows, prefer_days: int | None = None, now: float | None = None, weight=None, project=None, key_cache=None) -> list:
    """The bot's order: bot_priority, then a read JD, the better fit, the newer row."""
    from . import focus
    boosts, level = focus.bot_fresh_boost(prefer_days), focus.bot_level_boost()
    now = now or time.time()

    def key(row):
        # A batch's ranking policy is fixed. Recalculate if the description
        # or another input changes, without retaining the full row.
        if key_cache is not None:
            signature = hash((row["score"], row["title"], row["description"], row["url"],
                              row["mirror_terms"], row["gaps"], row["posted_at"], row["first_seen"],
                              row["company"], has_contact(row), prefer_days))
            old = key_cache.get(row["id"])
            if old and old[0] == signature:
                return old[1]
        fit = resume_fit(row)
        priority = bot_priority(row, boosts, level, now) * (weight(row) if weight else 1.0)
        ordering = (-round(priority, 4), 0 if fit is not None else 1, -(fit or 0.0),
                    -(row["first_seen"] or 0))
        if key_cache is not None:
            key_cache[row["id"]] = (signature, ordering)
        return ordering
    if project is not None:
        # Compute using the full description, retain only a small handle while sorting.
        pairs = [(key(row), project(row)) for row in rows]
        pairs.sort(key=lambda pair: pair[0])
        return [handle for _, handle in pairs]
    return sorted(rows, key=key)


def pick(rows, limit: int, per_company: int = PER_COMPANY):
    """The brief's Apply today: best first, one card per requisition (a req
    posted in five cities is one application), at most `per_company` per
    employer. Returns (picked, held), where held counts, per employer name,
    the distinct reqs left out by the cap."""
    picked, seen, per = [], set(), Counter()
    held: Counter = Counter()
    for r in ranked(rows):
        name = employer(r["company"])
        key = req_key(r["company"], r["title"], r["location"])
        company = key[0]
        if key in seen:
            continue
        seen.add(key)
        if per[company] >= per_company:
            held[name] += 1
            continue
        if len(picked) < limit:
            picked.append(r)
            per[company] += 1
    return picked, held
