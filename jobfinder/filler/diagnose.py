"""What a page held when a posting failed, for the failures whose cause is not known."""
from __future__ import annotations

import json
import re
import os
import time
from pathlib import Path

STATE_JS = r"""() => {
  const out = {url: location.href, title: document.title, ready: document.readyState, shadowRoots: 0};
  const all = [];
  const walk = root => {
    for (const el of root.querySelectorAll('*')) {
      all.push(el);
      if (el.shadowRoot) { out.shadowRoots++; walk(el.shadowRoot); }
    }
  };
  walk(document);
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const inputs = all.filter(e => e.tagName === 'INPUT' && !['hidden', 'submit', 'button', 'image', 'reset'].includes(e.type));
  const areas = all.filter(e => e.tagName === 'TEXTAREA'), selects = all.filter(e => e.tagName === 'SELECT');
  out.dom = {inputs: inputs.length, visibleInputs: inputs.filter(vis).length, files: inputs.filter(e => e.type === 'file').length,
             textareas: areas.length, selects: selects.length,
             buttons: all.filter(e => e.tagName === 'BUTTON' || e.getAttribute('role') === 'button').filter(vis).length,
             inShadow: inputs.filter(e => e.getRootNode() !== document).length};
  out.iframes = all.filter(e => e.tagName === 'IFRAME').slice(0, 8).map(f => {
    const r = f.getBoundingClientRect(); let h = '';
    try { h = new URL(f.src, location.href).host; } catch (e) { h = (f.src || '').slice(0, 40); }
    return {host: h, w: Math.round(r.width), h: Math.round(r.height), shown: vis(f)}; });
  const labelOf = el => {
    const by = el.getAttribute('aria-labelledby');
    let t = by ? by.split(/\s+/).map(id => { const n = el.getRootNode().getElementById && el.getRootNode().getElementById(id);
      return n ? n.innerText : ''; }).join(' ') : '';
    if (!t.trim() && el.id) { const l = (el.getRootNode().querySelector && el.getRootNode().querySelector('label[for="' + el.id + '"]'));
      t = l ? l.innerText : ''; }
    if (!t.trim()) { const row = el.closest('.input-row, [data-profile-item-tile], fieldset, .form-group, div');
      const l = row && row.querySelector('label, legend, .input-row__label'); t = l ? l.innerText : ''; }
    return (t || el.getAttribute('aria-label') || el.name || el.id || '').replace(/\s+/g, ' ').trim().slice(0, 80);
  };
  const messageOf = el => {
    const d = el.getAttribute('aria-describedby'); let t = '';
    if (d) t = d.split(/\s+/).map(id => { const n = el.getRootNode().getElementById && el.getRootNode().getElementById(id);
      return n ? n.innerText : ''; }).join(' ');
    if (!t.trim()) { const row = el.closest('.input-row, fieldset, .form-group');
      const m = row && row.querySelector('[class*=error], [role=alert], .help-message, [class*=invalid-feedback]');
      t = m ? m.innerText : ''; }
    return t.replace(/\s+/g, ' ').trim().slice(0, 120);
  };
  const invalid = [...inputs, ...areas, ...selects, ...all.filter(e => e.getAttribute('role') === 'combobox')]
    .filter(e => e.getAttribute('aria-invalid') === 'true' || (e.closest && e.closest('.input-row--invalid, .is-invalid, .has-error')));
  out.invalid = [...new Set(invalid)].slice(0, 12).map(e => ({label: labelOf(e), message: messageOf(e), shown: vis(e)}));
  out.requiredEmpty = [...inputs, ...areas, ...selects]
    .filter(e => vis(e) && (e.required || e.getAttribute('aria-required') === 'true') && !(e.value || '').trim() && e.type !== 'file'
                 && e.type !== 'radio' && e.type !== 'checkbox' && e.getAttribute('role') !== 'combobox')
    .slice(0, 12).map(e => labelOf(e));
  out.alerts = [...document.querySelectorAll('[role=alert], [aria-live=assertive], [class*=error-summary], [class*=fixer]')]
    .map(e => (e.innerText || '').replace(/\s+/g, ' ').trim()).filter(Boolean).slice(0, 4).map(t => t.slice(0, 160));
  const body = (document.body.innerText || '');
  out.bodyChars = body.length;
  const issues = body.match(/You have (\d+) issues?/i); out.issues = issues ? +issues[1] : null;
  const step = body.match(/step (\d+) of (\d+)/i); out.step = step ? step[0] : null;
  out.fieldsToFix = [...document.querySelectorAll('[data-profile-item-tile]')]
    .map(e => (e.getAttribute('aria-label') || '') + ' | ' + (e.innerText || '').replace(/\s+/g, ' ').slice(0, 80))
    .filter(t => /fields? to fix/i.test(t)).slice(0, 8);
  out.unnamedTiles = [...document.querySelectorAll('[data-profile-item-tile]')]
    .filter(e => /^Unnamed /i.test(e.getAttribute('aria-label') || '')).length;
  return out;
}"""


