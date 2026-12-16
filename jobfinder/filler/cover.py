"""Cover letters for the filler."""
from __future__ import annotations

import re
from pathlib import Path

from .. import coverletter

ROOT = coverletter.ROOT
MASTER = coverletter.MASTER
OUT = coverletter.OUT


def stated_limit(label: str) -> int | None:
    """A word limit the question states ("300 words max", "2,000 characters")."""
    t = (label or "").replace(",", "")
    if m := re.search(r"(\d{2,4})\s*(?:-|to)?\s*words?\b", t, re.I):
        return max(60, int(m.group(1)))
    if m := re.search(r"(\d{3,5})\s*char(?:acter)?s?\b", t, re.I):
        return max(60, int(int(m.group(1)) / 6.5))
    return None


def _make(job: dict, store=None, fmt: str = "pdf", log=None, max_words: int | None = None,
          files: bool = True, master: Path | None = None, out_dir: Path | None = None) -> dict | None:
    try:
        return coverletter.make(job, store=store, fmt=fmt, log=log, max_words=max_words, files=files,
                                master=master or MASTER, out_dir=out_dir or OUT)
    except Exception as e:  # noqa: BLE001 - a letter is never worth stopping an application for
        if log:
            log(f"   cover letter: not made ({type(e).__name__}: {e})")
        return None


def letter_file(job: dict, master: Path | None = None, out_dir: Path | None = None, store=None,
                fmt: str = "pdf", log=None) -> Path | None:
    """The saved letter to upload for this posting, or None."""
    made = _make(job, store=store, fmt=fmt, log=log, master=master, out_dir=out_dir)
    return Path(made["file"]) if made and made.get("file") else None


def letter_text(job: dict, master: Path | None = None, store=None, max_words: int | None = None,
                log=None) -> str | None:
    """The letter from the greeting on, for paste-in boxes."""
    made = _make(job, store=store, log=log, max_words=max_words, files=False, master=master)
    return made["text"] if made else None
