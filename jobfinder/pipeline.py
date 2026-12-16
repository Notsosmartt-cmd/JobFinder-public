"""Every application submitted, with the emails that answered it.

One record per posting marked applied (`jobs.status = 'applied'`), joined to the
employer emails the mail scan linked to it (`email_events.matched_job_id`).
From those records:

- `export` writes exports/applications_submitted.csv, a copy of every linked
email as a text file under exports/emails/, and exports/unlinked_emails.csv
for job emails that point at no application (so nothing is lost when the
matcher misses);
- `flows` turns them into Sankey flows (Applied -> Acknowledged ->
Assessment -> Interview -> Offer, ending Rejected, Still in process, Waiting
or No news), drawn live in the web UI's Pipeline tab and written as
SankeyMATIC text by `sankeymatic`;
- `stats` measures how well emails and applications line up."""
from __future__ import annotations

import csv
import re
import time
from collections import Counter
from pathlib import Path

JOB_KINDS = ("applied", "assessment", "interview", "offer", "rejected", "followup")
# A posting applied to this recently with no reply yet is waiting, not ignored.
REPLY_WINDOW_DAYS = 14
EXPORT_DIR = "exports"

HOW_BOT, HOW_HAND, HOW_MAIL = "Bot", "By hand", "From email"
# What `breakdown` can group applications by.
BY = ("how", "family", "tier", "focus", "resume", "revision", "contact")
NOT_RECORDED = "(not recorded)"
FAMILY_UNKNOWN = "Known only from email (title unknown)"
# Node names, in the order a posting passes them.
APPLIED, ACK, ASSESS, INTERVIEW, OFFER = "Applied", "Acknowledged", "Assessment", "Interview", "Offer"
REJECTED, IN_PROCESS, WAITING, NO_REPLY = "Rejected", "Still in process", "Waiting (<2 weeks)", "No news (2+ weeks)"
_STAGE_OF = {"applied": ACK, "assessment": ASSESS, "interview": INTERVIEW, "offer": OFFER}
_STAGE_ORDER = [ACK, ASSESS, INTERVIEW, OFFER]


def _day(ts) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""


def _cols(store, table: str) -> set:
    return {r[1] for r in store.db.execute(f"PRAGMA table_info({table})")}


