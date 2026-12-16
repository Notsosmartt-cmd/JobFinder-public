"""RSS/JSON feeds and USAJOBS.

Low volume, occasionally the only place a role appears. RSS is parsed with the
stdlib rather than pulling in feedparser - these are four well-formed feeds, not
the open web.

USAJOBS is the one source here that needs a credential: a free key from
developer.usajobs.gov. Without it the collector skips itself with a note rather
than failing, because everything else in the run is still useful.
"""
from __future__ import annotations

import html
import os
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

import httpx

from ..normalize import Job, parse_ts, strip_html

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
UA = "jobfinder/0.1"

USAJOBS_API = "https://data.usajobs.gov/api/search"
USAJOBS_KEY_ENV = "JOBFINDER_USAJOBS_KEY"
USAJOBS_EMAIL_ENV = "JOBFINDER_USAJOBS_EMAIL"
USAJOBS_CRED = "jobfinder:usajobs:api"     # Windows Credential Manager: user name = the registered email

# Hiring path "student" plus the series the evaluation doc names: 2210 (IT management, INFOSEC), 1550 (computer
# science), 0855 (electronics engineering). The series alone: the keywords cut 13 student and graduate postings to 3;
# 0854 (computer engineering) added.
USAJOBS_QUERIES = [
    {"JobCategoryCode": "2210;1550;0854"},
]

HN_SEARCH = ("https://hn.algolia.com/api/v1/search_by_date"
             "?tags=story&query=Ask%20HN%20Who%20is%20hiring&hitsPerPage=1")
HN_ITEM = "https://hn.algolia.com/api/v1/items/{id}"

# Terms that make an HN comment worth surfacing at all.
HN_RELEVANT = re.compile(
    r"\b(new ?grad|graduate|junior|entry[- ]level|intern|early career)\b", re.I)


def _rss_date(text: str | None) -> int | None:
    if not text:
        return None
    try:
        return int(parsedate_to_datetime(text).timestamp())
    except (TypeError, ValueError):
        return parse_ts(text)


def parse_rss(feed: dict, xml_text: str) -> list[Job]:
    out = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return out
    ns = {"atom": "http://www.w3.org/2005/Atom"}
    items = root.findall(".//item") or root.findall(".//atom:entry", ns)
    for it in items:
        def txt(*names):
            for n in names:
                el = it.find(n) if not n.startswith("atom:") else it.find(n, ns)
                if el is not None and (el.text or el.get("href")):
                    return (el.text or el.get("href") or "").strip()
            return ""

        title = html.unescape(txt("title", "atom:title"))
        link = txt("link", "atom:link")
        if not title or not link:
            continue
        # Job feeds title as "Role at Company" - role first, company second.
        role, sep, company = title.partition(" at ")
        if not sep or not company.strip():
            role, company = title, feed["name"]
        out.append(Job(
            company=company.strip(),
            title=role.strip(),
            url=link,
            source=f"feed:{feed['name']}",
            platform="feed",
            description=strip_html(txt("description", "atom:summary")),
            posted_at=_rss_date(txt("pubDate", "published", "atom:updated")),
            tiers=feed.get("tiers") or ["C"],
        ))
    return out


def parse_remoteok(data) -> list[Job]:
    out = []
    for j in (data or [])[1:]:              # first element is legal boilerplate
        if not j.get("position"):
            continue
        out.append(Job(
            company=j.get("company") or "unknown",
            title=j["position"],
            url=j.get("url") or j.get("apply_url") or "",
            source="feed:RemoteOK", platform="feed",
            location=j.get("location") or "Remote",
            description=strip_html(j.get("description")),
            posted_at=parse_ts(j.get("epoch") or j.get("date")),
            remote=True, tiers=["C"],
        ))
    return out


def collect_feeds(feed_defs: list[dict]) -> tuple[list[Job], list[str], dict]:
    jobs, errors, counts = [], [], {}
    headers = {"User-Agent": UA, "Accept": "*/*"}
    with httpx.Client(timeout=TIMEOUT, headers=headers, follow_redirects=True) as c:
        for feed in feed_defs:
            if feed.get("status") not in (None, "verified"):
                continue
            src = f"feed:{feed['name']}"
            try:
                r = c.get(feed["url"])
                r.raise_for_status()
                if feed.get("type") == "json":
                    found = (parse_remoteok(r.json())
                             if "remoteok" in feed["url"] else [])
                else:
                    found = parse_rss(feed, r.text)
                counts[src] = len(found)
                jobs.extend(found)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{feed['name']}: {type(exc).__name__}: {exc}")
    return jobs, errors, counts


