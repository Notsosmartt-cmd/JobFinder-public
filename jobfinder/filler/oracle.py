"""Oracle Recruiting Cloud's candidate site."""
from __future__ import annotations

import re
import time

from . import waits

CODE_SCREEN = ".apply-flow-pin-code-required, input.pin-code-input__input, input[id^='pin-code-']"
# The newer "email or phone" step draws the box as communication-channel__email-control; with only the older selectors
# it was never seen as the email step and the run looped on it for 20 minutes.
EMAIL_BOX = ('input[name="primary-email"], quick-email-verification-form input[type=email], '
             'input.communication-channel__email-control, input[id^="primary-email"]')
CODE_WRONG = re.compile(r"code isn.?t valid|enter a valid code|invalid code", re.I)
LOCKED = re.compile(r"maximum number of attempts|try again in \d+ minutes", re.I)
NOT_SUBMITTED = re.compile(r"couldn.?t be submitted", re.I)
CODE_SUBJECT = r"confirm your identity|verification code|verify your (email|identity)"


# Systems that draw an "apply-now-button" of their own: UKG's is a web component with that class, so its postings were
# treated as Oracle's, opened at ".../OpportunityDetail/apply/email" (404) and closed as gone.
NOT_ORACLE = re.compile(r"//[^/]*(?:ultipro\.com|ukg\.net)/", re.I)


def is_oracle(page_or_url) -> bool:
    url = page_or_url if isinstance(page_or_url, str) else (page_or_url.url or "")
    if "CandidateExperience" in url or "oraclecloud.com" in url:
        return True
    if isinstance(page_or_url, str) or NOT_ORACLE.search(url):
        return False
    try:
        return page_or_url.locator("apply-flow-block, quick-email-verification-form, button.apply-now-button").count() > 0
    except Exception:  # noqa: BLE001
        return False


def email_url(url: str) -> str:
    """The email step itself: clicking Apply sometimes does nothing, and the
    bare /apply is a 404."""
    base = re.sub(r"/apply(/.*)?$", "", url.split("?")[0].rstrip("/"))
    return base + "/apply/email"


def _shown(page, sel: str):
    loc = page.locator(sel)
    for i in range(loc.count()):
        if loc.nth(i).is_visible():
            return loc.nth(i)
    return None


def _subtitle(tile) -> str:
    """The second line of a profile entry's tile: the school or the employer."""
    try:
        sub = tile.locator(".apply-flow-profile-item-tile__summary-subtitle")
        return (sub.first.inner_text(timeout=1500) or "").strip() if sub.count() else ""
    except Exception:  # noqa: BLE001
        return ""


def _is_blank_unnamed(tile) -> bool:
    """An "Unnamed ..." entry with nothing under its name: the blank one the resume reader adds (an entry that is not
    called "Unnamed ..." is always named, and so is one that has a school or an employer under it)."""
    try:
        label = (tile.locator("[data-profile-item-tile]").first.get_attribute("aria-label", timeout=1500) or "").strip()
    except Exception:  # noqa: BLE001
        return False
    return label.startswith("Unnamed ") and not _subtitle(tile)


def _first_tile(page, sel: str, blank: bool | None = None):
    loc = page.locator(sel)
    for i in range(loc.count()):
        t = loc.nth(i)
        if not t.is_visible():
            continue
        if blank is None or _is_blank_unnamed(t) == blank:
            return t
    return None


TEALIUM_MODAL = "#__tealiumGDPRecModal"
_TEALIUM_SAVE = re.compile(r"^\s*(save|confirm|submit|reject|decline|continue without)", re.I)


def _decline_cookies(page) -> None:
    b = _shown(page, ".cookie-consent__button.decline, .cookie-consent-modal button:has-text('Decline')")
    if b:
        b.click()
    _decline_tealium(page)


