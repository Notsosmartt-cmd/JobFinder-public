"""Lever's Current location box (jobs.lever.co/<company>/<id>/apply).

The box is a search: Lever's retrieveLocations.js opens a list of places as you type and, when the box loses focus
while that list is open, empties the box and its hidden `#selected-location`. Only a press on one of the list's rows
(`.dropdown-location`) fills `selectedLocation`, which is what the form sends. Typed text with no pick looked held
until the Submit click took the focus, then the box was empty and the browser's required-field check stopped Submit."""
from __future__ import annotations

import re

BOX = "input.location-input[data-qa=location-input], input#location-input"
SELECTED = "#selected-location"
ROWS = ".dropdown-location"

_ABBR = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
         "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
         "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
         "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
         "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
         "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
         "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
         "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas",
         "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
         "WI": "Wisconsin", "WY": "Wyoming"}


def _split(value: str) -> tuple[str, str]:
    parts = [p.strip() for p in str(value or "").split(",") if p.strip()]
    city = parts[0] if parts else ""
    st = parts[1] if len(parts) > 1 else ""
    return city, _ABBR.get(st.upper(), st)


def best_row(rows: list[str], city: str, state: str) -> int | None:
    """The row that names the city and its state (whole words: "West Virginia" is not Virginia), else the only row
    that names the city."""
    def has(text: str, words: str) -> bool:
        return bool(words) and re.search(r"(?<![a-z])" + re.escape(words.lower()) + r"(?![a-z])", text.lower()) is not None
    abbr = next((a for a, n in _ABBR.items() if n.lower() == state.lower()), "")

    def state_ok(text: str) -> bool:
        # Lever writes "Richmond, VA, USA"; others spell the state out
        if not state:
            return True
        rest = re.sub(r"(?i)\bwest\s+virginia\b", " ", text) if state.lower() == "virginia" else text
        return has(rest, state) or bool(abbr and re.search(r"(?<![A-Za-z])" + abbr + r"(?![A-Za-z])", rest))
    named = [i for i, t in enumerate(rows) if has(t, city)]
    both = [i for i in named if state_ok(rows[i])]
    if both:
        return both[0]
    return named[0] if len(named) == 1 and not state else None


def pick_location(page, value: str, log=print) -> bool | None:
    """None when the page has no Lever location box or it already holds a pick; True once a row is picked and
    `#selected-location` holds it; False when no row named the place."""
    try:
        box = page.locator(BOX).first
        if not page.locator(BOX).count() or not box.is_visible():
            return None
        if (page.locator(SELECTED).first.input_value() or "").strip():
            return None
    except Exception:  # noqa: BLE001 - not a Lever form
        return None
    city, state = _split(value)
    if not city:
        return False
    try:
        box.click()
        box.fill("")
        box.press_sequentially(city, delay=60)
        rows: list[str] = []
        for _ in range(16):                      # the places come from Lever's server, half a second after the last key
            page.wait_for_timeout(500)
            rows = [t.strip() for t in page.locator(ROWS).all_inner_texts() if t.strip()]
            if rows:
                break
        i = best_row(rows, city, state)
        if i is None:
            log(f"   location: no suggestion named {city}, {state} ({'; '.join(rows[:4]) or 'none shown'})")
            return False
        page.locator(ROWS).nth(i).click()
        page.wait_for_timeout(300)
        if (page.locator(SELECTED).first.input_value() or "").strip():
            log(f"   location: picked '{rows[i]}' from Lever's suggestions")
            return True
        log(f"   location: '{rows[i]}' was pressed but Lever kept no pick")
        return False
    except Exception as e:  # noqa: BLE001 - the stuck-field trace names it after Submit
        log(f"   location: Lever's search did not answer ({type(e).__name__})")
        return False
