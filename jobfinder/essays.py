from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from . import settings

ROOT = Path(__file__).resolve().parent.parent
BANK = settings.data_file("essays/bank.yaml")
GUIDES = ROOT / "essays" / "guides.yaml"

DOMAINS = {
    "crypto": r"blockchain|crypto|web3|defi|wallet|token|bitcoin|ethereum|solana|on-?chain|stablecoin|custody",
    "finance": r"trading|fintech|payment|bank|financ|\brisk\b|ledger|settle|brokerage|market mak",
    "security": r"security|threat|vulnerab|pen(etration)? test|\bsoc\b|identity|incident|malware|zero trust",
    "infra": r"infrastructure|\bsre\b|reliability|kubernetes|linux|server|cloud|devops|networking|data ?center",
    "ai": r"machine learning|\bml\b|\bai\b|\bllm|model training|computer vision|deep learning|inference",
    "robotics": r"robot|autonom|drone|perception|embedded|controls|actuator|lidar|\bros\b",
}
# A closed question (yes or no) and the words that make a question ask for writing all the same.
CLOSED = re.compile(r"^\W*(?:did|do|does|are|is|have|has|had|will|would|can|could|were|was|shall|may)\s+(?:you|anyone|any)\b",
                    re.I)
OPEN_ASK = re.compile(r"\b(?:describe|explain|tell us|tell me|share|elaborate|example|why|how|walk us|discuss|what|"
                      r"which|please provide|give us|summari[sz]e|if (?:so|yes)\b[^.?]{0,40}\b(?:describe|explain|tell))",
                      re.I)
# A box for a link, a video, a name or a number is no essay, whatever the decision model says: a name box and three
# link boxes were each given a research essay, two of them sent.
NOT_ESSAY = re.compile(r"\b(?:links?|urls?|youtube|loom|vimeo)\b|\bvideo (?:link|url|submission|recording)\b|"
                       r"^\W*(?:your )?(?:e-?mail|phone|zip|postal code|web ?site)\b|"
                       r"^\W*(?:legal )?(?:first|last|family|given|full|middle|preferred)(?: ?/ ?(?:given|family|sur))? ?name\b",
                       re.I)
ASKS_PROSE = re.compile(r"\b(?:describe|explain|tell (?:us|me)|elaborate|walk us|discuss|why|summari[sz]e)\b", re.I)


def wants_no_prose(label: str) -> bool:
    """Whether the box asks for a link, a video, a name or a number and no writing."""
    text = " ".join((label or "").split())
    return bool(NOT_ESSAY.search(text)) and not ASKS_PROSE.search(text)


_PLURAL = re.compile(r"\b(two|three|2|3|several|a few|examples)\b[^.?]{0,30}\b(accomplishments|achievements|examples|"
                     r"moments|projects|things)|\b(2|3)\s*-\s*(3|4)\s+examples", re.I)


@dataclass
class Plan:
    kind: str                       # the guide's type
    guide: str
    employer: bool                  # the answer must name something about this employer
    owner: bool
    essays: list[dict] = field(default_factory=list)   # chosen bank essays, best first

    @property
    def text(self) -> str:
        return self.essays[0]["text"].strip() if self.essays else ""


_cache: dict = {}


def _load(path: Path) -> dict:
    key = (path, path.stat().st_mtime if path.exists() else 0)
    if key not in _cache:
        _cache[key] = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return _cache[key]


def bank() -> list[dict]:
    return [e for e in (_load(BANK).get("essays") or []) if e.get("text")]


def guides() -> dict:
    return _load(GUIDES).get("types") or {}


def essay_type(label: str, use_model: bool = False) -> str | None:
    """The guide type of an essay question, by the guides' `match` patterns in order; with
    `use_model`, the decision model is asked when no pattern matches (it must be 90% sure)."""
    text = " ".join((label or "").split())
    for kind, g in guides().items():
        if g.get("match") and re.search(g["match"], text, re.I):
            return kind
    if not use_model or wants_no_prose(text):
        return None
    if CLOSED.search(text) and not OPEN_ASK.search(text):
        return None
    try:
        from . import decide, untrusted
        if not decide.available():
            return None
        qtext, scan = untrusted.guarded(text, "question", "question", limit=600)
        if scan.verdict in ("injection", "attention_check"):
            return None
        criteria = {k: (g.get("guide") or k)[:180] for k, g in guides().items()}
        criteria["none"] = "Not an essay question, or none of these kinds."
        a = decide._ask(f"An essay question on a job application form:\n{qtext}", criteria,
                        "What kind of essay question is this?")
        if a and a.get("choice") in guides() and float((a.get("probabilities") or {}).get(a["choice"], 0)) >= 0.9:
            return a["choice"]
    except Exception:  # noqa: BLE001
        return None
    return None


