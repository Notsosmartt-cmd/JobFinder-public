"""Applicant systems used by small and mid-size contractors."""
from __future__ import annotations

import html as _html
import json
import re
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime

from ..normalize import Job, parse_ts, strip_html
from .watch import HEADERS as BROWSER_HEADERS

PAYLOCITY = "https://recruiting.paylocity.com/recruiting/jobs/All/{guid}"
PAYLOCITY_JOB = "https://recruiting.paylocity.com/Recruiting/Jobs/Details/{id}"
ADP = ("https://workforcenow.adp.com/mascsr/default/careercenter/public/events/"
       "staffing/v1/job-requisitions?cid={cid}&timeStamp=1&lang=en_US"
       "&ccId={ccid}&locale=en_US&$top=20&$skip={skip}")
ADP_JOB = ("https://workforcenow.adp.com/mascsr/default/mdf/recruitment/"
           "recruitment.html?cid={cid}&ccId={ccid}&jobId={id}&lang=en_US")
# A company with several career centers names the one it links (`ccid` in
# sources.yaml): MHI's is 1586553181208457_4168, Lyon Shipyard's 19000101_000003.
ADP_DEFAULT_CC = "19000101_000001"
CLEARCOMPANY = "https://careers-api.clearcompany.com/v1/{site}"
BAMBOO = "https://{slug}.bamboohr.com/careers/list"
BAMBOO_JOB = "https://{slug}.bamboohr.com/careers/{id}"
UKG = "https://recruiting.ultipro.com/{tenant}/JobBoard/{board}/JobBoardView/LoadSearchResults"
UKG_JOB = ("https://recruiting.ultipro.com/{tenant}/JobBoard/{board}"
           "/OpportunityDetail?opportunityId={id}")

_PAGE_DATA = re.compile(r"window\.pageData\s*=\s*(\{.*?\});\s*</script>", re.S)
# AppOne titles end in "(ST, City)": "Electrical Engineer".
_TITLE_LOC = re.compile(r"^(?P<title>.*?)\s*\((?P<st>[A-Z]{2}),\s*(?P<city>[^()]+)\)\s*$")


def _job(company: dict, **kw) -> Job:
    return Job(tiers=company.get("tiers", []), variant=company.get("variant"),
               company=company["name"], **kw)


def _place(*parts) -> str | None:
    return ", ".join(p.strip() for p in parts if p and str(p).strip()) or None


def _dig(obj, path: str):
    """'data.jobs' -> obj['data']['jobs']; missing keys give None."""
    for key in path.split(".") if path else []:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


# --- Paylocity ---------------------------------------------------------------

def parse_paylocity(company: dict, page_html: str) -> list[Job]:
    m = _PAGE_DATA.search(page_html)
    if not m:
        return []
    data = json.loads(m.group(1))
    out = []
    for j in data.get("Jobs") or []:
        if j.get("IsInternal"):
            continue
        if str(j.get("HiringDepartment") or "").lower().startswith("position filled"):
            continue
        loc = j.get("JobLocation") or {}
        where = _place(loc.get("City"), loc.get("State")) or j.get("LocationName")
        out.append(_job(
            company,
            title=(j.get("JobTitle") or "").strip(),
            url=PAYLOCITY_JOB.format(id=j.get("JobId")),
            source=f"paylocity:{company['guid']}", platform="paylocity",
            location=where, remote=bool(j.get("IsRemote")),
            description=strip_html(j.get("Description")),
            posted_at=parse_ts(j.get("PublishedDate")),
            external_id=str(j.get("JobId") or ""),
        ))
    return out


async def _paylocity(client, company):
    r = await client.get(PAYLOCITY.format(guid=company["guid"]), headers=BROWSER_HEADERS)
    r.raise_for_status()
    return parse_paylocity(company, r.text), True


# --- ADP Workforce Now ---------------------------------------------------------

def _adp_cc(company: dict) -> str:
    """The career-center id. It must be quoted in sources.yaml: unquoted,
    YAML reads 1586553181208457_4168 as one integer and drops the '_'."""
    cc = company.get("ccid") or ADP_DEFAULT_CC
    if not isinstance(cc, str):
        raise ValueError(f"{company['name']}: quote ccid in sources.yaml ({cc!r})")
    return cc


def _adp_external_id(req: dict) -> str:
    for f in ((req.get("customFieldGroup") or {}).get("stringFields") or []):
        if (f.get("nameCode") or {}).get("codeValue") == "ExternalJobID" and f.get("stringValue"):
            return str(f["stringValue"])
    return ""


