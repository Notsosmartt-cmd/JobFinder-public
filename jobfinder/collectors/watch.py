"""Native page watcher - the browser tier, without Docker.

Replaces the changedetection.io container. Two reasons this is better than the
service it replaces, beyond dropping a dependency:

1. It diffs the *set of job-like links* on the page, not a text hash. So the
   report is "these three new postings appeared, here are their URLs", not
   "something on this page is different" - which is a real answer rather than
   a nudge.
2. The links come from the page's own anchors, so nothing is fabricated. A
   link we surface is one the employer published.

Fetching is two-tier. Plain HTTP handles the pages that server-render their
results; Playwright (pip-installed, no Docker) renders the JS-heavy portals.
Playwright is optional - without it the JS targets are reported as needing a
browser rather than silently returning nothing.

Some portals sit behind bot protection and return 403 to anything automated,
headless browser included. Those are reported honestly as blocked; they stay a
manual weekly check.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from urllib.parse import urljoin, urlparse

import httpx

from ..normalize import Job

TIMEOUT = httpx.Timeout(30.0, connect=12.0)
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9",
           "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}

JOBLIKE_HREF = re.compile(
    r"/(job|jobs|career|careers|position|positions|posting|postings|opening|"
    r"openings|req|requisition|vacanc|role|roles)[/?#-]", re.I)

# Anchors that are navigation, not postings. Everything past the first line was
# added after watching real portals: careers pages route their own chrome
# through job-like URLs, so "SEARCH OPENINGS" pointing at /jobs/search looks
# exactly like a posting unless it is named here.
NAV_TEXT = re.compile(
    r"^(home|about|contact|search|apply|log ?in|sign ?in|sign ?up|register|"
    r"privacy|terms|cookies?|accessibility|back|next|previous|more|view all|"
    r"all jobs|all openings|careers?|jobs?|menu|skip to.*|share|filter|sort"
    r"|apply now|search openings|search jobs|job search|browse jobs"
    r"|returning applicants?|career development|careers at .*|join (today|us)"
    r"|manage|united states|choose (a )?(country|region|location).*"
    r"|find a job.*|view job.*|see all.*|learn more|get started|explore.*"
    r"|talent (community|network)|create (a )?(profile|account)"
    r"|saved jobs|my (profile|account|jobs)|help|faq|support"
    # Generic "open this card" link text.
    r"|read more|view (details|job|posting|role|more)|see (details|more)"
    r"|details|apply here|click here|full (details|description)|more info.*)$",
    re.I)

# A real requisition URL carries a requisition id - a run of digits or a UUID.
# Landing pages, search forms and category pages do not, which makes this the
# single highest-value filter: it removes in one rule the whole class of chrome
# that survives NAV_TEXT because someone wrote creative link text.
#
# The separator must include - and _, not just /. Slug-style portals put the id
# at the end of the title: clearedjobs.net/job/junior-mechanical-engineer-
# madison-alabama-194xxx. Requiring a slash silently dropped every one of them.
POSTING_ID = re.compile(
    r"[/_-](\d{4,}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"
    r"(?:[/?#]|$)", re.I)

# URLs that are plumbing regardless of what the anchor text says.
NOT_A_POSTING = re.compile(
    # "/go/<Category>/<id>" is a SuccessFactors category landing page
    # (jobs.hii-tsd.com/go/Careers-in-Europe/9641600), not a requisition.
    r"/(go|search|login|signin|sign-in|register|apply-?now|index\.html?|"
    r"choose-country|choose-region|talent|community|profile|account|alerts?|"
    r"faq|help|privacy|terms|sitemap)(/|\?|$)", re.I)

# Query params that change every load and would otherwise look like new links.
VOLATILE_PARAMS = re.compile(
    r"[?&](utm_[a-z]+|sessionid|sid|token|_ga|gclid|fbclid|ts|timestamp|"
    r"cache|v|rand|nonce)=[^&]*", re.I)

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_state (
  url           TEXT PRIMARY KEY,
  name          TEXT NOT NULL,
  links         TEXT,          -- JSON: {href: anchor text}
  content_hash  TEXT,
  last_checked  INTEGER,
  last_changed  INTEGER,
  last_status   TEXT           -- ok | blocked | needs_browser | error
);

CREATE TABLE IF NOT EXISTS watch_events (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  name      TEXT NOT NULL,
  url       TEXT NOT NULL,
  seen_at   INTEGER NOT NULL,
  diff      TEXT,
  status    TEXT DEFAULT 'new'
);
CREATE INDEX IF NOT EXISTS idx_watch_seen ON watch_events(seen_at);
"""


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


def canonical(href: str, base: str) -> str:
    url = urljoin(base, href.strip())
    url = VOLATILE_PARAMS.sub("", url)
    return url.rstrip("?&").rstrip("/")


