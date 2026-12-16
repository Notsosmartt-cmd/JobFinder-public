"""Link archived hiring mail to a particular submission and reconcile its receipt."""
from __future__ import annotations

import re
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from uuid import uuid4

DAY = 86400
AUTO_EVENTS = ("applied", "assessment", "rejected", "interview", "offer", "followup")
RECEIPT_REASON = "Confirmed by a linked application receipt"
# Employers write a title their own way ("Software Engineer I" for "Software Engineer 1"), so an acknowledgement
# (run.acknowledged: most of the title's words, and the employer) counts without the exact title: for this long after
# the Submit when the mail matcher already filed it on the posting, and only this long when it was filed nowhere.
RECEIPT_AFTER = 3 * DAY
RECEIPT_UNFILED = 3600


def has_table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS submission_attempts (
        id TEXT PRIMARY KEY, job_id TEXT NOT NULL, url TEXT, submitted_at INTEGER NOT NULL,
        time_source TEXT NOT NULL, outcome TEXT NOT NULL, fill_run_id INTEGER UNIQUE)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_submission_job_time ON submission_attempts(job_id, submitted_at)")
    db.execute("""CREATE TABLE IF NOT EXISTS submission_mail (
        mail_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL REFERENCES submission_attempts(id),
        kind TEXT NOT NULL, evidence TEXT NOT NULL)""")
    db.execute("CREATE INDEX IF NOT EXISTS idx_submission_mail_attempt ON submission_mail(attempt_id, kind)")
    db.execute("CREATE TABLE IF NOT EXISTS submission_mail_detached (mail_id TEXT PRIMARY KEY)")
    db.execute("""CREATE TABLE IF NOT EXISTS submission_receipt_effects (
        job_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, queue_reason TEXT, queue_at INTEGER,
        previous_status TEXT, previous_applied_at INTEGER, applied_at INTEGER)""")


def is_detached(db, mail_id):
    return has_table(db, "submission_mail_detached") and db.execute(
        "SELECT 1 FROM submission_mail_detached WHERE mail_id=?", (mail_id,)).fetchone() is not None


def visible_links(db):
    """Exclude any link whose archive event or posting changed since reconciliation."""
    if not has_table(db, "submission_mail"):
        return {}
    return {row["mail_id"]: row["attempt_id"] for row in db.execute(
        "SELECT m.mail_id,m.attempt_id FROM submission_mail m JOIN submission_attempts a ON a.id=m.attempt_id "
        "JOIN email_events e ON e.id=m.mail_id AND e.kind=m.kind AND e.matched_job_id=a.job_id")}


def begin(db, job_id, url, at):
    ensure_schema(db)
    attempt_id = uuid4().hex
    db.execute("INSERT INTO submission_attempts VALUES (?, ?, ?, ?, 'submit_marker', 'unconfirmed', NULL)",
               (attempt_id, job_id, url, at))
    return attempt_id


def finish(db, attempt_id, outcome, fill_run_id=None):
    db.execute("UPDATE submission_attempts SET outcome=?, fill_run_id=COALESCE(?,fill_run_id) WHERE id=?",
               (outcome, fill_run_id, attempt_id))


def backfill(db):
    # A completion log supplies an upper bound, never an exact click time.
    if has_table(db, "fill_runs"):
        db.execute("""INSERT OR IGNORE INTO submission_attempts
            SELECT 'fill:' || f.id, f.job_id, f.url, f.at, 'recorded_finish', f.outcome, f.id
            FROM fill_runs f JOIN jobs j ON j.id=f.job_id
            WHERE f.at>0 AND f.outcome IN ('submitted','unconfirmed')""")
    if has_table(db, "apply_queue"):
        # Covers a legacy interrupted run without a terminal fill record.
        db.execute("""INSERT OR IGNORE INTO submission_attempts
            SELECT 'queue:' || q.job_id, q.job_id, q.url, q.updated_at, 'legacy_queue', 'unconfirmed', NULL
            FROM apply_queue q JOIN jobs j ON j.id=q.job_id WHERE q.state='unconfirmed'
              AND q.updated_at>0 AND NOT EXISTS (
                SELECT 1 FROM submission_attempts a WHERE a.job_id=q.job_id)""")


def _title(text):
    return " ".join(re.sub(r"\binternship\b", "intern", re.sub(r"[^\w]+", " ", (text or "").casefold())).split())


def _contains_title(text, title):
    return bool(len(title) >= 8 and f" {title} " in f" {text} ")


_LEVELS = {"i": 1, "1": 1, "ii": 2, "2": 2, "iii": 3, "3": 3, "iv": 4, "4": 4}


def _other_level(job_title, mail_title):
    """Both titles state a level and they share none: a receipt for Data Engineer I is not one for Data Engineer II."""
    a, b = ({_LEVELS[w] for w in _title(t).split() if w in _LEVELS} for t in (job_title, mail_title))
    return bool(a and b and not a & b)


