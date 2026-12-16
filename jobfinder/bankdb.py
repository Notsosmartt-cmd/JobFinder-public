"""Answer bank storage, version 2."""
from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import urllib.request
from array import array

LAYERS = {"facts": True, "routing": True, "review_before_reuse": True, "focused_prompts": False}
EMBED_PREFIX = "classification: "
_LOCK = threading.Lock()


# ---------------------------------------------------------------------------------------------------- switches

def enabled(profile: dict | None, layer: str) -> bool:
    if os.environ.get("JF_STORAGE_V2") == "0":
        return False
    v = ((profile or {}).get("storage") or {}).get(layer)
    return LAYERS.get(layer, False) if v is None else bool(v)


def ensure_schema(store) -> None:
    store.db.executescript("""
CREATE TABLE IF NOT EXISTS application_answers (
  id INTEGER PRIMARY KEY, run_id INTEGER, job_id TEXT, company TEXT, title TEXT, outcome TEXT, at INTEGER,
  label TEXT, label_norm TEXT, topic TEXT, action TEXT, value TEXT, source TEXT, why TEXT, held INTEGER);
CREATE INDEX IF NOT EXISTS ix_aa_label ON application_answers(label_norm);
CREATE INDEX IF NOT EXISTS ix_aa_job ON application_answers(job_id);
CREATE INDEX IF NOT EXISTS ix_aa_run ON application_answers(run_id);
CREATE TABLE IF NOT EXISTS question_examples (
  label_norm TEXT PRIMARY KEY, label TEXT, topic TEXT, source TEXT, model TEXT, vec BLOB, added_at INTEGER);
CREATE TABLE IF NOT EXISTS answer_rules (
  id TEXT PRIMARY KEY, topic TEXT, spec TEXT, source TEXT, uses INTEGER NOT NULL DEFAULT 0, last_used INTEGER,
  synced_at INTEGER);
""")
    store.db.commit()


