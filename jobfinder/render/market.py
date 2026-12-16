"""market.md - what the collected postings say about the claims being tuned against."""
from __future__ import annotations

import re
import statistics
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from .. import factbase, score, settings
from ..tag import requirements_text

FAMILY_ORDER = ["security", "ai_ml", "infra", "data_eng", "swe", "systems_eng", "qa_test",
                "hardware", "other_tech", "other_engineering"]
# The videos' all-levels salary ranges, for comparison with what postings state.
VIDEO_PAY = {"security": (118_000, 190_000), "ai_ml": (134_000, 193_000),
             "infra": (118_000, 175_000), "data_eng": (110_000, 175_000)}

_NUM = r"(\d{2,3}(?:,\d{3})(?:\.\d{2})?|\d{2,3}(?:\.\d)?\s?[kK])"
ANNUAL = re.compile(
    r"\$\s?" + _NUM + r"\s*(?:usd\s*)?(?:-|–|—|to)\s*\$?\s?" + _NUM, re.I)
ANNUAL_BARE = re.compile(
    r"\b(\d{2,3},\d{3})(?:\.\d{2})?\s*(?:-|–|to)\s*(\d{2,3},\d{3})(?:\.\d{2})?\s*"
    r"(?:usd|per year|annually|/\s*yr|/\s*year)\b", re.I)
HOURLY = re.compile(
    r"\$\s?(\d{1,3}(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$?\s?(\d{1,3}(?:\.\d{1,2})?)\s*"
    r"(?:/\s*|per\s+)(?:hr|hour)", re.I)

# Mentions inside the requirements half of the JD, minus sentences about the
# hiring process itself ("we may use AI tools to review applications").
AI_MENTION = re.compile(
    r"\b(machine learning|artificial intelligence|ai/ml|ml/ai|ai|llms?|large language models?|"
    r"generative ai|gen ?ai|agentic|prompt engineering)\b", re.I)
AI_CODING_TOOLS = re.compile(
    r"\b(github copilot|copilot|cursor|claude|chatgpt|codex|ai[- ]assisted (development|coding|"
    r"programming|software)|ai coding (tools|assistants?)|ai[- ]powered (development|coding) tools|"
    r"ai developer tools)\b", re.I)
CLOUD = re.compile(
    r"\b(aws|amazon web services|azure|gcp|google cloud|cloud (platforms?|services|computing|"
    r"infrastructure|native))\b", re.I)
SYSTEM_DESIGN = re.compile(
    r"\b(system design|systems design|software architecture|distributed systems|scalab\w+)\b", re.I)
CLEARANCE = re.compile(
    r"\b(security clearance|ts/sci|top secret|secret clearance|clearable|"
    r"obtain (and maintain )?a (security )?clearance)\b", re.I)
_HIRING_PROCESS = re.compile(
    r"\b(hiring process|recruit\w*|applicants?|applications?|candidates'|interview\w*|"
    r"equal opportunity|accommodation)\b", re.I)
# A mention counts only in a sentence that asks for something, so "we are an
# AI company" in the About-us text after the requirements does not.
_ASKS = re.compile(
    r"\b(experience\w*|familiar\w*|knowledge|skill\w*|proficien\w*|understanding|exposure|"
    r"abilit\w+|able to|using|use of|work(ing)? with|hands-on|coursework|required|preferred|"
    r"must|eligib\w*|obtain|maintain)\b", re.I)
_SENT = re.compile(r"(?<=[.!?])\s+|[\r\n]+|\s+[•·*]\s+")

CURRENTLY_ENROLLED = re.compile(
    r"\b(currently|actively)\s+(enrolled|pursuing|attending)|\bmust be (a )?(current|enrolled) "
    r"(student|in)\b", re.I)
OPEN_TO_GRADS = re.compile(
    r"\b(recent(ly)?\s+(college\s+|university\s+)?graduat\w*|graduated within|"
    r"or\s+(a\s+)?recent\s+grad\w*|new\s+graduates?\s+(are\s+)?(welcome|eligible|encouraged))\b",
    re.I)


def _money(text: str) -> int:
    text = text.replace(",", "").replace(" ", "")
    if text[-1:] in "kK":
        return int(float(text[:-1]) * 1000)
    return int(float(text))


def annual_pay(description: str) -> tuple[int, int] | None:
    """The first plausible annual base-pay range the JD states, in dollars."""
    for pat in (ANNUAL, ANNUAL_BARE):
        for m in pat.finditer(description or ""):
            lo, hi = _money(m.group(1)), _money(m.group(2))
            if 30_000 <= lo <= hi <= 600_000 and hi <= lo * 3:
                return lo, hi
    return None


def hourly_pay(description: str) -> tuple[float, float] | None:
    for m in HOURLY.finditer(description or ""):
        lo, hi = float(m.group(1)), float(m.group(2))
        if 12 <= lo <= hi <= 150:
            return lo, hi
    return None


def _requirement_sentences(description: str) -> str:
    text = requirements_text(description or "")[:12000]
    return "\n".join(s for s in _SENT.split(text)
                     if _ASKS.search(s) and not _HIRING_PROCESS.search(s))