def _decline_tealium(page) -> bool:
    """ti.com's consent prompt (Tealium) is drawn over the whole of Oracle's email step, so every click on the page
    timed out. It offers "Accept and continue" or "Manage preferences": the preferences are opened and saved as they
    stand (the optional kinds off). Never Accept."""
    try:
        modal = page.locator(TEALIUM_MODAL)
        if not modal.count() or not modal.first.is_visible():
            return False
        prefs = modal.locator("#pref_center, #advanced_consent_options, button:has-text('Manage preferences'), "
                              "a:has-text('Manage preferences')")
        if prefs.count():
            prefs.first.click(timeout=5000)
            page.wait_for_timeout(800)
        # ti.com draws the preferences as a second root outside the first (#__tealiumGDPRcpPrefs) whose controls are
        # divs: every optional kind left off, then "Save and close" (#preferences_prompt_submit). Never "Accept all"
        # (#accept) or "Agree and proceed" (#consent_prompt_submit).
        saved = page.locator("#__tealiumGDPRcpPrefs #preferences_prompt_submit")
        try:
            saved.first.wait_for(state="visible", timeout=5000)
        except Exception:  # noqa: BLE001
            pass
        if saved.count() and saved.first.is_visible():
            for tg in page.locator("#__tealiumGDPRcpPrefs input[type=checkbox]:checked").all():
                try:
                    if not tg.is_disabled():
                        tg.uncheck(timeout=2000, force=True)
                except Exception:  # noqa: BLE001
                    pass
            saved.first.click(timeout=5000)
            page.wait_for_timeout(800)
            return not modal.first.is_visible() and not page.locator("#__tealiumGDPRcpPrefs").first.is_visible()
        for el in modal.locator("button, a[role=button], input[type=button], input[type=submit]").all():
            text = (el.inner_text(timeout=1000) if el.evaluate("e => e.tagName") != "INPUT"
                    else el.get_attribute("value") or "").strip()
            if el.is_visible() and _TEALIUM_SAVE.search(text) and not re.search(r"accept|allow all", text, re.I):
                el.click(timeout=5000)
                page.wait_for_timeout(800)
                break
        return not modal.first.is_visible()
    except Exception:  # noqa: BLE001 - a prompt that cannot be read stays; the click that follows reports it
        return False


def _next(page) -> bool:
    from .workday import click
    b = _shown(page, 'button[type=submit].apply-flow-pagination__button, button[data-qa="applyFlowPaginationNextButton"]')
    if not b:
        return False
    click(page, b)
    return True


def code_screen(page) -> bool:
    return _shown(page, CODE_SCREEN) is not None


RETRY_WAIT_MS = 15000              # after a refused code, for this site's own code to arrive
_USED_CODES: set = set()          # codes typed in this process; never typed twice


def enter_code(page, store, since: float, log, company=None) -> str:
    """Read Oracle's emailed code from the mailbox and type it, once.
    "ok", "no_code" (none arrived), "wrong" or "locked"."""
    from .. import accounts
    from . import signin
    host = signin.host_of(page.url)
    key = f"oracle:{host.split('.')[0]}"
    refused: set = set()
    for attempt in range(2):
        code = signin.wait_for_code_any(min(since, time.time() - 120), senders=("oracle.com", "oraclecloud.com"),
                                        subject=CODE_SUBJECT, skip=_USED_CODES | refused)
        if not code:
            accounts.log_event(store, key, "owner_needed", "no Oracle code arrived", company, host)
            return "no_code"
        first = _shown(page, "input#pin-code-1, input.pin-code-input__input, input[autocomplete='one-time-code']")
        boxes = page.locator("input.pin-code-input__input, input[id^='pin-code-']")
        if boxes.count() >= len(code):
            for i, d in enumerate(code):                 # one digit per box
                boxes.nth(i).fill(d)
        elif first:
            first.click()
            page.keyboard.type(code, delay=60)           # the boxes move along by themselves
        else:
            return "no_code"
        verify = _shown(page, ".apply-flow-pin-code-required button[type=submit], "
                              "button.apply-flow-dialog__button--primary, form.pin-code-verification button[type=submit]")
        if verify:
            from .workday import click
            click(page, verify)
        else:
            page.keyboard.press("Enter")
        page.wait_for_timeout(3500)
        body = page.inner_text("body")[:6000]
        if LOCKED.search(body):
            accounts.log_event(store, key, "locked", "too many codes; 30 minutes", company, host)
            return "locked"
        if CODE_WRONG.search(body) or code_screen(page):
            accounts.log_event(store, key, "code_refused", "", company, host)
            # Two Oracle sites in flight: the newest code in the mailbox was the other site's, requested a moment
            # earlier. It is not marked used (the other site still needs it); this site's own code is the next one to
            # arrive. One more try only, the 30-minute lock being what a third wrong code risks.
            refused.add(code)
            if attempt == 0:
                page.wait_for_timeout(RETRY_WAIT_MS)
                continue
            return "wrong"
        break
    _USED_CODES.add(code)
    accounts.log_event(store, key, "code_entered", "", company, host)
    log(f"   entered the code {host} emailed")
    return "ok"


# Codes that never reach the mailbox.
_NO_CODE: dict = {"misses": 0, "at": 0.0}
CODE_HOLD_S = 20 * 60


