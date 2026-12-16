"""daily_brief.md - the only thing to read each morning."""
from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

from .. import rank, settings, tag
from ..resumes import file_stem
from ..score import FRESH_72H, best_tier, is_infra_role
from ..store import TODAY_WHERE, today_args

VARIANT_FILE = {
    "SWE": "Resume", "SEC": "Resume_Security", "AII": "Resume_AI", "SRE": "Resume", "DCH": "Resume",
}

APPLY_THRESHOLD = 0.55
APPLY_LIMIT = 60
OFFCYCLE_LIMIT = 25
CAMPUS_LIMIT = 25


def _age(seconds: int) -> str:
    if seconds < 3600:
        return f"{seconds // 60}m old"
    if seconds < 86400:
        return f"{seconds // 3600}h old"
    return f"{seconds // 86400}d old"


def _assessments_section(store, now: int) -> list[str]:
    """Assessments still to do, above everything else: an unfinished test is a deadline, a new posting is not."""
    try:
        from .. import assessments
        items = [i for i in assessments.build(store, now)["items"]
                 if i["status"] in assessments.ACTIVE]
    except Exception:  # noqa: BLE001 - no mail archive yet, or none configured
        return []
    if not items:
        return []
    L = ["## Assessments to do", ""]
    for i in items:
        asked = (now - i["invited_at"]) // 86400
        if i["due_at"] is None:
            when = f"no deadline stated, asked {asked}d ago" + (
                "; the company sent a reminder, so it is still open"
                if i["status"] == "open" else "; open the link and check")
        elif i["due_source"] == "target":
            # No deadline in the email: a target, never "passed" as if it were one.
            due = datetime.fromtimestamp(i["due_at"]).strftime("%a %b %d %H:%M")
            when = (f"no deadline stated; aim to finish by {due}" if i["due_at"] > now
                    else f"no deadline stated, asked {asked}d ago; past your target - open the link and check")
        else:
            due = datetime.fromtimestamp(i["due_at"]).strftime("%a %b %d %H:%M")
            if i["due_at"] > now:
                when = f"due {due}" + (" (platform default)" if i["due_source"] != "stated" else "")
            else:
                when = ("deadline passed" if i["due_source"] == "stated"
                        else "platform default window passed - open the link and check")
        what = ", ".join(x for x in (" / ".join(i["platforms"]), " + ".join(i["type_labels"])) if x)
        L.append(f"- **{i['company']}** - {what} - {when}")
    return L + [""]


def _followups_section(store, now: int) -> list[str]:
    try:
        from .. import followups
        items = [i for i in followups.build(store, now)["items"] if i["status"] == followups.OPEN]
    except Exception:  # noqa: BLE001 - no mail archive yet, or none configured
        return []
    if not items:
        return []
    L = ["## To do", ""]
    for i in items[:15]:
        when = datetime.fromtimestamp(i["last_at"]).strftime("%a %b %d") if i["last_at"] else "undated"
        L.append(f"- **{i['company']}** - {i['subject']}" + (f" ({i['role']})" if i["role"] else "")
                 + f" - {when}" + (", in your spam folder" if i["spam"] else ""))
    if len(items) > 15:
        L.append(f"- and {len(items) - 15} more in the Mail tab")
    return L + [""]


REACH_IN_BRIEF = 5


def _week_section(store, now: int) -> list[str]:
    """The week in the three things that lead to an interview, above the postings."""
    try:
        from .. import assessments, people
        week = people.weekly(store, now)
        a = assessments.build(store, now)["stats"]
        due = people.follow_ups(store, now)
        reach = people.reach_out_first(store, limit=REACH_IN_BRIEF, now=now)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        return []
    L = ["## This week", "",
         f"- Outreach: {week['sent']} sent, {week['replies']} replies, {week['referred']} referrals "
         f"({week['people']} people saved)",
         f"- Timed practice: {a.get('practice_week', 0)} sets",
         f"- Assessments so far: {a.get('taken', 0)} taken, {a.get('passed', 0)} moved forward, "
         f"{a.get('failed', 0)} not moved forward, {a.get('missed', 0)} missed, {a.get('rejected_first', 0)} rejected first, "
         f"{a.get('not_taken', 0)} not taken", ""]
    if due:
        L += ["### Follow-ups due", ""]
        L += [f"- **{d['name']}**" + (f" ({d['company']})" if d["company"] else "")
              + f" - note sent {d['days']}d ago, no reply logged" for d in due[:8]]
        L.append("")
    if reach:
        L += ["### Reach out first", "",
              "Write to someone at these before applying; the People tab has the searches and a drafted note.", ""]
        for r in reach:
            who = (", ".join(p["name"] for p in r["people"][:3]) if r["people"] else "nobody saved yet")
            said = f" - {r['outreach']['label'].lower()}" if r.get("outreach") else ""
            L.append(f"- **{r['company']}** - {r['title']} - {who}{said}")
        L.append("")
    return L


