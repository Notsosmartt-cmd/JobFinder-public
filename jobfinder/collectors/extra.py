"""The remaining ATS platforms, one company each.

Workable, Rippling, Eightfold and Oracle Recruiting all publish public JSON,
but each in its own shape, and each backs exactly one target - which is why
they were deferred past the platforms carrying 20+ companies. Trail of Bits in
particular is worth the file: the apprenticeship is arguably the single
best-fit opening on the whole target list, and its board is four postings, so
it would be easy to miss by hand.

Amazon is here too. It is not an ATS - amazon.jobs has its own search endpoint -
but it is keyword-driven like Workday's large boards, so it shares their
"filtered, not complete" handling.
"""
from __future__ import annotations

import asyncio
import html as _html
import re
from urllib.parse import urljoin

import httpx

from ..normalize import Job, norm_company, parse_ts, strip_html
from .smallats import HANDLERS as SMALL_ATS_HANDLERS
from .watch import HEADERS as BROWSER_HEADERS

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1"

# The v3 POST endpoint lists jobs but carries no descriptions; the widget
# endpoint returns the whole board WITH full JD text in a single call.
WORKABLE = "https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
RIPPLING = "https://api.rippling.com/platform/api/ats/v1/board/{slug}/jobs"
SMARTRECRUITERS = ("https://api.smartrecruiters.com/v1/companies/{slug}"
                   "/postings?limit=100&offset={offset}")
EIGHTFOLD = "https://{host}/api/apply/v2/jobs?domain={domain}&start={start}&num=50"
ORACLE = ("https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions"
          "?onlyData=true&expand=requisitionList&finder=findReqs;siteNumber={site},"
          "limit=200,offset={offset}")
AMAZON = ("https://www.amazon.jobs/en/search.json?base_query={q}"
          "&result_limit=100&sort=recent")
# Phenom People career sites (careers.mitre.org and many others) render client-side, but the same JSON the page
# fetches is one POST away.
PHENOM = "https://{host}/widgets"
PHENOM_PAGE = 50
# iCIMS "Jibe" career sites (careers.vtgdefense.com) serve their search results from a JSON endpoint with full
# descriptions.
JIBE = ("https://{host}/api/jobs?page={page}&sortBy=posted_date"
        "&descending=true&internal=false&limit=100")
# The Intelligence Community candidate portal. Its Angular app calls this
# unauthenticated search endpoint (apply.intelligencecareers.gov, main.js:
# jobListingsService.getJobListings -> GET /job-listings/search).
# Pinpoint (nccgroup.pinpointhq.com) publishes its whole board, with full
# descriptions, as postings.json - the feed its own careers widget reads.
PINPOINT = "https://{host}/postings.json"
# Eightfold's newer careers search ("PCS"), which Microsoft's apply site calls. Ten per page; the older /api/apply/v2
# path answers 403 for Microsoft. The list carries no JD: enrich.py fetches one per posting from the same site.
PCSX = "https://{host}/api/pcsx/search"
PCSX_PAGES = 15                  # per filter; Entry and Intern were 37 and 10 U.S. postings
PCSX_RETRIES = 3                 # an empty 200 now and then, gone on the next try
PCSX_PAUSE = 2.0
_ISO3 = {"USA": "United States", "GBR": "United Kingdom", "NLD": "Netherlands",
         "PHL": "Philippines", "ESP": "Spain", "CAN": "Canada", "DEU": "Germany",
         "IND": "India", "AUS": "Australia", "SGP": "Singapore", "IRL": "Ireland",
         "FRA": "France", "DNK": "Denmark", "CHE": "Switzerland", "JPN": "Japan"}
IC_SEARCH = "https://apply.intelligencecareers.gov/job-listings/search"
IC_JOB = "https://apply.intelligencecareers.gov/job-description/{num}"

# Amazon's board is enormous; query it the way the evaluation doc says to
# search it, including the classified-region angle that is underused.
AMAZON_QUERIES = [
    "software development engineer university",
    "security engineer university",
    "data center engineering operations",
    "cloud support engineer",
    "systems development engineer",
    "secret clearance software",
]


