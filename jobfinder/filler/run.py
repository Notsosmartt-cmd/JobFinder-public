"""One application, start to finish.

1. Open the posting's application form in the bot's Chrome. 2. Platform steps first (Greenhouse: MyGreenhouse
autofill, see greenhouse.py). 3. Discover every field; answer each with answers.resolve() (settings, rules,
remembered answers), the drafter for writing, pay.py for salary. 4. Fill. Stops: required questions nothing could
answer, fields that refused a value, traps and bot checks. Optional unanswered questions stay blank. 5."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urljoin, urlparse

from .. import answers, drafts, remembered, settings, steptime, untrusted
from ..posting_id import posting_id
from ..questions import scan_question
from . import adp
from . import capture
from . import fields as F
from . import guide
from . import lever
from . import meta
from . import owner_session
from . import shadow
from . import recorder
from . import smartrecruiters
from . import rippling
from . import waits, policy
from .browser import Session, close_tab as _close_target, end_chrome as _end_chrome, page_answers as _page_answers

ROOT = Path(__file__).resolve().parent.parent.parent
from ..resumes import general_pdf as _general_pdf
RESUME_PDF = _general_pdf()


# Whether the bot sends the Security and AI pages to postings of those families.
SEND_VERSIONS = True


def resume_for(job: dict) -> Path:
    """The PDF sent with this posting: the Security or AI page for a posting of that family whose
    title bears it out, else the General page (resumes.pdf_for); the General page for all while
    SEND_VERSIONS is off."""
    if not SEND_VERSIONS:
        return RESUME_PDF
    from .. import resumes
    return resumes.pdf_for(job.get("variant"), job.get("title") or "")

KIND_FOR_ROUTER = {"email": "text", "phone": "text", "date": "text", "combobox": "select", "listbutton": "select"}

CAPTCHA_JS = r"""
() => {
  const shown = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && r.width > 60 && r.height > 50; };
  // Not the invisible reCAPTCHA's badge (256x60, "size=invisible"): every Greenhouse form shows it, and it asks
  // nothing of anyone.
  const big = el => { const r = el.getBoundingClientRect(); return r.width > 250 && r.height > 250; };
  const frames = [...document.querySelectorAll('iframe')].filter(shown)
    .filter(f => !/[?&]size=invisible/.test(f.src || '') || /[#&?]frame=challenge|bframe/.test(f.src || '') && big(f));
  return frames.some(f => /hcaptcha\.com|recaptcha\/(api2|enterprise)\/(anchor|bframe)|challenges\.cloudflare\.com|arkoselabs|funcaptcha/i.test(f.src || ''));
}
"""
# A check that only a person may pass. Greenhouse emails an 8-character code
# "to confirm you're a human" when its invisible reCAPTCHA fails at Submit
# (fieldset#email-verification). Worded narrowly: security job descriptions
# on the same page say "security code" too.
BOT_CHECK_TEXT = re.compile(r"confirm (that )?you(’|')?re (a )?human|verify (that )?you(’|')?re (a )?human"
                            r"|verify you are (a )?human|are you a robot|verification code was sent to", re.I)
BOT_CHECK_DOM = "fieldset#email-verification, #security-input-0"
# Ashby's server-side check, shown in a block above the form after Submit.
NEEDS_FIX = re.compile(r"Missing entry for required field:[^\n]+", re.I)
DONE_TEXT = re.compile(r"thank(s| you) for (applying|submitting|your (application|interest|submission|job application))|"
                       r"application (has been |was )?(submitted|received|sent)|we('ve| have) received your (application|submission)|"
                       r"successfully (submitted|sent|received)|your application is (complete|in)|"
                       r"application has (successfully )?been (submitted|received|sent)|thank you for your job application|"
                       r"your (application|submission) (was|has been) (successfully )?(submitted|received|sent)|"
                       r"we have everything (we )?need(ed)?\b[^.]{0,40}\.?\s*hang tight|hang tight while we determine next steps", re.I)
SUBMIT_JS = r"""
() => {
  // A button inside a web component takes its label from the slot: SmartRecruiters' <spl-button><span>Submit</span>
  // keeps the word in the component's own light DOM, so the inner button's innerText is empty.
  const txt = e => {
    let t = e.innerText || e.value || '';
    if (!t.trim()) { const root = e.getRootNode && e.getRootNode(); if (root && root.host) t = root.host.innerText || root.host.textContent || ''; }
    return t.replace(/\s+/g, ' ').trim();
  };
  const shown = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const cands = [...document.querySelectorAll('button, input[type=submit]')].filter(shown);
  const best = cands.find(b => /^submit( (your )?application)?$/i.test(txt(b))) ||
               cands.find(b => /submit|send application|apply now/i.test(txt(b)) && !/save|draft|resume/i.test(txt(b))) ||
               cands.find(b => /^send( (message|application|note))?$/i.test(txt(b))) ||
               // Rippling's last button says only "Apply". Only a submit button of the form the bot filled: an
               // "Apply" that opens a form is a button or a link beside a posting, with no fields of the bot's in its
               // form.
               cands.find(b => /^apply$/i.test(txt(b)) && b.type === 'submit' && b.form &&
                               b.form.querySelectorAll('[data-jf-id]').length >= 3);
  if (!best) return null;
  best.setAttribute('data-jf-submit', '1');
  return txt(best);
}
"""
HIGHLIGHT_JS = r"""
(ids) => { for (const id of ids) for (const el of document.querySelectorAll('[data-jf-id="' + id + '"]')) {
  (el.closest('.field, .application-question, [class*="field"], fieldset') || el).style.outline = '3px solid #e5484d'; } }
"""
# Fields and buttons inside web components (filler/shadow.py) are looked up there too.
SUBMIT_JS = shadow.deep(SUBMIT_JS, also=("'button, input[type=submit]'",))
HIGHLIGHT_JS = shadow.deep(HIGHLIGHT_JS)


_GH_SLUGS: dict | None = None


def _greenhouse_slug(company: str) -> str | None:
    """The employer's Greenhouse board name from sources.yaml."""
    global _GH_SLUGS
    if _GH_SLUGS is None:
        _GH_SLUGS = {}
        try:
            import yaml
            data = yaml.safe_load((ROOT / "sources.yaml").read_text(encoding="utf-8")) or {}
            for e in (data.get("companies") or []):
                if isinstance(e, dict) and e.get("platform") == "greenhouse" and e.get("slug") and e.get("name"):
                    _GH_SLUGS[str(e["name"]).strip().lower()] = str(e["slug"])
        except Exception:  # noqa: BLE001 - no file, no slugs: the posting's own address is used as before
            pass
    return _GH_SLUGS.get(str(company or "").strip().lower())


def _page_url(page) -> str:
    """The page's address, or "" for a stand-in page with none (the tests' fakes)."""
    return str(getattr(page, "url", "") or "")


def apply_url(job: dict) -> str:
    """The application form's own address for a posting URL."""
    url = job.get("url") or ""
    if (m := re.search(r"(?:boards|job-boards)\.greenhouse\.io/embed/job_app\?(?:[^#]*&)?token=(\d+)", url)) \
            and "for=" not in url and (slug := _greenhouse_slug(job.get("company") or "")):
        return f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={m.group(1)}"
    if m := re.search(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)/jobs/(\d+)", url):
        return f"https://job-boards.greenhouse.io/{m.group(1)}/jobs/{m.group(2)}"
    if m := re.search(r"[?&]gh_jid=(\d+)", url):
        slug = next((s.split(":", 1)[1] for s in json.loads(job.get("sources") or "[]")
                     if s.startswith("greenhouse:")), None) or _greenhouse_slug(job.get("company") or "")
        if slug:
            return f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={m.group(1)}"
    if m := re.search(r"https://jobs\.apple\.com/([a-z]{2}-[a-z]{2})/details/([\w-]+)", url):
        return f"https://jobs.apple.com/app/{m.group(1)}/apply/{m.group(2)}"
    if m := re.search(r"(https://jobs\.lever\.co/[\w.-]+/[\w-]+)", url):
        return m.group(1) + "/apply"
    if m := re.search(r"(https://jobs\.ashbyhq\.com/[\w.%-]+/[\w-]+)", url):
        return m.group(1) + "/application"
    return url


PLATFORMS = [  # (name, pattern on the link's host), first match wins
    ("greenhouse", r"greenhouse\.io$"), ("lever", r"lever\.co$"), ("ashby", r"ashbyhq\.com$"),
    ("workday", r"myworkday(jobs|site)?\.com$"), ("smartrecruiters", r"smartrecruiters\.com$"),
    ("workable", r"workable\.com$"), ("rippling", r"rippling\.com$"), ("jazzhr", r"applytojob\.com$"),
    ("oracle", r"oraclecloud\.com$"), ("icims", r"icims\.com$|jibeapply\.com$"), ("brassring", r"brassring\.com$"),
    ("taleo", r"taleo\.net$"), ("successfactors", r"successfactors\.(com|eu)$|sapsf\.com$"),
    ("linkedin", r"linkedin\.com$"), ("handshake", r"joinhandshake\.com$"),
    ("ukg", r"ultipro\.com$|ukg\.net$"),
    ("yc", r"workatastartup\.com$|ycombinator\.com$"),
    # Adzuna's own page leads to another job board (Experteer, Dice, LinkedIn), never the employer's form; its rows
    # reached a batch as "other". Remote OK is a job board too.
    ("job_board", r"(indeed|glassdoor|ziprecruiter|dice|simplyhired|monster|builtin|adzuna|experteer|careerbuilder"
                  r"|jooble|remoteok|weworkremotely)\.com$|adzuna\.[a-z.]+$|remoteok\.io$")]
# Systems the bot applies on. "other" is a company's own careers page, filled
# by the generic filler. SmartRecruiters, Workable, Rippling and JazzHR are
# one-page forms the generic filler reads, but none has been tried on a real form.
AUTOMATED = ("greenhouse", "lever", "ashby", "workday", "oracle", "yc", "smartrecruiters", "workable", "rippling",
             "jazzhr", "ukg", "other")
# And why the rest are left alone.
NOT_AUTOMATED = {
    "icims": "iCIMS (and its Jibe pages) uses bot protection the filler does not get past",
    "brassring": "BrassRing (Kenexa) needs its own account flow; not built",
    "taleo": "Taleo needs its own account flow; not built",
    "successfactors": "SuccessFactors needs its own account flow; not built",
    "linkedin": "LinkedIn forbids software acting on its pages; never driven",
    "handshake": "Handshake is never driven",
    "job_board": "a job board link, not the employer's form",
}


def coverage(store) -> list[dict]:
    """Open U.S. postings per hiring system, and whether the bot applies there."""
    from collections import Counter
    c: Counter = Counter()
    for r in store.db.execute("SELECT url, sources FROM jobs WHERE us = 1 AND gone_at IS NULL "
                              "AND COALESCE(status, 'new') NOT IN ('applied', 'closed')"):
        c[platform_of(apply_url(dict(r)))] += 1
    total = sum(c.values()) or 1
    return [{"platform": p, "postings": n, "share": round(100 * n / total, 1), "automated": p in AUTOMATED,
             "why": "" if p in AUTOMATED else NOT_AUTOMATED.get(p, "")} for p, n in c.most_common()]


def platform_of(url: str) -> str:
    from urllib.parse import urlparse
    host = (urlparse(url or "").hostname or "").lower()
    for name, rx in PLATFORMS:
        if re.search(rx, host):
            return name
    # Oracle on an employer's own domain keeps its path.
    if "/hcmUI/CandidateExperience/" in (url or "") or re.search(r"/sites/CX_\d+/job/", url or ""):
        return "oracle"
    # SuccessFactors' career site on an employer's domain, which ended "no form" and would be retried.
    if re.search(r"/talentcommunity/apply/\d+", url or ""):
        return "successfactors"
    return "other"


def _beep() -> None:
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
    except Exception:  # noqa: BLE001
        print("\a", end="")


def _wait_owner(page, message: str, wait) -> None:
    page.bring_to_front()
    _beep()
    wait(message)


def _console_wait(message: str) -> None:
    input(f"\n>>> {message}\n    Press Enter here when done... ")


MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December"]
EDU_ANCHOR = re.compile(r"^(school|university|college|degree|discipline|major|field of study)$", re.I)
JOB_ANCHOR = re.compile(r"^(company( name)?|employer|job title|title|position)$", re.I)
# "To (Actual or Expected)" is Workday's end-of-degree date.
DATE_PART = re.compile(r"^(start|end|from|to)( date)?\s*(month|year)?\s*(\((actual or expected|expected|actual)\))?$", re.I)
STILL_RX = re.compile(r"still (a )?student|currently (attend|enrolled|studying)|^present$|i currently (attend|study)",
                      re.I)
EDU_DATE_ID = re.compile(r"(?<![\w-])(?:start|end)-(?:month|year)--\d+(?![\w-])")


def _has_end_date_box(found: list[dict]) -> bool:
    """Whether the form has its own boxes for a degree's end date (a month or year, not a single tick box)."""
    for f in found:
        label = re.sub(r"\s*[*✱]+\s*$", "", f.get("label") or "").strip()
        m = DATE_PART.match(label) or re.match(r"(?:education:\s*)?(end|to)( date)?\b", label, re.I)
        if m and m.group(1).lower() in ("end", "to") and f.get("kind") != "boolean" and f.get("visible") \
                and len(f.get("options") or []) != 1 and not STILL_RX.search(label):
            return True
    return False
LONG_LIST = 25        # a dropdown longer than this is searched by typing, not read whole
# ...when it is one of these (the answer is a name the list is sure to hold); other long lists keep their options.
TYPED_LISTS = {"country", "state", "city", "county", "location", "school", "major", "degree", "citizenship",
               "phone_country_code", "languages", "street_address", "zip", None}
# Lists that may show nothing until something is typed (places, schools): an empty read is not read again.
SEARCH_ONLY_LISTS = {"country", "state", "city", "county", "location", "school", "major", "street_address", "zip",
                     "phone_country_code"}
# Workday's job entries: "Work-Experience-1-panel" (some tenants: "Work-History-(Optional)-section").
WORK_GROUP = re.compile(r"work[- ](experience|history)", re.I)
# Workday's repeated entries ("Education-2-panel", "Certifications-1-panel", "Languages-1-panel", "Websites-1-panel").
REPEATED_GROUP = re.compile(r"^(education|certifications?|languages?|websites?)-\d+-panel$", re.I)
# Workday's skills box on My Experience ("Type to Add Skills").
SKILLS_BOX = re.compile(r"^\W*((type to add|add|enter|list|select)\s+(your\s+|relevant\s+|key\s+)?skills?|skills)\W*$", re.I)
SKILLS_MAX = 10
# A GPA box or question (Workday's "Overall Result (GPA)").
GPA_BOX = re.compile(r"\bgpa\b|grade point", re.I)
# After the posting's own, the fact base's skills a skills list is most likely to hold (Workday's list took Python;
# long phrases such as "data structures and algorithms" are rarely a row of it).
SKILLS_FIRST = ("Python", "Java", "C++", "Go", "Rust", "TypeScript", "JavaScript", "SQL", "Linux", "Git",
                "Docker", "PostgreSQL", "React", "Bash", "Redis", "nginx", "REST APIs", "PyTorch", "TensorFlow")


def _education_date(label: str, profile: dict, opts: list[str]) -> dict | None:
    """Start/end month or year in a form's education block."""
    m = DATE_PART.match(label)
    start = m.group(1).lower() in ("start", "from")
    key = "education.start" if start else "education.graduation"
    ym = answers.get(profile, key)
    if not start and len(opts) == 1 and STILL_RX.search(opts[0]):
        # "End Date: [x] Still Student?" - ticked while the degree is in progress
        still = bool(ym) and str(ym)[:7] >= time.strftime("%Y-%m")
        return {"action": "choose" if still else "skip", "value": opts[0] if still else None,
                "category": "education_dates", "why": "Graduation is still ahead." if still else ""}
    if not ym:
        return {"action": "ask", "value": None, "why": f"Set {key} (YYYY-MM).", "profile_key": key,
                "category": "education_dates"}
    part = (m.group(3) or "").lower()
    if not part:                                  # "Start Date" as a month list, a year list, or a whole date
        if opts and all(re.fullmatch(r"\d{4}", o.strip()) for o in opts[:5]):
            part = "year"
        elif opts and any(o.strip().lower().startswith(MONTHS[0][:3].lower()) for o in opts):
            part = "month"
        else:
            return {"action": "fill", "value": f"{MONTHS[int(str(ym)[5:7]) - 1]} {str(ym)[:4]}",
                    "category": "education_dates", "why": "From your education settings."}
    value = MONTHS[int(str(ym)[5:7]) - 1] if part == "month" else str(ym)[:4]
    if opts:
        hit = F._match(opts, value)
        if hit is None and part == "month":
            hit = F._match(opts, value[:3]) if F._match(opts, value[:3]) is not None else \
                F._match(opts, str(int(str(ym)[5:7])))
        if hit is None:
            return None
        value = opts[hit]
    return {"action": "choose" if opts else "fill", "value": value, "category": "education_dates",
            "why": "From your education settings."}


CURRENT_JOB = re.compile(r"current(ly)? (role|job|position|work|employ)|i (currently )?work here|^present$", re.I)


def _employment_field(label: str, kind: str, opts: list[str], required: bool, profile: dict) -> dict | None:
    """One field of a form's own job-history block (Greenhouse and Ashby: Company
    name, Title, Start date month/year, End date month/year, "Current role"),
    from the most recent job in history.employment. None = not a field this
    knows; the caller falls back to the bank. The first real run stopped on
    this block at four employers, and once typed the start-work date into it."""
    jobs = answers.employment(profile)
    need = {"action": "ask" if required else "skip", "value": None, "category": "work_history",
            "profile_key": "history.employment",
            "why": "Set history.employment (Company | Title | YYYY-MM | YYYY-MM; ...), most recent job first."}
    m = DATE_PART.match(label)
    company = re.match(r"^(company( name)?|employer)$", label, re.I)
    title = re.match(r"^(job title|title|position)$", label, re.I)
    if kind == "boolean" and CURRENT_JOB.search(label):
        on = bool(jobs) and jobs[0]["current"]
        return {"action": "choose" if on else "skip", "value": "Yes" if on else None, "category": "work_history",
                "why": "From history.employment." if on else "Your most recent job has ended."}
    if not (m or company or title):
        return None
    if not jobs:
        return need
    job = jobs[0]
    if company or title:
        value = job["company"] if company else job["title"]
        if not value:
            return need
        if opts:                               # "Title" as Mr / Ms / Dr is not a job title
            # Oracle: a list of name prefixes [DR., De, Frau, Mr., Ms. ...] got "De", found inside "Undergraduate
            # Software Dependability Research Intern" by the loose match.
            if sum(bool(re.match(r"\s*(mr|mrs|ms|miss|dr|prof|sir|madam|mx|frau|herr|senor|senora)\b", o, re.I))
                   for o in opts) >= 2:
                return None
            hit = F._match(opts, value)
            if hit is not None and not re.search(rf"(?<![A-Za-z]){re.escape(opts[hit].strip())}(?![A-Za-z])", value, re.I) \
                    and opts[hit].strip().lower() != value.strip().lower():
                hit = None                     # only a whole word or phrase of the title counts
            return None if hit is None else {"action": "choose", "value": opts[hit], "category": "work_history",
                                             "why": "Your most recent job (history.employment)."}
        return {"action": "fill", "value": value, "category": "work_history",
                "why": "Your most recent job (history.employment)."}
    start = m.group(1).lower() in ("start", "from")
    ym = job["start"] if start else job["end"]
    if not ym:
        if not start and job["current"]:
            return {"action": "skip", "value": None, "category": "work_history", "why": "Your current job has no end date."}
        return {**need, "why": f"history.employment has no {'start' if start else 'end'} month for {job['company']}; "
                               "add it (YYYY-MM)."}
    part = (m.group(3) or "").lower()
    if len(ym) == 4:                               # only the year is known
        if part == "year" or (not part and opts and all(re.fullmatch(r"\d{4}", o.strip()) for o in opts[:5])):
            hit = F._match(opts, ym) if opts else None
            return ({"action": "choose", "value": opts[hit], "category": "work_history", "why": "From history.employment."}
                    if opts and hit is not None else None if opts else
                    {"action": "fill", "value": ym, "category": "work_history", "why": "From history.employment."})
        return {**need, "why": f"history.employment has only the year for {job['company']}; add the month (YYYY-MM)."}
    if not part:
        if opts and all(re.fullmatch(r"\d{4}", o.strip()) for o in opts[:5]):
            part = "year"
        elif opts and any(o.strip().lower().startswith(MONTHS[0][:3].lower()) for o in opts):
            part = "month"
        else:
            return {"action": "fill", "value": f"{MONTHS[int(ym[5:7]) - 1]} {ym[:4]}", "category": "work_history",
                    "why": "From history.employment."}
    value = MONTHS[int(ym[5:7]) - 1] if part == "month" else ym[:4]
    if opts:
        hit = F._match(opts, value)
        if hit is None and part == "month":
            hit = F._match(opts, value[:3]) if F._match(opts, value[:3]) is not None else F._match(opts, str(int(ym[5:7])))
        if hit is None:
            return None
        value = opts[hit]
    return {"action": "choose" if opts else "fill", "value": value, "category": "work_history",
            "why": "From history.employment."}


IF_YES = re.compile(r"^\s*if (yes|so)\b|^\s*if you (answered|selected|said|chose|checked) \W?yes\b"
                    r"|^\s*if your (answer|response)( to the (previous|above|last) question)? (is|was) \W?yes\b", re.I)
IF_NO = re.compile(r"^\s*if (no|not)\b|^\s*if you (answered|selected|said|chose|checked) \W?no\b"
                   r"|^\s*if your (answer|response)( to the (previous|above|last) question)? (is|was) \W?no\b", re.I)


def _after_a_no(q: dict, plan: list[dict]) -> bool:
    """'If you answered "Yes" to the previous question, please list...' under a
    question the bank answered No: a text box gets N/A. Lists are still asked."""
    want = "no" if IF_YES.search(q["label"]) else "yes" if IF_NO.search(q["label"]) else None
    if q["kind"] not in ("text", "longtext") or q.get("options") or not want:
        return False
    prev = next((p for p in reversed(plan) if p["res"]["action"] in ("fill", "choose", "ask", "draft")), None)
    if not prev or prev["res"]["action"] not in ("fill", "choose"):
        return False
    v = prev["res"].get("value")
    return isinstance(v, str) and bool(answers.pick_option(want, [v]))


def _after_none_above(q: dict, plan: list[dict]) -> str | None:
    """'If you selected a response to the prior question other than "none of the above", please confirm...' under a
    question answered "None of the above": the list's own "Not applicable" / "none of the above" option. None when
    the question above was not answered that way."""
    opts = q.get("options") or []
    if not opts or not re.search(r"other than\W{0,3}none of the above|if you (did not|didn.?t) select\W{0,3}none of the above",
                                 q.get("label") or "", re.I):
        return None
    prev = next((p for p in reversed(plan) if p["res"]["action"] in ("fill", "choose", "ask", "draft")), None)
    if not prev or prev["res"]["action"] not in ("fill", "choose"):
        return None
    v = prev["res"].get("value")
    v = " ".join(v) if isinstance(v, list) else str(v or "")
    if not re.match(r"\s*none of the above\b", v, re.I):
        return None
    hit = [o for o in opts if re.search(r"\bnot applicable\b|\bi selected\W{0,3}none of the above", o, re.I)]
    return hit[0] if len(hit) == 1 else None


def _source_detail(q: dict, plan: list[dict], profile: dict) -> str | None:
    """A list right under "How did you hear about this position?" that asks which one: the bank's own source
    (hear_about_default, LinkedIn) when the list has it, else the list's "Other". None when the question above was
    not the source question or the list has neither."""
    opts = q.get("options") or []
    src = str(answers.get(profile, "hear_about_default") or "").strip()
    if not opts:
        # The text box that appears once "Other" is picked in that list. It may sit elsewhere on the page, so the last
        # "Other" answered on the page must be the source question's, and no other question may have been answered
        # "Other" after it.
        if not src or not re.match(r"\s*(please )?specify\b|\s*if other\b|\s*other\s*[:(]", q.get("label") or "", re.I):
            return None
        others = [p for p in plan if p["res"]["action"] in ("fill", "choose")
                  and str(p["res"].get("value") or "").strip().lower() == "other"]
        return src if others and others[-1]["res"].get("category") == "hear_about" else None
    prev = next((p for p in reversed(plan) if p["res"]["action"] in ("fill", "choose", "ask", "draft")), None)
    if not prev or prev["res"].get("category") != "hear_about" or prev["res"]["action"] not in ("fill", "choose"):
        return None
    src = str(answers.get(profile, "hear_about_default") or "").strip().lower()
    named = [o for o in opts if src and (src in o.lower() or o.strip().lower() in src)]
    if len(named) == 1:
        return named[0]
    other = [o for o in opts if re.match(r"\s*other\b", o, re.I)]
    return other[0] if len(other) == 1 else None


def skill_picks(job: dict | None, limit: int = SKILLS_MAX) -> list[str]:
    """Skills for a skills box: the fact base's safe terms, the ones the posting's title or description names first,
    then SKILLS_FIRST, then the shorter remaining terms; at most `limit`, never a phrase of more than three words."""
    try:
        from .. import factbase
        terms = [t for t in factbase.get().terms if t.status == "safe"]
    except Exception:  # noqa: BLE001 - no fact base, no skills
        return []
    by_lower = {t.canonical.lower(): t.canonical for t in terms}
    text = f"{(job or {}).get('title') or ''} {(job or {}).get('description') or ''}"
    asked = [t.canonical for t in terms if t.regex is not None and t.regex.search(text)]
    first = [by_lower[s.lower()] for s in SKILLS_FIRST if s.lower() in by_lower]
    rest = sorted((t.canonical for t in terms), key=len)
    out = []
    for c in asked + first + rest:
        if c not in out and len(c.split()) <= 3:
            out.append(c)
        if len(out) >= limit:
            break
    return out


def _add_workday_entries(page, profile: dict, log, first_seen: dict | None = None) -> dict:
    """On Workday's My Experience, an empty Work Experience section gets one entry per job in history.employment (most
    recent first, at most workday.MAX_WORK_ENTRIES) and an empty Education section one entry when the bank names a
    school; plan_answers then fills them (_work_entry_value, the education rules). `first_seen` (one dict per page)
    keeps what each section held at first sight, so a form that shows Add again only after an entry is saved gets
    the next entry on the next fill pass."""
    from . import workday
    emp = (profile.get("history") or {}).get("employment") or []
    edu = profile.get("education") or {}
    want = {"work": min(len(emp), workday.MAX_WORK_ENTRIES), "education": 1 if edu.get("school") else 0}
    if not any(want.values()):
        return {}
    try:
        return workday.add_entries(page, want, log, first_seen)
    except Exception as exc:  # noqa: BLE001 - an entry not added is caught by _verify_experience before the page is left
        log(f"  Workday entries not added: {type(exc).__name__}: {str(exc)[:80]}")
        return {}


def _entry_words(v) -> str:
    if isinstance(v, (list, tuple)):
        v = " ".join(str(x) for x in v)
    return " ".join(re.findall(r"[a-z0-9]+", str(v or "").lower()))


def _entry_holds(have, want) -> bool:
    """Whether a box (or an entry's text) holds the bank's value: the same words, or one held whole in the other."""
    h, w = _entry_words(have), _entry_words(want)
    if not w:
        return True
    return bool(h) and (h == w or f" {w} " in f" {h} " or (len(h) >= 4 and f" {h} " in f" {w} "))


def _date_gap(held, want) -> str | None:
    m = re.match(r"\s*(\d{4})(?:-(\d{1,2}))?", str(want or ""))
    nums = []
    for d in re.findall(r"\d+", str(held or "")):
        nums += [int(d[:-4]), int(d[-4:])] if len(d) in (5, 6) else [int(d)]    # "052026": month and year in one box
    if not m or not nums:
        return None
    y, mo = int(m.group(1)), int(m.group(2)) if m.group(2) else None
    years, months = [n for n in nums if n >= 1000], [n for n in nums if 1 <= n <= 12]
    if (years and y not in years) or (mo and months and mo not in months):
        return f"{str(held).strip()!r} is not {want}"
    return None


def _job_entry_gap(e: dict, job: dict) -> str | None:
    """Why a job entry is not bank job `job` (its title, company, From, To), or None. An empty box is no reason: the
    plan fills it from the job. An entry folded into a summary line is judged by its text."""
    boxes, text = e.get("boxes") or {}, e.get("text") or ""
    for label, field in (("Job Title", "title"), ("Company", "company")):
        held = text if boxes.get(label) is None else boxes[label]
        if str(held).strip() and not _entry_holds(held, job.get(field)):
            return f"{label} {str(held).strip()[:40]!r} is not {job.get(field)!r}"
    for label, field in (("From", "start"), ("To", "end")):
        why = _date_gap(boxes.get(label), job.get(field))
        if why:
            return f"{label} {why}"
    return None


def _school_entry_gap(e: dict, edu: dict) -> str | None:
    """Why an education entry is not the bank's degree (school, From, To), or None; an empty box is no reason."""
    boxes, text = e.get("boxes") or {}, e.get("text") or ""
    held = text if boxes.get("School or University") is None else boxes["School or University"]
    if str(held).strip() and not _entry_holds(held, edu.get("school")):
        return f"School or University {str(held).strip()[:40]!r} is not {edu.get('school')!r}"
    for label, field in (("From", "start"), ("To (Actual or Expected)", "graduation"), ("To", "graduation")):
        why = _date_gap(boxes.get(label), edu.get(field))
        if why:
            return f"{label} {why}"
    return None


def _gpa_fits(held, required: bool) -> bool:
    v = str(held or "").strip()
    if not required:
        return not v
    try:
        return abs(float(v) - float(answers.GPA_REQUIRED)) < 1e-9
    except ValueError:
        return False


def _reconcile_experience(page, profile: dict, log, first_seen: dict, force: bool = False) -> None:
    """Once per Workday page, before it is planned: entries already in Work Experience and Education are made the
    bank's. Entry N must hold job N (title, company, From, To) and the education entry the bank's school and years;
    an empty box is filled by the plan. From the first entry that does not, and every entry past the bank's count,
    entries are deleted (the last first). The section is then the bot's own: add_entries tops it up to the bank's
    count, the plan fills entry N from job N and the read-back checks every entry against the bank. A section shown
    but not editable (Workday's Review step) is left to the read-back: nothing there can be deleted or typed."""
    from . import workday
    if first_seen.get("reconciled") and not force:
        return
    first_seen["reconciled"] = True
    emp = ((profile.get("history") or {}).get("employment") or [])[:workday.MAX_WORK_ENTRIES]
    edu = profile.get("education") or {}
    for key, wants in (("work", emp), ("education", [edu] if edu.get("school") else [])):
        if not wants:
            continue                       # the bank holds nothing for this section: what is there stays
        entries = workday.read_entries(page, key)
        if not entries or any(e.get("readonly") for e in entries):
            continue                       # none, or shown and not editable (the Review step): the read-back judges them
        title = workday.ENTRY_SECTIONS[key][1]
        gaps = []
        for i, e in enumerate(entries, 1):
            if i > len(wants):
                gaps.append(f"{title} {i} is past the bank's {len(wants)}")
            else:
                why = (_job_entry_gap if key == "work" else _school_entry_gap)(e, wants[i - 1])
                gaps.append(f"{title} {i}: {why}" if why else None)
        bad = next((i for i, g in enumerate(gaps, 1) if g), None)
        if bad is not None:
            which = f"entry {bad}" if bad == len(entries) else f"entries {bad} to {len(entries)}"
            log(f"   {title} came with entries that are not the bank's ({'; '.join(g for g in gaps if g)[:240]}); "
                f"deleting {which}")
            for n in range(len(entries), bad - 1, -1):     # the last first, so the numbers still to go do not move
                if workday.delete_entry(page, key, n):
                    log(f"   deleted {title} {n}")
                else:
                    log(f"   {title} {n} could not be deleted")
                    break
        first_seen[key] = 0                # the bot's own from here: topped up to the bank's count, checked against it


def _experience_findings(page, profile: dict, first_seen: dict | None = None) -> list[dict]:
    """What My Experience would send that is blank or not the bank's, one {msg, key, n, label, clear} each. On a page
    with a Work Experience or Education section: a section left empty while the bank has jobs or a school; an entry
    past the bank's count (`delete`); in an entry that is the bot's own (the section was empty at first sight, or
    _reconcile_experience made it so), entry N's job title and company (and the year of From / To) must be job N's,
    and the education entry's school must be the bank's, its degree and field of study not empty; in an entry
    already there, the job title, company or school must not be empty, and a job entry that is not job N is marked
    `rebuild` (_reconcile_experience runs again). An education entry's GPA box must be empty when optional and
    answers.GPA_REQUIRED when required. An entry folded into a summary line after its own Save is judged by its
    text. A skills box ("Type to Add Skills") must show at least one pick. `clear` marks a wrong value in an entry
    the bot added: it is emptied before the entry is filled again."""
    from . import workday
    first_seen = first_seen or {}
    emp = (profile.get("history") or {}).get("employment") or []
    edu = profile.get("education") or {}
    found = []
    for key, wanted in (("work", min(len(emp), workday.MAX_WORK_ENTRIES)), ("education", 1 if edu.get("school") else 0)):
        entries = workday.read_entries(page, key)
        if entries is None:
            continue
        title = workday.ENTRY_SECTIONS[key][1]
        if wanted and not entries:
            found.append({"msg": f"{title} has no entry", "key": key, "n": 0, "label": "", "clear": False})
            continue
        ours = not first_seen.get(key)

        def note(n, label, msg, wrong):
            found.append({"msg": f"{title} {n}: {label} {msg}", "key": key, "n": n, "label": label,
                          "clear": bool(ours and wrong)})
        for i, e in enumerate(entries, 1):
            boxes, text = e.get("boxes") or {}, e.get("text") or ""
            if wanted and i > wanted:
                found.append({"msg": f"{title} {i} is past the bank's {wanted}", "key": key, "n": i, "label": "",
                              "clear": False, "delete": True})
                continue

            def has(label, want=None):
                v = boxes.get(label)
                if v is None:                      # no such box: folded into a summary, or this tenant has none
                    return _entry_holds(text, want) if want else True
                return _entry_holds(v, want) if want else bool(str(v).strip())
            if key == "work":
                why = _job_entry_gap(e, emp[i - 1]) if not ours and wanted else None
                if why:
                    # An entry already there that is not job N: rebuilt from the bank, never sent.
                    found.append({"msg": f"{title} {i}: {why}", "key": key, "n": i, "label": "", "clear": False,
                                  "rebuild": True})
                    continue
                job = emp[i - 1] if ours and i <= len(emp) else None
                for label, field in (("Job Title", "title"), ("Company", "company")):
                    if not has(label, job.get(field) if job else None):
                        filled = bool(str(boxes.get(label) or "").strip())
                        note(i, label, f"is not {job.get(field)!r}" if job else "is empty", filled)
                if job:
                    for label, field in (("From", "start"), ("To", "end")):
                        year = str(job.get(field) or "")[:4]
                        if year.isdigit() and boxes.get(label) is not None and year not in str(boxes.get(label)):
                            note(i, label, f"is not {job.get(field)}", bool(str(boxes.get(label)).strip()))
            else:
                want = edu.get("school") if ours and i == 1 else None
                if not has("School or University", want):
                    note(i, "School or University", "is not the bank's" if want else "is empty",
                         bool(str(boxes.get("School or University") or "").strip()))
                if ours and i == 1:
                    for label in ("Degree", "Field of Study"):
                        if boxes.get(label) is not None and not str(boxes.get(label)).strip():
                            note(i, label, "is empty", False)
                for label, v in boxes.items():
                    required = label in (e.get("req") or [])
                    # a read-only entry (the Review step) does not say whether the box was required: empty or 3.5
                    fits = _gpa_fits(v, required) or bool(e.get("readonly") and _gpa_fits(v, True))
                    if GPA_BOX.search(label) and not fits:
                        need = answers.GPA_REQUIRED if required else "empty"
                        found.append({"msg": f"{title} {i}: {label} is {str(v).strip() or 'empty'!r}, not {need}",
                                      "key": key, "n": i, "label": label, "clear": False})
    chips = workday.read_skills(page)
    if chips is not None and not chips and skill_picks(None):
        found.append({"msg": "Skills has no skill picked", "key": "skills", "n": 0, "label": "Skills", "clear": False,
                      "optional": not _skills_required(page)})
    return found


def _skills_required(page) -> bool:
    """Whether Workday's Skills box is required (its search box says aria-required); unknown counts as required."""
    try:
        return bool(page.evaluate("() => { const e = document.querySelector('[data-automation-id=formField-skills] input');"
                                  " return !e || e.getAttribute('aria-required') !== 'false'; }"))
    except Exception:  # noqa: BLE001
        return True


def _experience_gaps(page, profile: dict, first_seen: dict | None = None) -> list[str]:
    """_experience_findings as messages."""
    return [f["msg"] for f in _experience_findings(page, profile, first_seen)]


def _verify_experience(page, job: dict, profile: dict, memory, sorter, page_flags, resume, log, owner,
                       first_seen: dict) -> None:
    from . import workday
    found = _experience_findings(page, profile, first_seen)
    if not found:
        return
    log("   My Experience is not the bank's yet: " + "; ".join(f["msg"] for f in found)[:300] + " - filling it again")
    for f in found:
        if f["clear"]:                     # a wrong value in an entry the bot added: emptied, so the plan fills it again
            workday.clear_box(page, f["key"], f["n"], f["label"])
    stale = sorted((f for f in found if f.get("delete")), key=lambda f: -f["n"])
    for f in stale:                        # the last first, so the numbers of the ones still to go do not move
        if workday.delete_entry(page, f["key"], f["n"]):
            log(f"   deleted {f['msg']}")
    if any(f.get("rebuild") for f in found):
        _reconcile_experience(page, profile, log, first_seen, force=True)
    _add_workday_entries(page, profile, log, first_seen)
    fill_plan(page, plan_answers(page, job, profile, memory, sorter, page_flags), resume, typed=True)
    workday.save_entries(page, log)
    left = _experience_findings(page, profile, first_seen)
    gaps = [f["msg"] for f in left if not f.get("optional")]
    if [f for f in left if f.get("optional")]:
        # An optional Skills box the list would not fill twice: left empty, never a reason to drop the application.
        log("   Skills (optional) took none of the bank's skills; left empty")
    if gaps:
        log("   My Experience still not the bank's: " + "; ".join(gaps)[:300])
        owner("failed", "Work Experience or Education would have gone blank or wrong ("
              + "; ".join(gaps)[:200] + "); nothing was sent.")
    else:
        log("   My Experience holds the bank's jobs and education now")


CERT_NAME_BOX = re.compile(r"(name of (the )?certifi(cation|cate)|certifi(cation|cate) name)\b", re.I)

# Job entries outside Workday: "Company Name (required)", "Position", "Company Website", "Company Phone Number", the
# company's address, "Start Date", "End Date", "Reason for Leaving", once per job.
EMP_COMPANY = re.compile(r"(company|employer|organi[sz]ation)( name)?|name of (company|employer)", re.I)
EMP_TITLE = re.compile(r"(position|job title|title|position title|role)", re.I)
EMP_EDU = re.compile(r"school|university|college|education|degree|area of study|major|field of study|gpa", re.I)
EMP_ADDRESS = re.compile(r"country|city|state|county|province|zip|postal|address line \d|address|street", re.I)


def _emp_label(label: str) -> str:
    s = re.sub(r"^\s*employment\s*:\s*", "", label or "", flags=re.I)
    s = re.sub(r"\((required|optional)\)|[*✱]", " ", s, flags=re.I)
    s = re.sub(r"\s+(select an? \w+|united states)$", "", s.strip(), flags=re.I)  # a list's shown value in its label
    return " ".join(s.split()).strip(" :")


def _emp_entries(found: list) -> dict:
    """{field jf: entry number} for the job entries of a form outside Workday: an entry starts at a company box with a
    position box a few fields after it, and holds the employment boxes up to the next entry or the education block."""
    out, n, inside = {}, 0, False
    shown = [g for g in found if g.get("visible") and g.get("kind") != "file" and not WORK_GROUP.match(g.get("group") or "")]
    for i, g in enumerate(shown):
        lab = _emp_label(g.get("label") or "")
        if re.fullmatch(EMP_COMPANY.pattern, lab, re.I) and g.get("kind") in ("text", "combobox") \
                and any(re.fullmatch(EMP_TITLE.pattern, _emp_label(h.get("label") or ""), re.I) for h in shown[i + 1:i + 6]):
            n, inside = n + 1, True
        elif inside and EMP_EDU.search(lab) and not re.search(r"company|employer", lab, re.I):
            inside = False
        if inside:
            out[g["jf"]] = n
    return out if n else {}


def _emp_box(profile: dict, n: int, label: str, f: dict):
    """The plan entry for box `label` of job entry `n` (history.employment, most recent first), or None to leave it to
    the usual chain."""
    emp = [e for e in ((profile.get("history") or {}).get("employment") or []) if isinstance(e, dict)]
    lab = _emp_label(label)
    low = lab.lower()
    opts = f.get("options") or []
    skip = {"action": "skip", "value": None, "category": "work_history"}
    if re.search(r"currently (work|employ)", low) or any(re.search(r"currently (working|employed) here", str(o), re.I)
                                                          for o in opts):
        return {**skip, "why": "The 'currently working here' box is never ticked."}
    if not (0 < n <= len(emp)):
        return {**skip, "why": "No such job in history.employment."} if not f.get("required") else None
    e = emp[n - 1]

    def month_year(v):
        m = re.fullmatch(r"(\d{4})-(\d{2})", str(v or "").strip())
        if not m:
            return None
        if f.get("control") == "input:date":
            return f"{m.group(1)}-{m.group(2)}-01"
        if f.get("control") == "input:month":
            return f"{m.group(1)}-{m.group(2)}"
        return f"{MONTHS[int(m.group(2)) - 1]} {m.group(1)}"

    def fill(v, why):
        return {"action": "fill", "value": v, "category": "work_history", "why": why} if v else None

    if re.fullmatch(EMP_COMPANY.pattern, lab, re.I):
        return fill(e.get("company"), f"Job {n} in history.employment.")
    if re.fullmatch(EMP_TITLE.pattern, lab, re.I):
        return fill(e.get("title"), f"Job {n} in history.employment.")
    if re.fullmatch(r"(start date|start|from|date started|employment start date)", low):
        return fill(month_year(e.get("start")), f"Job {n}'s start.")
    if re.fullmatch(r"(end date|end|to|date ended|employment end date)", low) and not e.get("current"):
        return fill(month_year(e.get("end")), f"Job {n}'s end.")
    if re.fullmatch(r"(job |role )?(responsibilities|duties|description|summary of (duties|responsibilities))"
                    r"( and achievements)?", low):
        return fill(e.get("description"), f"Job {n}'s description.")
    if re.fullmatch(r"reason for leaving", low):
        return fill("The internship ended.", "Every job in history.employment was a fixed-term internship.")
    # Where the job was and how.
    if re.fullmatch(r"(job |work |company |employer )?location|city,? state|city and state", low):
        return fill(e.get("location"), f"Job {n}'s location.")
    if re.search(r"\bremote\b|work (arrangement|setting|type|mode|model)|on-?site|in[- ]office", low) \
            and e.get("remote") is not None:
        return _emp_remote(e, n, opts, f)
    if re.search(r"website|\burl\b|phone|fax|supervisor'?s? (phone|email)", low):
        return {**skip, "why": "The company's own contact details are not in the bank."} if not f.get("required") else None
    if EMP_ADDRESS.search(low):
        if re.match(r"country", low):
            if opts:
                hit = [o for o in opts if re.match(r"\s*(united states|usa?\b|u\.s\.)", str(o), re.I)]
                return {"action": "choose", "value": hit[0], "category": "work_history",
                        "why": "Every job in history.employment was in the United States."} if hit else None
            return fill("United States", "Every job in history.employment was in the United States.")
        where = str(e.get("location") or "")
        if re.match(r"city", low) and where:
            return fill(where.split(",")[0].strip(), f"Job {n}'s location.")
        if re.match(r"state|province", low) and "," in where:
            st = where.split(",")[1].strip()
            full = F.US_STATES.get(st.upper())
            code = next((k for k, v in F.US_STATES.items() if v.casefold() == st.casefold()), st.upper())
            if code in F.US_STATES and opts:
                names = {code.casefold(), F.US_STATES[code].casefold(), "us-" + code.casefold(),
                         "usa-" + code.casefold()}
                exact = [o for o in opts if str(o).strip().casefold() in names]
                if len(exact) == 1:
                    return {"action": "choose", "value": exact[0], "category": "work_history",
                            "why": f"State from job {n}'s location."}
            got = fill(st, f"Job {n}'s location.")
            if got and full:
                # A list of full names read without its rows: "TX" and "MD" typed into Paylocity's lists were refused.
                got = {**got, "value": full, "fallback": [st]} if f.get("kind") in ("combobox", "listbutton", "select") \
                    else got
            return got
        return {**skip, "why": "The company's address is not in the bank; the owner's own is not it."} \
            if not f.get("required") else None
    return None


def _emp_remote(e: dict, n: int, opts: list, f: dict):
    """Job n's "Remote?" / work-arrangement box from its `remote` setting (true or false)."""
    remote = bool(e.get("remote"))
    why = f"Job {n} was {'remote' if remote else 'on site'} (history.employment)."
    if f.get("kind") == "checkbox" and not opts:
        return {"action": "skip", "value": None, "category": "work_history", "why": why} if not remote else None
    if opts:
        want = r"\s*(remote|fully remote|yes)\b" if remote else r"\s*(on-?site|in[- ]?(office|person)|office|no)\b"
        hit = [o for o in opts if re.match(want, str(o), re.I)]
        return {"action": "choose", "value": hit[0], "category": "work_history", "why": why} if hit else None
    return {"action": "fill", "value": "Remote" if remote else "On-site", "category": "work_history", "why": why}


def _pick_month(opts: list, month: int):
    """The option of a month list that is `month` (1-12): its name, short name or number."""
    names = MONTHS[month - 1].lower()
    for o in opts:
        t = str(o).strip().lower()
        if t == names or t[:3] == names[:3] and len(t) <= 4 or re.fullmatch(rf"0?{month}", t):
            return o
    return None


def _oracle_entry_box(profile: dict, kind: str, n: int, label: str, f: dict):
    """The plan entry for one box of an Oracle Work and Education History entry, or None for the usual chain. `kind` is
    "experience" (job n of history.employment) or "education" (the bank's degree). The dates are two lists each: the
    month list named by the date ("Start Date") and the year list ("Start Date Year")."""
    lab = _emp_label(label)
    low = lab.lower()
    opts = f.get("options") or []
    if kind == "experience":
        emp = [e for e in ((profile.get("history") or {}).get("employment") or []) if isinstance(e, dict)]
        if not (0 < n <= len(emp)):
            return None
        e = emp[n - 1]
        start, end = e.get("start"), (None if e.get("current") else e.get("end"))
        why = f"Job {n} in history.employment."
    else:
        edu = profile.get("education") or {}
        start, end = edu.get("start"), edu.get("graduation")
        why = "The bank's degree (education.*)."
    m = re.fullmatch(r"(start|from|begin\w*|end|to|graduation|completion|projected completion|expected completion)"
                     r"( date)?( (month|year))?", low)
    if m:
        which = start if re.match(r"(start|from|begin)", low) else end
        mm = re.fullmatch(r"(\d{4})-(\d{2})", str(which or ""))
        if not mm:
            return None
        year, month = mm.group(1), int(mm.group(2))
        if low.endswith("year"):
            hit = [o for o in opts if str(o).strip() == year]
            value = hit[0] if hit else year
        elif f.get("control") in ("input:date", "input:month"):
            return {"action": "fill", "value": f"{year}-{month:02d}" + ("-01" if f.get("control") == "input:date" else ""),
                    "category": "work_history", "why": why}
        else:
            value = _pick_month(opts, month) if opts else MONTHS[month - 1]
            if value is None:
                return None
        return {"action": "choose" if opts else "fill", "value": value, "category": "work_history", "why": why}
    if kind == "experience":
        if re.fullmatch(r"(employer|company)( name)?|employer or company name", low):
            return {"action": "fill", "value": emp[n - 1].get("company"), "category": "work_history", "why": why}
        if re.fullmatch(r"(job )?title|position( title)?|job name", low):
            return {"action": "fill", "value": emp[n - 1].get("title"), "category": "work_history", "why": why}
        if re.search(r"current(ly)? (job|employer|position)|i currently work", low):
            return {"action": "skip", "value": None, "category": "work_history", "why": "Never ticked."}
        return _emp_box(profile, n, label, f)
    edu = profile.get("education") or {}
    if re.fullmatch(r"(school|institution|educational (institution|establishment)|university|college)( name)?", low):
        v = edu.get("school")
        if opts:
            hit = [o for o in opts if str(v or "").lower() in str(o).lower()]
            return {"action": "choose", "value": hit[0], "category": "school", "why": why} if hit else None
        return {"action": "fill", "value": v, "category": "school", "why": why} if v else None
    if re.fullmatch(r"(major|area of study|field of study|concentration|discipline|specialization|program)( name)?",
                    low):
        v = edu.get("major")
        if opts:
            hit = [o for o in opts if str(v or "").lower() == str(o).strip().lower()] or \
                  [o for o in opts if str(v or "").lower() in str(o).lower()]
            return {"action": "choose", "value": hit[0], "category": "major", "why": why} if hit else None
        return {"action": "fill", "value": v, "category": "major", "why": why} if v else None
    if re.fullmatch(r"degree( name| type)?|qualification", low):
        v = str(edu.get("degree") or "")
        if opts:
            kind_ = "science" if re.search(r"science", v, re.I) else "arts" if re.search(r"\barts\b", v, re.I) else ""
            hit = [o for o in opts if str(o).strip().lower() == v.lower()] or \
                  [o for o in opts if re.search(r"bachelor|\bB\.?S\b", str(o), re.I)
                   and (not kind_ or re.search(kind_, str(o), re.I))]
            return {"action": "choose", "value": hit[0], "category": "degree", "why": why} if hit else None
        return {"action": "fill", "value": v, "category": "degree", "why": why} if v else None
    if EMP_ADDRESS.search(low):
        if re.match(r"country", low):
            hit = [o for o in opts if re.match(r"\s*(united states|usa?\b|u\.s\.)", str(o), re.I)]
            if opts:
                return {"action": "choose", "value": hit[0], "category": "school", "why": why} if hit else None
            return {"action": "fill", "value": "United States", "category": "school", "why": why}
        return {"action": "skip", "value": None, "category": "school",
                "why": "The school's address is not in the bank."} if not f.get("required") else None
    return None


ORACLE_ENTRY_MAX = 4


def _add_oracle_entries(page, job: dict, profile: dict, memory, sorter, page_flags, resume, log) -> dict:
    """An empty required Work and Education History block on an Oracle form is given the bank's jobs (up to
    ORACLE_ENTRY_MAX) and its degree, one inline form at a time: ADD, plan the form's own boxes (job, school and
    dates here; anything else through the usual chain), fill, then the form's own save. Never raises."""
    from . import oracle
    out = {"experience": 0, "education": 0}
    try:
        need = oracle.timeline_needs(page)
        if not any(need.values()):
            return out
        emp = [e for e in ((profile.get("history") or {}).get("employment") or []) if isinstance(e, dict)]
        todo = [("experience", i + 1) for i in range(min(len(emp), ORACLE_ENTRY_MAX))] if need.get("experience") else []
        if need.get("education") and (profile.get("education") or {}).get("school"):
            todo.append(("education", 1))
        for kind, n in todo:
            if not oracle.open_timeline(page, kind):
                log(f"   Oracle: the {kind} form did not open")
                break
            plan = plan_answers(page, job, profile, memory, sorter, page_flags, within=oracle.TIMELINE_FORM,
                                entry=(kind, n))
            stops = fill_plan(page, plan, resume, typed=True)
            if not oracle.save_timeline(page):
                log(f"   Oracle: {kind} entry {n} was not taken"
                    + (f" (still wanted: {'; '.join(str((x.get('q') or {}).get('label'))[:40] for x in stops[:3])})"
                       if stops else ""))
                break
            out[kind] += 1
    except Exception as e:  # noqa: BLE001 - the form's own message still names the empty half
        log(f"   Oracle entries not added: {type(e).__name__}")
    if out["experience"] or out["education"]:
        log(f"   Oracle: added {out['experience']} experience and {out['education']} education entr"
            f"{'y' if sum(out.values()) == 1 else 'ies'}")
    return out


def _cert_shown(page, f: dict) -> str:
    """What a certification entry's list shows now: its read-back, else the text its label carries after the star
    (Avature's select2 writes the chosen option into the label: "Name of Certification * Security+ - CompTIA")."""
    try:
        cur = F.read_back(page, f)
    except Exception:  # noqa: BLE001
        cur = None
    if isinstance(cur, list):
        cur = cur[0] if len(cur) == 1 else None
    if cur and not re.match(r"\s*(select|choose|search|--)", str(cur), re.I):
        return str(cur).strip()
    parts = re.split(r"\s*[*✱]\s*", f.get("label") or "", maxsplit=1)
    tail = parts[1].strip() if len(parts) > 1 else ""
    return "" if re.match(r"(select|choose|search)", tail, re.I) else tail


def _cert_entry(page, f: dict, found: list, profile: dict, seen: dict):
    from ..answers import _cert_option
    held = [str(c) for c in ((profile.get("education") or {}).get("certifications") or [])]
    if not held:
        return None
    if "shown" not in seen:
        seen["shown"] = {}
        for g in found:
            if CERT_NAME_BOX.match(g.get("label") or "") and g.get("visible"):
                s = _cert_shown(page, g)
                hit = next((c for c in held if s and _cert_option([s], [c])), None)
                if hit:
                    seen["shown"][g["jf"]] = (hit, s)
        seen["used"] = {c for c, _ in seen["shown"].values()}
    if f["jf"] in seen["shown"]:
        cert, s = seen["shown"][f["jf"]]
        return {"action": "kept", "value": s, "category": "certifications",
                "why": f"The entry already shows {cert}, which the owner holds."}
    opts = [o for o in (f.get("options") or []) if not re.match(r"\s*(searching|loading)", str(o), re.I)]
    for c in held:
        if c in seen["used"]:
            continue
        o = _cert_option(opts, [c]) if opts else None
        if o:
            seen["used"].add(c)
            return {"action": "choose", "value": o, "category": "certifications",
                    "why": f"The next held certification no other entry shows ({c})."}
    if seen["used"] and not any(c not in seen["used"] for c in held):
        return {"action": "skip", "value": None, "category": "certifications",
                "why": "Every certification the owner holds is already on another entry."}
    return None


def _work_entry_value(profile: dict, group: str, label: str, f: dict):
    """What a box of an empty Work Experience entry takes from history.employment, or None."""
    emp = (profile.get("history") or {}).get("employment") or []
    m = re.search(r"(\d+)", group or "")
    n = int(m.group(1)) if m else 1
    if not (0 < n <= len(emp)):
        return None
    e = emp[n - 1]
    low = label.lower().strip(" *:")

    def iso(v):
        v = str(v or "").strip()
        if re.fullmatch(r"\d{4}-\d{2}", v):
            return v + "-01"
        if re.fullmatch(r"\d{4}", v):
            return v + "-01-01"
        return v or None

    if low in ("job title", "title", "position"):
        return e.get("title")
    if low in ("company", "company name", "employer"):
        return e.get("company")
    if low == "from":
        return iso(e.get("start"))
    if low == "to" and not e.get("current"):
        return iso(e.get("end"))
    if "currently work here" in low:
        return "Yes" if e.get("current") else None
    if low in ("location", "job location", "city", "work location"):
        return e.get("location")
    if re.search(r"\bremote\b|work (arrangement|setting|type|mode)", low) and e.get("remote") is not None:
        return "Yes" if e.get("remote") else "No"
    if re.fullmatch(r"(role |job )?(description|responsibilities|duties)( and achievements| & achievements)?", low):
        return e.get("description")
    return None


DEAD_END_REASONS = ("No application form was found on the page, so", "No Submit button found on this page")


def on_posting_page(page, job: dict) -> bool:
    """The page in front of the bot is the posting's own address (its link or its apply link, query aside), not one the
    bot reached by clicking on from there."""
    from urllib.parse import urlparse

    def key(u: str) -> tuple:
        p = urlparse(u or "")
        return (p.hostname or "").lower(), (p.path or "").rstrip("/").lower()
    try:
        here = key(page.url)
    except Exception:  # noqa: BLE001
        return True
    return here in {key(job.get("url") or ""), key(apply_url(job) or "")}


def _dead_end(page, store, job: dict, h: "Handoff", url: str, log) -> "Handoff":
    """The Handoff that fits a page with no form to fill (filler/pagestate.py), or `h` unchanged."""
    from . import pagestate, queue
    try:
        # "Job application form ... You already applied for this job."
        said = _body(page, 6000)
        if ALREADY_RX.search(said):
            return Handoff("already_applied", "The site says you already applied to this posting.")
        # "Sorry, this job has expired" under a posting that still shows its Apply link
        if _closed_text(said):
            mark_gone(store, job)
            return Handoff("gone", "The posting is closed (the site says it is gone).")
    except Exception:  # noqa: BLE001
        pass
    try:
        state, why = pagestate.classify(page, job)
    except Exception:  # noqa: BLE001 - the classifier never turns a failure into a crash
        return h
    if state == "unknown":
        return h
    log(f"   the page is not an application form: {state.replace('_', ' ')} ({why})")
    if state == "closed" and why.startswith("the local model") and not on_posting_page(page, job):
        return Handoff("failed", "The page reached after Apply said it could not be found; the posting itself was not "
                                 "said to be closed, so it stays open. A later run tries again.")
    if state == "closed":
        mark_gone(store, job)
        return Handoff("gone", "The posting is closed (the site says it is gone).")
    if state == "job_list":
        return Handoff("gone", "The link leads to a list of openings or a careers home, not this posting; likely closed.")
    if state in ("other_system", "alert_signup"):
        reason = ("applied for on a hiring system the bot does not drive" if state == "other_system"
                  else "reached only through a job-alert or talent-community sign-up, not an application form")
        queue.label(store, job, "ineligible", reason, url=url)
        return Handoff("ineligible", f"{posting_reason(reason)}; the bot does not apply.")
    if state == "owner_account":
        return Handoff("signin", "This employer's careers site asks for its own account or an outside sign-in before any "
                                 "form; sign in there once in the bot's Chrome and a later run continues.")
    if state == "outage":
        return Handoff("failed", "The site shows a maintenance or interruption page; a later run tries again.")
    return h


def _shaped_for_box(f: dict, res: dict) -> dict:
    """The answer written the way this box takes it."""
    v = res.get("value")
    need = re.search(r"at least (\d+) characters?", f.get("error") or "", re.I)
    if need and res.get("action") == "fill" and isinstance(v, str) and len(v.strip()) < int(need.group(1)) \
            and v.strip().upper() in ("N/A", "NA", "NONE", "NO"):
        # The form's own message refuses "N/A".
        res = {**res, "value": "Not applicable"}
        v = "Not applicable"
    if res.get("action") != "fill" or not isinstance(v, str) or f.get("kind") not in ("text", "number"):
        return res
    hint = f"{f.get('hint') or ''} {f.get('name') or ''}"
    out = v
    if res.get("category") in ("salary", "total_comp"):
        nums = [n.strip() for n in re.findall(r"\$?\s?\d[\d,]*(?:\.\d+)?\s?[kK]?", v)]
        low, high = bool(re.search(r"min", hint, re.I)), bool(re.search(r"max", hint, re.I))
        if len(nums) >= 2 and low != high:                 # one end of a range, in a box that names which end
            out = nums[0] if low else nums[-1]
    if res.get("category") in ("salary", "total_comp") and (f.get("control") == "input:number" or f.get("kind") == "number"
                                                                 or f.get("digits")):
        # A box that takes digits only: the first figure, without sign or commas.
        m = re.search(r"\d[\d,]*(?:\.\d+)?", out)
        if m:
            out = m.group(0).replace(",", "")
    ph = re.sub(r"\s+", "", f.get("placeholder") or "").upper()
    if res.get("category") in ("graduation", "start_date", "education_date", "education_dates", "end_date"):
        out = policy.date_format(out, ph, _month_year)
    if ph in ("MM/DD/YYYY", "DD/MM/YYYY") and not re.fullmatch(r"\d{1,2}/\d{1,2}/\d{4}", out.strip()):
        iso = F.as_iso_date(out)
        if iso:
            y, m, d = iso.split("-")
            out = f"{m}/{d}/{y}" if ph.startswith("MM") else f"{d}/{m}/{y}"
    return res if out == v else {**res, "value": out}


def _form_context(plan: list[dict], n: int = 8) -> list[str]:
    """The last answers given on this form, for a question that follows from them ("If yes, ..."). Private answers
    (name, contact, demographics) are left out."""
    out = []
    for p in plan:
        r, q = p["res"], p["q"]
        if r.get("action") not in ("fill", "choose") or r.get("value") in (None, "", []):
            continue
        label = " ".join((q.get("label") or "").split())
        if (r.get("category") or "") in PRIVATE_CATEGORIES or PRIVATE_LABEL.search(label) or r.get("category") == "salary":
            continue
        out.append(f"{label[:160]} -> {' '.join(str(r['value']).split())[:120]}")
    return out[-n:]


ASHBY_SYSTEM_FIELDS = {"_systemfield_name": "Full Name", "_systemfield_email": "Email", "_systemfield_phone": "Phone",
                       "_systemfield_location": "Location"}


def _sections(found: list[dict]) -> dict:
    """{field: "Education" | "Employment" | None}: the block each field sits in, from the anchor above it (a School or
    Company box, or the group's name)."""
    out, section = {}, None
    for f in found:
        if (not f.get("visible") and f.get("kind") != "file") or not f.get("label"):
            continue
        label = re.sub(r"\s*[*✱]+\s*$", "", f["label"]).strip()
        group = f.get("group") or ""
        if EDU_ANCHOR.match(label) or re.match(r"education", group, re.I):
            section = "Education"
        elif JOB_ANCHOR.match(label) or WORK_GROUP.match(group):
            section = "Employment"
        # Greenhouse names its education block's boxes in their ids ("start-year--0").
        out[f.get("jf")] = "Education" if EDU_DATE_ID.search(f.get("hint") or f.get("name") or "") else section
    return out


_ROUTE = threading.local()          # (job, profile, memory, sorter) of the posting this worker is planning


def _answer_from_rows(page, f: dict, p: dict) -> str | None:
    """A list planned without its rows (a Workday search prompt, or a list that opened empty) would not take the
    answer: read its rows now and answer the question again from them, by the bank's rules, or by the model when the
    model had already answered it. The row to pick, or None."""
    ctx = getattr(_ROUTE, "ctx", None)
    if ctx is None:
        return None
    job, profile, memory, sorter = ctx
    try:
        rows = (F.prompt_options(page, f) if f.get("control") == "prompt" else F.combo_options(page, f)) or []
        if not rows:
            F.clear_popups(page)
            try:
                page.locator(F._sel(f)).first.scroll_into_view_if_needed(timeout=2000)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(1500)
            rows = (F.prompt_options(page, f) if f.get("control") == "prompt" else F.combo_options(page, f)) or []
        F.clear_popups(page)
    except Exception:  # noqa: BLE001 - a list that cannot be read stays a stop
        return None
    rows = [r for r in rows if str(r).strip()]
    if not rows or len(rows) > 80:
        return None
    res = p["res"]
    q = {**p["q"], "options": rows, "kind": "select"}
    q.pop("widget", None)
    try:
        again = answers.resolve(q, profile, job.get("company") or "", job, sorter, memory)
        if again.get("action") not in ("choose", "fill") and (res.get("model_text") or res.get("decided")) \
                and res.get("category") not in drafts.NEVER_MODEL:
            again = drafts.choose(q, job, profile, res.get("category")) or again
        if again.get("value") not in rows and drafts.may_decide(q, res.get("category")) and res.get("category") in (
                "hear_about", "school", "city", "location", "graduation"):
            from .. import decide, factgate
            fact = drafts.fact_for(res["category"], profile, job)
            if not fact and not res.get("decided") and not res.get("model_text"):
                fact = str(res.get("value") or "")
            if fact:
                choice, confidence = decide.pick(q["label"], fact, rows)
                if choice in rows and confidence >= .95 and not factgate.contradiction(
                        q["label"], choice, profile, job.get("company") or ""):
                    return choice
    except Exception:  # noqa: BLE001
        return None
    value = again.get("value") if again.get("action") in ("choose", "fill") else None
    if isinstance(value, list):
        value = value[0] if len(value) == 1 else None
    return value if value in rows else None


def plan_answers(page, job: dict, profile: dict, memory, sorter, page_flags, only: set | None = None,
                 within: str | None = None, entry: tuple | None = None) -> list[dict]:
    """Every field with its question and the answer chosen for it. `only`: the label keys (diagnose._label_key) to
    plan, the rest left alone (the second pass for questions an answer drew: no essay is drafted again). `within`: a
    selector; only the fields inside it are planned. `entry`: ("experience" | "education", n) for an Oracle entry
    form."""
    company = job.get("company") or ""
    _ROUTE.ctx = (job, profile, memory, sorter)   # for fill_plan's second look at a list read without its rows
    plan = []
    section = None
    try:                                  # a list left open by the last field would be read as this field's options
        F.clear_popups(page)
    except Exception:  # noqa: BLE001
        pass
    meta.label_fields(page)               # Meta's boxes carry their captions in sibling elements only (meta.py)
    found = F.discover(page)
    # One prompt asking for several examples over separate boxes: each box gets a different bank essay, the first box
    # the first.
    numbered = any(re.match(r"\s*(second|third|fourth)\s+example\b", f.get("label") or "", re.I) for f in found)
    cert_seen: dict = {}                  # the certifications the page's entries already show (_cert_entry)
    emp_of = _emp_entries(found)          # job entries outside Workday, numbered before `only` narrows the page
    section_of = _sections(found)         # which block each field is in, read before `only` narrows the page
    end_boxes = _has_end_date_box(found)  # a "Still student?" tick beside them locks them (read before `only` too)
    if only is not None:
        from .diagnose import _label_key as _lk
        found = [f for f in found if _lk(f.get("label")) in only]
    if within:
        from .oracle import INSIDE_JS
        try:
            inside = set(page.evaluate(INSIDE_JS, within) or [])
        except Exception:  # noqa: BLE001
            inside = set()
        found = [f for f in found if f.get("jf") in inside]
    for f in found:
        if not f.get("visible") and f["kind"] != "file":
            continue
        if not f["label"]:
            continue
        label = re.sub(r"\s*[*✱]+\s*$", "", f["label"]).strip()
        sysname = ASHBY_SYSTEM_FIELDS.get(str(f.get("name") or ""))
        if sysname and f.get("kind") != "file" and not re.search(sysname.split()[-1], label, re.I):
            label = sysname
        group = f.get("group") or ""
        if f["kind"] == "file" and (re.search(r"resume|\bcv\b", group, re.I) or (
                re.match(r"upload a file", label, re.I) and re.match(r"attachments?-section$", group, re.I))) \
                and not re.search(r"cover|transcript|letter|portfolio|sample|certif", label, re.I) \
                and (re.match(r"resume", group, re.I)         # "Resume/CV and/or Cover Letter": the resume goes in
                     or not re.search(r"cover|transcript|letter|portfolio|sample|certif", group, re.I)) \
                and not re.search(r"resume|\bcv\b", label, re.I):
            # Workday's upload box is labelled "Upload a file (5MB max)" under a "Resume/CV" heading.
            label = "Resume/CV"
        elif f["kind"] == "file" and re.search(r"file-upload-input-ref|resume|(?<![a-z])cv(?![a-z])",
                                               str(f.get("hint") or ""), re.I) \
                and not re.search(r"resume|\bcv\b|cover|transcript|letter|portfolio|sample|certif|upload|attach|file|"
                                  r"document", label, re.I):
            # Workday's "Introduce yourself" page: the upload's label points at its Select-file button, so the file
            # box took the page's first label, "Country/Region", and stopped as a question nobody knew. A Workday
            # upload labelled as no kind of file is the resume box, and so is any upload whose own name or id says
            # resume.
            label = "Resume/CV"
        if SKILLS_BOX.match(label) and f.get("control") == "prompt":
            picks = skill_picks(job)
            if picks:
                plan.append({"field": {**f, "pick_any": True},
                             "q": {"label": label, "kind": f["kind"], "required": f["required"], "options": []},
                             "res": {"action": "choose", "value": picks, "category": "skills",
                                     "why": "Skills the fact base backs, the posting's own first; each one the list "
                                            "offers is picked and checked."}})
                continue
        if f["kind"] == "combobox" and "smartrecruiters.com" in _page_url(page) \
                and smartrecruiters.location_box(page, f):
            plan.append({"field": f, "q": {"label": label, "kind": f["kind"], "required": f["required"], "options": []},
                         "res": {"action": "kept", "value": None, "category": "city",
                                 "why": "The place picked from the site's own suggestions."}})
            continue
        if entry is not None:
            res_ = _oracle_entry_box(profile, entry[0], entry[1], f["label"], f)
            if res_ is not None:
                plan.append({"field": f, "q": {"label": f"{entry[0].title()} {entry[1]}: {_emp_label(f['label'])}",
                                               "kind": f["kind"], "required": f["required"],
                                               "options": f.get("options") or []},
                             "res": res_})
                continue
        if f.get("jf") in emp_of:
            n_ = emp_of[f["jf"]]
            res_ = _emp_box(profile, n_, f["label"], f)
            if res_ is not None:
                plan.append({"field": f, "q": {"label": f"Employment {n_}: {_emp_label(f['label'])}", "kind": f["kind"],
                                               "required": f["required"], "options": f.get("options") or []},
                             "res": res_})
                continue
        opts_ = [str(o).strip() for o in (f.get("options") or []) if str(o).strip()]
        if f["kind"] in ("select", "boolean", "multiselect") and opts_ and all(re.fullmatch(r"(i am )?currently (working|employed) here|current(ly)? (job|employer|"
                                               r"position)|i currently work here", o, re.I) for o in opts_):
            plan.append({"field": f, "q": {"label": label, "kind": f["kind"], "required": False, "options": opts_},
                         "res": {"action": "skip", "value": None, "category": "work_history",
                                 "why": "The 'currently working here' box of a job entry is never ticked."}})
            continue
        if CERT_NAME_BOX.match(label) and f["kind"] in ("select", "combobox", "listbutton"):
            # Not named `entry`: that is this function's argument, and a certificate box once overwrote it, so the
            # next field raised KeyError: 0.
            cert = _cert_entry(page, f, found, profile, cert_seen)
            if cert is not None:
                plan.append({"field": f, "q": {"label": CERT_NAME_BOX.match(label).group(0), "kind": f["kind"],
                                               "required": f["required"], "options": f.get("options") or []},
                             "res": cert})
                continue
        gpa_box = bool(GPA_BOX.search(label)) and f["kind"] != "file"
        if gpa_box and not f["required"]:
            held = F.read_back(page, f)
            typed_box = f["kind"] in ("text", "longtext", "number")
            plan.append({"field": f, "q": {"label": label, "kind": f["kind"], "required": False,
                                           "options": f.get("options") or []},
                         "res": {"action": "clear" if typed_box and held not in (None, "", []) else "skip",
                                 "value": None, "category": "gpa", "why": "Optional GPA: left empty."}})
            continue
        section = section_of.get(f.get("jf"), section)
        if REPEATED_GROUP.search(group) and not WORK_GROUP.match(group) and f["kind"] not in ("file",) \
                and not gpa_box:
            have = F.read_back(page, f)
            mine = None
            if isinstance(have, str) and have.strip():
                try:
                    mine = answers.resolve({"label": label, "kind": KIND_FOR_ROUTER.get(f["kind"], f["kind"]),
                                            "required": f["required"], "options": f.get("options") or []},
                                           profile, company, job, sorter, None).get("value")
                except Exception:  # noqa: BLE001
                    mine = None
            partial = (isinstance(mine, str) and isinstance(have, str) and have.strip().lower() != mine.strip().lower()
                       and mine.strip().lower().startswith(have.strip().lower()))
            if have not in (None, "", []) and not partial:
                plan.append({"field": f, "q": {"label": label, "kind": f["kind"], "required": f["required"],
                                               "options": f.get("options") or []},
                             "res": {"action": "kept", "value": have, "category": "prefilled",
                                     "why": "Already filled by Workday (an earlier application or the resume)."}})
                continue
        if WORK_GROUP.match(group):
            # A job entry (Workday's resume parse fills these): the bank holds
            # no job history, so keep what is there and stop only on a required gap.
            have = F.read_back(page, f) not in (None, "", [])
            res = {"action": "kept" if have else ("ask" if f["required"] else "skip"), "value": None,
                   "category": "work_history", "why": "From the resume parse." if have else
                   "A job entry the bank does not hold; fill it in."}
            if not have:
                filled = _work_entry_value(profile, group, label, f)
                if filled is not None:
                    res = {"action": "fill", "value": filled, "category": "work_history",
                           "why": "Your job history in the bank."}
                elif not f["required"]:
                    res["why"] = "Optional, and nothing in the bank for it."
            plan.append({"field": f, "q": {"label": f"Employment: {label}", "kind": f["kind"],
                                           "required": f["required"], "options": f.get("options") or []},
                         "res": res})
            continue
        if f.get("control") == "input:password" and meta.is_form(_page_url(page)):
            # Meta's account boxes are filled by meta.account_step with the shared login, never by the bank.
            plan.append({"field": f, "q": {"label": label, "kind": "text", "required": f["required"], "options": []},
                         "res": {"action": "skip", "value": None, "category": "password",
                                 "why": "Meta's account step fills this box with the shared login."}})
            continue
        if meta.is_form(_page_url(page)) and meta.handles(f):
            plan.append({"field": f, "q": {"label": label, "kind": f["kind"], "required": f["required"],
                                           "options": f.get("options") or []},
                         "res": {"action": "skip", "value": None, "category": "meta",
                                 "why": "Meta's own step fills this (resume, locations, phone code)."}})
            continue
        if meta.is_form(_page_url(page)) and meta.CHOICE_ANY.search(" ".join(f.get("options") or [])):
            plan.append({"field": f, "q": {"label": label, "kind": f["kind"], "required": f["required"],
                                           "options": f.get("options") or []},
                         "res": {"action": "skip", "value": None, "category": "password",
                                 "why": "Meta's account step makes this choice."}})
            continue
        if f.get("control") == "input:password":
            # A password box is never an answer, whatever its label ("Create Password", "Retype Password").
            plan.append({"field": f, "q": {"label": label, "kind": "text", "required": f["required"], "options": []},
                         "res": {"action": "ask" if f["required"] else "skip", "value": None, "category": "password",
                                 "why": "A password box; the bank never fills it."}})
            continue
        opts = f.get("options") or []
        typeahead = (f["kind"] == "combobox" and not opts and answers.rule_category(label) in TYPEAHEAD_FIELDS
                     and not re.search(r"\bstate\b.{0,12}\bcountry\b", label, re.I))     # Toshiba's codes
        if typeahead:
            # Oracle's address boxes list suggestions of the form "ZIP, City, County (...)" when opened; the answer is
            # the plain value, typed, and the suggestion that names it is picked.
            f["options"] = opts = []
        elif f.get("control") == "prompt":
            opts = []                    # searched by typing, never read whole
        elif f["kind"] in ("combobox", "listbutton") and not opts and not typeahead:
            opts = F.combo_options(page, f)
            cat_ = answers.rule_category(label)
            if not opts and f.get("required") and cat_ not in SEARCH_ONLY_LISTS:
                try:
                    page.wait_for_timeout(600)
                    opts = F.combo_options(page, f) or []
                except Exception:  # noqa: BLE001 - a page that cannot be read again stays as read
                    opts = []
            unnamed_long = cat_ is None and (len(opts) > 100 or not re.search(r"[a-z]{3}", label, re.I))
            if len(opts) > LONG_LIST and f["kind"] == "combobox" and (
                    (cat_ in TYPED_LISTS and cat_ is not None) or unnamed_long or len(opts) > 400):
                # Country, school, state: typed and matched. Any other long list is read whole.
                opts = []
            f["options"] = opts
        # Section-qualified wording, so "Start date year" in Employment is not
        # mistaken (or remembered) for the one in Education.
        qlabel = f"{section}: {label}" if section and DATE_PART.match(label) else label
        q = {"label": qlabel, "kind": KIND_FOR_ROUTER.get(f["kind"], f["kind"]), "required": f["required"],
             "options": opts, "flags": scan_question(label, "", opts), "page_flags": page_flags}
        if numbered and f["kind"] in ("text", "textarea", "longtext"):
            ordinal = {"first": 1, "second": 2, "third": 3, "fourth": 4}
            mo = re.match(r"\s*(first|second|third|fourth)\s+example\b", label, re.I)
            if mo:
                q["example_no"] = ordinal[mo.group(1).lower()]
                q["label"] = ("Give one accomplishment with quantitative metrics (the problem, the solution and the "
                              "result) that shows your exceptional ability.")
            elif re.search(r"\bexamples?\b", label, re.I) and len(label) > 80:
                q["example_no"] = 1
        if f["kind"] == "combobox" and not opts:
            q["kind"] = "text"
            if f.get("control") == "prompt":
                q["widget"] = "prompt"
        if f.get("multi"):
            q["kind"] = "multiselect"
        emp = _employment_field(label, f["kind"], opts, f["required"], profile) if section == "Employment" else None
        if end_boxes and (STILL_RX.search(label) or (len(opts) == 1 and STILL_RX.search(str(opts[0])))):
            res = {"action": "skip", "value": None, "category": "education_dates",
                   "why": "The end date is given; ticking this would lock it."}
        elif section == "Education" and DATE_PART.match(label) and f["kind"] != "boolean":
            res = _education_date(label, profile, opts) or answers.resolve(q, profile, company, job, sorter, memory)
            res.setdefault("category", "education_dates")
            res.setdefault("why", "")
        elif emp is not None:
            res = emp                      # a job-history block is filled from history.employment, never by a model
        else:
            res = answers.resolve(q, profile, company, job, sorter, memory)
            if res.get("method") in ("none", "similar") and res["action"] in ("ask", "draft") \
                    and not _is_trap({"q": q, "res": res}) and not res.get("remembered"):
                from .. import decide
                topic = decide.route(label)
                if topic[0]:
                    res = answers.resolve(q, profile, company, job, sorter, memory, topic=topic)
                    res["why"] = (res.get("why") or "") + f" (topic from the decision model, {topic[1]:.0%})"
        if res.get("clean_label"):
            # The model sees the question without the trap; its canary words are still checked in the answer.
            q = {**q, "label": res["clean_label"], "flags": None, "canaries": (res.get("guard") or {}).get("canaries") or []}
        if res.get("category") == "followup" and res["action"] == "ask" and _after_a_no(q, plan):
            res = {**res, "action": "fill", "value": "N/A", "why": "The question above was answered No."}
        elif res.get("category") == "followup" and res["action"] == "ask" and (na := _after_none_above(q, plan)):
            res = {**res, "action": "choose", "value": [na] if f["kind"] == "multiselect" else na,
                   "why": "The question above was answered 'None of the above'."}
        elif res.get("category") == "followup" and res["action"] == "ask" and (src := _source_detail(q, plan, profile)):
            res = {**res, "action": "choose" if (q.get("options") or opts) else "fill", "value": src,
                   "category": "hear_about",
                   "why": "Which one, under how you heard of the posting: your source, or Other when it is not listed."}
        if res["action"] == "draft" and f["kind"] == "date":
            res = {**res, "action": "ask", "why": "A date box is never written by a model."}
        elif res["action"] == "draft" and f["kind"] in ("combobox", "listbutton") and f.get("control") != "prompt" \
                and not (f.get("options") or opts):
            res = {**res, "action": "ask", "why": "A list whose options could not be read is never answered with prose."}
        if res["action"] == "draft" and (q.get("options") or opts) and f["kind"] not in ("text", "longtext", "date"):
            cat_ = res.get("category")
            res = drafts.choose(q, job, profile, cat_) or {
                **res, "action": "ask", "why": "A list no rule answers and the model could not choose from."}
            if res.get("action") in ("choose", "fill") and cat_:
                res.setdefault("category", cat_)
        if res["action"] == "draft":
            res = drafts.draft(q, job, profile, memory, res.get("category")) or {
                **res, "action": "ask", "why": res.get("why") or "Needs writing; no draft could be made."}
            if res.get("model_text"):
                res.setdefault("category", "drafted")
        elif res["action"] == "ask" and q["required"] and not _is_trap({"q": q, "res": res}) \
                and res.get("category") not in drafts.NEVER_MODEL \
                and not (q.get("options") and res.get("category") in drafts.OWNER_FACTS) \
                and F.read_back(page, f) in (None, "", []):          # never over the site's own autofill
            cat = res.get("category")
            # A list question goes straight to the last resort below. A technical question keeps its own short prompt.
            guess = ((drafts.choose(q, job, profile, cat) if drafts.KNOWLEDGE.search(q.get("label") or "") else None)
                     if q.get("options")
                     else drafts.draft(q, job, profile, memory, cat)
                     if q["kind"] in ("text", "longtext") and f["kind"] not in ("date", "combobox", "listbutton")
                     else None)
            if guess:
                res = {**guess, "category": cat if cat and cat != "unknown" else "model_choice"}
        elif res["action"] == "ask" and q["required"] and q.get("options") and not _is_trap({"q": q, "res": res}) \
                and res.get("category") in drafts.BANK_MAPPED and F.read_back(page, f) in (None, "", []):
            # A banked answer the rules could not match to this employer's wording.
            mapped = drafts.map_fact(q, job, profile, res.get("category"))
            if mapped:
                res = {**mapped, "category": res.get("category")}
        held = F.read_back(page, f) if res["action"] == "ask" and q["required"] else None
        if res["action"] == "ask" and q["required"] and not _is_trap({"q": q, "res": res}) and f.get("control") != "input:password" \
                and drafts.may_decide(q, res.get("category")) and (held in (None, "", []) or q.get("options")):
            # The last resort: nothing above answered a required question, so the local model decides it from the
            # resume, the bank, the posting and the answers already on this form. Checks that a person is applying,
            # codes, files and unreadable labels never come here (drafts.may_decide).
            done = getattr(page, "_jf_decided", None)
            if done is None:
                done = {}
                try:
                    setattr(page, "_jf_decided", done)
                except Exception:  # noqa: BLE001
                    pass
            key = (" ".join(str(q.get("label") or "").split()), tuple(str(o) for o in q.get("options") or []))
            rejected = bool(f.get("invalid") or f.get("error"))
            if rejected:
                key += ("validation",)
            if key in done and (held in (None, "", []) or _holds(held, done[key].get("value"))):
                decided = done[key]
            else:
                context = _form_context(plan)
                if rejected:
                    q = {**q, "recovery": policy.recovery_context(f, held, key[:2] in done)}
                if held not in (None, "", []):
                    context = context + [f"(this question already shows: {' '.join(str(held).split())[:80]}; "
                                         "an earlier visit or the site left it, keep it only if it is the right answer)"]
                decided = drafts.decide(q, job, profile, res.get("category"), context=context)
                # A second, stricter option-only prompt can recover an ambiguous
                # free-text response. It must return a literal listed choice.
                if (not decided and q.get("kind") in ("select", "radio", "combobox", "listbutton") and 1 < len(q.get("options") or []) <= 20
                        and res.get("category") in ("unknown", None, "skills", "experience", "hear_about")
                        and not drafts.KNOWLEDGE.search(q.get("label") or "")):
                    candidate = drafts.choose(q, job, profile, res.get("category"))
                    if candidate and candidate.get("action") == "choose" and candidate.get("value") in q["options"]:
                        decided = candidate
                if decided:
                    done[key] = decided
            if decided:
                res = {**res, **decided, "category": res.get("category") if res.get("category") not in (None, "unknown")
                       else "decided"}
        if f["kind"] == "combobox" and res.get("action") == "fill" and res.get("category") == "city" \
                and isinstance(res.get("value"), str) and "," not in res["value"]:
            # A City box that only keeps a suggestion picked from its list: with the state beside it the place helper
            # types the city and picks the row for that state, not the first "Virginia ..." on the list.
            home = re.match(r"\s*(.+?),\s*([A-Za-z]{2})\b", str(answers.get(profile, "identity.location") or ""))
            if home and home.group(1).strip().lower() == res["value"].strip().lower():
                res = {**res, "value": f"{res['value'].strip()}, {home.group(2).upper()}"}
        plan.append({"field": f, "q": q, "res": _shaped_for_box(f, res)})
    # One address in two boxes: an optional box whose address is given elsewhere on the page, planned or already
    # there, is left empty.
    norm = lambda v: str(v).strip().rstrip("/").lower()  # noqa: E731
    there = {}
    for p in plan:
        if p["field"]["kind"] in ("text", "url") and p["res"]["action"] in ("fill", "kept", "skip"):
            cur = F.read_back(page, p["field"])
            if isinstance(cur, str) and cur.lower().startswith("http"):
                there.setdefault(norm(cur), p["field"]["jf"])
    given = {}
    for p in plan:
        r = p["res"]
        v = r.get("value")
        if r["action"] == "fill" and isinstance(v, str) and v.lower().startswith("http"):
            owner_of = there.get(norm(v)) or given.get(norm(v))
            if owner_of and owner_of != p["field"]["jf"] and not p["q"]["required"]:
                p["res"] = {**r, "action": "skip", "why": "The same address is already in another box on this page."}
            else:
                given.setdefault(norm(v), p["field"]["jf"])
    # An AI-use attestation is only true on a form with no model-written answer.
    model_text = any(p["res"].get("model_text") for p in plan)
    for p in plan:
        if p["res"].get("condition") == "no_model_text" and model_text:
            p["res"] = {**p["res"], "action": "ask",
                        "why": "This form has a model-written answer, so its AI-use attestation is yours to make."}
    if any(p["res"].get("action") == "upload" and p["res"].get("value") not in ("cover_letter", "transcript") for p in plan):
        # The resume file is attached: a "Paste resume" box beside it is the other way to give the same thing, not a
        # second question.
        for p in plan:
            r = p["res"]
            if r.get("category") == "resume" and r.get("action") == "ask" and p["field"]["kind"] in ("text", "longtext") \
                    and not (p["q"].get("options") or []):
                p["res"] = {**r, "action": "skip", "why": "The resume file is attached; the paste box is the other way."}
    store = getattr(memory, "store", None)
    if store is not None:
        try:
            for p in plan:
                r = p["res"]
                if r.get("model_text") and r.get("action") == "choose":
                    remembered.learn(store, p["q"], r.get("value"), company=company, category=r.get("category"))
                elif r.get("remembered"):
                    # Count each reuse, so `remember review` shows which saved answers forms actually take.
                    memory.used(r["remembered"])
                if r.get("known_id"):
                    from .. import bankdb
                    bankdb.rule_used(store, r["known_id"])
            remembered.log_plan(store, plan, job)
        except Exception:  # noqa: BLE001 - notes about a form never stop the form
            pass
    return plan


_YES = re.compile(r"^\s*(?:yes|true|checked|on|1|i agree|i accept|agree)(?![a-z])", re.I)


# A list whose typing box stays empty once a choice is made shows the choice beside it: react-select's single-value
# (Greenhouse), a chip or token with a remove button (Meta's State/Province "Virginia"). Read from the box's own block.
_CHOSEN_JS = r"""(id) => {
  const el = document.querySelector('[data-jf-id="' + id + '"]');
  if (!el) return null;
  // SmartRecruiters' multi-select shows each pick as <spl-tag label=...> in a shadow root beside its empty typing
  // box.
  for (let h = el, i = 0; h && i < 12; i++, h = h.parentElement || (h.getRootNode && h.getRootNode().host) || null) {
    if (h.tagName === 'SPL-MULTISELECT-AUTOCOMPLETE') {
      const tags = [], walk = r => { for (const e of r.querySelectorAll('*')) {
        if (e.tagName === 'SPL-TAG' && e.getAttribute('label')) tags.push(e.getAttribute('label').trim());
        if (e.shadowRoot) walk(e.shadowRoot); } };
      walk(h.shadowRoot || h);
      if (tags.length) return tags.length === 1 ? tags[0] : tags;
      break;
    }
  }
  const pick = '[class*=single-value], [class*=multi-value__label], [class*=multiValue], [class*=chip], [class*=token], [class*=tag-label], [aria-selected=true][role=option]';
  let n = el.closest('[class*=select__control], [class*="-control"], [class*=select-shell]') || el.parentElement;
  for (let i = 0; i < 4 && n; i++, n = n.parentElement) {
    const vs = [...n.querySelectorAll(pick)].map(v => (v.innerText || v.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
    if (vs.length) return vs.length === 1 ? vs[0] : vs;
  }
  return null;
}"""
# A chip with no telling class (Meta's State/Province shows "Virginia" beside its search box): the lines of the box's
# own small block, for _held_at_submit to take away the question and the form's notes from.
_BLOCK_LINES_JS = r"""(id) => {
  const el = document.querySelector('[data-jf-id="' + id + '"]');
  if (!el || el.getAttribute('role') !== 'combobox' || el.value) return [];
  for (let b = el.parentElement, i = 0; b && i < 6; b = b.parentElement, i++) {
    const lines = (b.innerText || '').split('\n').map(s => s.trim()).filter(Boolean);
    if (lines.length >= 1 && lines.length <= 4) return lines;
    if (lines.length > 4) break;
  }
  return [];
}"""
# Fields inside web components are looked up there too (filler/shadow.py).
_CHOSEN_JS, _BLOCK_LINES_JS = shadow.deep(_CHOSEN_JS), shadow.deep(_BLOCK_LINES_JS)
_NOTE_LINE = re.compile(r"\b(required|must|please|select|choose|type|search)\b|^\W*$", re.I)
_COUNTRY_SAME = {"us", "usa", "u.s.", "u.s.a.", "united states", "united states of america"}


# The errors a page shows after Submit. innerText of a hidden element is its text all the same: Lever keeps "File
# exceeds the maximum upload size of 100MB" on every form, display:none, and it was reported as the reason.
SHOWN_ERRORS_JS = ("() => [...document.querySelectorAll('[aria-invalid=true], .error, [class*=error]')]"
                   ".filter(e => e.getClientRects().length && getComputedStyle(e).visibility !== 'hidden')"
                   ".map(e => (e.innerText || '').trim()).filter(t => t && t.length < 200).slice(0, 5)")


_MONTHS = {m: i + 1 for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"))}


def _month_year(text: str) -> tuple[int, int] | None:
    t = text.strip().lower()
    if m := re.fullmatch(r"([a-z]{3})[a-z]*\.?,?\s+(\d{4})", t):
        return (_MONTHS[m.group(1)], int(m.group(2))) if m.group(1) in _MONTHS else None
    if m := re.fullmatch(r"(\d{1,2})[/-](?:\d{1,2}[/-])?(\d{4})", t):
        return int(m.group(1)), int(m.group(2))
    if m := re.fullmatch(r"(\d{4})-(\d{1,2})(?:-\d{1,2})?", t):
        return int(m.group(2)), int(m.group(1))
    return None


def _held_ok(cur, value, category=None) -> bool:
    """Does what the field shows mean the answer given? _holds, then the ways a form writes the same thing back: a
    phone number with its own punctuation, "US" for United States, a place with its state spelled out, a chip's
    trailing "added" / "remove"."""
    if isinstance(value, bool):
        # A yes/no answer is planned as True / False and the form shows "Yes" / "No".
        value = "Yes" if value else "No"
    if _holds(cur, value):
        return True
    if cur in (None, "", []):
        return False
    norm = lambda v: " ".join(str(v).split()).lower()  # noqa: E731
    one = str(cur[0] if isinstance(cur, list) and len(cur) == 1 else cur)
    if _YES.match(one) and re.match(r"\s*(yes|true|i (?:agree|accept|acknowledge|understand|confirm|consent|certify)|"
                                    r"agree|accept|acknowledge)", str(value), re.I):
        return True        # a box ticked for "I acknowledge" shows "Yes"
    if re.match(r"\s*no\b", one, re.I) and re.match(r"\s*no\b", str(value), re.I):
        return True
    when = lambda t: _month_year(str(t))  # noqa: E731
    if when(one) and when(one) == when(value):
        return True
    vals = cur if isinstance(cur, list) else [cur]
    want = norm(value)
    if category in ("school", "major", "current_company", "employer") and len(vals) == 1 \
            and re.match(r"\s*(other|not listed|my (school|employer|company) is not)\b", str(vals[0]), re.I):
        return True        # "Other" is how a list without the school takes it
    for c in (re.sub(r"\s+(added|remove|selected)$", "", norm(x)) for x in vals):
        if c == want:
            return True
        if category in ("phone",) or re.fullmatch(r"[\d\s()+.-]{7,}", want):
            dc, dw = re.sub(r"\D", "", c), re.sub(r"\D", "", want)
            if dw and dc[-10:] == dw[-10:]:
                return True
        if c in _COUNTRY_SAME and want in _COUNTRY_SAME:
            return True
        if c == "+1" and want in _COUNTRY_SAME:          # a phone number's country list shows the calling code
            return True
        city = want.split(",")[0].strip()
        if "," in want and len(city) > 2 and c.startswith(city + ","):
            state = want.split(",")[1].strip()
            from ..answers import US_STATES
            full = next((name for name, abbr in US_STATES.items() if abbr.lower() == state), state) if len(state) == 2 else state
            rest = c[len(city) + 1:]                   # the state is read after the city, never inside its name
            if re.search(rf"\b({re.escape(state)}|{re.escape(full)})\b", rest):
                return True
    return False


def _shows_answer(page, f: dict, p: dict, key: str) -> tuple[bool, object]:
    """(whether field `f` shows the answer planned in `p`, what it shows). `key` is the question's label key."""
    res = p["res"]
    cur = F.read_back(page, f)
    if cur in (None, "", []) and f.get("kind") in ("combobox", "listbutton", "select", "text", "multiselect"):
        try:
            cur = page.evaluate(_CHOSEN_JS, f["jf"]) or cur
            if cur in (None, "", []):
                from .diagnose import _label_key
                rest = [ln for ln in page.evaluate(_BLOCK_LINES_JS, f["jf"]) or []
                        if _label_key(ln) != key and not _NOTE_LINE.search(ln) and len(ln) <= 60]
                cur = rest[0] if len(rest) == 1 else cur
        except Exception:  # noqa: BLE001
            pass
    if f.get("kind") == "boolean" or isinstance(cur, bool):
        # Ashby's Yes / No buttons read back as the text "NO": bool("NO") is True
        shown = bool(_YES.match(cur)) if isinstance(cur, str) else bool(cur)
        want = bool(res["value"]) if isinstance(res["value"], bool) else bool(_YES.match(str(res["value"])))
        ok = shown == want
    else:
        ok = _held_ok(cur, res["value"], res.get("category"))
    if not ok and isinstance(cur, str) and _YES.match(cur) and " ".join(str(res["value"]).split()).lower() in (
            " ".join(str(p["q"].get("label") or "").split()).lower(),
            *(" ".join(str(o).split()).lower() for o in (p["q"].get("options") or [])[:1])):
        ok = True              # a single box ticked by its own words
    return ok, cur


# Speed plan step 2: a Workday or Oracle page was planned in full on every pass, at least twice, each plan opening
# every list to read its choices (11.3 plans per Workday application). A later pass plans only the fields that need it
# (_replan_keys).
ONE_PASS = os.environ.get("JF_ONE_PASS", "1") != "0"


def _replan_keys(page, plan: list[dict], stops: list[dict]) -> set[str]:
    """The label keys a later pass on a Workday or Oracle page plans again: a field the plan has not seen (drawn by an
    answer, or by the page's own redraw), one left unanswered, and one whose answer the page no longer shows."""
    from .diagnose import _label_key
    planned = {}
    for p in plan:
        planned[_label_key(p["q"].get("label"))] = p
    need = {_label_key(p["q"].get("label")) for p in stops}
    for f in F.discover(page):
        if not f.get("visible", True) or f.get("kind") == "file":
            continue
        key = _label_key(f.get("label"))
        p = planned.get(key)
        if p is None:
            need.add(key)
            continue
        res = p["res"]
        if res.get("action") in ("fill", "choose") and res.get("value") not in (None, "", []):
            if not _shows_answer(page, f, p, key)[0]:
                need.add(key)
        elif f.get("required") and res.get("action") not in ("ask", "kept", "upload") \
                and F.read_back(page, f) in (None, "", []):
            # A required box still empty whose first fill missed: Workday draws the page again after each pick, so the
            # box below was taken for "a follow-up that left the page" and skipped (practice form's "Are you at least
            # 18 years of age?", which the old full second pass had caught).
            need.add(key)
    return need


def _held_at_submit(page, plan: list[dict], log=None) -> dict:
    """Every answer on the page in front of the bot, read back just before Submit is pressed: lists, radios and boxes
    alike, not only the plain boxes fill_plan reads back as it types. The page is read afresh and each answer found
    by its question's label, since the form's ids are handed out again on every read. Sets res["held"] on each entry
    checked and returns {"checked", "held", "lost": [labels]}; never raises and never fills anything."""
    out = {"checked": 0, "held": 0, "lost": [], "fields": []}
    shows: list[str] = []                              # the log line names what a lost answer's field shows instead
    try:
        from .diagnose import _label_key
        fresh = {}
        for f in F.discover(page):
            if f.get("visible", True):
                fresh.setdefault(_label_key(f.get("label")), f)
        seen = set()
        for p in reversed(plan):                       # the latest entry for a question is the one that counts
            res = p["res"]
            if res.get("action") not in ("fill", "choose") or res.get("value") in (None, "", []):
                continue
            key = _label_key(p["q"].get("label"))
            f = fresh.get(key)
            if f is None or key in seen or f.get("kind") == "file":
                continue
            seen.add(key)
            ok, cur = _shows_answer(page, f, p, key)
            res["held"] = ok
            res["shows"] = cur                        # for the fact gate only; never logged or stored from here
            out["checked"] += 1
            out["held"] += ok
            private_ = res.get("category") in PRIVATE_CATEGORIES or PRIVATE_LABEL.search(p["q"].get("label") or "")
            out["fields"].append({"label": str(p["q"].get("label") or "")[:120], "held": bool(ok),
                                  "shows": ("[private]" if private_ and cur not in (None, "", []) else
                                            cur if isinstance(cur, (bool, type(None))) else
                                            [str(c)[:80] for c in cur] if isinstance(cur, list) else str(cur)[:120])})
            if not ok:
                out["lost"].append(str(p["q"].get("label") or "")[:80])
                private = res.get("category") in PRIVATE_CATEGORIES or PRIVATE_LABEL.search(p["q"].get("label") or "")
                shows.append(f"{str(p['q'].get('label') or '')[:60]} (shows "
                             + ("[private]" if private else repr(" ".join(str(cur or "").split())[:40])) + ")")
        if log is not None and out["checked"]:
            log(f"   held at Submit: {out['held']} of {out['checked']} answers on this page"
                + (f"; not holding: {'; '.join(shows[:6])}" if shows else ""))
    except Exception as e:  # noqa: BLE001 - a read-back never stops a run
        out["error"] = type(e).__name__
    return out


FACT_GATE = os.environ.get("JF_FACT_GATE", "1") != "0"


def _restore_missing(page, plan, job, profile):
    """Retry unique visible screening fields that lost a bank answer, then recheck."""
    from .. import factgate
    missing = {g["label"] for g in job.get("_fact_gate", []) if g["kind"] == "not_holding"}
    if not missing:
        return False
    fields = F.discover(page)
    changed = False
    for label in missing:
        matches = [f for f in fields if f.get("visible", True) and f.get("label") == label]
        entries = [p for p in plan if p["q"].get("label") == label]
        if len(matches) != 1 or not entries:
            continue
        field, res = matches[0], entries[-1]["res"]
        value = res.get("value")
        if (res.get("model_text") or res.get("decided") or field["kind"] in ("file", "password")
                or field.get("control") == "input:password" or not isinstance(value, str)
                or factgate.contradiction(label, value, profile, job.get("company") or "")):
            continue
        if F.read_back(page, field) in ("", None, []) and F.fill(page, field, value):
            changed = True
    return changed


def _fact_gate(plan: list[dict], profile: dict, job: dict, log=None) -> str:
    """The reason this application must not be sent, "" when every answer agrees with the bank (factgate.review). Never
    raises: a gate that breaks says so in the log and lets the application go, as it went before the gate. One that
    breaks while rechecking a form it had already stopped leaves that stop standing."""
    if not FACT_GATE:
        return ""
    try:
        from .. import factgate
        found = factgate.review(plan, profile, job.get("company") or "")
    except Exception as e:  # noqa: BLE001
        if log is not None:
            log(f"   answer check could not run ({type(e).__name__}); nothing was checked")
        found = job.get("_fact_gate")
        if found:
            from .. import factgate
            return factgate.message(found)
        return ""
    if not found:
        job.pop("_fact_gate", None)
        return ""
    job["_fact_gate"] = found
    if log is not None:
        for g in found[:6]:
            log(f"   answer check: {g['label'][:80]} -> {g['value'][:50]}: {g['why']}")
    return factgate.message(found)


_LIST_ROWS_JS = r"""(ids) => { const out = {};
  for (const id of ids) { const el = document.querySelector('[data-jf-id="' + id + '"]'); if (!el) continue;
    let n = el, rows = 0, sel = 0;
    for (let i = 0; i < 5 && n; i++, n = n.parentElement || (n.getRootNode && n.getRootNode().host) || null) {
      const r = n.querySelectorAll ? n.querySelectorAll('[role=option], option, li[data-value], [class*="option"]') : [];
      if (r.length) { rows = r.length; sel = [...r].filter(o => o.selected || o.getAttribute('aria-selected') === 'true'
        || o.getAttribute('aria-checked') === 'true').length; break; } }
    out[id] = [rows, sel]; }
  return out; }"""
_LIST_ROWS_JS = shadow.deep(_LIST_ROWS_JS)
_UNHIGHLIGHT_JS = shadow.deep(r"""(ids) => { for (const id of ids) { const el = document.querySelector('[data-jf-id="' + id + '"]');
  if (el) (el.closest('.field, .application-question, [class*="field"], fieldset') || el).style.outline = ''; } }""")


def _mask_row(row: dict, mask=None) -> dict:
    """A stuck row as a snapshot keeps it: what a private field holds and what was planned for it are [private]; the
    form's message passes through `mask` (the recording's secret list). A password box is always private."""
    r = dict(row or {})
    pl = dict(r.get("planned") or {}) if r.get("planned") else None
    label = str(r.get("label") or (pl or {}).get("question") or "")
    private_ = ((pl or {}).get("category") in PRIVATE_CATEGORIES or PRIVATE_LABEL.search(label)
                or ((r.get("control") or {}).get("type") == "password"))
    if private_:
        if r.get("holds") not in (None, ""):
            r["holds"] = "[private]"
        if pl and pl.get("value") not in (None, ""):
            pl["value"] = "[private]"
    if pl is not None:
        r["planned"] = pl
    if mask is not None and r.get("message"):
        r["message"] = mask(r["message"])
    return r


def _page_record(page, plan: list[dict]) -> dict:
    """What a snapshot keeps of a page besides its copy: each answer read back, the fields the form marks, what the
    form says, how many options each list showed and read, and the seconds per field. Never raises; read only while
    a recording is being made."""
    rec: dict = {}
    t0 = time.perf_counter()
    try:
        rec["readback"] = _held_at_submit(page, plan, None).get("fields") or []
    except Exception:  # noqa: BLE001
        pass
    try:
        from . import diagnose
        rec["marked"] = [_mask_row(r) for r in diagnose.stuck(page, plan, record=False)]
    except Exception:  # noqa: BLE001
        pass
    try:
        rec["form_says"] = _page_says(page)
    except Exception:  # noqa: BLE001
        pass
    lists = [p for p in plan or [] if (p.get("field") or {}).get("kind") in ("combobox", "listbutton", "select",
                                                                              "multiselect")]
    try:
        shown = page.evaluate(_LIST_ROWS_JS, [p["field"]["jf"] for p in lists]) if lists else {}
    except Exception:  # noqa: BLE001
        shown = {}
    rec["lists"] = [{"label": str(p["q"].get("label") or "")[:120], "read": len(p["q"].get("options") or []),
                     "rows": (shown.get(p["field"]["jf"]) or [None, None])[0],
                     "selected": (shown.get(p["field"]["jf"]) or [None, None])[1], "held": p["res"].get("held")}
                    for p in lists]
    rec["fill_secs"] = {str(p["q"].get("label") or "")[:80]: p["fill_secs"] for p in plan or [] if p.get("fill_secs")}
    rec["record_secs"] = round(time.perf_counter() - t0, 2)
    return rec


def _refused_record(page, plan: list[dict], why: str) -> None:
    """At the moment the form refuses (the same page after Next, Submit refused), before any repair: the fields it
    marks are outlined, the page is recorded, and the outline is taken away."""
    if capture.current() is None:
        return
    try:
        rec = _page_record(page, plan)
        jfs = [r.get("jf") for r in rec.get("marked") or [] if r.get("jf")]
        if jfs:
            page.evaluate(HIGHLIGHT_JS, jfs)
        capture.event("refused", why)
        capture.page_state(page, 0, plan, label="refused", extra={**rec, "why": why})
        if jfs:
            page.evaluate(_UNHIGHLIGHT_JS, jfs)
    except Exception:  # noqa: BLE001 - a snapshot never stops a run
        pass


def _shows_pick(page, f: dict, res: dict) -> bool:
    """Whether a list already shows the planned pick as a tag, chip or chosen value (_CHOSEN_JS), read before any
    second fill so a multi-select's pick is not toggled away."""
    try:
        cur = page.evaluate(_CHOSEN_JS, f["jf"])
    except Exception:  # noqa: BLE001
        return False
    if cur in (None, "", []):
        return False
    val = res.get("value")
    if isinstance(val, list):
        have = cur if isinstance(cur, list) else [cur]
        return all(any(_held_ok(h, v, res.get("category")) for h in have) for v in val)
    return _held_ok(cur, val, res.get("category"))


def _holds(cur, value) -> bool:
    """Does the field already show this answer?"""
    if cur in (None, "", []):
        return False
    # Case counts: a resume parse's "PAT" is not the bank's "Pat".
    norm = lambda v: re.sub(r"\s+", " ", str(v)).strip()  # noqa: E731
    if isinstance(value, list):
        return isinstance(cur, list) and {norm(v) for v in value} <= {norm(c) for c in cur}
    if isinstance(cur, list):
        return len(cur) == 1 and _same_place(norm(cur[0]), norm(value))
    return _same_place(norm(cur), norm(value))


def _same_place(a: str, b: str) -> bool:
    if a == b:
        return True
    from ..answers import US_STATES
    strip = lambda v: re.sub(r"\s*\([^)]*\)\s*$", "", v).strip()  # noqa: E731  (case counts: "PAT" is not "Pat")
    a2, b2 = strip(a), strip(b)
    if a2 and a2 == b2:
        return True
    # "Mountain View, CA, USA" holds "Mountain View, CA": the same place with its country added.
    country = re.compile(r",\s*(?:USA|US|U\.S\.A?\.?|United States(?: of America)?)\s*$", re.I)
    if a2 and b2 and country.sub("", a2) == country.sub("", b2) and re.search(r",\s*[A-Z]{2}\b", a2):
        return True
    code = lambda v: US_STATES.get(v.lower(), v).lower() if len(v) > 2 else v.lower()  # noqa: E731
    if a2 and b2 and code(a2) == code(b2) and (len(a2) == 2 or len(b2) == 2):
        return True
    return _same_city(a2, b2) or _same_city(b2, a2)


def _same_city(held: str, want: str) -> bool:
    """A city or county box that holds the bank's city written its own way."""
    from ..answers import US_STATES
    m = re.fullmatch(r"([A-Za-z][A-Za-z .'-]+),\s*([A-Za-z]{2})", want)
    city = (m.group(1) if m else want).strip().lower()
    h = held.strip().lower()
    if m:
        hm = re.fullmatch(r"([A-Za-z][A-Za-z .'-]+?)(?:,\s*([A-Za-z .]+))?", held.strip())
        if not hm:
            return False
        if hm.group(2):
            st = hm.group(2).strip().lower()
            if str(US_STATES.get(st, st) if len(st) > 2 else st).lower() != m.group(2).lower():
                return False
        h = hm.group(1).strip().lower()
        return h == city or re.sub(r"^city of\s+|\s+(?:ind(?:ependent)?\.?\s+)?city$", "", h) == city
    return bool(city) and re.fullmatch(rf"(?:city of\s+)?{re.escape(city)}(?:\s+(?:ind(?:ependent)?\.?\s+)?city)?", h) is not None \
        and h != city


HEAR_ABOUT_FALLBACKS = ("Social Media", "Job Board", "Online Job Board", "Internet", "Company Website", "Other")
# The same answer as a Workday search list may spell it.
PROMPT_FALLBACKS = {"hear_about": HEAR_ABOUT_FALLBACKS,
                    "phone_type": ("Mobile Phone", "Cell", "Cell Phone", "Personal Mobile", "Mobile/Cell")}


def fill_plan(page, plan: list[dict], resume: Path, typed: bool = False) -> list[dict]:
    """Fill what has an answer; return the stops. A field that already shows
    its answer is left alone, so a page can be filled a second time."""
    stops = []
    last = None                    # (entry, start): each entry's fill time is kept, so a slow list is named
    for p in plan:
        now = time.monotonic()
        if last is not None:
            last[0]["fill_secs"] = round(now - last[1], 1)
        last = (p, now)
        f, res = p["field"], p["res"]
        act = res["action"]
        if act == "clear":                 # a value the site put in a box that is to stay empty (an optional GPA)
            if not F.clear(page, f):
                p["res"] = {**res, "verified": False, "why": f"{res.get('why') or ''} It could not be emptied.".strip()}
            continue
        if act in ("fill", "choose"):
            if f["kind"] != "file":
                F.reattach(page, f)                  # redrawn since it was read
            if f["kind"] != "file" and _holds(F.read_back(page, f), res["value"]):
                continue
            if f["kind"] in ("combobox", "listbutton", "multiselect", "select") and f.get("control") not in (
                    "radio", "checkbox", "checkbox-bool", "role-radio", "role-checkbox", "buttons") \
                    and _shows_pick(page, f, res):
                # A pick that shows as a tag or chip (SmartRecruiters' multi-select, react-select) is not read by
                # read_back; picking it again in the pass before Submit took it away.
                continue
            if res.get("prefer"):
                f["prefer"] = res["prefer"]
            took = F.fill(page, f, res["value"], typed=typed)
            if not took and res.get("fallback"):
                # A rule's next choices when the list will not give the first.
                fbs = res["fallback"] if isinstance(res["fallback"], list) else [res["fallback"]]
                for fb in [x for x in fbs if x]:
                    if F.fill(page, f, fb, typed=typed):
                        took = True
                        p["res"] = res = {**res, "value": fb, "why": f"'{res['value']}' is not in the list; {fb} instead."}
                        break
            if not took and res.get("category") in PROMPT_FALLBACKS and f.get("control") == "prompt":
                # A Workday source list with no "LinkedIn" leaf: the nearest source the list has, in order. The list's
                # own rows are read once and only the fallbacks it offers are tried.
                offered = F.prompt_options(page, f)
                alts = [a for a in PROMPT_FALLBACKS[res["category"]] if offered and F._match(offered, a) is not None] \
                    or list(PROMPT_FALLBACKS[res["category"]])
                for alt in alts:
                    if F.fill(page, f, alt, typed=typed):
                        took = True
                        p["res"] = res = {**res, "value": alt, "why": f"'{res['value']}' is not on this list; {alt} is "
                                                                      f"the nearest it offers."}
                        break
            if took and f["kind"] in _CHECKED_KINDS and isinstance(res["value"], str) and res["value"].strip():
                # Self-checking: a fill that "worked" is read back (see _took_hold).
                p["res"] = res = {**res, "verified": _took_hold(page, f, res["value"])}
            if took and res.get("category") == "street_address" and f["kind"] == "combobox":
                # Oracle's street box: the suggestion that was picked fills ZIP, City, State and County a few seconds
                # later from a server. Typing into those boxes meanwhile clears what is about to arrive, so wait for
                # them to fill before going on.
                deps = [d for d in plan if d["res"].get("category") in ("zip", "city", "state", "county")]
                if deps:                  # read every 0.25 s, at most 20 s as before (waits.py)
                    # The boxes are redrawn when they fill: each is found again before it is read.
                    waits.until(page, lambda: all(F.reattach(page, d["field"])
                                                  and F.read_back(page, d["field"]) not in (None, "", []) for d in deps),
                                20000, poll_ms=250)
            if not took and f["kind"] in ("listbutton", "combobox"):
                # A list that would not take "Mobile" on one pass took it in the run before: close anything left open,
                # wait, and try once more.
                F.clear_popups(page)
                # Oracle's address block: picking the street suggestion fills ZIP, City, State and County a few
                # seconds later from a server, and a box typed into before that refuses. Give them time to arrive and
                # take what arrives if it is the answer.
                dependent = bool(re.search(r"\b(zip|postal|city|state|county)\b", f.get("label") or "", re.I))
                if waits.until(page, lambda: F.reattach(page, f) and _holds(F.read_back(page, f), res["value"]),
                               22000 if dependent else 7000, poll_ms=250 if dependent else 200):
                    took = True
                else:
                    took = F.fill(page, f, res["value"], typed=typed)
            if not took and f["kind"] in ("listbutton", "combobox", "select") and not p["q"].get("options") \
                    and res.get("value") not in (None, "", []) and (res.get("category") not in ("school", "country", "city")
                                                                     or str(res.get("value")) in ("Yes", "No")):
                row = _answer_from_rows(page, f, p)
                if row and str(row) != str(res["value"]) and F.fill(page, f, row, typed=typed):
                    p["res"] = res = {**res, "value": row, "why": f"{res.get('why') or ''} '{str(p['res']['value'])[:40]}'"
                                      f" is not on this list; '{str(row)[:50]}' is its row for the same answer.".strip()}
                    took = True
            if not took and res.get("want") and f["kind"] in ("listbutton", "combobox", "select"):
                # The answer is a setting's code ("not protected"), written as words because the list's rows were
                # unread. Read them now and pick the row that means the code.
                rows = F.combo_options(page, f)
                row = answers.pick_option(res["want"], rows) if rows else None
                if row and F.fill(page, f, row, typed=typed):
                    p["res"] = res = {**res, "value": row, "why": f"{res.get('why') or ''} Picked '{row[:50]}' from the list."
                                      .strip()}
                    took = True
            if not took and f["kind"] in ("listbutton", "combobox") and res.get("category") == "school" \
                    and F.fill(page, f, "Other", typed=typed):
                p["res"] = res = {**res, "value": "Other", "why": f"{res.get('why') or ''} The list does not hold "
                                                               f"the school; its 'Other' row was chosen.".strip()}
                took = True
            if (not took and not typed and p["q"].get("required") and f["kind"] in ("text", "number")
                    and res.get("category") in ("city", "location", "graduation", "hear_about", "gpa", "school")
                    and F.reattach(page, f) and F.read_back(page, f) in (None, "")):
                # Some controlled inputs commit only on key events followed by blur.
                if F.fill(page, f, res["value"], typed=True):
                    took = _held_ok(F.read_back(page, f), res["value"], res["category"])
            if not took and p["q"].get("required") and f["kind"] in ("combobox", "listbutton", "select"):
                options = p["q"].get("options") or []
                alt = policy.equivalent(res.get("value"), res.get("category"), options)
                if not alt and options and res.get("category") in ("hear_about", "school", "city", "location", "graduation"):
                    alt = _answer_from_rows(page, f, p)
                if alt and alt != res.get("value") and F.fill(page, f, alt, typed=typed):
                    if _held_ok(F.read_back(page, f), alt, res.get("category")):
                        p["res"] = res = {**res, "value": alt, "verified": True}
                        took = True
            if (not took and p["q"].get("required") and res.get("category") in
                    ("hear_about", "location", "city", "school", "state", "graduation", "gpa", "major")):
                try:
                    took = policy.retry_control(page, f, res["value"], platform_of(page.url), F)
                    if took:
                        res["verified"] = True
                except Exception:
                    took = False
            if not took:
                held = F.read_back(page, f)
                if held not in (None, "", []) and _holds(held, res["value"]):
                    continue                      # the list filled it itself, written another way (VA / Virginia)
                if held not in (None, "", []) and REPEATED_GROUP.search(f.get("group") or "") \
                        and f["kind"] not in ("boolean", "combobox"):
                    p["res"] = {**res, "action": "kept", "value": held, "wanted": res["value"],
                                "why": f"The form would not take '{res['value']!s:.40}'; what is there stays."}
                elif not p["q"]["required"]:
                    p["res"] = {**res, "action": "skip", "why": "Optional, and the form would not take it."}
                elif not F.still_shown(page, f):
                    # A follow-up that left the page once a question above it was answered: nothing is left to answer.
                    p["res"] = {**res, "action": "skip",
                                "why": "A follow-up that left the page once the question above was answered."}
                else:
                    p["res"] = {**res, "action": "ask", "why": f"The form would not take '{res['value']!s:.40}'."}
                    stops.append(p)
        elif act == "upload":
            path = res.get("path") if res.get("value") in ("cover_letter", "transcript", "note") else str(resume)
            if F.fill(page, f, None, resume_path=path):
                p["uploaded"] = True
            elif AUTOFILL_BOX.search(p["q"].get("label") or "") or any(
                    o is not p and o.get("uploaded") and o["res"].get("value") == res.get("value") for o in plan):
                # A second box for the same file that will not take it, or the site's "fill out the application with
                # my resume" helper: the file is given once.
                p["res"] = {**res, "action": "skip", "why": "The same file is already attached on this form."}
            else:
                stops.append(p)
        elif act in ("ask", "draft") and (p["q"]["required"] or _is_trap(p)):
            shown = F.read_back(page, f)
            if f["kind"] == "boolean" and str(shown).strip().lower() in ("no", "false", "off", "0"):
                shown = None
            if shown not in (None, "", []):
                p["res"] = {**res, "action": "kept", "value": shown, "unruled": True,
                            "why": "Filled by the site's own autofill (no rule of the bank answers this question)."}
                continue
            stops.append(p)
    if last is not None:
        last[0]["fill_secs"] = round(time.monotonic() - last[1], 1)
    return _settled_stops(page, stops)


SLOW_FILL = 8.0                    # seconds: a field that took longer to fill is named in the log


AUTOFILL_BOX = re.compile(r"fill (out|in) (the |this |my )?application with|auto-?fill|import (my |your )?resume|"
                          r"parse (my |your )?resume|apply with (my |your )?resume", re.I)
# A plain box's own value is what it holds, so these kinds can be read back after a fill.
_CHECKED_KINDS = ("text", "longtext", "email", "phone", "number", "url")
_SHOWS_JS = """([id, value]) => { const el = document.querySelector('[data-jf-id="' + id + '"]'); if (!el) return false;
  let box = el; for (let i = 0; i < 3 && box.parentElement; i++) box = box.parentElement;
  return (box.innerText || '').toLowerCase().includes(String(value).toLowerCase().slice(0, 40)); }"""

_SHOWS_JS = shadow.deep(_SHOWS_JS)


def _took_hold(page, f: dict, value: str) -> bool:
    """Did the box keep what was typed? A fill can report success and leave the box empty (an input that throws
    away a value set by script). The box is read back; a box that turned the text into a chip beside it counts as
    holding it. An empty box gets one more try, typed key by key with the box left afterwards, and is read again.
    False is only a note on the answer (the log and the run record say "not verified"): the form's own check at
    Next or Submit, and the repair loop behind it, decide what happens."""
    def there() -> bool:
        try:
            if F.read_back(page, f) not in (None, "", []):
                return True
            return bool(page.evaluate(_SHOWS_JS, [f["jf"], value]))
        except Exception:  # noqa: BLE001 - a box that cannot be read is taken as before
            return True
    if there():
        return True
    try:
        F.fill(page, f, value, typed=True)
        page.wait_for_timeout(250)
    except Exception:  # noqa: BLE001
        pass
    return there()


def _settled_stops(page, stops: list[dict]) -> list[dict]:
    """A last look at the stops. Oracle redraws its address block when the street suggestion is picked, which throws
    away the numbers the bot had put on ZIP, City, State and County, so the bot found them empty and reported four
    boxes the site had filled itself. The page is read afresh, after a pause, and a stop whose box now holds its
    answer is not a stop."""
    if not stops:
        return stops
    try:
        page.wait_for_timeout(2500)
        fresh = {re.sub(r"\s*[*\u2731]+\s*$", "", f["label"]).strip(): f for f in F.discover(page) if f.get("visible")}
        left = []
        for p in stops:
            f2 = fresh.get(p["q"]["label"])
            if f2 is not None and p["res"].get("value") not in (None, "") \
                    and _holds(F.read_back(page, f2), p["res"].get("value")):
                p["res"] = {**p["res"], "action": "kept", "why": "The page filled it itself."}
                p["field"] = f2
            else:
                left.append(p)
        return left
    except Exception:  # noqa: BLE001
        return stops


def with_history(store, profile: dict) -> dict:
    """The employers JobFinder has recorded an application to, for "Have you
    applied to X before?" (answers.py, history.applied_via_jobfinder)."""
    try:
        rows = store.db.execute("SELECT DISTINCT company, title FROM jobs WHERE status='applied' OR applied_at IS NOT NULL"
                                ).fetchall()
        names = sorted({r[0] for r in rows if r[0]})
        # The postings themselves, for "Have you applied to THIS role before?".
        postings = sorted({f"{r[0]}|{r[1]}".lower() for r in rows if r[0] and r[1]})
    except Exception:  # noqa: BLE001
        names, postings = [], []
    when: dict = {}
    try:
        # The month of the first application to each employer, for "If yes, when?" after "Have you applied here before?".
        from ..normalize import norm_company
        for company, first in store.db.execute(
                "SELECT company, MIN(applied_at) FROM jobs WHERE applied_at IS NOT NULL AND company IS NOT NULL "
                "AND source <> 'mail' GROUP BY company"):
            if first:
                when[norm_company(company)] = time.strftime("%B %Y", time.localtime(int(first)))
    except Exception:  # noqa: BLE001
        when = {}
    profile = {**profile, "history": {**(profile.get("history") or {}), "applied_via_jobfinder": names,
                                      "applied_postings_via_jobfinder": postings, "applied_when_via_jobfinder": when}}
    return profile


def captcha_visible(page) -> bool:
    try:
        return bool(page.evaluate(CAPTCHA_JS))
    except Exception:  # noqa: BLE001
        return False


def bot_check_text(page) -> bool:
    try:
        return bool(BOT_CHECK_TEXT.search(page.inner_text("body")[:20000]))
    except Exception:  # noqa: BLE001
        return False


def remember_stops(store, page, stops: list[dict], company: str) -> int:
    n = 0
    for p in stops:
        value = F.read_back(page, p["field"])
        if value and remembered.remember(store, p["q"], value, company=company, category=p["res"].get("category")):
            n += 1
    return n


def record(store, job: dict, outcome: str, plan: list[dict], stops: list[dict], url: str,
           started: float | None = None) -> None:
    """One row per attempt in fill_runs. `started` is when the application
    began (time.time()); the row then says how many seconds it took."""
    from . import queue as _queue
    if _queue.WALK:
        return
    store.db.execute("""CREATE TABLE IF NOT EXISTS fill_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, url TEXT, at INTEGER, outcome TEXT,
        filled INTEGER, stops INTEGER, model_texts INTEGER, fields TEXT, seconds REAL, resume TEXT)""")
    have = {r[1] for r in store.db.execute("PRAGMA table_info(fill_runs)")}
    if "seconds" not in have:
        store.db.execute("ALTER TABLE fill_runs ADD COLUMN seconds REAL")
    if "resume" not in have:
        store.db.execute("ALTER TABLE fill_runs ADD COLUMN resume TEXT")
    for col in ("steps", "reason", "code", "held", "resume_rev"):
        if col not in have:
            store.db.execute(f"ALTER TABLE fill_runs ADD COLUMN {col} TEXT")
    summary = [{"label": p["q"]["label"][:300], "category": p["res"].get("category"), "action": p["res"]["action"],
                "source": ("learned" if p["res"].get("learned") else "remembered" if p["res"].get("remembered")
                           else "model" if p["res"].get("model_text")
                           else "site" if p["res"].get("unruled")
                           else "bank"), "why": (p["res"].get("why") or "")[:200], "verified": p["res"].get("verified"),
                "held": p["res"].get("held"),
                # The answer itself, so a submitted application can be read back later. Private
                # answers (name, contact, address, self-identification) are never stored here.
                "value": (None if (p["res"].get("category") in PRIVATE_CATEGORIES
                                   or PRIVATE_LABEL.search(p["q"]["label"] or "")
                                   or p["res"]["action"] not in ("fill", "choose"))
                          else str(p["res"].get("value"))[:4000])} for p in plan]
    from .. import ledgercode
    reason = str(job.get("_reason") or "")[:300] if outcome != "submitted" else ""
    cur = store.db.execute("INSERT INTO fill_runs (job_id, url, at, outcome, filled, stops, model_texts, fields, seconds, "
                     "resume, steps, reason, code, held, resume_rev) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (job.get("id"), url, int(time.time()), outcome,
                      sum(p["res"]["action"] in ("fill", "choose", "upload") for p in plan), len(stops),
                      sum(bool(p["res"].get("model_text")) for p in plan), json.dumps(summary),
                      round(time.time() - started, 1) if started else None,
                      job.get("_resume") or resume_for(job).name,
                      json.dumps(steptime.snapshot()), reason or None,
                      ledgercode.code_for(reason, job.get("company") or "") if reason else None,
                      json.dumps(job["_held"]) if job.get("_held") else None,
                      job.get("_resume_rev")))
    from .. import bankdb
    for s_, p_ in zip(summary, plan):
        if p_["res"].get("method") in ("known", "facts", "semantic") and s_["source"] == "bank":
            s_["source"] = p_["res"]["method"]
        if p_["res"].get("decided"):
            s_["source"] = "decided"
    if attempt_id := job.pop("_submission_attempt", None):
        from .. import submission_mail
        submission_mail.finish(store.db, attempt_id, outcome, cur.lastrowid)
    bankdb.record_run(store, getattr(cur, "lastrowid", None), job, outcome, summary)
    if outcome == "submitted" and job.get("id"):
        store.db.execute("UPDATE jobs SET status='applied', applied_at=? WHERE id=?", (int(time.time()), job["id"]))
    store.db.commit()


def timing(store) -> dict:
    """How long applications have taken, from the bot's own record
    (fill_runs.seconds): per outcome, the count, average and median."""
    import statistics
    try:
        rows = store.db.execute("SELECT outcome, seconds FROM fill_runs WHERE seconds IS NOT NULL").fetchall()
    except Exception:  # noqa: BLE001 - no run recorded yet
        return {}
    by: dict[str, list[float]] = {}
    for r in rows:
        by.setdefault(r[0], []).append(float(r[1]))
    return {k: {"n": len(v), "average": round(statistics.mean(v), 1), "median": round(statistics.median(v), 1)}
            for k, v in by.items()}


START_RX = re.compile(r"^(apply( now| for this (job|position|role)| manually| to this (job|role))?|start (your )?application"
                      r"|i'?m interested|continue (my |your )?application"     # "Continue Application": a draft the bot began
                      r"|(complete|finish) (my |your )?application"
                      # Amazon.jobs: the link's name is "Apply now for <the job's title>".
                      r"|apply now for (?!similar|other|more)[^\n]{3,160})$", re.I)
NEXT_RX = re.compile(r"^(next|continue|save (and|&) continue|review|proceed|next step)$", re.I)
FINAL_RX = re.compile(r"^submit( (your )?application)?$", re.I)
# An assessment the application itself requires before it goes on.
ASSESSMENT_STEP = re.compile(r"\b(complete|take|finish)\b[^.]{0,30}\b(assessment|test)\b[^.]{0,40}\bcontinue\b", re.I)
MAX_STEPS = 12


def _settle(page) -> None:
    try:
        page.wait_for_load_state("networkidle", timeout=12000)
    except Exception:  # noqa: BLE001
        pass
    page.wait_for_timeout(800)


EMBED_RX = re.compile(r"greenhouse\.io/embed/job_app|jobs\.lever\.co/.+/apply|jobs\.ashbyhq\.com/.+/embed"
                      r"|myworkdayjobs\.com|icims\.com/jobs/.+/(job|login)", re.I)


def _apply_link_host(page) -> str | None:
    """Where the page's own Apply link goes, when it leaves for another hiring system (a Jibe careers page on the
    employer's domain sends Apply to an icims.com login). Only a visible link named Apply counts."""
    try:
        href = page.evaluate("""() => {
            const els = [...document.querySelectorAll('a#link-apply, a[href]')].filter(a => {
                const r = a.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && /^\\s*apply\\b/i.test(a.innerText || a.getAttribute('aria-label') || '');
            });
            if (els.length) return els[0].href;
            const tc = document.querySelector('[href*="/talentcommunity/apply/"]');
            return tc ? new URL(tc.getAttribute('href'), location.href).href : null; }""")
    except Exception:  # noqa: BLE001
        return None
    return href or None


def _unwrap_iframe(page) -> bool:
    """A company careers page that embeds the hosted form in an iframe: open the form itself."""
    for frame in page.frames[1:]:
        if EMBED_RX.search(frame.url or ""):
            page.goto(frame.url, wait_until="domcontentloaded", timeout=45000)
            _settle(page)
            return True
    return False


def _wait_for_form(page, timeout: float = 20.0) -> None:
    """React forms (Ashby) render seconds after load: wait for fields."""
    end = time.time() + timeout
    reloaded = False
    while time.time() < end:
        try:
            if len([f for f in F.discover(page) if f.get("visible") and f["label"]]) >= 3:
                page.wait_for_timeout(600)          # let the rest of the form finish rendering
                return
            # A posting page: the form is behind Apply (Workday).
            if _button(page, START_RX) and (len(page.inner_text("body").strip()) >= 300 or time.time() > end - timeout + 8):
                return
            # A fresh browser's first visit to an Ashby page sometimes renders
            # nothing at all; a reload renders it.
            if not reloaded and time.time() > end - timeout / 2 and not page.inner_text("body").strip():
                page.reload(wait_until="domcontentloaded")
                reloaded = True
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(800)


GONE_TEXT = re.compile(r"page (you requested )?(was |could not be )?not found|no longer (available|accepting|open|active)"
                       r"|(job|position|posting|role|opening) (has been |has |is )?(closed|filled|removed|expired)"
                       r"|this job is no longer|(couldn.?t|could not|can.?t) find (that|this|the) (job|position|page)"
                       r"|job not found|no longer exists|(page|job) (you are looking for )?(does not|doesn.?t) exist"
                       r"|(registration|applications?) (is|are) (now )?closed for this (job|position|posting|role)"
                       r"|(job|position|posting|role|opening)\b[^.]{0,40}\b(is|has been) now (closed|filled|removed|expired)"
                       r"|(job|position|posting|role|opening) (you.?re|you are) looking for (isn.?t|is not) available",
                       re.I)


def _form_count(page) -> int:
    try:
        return len([f for f in F.discover(page) if f.get("visible") and f["label"]])
    except Exception:  # noqa: BLE001
        return 0


def _closed_text(text):
    # Future application deadlines aren't closure notices. Check every match.
    for match in GONE_TEXT.finditer(text):
        before = text[max(0, match.start()-60):match.start()]
        if re.search(r"\b(?:until|once|when|if|before|after)\s+(?:(?:this|the|a|our|that)\s+)?$", before, re.I):
            continue
        return True
    return False


def _gone(page) -> bool:
    try:
        return _closed_text(page.inner_text("body")[:6000])
    except Exception:  # noqa: BLE001
        return False


def _left_the_job(page, url: str) -> bool:
    """The job link landed on another site with no sign of the job's number in the address (a
    careers home page, not the posting)."""
    try:
        from urllib.parse import urlparse
        here = page.url or ""
        m = re.search(r"/jobs/(\d+)|[?&](?:gh_jid|token)=(\d+)", url)
        num = m and (m.group(1) or m.group(2))
        return bool(num) and "greenhouse.io" not in (urlparse(here).hostname or "") and num not in here
    except Exception:  # noqa: BLE001
        return False


def greenhouse_closed(url: str, timeout: float = 10.0) -> bool:
    """Greenhouse's public board API answers 404 for a posting that is no longer open."""
    import urllib.error
    import urllib.request
    m = re.search(r"(?:boards|job-boards)\.greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)/jobs/(\d+)", url) or \
        re.search(r"for=([\w-]+)&token=(\d+)", url)
    if not m or m.group(1) == "embed":
        return False
    try:
        urllib.request.urlopen(f"https://boards-api.greenhouse.io/v1/boards/{m.group(1)}/jobs/{m.group(2)}",
                               timeout=timeout).close()
        return False
    except urllib.error.HTTPError as e:
        return e.code in (404, 410)
    except Exception:  # noqa: BLE001 - no answer is not proof it closed
        return False


def greenhouse_embed(url: str) -> str | None:
    if m := re.search(r"job-boards\.greenhouse\.io/([\w-]+)/jobs/(\d+)", url):
        if m.group(1) != "embed":
            return f"https://job-boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
    return None


def mark_gone(store, job: dict) -> None:
    """The site says the posting is gone: close it, as the stale check would."""
    from ..stale import UNTOUCHED
    if not job.get("id"):
        return
    try:
        store.db.execute(f"UPDATE jobs SET status='closed', gone_at=? WHERE id=? AND {UNTOUCHED}",
                         (int(time.time()), job["id"]))
        store.db.commit()
    except Exception:  # noqa: BLE001
        pass


_NEXT_STATE_JS = r"""(rx) => {
  const re = new RegExp(rx, 'i');
  const vis = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const btn = [...document.querySelectorAll('button,a,[role=button]')].find(b => vis(b) && re.test((b.innerText || b.getAttribute('aria-label') || '').trim()));
  const msgs = [...document.querySelectorAll('[role=alert],[aria-invalid=true],.oj-messaging-inline-container,.input-row__error,.form-field--error,[class*=error-message],[class*=validation]')]
      .filter(vis).map(e => (e.innerText || e.getAttribute('aria-label') || '').trim()).filter(Boolean);
  // a plain line under a field, in no alert and with no class that says error (Paylocity: "Please select an option",
  // "SMS permission required")
  for (const e of document.querySelectorAll('form div, form span, form p, form small, main div, main span, main p')) {
    if (msgs.length >= 6) break;
    if (e.children.length || !vis(e)) continue;
    const t = (e.textContent || '').replace(/\s+/g, ' ').trim();
    if (t.length > 4 && t.length < 70 && /^(please (select|enter|provide|choose|complete|answer)\b|must be\b)|\b(is|are) required\.?$|\brequired\.?$/i.test(t)
        && !/\(required\)$/i.test(t) && !msgs.includes(t)) msgs.push(t);
  }
  const busy = [...document.querySelectorAll('[aria-busy=true],[class*=busy-indicator],[class*=spinner],[class*=loading]')].filter(vis).length;
  return {disabled: !!btn && (btn.disabled || btn.getAttribute('aria-disabled') === 'true'), found: !!btn, msgs: msgs.slice(0, 6), busy};
}"""


def _page_says(page, n: int = 4) -> list[str]:
    """What the page's own error and alert elements say (also inside components), without addresses."""
    out: list[str] = []
    try:
        out += (page.evaluate(_NEXT_STATE_JS, NEXT_RX.pattern) or {}).get("msgs") or []
    except Exception:  # noqa: BLE001
        pass
    try:
        loc = page.get_by_role("alert")                       # Playwright's own look-up enters open shadow roots
        for i in range(min(loc.count(), 6)):
            if loc.nth(i).is_visible():
                out.append(loc.nth(i).inner_text())
    except Exception:  # noqa: BLE001
        pass
    seen, kept = set(), []
    for m in out:
        m = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", " ".join(str(m).split()))[:160]
        if m and m.lower() not in seen:
            seen.add(m.lower())
            kept.append(m)
    return kept[:n]


def _press_next(page, nxt, owner, log, wait_ms: int = 15000) -> None:
    """Presses Next."""
    try:
        nxt.click(timeout=wait_ms)
        return
    except Exception as e:  # noqa: BLE001
        if "Timeout" not in str(e):
            raise
    state = {}
    try:
        state = page.evaluate(_NEXT_STATE_JS, NEXT_RX.pattern) or {}
    except Exception:  # noqa: BLE001
        pass
    log(f"   the Next button could not be pressed (found={state.get('found')}, disabled={state.get('disabled')}, "
        f"busy={state.get('busy')}); page messages: {' | '.join(state.get('msgs') or [])[:240] or 'none'}")
    stuck_n = getattr(page, "_jf_next_stuck", 0) + 1
    try:
        setattr(page, "_jf_next_stuck", stuck_n)
    except Exception:  # noqa: BLE001
        pass
    if stuck_n >= 3:
        owner("failed", f"The Next button could not be pressed {stuck_n} times (found={state.get('found')}, "
                        f"busy={state.get('busy')}); the page did not move on.")
        return
    if state.get("busy"):                       # still working on the resume or a save: give it time
        for _ in range(30):
            page.wait_for_timeout(1000)
            try:
                if not page.evaluate(_NEXT_STATE_JS, NEXT_RX.pattern).get("busy"):
                    break
            except Exception:  # noqa: BLE001
                break
        try:
            nxt.click(timeout=10000)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        before = page.url
        nxt.evaluate("e => e.click()")           # not covered by an overlay this way; a disabled button ignores it
        page.wait_for_timeout(2500)
        if page.url != before or not state.get("disabled"):
            return
    except Exception:  # noqa: BLE001
        pass
    msgs = state.get("msgs") or []
    if state.get("disabled") or msgs:
        owner("needs_answers", "The Next button stays disabled: " + (" | ".join(msgs)[:200] or "a required answer is missing."))
        return
    owner("failed", "The Next button could not be pressed and the page gave no reason.")


SNAPSHOT_DIR = ROOT / "logs" / "snapshots"
# The Bot tab's Stop button. The file asks a running batch to start no new posting; applications already open finish
# first, so nothing stops halfway through Submit.
STOP_FILE = ROOT / "logs" / "apply.stop"
# "Stop now": besides starting no new posting, each open application is left at its next checkpoint (tick) and goes
# back to the pool with no try counted, unless Submit has been pressed: an application in its Submit finishes, so
# nothing is ever sent twice.
STOP_NOW_FILE = ROOT / "logs" / "apply.stopnow"


def request_stop(now: bool = False) -> None:
    STOP_FILE.parent.mkdir(parents=True, exist_ok=True)
    STOP_FILE.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    if now:
        STOP_NOW_FILE.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")


def stop_requested() -> bool:
    return STOP_FILE.exists()


def stop_now_requested() -> bool:
    return STOP_NOW_FILE.exists()


def clear_stop() -> None:
    for f in (STOP_FILE, STOP_NOW_FILE):
        try:
            f.unlink()
        except FileNotFoundError:
            pass


_DEEP_HTML_JS = """() => { const roots = []; const walk = r => { for (const e of r.querySelectorAll('*')) if (e.shadowRoot) {
    roots.push(e.shadowRoot); walk(e.shadowRoot); } }; walk(document);
  if (!roots.length || !document.documentElement.getHTML) return null;
  return '<!doctype html>' + document.documentElement.getHTML({shadowRoots: roots}); }"""


def _snapshot(page, job: dict, outcome: str, log) -> None:
    """Save the page a posting ended on (its text and HTML) before its tab is closed, so a failure with no tab left can
    be read afterwards. The folder is under logs/, which is not committed; the page may hold what the bot typed, so
    nothing here is sent anywhere."""
    try:
        SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
        name = re.sub(r"[^A-Za-z0-9]+", "-", f"{time.strftime('%m%d-%H%M%S')}-{job.get('company') or 'x'}-{outcome}")[:90]
        text = re.sub(r"[ \t]+", " ", page.inner_text("body"))[:12000]
        (SNAPSHOT_DIR / f"{name}.txt").write_text(f"{page.url}\n\n{text}", encoding="utf-8")
        html = None
        try:
            # With what is inside the page's components: page.content() leaves every shadow root out, so the saved
            # SmartRecruiters pages showed the components' names and none of their fields.
            html = page.evaluate(_DEEP_HTML_JS)
        except Exception:  # noqa: BLE001 - an older browser, or a page that will not be walked
            html = None
        if html:                                 # the components' styles and scripts are most of it, and say nothing
            html = re.sub(r"<(script|style)\b.*?</\1>", "", html, flags=re.S | re.I)
        (SNAPSHOT_DIR / f"{name}.html").write_text((html or page.content())[:3000000], encoding="utf-8")
        from . import diagnose
        diagnose.save(page, SNAPSHOT_DIR / f"{name}.json", log)      # what the page held, read, for unexplained failures
        # Nothing is deleted: after a week these files move into the compressed store (snapstore.migrate_legacy, at
        # the start of each batch), and `snapshot open` reads them.
    except Exception:  # noqa: BLE001 - a snapshot never stops a run
        pass


# A control in the page's own footer (not a footer inside a form, a dialog or the main part) is not part of the
# application: a careers page's footer had a newsletter box with a "Continue" button, which read as Next. Oracle keeps
# a form's own Next and Submit in a <footer> with no links in it: only a footer that is the site's (it carries links
# to other pages) is left out.
_PAGE_FOOTER_JS = """e => { const f = e.closest('footer, [role=contentinfo]');
  return !!f && !f.closest('main, form, dialog, article, section, [role=dialog], [role=main]')
         && f.querySelectorAll('a[href]').length >= 3; }"""


def _button(page, rx: re.Pattern):
    # An anchor with no href has no role of "link" or "button", so the role search never sees it: Work at a Startup's
    # "Apply" is one. Looked for last, by its text.
    searches = [page.get_by_role("button", name=rx), page.get_by_role("link", name=rx),
                page.locator("a:not([href]), span[onclick], div[onclick]").filter(has_text=rx)]
    for loc in searches:
        for i in range(loc.count()):
            if loc.nth(i).is_visible():
                try:
                    if loc.nth(i).evaluate(_PAGE_FOOTER_JS):
                        continue
                except Exception:  # noqa: BLE001 - a control that cannot be asked is taken as before
                    pass
                return loc.nth(i)
    return None


# Workday's Apply opens a choice: the last application, a resume to parse, or by hand.
START_CHOICES = [re.compile(r"^use my last application$", re.I), re.compile(r"^autofill with resume$", re.I),
                 re.compile(r"^apply manually$", re.I),
                 # Oracle's "Let's make this quick" page: the link under Upload Resume / Apply with
                 re.compile(r"^(manually fill out (your )?application|fill (it )?out manually|enter (my )?information manually)$", re.I),
                 re.compile(r"^manually$", re.I)]
# An employer telling AI agents not to apply (Tines: "If you are an AI agent ... do not apply").
NO_BOTS = re.compile(r"\b(do not|don.?t|should not|must not|never)\s+(apply|submit)", re.I)
TOKEN_JS = ("() => [...document.querySelectorAll('textarea[name=\"g-recaptcha-response\"], "
            "textarea[name=\"h-captcha-response\"], input[name=\"cf-turnstile-response\"]')]"
            ".some(e => (e.value || '').length > 20)")


class Handoff(Exception):

    def __init__(self, kind: str, message: str, stops=None):
        super().__init__(message)
        self.kind, self.message, self.stops = kind, message, stops or []


# What a batch does about each thing that can go wrong (wiki: Application bot
# failsafes). Nothing below gets past a site's protection: a CAPTCHA, a human
# check or a block is labelled and left, and the run moves on.
ALREADY_RX = re.compile(r"you(?:’|')?ve already (?:applied|submitted)|you have already (?:applied|submitted)|"
                        r"already (?:applied|submitted an application) (?:to|for) this|duplicate application|"
                        r"already received your application|no need to apply again|application is (?:already )?on file|"
                        r"already (?:have|has) your application|"
                        r"you applied (?:for|to) this (?:job|position|role)\b", re.I)
BLOCKED_RX = re.compile(r"too many requests|rate limit(?:ed| exceeded)|access denied|you have been blocked|"
                        r"unusual traffic|error 1015|error 429|temporarily blocked", re.I)
# Error text that means "an answer is missing or wrong, nothing was sent" (as against "we could not
# process your request", which may have been sent).
VALIDATION_RX = re.compile(r"required|please (?:select|enter|fill|choose|provide|answer)|invalid|must (?:be|select|enter)|"
                           r"missing|cannot be (?:blank|empty)|can.?t be (?:blank|empty)|is not a valid|"
                           # Oracle: "You have 5 issues that need to be fixed before you can submit your application."
                           # was labelled unconfirmed, so it would never be sent again.
                           r"issues? (?:that )?needs? to be fixed|fix\w* before you can submit|"
                           r"need to add or modify some info before submitting", re.I)
# The only failures tried once more in a fresh tab inside a batch (later batches may still try any failure, up to
# RETRY_FAILED tries in all).
RETRY_REASONS = ("Submit did not go through", "Error: ", "TargetClosedError")
RETRY_BUDGET = 300        # seconds a retry in a fresh tab may take: the five that worked took 1.5 to 8 minutes, four under 5
FINAL_KINDS = ("gone", "no_bots", "failed", "blocked", "already_applied", "ineligible")   # nobody will finish these in the tab
BUDGET = 600              # seconds one application may take in a batch before the run moves on
MAX_WAITING_TABS = 12
MAX_RETRIES = 2
RETRY_FAILED = 1 + MAX_RETRIES   # tries in all: a posting at this many is never tried again
CAPTCHA_RETRY_HOURS = 24  # a posting that showed a CAPTCHA or failed to sign in is tried again after this long
COOKIE_JS = r"""
() => {
  const boxes = [...document.querySelectorAll(
    '[id*="cookie" i], [class*="cookie" i], [id*="onetrust" i], [class*="onetrust" i], [aria-label*="cookie" i], ' +
    '[id*="gdpr" i], [class*="gdpr" i], #truste-consent-track, [class*="osano" i], [class*="cky-consent" i], ' +
    '[id*="consent-banner" i], [class*="consent-banner" i], [class*="cookie-consent" i], ' +
    // Workday's own notice ("We and third parties use cookies ... Decline / Accept Cookies"): its box has neither
    // word in its id or class, so it was never declined and covered the Apply link.
    '[data-automation-id="legalNotice"]')];
  const rx = new RegExp('^(reject( all)?( cookies)?|decline( all)?( cookies)?|deny( all)?|refuse( all)?|' +
    '(use |accept |allow )?(only )?(strictly )?(necessary|essential|required)( cookies)?( only)?|' +
    'reject non-?essential( cookies)?|do not (accept|consent)|no,? thanks?)$', 'i');
  for (const box of boxes) {
    const r = box.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    for (const b of box.querySelectorAll('button, [role="button"], a')) {
      const t = (b.innerText || b.value || '').trim();
      const br = b.getBoundingClientRect();
      if (t && t.length < 40 && rx.test(t) && br.width && br.height && !b.closest('form')) { b.click(); return t; }
    }
  }
  return null;
}
"""


INELIGIBLE = [
    ("for high school students only",
     re.compile(r"intended for (?:current )?high[- ]school students|for (?:current )?high[- ]school students (?:only|graduating)|"
                r"high[- ]school (?:students?|interns?)\b[^.]{0,40}\b(?:only|graduating|rising)|"
                r"must be (?:a )?(?:current )?high[- ]school student", re.I)),
    ("for graduate students only",
     re.compile(r"(?:open|available|intended|reserved) (?:only )?(?:to|for) (?:current )?(?:master.s|graduate|ph\.?d\.?|doctoral|mba) "
                r"(?:students|candidates)(?: only)?|(?:master.s|graduate|ph\.?d\.?|mba) (?:students|candidates) only", re.I)),
]


def posting_reason(why: str) -> str:
    """The reason as a sentence about the posting: "The posting is requires an active clearance" read badly, and so did
    "The posting is the internship wants you back in school"."""
    w = (why or "").strip()
    if re.match(r"(?:requires|asks|wants|needs|says)\b", w):
        return f"The posting {w}"
    if re.match(r"the\s", w, re.I):
        return w[0].upper() + w[1:]
    return f"The posting is {w}"


def ineligible(text: str, title: str = "", role: bool = True) -> str | None:
    t = text or ""
    # One check with the scorer's knockout (score.active_clearance_required), so the two cannot disagree again.
    from ..score import active_clearance_required, advanced_degree_required
    if active_clearance_required(t, title or ""):
        return "requires an active clearance"
    # A "security" posting that is guarding, facility or policy work. The scorer buries it, but a run with a lowest
    # score of 0 reaches buried rows, so the bot refuses it too.
    from ..score import not_computer_security
    if role and (why := not_computer_security(title or "", t[:20000])):
        return why
    from ..score import required_language
    if language := required_language(title or "", t[:20000] if role else ""):
        return f"requires {language}, which you do not speak"
    if advanced_degree_required(t[:20000]):
        return "for master's or PhD candidates only (no bachelor's route)"
    # The scorer's return-to-school knockout read only stored descriptions; Meta's 210 internships (none stored) say
    # "Intent to return to full-time degree program after completion of the internship" on their own page.
    from ..score import must_return_to_school
    if must_return_to_school(t[:20000], title or ""):
        return f"the internship wants you back in school after it ends (you graduate in {settings.graduation_text()})"
    # The graduation window too, on a description (a page's own text only when no description is stored: its lists of
    # other postings name other windows).
    from ..score import grad_window_excludes_target
    if role and grad_window_excludes_target(t[:20000]):
        return f"wants a graduation date that {settings.graduation_text()} does not meet"
    # Hard qualifiers: a stated length of experience, or a role that is not technical work. A missing tool or skill is
    # soft and never stops an application.
    from .. import hardqual
    hard = hardqual.disqualifier(title or "", t[:20000], role=role)
    if hard and hard != "not a technical role":
        return hard
    for why, rx in INELIGIBLE:
        if rx.search(t):
            return why
    return hard


COOKIE_ACCEPT_JS = r"""
() => {
  const boxes = [...document.querySelectorAll(
    '[id*="cookie" i], [class*="cookie" i], [id*="onetrust" i], [class*="onetrust" i], [aria-label*="cookie" i], ' +
    '[id*="gdpr" i], [class*="gdpr" i], #truste-consent-track, [class*="osano" i], [class*="cky-consent" i], ' +
    '[id*="consent" i], [class*="consent" i], [data-automation-id="legalNotice"], [aria-label*="privacy" i]')];
  const rx = /^(accept( all)?( cookies)?|allow( all)?( cookies)?|i accept|agree|i agree|ok(ay)?|got it|understood|i understand|continue|close|dismiss|×|✕)$/i;
  for (const box of boxes) {
    const r = box.getBoundingClientRect();
    if (!r.width || !r.height || box.closest('form')) continue;
    if (!/cookie|consent|privacy|tracking/i.test(box.innerText || box.getAttribute('aria-label') || '')) continue;
    for (const b of box.querySelectorAll('button, [role="button"], a')) {
      const t = ((b.innerText || b.value || b.getAttribute('aria-label') || '') + '').trim();
      const br = b.getBoundingClientRect();
      if (t && t.length < 40 && rx.test(t) && br.width && br.height && !b.closest('form')) { b.click(); return t; }
    }
  }
  return null;
}
"""
# What covers the middle of the marked Submit button, when something does (a cookie footer, a chat window).
COVERED_JS = r"""
() => { const b = document.querySelector('[data-jf-submit="1"]') || (window.__jfShadow && typeof __q1 === 'function' ? __q1('[data-jf-submit="1"]') : null);
  if (!b) return null; b.scrollIntoView({block: 'center'}); const r = b.getBoundingClientRect();
  let top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2);
  for (let i = 0; top && top.shadowRoot && i < 6; i++) { const t2 = top.shadowRoot.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); if (!t2 || t2 === top) break; top = t2; }
  if (!top || b === top || b.contains(top) || top.contains(b) || (b.getRootNode().host && b.getRootNode().host.contains(top))) return null;
  const box = top.closest('[id], [class]') || top;
  return ((box.id ? '#' + box.id : '') + ' ' + String(box.className || '').slice(0, 60) + ' ' + (box.innerText || '').replace(/\s+/g, ' ').slice(0, 60)).trim(); }
"""
COVERED_JS = shadow.deep(COVERED_JS)


def clear_cookie_banner(page, log=None) -> str | None:
    """Decline a cookie banner if it offers that, else accept it; returns what was pressed, or None."""
    for js, word in ((COOKIE_JS, "declined"), (COOKIE_ACCEPT_JS, "accepted")):
        try:
            t = page.evaluate(js)
        except Exception:  # noqa: BLE001
            t = None
        if t:
            if log:
                log(f"   cookie banner {word} ({t})")
            page.wait_for_timeout(400)
            return t
    return None


def clear_over_submit(page, log=None) -> None:
    """Before Submit is pressed: a cookie banner is cleared, and anything else over the button is closed."""
    clear_cookie_banner(page, log)
    try:
        cover = page.evaluate(COVERED_JS)
    except Exception:  # noqa: BLE001
        cover = None
    if cover:
        if log:
            log(f"   something covers Submit: {cover[:120]}")
        if not clear_cookie_banner(page, log):
            try:
                F.clear_popups(page)
            except Exception:  # noqa: BLE001
                pass


def decline_cookies(page) -> bool:
    """Press a cookie banner's Reject / Necessary only button, so the banner
    cannot cover the form. Never presses Accept."""
    try:
        return bool(page.evaluate(COOKIE_JS))
    except Exception:  # noqa: BLE001
        return False


# Answers that say "try again", not "this posting is bad": a timeout, a server
# error, a gateway or CDN hiccup. 429 is "slow down", waited out for longer.
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524}
GONE_STATUS = {404, 410}
RELOAD_WAITS = (4, 10, 20)        # seconds before the 2nd, 3rd and 4th try
ERROR_PAGE = re.compile(
    r"\b(?:50[0234]|52[0-4])\b.{0,40}(?:error|bad gateway|unavailable|time-?out)|bad gateway|service (?:temporarily )?"
    r"unavailable|gateway time-?out|internal server error|this site can.?t be reached|err_[a-z_]{6,}|"
    r"connection (?:was )?(?:reset|refused|timed out|closed)|temporarily (?:unavailable|down)|"
    r"we.?re (?:having|experiencing) (?:technical|some) (?:difficulties|issues)|try again (?:later|in a few)|"
    r"an unexpected error (?:has )?occurred|something went wrong", re.I)