def _match_events(db):
    from . import mail
    from .filler.run import acknowledged

    attempts = db.execute("""SELECT a.*, j.company, j.title FROM submission_attempts a
        JOIN jobs j ON j.id=a.job_id WHERE a.outcome IN ('submitted','unconfirmed')""").fetchall()
    by_job, by_req, by_title = defaultdict(list), defaultdict(set), defaultdict(set)
    for attempt in attempts:
        job_id = attempt["job_id"]
        by_job[job_id].append(attempt)
        by_title[_title(attempt["title"])].add(job_id)
        for token in mail.posting_ids(re.sub(r"[_/?=&]", " ", attempt["url"] or "")):
            by_req[token].add(job_id)

    chronological = sorted(attempts, key=lambda attempt: attempt["submitted_at"])
    timestamps = [attempt["submitted_at"] for attempt in chronological]
    existing = {r["mail_id"]: (r["attempt_id"], r["kind"], r["evidence"])
                for r in db.execute("SELECT * FROM submission_mail")}
    marks = ",".join("?" for _ in AUTO_EVENTS)
    events = db.execute(f"""SELECT e.*, j.source AS linked_source FROM email_events e
        LEFT JOIN jobs j ON j.id=e.matched_job_id WHERE e.kind IN ({marks}) AND e.received_at>0
        AND NOT EXISTS (SELECT 1 FROM submission_mail_detached d WHERE d.mail_id=e.id)""", AUTO_EVENTS)
    resolved = {}
    job_updates = []
    for event in events:
        body = event["body"] or event["snippet"] or ""
        text = (event["subject"] or "") + "\n" + body
        normalized = _title(text)
        title = _title(event["title_guess"])
        req_jobs = {job_id for token in mail.posting_ids(text) for job_id in by_req.get(token, ())}
        current = event["matched_job_id"] if event["linked_source"] != mail.PLACEHOLDER_SOURCE else None
        manual = event["match_status"] == "manual"
        unfiled = False
        named_req_jobs = {job_id for job_id in req_jobs if mail.employer_named(
            dict(by_job[job_id][0]), event["from_addr"], None, event["subject"], body)}
        if manual or current:
            candidates = {current} if current in by_job else set()
        else:
            candidates = named_req_jobs or by_title.get(title, set())
            if not candidates:
                start = bisect_left(timestamps, event["received_at"] - DAY)
                stop = bisect_right(timestamps, event["received_at"] + 900)
                candidates = {attempt["job_id"] for attempt in chronological[start:stop]
                              if _contains_title(normalized, _title(attempt["title"]))}
            if not candidates and event["kind"] == "applied":
                unfiled = True
                start = bisect_left(timestamps, event["received_at"] - RECEIPT_UNFILED)
                stop = bisect_right(timestamps, event["received_at"] + 900)
                candidates = {attempt["job_id"] for attempt in chronological[start:stop]}

        matches = []
        for job_id in candidates:
            job = dict(by_job[job_id][0])
            exact_title = _title(job["title"])
            title_match = bool(exact_title) and (title == exact_title or _contains_title(normalized, exact_title))
            if not manual and named_req_jobs and job_id not in named_req_jobs:
                continue
            if not manual and not mail.employer_named(job, event["from_addr"], None, event["subject"], body):
                continue
            evidence = ("manual" if manual else "requisition" if job_id in named_req_jobs
                        else "linked_title" if current and title_match else "recent_title" if title_match
                        else None if event["kind"] != "applied" else "receipt" if current
                        else "recent_receipt" if unfiled else None)
            if not evidence:
                continue
            if evidence in ("receipt", "recent_receipt") and _other_level(job["title"], event["title_guess"]):
                continue
            # A link made while the email was filed nowhere keeps its short window once the email sits on the posting.
            previous = existing.get(event["id"])
            if previous and (evidence, previous[2]) in (("linked_title", "recent_title"), ("receipt", "recent_receipt")):
                evidence = previous[2]
            if event["kind"] == "applied":
                msg = mail.ParsedMail(uid=0, mailbox=event["mailbox"], message_id=event["message_id"],
                                      from_addr=event["from_addr"] or "", from_name="",
                                      subject=event["subject"] or "", received_at=event["received_at"],
                                      snippet=event["snippet"] or "", body=body)
                # Guard against drafts and mail that was classified as a receipt in error.
                if not acknowledged(msg, job) and not (
                    evidence == "requisition" and mail.rule_classify(msg)["kind"] == "applied"
                    and not re.search(r"\bdraft\b|continue (?:to |your )?appl", text, re.I)
                ):
                    continue
            # Late receipts require independent posting evidence. A new title-only match is short-lived.
            limit = {"receipt": RECEIPT_AFTER, "recent_receipt": RECEIPT_UNFILED, "recent_title": DAY}.get(evidence, 30 * DAY)
            if event["kind"] != "applied" and evidence in ("manual", "requisition", "linked_title"):
                limit = 180 * DAY
            for attempt in by_job[job_id]:
                delta = event["received_at"] - attempt["submitted_at"]
                early = 120 if attempt["time_source"] == "submit_marker" else 900
                if -early <= delta <= limit:
                    matches.append((attempt, evidence))
        # Even an exact requisition cannot pick between successive submits of that requisition.
        if len(matches) == 1:
            attempt, evidence = matches[0]
            resolved[event["id"]] = (attempt["id"], event["kind"], evidence)
            if not current and not manual:
                job_updates.append((attempt["job_id"], event["id"]))
    db.executemany("DELETE FROM submission_mail WHERE mail_id=?", ((key,) for key in existing.keys() - resolved.keys()))
    db.executemany("""INSERT INTO submission_mail VALUES (?, ?, ?, ?) ON CONFLICT(mail_id)
        DO UPDATE SET attempt_id=excluded.attempt_id, kind=excluded.kind, evidence=excluded.evidence""",
        ((key, *value) for key, value in resolved.items() if existing.get(key) != value))
    db.executemany("UPDATE email_events SET matched_job_id=?, match_status='auto' WHERE id=?", job_updates)
    return len(resolved)


