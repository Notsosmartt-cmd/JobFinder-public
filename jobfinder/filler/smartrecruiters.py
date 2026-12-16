"""SmartRecruiters' one-click form: its Experience and Education sections."""
from __future__ import annotations

import re

from . import fields as F

MAX_WORK_ENTRIES = 4

# The section's own buttons, by name: an entry brings its own edit and delete buttons; an empty section has none.
_BUTTONS_JS = r"""(tag) => { const all = []; const walk = r => { for (const e of r.querySelectorAll('*')) { all.push(e);
  if (e.shadowRoot) walk(e.shadowRoot); } }; walk(document);
  const sec = all.find(e => e.tagName === tag.toUpperCase()); if (!sec) return null;
  const inside = []; const walk2 = r => { for (const e of r.querySelectorAll('*')) { inside.push(e); if (e.shadowRoot) walk2(e.shadowRoot); } };
  walk2(sec.shadowRoot || sec); walk2(sec);
  const btns = [...new Set(inside.filter(e => e.tagName === 'SPL-BUTTON' || e.tagName === 'BUTTON'))];
  return btns.map(b => (b.getAttribute('aria-label') || b.textContent || '').trim()); }"""


def is_form(page) -> bool:
    try:
        return page.locator("oc-oneclick-form, oc-experience, oc-education").count() > 0
    except Exception:  # noqa: BLE001
        return False


def _empty(page, tag: str) -> bool:
    try:
        names = page.evaluate(_BUTTONS_JS, tag)
    except Exception:  # noqa: BLE001
        return False
    return names is not None and not any(re.search(r"\b(edit|delete|remove)\b", n or "", re.I) for n in names)


def _iso(month: str | None) -> str | None:
    m = re.fullmatch(r"(\d{4})-(\d{1,2})(?:-\d{1,2})?", str(month or "").strip())
    return f"{m.group(1)}-{int(m.group(2)):02d}-01" if m else None


def _date(page, form: str, which: str, iso: str | None) -> None:
    if not iso:
        return
    box = page.locator(f"{form} input[aria-label={which}]").first
    if not box.count():
        return
    box.click()
    box.fill("")
    box.press_sequentially(iso, delay=30)
    page.keyboard.press("Enter")
    page.wait_for_timeout(250)


def _field(page, form_fields: list[dict], start: str) -> dict | None:
    return next((f for f in form_fields if re.match(start, f.get("label") or "", re.I)), None)


def _entries(page, section: str) -> int:
    try:
        names = page.evaluate(_BUTTONS_JS, section) or []
    except Exception:  # noqa: BLE001
        return 0
    return sum(1 for n in names if re.search(r"(?i)(?<![a-z])(edit|delete|remove)(?![a-z])", n or ""))


def _save(page, section: str, form: str, what: str, log) -> bool:
    """Press Save; True once the section holds one more entry (the entry form's element stays in the page after a
    save, so its presence says nothing)."""
    before = _entries(page, section)
    try:
        page.locator(f"{form} spl-button[aria-label^='Save']").first.click(timeout=4000)
        for _ in range(8):
            page.wait_for_timeout(500)
            if _entries(page, section) > before:
                return True
    except Exception:  # noqa: BLE001
        pass
    log(f"   {what}: the entry form would not save; cancelled")
    try:
        page.locator(f"{form} spl-button[aria-label^='Cancel']").first.click(timeout=3000)
        page.wait_for_timeout(500)
    except Exception:  # noqa: BLE001
        pass
    # A cancelled form can leave an empty entry behind ("Edit experience , ,"): it is deleted, never sent.
    try:
        page.locator(f"{section} [aria-label*=' , ,'][aria-label^='Delete']").first.click(timeout=2000)
        page.wait_for_timeout(500)
    except Exception:  # noqa: BLE001
        pass
    return False


def _open(page, section: str, form: str) -> list[dict] | None:
    """Press the section's Add and return the page's fields, read after the entry form opened (the reader hands out its
    ids again on every read, so the form's fields are found by their labels, not as the ids that are new)."""
    try:
        page.locator(f"{section} spl-button[aria-label^='Add']").first.click(timeout=4000)
        page.locator(form).first.wait_for(timeout=4000)
    except Exception:  # noqa: BLE001
        return None
    page.wait_for_timeout(500)
    return [f for f in F.discover(page) if f.get("visible")]