def _offcycle_section(store, now: int) -> list[str]:
    """Co-ops and Winter/Spring 2027 internships, ranked by fit rather than age. Their hiring runs on a season, so a
    req first seen in October is still the one to apply to in November. See offcycle.py."""
    try:
        from ..offcycle import candidates
        items = candidates(store, limit=OFFCYCLE_LIMIT)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        return []
    L = ["## Co-ops and off-cycle internships", "",
         f"Open co-ops and Winter/Spring internships a {settings.graduation_text()} graduate can still "
         "do, ranked by fit with no 72-hour rule: spring co-ops post in September and "
         "October and close by December. Not applied, no knockouts.", ""]
    if not items:
        return L + ["_(none open)_", ""]
    for c in items:
        r = c["row"]
        loc = r["location"] or "location not stated"
        if len(loc) > 60:
            loc = loc[:57] + "..."
        L.append(f"- [ ] **{r['company']}** - {r['title']}")
        L.append(f"      {c['term']}  |  {loc}  |  fit {c['fit']:.2f}  |  "
                 f"tier {best_tier(r['tier'])}  |  {_age(now - r['first_seen'])}")
        L.append(f"      {r['url']}")
    return L + [""]


def _campus_section(store, now: int) -> list[str]:
    """Early-career roles at quant and trading firms, ranked by fit rather than age. Campus reqs go up in July and
    August and stay open for months. See campus.py."""
    try:
        from ..campus import candidates
        items = candidates(store, limit=CAMPUS_LIMIT)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        return []
    L = ["## Trading-firm campus roles", "",
         "Open new-grad and internship roles at quant and trading firms (tier E), ranked "
         "by fit with no 72-hour rule: their campus reqs go up in July and August and "
         "stay open for months. Not applied, no knockouts; quant researcher and trader "
         "titles are left out. Most open with a timed online test, and HRT and Wolverine "
         "bar AI help during it.", ""]
    if not items:
        return L + ["_(none open)_", ""]
    for c in items:
        r = c["row"]
        loc = r["location"] or "location not stated"
        if len(loc) > 60:
            loc = loc[:57] + "..."
        L.append(f"- [ ] **{r['company']}** - {r['title']}")
        # "C,E" ties at 0.20 and best_tier would print C; here the firm is the point.
        tier = "E" if "E" in (r["tier"] or "").split(",") else best_tier(r["tier"])
        L.append(f"      {c['kind']}  |  {loc}  |  fit {c['fit']:.2f}  |  "
                 f"tier {tier}  |  {_age(now - r['first_seen'])}")
        L.append(f"      {r['url']}")
    return L + [""]


FINANCE_LIMIT = 30
LOCAL_LIMIT = 30
ROBOTICS_LIMIT = 20


def _fit_items(items, now: int) -> list[str]:
    L = []
    for c in items:
        r = c["row"]
        loc = r["location"] or "location not stated"
        if len(loc) > 60:
            loc = loc[:57] + "..."
        L.append(f"- [ ] **{r['company']}** - {r['title']}")
        L.append(f"      {c['kind']}  |  {c['family']}  |  {loc}  |  fit {c['fit']:.2f}  |  "
                 f"tier {best_tier(r['tier'])}  |  {_age(now - r['first_seen'])}")
        L.append(f"      {r['url']}")
    return L