def _job(company: dict, **kw) -> Job:
    return Job(tiers=company.get("tiers", []), variant=company.get("variant"),
               company=company["name"], **kw)


def _phenom_payload(keywords: str, start: int, size: int) -> dict:
    """The body the search-results page itself sends to /widgets."""
    return {"lang": "en_us", "deviceType": "desktop", "country": "us",
            "pageName": "search-results", "ddoKey": "refineSearch",
            "sortBy": "Most recent", "subsearch": "", "from": start,
            "jobs": True, "counts": True,
            "all_fields": ["category", "country", "state", "city", "type"],
            "size": size, "clearAll": False, "jdsource": "facets",
            "isSliderEnable": False, "pageId": "page12", "siteType": "external",
            "keywords": keywords, "global": True, "selected_fields": {}}


def parse_phenom(company: dict, host: str, jobs: list[dict]) -> list[Job]:
    out = []
    for j in jobs:
        jid = str(j.get("jobSeqNo") or j.get("reqId") or j.get("jobId") or "")
        out.append(_job(
            company,
            title=(j.get("title") or "").strip(),
            url=j.get("applyUrl") or f"https://{host}/us/en/job/{jid}",
            source=f"phenom:{host}", platform="phenom",
            location=(j.get("cityStateCountry") or j.get("cityState")
                      or j.get("city") or j.get("location")),
            # Phenom's list carries a teaser, not the JD. Enough for the
            # scorer's knockout and years rules to see the opening lines.
            description=strip_html(j.get("descriptionTeaser")),
            posted_at=parse_ts(j.get("postedDate") or j.get("dateCreated")),
            external_id=jid,
        ))
    return out


async def _jibe(client, company):
    host = company["host"]
    out, seen = [], set()
    for page in range(1, 31):                  # the board is walked in full
        r = await client.get(JIBE.format(host=host, page=page))
        r.raise_for_status()
        data = r.json() or {}
        batch = data.get("jobs") or []
        if not batch:
            break
        for item in batch:
            j = item.get("data") or item
            slug = str(j.get("slug") or j.get("req_id") or "")
            if not slug or slug in seen:
                continue
            seen.add(slug)
            desc = " ".join(strip_html(j.get(k)) for k in
                            ("description", "qualifications", "responsibilities")
                            if j.get(k))
            out.append(_job(
                company,
                title=(j.get("title") or "").strip(),
                url=f"https://{host}/jobs/{slug}?lang=en-us",
                source=f"jibe:{host}", platform="jibe",
                location=j.get("full_location") or j.get("location_name"),
                description=desc,
                posted_at=parse_ts(j.get("posted_date") or j.get("create_date")),
                external_id=str(j.get("req_id") or slug),
                # The req's iCIMS page, which the new-grad lists link: the same fingerprint merges the two.
                apply_url=j.get("apply_url"),
            ))
        if len(seen) >= int(data.get("totalCount") or 0):
            break
    return out, True


def pinpoint_location(loc: dict | None) -> str | None:
    """Pinpoint names locations "USA Remote - Central Time", "PHL Manila":
    an ISO-3 country code, then the site. Spell the country out so the geo
    rule can read it."""
    if not loc:
        return None
    name = (loc.get("name") or "").strip()
    code, _, rest = name.partition(" ")
    country = _ISO3.get(code.upper())
    place = (loc.get("city") or rest or name).strip()
    if country:
        return f"{place}, {country}" if place and place != country else country
    return name or place or None


async def _pinpoint(client, company):
    host = company["host"]
    r = await client.get(PINPOINT.format(host=host))
    r.raise_for_status()
    data = r.json() or {}
    items = data.get("data") if isinstance(data, dict) else data
    out = []
    for j in items or []:
        desc = " ".join(strip_html(j.get(k)) for k in
                        ("description", "key_responsibilities",
                         "skills_knowledge_expertise") if j.get(k))
        out.append(_job(
            company,
            title=(j.get("title") or "").strip(),
            url=j.get("url") or f"https://{host}{j.get('path') or ''}",
            source=f"pinpoint:{host}", platform="pinpoint",
            location=pinpoint_location(j.get("location")),
            remote=(j.get("workplace_type") == "remote"),
            description=desc,
            posted_at=None,
            external_id=str(j.get("id") or ""),
        ))
    return out, True


