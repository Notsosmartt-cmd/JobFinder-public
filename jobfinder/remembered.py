from __future__ import annotations

import json
import re
import time

from .questions import norm_label

SCHEMA = """
CREATE TABLE IF NOT EXISTS remembered_answers (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  label_norm   TEXT NOT NULL,
  options_sig  TEXT NOT NULL DEFAULT '',
  company_norm TEXT NOT NULL DEFAULT '',
  label        TEXT NOT NULL,
  kind         TEXT,
  category     TEXT,
  value        TEXT NOT NULL,
  source       TEXT NOT NULL DEFAULT 'owner',
  uses         INTEGER NOT NULL DEFAULT 0,
  created_at   INTEGER NOT NULL,
  updated_at   INTEGER NOT NULL,
  UNIQUE (label_norm, options_sig, company_norm)
);
CREATE TABLE IF NOT EXISTS question_log (
  label_norm   TEXT NOT NULL,
  options_sig  TEXT NOT NULL DEFAULT '',
  label        TEXT NOT NULL,
  options      TEXT,
  kind         TEXT,
  category     TEXT,
  how          TEXT NOT NULL,
  value        TEXT,
  companies    TEXT NOT NULL DEFAULT '',
  postings     INTEGER NOT NULL DEFAULT 1,
  last_job_id  TEXT,
  first_at     INTEGER NOT NULL,
  last_at      INTEGER NOT NULL,
  PRIMARY KEY (label_norm, options_sig)
);
"""

AUTO = 0.92
SUGGEST = 0.80
# Answers to these depend on the company, so they are kept per company.
COMPANY_SCOPED = {"previously_interviewed", "previously_employed", "referral_name", "relatives",
                  "why_company", "acknowledge", "non_compete", "deadlines", "followup", "notice_ack",
                  "team_preference", "office_preference", "company_familiarity"}
NEVER = {"bot_check", "work_history"}   # job entries differ per entry and per resume parse


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


def company_norm(company: str | None) -> str:
    s = re.sub(r"\b(inc|llc|ltd|corp|corporation|co|company|technologies|labs?|group|holdings)\b\.?", "",
               (company or "").lower())
    return re.sub(r"[^a-z0-9]+", " ", s).strip()


def options_sig(options) -> str:
    return "|".join(sorted({re.sub(r"\s+", " ", o).strip().lower() for o in (options or []) if o}))


def scope(q: dict, category: str | None, company: str | None) -> str:
    """'' (any company) or the company the answer belongs to."""
    c = company_norm(company)
    if not c:
        return ""
    if category in COMPANY_SCOPED:
        return c
    label = q.get("label") or ""
    first = c.split()[0] if c.split() else ""
    if first and len(first) > 2 and re.search(rf"\b{re.escape(first)}\b", label.lower()):
        return c
    return ""


def _blocked(q: dict, category: str | None) -> bool:
    flags = q.get("flags")
    if isinstance(flags, str):
        try:
            flags = json.loads(flags)
        except ValueError:
            flags = None
    return category in NEVER or (flags or {}).get("verdict") in ("injection", "attention_check")


def remember(store, q: dict, value, company: str | None = None, category: str | None = None,
             source: str = "owner", per_company: bool | None = None) -> bool:
    if value in (None, "", []) or _blocked(q, category):
        return False
    ensure_schema(store)
    now = int(time.time())
    text = json.dumps(value) if isinstance(value, (list, tuple)) else str(value).strip()
    where = (company_norm(company) if per_company else "") if per_company is not None else scope(q, category, company)
    store.db.execute(
        "INSERT INTO remembered_answers (label_norm, options_sig, company_norm, label, kind, category, value, "
        "source, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(label_norm, options_sig, company_norm) DO UPDATE SET value=excluded.value, "
        "kind=excluded.kind, category=excluded.category, source=excluded.source, updated_at=excluded.updated_at "
        "WHERE remembered_answers.source <> 'owner' OR excluded.source = 'owner'",
        (norm_label(q.get("label")), options_sig(q.get("options")), where,
         re.sub(r"\s+", " ", q.get("label") or "").strip(), q.get("kind"), category, text, source, now, now))
    store.db.commit()
    return True


def forget(store, answer_id: int) -> bool:
    ensure_schema(store)
    cur = store.db.execute("DELETE FROM remembered_answers WHERE id = ?", (answer_id,))
    store.db.commit()
    return cur.rowcount > 0


def list_all(store) -> list[dict]:
    ensure_schema(store)
    return [dict(r) for r in store.db.execute(
        "SELECT * FROM remembered_answers ORDER BY updated_at DESC")]