def collect_hn() -> tuple[list[Job], list[str], dict]:
    """The monthly Who Is Hiring thread. Startups post here before anywhere."""
    jobs, errors = [], []
    headers = {"User-Agent": UA}
    try:
        with httpx.Client(timeout=TIMEOUT, headers=headers,
                          follow_redirects=True) as c:
            hits = (c.get(HN_SEARCH).json() or {}).get("hits") or []
            if not hits:
                return [], ["HN: no Who Is Hiring thread found"], {}
            thread = c.get(HN_ITEM.format(id=hits[0]["objectID"])).json() or {}
            for comment in (thread.get("children") or []):
                text = strip_html(comment.get("text") or "")
                if not text or not HN_RELEVANT.search(text):
                    continue
                head = text.split("|")[0][:70].strip() or "unknown"
                jobs.append(Job(
                    company=head,
                    title=text[:110].strip(),
                    url=f"https://news.ycombinator.com/item?id={comment.get('id')}",
                    source="feed:hn-whoishiring", platform="feed",
                    description=text[:4000],
                    posted_at=parse_ts(comment.get("created_at")),
                    tiers=["C"],
                ))
    except Exception as exc:  # noqa: BLE001
        errors.append(f"HN: {type(exc).__name__}: {exc}")
    return jobs, errors, {"feed:hn-whoishiring": len(jobs)}


def collect_usajobs() -> tuple[list[Job], list[str], dict]:
    """Needs a free key from developer.usajobs.gov.

    Set JOBFINDER_USAJOBS_KEY and JOBFINDER_USAJOBS_EMAIL. Without them this
    skips itself - the rest of the run is unaffected.
    """
    key = os.environ.get(USAJOBS_KEY_ENV)
    email = os.environ.get(USAJOBS_EMAIL_ENV)
    if not key or not email:
        try:
            import keyring
            cred = keyring.get_credential(USAJOBS_CRED, None)
            if cred and cred.password and cred.username:
                key, email = cred.password, cred.username
        except Exception:  # noqa: BLE001 - no Credential Manager: skipped as before
            pass
    if not key or not email:
        return [], [f"USAJOBS skipped: set {USAJOBS_KEY_ENV} and "
                    f"{USAJOBS_EMAIL_ENV} (free key at developer.usajobs.gov)"], {}

    headers = {"Host": "data.usajobs.gov", "User-Agent": email,
               "Authorization-Key": key}
    jobs, errors = [], []
    with httpx.Client(timeout=TIMEOUT, headers=headers) as c:
        # Students and recent graduates (the Pathways programs). Pay grades are "01" to "15" (the API's own
        # reference); "GS05" was the earlier value here.
        for q in [{**q, "HiringPath": path} for path in ("student", "graduates") for q in USAJOBS_QUERIES]:
            params = {**q, "PayGradeLow": "05", "PayGradeHigh": "09", "ResultsPerPage": "100"}
            try:
                r = c.get(USAJOBS_API, params=params)
                r.raise_for_status()
                items = ((r.json() or {}).get("SearchResult") or {}).get(
                    "SearchResultItems") or []
            except Exception as exc:  # noqa: BLE001
                errors.append(f"USAJOBS {q}: {type(exc).__name__}: {exc}")
                continue
            for item in items:
                d = item.get("MatchedObjectDescriptor") or {}
                locs = [l.get("LocationName") for l in (d.get("PositionLocation") or [])]
                jobs.append(Job(
                    company=(d.get("OrganizationName")
                             or d.get("DepartmentName") or "US Government"),
                    title=d.get("PositionTitle") or "",
                    url=d.get("PositionURI") or "",
                    source="usajobs", platform="custom",
                    location="; ".join(x for x in locs if x) or None,
                    description=strip_html(
                        ((d.get("UserArea") or {}).get("Details") or {}).get(
                            "JobSummary") or d.get("QualificationSummary")),
                    posted_at=parse_ts(d.get("PublicationStartDate")),
                    tiers=["F"], variant="SEC",
                    external_id=str(d.get("PositionID") or ""),
                ))
    # Deduplicate across the three queries before returning.
    seen, uniq = set(), []
    for j in jobs:
        if j.key not in seen:
            seen.add(j.key)
            uniq.append(j)
    return uniq, errors, {"usajobs": len(uniq)}


