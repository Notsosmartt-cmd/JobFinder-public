"""Salary answers from data: the posting's own pay range, or a banked range
from similar postings."""
from __future__ import annotations

import html
import json
import re
import statistics
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BANK_PATH = ROOT / "answer_bank" / "pay_bank.json"
HOURS_PER_YEAR = 2080
MIN_SAMPLE = 8          # fewer postings than this for a state: use the U.S. figure

_NUM = r"(\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+(?:\.\d+)?)\s?([kK])?"
_RANGE = re.compile(
    r"\$\s?" + _NUM + r"\s*(?:usd)?\s*(?:/\s*(?:hr|hour|yr|year))?\s*(?:-|–|—|to|and)\s*(?:usd\s*)?\$?\s?" + _NUM
    + r"(\s*(?:usd)?\s*(?:/|per|an|a)?\s*(?:hour|hr|year|yr|annum|annually|annual))?", re.I)
_PAY_WORDS = re.compile(r"salary|pay|compensation|base|range|wage|hourly|annual|rate|earn|ote\b", re.I)
# Not pay: funding rounds and company size.
_NOT_PAY = re.compile(r"rais(ed|ing)|funding|valuation|series [a-f]\b|revenue|billion|million|\bmm\b|\baum\b"
                      r"|assets under|investors?|backed by", re.I)
_FOREIGN_MONEY = re.compile(r"^\s*(cad|aud|nzd|sgd|hkd|eur|gbp|chf|mxn|inr)\b|^\s*(canadian|australian)", re.I)
_TAGS = re.compile(r"<[^>]+>")


def _amount(num: str, k: str | None) -> float:
    v = float(num.replace(",", ""))
    return v * 1000 if k else v


def plain(text: str) -> str:
    return re.sub(r"\s+", " ", _TAGS.sub(" ", html.unescape(html.unescape(text or ""))))


def posted_range(text: str) -> dict | None:
    """The first plausible pay range in a job description:
    {"lo", "hi", "unit": "year"|"hour"}, or None."""
    t = plain(text)
    for m in _RANGE.finditer(t):
        lo, hi = _amount(m.group(1), m.group(2)), _amount(m.group(3), m.group(4))
        if m.group(2) and not m.group(4) and hi < 1000:       # "$120K - 150K" style is handled; "$120K-150" is not
            hi *= 1000
        if hi < lo:
            continue
        # "...in California, Colorado, Illinois, New York, and Washington is
        # between: $X - $Y" puts the pay words a long way before the range.
        before = t[max(0, m.start() - 250):m.start()]
        around = before + t[m.end():m.end() + 40]
        if _NOT_PAY.search(t[max(0, m.start() - 60):m.end() + 25]) or not _PAY_WORDS.search(around):
            continue
        if _FOREIGN_MONEY.search(t[m.end():m.end() + 12]) or re.search(r"\b(ca|au|sg|nz|hk)\$\s*$|c\$\s*$",
                                                                         t[max(0, m.start() - 3):m.start() + 1], re.I):
            continue
        unit_txt = (m.group(5) or "") + t[m.end():m.end() + 25]
        hourly = re.search(r"hour|\bhr\b|/hr", unit_txt + t[m.start():m.end()], re.I) or hi < 300
        if hourly:
            if not (12 <= lo <= 250 and 12 <= hi <= 300):
                continue
            return {"lo": lo, "hi": hi, "unit": "hour"}
        if 30_000 <= lo <= 600_000 and 30_000 <= hi <= 900_000 and hi <= lo * 4:
            return {"lo": lo, "hi": hi, "unit": "year"}
    return None


# ---------------------------------------------------------------------------
# where and what
# ---------------------------------------------------------------------------

def state_of(location: str | None) -> str | None:
    from .answers import US_STATES
    loc = location or ""
    codes = set(US_STATES.values())
    for m in re.finditer(r"(?:^|,|\s-\s|\()\s*([A-Z]{2})\b(?!\w)", loc):
        if m.group(1) in codes:
            return m.group(1)
    low = loc.lower()
    for name in sorted(US_STATES, key=len, reverse=True):     # "west virginia" before "virginia"
        if re.search(rf"\b{re.escape(name)}\b", low):
            return US_STATES[name]
    for rx, st in _CITIES:
        if rx.search(low):
            return st
    return None


