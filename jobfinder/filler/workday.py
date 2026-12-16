"""Workday's application wizard (the candidate site, *.myworkdayjobs.com).

What is different from a one-page form: - Steps: Create Account/Sign In, (Autofill with Resume), My Information, My
Experience, Application Questions, Voluntary Disclosures, (Self Identify), Review. The footer button
(pageFooterNextButton, formerly bottom-navigation-next-button) reads "Save and Continue", "Continue" or, on Review,
"Submit". - A transparent div[data-automation-id=click_filter] lies over some buttons (Sign In, Create Account,
sometimes the footer). A scripted .click() does nothing; a real click on the spot a person clicks does. - After a
failed Save and Continue an "Errors Found" block (errorHeading) and inline errorMessage / inputAlert lines appear. -
Answers can rebuild the page and reveal new questions, so a step is filled twice (fields.fill skips what already
holds its answer). The widgets themselves (list buttons drawn at the end of the page, search prompts, Month/Day/Year
boxes) are in fields.py."""
from __future__ import annotations

import re
import time

FOOTER = ('button[data-automation-id="pageFooterNextButton"], '
          'button[data-automation-id="bottom-navigation-next-button"]')
MARKERS = ('[data-automation-id=progressBar], [data-automation-id=applyFlowPage], '
           '[data-automation-id=adventureButton], [data-automation-id=pageFooterNextButton], '
           '[data-automation-id=bottom-navigation-next-button]')
WENT_WRONG = re.compile(r"something went wrong", re.I)

STEP_JS = r"""
() => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const page = document.querySelector('[data-automation-id^="applyFlow"][data-automation-id$="Page"]');
  const head = document.querySelector('h3[tabindex="-1"], h2[tabindex="-1"]');
  const active = document.querySelector('[data-automation-id=progressBarActiveStep]');
  const labels = active ? [...active.querySelectorAll('label')].map(txt) : [];
  return [page ? page.getAttribute('data-automation-id') : '', txt(head), labels.join(' | ')].join(' :: ');
}
"""
ERRORS_JS = r"""
() => {
  const txt = e => (e.innerText || e.textContent || '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const out = [...document.querySelectorAll('[data-automation-id=errorHeading], [data-automation-id=errorMessage], '
                                             + '[data-automation-id=inputAlert], button[data-automation-id=errorBanner]')]
    .filter(shown).map(txt);
  for (const f of document.querySelectorAll('[data-automation-id^="formField-"]'))
    if (/\bError:/.test(f.innerText || '')) out.push(txt(f).slice(0, 160));
  return [...new Set(out.filter(Boolean))].slice(0, 12);
}
"""
# The element a person's click lands on: the overlay over the button if there is one.
OVERLAY_JS = r"""
(el) => {
  document.querySelectorAll('[data-jf-click]').forEach(e => e.removeAttribute('data-jf-click'));
  let target = el;
  // The overlay that lies OVER this element, found by position. Taking the first overlay among its ancestors clicked
  // "Create Account" when asked to click "Sign In": both sit in the same container.
  el.scrollIntoView({block: 'center'});
  const r = el.getBoundingClientRect(), cx = r.x + r.width / 2, cy = r.y + r.height / 2;
  // What a person's click at the button's centre hits: an overlay there (Workday's click_filter) is clicked
  // instead; a hidden form's overlay, or one elsewhere in the container, is not.
  const top = document.elementFromPoint(cx, cy);
  const over = top && top.closest('[data-automation-id=click_filter]');
  if (over) target = over;
  target.setAttribute('data-jf-click', '1');
  return target !== el;
}
"""


