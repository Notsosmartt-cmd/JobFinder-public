"""Meta Careers (www.metacareers.com): its own careers account, made on the application form itself."""
from __future__ import annotations

import re
from urllib.parse import urlparse

HOST = re.compile(r"(?:^|\.)metacareers\.com$", re.I)
JOB_ID = re.compile(r"metacareers\.com/(?:v2/)?(?:jobs|profile/job_details|profile/create_application|job_details)/(\d{6,})",
                    re.I)
FORM_PATH = re.compile(r"/profile/create_application/\d+", re.I)
CHOICE_NEW = re.compile(r"^\s*use a password\s*$", re.I)
CHOICE_HAVE = re.compile(r"^\s*already have an account\s*$", re.I)
CHOICE_ANY = re.compile(r"use a password|use a one-time code|already have an account", re.I)


def is_meta(url: str) -> bool:
    return bool(HOST.search((urlparse(url or "").hostname or "").lower()))


GONE_PATH = re.compile(r"/jobs/position-not-available", re.I)


def is_gone(url: str) -> bool:
    """Meta sends a closed posting to /jobs/position-not-available/ (HTTP 404, "Sorry, this job is no longer
    available"); its carousel's "Next Slide" was pressed as if it were a form."""
    return is_meta(url) and bool(GONE_PATH.search(urlparse(url or "").path or ""))


def is_form(url: str) -> bool:
    return is_meta(url) and bool(FORM_PATH.search(urlparse(url or "").path or ""))


def apply_url(url: str) -> str | None:
    """The application form's own address for any Meta posting link, else None."""
    m = JOB_ID.search(url or "")
    return f"https://www.metacareers.com/profile/create_application/{m.group(1)}/" if m else None


LABEL_JS = r"""() => {
  let n = 0;
  const clean = t => (t || '').replace(/\s+/g, ' ').trim();
  const boxes = n => n.querySelectorAll('input:not([type=radio]):not([type=checkbox]):not([type=hidden]), textarea').length;
  const caption = el => {
    // 1. A <label> around the box: its own text.
    const lab = el.closest('label');
    if (lab && boxes(lab) === 1) { const t = clean(lab.innerText || lab.textContent); if (t && t.length <= 120) return t; }
    // 2. A caption whose id names the field (the form as first read): JobApplicationForm_firstName ...
    for (let a = el.parentElement, i = 0; a && i < 6; a = a.parentElement, i++) {
      const c = a.querySelector('[id^="JobApplicationForm_"]');
      if (c && !c.contains(el)) return clean(c.innerText || c.textContent);
    }
    // 3. The text of the nearest block that holds this box and no other.
    for (let a = el.parentElement, i = 0; a && i < 5; a = a.parentElement, i++) {
      if (boxes(a) !== 1) break;
      const t = clean(a.innerText || a.textContent);
      if (t) return t.length <= 120 ? t : '';
    }
    return '';
  };
  // The live form sits inside a wrapper marked aria-hidden while it is plainly on screen and usable, so the reader
  // skipped every box as hidden. A wrapper that is drawn is unmarked; nothing a person sees changes.
  for (const el of document.querySelectorAll('input, textarea')) {
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) continue;
    for (let a = el.closest('[aria-hidden=true]'); a; a = a.parentElement && a.parentElement.closest('[aria-hidden=true]')) {
      const ar = a.getBoundingClientRect();
      if (ar.width > 0 && ar.height > 0) a.removeAttribute('aria-hidden');
    }
  }
  for (const el of document.querySelectorAll('input, textarea')) {
    if (['radio', 'checkbox', 'hidden', 'submit', 'button'].includes(el.type)) continue;
    if (el.getAttribute('aria-label') || el.getAttribute('aria-labelledby') || (el.id && document.querySelector('label[for="' + el.id + '"]'))) continue;
    const t = el.type === 'file' ? 'Resume' : caption(el);
    if (t) { el.setAttribute('aria-label', t); n++; }
  }
  return n;
}"""


def label_fields(page) -> int:
    """Give Meta's unlabelled boxes their captions as accessible names, so the form reader finds them. Returns how many
    were named; 0 off Meta's form."""
    if not is_form(str(getattr(page, "url", "") or "")):
        return 0
    try:
        return int(page.evaluate(LABEL_JS) or 0)
    except Exception:  # noqa: BLE001 - a page that will not be named is read as before
        return 0


def _visible_passwords(page) -> list:
    return [b for b in page.locator("input[type=password]").all() if b.is_visible()]


