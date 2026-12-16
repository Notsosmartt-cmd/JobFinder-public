"""applications.csv - the columns the evaluation doc specifies.

    Company, Role, Tier, Date applied, Channel, Referral (Y/N),
    Resume variant, OA status, Interview status, Outcome

The system fills the first six; the last four are yours. The point of the file
is the analysis at the bottom of the evaluation doc: after 40 applications,
group by channel and compare response rates. If Tier C generalist SWE produces
nothing after 40 tailored, referred applications, that is a real signal to
shift weight to A, B and D.

Rewriting the file would destroy the hand-entered columns, so this merges:
existing rows are preserved verbatim and only new ones are appended.
"""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path

from ..resumes import file_stem
from ..score import best_tier

COLUMNS = ["Company", "Role", "Tier", "Date applied", "Channel", "Referral (Y/N)",
           "Resume variant", "OA status", "Interview status", "Outcome",
           "URL", "Job ID"]

# Columns the human owns - never overwritten once written.
HUMAN = {"Date applied", "Referral (Y/N)", "OA status", "Interview status", "Outcome"}


def _channel(sources_json: str | None) -> str:
    """Which channel actually found this - the thing the analysis groups by."""
    try:
        srcs = json.loads(sources_json or "[]")
    except ValueError:
        return "unknown"
    kinds = {s.split(":")[0] for s in srcs}
    for preferred in ("greenhouse", "ashby", "lever", "workday", "workable",
                      "rippling", "eightfold", "oracle", "amazon", "usajobs"):
        if preferred in kinds:
            return f"ATS direct ({preferred})"
    if "yc" in kinds:
        return "YC Work at a Startup"
    if "tracker" in kinds:
        return "GitHub tracker"
    if "feed" in kinds:
        return "RSS feed"
    if "jobspy" in kinds:
        return "aggregator"
    return ", ".join(sorted(kinds)) or "unknown"


def _read_existing(path: Path) -> tuple[list[dict], set]:
    if not path.exists():
        return [], set()
    with open(path, newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    return rows, {r.get("Job ID") for r in rows if r.get("Job ID")}


def render(store, out_path: str | Path = "applications.csv",
           min_score: float = 0.55, statuses=("new", "queued", "applied"),
           include_backlog: bool = False) -> str:
    """Append postings worth tracking.

    Scope matches the brief on purpose: only postings that appeared since the
    database was seeded and cleared the apply bar with no knockouts. Without
    that, the first run appends every open requisition on 62 sources - 1,758
    rows, which is a dump rather than a tracker.
    """
    path = Path(out_path)
    existing, have = _read_existing(path)

    placeholders = ",".join("?" for _ in statuses)
    where = (f"status IN ({placeholders}) AND score >= ? "
             f"AND (knockouts IS NULL OR knockouts IN ('[]',''))")
    params = [*statuses, min_score]
    if not include_backlog:
        where += " AND first_seen > ?"
        params.append(int(store.get_meta("seeded_at") or 0))

    rows = store.query(where, tuple(params), order="score DESC", limit=500)

    added = 0
    for r in rows:
        if r["id"] in have:
            continue
        existing.append({
            "Company": r["company"],
            "Role": r["title"],
            "Tier": best_tier(r["tier"]),
            "Date applied": "",
            "Channel": _channel(r["sources"]),
            "Referral (Y/N)": "",
            "Resume variant": file_stem(r["variant"], r["title"]),
            "OA status": "",
            "Interview status": "",
            "Outcome": "",
            "URL": r["url"],
            "Job ID": r["id"],
        })
        added += 1

    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        for row in existing:
            w.writerow({c: row.get(c, "") for c in COLUMNS})

    return f"{path}: {added} added, {len(existing)} total"


def summarize(store, path: str | Path = "applications.csv") -> str:
    """Response rate by channel - the analysis the evaluation doc asks for."""
    p = Path(path)
    if not p.exists():
        return "No applications.csv yet."
    with open(p, newline="", encoding="utf-8") as fh:
        rows = [r for r in csv.DictReader(fh) if r.get("Date applied")]
    if not rows:
        return ("applications.csv has no rows with a Date applied yet - fill "
                "that column in as you apply and this becomes the feedback loop.")

    by_channel: dict[str, list] = {}
    for r in rows:
        by_channel.setdefault(r.get("Channel", "unknown"), []).append(r)

    L = [f"Applications logged: {len(rows)}", ""]
    if len(rows) < 40:
        L.append(f"({40 - len(rows)} more before the channel comparison means "
                 f"much - the evaluation doc suggests reviewing at 40.)")
        L.append("")
    L.append(f"{'Channel':28s} {'sent':>5s} {'OA':>4s} {'itv':>4s}  rate")
    for channel, items in sorted(by_channel.items(), key=lambda kv: -len(kv[1])):
        oa = sum(1 for r in items if r.get("OA status", "").strip())
        itv = sum(1 for r in items if r.get("Interview status", "").strip())
        rate = (oa + itv) / len(items) * 100 if items else 0
        L.append(f"{channel[:28]:28s} {len(items):5d} {oa:4d} {itv:4d}  {rate:4.0f}%")

    referred = [r for r in rows if r.get("Referral (Y/N)", "").upper().startswith("Y")]
    if referred:
        r_oa = sum(1 for r in referred if r.get("OA status", "").strip())
        L += ["", f"With a referral: {len(referred)} sent, {r_oa} advanced "
                  f"({r_oa/len(referred)*100:.0f}%)"]
    L.append("")
    L.append(f"Generated {datetime.now():%Y-%m-%d}")
    return "\n".join(L)