# My Experience's repeated sections. With no resume parse and no earlier application on the tenant, Work Experience
# and Education open empty, with only an Add button; the bot never pressed it, so 11 of 22 employers it applied to
# through Workday got both sections blank, and their "Use My Last Application" copied the blanks. Each section is a
# group labelled "<Name>-section" holding an add-button; each entry a group labelled "<Name>-<n>-panel".
ENTRY_SECTIONS = {"work": ("Work-Experience", "Work Experience"), "education": ("Education", "Education")}
MAX_WORK_ENTRIES = 4
SECTION_JS = r"""
([key, title]) => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  document.querySelectorAll('[data-jf-add]').forEach(e => e.removeAttribute('data-jf-add'));
  let box = document.querySelector(`[aria-labelledby="${key}-section"]`);
  if (!box) {                    // no section label: the group whose own heading reads the section's name
    const head = [...document.querySelectorAll('h2, h3, h4, h5, legend, [role=heading]')]
      .find(h => shown(h) && txt(h).replace(/\*$/, '').trim().toLowerCase() === title.toLowerCase());
    box = head ? head.closest('[role=group], fieldset, section') : null;
  }
  if (!box || !shown(box)) return {found: false, entries: 0};
  const entries = [...box.querySelectorAll('[aria-labelledby]')]
    .filter(e => new RegExp(`^${key}-\\d+-panel$`, 'i').test(e.getAttribute('aria-labelledby'))).length;
  const add = [...box.querySelectorAll('button')].filter(b => shown(b) && !b.disabled
    && (b.getAttribute('data-automation-id') === 'add-button' || /^add( another)?$/i.test(txt(b))));
  if (!add.length) return {found: true, entries, add: false};
  add[add.length - 1].setAttribute('data-jf-add', '1');
  return {found: true, entries, add: true};
}
"""


def section_state(page, key: str) -> dict:
    """{found, entries, add} for one of ENTRY_SECTIONS; the section's Add button is marked data-jf-add."""
    name, title = ENTRY_SECTIONS[key]
    try:
        return page.evaluate(SECTION_JS, [name, title]) or {}
    except Exception:  # noqa: BLE001
        return {}


def add_entries(page, want: dict, log=None, first_seen: dict | None = None) -> dict:
    """Press Add in a My Experience section until it holds `want[key]` entries, but only in a section that held no entry
    when this page was first seen (`first_seen` keeps that count per section for the page; without it, a section must
    be empty now). A section that came with entries (Workday's resume parse, the last application) is left as it is:
    the bot's jobs could duplicate or reorder what is there. A form that hides Add until the new entry is saved gets one
    entry per call; the next fill pass, after save_entries, adds the next. Returns {key: entries added now}."""
    added = {}
    for key, n in want.items():
        state = section_state(page, key)
        if not n or not state.get("found"):
            continue
        had = state.get("entries", 0)
        if first_seen is not None:
            first_seen.setdefault(key, had)
            if first_seen[key]:
                continue
        elif had:
            continue
        made = had
        while made < n and state.get("add"):
            click(page, page.locator('[data-jf-add="1"]').first)
            grew = False
            for _ in range(20):                       # the entry's boxes are drawn a moment after the press
                page.wait_for_timeout(250)
                after = section_state(page, key)
                if after.get("entries", 0) > made:
                    grew, state = True, after
                    break
            if not grew:
                break
            made = state["entries"]
        if made > had:
            added[key] = made - had
            if log:
                log(f"  added {made - had} {ENTRY_SECTIONS[key][1]} entr{'y' if made - had == 1 else 'ies'} "
                    "to fill from the bank")
    return added


# An entry that counts only once its own Save, Done or OK is pressed (an inline Save under the entry, or the entry
# drawn in a dialog). Only buttons inside a Work Experience or Education entry, or inside a dialog that holds an entry's
# boxes, are pressed: never the page's Save and Continue.
SAVE_JS = r"""
() => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  document.querySelectorAll('[data-jf-save-entry]').forEach(e => e.removeAttribute('data-jf-save-entry'));
  const holders = [...document.querySelectorAll('[aria-labelledby]')]
    .filter(e => /^(work-experience|education)-\d+-panel$/i.test(e.getAttribute('aria-labelledby')));
  for (const d of document.querySelectorAll('[role=dialog], [aria-modal=true]'))
    if (/\b(job title|company|school or university|degree)\b/i.test(txt(d))) holders.push(d);
  let n = 0;
  for (const h of holders)
    for (const b of h.querySelectorAll('button'))
      if (shown(b) && !b.disabled && /^(save|done|ok)$/i.test(txt(b))
          && !b.closest('[data-automation-id=pageFooter]') && b.getAttribute('data-automation-id') !== 'pageFooterNextButton') {
        b.setAttribute('data-jf-save-entry', String(n++));
      }
  return n;
}
"""