def state(page, discovered: int | None = None) -> dict:
    """The page's state as a dict (an {"error": ...} dict when the page cannot be read)."""
    try:
        st = page.evaluate(STATE_JS)
    except Exception as e:  # noqa: BLE001 - a page that will not answer is itself a finding
        return {"error": f"{type(e).__name__}: {str(e)[:100]}"}
    if discovered is None:
        try:
            from . import fields as F
            found = F.discover(page)
            discovered = len(found)
            st["discoveredVisible"] = len([f for f in found if f.get("visible")])
            st["discoveredInvalid"] = len([f for f in found if f.get("invalid")])
        except Exception:  # noqa: BLE001
            discovered = None
    st["discovered"] = discovered
    return st


def brief(page, discovered: int | None = None, st: dict | None = None) -> str:
    """One log line of state()."""
    st = st or state(page, discovered)
    if st.get("error"):
        return f"   diag: the page could not be read ({st['error']})"
    d = st.get("dom") or {}
    bits = [f"DOM {d.get('inputs', 0)} inputs ({d.get('visibleInputs', 0)} visible, {d.get('inShadow', 0)} in shadow roots, "
            f"{d.get('files', 0)} file), {d.get('textareas', 0)} text areas, {d.get('selects', 0)} lists",
            f"the bot's reader found {st.get('discovered')}" + (f" ({st.get('discoveredVisible')} visible, "
                                                              f"{st.get('discoveredInvalid')} flagged)"
                                                              if st.get("discoveredVisible") is not None else ""),
            f"ready={st.get('ready')}, {st.get('bodyChars')} characters of text"]
    if st.get("issues") is not None:
        bits.append(f"banner: {st['issues']} issue(s)")
    if st.get("step"):
        bits.append(st["step"])
    if st.get("invalid"):
        bits.append("marked invalid: " + "; ".join(f"{x['label'] or '?'}" + (f" ({x['message']})" if x.get("message") else "")
                                                   for x in st["invalid"][:5]))
    if st.get("requiredEmpty"):
        bits.append("required and empty: " + "; ".join(st["requiredEmpty"][:5]))
    if st.get("fieldsToFix"):
        bits.append("entries with fields to fix: " + "; ".join(st["fieldsToFix"][:3]))
    if st.get("unnamedTiles"):
        bits.append(f"{st['unnamedTiles']} unnamed profile entries")
    frames = [f"{f['host']} {f['w']}x{f['h']}{'' if f['shown'] else ' hidden'}" for f in (st.get("iframes") or [])]
    if frames:
        bits.append("frames: " + ", ".join(frames[:4]))
    return "   diag: " + " | ".join(bits)


