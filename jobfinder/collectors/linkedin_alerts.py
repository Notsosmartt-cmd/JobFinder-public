"""LinkedIn job-alert emails as a job source."""
from __future__ import annotations

import re
import sqlite3
import time

from .. import config
from ..normalize import Job, norm_company

SOURCE = "linkedin:alerts"
PLATFORM = "linkedin_alert"

# Senders whose mail carries job cards. Invitations, messages, newsletters and
# the "your application was sent" receipts do not.
ALERT_SENDERS = re.compile(
    r"^(jobalerts-noreply|jobs-listings|jobs-noreply)@linkedin\.com$", re.I)

VIEW_JOB = re.compile(r"View job:\s*(\S+)", re.I)
JOB_ID = re.compile(r"linkedin\.com/(?:comm/)?jobs/view/(\d{6,})", re.I)
RULE = re.compile(r"^\s*-{10,}\s*$", re.M)
URL = re.compile(r"https?://\S+")
# Badge lines LinkedIn prints under a card. Only ever used to decide whether a
# whole block is badges, or whether a third card line is a location.
BADGE = re.compile(
    r"\b(company alum(?:ni)?|school alum(?:ni)?|\d+\s+connections?|connection|"
    r"actively (?:hiring|recruiting)|apply with resume|easy apply|promoted|"
    r"early applicant|\d+\s+applicants?|skills? match|top applicant|"
    r"your profile|fast growing|in your network|verified|responses? managed)\b",
    re.I)

DEFAULT_MAX_AGE_DAYS = 45


def is_alert_sender(addr: str | None) -> bool:
    return bool(ALERT_SENDERS.match((addr or "").strip()))


def canonical_url(job_id: str) -> str:
    return f"https://www.linkedin.com/jobs/view/{job_id}/"


def _blocks(chunk: str) -> list[list[str]]:
    """Consecutive non-blank lines, URLs removed, blank-line separated."""
    out, cur = [], []
    for raw in chunk.splitlines():
        line = URL.sub("", raw).strip().rstrip(":").strip()
        if line:
            cur.append(line)
        elif cur:
            out.append(cur)
            cur = []
    if cur:
        out.append(cur)
    return out


def parse(text: str) -> list[dict]:
    """Every job card in one alert's plain text, in order.

    Returns dicts with title, company, location (or None), job_id and url.
    A card whose link carries no LinkedIn job id is dropped - without an id
    there is nothing stable to dedupe or link to.
    """
    if not text or "View job" not in text:
        return []
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    cards, seen, prev = [], set(), 0
    for m in VIEW_JOB.finditer(text):
        chunk = RULE.split(text[prev:m.start()])[-1]
        prev = m.end()
        idm = JOB_ID.search(m.group(1))
        if not idm or idm.group(1) in seen:
            continue
        blocks = [b for b in _blocks(chunk)
                  if not all(BADGE.search(line) for line in b)]
        card = next((b for b in reversed(blocks) if len(b) >= 2), None)
        if not card:
            continue
        title, company = card[0], card[1]
        location = card[2] if len(card) > 2 and not BADGE.search(card[2]) else None
        if len(title) > 200 or len(company) > 120:
            continue
        seen.add(idm.group(1))
        cards.append({"title": title, "company": company, "location": location,
                      "job_id": idm.group(1), "url": canonical_url(idm.group(1))})
    return cards


# --- the registry side -----------------------------------------------------

def settings(cfg: dict | None = None) -> dict:
    cfg = cfg if cfg is not None else config.load()
    return cfg.get("linkedin_alerts") or {}


def skip_list(cfg: dict | None = None) -> list[str]:
    return [norm_company(n) for n in (settings(cfg).get("skip_companies") or [])
            if norm_company(n)]


def is_skipped(company: str, skips: list[str]) -> bool:
    """A repost aggregator: exact name, or the name followed by more words
    ("Dice - JW", "Lensa Inc") - never a mere prefix ("Dicerna")."""
    cn = norm_company(company)
    return any(cn == s or cn.startswith(s + " ") for s in skips)


def registry_tiers(companies: list[dict] | None = None) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for c in companies if companies is not None else config.companies():
        if c.get("name") and c.get("tiers"):
            out.setdefault(norm_company(c["name"]), list(c["tiers"]))
    return out


def tiers_for(company: str, registry: dict[str, list[str]]) -> list[str]:
    """The registered company's tiers, else the generalist default the trackers use."""
    cn = norm_company(company)
    if cn in registry:
        return registry[cn]
    for name, tiers in registry.items():
        if len(name) >= 4 and cn.startswith(name + " "):
            return tiers
    return ["C"]


def us_location(location: str | None) -> str | None:
    if not location or "," in location:
        return location
    if location.strip().lower() in ("remote", "united states", "us", "usa"):
        return location
    return f"{location}, United States"


def to_jobs(cards: list[dict], received_at: int | None, skips: list[str],
            registry: dict[str, list[str]]) -> tuple[list[Job], int]:
    """(jobs, skipped_count). posted_at is the email's date - LinkedIn does
    not print the posting date on the card."""
    jobs, skipped = [], 0
    for c in cards:
        if is_skipped(c["company"], skips):
            skipped += 1
            continue
        jobs.append(Job(company=c["company"], title=c["title"], url=c["url"],
                        source=SOURCE, platform=PLATFORM,
                        location=us_location(c["location"]),
                        description="", posted_at=received_at,
                        tiers=tiers_for(c["company"], registry),
                        external_id=c["job_id"]))
    return jobs, skipped


def ingest(store, emails: list[tuple[int | None, str]], cfg: dict | None = None,
           now: int | None = None) -> dict:
    """Parse and store the cards of several alert emails.

    `emails` is [(received_at, plain_text)]. Each email's cards are upserted
    with first_seen set to the email's own date, so an alert read days late
    (or backfilled) is not presented as news, and the 72-hour "Apply today"
    window means what it says. Emails older than max_age_days are ignored:
    a LinkedIn posting from two months ago is almost always closed.
    """
    from ..score import score_row

    now = now or int(time.time())
    opts = settings(cfg)
    max_age = int(opts.get("max_age_days") or DEFAULT_MAX_AGE_DAYS) * 86400
    skips = skip_list(cfg)
    registry = registry_tiers()
    stats = {"emails": 0, "cards": 0, "new": 0, "refreshed": 0,
             "skipped_aggregators": 0, "too_old": 0}
    touched: set[str] = set()
    for received_at, text in sorted(emails, key=lambda e: e[0] or 0):
        if received_at and now - received_at > max_age:
            stats["too_old"] += 1
            continue
        cards = parse(text)
        if not cards:
            continue
        stats["emails"] += 1
        stats["cards"] += len(cards)
        jobs, skipped = to_jobs(cards, received_at, skips, registry)
        stats["skipped_aggregators"] += skipped
        if not jobs:
            continue
        try:
            new, updated = store.upsert(jobs, now=min(received_at or now, now))
        except sqlite3.IntegrityError:
            store.db.rollback()
            stats["unstorable"] = stats.get("unstorable", 0) + 1
            continue
        stats["new"] += new
        stats["refreshed"] += updated
        touched.update(j.external_id for j in jobs)

    if touched:
        # Score just these rows now, so the dashboard shows them without
        # waiting for the next full poll (which rescores everything anyway).
        rows = store.db.execute(
            "SELECT * FROM jobs WHERE status != 'closed' AND sources LIKE ?",
            (f"%{SOURCE}%",)).fetchall()
        store.set_scores([score_row(r) for r in rows])
    return stats