def save_entries(page, log=None) -> int:
    """Press each entry's own Save / Done / OK (see SAVE_JS). Returns how many were pressed."""
    try:
        n = page.evaluate(SAVE_JS)
    except Exception:  # noqa: BLE001
        return 0
    pressed = 0
    for i in range(n or 0):
        loc = page.locator(f'[data-jf-save-entry="{i}"]')
        if not loc.count():
            continue
        try:
            click(page, loc.first)
            pressed += 1
            page.wait_for_timeout(400)
        except Exception:  # noqa: BLE001 - an entry left unsaved is caught by the read-back before the page is left
            pass
    if pressed and log:
        log(f"  saved {pressed} entr{'y' if pressed == 1 else 'ies'} with their own Save")
    return pressed


# What each entry of a section holds now: every box by its label, and the entry's own text (an entry folded into a
# summary line after its Save has no boxes left). Read before Save and Continue leaves the page (run._experience_gaps).
ENTRIES_JS = r"""
([key, title]) => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  let box = document.querySelector(`[aria-labelledby="${key}-section"]`);
  if (!box) {
    const head = [...document.querySelectorAll('h2, h3, h4, h5, legend, [role=heading]')]
      .find(h => shown(h) && txt(h).replace(/\*$/, '').trim().toLowerCase() === title.toLowerCase());
    box = head ? head.closest('[role=group], fieldset, section') : null;
  }
  if (!box || !shown(box)) return null;
  const panels = [...box.querySelectorAll('[aria-labelledby]')]
    .filter(e => new RegExp(`^${key}-\\d+-panel$`, 'i').test(e.getAttribute('aria-labelledby')));
  return panels.map(pn => {
    const boxes = {}, req = [];
    if (!pn.querySelector('[data-automation-id^="formField-"]')) {
      // Saved and shown, not editable: <label for="jobTitle">Job Title</label> beside <span
      // id="jobTitle">value</span>, "No Response" for an empty one. Read by label, never as one text.
      for (const l of pn.querySelectorAll('label[for]')) {
        const lab = txt(l).replace(/\*$/, '').trim();
        const t = pn.querySelector('#' + CSS.escape(l.getAttribute('for')));
        if (!lab || !t || /^(INPUT|TEXTAREA|SELECT|BUTTON)$/.test(t.tagName)) continue;
        const v = txt(t);
        boxes[lab] = /^no response$/i.test(v) ? '' : v;
      }
      return {boxes, req, readonly: true, text: txt(pn)};
    }
    for (const f of pn.querySelectorAll('[data-automation-id^="formField-"]')) {
      const raw = txt(f.querySelector('label, legend'));
      const lab = raw.replace(/\*$/, '').trim();
      if (!lab) continue;
      if (/\*$/.test(raw) || f.querySelector('[aria-required=true]')) req.push(lab);
      let v = '';
      const dates = [...f.querySelectorAll('[data-automation-id^="dateSection"][data-automation-id$="-input"]')];
      if (dates.length) {
        v = dates.map(d => {
          const disp = f.querySelector(`[data-automation-id="${d.getAttribute('data-automation-id').replace('-input', '-display')}"]`);
          const shownDigits = disp && /\d/.test(txt(disp)) ? txt(disp) : '';
          return (d.value || shownDigits || '').trim();
        }).filter(Boolean).join('/');
      } else {
        const c = f.querySelector('input[type=checkbox]');
        const i = f.querySelector('input[type=text], input:not([type]), textarea');
        const b = f.querySelector('button[aria-haspopup=listbox]');
        const pills = [...f.querySelectorAll('[data-automation-id=selectedItem]')].map(txt).filter(Boolean);
        if (c) v = c.checked ? 'Yes' : '';
        else if (pills.length) v = pills.join(', ');
        else if (b) v = /^select one$/i.test(txt(b)) ? '' : txt(b);
        else if (i) v = i.value || '';
      }
      boxes[lab] = v.trim();
    }
    return {boxes, req, text: txt(pn)};
  });
}
"""


