from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import factbase, resumes
from .normalize import clean_text

# JD sections that carry the actual requirements. Everything before the first one is usually company boilerplate,
# which inflates the term counts. Headings that genuinely introduce a requirements section.
_REQ_HEADINGS = re.compile(
    r"\b(basic|minimum|required|preferred|desired|key)\s+qualifications?\b"
    r"|\bqualifications?\s*[:\n]|\brequirements?\s*[:\n]"
    r"|\bwhat you'?ll (need|bring|do)\b"
    r"|\bwho you are\b|\bwhat we'?re looking for\b"
    r"|\bskills? (and experience|required|we)\b|\bresponsibilities\b"
    r"|\babout you\b|\bthe ideal candidate\b"
    r"|\byou'?ll (be )?(responsible|need|have experience)\b"
    r"|\bwhat you will do\b|\bin this role\b",
    re.I)

# A heading in the last fifth of a posting is boilerplate, not a section start.
_HEADING_MAX_POSITION = 0.80

# How many of each list a card or the brief shows.
MAX_MIRROR = 8
MAX_GAPS = 6
STORE_MAX = 60


def requirements_text(description: str) -> str:
    """The requirements half of a JD, or the whole thing if unlabelled.

    Narrowing to the requirements section keeps company boilerplate from
    inflating the term list. It must never cost us the requirements
    themselves, so a heading too near the end is ignored and the caller gets
    a second chance via the fallback in tag_job.
    """
    if not description:
        return ""
    cutoff = int(len(description) * _HEADING_MAX_POSITION)
    for m in _REQ_HEADINGS.finditer(description):
        if m.start() <= cutoff:
            return description[m.start():]
    return description


def tag_job(title: str, description: str, variant: str,
            fb: factbase.FactBase | None = None,
            rs: resumes.Resumes | None = None) -> tuple[list, list]:
    """Returns (mirror_terms, gaps) as JSON-serializable dicts."""
    fb = fb or factbase.get()
    rs = rs or resumes.get()

    description = clean_text(description)
    body = requirements_text(description)
    # The title is requirements too - "GPU Systems Engineer" is a keyword the
    # screener will look for whether or not the body repeats it.
    hits = fb.find(f"{title}\n{body}")

    # If narrowing found nothing the whole posting would have found, the
    # heading we split on was not a requirements section. Losing real
    # requirements is far worse than including some company boilerplate.
    if description and len(body) < len(description):
        whole = fb.find(f"{title}\n{description}")
        if len(whole) > len(hits):
            hits = whole

    mirror, gaps = [], []
    for term, as_written in hits:
        if term.mirrorable:
            on_page = rs.has(resumes.master_key(variant, title), term)
            mirror.append({
                "term": term.canonical,
                "jd_phrase": as_written,
                "status": term.status,          # safe | cert
                "action": "present" if on_page else "add",
                "evidence": term.evidence,
            })
        elif term.status == factbase.CONFIRM:
            gaps.append({
                "term": term.canonical,
                "jd_phrase": as_written,
                "kind": "ask_owner",
                "note": term.question,
            })
        elif term.status == factbase.FORBIDDEN:
            gaps.append({
                "term": term.canonical,
                "jd_phrase": as_written,
                "kind": "forbidden",
                "note": term.reason,
            })
        else:  # tracked
            gaps.append({
                "term": term.canonical,
                "jd_phrase": as_written,
                "kind": "not_in_factbase",
                "note": term.group,
            })

    # Terms to ADD are the actionable half of the mirror table, so they sort
    # first; "already present" rows are reassurance, not work.
    mirror.sort(key=lambda m: (m["action"] != "add", m["status"] != "safe",
                               m["term"].lower()))
    gaps.sort(key=lambda g: ({"ask_owner": 0, "forbidden": 1,
                              "not_in_factbase": 2}[g["kind"]], g["term"].lower()))
    return mirror[:STORE_MAX], gaps[:STORE_MAX]


def inputs_signature() -> str:
    """Everything outside the posting that can change a tag: the fact base,
    the resume file(s) the mirror table reads, and the tagging code itself.
    Editing any of them changes this, and the next tag_all re-tags every row."""
    h = hashlib.sha1()
    files = [factbase.FACTBASE,
             *sorted({resumes.path_of(name) for name in resumes.MASTERS.values()}),
             Path(__file__), Path(factbase.__file__), Path(resumes.__file__)]
    for path in files:
        h.update(path.name.encode("utf-8"))
        try:
            h.update(path.read_bytes())
        except OSError:
            h.update(b"\0missing")
    return h.hexdigest()


def row_signature(inputs: str, title: str, description: str, variant: str) -> str:
    return hashlib.sha1("\0".join((inputs, title, variant, description))
                        .encode("utf-8")).hexdigest()


def tag_all(store, limit_score: float = 0.20, force: bool = False) -> int:
    """Tag every open posting worth tagging. Returns how many were (re)tagged.

    Below the score floor it is wasted work: a senior req or a sales role will
    never be applied to, and the JD text is the expensive part of the DB.

    A row whose title, JD and variant are unchanged since it was last tagged, under the same fact base, resume and
    tagging code, keeps its tags: every scan used to re-tag all ~700 rows to change almost none of them. `force`
    re-tags everything regardless."""
    fb, rs = factbase.get(), resumes.get()
    inputs = inputs_signature()
    rows = store.query("status != 'closed' AND score >= ?", (limit_score,),
                       order="score DESC", limit=100000)
    updates = []
    for r in rows:
        desc = r["description"] or ""
        if not desc:
            # Workday's list endpoint carries no JD, so there is nothing
            # truthful to say about it yet. Leave the fields null rather than
            # implying we checked.
            continue
        title, variant = r["title"] or "", r["variant"] or "SWE"
        sig = row_signature(inputs, title, desc, variant)
        if not force and r["tag_sig"] == sig and r["mirror_terms"] is not None:
            continue
        mirror, gaps = tag_job(title, desc, variant, fb, rs)
        updates.append((json.dumps(mirror), json.dumps(gaps), sig, r["id"]))
    store.db.executemany(
        "UPDATE jobs SET mirror_terms=?, gaps=?, tag_sig=? WHERE id=?", updates)
    store.db.commit()
    return len(updates)
