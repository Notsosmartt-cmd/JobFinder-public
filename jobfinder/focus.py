from __future__ import annotations

import functools
import re
import time

from . import area, config, score
from .normalize import norm_company

DEFAULT_BOOST = {
    "fin_security": 1.15,     # application and product security at banks, fintechs, crypto
    "fin_backend": 1.15,      # backend and infrastructure engineering there
    "local": 1.15,            # area.is_local
    "defense": 1.15,          # tier F: defense primes, government contractors
}
LABEL = {
    "fin_security": "Fintech/crypto security",
    "fin_backend": "Fintech/crypto backend & infra",
    "local": area.name(),
    "defense": "Defense",
}

# Not backend or infrastructure work, though the role family is "swe".
_CLIENT_SIDE = re.compile(
    r"\b(front[- ]?end|mobile|ios|android|ui|ux|web designer|design engineer|"
    r"react native|flutter)\b", re.I)
_BOARD_SUFFIX = re.compile(r"\s*\([^)]*\)\s*$")

_boost: dict | None = None
_finance: set | None = None


# The lowest stored score the apply bot takes (filler/run.py select_jobs and `apply batch`).
DEFAULT_BOT_MIN_SCORE = 0.40


def bot_min_score() -> float:
    try:
        v = (config.load().get("role_focus") or {}).get("bot_min_score")
        return float(v) if v is not None else DEFAULT_BOT_MIN_SCORE
    except Exception:               # noqa: BLE001 - a bad config must not stop the bot
        return DEFAULT_BOT_MIN_SCORE


# Role families the apply bot never applies to (score.role_family).
DEFAULT_BOT_SKIP_FAMILIES: tuple = ()
# The most of one batch that may come from outside every focus segment, 0 to 1 (sources.yaml
# `role_focus.bot_other_share`). 1.0, the default, sets no limit.
DEFAULT_BOT_OTHER_SHARE = 1.0


def bot_skip_families() -> frozenset:
    try:
        v = (config.load().get("role_focus") or {}).get("bot_skip_families")
    except Exception:               # noqa: BLE001 - a bad config must not stop the bot
        v = None
    if not isinstance(v, (list, tuple)):
        return frozenset(DEFAULT_BOT_SKIP_FAMILIES)
    return frozenset(str(x).strip() for x in v if str(x).strip() in score.FAMILY_LABEL)


DEFAULT_OUTREACH_HOLD_HOURS = 0.0


def outreach_hold_hours() -> float:
    try:
        v = (config.load().get("role_focus") or {}).get("outreach_hold_hours")
        return min(336.0, max(0.0, float(v))) if v is not None else DEFAULT_OUTREACH_HOLD_HOURS
    except Exception:               # noqa: BLE001
        return DEFAULT_OUTREACH_HOLD_HOURS


def bot_other_share() -> float:
    try:
        v = (config.load().get("role_focus") or {}).get("bot_other_share")
        return min(1.0, max(0.0, float(v))) if v is not None else DEFAULT_BOT_OTHER_SHARE
    except Exception:               # noqa: BLE001
        return DEFAULT_BOT_OTHER_SHARE


DEFAULT_BOT_FAMILY_SHARE = 0.5
DEFAULT_BOT_FINANCE_SHARE = 0.7


def _share(key: str, default: float) -> float:
    try:
        v = (config.load().get("role_focus") or {}).get(key)
        return min(1.0, max(0.0, float(v))) if v is not None else default
    except Exception:               # noqa: BLE001
        return default


DEFAULT_BOT_PREFER_DAYS = 30


def bot_prefer_days() -> int:
    """Postings newer than this many days are taken before older ones. A preference, never a bar: older postings still
    fill a batch. The Bot tab's "Prefer newer than" box overrides it for one run (apply batch --prefer-days)."""
    try:
        v = (config.load().get("role_focus") or {}).get("bot_prefer_days")
        return max(0, int(v)) if v is not None else DEFAULT_BOT_PREFER_DAYS
    except Exception:               # noqa: BLE001
        return DEFAULT_BOT_PREFER_DAYS


# The oldest posting the apply bot takes, in days since the employer posted it (since it was first seen where the
# board gives no date).
DEFAULT_BOT_MAX_AGE_DAYS = 0


def bot_max_age_days() -> int:
    try:
        v = (config.load().get("role_focus") or {}).get("bot_max_age_days")
        return max(0, int(v)) if v is not None else DEFAULT_BOT_MAX_AGE_DAYS
    except Exception:               # noqa: BLE001 - a bad config must not stop the bot
        return DEFAULT_BOT_MAX_AGE_DAYS


def too_old(row, days: int | None = None, now: float | None = None) -> bool:
    """Whether a posting is older than the bot's limit. A row with no date at all is not."""
    days = bot_max_age_days() if days is None else days
    born = _get(row, "posted_at") or _get(row, "first_seen")
    return bool(days and born and (now or time.time()) - born > days * 86400)


