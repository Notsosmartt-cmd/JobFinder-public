"""Hard qualifiers: what makes the bot move on to the next posting."""
from __future__ import annotations

import asyncio
import re

from . import score

HARD_YEARS = 3           # "3+ years of experience" and up is outside the target band (yc.MAX_YEARS is 2)
STUB_CHARS = 400         # a description shorter than this is a collector's stub, not a posting

_TECH = re.compile(
    r"\b(software|engineer(?:ing|s)?|developers?|programming|python|java(?:script)?|typescript|c\+\+|golang|rust|"
    r"back-?end|front-?end|full[- ]stack|apis?|databases?|machine learning|cloud|devops|infrastructure|algorithms?|"
    r"data structures|react|node\.?js|sql|kubernetes|linux|coding|codebase|repos?|git(?:hub)?|llms?|open[- ]source)\b",
    re.I)


def _stem(word: str) -> str:
    """One word however it is inflected: "engineer", "engineers" and "engineering" are one word, so are "API" and "APIs"."""
    w = word.lower()
    if w.startswith("engineer"):
        return "engineer"
    return w[:-1] if w.endswith("s") and w not in ("devops", "kubernetes") else w


def jd_is_technical(text: str) -> bool:
    """The description is about software work: three different technical words in its first 3,000 characters, counted
    once however they are inflected."""
    return len({_stem(m.group(1)) for m in _TECH.finditer((text or "")[:3000])}) >= 3


_ENGINEERING_TITLE = re.compile(r"\b(engineers?|engineering|developers?|programmers?|software|swe|sde|devops|sre)\b", re.I)


def names_engineering(title: str) -> bool:
    """The title says engineer, engineering, developer, software and the like, whatever the family reader makes of it."""
    return bool(_ENGINEERING_TITLE.search(title or ""))


def reads_non_technical(title: str) -> bool:
    """The title is non-technical by the family reader and names no engineering work either. "Engineer I" reads as
    non-technical to the family reader (no discipline) but is engineering, so it is never judged here."""
    return score.role_family(title or "") == "non_tech" and not _ENGINEERING_TITLE.search(title or "")


def names_non_technical_function(title: str) -> bool:
    """The title names a business function outright (sales, marketing, recruiting, a manager of people): the scorer's own
    lists, so a stub is enough. "Student Success Coach" and "Controls Technician" are in neither list and need a
    description to be judged."""
    t = title or ""
    return bool(score.HARD_NON_ENG.search(t) or (score.NON_ENG.search(t) and not score.names_a_discipline(t)))


def is_stub(text: str | None) -> bool:
    return len((text or "").strip()) < STUB_CHARS


def disqualifier(title: str, text: str, role: bool = True) -> str | None:
    """Why a posting is out of reach by a hard qualifier, or None. `text` is its description or its page's text."""
    t = text or ""
    years = score.years_required(t)
    if years >= HARD_YEARS and not score.says_entry_level(title or "", t[:3000]):
        return f"asks for {years}+ years of experience"
    # A role that is not technical work. The title decides; a title of common words only ("Summer Intern 2027", which
    # the family reader calls non-technical) is judged by what the description says, and only once there is one.
    if role and title and reads_non_technical(title) and (names_non_technical_function(title)
                                                  or (not is_stub(t) and not jd_is_technical(t))):
        return "not a technical role"
    return None


YEARS_KNOCKOUT = "experience_3plus_years"
NON_TECH_KNOCKOUT = "not_technical_role"


def knockout(title: str, text: str) -> str | None:
    """The scorer's name for what disqualifier() found (a posting with a knockout scores 0 and leaves the lists)."""
    why = disqualifier(title, text)
    if not why:
        return None
    return YEARS_KNOCKOUT if why.startswith("asks for") else NON_TECH_KNOCKOUT


def jd_for(store, job: dict, timeout: float = 25.0) -> str:
    """The job's full description, fetched now when only a stub is stored (Work at a Startup and the other sites
    collectors/enrich.py can read), saved, and returned. The stored stub on any failure: a question that cannot be
    answered never stops a batch."""
    have = job.get("description") or ""
    if not is_stub(have):
        return have
    try:
        from .collectors import enrich
        if not enrich.fetchable(job.get("url")):
            return have
        row = {"id": job["id"], "url": job.get("url"), "description": have}
        from . import aioutil
        got = aioutil.run(asyncio.wait_for(enrich._run_by_url([row]), timeout))   # worker threads too
        _id, desc, posted = got[0]
        if desc and len(desc) > 200:
            store.db.execute("UPDATE jobs SET description=?, posted_at=COALESCE(?, posted_at) WHERE id=?",
                             (desc, posted, job["id"]))
            store.db.commit()
            job["description"] = desc
            return desc
    except Exception:  # noqa: BLE001
        pass
    return have
