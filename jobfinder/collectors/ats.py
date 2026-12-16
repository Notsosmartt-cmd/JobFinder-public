"""ATS platform adapters.

Phase 1 covers the three GET-only platforms: Greenhouse, Ashby, Lever. All endpoints are public and unauthenticated
- this is not scraping, these are the JSON feeds the ATS vendors publish to power the companies' own careers pages."""
from __future__ import annotations

import asyncio
import logging

import httpx

from ..normalize import Job, parse_ts, strip_html

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(25.0, connect=10.0)
CONCURRENCY = 8
USER_AGENT = "jobfinder/0.1 (personal job search; contact via GitHub)"

GREENHOUSE_URL = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true"
ASHBY_URL = "https://api.ashbyhq.com/posting-api/job-board/{slug}"
LEVER_URL = "https://api.lever.co/v0/postings/{slug}?mode=json"


# ---------------------------------------------------------------------------
# per-platform parsers
# ---------------------------------------------------------------------------

def parse_greenhouse(company: dict, data: dict) -> list[Job]:
    slug = company["slug"]
    out = []
    for j in data.get("jobs", []):
        loc = (j.get("location") or {}).get("name")
        # first_published is the true post date; updated_at moves on any edit.
        posted = parse_ts(j.get("first_published")) or parse_ts(j.get("updated_at"))
        desc = strip_html(j.get("content"))
        out.append(Job(
            company=company["name"],
            title=(j.get("title") or "").strip(),
            url=j.get("absolute_url") or "",
            source=f"greenhouse:{slug}",
            platform="greenhouse",
            location=loc,
            description=desc,
            posted_at=posted,
            remote=bool(loc and "remote" in loc.lower()),
            tiers=company.get("tiers", []),
            variant=company.get("variant"),
            external_id=str(j.get("id")),
        ))
    return out


def parse_ashby(company: dict, data: dict) -> list[Job]:
    slug = company["slug"]
    out = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        locs = [j.get("location")] + [
            s.get("location") for s in (j.get("secondaryLocations") or [])
        ]
        loc = "; ".join([x for x in locs if x])
        out.append(Job(
            company=company["name"],
            title=(j.get("title") or "").strip(),
            url=j.get("jobUrl") or j.get("applyUrl") or "",
            source=f"ashby:{slug}",
            platform="ashby",
            location=loc or None,
            description=j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")),
            posted_at=parse_ts(j.get("publishedAt")),
            remote=bool(j.get("isRemote")),
            tiers=company.get("tiers", []),
            variant=company.get("variant"),
            external_id=str(j.get("id")),
        ))
    return out


def parse_lever(company: dict, data: list) -> list[Job]:
    slug = company["slug"]
    out = []
    for j in data:
        cats = j.get("categories") or {}
        loc = cats.get("location")
        desc = " ".join(filter(None, [
            j.get("descriptionPlain"),
            " ".join(strip_html(s.get("content", "")) for s in (j.get("lists") or [])),
        ]))
        out.append(Job(
            company=company["name"],
            title=(j.get("text") or "").strip(),
            url=j.get("hostedUrl") or j.get("applyUrl") or "",
            source=f"lever:{slug}",
            platform="lever",
            location=loc,
            description=desc,
            posted_at=parse_ts(j.get("createdAt")),  # unix ms - most reliable of any ATS
            remote=(j.get("workplaceType") or "").lower() == "remote",
            tiers=company.get("tiers", []),
            variant=company.get("variant"),
            external_id=str(j.get("id")),
        ))
    return out


PLATFORMS = {
    "greenhouse": (GREENHOUSE_URL, parse_greenhouse),
    "ashby": (ASHBY_URL, parse_ashby),
    "lever": (LEVER_URL, parse_lever),
}


# ---------------------------------------------------------------------------
# fetching
# ---------------------------------------------------------------------------

async def _fetch_one(client: httpx.AsyncClient, sem: asyncio.Semaphore, company: dict):
    """Return (company, jobs, error). Never raises."""
    platform = company["platform"]
    url_tpl, parser = PLATFORMS[platform]
    url = url_tpl.format(slug=company["slug"])
    async with sem:
        for attempt in (1, 2):
            try:
                r = await client.get(url)
                if r.status_code == 404:
                    return company, [], f"404 - slug '{company['slug']}' not found (ATS migration?)"
                r.raise_for_status()
                return company, parser(company, r.json()), None
            except Exception as exc:  # noqa: BLE001 - a bad board must not kill the run
                if attempt == 2:
                    return company, [], f"{type(exc).__name__}: {exc}"
                await asyncio.sleep(1.5)
    return company, [], "unreachable"


async def collect_async(companies: list[dict]):
    sem = asyncio.Semaphore(CONCURRENCY)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        return await asyncio.gather(*[_fetch_one(client, sem, c) for c in companies])


def collect(companies: list[dict]):
    """Poll every company. Returns (jobs, errors, per_source_counts)."""
    supported = [c for c in companies if c.get("platform") in PLATFORMS]
    results = asyncio.run(collect_async(supported))

    jobs, errors, counts = [], [], {}
    for company, found, err in results:
        src = f"{company['platform']}:{company['slug']}"
        if err:
            errors.append(f"{company['name']} ({src}): {err}")
            log.warning("%s failed: %s", company["name"], err)
            continue
        # A board that previously had postings and now returns zero is an alarm,
        # not a quiet day - usually an ATS migration. Surface it as an error.
        if not found:
            errors.append(f"{company['name']} ({src}): returned 0 postings")
        counts[src] = len(found)
        jobs.extend(found)
    return jobs, errors, counts
