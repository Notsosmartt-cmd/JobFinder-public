"""One cover letter per posting, assembled from presets."""
from __future__ import annotations

import copy
import functools
import hashlib
import importlib.util
import itertools
import json
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import settings, untrusted

ROOT = Path(__file__).resolve().parent.parent
LETTER_DIR = ROOT / "cover_letters"
MASTER_NAME = settings.get("files.cover_letter", "Cover_Letter.docx")


def master_path(root: Path | None = None) -> Path:
    root = Path(root or ROOT)
    new = root / "cover_letters" / MASTER_NAME
    return new if new.is_file() or not (root / MASTER_NAME).is_file() else root / MASTER_NAME


MASTER = master_path()
PRESETS = settings.data_file("cover_letters/presets.yaml")
OUT = ROOT / "cover_letters" / "out"
LINTER = ROOT / "ai_voice" / "lint_voice.py"

# Never in a letter, whatever the presets or the posting say.
BANNED = re.compile(
    r"\bclaude\b|chat\s?gpt|\bcopilot\b|\bcursor\b|\bcodex\b|"
    r"—|\bperfect\b|\bideal\b|\bpassion(?:ate)?\b|\bunparalleled\b|to whom it may concern", re.I)
# Praise of the employer: a "why this company" phrase carrying it is dropped.
PRAISE = re.compile(
    r"\b(?:leading|world[- ]class|innovative|innovation|forefront|renowned|prestigious|cutting[- ]edge|best|"
    r"top[- ]tier|premier|exciting|amazing|fast[- ]growing|industry[- ]leading|mission|revolution\w*|"
    r"state[- ]of[- ]the[- ]art|award[- ]winning|great|unique)\b", re.I)
_NOT_WORK = re.compile(
    r"\b(?:salary|compensation|benefits?|401|pto|equity|bonus|insurance|degree|bachelor|master'?s|ph\.?d|"
    r"years? of experience|equal opportunity|accommodation|visa|sponsorship|remote|hybrid|per (?:hour|year)|"
    r"internship program|apply|resume|cover letter|interview)\b|[$%]|\d{4}", re.I)
_TITLE_WORD = re.compile(r"\b(?:engineers?|developers?|analysts?|interns?|managers?|scientists?|architects?|"
                         r"associates?|specialists?|consultants?|administrators?)\b", re.I)
# Words that name no particular work; a phrase made only of these says nothing.
_GENERIC = frozenset("""a an and the of for to in on with or our your business area areas system systems software
development technology technologies solution solutions service services platform platforms product products
application applications engineering team teams project projects tool tools work environment environments lifecycle
end-to-end capability capabilities process processes operations initiative initiatives new various multiple key core
enterprise global support strategic critical complex across""".split())
# Fields of work. A phrase with none of these and no proper name is too vague to use.
_DOMAIN = re.compile(
    r"\b(?:accounts?|banking|payments?|ledgers?|trading|markets?|risk|fraud|security|cyber\w*|compliance|custody|"
    r"settlement|clearing|wallets?|exchanges?|crypto\w*|blockchain|cloud|networks?|networking|data ?cent\w+|databases?|"
    r"storage|compute|kernel|compilers?|mobile|web|apis?|identity|authentication|encryption|machine learning|ml|ai|"
    r"models?|inference|search|ads|recommendation\w*|robotics|autonom\w+|satellites?|space|flight|hardware|firmware|"
    r"embedded|sensors?|simulation|graphics|rendering|games?|video|audio|health\w*|clinical|insurance|lending|"
    r"mortgage|credit|cards?|treasury|wealth|brokerage|portfolio|pricing|orders?|latency|reliability|observability|"
    r"monitoring|automation|pipelines?|analytics|workflows?|infrastructure|distributed|real-time|vulnerabilit\w+|"
    r"threats?|incidents?|detection|malware|forensics|reconciliation|onboarding|derivatives|equities|fixed income|"
    r"quantitative|research|defen[cs]e|mission|avionics|radar|logistics|supply chain|energy|grid|semiconductors?|"
    r"chips?|gpu|llms?|agents?|speech|vision|privacy|billing|invoic\w+|tax|payroll|commerce|checkout|"
    r"messaging|email|maps?|geospatial|genomics|imaging)\b", re.I)
