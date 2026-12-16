"""Browser tier - target definitions and the check loop.

No Docker and no changedetection.io container. The watcher is
`collectors/watch.py`; this module decides what to point it at and how.

Per-target knobs:
  needs_browser - skip the cheap HTTP fetch and render with Playwright
  selector      - scope extraction to the results container, so cookie banners
                  and rotating hero copy do not read as new postings
"""
from __future__ import annotations

import time

from . import config
from .collectors import watch

STATIC_OK = {
    "Google", "Peraton", "Hudson River Trading", "intelligencecareers.gov",
    "Scotiabank",   # SuccessFactors server-renders its search results
    "HII Newport News Shipbuilding", "HII Mission Technologies",
}

# Scope to the results container. Watching a whole careers page produces noise
# from cookie banners, rotating hero copy and "featured job" carousels.
SELECTORS = {
    "Google": "div[jsname], ul li a[href*='/jobs/results/']",
    "Apple": "#tblResultSet, table, [class*='result']",
    "Microsoft": "[role='list'], .ms-List, [class*='job-card']",
    "Meta": "[data-testid*='job'], main",
    "Goldman Sachs": "main, [class*='result']",
    "Morgan Stanley": "main, [class*='result'], [class*='job']",
    "Bloomberg": "[class*='job'], [class*='result'], main",
    "MITRE": "[class*='job'], [class*='result'], main",
    "JHU APL": "[class*='job'], [class*='result'], main",
    "Peraton": "[class*='job'], [class*='result'], main",
    "ClearanceJobs": "[class*='job'], [class*='result'], .results",
    "Zellic": "main, .notion-page-content",
    "Citadel": "[class*='job'], [class*='opportunit'], main",
    "Citadel Securities": "[class*='job'], [class*='opportunit'], main",
    "Two Sigma": "[class*='job'], [class*='position'], main",
    "SIG": "[class*='job'], [class*='result'], main",
    "Digital Realty": "[class*='job'], [class*='result'], main",
    "Vantage Data Ctrs": "[class*='job'], [class*='career'], main",
    "Dedaub": "main, [class*='career'], [class*='job']",
    "NCC Group": "main, [class*='job'], [class*='career']",
    "Hudson River Trading": "[class*='job'], [class*='position'], main",
    "intelligencecareers.gov": "main, [class*='job']",
}


# Some portals render posting links against a host that does not serve them.
LINK_REWRITES = {
    "Northrop Grumman": [("https://www.northropgrumman.com/careers/job/",
                          "https://jobs.northropgrumman.com/careers/job/")],
}


def rewrite_link(name: str, url: str) -> str:
    for old, new in LINK_REWRITES.get(name, []):
        if url.startswith(old):
            return new + url[len(old):]
    return url


def targets() -> list[dict]:
    """One watch target per unresolved entry in sources.yaml."""
    out = []
    for entry in config.load().get("unresolved", []):
        name = entry["name"]
        out.append({
            "name": name,
            "url": entry["url"],
            "tiers": entry.get("tiers") or [],
            "selector": SELECTORS.get(name),
            "needs_browser": name not in STATIC_OK,
            "rewrites": LINK_REWRITES.get(name, []),
            "note": entry.get("note", ""),
        })
    return out


def target_map() -> dict:
    return {t["name"]: t for t in targets()}


def check_all(store, only: list[str] | None = None, verbose: bool = False):
    """Check every target. Returns (results, new_jobs)."""
    watch.ensure_schema(store)
    since = int(time.time()) - 1
    chosen = [t for t in targets()
              if not only or t["name"].lower() in {o.lower() for o in only}]

    results = []
    for t in chosen:
        res = watch.check_one(store, t)
        results.append(res)
        if verbose:
            n = len(res.get("new_links") or [])
            extra = ""
            if res["status"] == "ok":
                extra = (f"{res.get('total_links', 0):4d} links"
                         + (f", {n} NEW" if n else "")
                         + (" (first run - baselined)" if res.get("first_run") else ""))
            print(f"  {res['status']:14s} {t['name'][:26]:28s} {extra}")

    new_jobs = watch.as_jobs(store, target_map(), since)
    return results, new_jobs


def summarize(results: list[dict]) -> str:
    by = {}
    for r in results:
        key = r["status"].split(":")[0]
        by[key] = by.get(key, 0) + 1
    new = sum(len(r.get("new_links") or []) for r in results)
    parts = [f"{v} {k}" for k, v in sorted(by.items())]
    return f"{', '.join(parts)}  |  {new} new link(s)"


def recent_events(store, since: int):
    watch.ensure_schema(store)
    return store.db.execute(
        "SELECT * FROM watch_events WHERE seen_at > ? AND status='new' "
        "ORDER BY seen_at DESC LIMIT 40", (since,)).fetchall()


def mark_checked(store) -> int:
    watch.ensure_schema(store)
    cur = store.db.execute("UPDATE watch_events SET status='checked' "
                           "WHERE status='new'")
    store.db.commit()
    return cur.rowcount
