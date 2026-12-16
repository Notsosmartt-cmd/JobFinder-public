"""Reads the .docx resumes that are sent so the tagger can tell the difference
between "already on that variant verbatim" and "true but absent from it"."""
from __future__ import annotations

import html
import re
import zipfile
from pathlib import Path

from . import settings

ROOT = Path(__file__).resolve().parent.parent
# Where the resume pages live. Before that cleanup they sat in the repository root; path_of() reads either place, so
# the bot works the same before and after `python -m jobfinder resumes organize --apply` moves them.
RESUME_DIR_NAME = "resumes"


def resume_dir(root: Path | None = None) -> Path:
    return Path(root or ROOT) / RESUME_DIR_NAME


def path_of(name: str, root: Path | None = None) -> Path:
    """Where a resume file is: resumes/<name> once the pages are in their folder, else <root>/<name>. A file in neither
    place gets its folder path, so a caller that writes it writes there."""
    root = Path(root or ROOT)
    new = resume_dir(root) / name
    if new.is_file():
        return new
    old = root / name
    return old if old.is_file() else new

# Three pages are sent: a general page, and one each for security and AI postings. All three are cut from the full
# page by tools/resume/make_versions.py and say nothing it does not (tests/test_resume_versions.py).
MAIN_RESUME = settings.get("files.resume", "Resume.docx")
SECURITY_RESUME = settings.get("files.resume_security", "Resume_Security.docx")
AI_RESUME = settings.get("files.resume_ai", "Resume_AI.docx")
FULL_RESUME = settings.get("files.resume_full", "Resume_Full.docx")

MASTERS = {
    "SWE": MAIN_RESUME,
    "SEC": SECURITY_RESUME,
    "AII": AI_RESUME,
    "SRE": MAIN_RESUME,
    # Data center, server hardware, systems administration and IT support keep the SRE code
    # and master_key() below still tags them DCH; they get the general page.
    "DCH": MAIN_RESUME,
}

# Hands-on infrastructure titles: the data center resume leads with the server build, CompTIA
# A+ and Network+, which is what these postings screen for.
HANDS_ON = re.compile(
    r"\b(data ?cent(er|re)s?|datacenter|critical (facilities|environment)|"
    r"server (technician|hardware|operations|support)|hardware (technician|operations|systems)|"
    r"systems? administrat\w*|sys ?admin|linux admin\w*|"
    r"(it|desktop|field|computer|network) (support|technician|operations)|help ?desk|service desk|"
    r"noc|network administrat\w*)\b", re.I)
# ...unless the title is a software or data role that happens to name a data center.
_NOT_HANDS_ON = re.compile(r"\b(software|developer|data scien\w*|machine learning)\b", re.I)


# The Security and AI pages go only where the posting's own title names that kind of work.
SEC_TITLE = re.compile(
    r"\b(secur\w*|cyber\w*|infosec|soc|isso|issm|isse|threats?|vulnerab\w*|penetration|pen ?test\w*|"
    r"red team\w*|blue team\w*|purple team\w*|incident response|forensic\w*|malware|reverse engineer\w*|"
    r"exploit\w*|cryptograph\w*|crypto ?analy\w*|appsec|devsecops|detection|siem|iam|"
    r"identity and access|grc|privacy)\b", re.I)
AI_TITLE = re.compile(
    r"\b(ai|a\.i\.|aiml|ai/ml|ml|dl|mlops|llms?|nlp|genai|generative|agentic|agents?|"
    r"machine[- ]learning|deep[- ]learning|data scien\w*|computer vision|perception|"
    r"artificial intelligence|applied scien\w*|research scien\w*|inference|"
    r"(?:world |language |foundation )?models?|modeling|robot learning|multimodal)\b", re.I)


def master_key(variant: str | None, title: str = "") -> str:
    """Which master a posting should get: its variant's own, except that hands-on
    infrastructure titles in the cloud or generalist families get the data center resume,
    and a Security or AI code the title does not bear out gets the page the title names
    (SEC_TITLE, AI_TITLE), else the general one."""
    v = variant or "SWE"
    t = title or ""
    if v in ("SEC", "AII"):
        sec, ai = bool(SEC_TITLE.search(t)), bool(AI_TITLE.search(t))
        if sec != ai:
            return "SEC" if sec else "AII"
        if not sec:
            v = "SWE"
    if v in ("SRE", "SWE") and HANDS_ON.search(t) and not _NOT_HANDS_ON.search(t):
        return "DCH"
    return v


def _file(key: str, root: Path | None = None) -> str:
    """The .docx for a family code: its own page while that file exists, else the general page."""
    name = MASTERS.get(key, MAIN_RESUME)
    return name if path_of(name, root).is_file() else MAIN_RESUME


def file_stem(variant: str | None, title: str = "") -> str:
    """The resume file (without extension) to send for this posting."""
    return Path(_file(master_key(variant, title))).stem


def pdf_for(variant: str | None, title: str = "") -> Path:
    """The PDF the filler uploads with this posting: its family's page, or the general page
    when that page's PDF has not been exported."""
    pdf = path_of(Path(_file(master_key(variant, title))).with_suffix(".pdf").name)
    return pdf if pdf.is_file() else path_of(Path(MAIN_RESUME).with_suffix(".pdf").name)


def general_pdf() -> Path:
    """The General page's PDF, wherever it is."""
    return path_of(Path(MAIN_RESUME).with_suffix(".pdf").name)


def facts_file() -> Path:
    full = path_of(FULL_RESUME)
    return full if full.is_file() else path_of(MAIN_RESUME)

_TAGS = re.compile(r"<[^>]+>")
_WS = re.compile(r"[ \t]+")


# A paragraph, and the pieces of text in it: a run's text, or a tab or line break (read as a space).
_PARA = re.compile(r"<w:p[ >].*?</w:p>", re.S)
_PIECE = re.compile(r"<w:t(?:\s[^>]*)?>([^<]*)</w:t>|<w:(?:tab|br|cr)\b[^>]*/>")


def extract(path: str | Path) -> str:
    """The page's text, one line per paragraph.

    Read from the text runs themselves."""
    with zipfile.ZipFile(path) as z:
        xml = z.read("word/document.xml").decode("utf-8", "replace")
    lines = []
    for p in _PARA.finditer(xml):
        lines.append("".join(html.unescape(m.group(1)) if m.group(1) is not None else " "
                             for m in _PIECE.finditer(p.group(0))))
    return _WS.sub(" ", "\n".join(lines))


class Resumes:
    """Lazily loaded text of each variant, keyed by variant code."""

    def __init__(self, root: str | Path | None = None):
        self.root = Path(root or ROOT)
        self._text: dict[str, str] = {}
        self.missing: list[str] = []

    def text(self, variant: str) -> str:
        if variant not in self._text:
            name = _file(variant, self.root) if variant in MASTERS else None
            path = path_of(name, self.root) if name else None
            if path and path.exists():
                try:
                    self._text[variant] = extract(path)
                except Exception:  # noqa: BLE001 - a bad docx must not stop the brief
                    self._text[variant] = ""
                    self.missing.append(variant)
            else:
                self._text[variant] = ""
                self.missing.append(variant)
        return self._text[variant]

    def has(self, variant: str, term) -> bool:
        """Is this fact-base term already on that variant's page?"""
        body = self.text(variant)
        return bool(body) and bool(term.regex.search(body))

    @property
    def available(self) -> bool:
        return any(self.text(v) for v in MASTERS)


_CACHE: Resumes | None = None


def get() -> Resumes:
    global _CACHE
    if _CACHE is None:
        _CACHE = Resumes()
    return _CACHE