def _choose(page, rx: re.Pattern) -> bool:
    for role in ("radio", "button", "link"):
        loc = page.get_by_role(role, name=rx)
        for i in range(loc.count()):
            el = loc.nth(i)
            if el.is_visible():
                el.click()
                page.wait_for_timeout(800)
                return True
    loc = page.get_by_text(rx)
    for i in range(loc.count()):
        el = loc.nth(i)
        if el.is_visible():
            el.click()
            page.wait_for_timeout(800)
            return True
    return False


def account_step(page, store, profile, log=print, company: str | None = None) -> str:
    """Fill the form's account block. Returns "signed_in" (no block: the bot's Chrome holds a Meta session), "typed"
    (the shared password is in the box or boxes; the account is made, or signed in to, when the application is
    submitted), "no_password" (no shared password is saved: the boxes stay empty and the form will say so), or "none"
    (not Meta's form)."""
    from .. import accounts
    from . import signin
    if not is_form(page.url):
        return "none"
    site = accounts.site_of(page.url)
    if site is None:
        return "none"
    host = (urlparse(page.url).hostname or "").lower()
    body = page.inner_text("body")[:20000] if page.locator("body").count() else ""
    if not _visible_passwords(page) and not CHOICE_ANY.search(body):
        accounts.log_event(store, site["key"], "session", "the form shows no account block", company, host)
        return "signed_in"
    rec = signin._record_for(store, page, site, company)
    exists = rec.get("status") in ("confirmed", "likely")
    if CHOICE_ANY.search(body) and not _visible_passwords(page):
        _choose(page, CHOICE_HAVE if exists else CHOICE_NEW)
    login = signin._login(profile, site["platform"])
    if not login:
        log("   Meta: no identity.email in the bank; the account boxes stay empty")
        return "no_password"
    ref, pw = signin._password_for(site, rec, login, profile)
    boxes = _visible_passwords(page)
    if not pw or not boxes:
        accounts.log_event(store, site["key"], "no_password",
                           "no shared password saved" if not pw else "no password box after the choice", company, host)
        log("   Meta: " + ("no shared password is saved (accounts password --shared workday)" if not pw
                           else "the account block showed no password box"))
        return "no_password"
    for box in boxes[:2]:
        if (urlparse(page.url).hostname or "").lower() != host:
            return "no_password"                    # never type a password anywhere but Meta's own page
        box.fill(pw)
    accounts.log_event(store, site["key"], "password_on_form",
                       ("signs in" if exists or len(boxes) == 1 else "makes the account") + " when the application is submitted",
                       company, host)
    log("   Meta: the shared login is on the form (" + ("existing account" if exists or len(boxes) == 1
                                                         else "new account, made at Submit") + ")")
    return "typed"


LOCATION_BOX = 'button[role=combobox][aria-label="Current location"]'


def _pick_exact(page, text: str) -> bool:
    """Click the visible list option whose whole name is `text` (never one that only contains it)."""
    loc = page.get_by_role("option", name=text, exact=True)
    for i in range(loc.count()):
        if loc.nth(i).is_visible():
            loc.nth(i).click()
            return True
    return False
WHERE_TEXT = re.compile(r"select one or more locations where you.d like to apply", re.I)


def handles(f: dict) -> bool:
    """A field on Meta's form that fill_extras fills itself (the reader names them by neighbouring text, so its labels
    are wrong for these): the resume box, the job's location boxes, the current-location and phone-code lists, and the
    remote Country and State/Province searches."""
    # The remote block's Country and State/Province searches too: fill_extras sets them and checks Meta's own
    # "Virginia added" announcement, which a read-back of the box cannot see.
    return f.get("kind") in ("file", "listbutton", "combobox") or (
        f.get("kind") == "multiselect" and f.get("control") == "checkbox")