class BrowserStuck(Exception):
    """The bot's Chrome no longer loads pages at all (a throwaway tab cannot open the DevTools address either): the
    fault is the browser's, not the posting's or its site's."""


def _navigation_ok(page, timeout: float = 10.0) -> bool:
    """Whether this Chrome can load a page: a throwaway tab opens the DevTools address (a local page, so no site is
    involved). False when that does not load within `timeout` seconds."""
    from .browser import PORT
    probe = None
    try:
        probe = page.context.new_page()
        probe.goto(f"http://127.0.0.1:{PORT}/json/version", wait_until="domcontentloaded", timeout=int(timeout * 1000))
        return True
    except Exception:  # noqa: BLE001
        return False
    finally:
        try:
            if probe is not None:
                probe.close()
        except Exception:  # noqa: BLE001
            pass


def _apply_address(page_url: str, href: str) -> str:
    """The address an Apply link leads to. Workday writes some from its site's own root ("/job/..."); any other is read
    as a browser reads it."""
    if href.startswith("/job/"):
        return page_url.split("/job")[0] + href
    return urljoin(page_url, href)


def _go_built(page, url: str, log=print) -> bool:
    """Open an address the bot worked out itself. When it answers "not found" or "gone", the fault is the address and
    not the posting: the page it was on is opened again, so nothing is read as closed from it."""
    before = page.url
    response = page.goto(url, wait_until="domcontentloaded", timeout=45000)
    if response is not None and response.status in (404, 410):
        log(f"   {urlparse(url).hostname} has no page at the address worked out for Apply; staying on the posting")
        page.goto(before, wait_until="domcontentloaded", timeout=45000)
        _settle(page)
        return False
    _settle(page)
    return True


