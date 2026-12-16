"""Is a posting in the home area set in settings.yaml (`local_area`)? Backs the local tab, filter and boost.

Boards write places many ways ("Columbus, OH", "US-OH-Columbus", "Columbus, Ohio, United States"), and many city names
exist in several states, so a city counts only with its state beside it. A name in `regions` needs no state. A posting
with no location is judged by the place in its Workday address.
"""
from __future__ import annotations

import functools
import re

from . import settings


def name() -> str:
    return str(settings.get("local_area.name", "Local"))


def enabled() -> bool:
    return bool(settings.get("local_area.cities") or settings.get("local_area.regions"))


@functools.lru_cache(maxsize=8)
def _patterns(cities: tuple, regions: tuple, state: str, state_name: str):
    def words(items):
        return "|".join(re.escape(i) for i in items) or r"(?!)"
    marks = [rf"(?<![A-Za-z]){state[0]}[{state[1:].upper()}{state[1:].lower()}](?![A-Za-z])"] if len(state) == 2 else []
    if state_name:
        marks.append(rf"(?i:(?<!west ){re.escape(state_name)})")
    slugs = "|".join(re.escape(c.replace(" ", "-")) for c in cities) or r"(?!)"
    return (re.compile(rf"(?<![a-z])(?:{words(cities)})(?![a-z])", re.I),
            re.compile(rf"(?<![a-z])(?:{words(regions)})(?![a-z])", re.I),
            re.compile("|".join(marks) or r"(?!)"),
            re.compile(rf"/job/(?:{slugs})(?:%2C|-|_)", re.I),
            re.compile(rf"(?:-|%2C-)(?:{state or '(?!)'}|{re.escape(state_name[:4]) if state_name else '(?!)'})(?:-|/|$)", re.I))


def is_local(location: str | None, url: str | None = None) -> int:
    """1 when the posting is in the home area, else 0 (an int, for SQLite)."""
    if not enabled():
        return 0
    place, region, state, slug_place, slug_state = _patterns(
        tuple(settings.get("local_area.cities", [])), tuple(settings.get("local_area.regions", [])),
        str(settings.get("local_area.state", "")), str(settings.get("local_area.state_name", "")))
    loc = location or ""
    if loc.strip():
        if region.search(loc):
            return 1
        return int(bool(place.search(loc) and state.search(loc)))
    u = url or ""
    return int(bool(slug_place.search(u) and slug_state.search(u)))
