"""ADP Workforce Now (workforcenow.adp.com/mascsr/.../recruitment.html): the code that opens an application.

After "Tell us about yourself" (name, email, mobile number) ADP asks "Where would you like to receive a verification
code?" in a pane of its own components: two radio buttons (the phone number, the email address) and Send. Then a box
for the code it sent."""
from __future__ import annotations

import re
import time

CHOICE_TEXT = re.compile(r"where would you like to receive (?:a|your) verification code", re.I)
EMAIL_OPTION = "#emailIdentifierId, wfn-radio-button[value=EMAIL]"
SEND = "#recruitment_login_guestLogin"
CODE_INPUT = ('input[autocomplete="one-time-code"], input[id*="code" i], input[name*="code" i], input[aria-label*="code" i], '
              'input[placeholder*="code" i], input[id*="otp" i], input[name*="otp" i], input[id*="passcode" i]')
CODE_ASKED = re.compile(r"enter (?:the|your) (?:verification |security )?code|verification code (?:was |has been )?sent"
                        r"|we(?:'|’)ve sent|sent (?:you )?a (?:verification )?code|code we sent", re.I)
VERIFY = re.compile(r"^\s*(verify|submit|continue|next|confirm|done|ok)\s*$", re.I)
SUBJECTS = ("verification code", "Verification Code", "security code", "one-time", "One-Time", "passcode")
# After the code ADP shows the posting again, now marked "Pending Submission", with Back and this button on its
# job-description bar. It opens the application; it sends nothing.
RESUME_BUTTON = "#recruitment_jobDescription_complete"
FIELDS = "input:visible, select:visible, textarea:visible"


SHORT_LINK = re.compile(r"^https://workforcenow\.adp\.com/job\?(?=[^#]*\bcid=([\w-]+))(?=[^#]*\bjobId=(\d+_\d+))")


def career_url(url: str, fetch=None) -> str:
    """The career centre's own address for a tracker's short ADP link, or the address given. A "/job?cid=...&jobId=..."
    link opens ADP's employee sign-in, where Next stays disabled and no application is ever reached. Its jobId is
    the posting's itemID in ADP's public list of the employer's postings, which also gives the number the career
    centre's address takes. `fetch(url) -> dict` is the list's reader (the tests give their own). Any failure leaves
    the address as it was."""
    m = SHORT_LINK.search(url or "")
    if not m:
        return url
    from ..collectors import smallats
    cid, item = m.group(1), m.group(2)
    fetch = fetch or _read_list
    try:
        for page in range(25):                     # 20 postings a page
            data = fetch(smallats.ADP.format(cid=cid, skip=page * 20, ccid=smallats.ADP_DEFAULT_CC)) or {}
            found = data.get("jobRequisitions") or []
            for req in found:
                if str(req.get("itemID")) == item and (number := smallats._adp_external_id(req)):
                    return smallats.ADP_JOB.format(cid=cid, ccid=smallats.ADP_DEFAULT_CC, id=number)
            if not found or (page + 1) * 20 >= int((data.get("meta") or {}).get("totalNumber") or 0):
                break
    except Exception:  # noqa: BLE001 - the link is opened as it stands
        pass
    return url


def _read_list(url: str) -> dict:
    import json
    import urllib.request
    asked = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(asked, timeout=20) as r:
        return json.load(r)


def is_adp(page) -> bool:
    try:
        return "workforcenow.adp.com" in (page.url or "")
    except Exception:  # noqa: BLE001
        return False


STATE_LIST = 'wfn-dropdown-list[required][label-text^="State"]'


def pick_state(page, abbr: str, name: str, log=lambda m: None) -> bool:
    """Pick the applicant's state in each required ADP "State / Territory" list that shows none. The list is a button
    over its own rows (sdf-select-item value="VA") with nothing to type into: the form reader never listed it, Next
    drew the same page again and the application stopped there. True when a list was set."""
    if not abbr:
        return False
    picked = False
    try:
        boxes = page.locator(STATE_LIST)
        for i in range(boxes.count()):
            box = boxes.nth(i)
            frame = box.locator('[part~="frame"]').first
            if not frame.count() or not frame.is_visible() or name.lower() in (frame.inner_text() or "").lower():
                continue
            frame.click(timeout=4000)
            page.wait_for_timeout(400)
            row = box.locator(f'sdf-select-item[value="{abbr}"]')
            if not row.count():                     # the open rows may be drawn outside the list's own element
                row = page.locator(f'sdf-select-item[value="{abbr}"]:visible')
            row.first.click(timeout=4000)
            page.wait_for_timeout(400)
            if name.lower() in (frame.inner_text() or "").lower():
                log(f"   State / Territory -> {name}")
                picked = True
    except Exception as e:  # noqa: BLE001 - the page's own message then says what is missing
        log(f"   the State / Territory list would not take {name} ({type(e).__name__})")
    return picked