def parse_adp(company: dict, data: dict) -> list[Job]:
    out = []
    for req in data.get("jobRequisitions") or []:
        jid = _adp_external_id(req)
        if not jid:
            continue
        locs = req.get("requisitionLocations") or [{}]
        addr = locs[0].get("address") or {}
        where = (_place(addr.get("cityName"),
                        (addr.get("countrySubdivisionLevel1") or {}).get("codeValue"))
                 or (locs[0].get("nameCode") or {}).get("shortName"))
        out.append(_job(
            company,
            title=(req.get("requisitionTitle") or "").strip(),
            url=ADP_JOB.format(cid=company["cid"], id=jid, ccid=_adp_cc(company)),
            source=f"adp:{company['cid']}", platform="adp",
            location=where, description="",
            posted_at=parse_ts(req.get("postDate")),
            external_id=jid,
        ))
    return out


async def _adp(client, company):
    out, skip, total = [], 0, None
    for _ in range(25):                       # 20 per page, cap at 500
        r = await client.get(ADP.format(cid=company["cid"], skip=skip, ccid=_adp_cc(company)),
                             headers={"Accept": "application/json"})
        r.raise_for_status()
        data = r.json() or {}
        if total is None:
            total = int((data.get("meta") or {}).get("totalNumber") or 0)
        page = data.get("jobRequisitions") or []
        out += parse_adp(company, data)
        skip += 20
        if not page or skip >= total:
            return out, True
    return out, False


# --- ClearCompany ------------------------------------------------------------

def parse_clearcompany(company: dict, data: dict) -> list[Job]:
    out = []
    for j in data.get("results") or []:
        locs = j.get("locations") or []
        where = (_place(locs[0].get("city"), locs[0].get("subdivision"))
                 if locs else None) or j.get("location")
        out.append(_job(
            company,
            title=(j.get("positionTitle") or "").strip(),
            url=j.get("applyLink") or "",
            source=f"clearcompany:{company['site']}", platform="clearcompany",
            location=where,
            description=strip_html(j.get("description")),
            posted_at=parse_ts(j.get("postedDate") or j.get("openDate")),
            external_id=str(j.get("id") or ""),
        ))
    return [j for j in out if j.url]


async def _clearcompany(client, company):
    r = await client.get(CLEARCOMPANY.format(site=company["site"]),
                         headers={"Accept": "application/json"})
    r.raise_for_status()
    data = r.json() or {}
    jobs = parse_clearcompany(company, data)
    return jobs, len(data.get("results") or []) >= int(data.get("totalCount") or 0)


# --- BambooHR ----------------------------------------------------------------

def parse_bamboohr(company: dict, data: dict) -> list[Job]:
    slug, out = company["slug"], []
    for j in data.get("result") or []:
        loc = j.get("location") or {}
        ats = j.get("atsLocation") or {}
        out.append(_job(
            company,
            title=(j.get("jobOpeningName") or "").strip(),
            url=BAMBOO_JOB.format(slug=slug, id=j.get("id")),
            source=f"bamboohr:{slug}", platform="bamboohr",
            location=_place(loc.get("city") or ats.get("city"),
                            loc.get("state") or ats.get("state")),
            remote=bool(j.get("isRemote")), description="", posted_at=None,
            external_id=str(j.get("id") or ""),
        ))
    return out


async def _bamboohr(client, company):
    r = await client.get(BAMBOO.format(slug=company["slug"]),
                         headers={"Accept": "application/json"})
    r.raise_for_status()
    return parse_bamboohr(company, r.json() or {}), True


# --- UKG Pro (UltiPro) -------------------------------------------------------

def _ukg_body(skip: int, top: int = 50) -> dict:
    """The body the job board page itself sends, with no filters."""
    return {"opportunitySearch": {
                "Top": top, "Skip": skip, "QueryString": "",
                "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate",
                             "Ascending": False}],
                "Filters": [{"t": "TermsSearchFilterDto", "fieldName": f, "extra": None,
                             "values": []} for f in (4, 5, 6)]},
            "matchCriteria": {"PreferredJobs": [], "Educations": [],
                              "LicenseAndCertifications": [], "Skills": [],
                              "hasNoLicenses": False, "SkippedSkills": []}}


def parse_ukg(company: dict, data: dict) -> list[Job]:
    out = []
    for o in data.get("opportunities") or []:
        locs = o.get("Locations") or []
        # A street address beats a label; ADS files remote reqs under a
        # location named "Remote Locations Considered" with no city.
        where = next((_place(a.get("City"), (a.get("State") or {}).get("Code"))
                      for a in (loc.get("Address") or {} for loc in locs)
                      if a.get("City")), None)
        where = where or next((loc.get("LocalizedName") for loc in locs
                               if loc.get("LocalizedName")), None)
        out.append(_job(
            company,
            title=(o.get("Title") or "").strip(),
            url=UKG_JOB.format(tenant=company["tenant"], board=company["board"], id=o.get("Id")),
            source=f"ukg:{company['tenant']}", platform="ukg",
            location=where, description=strip_html(o.get("BriefDescription")),
            posted_at=parse_ts(o.get("PostedDate")),
            external_id=str(o.get("Id") or ""),
        ))
    return out


