"""Board discovery: find the startups' own job boards, check each one, and register the ones with entry-level work."""
from __future__ import annotations

import asyncio
import html as _html
import json
import re
import threading
import time
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

from . import config
from .normalize import is_us, norm_company, strip_html

ROOT = config.ROOT
DISCOVERED = config.DISCOVERED
UA = "jobfinder/0.1 (personal job search; contact via GitHub)"
TIMEOUT = httpx.Timeout(25.0, connect=10.0)

FIT_FAMILIES = ("swe", "security", "infra", "ai_ml", "data_eng")
AUTO_PLATFORMS = ("greenhouse", "lever", "ashby", "workable", "rippling", "smartrecruiters")
LIST_PLATFORMS = ("tracker", "jobspy", "linkedin_alert", "mail", "changedetection", "feed")
RECHECK_DAYS = {"no_fit": 30, "empty": 30, "dead": 90, "error": 3, "unresolved": 60}
MIN_DELAY = 10.0            # seconds between two requests to one non-ATS site, whatever its robots.txt says
CDX_GAP = 2.0               # between two Common Crawl index requests
PROBE_CONCURRENCY = 4
PROBE_GAP = 0.5             # seconds each reader waits before a board: at most 8 boards a second in all
WEEKLY_REGISTER = 150       # sources.yaml discovery.weekly_register overrides it
PROBE_PER_RUN = 600         # sources.yaml discovery.probe_per_run
GETRO_PAGES = 60            # job pages opened per Getro board per run
DAY = 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS board_candidates (
    platform   TEXT NOT NULL,
    slug       TEXT NOT NULL,
    company    TEXT,
    found_by   TEXT,            -- JSON list: lists, getro:<board>, consider:<board>, cc, hn, funding:<feed>
    first_seen INTEGER,
    checked_at INTEGER,
    verdict    TEXT DEFAULT 'new',
    jobs       INTEGER,
    us_jobs    INTEGER,
    fits       INTEGER,
    titles     TEXT,            -- JSON list of up to five fitting titles (or any titles when none fit)
    evidence   TEXT,            -- JSON: stage, head count, industry tags, name_confirmed
    note       TEXT,
    PRIMARY KEY (platform, slug)
);
"""
# Verdicts: new (not asked yet), fits, no_fit, empty, dead (404), error, known (company already registered), banned,
# registered, rejected, and for a name lead (platform 'name'): resolved, unresolved.
KEEP = ("registered", "rejected", "banned")

# ---------------------------------------------------------------------------
# hiring-system addresses
# ---------------------------------------------------------------------------

_BOARD_PATTERNS = [
    ("greenhouse", re.compile(r"//(?:job-)?boards(?:-api)?\.greenhouse\.io/(?:embed/job_app\?(?:[^#\s\"']*&)?for=|"
                              r"v1/boards/)?([A-Za-z0-9_-]+)", re.I)),
    ("lever", re.compile(r"//jobs\.lever\.co/([A-Za-z0-9_.-]+)", re.I)),
    ("ashby", re.compile(r"//jobs\.ashbyhq\.com/([^/?#\s\"'<>]+)", re.I)),
    ("workable", re.compile(r"//apply\.workable\.com/([A-Za-z0-9_-]+)", re.I)),
    ("rippling", re.compile(r"//ats\.rippling\.com/([A-Za-z0-9_-]+)", re.I)),
    ("smartrecruiters", re.compile(r"//(?:jobs|careers)\.smartrecruiters\.com/(?:oneclick-ui/company/)?([A-Za-z0-9_-]+)",
                                   re.I)),
    ("workday", re.compile(r"//([A-Za-z0-9_-]+)\.(wd\d+)\.myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_-]+)")),
]
_NOT_SLUGS = {"embed", "v1", "jobs", "api", "j", "oneclick-ui", "sr-jobs", "en-us", "login", "careers", "search"}


def board_of(url: str | None) -> tuple[str, str] | None:
    """(platform, slug) of a posting or board address on a hiring system JobFinder reads, else None. A Workday slug is
    'tenant|wdN|site'."""
    if not url:
        return None
    for platform, rx in _BOARD_PATTERNS:
        m = rx.search(url)
        if not m:
            continue
        if platform == "workday":
            return platform, f"{m.group(1).lower()}|{m.group(2).lower()}|{m.group(3)}"
        slug = unquote(m.group(1)).strip()
        if not slug or slug.lower() in _NOT_SLUGS:
            return None
        return platform, (slug if platform == "ashby" else slug.lower())
    return None


def registered(cfg: dict | None = None) -> tuple[set, set]:
    """(boards, names) already in the registry: {(platform, slug lowercased)} and the normalized names and aliases."""
    cfg = cfg if cfg is not None else config.load()
    boards, names = set(), set()
    for key in ("companies", "unresolved"):
        for c in cfg.get(key) or []:
            p = c.get("platform")
            if p == "workday" and c.get("tenant"):
                boards.add(("workday", str(c["tenant"]).lower()))
            elif p and c.get("slug"):
                boards.add((p, str(c["slug"]).lower()))
            for n in [c.get("name") or "", *(c.get("aliases") or [])]:
                if norm_company(n):
                    names.add(norm_company(n))
    return boards, names


def _is_registered(boards: set, platform: str, slug: str) -> bool:
    if platform == "workday":
        return ("workday", slug.split("|")[0]) in boards
    return (platform, slug.lower()) in boards


# ---------------------------------------------------------------------------
# the candidate table
# ---------------------------------------------------------------------------

def ensure(db) -> None:
    db.executescript(SCHEMA)


def note(db, platform: str, slug: str, company: str | None = None, found_by: str | None = None,
         evidence: dict | None = None, now: int | None = None) -> bool:
    """Record a board (or a name lead, platform 'name'). Returns True when the row is new."""
    now = int(now or time.time())
    row = db.execute("SELECT company, found_by, evidence FROM board_candidates WHERE platform=? AND slug=?",
                     (platform, slug)).fetchone()
    if row is None:
        db.execute("INSERT INTO board_candidates (platform, slug, company, found_by, first_seen, verdict, evidence) "
                   "VALUES (?, ?, ?, ?, ?, 'new', ?)",
                   (platform, slug, company, json.dumps([found_by] if found_by else []), now,
                    json.dumps(evidence or {})))
        return True
    srcs = json.loads(row[1] or "[]")
    if found_by and found_by not in srcs:
        srcs.append(found_by)
    ev = json.loads(row[2] or "{}")
    ev.update({k: v for k, v in (evidence or {}).items() if v not in (None, "", [])})
    db.execute("UPDATE board_candidates SET company=COALESCE(company, ?), found_by=?, evidence=? "
               "WHERE platform=? AND slug=?", (company, json.dumps(srcs), json.dumps(ev), platform, slug))
    return False


def _settings() -> dict:
    try:
        return config.load().get("discovery") or {}
    except Exception:  # noqa: BLE001 - a registry that cannot be read leaves the defaults
        return {}


# ---------------------------------------------------------------------------
# polite fetching for sites that are not hiring-system APIs
# ---------------------------------------------------------------------------

class Blocked(Exception):
    """The site answered with a challenge, a 403 or a 429: leave it alone (the bot-protection rule)."""


# A page that is a challenge, not content. Cloudflare's /cdn-cgi/challenge-platform/ beacon sits on many ordinary pages
# and is not one; a challenge page has its own title or Cloudflare's cf-chl form.
_CHALLENGE = re.compile(r"<title>\s*(?:just a moment|attention required|access denied|human verification)|cf-chl-|"
                        r"captcha-delivery\.com|/_Incapsula_Resource", re.I)


class Polite:
    """One client for non-ATS sites. Per host: robots.txt read once, its Crawl-delay kept (never under `min_delay`),
    disallowed paths refused, a challenge or 403/429 ends the host for this run."""

    def __init__(self, client: httpx.Client | None = None, min_delay: float = MIN_DELAY, sleep=time.sleep,
                 clock=time.monotonic):
        self.client = client or httpx.Client(timeout=TIMEOUT, headers={"User-Agent": UA}, follow_redirects=True)
        self.min_delay, self.sleep, self.clock = min_delay, sleep, clock
        self._robots: dict[str, tuple[float, list[str]]] = {}
        self._last: dict[str, float] = {}
        self.blocked: set[str] = set()
        self.requests = 0

    def _wait(self, host: str, delay: float) -> None:
        last = self._last.get(host)
        if last is not None:
            gap = delay - (self.clock() - last)
            if gap > 0:
                self.sleep(gap)
        self._last[host] = self.clock()

    def _rules(self, host: str) -> tuple[float, list[str]]:
        if host not in self._robots:
            delay, disallow = self.min_delay, []
            self._wait(host, self.min_delay)
            self.requests += 1
            try:
                r = self.client.get(f"https://{host}/robots.txt")
                if r.status_code == 200:
                    delay, disallow = parse_robots(r.text, self.min_delay)
            except httpx.HTTPError:
                pass
            self._robots[host] = (delay, disallow)
        return self._robots[host]

    def get(self, url: str) -> httpx.Response:
        u = urlparse(url)
        host = u.netloc.lower()
        if host in self.blocked:
            raise Blocked(host)
        delay, disallow = self._rules(host)
        path = u.path or "/"
        if any(path.startswith(d) for d in disallow):
            raise Blocked(f"{host}{path} is disallowed by robots.txt")
        self._wait(host, delay)
        self.requests += 1
        r = self.client.get(url)
        if r.status_code in (403, 429) or (r.status_code in (200, 503) and _CHALLENGE.search(r.text[:4000])):
            self.blocked.add(host)
            raise Blocked(f"{host} answered {r.status_code}")
        return r


def parse_robots(text: str, floor: float = MIN_DELAY) -> tuple[float, list[str]]:
    """(delay, disallowed path prefixes for every agent). Any Crawl-delay the file names is kept even when it is
    addressed to other bots (Getro's is), and the delay is never under `floor`."""
    delay, disallow, star = floor, [], False
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        key, val = (s.strip() for s in line.split(":", 1))
        key = key.lower()
        if key == "user-agent":
            star = val == "*"
        elif key == "crawl-delay":
            try:
                delay = max(delay, float(val))
            except ValueError:
                pass
        elif key == "disallow" and star and val:
            disallow.append(val.split("*", 1)[0] or "/")
    return delay, disallow


def _next_data(text: str) -> dict:
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', text, re.S)
    return json.loads(m.group(1)) if m else {}


def _locs(xml: str) -> list[str]:
    return [_html.unescape(x.strip()) for x in re.findall(r"<loc>([^<]+)</loc>", xml)]


def _sitemap_urls(polite: Polite, host: str) -> list[str]:
    """Every page address in a board's sitemap, following one level of sitemap index (Lux's: sitemap_jobs1.xml ...;
    Multicoin's lists the pages directly)."""
    r = polite.get(f"https://{host}/sitemap.xml")
    if r.status_code != 200:
        return []
    if "<sitemapindex" not in r.text[:2000]:
        return _locs(r.text)
    out = []
    for sub in _locs(r.text):
        if re.search(r"job|compan", urlparse(sub).path, re.I):
            sr = polite.get(sub)
            if sr.status_code == 200:
                out += _locs(sr.text)
    return out


def _fits_title(title: str) -> bool:
    return fits(title, "")


# ---------------------------------------------------------------------------
# the finders
# ---------------------------------------------------------------------------

def from_database(store, now: int | None = None) -> dict:
    """Boards behind the links of list, alert, mail, JobSpy, page-watch and feed rows."""
    boards, _names = registered()
    seen: dict[tuple[str, str], dict] = {}
    q = (f"SELECT company, url FROM jobs WHERE platform IN ({','.join('?' * len(LIST_PLATFORMS))}) "
         "AND url IS NOT NULL AND url != ''")
    for company, url in store.db.execute(q, LIST_PLATFORMS):
        b = board_of(url)
        if not b or _is_registered(boards, *b):
            continue
        names = seen.setdefault(b, {})
        names[company] = names.get(company, 0) + 1
    new = 0
    for (platform, slug), names in seen.items():
        company = max(names.items(), key=lambda kv: kv[1])[0] if names else None
        new += note(store.db, platform, slug, company, "lists", {"name_confirmed": True}, now)
    store.db.commit()
    return {"boards": len(seen), "new": new}


def _getro_job(polite: Polite, url: str) -> dict | None:
    r = polite.get(url)
    if r.status_code != 200:
        return None
    try:
        st = _next_data(r.text)["props"]["pageProps"]["initialState"]
    except (KeyError, TypeError, ValueError):
        return None
    return ((st.get("jobs") or {}).get("currentJob")) or None


def from_getro(store, board: dict, polite: Polite | None = None, max_pages: int = GETRO_PAGES,
               now: int | None = None) -> dict:
    """One Getro board: the sitemap, then only the job pages whose titles read as entry-level work in a fitting family,
    one per portfolio company, each giving the job's own application link."""
    polite = polite or Polite()
    host, name = board["host"], board["name"]
    pages = {}
    for u in _sitemap_urls(polite, host):
        m = re.search(r"/companies/([^/]+)/jobs/\d+-([^/?#]+)$", u)
        if m and m.group(1) not in pages and _fits_title(m.group(2).replace("-", " ")):
            pages[m.group(1)] = u
    found = new = opened = 0
    for _company, u in list(pages.items())[:max_pages]:
        opened += 1
        try:
            job = _getro_job(polite, u)
        except Blocked:
            break
        if not job:
            continue
        b = board_of(job.get("url"))
        if not b:
            continue               # LinkedIn or a careers page of the company's own: nothing to register
        org = job.get("organization") or {}
        ev = {"stage": org.get("stage"), "head_count": org.get("headCount"),
              "industries": org.get("industryTags") or [], "name_confirmed": True, "investor": name}
        found += 1
        new += note(store.db, b[0], b[1], org.get("name"), f"getro:{name}", ev, now)
    store.db.commit()
    return {"board": name, "pages_listed": len(pages), "opened": opened, "boards": found, "new": new}


def from_consider(store, board: dict, polite: Polite | None = None, now: int | None = None) -> dict:
    """One Consider board: company names from its sitemap only (its job API is not called)."""
    polite = polite or Polite()
    names = set()
    for u in _sitemap_urls(polite, board["host"]):
        # /company/<name> and /jobs/<name> are both one company's page (a16z lists 21 of the first, 707 of the second)
        m = re.search(r"/(?:compan(?:y|ies)|jobs)/([a-z0-9][a-z0-9-]*)/?$", u)
        if m:
            names.add(m.group(1))
    companies = [re.sub(r"-\d+$", "", slug).replace("-", " ").title() for slug in sorted(names)]
    if not companies and board.get("portfolio"):
        # Most Consider boards have no sitemap; the firm's own portfolio page names its companies.
        try:
            r = polite.get(board["portfolio"])
            companies = portfolio_names(r.text) if r.status_code == 200 else []
        except Exception:  # noqa: BLE001 - a refused or failed page: nothing found, as before
            companies = []
    new = 0
    for company in companies:
        new += note(store.db, "name", norm_company(company), company, f"consider:{board['name']}",
                    {"investor": board["name"]}, now)
    store.db.commit()
    return {"board": board["name"], "companies": len(companies), "new": new}


_NOT_A_COMPANY = re.compile(r"^(Next\.|viewport$|description$|twitter:|og:|theme|robots|msapplication)", re.I)


def portfolio_names(html: str) -> list[str]:
    """Company names from a venture firm's portfolio page: the "name" fields of the data a Next.js page carries
    (usv.com/portfolio: 268 names, AMEE to Zocdoc), else none. Meta tags and the firm's own name are left out by the
    caller's lookups (a name no board confirms is never registered)."""
    names = re.findall(r'\\"name\\":\\"([^\\"]{2,40})\\"', html) or re.findall(r'"name":"([^"]{2,40})"', html)
    return [n for n in dict.fromkeys(names) if not _NOT_A_COMPANY.search(n) and ":" not in n]


CC_HOSTS = ("jobs.ashbyhq.com", "job-boards.greenhouse.io", "boards.greenhouse.io", "jobs.lever.co",
            "apply.workable.com", "ats.rippling.com")
CC_INFO = "https://index.commoncrawl.org/collinfo.json"


def _cdx(client: httpx.Client, url: str, params: dict, sleep=time.sleep, tries: int = 3) -> httpx.Response | None:
    for attempt in range(tries):
        sleep(CDX_GAP if attempt == 0 else 15.0 * attempt)
        try:
            r = client.get(url, params=params, timeout=120)
        except httpx.HTTPError:
            continue
        if r.status_code == 200:
            return r
        if r.status_code not in (500, 502, 503, 504):
            return None
    return None


def from_common_crawl(store, hosts=CC_HOSTS, client: httpx.Client | None = None, crawls: int = 3, sleep=time.sleep,
                      now: int | None = None) -> dict:
    """Slugs on the hiring sites from Common Crawl's URL index: the newest crawl that answers, page by page."""
    client = client or httpx.Client(timeout=TIMEOUT, headers={"User-Agent": UA}, follow_redirects=True)
    boards, _ = registered()
    try:
        info = client.get(CC_INFO).json()[:crawls]
    except Exception as exc:  # noqa: BLE001
        return {"error": f"collinfo: {type(exc).__name__}"}
    out = {"hosts": {}, "new": 0}
    for host in hosts:
        slugs: set[tuple[str, str]] = set()
        used = None
        for crawl in info:
            api = crawl["cdx-api"]
            r = _cdx(client, api, {"url": f"{host}/*", "showNumPages": "true", "output": "json"}, sleep)
            try:
                pages = int(json.loads(r.text)["pages"]) if r is not None else 0
            except (ValueError, KeyError, TypeError):
                pages = 0
            if not pages:
                continue
            got_any = False
            for page in range(pages):
                pr = _cdx(client, api, {"url": f"{host}/*", "output": "json", "fl": "url", "page": str(page)}, sleep)
                if pr is None:
                    continue
                got_any = True
                for line in pr.text.splitlines():
                    try:
                        b = board_of(json.loads(line).get("url"))
                    except ValueError:
                        continue
                    if b and b[0] in AUTO_PLATFORMS:
                        slugs.add(b)
            if got_any:
                used = crawl["id"]
                break
        new = sum(note(store.db, p, s, None, "cc", {}, now) for p, s in slugs if not _is_registered(boards, p, s))
        store.db.commit()
        out["hosts"][host] = {"crawl": used, "slugs": len(slugs), "new": new}
        out["new"] += new
    return out


HN_SEARCH = "https://hn.algolia.com/api/v1/search_by_date"
HN_ITEM = "https://hn.algolia.com/api/v1/items/{id}"
_HN_ENTRY = re.compile(r"\b(new[- ]grads?|interns?(?:hip)?s?|entry[- ]level|junior|early[- ]career|recent grads?)\b", re.I)
_HN_US = re.compile(r"\b(US|USA|U\.S\.|United States|NYC|New York|SF|San Francisco|Bay Area|Boston|Seattle|Austin|"
                    r"Chicago|Los Angeles|Denver|Atlanta|Washington,? DC|Remote \(US)", re.I)
_HREFS = re.compile(r"https?://[^\s\"'<>)]+")


def from_hn(store, client: httpx.Client | None = None, now: int | None = None) -> dict:
    """The newest "Who is hiring?" thread: board links in its posts, and the company names of posts that ask for
    interns or new graduates in a U.S. place but link no board."""
    client = client or httpx.Client(timeout=TIMEOUT, headers={"User-Agent": UA}, follow_redirects=True)
    hits = client.get(HN_SEARCH, params={"tags": "story,author_whoishiring", "hitsPerPage": 6}).json().get("hits") or []
    story = next((h for h in hits if "who is hiring" in (h.get("title") or "").lower()), None)
    if not story:
        return {"error": "no Who is hiring thread"}
    item = client.get(HN_ITEM.format(id=story["objectID"])).json()
    boards_found = leads = new = 0
    for child in item.get("children") or []:
        raw = _html.unescape(child.get("text") or "")
        if not raw:
            continue
        text = strip_html(raw)
        head = text.split("|")[0].strip()[:60]
        company = re.sub(r"\s*\(.*?\)\s*$", "", head).strip() or None
        links = {b for b in (board_of(u) for u in _HREFS.findall(raw)) if b}
        for p, s in links:
            boards_found += 1
            new += note(store.db, p, s, company, "hn", {"name_confirmed": False}, now)
        if not links and company and _HN_ENTRY.search(text) and _HN_US.search(text):
            leads += 1
            new += note(store.db, "name", norm_company(company), company, "hn", {}, now)
    store.db.commit()
    return {"thread": story.get("title"), "boards": boards_found, "name_leads": leads, "new": new}


# TechCrunch's robots.txt disallows its feed paths, so only Crunchbase News is read; its feed is mostly roundups, so
# this finder adds a name now and then, not many.
FUNDING_FEEDS = (("crunchbase", "https://news.crunchbase.com/feed/"),)
_RAISE = re.compile(r"^(?:Exclusive:\s*)?(?P<name>[A-Z0-9][\w.&'’+-]*(?:\s+[A-Z0-9][\w.&'’+-]*){0,3}),?\s+"
                    r"(?:[\w,-]+\s+){0,6}?(?i:raises|lands|secures|nabs|closes|bags|snags|gets|scores)\s+\$\d")


def funding_names(feed_xml: str) -> list[str]:
    """Company names from funding headlines: "Acme raises $12M to ...", "Acme, a payments startup, lands $40M"."""
    out = []
    for title in re.findall(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", feed_xml, re.S):
        m = _RAISE.search(_html.unescape(title).strip())
        if m:
            out.append(m.group("name").strip())
    return out


def from_funding(store, polite: Polite | None = None, now: int | None = None) -> dict:
    polite = polite or Polite()
    out = {"names": 0, "new": 0}
    for feed, url in FUNDING_FEEDS:
        try:
            r = polite.get(url)
        except (Blocked, httpx.HTTPError) as exc:
            out[feed] = f"skipped: {exc}"
            continue
        if r.status_code != 200:
            out[feed] = f"HTTP {r.status_code}"
            continue
        for name in funding_names(r.text):
            out["names"] += 1
            out["new"] += note(store.db, "name", norm_company(name), name, f"funding:{feed}", {}, now)
    store.db.commit()
    return out


# ---------------------------------------------------------------------------
# reading a board once
# ---------------------------------------------------------------------------

FIT_WEIGHT = 0.75      # score.title_verdict's weight for an early-career technical title (senior, mid, non-technical,
                       # past-term and degree-only titles weigh 0.35 or less)


def fits(title: str, description: str = "") -> bool:
    """A U.S. posting fits when its own words say entry level, its family is one the bot takes, and the scorer's title
    verdict would rank it as early-career technical work (a past term such as "Summer 2026" or "(Mid-Staff)" does not)."""
    from .score import role_family, says_entry_level, title_verdict
    return (says_entry_level(title, description) and role_family(title) in FIT_FAMILIES
            and title_verdict(title, description)[0] >= FIT_WEIGHT)


def evaluate(jobs) -> dict:
    """Counts over a board's postings: all, U.S., and U.S. entry-level postings in a fitting family."""
    us = fit = 0
    titles, others = [], []
    for j in jobs:
        if is_us(j.location, j.remote) is not True:
            continue
        us += 1
        if fits(j.title, j.description or ""):
            fit += 1
            if len(titles) < 5:
                titles.append(j.title)
        elif len(others) < 3:
            others.append(j.title)
    return {"jobs": len(jobs), "us_jobs": us, "fits": fit, "titles": titles or others}


async def _read_board(client: httpx.AsyncClient, platform: str, slug: str) -> tuple[str, list]:
    """('ok'|'dead'|'error: ...', postings) through the collector's own adapter."""
    from .collectors import ats, extra
    company = {"name": slug, "slug": slug, "platform": platform, "tiers": []}
    try:
        if platform in ats.PLATFORMS:
            tpl, parser = ats.PLATFORMS[platform]
            r = await client.get(tpl.format(slug=slug))
            if r.status_code == 404:
                return "dead", []
            r.raise_for_status()
            return "ok", parser(company, r.json())
        jobs, _complete = await extra.HANDLERS[platform](client, company)
        return "ok", jobs
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        return ("dead" if code in (404, 410) else f"error: HTTP {code}"), []
    except Exception as exc:  # noqa: BLE001 - one board must not stop the others
        return f"error: {type(exc).__name__}", []


_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.S | re.I)
_TITLE_NOISE = re.compile(r"\s*(?:[-|–—:]\s*)?\b(?:jobs?|careers?|job board|open positions|current openings|"
                          r"powered by \w+|ashby|lever|greenhouse|workable|rippling)\b\s*(?:at\s+)?", re.I)


async def board_name(client: httpx.AsyncClient, platform: str, slug: str) -> str | None:
    """The company name a board gives itself: Greenhouse's board API, else the board page's title."""
    try:
        if platform == "greenhouse":
            r = await client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}")
            return (r.json() or {}).get("name") if r.status_code == 200 else None
        page = {"lever": f"https://jobs.lever.co/{slug}", "ashby": f"https://jobs.ashbyhq.com/{slug}",
                "workable": f"https://apply.workable.com/{slug}/", "rippling": f"https://ats.rippling.com/{slug}/jobs",
                "smartrecruiters": f"https://careers.smartrecruiters.com/{slug}"}.get(platform)
        if not page:
            return None
        r = await client.get(page, headers={"Accept": "text/html"})
        m = _TITLE.search(r.text[:20000]) if r.status_code == 200 else None
        name = _TITLE_NOISE.sub(" ", _html.unescape(m.group(1))).strip(" -|:") if m else ""
        return name or None
    except Exception:  # noqa: BLE001
        return None


