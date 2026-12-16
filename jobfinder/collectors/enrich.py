"""Job-description enrichment for sources whose list endpoint omits the JD."""
from __future__ import annotations

import asyncio
import html
import json
import re

import httpx

from ..normalize import parse_ts, strip_html

TIMEOUT = httpx.Timeout(25.0, connect=10.0)
CONCURRENCY = 4
DEFAULT_CAP = 200

_APPLY = re.compile(
    r"^https://(?P<tenant>[^.]+)\.(?P<wd>wd\d+)\.myworkdayjobs\.com/"
    r"(?:[a-zA-Z-]+/)?(?P<site>[^/]+)(?P<path>/job/.+)$")


def cxs_url(apply_url: str) -> str | None:
    m = _APPLY.match(apply_url or "")
    if not m:
        return None
    g = m.groupdict()
    return (f"https://{g['tenant']}.{g['wd']}.myworkdayjobs.com"
            f"/wday/cxs/{g['tenant']}/{g['site']}{g['path']}")


def workday_us(info: dict) -> int | None:
    """1 or 0 from the requisition's own country, None when it does not say."""
    country = ((info.get("jobRequisitionLocation") or {}).get("country")
               or info.get("country") or {})
    code = (country.get("alpha2Code") or "").upper()
    name = (country.get("descriptor") or "").lower()
    if not code and not name:
        return None
    if code == "US" or name.startswith("united states"):
        return 1
    return None if info.get("additionalLocations") else 0


async def _fetch(client, sem, row):
    """(job_id, description, posted_at, us). Any of the last three may be None."""
    url = cxs_url(row["url"])
    if not url:
        return row["id"], None, None, None
    from . import workday as _wd            # Workday's one pace for this address
    async with sem:
        try:
            await _wd.PACE.take()
            r = await client.get(url)
            _wd.PACE.answered(r.status_code == 429, _wd.retry_after_of(r))
            r.raise_for_status()
            info = (r.json() or {}).get("jobPostingInfo") or {}
        except Exception:  # noqa: BLE001 - one missing JD is not an outage (nor a pause after 429s)
            return row["id"], None, None, None
    desc = strip_html(info.get("jobDescription"))
    posted = parse_ts(info.get("startDate"))
    return row["id"], (desc or None), posted, workday_us(info)