def _norm(label: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", (label or "").lower())).strip()


# --- 1. ---

def record_run(store, run_id: int | None, job: dict, outcome: str, summary: list[dict]) -> int:
    """One row per answer of a form run (the `fields` summary run.py writes into fill_runs). Never raises."""
    try:
        ensure_schema(store)
        now = int(time.time())
        rows = [(run_id, job.get("id"), job.get("company"), job.get("title"), outcome, now, str(s.get("label") or "")[:300],
                 _norm(s.get("label") or "")[:300], s.get("category"), s.get("action"),
                 None if s.get("value") is None else str(s.get("value"))[:300], s.get("source"),
                 str(s.get("why") or "")[:200],
                 # held: the read-back at Submit, else the read-back made as the box was typed
                 next((int(bool(s[k])) for k in ("held", "verified") if s.get(k) is not None), None))
                for s in summary or [] if isinstance(s, dict)]
        store.db.executemany("INSERT INTO application_answers (run_id, job_id, company, title, outcome, at, label, "
                             "label_norm, topic, action, value, source, why, held) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                             rows)
        store.db.commit()
        return len(rows)
    except Exception:  # noqa: BLE001
        return 0


def backfill(store) -> int:
    ensure_schema(store)
    done = {r[0] for r in store.db.execute("SELECT DISTINCT run_id FROM application_answers WHERE run_id IS NOT NULL")}
    n = 0
    for r in store.db.execute("SELECT f.id, f.job_id, f.at, f.outcome, f.fields, j.company, j.title FROM fill_runs f "
                              "LEFT JOIN jobs j ON j.id = f.job_id ORDER BY f.id").fetchall():
        if r[0] in done or not r[4]:
            continue
        try:
            summary = json.loads(r[4])
        except ValueError:
            continue
        job = {"id": r[1], "company": r[5], "title": r[6]}
        before = n
        n += record_run(store, r[0], job, r[3], summary)
        if n > before:
            store.db.execute("UPDATE application_answers SET at = ? WHERE run_id = ?", (r[2], r[0]))
    store.db.commit()
    return n


def where(store, label: str | None = None, value: str | None = None, topic: str | None = None,
          sent_only: bool = False, limit: int = 200) -> list[dict]:
    ensure_schema(store)
    sql, args = "SELECT * FROM application_answers WHERE 1=1", []
    for col, v in (("label", label), ("value", value), ("topic", topic)):
        if v:
            sql += f" AND lower({col}) LIKE ?"
            args.append(f"%{v.lower()}%")
    if sent_only:
        sql += " AND outcome = 'submitted'"
    sql += " ORDER BY at DESC LIMIT ?"
    args.append(limit)
    cur = store.db.execute(sql, args)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


# ---------------------------------------------------------------------------------------------------- 2. fact base

_EXPERIENCE_Q = re.compile(
    r"\b(?:experience|familiar(?:ity)?|proficien(?:t|cy)|comfortable|worked|hands[- ]on|knowledge|skilled|used|"
    r"exposure|expertise|competen(?:t|cy))\b", re.I)
_ALTERNATIVES = re.compile(r"\band/or\b|\bor\b|\bone or more\b|\bany of\b|\bat least one\b|\beither\b", re.I)
_NONE_OPT = re.compile(r"^\W*(?:none(?: of (?:the above|these))?|no(?:t applicable)?|n/?a|i (?:have not|haven.?t)|"
                       r"no experience)\b", re.I)
_NOT_SKILL = re.compile(r"\byears?\b|\bmonths?\b|\bprofessional\b|\bindustry\b|\blicen[cs]e|\bclearance\b|\bdegree\b|"
                        r"\bcertif", re.I)
# "Which best describes your experience with C++?" lists kinds of experience with one skill.
_INTERNSHIP_EVIDENCE = re.compile(r"\bintern(?:ship)?\b", re.I)
_WORK_OPT = re.compile(r"\binternships?\b|\bprofessional\b|\bwork experience\b|\bon the job\b", re.I)
_PROJECT_OPT = re.compile(r"\b(?:personal|side|own|hobby|open[- ]source)\b[^,;]{0,20}\bprojects?\b", re.I)
_CLASS_OPT = re.compile(r"\bcoursework\b|\bacademic\b|\bclass(?:es|room)?\b|\bcourses?\b|\bschool\b", re.I)
_NEG_OPT = re.compile(r"\bno\b|\bnone\b|\bnever\b|\bnot\b|\bwithout\b", re.I)


def _kind_of_experience(label_terms: list, opts: list[str], fb, used) -> dict | None:
    """The option for a list of kinds of experience with skills the question names, all used; None when unsure."""
    have = [t for t in label_terms if used(t)]
    if not have or len(have) != len(label_terms):
        return None
    names = {t.canonical for t in label_terms}
    if any(t.canonical not in names for o in opts for t, _ in fb.find(o)):
        return None                      # the options name other skills: a "which of these tools" list, not this
    work = [o for o in opts if _WORK_OPT.search(o) and not _NEG_OPT.search(o)]
    projects = [o for o in opts if _PROJECT_OPT.search(o) and not _CLASS_OPT.search(o)
                and not _WORK_OPT.search(o) and not _NEG_OPT.search(o)]
    evidence = "; ".join(t.evidence for t in have if t.evidence)
    if all(_INTERNSHIP_EVIDENCE.search(t.evidence or "") for t in have) and len(work) == 1:
        return {"action": "choose", "value": work[0],
                "why": f"Used in an internship, per factbase.yaml: {evidence}."}
    if len(projects) == 1:
        return {"action": "choose", "value": projects[0], "why": f"Used in projects, per factbase.yaml: {evidence}."}
    return None


def skill_answer(q: dict) -> dict | None:
    """An answer to a skills question from factbase.yaml, or None (the rest of the chain decides).

    Yes/No: Yes when a named skill is used (safe or a certificate) and the question takes any of them ("or", "and/or",
    "one or more") or names only used ones; No when it names skills and none is used; None for a mix that needs all.
    A list ("which of these ... have you used / are you proficient with"): the options naming used skills, else the
    list's own "None" row. Years, licences, degrees and certificates are never this (other rules own them)."""
    label = re.sub(r"\s+", " ", q.get("label") or "").strip()
    if not label or not _EXPERIENCE_Q.search(label) or _NOT_SKILL.search(label):
        return None
    try:
        from . import factbase
        fb = factbase.get()
    except Exception:  # noqa: BLE001
        return None
    if not any(t.mirrorable for t in fb.terms):
        return None                          # the fact base is not filled in yet
    opts = [o for o in (q.get("options") or []) if str(o).strip()]
    yes = [o for o in opts if re.match(r"\s*yes\b", o, re.I)]
    no = [o for o in opts if re.match(r"\s*no\b", o, re.I)]
    knowing = re.search(r"\bfamiliar|\bknowledge\b|\bunderstand|\baware\b|\bconcepts?\b", label, re.I) \
        and not re.search(r"\bhands[- ]on\b|\badministrat|\bproduction\b|\bprofessional\b", label, re.I)
    used = lambda t: t.status == "safe" or (t.status == "cert" and bool(knowing))  # noqa: E731
    if q.get("kind") == "boolean" or (yes and no and len(opts) <= 4):
        named = [t for t, _ in fb.find(label)]
        if not named:
            return None
        have = [t for t in named if used(t)]
        if have and (len(have) == len(named) or _ALTERNATIVES.search(label)):
            pick, why = True, "Used, per factbase.yaml: " + ", ".join(sorted({t.canonical for t in have}))
        elif all(t.status == "forbidden" for t in named) and not _ALTERNATIVES.search(label):
            # Only skills marked as never used say No; one merely not established (gRPC beside REST, which the fact
            # base does not name) leaves the question to the rest of the chain.
            pick, why = False, "Not used, per factbase.yaml: " + ", ".join(sorted({t.canonical for t in named}))
        else:
            return None
        from .answers import _bool_answer
        out = _bool_answer(pick, q, "", "skills")
        if out.get("action") in ("choose", "fill"):
            out["why"] = why + "."
            return out
        return None
    if opts and q.get("kind") in ("multiselect", "select", "checkbox", None) and len(opts) >= 2 \
            and re.search(r"\bwhich\b|\bselect\b|\bcheck\b|\bindicate\b", label, re.I):
        label_terms = [t for t, _ in fb.find(label)]
        if label_terms and q.get("kind") != "multiselect":
            kind = _kind_of_experience(label_terms, opts, fb, used)
            if kind:
                return kind
        hits = [o for o in opts if not _NONE_OPT.match(o) and not re.search(r"\bno experience\b", o, re.I)
                and any(used(t) for t, _ in fb.find(o))]
        named_any = [o for o in opts if fb.find(o)]
        if not named_any:
            return None
        if label_terms and any(used(t) for t in label_terms) and not hits:
            return None                  # a used skill: its list's "None" / "No experience" row is never the answer
        if hits:
            value = hits if q.get("kind") == "multiselect" else (hits[0] if len(hits) == 1 else None)
            if value is None:
                return None
            return {"action": "choose", "value": value, "why": "Used, per factbase.yaml."}
        none = [o for o in opts if _NONE_OPT.match(o)]
        if len(none) == 1:
            return {"action": "choose", "value": [none[0]] if q.get("kind") == "multiselect" else none[0],
                    "why": "None of these is used, per factbase.yaml."}
    return None


# ---------------------------------------------------------------------------------------------------- 3. routing

_EMBED_CACHE: dict[str, list[float]] = {}
_INDEX: dict = {"rows": None, "at": 0}
ROUTE_MIN = 0.86
ROUTE_AGREE = 2            # of the 3 nearest examples, at least this many share the topic
# Topics never taken from a similar wording: personal, consent, policy and place topics stay with the rules.
ROUTE_NEVER = frozenset({
    "ai_policy", "ai_eval_consent", "bot_check", "trap", "certify", "arbitration", "privacy_ack", "background_check",
    "interview_recording", "opt_in", "disability", "gender", "race", "hispanic_latino", "veteran", "transgender",
    "sexual_orientation", "pronouns", "first_name", "last_name", "preferred_name", "full_name", "email", "phone",
    "street_address", "address_line2", "zip", "city", "state", "location", "country", "criminal", "salary",
    "current_comp", "sponsorship", "citizenship", "clearance", "relatives", "government_employee"})
# Essay topics only for a box that takes writing ("Which opportunity are you most interested in?" is a list).
ROUTE_TEXT_ONLY = frozenset({"why_company", "why_role", "project_story", "additional_info", "cover_letter", "drafted",
                             "field_interest", "teamwork", "failure"})


_MODEL_CACHE: dict = {}


def embed_model(url: str | None = None) -> str | None:
    """The nomic-embed model LM Studio serves, asked once every ten minutes."""
    hit = _MODEL_CACHE.get(url or "")
    if hit and time.time() - hit[1] < 600:
        return hit[0]
    name = _embed_model(url)
    if name:
        _MODEL_CACHE[url or ""] = (name, time.time())
    return name


def _embed_model(url: str | None = None) -> str | None:
    from . import llm
    try:                                   # (llm.available_models leaves embedding models out on purpose)
        data = llm._get(f"{(url or llm.DEFAULT_URL).rstrip('/')}/v1/models", 4.0) or {}
        names = [m.get("id", "") for m in (data.get("data") or [])]
    except Exception:  # noqa: BLE001
        return None
    for want in ("q8_0", "q4_k_m", ""):
        hit = next((m for m in names if "nomic-embed" in m and want in m), None)
        if hit:
            return hit
    return None


def embed(texts: list[str], url: str | None = None, model: str | None = None, timeout: float = 30.0) -> list[list[float]] | None:
    """Embeddings from LM Studio (nomic-embed), or None when it does not answer (the caller falls back)."""
    from . import llm
    model = model or embed_model(url)
    if not model or os.environ.get("JF_NO_EMBED") == "1":
        return None
    try:
        body = json.dumps({"model": model, "input": [EMBED_PREFIX + t for t in texts]}).encode()
        req = urllib.request.Request(f"{(url or llm.DEFAULT_URL).rstrip('/')}/v1/embeddings", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode())["data"]
        return [d["embedding"] for d in sorted(data, key=lambda d: d.get("index", 0))]
    except Exception:  # noqa: BLE001
        return None


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def build_index(store, url: str | None = None, batch: int = 64, log=print) -> int:
    """Embed every rule-labelled question seen (question_log, app_questions) into question_examples."""
    from . import answers as A
    ensure_schema(store)
    model = embed_model(url)
    if not model:
        log("no embedding model in LM Studio (load text-embedding-nomic-embed-text-v1.5); index not built")
        return 0
    have = {r[0] for r in store.db.execute("SELECT label_norm FROM question_examples")}
    todo, seen = [], set()
    for sql in ("SELECT label FROM question_log", "SELECT label FROM app_questions"):
        for (label,) in store.db.execute(sql):
            ln = _norm(label or "")
            if not ln or ln in seen or ln in have or len(ln) > 400:
                continue
            seen.add(ln)
            topic = A.rule_category(label)
            if topic and topic != "unknown":
                todo.append((ln, label, topic))
    n = 0
    for i in range(0, len(todo), batch):
        part = todo[i:i + batch]
        vecs = embed([p[1][:500] for p in part], url, model)
        if vecs is None:
            log("LM Studio stopped answering; index partly built")
            break
        store.db.executemany("INSERT OR REPLACE INTO question_examples (label_norm, label, topic, source, model, vec, "
                             "added_at) VALUES (?,?,?,?,?,?,?)",
                             [(p[0], p[1][:500], p[2], "rule", model, array("f", _unit(v)).tobytes(), int(time.time()))
                              for p, v in zip(part, vecs)])
        store.db.commit()
        n += len(part)
    _INDEX["rows"] = None
    return n


def _load_index(store):
    if _INDEX["rows"] is not None and time.time() - _INDEX["at"] < 600:
        return _INDEX["rows"]
    try:
        import numpy as np
        rows = store.db.execute("SELECT label_norm, topic, vec FROM question_examples").fetchall()
        if not rows:
            _INDEX.update(rows=([], [], None), at=time.time())
            return _INDEX["rows"]
        mat = np.vstack([np.frombuffer(r[2], dtype=np.float32) for r in rows])
        _INDEX.update(rows=([r[0] for r in rows], [r[1] for r in rows], mat), at=time.time())
    except Exception:  # noqa: BLE001
        _INDEX.update(rows=([], [], None), at=time.time())
    return _INDEX["rows"]


def route(store, label: str, url: str | None = None, exclude: str | None = None) -> tuple[str | None, float, str]:
    """(topic, similarity, nearest label) from the nearest labelled examples, or (None, sim, '') below the bar."""
    import numpy as np
    labels, topics, mat = _load_index(store)
    if mat is None or not len(labels):
        return None, 0.0, ""
    key = _norm(label)
    v = _EMBED_CACHE.get(key)
    if v is None:
        got = embed([label[:500]], url)
        if not got:
            return None, 0.0, ""
        v = _unit(got[0])
        with _LOCK:
            _EMBED_CACHE[key] = v
    sims = mat @ np.asarray(v, dtype=np.float32)
    order = np.argsort(-sims)
    top = [i for i in order[:6] if labels[i] != exclude][:3]
    if not top:
        return None, 0.0, ""
    t1, s1 = topics[top[0]], float(sims[top[0]])
    agree = sum(1 for i in top if topics[i] == t1)
    if s1 >= ROUTE_MIN and agree >= min(ROUTE_AGREE, len(top)):
        return t1, s1, labels[top[0]]
    return None, s1, labels[top[0]]


# ---------------------------------------------------------------------------------------------------- 4. answer rules

def sync_rules(store, profile: dict) -> int:
    """Mirror the reviewed `known` entries into answer_rules."""
    ensure_schema(store)
    entries = [e for e in ((profile or {}).get("known") or []) if isinstance(e, dict) and e.get("id")]
    now = int(time.time())
    for e in entries:
        store.db.execute("INSERT INTO answer_rules (id, topic, spec, source, synced_at) VALUES (?,?,?,?,?) "
                         "ON CONFLICT(id) DO UPDATE SET topic=excluded.topic, spec=excluded.spec, synced_at=excluded.synced_at",
                         (e["id"], e.get("topic"), json.dumps(e, ensure_ascii=False), "known", now))
    store.db.commit()
    return len(entries)


def rule_used(store, rule_id: str) -> None:
    try:
        ensure_schema(store)
        store.db.execute("UPDATE answer_rules SET uses = uses + 1, last_used = ? WHERE id = ?", (int(time.time()), rule_id))
        store.db.commit()
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------------------------------------------- 5. focused prompts

_CORE = ("Today", "School", "Degree (in progress)", "Major", "Expected graduation", "Currently enrolled", "Class standing",
         "Highest education COMPLETED", "Location", "U.S. citizen", "Authorized to work", "Needs visa sponsorship",
         "Eligible for a security clearance", "Has ever held", "Willing to relocate", "Willing to work on site",
         "Years of experience", "Professional experience", "Internships", "Current employer", "Employers worked for")


def focused_facts(profile: dict, question: str, options: list[str] | None = None, keep_lines: int = 14) -> str:
    """The facts that bear on one question: the core lines of the bank's facts, the resume's lines that share words with
    the question and its options, and the skills notes. Smaller than drafts.facts (about a third)."""
    from . import drafts
    full = drafts.facts(profile)
    words = {w for w in re.findall(r"[a-z0-9+#.]{3,}", (question + " " + " ".join(options or [])).lower())
             if w not in {"you", "your", "the", "and", "have", "with", "are", "for", "this", "that", "what", "which",
                          "experience", "please", "select", "following", "any", "yes"}}
    resume, bank = [], []
    in_resume = True
    for line in full.splitlines():
        if line.startswith("RESUME"):
            in_resume = True
            continue
        if re.match(r"^[A-Z][^:]{2,80}: ", line) and not line.startswith(("http", "-")):
            in_resume = False
        (resume if in_resume else bank).append(line)
    core = [b for b in bank if b.startswith(_CORE)]
    scored = sorted(((len(words & set(re.findall(r"[a-z0-9+#.]{3,}", r.lower()))), i, r) for i, r in enumerate(resume)
                     if r.strip()), reverse=True)
    picked = sorted((i, r) for s, i, r in scored[:keep_lines] if s > 0)
    header = [r for r in resume[:3] if r.strip()]
    skills = [r for r in resume if re.match(r"\s*(skills|languages|tools)\b", r, re.I)]
    parts = ["RESUME (the lines that bear on this question):"] + header + [r for _, r in picked] + skills
    return "\n".join(dict.fromkeys(parts)) + "\n\n" + "\n".join(core) + "\n" + drafts.skill_notes(question)


__all__ = ["enabled", "ensure_schema", "record_run", "backfill", "where", "skill_answer", "build_index", "route",
           "sync_rules", "rule_used", "focused_facts", "LAYERS"]