def codes_held_back() -> int:
    """Minutes since the second code in a row failed to arrive, while no new code should be asked for; else 0."""
    if _NO_CODE.get("misses", 0) < 2 or time.time() - _NO_CODE.get("at", 0.0) > CODE_HOLD_S:
        return 0
    return max(1, int((time.time() - _NO_CODE["at"]) / 60))


def _code_step(page, store, since: float, owner, log, company=None) -> None:
    got = enter_code(page, store, since, log, company)
    if got == "no_code":
        fresh = time.time() - _NO_CODE.get("at", 0.0) <= CODE_HOLD_S
        _NO_CODE.update(misses=(_NO_CODE.get("misses", 0) + 1) if fresh else 1, at=time.time())
    elif got == "ok":
        _NO_CODE.update(misses=0, at=0.0)
    if got != "ok":
        owner("signin", {"no_code": "Oracle's code did not arrive; enter it yourself in this window.",
                         "wrong": "Oracle did not take the code; enter the newest one yourself (no retry, "
                                  "to avoid the 30-minute lock).",
                         "locked": "Oracle locked this address for 30 minutes after too many codes."}[got])


def _type_email(page, box, login: str, log=print) -> None:
    """The address into Oracle's email box."""
    from . import fields as F
    try:
        F._type_into(box, login)
        return
    except Exception as e:  # noqa: BLE001 - a Playwright timeout; tried once more another way
        log(f"   Oracle's email box would not take a click ({type(e).__name__}); focusing it and typing instead")
    _decline_cookies(page)
    try:
        box.scroll_into_view_if_needed(timeout=5000)
    except Exception:  # noqa: BLE001
        pass
    box.focus()
    page.keyboard.press("Control+a")
    page.keyboard.press("Delete")
    page.keyboard.type(login, delay=12)
    page.keyboard.press("Tab")


def sign_in(page, store, profile, owner, log, company=None) -> bool:
    """The email step, the identity questions and the emailed code, then "Use My Profile"."""
    from ..answers import get
    from . import fields as F
    from .run import captcha_visible, _settle
    _decline_cookies(page)
    # Wait for the step to show: the email box, the code screen, or the form itself.
    for _ in range(80):
        if _shown(page, EMAIL_BOX) or code_screen(page) or page.locator("apply-flow-block").count():
            break
        page.wait_for_timeout(750)
    box = _shown(page, EMAIL_BOX)
    tried = False
    if not box and code_screen(page):
        log("   Oracle remembered the address and asks for the emailed code straight away")
        _code_step(page, store, time.time() - 120, owner, log, company)
        tried = True
        _settle(page)
    if box and captcha_visible(page):
        owner("captcha", "Complete the check on Oracle's email step; the bot then continues.")
    if box:
        login = get(profile, "accounts.oracle_login") or get(profile, "identity.email")
        if not login:
            owner("signin", "Enter your email on this page (no identity.email set).")
            return False
        _type_email(page, box, login, log)
        tick = page.locator("#legal-disclaimer-checkbox")
        _decline_tealium(page)
        if tick.count() and not tick.first.is_checked() and get(profile, "acknowledgements.privacy_notice") == "acknowledge":
            drawn = _shown(page, "legal-disclaimer .apply-flow-input-checkbox__button, label[for='legal-disclaimer-checkbox']")
            if drawn:
                try:
                    drawn.click(position={"x": 4, "y": 4}, timeout=3000)
                except Exception:
                    # A redraw or the cookie overlay can take the click. Only
                    # retry the specific privacy checkbox, never a link in its label.
                    _decline_tealium(page)
                    if not tick.first.is_checked() and not _shown(page, "button.app-dialog__footer-button:has-text('Agree')"):
                        tick.first.evaluate("e => { if (!e.checked && !e.disabled) e.click() }")
            agree = _shown(page, "button.app-dialog__footer-button:has-text('Agree')")
            if agree:
                agree.click()
        if captcha_visible(page):
            owner("captcha", "Complete the CAPTCHA on Oracle's email step; the bot then continues.")
        held = codes_held_back()
        if held:
            # Pressing Next here asks Oracle for another code.
            owner("signin", f"Oracle's emailed codes are not arriving (two in a row did not come, the last {held} "
                            f"minute(s) ago); no new code is asked for until {CODE_HOLD_S // 60} minutes have passed. "
                            f"A later run tries this posting again.")
        since = time.time()
        _next(page)
        _settle(page)
        page.wait_for_timeout(2000)
        # "Confirm Your Identity" may ask the last name before the code.
        last = _shown(page, "input[name*='lastName' i], input[id^='lastName']")
        if last and not code_screen(page) and not page.locator("apply-flow-block").count():
            F._type_into(last, get(profile, "identity.last_name") or "")
            _next(page)
            page.wait_for_timeout(2500)
        if _shown(page, "input[name*='dateOfBirth' i], input[id*='dateOfBirth' i]") and not code_screen(page):
            owner("signin", "Oracle asks your date of birth to confirm it's you; enter it here.")
        if not code_screen(page) and not page.locator("apply-flow-block").count():
            page.wait_for_timeout(3000)               # the code screen can come up a moment after Next
        if code_screen(page):
            _code_step(page, store, since, owner, log, company)
            tried = True
        _settle(page)
    use = _shown(page, ".profile-selection-overlay__main button:has-text('Use My Profile'), "
                       "button:has-text('Use My Profile')")
    if use:
        use.click()
        _settle(page)
    manual = _shown(page, ".quick-apply-flow__manually--link, a:has-text('apply manually'), "
                          "button:has-text('Apply Manually')")
    if manual and not page.locator("apply-flow-block .input-row").count():
        manual.click()
        _settle(page)
    return tried