# Locations written without a state ("San Francisco", "New York").
_CITIES = [(re.compile(p), s) for p, s in (
    (r"\b(nyc|new york( city)?|manhattan|brooklyn)\b", "NY"),
    (r"\b(sf|san francisco|bay area|silicon valley|san jose|palo alto|mountain view|sunnyvale|menlo park"
     r"|los angeles|san diego|irvine|santa clara|redwood city|oakland)\b", "CA"),
    (r"\b(seattle|bellevue|redmond)\b", "WA"), (r"\b(austin|dallas|houston|san antonio)\b", "TX"),
    (r"\b(boston|cambridge)\b", "MA"), (r"\bchicago\b", "IL"), (r"\b(denver|boulder)\b", "CO"),
    (r"\b(washington,? d\.?c\.?|d\.c\.)\b", "DC"), (r"\b(atlanta)\b", "GA"), (r"\b(miami)\b", "FL"),
    (r"\b(philadelphia|pittsburgh)\b", "PA"), (r"\b(mclean|arlington|reston|herndon|norfolk|virginia beach)\b", "VA"))]


_INTERN = re.compile(r"\bintern(ship)?s?\b|\bco-?ops?\b", re.I)


def kind_of(title: str | None) -> str:
    return "intern" if _INTERN.search(title or "") else "full_time"


def is_entry(title: str | None) -> bool:
    from . import score
    t = title or ""
    if score.MULTI_LEVEL.search(t) or score.EXPLICIT_ENTRY.search(t):
        return True
    if score.SENIOR.search(t) or score.MID.search(t):
        return False
    return bool(score.EARLY_CAREER.search(t) or re.search(r"\b(i|1)\b\s*$|\bassociate\b", t, re.I))


# ---------------------------------------------------------------------------
# the bank
# ---------------------------------------------------------------------------