CLEAR_JS = r"""
([key, n, label]) => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const panel = document.querySelector(`[aria-labelledby="${key}-${n}-panel"]`);
  if (!panel) return 0;
  let cleared = 0;
  for (const f of panel.querySelectorAll('[data-automation-id^="formField-"]')) {
    if (txt(f.querySelector('label, legend')).replace(/\*$/, '').trim().toLowerCase() !== label.toLowerCase()) continue;
    for (const i of f.querySelectorAll('input[type=text], input:not([type]), input[role=spinbutton], textarea')) {
      const set = Object.getOwnPropertyDescriptor(Object.getPrototypeOf(i), 'value').set;
      set.call(i, '');
      i.dispatchEvent(new Event('input', {bubbles: true}));
      i.dispatchEvent(new Event('change', {bubbles: true}));
      cleared++;
    }
  }
  return cleared;
}
"""


DELETE_JS = r"""
([key, n]) => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  document.querySelectorAll('[data-jf-delete]').forEach(e => e.removeAttribute('data-jf-delete'));
  const panel = document.querySelector(`[aria-labelledby="${key}-${n}-panel"]`);
  if (!panel) return false;
  const b = [...panel.querySelectorAll('button')].find(x => /^delete$/i.test(txt(x)) || /^delete\b/i.test(x.getAttribute('aria-label') || ''));
  if (!b) return false;
  b.setAttribute('data-jf-delete', '1');
  return true;
}
"""


def delete_entry(page, key: str, n: int) -> bool:
    """Press entry `n`'s own Delete and wait for the section to hold one entry fewer."""
    name = ENTRY_SECTIONS[key][0]
    before = section_state(page, key).get("entries", 0)
    try:
        if not page.evaluate(DELETE_JS, [name, n]):
            return False
        click(page, page.locator('[data-jf-delete="1"]').first)
    except Exception:  # noqa: BLE001
        return False
    for _ in range(20):
        page.wait_for_timeout(250)
        if section_state(page, key).get("entries", 0) < before:
            return True
    return False


def clear_box(page, key: str, n: int, label: str) -> bool:
    """Empty one box of entry `n` of a section (a wrong value the bot itself typed, before it is filled again)."""
    try:
        return bool(page.evaluate(CLEAR_JS, [ENTRY_SECTIONS[key][0], n, label]))
    except Exception:  # noqa: BLE001
        return False


SKILLS_JS = r"""
() => {
  const txt = e => (e ? (e.innerText || e.textContent || '') : '').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const rx = /^\W*((type to add|add|enter|list|select)\s+(your\s+|relevant\s+|key\s+)?skills?|skills)\W*$/i;
  for (const f of document.querySelectorAll('[data-automation-id^="formField-"]')) {
    if (!shown(f) || !rx.test(txt(f.querySelector('label, legend')).replace(/\*$/, '').trim())) continue;
    if (!f.querySelector('[data-uxi-widget-type=selectinput]')) continue;
    return [...f.querySelectorAll('[data-automation-id=selectedItem]')]
      .map(p => txt(p.querySelector('[data-automation-id=promptOption]') || p)).filter(Boolean);
  }
  return null;
}
"""


def read_skills(page) -> list[str] | None:
    """The picks Workday's skills box shows, or None when the page has no skills box."""
    try:
        return page.evaluate(SKILLS_JS)
    except Exception:  # noqa: BLE001
        return None