def _close_idle_tabs(port: int, host: str, keep) -> int:
    """Close the tabs of `host` that no worker is on (the DevTools list and close calls, which work when a page does
    not): a Work at a Startup tab left open stopped every other tab of the bot's Chrome loading."""
    import urllib.request
    closed = 0
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5) as r:
            tabs = json.loads(r.read().decode())
    except Exception:  # noqa: BLE001
        return 0
    for t in tabs:
        if t.get("type") == "page" and host and host in (t.get("url") or "") and t.get("id") not in keep:
            closed += bool(_close_target(port, t["id"]))
    return closed


def _goto(page, url: str, tries: int = 4, waits=None) -> int:
    """Open a page and return its HTTP status. A load that fails (no
    connection, a timeout) or answers with a passing error (5xx, 429) is
    tried again after a growing pause: one bad answer is not a reason to
    give a posting up. Raises only when every try failed to load at all."""
    waits = waits or RELOAD_WAITS
    status, error = None, None
    for i in range(tries):
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=45000)
            status, error = (resp.status if resp is not None else 200), None
        except Exception as e:  # noqa: BLE001 - no connection, DNS, a timeout
            status, error = None, e
            if i == 0 and "Timeout" in type(e).__name__ + str(e)[:80] and not _navigation_ok(page):
                raise BrowserStuck(f"{url.split('?')[0][-70:]} did not load in 45 s and no other page loads either") from e
        if status is not None and status not in TRANSIENT_STATUS:
            return status
        if i < tries - 1:
            wait = waits[min(i, len(waits) - 1)] * (3 if status == 429 else 1)
            page.wait_for_timeout(int(wait * 1000))
    if error is not None:
        raise error
    return status


