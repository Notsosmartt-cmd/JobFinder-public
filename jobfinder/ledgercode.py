from __future__ import annotations

import re
import threading
from pathlib import Path

LEDGER = Path(__file__).resolve().parents[1] / "reports" / "fix_ledger.yaml"
_LOCK = threading.Lock()
_CACHE: dict = {"mtime": None, "entries": []}


def _entries() -> list[tuple[str, list[re.Pattern], list[str]]]:
    try:
        mtime = LEDGER.stat().st_mtime
    except OSError:
        return []
    with _LOCK:
        if _CACHE["mtime"] != mtime:
            try:
                import yaml
                raw = yaml.safe_load(LEDGER.read_text(encoding="utf-8")) or []
            except Exception:  # noqa: BLE001
                raw = []
            out = []
            for e in raw if isinstance(raw, list) else []:
                pats = []
                for p in e.get("patterns") or []:
                    try:
                        pats.append(re.compile(str(p), re.I))
                    except re.error:
                        pass
                only = [str(n).strip().lower() for n in e.get("employers") or []] if e.get("only_employers") else []
                if pats and e.get("id"):
                    out.append((str(e["id"]), pats, only))
            _CACHE.update(mtime=mtime, entries=list(reversed(out)))
        return _CACHE["entries"]


def code_for(text: str, company: str = "") -> str | None:
    if not text:
        return None
    co = (company or "").strip().lower()
    best, best_len = None, 0
    for eid, pats, only in _entries():                  # newest first: a tie keeps the newer entry
        if only and not (co and any(co.startswith(n) or n.startswith(co) for n in only if n)):
            continue
        for rx in pats:
            if rx.search(text) and len(rx.pattern) > best_len:
                # The longest matching pattern is the most particular claim: "Submit did not go through" is said by
                # several entries; a pattern that names the field or the site says more.
                best, best_len = eid, len(rx.pattern)
    return best