def records(store, now: float | None = None) -> list[dict]:
    """One dict per applied posting, newest application first."""
    now = now or time.time()
    db = store.db
    from . import focus, rank, score
    from .normalize import norm_company
    cols = _cols(store, "fill_runs")
    has_resume, has_rev = "resume" in cols, "resume_rev" in cols
    bot: dict[str, str] = {}
    # Which revision of the page went, and when, to infer it before that.
    bot_rev: dict[str, str] = {}
    bot_at: dict[str, int] = {}
    for jid, resume, at, rev in db.execute(
            f"SELECT job_id, {'resume' if has_resume else 'NULL'}, at, {'resume_rev' if has_rev else 'NULL'} "
            "FROM fill_runs WHERE outcome='submitted' ORDER BY at") if cols else ():     # no table before the bot's first run
        bot[jid] = resume or bot.get(jid) or ""
        bot_rev[jid], bot_at[jid] = rev or "", at
    from . import resume_history
    try:
        archive = resume_history.read_index()
    except Exception:  # noqa: BLE001 - an unreadable archive index only loses the inferred revisions
        archive = []
    contacts: set = set()
    if _cols(store, "people"):
        contacts = {r[0] for r in db.execute("SELECT DISTINCT company_norm FROM people WHERE company_norm IS NOT NULL")}
    from .mail import ensure_schema as mail_tables
    mail_tables(store)                       # a new database has no mail yet
    mails: dict[str, list] = {}
    for row in db.execute(
            "SELECT id, matched_job_id, kind, received_at, from_addr, subject FROM email_events "
            "WHERE matched_job_id IS NOT NULL ORDER BY received_at"):
        mails.setdefault(row[1], []).append(
            {"id": row[0], "kind": row[2], "at": row[3], "from": row[4] or "", "subject": row[5] or ""})
    out = []
    for jid, company, title, location, url, source, applied_at, first_seen, tier, desc_head in db.execute(
            "SELECT id, company, title, location, url, source, applied_at, first_seen, tier, "
            "substr(description, 1, 8000) FROM jobs "
            "WHERE status='applied' ORDER BY COALESCE(applied_at, first_seen) DESC"):
        applied = applied_at or first_seen
        row = {"company": company, "title": title, "location": location, "url": url, "tier": tier,
               "description": desc_head}
        segs = focus.segments(row)
        how = HOW_MAIL if source == "mail" else HOW_BOT if jid in bot else HOW_HAND
        emails = [m for m in mails.get(jid, []) if m["kind"] in JOB_KINDS]
        kinds = {m["kind"] for m in emails}
        reached = [s for s in _STAGE_ORDER if any(_STAGE_OF.get(k) == s for k in kinds)]
        if "rejected" in kinds:
            outcome = REJECTED
        elif OFFER in reached:
            outcome = OFFER
        elif kinds - {"applied"}:
            # "Thanks for applying" is sent by a machine: an application with nothing else is waiting or has had no
            # news.
            outcome = IN_PROCESS
        elif applied and now - applied < REPLY_WINDOW_DAYS * 86400:
            outcome = WAITING
        else:
            outcome = NO_REPLY
        # The first employer email after the application; a "from email"
        # placeholder dates its application from that email, so it has none.
        replies = [m["at"] for m in emails if m["at"] and applied and m["at"] >= applied]
        first = min(replies) if replies and how != HOW_MAIL else None
        rev, rev_how = bot_rev.get(jid, ""), "recorded" if bot_rev.get(jid) else ""
        if jid in bot and not rev:
            rev = resume_history.revision_at(archive, resume_history.version_of(bot[jid]), bot_at.get(jid))
            rev_how = "inferred" if rev else "unknown"
        out.append({
            "resume_rev": rev, "resume_rev_how": rev_how,
            "job_id": jid, "company": company or "", "title": title or "", "location": location or "",
            "url": url or "", "how": how, "resume": bot.get(jid, ""), "applied_at": applied,
            # An application known only from an employer's email has a placeholder title ("Application (from
            # email)"), which reads as no kind of engineering; say what it is instead.
            "family": (FAMILY_UNKNOWN if how == HOW_MAIL and focus.family(row) == "non_tech"
                       else score.FAMILY_LABEL.get(focus.family(row), "Other technical")),
            "tier": (tier or "").strip() or "(no tier)",
            "focus": focus.LABEL[segs[0]] if segs else "No focus segment",
            "contact": norm_company(rank.employer(company)) in contacts,
            "emails": emails, "stages": reached, "outcome": outcome,
            "first_reply_days": round((first - applied) / 86400, 1) if first else None,
            "rejected_days": _days_to(emails, "rejected", applied) if how != HOW_MAIL else None,
        })
    return _place_rejections(out)


def _place_rejections(recs: list[dict]) -> list[dict]:
    """An email-only placeholder that holds nothing but rejections is not another application. Those are the rejections
    that say "your application" to an employer with several, so no rule can tell which one they answer
    (applications.rejection_matches takes the ones that can be told). Each turns down the oldest application at that
    employer still open when it came, which keeps the counts true; a placeholder left with none is dropped."""
    from . import rank
    from .normalize import norm_company

    def employer(rec):
        return norm_company(rank.employer(rec["company"]))

    still_open: dict[str, list] = {}
    for r in recs:
        if r["how"] != HOW_MAIL and r["outcome"] not in (REJECTED, OFFER) and employer(r):
            still_open.setdefault(employer(r), []).append(r)
    for waiting in still_open.values():
        waiting.sort(key=lambda r: r["applied_at"] or 0)
    counted = set()
    for r in recs:
        if r["how"] != HOW_MAIL or not r["emails"] or any(m["kind"] != "rejected" for m in r["emails"]):
            continue
        waiting = still_open.get(employer(r)) or []
        left = []
        for m in r["emails"]:
            turned = next((a for a in waiting if not (m["at"] and a["applied_at"]) or a["applied_at"] <= m["at"]), None)
            if turned is None:
                left.append(m)
            else:
                waiting.remove(turned)
                turned["outcome"] = REJECTED
        if not left:
            counted.add(r["job_id"])
    return [r for r in recs if r["job_id"] not in counted]


