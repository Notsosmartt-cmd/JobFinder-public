"""Campus roles at quant and trading firms, ranked by fit rather than age."""
from __future__ import annotations

import re

from . import score
from .normalize import norm_company, norm_title
from .offcycle import CO_OP, FIT_FLOOR, NOT_FOREIGN, STALE_AFTER, fit

KIND_NEW_GRAD = "new grad"
KIND_INTERN = "intern / co-op"
KIND_NO_LEVEL = "level not stated"

# Quant research and trading titles screen on probability and math, which the resume does not show, and "Data
# Scientist" is the same kind of job. A title that also names engineering work stays: "Quantitative Research Engineer
# Intern", "Quantitative Strategy Developer". A developer title that names quant research outright is the research job
# under another name and goes: HRT's "Algorithm Developer (Quant Research & Trading) - 2027 Grads" is its quant
# researcher hire. They come back with research=True.
_RESEARCH_OR_TRADER = re.compile(
    r"\b(quant(?:itative)?\s+(?:research\w*|trad\w+|strateg\w+|analyst\w*)"
    r"|traders?|trading\s+(?:analyst|associate|assistant)s?"
    r"|researchers?|research\s+(?:analyst|scientist|associate)s?"
    r"|(?:data|applied|machine learning)\s+scientists?)\b", re.I)
_BUILDS_SOFTWARE = re.compile(
    r"\b(develop\w*|engineer\w*|programmer|swe|sde|software|infrastructure|devops|sre|"
    r"platform|systems?|technolog\w*)\b", re.I)
_QUANT_RESEARCH = re.compile(r"\bquant(?:itative)?\s+research\b", re.I)
_ENGINEER = re.compile(r"\bengineer\w*\b", re.I)

# Listed after the engineering roles whatever their fit. Research and strategy titles that stay ("Campus AI Research
# Engineer", "Machine Learning Research Intern", "Quantitative Strategy Developer") were at the top: the AI/ML family
# floor lifts them to 0.83 over the 0.67 of a C++ or systems role, and they hire on research and probability, not on
# the systems work the resume shows. FPGA and hardware roles come last. Unlike the co-op list, "other_tech" stays up
# front: at a trading firm that is the systems, performance and trading-system engineer.
_RESEARCH_FLAVOURED = re.compile(r"\b(research\w*|strateg\w*)\b", re.I)
_HARDWARE_FAMILIES = {"hardware"}


def rank_of(title: str, family: str) -> int:
    """0 engineering, 1 research or strategy, 2 hardware."""
    if family in _HARDWARE_FAMILIES:
        return 2
    return 1 if _RESEARCH_FLAVOURED.search((title or "").replace("_", " ")) else 0


def kind_of(title: str) -> str:
    title = (title or "").replace("_", " ")
    if score.STUDENT_ROLE.search(title) or CO_OP.search(title):
        return KIND_INTERN
    return KIND_NEW_GRAD


def is_research_or_trader(title: str) -> bool:
    title = (title or "").replace("_", " ")
    if _QUANT_RESEARCH.search(title) and not _ENGINEER.search(title):
        return True
    return bool(_RESEARCH_OR_TRADER.search(title) and not _BUILDS_SOFTWARE.search(title))