def level_of(title: str, description: str) -> str:
    """intern | entry | mid | senior | unstated - read the way the scorer reads it."""
    if score.STUDENT_ROLE.search((title or "").replace("_", " ")):
        return "intern"
    _w, rule = score.title_verdict(title, description)
    if rule in ("early_career", "multi_level", "desc_entry"):
        return "entry"
    if rule == "senior":
        return "senior"
    if rule == "mid":
        return "mid"
    return "unstated"


def collect(rows, fb: factbase.FactBase | None = None, max_term_rows: int = 6000) -> dict:
    """Aggregate everything the report prints. `rows` need title,
    description, tier and us; anything mapping-like works."""
    fb = fb or factbase.get()
    fam = defaultdict(Counter)
    pay = defaultdict(lambda: defaultdict(list))          # family -> level -> [(lo, hi)]
    intern_pay = []
    signals = defaultdict(Counter)                        # family -> signal -> entry postings
    terms = defaultdict(Counter)                          # family -> term -> entry postings
    term_status = {}
    interns = Counter()
    intern_by_tier = defaultdict(Counter)
    term_rows = 0
    for r in rows:
        if r["us"] == 0:
            continue
        title, desc = r["title"] or "", r["description"] or ""
        family = score.role_family(title, desc)
        if family == "non_tech":
            continue
        level = level_of(title, desc)
        fam[family]["total"] += 1
        fam[family][level] += 1
        has_jd = len(desc) > 300
        if has_jd:
            fam[family]["with_jd"] += 1

        if level == "intern":
            if has_jd:
                interns["n"] += 1
                body = desc[:20000]
                grad = (score.grad_window_excludes_target(body)
                        or bool(score.FALL_ENROLMENT.search(body)))
                ret = score.must_return_to_school(body, title)
                if grad:
                    interns["grad_window"] += 1
                elif ret:
                    interns["must_return"] += 1
                elif OPEN_TO_GRADS.search(body):
                    interns["open_to_grads"] += 1
                elif CURRENTLY_ENROLLED.search(body):
                    interns["currently_enrolled"] += 1
                else:
                    interns["silent"] += 1
                tier = score.best_tier(r["tier"])
                intern_by_tier[tier]["n"] += 1
                intern_by_tier[tier]["out"] += int(grad or ret)
            hp = hourly_pay(desc)
            if hp:
                intern_pay.append(hp)
            continue

        ap = annual_pay(desc)
        if ap:
            pay[family][level].append(ap)

        if level == "entry" and has_jd:
            req = _requirement_sentences(desc)
            fam[family]["entry_jd"] += 1
            for name, pat in (("ai", AI_MENTION), ("ai_coding_tools", AI_CODING_TOOLS),
                              ("cloud", CLOUD), ("system_design", SYSTEM_DESIGN),
                              ("clearance", CLEARANCE)):
                if pat.search(req):
                    signals[family][name] += 1
            if term_rows < max_term_rows:
                term_rows += 1
                # Terms sit in bare skill lists ("Python, C++, Linux") that the
                # sentence filter above would drop, so they get the whole section.
                for term, _phrase in fb.find(requirements_text(desc)[:12000]):
                    terms[family][term.canonical] += 1
                    term_status[term.canonical] = term.status
    return {"families": fam, "pay": pay, "intern_pay": intern_pay, "signals": signals,
            "terms": terms, "term_status": term_status, "interns": interns,
            "intern_by_tier": intern_by_tier}


def _pct(a: int, b: int) -> str:
    return f"{a / b:.0%}" if b else "-"


def _k(v: float) -> str:
    return f"${v / 1000:.0f}K"


def _median_range(ranges: list[tuple[int, int]]) -> str:
    if not ranges:
        return "-"
    return (f"{_k(statistics.median(r[0] for r in ranges))} - "
            f"{_k(statistics.median(r[1] for r in ranges))}")