_PEOPLE = re.compile(r"\b(?:you|your|yours|we|us|i|my|me|our)\b", re.I)
_DANGLING = re.compile(r"\b(?:and|or|of|for|to|with|in|on|at|the|a|an|by|from|as|that|which)$", re.I)
_CRYPTO = re.compile(r"crypto|blockchain|web3|\bdefi\b|digital assets?|stablecoin|bitcoin|ethereum|on-?chain", re.I)
_CLEARANCE = re.compile(
    r"security clearance|(?:secret|ts/sci|active|dod|government)\s+clearance|public trust|"
    r"must be (?:a )?u\.?s\.? citizen|u\.?s\.? citizenship (?:is )?required|u\.?s\.? citizens? only", re.I)


# ------------------------------------------------------------------ presets

@functools.lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> dict:
    with open(path, encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    for name, par in (data.get("paragraphs") or {}).items():
        par["text"] = " ".join((par.get("text") or "").split())
        par["_rx"] = [re.compile(m, re.I) for m in par.get("match") or []]
    return data


def presets(path: Path | str | None = None) -> dict:
    p = Path(path or PRESETS)
    return _load(str(p), p.stat().st_mtime)


def presets_signature(path: Path | str | None = None) -> str:
    return hashlib.sha1(Path(path or PRESETS).read_bytes()).hexdigest()[:12]


# -------------------------------------------------------- reading the posting

_REQ_ID = re.compile(r"\s*[-|(#]?\s*\b(?:R|REQ|JR|JOB|ID|IRC)[-_ ]?\d{3,}\b\)?|\s*[-#|]\s*(?!20[2-3]\d\s*$)\d{4,}\s*$|"
                     r"\s*\((?!20[2-3]\d\))\d{4,}\)", re.I)
_PLACE = (r"(?:(?i:remote|hybrid|on-?site|united states|usa?|u\.s\.a?\.?|multiple locations|various locations)|"
          r"[A-Z][A-Za-z .']+,\s*[A-Z]{2}\b(?:\s*\d{5})?|[A-Z][A-Za-z.' ]+\s+[A-Z]{2})")
_PLACE_TAIL = re.compile(
    rf"\s*(?:(?:[-|,@]|\bin\b)\s*{_PLACE}(?:\s*\((?i:remote|hybrid|on-?site)\))?|\({_PLACE}\))\s*$")
_NO_POSITION = re.compile(r"(?:position|role|opportunit(?:y|ies))\s*(?:\([^)]*\))?$|"
                          r"\b(?:internship|program|co-?op|apprenticeship|fellowship|rotation|residency)\b", re.I)
_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND "
           "OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()
_STATE_TAIL = re.compile(rf"\s*(?:-\s*(?:{'|'.join(_STATES)})|\((?:{'|'.join(_STATES)})\))\s*$")


_TERM = r"(?:(?:summer|fall|spring|winter|autumn|off-?cycle)\s+)?20[2-3]\d"
_TERM_TAIL = re.compile(rf"\s*(?:[-|,:]\s*|\()({_TERM})\)?\s*$", re.I)
_TERM_HEAD = re.compile(rf"^({_TERM})\s*[-|:,]\s*|\s*\(({_TERM})\)", re.I)


def clean_title(title: str, location: str = "") -> str:
    """The posting's title without requisition numbers and place suffixes.
    A term set off from the title ("2027 - Engineer", "Engineer - Summer
    2027") is moved to the front, where it reads as part of the name."""
    t = " ".join((title or "").replace("_", " ").split())
    t = re.sub(r"\s*[—–]\s*", ", ", t)       # the letter carries no long dashes, a title's included
    t = re.sub(r"\s*\[[^\]]*\]|\s*\{[^}]*\}|[<>]", "", t).strip()    # "[Multiple Positions Available]" is a note, not the title
    term = ""
    one_term =len(re.findall(r"20[2-3]\d", t)) == 1     # "(Summer 2027 - Spring 2028)" is left as the posting has it
    for _ in range(3):
        m = one_term and (_TERM_HEAD.search(t) or _TERM_TAIL.search(t))
        if m and len(t) - len(m.group(0)) > 8:
            term = term or next(g for g in m.groups() if g).strip()
            t = (t[:m.start()] + t[m.end():]).strip(" -|,(")
            continue
        cut = _STATE_TAIL.sub("", _PLACE_TAIL.sub("", _REQ_ID.sub("", t))).strip(" -|,")
        if cut == t or len(cut) < 6:
            break
        t = cut
    for place in filter(None, [location, *(location or "").split(",")[:1]]):
        place = place.strip()
        if len(place) > 3 and t.lower().endswith(place.lower()) and len(t) - len(place) > 8:
            t = t[: -len(place)].rstrip(" -|,(")
    # "Analyst - New York OR Menlo Park": a last part that names the posting's city.
    head, sep, tail = t.rpartition(" - ")
    cities = [c.strip().lower() for c in re.split("[,;|/]", location or "") if len(c.strip()) > 3]
    if sep and len(head) > 8 and any(c in tail.lower() for c in cities):
        t = head.rstrip(" -|,(")
    if term and term.lower() not in t.lower():
        t = f"{term} {t}"
    if t.isupper() and len(t) > 6:
        t = t.title()
    if len(t) > 90:
        t = re.split(r"\s+[-|]\s+|\s*\(", t)[0].strip()
    return t.strip(" -|,")


def role_phrase(title: str, location: str = "") -> str:
    """How the title reads after "applying for the": "X position", or the
    title alone when it already ends in "Internship", "Program" and the like."""
    t = clean_title(title, location)
    return t if _NO_POSITION.search(t) else f"{t} position"


def _tiers(job: dict) -> set[str]:
    return {t.strip() for t in str(job.get("tier") or "").split(",") if t.strip()}


def kind_of(job: dict) -> str:
    """Which plan a posting gets. The title decides security, AI/ML and
    infrastructure; the employer decides crypto and finance."""
    from . import score
    title, desc = job.get("title") or "", job.get("description") or ""
    try:
        family = score.role_family(title, desc)
    except Exception:  # noqa: BLE001 - a title the scorer cannot read is plain software
        family = "swe"
    crypto = "X" in _tiers(job) or bool(_CRYPTO.search(title)) or len(_CRYPTO.findall(desc[:2500])) >= 3
    if family == "security":
        return "security"
    if family == "ai_ml":
        return "ai_ml"
    if crypto:
        return "crypto"
    if family == "infra":
        return "infra"
    if _is_finance(job):
        return "finance"
    return "swe"


def _is_finance(job: dict) -> bool:
    if "E" in _tiers(job):
        return True
    try:
        from . import config
        from .normalize import norm_company
        return norm_company(job.get("company") or "") in config.finance_names()
    except Exception:  # noqa: BLE001
        return False


def posting_text(job: dict) -> tuple[str, untrusted.Result]:
    """The posting with anything aimed at AI removed, and the scan result."""
    scan = untrusted.sanitize(job.get("description") or "", "page")
    return scan.clean_text or "", scan


def _requirements(text: str) -> str:
    from . import tag
    try:
        return tag.requirements_text(text)
    except Exception:  # noqa: BLE001
        return text


def _mirror(job: dict, text: str) -> list[dict]:
    """Posting terms the fact base knows, with whether the resume shows them."""
    raw = job.get("mirror_terms")
    if isinstance(raw, str) and raw.strip():
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if isinstance(raw, list) and raw:
        return raw
    try:
        from . import tag
        return tag.tag_job(job.get("title") or "", text, job.get("variant") or "SWE")[0]
    except Exception:  # noqa: BLE001
        return []


@functools.lru_cache(maxsize=64)
def _shown(text: str, not_shows: tuple = ()) -> frozenset:
    """Fact-base terms a paragraph's own words use (lower case)."""
    try:
        from . import factbase
        found = {t.canonical.lower() for t, _ in factbase.get().find(text) if t.mirrorable}
    except Exception:  # noqa: BLE001
        found = set()
    return frozenset(found - {n.lower() for n in not_shows})


# ------------------------------------------------------------------ choosing

def rank_paragraphs(pre: dict, plan: dict, title: str, req: str) -> list[dict]:
    """The plan's paragraphs with their posting score, best first."""
    out = []
    for i, name in enumerate(plan["paragraphs"]):
        par = pre["paragraphs"][name]
        hits = sorted({rx.pattern for rx in par["_rx"] if rx.search(req)})
        in_title = sum(1 for rx in par["_rx"] if rx.search(title))
        out.append({"name": name, "order": i, "hits": hits,
                    "score": len(hits) + 2 * in_title + max(0, 3 - i)})
    return sorted(out, key=lambda r: (-r["score"], r["order"]))


def _overlap(a: str, b: str, n: int = 5) -> bool:
    """Two paragraphs that repeat a run of n words say the same thing twice."""
    wa, wb = re.findall(r"\w+", a.lower()), re.findall(r"\w+", b.lower())
    grams = {tuple(wa[i:i + n]) for i in range(len(wa) - n + 1)}
    return any(tuple(wb[i:i + n]) in grams for i in range(len(wb) - n + 1))


def choose_paragraphs(pre: dict, plan: dict, title: str, req: str, count: int) -> list[dict]:
    chosen: list[dict] = []
    for r in rank_paragraphs(pre, plan, title, req):
        text = pre["paragraphs"][r["name"]]["text"]
        if any(_overlap(text, pre["paragraphs"][c["name"]]["text"]) for c in chosen):
            continue
        chosen.append(r)
        if len(chosen) == count:
            break
    return sorted(chosen, key=lambda r: r["order"])


def _join(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


def asks_for(mirror: list[dict], shown: set[str], req: str, limit: int = 3) -> list[str]:
    """Up to three posting terms, spelled as the posting spells them, that the
    chosen paragraphs use. Named things (Python, CI/CD) before general words;
    earlier in the posting before later."""
    low = req.lower()
    picks, seen = [], set()
    for m in mirror:
        term, phrase = (m.get("term") or "").strip(), (m.get("jd_phrase") or "").strip()
        if not term or not phrase or term.lower() not in shown or term.lower() in seen:
            continue
        if m.get("action") not in (None, "present") or len(phrase) > 40 or untrusted.check_output(phrase):
            continue
        seen.add(term.lower())
        pos = low.find(phrase.lower())
        named = bool(re.search(r"[A-Z+#/.]", phrase))
        picks.append((not named, pos if pos >= 0 else 10 ** 9, phrase))
    picks.sort()
    return [p[2] for p in picks[:limit]]


# ------------------------------------------------------- the model's one job

def _norm(s: str) -> str:
    return " ".join(re.sub(r"[‘’]", "'", s or "").lower().split())


def valid_focus(phrase: str | None, job: dict, text: str, scan: untrusted.Result | None = None,
                store=None) -> tuple[str | None, str]:
    """(phrase ready for the sentence, why it was refused). The phrase must be
    in the posting word for word and name work, not praise, perks or people."""
    p = " ".join((phrase or "").strip().strip("\"'`*.,;:!?[]").split())
    if p.startswith("(") and p.endswith(")"):
        p = p[1:-1].strip()
    if not p or p.upper() == "NONE":
        return None, "the model found no phrase"
    if "\n" in (phrase or "").strip() or len(p) > 120:
        return None, "too long"
    words = p.split()
    if len(words) > 12 or (len(words) == 1 and not (p[0].isupper() and len(p) >= 4)):
        return None, "not 1 to 12 words"
    if p.count(",") >= 2 or ";" in p or ":" in p:
        return None, "a list, not one thing"
    if _norm(p) not in _norm(text):
        return None, "not in the posting word for word"
    if untrusted.check_output(p, scan) or untrusted.sanitize(p, "page").flagged:
        return None, "carries text aimed at AI"
    if PRAISE.search(p) or BANNED.search(p):
        return None, "praise or a banned word"
    if _NOT_WORK.search(p):
        return None, "a perk or requirement, not the work"
    company = (job.get("company") or "").strip().lower()
    if company and _norm(p).replace(company, "").strip(" 's") in ("", "team", "the", "the team"):
        return None, "only the company's name"
    first = words[0].lower()
    if first in ("our", "the", "a", "an"):
        words[0] = "your" if first == "our" else first
    rest = " ".join(words[1:]) if first == "our" else " ".join(words)
    if _PEOPLE.search(rest):
        return None, "speaks as the employer"
    if _DANGLING.search(words[-1]) or re.search(r"[,;:(]$", p) or p.count("(") != p.count(")"):
        return None, "cut off mid-phrase"
    if _TITLE_WORD.search(p):
        return None, "a job title, not the work"
    if not [w for w in re.findall(r"[a-z][a-z'-]+", p.lower()) if w not in _GENERIC and len(w) > 2]:
        return None, "too general to say anything"
    # It must name something: a field of work, or a proper name (a product, a team, an acronym).
    named = any(w[:1].isupper() for w in p.split()[1:]) or re.search(r"\b[A-Z]{2,}\b", p) or len(p.split()) == 1
    if not (named or _DOMAIN.search(p)):
        return None, "names no field of work or product"
    if store is not None and _elsewhere(store, p, job) > 1:
        return None, "the same words are in other employers' postings"
    if first not in ("our", "the", "a", "an", "your") and re.search(
            r"\b(?:team|group|platform|organization|division|department|desk|program)$", p, re.I):
        words.insert(0, "the")
    return " ".join(words), ""


def _elsewhere(store, phrase: str, job: dict) -> int:
    """How many other employers' open postings carry the same words."""
    try:
        like = "%" + phrase.replace("%", "").replace("_", " ") + "%"
        row = store.db.execute(
            "SELECT COUNT(DISTINCT company_norm) FROM jobs WHERE description LIKE ? AND company != ? "
            "AND gone_at IS NULL", (like, job.get("company") or "")).fetchone()
        return int(row[0] or 0)
    except Exception:  # noqa: BLE001
        return 0


def ask_focus(job: dict, text: str, pre: dict, model: str | None = None, url: str | None = None) -> str | None:
    """Ask the local model for one phrase copied from the posting."""
    from . import drafts, llm
    url = url or llm.DEFAULT_URL
    try:
        model = model or llm.pick_writer(url)
    except Exception:  # noqa: BLE001
        model = None
    if not model or not text.strip():
        return None
    block, _ = untrusted.guarded(f"{job.get('title') or ''}\n\n{text}", "posting", "page", limit=7000)
    return drafts._chat(f"{pre['focus_prompt'].strip()}\n\n{block}", model, url, 120)


# --------------------------------------------------------------- the letter

@dataclass
class Letter:
    company: str
    role: str
    date: str
    team: str
    greeting: str
    body: list[str]
    signoff: str
    meta: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        """From the greeting on, for paste-in boxes."""
        return "\n\n".join([self.greeting, *self.body, self.signoff])

    @property
    def words(self) -> int:
        return len(re.findall(r"[\w'+./-]+", " ".join(self.body)))


def _today() -> str:
    return time.strftime("%B %d, %Y").replace(" 0", " ")


def assemble(job: dict, pre: dict, kind: str, chosen: list[dict], asks: list[str], focus: str | None,
             lean: bool = False) -> Letter:
    plan = pre["plans"][kind]
    company = " ".join((job.get("company") or "").split()) or "your company"
    role = role_phrase(job.get("title") or "", job.get("location") or "")
    team = f"{company} Hiring Team" if job.get("company") else "Hiring Team"
    opening = pre["opening"].format(role=role, company=company, lead=plan["lead"])
    if focus:
        opening += " " + pre["focus_sentence"].format(company=company, focus=focus)
    if len(asks) >= 2:
        opening += " " + pre["asks_sentence"].format(asks=_join(asks), each="both" if len(asks) == 2 else "each")
    opening = opening.replace("..", ".")                 # "at Example Inc.." when the name ends in a full stop
    body = [opening] + [pre["paragraphs"][c["name"]]["text"] for c in chosen]
    names = [c["name"] for c in chosen]
    close = pre["closings"]["design" if "design" in pre["closings"] and pre.get("design_paragraph") in names else "plain"]
    so_far = " ".join(body)
    want = plan.get("certs")
    if not want and _CLEARANCE.search(f"{job.get('title') or ''} {job.get('description') or ''}"):
        want = "citizen"
    if want and not lean:
        extra = pre["citizen"] if (want == "citizen" or "CompTIA" in so_far) else pre["certs"]
        close = f"{extra} {close}"
    body.append(close)
    return Letter(company=company, role=role, date=_today(), team=team, greeting=pre["greeting"].format(team=team),
                  body=body, signoff=pre["signoff"],
                  meta={"kind": kind, "paragraphs": names, "asks": asks if len(asks) >= 2 else [], "focus": focus})


@functools.lru_cache(maxsize=1)
def _linter():
    if not LINTER.exists():
        return None
    try:
        spec = importlib.util.spec_from_file_location("jobfinder_lint_voice", LINTER)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.load_catalog()
        return mod
    except Exception:  # noqa: BLE001 - the linter is a check, not a dependency
        return None


def lint_errors(text: str) -> list[str]:
    mod = _linter()
    if mod is None:
        return []
    try:
        hits, _ = mod.lint(text, min_sev="error")
    except Exception:  # noqa: BLE001
        return []
    return [f"{h['name']}: {h['match']}" for h in hits]


def check(letter: Letter, job: dict, pre: dict, max_words: int | None = None) -> list[str]:
    """Why this letter must not be sent. Empty list = send it. `max_words`
    is a limit the form states; under one, the usual minimum does not apply."""
    problems = []
    text = letter.text
    if re.search(r"[\[\]{}<>]|\bTBD\b|\bXXX\b|\bINSERT\b|Hiring Manager Name|Company Name", text):
        problems.append("a placeholder is left")
    if re.search(r"  |\s[,.;]|\.\.|,,", text):
        problems.append("doubled spaces or punctuation")
    company = " ".join((job.get("company") or "").split())
    if company and company not in letter.body[0]:
        problems.append("the company is not named in the opening")
    if letter.role and letter.role not in letter.body[0]:
        problems.append("the role is not named in the opening")
    lim = pre.get("words") or {}
    lo_w, hi_w = (60, max_words) if max_words else (lim.get("min", 230), lim.get("max", 400))
    if not lo_w <= letter.words <= hi_w:
        problems.append(f"{letter.words} words")
    m = BANNED.search(text)
    if m:
        problems.append(f"banned wording: {m.group(0)!r}")
    if untrusted.check_output(text):
        problems.append("reads like model output")
    # The employer's name and the title are theirs, not the letter's wording.
    own = text
    for theirs in filter(None, [company, letter.role, letter.meta.get("focus")]):
        own = own.replace(theirs, "it")
    problems += [f"plain-writing: {e}" for e in lint_errors(own)[:4]]
    return problems


def compose(job: dict, store=None, use_model: bool = True, path: Path | str | None = None,
            focus: str | None = None, log=None, max_words: int | None = None) -> Letter | None:
    """The letter for one posting, or None when none can be made (a posting
    that bars AI-written material, or presets that fail their own checks).
    Tries the full letter first, then simpler ones. `max_words` is a limit
    the form states ("300 words or fewer")."""
    log = log or (lambda *_: None)
    pre = presets(path)
    text, scan = posting_text(job)
    if scan.verdict == "policy":
        log("   cover letter: the posting restricts AI-written material, so none is made")
        return None
    kind = kind_of(job)
    plan = pre["plans"].get(kind) or pre["plans"]["swe"]
    title = clean_title(job.get("title") or "", job.get("location") or "")
    req = _requirements(text)
    per = pre.get("paragraphs_per_letter") or {}
    lo, hi = per.get("min", 2), per.get("max", 3)

    why = ""
    if focus is None and use_model and scan.verdict == "clean":
        try:
            focus = ask_focus(job, text, pre)
        except Exception:  # noqa: BLE001 - no model means no focus sentence
            focus = None
    if focus:
        # The model may offer up to three phrases, best first: the first that passes is used.
        offered, focus = [c for c in focus.splitlines() if c.strip()][:3], None
        for cand in offered:
            focus, why = valid_focus(re.sub(r"^\s*(?:[-*•]|\d[.)])\s*", "", cand), job,
                                     f"{job.get('title') or ''}\n{text}", scan, store)
            if focus:
                break
    mirror = _mirror(job, text)

    def build(n: int, with_asks: bool, with_focus: bool, k: str = kind, lean: bool = False) -> Letter:
        pl = pre["plans"][k]
        chosen = choose_paragraphs(pre, pl, title, req, min(n, len(pl["paragraphs"])))
        shown = set()
        for c in chosen:
            par = pre["paragraphs"][c["name"]]
            shown |= _shown(par["text"], tuple(par.get("not_shows") or ()))
            shown |= {t.lower() for t in par.get("also_shows") or ()}
        asks = asks_for(mirror, shown, req) if with_asks else []
        letter = assemble(job, pre, k, chosen, asks, focus if with_focus else None, lean)
        letter.meta.update(scores={c["name"]: c["score"] for c in chosen}, hits={c["name"]: c["hits"][:8] for c in chosen},
                           focus_refused=why, scan=scan.verdict, presets=presets_signature(path))
        return letter

    # Three evidence paragraphs (about 280 words) when the posting gives the
    # third something to answer, else two; then without the optional
    # sentences when a check or the form's word limit says so.
    ranked = rank_paragraphs(pre, plan, title, req)
    first = hi if len(ranked) >= hi and ranked[hi - 1]["hits"] else lo
    if max_words:
        first = lo
    other = lo if first == hi else hi
    tries = [(first, True, True), (first, True, False), (first, False, False),
             (other, True, True), (other, True, False), (other, False, False), (1, False, False), (1, False, None)]
    last: list[str] = []
    for k in dict.fromkeys([kind, "swe"]):
        for count, a, f in tries:
            if count < lo and not max_words:
                continue
            try:
                letter = build(count, a, bool(f), k, lean=f is None)     # the last try also drops the certifications line
            except Exception as e:  # noqa: BLE001
                last = [f"could not be assembled: {e}"]
                continue
            last = check(letter, job, pre, max_words)
            if not last:
                return letter
    log(f"   cover letter: not made ({'; '.join(last)[:160]})")
    return None


# ------------------------------------------------------------------- files

def _set_text(par, text: str) -> None:
    """Replace a paragraph's text, keeping its first run's formatting."""
    from docx.oxml.ns import qn
    first = None
    for child in list(par._p):
        if child.tag == qn("w:r") and first is None:
            first = child
        elif child.tag in (qn("w:r"), qn("w:hyperlink"), qn("w:ins"), qn("w:del"), qn("w:smartTag"),
                           qn("w:bookmarkStart"), qn("w:bookmarkEnd"), qn("w:proofErr")):
            par._p.remove(child)
    if first is None:
        par.add_run(text)
        return
    run = par.runs[0]
    run.text = text


def write_docx(letter: Letter, dest: Path, master: Path | None = None) -> Path:
    """The letter in the master's layout. The master itself is only read."""
    import docx
    doc = docx.Document(str(master or MASTER))
    ps = doc.paragraphs
    g = next(i for i, p in enumerate(ps) if p.text.strip().lower().startswith("dear"))
    s = next(i for i, p in enumerate(ps) if i > g and p.text.strip().lower().startswith("sincerely"))
    fills = {"[Date]": letter.date, "[Hiring Manager Name or Hiring Team]": letter.team, "[Company]": letter.company}
    for p in ps[:g]:
        if "[" in p.text:
            new = p.text
            for k, v in fills.items():
                new = new.replace(k, v)
            _set_text(p, new)
    _set_text(ps[g], letter.greeting)
    template = copy.deepcopy(ps[g + 1]._p)
    for p in ps[g + 1:s]:
        p._p.getparent().remove(p._p)
    anchor = ps[s]._p
    from docx.text.paragraph import Paragraph
    for text in letter.body:
        el = copy.deepcopy(template)
        anchor.addprevious(el)
        _set_text(Paragraph(el, ps[s]._parent), text)
    _set_text(ps[s], letter.signoff)
    dest.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(dest))
    return dest


_PDF_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
$word = New-Object -ComObject Word.Application
$word.Visible = $false
$word.DisplayAlerts = 0
try {
  $doc = $word.Documents.Open($env:JF_DOCX, $false, $true)
  $doc.SaveAs2($env:JF_PDF, 17)
  $doc.Close($false)
} finally {
  $word.Quit()
}
"""
_PDF_CLEANUP = r"""
Get-CimInstance Win32_Process -Filter "name='WINWORD.EXE'" |
  Where-Object { $_.CommandLine -match 'Automation|Embedding' -and $_.CreationDate -gt (Get-Date).AddMinutes(-5) } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
"""


_WORD_LOCK = __import__("threading").Lock()       # two workers never drive Word at once


def to_pdf(docx_path: Path, timeout: int = 90) -> Path | None:
    with _WORD_LOCK:
        return _to_pdf(docx_path, timeout)


def _to_pdf(docx_path: Path, timeout: int = 90) -> Path | None:
    """The .docx as a PDF through Word, or None (no Word, or it took too long)."""
    if os.name != "nt":
        return None
    pdf = docx_path.with_suffix(".pdf")
    env = dict(os.environ, JF_DOCX=str(docx_path.resolve()), JF_PDF=str(pdf.resolve()))
    try:
        pdf.unlink(missing_ok=True)
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PDF_SCRIPT], env=env,
                       capture_output=True, timeout=timeout, check=True)
    except subprocess.TimeoutExpired:
        try:
            subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", _PDF_CLEANUP],
                           capture_output=True, timeout=30)
        except Exception:  # noqa: BLE001
            pass
        return None
    except Exception:  # noqa: BLE001 - no Word, or Word refused: the .docx is used
        return None
    return pdf if pdf.exists() and pdf.stat().st_size > 1000 else None


def _slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^\w-]+", "_", s or "").strip("_")[:n] or "x"


def make(job: dict, store=None, fmt: str = "pdf", out_dir: Path | None = None, use_model: bool = True,
         master: Path | None = None, path: Path | str | None = None, log=None,
         max_words: int | None = None, files: bool = True) -> dict | None:
    """Compose the letter and save it. Returns {"file", "docx", "pdf",
    "text", "meta"} ("file" is what to upload), or None when no letter is made."""
    master = Path(master or MASTER)
    out_dir = Path(out_dir or OUT)
    key = str(job.get("id") or hashlib.sha1((job.get("url") or job.get("title") or "").encode()).hexdigest())[:12]
    folder = out_dir / f"{_slug(job.get('company') or 'company')}_{key}"
    record = folder / "letter.json"
    cached = None
    if record.exists():
        try:
            old = json.loads(record.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            old = {}
        if old.get("posting") == _posting_sig(job):
            cached = old.get("focus_raw")
            # Made already today from the same posting and presets: use it as
            # it is (a form filled in several passes asks more than once).
            same = (old.get("date") == _today() and old.get("presets") == presets_signature(path)
                    and old.get("max_words") == max_words and old.get("text"))
            have = old.get("file") and Path(old["file"]).exists() and Path(old["file"]).suffix == f".{fmt}"
            if same and (have or not files):
                return {"text": old["text"], "meta": old, "docx": old.get("docx"), "pdf": old.get("pdf"),
                        "file": old.get("file") if have else None, "words": old.get("words")}
    raw = cached
    if raw is None and use_model:
        try:
            text, scan = posting_text(job)
            raw = ask_focus(job, text, presets(path)) if scan.verdict == "clean" else None
        except Exception:  # noqa: BLE001
            raw = None
    letter = compose(job, store=store, use_model=False, path=path, focus=raw or "", log=log, max_words=max_words)
    if letter is None:
        return None
    letter.meta["focus_raw"] = raw
    if not files:
        return {"text": letter.text, "meta": letter.meta, "docx": None, "pdf": None, "file": None,
                "words": letter.words}
    folder.mkdir(parents=True, exist_ok=True)
    stem = f"{master.stem}_{_slug(letter.company)}" if master.exists() else f"Cover_Letter_{_slug(letter.company)}"
    out = {"text": letter.text, "meta": letter.meta, "docx": None, "pdf": None, "file": None, "words": letter.words}
    (folder / f"{stem}.txt").write_text(letter.text, encoding="utf-8")
    if master.exists():
        try:
            out["docx"] = str(write_docx(letter, folder / f"{stem}.docx", master))
        except Exception as e:  # noqa: BLE001 - no python-docx or an unreadable master: text only
            (log or (lambda *_: None))(f"   cover letter: no .docx ({e})")
    if out["docx"] and fmt == "pdf":
        pdf = to_pdf(Path(out["docx"]))
        out["pdf"] = str(pdf) if pdf else None
    out["file"] = out["pdf"] or out["docx"]
    record.write_text(json.dumps({
        "job": job.get("id"), "company": letter.company, "role": letter.role, "date": letter.date,
        "posting": _posting_sig(job), "words": letter.words, "max_words": max_words, "file": out["file"],
        "docx": out["docx"], "pdf": out["pdf"], "text": letter.text, **letter.meta,
    }, indent=2), encoding="utf-8")
    return out


def _posting_sig(job: dict) -> str:
    return hashlib.sha1(f"{job.get('title')}\n{job.get('description')}".encode("utf-8", "replace")).hexdigest()[:16]


# ------------------------------------------------------------ preset checks

SAMPLE = {
    "id": "sample", "company": "Example Bank", "title": "Software Engineer Intern", "location": "New York, NY",
    "description": "What you will do: build Python services and REST APIs on Linux, write tests that run in CI/CD, "
                   "and help with security reviews. Requirements: Python or Go, SQL, Git.",
}


def check_presets(path: Path | str | None = None) -> list[str]:
    """Problems in presets.yaml itself: every plan must produce a sendable
    letter with no help from the model, whichever of its paragraphs are
    chosen."""
    pre = presets(path)
    problems = []
    parts = {"opening": pre["opening"], "certs": pre["certs"], "citizen": pre["citizen"],
             **{f"closing {k}": v for k, v in pre["closings"].items()},
             **{f"paragraph {k}": v["text"] for k, v in pre["paragraphs"].items()},
             **{f"plan {k} lead": v["lead"] for k, v in pre["plans"].items()}}
    problems += [f"{name}: still holds a [placeholder]" for name, text in parts.items() if "[" in text]
    for name, par in pre["paragraphs"].items():
        for e in lint_errors(par["text"]):
            problems.append(f"paragraph {name}: {e}")
        if BANNED.search(par["text"]):
            problems.append(f"paragraph {name}: banned wording")
        try:
            from . import factbase
            known = {t.canonical.lower() for t in factbase.get().terms if t.mirrorable}
        except Exception:  # noqa: BLE001
            known = None
        for t in par.get("also_shows") or []:
            if known is not None and t.lower() not in known:
                problems.append(f"paragraph {name}: also_shows names {t!r}, which the fact base does not allow on the resume")
    for kind, plan in pre["plans"].items():
        for p in plan["paragraphs"]:
            if p not in pre["paragraphs"]:
                problems.append(f"plan {kind}: no paragraph named {p}")
        if any(p not in pre["paragraphs"] for p in plan["paragraphs"]):
            continue
        names = plan["paragraphs"]
        per = pre.get("paragraphs_per_letter") or {}
        size = min(per.get("max", 3), len(names))
        for combo in itertools.combinations(range(len(names)), size):
            texts = [pre["paragraphs"][names[i]]["text"] for i in combo]
            if any(_overlap(a, b) for a, b in itertools.combinations(texts, 2)):
                continue
            chosen = [{"name": names[i], "order": i, "hits": [], "score": 0} for i in combo]
            letter = assemble(SAMPLE, pre, kind, chosen, [], None)
            for e in check(letter, SAMPLE, pre):
                problems.append(f"plan {kind} with {' + '.join(names[i] for i in combo)}: {e}")
    return problems