def candidates(store, where: str = "", args: tuple = (), limit: int = 200,
               dedupe: bool = True, research: bool = False,
               names: set[str] | None = None, firms_sql: tuple | None = None,
               keep=None, level_not_stated: bool = False) -> list[dict]:
    """Open early-career roles at tier E firms, best fit first: dicts of row,
    kind, fit and family.

    `where`/`args` narrow the SQL further (the web UI's search and filters).
    With `dedupe`, the same requisition posted in several cities is one entry.
    With `research`, quant researcher, trader and data scientist titles stay in.
    With `names` (normalized company names), those companies instead of tier E:
    the Finance & crypto list (finance_candidates). With `firms_sql` (a SQL
    clause and its args), that cut instead, and `keep(row, family)` then
    decides row by row (local_candidates, robotics_candidates). With
    `level_not_stated`, titles that state no level are listed too, after the
    entry-level ones, instead of only when the JD says entry level.
    """
    latest = store.db.execute("SELECT MAX(last_seen) FROM jobs").fetchone()[0] or 0
    if firms_sql is not None:
        firms, firm_args = firms_sql
    elif names is None:
        firms, firm_args = "tier LIKE '%E%'", ()
    else:
        firm_args = tuple(sorted(names)) or ("",)
        firms = f"company_norm IN ({','.join('?' * len(firm_args))})"
    base = (f"FROM jobs WHERE status='new' AND {NOT_FOREIGN} AND {firms} "
            "AND last_seen >= ?" + (f" AND ({where})" if where else ""))
    # Titles first: the full rows carry the job descriptions, and most tier E
    # rows are not early-career titles at all (reading them all took 0.5 s).
    wanted, family_of, maybe, no_level = [], {}, [], set()
    for r in store.db.execute(f"SELECT id, title, company, company_norm, location, url {base}",
                              (*firm_args, latest - STALE_AFTER, *args)):
        title = r["title"] or ""
        if not research and is_research_or_trader(title):
            continue
        family = score.role_family(title)
        if family == "non_tech":
            continue
        if keep is not None and not keep(r, family):
            continue
        if score.is_entry_level_title(title, r["company"]):
            wanted.append(r["id"])
            family_of[r["id"]] = family
        elif score.title_verdict(title)[1] == "generic_eng":
            family_of[r["id"]] = family
            if level_not_stated:
                # Listed as it is, after the entry-level roles.
                wanted.append(r["id"])
                no_level.add(r["id"])
                continue
            # No level in the title, so the JD decides.
            maybe.append(r["id"])
    for i in range(0, len(maybe), 400):
        chunk = maybe[i:i + 400]
        for r in store.db.execute(
                f"SELECT id, description FROM jobs WHERE id IN ({','.join('?' * len(chunk))})", chunk):
            if score.entry_in_description(r["description"] or ""):
                wanted.append(r["id"])
    rows = []
    for i in range(0, len(wanted), 400):
        chunk = wanted[i:i + 400]
        rows += store.db.execute(
            f"SELECT * FROM jobs WHERE id IN ({','.join('?' * len(chunk))})", chunk).fetchall()
    out = []
    for r in rows:
        title = r["title"] or ""
        family = family_of[r["id"]]
        value, kos = fit(r)
        if kos or value < FIT_FLOOR:
            continue
        kind = KIND_NO_LEVEL if r["id"] in no_level else kind_of(title)
        out.append({"row": r, "kind": kind, "fit": value, "family": family})
    out.sort(key=lambda c: (c["kind"] == KIND_NO_LEVEL, rank_of(c["row"]["title"], c["family"]),
                            -round(c["fit"], 2), c["kind"] != KIND_NEW_GRAD,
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


def finance_candidates(store, where: str = "", args: tuple = (), limit: int = 200,
                       dedupe: bool = True, research: bool = False) -> list[dict]:
    """The Finance & crypto list: open early-career software, security, data and infrastructure roles at banks,
    fintechs and crypto firms (registry `sector: finance|fintech`, or tier X), ranked by fit with no 72-hour rule,
    the same way as the trading firms above."""
    from . import config
    return candidates(store, where, args, limit=limit, dedupe=dedupe, research=research,
                      names=config.finance_names())


def local_candidates(store, where: str = "", args: tuple = (), limit: int = 200,
                     dedupe: bool = True, research: bool = False) -> list[dict]:
    """Open technical roles in the home area that are entry level or state no level (settings local_area)."""
    from . import area, settings
    if not area.enabled():
        return []
    places = [*settings.get("local_area.cities", []), *settings.get("local_area.regions", [])]
    # A cheap SQL cut before area.is_local, which also checks the state.
    sql = "(" + " OR ".join(["location LIKE ? OR url LIKE ?"] * len(places)) + ")"
    likes = tuple(x for c in places for x in (f"%{c}%", f"%{c.replace(' ', '-')}%"))
    return candidates(
        store, where, args, limit=limit, dedupe=dedupe, research=research,
        firms_sql=(sql, likes), level_not_stated=True,
        keep=lambda r, family: bool(area.is_local(r["location"], r["url"])))


_ROBOTICS_SQL_WORDS = ("robot", "autonom", "drone", "uav", "uas", "unmanned", "perception",
                       "gnc", "guidance", "navigation", "control", "flight software",
                       "mechatron", "slam", "localization", "manipulation", "embodied",
                       "humanoid", "teleop", "sensor fusion", "state estimation", "ros")


def robotics_candidates(store, where: str = "", args: tuple = (), limit: int = 200,
                        dedupe: bool = True, research: bool = False) -> list[dict]:
    """The Robotics list: early-career technical roles at robotics and autonomy companies (registry `sector:
    robotics`), and robotics or autonomy roles anywhere else (score.is_robotics_title), ranked by fit with no
    72-hour rule."""
    from . import config
    names = tuple(sorted(config.robotics_names())) or ("",)
    words = " OR ".join("title LIKE ?" for _ in _ROBOTICS_SQL_WORDS)
    firms = (f"(company_norm IN ({','.join('?' * len(names))}) OR {words})",
             (*names, *(f"%{w}%" for w in _ROBOTICS_SQL_WORDS)))
    name_set = set(names)
    return candidates(
        store, where, args, limit=limit, dedupe=dedupe, research=research, firms_sql=firms,
        keep=lambda r, family: family == "robotics" or r["company_norm"] in name_set)