async def _ic_careers(client, company):
    """NSA and the other IC agencies, from the portal they all post to."""
    r = await client.get(IC_SEARCH)
    r.raise_for_status()
    items = r.json() or []
    if isinstance(items, dict):
        items = items.get("data") or []
    agencies = {str(a).upper() for a in company.get("agencies") or []}
    out = []
    for j in items:
        agency = str(j.get("agency") or "").upper()
        if agencies and agency not in agencies:
            continue
        num = str(j.get("jobNumber") or "")
        if not num:
            continue
        grade = " ".join(str(j.get(k)) for k in ("jobPayPlan", "grade") if j.get(k))
        desc = " ".join(strip_html(j.get(k)) for k in
                        ("fullDescription", "jobQualifications", "jobQualificationsExt",
                         "jobRequirements", "jobHighlyDesiredSkills") if j.get(k))
        out.append(_job(
            company,
            title=(j.get("jobTitle") or "").strip(),
            url=IC_JOB.format(num=num),
            source=f"ic:{agency.lower() or 'all'}", platform="ic_careers",
            location=j.get("locationFull") or j.get("location"),
            description=(f"Grade {grade}. " if grade else "") + desc,
            posted_at=parse_ts(j.get("jobOpenDate") or j.get("postedDate")),
            external_id=num,
        ))
    return out, True


def _anchor_pattern(link: str) -> re.Pattern:
    # A trailing query or fragment ("#apply", "?locale=en_US") is the same
    # posting and is left out of the captured URL.
    return re.compile(r'<a\b[^>]*?href="(?P<href>' + link + r')(?:[?#][^"]*)?"[^>]*>'
                      r'(?P<text>.*?)</a>', re.S | re.I)


def parse_html_list(html_text: str, page_url: str, link: str,
                    title: str | None = None) -> dict[str, str]:
    """{absolute url: anchor text} for every posting link on one page. The first non-empty anchor text for a URL wins -
    SuccessFactors and ClearedJobs link each posting twice, once as an icon or "apply" button. `title` (optional) is
    a regex with one group that picks the title out of the anchor's inner HTML, for boards whose link also wraps the
    location."""
    title_rx = re.compile(title, re.S | re.I) if title else None
    found: dict[str, str] = {}
    for m in _anchor_pattern(link).finditer(html_text):
        href = urljoin(page_url, _html.unescape(m.group("href"))).split("#")[0]
        inner = m.group("text")
        if title_rx:
            hit = title_rx.search(inner)
            inner = hit.group(1) if hit else ""
        text = strip_html(inner)
        if href not in found or (not found[href] and text):
            found[href] = text
    return found


def parse_html_locations(html_text: str, page_url: str, link: str,
                         loc: str) -> dict[str, str]:
    """{absolute url: location}. `loc` is a regex with one group, looked for from a posting's link up to the next link:
    JazzHR, Avature and SuccessFactors tiles print the location just after the title, and SilkRoad inside the link
    itself, so without this every row from them had none."""
    rx = re.compile(loc, re.S | re.I)
    marks = list(_anchor_pattern(link).finditer(html_text))
    out: dict[str, str] = {}
    for i, m in enumerate(marks):
        href = urljoin(page_url, _html.unescape(m.group("href"))).split("#")[0]
        if href in out:
            continue
        end = marks[i + 1].start() if i + 1 < len(marks) else len(html_text)
        # The first non-blank hit: NASSCO's SuccessFactors tile nests one
        # jobLocation span inside another, so the outer one reads as blank.
        for hit in rx.finditer(html_text, m.start(), min(end, m.end() + 4000)):
            where = " ".join(_html.unescape(hit.group(1)).split())
            if where:
                out[href] = where
                break
    return out


