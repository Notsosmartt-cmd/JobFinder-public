"""Loads sources.yaml - the canonical source registry."""
from __future__ import annotations

import copy
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SOURCES = ROOT / "sources.yaml"
# Boards that board discovery found and registered. Kept apart so the hand-kept sources.yaml is never rewritten by a
# program; load() merges them into `companies` after it.
DISCOVERED = ROOT / "sources_discovered.yaml"


_LOADED: dict = {}


def _stamp(p: Path | None):
    if p is None:
        return None
    try:
        st = p.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _merge_discovered(data: dict, path: Path) -> dict:
    """sources.yaml's registry plus the discovered boards it does not already hold (same platform and slug)."""
    try:
        with open(path, encoding="utf-8") as fh:
            found = (yaml.safe_load(fh) or {}).get("companies") or []
    except (OSError, yaml.YAMLError):
        return data
    have = {(c.get("platform"), str(c.get("slug") or c.get("tenant") or "").lower()) for c in data.get("companies") or []}
    extra = [c for c in found if isinstance(c, dict) and c.get("name") and c.get("platform")
             and (c.get("platform"), str(c.get("slug") or "").lower()) not in have]
    if extra:
        data["companies"] = list(data.get("companies") or []) + extra
    return data


def load(path: str | Path | None = None) -> dict:
    """The registry. Parsing sources.yaml takes about 0.3 s, and the dashboard asked for it on every visit to the
    Sources tab, so a parse is kept until the file's modification time or size changes. Each caller gets its own
    copy: several of them edit what they read. The default registry also takes in sources_discovered.yaml
    (DISCOVERED)."""
    p = Path(path or SOURCES)
    extra = DISCOVERED if p == SOURCES else None
    base = _stamp(p)
    stamp = (base, _stamp(extra)) if base is not None else None
    hit = _LOADED.get(str(p))
    if stamp is not None and hit and hit[0] == stamp:
        return copy.deepcopy(hit[1])
    with open(p, encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if extra is not None and extra.exists():
        data = _merge_discovered(data, extra)
    if stamp is not None:
        _LOADED[str(p)] = (stamp, data)
        return copy.deepcopy(data)
    return data


def companies(platforms: list[str] | None = None, tiers: list[str] | None = None,
              path: str | Path | None = None) -> list[dict]:
    """Registry entries filtered to the platforms/tiers we can poll."""
    out = []
    for c in load(path).get("companies", []):
        if c.get("status") not in (None, "verified"):
            continue
        if platforms and c.get("platform") not in platforms:
            continue
        if tiers and not set(c.get("tiers", [])) & set(tiers):
            continue
        out.append(c)
    return out


FINANCE_SECTORS = ("finance", "fintech")


def finance_names(path: str | Path | None = None) -> set[str]:
    """Normalized names (and aliases) of the banks, fintechs, crypto firms and trading firms: registry entries with
    `sector: finance|fintech`, tier X (crypto) or tier E (market makers, prop trading, quant and hedge funds). Feeds
    the Finance & crypto list (campus.py), the fintech/crypto focus segments and their no-freshness rule (focus.py,
    score.local_evergreen)."""
    from .normalize import norm_company
    out = set()
    for c in tier_entries(path):
        tiers = c.get("tiers") or []
        if c.get("sector") in FINANCE_SECTORS or "X" in tiers or "E" in tiers:
            out |= {norm_company(n) for n in [c["name"], *(c.get("aliases") or [])]}
    out.discard("")
    return out


def robotics_names(path: str | Path | None = None) -> set[str]:
    """Normalized names (and aliases) of robotics and autonomy companies:
    registry entries with `sector: robotics`. Feeds the Robotics list
    (campus.robotics_candidates), where every early-career technical role at
    these companies is listed, not only the ones with robotics in the title."""
    from .normalize import norm_company
    out = set()
    for c in tier_entries(path):
        if c.get("sector") == "robotics":
            out |= {norm_company(n) for n in [c["name"], *(c.get("aliases") or [])]}
    out.discard("")
    return out


def tier_entries(path: str | Path | None = None) -> list[dict]:
    """Every registry entry that carries tiers, polled or not.

    A company on a bot-protected or login-gated page sits in `unresolved`
    (watched, not polled), but its postings still arrive through the GitHub
    trackers and need its tiers; `aliases` lists the other names a tracker
    files the same employer under.
    """
    data = load(path)
    out = []
    for key in ("companies", "unresolved"):
        out += [c for c in data.get(key) or [] if c.get("tiers")]
    return out


_BAN_MEMO: tuple | None = None


def banned_names(path: str | Path | None = None) -> frozenset:
    """Normalized names (and aliases) of the banned companies (sources.yaml `banned_companies`). Kept until the file
    changes: store.upsert asks for it once a batch and mail.archive once a message."""
    global _BAN_MEMO
    p = Path(path or SOURCES)
    try:
        st = p.stat()
        stamp = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    if stamp is not None and _BAN_MEMO and _BAN_MEMO[0] == stamp:
        return _BAN_MEMO[1]
    from .normalize import norm_company
    out = set()
    try:
        entries = load(path).get("banned_companies") or []
    except Exception:  # noqa: BLE001 - a registry that cannot be read bans nothing, and the rest of the tool says so
        entries = []
    for c in entries:
        out |= {norm_company(n) for n in [c.get("name") or "", *(c.get("aliases") or [])]}
    out.discard("")
    result = frozenset(out)
    if stamp is not None:
        _BAN_MEMO = (stamp, result)
    return result


def is_banned(company: str | None) -> bool:
    """Whether this company name is a banned one."""
    from .normalize import norm_company
    return bool(company) and norm_company(company) in banned_names()


def mentions_banned(*texts: str | None) -> bool:
    """Whether any of the texts (a company guess, a subject, a sender address) names a banned company as a whole word."""
    banned = banned_names()
    if not banned:
        return False
    import re
    from .normalize import norm_company
    for text in texts:
        low = norm_company(text or "")
        if low and any(re.search(r"(?<![a-z0-9])" + re.escape(name) + r"(?![a-z0-9])", low) for name in banned):
            return True
    return False