STUCK_JS = r"""() => {
  const all = [];
  const walk = root => { for (const el of root.querySelectorAll('*')) { all.push(el); if (el.shadowRoot) walk(el.shadowRoot); } };
  walk(document);
  const vis = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const hosts = el => { const out = []; let n = el;
    while (n) { const r = n.getRootNode(); const h = r && r.host; if (!h) break; out.push(h.tagName.toLowerCase()); n = h; }
    return out; };
  const hostEl = el => { let n = el, last = null;
    while (n) { const r = n.getRootNode(); const h = r && r.host; if (!h) break; last = h; n = h; } return last; };
  const jfOf = el => { let n = el;
    for (let i = 0; n && i < 8; i++) { const v = n.getAttribute && n.getAttribute('data-jf-id'); if (v) return v;
      n = n.parentElement || (n.getRootNode() && n.getRootNode().host); }
    return ''; };
  const text = el => ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
  const labelOf = el => {
    const root = el.getRootNode();
    const by = el.getAttribute('aria-labelledby');
    let t = by ? by.split(/\s+/).map(id => text(root.getElementById && root.getElementById(id))).join(' ') : '';
    if (!t && el.id && root.querySelector) t = text(root.querySelector('label[for="' + el.id + '"]'));
    if (!t) t = el.getAttribute('aria-label') || '';
    // the nearest component that names the question (SmartRecruiters' <spl-radio-group> holds its words in a
    // <span slot="label-content">; the outermost host is the whole form, which named every radio group "(no label)")
    for (let n = el, i = 0; (!t || /^\W*$/.test(t)) && n && i < 8; i++) {
      const r = n.getRootNode(); const h = r && r.host; if (!h) break;
      t = h.getAttribute('aria-label') || h.getAttribute('label') || text(h.querySelector(':scope > [slot=label-content]')) || '';
      n = h; }
    const h = hostEl(el);
    if ((!t || /^\W*$/.test(t)) && h) t = h.getAttribute('aria-label') || h.getAttribute('label') || text(h.querySelector('[slot=label-content]')) || '';
    if (!t) { const row = el.closest('fieldset, .form-group, .input-row, [class*=question], [class*=field]');
      const l = row && row.querySelector('label, legend, [class*=label]'); t = text(l); }
    // Rippling: a placeholder name ("Select", a random id) takes the question written just before the field.
    const tt = String(t || el.name || el.id || '').trim();
    if (!tt || /^(select|choose|textbox)$/i.test(tt) || /^(customQuestions\.|field-\d+$)/.test(tt)
        || (/^[A-Za-z0-9_-]{8,14}$/.test(tt) && /(\d|-|[A-Z].*[A-Z])/.test(tt.slice(1)))) {
      const fld = el.closest && el.closest('[data-testid="field"]'); const prev = fld && fld.previousElementSibling;
      const q = text(prev); if (q && q.length >= 4 && q.length < 400) t = q; }
    return (t || el.name || el.id || '').replace(/\s+/g, ' ').trim().slice(0, 100);
  };
  const messageOf = el => {
    const d = el.getAttribute('aria-describedby'); const root = el.getRootNode(); let t = '';
    if (d) t = d.split(/\s+/).map(id => text(root.getElementById && root.getElementById(id))).join(' ');
    if (!t) { const row = el.closest('fieldset, .form-group, .input-row, [class*=question], [class*=field]');
      t = text(row && row.querySelector('[class*=error], [role=alert], [class*=invalid-feedback], .help-message')); }
    return t.slice(0, 140);
  };
  const isControl = e => /^(INPUT|TEXTAREA|SELECT)$/.test(e.tagName) || ['combobox', 'listbox', 'radiogroup', 'checkbox', 'textbox']
    .includes(e.getAttribute('role'));
  const marked = e => e.getAttribute('aria-invalid') === 'true' || e.hasAttribute('errorstate')
    || !!(e.closest && e.closest('.input-row--invalid, .is-invalid, .has-error, [class*=--error], [class*=error-state]'));
  // A react-select list (Greenhouse's new forms) keeps its typing box empty once a choice is made; the choice shows
  // in a sibling "single-value".
  const chosen = e => { const box = e.closest && e.closest('[class*=select__control], [class*="-control"], [class*=select-shell]');
    return !!(box && box.querySelector('[class*=single-value], [class*=multi-value]') && text(box.querySelector('[class*=single-value], [class*=multi-value]'))); };
  // A component's own value: SmartRecruiters' radio group, list and multi-select keep the pick on the component, not
  // in the box inside it.
  const COMP = /^(SPL-RADIO-GROUP|SPL-AUTOCOMPLETE|SPL-MULTISELECT-AUTOCOMPLETE|SPL-SELECT)$/;
  const compHolds = e => { for (let n = e, i = 0; n && i < 8; i++) {
      const r = n.getRootNode(); const h = r && r.host; if (!h) return false;
      if (COMP.test(h.tagName)) { const v = h.value;
        if (Array.isArray(v) ? v.length : (v !== undefined && v !== null && String(v) !== '')) return true;
        return !!h.querySelector('[role=radio][aria-checked=true]'); }
      n = h; } return false; };
  const groupHolds = e => e.getAttribute('role') === 'radiogroup' && (!!e.querySelector('[role=radio][aria-checked=true], input[type=radio]:checked')
    || [...e.querySelectorAll('slot')].some(s => s.assignedElements({flatten: true}).some(x =>
         x.getAttribute('aria-checked') === 'true' || (x.querySelector && x.querySelector('[role=radio][aria-checked=true]')))));
  // A list drawn as a <div role=combobox> shows its pick as its own text.
  const divHolds = e => !/^(INPUT|TEXTAREA|SELECT)$/.test(e.tagName) && e.getAttribute('role') === 'combobox'
    && !!text(e) && !/^(select|choose|please select)\b/i.test(text(e));
  // A Workday pill box keeps an empty search input beside its picks; Paylocity shows its pick beside the input.
  const pillHolds = e => !!(e.closest && e.closest('[data-automation-id=multiSelectContainer]')
      && e.closest('[data-automation-id=multiSelectContainer]').querySelector('[data-automation-id=selectedItem]'))
    || !!(e.closest && e.closest('.pcty-input-select-full-container')
      && (e.closest('.pcty-input-select-full-container').querySelector('.input-select-input-single-value') || {}).textContent
      && e.closest('.pcty-input-select-full-container').querySelector('.input-select-input-single-value').textContent.trim());
  const empty = e => (e.required || e.getAttribute('aria-required') === 'true') && !String(e.value || '').trim() && !divHolds(e)
    && !pillHolds(e)
    && !['file', 'radio', 'checkbox', 'hidden', 'submit', 'button'].includes(e.type || '') && !chosen(e)
    && !compHolds(e) && !groupHolds(e);
  const seen = new Set(), out = [];
  for (const e of all) {
    if (!isControl(e) || (e.type === 'hidden')) continue;
    const why = marked(e) ? 'marked invalid' : (vis(e) && empty(e) ? 'required and empty' : '');
    if (!why) continue;
    const jf = jfOf(e); const key = jf || (labelOf(e) + '|' + e.tagName);
    if (seen.has(key)) continue; seen.add(key);
    out.push({why, jf, label: labelOf(e), message: messageOf(e), shown: vis(e),
              control: {tag: e.tagName.toLowerCase(), type: e.type || '', role: e.getAttribute('role') || '',
                        cls: String(e.className || '').slice(0, 80), hosts: hosts(e).slice(0, 4),
                        autocomplete: e.getAttribute('aria-autocomplete') || '', expanded: e.getAttribute('aria-expanded') || ''},
              holds: String(e.value || '').slice(0, 80)});
    if (out.length >= 15) break;
  }
  return out;
}"""

