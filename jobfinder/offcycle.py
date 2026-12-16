from __future__ import annotations

import json
import re

from . import score
from .normalize import norm_company, norm_title

OFFCYCLE_SEASONS = {"winter", "spring"}
TARGET_YEAR = score.TARGET_GRAD_YEAR

_SEASON_TERM = re.compile(
    r"\b(spring|summer|fall|autumn|winter)\s*(?:semester\s*|term\s*|quarter\s*|of\s*)?'?(20[2-3]\d)\b"
    r"|\b(20[2-3]\d)\s+(spring|summer|fall|autumn|winter)\b", re.I)
# A start month: "January 2027 Co-op", "Jan 2027 start".
_MONTH = (r"(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
          r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_MONTH_START = re.compile(r"\b" + _MONTH + r"\.?\s+'?(20[2-3]\d)\b", re.I)
# A run of months is one term, read from its first month: "January to June 2027", "Spring".
_MONTH_RANGE = re.compile(
    r"\b" + _MONTH + r"\.?\s*(?:-|–|—|to|through|thru|until)\s*" + _MONTH + r"\.?,?\s+'?(20[2-3]\d)\b",
    re.I)
# A term right after graduation wording is a graduation date, not the work
# term: "students graduating in Spring 2027 or later".
_GRAD_BEFORE = re.compile(r"(graduat\w*|degree|conferr\w*|class of)\W+(\w+\W+){0,3}$", re.I)
# "COOP Officer" is continuity of operations, not a co-op (as in score.EARLY_CAREER).
CO_OP = re.compile(
    r"\bco-?ops?\b(?!\s+(?:officer|planner|plan|planning|coordinator|specialist|manager))", re.I)
NOT_STATED = "co-op, term not stated"


def _work_terms(text: str) -> list[tuple[int, str, int]]:
    """(position, season or month, year) for each work term named, in order."""
    out = []
    for m in _SEASON_TERM.finditer(text):
        if _GRAD_BEFORE.search(text[max(0, m.start() - 40):m.start()]):
            continue
        season = (m.group(1) or m.group(4)).lower()
        out.append((m.start(), "fall" if season == "autumn" else season,
                    int(m.group(2) or m.group(3))))
    ranges = []
    for m in _MONTH_RANGE.finditer(text):
        ranges.append((m.start(), m.end()))
        if _GRAD_BEFORE.search(text[max(0, m.start() - 40):m.start()]):
            continue
        out.append((m.start(), m.group(1)[:3].lower(), int(m.group(3))))
    for m in _MONTH_START.finditer(text):
        # The end of a run ("... to June 2027") is not a start.
        if any(lo <= m.start() < hi for lo, hi in ranges):
            continue
        if _GRAD_BEFORE.search(text[max(0, m.start() - 40):m.start()]):
            continue
        out.append((m.start(), m.group(1)[:3].lower(), int(m.group(2))))
    return sorted(out)


def _actionable(term: tuple[int, str, int]) -> str | None:
    _pos, what, year = term
    if year != TARGET_YEAR:
        return None
    if what in OFFCYCLE_SEASONS:
        return f"{what.title()} {year}"
    if what in ("jan", "feb", "mar"):
        return f"{what.title()} {year}"
    return None


def term_of(title: str, description: str = "") -> str | None:
    """The off-cycle work term a student posting names, or None.

    The title decides when it names any term: "Winter/Spring 2027" counts, a
    Summer 2027 or Fall 2026 title does not. Otherwise the first work term in
    the description decides. A co-op that names no term at all is kept, since
    co-ops mostly run outside the summer; a plain internship that names none is
    read as the summer internship it almost always is (as score.must_return_to_school
    reads it).
    """
    title = (title or "").replace("_", " ")
    is_coop = bool(CO_OP.search(title))
    if not (is_coop or score.STUDENT_ROLE.search(title)):
        return None
    in_title = _work_terms(title)
    if in_title:
        return next((t for t in map(_actionable, in_title) if t), None)
    in_body = _work_terms((description or "")[:4000])
    if in_body:
        # A season or a January-March start decides as it always has.
        usual = [t for t in in_body if t[1] not in _LATER_MONTHS]
        return _actionable((usual or in_body)[0])
    return NOT_STATED if is_coop else None


_LATER_MONTHS = {"apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"}


def fit(row) -> tuple[float, list[str]]:
    """The posting's score with freshness held at 1.0, and its knockouts, both
    read with today's rules rather than taken from the last rescore."""
    _id, value, _tier, _variant, kos = score.score_row(row, now=row["first_seen"])
    return value, json.loads(kos)


# Cheap SQL cut before the regexes: open, not known to be outside the US, and a
# student role in the title. Applied, skipped and queued rows are already handled.
# A list cut to a foreign first place ("London, UK +4") is stored us=0 by older
# ingests, but its other places may be American (see score.TRUNCATED_GEO).
NOT_FOREIGN = "(COALESCE(us, 1) != 0 OR location GLOB '*+[0-9]*')"
PREFILTER = (
    f"status='new' AND {NOT_FOREIGN} AND ("
    "title LIKE '%intern%' OR title LIKE '%co-op%' OR title LIKE '%coop%' "
    "OR title LIKE '%co op%' OR title LIKE '%co_op%' OR title LIKE '%student%')"
)
# A posting no source has listed for two weeks has most likely closed.
STALE_AFTER = 14 * 86400
# Below this a posting is non-technical or far out of reach; a software co-op
# at a tier C company scores 0.67 and a tier F one with no family floor 0.17.
FIT_FLOOR = 0.15
FAMILY_RANK = {"systems_eng": 1, "qa_test": 1, "other_tech": 1, "hardware": 2, "other_engineering": 3}


def candidates(store, where: str = "", args: tuple = (), limit: int = 200,
               dedupe: bool = True) -> list[dict]:
    """Off-cycle postings, best fit first: dicts of row, term, fit and family.

    `where`/`args` narrow the SQL further (the web UI's search and filters).
    With `dedupe`, the same requisition posted in several cities is one entry.
    """
    latest = store.db.execute("SELECT MAX(last_seen) FROM jobs").fetchone()[0] or 0
    sql = ("SELECT * FROM jobs WHERE " + PREFILTER + " AND last_seen >= ?"
           + (f" AND ({where})" if where else ""))
    out = []
    for r in store.db.execute(sql, (latest - STALE_AFTER, *args)).fetchall():
        term = term_of(r["title"], r["description"])
        if not term:
            continue
        family = score.role_family(r["title"])
        # "Marketing Co-op" keeps an early-career title weight of 0.30 and so
        # clears the floor; the family is what says it is not technical.
        if family == "non_tech":
            continue
        value, kos = fit(r)
        if kos or value < FIT_FLOOR:
            continue
        out.append({"row": r, "term": term, "fit": value, "family": family})
    out.sort(key=lambda c: (FAMILY_RANK.get(c["family"], 0), -round(c["fit"], 2),
                            -(c["row"]["first_seen"] or 0)))
    if dedupe:
        seen, uniq = set(), []
        for c in out:
            key = (norm_company(c["row"]["company"]), norm_title(c["row"]["title"]))
            if key not in seen:
                seen.add(key)
                uniq.append(c)
        out = uniq
    return out[:limit]