def _body(page) -> str:
    try:
        return page.inner_text("body")[-4000:]
    except Exception:  # noqa: BLE001
        return ""


def choice_step(page, wait_ms: int = 0) -> bool:
    """The pane that asks where to send the code. `wait_ms` gives it time to be drawn after Continue."""
    waited = 0
    while True:
        try:
            if page.locator(EMAIL_OPTION).count() > 0 and CHOICE_TEXT.search(_body(page)):
                return True
        except Exception:  # noqa: BLE001
            return False
        if waited >= wait_ms:
            return False
        page.wait_for_timeout(500)
        waited += 500


def settle(page, timeout_ms: int = 12000) -> None:
    """Wait until ADP has drawn something to work with: the code pane, or a page with fields. After Continue the page
    is empty for a few seconds."""
    waited = 0
    while waited < timeout_ms:
        try:
            if choice_step(page) or page.locator(FIELDS).count() >= 3:
                return
            if page.locator(RESUME_BUTTON).count() and page.locator(RESUME_BUTTON).first.is_visible():
                return                             # the posting's page with "Complete Your Application"
        except Exception:  # noqa: BLE001
            return
        page.wait_for_timeout(500)
        waited += 500


def open_application(page, timeout_ms: int = 8000) -> bool:
    """Press "Complete Your Application" when the posting's own page is what came up."""
    waited = 0
    try:
        btn = page.locator(RESUME_BUTTON).first
        while True:
            if page.locator(FIELDS).count() >= 3:
                return False                       # the form is already open
            if btn.count() and btn.is_visible():
                break
            if waited >= timeout_ms:
                return False
            page.wait_for_timeout(500)
            waited += 500
        btn.click(timeout=5000)
    except Exception:  # noqa: BLE001 - a button that cannot be pressed leaves the page as the loop found it
        return False
    settle(page)
    return True


def _code_boxes(page):
    out = []
    try:
        loc = page.locator(CODE_INPUT)
        for i in range(min(loc.count(), 8)):
            if loc.nth(i).is_visible():
                out.append(loc.nth(i))
    except Exception:  # noqa: BLE001
        pass
    return out


def verify(page, store, log, company=None, wait_for_code=None, timeout: float = 240) -> str:
    """Ask for the code by email, read it from the mailbox and enter it. "ok", "no_code" (none arrived),
    "refused" (the site would not take it) or "none" (this is not the code step)."""
    from .. import accounts
    from . import signin
    if not choice_step(page):
        return "none"
    host = "workforcenow.adp.com"
    site = "site:" + host
    since = time.time()
    try:
        page.locator(EMAIL_OPTION).first.click(timeout=5000)
        page.wait_for_timeout(400)
        page.locator(SEND).first.click(timeout=5000)
    except Exception:  # noqa: BLE001
        return "refused"
    # the pane now asks for the code
    for _ in range(20):
        page.wait_for_timeout(500)
        if _code_boxes(page) or CODE_ASKED.search(_body(page)):
            break
    boxes = _code_boxes(page)
    if not boxes:
        accounts.log_event(store, site, "owner_needed", "ADP sent a code but showed no box the bot knows", company, host)
        return "refused"
    waiter = wait_for_code or (lambda s: signin.wait_for_code_any(s - 30, senders=("adp.com", "adp"), subject_words=SUBJECTS,
                                                                  timeout=timeout))
    code = waiter(since)
    signin._register_secret(code)                    # blanked out of the posting's recording
    if not code:
        accounts.log_event(store, site, "owner_needed", "no ADP code arrived", company, host)
        return "no_code"
    try:
        if len(boxes) >= len(code) >= 4:                 # one box a digit
            for box, ch in zip(boxes, code):
                box.fill(ch)
        else:
            boxes[0].fill(code)
        pressed = False
        for role in ("button",):
            loc = page.get_by_role(role, name=VERIFY)
            for i in range(loc.count()):
                if loc.nth(i).is_visible():
                    loc.nth(i).click(timeout=5000)
                    pressed = True
                    break
        if not pressed:
            boxes[-1].press("Enter")
    except Exception:  # noqa: BLE001
        return "refused"
    for _ in range(16):
        page.wait_for_timeout(500)
        if not _code_boxes(page) and not choice_step(page):
            accounts.log_event(store, site, "code_entered", "", company, host)
            log(f"   entered the code {host} emailed")
            # The application's own page is drawn a few seconds after the code is taken.
            for _ in range(24):
                try:
                    if page.locator(FIELDS).count() >= 3:
                        break
                    if page.locator(RESUME_BUTTON).count() and page.locator(RESUME_BUTTON).first.is_visible():
                        break                      # the posting's page again: run.py opens the application from it
                except Exception:  # noqa: BLE001
                    break
                page.wait_for_timeout(500)
            return "ok"
    accounts.log_event(store, site, "code_refused", "", company, host)
    return "refused"
