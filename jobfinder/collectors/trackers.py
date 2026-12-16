"""GitHub new-grad tracker sync.

The Simplify repos publish a structured listings.json. Note the branch: these
repos default to **dev**, not main - the evaluation doc's advice to subscribe
to /commits/main.atom 404s, and so does the main path to listings.json. Diffing
the JSON is better than the RSS feed anyway: it carries structure, and
`active: false` tells you a req closed, which no feed does.

speedyapply and vanshb03 ship markdown tables only, so those get parsed out of
pipe rows. Those parsers fail soft on purpose - a reformatted table must never
take down the morning brief.
"""
from __future__ import annotations

import logging
import re
import time

import httpx

from ..normalize import Job, norm_company

log = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(45.0, connect=10.0)

SIMPLIFY = [
    ("simplify-newgrad", "SimplifyJobs/New-Grad-Positions"),
    ("simplify-2027", "SimplifyJobs/Summer2027-Internships"),
]
SIMPLIFY_JSON = "https://raw.githubusercontent.com/{repo}/dev/.github/scripts/listings.json"

# speedyapply's README.md is its U.S.
MARKDOWN = [
    ("speedyapply", "speedyapply/2027-SWE-College-Jobs", "main",
     ["NEW_GRAD_USA.md", "README.md"]),
    ("speedyapply-ai", "speedyapply/2027-AI-College-Jobs", "main",
     ["NEW_GRAD_USA.md", "README.md"]),
    ("vanshb03", "vanshb03/New-Grad-2027", "main", ["README.md"]),
]
RAW = "https://raw.githubusercontent.com/{repo}/{branch}/{path}"

_HREF = re.compile(r'href="([^"]+)"')
_BOLD_HTML = re.compile(r"<strong>(.*?)</strong>", re.S)
_BOLD_MD = re.compile(r"\*\*(.*?)\*\*", re.S)
_TAGS = re.compile(r"<[^>]+>")
_AGE = re.compile(r"^\s*(\d+)\s*([dhmo])", re.I)
_SEP_ROW = re.compile(r"^\s*\|[\s:|-]+\|\s*$")


def _clean(cell: str) -> str:
    return _TAGS.sub(" ", cell).replace("&nbsp;", " ").strip(" |*")


def _first_url(cell: str) -> str | None:
    m = _HREF.search(cell)
    if not m:
        return None
    return m.group(1).split("?utm_source=")[0]


def _age_to_ts(cell: str, now: int) -> int | None:
    m = _AGE.match(_clean(cell))
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    mult = {"h": 3600, "d": 86400, "m": 2592000, "o": 2592000}.get(unit, 86400)
    return now - n * mult


def _company_of(cell: str) -> str:
    for pat in (_BOLD_HTML, _BOLD_MD):
        m = pat.search(cell)
        if m:
            return _clean(m.group(1))
    return _clean(cell)


# ---------------------------------------------------------------------------

def parse_simplify(name: str, data: list, registry: dict) -> list[Job]:
    out = []
    for item in data:
        if item.get("active") is False or item.get("is_visible") is False:
            continue
        url = item.get("url")
        company = (item.get("company_name") or "").strip()
        title = (item.get("title") or "").strip()
        if not (url and company and title):
            continue
        known = registry.get(norm_company(company), {})
        locs = item.get("locations") or []
        out.append(Job(
            company=company,
            title=title,
            url=url,
            source=f"tracker:{name}",
            platform="tracker",
            location="; ".join(x for x in locs if x) or None,
            posted_at=item.get("date_posted") or item.get("date_updated"),
            remote=any("remote" in str(x).lower() for x in locs),
            # Inherit tier/variant when the tracker names a company we already
            # target; otherwise treat it as generalist SWE, which is what these
            # new-grad lists overwhelmingly are.
            tiers=known.get("tiers") or ["C"],
            variant=known.get("variant"),
            external_id=str(item.get("id") or ""),
        ))
    return out


def parse_markdown(name: str, text: str, registry: dict, now: int) -> list[Job]:
    out = []
    for line in text.splitlines():
        if not line.startswith("|") or _SEP_ROW.match(line):
            continue
        cells = line.split("|")[1:-1]
        if len(cells) < 4:
            continue
        company = _company_of(cells[0])
        title = _clean(cells[1])
        if not company or not title or company.lower() == "company":
            continue
        url = next((u for u in (_first_url(c) for c in reversed(cells)) if u), None)
        if not url:
            continue
        location = _clean(cells[2].replace("</br>", "; ").replace("<br>", "; "))
        posted = _age_to_ts(cells[-1], now)
        known = registry.get(norm_company(company), {})
        out.append(Job(
            company=company,
            title=title,
            url=url,
            source=f"tracker:{name}",
            platform="tracker",
            location=location or None,
            posted_at=posted,
            remote="remote" in location.lower(),
            tiers=known.get("tiers") or ["C"],
            variant=known.get("variant"),
        ))
    return out


def collect(registry_companies: list[dict] | None = None):
    """Returns (jobs, errors, counts). Tracker views are never complete boards,
    so they never drive closed-req detection."""
    now = int(time.time())
    registry = {norm_company(c["name"]): c for c in (registry_companies or [])}
    jobs, errors, counts = [], [], {}

    headers = {"User-Agent": "jobfinder/0.1", "Accept": "*/*"}
    with httpx.Client(timeout=TIMEOUT, headers=headers, follow_redirects=True) as client:
        for name, repo in SIMPLIFY:
            src = f"tracker:{name}"
            try:
                r = client.get(SIMPLIFY_JSON.format(repo=repo))
                r.raise_for_status()
                found = parse_simplify(name, r.json(), registry)
                counts[src] = len(found)
                jobs.extend(found)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{repo}: {type(exc).__name__}: {exc}")

        for name, repo, branch, paths in MARKDOWN:
            src = f"tracker:{name}"
            total = 0
            for path in paths:
                try:
                    r = client.get(RAW.format(repo=repo, branch=branch, path=path))
                    r.raise_for_status()
                    found = parse_markdown(name, r.text, registry, now)
                    total += len(found)
                    jobs.extend(found)
                except Exception as exc:  # noqa: BLE001 - fail soft, keep the brief alive
                    errors.append(f"{repo}/{path}: {type(exc).__name__}: {exc}")
                    log.warning("tracker %s/%s failed: %s", repo, path, exc)
            counts[src] = total
            if total == 0:
                errors.append(f"{repo}: parsed 0 rows (table format changed?)")

    return jobs, errors, counts
