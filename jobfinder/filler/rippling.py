"""Rippling's application form (ats.rippling.com): its Location box."""
from __future__ import annotations

import re

BOX = '[data-testid="location"] input'
PLACE_ID = 'input[data-input="externalPlaceId"]'
ROWS = '[role=option]'


def is_form(page) -> bool:
    try:
        return "rippling.com" in (page.url or "")
    except Exception:  # noqa: BLE001
        return False


def _picked(page) -> bool:
    try:
        ids = page.locator(PLACE_ID)
        return ids.count() > 0 and bool((ids.first.input_value() or "").strip())
    except Exception:  # noqa: BLE001
        return False


def pick_location(page, value: str, log=print) -> bool | None:
    """None when the page has no Rippling location box or it already holds a pick; True once a row is picked; False
    when no row named the place."""
    from .lever import _split, best_row
    try:
        box = page.locator(BOX).first
        if not page.locator(BOX).count() or not box.is_visible() or _picked(page):
            return None
    except Exception:  # noqa: BLE001
        return None
    city, state = _split(value)
    if not city:
        return False
    try:
        box.click(timeout=5000)
        box.fill("", timeout=5000)
        box.press_sequentially(city, delay=60, timeout=15000)
        rows: list[str] = []
        for _ in range(16):                          # the places come from the site's server after the last key
            page.wait_for_timeout(500)
            loc = page.locator(ROWS)
            rows = [loc.nth(i).inner_text().strip() for i in range(loc.count()) if loc.nth(i).is_visible()]
            if rows:
                break
        i = best_row(rows, city, state)
        if i is None:
            log(f"   location: no suggestion named {city}, {state} ({'; '.join(rows[:4]) or 'none shown'})")
            return False
        page.locator(ROWS).filter(has_text=re.compile("^" + re.escape(rows[i]) + "$")).first.click(timeout=5000)
        page.wait_for_timeout(500)
        if _picked(page):
            log(f"   location: picked '{rows[i]}' from Rippling's suggestions")
            return True
        log(f"   location: '{rows[i]}' was pressed but Rippling kept no pick")
        return False
    except Exception as e:  # noqa: BLE001 - the stuck-field trace names it after Submit
        log(f"   location: Rippling's search did not answer ({type(e).__name__})")
        return False


PHONE = '[data-testid="phone_number"] input, input[data-input="phone_number"]'
CODE_BOX = '[data-testid="phone_number"] [role=combobox], [data-testid="country_code"] [role=combobox]'


def fix_phone(page, phone: str, log=print) -> bool | None:
    """Rippling's own resume parse writes an empty phone number into the form after each upload. When the box is empty:
    the country code (+1, United States) is picked first, then the number is typed key by key. None when there is no
    such box or it already holds a number; True once it holds one."""
    digits = re.sub(r"\D", "", phone or "")
    if not digits:
        return None
    try:
        box = page.locator(PHONE).first
        if not page.locator(PHONE).count() or not box.is_visible():
            return None
        if re.sub(r"\D", "", box.input_value() or ""):
            return None
        code = page.locator(CODE_BOX).first
        if page.locator(CODE_BOX).count() and code.is_visible() and "+1" not in (code.inner_text(timeout=1000) or ""):
            code.click(timeout=5000)
            try:
                code.locator("input").first.fill("United States", timeout=3000)
            except Exception:  # noqa: BLE001 - a list with no search box
                pass
            page.wait_for_timeout(600)
            row = page.locator(ROWS).filter(has_text=re.compile(r"\+1\b.*United States|United States.*\+1\b")).first
            if row.count():
                row.click(timeout=5000)
            else:
                page.keyboard.press("Escape")
        box.click(timeout=5000)
        box.press_sequentially(digits[-10:], delay=40, timeout=15000)
        page.wait_for_timeout(300)
        ok = bool(re.sub(r"\D", "", box.input_value() or ""))
        log("   phone: typed again after Rippling's resume parse emptied it" if ok
            else "   phone: Rippling's box would not keep the number")
        return ok
    except Exception as e:  # noqa: BLE001 - the stuck-field trace names it at Submit
        log(f"   phone: Rippling's box could not be filled ({type(e).__name__})")
        return False