def fill_extras(page, profile, resume, log=print) -> dict:
    """The resume, the current location (typed into the list's search, the matching suggestion picked) and the job's
    locations. The phone code is left at the +1 it shows. Returns what was done, for the log; never raises."""
    from .. import answers as A
    from ..normalize import is_us
    done = {}
    if not is_form(page.url):
        return done
    try:
        box = page.locator("input[type=file]").first
        if resume and box.count() and not box.evaluate("e => e.files && e.files.length > 0"):
            box.set_input_files(str(resume))
            page.wait_for_timeout(1500)
            done["resume"] = True
    except Exception as e:  # noqa: BLE001
        done["resume"] = f"not attached ({type(e).__name__})"
    try:
        where = str(A.get(profile, "identity.location") or "").strip()
        btn = page.locator(LOCATION_BOX).first
        if where and btn.count() and not btn.inner_text().strip():
            btn.click()
            page.wait_for_timeout(800)
            city = where.split(",")[0].strip()
            page.keyboard.type(city, delay=40)
            page.wait_for_timeout(2500)
            opts = page.locator("[role=option]")
            texts = [opts.nth(i).inner_text().strip() for i in range(min(opts.count(), 20))]
            want = re.sub(r"\s+", " ", where).lower()
            pick = next((i for i, t in enumerate(texts) if t.lower() == want), None)
            if pick is None:
                pick = next((i for i, t in enumerate(texts) if t.lower().startswith(city.lower() + ",")), None)
            if pick is not None:
                opts.nth(pick).click()
                done["location"] = texts[pick]
            else:
                page.keyboard.press("Escape")
                done["location"] = "no suggestion matched"
    except Exception as e:  # noqa: BLE001
        done["location"] = f"not set ({type(e).__name__})"
    try:
        boxes = page.locator("input[type=checkbox]")
        offered = []
        for i in range(boxes.count()):
            b = boxes.nth(i)
            block = b.evaluate("e => { let a = e; for (let i = 0; i < 8 && a; i++) { a = a.parentElement;"
                               " if (a && /locations where you.d like to apply/i.test(a.innerText || '')) return true; } return false; }")
            if block:
                name = b.evaluate("e => (e.closest('label') || e.parentElement).innerText.trim()")
                offered.append((b, name))
        if offered:
            relocate = A.get(profile, "preferences.relocate") is True
            take = [(b, n) for b, n in offered if is_us(n, "remote" in n.lower()) is not False] if relocate else \
                [(b, n) for b, n in offered if "remote" in n.lower()]
            take = take or offered[:1]
            for b, n in take:
                if not b.is_checked():
                    b.check(force=True)
            done["job_locations"] = [n for _, n in take]
    except Exception as e:  # noqa: BLE001
        done["job_locations"] = f"not ticked ({type(e).__name__})"
    try:
        page.wait_for_timeout(1200)
        state = str(A.get(profile, "identity.state") or "").strip()
        # The State/Province search is drawn only once the remote block's Country holds a country, so it is set here
        # first (the form's own fill comes later).
        country = page.locator('input[role=combobox][placeholder="Country"]').first
        if country.count() and country.is_visible() and not country.input_value().strip() \
                and not re.search(r"united states added", page.inner_text("body"), re.I):
            country.click()
            country.type("United States", delay=40)
            page.wait_for_timeout(1800)
            if _pick_exact(page, "United States"):
                done["remote_country"] = "United States"
                page.wait_for_timeout(600)
                page.keyboard.press("Escape")
            page.wait_for_timeout(1500)
        combos = page.locator("input[role=combobox]")
        for i in range(combos.count()):
            c = combos.nth(i)
            if not c.is_visible():
                continue
            cap = (c.get_attribute("placeholder") or "") + " " + c.evaluate(
                "e => { let a = e; for (let i = 0; i < 5 && a; i++) { a = a.parentElement;"
                " const t = (a && a.innerText || '').trim(); if (t) return t.slice(0, 80); } return ''; }")
            if not re.search(r"state\s*/\s*province", cap, re.I):
                continue
            if not state:
                done["remote_state"] = "no identity.state in the bank"
                break
            c.click()
            c.type(state, delay=40)
            page.wait_for_timeout(2000)
            # The option named exactly the state, and nothing else: picking by position chose "West Virginia" for
            # "Virginia". The list is closed afterwards and the form's own announcement ("Virginia added") is the
            # proof.
            if _pick_exact(page, state):
                page.wait_for_timeout(800)
                page.keyboard.press("Escape")
                said = [ln.strip() for ln in page.inner_text("body").split("\n")]
                done["remote_state"] = state if f"{state} added" in said else f"{state} picked, not confirmed"
            else:
                page.keyboard.press("Escape")
                done["remote_state"] = "no suggestion matched"
            break
    except Exception as e:  # noqa: BLE001
        done["remote_state"] = f"not set ({type(e).__name__})"
    if done:
        log("   Meta: " + "; ".join(f"{k} {v if v is not True else 'attached'}" for k, v in done.items()))
    return done


def after_submit(store, url: str, profile, company: str | None = None) -> None:
    """A submitted Meta application made (or used) the careers account: record it, with the entry its password lives
    under (never the password)."""
    from .. import accounts
    from . import signin
    site = accounts.site_of(url)
    if site is None or site["platform"] != "meta":
        return
    login = signin._login(profile, site["platform"]) or ""
    rec = accounts.find(store, url, company or "") or {}
    shared = signin._shared_sites(profile)
    if site["platform"] in shared:
        ref = signin.shared_ref(site["platform"])
    elif "all" in shared and not rec.get("credential_ref"):
        ref = signin.shared_ref("workday")
    else:
        ref = rec.get("credential_ref") or signin.credential_ref(site["platform"], site["tenant"])
    accounts.mark(store, site, "likely", "applied with the shared login", company, login_hint=login, credential_ref=ref)