def _days_to(emails: list[dict], kind: str, applied) -> float | None:
    ats = [m["at"] for m in emails if m["kind"] == kind and m["at"] and applied and m["at"] >= applied]
    return round((min(ats) - applied) / 86400, 1) if ats else None


def _median(xs: list) -> float | None:
    xs = sorted(x for x in xs if x is not None)
    return xs[len(xs) // 2] if xs else None


def path_of(rec: dict) -> list[str]:
    """The nodes one application passes through, Applied first."""
    nodes = [APPLIED] + rec["stages"]
    if rec["outcome"] != OFFER:
        nodes.append(rec["outcome"])
    return nodes


def flows(recs: list[dict], split_how: bool = False) -> list[tuple[str, int, str]]:
    """(source, count, target) for every link, largest first within a source.

    `split_how` puts Bot / By hand / From email between Applied and the rest."""
    c: Counter = Counter()
    for r in recs:
        nodes = path_of(r)
        if split_how:
            nodes = [APPLIED, r["how"]] + nodes[1:]
        for a, b in zip(nodes, nodes[1:]):
            c[(a, b)] += 1
    order = [APPLIED, HOW_BOT, HOW_HAND, HOW_MAIL, ACK, ASSESS, INTERVIEW, OFFER]
    rank = {n: i for i, n in enumerate(order)}
    return sorted(((a, n, b) for (a, b), n in c.items()),
                  key=lambda f: (rank.get(f[0], 99), -f[1]))


def filtered(recs: list[dict], how: str | None = None, days: int | None = None,
             now: float | None = None) -> list[dict]:
    now = now or time.time()
    if how:
        recs = [r for r in recs if r["how"].lower() == how.lower()]
    if days:
        recs = [r for r in recs if r["applied_at"] and now - r["applied_at"] <= days * 86400]
    return recs


# The colours the Pipeline tab draws (Tableau 10), so SankeyMATIC shows the same picture.
COLORS = {APPLIED: "#b4aba5", HOW_BOT: "#8b5cf6", HOW_HAND: "#4e79a7", HOW_MAIL: "#76b7b2",
          ACK: "#4e79a7", ASSESS: "#76b7b2", INTERVIEW: "#edc948", OFFER: "#59a14f",
          IN_PROCESS: "#a0cbe8", WAITING: "#f28e2b", NO_REPLY: "#bab0ac", REJECTED: "#e15759"}
# SankeyMATIC's own settings syntax, as its job-search sample writes it: flows take their target's colour, and every
# outcome lines up in the last column.
SANKEYMATIC_SETTINGS = ("size w 1000\n  h 600\nnode w 25\n  spacing 40\n  border 0\n  theme b\n"
                        "flow curvature 0.5\n  inheritfrom target\n  opacity 0.45\n"
                        "layout justifyends Y\nlabelname size 18\nlabelvalue position above")


def sankeymatic(fl: list[tuple[str, int, str]], settings: bool = True) -> str:
    """The flows in SankeyMATIC's input format ("Applied [17] Acknowledged"),
    to paste at sankeymatic.com/build, then each node's colour and the display
    settings. Stage names and counts only: no company or role."""
    lines = [f"{a} [{n}] {b}" for a, n, b in fl]
    if settings and fl:
        names = dict.fromkeys(x for a, _, b in fl for x in (a, b))
        lines += [""] + [f":{n} {COLORS[n]}" for n in names if n in COLORS] + ["", SANKEYMATIC_SETTINGS]
    return "\n".join(lines)


def group_of(rec: dict, by: str) -> str:
    """The group one application falls in. A resume page is only known for the bot's applications."""
    if by == "resume":
        return rec["resume"] or (NOT_RECORDED if rec["how"] == HOW_BOT else f"{rec['how']} {NOT_RECORDED}")
    if by == "revision":
        if rec["how"] != HOW_BOT:
            return f"{rec['how']} {NOT_RECORDED}"
        page = (rec["resume"] or NOT_RECORDED).split(" (")[0]
        rev = rec.get("resume_rev") or "revision unknown"
        return f"{page} @ {rev}" + (" (inferred)" if rec.get("resume_rev_how") == "inferred" else "")
    if by == "contact":
        return "A saved contact at the employer" if rec["contact"] else "No contact"
    return str(rec.get(by) or "(none)")


def breakdown(recs: list[dict], by: str = "family") -> list[dict]:
    """Applications and how far each group got, largest group first. Every application is in exactly one group,
    so the `applications` column sums to len(recs). `replied` counts any employer email, an automatic
    acknowledgement included; `assessment`, `interview` and `offer` count applications that reached that stage."""
    if by not in BY:
        raise ValueError(f"group by one of: {', '.join(BY)}")
    groups: dict[str, dict] = {}
    for r in recs:
        name = group_of(r, by)
        g = groups.setdefault(name, {"group": name, "applications": 0, "replied": 0, "assessment": 0,
                                     "interview": 0, "offer": 0, "rejected": 0, "waiting": 0, "no_reply": 0})
        g["applications"] += 1
        g["replied"] += bool(r["emails"])
        g["assessment"] += ASSESS in r["stages"]
        g["interview"] += INTERVIEW in r["stages"]
        g["offer"] += OFFER in r["stages"]
        g["rejected"] += r["outcome"] == REJECTED
        g["waiting"] += r["outcome"] == WAITING
        g["no_reply"] += r["outcome"] == NO_REPLY
    return sorted(groups.values(), key=lambda g: (-g["applications"], g["group"]))


def stats(store, recs: list[dict] | None = None, now: float | None = None) -> dict:
    """How well applications and employer emails line up."""
    now = now or time.time()
    recs = recs if recs is not None else records(store, now)
    real = [r for r in recs if r["how"] != HOW_MAIL]
    old = [r for r in real if r["applied_at"] and now - r["applied_at"] >= REPLY_WINDOW_DAYS * 86400]
    by_how = {}
    for how in (HOW_BOT, HOW_HAND, HOW_MAIL):
        rs = [r for r in recs if r["how"] == how]
        by_how[how] = {"applications": len(rs), "with_email": sum(1 for r in rs if r["emails"])}
    applied_ids = {r["job_id"] for r in recs}
    linked = unlinked = elsewhere = 0
    for jid, in store.db.execute(
            "SELECT matched_job_id FROM email_events WHERE kind IN (%s)" % ",".join("?" * len(JOB_KINDS)),
            JOB_KINDS):
        if jid is None:
            unlinked += 1
        elif jid in applied_ids:
            linked += 1
        else:
            elsewhere += 1
    return {
        "applications": len(recs),
        "postings_applied": len(real),
        "with_email": sum(1 for r in real if r["emails"]),
        "older_than_window": len(old),
        "older_with_email": sum(1 for r in old if r["emails"]),
        "by_how": by_how,
        "job_emails": linked + unlinked + elsewhere,
        "emails_linked": linked,
        "emails_unlinked": unlinked,
        "emails_on_unapplied_posting": elsewhere,
        "median_days_to_reply": _median([r["first_reply_days"] for r in real]),
        "median_days_to_rejection": _median([r["rejected_days"] for r in real]),
        "outcomes": dict(Counter(r["outcome"] for r in recs)),
        "window_days": REPLY_WINDOW_DAYS,
    }


_SLUG = re.compile(r"[^A-Za-z0-9]+")


def _slug(text: str, n: int = 40) -> str:
    return _SLUG.sub("-", text or "").strip("-")[:n] or "unknown"


def _email_file(store, mail_dir: Path, email_id: str, company: str) -> str:
    """Write one email as text (headers, then body) and return its file name.
    An existing file is kept: the stored email does not change."""
    row = store.db.execute(
        "SELECT received_at, from_addr, subject, kind, body, snippet, links FROM email_events WHERE id=?",
        (email_id,)).fetchone()
    if row is None:
        return ""
    at, sender, subject, kind, body, snippet, links = row
    name = f"{_day(at) or 'undated'}_{_slug(company)}_{kind or 'email'}_{email_id[:10]}.txt"
    path = mail_dir / name
    if not path.exists():
        text = (f"From: {sender or ''}\nDate: {time.strftime('%Y-%m-%d %H:%M', time.localtime(at)) if at else ''}\n"
                f"Subject: {subject or ''}\nKind: {kind or ''}\nCompany: {company}\n\n"
                f"{body or snippet or ''}\n")
        if links:
            text += f"\nLinks:\n{links}\n"
        path.write_text(text, encoding="utf-8")
    return name


def _prune(mail_dir: Path, written: set) -> int:
    """Remove copies this export did not write (an email re-linked to another employer is saved under a new
    name), so the folder holds exactly the emails the two CSVs point to. Returns how many remain."""
    keep = {w.lower() for w in written}             # Windows: "ManTech_..." and "MANTECH_..." are one file
    for f in mail_dir.glob("*.txt"):
        if f.name.lower() not in keep:
            f.unlink()
    return sum(1 for _ in mail_dir.glob("*.txt"))


APP_COLUMNS = ["Company", "Role", "Location", "Applied on", "How", "Resume", "Furthest stage", "Outcome",
               "Emails", "First reply on", "Days to first reply", "Last email on", "Last email",
               "Email subjects", "Email files", "URL", "Job ID"]
UNLINKED_COLUMNS = ["Received", "Kind", "From", "Subject", "Linked posting", "Linked posting status",
                    "Email file", "Email ID"]


def export(store, root: str | Path = ".", now: float | None = None) -> dict:
    """Write the CSVs and the email copies under <root>/exports/. Returns the paths and counts."""
    now = now or time.time()
    out = Path(root) / EXPORT_DIR
    mail_dir = out / "emails"
    mail_dir.mkdir(parents=True, exist_ok=True)
    recs = records(store, now)
    written: set[str] = set()
    app_csv = out / "applications_submitted.csv"
    with app_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(APP_COLUMNS)
        for r in recs:
            files = [_email_file(store, mail_dir, m["id"], r["company"]) for m in r["emails"]]
            written.update(files)
            replies = [m for m in r["emails"] if m["at"]]
            first, last = (replies[0], replies[-1]) if replies else (None, None)
            w.writerow([
                r["company"], r["title"], r["location"], _day(r["applied_at"]), r["how"], r["resume"],
                r["stages"][-1] if r["stages"] else "", r["outcome"], len(r["emails"]),
                _day(first["at"]) if first else "", r["first_reply_days"] if r["first_reply_days"] is not None else "",
                _day(last["at"]) if last else "", last["kind"] if last else "",
                " | ".join(m["subject"] for m in r["emails"]),
                "; ".join(f"emails/{f}" for f in files if f), r["url"], r["job_id"]])
    applied_ids = {r["job_id"] for r in recs}
    un_csv = out / "unlinked_emails.csv"
    n_un = 0
    with un_csv.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(UNLINKED_COLUMNS)
        for eid, at, kind, sender, subject, jid, jcompany, jstatus in store.db.execute(
                "SELECT e.id, e.received_at, e.kind, e.from_addr, e.subject, e.matched_job_id, j.company, j.status "
                "FROM email_events e LEFT JOIN jobs j ON j.id = e.matched_job_id "
                "WHERE e.kind IN (%s) ORDER BY e.received_at DESC" % ",".join("?" * len(JOB_KINDS)), JOB_KINDS):
            if jid in applied_ids:
                continue
            f = _email_file(store, mail_dir, eid, jcompany or "unlinked")
            written.add(f)
            w.writerow([_day(at), kind, sender or "", subject or "", jcompany or "", jstatus or "",
                        f"emails/{f}" if f else "", eid])
            n_un += 1
    return {"applications_csv": str(app_csv), "unlinked_csv": str(un_csv), "email_dir": str(mail_dir),
            "applications": len(recs), "unlinked": n_un,
            "email_files": _prune(mail_dir, written)}


def data(store, params: dict | None = None) -> dict:
    """What the Pipeline tab draws: flows for the chosen filter, the
    SankeyMATIC text and the match statistics."""
    params = params or {}
    one = lambda k: (params.get(k) or [""])[0] if isinstance(params.get(k), list) else (params.get(k) or "")  # noqa: E731
    now = time.time()
    recs = records(store, now)
    how = one("how") or None
    days = int(one("days")) if one("days").isdigit() else None
    chosen = filtered(recs, how, days, now)
    fl = flows(chosen, split_how=one("split") == "1")
    by = one("by") if one("by") in BY else "family"
    return {"flows": [{"source": a, "value": n, "target": b} for a, n, b in fl],
            "sankeymatic": sankeymatic(fl), "count": len(chosen),
            "by": by, "by_options": list(BY), "breakdown": breakdown(chosen, by),
            "stats": stats(store, recs, now), "generated_at": int(now)}


KNOCKOUT_TOPICS = ("sponsorship", "work_authorization", "citizenship", "relocate", "location", "onsite", "office_choice",
                   "start_date", "graduation", "degree", "gpa", "years_experience", "clearance", "salary", "total_comp",
                   "relocation_assistance", "notice_period", "deadlines", "non_compete", "criminal", "age_18",
                   "government_employee", "previously_employed", "decided", "unknown")


def fast_rejections(store, within_days: float = 2.0, recs: list[dict] | None = None) -> list[dict]:
    """Applications rejected within `within_days` of being sent, newest first, each with the knockout-type answers
    recorded for it and the resume page sent."""
    recs = records(store) if recs is None else recs
    out = []
    for r in recs:
        days = r.get("rejected_days")
        if days is None or days > within_days or r["how"] == HOW_MAIL:
            continue
        answers = []
        try:
            run = store.db.execute("SELECT MAX(run_id) FROM application_answers WHERE job_id=? AND outcome='submitted'",
                                   (r["job_id"],)).fetchone()[0]
            if run is not None:
                answers = [{"topic": t, "label": (l or "")[:110], "value": v, "source": s} for t, l, v, s in store.db.execute(
                    f"SELECT topic, label, value, source FROM application_answers WHERE run_id=? AND topic IN "
                    f"({','.join('?' * len(KNOCKOUT_TOPICS))}) AND action IN ('fill', 'choose') ORDER BY id",
                    (run, *KNOCKOUT_TOPICS))]
        except Exception:  # noqa: BLE001
            answers = []
        out.append({"company": r["company"], "title": r["title"], "how": r["how"], "resume": r["resume"],
                    "family": r["family"], "days": days, "applied_at": r["applied_at"], "answers": answers})
    return out


def fast_rejection_lines(items: list[dict], limit: int = 40) -> list[str]:
    from collections import Counter
    lines = [f"{len(items)} application(s) rejected within the window"]
    pairs = Counter((a["topic"], str(a["value"])[:60]) for it in items for a in it["answers"])
    if pairs:
        lines.append("answers most often given before a fast rejection:")
        lines += [f"  {n:3}x  {t}: {v}" for (t, v), n in pairs.most_common(12)]
    for it in items[:limit]:
        lines.append(f"- {it['company']}: {it['title'][:70]}  ({it['how']}, rejected after {it['days']} d"
                     + (f", {it['resume']}" if it.get("resume") else "") + ")")
        for a in it["answers"][:12]:
            lines.append(f"    {a['topic']:20} {a['label'][:70]} -> {str(a['value'])[:60]}  [{a['source']}]")
    return lines
