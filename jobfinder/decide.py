"""The decision model (Laya, LM Studio's DECISION type at POST /v1/systemone)
in the application bot.

Two jobs, both narrow: - route(label): which answer-bank topic a question is about, when the rules and the
similarity sorter did not recognize it ("Criminal history disclosure", "Have you previously been through our
interview process?")."""
from __future__ import annotations

import json
import re
import urllib.request

from . import llm, untrusted

MODEL = "laya"
ROUTE_MIN = 0.9          # a topic counts only when the model is this sure
PICK_MIN = 0.5           # an option counts only with this margin over the rest
TOPICS = {
    "criminal": "criminal record, convictions, pending charges",
    "sponsorship": "needs visa sponsorship or an employer-filed petition, now or later",
    "work_authorization": "legally allowed to work in the country",
    "citizenship": "citizenship, nationality, U.S. person or export-control status",
    "clearance": "security clearance held, or eligibility to obtain one",
    "age_18": "is at least 18 years old",
    "relatives": "relatives or family members working at the company",
    "government_employee": "works or worked for a government, or is a public official",
    "previously_employed": "has worked for this company before",
    "previously_interviewed": "has applied to or interviewed with this company before",
    "background_check": "consents to a background check or drug test",
    "veteran": "military service or veteran status",
    "disability": "disability status",
    "gender": "gender",
    "race": "race or ethnicity",
    "hispanic_latino": "Hispanic or Latino",
    "relocate": "willing to relocate",
    "onsite": "willing to work in the office or on site",
    "remote": "fully remote work is acceptable",
    "travel": "willing to travel for the job",
    "full_time": "can work full-time hours",
    "start_date": "when the applicant can start",
    "hear_about": "how the applicant heard about the job",
    "none": "none of these: skills, experience, motivation, a writing prompt, or anything else",
}
ANCHORS = {
    "criminal": r"crim|convict|felon|misdemeanor|arrest|charge[ds]?\b|offen[cs]e|plea\b|probation|court",
    "sponsorship": r"sponsor|visa|immigra|h-?1b|petition|work permit|\bopt\b|\bcpt\b",
    "work_authorization": r"authori[sz]|eligib\w* to work|right to work|legally .{0,20}work|work permit|permitted to work",
    "citizenship": r"citizen|national|u\.?s\.? person|export|\bitar\b|\bear\b|permanent resident|green card",
    "clearance": r"clearance|\bts/sci\b|public trust|polygraph",
    "age_18": r"\b18\b|eighteen|\bage\b|years old|of age",
    "relatives": r"relative|family|related to|spouse|partner|household",
    "government_employee": r"government|federal|public official|civil serv|military|\bdod\b|department of|agency|congress",
    "previously_employed": r"employ|worked (for|at|with)|work(ed)? here|contractor|intern(ed)? (at|with|for)|former",
    "previously_interviewed": r"appl(y|ied|ication)|interview|candidate|considered",
    "background_check": r"background|drug|screen|verification|credit check",
    "veteran": r"veteran|military|armed forces|service member",
    "disability": r"disab",
    "gender": r"gender|\bsex\b",
    "race": r"\brac(e|ial)\b|ethnic",
    "hispanic_latino": r"hispanic|latin",
    "relocate": r"relocat|\bmov(e|ing)\b",
    "onsite": r"on-?site|in[- ]office|in[- ]person|hybrid|commut|\boffice\b",
    "remote": r"remote|work from home|\bwfh\b",
    "travel": r"travel",
    "full_time": r"full[- ]?time|hours (a|per) week|40 hours",
    "start_date": r"\bstart|availab|begin|\bjoin\b|earliest|notice",
    "hear_about": r"hear|learn(ed)? (of|about)|find (out )?about|found (out )?about|how did you|source|referr",
}
# Wording that makes a work_authorization "Yes" wrong: the question asks whether something is needed.
_NEEDS = re.compile(r"\b(require|need)s?\b", re.I)
_cache: dict = {}


def anchored(topic: str, label: str) -> bool:
    """Do the question's own words name this topic?"""
    rx = ANCHORS.get(topic)
    if not rx or not re.search(rx, label or "", re.I):
        return False
    if topic == "work_authorization" and _NEEDS.search(label) and not re.search(r"without", label, re.I):
        return False            # "Will you require authorization to work?" is the sponsorship question
    return True


def available(url: str = llm.DEFAULT_URL) -> bool:
    import time
    if "up" not in _cache or (not _cache["up"] and time.monotonic() >= _cache.get("retry_at", 0)):
        _cache["retry_at"] = time.monotonic() + 30
        try:
            _cache["up"] = MODEL in (llm.available_models(url, timeout=4.0) or [])
        except Exception:  # noqa: BLE001
            _cache["up"] = False
    return _cache["up"]


def _ask(state: str, criteria: dict, instructions: str, url: str = llm.DEFAULT_URL, timeout: float = 60) -> dict | None:
    body = {"model": MODEL, "state": state,
            "questions": {"q": {"type": "choice", "instructions": instructions, "criteria": criteria}}}
    try:
        req = urllib.request.Request(f"{url.rstrip('/')}/v1/systemone", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        from . import steptime
        with steptime.model(), urllib.request.urlopen(req, timeout=timeout) as r:
            out = json.loads(r.read().decode())["answers"]["q"]
        _FAILS["n"] = 0
        return out
    except Exception:  # noqa: BLE001 - no decision model: the rules' answer stands
        _failed()
        return None


_FAILS = {"n": 0, "reloaded": False}


def _failed() -> None:
    _FAILS["n"] += 1
    if _FAILS["n"] >= 3 and not _FAILS["reloaded"]:
        _FAILS["reloaded"] = True
        ok = llm.reload(MODEL, llm.KEEP_LOADED.get(MODEL, []))
        _cache.pop("up", None)
        print(f"decision model: {_FAILS['n']} requests failed in a row; reloaded {MODEL}: {'ok' if ok else 'failed'}")


def route(label: str, url: str = llm.DEFAULT_URL) -> tuple[str | None, float]:
    """(bank category, confidence), or (None, conf) when not sure enough."""
    key = ("route", label)
    if key in _cache:
        return _cache[key]
    out: tuple[str | None, float] = (None, 0.0)
    text, scan = untrusted.guarded(label or "", "question", "question", limit=600)
    if scan.verdict not in ("injection", "attention_check") and available(url):
        a = _ask(f"A question on a job application form:\n{text}", TOPICS, "What is this question about?", url)
        if a:
            top = a.get("choice")
            p = float((a.get("probabilities") or {}).get(top, 0))
            out = (top if top != "none" and p >= ROUTE_MIN and anchored(top, label) else None, p)
            _cache[key] = out
    return out


def pick(question: str, fact: str, options: list[str], url: str = llm.DEFAULT_URL) -> tuple[str | None, float]:
    """or (None, conf)."""
    if not options or len(options) > 20 or not fact or not available(url):
        return None, 0.0
    qtext, qscan = untrusted.guarded(question or "", "question", "question", limit=500)
    if qscan.verdict in ("injection", "attention_check"):
        return None, 0.0
    criteria = {f"o{i}": o[:200] for i, o in enumerate(options)}
    a = _ask(f"A question on a job application form:\n{qtext}\n\nThe applicant's own answer to this kind of question: {fact}",
             criteria, "Which option says the same thing as the applicant's answer?", url)
    if not a or not a.get("choice") in criteria:
        return None, 0.0
    conf = float(a.get("confidence") or 0)
    return (options[int(a["choice"][1:])] if conf >= PICK_MIN else None), conf