def _local_section(store, now: int) -> list[str]:
    from .. import area
    if not area.enabled():
        return []
    try:
        from ..campus import local_candidates
        items = local_candidates(store, limit=LOCAL_LIMIT)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        return []
    L = [f"## {area.name()} roles", "",
         "Open technical roles in your home area, ranked by fit with no 72-hour rule. Entry-level roles first, then "
         "roles whose title states no level (read the JD for years and clearance). Not applied, no knockouts.", ""]
    if not items:
        return L + ["_(none open)_", ""]
    return L + _fit_items(items, now) + [""]


def _robotics_section(store, now: int) -> list[str]:
    """Early-career robotics and autonomy roles, ranked by fit with no 72-hour rule. See campus.robotics_candidates."""
    try:
        from ..campus import robotics_candidates
        items = robotics_candidates(store, limit=ROBOTICS_LIMIT)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        return []
    L = ["## Robotics and autonomy roles", "",
         "Open new-grad and internship roles at robotics and autonomy companies (registry "
         "`sector: robotics`) and robotics, perception, GNC and controls roles anywhere, "
         "ranked by fit with no 72-hour rule. Hardware roles list last.", ""]
    if not items:
        return L + ["_(none open)_", ""]
    return L + _fit_items(items, now) + [""]


def _finance_section(store, now: int) -> list[str]:
    """Early-career software, security, data and infrastructure roles at banks, fintechs and crypto firms, ranked by
    fit rather than age. Bank programs post months ahead and stay open. See campus.finance_candidates."""
    try:
        from ..campus import finance_candidates
        items = finance_candidates(store, limit=FINANCE_LIMIT)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        return []
    L = ["## Finance, fintech and crypto roles", "",
         "Open new-grad and internship roles at banks, payment networks, fintechs and "
         "crypto firms, ranked by fit with no 72-hour rule: bank programs post months "
         "ahead and stay open. Not applied, no knockouts; quant research and trader "
         "titles are left out, and a bank's mid-level Associate rank is not counted as "
         "entry level. Most banks open with a HackerRank or CodeSignal test, then a "
         "recorded video interview and a final round.", ""]
    if not items:
        return L + ["_(none open)_", ""]
    for c in items:
        r = c["row"]
        loc = r["location"] or "location not stated"
        if len(loc) > 60:
            loc = loc[:57] + "..."
        L.append(f"- [ ] **{r['company']}** - {r['title']}")
        L.append(f"      {c['kind']}  |  {c['family']}  |  {loc}  |  fit {c['fit']:.2f}  |  "
                 f"tier {best_tier(r['tier'])}  |  {_age(now - r['first_seen'])}")
        L.append(f"      {r['url']}")
    return L + [""]


def _row(r, now: int, verbose: bool = True, new_board: bool = False) -> list[str]:
    age = _age(now - r["first_seen"])
    if new_board:
        # First harvest of a board added this week: the age is when we found
        # the posting, not when the company posted it.
        age += "  |  NEW BOARD"
    tier = best_tier(r["tier"])
    variant = r["variant"] or "SWE"
    loc = r["location"] or "location not stated"
    if len(loc) > 70:
        loc = loc[:67] + "..."
    lines = [f"- [ ] **{r['company']}** - {r['title']}",
             f"      {loc}  |  {age}"]
    if verbose:
        lines.append(
            f"      variant: {file_stem(variant, r['title'])}  |  "
            f"tier {tier}  |  score {r['score']:.2f}")
        kos = json.loads(r["knockouts"] or "[]")
        if kos:
            lines.append(f"      KNOCKOUT: {', '.join(kos)}")

        mirror = json.loads(r["mirror_terms"] or "[]")[:tag.MAX_MIRROR]
        add = [m for m in mirror if m["action"] == "add"]
        present = [m for m in mirror if m["action"] == "present"]
        if add:
            lines.append("      you have these, and it asks for them (one resume now: nothing to rewrite):")
            for m in add:
                flag = " [cert-backed: be ready to discuss it]" if m["status"] == "cert" else ""
                lines.append(f"        + \"{m['jd_phrase']}\"{flag}")
                if m["evidence"]:
                    lines.append(f"          backed by: {m['evidence']}")
        if present:
            lines.append("      already on the page: "
                         + ", ".join(f'"{m["jd_phrase"]}"' for m in present))

        gaps = json.loads(r["gaps"] or "[]")[:tag.MAX_GAPS]
        if gaps:
            asks = [g for g in gaps if g["kind"] == "ask_owner"]
            skips = [g for g in gaps if g["kind"] != "ask_owner"]
            if skips:
                lines.append("      SKIP (asked for, not in the fact base - do not add): "
                             + ", ".join(f'"{g["jd_phrase"]}"' for g in skips))
            for g in asks:
                lines.append(f"      ASK YOURSELF: {g['note']}")
        elif not mirror and not (r["description"] or ""):
            lines.append("      (no JD text retrieved - open the posting to build the "
                         "mirror table by hand)")

        lines.append(f"      {r['url']}")
        lines.append("      [ ] 90-second alumni check on LinkedIn before writing anything")
    else:
        lines.append(f"      {variant} | tier {tier} | {r['url']}")
    return lines