# Any "Unnamed ..." tile, not only one marked invalid: the mark comes only after a refused Submit, when the bot is on
# another page and the tiles are out of sight. A tile being edited (--active) or read-only is never touched, and
# neither is a named one.
UNNAMED_TILES = ("article.apply-flow-profile-item-tile:not(.apply-flow-profile-item-tile--readonly)"
                 ":has([data-profile-item-tile][aria-label^='Unnamed '])")


# A named entry the form marks as incomplete, not being edited and not read-only. Never a blank "Unnamed ..." entry:
# that one is deleted (drop_unnamed_entries), not opened and filled.
INVALID_TILES = ("article.apply-flow-profile-item-tile--invalid:not(.apply-flow-profile-item-tile--active)"
                 ":not(.apply-flow-profile-item-tile--readonly)")


NEXT_ISSUE_JS = r"""() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const b = [...document.querySelectorAll('button[aria-label], button')].find(e => vis(e) &&
    /^go to next issue$/i.test((e.getAttribute('aria-label') || e.innerText || '').trim()));
  if (!b) return null;
  b.click();
  return true;
}"""
POINTED_AT_JS = r"""() => {
  const a = document.activeElement;
  if (!a || a === document.body) return '';
  const row = a.closest('.input-row, [data-profile-item-tile], fieldset') || a.parentElement;
  const lab = row ? row.querySelector('label, legend, .input-row__label') : null;
  return ((lab && lab.innerText) || a.getAttribute('aria-label') || a.name || '').replace(/\s+/g, ' ').trim().slice(0, 90);
}"""


def go_to_next_issue(page, log) -> bool:
    try:
        if not page.evaluate(NEXT_ISSUE_JS):
            return False
        page.wait_for_timeout(1500)
        at = page.evaluate(POINTED_AT_JS)
        # Oracle sometimes focuses Edit without marking its tile invalid.
        # Only open the focused profile editor (never Edit email or a different tile).
        if at and at.lower() == "edit" and page.evaluate(r"""() => {
            const el = document.activeElement;
            if (!el || !el.matches('button.apply-flow-profile-item-tile__edit-item-icon')) return false;
            const tile = el.closest('article');
            if (!tile || tile.matches('.apply-flow-profile-item-tile--active,.apply-flow-profile-item-tile--readonly')
                || !/fields to fix:\s*[1-9]/i.test(tile.querySelector('[data-profile-item-tile]')?.getAttribute('aria-label') || ''))
                return false;
            el.click();
            return true;
        }"""):
            page.wait_for_timeout(1200)
            log("   opened Oracle's focused profile entry with outstanding fields")
    except Exception:  # noqa: BLE001 - the repair pass goes on as before
        return False
    log("   pressed Go to Next Issue" + (f"; the form points at: {at}" if at else ""))
    return True


def open_invalid_entry(page, log) -> bool:
    """Open the entry the form marks as incomplete, with the entry's own Edit button."""
    tile = _first_tile(page, INVALID_TILES, blank=False)
    if tile is None:
        return False
    try:
        name = (tile.locator("[data-profile-item-tile]").first.get_attribute("aria-label") or "").strip()
        tile.hover(timeout=3000)
        tile.locator("button.apply-flow-profile-item-tile__edit-item-icon").first.click(timeout=5000)
    except Exception:  # noqa: BLE001 - no Edit button on it: the guide is still asked, as before
        return False
    page.wait_for_timeout(1200)
    log(f"   opened the entry the form marks as incomplete ({name[:60]})")
    return True