def render(store, out_path: str | Path = "market.md", now: int | None = None) -> str:
    now = now or int(time.time())
    rows = store.all_open()
    d = collect(rows)
    fam, pay, sig, interns = d["families"], d["pay"], d["signals"], d["interns"]
    label = score.FAMILY_LABEL
    today = datetime.fromtimestamp(now).strftime("%Y-%m-%d")
    # The first poll, not the oldest row: mail placeholders carry 2024 dates.
    first = store.db.execute("SELECT MIN(started) FROM runs").fetchone()[0] or now
    since = datetime.fromtimestamp(first).strftime("%Y-%m-%d")

    L = [f"# Market check - {today}", "",
         f"Open technical postings in jobs.db, US or unknown location, collected since {since}. "
         "This is a sample of the employers in sources.yaml plus the job-alert and JobSpy feeds, "
         "not the whole market, and it cannot show growth over years. Re-run with "
         "`python -m jobfinder market`.", "",
         "## Role families and how many are open at the entry level", "",
         "Level is read the way the scorer reads it: the title, or a JD that says outright "
         "the job is for new graduates (\"0-2 years\", \"Bachelor's and 0 years\", a 2027 "
         "graduation window). \"Unstated\" means neither says.", "",
         "| Family | Open | Internships | Entry level | Mid | Senior | Unstated | Entry share of non-senior |",
         "|---|---:|---:|---:|---:|---:|---:|---:|"]
    for f in FAMILY_ORDER:
        c = fam.get(f)
        if not c:
            continue
        non_senior = c["total"] - c["senior"]
        L.append(f"| {label[f]} | {c['total']:,} | {c['intern']:,} | {c['entry']:,} | {c['mid']:,} | "
                 f"{c['senior']:,} | {c['unstated']:,} | {_pct(c['entry'] + c['intern'], non_senior)} |")

    L += ["", "## Pay stated in the postings", "",
          "Median of the low and high ends of the first annual base-pay range each JD states "
          "(pay-transparency laws make many US postings print one). The video ranges are "
          "all-levels figures; they are shown for comparison, not as targets.", "",
          "| Family | Entry level (n) | Entry median range | All levels (n) | All-levels median range | Video claim |",
          "|---|---:|---|---:|---|---|"]
    for f in FAMILY_ORDER:
        p = pay.get(f)
        if not p:
            continue
        entry = p.get("entry", [])
        every = [x for lv in p.values() for x in lv]
        claim = (f"{_k(VIDEO_PAY[f][0])} - {_k(VIDEO_PAY[f][1])}+" if f in VIDEO_PAY else "")
        L.append(f"| {label[f]} | {len(entry)} | {_median_range(entry)} | {len(every)} | "
                 f"{_median_range(every)} | {claim} |")
    ip = d["intern_pay"]
    if ip:
        L += ["", f"Internships that state an hourly rate ({len(ip)}): median "
              f"${statistics.median(x[0] for x in ip):.0f} - ${statistics.median(x[1] for x in ip):.0f} an hour."]

    n = interns["n"]
    L += ["", f"## Internships and a {settings.graduation_text()} graduation", "",
          f"US internship and co-op postings with a full JD: {n:,}. Each is counted once, in "
          "the first row that applies.", "",
          "| What the JD says | Postings | Share |", "|---|---:|---:|",
          f"| A graduation window that excludes {settings.graduation_text()} (knocked out) | {interns['grad_window']:,} | {_pct(interns['grad_window'], n)} |",
          f"| Must still be a student after the internship (knocked out) | {interns['must_return']:,} | {_pct(interns['must_return'], n)} |",
          f"| Says recent graduates may apply | {interns['open_to_grads']:,} | {_pct(interns['open_to_grads'], n)} |",
          f"| \"Currently enrolled\" only - ambiguous after {settings.graduation_text()} (kept) | {interns['currently_enrolled']:,} | {_pct(interns['currently_enrolled'], n)} |",
          f"| States no enrollment requirement (kept) | {interns['silent']:,} | {_pct(interns['silent'], n)} |",
          "", "Knocked out, by company tier: " + ", ".join(
              f"{t} {_pct(v['out'], v['n'])} of {v['n']}"
              for t, v in sorted(d["intern_by_tier"].items()) if v["n"] >= 20) + "."]

    L += ["", "## What entry-level JDs ask for", "",
          "Share of entry-level postings (not internships) with a requirement sentence that "
          "names each thing (\"experience with\", \"familiarity\", \"must\"...). A mention is not "
          "always a hard requirement, and hiring-process sentences (\"we use AI to review "
          "applications\") are left out.", "",
          "| Family | Entry JDs | AI / ML / LLM | AI coding tools | Cloud | System design | Clearance |",
          "|---|---:|---:|---:|---:|---:|---:|"]
    for f in FAMILY_ORDER:
        c = fam.get(f)
        if not c or not c["entry_jd"]:
            continue
        s, m = sig[f], c["entry_jd"]
        L.append(f"| {label[f]} | {m:,} | {_pct(s['ai'], m)} | {_pct(s['ai_coding_tools'], m)} | "
                 f"{_pct(s['cloud'], m)} | {_pct(s['system_design'], m)} | {_pct(s['clearance'], m)} |")

    status_label = {"safe": "on the fact base", "cert": "cert-backed", "confirm": "ask the owner",
                    "forbidden": "ruled out", "tracked": "not in the fact base"}
    L += ["", "## Terms entry-level JDs ask for most, by family", "",
          "Fact-base terms found in the requirements of entry-level JDs. \"On the fact base\" "
          "means a resume may say it (RESUME_TUNING_GUIDE section 2); the rest are a study "
          "list, never a resume edit (section 3).", ""]
    for f in FAMILY_ORDER:
        t = d["terms"].get(f)
        if not t or not fam[f]["entry_jd"]:
            continue
        top = ", ".join(f"{name} {_pct(cnt, fam[f]['entry_jd'])} "
                        f"({status_label.get(d['term_status'].get(name), '?')})"
                        for name, cnt in t.most_common(12))
        L.append(f"- **{label[f]}** ({fam[f]['entry_jd']:,} JDs): {top}")
    L.append("")

    text = "\n".join(L)
    Path(out_path).write_text(text, encoding="utf-8")
    return text