async def _html_list(client, company):
    link = company["link"]
    urls = company.get("urls") or [company["url"]]
    pages = int(company.get("pages") or 1)
    start = int(company.get("page_start", 1))
    step = int(company.get("page_step", 1))
    seen: dict[str, str] = {}
    locs: dict[str, str] = {}
    for u in urls:
        for i in range(pages if "{page}" in u else 1):
            page_url = u.replace("{page}", str(start + i * step))
            r = await client.get(page_url, headers=BROWSER_HEADERS)
            r.raise_for_status()
            found = parse_html_list(r.text, page_url, link, company.get("title"))
            fresh = {h: t for h, t in found.items() if h not in seen}
            seen.update(fresh)
            if company.get("loc"):
                for h, where in parse_html_locations(r.text, page_url, link,
                                                     company["loc"]).items():
                    locs.setdefault(h, where)
            if not fresh:
                break
    slug = company.get("slug") or norm_company(company["name"]).replace(" ", "-")
    out = [_job(company, title=t, url=h, source=f"html:{slug}", platform="html_list",
                location=locs.get(h) or company.get("location"), description="",
                posted_at=None, external_id=h)
           for h, t in seen.items() if len(t) >= 4]
    return out, bool(company.get("complete"))


async def _phenom(client, company):
    host = company["host"]
    # An empty keyword lists the whole board; a keyword list is a filtered
    # view and, like Amazon, must not drive closed-req detection.
    keywords = company.get("keywords") or [""]
    seen, out = set(), []
    for kw in keywords:
        start = 0
        for _ in range(20):                   # 50/page, cap at 1000 per keyword
            r = await client.post(PHENOM.format(host=host),
                                  json=_phenom_payload(kw, start, PHENOM_PAGE))
            r.raise_for_status()
            rs = (r.json() or {}).get("refineSearch") or {}
            page = ((rs.get("data") or {}).get("jobs")) or []
            if not page:
                break
            for job in parse_phenom(company, host, page):
                if job.external_id in seen:
                    continue
                seen.add(job.external_id)
                out.append(job)
            start += len(page)
            if start >= int(rs.get("totalHits") or 0):
                break
    return out, keywords == [""]


# ---------------------------------------------------------------------------

async def _workable(client, company):
    slug = company["slug"]
    r = await client.get(WORKABLE.format(slug=slug))
    r.raise_for_status()
    out = []
    for j in (r.json() or {}).get("jobs", []):
        city = ", ".join(x for x in [j.get("city"), j.get("state"),
                                     j.get("country")] if x)
        out.append(_job(
            company,
            title=(j.get("title") or "").strip(),
            url=j.get("url") or j.get("shortlink")
                or f"https://apply.workable.com/{slug}/j/{j.get('shortcode')}/",
            source=f"workable:{slug}", platform="workable",
            location=city or None,
            description=strip_html(j.get("description")),
            posted_at=parse_ts(j.get("published_on") or j.get("created_at")),
            remote=bool(j.get("telecommuting")),
            external_id=str(j.get("shortcode") or ""),
        ))
    return out, True


async def _rippling(client, company):
    slug = company["slug"]
    r = await client.get(RIPPLING.format(slug=slug))
    r.raise_for_status()
    out = []
    for j in r.json() or []:
        out.append(_job(
            company,
            title=(j.get("name") or "").strip(),
            url=j.get("url") or f"https://ats.rippling.com/{slug}/jobs/{j.get('uuid')}",
            source=f"rippling:{slug}", platform="rippling",
            location=(j.get("workLocation") or {}).get("label") or j.get("locationLabel"),
            description=strip_html(j.get("descriptionHtml") or j.get("description")),
            posted_at=parse_ts(j.get("createdAt") or j.get("publishedAt")),
            external_id=str(j.get("uuid")),
        ))
    return out, True