def drop_unnamed_entries(page, log) -> int:
    gone = 0
    for _ in range(12):
        tile = _first_tile(page, UNNAMED_TILES, blank=True)
        if tile is None:
            break
        before = page.locator(UNNAMED_TILES).count()
        name = (tile.locator("[data-profile-item-tile]").first.get_attribute("aria-label") or "").strip()
        btn = tile.locator("button.apply-flow-profile-item-tile__delete-icon").first
        try:
            tile.hover(timeout=3000)
            btn.click(timeout=5000)
        except Exception:  # noqa: BLE001 - no Delete button: leave it to the repair pass
            break
        page.wait_for_timeout(800)
        # Some tenants ask to confirm the deletion.
        ok = _shown(page, ".oj-dialog button:has-text('Delete'), [role=dialog] button:has-text('Delete'), "
                          "[role=dialog] button:has-text('Yes')")
        if ok is not None:
            ok.click()
            page.wait_for_timeout(800)
        # The tile leaves when the site has deleted it, seconds later on a busy machine: one look after 800 ms read
        # four deletions as failed, so each pass removed one blank licence and said nothing.
        if not waits.until(page, lambda: page.locator(UNNAMED_TILES).count() < before, 8000, poll_ms=250):
            break                                     # the press removed nothing: do not press again
        gone += 1
        log(f"   deleted a blank entry Oracle's resume reader added ({name})")
    return gone


TIMELINE_ADD = {"experience": "#timeline-add-experience-button", "education": "#timeline-add-education-button"}
TIMELINE_FORM = ".standard-apply-flow-timeline-form"
TIMELINE_SAVE = TIMELINE_FORM + " button.save-btn"
TIMELINE_CANCEL = TIMELINE_FORM + " button.cancel-btn"
_TIMELINE_NEEDS_JS = r"""(sels) => {
  const out = {};
  for (const [k, sel] of Object.entries(sels)) {
    const b = document.querySelector(sel);
    out[k] = !!b && b.offsetParent !== null && b.getAttribute('data-profile-item-invalid') === 'true';
  }
  return out;
}"""
INSIDE_JS = r"""(sel) => { const box = document.querySelector(sel); if (!box) return [];
  return [...box.querySelectorAll('[data-jf-id]')].map(e => e.getAttribute('data-jf-id')); }"""


def timeline_needs(page) -> dict:
    """{"experience": bool, "education": bool}: which half of a required Work and Education History block is empty."""
    try:
        return page.evaluate(_TIMELINE_NEEDS_JS, TIMELINE_ADD) or {}
    except Exception:  # noqa: BLE001
        return {}


def open_timeline(page, kind: str) -> bool:
    """Press ADD EXPERIENCE or ADD EDUCATION and wait for its inline form. True when the form is open."""
    try:
        page.locator(TIMELINE_ADD[kind]).first.click(timeout=5000)
        page.locator(TIMELINE_FORM).first.wait_for(state="visible", timeout=8000)
        page.wait_for_timeout(800)
        return True
    except Exception:  # noqa: BLE001
        return False


def save_timeline(page) -> bool:
    """Press the open entry's own save button; True when the form closed (the entry was taken). An entry the form
    will not take is cancelled, so the page is left as it was."""
    try:
        page.locator(TIMELINE_SAVE).first.click(timeout=5000)
        for _ in range(16):
            page.wait_for_timeout(500)
            if not page.locator(TIMELINE_FORM).count() or not page.locator(TIMELINE_FORM).first.is_visible():
                return True
        page.locator(TIMELINE_CANCEL).first.click(timeout=3000)
        page.wait_for_timeout(800)
    except Exception:  # noqa: BLE001
        pass
    return False


def submit(page, store, owner, log, company=None) -> None:
    """Press Submit; when the employer asks for the code only now (CSX:
    "couldn't be submitted", then the code screen), enter it and submit again."""
    from .workday import click
    for _ in range(3):
        b = _shown(page, "button.apply-flow-pagination__submit-button, button:has-text('Submit')")
        if not b:
            return
        since = time.time()
        click(page, b)
        page.wait_for_timeout(4000)
        if code_screen(page):
            if enter_code(page, store, since, log, company) != "ok":
                owner("signin", "Oracle asks for the emailed code at Submit; enter it here, then Submit.")
            continue
        if NOT_SUBMITTED.search(page.inner_text("body")[:6000]):
            continue                                  # the second press raises the code screen
        return
