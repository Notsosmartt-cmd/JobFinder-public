"""Application questions, harvested from the forms behind tracked postings.

The answer bank has to know what forms actually ask, so this reads them.
Every hiring system publishes the form behind each posting:

  Greenhouse  boards-api.greenhouse.io/v1/boards/{slug}/jobs/{id}?questions=true
              - the questions, plus the EEOC "compliance" block (veteran,
              disability, gender, race) and any demographic survey
  Ashby       jobs.ashbyhq.com/api/non-user-graphql - the same query the hosted
              page makes: applicationForm, plus surveyForms (the EEO survey)
  Lever       the hosted /apply page, which is server-rendered HTML

Read-only. Nothing here signs in, fills, or submits anything. A company's form
barely changes between its postings, so one or two postings per company is
enough, and requests are spaced out.

Every label, help text and form page is untrusted: `untrusted.sanitize()`
scans it as it is stored, and `app_questions.flags` / `app_forms.flags` keep
what it found (AI canaries, override text, hidden text, AI-use policies), so
no model ever drafts an answer to a question that carries one.
"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qs, urlparse

SCHEMA = """
CREATE TABLE IF NOT EXISTS app_forms (
  job_id      TEXT PRIMARY KEY,
  platform    TEXT,
  company     TEXT,
  fetched_at  INTEGER NOT NULL,
  ok          INTEGER NOT NULL,
  n           INTEGER DEFAULT 0,
  error       TEXT
);
CREATE TABLE IF NOT EXISTS app_questions (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  job_id      TEXT NOT NULL,
  platform    TEXT,
  company     TEXT,
  section     TEXT,
  label       TEXT NOT NULL,
  label_norm  TEXT NOT NULL,
  kind        TEXT,
  required    INTEGER DEFAULT 0,
  options     TEXT
);
CREATE INDEX IF NOT EXISTS idx_appq_norm ON app_questions(label_norm);
CREATE INDEX IF NOT EXISTS idx_appq_job  ON app_questions(job_id);
"""

PLATFORMS = ("greenhouse", "ashby", "lever")
USER_AGENT = "JobFinder/1.0 (personal job search; reads public application forms)"
DELAY = 0.6

GH_URL = "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job}"
ASHBY_URL = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiJobPosting"
ASHBY_QUERY = """query ApiJobPosting($organizationHostedJobsPageName: String!, $jobPostingId: String!) {
  jobPosting(organizationHostedJobsPageName: $organizationHostedJobsPageName, jobPostingId: $jobPostingId) {
    id
    applicationForm { sections { title fieldEntries { ... on FormFieldEntry { id field isRequired } } } }
    surveyForms { sections { title fieldEntries { ... on FormFieldEntry { id field isRequired } } } }
  }
}"""

# Greenhouse's EEOC block labels questions with field-style names.
GH_COMPLIANCE_LABEL = {
    "veteranstatus": "Veteran Status", "disabilitystatus": "Disability Status",
    "gender": "Gender", "race": "Race", "hispanicethnicity": "Are you Hispanic/Latino?",
}

GH_KIND = {"input_text": "text", "textarea": "longtext", "input_file": "file",
           "multi_value_single_select": "select", "multi_value_multi_select": "multiselect",
           "input_hidden": "hidden"}
ASHBY_KIND = {"String": "text", "LongText": "longtext", "Email": "email", "Phone": "phone",
              "File": "file", "Location": "location", "Date": "date", "Boolean": "boolean",
              "ValueSelect": "select", "MultiValueSelect": "multiselect", "Number": "number",
              "SocialLink": "text", "Score": "select"}


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    for table, col in (("app_questions", "description"), ("app_questions", "flags"),
                       ("app_forms", "flags")):
        have = {r[1] for r in store.db.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            store.db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    store.db.commit()


def scan_question(label: str, description: str = "", options=()) -> dict | None:
    """The guard's verdict on one question (label, help text and options),
    or None when nothing was found worth keeping."""
    from . import untrusted
    text = "\n".join(t for t in [label, untrusted_text(description)] if t)
    res = untrusted.sanitize_html(description, "question") if "<" in (description or "") else None
    plain = untrusted.sanitize(text, "question")
    if res is not None:
        plain.merge(res)
    # Answer choices are not instructions ("I use another term" is a gender
    # option), but a canary can still hide in one.
    if options:
        plain.merge(untrusted.sanitize("\n".join(o for o in options if o), "option"))
    return plain.as_dict() if plain.verdict != "clean" else None


def untrusted_text(html: str) -> str:
    if not html or "<" not in html:
        return html or ""
    from bs4 import BeautifulSoup
    return BeautifulSoup(html, "html.parser").get_text(" ", strip=True)


def norm_label(label: str) -> str:
    """The comparison form of a question: lowercase, no required-markers, no
    trailing punctuation, single spaces."""
    s = (label or "").replace("✱", " ").replace("*", " ").lower()
    s = re.sub(r"\s+", " ", s).strip(" :?.")
    return s


def _q(section: str, label: str, kind: str, required: bool, options=(), description: str = "") -> dict:
    opts = [o for o in options if o]
    q = {"section": section, "label": re.sub(r"\s+", " ", label or "").strip(),
         "kind": kind, "required": bool(required), "options": opts,
         "description": (description or "").strip()}
    q["flags"] = scan_question(q["label"], q["description"], opts)
    return q


# --------------------------------------------------------------------------
# where each posting's form lives
# --------------------------------------------------------------------------

def form_target(row) -> tuple[str, dict] | None:
    """(platform, request parameters) for a jobs row, or None when the row is
    not on a platform this module reads."""
    url = row["url"] or ""
    try:
        sources = json.loads(row["sources"] or "[]")
    except ValueError:
        sources = []
    slugs = {s.split(":", 1)[0]: s.split(":", 1)[1] for s in sources if ":" in s}
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]

    if "greenhouse" in slugs or "greenhouse.io" in parsed.netloc:
        job = (parse_qs(parsed.query).get("gh_jid") or [None])[0]
        if not job:
            m = re.search(r"/jobs/(\d+)", parsed.path)
            job = m.group(1) if m else None
        slug = slugs.get("greenhouse")
        if not slug and "greenhouse.io" in parsed.netloc and parts:
            slug = parts[0]
        if slug and job:
            return "greenhouse", {"slug": slug, "job": job}
    if "jobs.ashbyhq.com" in parsed.netloc and len(parts) >= 2:
        return "ashby", {"org": parts[0], "posting": parts[1]}
    if "jobs.lever.co" in parsed.netloc and len(parts) >= 2:
        return "lever", {"url": f"https://jobs.lever.co/{parts[0]}/{parts[1]}/apply"}
    return None


# --------------------------------------------------------------------------
# parsers - pure functions over the platform's response, so tests need no network
# --------------------------------------------------------------------------

def parse_greenhouse(data: dict) -> list[dict]:
    out = []
    for q in data.get("questions") or []:
        fields = q.get("fields") or [{}]
        f = fields[0]
        kind = GH_KIND.get(f.get("type"), f.get("type") or "text")
        if kind == "hidden":
            continue
        out.append(_q("application", q.get("label", ""), kind, q.get("required"),
                      [v.get("label") for v in f.get("values") or []], q.get("description") or ""))
    for block in data.get("compliance") or []:
        for q in block.get("questions") or []:
            f = (q.get("fields") or [{}])[0]
            raw = q.get("label", "")
            label = GH_COMPLIANCE_LABEL.get(re.sub(r"[^a-z]", "", raw.lower()), raw)
            out.append(_q("eeo", label, GH_KIND.get(f.get("type"), "select"),
                          q.get("required"), [v.get("label") for v in f.get("values") or []]))
    demo = data.get("demographic_questions") or {}
    for q in (demo.get("questions") if isinstance(demo, dict) else demo) or []:
        opts = [o.get("label") for o in q.get("answer_options") or []]
        kind = "multiselect" if "multi" in (q.get("type") or "") else "select"
        out.append(_q("demographic", q.get("label", ""), kind, q.get("required"), opts))
    return out


def parse_ashby(data: dict) -> list[dict]:
    jp = ((data or {}).get("data") or {}).get("jobPosting") or {}
    out = []

    def walk(form, section):
        for s in (form or {}).get("sections") or []:
            for fe in s.get("fieldEntries") or []:
                f = fe.get("field") or {}
                if not f.get("title"):
                    continue
                desc = f.get("descriptionPlain") or f.get("description") or ""
                out.append(_q(section, f.get("title"), ASHBY_KIND.get(f.get("type"), "text"),
                              fe.get("isRequired"),
                              [v.get("label") for v in f.get("selectableValues") or []],
                              desc if isinstance(desc, str) else ""))

    walk(jp.get("applicationForm"), "application")
    for form in jp.get("surveyForms") or []:
        walk(form, "eeo")
    return out


LEVER_EEO_LABEL = {"gender": "Gender", "race": "Race", "veteran": "Veteran status",
                   "disability": "Disability status", "disabilitysignature": "",
                   "disabilitysignaturedate": ""}


def parse_lever(html: str) -> list[dict]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for li in soup.select("li.application-question"):
        lab = li.select_one(".application-label")
        label = lab.get_text(" ", strip=True) if lab else ""
        inputs = li.select("input, select, textarea")
        names = {i.get("name") for i in inputs if i.get("name")}
        if not label or not inputs or names & {"selectedLocation"} == names:
            continue
        seen |= names
        types = {(i.name, (i.get("type") or "").lower()) for i in inputs}
        options = []
        if any(t == "radio" for _, t in types):
            kind = "select"
            options = [l.get_text(" ", strip=True) for l in li.select("label")
                       if l.select_one("input[type=radio]")]
        elif any(t == "checkbox" for _, t in types):
            kind = "multiselect"
            options = [l.get_text(" ", strip=True) for l in li.select("label")
                       if l.select_one("input[type=checkbox]")]
        elif any(n == "select" for n, _ in types):
            kind = "select"
            options = [o.get_text(" ", strip=True) for o in li.select("option")
                       if o.get("value")]
        elif any(t == "file" for _, t in types):
            kind = "file"
        elif any(n == "textarea" for n, _ in types):
            kind = "longtext"
        else:
            kind = "text"
        required = "✱" in label or bool(li.select_one("[required]"))
        section = "eeo" if any(n.startswith("eeo[") for n in names) else "application"
        desc = " ".join(d.get_text(" ", strip=True)
                        for d in li.select("[class*=description], .application-additional"))
        out.append(_q(section, label, kind, required, options, desc))
    # The US EEO block is sometimes plain selects outside the question list.
    for sel in soup.select("select[name^='eeo[']"):
        name = sel.get("name")
        if name in seen:
            continue
        key = re.sub(r"[^a-z]", "", name[4:].lower())
        label = LEVER_EEO_LABEL.get(key, key.title())
        if not label:
            continue
        out.append(_q("eeo", label, "select", False,
                      [o.get_text(" ", strip=True) for o in sel.select("option") if o.get("value")]))
    return out


# --------------------------------------------------------------------------
# network
# --------------------------------------------------------------------------

def page_flags(html: str) -> dict | None:
    """The guard's verdict on a whole posting page (the job description and
    anything hidden in it), or None when clean."""
    import html as html_mod
    from . import untrusted
    if not html:
        return None
    res = untrusted.sanitize_html(html_mod.unescape(html) if "&lt;" in html else html, "page")
    return res.as_dict() if res.verdict != "clean" else None


def fetch_form_and_page(client, platform: str, params: dict) -> tuple[list[dict], dict | None]:
    """(questions, page flags). Greenhouse sends the description with the
    form and Lever's apply page carries it; Ashby's form query has none."""
    if platform == "greenhouse":
        r = client.get(GH_URL.format(**params), params={"questions": "true"})
        r.raise_for_status()
        data = r.json()
        return parse_greenhouse(data), page_flags(data.get("content") or "")
    if platform == "lever":
        r = client.get(params["url"])
        r.raise_for_status()
        return parse_lever(r.text), page_flags(r.text)
    return fetch_form(client, platform, params), None


def fetch_form(client, platform: str, params: dict) -> list[dict]:
    if platform == "greenhouse":
        r = client.get(GH_URL.format(**params), params={"questions": "true"})
        r.raise_for_status()
        return parse_greenhouse(r.json())
    if platform == "ashby":
        r = client.post(ASHBY_URL, json={
            "operationName": "ApiJobPosting", "query": ASHBY_QUERY,
            "variables": {"organizationHostedJobsPageName": params["org"],
                          "jobPostingId": params["posting"]}})
        r.raise_for_status()
        d = r.json()
        if d.get("errors"):
            raise RuntimeError(str(d["errors"])[:200])
        if not ((d.get("data") or {}).get("jobPosting")):
            raise RuntimeError("posting not found (closed?)")
        return parse_ashby(d)
    if platform == "lever":
        r = client.get(params["url"])
        r.raise_for_status()
        return parse_lever(r.text)
    raise ValueError(platform)


def pick_postings(store, per_company: int = 2, limit: int = 400,
                  platforms=PLATFORMS) -> list:
    """Live postings whose forms have not been read yet, at most `per_company`
    per company, the best-scoring first."""
    ensure_schema(store)
    newest = store.db.execute("SELECT MAX(last_seen) FROM jobs").fetchone()[0] or 0
    have = {r[0] for r in store.db.execute("SELECT job_id FROM app_forms")}
    done_per_co: dict[str, int] = {}
    for r in store.db.execute("SELECT company, COUNT(*) n FROM app_forms WHERE ok=1 GROUP BY company"):
        done_per_co[r["company"]] = r["n"]
    marks = ",".join("?" for _ in platforms)
    rows = store.db.execute(
        f"SELECT id, company, url, sources, platform FROM jobs "
        f"WHERE status IN ('new','queued','applied') AND last_seen > ? "
        f"AND platform IN ({marks}) ORDER BY score DESC, first_seen DESC",
        (newest - 3 * 86400, *platforms)).fetchall()
    picked = []
    for r in rows:
        if r["id"] in have or done_per_co.get(r["company"], 0) >= per_company:
            continue
        if not form_target(r):
            continue
        done_per_co[r["company"]] = done_per_co.get(r["company"], 0) + 1
        picked.append(r)
        if len(picked) >= limit:
            break
    return picked


def harvest(store, per_company: int = 2, limit: int = 400, platforms=PLATFORMS,
            delay: float = DELAY, log=print) -> dict:
    import httpx
    rows = pick_postings(store, per_company, limit, platforms)
    log(f"Reading {len(rows)} application forms ({per_company} per company at most)")
    ok = failed = questions = flagged = 0
    with httpx.Client(timeout=25, follow_redirects=True,
                      headers={"User-Agent": USER_AGENT}) as client:
        for i, r in enumerate(rows, 1):
            platform, params = form_target(r)
            now = int(time.time())
            try:
                qs, pflags = fetch_form_and_page(client, platform, params)
                store.db.execute("DELETE FROM app_questions WHERE job_id=?", (r["id"],))
                store.db.executemany(
                    "INSERT INTO app_questions (job_id, platform, company, section, label, "
                    "label_norm, kind, required, options, description, flags) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    [(r["id"], platform, r["company"], q["section"], q["label"],
                      norm_label(q["label"]), q["kind"], int(q["required"]),
                      json.dumps(q["options"]), q.get("description") or None,
                      json.dumps(q["flags"]) if q.get("flags") else None) for q in qs])
                store.db.execute(
                    "INSERT OR REPLACE INTO app_forms (job_id, platform, company, fetched_at, ok, n, error, flags) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (r["id"], platform, r["company"], now, 1, len(qs), None,
                     json.dumps(pflags) if pflags else None))
                ok += 1
                questions += len(qs)
                flagged += sum(1 for q in qs if q.get("flags")) + (1 if pflags else 0)
            except Exception as exc:  # noqa: BLE001 - one bad form must not stop the run
                store.db.execute(
                    "INSERT OR REPLACE INTO app_forms (job_id, platform, company, fetched_at, ok, n, error) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (r["id"], platform, r["company"], now, 0, 0, f"{type(exc).__name__}: {exc}"[:300]))
                failed += 1
            store.db.commit()
            if i % 25 == 0:
                log(f"  {i}/{len(rows)} read, {questions} questions so far")
            time.sleep(delay)
    log(f"Done: {ok} forms read, {failed} failed, {questions} questions stored, "
        f"{flagged} flagged by the untrusted-text guard")
    return {"forms": ok, "failed": failed, "questions": questions, "flagged": flagged}


def rescan(store) -> dict:
    """Run the guard over questions stored before it existed (label, help
    text and options). Returns counts by verdict."""
    ensure_schema(store)
    from collections import Counter
    counts: Counter = Counter()
    rows = store.db.execute(
        "SELECT id, label, description, options FROM app_questions").fetchall()
    store.db.commit()                      # end the read before the slow scan
    updates = []
    for r in rows:
        try:
            opts = json.loads(r["options"] or "[]")
        except ValueError:
            opts = []
        flags = scan_question(r["label"], r["description"] or "", opts)
        counts[flags["verdict"] if flags else "clean"] += 1
        updates.append((json.dumps(flags) if flags else None, r["id"]))
    # Scanning took minutes; writing inside that loop held jobs.db's write lock the whole time, and a running batch
    # could not record a submission. The writes now go in one short transaction after the scan.
    store.db.executemany("UPDATE app_questions SET flags=? WHERE id=?", updates)
    store.db.commit()
    return dict(counts)


def top_questions(store, limit: int = 300) -> list[dict]:
    """Each distinct question with how many companies ask it, most common first."""
    ensure_schema(store)
    rows = store.db.execute(
        "SELECT label_norm, MIN(label) label, section, kind, COUNT(DISTINCT company) companies, "
        "COUNT(*) n, MAX(required) required, MAX(options) options "
        "FROM app_questions GROUP BY label_norm ORDER BY companies DESC, n DESC LIMIT ?",
        (limit,)).fetchall()
    return [{**dict(r), "options": json.loads(r["options"] or "[]")} for r in rows]