async def _eightfold(client, company):
    host, domain = company["host"], company["domain"]
    out, start = [], 0
    for _ in range(10):                       # 50/page, cap at 500
        r = await client.get(EIGHTFOLD.format(host=host, domain=domain, start=start))
        r.raise_for_status()
        data = r.json() or {}
        positions = data.get("positions") or []
        if not positions:
            break
        for j in positions:
            locs = j.get("locations") or ([j["location"]] if j.get("location") else [])
            out.append(_job(
                company,
                title=(j.get("name") or "").strip(),
                url=j.get("canonicalPositionUrl") or j.get("positionUrl") or "",
                source=f"eightfold:{domain}", platform="eightfold",
                location="; ".join(str(x) for x in locs) or None,
                description=strip_html(j.get("job_description")),
                posted_at=parse_ts(j.get("t_create") or j.get("t_update")),
                external_id=str(j.get("id") or j.get("display_job_id") or ""),
            ))
        start += 50
        if start >= int(data.get("count") or 0):
            break
    return out, True


def parse_pcsx(company: dict, positions: list[dict]) -> list[Job]:
    host = company["host"]
    out = []
    for j in positions or []:
        jid = str(j.get("id") or "")
        title = (j.get("name") or "").strip()
        if not (jid and title):
            continue
        locs = j.get("locations") or j.get("standardizedLocations") or []
        out.append(_job(
            company, title=title,
            url=f"https://{host}/careers/job/{jid}",
            source=f"pcsx:{company['domain']}", platform="pcsx",
            location="; ".join(str(x) for x in locs) or None,
            description="",
            posted_at=parse_ts(j.get("postedTs") or j.get("creationTs")),
            external_id=str(j.get("displayJobId") or j.get("atsJobId") or jid),
        ))
    return out


async def _pcsx_page(client, company, params):
    for attempt in range(PCSX_RETRIES):
        r = await client.get(PCSX.format(host=company["host"]), params=params)
        r.raise_for_status()
        if r.text.lstrip().startswith("{"):
            return (r.json() or {}).get("data") or {}
        if attempt < PCSX_RETRIES - 1:
            await asyncio.sleep(PCSX_PAUSE)
    raise ValueError("empty answer from the search")


async def _pcsx(client, company):
    out, seen = [], set()
    for level in company.get("seniority") or [""]:
        for page in range(PCSX_PAGES):
            params = {"domain": company["domain"], "query": company.get("query", ""),
                      "location": company.get("location", "United States"), "start": page * 10}
            if level:
                params["filter_seniority"] = level
            data = await _pcsx_page(client, company, params)
            batch = data.get("positions") or []
            for job in parse_pcsx(company, batch):
                if job.url not in seen:
                    seen.add(job.url)
                    out.append(job)
            if not batch or (page + 1) * 10 >= int(data.get("count") or 0):
                break
    return out, False


ORACLE_MAX_PAGES = 50
ORACLE_PARALLEL = 6


async def _oracle_page(client, host, site, offset):
    r = await client.get(ORACLE.format(host=host, site=site, offset=offset))
    r.raise_for_status()
    items = (r.json() or {}).get("items") or []
    first = items[0] if items else {}
    return first.get("requisitionList", []) or [], first.get("TotalJobsCount")


def _oracle_jobs(company, host, site, reqs):
    out = []
    for j in reqs:
        # The list response already carries the requirements text, so no
        # per-requisition enrichment is needed here.
        desc = " ".join(strip_html(j.get(k)) for k in
                        ("ShortDescriptionStr", "ExternalQualificationsStr",
                         "ExternalResponsibilitiesStr") if j.get(k))
        out.append(_job(
            company,
            title=(j.get("Title") or "").strip(),
            url=(f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}"
                 f"/job/{j.get('Id')}"),
            source=f"oracle:{host}", platform="oracle_cloud",
            location=j.get("PrimaryLocation") or j.get("Location"),
            description=desc,
            posted_at=parse_ts(j.get("PostedDate")),
            external_id=str(j.get("Id") or ""),
        ))
    return out