def error_page(page) -> bool:
    """Is this a server's error page (a short page with no form that says
    502, "service unavailable", "something went wrong")?"""
    seen = _body(page, 3000)
    try:
        title = page.title()
    except Exception:  # noqa: BLE001
        title = ""
    return len(seen) < 2500 and bool(ERROR_PAGE.search(f"{title}\n{seen}")) and not _form_count(page)


def refresh_if_error(page, log=None, waits=None) -> bool:
    """In the middle of an application: when a step lands on an error page,
    reload it (up to three times, pausing longer each time) and carry on.
    True = the page is usable; False = it is still an error page."""
    waits = waits or RELOAD_WAITS
    for i, wait in enumerate(waits):
        if not error_page(page):
            return True
        if log:
            log(f"   the site answered with an error page; reloading ({i + 1} of {len(waits)})")
        page.wait_for_timeout(int(wait * 1000))
        try:
            page.reload(wait_until="domcontentloaded", timeout=45000)
        except Exception:  # noqa: BLE001
            continue
        _settle(page)
    return not error_page(page)


def _body(page, n: int = 20000) -> str:
    try:
        return page.inner_text("body")[:n]
    except Exception:  # noqa: BLE001
        return ""


# Text of a page with its application form left out: the questions, options and labels a form asks of every applicant
# ("Active Security Clearance(s)", "Do you hold a TS/SCI?") say nothing about what the job requires.
POSTING_TEXT_JS = r"""
(n) => {
  const SKIP = 'form, fieldset, input, select, textarea, option, button, label, legend, [role="listbox"], ' +
    '[role="combobox"], [role="radiogroup"], [role="radio"], [role="checkbox"], [role="option"], ' +
    '[data-automation-id*="formField"], [data-automation-id*="questionnaire"], script, style, noscript';
  const out = [];
  let size = 0;
  const walker = document.createTreeWalker(document.body || document.documentElement, NodeFilter.SHOW_TEXT);
  for (let node = walker.nextNode(); node && size < n; node = walker.nextNode()) {
    const el = node.parentElement;
    if (!el || el.closest(SKIP)) continue;
    const t = node.textContent.replace(/\s+/g, ' ').trim();
    if (!t) continue;
    out.push(t);
    size += t.length + 1;
  }
  return out.join('\n').slice(0, n);
}
"""