def add_entries(page, profile: dict, log=print) -> dict:
    """Give an empty Experience and an empty Education section the bank's entries. Returns {"work": n, "education": n}
    entries saved. Never raises."""
    out = {"work": 0, "education": 0}
    if not is_form(page):
        return out
    hist = (profile.get("history") or {}).get("employment") or []
    try:
        if hist and _empty(page, "oc-experience"):
            for job in hist[:MAX_WORK_ENTRIES]:
                fs = _open(page, "oc-experience", "oc-experience-edit-form")
                if not fs:
                    break
                title, company = _field(page, fs, r"title"), _field(page, fs, r"company")
                if title and job.get("title"):
                    F.fill(page, title, str(job["title"]), None)
                if company and job.get("company"):
                    F.fill(page, company, str(job["company"]), None)
                _date(page, "oc-experience-edit-form", "From", _iso(job.get("start")))
                _date(page, "oc-experience-edit-form", "To", _iso(job.get("end")))
                if not _save(page, "oc-experience", "oc-experience-edit-form", "work experience", log):
                    break
                out["work"] += 1
        edu = profile.get("education") or {}
        if edu.get("school") and _empty(page, "oc-education"):
            fs = _open(page, "oc-education", "oc-education-edit-form")
            if fs:
                for start, value in ((r"institution|school\b", edu.get("school")), (r"major", edu.get("major")),
                                     (r"degree", edu.get("degree"))):
                    f = _field(page, fs, start)
                    if f and value:
                        F.fill(page, f, str(value), None)
                _date(page, "oc-education-edit-form", "From", _iso(edu.get("start")))
                _date(page, "oc-education-edit-form", "To", _iso(edu.get("graduation")))
                if _save(page, "oc-education", "oc-education-edit-form", "education", log):
                    out["education"] = 1
    except Exception as e:  # noqa: BLE001 - the form's own message names a section still empty
        log(f"   SmartRecruiters entries not added: {type(e).__name__}")
    if out["work"] or out["education"]:
        log(f"   SmartRecruiters: added {out['work']} work and {out['education']} education entr"
            f"{'y' if out['work'] + out['education'] == 1 else 'ies'}")
    return out


# The City / place-of-residence box (<spl-autocomplete data-test="location-autocomplete">) keeps only a place picked
# from its own suggestions, drawn as <spl-select-option> rows with no role=option; typed text alone leaves the
# component's value empty and the form says "City is required." / "Please provide your place of residence". Renesas
# failed twice on it; shown on the recording: the row picked, the value is the place.
LOCATION_HOST = 'spl-autocomplete[data-test="location-autocomplete"]'
_PICKED_JS = "e => !!(e.value && typeof e.value === 'object')"
# The location host above an input, across shadow roots (the plan's field is the inner input).
_HOST_OF_JS = r"""el => { let n = el; for (let i = 0; i < 8 && n; i++) {
  if (n.tagName && n.tagName.toLowerCase() === 'spl-autocomplete') return n.getAttribute('data-test') || 'autocomplete';
  n = n.parentElement || (n.getRootNode && n.getRootNode().host); } return null; }"""
_HOST_PICKED_JS = r"""el => { let n = el; for (let i = 0; i < 8 && n; i++) {
  if (n.tagName && n.tagName.toLowerCase() === 'spl-autocomplete') return !!(n.value && typeof n.value === 'object');
  n = n.parentElement || (n.getRootNode && n.getRootNode().host); } return false; }"""


def location_box(page, f: dict) -> bool | None:
    """For a planned field: None when it is not SmartRecruiters' location box, else whether it already holds a pick."""
    try:
        el = page.locator(F._sel(f)).first
        if el.evaluate(_HOST_OF_JS) != "location-autocomplete":
            return None
        return bool(el.evaluate(_HOST_PICKED_JS))
    except Exception:  # noqa: BLE001
        return None


def pick_location(page, value: str, log=print) -> bool | None:
    from .lever import _split, best_row
    try:
        hosts = page.locator(LOCATION_HOST)
        todo = [hosts.nth(i) for i in range(hosts.count())
                if hosts.nth(i).is_visible() and not hosts.nth(i).evaluate(_PICKED_JS)]
    except Exception:  # noqa: BLE001
        return None
    if not todo:
        return None
    city, state = _split(value)
    if not city:
        return False
    ok = True
    for host in todo:
        try:
            box = host.locator("input[role=combobox]").first
            try:
                box.click(timeout=5000)
            except Exception:  # noqa: BLE001 - something drawn over it (an open list): focus it instead
                page.keyboard.press("Escape")
                box.focus(timeout=5000)
            box.fill("", timeout=5000)
            box.press_sequentially(city, delay=60, timeout=15000)
            rows: list[str] = []
            for _ in range(16):                  # the places come from the site's server after the last key
                page.wait_for_timeout(500)
                rows = [t.strip() for t in host.locator("spl-select-option").all_inner_texts()]
                rows = [t for t in rows if t and not re.search(r"cannot find|fill in manually", t, re.I)]
                if rows:
                    break
            i = best_row(rows, city, state)
            if i is None:
                log(f"   location: no suggestion named {city}, {state} ({'; '.join(rows[:4]) or 'none shown'})")
                ok = False
                continue
            row = host.locator("spl-select-option", has_text=rows[i]).first
            try:
                row.click(timeout=5000)
            except Exception:  # noqa: BLE001 - drawn under another layer in a full run: the row's own click event
                row.dispatch_event("click")
            page.wait_for_timeout(500)
            if host.evaluate(_PICKED_JS):
                log(f"   location: picked '{rows[i]}' from SmartRecruiters' suggestions")
            else:
                log(f"   location: '{rows[i]}' was pressed but the box kept no pick")
                ok = False
        except Exception as e:  # noqa: BLE001 - the stuck-field trace names it after Next or Submit
            log(f"   location: SmartRecruiters' search did not answer ({type(e).__name__}: {str(e).splitlines()[0][:120]})")
            ok = False
    return ok