def read_entries(page, key: str) -> list[dict] | None:
    """[{boxes: {label: value}, req: [labels of required boxes], text, readonly}] for each entry of one of
    ENTRY_SECTIONS, or None when the page has no such section. An entry shown but not editable (the Review step) is
    read by its labels and values and marked readonly."""
    name, title = ENTRY_SECTIONS[key]
    try:
        return page.evaluate(ENTRIES_JS, [name, title])
    except Exception:  # noqa: BLE001
        return None


def is_workday(page) -> bool:
    try:
        return "myworkday" in (page.url or "") or page.locator(MARKERS).count() > 0
    except Exception:  # noqa: BLE001
        return False


def footer(page):
    """The footer button and its text ("Save and Continue", "Submit"...)."""
    loc = page.locator(FOOTER)
    for i in range(loc.count()):
        b = loc.nth(i)
        try:
            text = re.sub(r"\s+", " ", b.inner_text()).strip()
        except Exception:  # noqa: BLE001
            continue
        box = b.bounding_box()
        if box and box["width"] > 0:
            return b, text
    return None, ""


def click(page, loc) -> None:
    """A real click where a person would click: on the click_filter overlay
    when one covers the button, else on the button itself."""
    handle = loc.element_handle()
    covered = page.evaluate(OVERLAY_JS, handle)
    target = page.locator('[data-jf-click="1"]').first
    before = page.url
    try:
        target.click(timeout=8000)
    except Exception:  # noqa: BLE001 - something else on top: click the spot itself
        if page.url != before or not target.count():
            return               # the press went through and the page moved on: there is nothing to press again
        target.click(timeout=8000, force=True)
    if covered:
        page.wait_for_timeout(300)


def step(page) -> str:
    try:
        return page.evaluate(STEP_JS)
    except Exception:  # noqa: BLE001
        return ""


def errors(page) -> list[str]:
    try:
        return page.evaluate(ERRORS_JS)
    except Exception:  # noqa: BLE001
        return []


def went_wrong(page) -> bool:
    try:
        return bool(WENT_WRONG.search(page.inner_text("body")[:4000]))
    except Exception:  # noqa: BLE001
        return False


def advance(page, timeout: float = 20) -> str:
    """Press the footer button and wait: "moved" (a new step), "errors",
    "wrong" (Workday's "Something went wrong"), or "stuck" (pressed twice,
    nothing happened)."""
    before = step(page)
    for press in range(2):
        btn, _ = footer(page)
        if not btn:
            return "stuck"
        click(page, btn)
        end = time.time() + timeout / 2
        while time.time() < end:
            page.wait_for_timeout(500)
            if step(page) != before:
                page.wait_for_timeout(800)          # fields arrive in batches
                return "moved"
            if errors(page):
                return "errors"
            if went_wrong(page):
                return "wrong"
        # The first press often sends nothing; press once more.
    return "stuck"


BACK = '[data-automation-id="pageFooterBackButton"], [data-automation-id="bottom-navigation-previous-button"]'
UPLOAD_BOX = '[data-automation-id="file-upload-input-ref"]'
UPLOADED_ITEM = '[data-automation-id="file-upload-item"]'


def attach_on_earlier_page(page, path: str, log=print) -> bool:
    """A file asked about on a later page than the upload box: back to the page with the box (My Experience), the file
    added beside the resume, and forward one page. True once the file is listed. Nothing is removed."""
    try:
        for _ in range(3):
            if page.locator(UPLOAD_BOX).count():
                break
            back = page.locator(BACK)
            if not back.count():
                return False
            before = step(page)
            click(page, back.first)
            for _ in range(30):
                page.wait_for_timeout(500)
                if step(page) != before:
                    break
            page.wait_for_timeout(800)
        box = page.locator(UPLOAD_BOX)
        if not box.count():
            return False
        had = page.locator(UPLOADED_ITEM).count()
        name = str(path).replace("\\", "/").rsplit("/", 1)[-1]
        listed = page.locator(UPLOADED_ITEM).filter(has_text=name).count() > 0      # a draft that kept it
        if not listed:
            box.first.set_input_files(str(path))
            for _ in range(40):
                page.wait_for_timeout(500)
                if page.locator(UPLOADED_ITEM).count() > had:
                    listed = True
                    break
        moved = advance(page)
        if moved != "moved":
            log(f"   the page after the added file did not go on ({moved})")
        return listed
    except Exception as e:  # noqa: BLE001 - the statement then stays unanswered
        log(f"   file not added on the earlier page: {type(e).__name__}")
        return False