def extract_links(html: str, base: str, selector: str | None = None) -> dict:
    """{canonical_url: anchor text} for anchors that look like postings.

    Links are extracted page-wide, not from the selector. Measured on the real
    portals, scoping by selector was actively harmful - it took Microsoft from
    22 job links to 0, because the results container the selector matched was
    not the element holding the anchors. The JOBLIKE_HREF filter already scopes
    by URL shape, which is far more robust than guessing at a CSS class.

    The selector still earns its keep for the content hash, where limiting the
    scope genuinely does suppress banner and carousel noise.
    """
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    scope = soup
    out = {}
    host = urlparse(base).netloc
    for a in scope.find_all("a", href=True):
        text = " ".join(a.get_text(" ", strip=True).split())
        href = a["href"]
        if href.startswith(("mailto:", "tel:", "javascript:", "#")):
            continue
        if not text or NAV_TEXT.match(text) or len(text) < 4:
            continue
        url = canonical(href, base)
        # Off-site links are almost always footer/social noise, except when the
        # portal hands off to its ATS - which is exactly what we want to catch.
        netloc = urlparse(url).netloc
        offsite = netloc and netloc != host
        ats = re.search(r"(greenhouse|lever|ashby|workday|workable|rippling|"
                        r"icims|taleo|smartrecruiters|myworkdayjobs)", netloc, re.I)
        if offsite and not ats:
            continue
        if not JOBLIKE_HREF.search(url) and not ats:
            continue
        if NOT_A_POSTING.search(url) or not POSTING_ID.search(url):
            continue
        out[url] = text[:160]
    return out


def content_hash(html: str, selector: str | None = None) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    scope = soup
    if selector:
        picked = soup.select(selector)
        if picked:
            return hashlib.sha1(
                " ".join(p.get_text(" ", strip=True) for p in picked).encode()
            ).hexdigest()
    text = " ".join(scope.get_text(" ", strip=True).split())
    return hashlib.sha1(text.encode()).hexdigest()


# ---------------------------------------------------------------------------
# fetching
# ---------------------------------------------------------------------------

BLOCKED_CODES = {403, 429, 503}

# Cloudflare and friends serve their challenge with HTTP 200, so the status code alone misses them.
CHALLENGE = re.compile(
    r"(just a moment\.\.\.|performing security verification|"
    r"checking your browser|enable javascript and cookies to continue|"
    r"ddos protection by|attention required!|cf-browser-verification|"
    r"verify you are (a )?human|__cf_chl)", re.I)


def looks_like_a_challenge(html: str) -> bool:
    """A short page whose text is a bot check, not a careers page."""
    if not html or len(html) > 200_000:
        return False
    return bool(CHALLENGE.search(html[:20000]))


def fetch_static(url: str) -> tuple[str | None, str]:
    """Returns (html, status). status: ok | blocked | error:<detail>"""
    try:
        with httpx.Client(timeout=TIMEOUT, headers=HEADERS,
                          follow_redirects=True) as c:
            r = c.get(url)
        if r.status_code in BLOCKED_CODES:
            return None, "blocked"
        if r.status_code >= 400:
            return None, f"error:HTTP {r.status_code}"
        return r.text, "ok"
    except Exception as exc:  # noqa: BLE001
        return None, f"error:{type(exc).__name__}"


def playwright_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401  (static: pyflakes - imported to see if it can be)
        return True
    except ImportError:
        return False


def playwright_hint() -> str:
    """Why the browser tier is unavailable, for the interpreter actually running.

    Playwright installed for a different Python than the one executing is the
    usual cause and the least obvious - the package is right there on the
    machine, just not on this interpreter's path.
    """
    import sys
    exe = sys.executable
    lines = [
        "Playwright is not installed for the Python running this:",
        f"    {exe}",
        "",
        "Install it for THIS interpreter (about 115MB, no Docker):",
        f'    "{exe}" -m pip install playwright',
        f'    "{exe}" -m playwright install chromium',
    ]
    # A different interpreter having it is the common case and worth naming.
    try:
        import subprocess
        from pathlib import Path
        others = [p for p in (
            r"C:\Program Files\Python312\python.exe",
            r"C:\ProgramData\anaconda3\python.exe",
        ) if Path(p).exists() and Path(p) != Path(exe)]
        for other in others:
            r = subprocess.run([other, "-c", "import playwright"],
                               capture_output=True, timeout=20)
            if r.returncode == 0:
                lines += ["",
                          f"(It IS installed for {other} - so the package is on "
                          f"this machine, just not on this interpreter's path.)"]
                break
    except Exception:  # noqa: BLE001 - a hint must never raise
        pass
    return "\n".join(lines)


