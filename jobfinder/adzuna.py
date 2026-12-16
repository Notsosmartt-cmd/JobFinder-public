"""Adzuna postings routed to the employer's own board."""
from __future__ import annotations

import json
import time

from .normalize import norm_company

SOURCE = "adzuna"
# Rows from these are links to other job sites, never an employer's own board.
AGGREGATOR_PLATFORMS = ("jobspy", "linkedin_alert", "mail", "tracker")

# "Columbia, Howard County" was all Adzuna's display name said; its `area` names the state (["US", "Maryland",
# "Howard County", "Columbia"]). The place is stored as an employer's board writes it, "Columbia, MD", so the same job
# from both lands on one row (the row key is company, title and place).
STATE_CODES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "washington, d.c.": "DC", "florida": "FL",
    "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS",
    "kentucky": "KY", "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI",
    "minnesota": "MN", "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC",
    "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
    "puerto rico": "PR",
}


def place(location: dict | None) -> str | None:
    """'Columbia, MD' from Adzuna's location object; the state alone when no town is named; else its display name."""
    location = location or {}
    area = [a for a in (location.get("area") or []) if a]
    shown = location.get("display_name")
    if len(area) >= 2 and area[0].upper() in ("US", "USA"):
        code = STATE_CODES.get(area[1].strip().lower())
        if code:
            town = area[-1] if len(area) >= 3 else None
            if town and not town.lower().endswith(" county"):
                return f"{town}, {code}"
            return area[1]
    return shown


def _untouched(db, row) -> bool:
    if (row["status"] or "new") != "new" or row["applied_at"] or (row["notes"] or "").strip():
        return False
    try:
        return db.execute("SELECT 1 FROM apply_queue WHERE job_id=? LIMIT 1", (row["id"],)).fetchone() is None
    except Exception:  # noqa: BLE001 - no queue table yet
        return True


def merge(store) -> int:
    """Fold each untouched Adzuna row into the employer's own row for the same job. Returns how many."""
    from .applications import _plain_title
    db = store.db
    marks = ",".join("?" * len(AGGREGATOR_PLATFORMS))
    rows = db.execute("SELECT id, company_norm, title, status, applied_at, notes FROM jobs "
                      "WHERE source=? AND gone_at IS NULL", (SOURCE,)).fetchall()
    merged = 0
    for r in rows:
        if not _untouched(db, r):
            continue
        twins = db.execute(
            f"SELECT id, title, sources FROM jobs WHERE company_norm=? AND id != ? AND gone_at IS NULL "
            f"AND source != ? AND platform NOT IN ({marks})",
            (r["company_norm"], r["id"], SOURCE, *AGGREGATOR_PLATFORMS)).fetchall()
        # The same title, word for word once requisition numbers and punctuation go.
        mine = _plain_title(r["title"])
        twin = next((t for t in twins if mine and _plain_title(t["title"]) == mine), None)
        if twin is None:
            continue
        srcs = json.loads(twin["sources"] or "[]")
        if SOURCE not in srcs:
            srcs.append(SOURCE)
        db.execute("UPDATE jobs SET sources=? WHERE id=?", (json.dumps(srcs), twin["id"]))
        db.execute("DELETE FROM jobs WHERE id=?", (r["id"],))
        merged += 1
    db.commit()
    return merged


def leads(store, now: int | None = None) -> int:
    """Name leads for board discovery: each Adzuna company with no board of its own here. Returns how many are new."""
    from . import config, discovery
    db = store.db
    discovery.ensure(db)
    _boards, names = discovery.registered()
    marks = ",".join("?" * len(AGGREGATOR_PLATFORMS))
    on_a_board = {c for (c,) in db.execute(
        f"SELECT DISTINCT company_norm FROM jobs WHERE source != ? AND platform NOT IN ({marks})",
        (SOURCE, *AGGREGATOR_PLATFORMS))}
    new = 0
    now = int(now or time.time())
    for (company,) in db.execute("SELECT DISTINCT company FROM jobs WHERE source=? AND gone_at IS NULL", (SOURCE,)):
        key = norm_company(company or "")
        if not key or key in names or key in on_a_board or config.is_banned(company):
            continue
        new += discovery.note(db, "name", key, company, SOURCE, {}, now)
    db.commit()
    return new


def route(store, now: int | None = None) -> dict:
    """Both, after each scan. Never raises: a scan does not fail over this."""
    out = {}
    try:
        out["merged"] = merge(store)
        out["leads"] = leads(store, now)
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
    return out