ADZUNA_API = "https://api.adzuna.com/v1/api/jobs/us/search/{page}"
ADZUNA_ID_ENV = "JOBFINDER_ADZUNA_ID"
ADZUNA_KEY_ENV = "JOBFINDER_ADZUNA_KEY"

# One search per resume family, matching the JobSpy sweep's terms.
ADZUNA_QUERIES = [
    ("SEC", "security engineer new grad", ["A"]),
    ("SEC", "threat intelligence analyst", ["A"]),
    ("SEC", "security analyst", ["A"]),
    ("AII", "machine learning infrastructure engineer", ["B"]),
    ("SWE", "software engineer new grad", ["C"]),
    ("SRE", "site reliability engineer", ["D"]),
]


# Adzuna's redirect links name the API account as utm_source=<app id>. The links reach applications.csv and
# daily_brief.md, which are tracked in git, so the tracking parameters are dropped as they come in.
_TRACKING = re.compile(r"(?<=[?&])utm_[a-z]+=[^&#]*&?")


def without_tracking(url: str) -> str:
    return _TRACKING.sub("", url).rstrip("?&")


def collect_adzuna() -> tuple[list[Job], list[str], dict]:
    from ..adzuna import place as adzuna_place
    """Adzuna's official API - free tier at developer.adzuna.com.

    Worth preferring over scraping Adzuna's site: it is sanctioned, returns
    structured JSON with real posting dates, and covers the mid-size employers
    that never appear on the ATS registry. Free tier is rate-limited (a few
    hundred calls a day), so this issues four searches, not a crawl.

    Set JOBFINDER_ADZUNA_ID and JOBFINDER_ADZUNA_KEY. Without them it skips
    itself, exactly like USAJOBS.
    """
    app_id = os.environ.get(ADZUNA_ID_ENV)
    app_key = os.environ.get(ADZUNA_KEY_ENV)
    if not app_id or not app_key:
        return [], [f"Adzuna skipped: set {ADZUNA_ID_ENV} and {ADZUNA_KEY_ENV} "
                    f"(free key at developer.adzuna.com)"], {}

    jobs, errors = [], []
    with httpx.Client(timeout=TIMEOUT, headers={"User-Agent": UA}) as c:
        for variant, what, tiers in ADZUNA_QUERIES:
            params = {"app_id": app_id, "app_key": app_key,
                      "results_per_page": 50, "what": what,
                      "max_days_old": 3, "content-type": "application/json"}
            try:
                r = c.get(ADZUNA_API.format(page=1), params=params)
                r.raise_for_status()
                results = (r.json() or {}).get("results") or []
            except Exception as exc:  # noqa: BLE001
                errors.append(f"Adzuna '{what}': {type(exc).__name__}: {exc}")
                continue
            for j in results:
                title = (j.get("title") or "").strip()
                url = without_tracking(j.get("redirect_url") or "")
                company = ((j.get("company") or {}).get("display_name") or "").strip()
                if not (title and url and company):
                    continue
                jobs.append(Job(
                    company=company,
                    title=strip_html(title),
                    url=url,
                    source="adzuna", platform="jobspy",   # aggregator authority
                    location=adzuna_place(j.get("location")),     # "Columbia, MD", not "..., Howard County"
                    description=strip_html(j.get("description")),
                    posted_at=parse_ts(j.get("created")),
                    tiers=tiers, variant=variant,
                    external_id=str(j.get("id") or ""),
                ))
    seen, uniq = set(), []
    for j in jobs:
        if j.key not in seen:
            seen.add(j.key)
            uniq.append(j)
    return uniq, errors, {"adzuna": len(uniq)}


def collect(feed_defs: list[dict]):
    """Returns (jobs, errors, counts). Feeds are never complete boards."""
    jobs, errors, counts = collect_feeds(feed_defs)
    for fn in (collect_hn, collect_usajobs, collect_adzuna):
        j, e, c = fn()
        jobs += j
        errors += e
        counts.update(c)
    return jobs, errors, counts
