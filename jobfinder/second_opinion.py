"""A second opinion on the mail the rules left "unknown": the "Possibly missed" list."""
from __future__ import annotations

import importlib.util
import time

from . import mail as M

SHOW_AT = 0.7
MIN_EACH = 50          # fewer labelled emails of either sort than this and no model is trained
FOLDS = 5
JOB_KINDS = (M.KIND_APPLIED, M.KIND_REJECTED, M.KIND_INTERVIEW, M.KIND_OFFER, M.KIND_ASSESSMENT, M.KIND_FOLLOWUP)


def available() -> bool:
    """scikit-learn is installed (found, not imported: the import takes a second the Mail tab need not wait for)."""
    return importlib.util.find_spec("sklearn") is not None


def _text(r) -> str:
    return f"{(r['from_addr'] or '').split('@')[-1]} {r['subject']} {(r['snippet'] or '')[:2000]}"


def refresh(store, status=None) -> dict:
    """Train and score every unknown email. {"scored": n, "listed": n}, or why not."""
    if not available():
        return {"skipped": "scikit-learn is not installed"}
    M.ensure_schema(store)
    rows = store.db.execute("SELECT id, from_addr, subject, snippet, kind, classifier FROM email_events").fetchall()
    labels = [int(r["kind"] != M.KIND_UNKNOWN) for r in rows]
    if min(sum(labels), len(labels) - sum(labels)) < MIN_EACH:
        return {"skipped": f"fewer than {MIN_EACH} emails of each sort"}
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression
    from sklearn.model_selection import StratifiedKFold, cross_val_predict
    from sklearn.pipeline import make_pipeline
    started = time.time()
    model = make_pipeline(TfidfVectorizer(ngram_range=(1, 2), min_df=2, max_features=80_000, sublinear_tf=True),
                          LogisticRegression(max_iter=2000, C=4.0, class_weight="balanced"))
    scores = cross_val_predict(model, [_text(r) for r in rows], labels,
                               cv=StratifiedKFold(FOLDS, shuffle=True, random_state=0), method="predict_proba")[:, 1]
    updates = [(float(s), r["id"]) for r, y, s in zip(rows, labels, scores) if not y]
    store.db.executemany("UPDATE email_events SET second_score=? WHERE id=?", updates)
    store.db.commit()
    listed = len(candidates(store, limit=None))
    if status:
        status(f"Possibly missed: {listed} email(s) to look at ({len(updates)} scored in {time.time() - started:.0f}s).")
    return {"scored": len(updates), "listed": listed}


def candidates(store, limit: int | None = 100) -> list[dict]:
    """Unknown emails the model would call job mail, newest first, without the ones the exclusion rules drop on
    purpose (codes, unfinished drafts, programs, promotions) and without those already answered."""
    M.ensure_schema(store)
    out = []
    for r in store.db.execute(
            "SELECT id, from_addr, subject, snippet, received_at, mailbox, second_score FROM email_events WHERE "
            "kind=? AND classifier <> 'manual' AND second_score >= ? ORDER BY received_at DESC",
            (M.KIND_UNKNOWN, SHOW_AT)):
        if M.is_non_job(r["from_addr"] or "", r["subject"] or "", r["snippet"] or ""):
            continue
        out.append({"id": r["id"], "from_addr": r["from_addr"], "subject": r["subject"], "received_at": r["received_at"],
                    "snippet": (r["snippet"] or "")[:300], "score": round(r["second_score"], 2),
                    "spam": (r["mailbox"] or "INBOX") != "INBOX"})
        if limit and len(out) >= limit:
            break
    return out


def review(store, event_id: str, kind: str) -> dict:
    M.ensure_schema(store)
    if kind not in JOB_KINDS and kind != M.KIND_UNKNOWN:
        return {"error": "unknown kind"}
    r = store.db.execute("SELECT * FROM email_events WHERE id=?", (event_id,)).fetchone()
    if not r:
        return {"error": "unknown email"}
    job_id = conf = None
    status, company, title = "none", r["company_guess"], r["title_guess"]
    from .submission_mail import is_detached
    if kind != M.KIND_UNKNOWN and not is_detached(store.db, event_id):
        snippet = r["snippet"] or ""
        company = (company or M.subject_company(r["subject"] or "") or M.body_company(snippet))
        job_id, conf, status, company, title = M.resolve_match(
            store, company, title, kind, r["received_at"], r["from_addr"],
            text=f"{r['subject']}\n{r['body'] or snippet}")
    store.db.execute(
        "UPDATE email_events SET kind=?, classifier='manual', confidence=1.0, company_guess=?, title_guess=?, "
        "matched_job_id=?, match_confidence=?, match_status=?, reviewed_at=? WHERE id=?",
        (kind, company, title, job_id, conf or None, status, int(time.time()), event_id))
    from . import applications
    try:
        applications.sync_from_mail(store, commit=False)
    except Exception:
        store.db.rollback()
        raise
    store.db.commit()
    return {"ok": True, "kind": kind, "company": company}
