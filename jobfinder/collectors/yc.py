"""Y Combinator's Work at a Startup, discovered through the YC company directory.

Two public sources, no login:

  1. The directory (ycombinator.com/companies?isHiring=true) is an Algolia
     search. Its page embeds a short-lived search-only key, so the key is read
     off the page on every run rather than stored. ~1,500 companies are
     flagged as hiring; Algolia refuses to page past 1,000 hits, so the query
     is bisected on launch date until each slice fits.
  2. workatastartup.com/companies/{slug} embeds the company's whole board as
     Inertia JSON (a `data-page` attribute): title, location, job type, salary
     and a `minExperience` such as "Any (new grads ok)". The per-job page
     carries the full description; enrich.py fetches it for rows that score.

workatastartup.com answers 406 unless the request says it accepts HTML.
"""
from __future__ import annotations

import asyncio
import html as _html
import json
import re

import httpx

from ..normalize import Job

DIRECTORY = "https://www.ycombinator.com/companies?isHiring=true"
BOARD = "https://www.workatastartup.com/companies/{slug}"
JOB = "https://www.workatastartup.com/jobs/{id}"
ALGOLIA = "https://{app}-dsn.algolia.net/1/indexes/YCCompany_production/query"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1",
    "Accept": "text/html,application/xhtml+xml",
}
TIMEOUT = httpx.Timeout(30.0, connect=10.0)
CONCURRENCY = 8
ALGOLIA_CAP = 1000          # Algolia's paginationLimitedTo default

_OPTS = re.compile(r"window\.AlgoliaOpts\s*=\s*(\{.*?\});", re.S)
_PAGE = re.compile(r'data-page="([^"]+)"')
_YEARS = re.compile(r"(\d+)\s*\+?\s*(?:-\s*\d+\s*)?years?", re.I)
MAX_YEARS = 2               # "3+ years" and up is not the target band


def _algolia_opts(client: httpx.Client) -> dict:
    r = client.get(DIRECTORY)
    r.raise_for_status()
    m = _OPTS.search(r.text)
    if not m:
        raise RuntimeError("AlgoliaOpts not found on the YC directory page")
    return json.loads(m.group(1))


def _query(client, opts, lo: int, hi: int, page: int = 0, per_page: int = 1000) -> dict:
    r = client.post(
        ALGOLIA.format(app=opts["app"].lower()),
        headers={"X-Algolia-Application-Id": opts["app"],
                 "X-Algolia-API-Key": opts["key"]},
        json={"query": "", "hitsPerPage": per_page, "page": page,
              "attributesToRetrieve": ["name", "slug", "batch", "one_liner", "team_size"],
              "filters": f"isHiring:true AND launched_at>={lo} AND launched_at<{hi}"})
    r.raise_for_status()
    return r.json()


def hiring_companies(client: httpx.Client, opts: dict, lo: int = 0,
                     hi: int = 2_000_000_000) -> list[dict]:
    """Every company flagged hiring, bisecting the launch-date range so no
    slice exceeds Algolia's 1,000-hit window."""
    d = _query(client, opts, lo, hi)
    if d.get("nbHits", 0) <= ALGOLIA_CAP or hi - lo <= 1:
        return d.get("hits", [])
    mid = (lo + hi) // 2
    return hiring_companies(client, opts, lo, mid) + hiring_companies(client, opts, mid, hi)


def entry_level_ok(min_experience: str | None) -> bool:
    """False only when the posting states a requirement above the target band.
    Unstated stays in: the scorer reads the title and JD for the rest."""
    m = _YEARS.search(min_experience or "")
    return not m or int(m.group(1)) <= MAX_YEARS


def parse_board(page_html: str, fallback: dict) -> tuple[dict, list[dict]]:
    m = _PAGE.search(page_html)
    if not m:
        return fallback, []
    props = (json.loads(_html.unescape(m.group(1))).get("props") or {})
    company = props.get("company") or {}
    return company, company.get("jobs") or []


def _stub(batch: str | None, j: dict) -> str:
    """Short on purpose (< enrich's 200-char floor) so the JD fetch picks it up."""
    bits = [f"YC {batch}" if batch else "YC", j.get("jobType"), j.get("minExperience"),
            j.get("salaryRange"), j.get("sponsorsVisa")]
    return " | ".join(b for b in bits if b)[:190]


def to_jobs(meta: dict, company: dict, rows: list[dict]) -> list[Job]:
    slug = meta["slug"]
    name = company.get("name") or meta.get("name") or slug
    batch = company.get("batch") or meta.get("batch")
    out = []
    for j in rows:
        if not j.get("id") or not j.get("title") or not entry_level_ok(j.get("minExperience")):
            continue
        loc = j.get("location") or None
        out.append(Job(
            company=name,
            title=j["title"].strip(),
            url=JOB.format(id=j["id"]),
            source=f"yc:{slug}",
            platform="yc",
            location=loc,
            description=_stub(batch, j),
            remote=bool(loc and re.search(r"remote", loc, re.I)),
            tiers=["S"],
            external_id=str(j["id"]),
        ))
    return out


async def _board(client, sem, meta):
    async with sem:
        try:
            r = await client.get(BOARD.format(slug=meta["slug"]))
            if r.status_code == 404:
                return meta, [], None          # flagged hiring, no Work at a Startup page
            r.raise_for_status()
            company, rows = parse_board(r.text, meta)
            return meta, to_jobs(meta, company, rows), None
        except Exception as exc:  # noqa: BLE001 - one board must not end the run
            return meta, [], f"{meta['slug']}: {type(exc).__name__}: {exc}"


async def _run(companies):
    sem = asyncio.Semaphore(CONCURRENCY)
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS,
                                 follow_redirects=True) as client:
        return await asyncio.gather(*[_board(client, sem, m) for m in companies])


def collect():
    """Returns (jobs, errors, counts). Each company page is that company's whole
    board, but the experience filter drops rows, so none of it drives
    closed-req detection."""
    jobs, errors, counts = [], [], {}
    try:
        with httpx.Client(timeout=TIMEOUT, headers=HEADERS, follow_redirects=True) as client:
            opts = _algolia_opts(client)
            companies = hiring_companies(client, opts)
    except Exception as exc:  # noqa: BLE001
        return [], [f"yc directory: {type(exc).__name__}: {exc}"], {}

    seen = set()
    companies = [c for c in companies if c.get("slug") and not (c["slug"] in seen or seen.add(c["slug"]))]
    for meta, found, err in asyncio.run(_run(companies)):
        if err:
            errors.append(f"yc {err}")
        elif found:
            counts[f"yc:{meta['slug']}"] = len(found)
            jobs.extend(found)
    if companies and not jobs:
        errors.append(f"yc: {len(companies)} hiring companies, 0 postings (page format changed?)")
    return jobs, errors, counts