async def _oracle(client, company):
    host, site = company["host"], company["site"]
    reqs, total = await _oracle_page(client, host, site, 0)
    if not reqs:
        return [], True
    try:
        total = int(total or 0)
    except (TypeError, ValueError):
        total = 0
    # A page can come back short of 200 with more after it: BNY's first page held 197 of 1,264 and the next held 200,
    # so the short page was read as the end and the board reported complete. A stated size wins.
    if len(reqs) < 200 and total <= len(reqs):
        return _oracle_jobs(company, host, site, reqs), True
    if total > 200:
        sem = asyncio.Semaphore(ORACLE_PARALLEL)
        last = min(total, ORACLE_MAX_PAGES * 200)

        async def one(offset):
            async with sem:
                return (await _oracle_page(client, host, site, offset))[0]
        pages = [reqs] + list(await asyncio.gather(*[one(o) for o in range(200, last, 200)]))
        seen, merged = set(), []
        for page in pages:
            for j in page:
                key = j.get("Id")
                if key not in seen:
                    seen.add(key)
                    merged.append(j)
        complete = (total <= ORACLE_MAX_PAGES * 200
                    and (len(pages[-1]) < 200 or len(merged) >= total))
        return _oracle_jobs(company, host, site, merged), complete

    # 200/page, up to 3,000.
    out, offset, complete = _oracle_jobs(company, host, site, reqs), 200, False
    for _ in range(14):
        reqs, _total = await _oracle_page(client, host, site, offset)
        if not reqs:
            complete = True
            break
        out += _oracle_jobs(company, host, site, reqs)
        offset += 200
        if len(reqs) < 200:
            complete = True
            break
    return out, complete


async def _amazon(client, company):
    seen, out = set(), []
    for q in AMAZON_QUERIES:
        try:
            r = await client.get(AMAZON.format(q=q.replace(" ", "+")))
            r.raise_for_status()
        except Exception:  # noqa: BLE001 - one query must not lose the rest
            continue
        for j in (r.json() or {}).get("jobs", []):
            jid = j.get("id_icims") or j.get("id")
            if not jid or jid in seen:
                continue
            seen.add(jid)
            desc = " ".join(strip_html(j.get(k)) for k in
                            ("description", "basic_qualifications",
                             "preferred_qualifications") if j.get(k))
            out.append(_job(
                company,
                title=(j.get("title") or "").strip(),
                url="https://www.amazon.jobs" + (j.get("job_path") or f"/en/jobs/{jid}"),
                source="amazon:jobs", platform="custom",
                location=j.get("normalized_location") or j.get("location"),
                description=desc,
                posted_at=parse_ts(j.get("posted_date")),
                external_id=str(jid),
            ))
    # Keyword-driven, so this is a filtered view, never a complete board.
    return out, False


async def _smartrecruiters(client, company):
    """SmartRecruiters. The list endpoint carries no JD - the per-posting one
    does, but only for postings worth the extra call, so descriptions are left
    to enrich_by_url, which already knows this URL shape."""
    slug = company["slug"]
    out, offset = [], 0
    for _ in range(6):                       # 100/page, cap at 600
        r = await client.get(SMARTRECRUITERS.format(slug=slug, offset=offset))
        r.raise_for_status()
        data = r.json() or {}
        page = data.get("content") or []
        if not page:
            break
        for j in page:
            loc = j.get("location") or {}
            city = ", ".join(x for x in [loc.get("city"), loc.get("region"),
                                         loc.get("country")] if x)
            jid = j.get("id")
            out.append(_job(
                company,
                title=(j.get("name") or "").strip(),
                url=f"https://jobs.smartrecruiters.com/{slug}/{jid}",
                source=f"smartrecruiters:{slug}", platform="smartrecruiters",
                location=city or None,
                description="",
                posted_at=parse_ts(j.get("releasedDate") or j.get("createdOn")),
                remote=bool(loc.get("remote")),
                external_id=str(jid or ""),
            ))
        offset += 100
        if offset >= int(data.get("totalFound") or 0):
            break
    return out, True


HANDLERS = {
    "workable": _workable,
    "smartrecruiters": _smartrecruiters,
    "rippling": _rippling,
    "eightfold": _eightfold,
    "pcsx": _pcsx,
    "oracle_cloud": _oracle,
    "phenom": _phenom,
    "jibe": _jibe,
    "pinpoint": _pinpoint,
    "ic_careers": _ic_careers,
    "html_list": _html_list,
    "custom": _amazon,
}
# Payroll-vendor and single-company feeds used by small contractors.
HANDLERS.update(SMALL_ATS_HANDLERS)