async def _run(rows):
    sem = asyncio.Semaphore(CONCURRENCY)
    headers = {"Accept": "application/json",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        return await asyncio.gather(*[_fetch(client, sem, r) for r in rows])


def _note(changed: list | None, updates: list) -> None:
    """Report which rows got a JD, so the caller can rescore just those."""
    if changed is not None:
        changed.extend(jid for _d, _p, jid in updates)


def enrich_workday(store, min_score: float = 0.45, cap: int = DEFAULT_CAP,
                   changed: list | None = None) -> int:
    """Fetch JDs for high-scoring Workday rows that have none, and the country
    for those whose location could not be placed. Returns how many got a JD."""
    rows = store.query(
        "platform='workday' AND status != 'closed' AND score >= ? "
        "AND (length(COALESCE(description,'')) < 200 OR us IS NULL)",
        # Missing JDs first: a multi-place req whose country stays unknown is
        # asked again each poll, and must not crowd them out of the cap.
        (min_score,), order="length(COALESCE(description,'')) < 200 DESC, score DESC",
        limit=cap)
    if not rows:
        return 0

    fetched = asyncio.run(_run(rows))
    short = {r["id"] for r in rows if len((r["description"] or "").strip()) < 200}
    unplaced = {r["id"] for r in rows if r["us"] is None}
    updates = [(d, p, jid) for jid, d, p, _us in fetched if d and jid in short]
    placed = [(us, jid) for jid, _d, _p, us in fetched if us is not None and jid in unplaced]
    store.db.executemany(
        "UPDATE jobs SET description=?, posted_at=COALESCE(?, posted_at) WHERE id=?",
        updates)
    store.db.executemany("UPDATE jobs SET us=? WHERE id=? AND us IS NULL", placed)
    store.db.commit()
    _note(changed, updates)
    if changed is not None:
        changed.extend(jid for _us, jid in placed)
    return len(updates)


_EIGHTFOLD_URL = re.compile(r"^https://(?P<host>[^/]+)/careers/job/(?P<id>\d+)")


async def _fetch_eightfold(client, sem, row):
    m = _EIGHTFOLD_URL.match(row["url"] or "")
    if not m:
        return row["id"], None, None
    url = (f"https://{m.group('host')}/api/apply/v2/jobs/{m.group('id')}"
           f"?domain=netflix.com")
    async with sem:
        try:
            r = await client.get(url)
            r.raise_for_status()
            data = r.json() or {}
        except Exception:  # noqa: BLE001
            return row["id"], None, None
    desc = strip_html(data.get("job_description"))
    return row["id"], (desc or None), parse_ts(data.get("t_create"))


async def _run_eightfold(rows):
    sem = asyncio.Semaphore(CONCURRENCY)
    headers = {"Accept": "application/json", "User-Agent": "Mozilla/5.0 jobfinder/0.1"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        return await asyncio.gather(*[_fetch_eightfold(client, sem, r) for r in rows])


def enrich_eightfold(store, min_score: float = 0.45, cap: int = 100,
                     changed: list | None = None) -> int:
    rows = store.query(
        "platform='eightfold' AND status != 'closed' AND score >= ? "
        "AND length(COALESCE(description,'')) < 200",
        (min_score,), order="score DESC", limit=cap)
    if not rows:
        return 0
    updates = [(d, p, jid) for jid, d, p in asyncio.run(_run_eightfold(rows)) if d]
    store.db.executemany(
        "UPDATE jobs SET description=?, posted_at=COALESCE(?, posted_at) WHERE id=?",
        updates)
    store.db.commit()
    _note(changed, updates)
    return len(updates)


def enrich_all(store, min_score: float = 0.45, changed: list | None = None) -> int:
    """Every JD pass. `changed`, when given, collects the ids that got one."""
    return (enrich_workday(store, min_score, changed=changed)
            + enrich_eightfold(store, min_score, changed=changed)
            + enrich_by_url(store, changed=changed))

# --- any posting, dispatched on its apply URL -------------------------------
# The GitHub trackers hand us a company, a title and a link - no description.
# 586 of the postings scoring high enough to apply to had no JD for exactly
# this reason, so the mirror table was blank on all of them. But the link
# points at a real ATS, and every one of those has a per-posting endpoint.

_GREENHOUSE_URL = re.compile(
    r"(?:job-)?boards\.greenhouse\.io/(?P<slug>[^/?#]+)/jobs/(?P<id>\d+)", re.I)
_LEVER_URL = re.compile(
    r"jobs\.lever\.co/(?P<slug>[^/?#]+)/(?P<id>[0-9a-f-]{36})", re.I)
_ASHBY_URL = re.compile(
    r"jobs\.ashbyhq\.com/(?P<slug>[^/?#]+)/(?P<id>[0-9a-f-]{36})", re.I)
_SMARTR_URL = re.compile(
    r"jobs\.smartrecruiters\.com/(?P<slug>[^/?#]+)/(?P<id>\d+)", re.I)
_YC_URL = re.compile(r"workatastartup\.com/jobs/(?P<id>\d+)", re.I)
_YC_PAGE = re.compile(r'data-page="([^"]+)"')

# Oracle Recruiting Cloud. Some sites' list response carries no description at all, so none of their knockouts could
# be checked. The candidate site's own detail call has the full text.
_ORACLE_URL = re.compile(
    r"^https://(?P<host>[^/]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[^/]+/sites/"
    r"(?P<site>[^/]+)/job/(?P<id>\d+)", re.I)
ORACLE_DETAIL = ("https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                 '?expand=all&onlyData=true&finder=ById;Id="{id}",siteNumber={site}')

# Eightfold links from the trackers. The host list matters: a Workday site named "careers" has the same /careers/job/
# path. Tenants that answer 403 are left alone.
_EIGHTFOLD_DOMAINS = {"apply.careers.microsoft.com": "microsoft.com",
                      "explore.jobs.netflix.net": "netflix.com"}
_EIGHTFOLD_AI = re.compile(r"^(?P<tenant>[a-z0-9-]+)\.eightfold\.ai$", re.I)


def eightfold_domain(host: str) -> str | None:
    host = (host or "").lower()
    if host in _EIGHTFOLD_DOMAINS:
        return _EIGHTFOLD_DOMAINS[host]
    m = _EIGHTFOLD_AI.match(host)
    return f"{m.group('tenant')}.com" if m else None


def fetchable(url: str | None) -> bool:
    """True when _fetch_by_url has a reader for this link."""
    url = url or ""
    if any(rx.search(url) for rx in (_GREENHOUSE_URL, _LEVER_URL, _ASHBY_URL, _SMARTR_URL, _YC_URL)):
        return True
    if _ORACLE_URL.match(url):
        return True
    m = _EIGHTFOLD_URL.match(url)
    if m and eightfold_domain(m.group("host")):
        return True
    return cxs_url(url) is not None


async def _json(client, url, method="GET", body=None):
    try:
        r = (await client.post(url, json=body or {}) if method == "POST"
             else await client.get(url))
        r.raise_for_status()
        return r.json()
    except Exception:  # noqa: BLE001 - one missing JD is not an outage
        return None


async def _fetch_by_url(client, sem, row, ashby_cache):
    """Returns (job_id, description, posted_at). Any of the last two may be None."""
    url = row["url"] or ""
    async with sem:
        m = _GREENHOUSE_URL.search(url)
        if m:
            d = await _json(client, "https://boards-api.greenhouse.io/v1/boards/"
                            f"{m.group('slug')}/jobs/{m.group('id')}")
            if d:
                return (row["id"], strip_html(d.get("content")),
                        parse_ts(d.get("first_published") or d.get("updated_at")))

        m = _LEVER_URL.search(url)
        if m:
            d = await _json(client, "https://api.lever.co/v0/postings/"
                            f"{m.group('slug')}/{m.group('id')}")
            if d:
                extra = " ".join(strip_html(x.get("content", ""))
                                 for x in (d.get("lists") or []))
                text = " ".join(filter(None, [d.get("descriptionPlain"), extra]))
                return row["id"], text, parse_ts(d.get("createdAt"))

        m = _ASHBY_URL.search(url)
        if m:
            slug = m.group("slug")
            if slug not in ashby_cache:
                d = await _json(
                    client,
                    f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
                ashby_cache[slug] = {j.get("id"): j
                                     for j in ((d or {}).get("jobs") or [])}
            j = ashby_cache[slug].get(m.group("id"))
            if j:
                return (row["id"],
                        j.get("descriptionPlain") or strip_html(j.get("descriptionHtml")),
                        parse_ts(j.get("publishedAt")))

        m = _SMARTR_URL.search(url)
        if m:
            d = await _json(client, "https://api.smartrecruiters.com/v1/companies/"
                            f"{m.group('slug')}/postings/{m.group('id')}")
            if d:
                ad = d.get("jobAd") or {}
                sections = (ad.get("sections") or {})
                text = " ".join(
                    strip_html((sections.get(k) or {}).get("text"))
                    for k in ("companyDescription", "jobDescription",
                              "qualifications", "additionalInformation"))
                return row["id"], text.strip(), parse_ts(d.get("releasedDate"))

        if _YC_URL.search(url):
            # Work at a Startup answers 406 to the JSON Accept header used here.
            try:
                r = await client.get(url, headers={"Accept": "text/html"})
                r.raise_for_status()
                page = _YC_PAGE.search(r.text)
                job = (json.loads(html.unescape(page.group(1))).get("props") or {}).get("job") or {}
            except Exception:  # noqa: BLE001
                job = {}
            text = strip_html(job.get("descriptionHtml"))
            if text:
                skills = ", ".join(job.get("skills") or [])
                head = " | ".join(x for x in (row["description"], skills) if x)
                return row["id"], head + "\n\n" + text, None

        m = _ORACLE_URL.match(url)
        if m:
            d = await _json(client, ORACLE_DETAIL.format(**m.groupdict()))
            items = (d or {}).get("items") or []
            if items:
                it = items[0]
                text = " ".join(strip_html(it.get(k)) for k in
                                ("ExternalDescriptionStr", "ExternalResponsibilitiesStr",
                                 "ExternalQualificationsStr") if it.get(k))
                return row["id"], text.strip(), parse_ts(it.get("ExternalPostedStartDate"))

        m = _EIGHTFOLD_URL.match(url)
        domain = eightfold_domain(m.group("host")) if m else None
        if domain:
            d = await _json(client, f"https://{m.group('host')}/api/apply/v2/jobs/"
                                    f"{m.group('id')}?domain={domain}")
            if d:
                return (row["id"], strip_html(d.get("job_description")),
                        parse_ts(d.get("t_create")))

        # Workday links arrive from the trackers too, for tenants that are not in the registry at all.
        cxs = cxs_url(url)
        if cxs:
            d = await _json(client, cxs)
            info = (d or {}).get("jobPostingInfo") or {}
            if info:
                return (row["id"], strip_html(info.get("jobDescription")),
                        parse_ts(info.get("startDate")))
    return row["id"], None, None


async def _run_by_url(rows):
    sem = asyncio.Semaphore(CONCURRENCY)
    headers = {"Accept": "application/json",
               "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1"}
    cache: dict = {}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        return await asyncio.gather(
            *[_fetch_by_url(client, sem, r, cache) for r in rows])


def enrich_by_url(store, min_score: float = 0.20, cap: int = 400,
                  changed: list | None = None) -> int:
    """Fetch JDs for any high-scoring posting whose link is a known ATS.

    Deliberately a lower score floor than the Workday pass: a tracker row with
    no description cannot be tagged at all, so it is invisible to the mirror
    table no matter how good the job is.
    """
    rows = store.query(
        "status != 'closed' AND score >= ? AND length(COALESCE(description,'')) < 200",
        (min_score,), order="score DESC", limit=100000)
    # Only links some fetcher below can read.
    rows = [r for r in rows if fetchable(r["url"])][:cap]
    from .. import hardqual
    extra = store.query(
        "status != 'closed' AND url LIKE '%workatastartup.com/jobs/%' AND score < ? "
        "AND length(COALESCE(description,'')) < 200", (min_score,), order="score DESC", limit=100000)
    rows += [r for r in extra if "title" in r.keys() and hardqual.reads_non_technical(r["title"])][:300]
    if not rows:
        return 0
    updates = [(d, p, jid) for jid, d, p in asyncio.run(_run_by_url(rows))
               if d and len(d) > 200]
    store.db.executemany(
        "UPDATE jobs SET description=?, posted_at=COALESCE(?, posted_at) WHERE id=?",
        updates)
    store.db.commit()
    _note(changed, updates)
    return len(updates)