def _posting_text(page, n: int = 20000) -> str:
    """The page's text without its application form (POSTING_TEXT_JS); the whole body when the script fails."""
    try:
        return str(page.evaluate(POSTING_TEXT_JS, n) or "")[:n]
    except Exception:  # noqa: BLE001
        return _body(page, n)


def _close(page) -> None:
    try:
        if page is not None and not page.is_closed():
            page.close()
    except Exception:  # noqa: BLE001
        pass


def _connection_lost(session, error: BaseException) -> bool:
    """The error is this worker's connection to Chrome ending (its Playwright driver stopped), not the page."""
    from .browser import DRIVER_ENDED
    if DRIVER_ENDED in str(error):
        return True
    try:
        ended = getattr(session, "driver_ended", None)
        return bool(callable(ended) and ended())
    except Exception:  # noqa: BLE001
        return False


def site_key(url: str) -> str:
    """One employer's application site: the host, plus the board's name where
    many employers share a host (job-boards.greenhouse.io/<board>)."""
    from urllib.parse import parse_qs, urlparse
    u = urlparse(url or "")
    host = (u.hostname or "").lower()
    if re.search(r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|smartrecruiters\.com|applytojob\.com", host):
        board = (parse_qs(u.query).get("for") or [""])[0] or next((s for s in u.path.split("/") if s
                                                                     and s not in ("embed", "job_app")), "")
        return f"{host}/{board.lower()}"
    return host


def lane_key(url: str) -> str:
    """What may not run twice at once."""
    from urllib.parse import urlparse
    host = (urlparse(url or "").hostname or "").lower()
    return "oraclecloud.com" if host.endswith(".oraclecloud.com") else site_key(url)


# A worker of an until-N batch that finds only busy sites on its list chooses postings elsewhere, at most this often.
IDLE_CHOOSE_EVERY = 90.0


def lanes(job: dict) -> set[str]:
    """The lanes a posting occupies: its site's (lane_key) and its employer's."""
    co = re.sub(r"\W+", " ", str(job.get("company") or "")).strip().lower()
    return {lane_key(apply_url(job))} | ({f"employer:{co}"} if co else set())


def online(timeout: float = 4.0) -> bool:
    """Is there a network at all? (A name lookup and a connection to two
    well-known hosts; either one answering is enough.)"""
    import socket
    for name in ("www.cloudflare.com", "www.microsoft.com"):
        try:
            socket.create_connection((name, 443), timeout=timeout).close()
            return True
        except OSError:
            continue
    return False


def wait_online(seconds: float, log=print, poll: float = 20.0) -> bool:
    """Wait for the network to come back, up to `seconds`."""
    end = time.time() + seconds
    told = False
    while time.time() < end:
        if online():
            return True
        if not told:
            log(f"No network; waiting up to {seconds / 60:g} minutes for it to come back.")
            told = True
        time.sleep(poll)
    return online()


def model_running() -> bool:
    try:
        from .. import llm
        return bool(llm.available())
    except Exception:  # noqa: BLE001
        return False


def healthy(session, log=print):
    """The session, reconnected (and Chrome started again) if its browser was
    closed or crashed. A batch must not end because a window was closed."""
    try:
        ended = getattr(session, "driver_ended", None)
        lost = bool(callable(ended) and ended())
    except Exception:  # noqa: BLE001
        lost = False
    if lost:
        # This worker's Playwright driver has gone while Chrome goes on: is_connected() and pages still say all is
        # well, and every call on the old connection fails. A new connection is made with a driver of its own; Chrome
        # is never restarted for it, since the other workers are at work in it. If that fails the worker stops and its
        # postings go to the others.
        log("   this worker's connection to Chrome ended (its Playwright driver stopped); connecting again")
        had = getattr(session, "may_restart", None)
        try:
            session.__exit__(None, None, None)
        except Exception:  # noqa: BLE001
            pass
        try:
            if had is not None:
                session.may_restart = False
            session.__enter__()
        finally:
            if had is not None:
                session.may_restart = had
        return session
    try:
        if session.browser.is_connected():
            session.context.pages          # raises when the connection is dead
            return session
    except Exception:  # noqa: BLE001
        pass
    log("The bot's Chrome was closed or lost; starting it again.")
    try:
        session.__exit__(None, None, None)
    except Exception:  # noqa: BLE001
        pass
    session.__enter__()
    return session


def reconnect(session, log=print, alone: bool = True):
    """This worker's own connection to Chrome, made again. After a page froze, a worker's connection went deaf: its
    next pages loaded in Chrome (a Workday posting complete in half a second) while the worker waited 45 s and
    called the browser stuck, posting after posting. The same session object is returned. `alone`: no other worker
    is using this Chrome, so it may be restarted if it will not take the connection."""
    log("   connecting to the bot's Chrome again")
    had = getattr(session, "may_restart", None)
    try:
        session.__exit__(None, None, None)
    except Exception:  # noqa: BLE001
        pass
    try:
        if had is not None:
            session.may_restart = alone
        session.__enter__()
    except Exception as e:  # noqa: BLE001 - the retry then fails as before and the posting goes back to the pool
        log(f"   could not connect again: {type(e).__name__}")
    finally:
        if had is not None:
            session.may_restart = had
    return session


def _await_workday_step(page, seconds: float = 15) -> None:
    """After Apply, a Workday page draws its sign-in form (or its first fields) a few seconds late, longer when the
    machine is busy."""
    from . import signin, workday
    try:
        if not workday.is_workday(page):
            return
        for _ in range(int(seconds * 2)):
            if signin._visible(page, signin.PW) or _form_count(page) >= 3 or workday.footer(page)[0]:
                return
            page.wait_for_timeout(500)
    except Exception:  # noqa: BLE001
        pass


# The site's own search, filter and language boxes are not an application form. Amazon.jobs: "Search for jobs by title
# or keyword", "search job by location" and a language list made three fields, so Apply now was never pressed and the
# search boxes were filled as page 1.
_SITE_CHROME = re.compile(r"\bsearch\b|\bkeywords?\b|\bfilter\b|^\s*(?:english|español|language|select (?:a )?language)\s*$",
                          re.I)


def _start(page) -> None:
    """A posting page whose form is behind "Apply". On Workday, Apply opens a
    choice: use the last application, autofill from the resume, or apply by
    hand, in that order of preference."""
    for _ in range(3):
        decline_cookies(page)                        # a notice over the page covers Apply: it is answered first
        if len([f for f in F.discover(page) if f.get("visible") and not _SITE_CHROME.search(f.get("label") or "")]) >= 3:
            return
        btn = next((b for rx in START_CHOICES if (b := _button(page, rx))), None) or _button(page, START_RX)
        if not btn:
            return
        before = page.url
        # A button inside a link has no href of its own; the link's is the address to go to when the press changes
        # nothing.
        href = btn.get_attribute("href")
        if not href:
            try:
                href = btn.evaluate("e => { const a = e.closest('a'); return a ? a.href : null; }")
            except Exception:  # noqa: BLE001
                href = None
        known = set(page.context.pages)
        try:
            btn.click(timeout=5000)
        except Exception:  # noqa: BLE001
            if decline_cookies(page):
                continue                             # a notice was covering it: answered, so Apply is tried again
            try:
                said = (btn.inner_text(timeout=1000) or "").strip()
            except Exception:  # noqa: BLE001 - the page was drawn again: the button is looked up afresh
                _settle(page)
                continue
            if any(rx.search(said) for rx in START_CHOICES):
                try:
                    btn.evaluate("e => e.click()")
                    _settle(page)
                    continue
                except Exception:  # noqa: BLE001
                    pass
            # Covered or gone: an earlier press already opened something over it. Work at a Startup's Apply opens its
            # form as a window with one box, which is under three fields, so the loop pressed Apply again, 15 s and a
            # failed posting each.
            return
        _settle(page)
        # A worker sees every window on the shared browser. Only follow a popup
        # created by this page, and only a same-host application route.
        if page.url == before:
            popup_url = None
            for child in list(page.context.pages):
                if child in known or child is page:
                    continue
                try:
                    if child.opener() is not page:
                        continue
                    target = urlparse(child.url)
                    if (target.scheme == "https" and target.hostname == urlparse(before).hostname
                            and re.search(r"/(apply|application)(?:/|$)", target.path, re.I)):
                        popup_url = child.url
                        child.close()
                        break
                except Exception:
                    continue
            if popup_url:
                _go_built(page, popup_url)
                continue
        # A form (even of one box) opened over the page without leaving it: done. Not while Workday's choice window is
        # showing (Autofill with Resume / Apply Manually / Use My Last Application): that window holds a file box, so
        # the first version of this check stopped there and no choice was ever picked.
        if page.url == before and not any(_button(page, rx) for rx in START_CHOICES) and any(
                not _SITE_CHROME.search(f.get("label") or "") and f.get("visible") and f.get("kind") != "file"
                for f in F.discover(page)):
            return
        # Workday's Apply link sometimes does not navigate when clicked; its address does.
        if page.url == before and href and "/apply" in href and btn.is_visible()                 and not any(_button(page, rx) for rx in START_CHOICES):
            for extra in [pg for pg in page.context.pages if pg not in known and pg is not page]:
                try:
                    if extra.opener() is page:
                        extra.close()
                except Exception:  # noqa: BLE001
                    pass
            _go_built(page, _apply_address(page.url, href))


def _back_to_posting(page, url: str, signed: str) -> None:
    """After an account is made and its email link opened, the page is the
    site's "account activated" screen, not the application: go back to the posting."""
    from . import workday
    if _form_count(page) >= 3 or _button(page, START_RX) or any(_button(page, rx) for rx in START_CHOICES)             or (workday.is_workday(page) and workday.footer(page)[0]):
        return
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    _settle(page)


def _resume_first(page, resume: Path, log) -> bool:
    """Upload the resume before anything else, so the site's own resume
    autofill (Ashby "Autofill from resume", Lever, Workday) runs first and the
    filler then fills or corrects the rest."""
    from . import workday
    done = workday.swap_resume(page, str(resume), log)     # a Workday box still listing an older resume
    for f in F.discover(page):
        if f["kind"] == "file" and re.search(r"resume|\bcv\b|autofill", f["label"], re.I) \
                and not re.search(r"cover", f["label"], re.I):
            if F.fill(page, f, None, resume_path=str(resume)):
                done = True
    if not done:
        done = _attach_menu_upload(page, resume)
    if done:
        page.wait_for_timeout(2500)
        _settle(page)
        _wait_autofill(page)
        log("   resume uploaded first, for the site's own autofill")
    return done


# A button that opens an attach menu for the resume, whose file box is named only "File": Jobvite's "Add Resume*".
# Jobvite draws each button's menu at the end of the page (one #attachmentDropdown per button, in the buttons' order),
# not beside the button.
ATTACH_MENU_JS = r"""(mark) => {
  const named = el => {
    const ids = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean);
    const t = ids.map(i => (document.getElementById(i) || {}).textContent || '').join(' ') + ' ' +
              (el.getAttribute('attachment-label') || '') + ' ' + (el.getAttribute('aria-label') || '');
    return t.replace(/\s+/g, ' ').trim();
  };
  const shown = el => { for (let a = el; a; a = a.parentElement) { const s = getComputedStyle(a);
    if (s.display === 'none' || s.visibility === 'hidden') return false; } return true; };
  const buttons = [...document.querySelectorAll('button[aria-haspopup], [role=button][aria-haspopup]')]
    .filter(b => b.hasAttribute('jv-add-attachment') || b.hasAttribute('attachment-label') || /\b(resume|cv)\b/i.test(named(b)));
  const k = buttons.findIndex(b => /\b(resume|cv)\b/i.test(named(b)) && !/cover/i.test(named(b)));
  if (k < 0) return null;
  const b = buttons[k];
  if (mark === 'button') { b.setAttribute('data-jf-resume-button', '1'); return named(b); }
  let box = null;
  for (let a = b.parentElement, i = 0; a && i < 4 && !box; a = a.parentElement, i++) box = a.querySelector('input[type=file]');
  if (!box) {                                   // the menu that opened: the one shown now
    const menus = [...document.querySelectorAll('[id=attachmentDropdown], .jv-add-attachment-menu')];
    const open = menus.filter(m => shown(m) && m.querySelector('input[type=file]'));
    box = open.length === 1 ? open[0].querySelector('input[type=file]')
        : menus.length === buttons.length && menus[k] ? menus[k].querySelector('input[type=file]') : null;
  }
  if (!box) return null;
  box.setAttribute('data-jf-resume-menu', '1');
  return named(b);
}"""


def _attach_menu_upload(page, resume: Path) -> bool:
    """The resume set into the file box of an attach-a-resume menu button: the button is pressed (it only opens its
    menu), the menu's file box takes the file, and the menu is closed."""
    try:
        if not page.evaluate(ATTACH_MENU_JS, "button"):
            return False
        try:
            page.locator('[data-jf-resume-button="1"]').first.click(timeout=3000)
            page.wait_for_timeout(500)
        except Exception:  # noqa: BLE001
            pass
        if not page.evaluate(ATTACH_MENU_JS, "box"):
            return False
        box = page.locator('[data-jf-resume-menu="1"]').first
        if not box.evaluate(F.UPLOADED_JS):
            box.set_input_files(str(resume))
            page.wait_for_timeout(1500)
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass
        return bool(box.evaluate("el => el.files && el.files.length > 0")) or bool(box.evaluate(F.UPLOADED_JS))
    except Exception:  # noqa: BLE001
        return False
        box = page.locator('[data-jf-resume-menu="1"]').first
        if box.evaluate(F.UPLOADED_JS):
            return True
        box.set_input_files(str(resume))
        page.wait_for_timeout(1500)
        return True
    except Exception:  # noqa: BLE001
        return False


AUTOFILL_DONE = re.compile(r"autofill (?:completed|complete|finished)|we.?ve (?:filled|autofilled)", re.I)


def _wait_autofill(page, timeout: float = 40.0) -> None:
    """Ashby parses the resume after the upload and then rewrites the form."""
    if "ashbyhq.com" not in (page.url or ""):
        return
    end = time.time() + timeout
    while time.time() < end:
        if AUTOFILL_DONE.search(_body(page, 6000)):
            page.wait_for_timeout(1500)
            return
        page.wait_for_timeout(1000)


def _before_submit(page, job, profile, memory, sorter, page_flags, resume, store, log) -> None:
    """Just before Submit: let the page's own saves finish, then fill once more.
    A field that holds its answer is left alone; one a site's script cleared or
    never took is filled again. (Ashby ignores Submit while its autosave is in
    flight, and drops answers its resume parser overwrote.)"""
    _settle(page)
    page.wait_for_timeout(3000)
    try:
        again = plan_answers(page, job, profile, memory, sorter, page_flags)
        _cover_letters(again, job, profile, store, log, page_flags)
        fill_plan(page, again, resume)
    except Exception:  # noqa: BLE001 - a second pass is a safeguard, never a reason to stop
        pass
    _settle(page)
    page.wait_for_timeout(1500)


def _cover_letters(plan: list[dict], job: dict, profile: dict, store, log, page_flags) -> None:
    """Put the posting's cover letter into the plan's cover-letter fields."""
    fields = [p for p in plan if p["res"].get("category") == "cover_letter"]
    if not fields:
        return
    try:
        _attached_statement(plan, fields, job, profile, store, log, page_flags)
    except Exception as e:  # noqa: BLE001 - the statement stays unanswered
        if log:
            log(f"   cover letter statement not answered: {type(e).__name__}")
    if any(_is_trap(p) for p in plan if p["res"]["action"] in ("ask", "draft")):
        if any(p["q"]["required"] for p in fields) and log:
            log("   cover letter: the form has a bot-test question, so the letter is left for you too")
        return
    for p in fields:
        p["res"] = _cover_answer(p, job, profile, store, log, page_flags) or p["res"]


def _attached_statement(plan: list[dict], fields: list[dict], job: dict, profile: dict, store, log, page_flags) -> None:
    """"I have attached both a cover letter and resume" is true only where this page takes a cover-letter file and one
    is made for it: the letter is made first, then the statement answered Yes. Anywhere else it stays a thing the form
    requires and the bot has not done (answers._lacked_thing), and the posting is ineligible."""
    said = [p for p in plan if p["res"].get("needs") == "cover_letter"]
    boxes = [p for p in fields if p["field"]["kind"] == "file"]
    if not said or not boxes:
        return
    made = _cover_answer(boxes[0], job, profile, store, log, page_flags)
    if not made or made.get("action") != "upload":
        return
    boxes[0]["res"] = made
    for p in said:
        opts = p["q"].get("options") or []
        yes = next((o for o in opts if re.match(r"\s*yes\b", str(o), re.I)), None)
        if yes or p["q"].get("kind") == "boolean":
            p["res"] = {**p["res"], "action": "choose", "value": yes or "Yes", "category": "certify",
                        "why": "A cover letter is attached on this page."}


def _cover_answer(p: dict, job: dict, profile: dict, store=None, log=None, page_flags=None) -> dict | None:
    """The answer for a cover-letter field: the letter made for this posting (coverletter.py), as a file or as text.
    None = leave the field as planned."""
    from . import cover
    mode = (answers.get(profile, "filler.cover_letter") or "required").lower()
    if mode == "never" or (mode == "required" and not p["q"]["required"]):
        return None
    if (page_flags or {}).get("verdict") == "policy":
        if log:
            log("   cover letter: this form restricts AI-written material, so none is made")
        return None
    if p["field"]["kind"] == "file":
        fmt = (answers.get(profile, "filler.cover_letter_format") or "pdf").lower()
        path = cover.letter_file(job, store=store, fmt=fmt, log=log)
        return {"action": "upload", "value": "cover_letter", "path": str(path), "category": "cover_letter",
                "why": "A cover letter made for this posting from your presets."} if path else None
    text = cover.letter_text(job, store=store, max_words=cover.stated_limit(p["q"].get("label") or ""), log=log)
    if text:
        name = " ".join(filter(None, [answers.get(profile, "identity.first_name"),
                                      answers.get(profile, "identity.last_name")]))
        text = f"{text}\n{name}" if name else text
    return {"action": "fill", "value": text, "category": "cover_letter",
            "why": "A cover letter made for this posting from your presets."} if text else None


PRIVATE_CATEGORIES = frozenset({
    "first_name", "last_name", "full_name", "middle_name", "preferred_name", "legal_name_if_different", "email", "phone",
    "phone_country_code", "phone_extension", "phone_type", "linkedin", "github", "website", "pronouns",
    "name_pronunciation", "gender", "race", "hispanic_latino", "veteran", "military_spouse", "disability", "transgender",
    "sexual_orientation", "age", "employee_id", "today_date", "zip", "street_address", "address_line2"})
PRIVATE_LABEL = re.compile(r"address|street|\bzip\b|postal|date of birth|birth ?date|\bdob\b|social security|\bssn\b|passport|"
                           r"driver.?s? licen|national id|\bphone\b|mobile", re.I)


def _log_answers(plan: list[dict], log, width: int = 170) -> None:
    """One log line per answer the bot gave, with its value and where it came
    from, so a run can be audited afterwards. Private categories are logged
    by name only."""
    for p in plan:
        r, q = p["res"], p["q"]
        if r["action"] not in ("fill", "choose", "upload", "kept", "skip", "clear"):
            continue
        label = " ".join((q.get("label") or "").split())[:220]      # the whole question: an audit reads it
        cat = r.get("category") or "-"
        if r["action"] == "upload":
            # A transcript was logged as "uploaded resume", so the log read as a wrong file.
            what = "uploaded " + {"cover_letter": "cover letter file", "transcript": "transcript file",
                                  "references_doc": "a note: no references", "recommendation_doc":
                                  "a note: no letter of recommendation"}.get(cat, "resume")
        elif r["action"] == "skip":
            continue
        elif r["action"] == "clear":
            what = "emptied what the site put there" + ("" if r.get("verified") is not False else " (still not empty)")
        elif r["action"] == "kept":
            held = r.get("value")
            if held in (None, "", []) or cat in PRIVATE_CATEGORIES or PRIVATE_LABEL.search(label):
                what = "kept what the site's autofill put there"
            else:
                what = "kept: " + " ".join(str(held).split())[:width]
        elif cat in PRIVATE_CATEGORIES or PRIVATE_LABEL.search(label):
            what = "[private answer]"
        else:
            what = " ".join(str(r.get("value")).split())[:1500 if r.get("model_text") else width]
        if r.get("verified") is False and r["action"] != "clear":
            what += "  (not verified: the box was empty after typing)"
        if (p.get("fill_secs") or 0) >= SLOW_FILL:
            what += f"  (slow: {p['fill_secs']:g}s to fill a {p['field'].get('kind') if p.get('field') else '?'})"
        # "decided": the last resort answered (drafts.decide); the audit lists these apart.
        src = ("decided" if r.get("decided") else "model" if r.get("model_text") else "remembered" if r.get("remembered")
               else "bank")
        if "decision model" in (r.get("why") or ""):
            src += "+topic"                              # the bank answered a question the decision model routed
        log(f"   answer [{cat}/{src}] {label} -> {what}")


def _stop_kind(stops: list[dict]) -> tuple[str, str]:
    if any(_is_trap(p) for p in stops):
        return "trap", "Answer the outlined questions in the browser."
    if stops and all(p["res"].get("category") in ("lacks_document", "lacks_start") for p in stops):
        return "ineligible", "The form requires a document or a start date you do not have: " + \
            "; ".join((p["q"].get("label") or "")[:80] for p in stops)
    return "needs_answers", "Answer the outlined questions in the browser."


def _is_trap(p: dict) -> bool:
    flags = p["q"].get("flags") or {}
    if isinstance(flags, str):
        flags = json.loads(flags or "{}")
    if p["res"].get("category") == "bot_check" or (flags or {}).get("verdict") == "attention_check":
        return True
    # Text aimed at AI that was removed and ignored is no longer a trap; one with nothing else in it is.
    return (flags or {}).get("verdict") == "injection" and not p["res"].get("trap_removed")


def _question_detail(stops: list[dict], company: str) -> list[dict]:
    return [{"label": p["q"]["label"], "options": p["q"].get("options") or [], "kind": p["q"].get("kind"),
             "category": p["res"].get("category"), "company": company, "trap": _is_trap(p),
             "why": (p["res"].get("why") or "")[:160]} for p in stops]


def apply(store, job: dict, review: bool = False, dry_run: bool = False, wait=_console_wait,
          resume: Path | None = None, session=None, log=print, batch: bool = False, existing=None,
          budget: float | None = None) -> dict:
    from . import queue
    mine = False
    if batch and not dry_run and capture.current() is None and not capture.wanted():
        try:
            prof = answers.load_profile()
        except Exception:  # noqa: BLE001
            prof = {}
        if capture.enabled(prof):
            capture.want(job, "walk" if queue.WALK else "run", getattr(store, "path", None),
                         mhtml=((prof.get("snapshots") or {}).get("mhtml") is not False))
            mine = True
    try:
        res = _apply(store, job, review, dry_run, wait, resume, session, log, batch, existing, budget)
    except BaseException as e:
        if mine:
            capture.finish({"outcome": "failed", "reason": f"{type(e).__name__}: {str(e)[:200]}"}, log)
        raise
    finally:
        if mine:
            capture.unwant()
    if mine:
        _before_finish(res, job, log)
        sid = capture.finish(res, log)
        if sid:
            res["snapshot"] = sid
    return res


STUCK_OUTCOMES = ("failed", "needs_answers", "unconfirmed", "walked")


def _before_finish(res: dict, job: dict, log) -> None:
    """What the snapshot's final record keeps, read once: the stuck trace (logged from the same result; the batch then
    does not read the page again), the read-back at Submit, and the fields that took 8 s or more."""
    try:
        if res.get("page") is not None and res.get("outcome") in STUCK_OUTCOMES and "_stuck_done" not in res:
            from . import diagnose
            res["_stuck_done"] = diagnose.stuck(res["page"], res.get("plan"), job, res["outcome"], log)
    except Exception:  # noqa: BLE001
        pass
    res["_held"] = job.get("_held")
    res["_slow"] = [{"label": str(p["q"].get("label") or "")[:120], "secs": p["fill_secs"]}
                    for p in res.get("plan") or [] if (p.get("fill_secs") or 0) >= SLOW_FILL]


def _apply(store, job: dict, review: bool = False, dry_run: bool = False, wait=_console_wait,
           resume: Path | None = None, session=None, log=print, batch: bool = False, existing=None,
           budget: float | None = None) -> dict:
    """Fill (and unless review/dry_run, submit) one application, across as many
    pages as it has, signing in or creating an account when a page asks."""
    from . import greenhouse, oracle, queue, signin, workday
    from .. import config
    if config.is_banned(job.get("company")):
        log(f"   {job.get('company')} is banned (sources.yaml banned_companies); not applying")
        return {"outcome": "ineligible", "url": apply_url(job), "plan": [], "stops": []}
    if batch and not dry_run and not queue.WALK and existing is None:
        twin = same_job_sent(store, job)     # asked again before Submit: its twin may still be on its way now
        if twin:
            log(f"   {twin}")
            queue.label(store, job, "ineligible", twin, url=apply_url(job))
            return {"outcome": "ineligible", "url": apply_url(job), "plan": [], "stops": [], "job": job, "reason": twin}
    url = adp.career_url(apply_url(job))     # a tracker's short ADP link opens the employee sign-in
    platform = platform_of(url)
    resume = resume or resume_for(job)
    job["_resume"] = Path(resume).name           # fill_runs.resume: which of the three pages went with it
    try:                                         # fill_runs.resume_rev: which state of that page
        from .. import resume_history, resumes as _resumes
        # Only the bot's own page files are archived: a practice resume a test hands in is never kept in resumes/history.
        own = Path(resume).resolve() == _resumes.path_of(Path(resume).name).resolve()
        kept = resume_history.register(resume) if own else None
        job["_resume_rev"] = kept["revision"] if kept else None
    except Exception as e:  # noqa: BLE001 - the archive must never stop an application
        job["_resume_rev"] = None
        log(f"   resume revision not archived: {type(e).__name__}: {e}")
    log(f"   resume: {Path(resume).name}" + (f" @ {job['_resume_rev']}" if job.get("_resume_rev") else ""))
    steptime.start()                             # seconds per kind of step, written after each page
    profile = with_history(store, answers.load_profile())
    memory = remembered.Memory.from_store(store)
    sorter = answers.Sorter.from_store(store)
    owns = session is None
    session = session or Session().__enter__()
    page, plan, stops = None, [], []
    pressed = False                       # True once Submit has been pressed
    began = time.time()
    submitted_at = began

    def owner(kind: str, message: str, found=None) -> None:
        if (kind == "human_check" and platform == "greenhouse" and pressed
                and not str(job.get("id")).startswith("replay-") and not queue.WALK and signin.ALLOW_ACCOUNTS
                and page.locator("fieldset#email-verification").count()):
            message = greenhouse.email_notice(job.get("company"), submitted_at)
            log(f"   {job.get('company')}: {message}")
        if batch:
            raise Handoff(kind, message, found)
        _wait_owner(page, message, wait)

    deadline = time.time() + budget if (batch and budget) else None
    queued_from = signin.ACCOUNT_LOCK.waited()   # time spent queued for another worker's sign-in is not this posting's

    def tick() -> None:
        if batch and not pressed and stop_now_requested():
            raise Handoff("stopped", "Stopped by you (Stop now) before Submit; the posting goes back to the pool")
        if deadline and time.time() > deadline + (signin.ACCOUNT_LOCK.waited() - queued_from):
            raise Handoff("failed", f"took longer than {budget / 60:g} minutes; the run moved on")

    guide_state: dict = {}

    def guided(reason: str) -> bool:
        """The scripted flow has no move: the guide reads the page's controls and presses the one that goes on
        (guide.py; a rule when one control clearly does, else the local model's pick from a short menu). Never
        Submit, sign-in, a code or a way out of the application. True when a press changed the page; the usual
        plan and fill pass then runs on what appeared."""
        tick()
        if dry_run or page is None:
            return False
        started = any(p["res"]["action"] in ("fill", "choose", "upload") for p in plan)
        if reason == "no_form" and started:
            reason = "no_next"                    # once anything is filled, "Apply" may be the end, never a start
        if reason == "no_form" and not guide_state.get("framed"):
            # The form may sit in a frame: its own address is the form.
            inner = guide.framed_form(page)
            if inner:
                guide_state["framed"] = True
                log(f"   guide: the form is in a frame; opening it ({inner.split('?')[0][-70:]})")
                page.goto(inner, wait_until="domcontentloaded", timeout=45000)
                _settle(page)
                plan.append({"field": {"jf": "", "kind": "guide"},
                             "q": {"label": "[guide] opened the frame that holds the form", "options": [], "kind": "guide",
                                   "required": False},
                             "res": {"action": "guide", "value": "frame", "category": "navigation", "guided": "rule",
                                     "why": "rule: the page shows no form of its own; a frame on it does"}})
                return True
        moved = guide.unstick(page, reason, job, log, guide_state)
        if not moved:
            return False
        plan.append({"field": {"jf": "", "kind": "guide"},
                     "q": {"label": f"[guide] pressed {moved['role']} \"{moved['name'][:80]}\"", "options": [],
                           "kind": "guide", "required": False},
                     "res": {"action": "guide", "value": moved["name"], "category": "navigation",
                             "guided": moved["how"], "why": f"{moved['how']}: {guide.REASONS.get(moved['reason'], moved['reason'])}"}})
        capture.event("guide", f"{moved['role']} {moved['name'][:80]} ({moved['how']})")
        _settle(page)
        if signin._visible(page, signin.PW) and signin.handle(
                page, store, profile, wait=lambda m: owner("signin", m), log=log, company=job.get("company")) != "none":
            _settle(page)
        return True

    try:
        page = existing or session.new_page()
        if batch and existing is None and getattr(_ROUTE, "track_windows", False):
            _ROUTE.attempt_page = page
            _ROUTE.children = []
            try:
                page.on("popup", _ROUTE.children.append)
            except AttributeError:
                pass
        capture.begin(page, url)           # recorded from its first load, when a batch or a replay asked
        _note_tab(page)                    # for the watchdog
        _log_host_moves(page, log)
        # Playwright waits 30 s for an action on a box that will not take it; Federal Reserve's "My Experience" page
        # spent 13 minutes on such waits. 15 s is plenty for a real control.
        page.set_default_timeout(15000)
        page.set_default_navigation_timeout(45000)     # a verification link or a slow Apply page still loads
        status = 200
        osite = owner_session.site_for(url)
        if osite and batch and existing is None and not owner_session.connected(store, osite):
            raise Handoff("signin", owner_session.ask(osite))
        if existing is None:
            status = _goto(page, url)
            _settle(page)
            decline_cookies(page)
            _unwrap_iframe(page)
            _wait_for_form(page)
        if platform == "greenhouse" and (embed := greenhouse_embed(url)) and existing is None and (
                _form_count(page) < 3 or _left_the_job(page, url)):
            # The board sends its job pages to the company's careers site; Greenhouse's embed address still shows the
            # form.
            page.goto(embed, wait_until="domcontentloaded", timeout=45000)
            _settle(page)
            _wait_for_form(page)
            if "error=true" in page.url or (_form_count(page) < 3 and greenhouse_closed(url)):
                mark_gone(store, job)
                if batch or dry_run:
                    raise Handoff("gone", "The posting is closed (Greenhouse no longer lists it).")
                log("   the posting is closed")
                return {"outcome": "gone", "url": url, "plan": [], "stops": []}
        if existing is None and not _form_count(page) and _gone(page):
            mark_gone(store, job)
            if batch or dry_run:
                raise Handoff("gone", "The posting is closed (the site says it is gone).")
            log("   the posting is closed")
            return {"outcome": "gone", "url": url, "plan": [], "stops": []}
        if existing is None and not _form_count(page):
            seen = _body(page, 6000)
            if ALREADY_RX.search(seen):
                raise Handoff("already_applied", "The site says you already applied to this posting.")
            if status in GONE_STATUS and not _button(page, START_RX):
                # 404 or 410 with nothing to apply to: the posting was taken down.
                mark_gone(store, job)
                raise Handoff("gone", f"The posting is closed (the site answered {status}).")
            if status == 429 or (BLOCKED_RX.search(seen) and len(seen) < 3000) or (
                    status == 403 and not _button(page, START_RX)):
                raise Handoff("blocked", "The site refused the page (blocked or too many requests); "
                                         "its other postings are skipped in this run.")
            if status in TRANSIENT_STATUS or not refresh_if_error(page, log):
                raise Handoff("failed", f"The site kept answering with an error ({status}); a later run tries again.")
        if existing is None and meta.is_gone(_page_url(page)):
            mark_gone(store, job)
            raise Handoff("gone", "The posting is closed (Meta shows 'this job is no longer available').")
        if existing is None:
            from .. import hardqual as _hq
            desc = job.get("description") or ""
            title = job.get("title") or ""
            posting = _posting_text(page, 30000)
            why_not = ineligible(desc, title)
            if why_not == "not a technical role" and job.get("_technical_review") == desc:
                why_not = None
            if not why_not:
                why_not = ineligible(posting, title, role=_hq.is_stub(desc))
                if why_not == "not a technical role" and not dry_run and policy.review_role(title, posting):
                    why_not = None
            if why_not:
                if not dry_run:
                    queue.label(store, job, "ineligible", why_not, url=url)
                raise Handoff("ineligible", f"{posting_reason(why_not)}; the bot does not apply.")
            if meta.is_meta(_page_url(page)) and not meta.is_form(_page_url(page)) and (meta_form := meta.apply_url(_page_url(page))):
                # Meta: the posting page is read for eligibility, then the form is opened at its own address; "Apply
                # now" is a plain block no search finds.
                page.goto(meta_form, wait_until="domcontentloaded", timeout=45000)
                _settle(page)
            hosted = _apply_link_host(page)
            if hosted and platform_of(hosted) in NOT_AUTOMATED:
                why_not = f"applied for on {platform_of(hosted)} ({NOT_AUTOMATED[platform_of(hosted)]})"
                if not dry_run:
                    queue.label(store, job, "ineligible", why_not, url=url)
                raise Handoff("ineligible", f"{posting_reason(why_not)}; the bot does not apply.")
        page_scan = untrusted.sanitize_html(page.content(), "page")
        page_flags = page_scan.as_dict() if page_scan.verdict in ("injection", "policy") else None
        no_bots = [f.excerpt for f in page_scan.findings if f.verdict == "injection" and NO_BOTS.search(f.excerpt)]
        if dry_run:
            if not no_bots and platform == "oracle":
                # Oracle: the email step, read but not typed into.
                page.goto(oracle.email_url(page.url), wait_until="domcontentloaded", timeout=45000)
                _settle(page)
                seen = {"email_step": page.locator(oracle.EMAIL_BOX).count() > 0, "captcha": captcha_visible(page),
                        "honeypots": page.locator('input[name="honey-pot"]').count()}
                return {"outcome": "dry_run", "url": url, "plan": [], "page": page, "job": job, "signin": seen,
                        "predicted": "captcha" if seen["captcha"] else "signin" if seen["email_step"] else "no_form",
                        "no_bots": []}
            if not no_bots and not _form_count(page) and workday.is_workday(page):
                # Workday: the form is behind Apply and a sign-in. Go as far as
                # the sign-in page and say what it offers; type nothing.
                _start(page)
                seen = signin.describe(page)
                return {"outcome": "dry_run", "url": url, "plan": [], "page": page, "job": job, "signin": seen,
                        "predicted": "signin" if seen["sign_in"] or seen["password_boxes"] else
                        ("ready" if _form_count(page) >= 3 else "no_form"), "no_bots": []}
            plan = plan_answers(page, job, profile, memory, sorter, page_flags)
            _cover_letters(plan, job, profile, store, log, page_flags)   # made as a local file; nothing is uploaded
            return {"outcome": "dry_run", "url": url, "plan": plan, "page": page, "job": job,
                    "predicted": predict(page, plan, no_bots), "no_bots": no_bots[:1]}
        if no_bots:
            log(f"   the employer asks AI agents not to apply: {no_bots[0][:100]}")
            if batch:
                raise Handoff("no_bots", "The employer asks AI agents not to apply; apply yourself.")
            review = True
        code_tried = False                   # an Oracle emailed code is tried once per application (30-minute lock)
        adp_tried = False                    # and so is ADP's
        adp_opened = 0                       # times ADP's "Complete Your Application" was pressed (twice at most)
        exp_seen: dict = {}                  # per Workday page: entries each My Experience section had at first sight
        if platform == "oracle" or oracle.is_oracle(page):
            # Oracle: no account, an email and an emailed code (oracle.py). A posting stored as platform "other" that
            # lives on an Oracle host takes the same path: it went through the generic sign-in, never typed the code,
            # and ended "no Submit button found".
            if "/apply/" not in page.url:
                _go_built(page, oracle.email_url(page.url), log)
            code_tried = bool(oracle.sign_in(page, store, profile, owner, log, job.get("company")))
            signed = "none"
            manual = next((b for rx in START_CHOICES[3:] if (b := _button(page, rx))), None)
            if manual is not None and not any(rx.search(page.url) for rx in (re.compile(r"/apply/section"),)):
                manual.click()
                _settle(page)
        else:
            _start(page)
            _await_workday_step(page)
            if osite and owner_session.continue_session(page, store, osite, profile, log,
                                                        job.get("company")) == "signed_out":
                owner("signin", owner_session.ask(osite))
            signed = signin.handle(page, store, profile, wait=lambda m: owner("signin", m), log=log,
                                   company=job.get("company"))
        if signed != "none":
            _settle(page)
            if signed == "created":
                _back_to_posting(page, url, signed)
            _start(page)
            if signin.handle(page, store, profile, wait=lambda m: owner("signin", m), log=log, company=job.get("company")) != "none":
                _settle(page)
                _start(page)
        if platform == "greenhouse":
            greenhouse.before_fill(page, store, profile, wait=None if batch else (lambda m: owner("signin", m)), log=log)
        if not dry_run and meta.is_form(_page_url(page)):
            meta.label_fields(page)
            with signin.ACCOUNT_LOCK:
                meta.account_step(page, store, profile, log, job.get("company"))
            meta.fill_extras(page, profile, resume, log)

        def dead_end() -> None:
            """After Apply, a sign-in or Next the site may say the posting is
            closed or already applied to (Workday says so only once you are
            signed in), or answer with an error page. Only read when no form
            is showing, so a question such as "Have you already applied?" is
            never taken for the site's verdict."""
            if _form_count(page):
                return
            seen = _body(page, 6000)
            if ALREADY_RX.search(seen):
                raise Handoff("already_applied", "The site says you already applied to this posting.")
            if _closed_text(seen) and not _button(page, START_RX):
                mark_gone(store, job)
                raise Handoff("gone", "The posting is closed (the site says it is gone).")
            if not refresh_if_error(page, log):
                raise Handoff("failed", "The site kept answering with an error page; a later run tries again.")

        for k in ("transcript_tried", "transcript_attached"):
            job.pop(k, None)                       # what an earlier try attached says nothing about this one
        for step in range(MAX_STEPS):
            tick()
            decline_cookies(page)
            dead_end()
            wd = workday.is_workday(page)
            oc = platform == "oracle" or oracle.is_oracle(page)
            multi = wd or oc               # typed key by key, and filled again while each pass gets further
            if wd and workday.went_wrong(page) and not _form_count(page):
                owner("failed", "Workday says something went wrong (often a lost session); finish it yourself.")
            _resume_first(page, resume, log)
            if wd and not _form_count(page) and not FINAL_RX.match(workday.footer(page)[1] or ""):
                for _ in range(12):
                    page.wait_for_timeout(1000)
                    if _form_count(page):
                        break
                # Still nothing drawn, or only a sign-in form that appeared after the first check: look for a sign-in
                # once more.
                if signin.handle(page, store, profile, wait=lambda m: owner("signin", m), log=log,
                                 company=job.get("company")) != "none":
                    _settle(page)
                    _start(page)
            # Workday rebuilds a page as answers go in (each Application
            # Questions answer redraws the page) and can reveal new questions:
            # fill it again while each pass gets further (what already holds
            # its answer is skipped).
            last, seen_n = None, None
            if not dry_run and adp.is_adp(page):
                adp.settle(page)                 # its next screen is drawn a few seconds after Continue
                if adp_opened < 2 and adp.open_application(page, timeout_ms=0):
                    # The posting's own page again ("Pending Submission", one button): the application is behind it.
                    adp_opened += 1
                    log("   opened the application from ADP's posting page (Complete Your Application)")
                    _settle(page)
                    continue
            if not dry_run and adp.is_adp(page) and adp.choice_step(page, wait_ms=2500):
                # ADP Workforce Now asks where to send a verification code before the application opens. The emailed
                # code is read from the mailbox, once.
                if adp_tried:
                    owner("signin", "ADP asked for its verification code again; enter it yourself in this window.")
                adp_tried = True
                with signin.ACCOUNT_LOCK:
                    got = adp.verify(page, store, log, job.get("company"))
                if got != "ok":
                    owner("signin", {"no_code": "ADP's code did not arrive; enter it yourself in this window."}.get(
                        got, "ADP would not take the emailed code; enter it yourself in this window."))
                _settle(page)
                if adp_opened < 2 and adp.open_application(page):
                    adp_opened += 1
                    log("   opened the application from ADP's posting page (Complete Your Application)")
                    _settle(page)
                continue
            if not dry_run and oracle.is_oracle(page):
                for _ in range(8):
                    if oracle.code_screen(page) or page.locator("apply-flow-block .input-row").count():
                        break
                    page.wait_for_timeout(750)
                if not code_tried and oracle._shown(page, oracle.EMAIL_BOX) is not None \
                        and not page.locator("apply-flow-block").count():
                    # Oracle's email step met inside the page loop (drawn after sign_in stopped waiting): it is the
                    # sign-in step, never a page of questions.
                    code_tried = bool(oracle.sign_in(page, store, profile, owner, log, job.get("company")))
                    _settle(page)
                    continue
                if oracle.code_screen(page):
                    # The code screen is a sign-in step, never a page of questions. Tried once per application: more
                    # wrong codes risk the 30-minute lock.
                    if code_tried:
                        owner("signin", "Oracle still asks for the emailed code; enter it yourself in this window.")
                        break
                    code_tried = True
                    oracle._code_step(page, store, time.time() - 300, owner, log, job.get("company"))
                    _settle(page)
                    if not oracle.code_screen(page):
                        oracle.sign_in(page, store, profile, owner, log, job.get("company"))   # "Use My Profile" etc.
                    continue
                try:
                    oracle.drop_unnamed_entries(page, log)
                except Exception as e:  # noqa: BLE001 - the repair pass tries again after Submit
                    log(f"   blank entries not deleted: {type(e).__name__}")
            code_appeared = False
            step_plan, step_stops = [], []
            for rnd in range(5 if multi else 1):
                tick()
                if not dry_run and oc and oracle.code_screen(page):
                    code_appeared = True                 # drawn after the check above: handled as a sign-in step
                    break
                if wd and not dry_run:            # entries made the bank's, empty sections given entries, then the plan
                    seen = exp_seen.setdefault(workday.step(page), {})
                    _reconcile_experience(page, profile, log, seen)
                    _add_workday_entries(page, profile, log, seen)
                if rnd and ONE_PASS:
                    from .diagnose import _label_key
                    with steptime.clock("plan"):
                        need = _replan_keys(page, step_plan, step_stops)
                        fresh = plan_answers(page, job, profile, memory, sorter, page_flags, only=need) if need else []
                        _cover_letters(fresh, job, profile, store, log, page_flags)
                    if not need:
                        break                        # every field seen and holding its answer: the page is done
                    with steptime.clock("fill"):
                        again = fill_plan(page, fresh, resume, typed=multi)
                    step_plan = [p for p in step_plan if _label_key(p["q"].get("label")) not in need] + fresh
                    step_stops = [p for p in step_stops if _label_key(p["q"].get("label")) not in need] + again
                else:
                    with steptime.clock("plan"):
                        step_plan = plan_answers(page, job, profile, memory, sorter, page_flags)
                        _cover_letters(step_plan, job, profile, store, log, page_flags)
                    with steptime.clock("fill"):
                        step_stops = fill_plan(page, step_plan, resume, typed=multi)
                with steptime.clock("fill"):
                    if not dry_run and adp.is_adp(page):
                        # ADP's State list has no box to type into, so no reader finds it
                        state = str((profile.get("identity") or {}).get("state") or "")
                        adp.pick_state(page, answers.US_STATES.get(state.strip().lower(), ""), state, log)
                    if not dry_run and "lever.co" in _page_url(page):
                        # Lever keeps only a place picked from its own list
                        lever.pick_location(page, (profile.get("identity") or {}).get("location") or "", log)
                    if not dry_run and "rippling.com" in _page_url(page):
                        # Rippling's Location keeps only a place picked from its own list
                        rippling.pick_location(page, (profile.get("identity") or {}).get("location") or "", log)
                        # its resume parse empties the phone after each upload
                        rippling.fix_phone(page, (profile.get("identity") or {}).get("phone") or "", log)
                    if not dry_run and "smartrecruiters.com" in _page_url(page):
                        # an empty Experience or Education section is given the bank's entries
                        smartrecruiters.add_entries(page, profile, log)
                        # a "Cannot upload resume" dialog over the page is closed and the upload tried again
                        smartrecruiters.retry_resume(page, resume, log)
                        # the City box keeps only a place picked from its own suggestions
                        smartrecruiters.pick_location(page, (profile.get("identity") or {}).get("location") or "", log)
                        # an EEO list keeps only a picked row
                        smartrecruiters.pick_lists(page, step_plan, log)
                    if not dry_run and oc:
                        # an empty required Work and Education History block gets the bank's entries
                        _add_oracle_entries(page, job, profile, memory, sorter, page_flags, resume, log)
                        # the blank entries the resume reader added while the page was being filled go before Submit
                        # refuses the form for them
                        try:
                            oracle.drop_unnamed_entries(page, log)
                        except Exception as e:  # noqa: BLE001 - the repair pass tries again after Submit
                            log(f"   blank entries not deleted: {type(e).__name__}")
                if wd and not dry_run:            # an entry that counts only after its own Save / Done / OK
                    workday.save_entries(page, log)
                if not multi:
                    # A question drawn by an answer is planned and filled once, alone; the questions already answered
                    # are not touched again.
                    if not dry_run and step_plan:
                        try:
                            from .diagnose import _label_key
                            page.wait_for_timeout(500)
                            had = {_label_key(p["q"].get("label")) for p in step_plan}
                            # Planning again costs model calls for every essay on the page: only when the page
                            # now holds a question the plan has not seen.
                            drawn = {_label_key(f.get("label")) for f in F.discover(page)
                                     if f.get("visible") and f.get("kind") != "file"}
                            fresh = [p for p in plan_answers(page, job, profile, memory, sorter, page_flags,
                                                             only=drawn - had)
                                     if _label_key(p["q"].get("label")) not in had]                                 if drawn - had and len(drawn) > len(had) else []
                            if fresh:
                                log(f"   drawn after the first pass: {'; '.join(sorted(drawn - had))[:200]}"
                                    f" ({len(fresh)} planned)")
                            if fresh:
                                with steptime.clock("fill"):
                                    step_stops += fill_plan(page, fresh, resume)
                                step_plan += fresh
                        except Exception as e:  # noqa: BLE001 - the first pass stands
                            log(f"   questions drawn after the first pass not read: {type(e).__name__}")
                    break
                page.wait_for_timeout(600)
                left = sorted(p["q"]["label"] for p in step_stops)
                # A form that draws new questions as answers go in is looked at again until the number of questions
                # stops changing.
                grew = seen_n is not None and len(step_plan) != seen_n
                first = seen_n is None
                seen_n = len(step_plan)
                if (not left and not grew and not first) or (left and left == last and not grew):
                    break
                last = left
            if code_appeared:
                continue                                 # the next step's check enters the code (once per application)
            if wd and not dry_run and not job.get("transcript_tried") \
                    and any(p["res"].get("needs") == "transcript" for p in step_stops):
                # "Did you attach your transcript?" comes a page after the upload box: add it there and read this page
                # again, where the statement is then answered Yes (once per application).
                job["transcript_tried"] = True
                path = answers.get(profile, "filler.transcript_file")
                log("   this page asks for the transcript: adding it beside the resume on the earlier page")
                if path and workday.attach_on_earlier_page(page, path, log):
                    job["transcript_attached"] = True
                    log("   transcript added")
                else:
                    log("   the transcript could not be added")
                continue                                 # read whichever page the browser is on now
            plan += step_plan
            log(f"{job.get('company')} page {step + 1}: {len(step_plan)} fields, "
                f"{len(step_plan) - len(step_stops)} answered, {len(step_stops)} for you")
            if not step_plan:
                from . import diagnose
                log(diagnose.brief(page))
            log(steptime.page_line(step + 1))
            _log_answers(step_plan, log)
            capture.page_state(page, step + 1, step_plan,
                               extra=_page_record(page, step_plan) if capture.current() is not None else None)
            if step_stops:
                page.evaluate(HIGHLIGHT_JS, [p["field"]["jf"] for p in step_stops])
                for p in step_stops:
                    shown = p["q"].get("options") or []
                    log(f"   - {p['q']['label'][:90]}  ({p['res'].get('why', '')[:80]})"
                        + (f"  [{len(shown)} options: {' | '.join(str(o)[:34] for o in shown[:4])} ... {str(shown[-1])[:34]}]"
                           if shown else ""))
                stops += step_stops
                kind, said = _stop_kind(step_stops)
                owner(kind, said, step_stops)
                saved = remember_stops(store, page, step_stops, job.get("company") or "")
                log(f"   remembered {saved} answer(s) for next time")
            if captcha_visible(page) and not _token(page):
                owner("captcha", "Complete the CAPTCHA in the browser.")
            if wd:
                btn, text = workday.footer(page)
                if not dry_run:
                    _verify_experience(page, job, profile, memory, sorter, page_flags, resume, log, owner,
                                       exp_seen.setdefault(workday.step(page), {}))
                if not btn or FINAL_RX.match(text):
                    break                                    # Review: submit() presses Submit
                moved = workday.advance(page)
                if moved == "errors":
                    # Fill once more (a rebuilt page loses values), then try again.
                    fill_plan(page, plan_answers(page, job, profile, memory, sorter, page_flags), resume, typed=True)
                    moved = workday.advance(page)
                if moved == "errors":
                    errs = workday.errors(page)
                    log("   Workday reported: " + " | ".join(errs)[:300])
                    if any(ASSESSMENT_STEP.search(e) for e in errs):
                        owner("ineligible", "The application requires an assessment test before it goes on; the bot "
                              "does not take tests, so the posting is skipped.")
                    owner("needs_answers", "Workday lists errors on this page: " + " | ".join(errs)[:200],
                          [{"field": {"jf": ""}, "q": {"label": e[:120], "options": [], "kind": "text"},
                            "res": {"category": None, "why": "Workday error"}} for e in errs])
                elif moved == "wrong":
                    owner("failed", "Workday says something went wrong (often a lost session); finish it yourself.")
                elif moved == "stuck" and not guided("stuck"):
                    owner("failed", "Workday's Next button did nothing; finish this page yourself.")
                if signin.handle(page, store, profile, wait=lambda m: owner("signin", m), log=log, company=job.get("company")) != "none":
                    _settle(page)
                continue
            # The same page a third time: Next is not going on.
            where = (page.url or "").split("?")[0].split("#")[0]
            sig = (where, frozenset(re.sub(r"\W+", " ", str(p["q"].get("label") or "")).strip().lower()[:60] for p in step_plan))
            was = guide_state.get("sig")
            # (nine labels in ten the same counts: an error line drawn into one label must not hide the repeat)
            alike = bool(step_plan and was and was[0] == where and len(sig[1] & was[1]) >= 0.9 * max(len(sig[1]), len(was[1]), 1))
            guide_state["same"] = guide_state.get("same", 0) + 1 if alike else 0
            guide_state["sig"] = sig
            if guide_state["same"] >= 2:
                capture.then("same page came back")
                _refused_record(page, step_plan, "the same page came back after Next twice")
                said = _page_says(page)
                log("   the same page came back after Next twice; the form says: " + (" | ".join(said)[:300] or "nothing"))
                owner("failed", "The form did not go on after Next: the same page came back twice"
                      + (" (" + " | ".join(said)[:160] + ")" if said else "") + ". Nothing was submitted.")
                guide_state["same"] = 0
            if oc and not _button(page, FINAL_RX):
                manual = next((b for rx in START_CHOICES[3:] if (b := _button(page, rx))), None)
                if manual is not None:
                    manual.click()
                    _settle(page)
                    continue
            final = _button(page, FINAL_RX)
            nxt = None if final else _button(page, NEXT_RX)
            if not nxt:
                # No Next, and nothing that says Submit: the scripted flow has no move here. The guide presses the
                # control that goes on, and the loop fills whatever appeared.
                if not final and (not step_plan or not page.evaluate(SUBMIT_JS))                         and guided("no_form" if not step_plan else "no_next"):
                    continue
                break
            if not dry_run and adp.is_adp(page) and not adp_tried and adp.choice_step(page):
                # ADP's pane came up while this page was being filled: the next step's check enters the code.
                continue
            before_next = guide.fingerprint(page)
            _press_next(page, nxt, owner, log)
            capture.event("next")
            _settle(page)
            capture.then("moved on" if guide.fingerprint(page) != before_next else "Next changed nothing")
            if guide.fingerprint(page) == before_next:
                # the press changed nothing: another control may be the way on
                if not guided("stuck"):
                    guide_state["unmoved"] = guide_state.get("unmoved", 0) + 1
                    if guide_state["unmoved"] >= 2:
                        log("   the page did not change after Next twice and nothing else goes on; stopping here")
                        break
                else:
                    guide_state["unmoved"] = 0
            if signin.handle(page, store, profile, wait=lambda m: owner("signin", m), log=log, company=job.get("company")) != "none":
                _settle(page)
        if not any(p["res"]["action"] in ("fill", "choose", "upload") for p in plan):
            try:                                   # what the page showed, so the next one can be explained (no emails)
                seen_text = re.sub(r"\s+", " ", page.inner_text("body"))[:360]
                seen_text = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", seen_text)
                log(f"   the page showed: {seen_text}  ({page.url.split('?')[0][-90:]})")
            except Exception:  # noqa: BLE001
                pass
            try:
                empty_panel = page.evaluate("() => { const e = document.querySelector('[data-automation-id=signInContent]');"
                                            " return !!e && !(e.innerText || '').trim() && !e.querySelector('input'); }")
            except Exception:  # noqa: BLE001
                empty_panel = False
            if empty_panel and "maintenance-page" not in (page.url or ""):
                raise Handoff("failed", "No application form was found on the page: the site's sign-in panel came up "
                                        "empty. Try again later.")
            try:
                said = page.inner_text("body")[:6000]
            except Exception:  # noqa: BLE001
                said = ""
            if _closed_text(said) and not ALREADY_RX.search(said):
                # A closed posting whose page also carries a small form: dead_end() reads the page only when no form
                # shows, so it was labelled failed and retried.
                mark_gone(store, job)
                raise Handoff("gone", "The posting is closed (the site says it is gone).")
            if "maintenance-page" in (page.url or ""):
                raise Handoff("failed", "No application form was found on the page: the site's apply route shows its "
                                        "maintenance page. Try again later.")
            raise Handoff("failed", "No application form was found on the page, so nothing was filled or submitted.")
        given = [p for p in plan if p["res"]["action"] in ("fill", "choose", "upload")]
        alert_form = any(re.search(r"how often\b.{0,40}\breceive|\bjob alerts?\b|talent (community|network)|"
                                   r"\bsign up for (job )?(alerts|updates)\b", p["q"].get("label") or "", re.I) for p in plan)
        if (alert_form and not any(p["res"]["action"] == "upload" for p in given)) or (
                len(given) <= 2 and all(p["res"].get("category") in ("email", "privacy_ack", "opt_in", "acknowledge")
                                        for p in given) and not any(p["res"]["action"] == "upload" for p in given)):
            raise Handoff("failed", "No application form was found on the page: only an email box (a job-alert or "
                                    "talent-community sign-up). Nothing was submitted.")
        job["_held"] = _held_at_submit(page, plan, log)
        # The fact gate: every answer about to be sent is read a second time against the bank, and a screening answer
        # the form no longer shows is read from the form. An answer that says what the facts deny is never sent: the
        # posting is labelled failed, so a later run takes it again once the rule that answered is fixed.
        held_back = _fact_gate(plan, profile, job, log)
        if held_back and not queue.WALK and not review:
            if _restore_missing(page, plan, job, profile):
                job["_held"] = _held_at_submit(page, plan, log)
                held_back = _fact_gate(plan, profile, job, log)
            if held_back:
                raise Handoff("failed", held_back)
        if queue.WALK:
            try:
                at_end = bool(_button(page, FINAL_RX)) or bool(page.evaluate(SUBMIT_JS))
            except Exception:  # noqa: BLE001
                at_end = True
            if not at_end:
                log("   the walk stopped short: the last page read has no Next and no Submit, so the rest of the form "
                    "was not walked")
            log(f"   walked: {len(plan)} fields over {step + 1} page(s), Submit not pressed")
            _snapshot(page, job, "walked", log)
            return {"outcome": "walked", "url": url, "plan": plan, "stops": stops, "page": page, "job": job}
        if review:
            _wait_owner(page, "Review the form and click Submit yourself (or close the tab).", wait)
            record(store, job, "reviewed", plan, stops, url, began)
            return {"outcome": "reviewed", "url": url, "plan": plan, "stops": stops}
        def mark() -> None:
            """Called just before Submit is pressed. The posting is labelled
            unconfirmed in the queue first: if the run is killed or crashes in
            the next seconds, no later run applies to it a second time."""
            nonlocal pressed
            claim_submit(store, job, url, check=batch)
            pressed = True
            capture.mark_submit()            # the requests from here on are the submission

        def attempt_submit() -> str:
            with steptime.clock("submit"):
                return _attempt_submit()

        def _attempt_submit() -> str:
            if sent_through_another_listing(store, job, _page_url(page)):
                raise Handoff("already_applied", "This posting was already applied to through another listing; "
                                                 "nothing was sent.")
            if platform == "oracle" or oracle.is_oracle(page):
                clear_cookie_banner(page, log)        # a cookie footer hid the Submit button
                # Some employers ask for the emailed code only at Submit.
                if not oracle._shown(page, "button.apply-flow-pagination__submit-button, button:has-text('Submit')"):
                    raise Handoff("failed", "No Submit button found on this page; nothing was sent.")
                mark()
                oracle.submit(page, store, owner, log, job.get("company"))
                return _after_submit(page, owner, log)
            if not workday.is_workday(page):
                _before_submit(page, job, profile, memory, sorter, page_flags, resume, store, log)
            return submit(page, owner, log, mark)

        # The form can refuse Submit and list what is missing. Those fields are answered and Submit is pressed again,
        # up to twice more: a refusal that names missing fields means nothing went in.
        outcome = ""
        submitted_at = time.time()
        for round_ in range(3):
            try:
                outcome = attempt_submit()
                if outcome == "not_submitted":
                    capture.then("Submit refused")
                    _refused_record(page, plan, "Submit did not go through")
                if outcome == "not_submitted" and round_ < 2 and _repair_pass(
                        page, job, profile, memory, sorter, page_flags, resume, owner, log, guided=guided):
                    pressed = False
                    log("   Submit did not go through and the form flagged fields; trying once more")
                    continue
                break
            except Handoff as refused:
                if not (refused.kind == "failed" and refused.message.startswith("The form shows errors")
                        and VALIDATION_RX.search(refused.message)) or round_ >= 2:
                    raise
                pressed = False
                capture.then("Submit refused")
                _refused_record(page, plan, refused.message[:200])
                log("   the form listed what is missing; answering those fields, then submitting once more")
                if not _repair_pass(page, job, profile, memory, sorter, page_flags, resume, owner, log, guided=guided):
                    raise
        if outcome == "not_submitted":
            pressed = False            # nothing went in: the failure handler may label it failed, not unconfirmed
            raise Handoff("failed", "Submit did not go through: the form is still showing, so a required answer "
                                    "is probably missing.")
        if outcome == "unconfirmed" and not queue.WALK and confirmed_by_mail(job, submitted_at - 30):
            log("   submitted (no confirmation page, but the employer's email says the application was received)")
            outcome = "submitted"
        record(store, job, outcome, plan, stops, url, began)
        queue.label(store, job, outcome if outcome in ("submitted", "unconfirmed") else "failed", url=url)
        if outcome in ("submitted", "unconfirmed") and meta.is_meta(url):
            meta.after_submit(store, url, profile, job.get("company"))
        if batch and outcome == "submitted":
            _close(page)                     # a long run must not pile up finished tabs
        result = {"outcome": outcome, "url": url, "plan": plan, "stops": stops}
        if batch and outcome == "unconfirmed":
            result.update(page=page, job=job)
        return result
    except Handoff as h:
        job["_reason"] = h.message
        if dry_run:                          # a test touches no queue
            return {"outcome": "dry_run", "url": url, "plan": [], "page": page, "job": job, "predicted": h.kind,
                    "no_bots": []}
        if h.kind == "failed" and not pressed and page is not None and h.message.startswith(DEAD_END_REASONS):
            # "No application form" and "No Submit button" were one label for seven kinds of page. pagestate says
            # which it is, by rule and then by the local model, and the posting gets the label that fits, so a closed
            # posting or another hiring system is not opened again by three later runs.
            h = _dead_end(page, store, job, h, url, log)
        if h.kind == "already_applied":
            queue.clear(store, job)
            record(store, job, "already_applied", plan, stops, url, began)
            if job.get("id"):
                store.db.execute("UPDATE jobs SET status='applied', applied_at=COALESCE(applied_at, ?) WHERE id=?",
                                 (int(time.time()), job["id"]))
                store.db.commit()
            log("   the site says you already applied; moved to Applied")
            if batch:
                _close(page)
            return {"outcome": "already_applied", "url": url, "plan": plan, "stops": stops, "job": job}
        if h.kind == "stopped" and not pressed:
            queue.clear(store, job)
            log("   stopped before Submit: back in the pool")
            if batch:
                _close(page)
            return {"outcome": "stopped", "url": url, "plan": plan, "stops": stops, "job": job}
        if h.kind == "failed" and pressed and batch and h.message.startswith("The form shows errors")                 and VALIDATION_RX.search(h.message):
            pressed = False                  # the page lists what is missing: nothing went in, so it is a failure to try again
        refused = refused_note(getattr(page, "_jf_refused", None) if page is not None else None)
        if h.kind == "failed" and pressed and batch and refused:
            # The site's own reply refused the application: not received, and labelled so. Never sent again.
            queue.label(store, job, "not_received", refused, url=page.url if page else url)
            record(store, job, "not_received", plan, stops, url, began)
            log(f"   not_received: {refused}")
            return {"outcome": "not_received", "url": url, "plan": plan, "stops": stops, "job": job, "page": page,
                    "reason": refused}
        if h.kind == "failed" and pressed and batch:
            # Submit was pressed and the site then showed an error: the bot
            # cannot tell whether the application went in, so it is never
            # sent again. The mail scan can settle it after the tab closes.
            queue.label(store, job, "unconfirmed", h.message, url=page.url if page else url)
            record(store, job, "unconfirmed", plan, stops, url, began)
            log(f"   unconfirmed: {h.message}")
            return {"outcome": "unconfirmed", "url": url, "plan": plan, "stops": stops, "job": job, "page": page,
                    "reason": h.message}
        if h.kind in ("blocked", "failed"):
            queue.label(store, job, "failed", h.message, url=page.url if page else url)
            record(store, job, "failed", plan, stops, url, began)
            log(f"   {h.kind}: {h.message}")
            if batch:
                if page is not None:
                    # A failure left no trace to read: keep the page's text and HTML before its tab is closed.
                    _snapshot(page, job, h.kind, log)
                _close(page)
            return {"outcome": h.kind, "url": url, "plan": plan, "stops": stops, "job": job, "reason": h.message}
        detail = _question_detail(h.stops or stops, job.get("company") or "") if h.kind in ("trap", "needs_answers") \
            else None
        queue.label(store, job, h.kind, h.message, detail, url=page.url if page else url)
        record(store, job, h.kind, plan, h.stops or stops, url, began)
        log(f"   left for you ({h.kind}): {h.message}")
        if batch and h.kind in FINAL_KINDS:
            _close(page)
            return {"outcome": h.kind, "url": url, "plan": plan, "stops": h.stops or stops, "job": job}
        return {"outcome": h.kind, "url": url, "plan": plan, "stops": h.stops or stops, "page": page, "job": job, "reason": h.message}
    except BrowserStuck as e:
        if not batch:
            raise
        log(f"   Chrome is not loading pages: {e}")
        tab = _TABS.get(threading.get_ident())
        if tab:                              # over the DevTools port: a page that does not answer cannot block it
            _close_target(getattr(session, "port", 9333), tab)
        return {"outcome": "browser_stuck", "url": url, "plan": plan, "stops": stops, "job": job, "reason": str(e)[:200]}
    except Exception as e:  # noqa: BLE001 - in a batch one broken page is labelled and the run moves on
        if not batch:
            raise
        reason = f"{type(e).__name__}: {str(e)[:200]}"
        try:                                 # where it happened, for the run log (an audit found one with no way to tell)
            import traceback
            log("   at " + " <- ".join(f"{Path(f.filename).name}:{f.lineno} {f.name}"
                                       for f in reversed(traceback.extract_tb(e.__traceback__)[-4:])))
        except Exception:  # noqa: BLE001
            pass
        if not pressed and _connection_lost(session, e):
            # The worker's own connection to Chrome ended (its Playwright driver stopped), not anything on the page:
            # nothing was sent, so the posting is neither labelled nor given a try, and goes back to the pool. The
            # page is not touched again (a call on that connection fails); its tab is closed over the DevTools port. A
            # Submit the form turned down earlier in this attempt left "unconfirmed" with nothing sent: forgotten too.
            # After Submit it stays unconfirmed below, never sent twice.
            tab = _TABS.get(threading.get_ident())
            if tab:
                _close_target(getattr(session, "port", 9333), tab)
            if queue.state_of(store, job.get("id") or job.get("url")) == "unconfirmed":
                queue.clear(store, job)
            log(f"   connection lost: {reason[:160]}; nothing was sent, so the posting goes back to the pool")
            return {"outcome": "connection_lost", "url": url, "plan": plan, "stops": stops, "job": job,
                    "reason": reason}
        # After Submit was pressed an error says nothing about whether the
        # application went in: it is "unconfirmed" (never sent twice), and
        # the mail scan settles it when the employer's receipt arrives.
        state = "unconfirmed" if pressed else "failed"
        queue.label(store, job, state, reason, url=url)
        log(f"   {state}: {reason[:160]}")
        _close(page)
        return {"outcome": state, "url": url, "plan": plan, "stops": stops, "job": job, "reason": reason}
    finally:
        if owns:
            session.__exit__(None, None, None)


def predict(page, plan: list[dict], no_bots: list[str]) -> str:
    """What a real batch run would label this posting, judged from the first
    page without typing anything: no_bots, trap, needs_answers, captcha, or
    ready (it would fill and submit; an invisible check may still ask at Submit)."""
    if no_bots:
        return "no_bots"
    if any(_is_trap(p) for p in plan if p["res"]["action"] in ("ask", "draft")):
        return "trap"
    if not plan or not any(p["res"]["action"] in ("fill", "choose", "upload") for p in plan):
        return "no_form"
    need = [p for p in plan if p["res"]["action"] in ("ask", "draft") and p["q"]["required"]]
    if need:
        return "needs_answers"
    if captcha_visible(page):
        return "captcha"
    return "ready"


def _token(page) -> bool:
    try:
        return bool(page.evaluate(TOKEN_JS))
    except Exception:  # noqa: BLE001
        return False


def _repair_pass(page, job, profile, memory, sorter, page_flags, resume, owner, log, hops: int = 8,
                 guided=None) -> bool:
    """The form refused Submit and says which fields are missing. Those fields are read as required now (discover marks
    what the form flags as invalid), so planning the page again answers them through the usual chain (bank rules,
    remembered answers, the guarded model); then the pages are walked forward to the Submit button. True when a
    flagged field was found. Whatever still has no answer is handed over as a question, with its real label, instead
    of a failure."""
    from . import oracle
    found = False
    opened = 0
    pressed_issue = False
    flagged_seen: list[str] = []
    planned_seen: list[tuple] = []
    named, yes_no = F.named_missing(page)
    flagged_seen += [str(n) for n in named] + (["(yes/no left blank)"] if yes_no else [])
    if named or yes_no:
        # The form's own list of what is missing (Pinpoint): those questions are required from now on, on this page.
        try:
            setattr(page, "_jf_named", (named, yes_no))
        except Exception:  # noqa: BLE001
            pass
        found = True
        log("   the form names what is missing: " + " | ".join(named[:5])[:240]
            + (" | (yes/no answers left blank)" if yes_no else ""))
    for _ in range(hops):
        if oracle.is_oracle(page) and not pressed_issue and not any(
                f.get("invalid") and f.get("visible") for f in F.discover(page)):
            pressed_issue = True                 # nothing is flagged: the form's own button moves to the first issue
            if oracle.go_to_next_issue(page, log):
                found = True
                from . import diagnose
                log(diagnose.brief(page))
        if oracle.is_oracle(page) and oracle.drop_unnamed_entries(page, log):
            found = True                         # blank entries the resume reader made were the issues
        if oracle.is_oracle(page) and opened < 3 and oracle.open_invalid_entry(page, log):
            opened += 1                          # a named entry marked "Fields to fix": its fields are on the page now
            found = True
        tick_names = [f["label"][:60] for f in F.discover(page) if f.get("invalid") and f.get("visible")]
        if tick_names:
            found = True
            log(f"   the form flags {len(tick_names)} field(s): " + " | ".join(tick_names[:4]))
            flagged_seen += tick_names
        step_plan = plan_answers(page, job, profile, memory, sorter, page_flags)
        planned_seen += [((p["q"].get("label") or "")[:80], str(p["res"].get("value"))[:80]) for p in step_plan
                         if p["res"]["action"] in ("fill", "choose")]
        step_stops = fill_plan(page, step_plan, resume, typed=True)
        _log_answers(step_plan, log)
        capture.event("repair")
        capture.page_state(page, 0, step_plan, label="repair",
                           extra=_page_record(page, step_plan) if capture.current() is not None else None)
        if step_stops:
            page.evaluate(HIGHLIGHT_JS, [p["field"]["jf"] for p in step_stops])
            for p in step_stops:
                log(f"   - {p['q']['label'][:90]}  ({p['res'].get('why', '')[:80]})")
            owner(*_stop_kind(step_stops), step_stops)
        if guided and not tick_names and not step_stops and guide.says_incomplete(page) and guided("flagged"):
            found = True                         # a part of the form was opened: plan and fill it on the next hop
            continue
        final = _button(page, FINAL_RX)
        nxt = None if final else _button(page, NEXT_RX)
        if not nxt:
            # An entry opened for repair ends in "Save", which is not a Next: the guide presses it.
            if guided and not final and not page.evaluate(SUBMIT_JS) and guided("no_next"):
                continue
            break
        _press_next(page, nxt, owner, log)
        _settle(page)
    if found:
        # The same fields flagged and the same answers planned as in the pass before: pressing Submit again gets the
        # same refusal. The posting ends now with what the form says.
        seen = (tuple(sorted(set(flagged_seen))), tuple(sorted(set(planned_seen))))
        before = getattr(page, "_jf_repair_seen", None)
        try:
            setattr(page, "_jf_repair_seen", seen)
        except Exception:  # noqa: BLE001
            pass
        if before == seen:
            log("   the form flags the same fields as before and the answers are the same; not pressing Submit again")
            return False
    return found


def submit(page, owner, log, mark=None) -> str:
    """Press Submit and wait for the site's answer. `mark` is called just
    before the press, so the caller knows the application may have gone in."""
    clear_cookie_banner(page, log)                    # a banner that came back covers the button
    label = page.evaluate(SUBMIT_JS)
    if not label or not re.search(r"submit|send|apply", label, re.I) or re.search(r"upload|resume|cv|save|draft|with", label, re.I):
        # Nothing here says Submit (an upload button was once pressed as one): the posting is labelled
        # failed and tried again later, never unconfirmed.
        owner("failed", "No Submit button found on this page.")
        return "owner_submitted"
    from . import workday
    # A Submit button the form has switched off (Rippling's "Apply" until every required field holds a value) sends
    # nothing when pressed. Pressed after mark(), the posting would be labelled unconfirmed and never tried again
    # though nothing went in. Given a few seconds for the form's own checks to finish; still off, it is a failure
    # with what the form says, and a later run tries again.
    off = False
    for _ in range(8):
        try:
            off = bool(page.locator('[data-jf-submit="1"]').first.evaluate(
                "b => !!(b.disabled || b.getAttribute('aria-disabled') === 'true')"))
        except Exception:  # noqa: BLE001 - a button that cannot be asked is pressed as before
            off = False
        if not off:
            break
        page.wait_for_timeout(750)
    if off:
        said = _page_says(page)
        owner("failed", "The Submit button is switched off: the form still wants something"
              + (" (" + " | ".join(said)[:200] + ")" if said else "") + ". Nothing was sent.")
        return "owner_submitted"
    clear_over_submit(page, log)                      # the press below lands where the button is drawn
    if mark:
        mark()
    accepted = _watch_accepted(page)
    try:
        setattr(page, "_jf_refused", _watch_refused(page))   # read by apply() when the form then shows an error
    except Exception:  # noqa: BLE001
        pass
    went_wrong = None
    try:
        workday.click(page, page.locator('[data-jf-submit="1"]').first)     # through an overlay, as a person clicks
    except Exception as e:  # noqa: BLE001 - the press may have gone through before the click gave up
        went_wrong = e
        log(f"   the press on Submit did not return ({type(e).__name__}); reading what the site shows")
    outcome = _after_submit(page, owner, log, accepted=accepted)
    # A press that may have gone through is never followed by another one.
    return "unconfirmed" if went_wrong is not None and outcome == "not_submitted" else outcome


# The reply by which a system itself says an application went in. Workday ends with a "finalize" call that answers
# with the application's number, then opens the posting page again with no confirmation text.
ACCEPTED_REPLY = re.compile(r"/wday/cxs/[^/]+/jobapplication/[^/?]+/finalize(?:\?|$)", re.I)
# A confirmation page told by its address.
DONE_URL = re.compile(r"confirmation|thank|jobTasks/completed|/my-profile|/success(?=[/?#]|$)", re.I)


# A reply that refuses the application itself: Greenhouse answered 428 {"code": "captcha-retry"} and 422 "invalid
# attributes" after Submit, and showed only "There was an error processing your application". Trackers and analytics
# are not the application.
REFUSED_STATUS = {400, 409, 422, 428}
NOT_THE_APPLICATION = re.compile(r"analytics|telemetry|sentry|beacon|collect|metrics|track|log(?:s|ging)?(?:/|\?|$)|"
                                 r"pixel|datadog|segment|hotjar|optimizely|recaptcha/api2/(?:reload|clr)", re.I)


def _watch_refused(page) -> list[tuple[int, str]]:
    """(status, address) of each reply after Submit that refuses a POST to the site itself, filled as they arrive."""
    seen: list[tuple[int, str]] = []

    def look(reply) -> None:
        try:
            if reply.request.method in ("POST", "PUT") and reply.status in REFUSED_STATUS \
                    and not NOT_THE_APPLICATION.search(reply.url):
                seen.append((reply.status, reply.url))
        except Exception:  # noqa: BLE001
            pass

    try:
        page.on("response", look)
    except Exception:  # noqa: BLE001
        pass
    return seen


def refused_note(refused) -> str | None:
    """What a refused application is labelled with, or None when nothing refused it."""
    if not refused:
        return None
    status = refused[-1][0]
    why = {428: "its check for a person did not pass", 422: "it would not accept one of the answers",
           409: "it reported a conflict", 400: "it called the request invalid"}.get(status, "")
    return (f"Not received: the site refused the application after Submit (HTTP {status}"
            + (f": {why}" if why else "") + "). Apply by hand; the bot does not send it again.")


def ashby_block(url, payload):
    if urlparse(url).hostname != "jobs.ashbyhq.com" or "op=ApiSubmit" not in url:
        return ""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return ""
    result = data.get("submitApplicationFormAction") or data.get("submitMultipleFormsAction")
    messages = result.get("messages") if isinstance(result, dict) else None
    html = messages.get("blockMessageForCandidateHtml") if isinstance(messages, dict) else None
    if not html:
        return ""
    text = re.sub("<[^>]+>", " ", str(html))
    if re.search(r"application limit|limits on how|applied (multiple times )?recently|active applications|roles every", text, re.I):
        return "Ashby employer limit: recent or maximum applications reached."
    return "Ashby refused this application after Submit."


def ashby_accepted(url, payload):
    """A success can coexist with an employer's application limit. Require no messages."""
    if urlparse(url).hostname != "jobs.ashbyhq.com" or "op=ApiSubmit" not in url:
        return False
    if not isinstance(payload, dict) or payload.get("errors"):
        return False
    data = payload.get("data") or {}
    if not isinstance(data, dict):
        return False
    result = data.get("submitApplicationFormAction") or data.get("submitMultipleFormsAction")
    if not isinstance(result, dict) or "messages" not in result or result["messages"]:
        return False
    form = result.get("applicationFormResult")
    return isinstance(form, dict) and form.get("__typename") == "FormSubmitSuccess"


def _watch_accepted(page) -> list[str]:
    """The addresses of replies that say an application was accepted, filled as the page receives them."""
    seen: list[str] = []

    def look(reply) -> None:
        try:
            if reply.request.method != "POST" or reply.status != 200:
                return
            if ACCEPTED_REPLY.search(reply.url):
                seen.append(reply.url)
            elif "op=ApiSubmit" in reply.url and urlparse(reply.url).hostname == "jobs.ashbyhq.com":
                payload = reply.json()
                block = ashby_block(reply.url, payload)
                if block:
                    page._jf_ashby_block = block
                elif ashby_accepted(reply.url, payload):
                    seen.append(reply.url)
        except Exception:  # noqa: BLE001 - a reply that cannot be read says nothing
            pass

    try:
        page.on("response", look)
    except Exception:  # noqa: BLE001
        pass
    return seen


MAIL_CONFIRM_SECONDS = 120
_TITLE_STOP = {"intern", "internship", "and", "the", "for", "with", "summer", "2026", "2027", "2028", "new", "grad"}


def _title_words(title: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9+#]{3,}", (title or "").lower()) if w not in _TITLE_STOP}


def acknowledged(msg, job: dict) -> bool:
    """An email that says this application was received: the mail classifier calls it "applied", it names the
    posting (most of the title's words) and it is from or names the employer (mail.employer_named)."""
    from .. import mail
    try:
        if mail.rule_classify(msg)["kind"] != mail.KIND_APPLIED:
            return False
    except Exception:  # noqa: BLE001
        return False
    text = f"{msg.subject}\n{msg.body or msg.snippet}".lower()
    if _NOT_RECEIVED.search(text) or (_TO_FINISH.search(text) and not _RECEIVED.search(text)):
        return False
    words = _title_words(job.get("title") or "")
    if not words or len([w for w in words if re.search(rf"(?<![a-z0-9]){re.escape(w)}(?![a-z0-9])", text)]) \
            < max(2, int(len(words) * 0.75 + 0.5)):
        return False
    # The employer as well as the title: many employers post a "Software Engineer Intern", and a batch sends several
    # applications at once, so another one's receipt can arrive inside the wait.
    return mail.employer_named(job, msg.from_addr, msg.from_name, msg.subject, msg.body or msg.snippet)


_NOT_RECEIVED = re.compile(r"continue to apply|saved a draft|pending task|not (?:yet )?(?:been )?submitted", re.I)
# Envita's acknowledgement says "We have received your application" and then "complete your application" (its
# profile step): the received words decide.
_TO_FINISH = re.compile(r"complete (?:and submit )?your (?:job )?application|finish your application", re.I)
_RECEIVED = re.compile(r"(?:have|has been) received your application|application (?:has been |was )?(?:received|submitted)"
                       r"|thank(?:s| you) for (?:applying|your application|submitting)", re.I)


def confirmed_by_mail(job: dict, since: float, timeout: float = MAIL_CONFIRM_SECONDS, poll: float = 10.0) -> bool:
    """After Submit with no confirmation page: wait for the employer's "thank you for applying" email. Envita:
    Workday's acknowledgement came 20 s after Submit both times while the page was not read as a confirmation, so
    both postings were left "unconfirmed" though they had gone in. Read-only (signin's mailbox reader: nothing
    marked read); no mailbox set up, no email: unconfirmed as before."""
    from . import signin
    end = time.time() + timeout
    while time.time() < end:
        try:
            for msg in signin._recent_since(since):
                if acknowledged(msg, job):
                    return True
        except Exception:  # noqa: BLE001 - a mailbox hiccup leaves the posting unconfirmed, as before
            return False
        time.sleep(poll)
    return False


def settle_unconfirmed(store, days: int = 14, log=print) -> int:
    """Reconcile the archive, including late receipts with a unique posting match."""
    from .. import submission_mail
    with store.db:
        result = submission_mail.reconcile(store)
    if result["confirmed"]:
        log(f"{result['confirmed']} application(s) confirmed by linked receipts")
    return result["confirmed"]


_APPLIED_JS = ("() => ![...document.querySelectorAll('[role=dialog], dialog[open]')].some(d => d.getBoundingClientRect().width > 0)"
               " && [...document.querySelectorAll('a, button')].some(e => /^applied$/i.test((e.innerText || '').trim()))")


_APPLIED_SITES = ("workatastartup.com",)


def _applied_control(page) -> bool:
    """Work at a Startup shows no confirmation page: its window closes and the posting's Apply control turns into
    "Applied". Only on that site, and only with no window open."""
    try:
        return any(h in (page.url or "") for h in _APPLIED_SITES) and bool(page.evaluate(_APPLIED_JS))
    except Exception:  # noqa: BLE001 - a page that cannot be asked is judged as before
        return False


CHECK_GRACE_SECONDS = 45


def _let_check_finish(page, seconds: float | None = None) -> str | None:
    """Watch a check that appeared after Submit for up to `seconds`: "done" when the application confirms, "gone" when
    the check's frame has closed (the page then goes on as before), None when it is still there."""
    end = time.time() + (CHECK_GRACE_SECONDS if seconds is None else seconds)
    while time.time() < end:
        page.wait_for_timeout(1500)
        try:
            body = page.inner_text("body")[:20000]
        except Exception:  # noqa: BLE001
            continue
        if DONE_TEXT.search(body) or re.search(r"confirmation|thank|jobTasks/completed|/my-profile", page.url, re.I)                 or _applied_control(page):
            return "done"
        if not captcha_visible(page):
            return "gone"
    return None


def _after_submit(page, owner, log, timeout: float = 60, accepted: list | None = None) -> str:
    end = time.time() + timeout
    asked = False
    grace_used = False
    while time.time() < end:
        page.wait_for_timeout(1500)
        block = getattr(page, "_jf_ashby_block", None)
        if isinstance(block, str) and block:
            raise Handoff("not_received", block)
        if accepted:
            log("   submitted (the site's own reply accepted the application)")
            return "submitted"
        try:
            body = page.inner_text("body")[:20000]
        except Exception:  # noqa: BLE001
            continue
        if DONE_TEXT.search(body) or DONE_URL.search(page.url):
            log("   submitted")
            return "submitted"
        if _applied_control(page):
            log("   submitted (the page's Apply control now reads Applied)")
            return "submitted"
        if ALREADY_RX.search(body) and not _form_count(page):
            raise Handoff("already_applied", "The site says you already applied to this posting.")
        bot_check = BOT_CHECK_TEXT.search(body) or page.locator(BOT_CHECK_DOM).count() > 0
        if bot_check and not asked:
            owner("human_check", "Complete the verification shown on the application.")
            asked, end = True, time.time() + timeout
            continue
        if captcha_visible(page) and not _token(page) and not asked:
            # The site's own check may finish by itself within seconds (a passive verification that runs after the
            # press); it is given time before the posting is handed over. Nothing is solved or clicked here: the page
            # is only watched.
            if not grace_used:
                grace_used = True
                seen = _let_check_finish(page)
                if seen == "done":
                    log("   submitted (the site's own check finished by itself)")
                    return "submitted"
                if seen == "gone":
                    continue
            owner("captcha", "A CAPTCHA appeared after Submit; complete it in the browser.")
            asked, end = True, time.time() + timeout
            continue
        fix = NEEDS_FIX.findall(body)
        if fix and not asked:
            msg = " | ".join(dict.fromkeys(" ".join(x.split()) for x in fix))[:200]
            log("   the form reported: " + msg)
            owner("failed", "The form shows errors: " + msg)
            asked, end = True, time.time() + timeout
            continue
        # Only errors the page shows: innerText of a hidden element is its text all the same, and Lever keeps "File
        # exceeds the maximum upload size of 100MB" on every form, display:none.
        errors = page.evaluate(SHOWN_ERRORS_JS)
        if errors and not asked:
            log("   the form reported: " + " | ".join(errors))
            owner("failed", "The form shows errors: " + " | ".join(errors)[:200])
            asked, end = True, time.time() + timeout
    try:
        body = page.inner_text("body")[:20000]
    except Exception:  # noqa: BLE001
        body = ""
    if DONE_TEXT.search(body):
        return "submitted"
    # Still on the form with its Submit button and no confirmation: the press did
    # nothing (Ashby ignores Submit while a required answer is missing, and says
    # nothing visible). That is a failure to try again, not an application that may
    # have gone in. A page that changed is "unconfirmed", as before.
    try:
        if _form_count(page) >= 3 and page.evaluate(SUBMIT_JS):
            return "not_submitted"
    except Exception:  # noqa: BLE001
        pass
    return "unconfirmed"


SUPPORTED = AUTOMATED


def select_jobs(store, limit: int, platforms=AUTOMATED, min_score: float | None = None,
                retry: bool = False, per_company: int = 2, walk: bool = False,
                prefer_days: int | None = None, preview: bool = False, defer_descriptions: bool = False,
                batch_cache=None, exclude=()) -> list[dict]:
    """The postings a batch applies to, in the bot's own order: one application per requisition, at most `per_company`
    per employer. Nothing under focus.bot_min_score() is taken while anything above it is left, whatever `min_score`
    says; a lower `min_score` only lets the batch go on below the floor after that. `preview` writes nothing: no
    contact refresh, no description fetched. A posting whose role family is in focus.bot_skip_families() is never
    taken, pinned or not, and at most focus.bot_other_share() of the batch comes from outside every focus segment.
    Nor is one posted more than focus.bot_max_age_days() ago, pinned or not."""
    from .. import focus, rank
    from . import queue
    if min_score is None:
        min_score = focus.bot_min_score()
    skip_families = focus.bot_skip_families()
    max_age = focus.bot_max_age_days()
    other_share = focus.bot_other_share()
    others_left = limit if other_share >= 1.0 else int(limit * other_share)
    from .. import people
    if not preview:
        people.refresh_rank(store)
    hold = 0 if walk else focus.outreach_hold_hours() * 3600
    answered = people.outreach_answered(store) if hold else set()
    queue.ensure_schema(store)               # CREATE ... IF NOT EXISTS: nothing is written where the tables are
    # "unconfirmed" (Submit was pressed, no confirmation seen) is never applied
    # to again, retry or not: the application may already be in.
    skip = list(queue.DONE) + ["unconfirmed", "not_received"] + ([] if retry or walk else list(queue.WAITING) + ["failed"])
    # Tried again without being asked: a posting that failed (an error, a
    # timeout), one that showed a CAPTCHA or could not sign in a day or more
    # ago (a code that never arrived, a password saved since), and one whose
    # questions may be answerable now (answers were added since). Each at
    # most RETRY_FAILED tries; one sign-in attempt a day is far from a lockout.
    since_answers = queue.answers_changed_at(store)
    try:
        pinned = [str(x) for x in json.loads(store.get_meta("bot_include_ids") or "[]")][:2000]
    except Exception:  # noqa: BLE001
        pinned = []
    rows = store.db.execute(
        "SELECT j.*, q.state AS prior_state, q.reason AS prior_reason, q.tries AS prior_tries, "
        "q.updated_at AS prior_at FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
        "WHERE j.us = 1 AND j.gone_at IS NULL AND COALESCE(j.status, 'new') NOT IN ('applied', 'closed') "
        "AND COALESCE(j.gone_checks, 0) = 0 "
        # A posting at RETRY_FAILED tries is not chosen again, with --retry or without: a failure, or a check only a
        # person passes, never. One that stopped at a sign-in or a question comes back only after the answers or the
        # bot have changed since.
        "AND NOT (COALESCE(q.tries, 0) >= %d AND (COALESCE(q.state, '') IN ('failed', 'captcha', 'human_check', "
        "'trap') OR (COALESCE(q.state, '') IN ('signin', 'needs_answers') AND q.updated_at >= ?))) " % RETRY_FAILED +
        "AND (j.score >= ? OR j.id IN (%s)) AND (q.state IS NULL OR q.state NOT IN (%s) "
        "OR (q.tries < ? AND (q.state = 'failed' OR (q.state IN ('captcha', 'signin') AND q.updated_at < ?) "
        "OR (q.state IN ('needs_answers', 'signin') AND q.updated_at < ?))))" % (",".join("?" * len(pinned)) or "NULL",
                                                                                  ",".join("?" * len(skip))),
        (int(since_answers), min_score, *pinned, *skip, RETRY_FAILED, int(time.time() - CAPTCHA_RETRY_HOURS * 3600),
         int(since_answers)))
    # Without replacement: a posting that was applied to is never drawn again, and neither is another listing of the
    # same requisition (the same title at the same employer in another city, or a second row for the same job).
    out, seen, per = [], applied_requisitions(store), applied_company_counts(store)
    sent_ids = applied_posting_ids(store)    # the hiring systems' own ids: one posting listed twice is one
    connected_sites = {s for s in owner_session.SITES if owner_session.connected(store, s)}
    from ..normalize import is_us, norm_company, place_or_url_place
    from .. import config
    fam_share, fin_share = focus.bot_family_share(), focus.bot_finance_share()
    fam_max = limit if fam_share >= 1.0 or limit < 3 else max(1, int(limit * fam_share))
    fin_max = limit if fin_share >= 1.0 or limit < 3 else max(1, int(limit * fin_share))
    fin_names = config.finance_names() if fin_max < limit else set()
    fam_count: dict = {}
    fin_count, held = 0, []
    banned = config.banned_names()
    from .. import hardqual
    jd_budget = 60                          # full descriptions fetched for stub rows with a non-technical-looking title
    prefer = focus.bot_prefer_days() if prefer_days is None else max(0, int(prefer_days))
    # The bot's own order: quality first, age and a stated level as small boosts.
    if exclude:
        rows = (r for r in rows if r["id"] not in exclude)
    if batch_cache is None:
        batch_cache = {}
    if "weights" not in batch_cache:
        columns = {col[1] for col in store.db.execute("PRAGMA table_info(fill_runs)")}
        history = (store.db.execute("SELECT url, outcome, seconds FROM fill_runs ORDER BY id DESC LIMIT 3000")
                   if {"url", "outcome", "seconds", "id"} <= columns else [])
        weights = policy.platform_weights((platform_of(u), o, sec) for u, o, sec in history)
        batch_cache["weights"] = weights
    weights = batch_cache["weights"]
    ranked = rank.bot_ranked(rows, prefer, weight=lambda r: weights.get(platform_of(r["url"]), 1.0),
                             project=lambda row: (row["id"], row["score"], row["prior_state"]),
                             key_cache=batch_cache.setdefault("rank_keys", {}),
                             now=batch_cache.setdefault("rank_time", time.time()))
    selection_time = time.time()
    # The floor holds: nothing under focus.bot_min_score() is taken while anything at or above it is left. A lower
    # `min_score` only lets a batch go on below the floor once the postings above it are used up; pinned postings
    # count as above it.
    floor = focus.bot_min_score()
    pinned_set = set(pinned)
    tiers = [[], []]
    for jid, score, prior in ranked:
        below = (score or 0) < floor and str(jid) not in pinned_set
        tiers[int(below)].append((jid, prior))
    held: list = []

    def consider(r) -> bool:
        """Take the posting if it may be taken. True once the batch is full."""
        nonlocal fin_count, others_left, jd_budget
        current = store.db.execute(
            "SELECT j.*, q.state AS prior_state, q.reason AS prior_reason, q.tries AS prior_tries, "
            "q.updated_at AS prior_at FROM jobs j LEFT JOIN apply_queue q ON q.job_id=j.id WHERE j.id=?",
            (r[0],)).fetchone()
        if current is None or current["prior_state"] != r[1] or current["status"] in ("applied", "closed"):
            return False
        job = dict(current)
        if banned and norm_company(job.get("company") or "") in banned:
            return False
        if focus.too_old(job, max_age):
            return False
        dest = apply_url(job)
        if platform_of(dest) not in platforms:
            return False
        # The stored `us` is only what the classifier said when the row was first seen; a place it reads as foreign
        # today is never applied to.
        if is_us(place_or_url_place(job.get("location"), job.get("url")), bool(job.get("remote"))) is False:
            return False
        osite = owner_session.site_for(dest)
        if osite and osite not in connected_sites:
            return False
        key = rank.req_key(job["company"], job["title"], job["location"])
        pid = posting_id(dest) or posting_id(job.get("url"))
        if key in seen or per.get(key[0], 0) >= per_company or (pid and pid in sent_ids):
            return False
        if not retry and not walk and job["id"] not in pinned_set:
            if job["prior_state"] == "signin" and policy.sign_in_reason(job["prior_reason"]) == "previously refused login":
                from . import signin
                from .. import accounts
                account = accounts.site_of(dest)
                if account and signin.refused_before(store, account["key"]):
                    return False
            delay = policy.retry_delay(job["prior_state"], job["prior_reason"], job["prior_tries"] or 0)
            last = job["prior_at"] or 0
            if delay and selection_time - last < delay and (job["prior_state"] == "captcha" or last >= since_answers):
                return False
        if hardqual.is_stub(job.get("description")) and hardqual.reads_non_technical(job.get("title") or ""):
            # A title that reads as non-technical, with only a collector's stub behind it (3,022 of 3,795 open YC
            # rows): the full description is fetched now, since a title of common words ("Summer Intern 2027") can be
            # engineering work and "Student Success Coach" cannot. A row that cannot be read at all (no reader for its
            # site) is judged as before: by its score and, for a title naming a business function, by ineligible().
            if jd_budget > 0 and not preview and not defer_descriptions and not hardqual.names_non_technical_function(job.get("title") or ""):
                jd_budget -= 1
                hardqual.jd_for(store, job)
        why = ineligible(job.get("description"), job.get("title") or "")
        if why == "not a technical role" and not preview and policy.review_role(job.get("title"), job.get("description")):
            job["_technical_review"] = job["description"]
        elif why:
            return False
        fam_now = focus.family(job) if skip_families else ""
        title_now = job.get("title") or ""
        if "robotics" in skip_families and re.search(r"\brobot\w*", title_now, re.I):
            # A title that says robotics is robotics, whatever family its other words give it.
            return False
        if fam_now in skip_families and not (fam_now == "non_tech" and (
                job.get("_technical_review") or hardqual.jd_is_technical(job.get("description") or "")
                or hardqual.names_engineering(title_now) or (hardqual.is_stub(job.get("description"))
                                                         and not hardqual.names_non_technical_function(title_now)))):
            # "non_tech" is skipped only for a title that names no engineering work and whose description was read (or
            # that names a business function). "Engineer I" names no discipline and reads as non_tech, but it is
            # engineering; a stub that cannot be read ("Controls Technician") is judged as before. The score floor
            # decides both.
            return False
        if hold and job["id"] not in pinned and job["id"] not in answered and focus.segments(job) \
                and time.time() - (job.get("first_seen") or 0) < hold:
            return False
        outside = other_share < 1.0 and not focus.segments(job)
        if outside and others_left <= 0:
            return False
        # Soft caps on the batch's mix: no role family above bot_family_share, finance firms no higher than
        # bot_finance_share. A posting a cap holds back waits; if the tier has nothing else it fills the batch.
        fam = focus.family(job)
        is_fin = bool(fin_names) and norm_company(job.get("company") or "") in fin_names
        if fam_count.get(fam, 0) >= fam_max or (is_fin and fin_count >= fin_max):
            held.append((job, key, outside, fam, is_fin))
            return False
        seen.add(key)
        if pid:
            sent_ids.add(pid)
        per[key[0]] = per.get(key[0], 0) + 1
        fam_count[fam] = fam_count.get(fam, 0) + 1
        fin_count += is_fin
        if outside:
            others_left -= 1
        out.append(job)
        return len(out) >= limit

    above = 0
    for tier_no, tier in enumerate(tiers):
        held = []
        if retry and not walk:
            tier.sort(key=lambda row: bool(row[1]) and str(row[0]) not in pinned_set)
        full = any(consider(r) for r in tier)
        if not full:
            # What a soft cap held back fills the batch before the next tier (below the floor) is touched.
            for job, key, outside, fam, is_fin in held:
                if len(out) >= limit:
                    break
                pid = posting_id(apply_url(job)) or posting_id(job.get("url"))
                if key in seen or per.get(key[0], 0) >= per_company or (outside and others_left <= 0)                         or (pid and pid in sent_ids):
                    continue
                seen.add(key)
                if pid:
                    sent_ids.add(pid)
                per[key[0]] = per.get(key[0], 0) + 1
                if outside:
                    others_left -= 1
                out.append(job)
        if tier_no == 0:
            above = len(out)
        if len(out) >= limit or min_score >= floor:
            break
    # How many of these are under the floor, for the run's log (run_batch says so when a batch goes below it).
    select_jobs.below_floor = len(out) - above
    return out


APPLIED_MEMORY_DAYS = 120   # the same title at the same employer after this long is a new requisition


COMPANY_WINDOW_DAYS = 60    # employers cap applications


def applied_company_counts(store, days: int = COMPANY_WINDOW_DAYS) -> dict:
    """How many applications each employer already has from the last `days`
    (jobs marked applied, and the bot's submitted or unconfirmed postings), so
    `per_company` limits what is sent to one employer across runs, not only in one."""
    from .. import rank
    from . import queue
    queue.ensure_schema(store)
    since = int(time.time() - days * 86400)
    out: dict = {}
    for r in store.db.execute(
            "SELECT j.company, j.title, j.location FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
            "WHERE (j.status = 'applied' AND COALESCE(j.applied_at, ?) >= ?) "
            "OR (q.state IN ('submitted', 'unconfirmed') AND q.updated_at >= ?)", (since, since, since)):
        key = rank.req_key(r["company"], r["title"], r["location"])
        out.setdefault(key[0], set()).add(key)
    return {k: len(v) for k, v in out.items()}


def applied_posting_ids(store, days: int = APPLIED_MEMORY_DAYS) -> set:
    """The hiring systems' own ids (posting_id) of the postings already applied to in the last `days`, from both the
    row's address and the address the bot ended on, so one posting listed twice is never sent twice."""
    from . import queue
    queue.ensure_schema(store)
    since = int(time.time() - days * 86400)
    rows = store.db.execute(
        "SELECT j.url, q.url FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
        "WHERE (j.status = 'applied' AND COALESCE(j.applied_at, ?) >= ?) "
        "OR (q.state IN ('submitted', 'unconfirmed', 'not_received') AND q.updated_at >= ?)", (since, since, since))
    return {pid for r in rows for u in (r[0], r[1]) if (pid := posting_id(u))}


def sent_through_another_listing(store, job: dict, url: str) -> bool:
    """Whether the posting the bot is on was already applied to through another row (an aggregator's redirect lands on
    a posting sent from the company's own board)."""
    pid = posting_id(url)
    if not pid:
        return False
    from . import queue
    queue.ensure_schema(store)
    since = int(time.time() - APPLIED_MEMORY_DAYS * 86400)
    rows = store.db.execute(
        "SELECT j.id, j.url, q.url FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
        "WHERE (j.status = 'applied' AND COALESCE(j.applied_at, ?) >= ?) "
        "OR (q.state IN ('submitted', 'unconfirmed') AND q.updated_at >= ?)", (since, since, since))
    return any(str(r[0]) != str(job.get("id")) and pid in (posting_id(r[1]), posting_id(r[2])) for r in rows)


_SUBMIT_CLAIM = threading.Lock()


def same_job_sent(store, job: dict) -> str:
    """Why this posting must not be sent, or "": another row for the same job has been applied to or has had Submit
    pressed."""
    from .. import rank
    from . import queue
    queue.ensure_schema(store)
    jid = str(job.get("id") or "")
    company, title, location, url = job.get("company"), job.get("title"), job.get("location"), job.get("url")
    if jid:
        row = store.db.execute("SELECT company, title, location, url FROM jobs WHERE id = ?", (jid,)).fetchone()
        if row:                                  # a job rebuilt from its queue row has no location
            company, title, location, url = row[0], row[1], row[2], url or row[3]
    key = rank.req_key(company, title, location)
    pid = posting_id(apply_url({**job, "url": url})) or posting_id(url)
    since = int(time.time() - APPLIED_MEMORY_DAYS * 86400)
    rows = store.db.execute(
        "SELECT j.company, j.title, j.location, j.url, q.url FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
        "WHERE j.id != ? AND ((j.status = 'applied' AND COALESCE(j.applied_at, ?) >= ?) "
        "OR (q.state IN ('submitted', 'unconfirmed') AND q.updated_at >= ?))", (jid, since, since, since)).fetchall()
    for r in rows:
        same = (key[0] and key[1] and rank.req_key(r[0], r[1], r[2]) == key) or \
               (pid and pid in (posting_id(r[3]), posting_id(r[4])))
        if same:
            return (f"The same job was already applied to through another listing ({r[0]}: {r[1]}); "
                    "nothing was sent.")
    return ""


def claim_submit(store, job: dict, url: str, check: bool = True) -> None:
    """Label the posting unconfirmed, the last thing before Submit is pressed. With `check`, a posting whose twin has
    been sent is turned away instead. The look and the label are under one lock, so of two workers that reach Submit
    on twin listings at the same moment, one presses it."""
    from . import queue
    with _SUBMIT_CLAIM:
        if check and not queue.WALK:
            twin = same_job_sent(store, job)
            if twin:
                raise Handoff("ineligible", twin)
        queue.label(store, job, "unconfirmed", "Submit pressed; waiting for the confirmation page", url=url,
                    tries_inc=0, submit_start=True)


def applied_requisitions(store, days: int = APPLIED_MEMORY_DAYS) -> set:
    """The requisitions already applied to in the last `days`: jobs marked
    applied (by the bot, by hand, or from an employer's email) and the bot's
    submitted or unconfirmed postings."""
    from .. import rank
    from . import queue
    queue.ensure_schema(store)
    since = int(time.time() - days * 86400)
    rows = store.db.execute(
        "SELECT j.company, j.title, j.location FROM jobs j LEFT JOIN apply_queue q ON q.job_id = j.id "
        "WHERE (j.status = 'applied' AND COALESCE(j.applied_at, ?) >= ?) "
        "OR (q.state IN ('submitted', 'unconfirmed') AND q.updated_at >= ?)", (since, since, since)).fetchall()
    return {rank.req_key(r["company"], r["title"], r["location"]) for r in rows}


def ensure_recent_scan(store, log=print, hours: float = 24, runner=None) -> str:
    """Before a batch: the postings must be fresh. If the last finished scan is older than `hours`, scan first; if a
    scan is running (the dashboard's Scan now), wait for it. Returns fresh, waited or scanned."""
    import subprocess
    last = store.db.execute("SELECT started, finished FROM runs WHERE kind='poll' ORDER BY id DESC LIMIT 1").fetchone()
    now = time.time()
    if last and last["finished"] and now - last["finished"] < hours * 3600:
        return "fresh"
    if last and not last["finished"] and now - last["started"] < 3 * 3600:
        log("A scan is running; waiting for it to finish before applying.")
        end = now + 2 * 3600
        while time.time() < end:
            time.sleep(15)
            row = store.db.execute("SELECT finished FROM runs WHERE started=? AND kind='poll'",
                                   (last["started"],)).fetchone()
            if row and row["finished"]:
                return "waited"
        log("The running scan did not finish in 2 hours; applying with what there is.")
        return "waited"
    log(f"The last scan finished over {hours:g} hours ago; scanning first.")
    (runner or (lambda: subprocess.run([sys.executable, "-u", "-m", "jobfinder", "poll"], cwd=str(ROOT))))()
    return "scanned"


def dry_batch(store, jobs: list[dict], session, log=print, pause: float = 2.0) -> dict:
    """A test batch: read each form and plan its answers, typing, uploading and
    submitting nothing, and say what a real run would label it. The queue is
    not touched, so a real batch later picks the same postings. A posting the
    site says is gone is closed, as the stale check would close it."""
    tally, report = {}, []
    for job in jobs:
        res = {}
        try:
            res = apply(store, job, session=session, log=log, batch=True, dry_run=True)
            plan = res["plan"]
            need = [p for p in plan if p["res"]["action"] in ("ask", "draft") and p["q"]["required"]]
            row = {"company": job.get("company"), "title": job.get("title"), "url": res["url"],
                   "predicted": res["predicted"], "fields": len(plan),
                   "answered": sum(p["res"]["action"] in ("fill", "choose", "upload") for p in plan),
                   "drafted": sum(bool(p["res"].get("model_text")) for p in plan),
                   "stops": [{"label": p["q"]["label"][:120], "why": (p["res"].get("why") or "")[:120],
                              "trap": _is_trap(p)} for p in need],
                   "no_bots": res.get("no_bots"), "signin": res.get("signin")}
        except Exception as e:  # noqa: BLE001
            row = {"company": job.get("company"), "title": job.get("title"), "url": apply_url(job),
                   "predicted": "failed", "error": f"{type(e).__name__}: {str(e)[:200]}", "fields": 0,
                   "answered": 0, "drafted": 0, "stops": []}
        finally:
            if res.get("page") is not None:
                try:
                    res["page"].close()
                except Exception:  # noqa: BLE001
                    pass
        tally[row["predicted"]] = tally.get(row["predicted"], 0) + 1
        report.append(row)
        log(f"   -> {row['predicted']}: {row['answered']}/{row['fields']} answered"
            + (f", {len(row['stops'])} for you" if row["stops"] else "")
            + (f"  ({row['error']})" if row.get("error") else ""))
        for s in row["stops"]:
            log(f"      - {s['label'][:90]}{'  [trap]' if s['trap'] else ''}  ({s['why'][:70]})")
        time.sleep(pause)
    return {"tally": tally, "report": report}


WORKERS = 4
INTEREST_RX = re.compile(r"thank(s| you) for your interest[^.!\n]*", re.I)
TYPEAHEAD_FIELDS = {"street_address", "zip", "city", "state", "county"}   # typed, then a suggestion is picked
_LOG_LOCK = threading.Lock()


HANG_SECONDS = 360
_TABS: dict[int, str] = {}           # worker thread -> the DevTools target id of the tab its application is on


def _log_host_moves(page, log) -> None:
    """A line in the log each time the application's page goes to another site. Squarepoint: the embed form became the
    employer's careers list within 13 s and nothing said when or how."""
    from urllib.parse import urlparse
    seen = {"host": None}

    def moved(frame) -> None:
        try:
            if frame != page.main_frame:
                return
            u = urlparse(frame.url or "")
            if not u.hostname or u.scheme not in ("http", "https"):
                return
            if seen["host"] and u.hostname != seen["host"]:
                log(f"   the page moved to {u.hostname}{u.path[:80]}")
            seen["host"] = u.hostname
        except Exception:  # noqa: BLE001 - a log line is never worth an error
            pass
    try:
        page.on("framenavigated", moved)
    except Exception:  # noqa: BLE001
        pass


def _note_tab(page) -> None:
    """Remember which tab this thread's application is on, for the watchdog."""
    try:
        cdp = page.context.new_cdp_session(page)
        _TABS[threading.get_ident()] = cdp.send("Target.getTargetInfo")["targetInfo"]["targetId"]
        cdp.detach()
    except Exception:  # noqa: BLE001 - a tab the watchdog cannot name is only one it cannot close
        pass


class Watchdog:
    """Closes the tab of an application that has gone silent; see HANG_SECONDS."""

    def __init__(self, port: int, log=print, hang: float = HANG_SECONDS, every: float = 20.0):
        self.port, self.log, self.hang, self.every = port, log, hang, every
        self.beat: dict[int, tuple[float, str]] = {}
        self.done = threading.Event()
        self.closed = 0
        self.probe = _page_answers
        self._thread = threading.Thread(target=self._run, daemon=True, name="watchdog")

    def start(self) -> "Watchdog":
        self._thread.start()
        return self

    def stop(self) -> None:
        self.done.set()

    def touch(self, label: str | None = None) -> None:
        """A sign of life. Only an application being watched (started with its label) is refreshed: a worker's log line
        after its last posting was registered with no label and then flagged as silent."""
        me = threading.get_ident()
        if label is not None:
            self.beat[me] = (time.time(), label)
        elif me in self.beat:
            self.beat[me] = (time.time(), self.beat[me][1])

    def idle(self) -> None:
        self.beat.pop(threading.get_ident(), None)

    def check(self, now: float | None = None) -> list[str]:
        """One look: act on every worker silent for longer than `hang`. What was done, for the log."""
        from . import browser
        now = now or time.time()
        did = []
        for thread, (t, label) in list(self.beat.items()):
            if now - t < self.hang:
                continue
            self.beat[thread] = (now, label)               # give what follows a full period before acting again
            target = _TABS.get(thread)
            if target and self.probe(self.port, target):
                did.append(f"watchdog: {label}: no log line for {int(now - t)} s, but the page still answers; left "
                           f"to the application's own time budget")
            elif target and _close_target(self.port, target):
                self.closed += 1
                did.append(f"watchdog: {label}: no progress for {int(now - t)} s; its tab was closed and the run goes on")
            elif not browser.running(self.port):
                ended = _end_chrome(self.port)
                did.append(f"watchdog: {label}: no progress for {int(now - t)} s and Chrome no longer answers; "
                           + ("Chrome was ended and is started again" if ended else "Chrome could not be ended"))
            else:
                did.append(f"watchdog: {label}: no progress for {int(now - t)} s; its tab could not be named")
        return did

    def _run(self) -> None:
        while not self.done.wait(self.every):
            try:
                for line in self.check():
                    self.log(line)
            except Exception:  # noqa: BLE001 - the watchdog must never end a run
                pass


def _tagged(log, wid: int, workers: int):
    """Each worker's log lines start "w2| " so two applications in flight can be told apart. One worker logs as before."""
    if workers <= 1:
        return log

    def out(msg="", *a, **k):
        text = str(msg)
        lead = text[:len(text) - len(text.lstrip("\n"))]
        with _LOG_LOCK:
            log(lead + "\n".join(f"w{wid}| {line}" for line in text[len(lead):].split("\n")), *a, **k)
    return out


def tidy_if_open(store, log=print) -> int:
    """After the mailbox is read: close the bot Chrome's tabs whose posting a confirmation email has
    just marked applied. Only when that Chrome is already running (never starts it), and only by the
    record, not by the page (a batch may be reading a confirmation page at that moment)."""
    from .browser import running
    if not running():
        return 0
    try:
        with Session() as s:
            return tidy_tabs(store, s, log, by_page=False)
    except Exception:  # noqa: BLE001 - bookkeeping must not break the mail poll
        return 0


def tidy_tabs(store, session, log=print, by_page: bool = True) -> int:
    """Close the bot Chrome's tabs that need nothing more: a page showing that an application went in, or a tab whose
    posting is now recorded as submitted. Tabs left from earlier runs piled up to 48 after the first real run."""
    from . import queue
    done_states = ("submitted", "no_bots", "gone", "ineligible", "not_received")
    try:
        rows = queue.entries(store)
    except Exception:  # noqa: BLE001
        rows = []
    done_urls = {r["url"] for r in rows if r["state"] in done_states and r.get("url")}
    applied = set()
    try:
        # A posting marked applied (a confirmation email, applications.sync_from_mail) or closed: its tab,
        # found by the address the queue saw it at, has nothing left to do.
        applied = {r[0] for r in store.db.execute(
            "SELECT q.url FROM apply_queue q JOIN jobs j ON j.id = q.job_id "
            "WHERE q.url IS NOT NULL AND (j.applied_at IS NOT NULL OR j.status = 'closed')")}
        done_urls |= applied
    except Exception:  # noqa: BLE001
        pass
    closed = 0
    try:
        pages = list(session.context.pages)
    except Exception:  # noqa: BLE001
        return 0
    for page in pages:
        try:
            if page.is_closed():
                continue
            url = page.url or ""
            if not url.startswith("http"):
                continue
            body = ""
            if by_page:
                try:
                    body = page.inner_text("body", timeout=3000)[:20000]
                except Exception:  # noqa: BLE001
                    pass
            dead = "greenhouse.io/embed/job_board" in url and "error=true" in url     # Greenhouse's "job not found"
            # "Thank you for your interest in X" opens many job pages: it is not a confirmation here.
            confirmed = bool(DONE_TEXT.search(INTEREST_RX.sub(" ", body))) and not _form_count(page)
            if confirmed or url in done_urls or dead:
                for r in rows:
                    if r.get("url") == url and r["state"] not in done_states and confirmed:
                        queue.label(store, {"id": r["job_id"], "company": r["company"], "title": r["title"]},
                                    "submitted", "submitted in the tab", url=url, tries_inc=0)
                _close(page)
                closed += 1
        except Exception:  # noqa: BLE001
            continue
    if closed:
        log(f"Closed {closed} tab(s) with nothing left to do (application in, or posting closed).")
    return closed


def prefetch_routes(store, jobs: list[dict], stop: threading.Event | None = None) -> int:
    """Ask the decision model, ahead of time, about the questions the coming postings are known to
    hold (app_questions, from the harvest) that the rules do not recognise. route() keeps each
    answer, so when the form is filled the topic is already known."""
    from .. import decide
    if not decide.available():
        return 0
    n = 0
    for job in jobs:
        try:
            labels = [r[0] for r in store.db.execute("SELECT DISTINCT label FROM app_questions WHERE job_id = ?",
                                                     (job.get("id"),))]
        except Exception:  # noqa: BLE001
            return n
        for label in labels:
            if stop is not None and stop.is_set():
                return n
            label = re.sub(r"\s*[*✱]+\s*$", "", label or "").strip()
            if label and answers.rule_category(label) is None:
                decide.route(label)
                n += 1
    return n


def focus_floor() -> float:
    from .. import focus
    return focus.bot_min_score()


def settings_line(min_score, per_company, prefer_days) -> str:
    """The settings a run goes by, with any that differ from sources.yaml marked: the Bot tab remembered a lowest score
    of 0 and 10 per employer for two weeks and no log said so."""
    from .. import focus
    floor, days = focus.bot_min_score(), focus.bot_prefer_days()
    parts = []
    if min_score is None or float(min_score) == floor:
        parts.append(f"lowest score {floor:.2f}")
    else:
        parts.append(f"lowest score {float(min_score):.2f} (default {floor:.2f}"
                     + ("; postings under the default only once none above it are left)" if float(min_score) < floor
                        else ")"))
    pc = per_company if per_company not in (None, 0) else "no limit"
    parts.append(f"per employer {pc}" + ("" if per_company == 2 else " (default 2)"))
    parts.append(f"new-posting boost to {days if prefer_days is None else prefer_days} days"
                 + ("" if prefer_days in (None, days) else f" (default {days})"))
    if oldest := focus.bot_max_age_days():
        parts.append(f"nothing posted over {oldest} days ago")
    return "settings: " + ", ".join(parts)


def run_batch(store, limit: int = 10, platforms=AUTOMATED, min_score: float | None = None,
              retry: bool = False, wait_minutes: float = 30, log=print, session=None, pause: float = 4.0,
              resume: Path | None = None, dry_run: bool = False, per_company: int = 2,
              budget: float | None = BUDGET, net_wait: float = 900.0, workers: int = 1,
              session_factory=None, store_factory=None, walk: bool = False, prefer_days: int | None = None,
              until_submitted: int | None = None, max_attempts: int | None = None) -> dict:
    from . import queue
    if walk:
        queue.WALK = True
        try:
            log("WALK: every page of each posting is filled; Submit is never pressed and the queue is left as it is.")
            return run_batch(store, limit, platforms, min_score, True, wait_minutes, log, session, pause, resume,
                             False, per_company, budget, net_wait, workers, session_factory, store_factory, walk=False)
        finally:
            queue.WALK = False
    try:
        store.reclassify_us()      # a row stays as first stored: 24 open rows in Canada, Spain and Qatar still read U.S.
    except Exception as e:  # noqa: BLE001 - a stale flag is not worth stopping a batch (select_jobs checks again)
        log(f"U.S. flags not refreshed: {e}")
    if not walk and not queue.WALK and not dry_run:
        try:
            settle_unconfirmed(store, log=log)   # an unconfirmed posting whose acknowledgement email has arrived
        except Exception as e:  # noqa: BLE001 - not worth stopping a batch
            log(f"Unconfirmed postings not checked against the mail: {e}")
    clear_stop()                   # a Stop pressed for an earlier run does not end this one
    if not dry_run and capture.enabled():
        try:                       # last-page snapshots older than a week move into the xz store
            from .. import snapstore
            moved = snapstore.migrate_legacy(store.path)
            if moved:
                log(f"{moved} older page snapshot(s) moved into the compressed store (logs/replays)")
        except Exception as e:  # noqa: BLE001 - never worth stopping a batch
            log(f"page snapshots not moved: {type(e).__name__}: {e}")
    batch_started = time.monotonic()
    batch_cache = {}
    times = {}
    def timed(name, operation, *args, **kwargs):
        started = time.monotonic()
        try:
            return operation(*args, **kwargs)
        finally:
            times[name] = times.get(name, 0) + time.monotonic() - started

    jobs = timed("selection", select_jobs, store, limit, platforms, min_score, retry, per_company=per_company or 10 ** 6, walk=queue.WALK,
                       prefer_days=prefer_days, defer_descriptions=True, batch_cache=batch_cache)
    # A single strike need not close a posting in the database. Remember it for this
    # batch so refills don't keep probing it or count it against the attempt limit.
    precheck_drops = set()

    def check_candidates(st, candidates, write):
        from .. import focus, stale
        # Use a canonical ATS destination when the stored tracking URL has no probe.
        probes = []
        for j in candidates:
            dest = policy.probe_url(apply_url(j))
            if not stale.checkable(j.get("url")) and stale.checkable(dest):
                probes.append({**j, "url": dest})
            else:
                probes.append(j)
        live, dropped = timed("availability", availability.precheck_batch, st, probes, log=write)
        ids = {j["id"] for j in live}
        survivors = [j for j in candidates if j["id"] in ids]
        enriched = timed("descriptions", policy.enrich_candidates, st, live, write)
        if enriched:
            refreshed = {j["id"]: j for j in live if j["id"] in enriched}
            for j in survivors:
                if j["id"] in refreshed:
                    source = refreshed[j["id"]]
                    j.update(description=source["description"], posted_at=source.get("posted_at"))
        kept = []
        max_age = focus.bot_max_age_days()
        for j in survivors:
            if j["id"] in enriched:
                reason = ineligible(j["description"], j.get("title") or "")
                if reason == "not a technical role" and policy.review_role(j.get("title"), j["description"]):
                    j["_technical_review"] = j["description"]
                    reason = None
                if reason or focus.too_old(j, max_age):
                    write(f"   skipped before opening: {j.get('company')} - {reason or 'outside posting age limit'}")
                    dropped += 1
                    continue
            kept.append(j)
        if dropped:
            precheck_drops.update({j["id"] for j in candidates} - {j["id"] for j in kept})
        return kept, dropped

    try:
        from .. import availability
        for _round in range(3):
            jobs, dropped = check_candidates(store, jobs, log)
            if not dropped or (until_submitted and jobs) or _round == 2:
                # An until-N batch chooses more when it needs them: choosing the whole list again for each closed
                # posting held the start back by about 70 s a round.
                break
            log(f"{dropped} posting(s) excluded before opening; choosing again")
            more = timed("selection", select_jobs, store, limit, platforms, min_score, retry,
                               per_company=per_company or 10 ** 6, walk=queue.WALK, prefer_days=prefer_days, defer_descriptions=True,
                               batch_cache=batch_cache, exclude=precheck_drops)
            jobs = [j for j in more if j["id"] not in precheck_drops][:limit]
    except Exception as e:  # noqa: BLE001 - an unanswered question must not stop a batch
        log(f"Postings not checked against their sites: {type(e).__name__}")
    log(f"{len(jobs)} postings to {'test' if dry_run else 'walk' if queue.WALK else 'apply to'}"
        + (f", {min(workers, len(jobs))} at a time" if workers > 1 and len(jobs) > 1 and not dry_run else ""))
    log(settings_line(min_score, per_company, prefer_days))
    if getattr(select_jobs, "below_floor", 0):
        log(f"{select_jobs.below_floor} of them score under the floor of {focus_floor():.2f}: nothing above it was left")
    try:
        for name, n in owner_session.waiting(store).items():
            log(f"{owner_session.SITES[name]['name']}: {n} open postings wait for your one sign-in "
                f"(python -m jobfinder accounts connect {name})")
    except Exception:  # noqa: BLE001 - a count is not worth stopping a batch
        pass
    if not dry_run and jobs and not Path(resume or RESUME_PDF).exists():
        log(f"No resume at {resume or RESUME_PDF}: nothing can be applied to without it.")
        return {"no_resume": 1}
    owns = session is None
    session = session or Session().__enter__()
    if dry_run:
        try:
            return dry_batch(store, jobs, session, log)
        finally:
            if owns:
                session.__exit__(None, None, None)
    workers = max(1, min(int(workers or 1), len(jobs) or 1))
    lock = threading.Lock()
    dog: Watchdog | None = None      # started with the workers
    tally: dict = {}
    took: list[tuple[str, float]] = []
    no_signin: set[str] = set()      # sites whose sign-in failed this batch: skip their other postings
    blocked: set[str] = set()        # sites that refused the bot: left alone for the rest of the run
    captcha_sites: set[str] = set()  # boards whose protection stopped a posting: their other postings wait
    same_failure: dict[tuple[str, str], int] = {}
    repeating: dict[str, str] = {}
    busy: set[str] = set()           # sites a worker is on right now
    pending = list(jobs)
    tried: set[str] = {str(j.get("id")) for j in jobs}
    # the hiring systems' ids of the postings this run handed out: one posting listed twice is opened once
    tried_ids: set[str] = {pid for j in jobs if (pid := posting_id(apply_url(j)) or posting_id(j.get("url")))}
    attempts_cap = max_attempts if until_submitted else None
    stop = threading.Event()
    choosing = threading.Lock()      # one worker chooses more postings at a time, the batch's lock left free
    idle_chose = [float("-inf")]     # when postings were last chosen for a worker that had nothing free to take
    waiting_all: list[dict] = []
    from urllib.parse import urlparse

    def count(key: str) -> None:
        with lock:
            tally[key] = tally.get(key, 0) + 1

    def clean_attempt(wsession):
        if wait_minutes > 0:
            return
        for child in getattr(_ROUTE, "children", []):
            _close(child)
        main = getattr(_ROUTE, "attempt_page", None)
        _close(main)
        target = _TABS.get(threading.get_ident())
        if main is not None and target:
            try:
                if not main.is_closed():
                    _close_target(getattr(wsession, "port", 9333), target)
            except Exception:
                pass
        _ROUTE.children = []
        _ROUTE.attempt_page = None

    def attempt(job: dict, wstore, wsession, wlog, retry_budget: bool = False) -> dict:
        try:
            # A retry in a fresh tab repeats answers already planned, so it gets the shorter budget.
            b = min(budget, RETRY_BUDGET) if (retry_budget and budget) else budget
            _ROUTE.track_windows = wait_minutes <= 0
            try:
                return apply(wstore, job, session=wsession, log=wlog, batch=True, resume=resume, budget=b)
            finally:
                _ROUTE.track_windows = False
        except Exception as e:  # noqa: BLE001 - one bad page must not end the batch
            if _connection_lost(wsession, e):        # the worker's driver ended, not the posting: no label
                wlog(f"   connection lost: {str(e)[:160]}; the posting goes back to the pool")
                return {"outcome": "connection_lost", "reason": str(e)[:200]}
            queue.label(wstore, job, "failed", f"{type(e).__name__}: {str(e)[:200]}", url=apply_url(job))
            return {"outcome": "failed", "reason": str(e)[:200]}

    def refill(wstore, wlog, free_only: bool = False) -> bool:
        """More postings for an until-N-submitted batch (called by one worker at a time, `choosing` held). True when
        some were added. free_only: the list holds only sites other workers are on, so postings on other sites are
        added, never one under the bot's score floor."""
        done = tally.get("submitted", 0)
        if not until_submitted or stop.is_set() or done >= until_submitted \
                or (attempts_cap is not None and len(tried) >= attempts_cap):
            return False
        need = workers * 2 if free_only else max(workers * 2, (until_submitted - done) * 2)
        lowest = max(focus_floor(), min_score or 0.0) if free_only else min_score
        if attempts_cap is not None:
            need = min(need, attempts_cap - len(tried))
        added = 0
        try:
            size = max(60, need)
            for _round in range(8):
                # Exclude attempted IDs before ranking. Widen only for busy or blocked sites.
                more = timed("selection", select_jobs, wstore, size, platforms, lowest, retry,
                                   per_company=per_company or 10 ** 6, walk=queue.WALK, prefer_days=prefer_days, defer_descriptions=True,
                                   batch_cache=batch_cache, exclude=precheck_drops | tried)
                if free_only:                  # select_jobs goes on below the floor when asked to; this never does
                    more_free = [j for j in more if (j.get("score") is None or j["score"] >= lowest)]
                else:
                    more_free = more
                if getattr(select_jobs, "below_floor", 0) and not getattr(refill, "said_below", False):
                    refill.said_below = True
                    wlog(f"the postings above the floor of {focus_floor():.2f} are used up; going on below it, as "
                         "the run's lowest score allows")
                fresh = []
                for j in more_free:
                    if free_only:
                        with lock:
                            if lanes(j) & busy:
                                continue
                    if j["id"] in precheck_drops or str(j.get("id")) in tried \
                            or (posting_id(apply_url(j)) or posting_id(j.get("url"))) in tried_ids:
                        continue
                    u = apply_url(j)
                    h, st = (urlparse(u).hostname or "").lower(), site_key(u)
                    if st in no_signin or h in blocked or st in captcha_sites or st in repeating:
                        continue
                    fresh.append(j)
                    if len(fresh) >= need:
                        break
                dropped = 0
                if fresh:
                    fresh, dropped = check_candidates(wstore, fresh, wlog)
                with lock:
                    for j in fresh:
                        tried.add(str(j.get("id")))
                        if pid := posting_id(apply_url(j)) or posting_id(j.get("url")):
                            tried_ids.add(pid)
                        pending.append(j)
                        added += 1
                if added or not more or (not dropped and len(more) < size):
                    break                      # some added, or the pool holds nothing else
                if not fresh:
                    size *= 2                  # the first rows were all tried or on sites left alone: look further
        except Exception as e:  # noqa: BLE001 - a refill that fails ends the batch as before, never crashes it
            wlog(f"Could not choose more postings: {type(e).__name__}: {str(e)[:100]}")
            return False
        if added or not free_only:
            wlog(f"{done} of {until_submitted} submitted so far; {added} more posting(s) chosen "
                 + ("on sites no worker is on " if free_only else "")
                 + f"({len(tried)} handed out" + (f", at most {attempts_cap}" if attempts_cap is not None else "") + ")")
        return added > 0

    def next_job(wlog, wstore=None):
        """The next posting whose site no other worker is on; skips (with a log line) the ones
        this run must leave alone. None when nothing is left."""
        while True:
            want = None                  # "any": the list is empty; "free": nothing on it can be started now
            with lock:
                if until_submitted and tally.get("submitted", 0) >= until_submitted and not stop.is_set():
                    wlog(f"{until_submitted} submitted: no new posting is started; {len(pending)} left untouched for a later run.")
                    pending.clear()
                    return None
                if not stop.is_set() and stop_requested():
                    stop.set()
                    tally["stopped_by_owner"] = len(pending)
                    log(f"Stop asked for: no new posting is started; {len(pending)} left untouched for a later run.")
                if stop.is_set() or (not pending and not (until_submitted and wstore is not None)):
                    return None
                pick = None
                for job in list(pending):
                    url = apply_url(job)
                    host, site = (urlparse(url).hostname or "").lower(), site_key(url)
                    why = (f"skipped, sign-in on {site} failed earlier in this batch" if site in no_signin else
                           f"skipped, {host} refused the bot earlier in this batch" if host in blocked else
                           f"left for a later run, {site} stopped a posting at its protection earlier in this batch"
                           if site in captcha_sites else
                           f"left for a later run, {site} failed the same way twice in this batch ({repeating[site][:60]})"
                           if site in repeating else None)
                    if why:
                        pending.remove(job)
                        wlog(f"{job.get('company')}: {why}")
                        tally["skipped_captcha_site" if site in captcha_sites else "skipped_site"] = \
                            tally.get("skipped_captcha_site" if site in captcha_sites else "skipped_site", 0) + 1
                        continue
                    if lanes(job) & busy:
                        continue
                    pick = job
                    break
                if pick is not None:
                    pending.remove(pick)
                    busy.update(lanes(pick))
                    return pick
                if not pending and not (until_submitted and wstore is not None):
                    return None
                if until_submitted and wstore is not None:
                    if not pending:
                        want = "any"
                    elif time.monotonic() - idle_chose[0] >= IDLE_CHOOSE_EVERY:
                        want = "free"
            if want and choosing.acquire(blocking=False):
                try:
                    added = refill(wstore, wlog, free_only=want == "free")
                finally:
                    if want == "free":
                        idle_chose[0] = time.monotonic()
                    choosing.release()
                with lock:
                    if want == "any" and not added and not pending:
                        return None                # nothing eligible is left
                continue
            time.sleep(0.5)      # every remaining posting's site is busy, or another worker is choosing: wait a moment

    def worker(wid: int, wsession, wstore) -> None:
        """One worker, with a recorder of its own when postings are recorded: the recording listens on the recorder's
        connection, so the worker does not wait on response bodies. At the end its recordings are given up to 2
        minutes to finish."""
        rec = None
        try:
            if capture.enabled(answers.load_profile()):
                rec = recorder.start_for(getattr(wsession, "port", None), _tagged(log, wid, workers))
        except Exception:  # noqa: BLE001 - recording inline is the fallback
            rec = None
        capture.use_recorder(rec)
        try:
            _work(wid, wsession, wstore)
        finally:
            capture.use_recorder(None)
            if rec is not None:
                rec.stop(120)

    def _work(wid: int, wsession, wstore) -> None:
        tagged = _tagged(log, wid, workers)

        def wlog(msg="", *a, **k):
            if dog is not None:
                dog.touch()                # every line a worker writes is a sign of life
            tagged(msg, *a, **k)
        waiting: list[dict] = []
        cap = max(1, MAX_WAITING_TABS // workers)
        while True:
            job = next_job(wlog, wstore)
            if job is None:
                break
            url = apply_url(job)
            host, site = (urlparse(url).hostname or "").lower(), site_key(url)
            try:
                wsession = healthy(wsession, wlog)
                wlog(f"\n{job.get('company')}: {job.get('title')}  ({platform_of(url)})")
                if dog is not None:
                    dog.touch(f"{job.get('company')}: {job.get('title')}")
                t0 = time.time()
                res = attempt(job, wstore, wsession, wlog)
                if res["outcome"] == "browser_stuck":
                    # Chrome itself stopped loading pages. The tabs of this site that no worker is on are closed and
                    # the posting is tried once more; if Chrome is still stuck the posting is neither labelled nor
                    # counted against its site, so the site's other postings are not left for a later run because of
                    # it.
                    port = getattr(wsession, "port", 9333)
                    closed_n = _close_idle_tabs(port, host or "", set(_TABS.values()))
                    wlog(f"   closed {closed_n} idle tab(s) on {host}; trying this posting once more")
                    wsession = reconnect(wsession, wlog, alone=workers == 1)
                    time.sleep(3)
                    res = attempt(job, wstore, wsession, wlog)
                    if res["outcome"] == "browser_stuck":
                        queue.clear(wstore, job)
                again = False
                if res["outcome"] == "failed" and not online():
                    # No network is not this posting's failure, whatever the page said: it is not labelled, and once
                    # the network is back it is tried again.
                    queue.clear(wstore, job)
                    if not wait_online(net_wait, wlog):
                        wlog("The network did not come back; ending this run. Nothing was marked failed for it.")
                        count("offline")
                        stop.set()
                        break
                    again = True
                elif res["outcome"] == "failed" and not str(res.get("reason") or "").startswith(RETRY_REASONS):
                    if res.get("reason") and not str(res["reason"]).startswith(DEAD_END_REASONS):
                        wlog("   not tried again in a fresh tab: a second try fails the same way (a later run may "
                             "try it)")
                elif res["outcome"] == "failed" and queue.tries_of(wstore, job) >= RETRY_FAILED:
                    wlog(f"   moved on: {RETRY_FAILED} tries in all (the first and {MAX_RETRIES} retries); "
                         "it is not tried again")
                elif res["outcome"] == "failed":
                    again = True
                if again:
                    wsession = healthy(wsession, wlog)
                    if res.get("page") is not None:
                        _snapshot(res["page"], job, "failed-first-try", wlog)
                    tab = _TABS.get(threading.get_ident())
                    if tab:
                        _close_target(getattr(wsession, "port", 9333), tab)
                    wlog(f"   trying it once more in a fresh tab (at most {RETRY_BUDGET // 60} minutes)")
                    time.sleep(min(pause, 3))
                    clean_attempt(wsession)
                    res = attempt(job, wstore, wsession, wlog, retry_budget=True)
                if dog is not None:
                    dog.idle()
                # Keep the target through diagnostics for cleanup.
                owner_signin = False
                if res["outcome"] == "signin" and host:
                    wlog("   Sign-in diagnosis: " + policy.sign_in_reason(res.get("reason")))
                    with lock:
                        no_signin.add(site)
                    from . import signin as _si
                    try:
                        owner_signin = res.get("page") is not None and bool(_si.OWNER_SIGNIN.search(
                            _si.host_of(res["page"].url)))
                    except Exception:  # noqa: BLE001
                        owner_signin = False
                    if res.get("page") is not None and not owner_signin:
                        _snapshot(res["page"], job, "signin", wlog)
                        _close(res["page"])              # nothing to wait for: move on
                if res["outcome"] == "not_received" and str(res.get("reason")).startswith("Ashby employer limit"):
                    with lock:
                        repeating[site] = res["reason"]
                if res["outcome"] == "blocked" and host:
                    with lock:
                        blocked.add(host)
                if res["outcome"] == "captcha":
                    with lock:
                        captcha_sites.add(site)
                stopped_on = ""
                if res["outcome"] in ("needs_answers", "trap") and site:
                    # The same question stopping the same site counts as failing the same way: the site's other
                    # postings are left for a later run.
                    labels = sorted(re.sub(r"\s+", " ", str((s_.get("q") or {}).get("label") or ""))[:60]
                                    for s_ in (res.get("stops") or []))
                    if labels:
                        stopped_on = "stopped on: " + " | ".join(labels)[:120]
                if (res["outcome"] == "failed" or stopped_on) and site:
                    why_failed = stopped_on or str(res.get("reason") or "failed")
                    sig = re.sub(r"\d+", "#", why_failed)[:60]
                    with lock:
                        same_failure[(site, sig)] = same_failure.get((site, sig), 0) + 1
                        if same_failure[(site, sig)] >= 2:
                            repeating[site] = why_failed
                count("failed" if res["outcome"] == "blocked" else res["outcome"])
                with lock:
                    took.append((res["outcome"], time.time() - t0))
                for line in (steptime.tail_line("after the last page"), steptime.summary()):
                    if line:
                        wlog(line)
                wlog(f"   {res['outcome']} after {time.time() - t0:.0f}s")
                from . import metrics as _metrics
                _metrics.record(job, res, time.time() - t0, platform_of(url), batch=os.environ.get("JF_BATCH_LOG", ""))
                if res.get("page") is not None and res["outcome"] not in ("submitted", "walked", "gone", "already_applied"):
                    _snapshot(res["page"], job, res["outcome"], wlog)
                if res.get("page") is not None and res["outcome"] in STUCK_OUTCOMES and "_stuck_done" not in res:
                    # Every field the form still marks or leaves empty, with the plan's entry for it; read before the
                    # snapshot was finished when one was recorded (_before_finish).
                    from . import diagnose as _dg
                    _dg.stuck(res["page"], res.get("plan"), job, res["outcome"], wlog)
                # Close this attempt's tab after diagnostics. Queue and mail reconciliation
                # survive closing the tab, including the duplicate guard for unconfirmed sends.
                if wait_minutes <= 0:
                    _close(res.get("page"))
                elif res.get("page") is not None and (owner_signin or res["outcome"] in ("captcha", "human_check", "trap",
                                                                                       "needs_answers")):
                    try:
                        res["url_at_end"] = res["page"].url
                    except Exception:  # noqa: BLE001
                        pass
                    waiting.append({**res, "session": wsession})
                    while len(waiting) > cap:
                        old = waiting.pop(0)
                        _close(old["page"])
                        wlog(f"   closed the oldest waiting tab ({old['job'].get('company')}); its posting stays labelled")
                elif res.get("page") is not None and (res["outcome"] not in ("unconfirmed",)
                                                      or platform_of(apply_url(job)) == "yc"):
                    # submitted, closed, already applied, failed: nothing to keep. A Work at a Startup tab is never
                    # kept: left open after Send (labelled unconfirmed), it stopped every other tab of the bot's
                    # Chrome from loading any page, example.com included, until it was closed.
                    _close(res["page"])
                if res["outcome"] == "connection_lost":
                    # This worker's driver ended; the posting went back to the pool unlabelled and is counted above.
                    # The worker connects again before its next posting; if it cannot, it stops here and the other
                    # workers go on with the rest.
                    wsession = healthy(wsession, wlog)
            finally:
                clean_attempt(wsession)
                _TABS.pop(threading.get_ident(), None)
                with lock:
                    busy.difference_update(lanes(job))
            time.sleep(pause)
        with lock:
            waiting_all.extend(waiting)

    try:
        from .. import llm
        kept = llm.keep_loaded(log=log)            # loads what is not loaded (the third run found none loaded)
        try:                                        # the reviewed answers mirrored with their use counts (storage v2)
            from .. import bankdb
            bankdb.sync_rules(store, answers.load_profile())
        except Exception:  # noqa: BLE001
            pass
        if kept:
            log("Models held in memory for the run: " + ", ".join(kept))
        if not model_running():
            log("The local model did not respond to the startup check. Availability will be checked again.")
        tidy_tabs(store, session, log)
        dog = Watchdog(getattr(session, "port", 9333), log).start()
        threading.Thread(target=prefetch_routes, args=(store_factory() if store_factory else _same_store(store),
                                                       jobs, stop), daemon=True).start() \
            if jobs and not os.environ.get("PYTEST_CURRENT_TEST") else None
        if workers == 1:
            worker(1, session, store)
        else:
            # may_restart off: worker 1 is already at work in this Chrome
            make_session = session_factory or (lambda: Session(may_restart=False).__enter__())
            make_store = store_factory or (lambda: _same_store(store))

            def run_one(wid):
                wsession = session if wid == 1 else None
                wstore = make_store()
                try:
                    if wsession is None:
                        wsession = make_session()
                    worker(wid, wsession, wstore)
                except Exception as e:  # noqa: BLE001 - a worker that cannot start leaves its postings to the other
                    log(f"w{wid}| worker stopped: {type(e).__name__}: {str(e)[:160]}")
                finally:
                    if wid != 1 and wsession is not None:
                        try:
                            wsession.__exit__(None, None, None)      # disconnects; tabs stay open in Chrome
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        wstore.db.close()
                    except Exception:  # noqa: BLE001
                        pass
            # Worker 1 drives the caller's session, so it must run on this thread (Playwright's sync
            # objects belong to the thread that made them); the others get their own connections.
            threads = [threading.Thread(target=run_one, args=(w,), daemon=True) for w in range(2, workers + 1)]
            for t in threads:
                t.start()
                time.sleep(1.0)
            run_one(1)
            for t in threads:
                t.join()
        stop.set()
        dog.stop()
        if dog.closed:
            log(f"The watchdog closed {dog.closed} tab(s) whose page had stopped answering.")
        log(f"Preflight excluded {len(precheck_drops)} unique IDs. " +
            ", ".join(f"{k} {v:.1f}s" for k, v in times.items()))
        if took and not queue.WALK:
            log(policy.batch_summary([o for o, _ in took], time.monotonic()-batch_started, len(tried)))
            from .metrics import discovery_summary
            try:
                log(discovery_summary(store))
            except Exception as exc:
                log(f"Discovery counts unavailable ({type(exc).__name__})")
        done = [t for o, t in took if o == "submitted"]
        if took:
            log(f"\n{len(took)} postings in {sum(t for _, t in took) / 60:.1f} min of application time"
                + (f"; {len(done)} submitted, {sum(done) / len(done):.0f}s each on average" if done else ""))
        if until_submitted:
            sent = tally.get("submitted", 0)
            why = ("stopped by you" if "stopped_by_owner" in tally or stop_requested() else
                   f"limit {attempts_cap}" if attempts_cap is not None and len(tried) >= attempts_cap else
                   "no more eligible postings")
            log(f"until {until_submitted} submitted: " + ("reached" if sent >= until_submitted else
                f"stopped at {sent} after {len(tried)} postings handed out ({why})"))
        if stop_requested():
            wait_minutes = 0                      # stopped: no watching of open tabs afterwards
            clear_stop()
        if wait_minutes > 0 and workers > 1:
            # Tabs other workers opened belong to their (closed) connections: find them again by URL.
            session = healthy(session, log)
            resume_open_tabs(store, wait_minutes, log, session=session)
        elif waiting_all and wait_minutes > 0:
            log(f"{len(waiting_all)} postings wait for you in the bot's Chrome; watching them for {wait_minutes:g} min")
            finish_waiting(store, waiting_all, wait_minutes * 60, log)
        return tally
    finally:
        stop.set()
        try:                       # the postings' snapshots are written by a background thread: wait for them
            from .. import snapstore
            if not snapstore.flush(300):
                log("some snapshots were still being written when the batch ended")
            for err in snapstore.errors()[-3:]:
                log(f"snapshot not written: {err}")
        except Exception:  # noqa: BLE001
            pass
        if not dry_run and not walk and not queue.WALK:   # how each resume version and revision did (resume_history)
            from .. import resume_history
            resume_history.snapshot_quietly(store, log)
        if owns:
            session.__exit__(None, None, None)


def _same_store(store):
    """A second connection to the same database, for another thread (sqlite connections stay on
    the thread that opened them)."""
    from ..store import Store
    return Store(getattr(store, "path", "jobs.db"))


def _mid_flow(res: dict) -> bool:
    """Was the posting handed over before its form was filled (a sign-in, or
    a CAPTCHA on Oracle's email step), so the run must carry on, not submit?"""
    from . import oracle
    page = res["page"]
    if res["outcome"] == "signin":
        return True
    return res["outcome"] == "captcha" and oracle.is_oracle(page) and page.locator(oracle.EMAIL_BOX).count() > 0


def _ready(res: dict) -> bool:
    page = res["page"]
    if res["outcome"] == "signin":
        from . import signin
        return not signin.OWNER_SIGNIN.search(signin.host_of(page.url))
    if res["outcome"] == "human_check" and not res.get("verification_attempted"):
        from . import greenhouse
        return greenhouse.entered_by_owner(page)
    if res["outcome"] == "captcha":
        return _token(page) or not captcha_visible(page)
    if res["outcome"] in ("trap", "needs_answers"):
        return all(F.read_back(page, p["field"]) not in (None, "", []) for p in res["stops"])
    return False


def finish_waiting(store, waiting: list[dict], timeout: float, log=print, poll: float = 5.0) -> int:
    from . import queue
    done = 0
    end = time.time() + timeout
    while waiting and time.time() < end:
        for res in list(waiting):
            page, job = res["page"], res["job"]
            try:
                if page.is_closed():
                    waiting.remove(res)
                    continue
                body = page.inner_text("body")[:20000]
                if DONE_TEXT.search(body):
                    queue.label(store, job, "submitted", "submitted in the tab", url=page.url)
                    record(store, job, "submitted", res.get("plan") or [], res.get("stops") or [], page.url)
                    waiting.remove(res)
                    _close(page)                                 # nothing more to do in it
                    done += 1
                    continue
                if not _ready(res):
                    continue
                if res["outcome"] == "needs_answers":
                    n = remember_stops(store, page, res["stops"], job.get("company") or "")
                    log(f"   {job.get('company')}: remembered {n} answer(s)")
                if _mid_flow(res):
                    # A CAPTCHA or sign-in in the middle (Oracle's email step,
                    # YC's sign-in): carry on with the application from here.
                    again = apply(store, job, session=None if res.get("session") is None else res["session"],
                                  log=log, batch=True, existing=page)
                    outcome = again["outcome"]
                    if outcome not in ("submitted", "unconfirmed"):
                        res.update(again)
                        continue
                    waiting.remove(res)
                    done += 1
                    log(f"   {job.get('company')}: {outcome}")
                    continue
                if res["outcome"] == "human_check":
                    res["verification_attempted"] = True
                outcome = submit(page, lambda kind, msg, found=None: (_ for _ in ()).throw(Handoff(kind, msg)), log,
                                 lambda: claim_submit(store, job, page.url))
            except Handoff as h:
                res["outcome"] = h.kind
                queue.label(store, job, h.kind, h.message, url=page.url)
                if attempt_id := job.pop("_submission_attempt", None):
                    from .. import submission_mail
                    submission_mail.finish(store.db, attempt_id, h.kind)
                    store.db.commit()
                continue
            except Exception:  # noqa: BLE001
                continue
            queue.label(store, job, outcome if outcome in ("submitted", "unconfirmed") else "failed", url=page.url)
            record(store, job, outcome, res.get("plan") or [], res.get("stops") or [], page.url)
            log(f"   {job.get('company')}: {outcome}")
            waiting.remove(res)
            if outcome == "submitted":
                _close(page)
            done += 1
        time.sleep(poll)
    return done


def resume_open_tabs(store, wait_minutes: float = 30, log=print, session=None) -> int:
    """After a batch has ended: find the bot Chrome's open tabs that belong to
    waiting postings, and finish them the same way."""
    from . import queue
    owns = session is None
    session = session or Session().__enter__()
    try:
        tidy_tabs(store, session, log)
        by_url = {e["url"]: e for e in queue.entries(store, ("captcha", "human_check", "trap", "needs_answers"))}
        waiting = []
        for page in session.context.pages:
            e = by_url.get(page.url)
            if not e:
                continue
            fields = [f for f in F.discover(page) if f.get("visible") and f["required"]]
            empty = [{"field": f, "q": {"label": f["label"], "options": f.get("options") or [], "kind": f["kind"]},
                      "res": {"category": None}} for f in fields if F.read_back(page, f) in (None, "", [])]
            job = {"id": e["job_id"], "company": e["company"], "title": e["title"], "url": e["url"]}
            waiting.append({"outcome": e["state"], "page": page, "job": job, "stops": empty, "plan": []})
        log(f"{len(waiting)} open tabs wait for you")
        return finish_waiting(store, waiting, wait_minutes * 60, log) if waiting else 0
    finally:
        if owns:
            session.__exit__(None, None, None)


def answer_pending(store, ask=input, log=print) -> int:
    """Answer the questions batch runs could not, here in the terminal; the
    answers are remembered, so `apply batch --retry` then submits."""
    from . import queue
    seen, saved = set(), 0
    for e in queue.entries(store, ("needs_answers",)):
        for q in e["detail"] or []:
            key = (q["label"], tuple(q["options"]), q["company"] if q.get("category") in remembered.COMPANY_SCOPED
                   else "")
            if key in seen or q.get("trap"):
                continue
            seen.add(key)
            log(f"\n{q['company']}: {q['label']}")
            for i, o in enumerate(q["options"], 1):
                log(f"   {i}. {o}")
            raw = ask("   your answer (number, text, or Enter to skip): ").strip()
            if not raw:
                continue
            value = q["options"][int(raw) - 1] if raw.isdigit() and q["options"] and 0 < int(raw) <= len(q["options"]) \
                else raw
            if remembered.remember(store, {"label": q["label"], "options": q["options"], "kind": q["kind"]}, value,
                                   company=q["company"], category=q.get("category")):
                saved += 1
    log(f"\nremembered {saved} answer(s); run `python -m jobfinder apply batch --retry` to submit those postings")
    return saved


if __name__ == "__main__":       # python -m jobfinder.filler.run <url>  (dry run)
    from ..store import Store
    res = apply(Store(str(ROOT / "jobs.db")), {"url": sys.argv[1], "company": ""}, dry_run=True)
    for p in res["plan"]:
        print(f"{p['res']['action']:7} {p['q']['label'][:70]!r:72} -> {str(p['res'].get('value'))[:40]}")