# One more try after a pause when a board answers 429 or 5xx.
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_PAUSE = 5.0

# Hosts that several boards share.
SHARED_HOST_LANES = {"paylocity": (1, 2.0), "adp": (1, 2.0), "clearcompany": (1, 1.0), "ukg": (1, 1.0),
                     "workable": (2, 0.5), "rippling": (2, 0.5), "smartrecruiters": (2, 0.5)}
THROTTLED_PAUSES = (5.0, 20.0, 45.0)   # a lane board's waits after a 429/503, unless the host names its own
RETRY_AFTER_MAX = 60.0


class _Lane:
    """At most `n` boards of one shared host at once, `gap` seconds between two starts."""

    def __init__(self, n: int, gap: float):
        self.sem, self.gap, self.last = asyncio.Semaphore(n), gap, None
        self.lock = asyncio.Lock()

    async def __aenter__(self):
        await self.sem.acquire()
        async with self.lock:
            loop = asyncio.get_running_loop()
            if self.last is not None:
                wait = self.last + self.gap - loop.time()
                if wait > 0:
                    await asyncio.sleep(wait)
            self.last = loop.time()

    async def __aexit__(self, *exc):
        self.sem.release()


class _NoLane:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return None


def _pause(exc: httpx.HTTPStatusError, attempt: int, laned: bool) -> float:
    """How long to wait before the next try: the host's own Retry-After (capped), else the lane's longer waits for a
    throttle, else the old five seconds."""
    after = exc.response.headers.get("Retry-After", "")
    try:
        return min(max(float(after), 1.0), RETRY_AFTER_MAX)
    except ValueError:
        pass
    if laned and exc.response.status_code in (429, 503):
        return THROTTLED_PAUSES[min(attempt, len(THROTTLED_PAUSES) - 1)]
    return RETRY_PAUSE


async def _one(client, sem, company, lanes=None):
    handler = HANDLERS.get(company.get("platform"))
    if not handler:
        return company, [], "no handler", False
    lane = (lanes or {}).get(company.get("platform"))
    tries = 1 + (len(THROTTLED_PAUSES) if lane else 1)
    for attempt in range(tries):
        try:
            async with (lane or _NoLane()):      # the host's lane first, so a board waiting for it holds no slot
                async with sem:
                    jobs, complete = await handler(client, company)
            if not jobs:
                return company, [], "returned 0 postings", False
            return company, jobs, None, complete
        except httpx.HTTPStatusError as exc:
            if attempt == tries - 1 or exc.response.status_code not in RETRY_STATUS:
                return company, [], f"{type(exc).__name__}: {exc}", False
            await asyncio.sleep(_pause(exc, attempt, lane is not None))
        except Exception as exc:  # noqa: BLE001
            return company, [], f"{type(exc).__name__}: {exc}", False
    return company, [], "unreachable", False


async def _run(companies):
    sem = asyncio.Semaphore(4)
    lanes = {p: _Lane(n, gap) for p, (n, gap) in SHARED_HOST_LANES.items()}
    # No default Content-Type: every POST here passes json=, which sets its own, and a GET that carries
    # "application/json" is answered 400 by some servers.
    headers = {"User-Agent": UA, "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        return await asyncio.gather(*[_one(client, sem, c, lanes) for c in companies])


def collect(companies: list[dict]):
    """Returns (jobs, errors, counts, complete_sources)."""
    targets = [c for c in companies
               if c.get("platform") in HANDLERS
               and (c.get("platform") != "custom" or c.get("name", "").startswith("Amazon"))]
    if not targets:
        return [], [], {}, set()

    jobs, errors, counts, complete = [], [], {}, set()
    for company, found, err, is_complete in asyncio.run(_run(targets)):
        src = found[0].source if found else f"{company['platform']}:{company['name']}"
        if err:
            errors.append(f"{company['name']} ({company['platform']}): {err}")
            continue
        counts[src] = len(found)
        if is_complete:
            complete.add(src)
        jobs.extend(found)
    return jobs, errors, counts, complete