def _reconcile_receipts(db):
    if not has_table(db, "apply_queue"):
        return 0, 0
    supported = {r[0] for r in db.execute("SELECT DISTINCT attempt_id FROM submission_mail WHERE kind='applied'")}
    reverted = 0
    for effect in db.execute("SELECT * FROM submission_receipt_effects").fetchall():
        if effect["attempt_id"] in supported:
            continue
        changed = db.execute("""UPDATE apply_queue SET state='unconfirmed', reason=?, updated_at=?
            WHERE job_id=? AND state='submitted' AND reason=?""",
            (effect["queue_reason"], effect["queue_at"], effect["job_id"], RECEIPT_REASON)).rowcount
        other_evidence = db.execute(
            """SELECT 1 FROM submission_mail m JOIN submission_attempts a ON a.id=m.attempt_id
               WHERE a.job_id=? UNION ALL SELECT 1 FROM submission_attempts
               WHERE job_id=? AND outcome='submitted'""", (effect["job_id"], effect["job_id"]),
        ).fetchone()
        if changed and effect["previous_status"] != "applied" and not other_evidence:
            db.execute("""UPDATE jobs SET status=?, applied_at=? WHERE id=? AND status='applied' AND applied_at=?""",
                       (effect["previous_status"], effect["previous_applied_at"], effect["job_id"], effect["applied_at"]))
        db.execute("DELETE FROM submission_receipt_effects WHERE job_id=?", (effect["job_id"],))
        reverted += changed

    candidates = db.execute("""SELECT DISTINCT a.id, a.job_id, a.submitted_at, q.reason, q.updated_at,
            j.status, j.applied_at, j.gone_at FROM submission_mail m JOIN submission_attempts a ON a.id=m.attempt_id
            JOIN apply_queue q ON q.job_id=a.job_id JOIN jobs j ON j.id=a.job_id
        WHERE m.kind='applied' AND a.outcome='unconfirmed' AND q.state='unconfirmed'
          AND NOT EXISTS (SELECT 1 FROM submission_attempts newer WHERE newer.job_id=a.job_id
                           AND newer.id<>a.id AND newer.submitted_at>=a.submitted_at)""").fetchall()
    for row in candidates:
        previous_status, previous_applied_at = row["status"], row["applied_at"]
        # Older scans marked Applied at the exact receipt time before the queue
        # was reconciled. Store that as mail-derived evidence for later unlinking.
        if previous_status == "applied" and db.execute(
            """SELECT 1 FROM submission_mail m JOIN email_events e ON e.id=m.mail_id
               WHERE m.attempt_id=? AND m.kind='applied' AND e.received_at=?""",
            (row["id"], previous_applied_at),
        ).fetchone():
            previous_status = "closed" if row["gone_at"] else "new"
            previous_applied_at = None
        at = row["applied_at"] or row["submitted_at"]
        db.execute("INSERT OR REPLACE INTO submission_receipt_effects VALUES (?,?,?,?,?,?,?)",
                   (row["job_id"], row["id"], row["reason"], row["updated_at"],
                    previous_status, previous_applied_at, at))
        db.execute("UPDATE apply_queue SET state='submitted', reason=?, updated_at=? WHERE job_id=?",
                   (RECEIPT_REASON, int(time.time()), row["job_id"]))
        db.execute("UPDATE jobs SET status='applied', applied_at=? WHERE id=? AND COALESCE(status,'new')<>'skipped'",
                   (at, row["job_id"]))
    return len(candidates), reverted


def reconcile(store):
    """Run inside the caller's transaction. Rebuild links from the current archive."""
    db = store.db
    if not has_table(db, "email_events") or not has_table(db, "jobs"):
        return {"linked": 0, "confirmed": 0, "reverted": 0}
    ensure_schema(db)
    backfill(db)
    linked = _match_events(db)
    confirmed, reverted = _reconcile_receipts(db)
    return {"linked": linked, "confirmed": confirmed, "reverted": reverted}