# The bot's own order: age is a small boost, never a partition and never a penalty. A posting this many days old or
# newer is multiplied by the boost beside it (the largest that applies).
DEFAULT_BOT_FRESH_BOOST = {7: 1.10, 30: 1.05}
# A posting whose title or description states intern, co-op, new grad or entry level (score.says_entry_level).
DEFAULT_BOT_LEVEL_BOOST = 1.05


def bot_fresh_boost(prefer_days: int | None = None) -> dict:
    """{days: multiplier}. `prefer_days` (the Bot tab's "Prefer newer than", apply batch --prefer-days) replaces the
    widest window's days; 0 turns the age boost off for that run."""
    out = dict(DEFAULT_BOT_FRESH_BOOST)
    try:
        v = (config.load().get("role_focus") or {}).get("bot_fresh_boost")
        if isinstance(v, dict) and v:
            out = {int(k): min(2.0, max(1.0, float(x))) for k, x in v.items()}
    except Exception:               # noqa: BLE001
        pass
    if prefer_days is not None:
        if int(prefer_days) <= 0:
            return {}
        widest = max(out) if out else None
        if widest is not None:
            boost = out.pop(widest)
            out = {d: b for d, b in out.items() if d < int(prefer_days)}
            out[int(prefer_days)] = boost
    return out


def bot_level_boost() -> float:
    try:
        v = (config.load().get("role_focus") or {}).get("bot_level_boost")
        return min(2.0, max(1.0, float(v))) if v is not None else DEFAULT_BOT_LEVEL_BOOST
    except Exception:               # noqa: BLE001
        return DEFAULT_BOT_LEVEL_BOOST


def bot_family_share() -> float:
    """The most one role family may take of a batch. The next 200 postings in rank order were 51 percent software, 30
    percent security, 8 percent infrastructure, 7 percent AI/ML and 4 percent data."""
    return _share("bot_family_share", DEFAULT_BOT_FAMILY_SHARE)


def bot_finance_share() -> float:
    """The most that banks, fintechs, crypto firms and trading firms may take of a batch: they were 14 percent of the
    pool and 80 percent of its top 50."""
    return _share("bot_finance_share", DEFAULT_BOT_FINANCE_SHARE)


def family(row) -> str:
    """The posting's role family, read as segments() reads it (title, then the head of the JD)."""
    return _family(_get(row, "title") or "", (_get(row, "description") or "")[:8000])


def boosts() -> dict:
    """Multiplier per segment, from sources.yaml when it says so."""
    global _boost
    if _boost is None:
        b = dict(DEFAULT_BOOST)
        try:
            override = (config.load().get("role_focus") or {}).get("boost") or {}
            b.update({k: float(v) for k, v in override.items() if k in DEFAULT_BOOST})
        except Exception:           # noqa: BLE001 - a bad config must not stop ranking
            pass
        _boost = b
    return _boost


def _finance_names() -> set:
    global _finance
    if _finance is None:
        try:
            _finance = config.finance_names()
        except Exception:           # noqa: BLE001
            _finance = set()
    return _finance


_robotics: set | None = None


def is_robotics_company(row) -> bool:
    """A robotics or autonomy company: registry `sector: robotics`."""
    global _robotics
    if _robotics is None:
        try:
            _robotics = config.robotics_names()
        except Exception:           # noqa: BLE001
            _robotics = set()
    company = _get(row, "company") or ""
    return (norm_company(company) in _robotics
            or norm_company(_BOARD_SUFFIX.sub("", company)) in _robotics)


def _get(row, key: str):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def is_finance(row) -> bool:
    """A bank, fintech or crypto firm: registry `sector: finance|fintech`, or tier X."""
    tiers = [t.strip() for t in (_get(row, "tier") or "").split(",")]
    if "X" in tiers:
        return True
    company = _get(row, "company") or ""
    names = _finance_names()
    return (norm_company(company) in names
            or norm_company(_BOARD_SUFFIX.sub("", company)) in names)


@functools.lru_cache(maxsize=20000)
def _family(title: str, desc_head: str) -> str:
    return score.role_family(title, desc_head)


def segments(row) -> list[str]:
    """The focus segments a posting belongs to, in DEFAULT_BOOST order."""
    title = _get(row, "title") or ""
    # role_family reads the JD only to tell guarding work from cyber work on
    # a title with no tell either way, and only its first 8,000 characters.
    family = _family(title, (_get(row, "description") or "")[:8000])
    out = []
    if is_finance(row):
        if family == "security":
            out.append("fin_security")
        elif family in ("swe", "infra") and not _CLIENT_SIDE.search(title):
            out.append("fin_backend")
    if area.is_local(_get(row, "location"), _get(row, "url")):
        out.append("local")
    tiers = [t.strip() for t in (_get(row, "tier") or "").split(",")]
    if "F" in tiers:
        out.append("defense")
    return out


def boost(row) -> float:
    """The largest multiplier among the posting's segments; 1.0 for none."""
    b = boosts()
    return max((b.get(s, 1.0) for s in segments(row)), default=1.0)