# Questions a model's pick is never kept for and never reused on.
_POSTING_BOUND = re.compile(
    r"\b(?:this|the) (?:position|role|job|posting|opening|internship|opportunity|requisition|program(?:me)?)\b"
    r"|\bposted (?:job|position|role|on this)\b|\bjob description\b|\blocations?(?:\(s\))? posted\b"
    r"|\bfull[- ]time or (?:an? )?(?:intern(?:ship)?|part[- ]time)\b|\b(?:intern(?:ship)?|part[- ]time) or full[- ]time\b",
    re.I)
_PREFERENCE = re.compile(r"\bprefer(?:ence|red|s)?\b|\btypes? of schedules?\b|\bschedules? (?:you are|are you) willing\b"
                         r"|\bwhich (?:team|office|location|department)s?\b", re.I)


def model_reuse_blocked(label: str) -> bool:
    """Whether a model's pick for this question may not be kept or reused."""
    from . import answers as _answers
    from . import drafts as _drafts
    label = label or ""
    if not label.strip():
        return True
    if _drafts._claims_years_of_experience(label) or _answers._years_asked(label):
        return True
    if _POSTING_BOUND.search(label) or _PREFERENCE.search(label):
        return True
    cat = _answers.rule_category(label, ())
    return bool(cat) and (cat in _drafts.OWNER_FACTS or cat in _drafts.NEVER_MODEL or cat == "years_experience")


class Memory:
    """The saved answers, loaded once, with exact and near-exact lookup."""

    def __init__(self, rows: list[dict], store=None):
        # A model's pick for a question it may no longer keep is never offered again, whatever was saved before.
        rows = [r for r in rows if r.get("source") != "model" or not model_reuse_blocked(r.get("label") or "")]
        self.rows = rows
        self.store = store
        self._vec = self._mat = None
        if len(rows) >= 1:
            from sklearn.feature_extraction.text import TfidfVectorizer
            self._vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), sublinear_tf=True)
            self._mat = self._vec.fit_transform([r["label_norm"] for r in rows] + ["~"])

    @classmethod
    def from_store(cls, store) -> "Memory":
        return cls(list_all(store), store)

    def _value_for(self, row: dict, q: dict):
        """The saved value if the new form can take it, else None."""
        value = row["value"]
        if value.startswith("["):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        opts = q.get("options") or []
        if not opts:
            return value
        want = value if isinstance(value, list) else [value]
        byname = {o.strip().lower(): o for o in opts}
        picked = [byname.get(str(v).strip().lower()) for v in want]
        if any(p is None for p in picked):
            return None
        return picked if isinstance(value, list) else picked[0]

    def recall(self, q: dict, company: str | None = None, category: str | None = None) -> dict | None:
        """{"value", "how": "exact"|"similar"|"suggestion", "like", "sim", "id"} or None."""
        if not self.rows or _blocked(q, category):
            return None
        label = norm_label(q.get("label"))
        sig = options_sig(q.get("options"))
        c = company_norm(company)
        # This company's own answers, then answers that apply anywhere. A
        # company-scoped question never takes a general answer saved for it
        # elsewhere, because remember() always files those per company.
        scopes = (c, "") if c else ("",)
        # A model's earlier pick is reused for a list question only (prose is written for one company's posting).
        # ...and never for a question the model may no longer answer.
        from . import drafts as _drafts
        model_ok = not (category in _drafts.OWNER_FACTS or category in _drafts.NEVER_MODEL or _drafts.owner_only(q)
                        or model_reuse_blocked(q.get("label") or ""))
        rows_ok = [r for r in self.rows if r.get("source") != "model" or (r["options_sig"] and model_ok)]
        exact = [r for r in rows_ok if r["label_norm"] == label and r["company_norm"] in scopes
                 and (r["options_sig"] == sig or not sig or not r["options_sig"])]
        for row in sorted(exact, key=lambda r: r["company_norm"] == ""):     # exact wording first
            v = self._value_for(row, q)
            if v is not None:
                return {"value": v, "how": "exact", "like": row["label"], "sim": 1.0, "id": row["id"],
                        "source": row.get("source")}
        sims = (self._mat[:-1] @ self._vec.transform([label]).T).toarray().ravel()
        best = None
        for i in sims.argsort()[::-1][:5]:
            row, sim = self.rows[i], float(sims[i])
            if sim < SUGGEST:
                break
            if row["company_norm"] not in scopes or (bool(row["options_sig"]) != bool(sig)):
                continue
            if row.get("source") == "model" and not (row["options_sig"] and model_ok):
                continue
            v = self._value_for(row, q)
            if v is None:
                continue
            best = {"value": v, "how": "similar" if sim >= AUTO else "suggestion", "like": row["label"],
                    "sim": round(sim, 3), "id": row["id"], "source": row.get("source")}
            break
        return best

    def used(self, answer_id: int) -> None:
        if self.store is not None:
            self.store.db.execute("UPDATE remembered_answers SET uses = uses + 1 WHERE id = ?", (answer_id,))
            self.store.db.commit()