def render(store, out_path: str | Path = "daily_brief.md", now: int | None = None) -> str:
    now = now or int(time.time())
    seeded_at = int(store.get_meta("seeded_at") or 0)

    # Anything first seen at or before the seed run is pre-existing inventory,
    # not news. Without this the first brief lists every open req on 42 boards.
    fresh_cut = max(seeded_at, now - FRESH_72H)

    # Same rule as the web UI's "Apply today", including the week of grace for a newly added board's first harvest
    # (see store.TODAY_WHERE).
    cleared = store.query(
        TODAY_WHERE, today_args(fresh_cut, APPLY_THRESHOLD, now),
        order="score DESC, first_seen DESC", limit=5000)
    apply_now, held = rank.pick(cleared, APPLY_LIMIT)
    apply_ids = {r["id"] for r in apply_now}
    apply_total = len(cleared)
    capped = apply_total > len(apply_now)
    new_boards = store.new_board_sources(now)

    def _is_new_board(r) -> bool:
        return bool(r["backlog"]) and r["source"] in new_boards

    watch = [r for r in store.query(
        "status='new' AND score >= ? AND first_seen > ?",
        (0.30, now - 7 * 86400), order="score DESC", limit=80) if r["id"] not in apply_ids]

    closed = store.query(
        "status='closed' AND last_seen > ?", (now - 86400,),
        order="last_seen DESC", limit=25)

    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    to_apply = f"{len(apply_now)} of {apply_total}" if capped else str(len(apply_now))
    L = [f"# {today}  |  {to_apply} to apply  |  {len(watch)} watchlist", ""]

    if not store.is_seeded:
        L += ["> First run - the database was empty, so everything looks new.",
              "> Seed once with `python -m jobfinder poll --seed` and ignore day one.", ""]

    L += _followups_section(store, now)
    L += _assessments_section(store, now)
    L += _week_section(store, now)

    try:   # employers with a saved contact rank a little higher (rank.CONTACTS)
        from .. import people as _people
        _people.refresh_rank(store)
    except Exception:  # noqa: BLE001
        pass
    L += ["## Apply today", ""]
    if apply_now:
        L.append(f"Under 72h since first seen, score >= {APPLY_THRESHOLD}, no knockouts.")
        if capped:
            L.append(f"Showing the best {len(apply_now)} of {apply_total} that cleared the bar. "
                     "The web UI's Apply today tab lists more, and the co-op and trading-firm "
                     "sections below rank by fit with no age cut.")
        L.append("Within a score: postings whose JD was read come first, then the ones "
                 f"the resume covers best. At most {rank.PER_COMPANY} per employer, "
                 "one per requisition.")
        if held:
            top = ", ".join(f"{c} {n}" for c, n in held.most_common(8))
            more = len(held) - 8
            L.append(f"Held back by the per-employer cap (in the web tab): {top}"
                     + (f", and {more} more employers" if more > 0 else "") + ".")
        if any(_is_new_board(r) for r in apply_now):
            L.append("NEW BOARD marks a board added this week: the posting was "
                     "already open when it was first harvested, so its age is "
                     "when we found it, not when the company posted it.")
        L.append("")
        for r in apply_now:
            L += _row(r, now, new_board=_is_new_board(r)) + [""]
    else:
        L += ["Nothing new cleared the bar. That is a normal weekday result -",
              "the ATS pollers run every 6 hours, so check again this evening.", ""]

    L += _offcycle_section(store, now)
    L += _campus_section(store, now)
    L += _finance_section(store, now)
    L += _local_section(store, now)
    L += _robotics_section(store, now)

    L += ["## Watchlist", "", "Scored well but older than 72h, or below the apply bar.", ""]
    for r in watch[:25]:
        L += _row(r, now, verbose=False)
    if not watch:
        L.append("_(empty)_")
    L.append("")

    # Data center, server and cloud roles, listed on their own whatever their rank - technician and support titles
    # rarely top a list built around software engineering.
    shown = apply_ids | {r["id"] for r in watch[:25]}
    infra = [r for r in store.query(
        "status='new' AND score >= ? AND first_seen > ? "
        "AND (knockouts IS NULL OR knockouts IN ('[]',''))",
        (0.10, now - 7 * 86400), order="score DESC", limit=400)
        if r["id"] not in shown and is_infra_role(r["title"])][:25]
    L += ["## Data center, server and cloud", "",
          "Infrastructure roles first seen this week that are not already listed above.", ""]
    for r in infra:
        L += _row(r, now, verbose=False)
    if not infra:
        L.append("_(none this week)_")
    L.append("")

    # Browser-tier portals that changed since the last brief. changedetection
    # reports "this page is different", not a parsed requisition, so this is a
    # prompt to go look - never a fabricated posting.
    try:
        from ..watches import recent_events
        events = recent_events(store, now - 86400)
    except Exception:  # noqa: BLE001 - the brief must render regardless
        events = []
    if events:
        L += ["## New links on portals with no API", "",
              "These anchors appeared on watched careers pages in the last 24h. "
              "They are the page's own links, not parsed requisitions - open "
              "them to see what they actually are.", ""]
        for e in events:
            L.append(f"**{e['name']}** - {e['url']}")
            try:
                items = json.loads(e["diff"] or "[]")
            except ValueError:
                items = []
            for item in items[:12]:
                L.append(f"- [ ] {item.get('text', '(no text)')}")
                L.append(f"      {item.get('url', '')}")
            if len(items) > 12:
                L.append(f"- _...and {len(items) - 12} more_")
            L.append("")

    if closed:
        L += ["## Closed since yesterday", "",
              "These vanished from their ATS board - the req filled or was pulled.", ""]
        for r in closed:
            L.append(f"- ~~{r['company']} - {r['title']}~~")
        L.append("")

    counts = store.counts()
    L += ["---", "",
          f"_Tracking {sum(counts.values())} postings: "
          + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) + "._", ""]

    text = "\n".join(L)
    Path(out_path).write_text(text, encoding="utf-8")

    # daily_brief.md is the convenient "latest" copy and is overwritten on every
    # render. Archive a timestamped copy alongside it so the record actually
    # survives - otherwise yesterday's brief is simply gone.
    # Date only, so several scans in a day overwrite one archive rather than
    # leaving orphans the snapshot index does not point at - record_brief
    # already replaces the same day's row.
    stamp = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    archived = Path(out_path)
    try:
        archive_dir = Path(out_path).resolve().parent / "briefs"
        archive_dir.mkdir(exist_ok=True)
        archived = archive_dir / f"{stamp}.md"
        archived.write_text(text, encoding="utf-8")
    except OSError:
        pass

    # Snapshot which postings this brief covered. The file above is the record
    # and is never edited again; the UI reads this index to show the same set as
    # cards you can accept or deny, keeping those decisions in the database.
    try:
        store.record_brief(
            str(archived), today,
            [r["id"] for r in apply_now] + [r["id"] for r in watch],
            {"apply": len(apply_now), "watchlist": len(watch)})
    except Exception:  # noqa: BLE001 - the brief file matters more than its index
        pass
    return text