RESUME_BOX = '[data-fkit-id^="resumeAttachments"]'      # every tenant's resume box
UPLOADED_NAME = '[data-automation-id="file-upload-item-name"]'
DELETE_FILE = '[data-automation-id="delete-file"]'
_A_RESUME = re.compile(r"r[eé]sum[eé]|(?<![a-z])cv(?![a-z])", re.I)
_NOT_A_RESUME = re.compile(r"cover|letter|transcript", re.I)


_SIZE = re.compile(r"(\d[\d.,]*)\s*(KB|MB|B)(?![a-z])")        # "498.86 KB", run into the next word by the page


def size_kb(text: str) -> float | None:
    """The size a box prints beside an uploaded file, in KB, or None."""
    m = _SIZE.search(text or "")
    if not m:
        return None
    try:
        n = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    return n * {"KB": 1.0, "MB": 1024.0, "B": 1 / 1024}[m.group(2)]


def same_size(listed_kb: float | None, chosen_kb: float | None) -> bool:
    """A size the box prints (two decimals of KB; MB for a big file) against the file's own. An unknown size agrees."""
    if listed_kb is None or chosen_kb is None:
        return True
    return abs(listed_kb - chosen_kb) <= (0.02 if chosen_kb < 1024 else 11.0)


def stale_resumes(items: list[tuple[str, float | None]], chosen: str, chosen_kb: float | None) -> list[int]:
    """Positions of the listed files that are a resume but not the chosen file: another name, or the chosen name with
    another size, which is an older copy of it."""
    want = chosen.strip().lower()
    out = []
    for i, (name, kb) in enumerate(items):
        if not _A_RESUME.search(name) or _NOT_A_RESUME.search(name):
            continue
        if name.strip().lower() != want or not same_size(kb, chosen_kb):
            out.append(i)
    return out


def swap_resume(page, resume: str, log=print) -> bool:
    import os
    try:
        if not page.locator(RESUME_BOX).count():
            return False
        box = page.locator(RESUME_BOX).first
        want = str(resume).replace("\\", "/").rsplit("/", 1)[-1]
        try:
            kb = os.path.getsize(str(resume)) / 1024
        except OSError:
            kb = None

        def listed() -> list[tuple[str, float | None]]:
            items = box.locator(UPLOADED_ITEM)
            return [(" ".join(items.nth(i).locator(UPLOADED_NAME).first.inner_text().split()),
                     size_kb(items.nth(i).inner_text())) for i in range(items.count())]

        def has_it() -> bool:
            return any(n.lower() == want.lower() and same_size(s, kb) for n, s in listed())

        removed = []
        for _ in range(8):
            items = listed()
            bad = stale_resumes(items, want, kb)
            if not bad:
                break
            name, size = items[bad[0]]
            click(page, box.locator(UPLOADED_ITEM).nth(bad[0]).locator(DELETE_FILE).first)
            removed.append(f"{name} ({size:.2f} KB)" if size else name)
            for _ in range(20):
                page.wait_for_timeout(300)
                if len(listed()) < len(items):
                    break
            else:
                break                                   # it would not go; the box is filled as it is
        if not removed:
            return False
        added = has_it()
        if not added:
            up = box.locator(UPLOAD_BOX)
            if up.count():
                up.first.set_input_files(str(resume))
                for _ in range(30):
                    page.wait_for_timeout(500)
                    if has_it():
                        added = True
                        break
        log(f"   resume box: {'the chosen resume is in' if added else 'THE CHOSEN RESUME DID NOT GO IN'}; "
            f"removed {', '.join(removed)}")
        return True
    except Exception as e:  # noqa: BLE001 - the page is then filled as it is
        log(f"   the older resume was not replaced: {type(e).__name__}")
        return False