def fetch_rendered(url: str, wait_ms: int = 3500) -> tuple[str | None, str]:
    """Render with Playwright. No Docker - pip install playwright, then
    `python -m playwright install chromium`."""
    if not playwright_available():
        return None, "needs_browser"
    from playwright.sync_api import sync_playwright
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True, args=[
                "--disable-blink-features=AutomationControlled"])
            ctx = browser.new_context(user_agent=UA, locale="en-US",
                                      viewport={"width": 1440, "height": 900})
            page = ctx.new_page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(wait_ms)
            html = page.content()
            code = resp.status if resp else 0
            browser.close()
        if code in BLOCKED_CODES:
            return None, "blocked"
        return html, "ok"
    except Exception as exc:  # noqa: BLE001
        return None, f"error:{type(exc).__name__}"


def fetch(url: str, use_browser: bool) -> tuple[str | None, str]:
    """Static first - it is 50x cheaper - then fall back to rendering."""
    if not use_browser:
        html, status = fetch_static(url)
        if status == "ok" and html and len(html) > 1500:
            return html, status
    return fetch_rendered(url)


# ---------------------------------------------------------------------------
# checking
# ---------------------------------------------------------------------------

def check_one(store, target: dict) -> dict:
    """Fetch one target, diff against stored state, record any new links."""
    ensure_schema(store)
    url, name = target["url"], target["name"]
    now = int(time.time())

    html, status = fetch(url, target.get("needs_browser", False))
    if html and looks_like_a_challenge(html):
        html, status = None, "blocked"
    row = store.db.execute(
        "SELECT * FROM watch_state WHERE url=?", (url,)).fetchone()
    previous = json.loads(row["links"]) if row and row["links"] else {}
    first_run = row is None

    if not html:
        store.db.execute(
            """INSERT INTO watch_state(url,name,links,content_hash,last_checked,
               last_changed,last_status) VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET last_checked=?, last_status=?""",
            (url, name, json.dumps(previous), row["content_hash"] if row else None,
             now, row["last_changed"] if row else None, status, now, status))
        store.db.commit()
        return {"name": name, "status": status, "new_links": [], "changed": False}

    links = extract_links(html, url, target.get("selector"))
    rewrites = target.get("rewrites") or []
    if rewrites:
        fixed = {}
        for href, text in links.items():
            for old, new in rewrites:
                if href.startswith(old):
                    href = new + href[len(old):]
                    break
            fixed[href] = text
        links = fixed
    chash = content_hash(html, target.get("selector"))
    added = {u: t for u, t in links.items() if u not in previous}
    changed = bool(row) and (chash != row["content_hash"])

    # A page that returned plenty of anchors but no job-like ones almost never
    # means "this employer has no openings" - it means the results grid never
    # rendered, or is behind a login. Saying "ok, 0 links" there would be a lie
    # by omission, so it gets its own status.
    if not links and html.count("<a ") > 20:
        status = "no_postings_found"

    store.db.execute(
        """INSERT INTO watch_state(url,name,links,content_hash,last_checked,
           last_changed,last_status) VALUES(?,?,?,?,?,?,?)
           ON CONFLICT(url) DO UPDATE SET links=?, content_hash=?,
           last_checked=?, last_changed=?, last_status=?""",
        (url, name, json.dumps(links), chash, now, now, status,
         json.dumps(links), chash, now,
         now if changed else (row["last_changed"] if row else now), status))

    # The first run has nothing to compare against - recording every link as
    # "new" would produce a wall of noise identical to the seeding problem in
    # the main store.
    if added and not first_run:
        store.db.execute(
            "INSERT INTO watch_events(name,url,seen_at,diff) VALUES(?,?,?,?)",
            (name, url, now, json.dumps(
                [{"url": u, "text": t} for u, t in list(added.items())[:25]])))
    store.db.commit()

    return {"name": name, "status": status,
            "new_links": [] if first_run else list(added.items()),
            "total_links": len(links), "changed": changed, "first_run": first_run}


def as_jobs(store, target_map: dict, since: int) -> list[Job]:
    """Turn newly-appeared links into Job rows.

    These carry only what the page actually published - an anchor and its text -
    so they get the low authority of the browser tier and no description. If the
    same requisition later arrives from an ATS, the URL fingerprint merges them
    and the ATS row wins.
    """
    ensure_schema(store)
    rows = store.db.execute(
        "SELECT * FROM watch_events WHERE seen_at > ?", (since,)).fetchall()
    out = []
    for r in rows:
        meta = target_map.get(r["name"], {})
        try:
            items = json.loads(r["diff"] or "[]")
        except ValueError:
            continue
        for item in items:
            title = (item.get("text") or "").strip()
            if len(title) < 6:
                continue
            out.append(Job(
                company=r["name"],
                title=title,
                url=item["url"],
                source=f"watch:{r['name']}",
                platform="changedetection",
                location=None,
                description="",
                posted_at=r["seen_at"],
                tiers=meta.get("tiers") or [],
            ))
    return out