def domains_of(job: dict | None) -> list[str]:
    """The posting's domains, most mentioned first ("swe" when none)."""
    text = f"{(job or {}).get('title') or ''}\n{(job or {}).get('description') or ''}"
    counts = {d: len(re.findall(rx, text, re.I)) for d, rx in DOMAINS.items()}
    ranked = [d for d, n in sorted(counts.items(), key=lambda kv: -kv[1]) if n]
    return ranked or ["swe"]


def plan(label: str, job: dict | None = None, use_model: bool = False, pick: int | None = None) -> Plan | None:
    """What to do with an essay question, or None when it is not one the bank knows."""
    kind = essay_type(label, use_model)
    if not kind:
        return None
    g = guides()[kind]
    doms = domains_of(job)
    fits = [e for e in bank() if kind in (e.get("types") or [])]
    if not fits and g.get("borrow"):
        # A guide with no essay of its own takes the essays of the types it names.
        fits = [e for e in bank() if set(g["borrow"]) & set(e.get("types") or [])]
    if not fits and g.get("employer"):
        # "Why us?" has no essay of its own: the work closest to the posting is the material.
        fits = [e for e in bank() if {"relevant_experience", "accomplishment"} & set(e.get("types") or [])]

    def score(e):
        ds = e.get("domains") or []
        return (min((doms.index(d) for d in ds if d in doms), default=99), -len(ds))
    fits.sort(key=score)
    if pick is not None:
        # Box number `pick` (1-based) of a prompt that asks for several examples: that essay alone.
        fits = fits[pick - 1:pick] if len(fits) >= pick else fits[:1]
        return Plan(kind, (g.get("guide") or "").strip(), bool(g.get("employer")), bool(g.get("owner")), fits)
    n = 3 if _PLURAL.search(label or "") else 1
    return Plan(kind, (g.get("guide") or "").strip(), bool(g.get("employer")), bool(g.get("owner")), fits[:n])


def fits_as_written(p: Plan, lim: dict, label: str) -> bool:
    """The bank essay can be used word for word: one essay asked for, nothing about the employer
    needed, and within the question's limits."""
    if not p.essays or p.employer or p.owner or len(p.essays) > 1 or _PLURAL.search(label or ""):
        return False
    t = p.text
    if "words" in lim and len(t.split()) > lim["words"]:
        return False
    if "chars" in lim and len(t) > lim["chars"]:
        return False
    if "sentences" in lim and len(re.split(r"(?<=[.!?])\s+", t)) > lim["sentences"]:
        return False
    return True


def check() -> list[str]:
    """Problems with the two files: a guide that does not compile, an essay of an unknown type or
    with no guide, a linter error in an essay."""
    out = []
    g = guides()
    for kind, v in g.items():
        try:
            re.compile(v.get("match") or "", re.I)
        except re.error as e:
            out.append(f"guide {kind}: match does not compile ({e})")
        if not (v.get("guide") or "").strip():
            out.append(f"guide {kind}: no guide text")
    for e in bank():
        for t in e.get("types") or []:
            if t not in g:
                out.append(f"essay {e.get('id')}: unknown type {t}")
        for d in e.get("domains") or []:
            if d not in DOMAINS and d != "swe":
                out.append(f"essay {e.get('id')}: unknown domain {d}")
        try:
            from .coverletter import BANNED
            for rx in BANNED:
                if re.search(rx, e["text"], re.I):
                    out.append(f"essay {e.get('id')}: banned wording ({rx})")
        except Exception:  # noqa: BLE001
            pass
    for kind, v in g.items():
        types = {kind, *(v.get("borrow") or [])}
        if not v.get("owner") and not any(types & set(e.get("types") or []) for e in bank()) and not v.get("employer"):
            out.append(f"guide {kind}: no bank essay of this type (the model writes from the resume alone)")
    return out