STUCK_FILE = Path(__file__).resolve().parents[2] / "logs" / "stuck_fields.jsonl"


def _label_key(label) -> str:
    """A label as the form and the plan both give it: no star, no "(required)", spaces folded, lower case."""
    t = re.sub(r"\(required\)|[*✱]", " ", str(label or ""), flags=re.I)
    return " ".join(t.split()).lower()[:80]


def stuck(page, plan=None, job=None, outcome: str = "", log=None, record: bool = True) -> list[dict]:
    """Every field the form still marks or leaves empty, joined to the bot's plan for it; logged as `stuck:` lines and
    appended to logs/stuck_fields.jsonl. Never raises (a trace never stops a run); the tests set JF_NO_METRICS."""
    try:
        found = page.evaluate(STUCK_JS) or []
    except Exception:  # noqa: BLE001
        return []
    by_jf, by_label = {}, {}
    for p in plan or []:
        try:
            by_jf[str(p["field"].get("jf"))] = p
            by_label.setdefault(_label_key((p.get("q") or {}).get("label")), p)
        except Exception:  # noqa: BLE001
            continue
    rows = []
    for f in found:
        # The form is read again after the plan (a repair pass, a page that re-renders), and the ids it hands out then
        # can sit one place off the plan's. The field's own label wins; the id is the fallback.
        mine = _label_key(f.get("label"))
        p = by_label.get(mine) if mine else None
        if p is None:
            p = by_jf.get(str(f.get("jf") or ""))
            theirs = _label_key((p or {}).get("q", {}).get("label")) if p else ""
            if p is not None and mine and theirs and mine[:25] not in theirs and theirs[:25] not in mine:
                p = None                      # an id that now names another question: say so rather than mislead
        res = (p or {}).get("res") or {}
        src = ("decided" if res.get("decided") else "model" if res.get("model_text") else
               "remembered" if res.get("remembered") else res.get("method") or ("bank" if res else ""))
        row = {**f, "planned": None if not p else {
            "question": str((p.get("q") or {}).get("label") or "")[:120], "kind": (p.get("field") or {}).get("kind"),
            "action": res.get("action"), "value": str(res.get("value"))[:80] if res.get("value") is not None else None,
            "source": src, "category": res.get("category"), "held": res.get("verified"), "why": str(res.get("why") or "")[:100]}}
        rows.append(row)
        if log is not None:
            c = f.get("control") or {}
            ctl = c.get("tag", "") + (f"[{c['type']}]" if c.get("type") else "") + (f" role={c['role']}" if c.get("role") else "") \
                + (" in " + ">".join(reversed(c["hosts"])) if c.get("hosts") else "")
            plan_txt = ("not in the plan (the bot never saw this field)" if not p else
                        f"planned {res.get('action')} {str(res.get('value'))[:40]!r} ({src}"
                        + (", did not hold" if res.get("verified") is False else "") + ")")
            log(f"   stuck: {f.get('label') or '(no label)'} | {f['why']} | {ctl} | holds {f.get('holds')!r} | "
                f"{plan_txt}" + (f" | says {f['message']!r}" if f.get("message") else ""))
    if rows and record and os.environ.get("JF_NO_METRICS") != "1":   # (a snapshot's page record: record=False)
        try:
            STUCK_FILE.parent.mkdir(parents=True, exist_ok=True)
            with open(STUCK_FILE, "a", encoding="utf-8") as fh:
                for r in rows:
                    fh.write(json.dumps({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "company": (job or {}).get("company"),
                                         "title": (job or {}).get("title"), "url": getattr(page, "url", ""),
                                         "outcome": outcome, **r}, ensure_ascii=False) + "\n")
        except Exception:  # noqa: BLE001
            pass
    return rows


def save(page, path, log=None) -> dict:
    """Write state(page) as JSON at `path`, log its brief line, and return it. Never raises."""
    st = state(page)
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=1)
    except Exception:  # noqa: BLE001
        pass
    if log is not None:
        try:
            log(brief(page, st=st))
        except Exception:  # noqa: BLE001
            pass
    return st


def summary_of(path) -> dict:
    try:
        return json.loads(open(path, encoding="utf-8").read())
    except Exception:  # noqa: BLE001
        return {}


__all__ = ["state", "brief", "save", "summary_of", "stuck"]