def _pct(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    k = (len(xs) - 1) * p
    f = int(k)
    return xs[f] + (xs[min(f + 1, len(xs) - 1)] - xs[f]) * (k - f)


def _skew(xs: list[float]) -> float:
    m, s = statistics.fmean(xs), statistics.pstdev(xs)
    return sum((x - m) ** 3 for x in xs) / len(xs) / s ** 3 if s else 0.0


def _trimmed(xs: list[float]) -> tuple[float, float, int]:
    """Mean and standard deviation after dropping outliers beyond the 1.5 x IQR fences. Posted pay is right-skewed, and
    a plain mean and SD would follow that tail."""
    q1, q3 = _pct(xs, .25), _pct(xs, .75)
    fence = 1.5 * (q3 - q1)
    kept = [x for x in xs if q1 - fence <= x <= q3 + fence] or xs
    return statistics.fmean(kept), statistics.pstdev(kept), len(kept)


def build_bank(store, days: int = 180, path: Path | None = None) -> dict:
    """Percentiles of posted-range midpoints for open U.S. entry-level
    technical postings first seen in the last `days`, per kind, family and state."""
    from . import score
    since = int((datetime.now(timezone.utc) - timedelta(days=days)).timestamp())    # first_seen is epoch seconds
    groups: dict[tuple, list[float]] = {}
    seen = used = 0
    rows = store.db.execute(
        "SELECT title, location, variant, description FROM jobs WHERE us = 1 AND gone_at IS NULL "
        "AND first_seen >= ? AND description IS NOT NULL", (since,))
    for r in rows:
        seen += 1
        title = r["title"] or ""
        if not is_entry(title) or not score.is_technical_title(title):
            continue
        rng = posted_range(r["description"])
        if not rng:
            continue
        kind = kind_of(title)
        unit = "hour" if kind == "intern" else "year"
        mid = (rng["lo"] + rng["hi"]) / 2
        if rng["unit"] != unit:                     # an intern paid by year, or a hire paid by hour
            mid = mid / HOURS_PER_YEAR if unit == "hour" else mid * HOURS_PER_YEAR
        used += 1
        width = (rng["hi"] - rng["lo"]) / ((rng["lo"] + rng["hi"]) / 2)
        fam, st = r["variant"] or "SWE", state_of(r["location"])
        for key in ((kind, fam, st), (kind, fam, "US"), (kind, "ALL", st), (kind, "ALL", "US")):
            if key[2]:
                groups.setdefault(key, []).append((mid, width))
    bands = {}
    for (kind, fam, st), pairs in sorted(groups.items()):
        if len(pairs) < 3:
            continue
        xs = [m for m, _ in pairs]
        rnd = 1 if kind == "intern" else 1000
        mean, sd, kept = _trimmed(xs)
        bands[f"{kind}|{fam}|{st}"] = {
            "n": len(xs), "unit": "hour" if kind == "intern" else "year",
            **{k: round(_pct(xs, p) / rnd) * rnd for k, p in (("p25", .25), ("p50", .5), ("p75", .75))},
            # Center: the trimmed mean of posted midpoints. Spread across
            # postings (sd) is how much employers differ; the typical posted
            # range width (as a share of its midpoint) is the spread inside one
            # job's band, which is what a pick for a single job uses.
            "mean": round(mean / rnd) * rnd, "sd": round(sd / rnd) * rnd if rnd > 1 else round(sd, 1),
            "width": round(statistics.median(w for _, w in pairs), 3),
            "trimmed_n": kept, "skew": round(_skew(xs), 2)}
    bank = {"built": datetime.now(timezone.utc).isoformat(timespec="seconds"), "days": days,
            "postings_read": seen, "postings_used": used, "bands": bands}
    (path or BANK_PATH).write_text(json.dumps(bank, indent=1), encoding="utf-8")
    return bank


_BANK_CACHE: dict = {}


def load_bank(path: Path | None = None) -> dict:
    p = path or BANK_PATH
    if p not in _BANK_CACHE:
        _BANK_CACHE[p] = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {"bands": {}}
    return _BANK_CACHE[p]


def band_for(job: dict, bank: dict | None = None) -> tuple[dict, str] | None:
    """The banked band for a posting: its state if the sample is big enough,
    else the U.S. figure for its family, else for all families."""
    bands = (bank or load_bank())["bands"]
    kind, fam = kind_of(job.get("title")), job.get("variant") or "SWE"
    st = "US" if job.get("remote") else (state_of(job.get("location")) or "US")
    for f, s in ((fam, st), (fam, "US"), ("ALL", st), ("ALL", "US")):
        b = bands.get(f"{kind}|{f}|{s}")
        if b and (b["n"] >= MIN_SAMPLE or s == "US"):
            return b, f"{b['n']} entry-level {'' if f == 'ALL' else f + ' '}{kind.replace('_', '-')} postings in {s}"
    return None


# ---------------------------------------------------------------------------
# the answer
# ---------------------------------------------------------------------------

def _money_option(o: str) -> str:
    t = re.sub(r"(?<=\d),(?=\d{3})", "", o)
    return re.sub(r"(\d+(?:\.\d+)?)\s?[kK]\b", lambda m: f"{float(m.group(1)) * 1000:g}", t)


# Pay in one unit, as a share of a year's pay. 2,080 hours = 40 h x 52 weeks.
PER_YEAR = {"year": 1, "month": 12, "hour": HOURS_PER_YEAR}
_STEP = {"year": 1000, "month": 100, "hour": 0.5}
_SUFFIX = {"year": "", "month": " per month", "hour": " per hour"}
DEFAULT_SD = 0.5


def _convert(v: float, unit: str, to: str) -> float:
    return v * PER_YEAR[unit] / PER_YEAR[to]


def _round(v: float, unit: str) -> float:
    """To the nearest $1,000 a year, $100 a month or $0.50 an hour, halves up."""
    return int(v / _STEP[unit] + 0.5) * _STEP[unit]


def _fmt(v: float, unit: str) -> str:
    return f"${v:,.0f}" if unit != "hour" else f"${v:,.2f}".replace(".00", "")


def wanted_unit(label: str, opts=(), have: str = "year") -> str:
    """The pay unit a question asks for: its words first ("hourly rate",
    "per month", "annual"), then what its options look like ("$20-25/hr",
    "60,000 to 70,000"), else the unit the figure already has."""
    if re.search(r"hourly|per hour|an hour|/\s*h(ou)?r\b|hour(ly)? rate|\bper hr\b", label, re.I):
        return "hour"
    if re.search(r"monthly|per month|a month|/\s*mo(nth)?\b", label, re.I):
        return "month"
    if re.search(r"annual|per year|yearly|/\s*yr\b|per annum|a year|\bsalary\b", label, re.I) and not opts:
        return "year" if have != "hour" or re.search(r"annual|per year|yearly|per annum", label, re.I) else have
    if opts:
        text = " ".join(opts)
        if re.search(r"/\s*h(ou)?r\b|per hour|hourly|an hour", text, re.I):
            return "hour"
        nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", _money_option(text))]
        if nums and max(nums) < 300:
            return "hour"
        if nums and min(n for n in nums if n > 0) >= 1000 and max(nums) < 30000:
            return "month"
        if nums and max(nums) >= 30000:
            return "year"
    return have


def salary_answer(q: dict, job: dict | None, bank: dict | None = None, sd: float | None = None) -> dict | None:
    """A form answer for an expected-pay question, or None when neither the
    posting nor the bank gives a figure (the caller then asks).

    The figure is a center plus `sd` standard deviations (preferences.salary_sd,
    default +0.5):
    - posting with a range: the center is its midpoint and one SD is a quarter
      of its width (the range read as the middle 95%, +/- 2 SD); the pick is
      kept inside the range;
    - no range: the banked postings' mean and SD with outliers trimmed.
    The unit follows the question (hourly, monthly or annual), converted at
    2,080 hours a year."""
    from .answers import _plain_yes_no, pick_number_option
    job = job or {}
    z = DEFAULT_SD if sd is None else float(sd)
    label, opts = q.get("label") or "", q.get("options") or []
    # Asked in another currency ("expected annual salary (GBP, Gross Amount)"): every figure here is USD.
    if re.search(r"\b(gbp|eur|cad|aud|sgd|hkd|inr|chf|jpy)\b|[£€¥]|pounds|euros", label, re.I):
        return None
    rng = posted_range(job.get("description") or "")
    if rng:
        lo, hi, unit = rng["lo"], rng["hi"], rng["unit"]
        center, sigma = (lo + hi) / 2, (hi - lo) / 4
        how = (f"posted range {_fmt(lo, unit)}-{_fmt(hi, unit)}{_SUFFIX[unit]}: midpoint {_fmt(center, unit)}, "
               f"1 SD = a quarter of the range ({_fmt(sigma, unit)})")
    else:
        found = band_for(job, bank)
        if not found:
            return None
        b, source = found
        unit = b["unit"]
        # The job's own band, estimated: the banked center, and a typical
        # posted range (median width) around it, read as +/- 2 SD like a real one.
        center = b.get("mean", b["p50"])
        width = b.get("width", 0.32)
        sigma = center * width / 4
        lo, hi = center - 2 * sigma, center + 2 * sigma
        how = (f"{source}, outliers trimmed: mean {_fmt(center, unit)}{_SUFFIX[unit]}; a typical posted range is "
               f"{width:.0%} of its midpoint, so the estimated band is {_fmt(lo, unit)}-{_fmt(hi, unit)} "
               f"and 1 SD = {_fmt(sigma, unit)}")
    to = wanted_unit(label, opts, unit)
    if to != unit:
        center, sigma, lo, hi = (_convert(v, unit, to) for v in (center, sigma, lo, hi))
        how += f"; converted to {to}ly pay at {HOURS_PER_YEAR:,} hours a year" if "hour" in (to, unit) \
            else f"; converted to {to}ly pay"
        unit = to
    clamp = lambda v: min(max(v, lo), hi)  # noqa: E731
    pick = clamp(center + z * sigma)
    minimum = re.search(r"\bminimum\b|\blowest\b|at least|walk away", label, re.I)
    target = clamp(pick - sigma) if minimum else pick
    target = _round(target, unit)
    why = f"From the {how}; {'minimum = pick - 1 SD' if minimum else f'pick = center {z:+g} SD'} = " \
          f"{_fmt(target, unit)}{_SUFFIX[unit]}."
    if opts and _plain_yes_no(opts):
        # "Do you accept the listed salary range?" / "...comfortable with the salary outlined?"
        if rng and re.search(r"listed|posted|outlined|stated|above|this (salary|range|pay)|the range", label, re.I):
            yes = [o for o in opts if re.match(r"\s*yes\b", o, re.I)]
            return {"action": "choose", "value": yes[0], "why": why} if yes else None
        return None
    if opts:
        # A figure on a bucket edge ($110,000 in "100,000 to 110,000" and
        # "110,000 to 120,000") takes the bucket it starts.
        money = [_money_option(o) for o in opts]
        opt = pick_number_option(target + _STEP[unit] / 1000, money)
        if opt is None:
            return None
        return {"action": "choose", "value": opts[money.index(opt)], "why": why}
    if q.get("kind") == "number" or re.search(r"numbers? only|numeric|digits only|no (symbols|commas)"
                                              r"|without (symbols|commas|\$)", label, re.I):
        return {"action": "fill", "value": f"{target:.0f}" if unit != "hour" else f"{target:g}", "why": why}
    if re.search(r"\brange\b", label, re.I) and not minimum:         # "Desired salary range"
        a, b2 = _round(clamp(pick - sigma / 2), unit), _round(clamp(pick + sigma / 2), unit)
        if a < b2:
            return {"action": "fill", "value": f"{_fmt(a, unit)}-{_fmt(b2, unit)}{_SUFFIX[unit]}", "why": why}
    return {"action": "fill", "value": f"{_fmt(target, unit)}{_SUFFIX[unit]}", "why": why}