async def _ukg(client, company):
    url = UKG.format(tenant=company["tenant"], board=company["board"])
    out, skip = [], 0
    for _ in range(20):                       # 50 per page, cap at 1,000
        r = await client.post(url, json=_ukg_body(skip),
                              headers={"Accept": "application/json",
                                       "Content-Type": "application/json"})
        r.raise_for_status()
        data = r.json() or {}
        page = parse_ukg(company, data)
        out += page
        skip += 50
        if not page or skip >= int(data.get("totalCount") or 0):
            return out, True
    return out, False


# --- One company's own JSON feed ---------------------------------------------

def parse_json_list(company: dict, data) -> list[Job]:
    """`items` is the dotted path to the list; `fields` maps title, id, city,
    state, location, posted and description to keys of each item; `link` is
    a URL template over the item's keys ("https://x/jobpostings/{id}")."""
    f = company.get("fields") or {}
    if isinstance(data, str):                 # Marathon's endpoint double-encodes
        data = json.loads(data)
    items = _dig(data, company.get("items", "")) if company.get("items") else data
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        title = str(it.get(f.get("title", "title")) or "").strip()
        jid = str(it.get(f.get("id", "id")) or "")
        if not (title and jid):
            continue
        where = ((it.get(f["location"]) if f.get("location") else None) or _place(
            it.get(f.get("city", "city")), it.get(f.get("state", "state")))
            or company.get("location"))
        if isinstance(where, list):
            where = "; ".join(" ".join(str(w).split()) for w in where if w) or None
        if not isinstance(where, str):
            where = None
        # `description` may name several keys, joined in order.
        desc_keys = f.get("description", "description")
        desc = " ".join(filter(None, (strip_html(it.get(k)) for k in
                                      (desc_keys if isinstance(desc_keys, list) else [desc_keys]))))
        out.append(_job(
            company, title=title,
            url=company["link"].format(**{k: v for k, v in it.items() if isinstance(v, (str, int))}),
            source=f"json:{company.get('slug') or company['name']}", platform="json_list",
            location=where,
            description=desc,
            posted_at=parse_ts(it.get(f.get("posted", "posted"))),
            external_id=jid,
        ))
    return out


async def _json_list(client, company):
    r = await client.get(company["url"], headers={"Accept": "application/json"})
    r.raise_for_status()
    return parse_json_list(company, r.json()), True


# --- One company's own RSS feed ----------------------------------------------

def parse_rss_list(company: dict, xml_text: str) -> list[Job]:
    """RSS by default. `item` and `fields` name other XML shapes: Life Cycle
    Engineering's JobDiva feed is <jobs><job><title/><portal_url/><city/>..."""
    f = {"title": "title", "link": "link", "posted": "pubDate",
         "description": "description", **(company.get("fields") or {})}
    root = ET.fromstring(xml_text)
    out = []
    for it in root.findall(f".//{company.get('item', 'item')}"):
        def text(key):
            return (it.findtext(f[key]) or "").strip() if f.get(key) else ""
        title = _html.unescape(text("title"))
        link = _html.unescape(text("link"))
        if not (title and link):
            continue
        where = _place(text("city").title(), text("state")) if f.get("city") else None
        where = where or company.get("location")
        m = _TITLE_LOC.match(title)
        if m:
            title, where = m.group("title"), f"{m.group('city').strip()}, {m.group('st')}"
        raw_date = text("posted")
        try:
            posted = int(parsedate_to_datetime(raw_date).timestamp())
        except (TypeError, ValueError):
            posted = parse_ts(raw_date) if raw_date else None
        out.append(_job(
            company, title=title, url=link,
            source=f"rss:{company.get('slug') or company['name']}", platform="rss_list",
            location=where, description=strip_html(text("description")),
            posted_at=posted, external_id=link,
        ))
    return out


async def _rss_list(client, company):
    r = await client.get(company["url"], headers=BROWSER_HEADERS)
    r.raise_for_status()
    return parse_rss_list(company, r.text), True


HANDLERS = {
    "paylocity": _paylocity,
    "adp": _adp,
    "clearcompany": _clearcompany,
    "bamboohr": _bamboohr,
    "ukg": _ukg,
    "json_list": _json_list,
    "rss_list": _rss_list,
}