_LEGAL = {"inc", "llc", "ltd", "corp", "corporation", "co", "company", "gmbh", "plc", "pbc", "limited", "the"}


def _plain_name(name: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", " ", (name or "").lower().replace("&", " and ")).split()
    while words and words[-1] in _LEGAL:
        words.pop()
    while words and words[0] == "the":
        words.pop(0)
    return " ".join(words)


def same_company(a: str | None, b: str | None) -> bool:
    """Two names for one company: equal once case, punctuation and a legal ending go, or the shorter, of two words or
    more, held whole in the longer."""
    x, y = _plain_name(a or ""), _plain_name(b or "")
    if not x or not y:
        return False
    if x == y:
        return True
    short, long_ = sorted((x, y), key=len)
    return len(short.split()) >= 2 and re.search(rf"(?<![a-z0-9]){re.escape(short)}(?![a-z0-9])", long_) is not None


def _due(row, now: int) -> bool:
    v = row["verdict"]
    if v == "new":
        return True
    days = RECHECK_DAYS.get(v)
    return bool(days) and (now - (row["checked_at"] or 0)) >= days * DAY


async def _probe_all(rows, concurrency: int):
    """A system that answers 429 is not asked again in this read: its other boards come back "held" and stay as they
    were for the next read."""
    sem = asyncio.Semaphore(concurrency)
    refused: set[str] = set()
    headers = {"User-Agent": UA, "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers, follow_redirects=True) as client:
        async def one(row):
            async with sem:
                if row["platform"] in refused:
                    return row, "held", None, None, None
                if PROBE_GAP:
                    await asyncio.sleep(PROBE_GAP)
                status, jobs = await _read_board(client, row["platform"], row["slug"])
                if status == "error: HTTP 429":
                    refused.add(row["platform"])
                    return row, "held", None, None, None
                res = evaluate(jobs) if status == "ok" else {"jobs": 0, "us_jobs": 0, "fits": 0, "titles": []}
                ev = json.loads(row["evidence"] or "{}")
                name = row["company"]
                if status == "ok" and res["fits"] and not ev.get("name_confirmed"):
                    own = await board_name(client, row["platform"], row["slug"])
                    if own and (not name or same_company(name, own)):
                        name, ev["name_confirmed"] = (name or own), True
                    elif own:
                        ev["board_says"] = own
                return row, status, res, name, ev
        return await asyncio.gather(*[one(r) for r in rows])


def probe(store, limit: int | None = None, concurrency: int = PROBE_CONCURRENCY, now: int | None = None,
          platforms: tuple | None = None) -> dict:
    """Read every due candidate board once and record what it holds. `platforms` keeps the read to those systems, so
    a long catch-up can take one system at a time and stop on the one that starts refusing."""
    now = int(now or time.time())
    limit = limit or int(_settings().get("probe_per_run") or PROBE_PER_RUN)
    rows = [r for r in store.db.execute(
        f"SELECT * FROM board_candidates WHERE platform IN ({','.join('?' * len(AUTO_PLATFORMS))}) "
        "AND verdict NOT IN ('registered','rejected','banned','known') "
        "ORDER BY (verdict='new') DESC, (found_by LIKE '%lists%') DESC, (found_by LIKE '%getro%') DESC, first_seen",
        AUTO_PLATFORMS) if _due(r, now) and (not platforms or r["platform"] in platforms)][:limit]
    counts: dict[str, int] = {}
    held = 0
    for row, status, res, name, ev in asyncio.run(_probe_all(rows, concurrency)):
        if status == "held":
            held += 1
            continue
        verdict = ("fits" if res["fits"] else "no_fit" if res["jobs"] else "empty") if status == "ok" else \
            "dead" if status == "dead" else "error"
        counts[verdict] = counts.get(verdict, 0) + 1
        store.db.execute(
            "UPDATE board_candidates SET verdict=?, checked_at=?, jobs=?, us_jobs=?, fits=?, titles=?, company=?, "
            "evidence=?, note=? WHERE platform=? AND slug=?",
            (verdict, now, res["jobs"], res["us_jobs"], res["fits"], json.dumps(res["titles"]), name, json.dumps(ev),
             None if status in ("ok", "dead") else status, row["platform"], row["slug"]))
    store.db.commit()
    return {"asked": len(rows) - held, **counts, **({"held": held} if held else {})}


async def _resolve_all(leads, concurrency: int):
    sem = asyncio.Semaphore(concurrency)
    headers = {"User-Agent": UA, "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers, follow_redirects=True) as client:
        async def one(lead):
            name = lead["company"] or lead["slug"]
            base = re.sub(r"\b(inc|llc|corp|corporation|co|labs?|technologies|ai|hq)\b\.?", "", name, flags=re.I)
            guesses = list(dict.fromkeys(g for g in (
                re.sub(r"[^a-z0-9]", "", name.lower()), re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-"),
                re.sub(r"[^a-z0-9]", "", base.lower())) if len(g) >= 3))
            async with sem:
                for g in guesses:
                    for platform in ("greenhouse", "ashby", "lever"):
                        own = await board_name(client, platform, g)
                        if own and same_company(name, own):
                            return lead, (platform, g, own)
            return lead, None
        return await asyncio.gather(*[one(x) for x in leads])


def resolve_names(store, limit: int = 300, concurrency: int = PROBE_CONCURRENCY, now: int | None = None) -> dict:
    """Name leads (Consider, Hacker News, funding news) to boards: guessed slugs on Greenhouse, Ashby and Lever, kept
    only when the board's own name matches the company's."""
    now = int(now or time.time())
    boards, names = registered()
    leads = []
    for r in store.db.execute("SELECT * FROM board_candidates WHERE platform='name' ORDER BY first_seen").fetchall():
        if not _due(r, now):
            continue
        if r["slug"] in names or config.is_banned(r["company"]):
            store.db.execute("UPDATE board_candidates SET verdict=? WHERE platform='name' AND slug=?",
                             ("known" if r["slug"] in names else "banned", r["slug"]))
            continue
        leads.append(r)
    leads = leads[:limit]
    resolved = 0
    for lead, hit in asyncio.run(_resolve_all(leads, concurrency)):
        if hit:
            platform, slug, own = hit
            resolved += 1
            ev = json.loads(lead["evidence"] or "{}")
            ev["name_confirmed"] = True
            for src in json.loads(lead["found_by"] or "[]"):
                if not _is_registered(boards, platform, slug):
                    note(store.db, platform, slug, lead["company"] or own, src, ev, now)
        store.db.execute("UPDATE board_candidates SET verdict=?, checked_at=?, note=? WHERE platform='name' AND slug=?",
                         ("resolved" if hit else "unresolved", now, f"{hit[0]}:{hit[1]}" if hit else None,
                          lead["slug"]))
    store.db.commit()
    return {"asked": len(leads), "resolved": resolved}


# ---------------------------------------------------------------------------
# registering
# ---------------------------------------------------------------------------

_CRYPTO = re.compile(r"crypto|blockchain|web3|defi|bitcoin|ethereum|digital assets?", re.I)
_FINTECH = re.compile(r"fintech|financial services|payments?|banking|lending|insurtech|wealth|trading|capital markets",
                      re.I)
_DEFENSE = re.compile(r"defen[cs]e|aerospace|national security|military|space", re.I)
_SECURITY = re.compile(r"cyber ?security|information security|security", re.I)
VC_PREFIXES = ("getro:", "consider:")


def tiers_for(row) -> tuple[list[str], str | None, str]:
    """(tiers, sector, variant) for a discovered board from what discovery knows of it."""
    ev = json.loads(row["evidence"] or "{}")
    srcs = json.loads(row["found_by"] or "[]")
    tags = " ".join(str((t.get("description") or t.get("name") or "") if isinstance(t, dict) else t)
                    for t in (ev.get("industries") or []))
    tiers = ["C"]
    if ev.get("stage") or any(s.startswith(VC_PREFIXES) for s in srcs):
        tiers.append("S")
    sector, variant = None, "SWE"
    if _CRYPTO.search(tags):
        tiers.append("X")
    elif _FINTECH.search(tags):
        sector = "fintech"
    if _DEFENSE.search(tags):
        tiers.append("F")
    if _SECURITY.search(tags):
        variant = "SEC"
    return tiers, sector, variant


def _entry(row, today: str) -> dict:
    tiers, sector, variant = tiers_for(row)
    titles = json.loads(row["titles"] or "[]")
    srcs = json.loads(row["found_by"] or "[]")
    e = {"name": row["company"], "slug": row["slug"], "platform": row["platform"], "tiers": tiers}
    if sector:
        e["sector"] = sector
    e.update({"variant": variant, "status": "verified", "discovered": today, "found_by": srcs,
              "note": f"{row['fits']} U.S. entry-level posting(s) when found" + (f", e.g. {titles[0]}" if titles else "")})
    return e


def _yaml_line(e: dict) -> str:
    parts = []
    for k, v in e.items():
        if isinstance(v, list):
            parts.append(f"{k}: [{', '.join(json.dumps(x) if not re.fullmatch(r'[A-Za-z]+', str(x)) else str(x) for x in v)}]")
        elif k in ("platform", "variant", "status", "sector") and re.fullmatch(r"[a-z_]+|[A-Z]+", str(v)):
            parts.append(f"{k}: {v}")
        else:
            parts.append(f"{k}: {json.dumps(v)}")
    return "  - {" + ", ".join(parts) + "}"


HEADER = """# Boards found and registered by board discovery (jobfinder/discovery.py; `python -m jobfinder boards`).
# config.load merges these into the registry after sources.yaml. Delete a line to drop a board, or run
# `python -m jobfinder boards reject --platform P --slug S` so discovery never registers it again.
# Move a line into sources.yaml to curate it by hand (discovery then sees it as registered).
companies:
"""


def write_entries(entries: list[dict], path: Path | None = None) -> None:
    path = Path(path or DISCOVERED)
    text = path.read_text(encoding="utf-8") if path.exists() else HEADER
    if not text.endswith("\n"):
        text += "\n"
    text += "".join(_yaml_line(e) + "\n" for e in entries)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def register(store, limit: int | None = None, now: int | None = None, path: Path | None = None,
             dry_run: bool = False) -> list[dict]:
    """Write the fitting boards to sources_discovered.yaml (the weekly cap counts what was registered in the last
    seven days). Returns the entries written (or that would be, with dry_run)."""
    now = int(now or time.time())
    cap = int(limit if limit is not None else (_settings().get("weekly_register") or WEEKLY_REGISTER))
    recent = store.db.execute("SELECT COUNT(*) FROM board_candidates WHERE verdict='registered' AND checked_at >= ?",
                              (now - 7 * DAY,)).fetchone()[0] if limit is None else 0
    room = max(0, cap - recent)
    boards, names = registered()
    out, today = [], time.strftime("%Y-%m-%d", time.localtime(now))
    rows = store.db.execute(
        f"SELECT * FROM board_candidates WHERE verdict='fits' AND platform IN ({','.join('?' * len(AUTO_PLATFORMS))}) "
        "ORDER BY fits DESC, first_seen", AUTO_PLATFORMS).fetchall()
    taken = set()
    for row in rows:
        if len(out) >= room:
            break
        ev = json.loads(row["evidence"] or "{}")
        name = row["company"]
        if not name or not ev.get("name_confirmed"):
            continue
        why = None
        if config.is_banned(name):
            why = "banned"
        elif _is_registered(boards, row["platform"], row["slug"]) or norm_company(name) in names \
                or norm_company(name) in taken:
            why = "known"
        if why:
            if not dry_run:
                store.db.execute("UPDATE board_candidates SET verdict=? WHERE platform=? AND slug=?",
                                 (why, row["platform"], row["slug"]))
            continue
        taken.add(norm_company(name))
        out.append(_entry(row, today))
        if not dry_run:
            store.db.execute("UPDATE board_candidates SET verdict='registered', checked_at=? WHERE platform=? AND slug=?",
                             (now, row["platform"], row["slug"]))
    if not dry_run:
        if out:
            write_entries(out, path)
        store.db.commit()
    return out


def refresh_tiers(store, path: Path | None = None) -> int:
    """A registered board found later on a venture firm's board (a Getro stage, its industry tags) gets the tiers that
    evidence gives: its line in sources_discovered.yaml is rewritten in place. Returns how many lines changed."""
    path = Path(path or DISCOVERED)
    if not path.exists():
        return 0
    rows = {(r["platform"], r["slug"].lower()): r for r in
            store.db.execute("SELECT * FROM board_candidates WHERE verdict='registered'").fetchall()}
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    changed = 0
    for i, line in enumerate(lines):
        m = re.search(r'slug: ("(?:[^"\\]|\\.)*"),\s*platform: (\w+), tiers: \[([^\]]*)\]', line)
        if not m:
            continue
        row = rows.get((m.group(2), json.loads(m.group(1)).lower()))
        if not row:
            continue
        tiers, sector, _variant = tiers_for(row)
        have = [t.strip().strip('"') for t in m.group(3).split(",") if t.strip()]
        want = list(dict.fromkeys(have + tiers))
        if want != have:
            line = line.replace(f"tiers: [{m.group(3)}]", f"tiers: [{', '.join(want)}]", 1)
            if sector and "sector:" not in line:
                line = line.replace(f"tiers: [{', '.join(want)}]", f"tiers: [{', '.join(want)}], sector: {sector}", 1)
            lines[i] = line
            changed += 1
    if changed:
        path.write_text("".join(lines), encoding="utf-8")
    return changed


def reject(store, platform: str, slug: str, path: Path | None = None) -> bool:
    path = Path(path or DISCOVERED)
    ensure(store.db)
    note(store.db, platform, slug)
    store.db.execute("UPDATE board_candidates SET verdict='rejected' WHERE platform=? AND slug=?", (platform, slug))
    store.db.commit()
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    pat = re.compile(rf'slug: "?{re.escape(slug)}"?,.*platform: {re.escape(platform)}\b', re.I)
    kept = [ln for ln in lines if not pat.search(ln)]
    if len(kept) != len(lines):
        path.write_text("".join(kept), encoding="utf-8")
        return True
    return False


def _drop_line(path: Path, platform: str, slug: str) -> bool:
    if not path.exists():
        return False
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    pat = re.compile(rf'slug: "?{re.escape(slug)}"?,.*platform: {re.escape(platform)}\b', re.I)
    kept = [ln for ln in lines if not pat.search(ln)]
    if len(kept) == len(lines):
        return False
    path.write_text("".join(kept), encoding="utf-8")
    return True


def recheck(store, path: Path | None = None, now: int | None = None) -> dict:
    """Read every board discovery registered again, by today's fit rules (after a change to them or to the scorer). A
    board with no fitting posting now leaves sources_discovered.yaml and goes back to no_fit, so a later run may
    register it again when it has one."""
    path = Path(path or DISCOVERED)
    now = int(now or time.time())
    rows = store.db.execute("SELECT * FROM board_candidates WHERE verdict='registered'").fetchall()
    kept = dropped = 0
    names = []
    for row, status, res, _name, _ev in asyncio.run(_probe_all(rows, PROBE_CONCURRENCY)):
        if status != "ok" or res["fits"]:
            kept += 1                                   # a board that did not answer keeps its place until it does
            continue
        dropped += 1
        names.append(row["company"])
        _drop_line(path, row["platform"], row["slug"])
        store.db.execute("UPDATE board_candidates SET verdict=?, checked_at=?, jobs=?, us_jobs=?, fits=0, titles=? "
                         "WHERE platform=? AND slug=?",
                         ("no_fit" if res["jobs"] else "empty", now, res["jobs"], res["us_jobs"],
                          json.dumps(res["titles"]), row["platform"], row["slug"]))
    store.db.commit()
    return {"asked": len(rows), "kept": kept, "dropped": dropped, "names": names}


# ---------------------------------------------------------------------------
# a whole run, and the server's schedule
# ---------------------------------------------------------------------------

FINDERS = ("lists", "getro", "consider", "cc", "hn", "funding")
MONTHLY_FINDERS = ("getro", "consider", "cc", "hn", "funding")


def busy(store, root: Path | None = None) -> bool:
    from . import availability
    return availability.run_active(root) or availability.poll_running(store)


LOCK_STALE = 8 * 3600      # a lock older than this is a run that died


def _lock(root: Path | None = None) -> Path | None:
    """One discovery run at a time across processes (two dashboard servers each start a schedule). Returns the lock
    file, or None when another live run holds it."""
    import os
    path = Path(root or ROOT) / "logs" / "discovery.lock"
    path.parent.mkdir(exist_ok=True)
    for _ in (1, 2):
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()} {int(time.time())}".encode())
            os.close(fd)
            return path
        except FileExistsError:
            try:
                if time.time() - path.stat().st_mtime < LOCK_STALE and _holder_alive(path):
                    return None
                path.unlink()
            except OSError:
                return None
    return None


def _holder_alive(path: Path) -> bool:
    """Whether the process that wrote the lock (its first word) is still running; True when that cannot be told."""
    try:
        pid = int(path.read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return True
    try:
        import psutil
        return psutil.pid_exists(pid)
    except ImportError:
        return True


class _Stop(Exception):
    """A bot batch or a scan started during the run: stop writing."""


def run(store, finders=FINDERS, do_probe: bool = True, do_register: bool = True, log=print,
        polite: Polite | None = None, now: int | None = None, root: Path | None = None) -> dict:
    """Find, read and register. Refuses while a bot batch or a scan is running, and stops at the next step when one
    starts; only one run at a time (logs/discovery.lock)."""
    if busy(store, root):
        log("discovery: a batch or a scan is running; not now")
        return {"skipped": True}
    lock = _lock(root)
    if lock is None:
        log("discovery: another discovery run holds logs/discovery.lock; not now")
        return {"skipped": True}
    try:
        return _run(store, finders, do_probe, do_register, log, polite, now, root)
    finally:
        try:
            lock.unlink()
        except OSError:
            pass


def _run(store, finders, do_probe, do_register, log, polite, now, root) -> dict:
    ensure(store.db)
    now = int(now or time.time())
    polite = polite or Polite()
    s = _settings()
    out: dict = {}

    def check():
        if busy(store, root):
            raise _Stop()
    try:
        if "lists" in finders:
            out["lists"] = from_database(store, now)
            log(f"discovery: lists: {out['lists']}")
        for board in s.get("vc_boards") or []:
            kind = board.get("platform")
            if kind not in finders or board.get("status") == "off":
                continue
            check()
            try:
                res = from_getro(store, board, polite, now=now) if kind == "getro" else                     from_consider(store, board, polite, now=now)
            except (Blocked, httpx.HTTPError) as exc:
                res = {"board": board["name"], "skipped": f"{type(exc).__name__}: {exc}"}
            out.setdefault("vc", []).append(res)
            log(f"discovery: {kind}: {res}")
        if "cc" in finders:
            check()
            out["cc"] = from_common_crawl(store, tuple(s.get("common_crawl_hosts") or CC_HOSTS), now=now)
            log(f"discovery: common crawl: {out['cc']}")
        if "hn" in finders:
            check()
            try:
                out["hn"] = from_hn(store, now=now)
            except Exception as exc:  # noqa: BLE001
                out["hn"] = {"error": f"{type(exc).__name__}: {exc}"}
            log(f"discovery: hn: {out['hn']}")
        if "funding" in finders:
            check()
            out["funding"] = from_funding(store, polite, now=now)
            log(f"discovery: funding: {out['funding']}")
        if do_probe:
            # "lists" too: Adzuna's companies arrive as name leads after every scan (adzuna.py), weekly is soon enough.
            if any(f in finders for f in ("lists", "consider", "hn", "funding")):
                check()
                out["resolved"] = resolve_names(store, now=now)
                log(f"discovery: name leads: {out['resolved']}")
            check()
            out["probe"] = probe(store, now=now)
            log(f"discovery: probe: {out['probe']}")
        if do_register:
            check()
            reg = register(store, now=now)
            out["registered"] = len(reg)
            out["retiered"] = refresh_tiers(store)
            log(f"discovery: registered {len(reg)} board(s)"
                + (": " + ", ".join(e["name"] for e in reg[:12]) + (" ..." if len(reg) > 12 else "") if reg else ""))
    except _Stop:
        log("discovery: a batch or a scan started; the rest waits for the next run")
        out["stopped"] = True
        return out
    if "lists" in finders:
        _meta(store, "discovery_weekly", str(now))
    if set(MONTHLY_FINDERS) <= set(finders):
        _meta(store, "discovery_monthly", str(now))
    return out


def status(store) -> dict:
    ensure(store.db)
    by = {}
    for platform, verdict, n in store.db.execute(
            "SELECT platform, verdict, COUNT(*) FROM board_candidates GROUP BY platform, verdict"):
        by.setdefault(platform, {})[verdict] = n
    srcs: dict[str, int] = {}
    for (fb,) in store.db.execute("SELECT found_by FROM board_candidates"):
        for s_ in json.loads(fb or "[]"):
            key = s_.split(":")[0]
            srcs[key] = srcs.get(key, 0) + 1
    last = {k: _meta(store, k) for k in ("discovery_weekly", "discovery_monthly")}
    return {"by_platform": by, "by_source": srcs, "last": last}


WEEKLY, MONTHLY = 7 * DAY, 30 * DAY


def _meta(store, key: str, value: str | None = None):
    if value is None:
        row = store.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None
    store.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
    store.db.commit()
    return value


def scheduled(store, now: int | None = None, log=print, root: Path | None = None) -> dict | None:
    """What the server runs: the lists every week; the venture boards, Common Crawl, Hacker News and funding news every
    month. Each finishes with a probe and a registration."""
    now = int(now or time.time())
    if busy(store, root):
        return None
    ensure(store.db)
    monthly = now - int(_meta(store, "discovery_monthly") or 0) >= MONTHLY
    weekly = monthly or now - int(_meta(store, "discovery_weekly") or 0) >= WEEKLY
    if not weekly:
        return None
    return run(store, FINDERS if monthly else ("lists",), log=log, now=now, root=root)


def start_schedule(db_path: str, every: float = 3 * 3600, first_delay: float = 3600.0,
                   root: Path | None = None) -> threading.Thread:
    """The server's thread: an hour after start and every three hours after, run what is due, never beside a batch or a
    scan, on a connection of its own; its lines go to logs/discovery.log."""
    from .store import Store

    def _log(message: str) -> None:
        r = Path(root or ROOT)
        try:
            (r / "logs").mkdir(exist_ok=True)
            with open(r / "logs" / "discovery.log", "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
        except OSError:
            pass

    def loop():
        time.sleep(first_delay)
        while True:
            try:
                store = Store(db_path)
                try:
                    scheduled(store, log=_log, root=root)
                finally:
                    store.db.close()
            except Exception as exc:  # noqa: BLE001 - the page must not depend on this
                _log(f"discovery: failed: {type(exc).__name__}: {str(exc)[:160]}")
            time.sleep(every)

    t = threading.Thread(target=loop, name="jobfinder-discovery", daemon=True)
    t.start()
    return t