# "Cannot upload resume. Please try again in a while.". The dialog is closed, the file the server did not take is
# deleted from the Resume section, and the resume is uploaded again after a pause, twice at most.
UPLOAD_ERROR = '[role=dialog][aria-label*="Cannot upload resume" i]'


def upload_failed(page) -> bool:
    try:                                   # the dialog's own box has no height; its title is what shows
        if not page.locator(UPLOAD_ERROR).count():
            return False
        t = page.get_by_text("Cannot upload resume")
        return any(t.nth(i).is_visible() for i in range(t.count()))
    except Exception:  # noqa: BLE001
        return False


def retry_resume(page, resume, log=print, tries: int = 2) -> bool | None:
    """None when no upload error is showing; True once the resume went in; False when the site refused it each time
    (the dialog is closed either way, so the rest of the form can still be used)."""
    if not upload_failed(page):
        return None
    for k in range(tries):
        try:
            close = page.locator("spl-dialog spl-button", has_text="Close").first
            try:
                close.click(timeout=5000)
            except Exception:  # noqa: BLE001
                page.keyboard.press("Escape")
            page.wait_for_timeout(800)
            dels = page.locator('button[aria-label^="Delete file"]')
            for _ in range(dels.count()):
                dels.first.click(timeout=5000)
                page.wait_for_timeout(600)
            page.wait_for_timeout(4000 * (k + 1))          # "please try again in a while"
            boxes = page.locator("input[type=file]")
            if not boxes.count():
                break
            boxes.nth(boxes.count() - 1).set_input_files(str(resume))   # the Resume section's own box (the last)
            for _ in range(16):
                page.wait_for_timeout(500)
                if upload_failed(page):
                    break
            if not upload_failed(page):
                log(f"   SmartRecruiters refused the resume upload; uploaded it again (try {k + 2})")
                return True
        except Exception as e:  # noqa: BLE001
            log(f"   SmartRecruiters' resume upload could not be retried ({type(e).__name__})")
            break
    try:
        page.locator("spl-dialog spl-button", has_text="Close").first.click(timeout=3000)
    except Exception:  # noqa: BLE001
        pass
    log("   SmartRecruiters refused the resume upload each time (\"Cannot upload resume. Please try again in a while.\")")
    return False


_HOST_VALUE_JS = r"""el => { let n = el; for (let i = 0; i < 8 && n; i++) {
  if (n.tagName && n.tagName.toLowerCase() === 'spl-autocomplete')
    return !!(n.value && (typeof n.value === 'object' || String(n.value).trim()));
  n = n.parentElement || (n.getRootNode && n.getRootNode().host); } return false; }"""


def pick_lists(page, plan: list[dict], log=print) -> int:
    """SmartRecruiters' other autocomplete lists: typed text leaves the list open and the component's value empty. For
    each planned answer in such a list that holds no pick: type it, then ArrowDown and Enter (the list's own
    keyboard pick). Returns how many were picked."""
    picked = 0
    for p in plan or []:
        res = p.get("res") or {}
        value = res.get("value")
        if res.get("action") not in ("fill", "choose") or not isinstance(value, str) or not value.strip():
            continue
        try:
            el = page.locator(F._sel(p["field"])).first
            host = el.evaluate(_HOST_OF_JS)
            if host in (None, "location-autocomplete") or el.evaluate(_HOST_VALUE_JS):
                continue
            el.click(timeout=5000)
            el.fill("", timeout=5000)
            el.press_sequentially(value[:40], delay=40, timeout=15000)
            page.wait_for_timeout(700)
            page.keyboard.press("ArrowDown")
            page.keyboard.press("Enter")
            page.wait_for_timeout(500)
            if el.evaluate(_HOST_VALUE_JS):
                picked += 1
                log(f"   list: picked '{value[:40]}' in SmartRecruiters' {host}")
            else:
                log(f"   list: '{value[:40]}' typed in SmartRecruiters' {host} but no row was kept")
        except Exception:  # noqa: BLE001 - the stuck-field trace names it at Submit
            continue
    return picked