LEARN_NEVER = {"first_name", "last_name", "full_name", "email", "phone", "gender", "race", "hispanic_latino",
               "veteran", "disability", "transgender", "sexual_orientation", "age", "zip", "street_address",
               "bot_check", "work_history", "ai_policy", "ai_eval_consent", "interview_recording",
               "background_check", "arbitration", "certify", "non_compete"}


def learn(store, q: dict, value, company: str | None = None, category: str | None = None) -> bool:
    """Keep a model's pick of one option from a list. False when it may not be kept."""
    if not q.get("options") or category in LEARN_NEVER or model_reuse_blocked(q.get("label") or ""):
        return False
    from . import drafts as _drafts
    label = (q.get("label") or "").strip()
    # Google: two radio groups were read under the label "Not sure" (the option before them) and a kept Yes then
    # answered the sponsorship question. A label that is only an answer word names no question.
    if re.fullmatch(r"\W*(?:yes|no|not sure|n/?a|none|other|maybe|unsure|prefer not to (?:say|answer)|"
                    r"i don.?t know)\W*", label, re.I) \
            or re.fullmatch(r"[A-Za-z]{0,12}[_-]?\d{3,}|[A-Za-z0-9]{16,}", label) or _drafts.owner_only(q) \
            or category in _drafts.OWNER_FACTS or category in _drafts.NEVER_MODEL:
        return False
    picks = value if isinstance(value, list) else [value]
    have = {o.strip().lower() for o in q["options"]}
    if not picks or any(str(v).strip().lower() not in have for v in picks):
        return False
    return remember(store, q, value, company=company, category=category, source="model")


def log_plan(store, plan: list, job: dict) -> int:
    """Write down every question of a form with how it was answered: the data that shows what the bank lacks.
    Private answers are never stored (the value is left empty); a question counts once per posting."""
    from .filler import run as _run                       # the private-answer lists live with the filler
    ensure_schema(store)
    now = int(time.time())
    n = 0
    for p in plan:
        q, res = p.get("q") or {}, p.get("res") or {}
        label = (q.get("label") or "").strip()
        if not label or p.get("field", {}).get("kind") == "file":
            continue
        cat = res.get("category")
        how = ("learned" if res.get("learned") else "remembered" if res.get("remembered")
               else "model" if res.get("model_text") else "stopped" if res.get("action") == "ask"
               else "skipped" if res.get("action") == "skip" else "bank")
        private = cat in _run.PRIVATE_CATEGORIES or _run.PRIVATE_LABEL.search(label) \
            or res.get("action") not in ("fill", "choose")
        value = None if private else str(res.get("value"))[:300]
        key = (norm_label(label), options_sig(q.get("options")))
        row = store.db.execute("SELECT postings, last_job_id, companies FROM question_log "
                               "WHERE label_norm=? AND options_sig=?", key).fetchone()
        company = (job.get("company") or "").strip()
        if row is None:
            store.db.execute(
                "INSERT INTO question_log (label_norm, options_sig, label, options, kind, category, how, value, "
                "companies, postings, last_job_id, first_at, last_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*key, re.sub(r"\s+", " ", label)[:500], json.dumps((q.get("options") or [])[:80]), q.get("kind"),
                 cat, how, value, company, 1, job.get("id"), now, now))
        else:
            fresh = row[1] != job.get("id")
            companies = row[2].split("|") if row[2] else []
            if company and company not in companies and len(companies) < 12:
                companies.append(company)
            store.db.execute(
                "UPDATE question_log SET category=?, how=?, value=?, companies=?, postings=postings+?, "
                "last_job_id=?, last_at=? WHERE label_norm=? AND options_sig=?",
                (cat, how, value, "|".join(companies), 1 if fresh else 0, job.get("id"), now, *key))
        n += 1
    store.db.commit()
    return n


def review(store) -> list[dict]:
    ensure_schema(store)
    return [dict(r) for r in store.db.execute(
        "SELECT * FROM remembered_answers WHERE source='model' ORDER BY updated_at DESC")]


def confirm(store, answer_id: int) -> bool:
    ensure_schema(store)
    cur = store.db.execute("UPDATE remembered_answers SET source='owner', updated_at=? WHERE id=? AND source='model'",
                           (int(time.time()), answer_id))
    store.db.commit()
    return cur.rowcount > 0


def new_questions(store, limit: int = 40) -> list[dict]:
    """Questions the bank itself did not answer (a model, an earlier answer, or nobody), most-asked first:
    each is a candidate for a bank rule."""
    ensure_schema(store)
    return [dict(r) for r in store.db.execute(
        "SELECT label, options, category, how, value, postings, companies FROM question_log "
        "WHERE how IN ('model','learned','stopped','remembered') ORDER BY postings DESC, last_at DESC LIMIT ?",
        (limit,))]
