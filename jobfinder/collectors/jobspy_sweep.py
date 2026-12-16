"""JobSpy wrapper - the long tail.

speedyapply/JobSpy scrapes LinkedIn, Indeed, Glassdoor, Google Jobs and
ZipRecruiter into a DataFrame. Its job here is strictly supplementary: it
catches companies not in sources.yaml at all. Anything it finds that we already
poll directly gets merged onto the ATS row by the URL fingerprint, and the
ATS-direct link wins - which is the evaluation doc's "find it on LinkedIn,
apply on the company's own portal" rule, enforced automatically.

Honest constraint: LinkedIn, Indeed and Glassdoor all prohibit scraping in
their terms. JobSpy is unauthenticated and read-only, so it does not put an
account at risk, but the IP gets rate-limited under load and starts returning
empty frames rather than erroring. Run it once a day, and treat a sudden drop
to zero as rate limiting rather than an empty market.
"""
from __future__ import annotations

import logging

from ..normalize import Job, parse_ts

log = logging.getLogger(__name__)

SITES = ["indeed", "linkedin", "google", "zip_recruiter"]
HOURS_OLD = 72          # the evaluation doc's rule, enforced at the source
RESULTS_PER_TERM = 100

# One search per resume variant family. sources.yaml `jobspy.searches`
# replaces this list when present - see searches_from_config().
SEARCHES = [
    ("SEC", "security engineer new grad", ["A"]),
    ("SEC", "threat intelligence analyst", ["A"]),
    ("SEC", "security analyst entry level", ["A"]),
    ("AII", "machine learning infrastructure engineer new grad", ["B"]),
    ("SWE", "software engineer new grad 2027", ["C"]),
    ("SRE", "site reliability engineer new grad", ["D"]),
]

# Below this, a term returning almost nothing means rate limiting, not a quiet
# market - worth a warning rather than silence.
SUSPICIOUS_FLOOR = 3


def searches_from_config(cfg: dict | None) -> list[tuple[str, str, list[str]]]:
    """`jobspy.searches` from sources.yaml as (variant, term, tiers) tuples.

    Malformed entries are skipped rather than fatal; an empty or missing list
    falls back to SEARCHES."""
    out = []
    for entry in ((cfg or {}).get("jobspy") or {}).get("searches") or []:
        if isinstance(entry, (list, tuple)) and len(entry) == 3 and entry[1]:
            variant, term, tiers = entry
            out.append((str(variant), str(term), [str(t) for t in (tiers or [])]))
    return out or list(SEARCHES)


def _s(value) -> str:
    """DataFrame cells arrive as NaN floats for missing values, not None."""
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in ("nan", "none", "<na>") else text


def _to_jobs(df, variant: str, tiers: list[str]) -> list[Job]:
    out = []
    for row in df.to_dict("records"):
        title = _s(row.get("title"))
        url = _s(row.get("job_url_direct")) or _s(row.get("job_url"))
        company = _s(row.get("company"))
        if not (title and url and company):
            continue
        out.append(Job(
            company=company,
            title=title,
            url=url,
            source=f"jobspy:{_s(row.get('site')) or 'unknown'}",
            platform="jobspy",
            location=_s(row.get("location")) or None,
            description=_s(row.get("description"))[:20000],
            posted_at=parse_ts(_s(row.get("date_posted")) or None),
            remote=bool(row.get("is_remote") is True),
            tiers=tiers,
            variant=variant,
        ))
    return out


def collect(location: str = "United States", searches=None):
    """Returns (jobs, errors, counts). Always a filtered view, never complete."""
    try:
        from jobspy import scrape_jobs
    except ImportError:
        return [], ["JobSpy not installed - pip install python-jobspy"], {}

    jobs, errors, counts = [], [], {}
    for variant, term, tiers in (searches or SEARCHES):
        try:
            df = scrape_jobs(
                site_name=SITES,
                search_term=term,
                google_search_term=f"{term} jobs posted in the last 3 days",
                location=location,
                results_wanted=RESULTS_PER_TERM,
                hours_old=HOURS_OLD,
                country_indeed="USA",
                linkedin_fetch_description=True,
                verbose=0,
            )
            # Conversion belongs inside the guard too: JobSpy's frame schema
            # shifts between sites, and a malformed cell must not end the run.
            found = _to_jobs(df, variant, tiers) if df is not None and len(df) else []
        except Exception as exc:  # noqa: BLE001 - one blocked term must not end the run
            errors.append(f"jobspy '{term}': {type(exc).__name__}: {exc}")
            continue

        # Several terms share a variant now; their counts add up.
        counts[f"jobspy:{variant}"] = counts.get(f"jobspy:{variant}", 0) + len(found)
        if len(found) < SUSPICIOUS_FLOOR:
            errors.append(
                f"jobspy '{term}': only {len(found)} results - likely rate "
                f"limiting rather than an empty market")
        jobs.extend(found)
    return jobs, errors, counts
