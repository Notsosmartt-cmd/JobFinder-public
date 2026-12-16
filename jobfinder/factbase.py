"""The claim allowlist.

This module is deliberately an allowlist FILTER, not a generator. It can say
"the JD asked for CUDA and the fact base supports CUDA, so mirror the JD's
exact phrasing"; it can never say "the JD asked for Kubernetes, so add
Kubernetes". A term absent from `safe` and `cert` is incapable of becoming a
mirror term - it can only become a gap."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import yaml

from . import settings

ROOT = Path(__file__).resolve().parent.parent
FACTBASE = settings.data_file("factbase.yaml")

SAFE, CERT, CONFIRM, FORBIDDEN, TRACKED = "safe", "cert", "confirm", "forbidden", "tracked"
MIRRORABLE = (SAFE, CERT)


@dataclass(frozen=True)
class Term:
    canonical: str
    status: str
    regex: re.Pattern
    families: tuple = ()
    evidence: str = ""
    reason: str = ""
    question: str = ""
    group: str = ""

    @property
    def mirrorable(self) -> bool:
        return self.status in MIRRORABLE


def _build_regex(entry: dict) -> re.Pattern:
    # "Go" is a verb far more often than a language, so a few terms opt out of
    # case-insensitive matching.
    flags = 0 if entry.get("case_sensitive") else re.I
    if entry.get("pattern"):
        return re.compile(entry["pattern"], flags)
    forms = [entry["term"], *(entry.get("aliases") or [])]
    # Longest first so "elliptic-curve cryptography" wins over "cryptography".
    parts = [re.escape(f).replace(r"\ ", r"[\s-]+")
             for f in sorted(forms, key=len, reverse=True)]
    return re.compile(r"(?<![\w-])(" + "|".join(parts) + r")(?![\w-])", flags)


def _load_group(entries, status: str, group: str = "") -> list[Term]:
    out = []
    for e in entries or []:
        if isinstance(e, str):
            e = {"term": e}
        out.append(Term(
            canonical=e["term"],
            status=status,
            regex=_build_regex(e),
            families=tuple(e.get("families") or []),
            evidence=e.get("evidence", ""),
            reason=e.get("reason", ""),
            question=e.get("question", ""),
            group=group,
        ))
    return out


class FactBase:
    def __init__(self, path: str | Path | None = None):
        with open(path or FACTBASE, encoding="utf-8") as fh:
            data = yaml.safe_load(fh)
        self.meta = data.get("meta", {})
        self.terms: list[Term] = []
        self.terms += _load_group(data.get("safe"), SAFE)
        self.terms += _load_group(data.get("cert"), CERT)
        self.terms += _load_group(data.get("confirm"), CONFIRM)
        self.terms += _load_group(data.get("forbidden"), FORBIDDEN)
        for group, entries in (data.get("tracked") or {}).items():
            self.terms += _load_group(entries, TRACKED, group=group)
        # Longer canonical names first so the most specific term wins a span.
        self.terms.sort(key=lambda t: len(t.canonical), reverse=True)
        self.by_name = {t.canonical.lower(): t for t in self.terms}

    def find(self, text: str) -> list[tuple[Term, str]]:
        """Every fact-base term present in `text`, with the JD's own phrasing.

        The second element is the literal substring the JD used - that is what
        gets mirrored, per section 5 step 3: legacy filters and recruiter Ctrl+F
        reward the JD's exact wording, so we echo it rather than our own.
        """
        if not text:
            return []
        found, claimed = [], []
        for term in self.terms:
            m = term.regex.search(text)
            if not m:
                continue
            span = m.span()
            # Skip a term already covered by a longer match ("cryptography"
            # inside "elliptic-curve cryptography").
            if any(span[0] >= s and span[1] <= e for s, e in claimed):
                continue
            claimed.append(span)
            found.append((term, m.group(0)))
        return found

    def counts(self) -> dict:
        out: dict[str, int] = {}
        for t in self.terms:
            out[t.status] = out.get(t.status, 0) + 1
        return out


_CACHE: FactBase | None = None


def get() -> FactBase:
    global _CACHE
    if _CACHE is None:
        _CACHE = FactBase()
    return _CACHE
