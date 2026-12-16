"""Finding a form's fields in the page and filling them.

`discover(page)` runs DISCOVER_JS in the page. It tags every field (or group of radios/checkboxes/buttons) with
data-jf-id and returns, per field, the question text, kind, options and whether it is required, in the shape
answers.resolve() takes."""
from __future__ import annotations

import re

from . import shadow
from . import waits

DISCOVER_JS = r"""
() => {
  // An icon's fallback text is never part of a label.
  const txt = el => (el ? (el.innerText || el.textContent || '') : '').replace(/SVGs? (are )?not supported by this browser\.?/ig, ' ').replace(/\s+/g, ' ').trim();
  const shown = el => { const s = getComputedStyle(el); const r = el.getBoundingClientRect();
    return s.display !== 'none' && s.visibility !== 'hidden' && (r.width > 0 || r.height > 0); };
  const forms = [...document.querySelectorAll('form')];
  const count = f => f.querySelectorAll('input, select, textarea, [role=combobox]').length;
  const best = forms.sort((a, b) => count(b) - count(a))[0];
  const root = best && count(best) >= Math.max(3, count(document.body) * 0.6) ? best : document.body;
  const labelFor = el => {
    // Greenhouse's upload box labels its hidden file input with the button's word ("Attach"); the field's name is on
    // the group around it ("Cover Letter").
    if (el.type === 'file' && el.id) {
      const own = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (own && /^\s*(attach|upload|browse|choose( a)? file|select( a)? file|add file)\s*$/i.test(txt(own))) {
        const g = el.closest('[aria-labelledby]');
        const t = g ? g.getAttribute('aria-labelledby').split(/\s+/).map(i => txt(document.getElementById(i))).filter(Boolean).join(' ') : '';
        if (t) return t;
      }
    }
    if (el.id) { const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l && txt(l)) return txt(l); }
    const lb = el.getAttribute('aria-labelledby');
    if (lb) { const t = lb.split(/\s+/).map(i => txt(document.getElementById(i))).filter(Boolean).join(' '); if (t) return t; }
    if (el.type === 'file') {   // Workday: aria-labelledby sits on the upload block around the input ("Please submit your transcript")
      const blk = el.closest('[aria-labelledby]');
      const t = blk ? blk.getAttribute('aria-labelledby').split(/\s+/).map(i => txt(document.getElementById(i))).filter(Boolean).join(' ') : '';
      if (t) return t;
    }
    const wrap = el.closest('label');
    if (wrap) {           // Lever wraps selects in their label: drop the control's own text (its options)
      const c = wrap.cloneNode(true); c.querySelectorAll('select, option, input, textarea').forEach(x => x.remove());
      const inner = c.querySelector('.application-label, [class*="label"], legend');   // Lever: <label><div class=application-label>Race</div><select>...
      if (inner && txt(inner)) return txt(inner);
      if (txt(c)) return txt(c);
    }
    return '';
  };
  const questionNear = (start, skip, levels) => {
    // A question drawn as a component of its own: its heading is the question. Only a custom element whose name says
    // "question"; a page's own h1 is never a field's label.
    for (let a = start, i = 0; a && i < 12; a = a.parentElement, i++) {
      if (a.tagName && a.tagName.includes('-') && /question/i.test(a.tagName)) {
        const h = [...a.querySelectorAll('h1, h2, h3, h4, h5, h6, legend')].map(txt).find(t => t && !skip.has(t));
        if (h) return h;
        break;
      }
    }
    for (let box = start, i = 0; box && i < (levels || 7); box = box.parentElement, i++) {
      const cands = box.querySelectorAll('legend, label, .application-label, [class*="label"], [class*="Label"], [class*="question"], h3, h4');
      for (const c of cands) {
        const t = txt(c);
        if (!t || skip.has(t) || c.querySelector('input, select, textarea')) continue;
        // MUI's outlined box carries a legend holding only a zero-width space. Text with no letter or digit is no
        // question: look further.
        if (!/[\p{L}\p{N}]/u.test(t)) continue;
        // An icon's fallback text is no question.
        if (c.closest('svg') || /^SVGs? (are )?not supported/i.test(t)) continue;
        if (c.closest('[data-jf-opt]')) continue;
        // Text hidden from screen readers is decoration.
        if (c.closest('[aria-hidden=true]')) continue;
        // Another text box's own label is not this field's question (Epic's
        // consent checkbox read "First Name", seven levels up).
        if (c.tagName === 'LABEL' && c.htmlFor) {
          const tg = document.getElementById(c.htmlFor);
          if (tg && start && !start.contains(tg) && tg.matches('input:not([type=checkbox]):not([type=radio]):not([type=hidden]), select, textarea')
              && shown(tg)) continue;
          // ...nor a tick box's.
          if (tg && start && !start.contains(tg) && tg.matches('input[type=checkbox], input[type=radio]')) continue;
        }
        return t;
      }
    }
    return '';
  };
  // Ashby marks a required question by a class on its title ("_required_f7cvd_91"), Lever by a ".required" mark.
  const classRequired = el => { const ent = el.closest('[data-field-path], .application-question');
    const lab = ent && ent.querySelector('label, legend');
    return !!((lab && /(^|[\s_-])required($|[\s_-])/i.test(lab.className || '')) || (ent && ent.querySelector('abbr[title=required], .required'))); };
  // Paylocity's screening questions say "(required)" beside the label, not in it (<p><label>Did you serve in the U.S.
  // military? ...</label> (required)</p><textarea>): two were read as optional and skipped, and the step came back
  // with "Question Required" under each until the posting failed. Read from the smallest block around the field that
  // holds no other field.
  const saidRequired = el => {
    const own = el.id && document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
    if (own && own.querySelector('[class*="label--required"]')) return true;
    for (let b = el.parentElement, i = 0; b && i < 3; b = b.parentElement, i++) {
      // A field's own small block only: on SmartRecruiters' page the body holds one plain input (the profile image)
      // and a section's star elsewhere, and the image box was read as required.
      if (b === document.body || b.tagName === 'FORM' || (b.textContent || '').length > 600) return false;
      const ctl = [...b.querySelectorAll('input:not([type=hidden]), select, textarea')];
      const kinds = new Set(ctl.map(c => (c.type === 'radio' || c.type === 'checkbox') ? 'group:' + c.name : c));
      if (kinds.size > 1) return false;
      if (/\(required\)/i.test(b.textContent || '')) return true;
      // Rippling puts the star in an element of its own beside the label: <span id="field-9-label">Résumé</span>
      // <span>*</span>.
      if ([...b.querySelectorAll('span, sup, abbr, strong')].some(s => (s.textContent || '').trim() === '*' && !s.closest('button')))
        return true;
      // Pinpoint marks a required question by a class on its label's title: <span class="external-form__label--title
      // external-form__label--required">. Read as optional, three lists, five yes/no questions and State were
      // skipped, and Submit was refused twice (45 minutes on one posting).
      if (b.querySelector('label [class*="label--required"], label[class*="label--required"]')) return true;
    }
    return false; };
  // Workable keeps `required` on a hidden companion input named after its block
  const workableRequired = el => { const b = el.closest && el.closest('[data-ui][data-input-type]');
    return !!b && !!b.querySelector('input[name="' + CSS.escape(b.getAttribute('data-ui')) + '"][required]'); };
  const required = (el, label) => !!(el.required || el.getAttribute('aria-required') === 'true' || /[*✱]/.test(label)
    || classRequired(el) || saidRequired(el) || workableRequired(el));
  // Every discovery numbers the fields afresh from jf0.
  document.querySelectorAll('[data-jf-id], [data-jf-opt]').forEach(e => { e.removeAttribute('data-jf-id'); e.removeAttribute('data-jf-opt'); });
  const out = []; let n = 0; const seen = new Set();
  const tag = (el, id, opt) => { el.setAttribute('data-jf-id', id); if (opt !== undefined) el.setAttribute('data-jf-opt', opt); };
  const finish = () => {                     // page order, so sections (Education, Employment) read in sequence
    const first = f => document.querySelector('[data-jf-id="' + f.jf + '"]');
    // The repeated section a field sits in (Workday: "Work-Experience-1-panel",
    // "Education-1-panel"), from the nearest labelled group around it.
    for (const f of out) {
      let g = first(f); g = g && g.closest('[role=group][aria-labelledby]');
      while (g && /^(hiddenDateValueId|radio-label|label)/.test(g.getAttribute('aria-labelledby') || ''))
        g = g.parentElement && g.parentElement.closest('[role=group][aria-labelledby]');
      f.group = g ? g.getAttribute('aria-labelledby') : '';
    }
    for (const f of out) {
      const e = first(f);
      const bad = !!(e && (e.getAttribute('aria-invalid') === 'true' ||
        e.classList.contains('is-invalid') ||
        e.closest('.input-row--invalid, [aria-invalid="true"], [data-invalid="true"], [class*="--invalid"], ' +
                  '.form-group.form-error, .form-group.has-error')));
      if (bad && f.visible !== false) {
        f.invalid = true; f.required = true;
        // What the form says is wrong with it ("The value must have at least 5 characters."), from the element the
        // field points at or from an error line in its own row.
        const ids = (e.getAttribute('aria-describedby') || '').split(/\s+/).filter(Boolean);
        let msg = ids.map(i => { const n = document.getElementById(i); return n ? (n.innerText || n.textContent || '') : ''; })
                     .join(' ').trim();
        if (!msg) {
          const row = e.closest('.input-row--invalid, [class*="--invalid"], .form-group, .field');
          const m = row && row.querySelector('[class*="error" i], [role=alert]');
          msg = m ? (m.innerText || m.textContent || '') : '';
        }
        if (msg) f.error = msg.replace(/\s+/g, ' ').trim().slice(0, 200);
      }
    }
    // Rippling writes each custom question in a block of its own just before the field's <div data-testid="field">,
    // and the control itself is named "Select", by a random name ("nYEJ-Spz-Q") or by its question's id: "What is
    // your current salary expectation?" was read as nYEJ-Spz-Q and given an essay, and the sponsorship list, read as
    // "Select", went to a gender rule. A placeholder label takes that text.
    const weak = l => { const t = String(l || '').replace(/[*✱]/g, '').trim();
      return !t || /^(select|choose|choose one|textbox)$/i.test(t) || /^(customQuestions\.|field-\d+$)/.test(t)
        || (/^[A-Za-z0-9_-]{8,14}$/.test(t) && /(\d|-|[A-Z].*[A-Z])/.test(t.slice(1)) && !/\s/.test(t)); };
    for (const f of out) {
      if (!weak(f.label)) continue;
      const e = first(f); const fld = e && e.closest('[data-testid="field"]');
      const prev = fld && fld.previousElementSibling;
      const q = prev ? (prev.innerText || prev.textContent || '').replace(/\s+/g, ' ').trim() : '';
      if (q && q.length >= 4 && q.length < 400) f.label = q + (f.required && !/[*✱]/.test(q) ? ' *' : '');
    }
    const site = out.filter(f => { const e = first(f);
      return !(e && e.closest('footer, [role=contentinfo], [class*="newsletter" i], [id*="newsletter" i]')); });
    return site.sort((a, b) => { const x = first(a), y = first(b);
      return x && y && (x.compareDocumentPosition(y) & Node.DOCUMENT_POSITION_PRECEDING) ? 1 : -1; });
  };

  // radio and checkbox groups, by name
  const groups = {};
  for (const el of root.querySelectorAll('input[type=radio], input[type=checkbox]')) {
    // Ashby draws Yes / No as two buttons beside a hidden checkbox the page ignores: the buttons are the field.
    if (el.type === 'checkbox' && el.closest('[class*="input-yesno"], [class*="_yesno_"]')) { seen.add(el); continue; }
    // Ashby names each box of a checkbox group by its own text ("January 2027"); the fieldset is the question.
    const named = el.type === 'checkbox' && el.closest('[role=group][aria-labelledby], [role=group][aria-label]');
    const cg = el.type === 'checkbox' && (el.closest('fieldset[class*="checkbox-group"], fieldset[data-automation-id$="CheckboxGroup"]')
      || (named && named.querySelectorAll('input[type=checkbox]').length > 1 ? named : null));
    if (cg && !cg.dataset.jfGroup) cg.dataset.jfGroup = 'cg' + (n++);
    // Radios with no name, each in a wrapper of its own: the group is the nearest block that holds more than one of
    // them. (Told apart by the length of a wrapper's markup, the "Yes" of two questions made one group and their "No"
    // another.)
    let holder = el.name ? null : el.closest('fieldset, [role=radiogroup], [role=group]');
    if (!el.name && !holder && el.type === 'radio')
      for (let b = el.parentElement, i = 0; b && i < 8; b = b.parentElement, i++)
        if (b.querySelectorAll('input[type=radio]').length > 1) { holder = b; break; }
    if (holder && el.type === 'radio' && !holder.dataset.jfGroup) holder.dataset.jfGroup = 'rg' + (n++);
    const key = cg ? cg.dataset.jfGroup : el.name || (holder && el.type === 'radio' ? holder.dataset.jfGroup
      : '_' + (holder || el.parentElement).outerHTML.length);
    (groups[key] = groups[key] || []).push(el);
  }
  for (const [key, els] of Object.entries(groups)) {
    const id = 'jf' + (n++);
    const opts = els.map((el, i) => { tag(el, id, i); seen.add(el); return labelFor(el) || el.value; });
    const fs = els[0].closest('fieldset');
    // A legend over a whole section ("3. Questions" over five yes/no questions, Pinpoint) names the section, not this
    // group: it counts only when the fieldset holds no other control.
    const alone = fs && [...fs.querySelectorAll('input:not([type=hidden]), select, textarea')].every(x => els.includes(x));
    let legend = fs && alone && fs.querySelector('legend') ? txt(fs.querySelector('legend')) : '';
    // Workday's CheckboxGroup fieldset has no legend; the question is the legend of the fieldset around it.
    const outer = !legend && fs && !fs.querySelector('legend') && fs.parentElement && fs.parentElement.closest('fieldset');
    if (outer && [...outer.querySelectorAll('input:not([type=hidden]), select, textarea')].every(x => els.includes(x))
        && outer.querySelector('legend')) legend = txt(outer.querySelector('legend'));
    let common = els[0].parentElement;
    while (common && !els.every(e => common.contains(e))) common = common.parentElement;
    // Workable names a radio group by aria-labelledby on its fieldset; the inputs' name is a code ("QA_12794212"),
    // which the model was then asked to answer blind.
    const lbg = els[0].closest('[role=radiogroup][aria-labelledby], fieldset[aria-labelledby], [role=group][aria-labelledby]');
    const lbIds = lbg ? lbg.getAttribute('aria-labelledby').split(/\s+/).filter(Boolean) : [];
    const byIds = lbIds.map(i => document.getElementById(i)).filter(Boolean).map(txt).join(' ').trim();
    // Google: the group carries its question in aria-label ("Do you need work sponsor in the country of
    // employment?"); the search below took the previous group's last option ("Not sure") instead, and a remembered
    // Yes for "Not sure" answered the sponsorship question Yes.
    const lag = els[0].closest('[role=radiogroup][aria-label], fieldset[aria-label], [role=group][aria-label]');
    let byAria = lag && els.every(e => lag.contains(e)) ? (lag.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim() : '';
    // ... but "Minimum Qualifications radio input" names a widget, not a question.
    if (/\bradio\b|\binput\b|\bradiogroup\b|^\s*(?:options?|choices?|select one)\s*$/i.test(byAria)) byAria = '';
    const lbEl = lbIds.length && document.getElementById(lbIds[0]);
    const lbRow = lbEl && lbEl.closest('label, div') && lbEl.closest('label, div').parentElement;
    const starred = !!(lbRow && [...lbRow.querySelectorAll('span, strong')].some(e => txt(e) === '*'));
    // A group drawn inside the label that names it (Paylocity: <label>How did you hear about us?<div role=radiogroup>
    // ... </div></label>): the label's own words, without the group. The search below skips a label that holds
    // inputs, so the group took a neighbour's name and went unanswered.
    const around = common && common.closest('label');
    let wrapText = '';
    if (around && els.every(e => around.contains(e))) {
      const c = around.cloneNode(true);
      c.querySelectorAll('[role=radiogroup], [role=group], fieldset, input, select, textarea, label').forEach(x => x.remove());
      wrapText = (c.textContent || '').replace(/\s+/g, ' ').trim();
    }
    // A group whose question is plain text in the group's own block (Paylocity: <p><span>Do you currently hold or
    // have you previously held a U.S. security clearance?</span> (required)</p>, then the radios): no label, legend
    // or heading names it, so the search below climbed to the page and took the first question's label. "Are you
    // legally authorized to work in the United States?" was then answered a second time, with "Yes, I currently hold
    // an active clearance - Top Secret / SCI". Only when nothing within three blocks names the group.
    let lead = '';
    if (common && els.length > 1 && !legend && !byIds && !byAria && !questionNear(common, new Set(opts), 3)) {
      for (const c of common.children) {
        if (c.contains(els[0])) break;
        if (!c.querySelector('input, select, textarea')) lead += ' ' + txt(c);
      }
      lead = lead.replace(/\s+/g, ' ').trim();
    }
    // A lone box with no label of its own whose block holds only it and a sentence (Breezy's SMS consent: <li><input
    // type=checkbox><span>By providing your phone number you agree to receive ... text messages ...</span></li>): the
    // sentence is the question, not the first heading of the section.
    let beside = '';
    // (Not a box that names itself by aria-label: Apple's progress-bar step "Add Resume Step , completed" is told apart
    // by that name, and the block's run-together text "Add ResumeStep , completed" was read as a question.)
    if (els.length === 1 && els[0].type === 'checkbox' && !labelFor(els[0]) && !els[0].getAttribute('aria-label')
        && els[0].parentElement
        && els[0].parentElement.querySelectorAll('input:not([type=hidden]), select, textarea').length === 1) {
      const c = els[0].parentElement.cloneNode(true);
      c.querySelectorAll('input, select, textarea, script, style').forEach(x => x.remove());
      beside = (c.textContent || '').replace(/\s+/g, ' ').trim();
      if (beside.split(/\s+/).length < 4 || beside.length > 600) beside = '';
    }
    const label = legend || byIds || (byAria.length > 3 ? byAria : '') || (wrapText.length > 3 ? wrapText : '') || (lead.length >= 15 ? lead : '')
      || beside || questionNear(common, new Set(opts)) || (els.length === 1 ? opts[0] : key);
    // Custom-styled boxes hide the real input; the box counts as shown when its label or wrapper is.
    const seenBox = e => shown(e) || (e.id && document.querySelector('label[for="' + CSS.escape(e.id) + '"]') &&
      shown(document.querySelector('label[for="' + CSS.escape(e.id) + '"]'))) || (e.parentElement && shown(e.parentElement));
    // A lone unlabelled checkbox (Ashby's Yes/No questions: value "on") is a yes/no question.
    if (els.length === 1 && els[0].type === 'checkbox' && (!labelFor(els[0]) || opts[0] === 'on')) {
      out.push({jf: id, kind: 'boolean', control: 'checkbox-bool', label, options: [],
                required: required(els[0], label), visible: seenBox(els[0])});
      continue;
    }
    // A lone box whose own label is a statement, with no legend over it
    // (Workday's "I have a preferred name", "I currently work here", a consent
    // line): the statement is the question, answered yes or no.
    if (els.length === 1 && els[0].type === 'checkbox' && !legend && opts[0].split(/\s+/).length >= 4) {
      // A label that only introduces what follows ("I agree to the following terms:", Crelate) takes the terms beside
      // it, so the question says what is agreed to.
      let said = opts[0];
      const own = els[0].id && document.querySelector('label[for="' + CSS.escape(els[0].id) + '"]');
      const nxt = own && /:\s*$/.test(txt(own)) ? own.nextElementSibling : null;
      if (nxt && !nxt.querySelector('input, select, textarea') && txt(nxt)) said = (said + ' ' + txt(nxt)).slice(0, 500);
      out.push({jf: id, kind: 'boolean', control: 'checkbox-bool', label: said, options: [],
                required: required(els[0], said), visible: seenBox(els[0])});
      continue;
    }
    const kind = els[0].type === 'radio' ? 'select' : (els.length > 1 ? 'multiselect' : 'select');
    out.push({jf: id, kind, control: els[0].type, label, options: opts,
              required: required(els[0], label) || starred
                || !!els[0].closest('[role=radiogroup][aria-required=true], [role=group][aria-required=true]'),
              visible: els.some(seenBox)});
  }
  // custom radio/checkbox widgets: role=radio / role=checkbox elements that are not inputs
  const roleGroups = new Map();
  for (const el of root.querySelectorAll('[role=radio], [role=checkbox]')) {
    if (el.tagName === 'INPUT' || seen.has(el)) continue;
    // Workable wraps each native radio in a <div role=radio>: the inputs are the field already.
    const own = el.querySelector('input[type=radio], input[type=checkbox]');
    if (own && seen.has(own)) { seen.add(el); continue; }
    // Jobvite puts an <i role="radio"> icon beside the native radio in the same <label>.
    const row = el.closest('label');
    const twin = row && row.querySelector('input[type=radio], input[type=checkbox]');
    if (twin && seen.has(twin)) { seen.add(el); continue; }
    const g = el.closest('[role=radiogroup], [role=group]') || el.parentElement;
    (roleGroups.get(g) || roleGroups.set(g, []).get(g)).push(el);
  }
  for (const [g, els] of roleGroups) {
    const id = 'jf' + (n++);
    const opts = els.map((el, i) => { tag(el, id, i); seen.add(el);
      return el.getAttribute('aria-label') || el.getAttribute('label') || txt(el); });
    const lb = g.getAttribute('aria-labelledby');
    const slotted = g.querySelector(':scope > [slot="label-content"], :scope > [slot=label]');
    const label = (lb && txt(document.getElementById(lb))) || g.getAttribute('aria-label') || (slotted && txt(slotted))
      || g.getAttribute('label') || questionNear(g, new Set(opts));
    const role = els[0].getAttribute('role');
    // Oracle marks a required question with a class on its label, not a star in the text: BNY's "suspended or barred
    // ... Oversight Board?" and "contributions to ..." were read as optional, skipped, and the form refused Submit.
    const orow = g.closest('.input-row');
    const oreq = !!(orow && orow.querySelector('.input-row__label--required'));
    out.push({jf: id, kind: role === 'radio' || els.length === 1 ? 'select' : 'multiselect', control: 'role-' + role,
              label, options: opts, required: /[*✱]/.test(label) || g.getAttribute('aria-required') === 'true' || oreq
                || (g.tagName.includes('-') && g.hasAttribute('required')),
              visible: els.some(shown)});
  }
  for (const el of root.querySelectorAll('div.standard-dropdown[data-dropdown-id]')) {
    if (seen.has(el)) continue;
    el.querySelectorAll('input').forEach(i => seen.add(i));
    const id = 'jf' + (n++); tag(el, id); seen.add(el);
    const ff = el.closest('.form-field, .form-row, fieldset, li') || el.parentElement;
    // The nearest label before the list, not the first in its block ("What degree are you currently pursuing?" sits
    // in the same block as "Are you currently a student?").
    const labs = ff ? [...ff.querySelectorAll('.form-field-label, label, legend')].filter(l => !l.contains(el) &&
      (l.compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING) && txt(l)) : [];
    const lab = labs[labs.length - 1];
    let label = (lab ? txt(lab) : '') || questionNear(el.parentElement, new Set()) ||
                  el.getAttribute('data-dropdown-id').replace(/[_-]+/g, ' ');
    // "Month" and "Year" under "Approximately when do you expect to begin full-time employment?": the question first.
    if (/^(month|year|day)\W*$/i.test(label) && labs.length > 1 && !/^(month|year|day)\W*$/i.test(txt(labs[0])))
      label = txt(labs[0]).replace(/\s*[*✱]\s*$/, '') + ' - ' + label;
    const rows = [...el.querySelectorAll('li[data-dropdown-selection]')].map(li => li.getAttribute('data-dropdown-selection'))
      .filter(Boolean);
    out.push({jf: id, kind: 'listbutton', control: 'jsdrop', label, options: rows.length <= 60 ? rows : [],
              required: el.classList.contains('required') || /[*✱]/.test(label), visible: shown(el.querySelector('.preview-box') || el)});
  }
  // buttons that open a list, and comboboxes that are not inputs (Workday, MUI, Ashby selects)
  for (const el of root.querySelectorAll('button[aria-haspopup=listbox], [role=button][aria-haspopup=listbox], [role=combobox]:not(input)')) {
    if (seen.has(el) || el.querySelector('input')) continue;
    const id = 'jf' + (n++); tag(el, id); seen.add(el);
    // select2 draws its box beside the <select> it stands for, and the question's <label> points at that hidden
    // select: Yello labels "Are you authorized to work in the United States?" so, and the search below took the
    // page's introduction from a heading further up for both Yes/No questions.
    const s2c = el.closest('.select2-container');
    let s2sel = s2c ? s2c.previousElementSibling : null;
    while (s2sel && s2sel.matches('.select2-container')) s2sel = s2sel.previousElementSibling;
    if (s2sel && s2sel.tagName !== 'SELECT') s2sel = null;
    const s2lab = s2sel && s2sel.id ? document.querySelector('label[for="' + CSS.escape(s2sel.id) + '"]') : null;
    const label = labelFor(el) || (s2lab ? txt(s2lab) : '') || questionNear(el.parentElement, new Set([txt(el)]))
      || el.getAttribute('aria-label') || '';
    const s2req = !!s2sel && (s2sel.getAttribute('aria-required') === 'true' || s2sel.classList.contains('required'));
    // A list that keeps its rows in the page while closed (Paylocity: <div role=combobox aria-owns="x__listbox"> with
    // <ul id="x__listbox" role=listbox><li role=option>): read them now, so a rule can answer "may we text you?".
    const ownId = el.getAttribute('aria-owns') || el.getAttribute('aria-controls');
    const ownList = ownId ? document.getElementById(ownId) : null;
    const kept = ownList && ownList.matches('[role=listbox]') ? [...ownList.querySelectorAll('[role=option]')].map(txt)
      .filter(o => o && !/^(-+|select( one)?\.*|please select.*)$/i.test(o)) : [];
    out.push({jf: id, kind: 'listbutton', control: 'listbutton', label, options: kept.length <= 60 ? kept : [],
              required: /[*✱]/.test(label) || el.getAttribute('aria-required') === 'true' || s2req, visible: shown(el)});
  }
  // A button that opens a menu and reads "Select a ..." is a list too. Its name is the text around it: "State *".
  for (const el of root.querySelectorAll('button[aria-haspopup=true], button[aria-haspopup=menu]')) {
    if (seen.has(el) || !/^(please )?(select|choose|pick)\b/i.test(txt(el)) || el.closest('nav, header, footer')) continue;
    const own = txt(el);
    let label = labelFor(el);
    for (let b = el.parentElement, i = 0; b && i < 3 && !label; b = b.parentElement, i++) {
      const t = txt(b).replace(own, ' ').replace(/(selection|this field) is required\.?/ig, ' ').replace(/\s+/g, ' ').trim();
      if (t && t.length < 80) label = t;
    }
    if (!label) continue;
    const id = 'jf' + (n++); tag(el, id); seen.add(el);
    out.push({jf: id, kind: 'listbutton', control: 'listbutton', label, options: [], menu: true,
              required: /[*✱]/.test(label) || el.getAttribute('aria-required') === 'true', visible: shown(el)});
  }
  // rich-text essay boxes
  for (const el of root.querySelectorAll('[contenteditable=true], [contenteditable=""]')) {
    if (seen.has(el)) continue;
    const id = 'jf' + (n++); tag(el, id); seen.add(el);
    const label = labelFor(el) || questionNear(el.parentElement, new Set()) || el.getAttribute('aria-label') || '';
    out.push({jf: id, kind: 'longtext', control: 'contenteditable', label, options: [],
              required: /[*✱]/.test(label) || el.getAttribute('aria-required') === 'true', visible: shown(el)});
  }
  // Oracle's pill buttons (short lists, Yes/No): one question, one button per option.
  for (const box of root.querySelectorAll('.cx-select-pills-container, .cx-multi-select-pills')) {
    const bs = [...box.querySelectorAll('button.cx-select-pill-section, button[class*="pill-section"]')].filter(b => !seen.has(b));
    if (!bs.length) continue;
    const id = 'jf' + (n++);
    bs.forEach((b, i) => { tag(b, id, i); seen.add(b); });
    const opts = bs.map(b => txt(b.querySelector('.cx-select-pill-name') || b));
    const row = box.closest('.input-row');
    const lab = row && row.querySelector('[id^="labelText-"], label.input-row__label, legend');
    const label = (lab && txt(lab)) || questionNear(box, new Set(opts));
    const req = /[*✱]/.test(label) || !!(row && row.querySelector('.input-row__label--required')) || box.getAttribute('aria-required') === 'true';
    out.push({jf: id, kind: /multi/.test(box.className) ? 'multiselect' : 'select', control: 'buttons', label, options: opts,
              required: req, visible: bs.some(shown)});
  }
  // Oracle dates: month, day and year dropdowns in one .datepicker-row.
  for (const row of root.querySelectorAll('.datepicker-row')) {
    const parts = [...row.querySelectorAll('input')].filter(i => !seen.has(i));
    if (!parts.length) continue;
    const id = 'jf' + (n++); tag(row, id); parts.forEach(p => seen.add(p));
    const outer = row.closest('.input-row') || row.parentElement;
    const lab = outer && outer.querySelector('[id^="labelText-"], label.input-row__label, legend, label');
    const label = (lab && txt(lab)) || questionNear(row, new Set());
    const order = parts.map(p => /month/i.test(p.id + p.className) ? 'Month' : /day/i.test(p.id + p.className) ? 'Day' : 'Year');
    out.push({jf: id, kind: 'date', control: 'oracle-date', label, options: [], parts: order,
              required: /[*✱]/.test(label) || !!(outer && outer.querySelector('.input-row__label--required')), visible: shown(row)});
  }
  // Yes/No button pairs (Ashby booleans)
  const buttons = [...root.querySelectorAll('button[type=button], button[aria-pressed], button[data-option], [role=button]')]
    .filter(b => !seen.has(b) && /^(yes|no)$/i.test(txt(b)));
  const pairs = new Map();
  for (const b of buttons) { const p = b.parentElement; (pairs.get(p) || pairs.set(p, []).get(p)).push(b); }
  for (const [p, bs] of pairs) {
    if (bs.length < 2) continue;
    const id = 'jf' + (n++);
    bs.forEach((b, i) => tag(b, id, i));
    const label = questionNear(p, new Set(['Yes', 'No']));
    out.push({jf: id, kind: 'boolean', control: 'buttons', label, options: bs.map(txt),
              required: /[*✱]/.test(label) || classRequired(bs[0]), visible: bs.some(shown)});
  }
  // Workday dates: Month / Day / Year boxes in one wrapper are one date.
  for (const w of root.querySelectorAll('[data-automation-id=dateInputWrapper]')) {
    const parts = [...w.querySelectorAll('input[data-automation-id^="dateSection"]')];
    if (!parts.length || seen.has(w)) continue;
    const id = 'jf' + (n++); tag(w, id); seen.add(w); parts.forEach(p => seen.add(p));
    const fs = w.closest('fieldset'); const lg = fs && fs.querySelector('legend');
    const label = (lg && txt(lg)) || questionNear(w.parentElement, new Set()) || '';
    const order = parts.map(p => ((p.getAttribute('data-automation-id') || '').match(/dateSection(\w+)-input/) || [])[1])
      .filter(Boolean);
    out.push({jf: id, kind: 'date', control: 'wd-date', label, options: [], parts: order,
              required: /[*✱]/.test(label) || parts.some(p => p.getAttribute('aria-required') === 'true'),
              visible: shown(w)});
  }
  // everything else, one element per field
  // Honeypots: fields a person never sees or is told to leave empty (Workday's
  // "beecatcher"). Typing into one marks the application as a bot's.
  const honeypot = el => /beecatcher|honey-?pot|^hp[_-]|[_-]hp$|leave (this )?(field )?(blank|empty)|bot[_-]?(field|check)|do not fill/i
    .test([el.name, el.id, el.getAttribute('data-automation-id'), el.getAttribute('aria-label'), el.placeholder,
           el.autocomplete === 'off' && el.tabIndex === -1 && (el.type || '').toLowerCase() !== 'file'
             ? 'honeypot' : ''].join(' '));
  for (const el of root.querySelectorAll('input, select, textarea')) {
    if (seen.has(el) || honeypot(el)) continue;
    const t = (el.type || '').toLowerCase();
    const s2 = t === 'search' && el.classList.contains('select2-search__field') && !!el.closest('.select2-selection--multiple');
    const ant = t === 'search' && el.getAttribute('role') === 'combobox' && !!el.closest('.ant-select');
    if (['hidden', 'submit', 'button', 'reset', 'image', 'search'].includes(t) && !s2 && !ant) continue;
    const tiny = el.tagName === 'TEXTAREA' && el.nextElementSibling && el.nextElementSibling.matches('.tox-tinymce, .mce-tinymce')
      ? el.nextElementSibling : null;
    if (el.closest('[aria-hidden=true]') && t !== 'file' && !tiny) continue;
    // Workday: a search prompt ("How Did You Hear", "Field of Study", "Country
    // Phone Code") is typed, searched with Enter and picked from its results.
    const prompt = el.getAttribute('data-uxi-widget-type') === 'selectinput';
    // ...and the box beside a list button holds the choice's internal id: never typed into.
    const prev = el.previousElementSibling;
    if (!prompt && prev && prev.matches && prev.matches('[aria-haspopup=listbox]')) continue;
    if (!prompt && el.closest('[data-automation-id=multiSelectContainer], [data-automation-id=activeListContainer]')) continue;
    const id = 'jf' + (n++); tag(el, id);
    // Paylocity's State and Country are search lists: an input with aria-autocomplete=list inside a box that owns a
    // listbox.
    const pcty = el.getAttribute('aria-autocomplete') === 'list' && el.closest('[aria-haspopup=listbox]');
    const combo = prompt || el.getAttribute('role') === 'combobox' || !!el.closest('[class*="select__control"]') || s2 || !!pcty;
    // Paylocity names a box by a code on the box itself when it has no label of its own
    // (data-for="maximumDesiredSalary", beside a label that only says "to"): the nearest other label, "Desired Salary
    // Type", is the list's next to it.
    const dfor = el.getAttribute('data-for') || '';
    const coded = /^[a-z]+([A-Z][a-z]+)+$/.test(dfor) ? dfor.replace(/([a-z])([A-Z])/g, '$1 $2') : '';
    // A heading right before the box is its question (Breezy: <h3>Full Name *</h3><input name=cName>, then <h3>Email
    // Address *</h3><input name=cEmail> in the same block): the search below takes the block's first heading, so the
    // email and phone boxes were read as "Full Name" and given the name. Crelate puts a bold caption and a star
    // before the box, or before the wrapper of its upload box: <strong>First Name</strong><span>*</span><input>,
    // <strong>Resume ...</strong><span>*</span><div><input type=file>. Only from a wrapper that holds this box alone.
    let headed = '';
    for (let a = el, i = 0; a && i < 2 && !headed; a = a.parentElement, i++) {
      if (i && a.querySelectorAll('input:not([type=hidden]), select, textarea').length !== 1) break;
      let ph = a.previousElementSibling, star = '';
      if (ph && /^\s*[*✱]\s*$/.test(txt(ph)) && ph.previousElementSibling) { star = '*'; ph = ph.previousElementSibling; }
      if (ph && /^(H[1-6]|STRONG|B)$/.test(ph.tagName) && !ph.querySelector('input, select, textarea') && txt(ph))
        headed = txt(ph) + star;
      else if (ph) break;
    }
    // (Paylocity's label block also shows the chosen value: "Country United States". Its label span alone.)
    const pctyLabel = pcty ? (() => { for (let a = el.parentElement, i = 0; a && i < 5; a = a.parentElement, i++) {
      const s = a.querySelector('[data-automation-id$="-label-span"]'); if (s) return txt(s); } return ''; })() : '';
    let label = pctyLabel || labelFor(el) || coded || headed || questionNear(el.parentElement, new Set()) || el.getAttribute('aria-label') ||
                el.placeholder || el.name || '';
    const req = required(el, label);
    // Greenhouse puts some questions under a heading ("HISTORY WITH ANDURIL") and the question itself in a
    // description.
    const desc = el.id && t !== 'file' ? document.getElementById(el.id + '-description') : null;
    const dtxt = desc ? txt(desc) : '';
    const bareLabel = label.replace(/[*✱]/g, '').trim();
    if (dtxt && dtxt.length < 400 && bareLabel && !/\?/.test(bareLabel) &&
        (bareLabel === bareLabel.toUpperCase() || bareLabel.split(/\s+/).length <= 4))
      label = bareLabel + ': ' + dtxt + (req ? ' *' : '');
    const ctl = el.closest('[class*="select__control"]');
    const multi = !!(ctl && ctl.querySelector('[class*="value-container--is-multi"]')) || el.getAttribute('aria-multiselectable') === 'true'
      || s2;
    let kind = 'text', options = [];
    if (el.tagName === 'TEXTAREA') kind = 'longtext';
    else if (el.tagName === 'SELECT') { kind = el.multiple ? 'multiselect' : 'select';
      options = [...el.options].map(o => txt(o)).filter(o => o && !/^(select|choose|please select|--)|^(month|year|day)?\s*\.\.\.?$/i.test(o)); }
    else if (t === 'file') kind = 'file';
    else if (combo) kind = 'combobox';
    else if (t === 'email') kind = 'email';
    else if (t === 'tel') kind = 'phone';
    else if (t === 'number') kind = 'number';
    else if (t === 'date') kind = 'date';
    out.push({jf: id, kind, control: prompt ? 'prompt' : tiny ? 'tinymce' : el.tagName.toLowerCase() + (t ? ':' + t : ''),
              label, options, required: req, visible: shown(el) || t === 'file' || (!!tiny && shown(tiny)),
              name: el.name || el.id || '',
              placeholder: el.placeholder || '',
              // a text box that takes digits only
              digits: /^(decimal|numeric)$/.test(el.inputMode || '') || el.getAttribute('role') === 'spinbutton',
              hint: [el.id, el.name, el.getAttribute('data-automation-id'), dfor].filter(Boolean).join(' '),
              multi: multi || (prompt && /skill/i.test(label))});
  }
  return finish();
}
"""

# The open dropdown's own options: its aria-controls listbox, else a menu next
# to it, else any VISIBLE option. (Greenhouse pages also hold the phone
# widget's hidden list of 240 country codes; reading every [role=option] on
# the page picked answers from that list.)
_COMBO_SCOPE = r"""
  const el = document.querySelector('[data-jf-id="' + id + '"]');
  const txt = e => (e.innerText || e.textContent || '').replace(/SVGs? (are )?not supported by this browser\.?/ig, ' ').replace(/\s+/g, ' ').trim();
  const shown = e => { const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  // Workday's chosen-value pills carry role=option too; "choosing" one deletes
  // another field's answer.
  const pill = e => e.closest('[data-automation-id=selectedItemList], [data-automation-id=selectedItem]');
  let box = null;
  const ctl = el && (el.getAttribute('aria-controls') || el.getAttribute('aria-owns'));
  if (ctl) box = document.getElementById(ctl)
    // the list may sit in another component's shadow root than the box that points to it (SmartRecruiters)
    || (window.__jfShadow && typeof __q1 === 'function' ? __q1('[id="' + ctl.replace(/"/g, '') + '"]') : null);
  // a button that opens a menu (Salesforce's lightning-button-menu): its rows are menu items
  const menuBtn = !!el && /^(true|menu)$/.test(el.getAttribute('aria-haspopup') || '');
  for (let p = el && el.parentElement, i = 0; p && i < 5 && !box; p = p.parentElement, i++)
    box = [...p.querySelectorAll('[role=listbox], [class*="select__menu"]' + (menuBtn ? ', [role=menu]' : ''))].find(b => !pill(b) && shown(b)) || null;
  if (!box) {        // a list drawn at the end of the page (Workday): the newest visible one
    const pops = [...document.querySelectorAll('[data-popper-placement] [role=listbox], [data-automation-id=activeListContainer]')]
      .filter(b => shown(b) && !pill(b));
    box = pops[pops.length - 1] || null;
  }
  // Oracle's cx-select draws its options as grid cells (`#<id>-listbox`). Ant Design's rows are
  // .ant-select-item-option.
  const rows = '[role=option], [class*="select__option"], [role=gridcell], .cx-select__list-item, spl-select-option, '
    + '.ant-select-item-option'
    + (menuBtn && box && box.matches('[role=menu]') ? ', [role=menuitem], [role=menuitemradio], [role=menuitemcheckbox]' : '');
  let opts = [...(box || document).querySelectorAll(rows)]
    .filter(o => shown(o) && !pill(o) && o.getAttribute('aria-disabled') !== 'true'
                 && !/no-results/.test(o.className || '') && !(o.matches('[role=gridcell]') && o.querySelector('[role=gridcell]'))
                 && !/^(no items\.?|no match(es| found|ing)?\b|no (results|options)\b|loading|searching)/i.test(txt(o)));
  // A list that cannot be opened because its input is not drawn still holds its options in the page, under the id the
  // input points to.
  if (!opts.length && box && el && el.tagName === 'INPUT' && !shown(el)) opts = [...box.querySelectorAll('[role=option], [role=gridcell]')]
    .filter(o => !pill(o) && !(o.matches('[role=gridcell]') && o.querySelector('[role=gridcell]')) && txt(o));
"""
COMBO_OPTIONS_JS = "(id) => {" + _COMBO_SCOPE + "  return opts.map(txt).filter(Boolean);\n}"
COMBO_PICK_JS = "([id, i]) => {" + _COMBO_SCOPE + "  if (!opts[i]) return false; opts[i].click(); return true;\n}"
# Mark the option with this exact text, for a real click from Playwright.
COMBO_MARK_JS = ("([id, text]) => {" + _COMBO_SCOPE +
                 "  document.querySelectorAll('[data-jf-pick]').forEach(e => e.removeAttribute('data-jf-pick'));\n"
                 "  const o = opts.find(o => txt(o) === text); if (!o) return false;\n"
                 "  const leaf = o.querySelector('[data-automation-id=promptOption], [data-automation-id=promptLeafNode]') || o;\n"
                 "  leaf.setAttribute('data-jf-pick', '1');\n"
                 "  return o.getAttribute('data-uxi-multiselectlistitem-hassidecharm') === 'true' ||\n"
                 "    !!o.querySelector('[data-uxi-multiselectlistitem-hassidecharm=true], [data-automation-id=promptOptionMore]') ? 'category' : 'leaf';\n}")
# Scroll a list that only draws the rows in view (Workday's long lists).
COMBO_SCROLL_JS = ("([id, top]) => {" + _COMBO_SCOPE +
                   "  let sc = opts[0] && opts[0].parentElement;\n"
                   "  while (sc && sc !== document.body && !(sc.scrollHeight > sc.clientHeight + 2)) sc = sc.parentElement;\n"
                   "  if (!sc || sc === document.body) return false;\n"
                   "  if (top) { sc.scrollTop = 0; return true; }\n"
                   "  const before = sc.scrollTop; sc.scrollTop = before + Math.max(40, sc.clientHeight * 0.8);\n"
                   "  return sc.scrollTop > before;\n}")
# Lists inside web components are looked up there too (filler/shadow.py). The mark of an earlier pick is cleared in
# shadow roots too: SmartRecruiters' option stayed marked inside its component, every later pick clicked that old
# hidden option and waited 15 s for it.
COMBO_OPTIONS_JS, COMBO_PICK_JS, COMBO_MARK_JS, COMBO_SCROLL_JS = (
    shadow.deep(js, also=("'[data-jf-pick]'",)) for js in (COMBO_OPTIONS_JS, COMBO_PICK_JS, COMBO_MARK_JS, COMBO_SCROLL_JS))
# The name of a hidden input next to an upload box (BambooHR: resumeFileId, coverLetterFileId), within its block.
_FILE_SIBLING_JS = r"""(id) => { const el = document.querySelector('[data-jf-id="' + id + '"]'); if (!el) return '';
  for (let b = el.parentElement, i = 0; b && i < 4; b = b.parentElement, i++) {
    const h = [...b.querySelectorAll('input[type=hidden][name]')].map(x => x.name).filter(n => /resume|cv|cover/i.test(n));
    if (h.length === 1) return h[0];
    if (h.length > 1) return ''; }
  return ''; }"""
GENERIC_FILE_LABEL = re.compile(r"^(click (here )?to )?(attach|upload|browse|choose( a)? file|select file|drop|or drag|add file|"
                                r"replace( the)?( file)?\b)", re.I)
# A person's own details, which no upload box asks for.
_FIELD_NAME_LABEL = re.compile(r"^\W*((first|last|full|middle|preferred)\s+name|e-?mail( address)?|phone( number)?)\W*$", re.I)


FILE_LABEL_JS = r"""
(id) => {
  const el = document.querySelector('[data-jf-id="' + id + '"]');
  if (!el) return '';
  const txt = e => (e.innerText || e.textContent || '').replace(/SVGs? (are )?not supported by this browser\.?/ig, ' ').replace(/\s+/g, ' ').trim();
  // A button's words, never a label that names a document: "Replace file" was taken as the resume box's name on every
  // retry, and "Upload your cover letter ..." was passed over for the next question's label.
  const generic = /^(?!.*\b(resume|cv|cover letter|transcript)\b)(attach|upload|browse|choose( a)? file|select file|drop|or drag|add file|enter manually|replace( the)?( file)?\b)/i;
  // Oracle names its upload slots by element: resume-upload-button, cover-letter-upload-button.
  if (el.closest('cover-letter-upload-button')) return 'Cover Letter';
  if (el.closest('resume-upload-button')) return 'Resume';
  for (let box = el.parentElement, i = 0; box && i < 6; box = box.parentElement, i++) {
    for (const c of box.querySelectorAll('[id*="label"], [class*="label"], label, legend, h3, h4')) {
      const t = txt(c); if (t && !generic.test(t) && t.length < 80) return t;
    }
  }
  return '';
}
"""


def discover(page) -> list[dict]:
    """The form's fields, tagged in the page for fill()."""
    def read() -> list[dict]:
        found = page.evaluate(DISCOVER_JS)
        # Fields inside web components. Taken only when there are enough of them to be a form, so a stray box in some
        # widget is never a question.
        try:
            inside = page.evaluate(shadow.DISCOVER_JS)
        except Exception:  # noqa: BLE001 - a page that will not be walked is read as before
            inside = []
        inside = [f for f in inside if isinstance(f, dict) and f.get("jf")] if isinstance(inside, list) else []
        # (Once an application has shown itself to be built from components, a later page with one or two such fields
        # is read as well: a questions page with a single text box inside a component was sent without it.)
        if sum(1 for f in inside if f.get("visible")) >= (1 if getattr(page, "_jf_components", False) else 3):
            found += inside
            try:
                setattr(page, "_jf_components", True)
            except Exception:  # noqa: BLE001
                pass
        return found

    fields = read()
    if not shadow.isolated(page) and shadow.hides_fields(page, sum(1 for f in fields if f.get("visible"))) \
            and shadow.isolate(page):
        # A page whose own scripts cannot see its fields: the bot's scripts run in a script world of their own on this
        # page from here on (shadow.isolate).
        fields = read()
    named, yes_no_blank = getattr(page, "_jf_named", None) or ([], False)
    for f in fields:
        f["label"] = re.sub(r"\s+", " ", re.sub(r"[​-‍⁠﻿]", "", f.get("label") or "")).strip()
        if f["label"] and f["label"] == (f.get("name") or "") and f.get("kind") != "file":
            # The reader fell back to the box's own name (no caption, no label, no placeholder): treated as no label,
            # so a plain name is spelled out below and a code (a UUID, q_1234) stays unread.
            f["label"] = ""
        if not f["label"] and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{2,40}", f.get("name") or "") \
                and not re.search(r"\d{2}|^(q|question|field|input|answer)_?\d", f.get("name") or "", re.I):
            # Dover's job form: every box's label was the zero-width space in MUI's outline legend, so First Name,
            # Email and the rest were "unread" and the posting stopped. A box whose label is empty is named by its own
            # name attribute ("firstName" -> "First Name").
            f["label"] = re.sub(r"(?<=[a-z0-9])(?=[A-Z])|_", " ", f["name"]).strip().title().replace("Url", "URL")
        if named and _named_hit(f["label"], named) and f.get("visible") is not False:
            f["required"] = f["invalid"] = True
        elif yes_no_blank and f.get("kind") == "select" and f.get("control") == "radio" \
                and [o.strip().lower() for o in f.get("options") or []] == ["yes", "no"]:
            f["required"] = True
        # Rippling: its upload box is named "Total 0 file selected Résumé". Written with its accents the word matched
        # no resume rule, so the file never went in and the form's last button stayed disabled. The count is the box's
        # own state, not its name.
        f["label"] = re.sub(r"^Total \d+ files? selected\s*", "", f["label"], flags=re.I)
        f["label"] = re.sub(r"r[ée]sum[ée]", lambda m: "Resume" if m.group(0)[0] == "R" else "resume", f["label"],
                            flags=re.I)
        if re.search(r"\(required\)\s*$", f["label"], re.I):
            f["required"] = True            # Paylocity writes "(required)" where others put a star
        if _STEPPER.search(f["label"]):
            # Apple: its progress bar ("Add Resume Step , completed") named a hidden box, read as a yes/no question,
            # and the profile choice below it. A step's name is never a question.
            f["stepper"] = True
            if f["kind"] != "boolean":
                opts_text = " ".join(f.get("options") or [])
                f["label"] = ("How would you like to fill out your profile?"
                              if re.search(r"linkedin", opts_text, re.I) and re.search(r"manual", opts_text, re.I) else "")
        nm = (f.get("name") or "").lower()
        if f["kind"] == "file" and not re.search(r"resume|\bcv\b|cover|transcript", f["label"] or "", re.I):
            # BambooHR names its upload boxes only "file-input"; beside each sits a hidden input named resumeFileId or
            # coverLetterFileId. The boxes took a date field's label ("Date Available") and the posting stopped.
            try:
                beside = page.evaluate(_FILE_SIBLING_JS, f["jf"]) or ""
            except Exception:  # noqa: BLE001
                beside = ""
            beside = beside if isinstance(beside, str) else ""
            if re.search(r"cover", beside, re.I):
                nm = "cover_letter"
            elif re.search(r"resume|\bcv", beside, re.I):
                nm = "resume"
        if f["kind"] == "file" and re.fullmatch(r"(cover_?letter|cover_?letter_file|cover_letter_text)", nm) \
                and not re.search(r"cover|letter", f["label"], re.I):
            f["label"] = "Cover Letter"
        elif f["kind"] == "file" and re.fullmatch(r"(transcript|unofficial_transcript)", nm) \
                and not re.search(r"transcript", f["label"], re.I):
            f["label"] = "Transcript"
        elif f["kind"] == "file" and re.fullmatch(r"(resume|cv|resume_file|cv_file|resume_upload)", nm) \
                and not re.search(r"resume|\bcv\b", f["label"], re.I):
            f["required"] = f["required"] or bool(re.search(r"[*\u2731]", f["label"]))
            f["label"] = "Resume/CV"
        elif f["kind"] == "file" and _FIELD_NAME_LABEL.match(f["label"] or "") \
                and not re.search(r"resume|\bcv\b|cover|upload|attach|file", f["label"], re.I):
            # An upload box that took the next field's label: Dover's "Autofill from resume" box read as "First Name"
            # and stopped two postings. The form has its own resume box.
            f["label"], f["required"] = "Autofill upload", False
        elif f["kind"] == "file" and (not f["label"] or GENERIC_FILE_LABEL.search(f["label"])) \
                and not re.search(r"resume|\bcv\b|cover|transcript", f["label"], re.I):
            try:
                better = page.evaluate(FILE_LABEL_JS, f["jf"]) or ""
            except Exception:  # noqa: BLE001
                better = ""
            name = (f.get("name") or "").lower()
            f["label"] = better or ("Resume/CV" if "resume" in name or name == "cv" else
                                    "Cover Letter" if "cover" in name else f["label"])
            f["required"] = f["required"] or bool(re.search(r"[*✱]", better))
    # A form's only upload box, still named by its button's words, is the resume's.
    files = [f for f in fields if f["kind"] == "file" and f.get("visible")]
    if len(files) == 1 and GENERIC_FILE_LABEL.search(files[0]["label"]) \
            and not re.search(r"resume|\bcv\b|cover|transcript|photo|image|picture|avatar|portfolio|certif", files[0]["label"], re.I):
        files[0]["label"] = "Resume/CV"
    # Oracle's phone row: one label ("Phone Number") names the group, so the country-code list took it and the number
    # box took the list's own hint, "Country code".
    for i, f in enumerate(fields[:-1]):
        g = fields[i + 1]
        if (f["kind"] == "combobox" and re.fullmatch(r"phone( number)?", f["label"], re.I)
                and g["kind"] == "phone" and re.fullmatch(r"country( phone)? code", g["label"], re.I)):
            f["label"], g["label"] = g["label"], f["label"]
    # Pinpoint draws each list twice under one label: a searchable box (react-select, its rows only in the page once
    # opened) and a native select with the same rows. The box took no options, so the model wrote sentences for "Which
    # of the following best describes your experience working with C++?". The box takes the select's rows, and the
    # select is left alone (answering both would answer one question twice).
    selects = {}
    for g in fields:
        if g["kind"] == "select" and g.get("control", "").startswith("select") and g.get("options"):
            selects.setdefault(g["label"].lower(), g)
    for f in fields:
        twin = selects.get(f["label"].lower()) if f["kind"] == "combobox" and not f.get("options") else None
        if twin is not None:
            f["options"] = [o for o in twin["options"] if not re.match(r"\s*(select|choose|--)", o, re.I)]
            f["required"] = f["required"] or twin["required"]
            twin["required"] = False
            twin["twin_of"] = f["jf"]
    return [f for f in fields if not f.get("twin_of") and not (f.get("stepper") and f["kind"] == "boolean")]


_STEPPER = re.compile(r"\bStep\s*\d*\s*,\s*(?:not\s+)?completed\s*$|^\s*Step\s+\d+\s*(?:of\s+\d+\s*)?[-–:]", re.I)


def _sel(f: dict, opt: int | None = None) -> str:
    return f'[data-jf-id="{f["jf"]}"]' + (f'[data-jf-opt="{opt}"]' if opt is not None else "")


_OPEN_LISTS_JS = """() => [...document.querySelectorAll('[role=listbox]')].filter(e => {
    const r = e.getBoundingClientRect(); const s = getComputedStyle(e);
    if (!(r.width > 0 && r.height > 0 && s.visibility !== 'hidden')) return false;
    if (e.closest('[data-automation-id=selectedItemList], [data-automation-id=selectedItem]')) return false;   // pills
    for (let n = e, i = 0; n && i < 5; n = n.parentElement, i++) {          // a popup floats over the page
      const p = getComputedStyle(n).position;
      if (p === 'fixed' || p === 'absolute' || n.hasAttribute('data-popper-placement')) return true;
    }
    return false; }).length"""


def clear_popups(page) -> bool:
    """Close any list left open by an earlier step. One left open lies over the next list's button, so a click on that
    button waits 30 seconds and fails. Escape, then Tab, then a click on the page's empty top-left corner. True when
    none is open."""
    try:
        for step in ("Escape", "Escape", "Tab", "blank"):
            if not page.evaluate(_OPEN_LISTS_JS):
                return True
            if step == "blank":
                spot = page.evaluate(_BLANK_SPOT_JS)
                if not spot:                     # nowhere safe to click: leave it rather than hit a link
                    break
                page.mouse.click(spot[0], spot[1])
            else:
                page.keyboard.press(step)
            page.wait_for_timeout(250)
        return not page.evaluate(_OPEN_LISTS_JS)
    except Exception:  # noqa: BLE001
        return False


# A point on the page where a click lands on nothing that does anything: no link, button, input, option,
# list or label above it. A fixed corner could be "Skip to main content" or the logo, which leave the form.
_BLANK_SPOT_JS = r"""() => {
  const busy = 'a,button,input,select,textarea,label,summary,[role=button],[role=link],[role=option],[role=listbox],' +
               '[role=combobox],[role=menu],[role=menuitem],[role=tab],[role=checkbox],[role=radio],[tabindex],[onclick],' +
               '[data-automation-id=click_filter]';
  const W = innerWidth, H = innerHeight;
  for (const fy of [0.5, 0.35, 0.65, 0.2, 0.8]) {
    for (const fx of [0.97, 0.9, 0.03, 0.1]) {
      const x = Math.round(W * fx), y = Math.round(H * fy);
      const e = document.elementFromPoint(x, y);
      if (e && !e.closest(busy) && !e.isContentEditable) return [x, y];
    }
  }
  return null;
}"""


def combo_options(page, f: dict, timeout: float = 4000) -> list[str]:
    """Open a React dropdown and read its options."""
    clear_popups(page)
    el = page.locator(_sel(f)).first
    try:
        el.click(timeout=3000)
    except Exception:  # noqa: BLE001 - covered or disabled: no options read, fill() types instead
        clear_popups(page)
        try:
            el.click(timeout=3000)
        except Exception:  # noqa: BLE001
            try:                           # not drawn at all: its list may still be in the page
                return page.evaluate(COMBO_OPTIONS_JS, f["jf"])
            except Exception:  # noqa: BLE001
                return []
    if waits.enabled():
        # This field's own options, not any option anywhere on the page: the moment they are listed and settled, at
        # most `timeout` as before.
        waits.options_ready(page, f, timeout)
    else:
        try:
            page.wait_for_selector('[role=option], [class*="select__option"], [role=gridcell], .cx-select__list-item, '
                                   '.ant-select-item-option', timeout=timeout)
        except Exception:  # noqa: BLE001
            pass
    try:
        opts = _all_options(page, f) if f["kind"] == "listbutton" else page.evaluate(COMBO_OPTIONS_JS, f["jf"])
    except Exception:  # noqa: BLE001
        opts = []
    try:
        if opts and page.evaluate(_VIRTUAL_LIST_JS):
            opts = []                  # only the rows in view are drawn: typed and picked, never chosen from a part
    except Exception:  # noqa: BLE001
        pass
    _close_list(page, f, el)
    return opts


# An open Ant Design list that draws only the rows in view (rc-virtual-list): Dayforce's Country list showed ten of
# about 250.
_VIRTUAL_LIST_JS = r"""() => [...document.querySelectorAll('.ant-select-dropdown:not(.ant-select-dropdown-hidden) .rc-virtual-list-holder')]
  .some(h => h.getBoundingClientRect().height > 0 && h.scrollHeight > h.clientHeight + 4)"""


# Write into a TinyMCE editor through its own API, which also copies the text into the textarea the form submits; with
# no API on the page, the text goes into the editor's frame body and the textarea by hand.
_TINYMCE_JS = r"""([id, text]) => {
  const ta = document.querySelector('[data-jf-id="' + id + '"]');
  if (!ta) return false;
  const html = text.split(/\n{2,}/).map(p => '<p>' + p.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/\n/g, '<br>') + '</p>').join('');
  const ed = window.tinymce && ta.id ? window.tinymce.get(ta.id) : null;
  if (ed) { ed.setContent(html); ed.save(); ed.fire('change'); ed.fire('input'); ed.fire('blur'); }
  else {
    const fr = ta.nextElementSibling && ta.nextElementSibling.querySelector('iframe');
    const body = fr && fr.contentDocument && fr.contentDocument.body;
    if (!body) return false;
    body.innerHTML = html;
    ta.value = text;
  }
  ta.dispatchEvent(new Event('input', {bubbles: true}));
  ta.dispatchEvent(new Event('change', {bubbles: true}));
  return true;
}"""
_TINYMCE_READ_JS = r"""(id) => {
  const ta = document.querySelector('[data-jf-id="' + id + '"]');
  if (!ta) return null;
  const ed = window.tinymce && ta.id ? window.tinymce.get(ta.id) : null;
  const t = ed ? ed.getContent({format: 'text'}) : ta.value;
  return (t || '').trim() || null;
}"""


def _fill_tinymce(page, f: dict, text: str) -> bool:
    """A rich-text box drawn by TinyMCE."""
    try:
        if not page.evaluate(_TINYMCE_JS, [f["jf"], text]):
            return False
        page.wait_for_timeout(200)
        held = page.evaluate(_TINYMCE_READ_JS, f["jf"]) or ""
        return bool(held) and held.split()[:3] == text.split()[:3]
    except Exception:  # noqa: BLE001
        return False


def _select2_search(page, f: dict, value: str, full: list[str]) -> tuple[list[str], int | None]:
    """An open select2 list that loads its rows as it is searched: type the value into its own search box and match
    again."""
    try:
        box = page.locator('.select2-container--open .select2-search__field')
        if not box.count() or not box.first.is_visible():
            return full, None
        value = re.sub(r"\s+", " ", value).strip()
        # "United States - Other" is found by searching its first part: lists of "Country - School" rows search by
        # either side, and the whole string matches neither.
        queries = [value[:40]] + ([value.split(" - ")[0][:40]] if " - " in value else [])
        for query in queries:
            box.first.fill("")
            box.first.press_sequentially(query, delay=20)
            for _ in range(12):                   # the server answers in about a second; at most 4.8 s
                page.wait_for_timeout(400)
                rows = page.evaluate(COMBO_OPTIONS_JS, f["jf"])
                rows = [r for r in rows if not re.match(r"^\s*(searching|loading|please enter|no results)", r, re.I)]
                i = _match(rows, value)
                if i is not None:
                    return rows, i
        return full, None
    except Exception:  # noqa: BLE001 - no search box after all: the caller gives up as before
        return full, None


def _all_options(page, f: dict, limit: int = 60) -> list[str]:
    """Every option of an open list, scrolling one that draws only the rows in view."""
    seen: list[str] = []
    for _ in range(limit):
        new = [o for o in page.evaluate(COMBO_OPTIONS_JS, f["jf"]) if o not in seen]
        seen += new
        if not page.evaluate(COMBO_SCROLL_JS, [f["jf"], False]):
            break
        page.wait_for_timeout(120)
    page.evaluate(COMBO_SCROLL_JS, [f["jf"], True])
    return seen


def _close_list(page, f: dict, el) -> None:
    _close_list_once(page, f, el)
    clear_popups(page)                       # whatever Escape and the button left open


def _close_list_once(page, f: dict, el) -> None:
    """Close a list opened to read its options."""
    try:
        page.keyboard.press("Escape")
        if f["kind"] == "listbutton" and page.evaluate(COMBO_OPTIONS_JS, f["jf"]):
            el.click(timeout=2000)           # Escape did not close it: close it the way it opened
    except Exception:  # noqa: BLE001
        try:
            page.mouse.click(2, 2)           # a click on the page's corner closes most lists
        except Exception:  # noqa: BLE001
            pass


def _pick_text(page, f: dict, text: str, scroll: bool = True) -> str | None:
    """Click the open list's option whose text is exactly `text`, scrolling to
    it in a long list; a real click, as a person's. Returns 'leaf' or
    'category' (a Workday prompt row that opens a sub-list), or None."""
    for _ in range(60 if scroll else 1):
        kind = page.evaluate(COMBO_MARK_JS, [f["jf"], text])
        if kind:
            page.locator('[data-jf-pick="1"]').first.click()
            return kind
        if not scroll or not page.evaluate(COMBO_SCROLL_JS, [f["jf"], False]):
            break
        page.wait_for_timeout(120)
    return None


def _own_row(options: list[str], value: str, prefer: list[str]) -> int | None:
    plain = lambda s: " ".join(re.sub(r"[,.]", " ", s or "").lower().split())  # noqa: E731
    rows = [i for i, o in enumerate(options) if plain(o).startswith(plain(value) + " ")]
    narrowed = False
    for term in prefer:
        hit = [i for i in rows if re.search(rf"\b{re.escape(plain(term))}\b", plain(options[i]))]
        if hit:
            rows, narrowed = hit, True
    return rows[0] if rows and narrowed else None


def _match(options: list[str], value: str) -> int | None:
    """The option meaning `value`: exact, then "United States +1" for "United
    States" (the value then a non-letter), then a single loose match."""
    v = (value or "").strip().lower()
    if not v:
        return None
    exact = [i for i, o in enumerate(options) if o.strip().lower() == v]
    if exact:
        return exact[0]
    month = next((k + 1 for k, n in enumerate(_MONTH_NAMES) if v in (n.lower(), n.lower()[:3])), None)
    if month and options and all(re.fullmatch(r"\s*0?\d{1,2}\s*", o or "") for o in options if str(o).strip()):
        # A month list of numbers ("1" ... "12") for "May".
        hits = [i for i, o in enumerate(options) if str(o).strip().lstrip("0") == str(month)]
        if len(hits) == 1:
            return hits[0]
    code = next((c for c, n in US_STATES.items() if n.lower() == v), None)
    if code:
        hits = [i for i, o in enumerate(options) if o.strip().upper() == code]
        if len(hits) == 1:
            return hits[0]
    gpa = re.fullmatch(r"([0-4]\.\d{1,2})", v)
    if gpa:
        # "3.42" for a list of "3.4 out of 4.0": the highest step not above it, on the 4.0 scale.
        steps = []
        for i, o in enumerate(options):
            m = re.match(r"\s*(\d\.\d)\s+out of 4\.0\s*$", o)
            if m and float(m.group(1)) <= float(gpa.group(1)):
                steps.append((float(m.group(1)), i))
        if steps:
            return max(steps)[1]
    prefix = [i for i, o in enumerate(options) if re.match(re.escape(v) + r"(?![a-z])", o.strip().lower())]
    if len(prefix) == 1:
        return prefix[0]
    if not prefix:
        short = {"united states": {"us", "usa", "u.s.", "u.s.a.", "america", "united states of america"},
                 "united states of america": {"us", "usa", "u.s.", "u.s.a.", "america", "united states"},
                 "united kingdom": {"uk", "u.k.", "great britain", "gb"}}.get(v)
        if short:
            hits = [i for i, o in enumerate(options) if o.strip().lower() in short]
            if len(hits) == 1:
                return hits[0]
    loose = [i for i, o in enumerate(options) if v in o.lower() or o.lower() in v]
    if len(loose) == 1:
        return loose[0]
    if len(loose) > 1:
        # "Virginia" for a list written "VA - Virginia", "WV - West Virginia": the one row with a part that is exactly
        # the answer.
        part = [i for i in loose if v in [x.strip().lower() for x in re.split(r"\s+[-–—:]\s+|\s*[()]\s*|:\s+", options[i])]]
        if len(part) == 1:
            return part[0]
        # "LinkedIn" among "Job Board: LinkedIn" and "Social Network: Linkedin": the posting was found on the job
        # board, so that is the row.
        board = [i for i in part if re.match(r"\s*(job|career)s?[- ]?(board|site)s?\s*:", options[i], re.I)]
        if len(board) == 1:
            return board[0]
    lvl = re.match(r"(bachelor|master)", v)
    if lvl and not loose:
        # "Bachelor of Science" for a list that names the level only, two ways ("Bachelors", "Bachelor’s Degree"):
        # KKR's typed Degree list matched neither and the posting stopped. The plain level row, the one that says
        # "Degree" first.
        rows = [i for i, o in enumerate(options)
                if re.fullmatch(lvl.group(1) + r"(?:['’]?s)?(?:\s+degree)?(?:\s+or equivalent(?: degree)?)?",
                                o.strip().lower())]
        if rows:
            return sorted(rows, key=lambda i: ("degree" not in options[i].lower(), len(options[i])))[0]
    my = re.fullmatch(r"([a-z]+)\.?,? (\d{4})", v)
    if my and not loose:
        months = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                  "november", "december"]
        mi = next((k for k, m in enumerate(months) if m.startswith(my.group(1)[:3]) and m.startswith(my.group(1))), None)
        if mi is not None:
            numeric = [i for i, o in enumerate(options) if o.strip() == f"{mi + 1:02d}/{my.group(2)}"]
            if len(numeric) == 1:
                return numeric[0]
            at = int(my.group(2)) * 12 + mi
            hits = []
            for i, o in enumerate(options):
                m = re.search(r"([A-Za-z]+)\s+(\d{4})\s*[-\u2013]\s*([A-Za-z]+)\s+(\d{4})", o)
                if m:
                    try:
                        a = int(m.group(2)) * 12 + months.index(m.group(1).lower())
                        b = int(m.group(4)) * 12 + months.index(m.group(3).lower())
                    except ValueError:
                        continue
                    if a <= at <= b:
                        hits.append(i)
            if len(hits) == 1:
                return hits[0]
            # No range holds it and no option names the month: the season of that month with the year.
            seasons = {0: "winter", 1: "winter", 2: "spring", 3: "spring", 4: "spring", 5: "summer", 6: "summer",
                       7: "summer", 8: "fall", 9: "fall", 10: "fall", 11: "winter"}
            sh = [i for i, o in enumerate(options) if my.group(2) in o and re.search(seasons[mi], o, re.I)]
            if len(sh) == 1:
                return sh[0]
    yn = re.match(r"(yes|no)\b", v)
    if yn and not loose:
        # "No: I am a U.S. citizen and do not need sponsorship" for the list's one "No, I will not require ...".
        hits = [i for i, o in enumerate(options) if re.match(yn.group(1) + r"\b", o.strip().lower())]
        if len(hits) == 1:
            return hits[0]
    if v in ("none", "n/a", "na", "not applicable") and not loose:
        # "None" for a list that says "I do not have a secondary or dual nationality".
        hits = [i for i, o in enumerate(options)
                if re.match(r"\s*(none\b|n/?a\b|not applicable|i (do not|don.?t) (have|hold)|no (second|other|secondary)|"
                r"did not take|do not recall|don.?t recall|no score|not listed)", o, re.I)]
        if len(hits) == 1:
            return hits[0]
    deg = re.match(r"(bachelor|master|associate|doctor)", v)
    if deg and not loose:
        # "Bachelor of Science" for a list that says "Bachelor's Degree".
        hits = [i for i, o in enumerate(options) if o.strip().lower().startswith(deg.group(1))]
        if len(hits) == 1:
            return hits[0]
    if len(loose) > 1:
        # "Mobile" among "Personal Mobile" and "Work Mobile" (Federal Reserve's Phone Device Type, three runs): the
        # applicant's own, not the employer's.
        personal = [i for i in loose if re.search(r"\bpersonal\b", options[i], re.I)]
        if len(personal) == 1:
            return personal[0]
    if prefix:
        return min(prefix, key=lambda i: len(options[i]))
    words = re.findall(r"[a-z0-9]+", v)
    if len(words) >= 2 and not loose:
        # The answer's words in order, the row starting with the first: "Computer Science" is the list's "Computer and
        # Information Science", never "Business Management Science and Computer System".
        rx = re.compile(r"^\W*" + r"\b.*?\b".join(re.escape(w) for w in words) + r"\b")
        rows = [i for i, o in enumerate(options) if rx.search(str(o).lower())]
        if rows:
            return min(rows, key=lambda i: len(options[i]))
    return None


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                        "nov", "dec"], 1)}


def as_iso_date(value: str) -> str | None:
    v = value.strip()
    if m := re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", v):
        return v
    if m := re.fullmatch(r"(\d{4})-(\d{1,2})", v):
        return f"{m.group(1)}-{int(m.group(2)):02d}-01"
    if m := re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", v):
        return f"{m.group(3)}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    if m := re.fullmatch(r"(\d{1,2})/(\d{4})", v):
        return f"{m.group(2)}-{int(m.group(1)):02d}-01"
    if m := re.search(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2},\s*)?(\d{4})", v.lower()):
        if m.group(1) in _MONTHS:
            day = int(m.group(2).rstrip(", ")) if m.group(2) else 1
            return f"{m.group(3)}-{_MONTHS[m.group(1)]:02d}-{day:02d}"
    return None


UPLOADED_JS = r"""
e => (e.files && e.files.length) ? 1 :
  ((e.closest('[data-automation-id^="formField"], [data-automation-id=resumeUpload]') || e.parentElement || e.getRootNode())
     .querySelector('[data-automation-id=file-upload-item]') ? 1 : 0)
"""


# A drop zone drawn as a component (SmartRecruiters' spl-dropzone): what the component itself shows. `disabled` while
# the site is still reading an earlier upload; `lists` when it shows its files in a list of its own (a zone marked
# hidefilelist does not); `shown` how many it lists.
_ZONE_JS = r"""
e => { const root = e.getRootNode(); const host = root && root.host;
  if (!host) return {zone: false};
  const list = root.querySelector('[class*="file-list"]');
  return {zone: true,
          disabled: !!(e.disabled || host.hasAttribute('disabled') || root.querySelector('[class*="dropzone--disabled"]')),
          lists: !!list && !host.hasAttribute('hidefilelist'),
          shown: list ? list.children.length : 0}; }
"""


def _zone(box) -> dict:
    try:
        return box.evaluate(_ZONE_JS) or {}
    except Exception:  # noqa: BLE001 - a zone that cannot be read is treated as a plain file input
        return {}


US_STATES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado",
             "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
             "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
             "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts",
             "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
             "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico",
             "NY": "New York", "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
             "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
             "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
             "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming"}
_CITY_STATE = re.compile(r"^([A-Za-z][A-Za-z .'-]+),\s*([A-Za-z]{2})$")


def _place(f: dict, value: str) -> tuple[str, str, str] | None:
    """A "City, ST" answer for a location autocomplete (Greenhouse's "Location (City)"): (city, state name, state
    abbreviation)."""
    if not re.search(r"location|city|where (are you|do you)", f.get("label") or "", re.I):
        return None
    m = _CITY_STATE.match(value.strip())
    if not m or m.group(2).upper() not in US_STATES:
        return None
    return m.group(1).strip(), US_STATES[m.group(2).upper()], m.group(2).upper()


def _place_option(opts: list[str], place: tuple[str, str, str]) -> int | None:
    """The option naming that city in that state, else None."""
    city, state, abbr = place
    for i, o in enumerate(opts):
        parts = [x.strip().lower() for x in o.split(",")]
        if parts and parts[0] == city.lower() and any(x in (state.lower(), abbr.lower()) for x in parts[1:]):
            return i
    return None


_JSDROP_MARK = """(e, v) => { const all = [...e.querySelectorAll('li[data-dropdown-selection]')]
  .filter(x => x.getAttribute('data-dropdown-selection') === v);
  // The live list holds some rows twice, one copy hidden: the copy on screen first.
  const li = all.find(x => x.getBoundingClientRect().height > 0) || all[0];
  document.querySelectorAll('[data-jf-pick], [data-jf-cat]').forEach(x => { x.removeAttribute('data-jf-pick');
                                                                        x.removeAttribute('data-jf-cat'); });
  if (!li) return false; li.setAttribute('data-jf-pick', '1');
  // A row inside a collapsed category ("How did you hear about us?": Academic competition > ...) shows once its
  // category is opened.
  const cat = li.closest('.dropdown-category-container');
  const head = cat && cat.querySelector('.category-name-container');
  if (head && li.getBoundingClientRect().height === 0) head.setAttribute('data-jf-cat', '1');
  return true; }"""


def _fill_jsdrop(page, f: dict, value) -> bool:
    box = page.locator(_sel(f)).first
    rows = box.evaluate("e => [...e.querySelectorAll('li[data-dropdown-selection]')]"
                        ".map(li => li.getAttribute('data-dropdown-selection'))") or []
    want = value[0] if isinstance(value, list) and value else value
    i = _match(rows, str(want))
    if i is None:
        return False
    is_open = box.evaluate("e => e.classList.contains('open') || (e.querySelector('.dropdown-container') && "
                           "getComputedStyle(e.querySelector('.dropdown-container')).display !== 'none')")
    if not is_open:                        # its box toggles: a list already open would be closed by a click
        box.locator(".preview-box").first.click()
        page.wait_for_timeout(300)
    search = box.locator("input.dropdown-search-input")
    if len(rows) > 20 and search.count() and search.first.is_visible():
        search.first.fill(rows[i][:40])
        page.wait_for_timeout(400)
    if not box.evaluate(_JSDROP_MARK, rows[i]):
        return False
    head = page.locator('[data-jf-cat="1"]')
    if head.count():
        head.first.click(timeout=5000)
        page.wait_for_timeout(300)
    page.locator('[data-jf-pick="1"]').first.scroll_into_view_if_needed(timeout=3000)
    page.locator('[data-jf-pick="1"]').first.click(timeout=5000)
    page.wait_for_timeout(300)
    held = box.evaluate("e => (e.querySelector('input[type=hidden]') || {}).value || ''")
    return bool(held)


_NAMED_MISSING = (
    re.compile(r"to the question\s+['\u2018\u2019\"\u201c\u201d](.+?)['\u2018\u2019\"\u201c\u201d]\s*\.?\s*$", re.M),
    re.compile(r"^\s*([A-Z][^\n]{1,60}?)\s+(?:can.?t|cannot|must not) be (?:blank|empty)\b", re.M),
    # Ashby: "Missing entry for required field: <the question>"
    re.compile(r"Missing entry for required field:\s*([^\n]{3,400}?)\s*$", re.M),
)
_GENERIC_MISSING = re.compile(r"^(?:multiple choice|yes\s*/\s*no|single choice|text) answers?\b", re.I)


def named_missing(page) -> tuple[list[str], bool]:
    """The questions a refused form names as missing ("Please select at least 1 option to the question 'X'.", "State
    can't be blank."), and whether it says yes/no answers are blank. Pinpoint lists these at the top of the form and
    marks no field."""
    try:
        text = page.inner_text("body")[:20000]
    except Exception:  # noqa: BLE001
        return [], False
    names = []
    for rx in _NAMED_MISSING:
        for m in rx.finditer(text):
            n = " ".join(m.group(1).split())
            if n and not _GENERIC_MISSING.match(n) and n not in names:
                names.append(n)
    yes_no = bool(re.search(r"yes\s*/\s*no answers? to questions? can.?t be blank", text, re.I))
    return names[:20], yes_no


def _named_hit(label: str, names: list[str]) -> bool:
    low = re.sub(r"[\s*\u2731]+", " ", label or "").strip().lower()
    return any(n.lower() == low or (len(n) >= 12 and n.lower() in low) or (len(low) >= 12 and low in n.lower())
               for n in names)


def _cx_select_holds(page, el, v) -> bool:
    """Whether one of Oracle's lists (cx-select) kept its pick."""
    try:
        if "cx-select-input" not in (el.get_attribute("class") or ""):
            return True
        ident = el.get_attribute("id") or ""
        if not ident or '"' in ident:
            return True
        reset = page.locator(f'[id="{ident}-reset-button"]')
        page.wait_for_timeout(250)
        if reset.count():
            return True
        el.evaluate("e => e.blur()")
        page.wait_for_timeout(400)
        if reset.count() or el.input_value().strip():
            return True                            # a pick, or a box that keeps typed text (an address line)
        el.click()
        el.fill("")
        el.press_sequentially(str(v), delay=60)
        page.wait_for_timeout(1200)
        page.keyboard.press("ArrowDown")
        page.keyboard.press("Enter")
        page.wait_for_timeout(500)
        el.evaluate("e => e.blur()")
        page.wait_for_timeout(400)
        held = el.input_value().strip()
        if held and _match([held], str(v)) is None:
            if reset.count():
                reset.first.click(timeout=3000)    # another row than the one meant: an empty box, not a wrong answer
            return False
        return bool(held) or reset.count() > 0
    except Exception:  # noqa: BLE001
        return True


def _chosen(shown: str, want: str, f: dict) -> bool:
    """Whether a list button shows `want`: its text equals it, or is the control's own label followed by it. Google's
    Material select reads back "Preferred Location" + "Mountain View, CA, USA" with no space between, so a pick that
    had taken was reported as a failure, the list was opened again and the form still said "Select your preferred
    location"."""
    norm = lambda x: re.sub(r"\s+", " ", str(x or "")).strip().lower()
    got, w, label = norm(shown), norm(want), norm(f.get("label"))
    if got == w:
        return True
    label = re.sub(r"\s*[*✱]+\s*$", "", label).strip()
    return bool(label) and got.startswith(label) and got[len(label):].strip() == w


def fill(page, f: dict, value, resume_path: str | None = None, typed: bool = False, _retry: int = 0) -> bool:
    """Write one answer. Returns False when the control would not take it.
    typed=True types text key by key and leaves the field (Workday's inputs
    keep only what was typed and committed on blur)."""
    kind, sel = f["kind"], _sel(f)
    try:
        if not page.locator(sel).count():
            return False      # the page was redrawn since it was read (an answer rebuilt it): the next pass finds it
        if kind == "file":
            if not resume_path:
                return False
            box = page.locator(sel).first
            zone = _zone(box) if f.get("shadow") else {}
            if zone.get("zone"):
                # SmartRecruiters has two drop zones: "apply with resume" at the top and the required Resume section.
                # While the site reads the first upload the second zone is disabled: a file set then is in the input
                # and not in the form, the input's own count said "already attached" on every later pass, and Next
                # answered "Please attach your resume" three times. So: wait for the zone to be usable, and believe
                # the zone's own list, not the input, about what is attached.
                for _ in range(30):
                    if not zone.get("disabled"):
                        break
                    page.wait_for_timeout(500)
                    zone = _zone(box)
                if zone.get("lists"):
                    if zone.get("shown"):
                        return True                # the site attached it itself, or an earlier pass did
                elif box.evaluate(UPLOADED_JS):
                    return True
            elif box.evaluate(UPLOADED_JS):
                return True                        # already attached (the resume goes in first)
            box.set_input_files(resume_path)
            if f.get("shadow"):
                # A drop zone inside a component takes a moment to show the file. Wait for the zone to list it, or
                # for the file's name to appear, a few seconds at most; a zone still switched off after that did
                # not take the file, and the caller is told so.
                try:
                    name = str(resume_path).replace("\\", "/").rsplit("/", 1)[-1]
                    for tries in range(16):
                        zone = _zone(box)
                        if zone.get("shown") or page.get_by_text(name, exact=False).count():
                            break
                        if not zone.get("lists") and not zone.get("disabled") and tries >= 3:
                            break                  # a zone with no list of its own: nothing more to wait for
                        page.wait_for_timeout(500)
                    if zone.get("disabled"):
                        return False               # still switched off: the form did not take the file
                except Exception:  # noqa: BLE001
                    pass
            try:                                   # Workday shows "Successfully Uploaded!" when it is in
                if page.locator('[data-automation-id=file-upload-input-ref]').count():
                    page.wait_for_selector('[data-automation-id=file-upload-successful], '
                                           '[data-automation-id=file-upload-item-name]', timeout=20000)
            except Exception:  # noqa: BLE001
                pass
            return True
        if f.get("control") == "jsdrop":
            return _fill_jsdrop(page, f, value)
        if f.get("control") == "tinymce":
            return _fill_tinymce(page, f, str(value))
        if f.get("control") == "prompt":
            return _fill_prompt(page, f, value)
        if f.get("control") == "wd-date":
            return _fill_wd_date(page, f, value)
        if f.get("control") == "oracle-date":
            return _fill_oracle_date(page, f, value)
        if str(f.get("control", "")).startswith("input") and (when := _MONTH_DATE.match(str(value))) \
                and _read_only(page.locator(sel).first) and _fill_calendar(page, f, when):
            return True
        if f.get("control") == "checkbox-bool":
            box = page.locator(sel).first
            want = str(value).strip().lower() in ("yes", "true", "1")
            if box.is_checked() != want:
                # Oracle draws the box over a hidden input (input-row__hidden-control) and registers only a click on
                # its drawn label.
                bid = box.get_attribute("id")
                drawn = page.locator(f'label[for="{bid}"]').first if bid else None
                hidden = not box.is_visible() or "hidden-control" in (box.get_attribute("class") or "")
                if hidden and drawn is not None and drawn.count():
                    drawn.click()
                    page.wait_for_timeout(200)
                if box.is_checked() != want:
                    try:
                        box.set_checked(want, force=True)
                    except Exception:  # noqa: BLE001 - styled boxes: click the wrapper
                        box.locator("xpath=..").click()
            return box.is_checked() == want
        if f.get("control") in ("buttons", "role-radio", "role-checkbox"):
            for w in (value if isinstance(value, list) else [value]):
                i = _match(f["options"], str(w))
                if i is None:
                    return False
                btn = page.locator(_sel(f, i)).first
                # Ashby's Yes / No buttons toggle: a press on the one already pressed takes the answer away.
                try:
                    on = btn.evaluate("e => e.getAttribute('aria-pressed') === 'true' || e.getAttribute('aria-checked') "
                                      "=== 'true' || e.getAttribute('aria-selected') === 'true'")
                except Exception:  # noqa: BLE001
                    on = False
                if not on:
                    btn.click()
            return True
        if kind == "listbutton":
            for v in (value if isinstance(value, list) else [value]):
                cur = read_back(page, f)
                if isinstance(cur, str) and _chosen(cur, str(v), f):
                    continue                 # already chosen
                clear_popups(page)           # a list left open by an earlier field covers this button
                opts = page.evaluate(COMBO_OPTIONS_JS, f["jf"])
                for _ in range(2):           # a list left open by Escape-proof widgets closes on click
                    if opts:
                        break
                    page.locator(sel).first.click()
                    page.wait_for_timeout(500)
                    opts = page.evaluate(COMBO_OPTIONS_JS, f["jf"])
                full = _all_options(page, f) if opts else []
                i = _match(full, str(v))
                if i is None:
                    full, i = _select2_search(page, f, str(v), full)
                if i is None or not _pick_text(page, f, full[i]):
                    page.keyboard.press("Escape")
                    return False
                # The label changes a moment after the click, later when two applications and a model share the
                # machine.
                want = re.sub(r"\s+", " ", full[i]).strip().lower()
                for _ in range(8):
                    page.wait_for_timeout(400)
                    got = read_back(page, f)
                    if isinstance(got, str) and _chosen(got, want, f):
                        break
                else:                            # still "Select One", or still the value that was there
                    return False
            return True
        if f.get("control") == "input:date":
            iso = as_iso_date(str(value))
            if not iso:
                return False
            page.locator(sel).first.fill(iso)
            return True
        if f.get("control") == "input:month":
            # A month box takes only "YYYY-MM".
            iso = as_iso_date(str(value)) or (str(value) + "-01" if re.fullmatch(r"\d{4}-\d{2}", str(value)) else None)
            if not iso:
                return False
            page.locator(sel).first.fill(iso[:7])
            return True
        if f.get("control") in ("radio", "checkbox"):
            wanted = value if isinstance(value, list) else [value]
            for w in wanted:
                i = _match(f["options"], str(w))
                if i is None:
                    return False
                box = page.locator(_sel(f, i)).first
                if not _check_box(page, box):
                    return False
            return True
        el = page.locator(sel).first
        if kind in ("select", "multiselect") and f.get("control", "").startswith("select"):
            el.select_option(label=value if isinstance(value, list) else [value][0])
            return True
        if kind == "combobox" and not page.locator(sel).first.is_visible():
            # A filter box that is drawn only while its list is open: open it, and the usual way below types and
            # picks.
            try:
                if page.locator(sel).first.evaluate(
                        "e => { const r = e.getRootNode(); const b = r && r.querySelector && r.querySelector("
                        "'[role=button][aria-expanded], [part~=frame]'); if (!b || b.contains(e)) return false;"
                        " b.setAttribute('data-jf-open', '1'); return true; }"):
                    page.locator('[data-jf-open="1"]').first.click(timeout=3000)
                    page.wait_for_timeout(500)
                    page.locator('[data-jf-open="1"]').first.evaluate("e => e.removeAttribute('data-jf-open')")
            except Exception:  # noqa: BLE001 - no such frame: the hidden options below
                pass
        if kind == "combobox" and not page.locator(sel).first.is_visible():
            # An input that is not drawn cannot be clicked or typed into; its options are still in the page, so pick
            # from them directly.
            hidden = page.evaluate(COMBO_OPTIONS_JS, f["jf"])
            for v in (value if isinstance(value, list) else [value]):
                i = _match(hidden, _combo_value(v))
                if i is None or not page.evaluate(COMBO_PICK_JS, [f["jf"], i]):
                    return False
            page.wait_for_timeout(200)
            return True
        if kind == "combobox":
            values = value if isinstance(value, list) else [value]
            for v in values:
                said, v = str(v), _combo_value(v)
                try:
                    el.click(timeout=4000)
                except Exception:  # noqa: BLE001
                    # react-select's own "Select..." placeholder lies over its input and takes the click. Click
                    # through it.
                    el.click(force=True, timeout=4000)
                place = _place(f, str(v))
                if _read_only(el):
                    # A list that takes no typing (Workable's "standardized admissions test" box is a read-only input
                    # over its own rows): the row is picked as it stands. Typing into it raised, and "None" was
                    # "refused".
                    opts = waits.options_ready(page, f, 700, fixed_step_ms=700)
                    i = _match(opts, str(v))
                    if i is None or not (_pick_text(page, f, opts[i], scroll=False)
                                         or page.evaluate(COMBO_PICK_JS, [f["jf"], i])):
                        page.keyboard.press("Escape")
                        return False
                    page.wait_for_timeout(150)
                    continue
                if f.get("shadow"):
                    # A component list that already shows text (the site's memory of an earlier application) keeps it
                    # but drops the pick when the same text is typed over it: LLNL's race list held "Two or More
                    # Races" as text, the pick never registered and Submit was refused. Cleared first, so the
                    # component starts from empty.
                    try:
                        if (el.input_value(timeout=1000) or "").strip():
                            el.fill("")
                            page.wait_for_timeout(200)
                    except Exception:  # noqa: BLE001
                        pass
                el.fill(place[0] if place else str(v))
                # Searchable lists (schools) load as you type, a place list comes from a server: the options are taken
                # the moment they are listed and settled, at most 0.7 s (3.5 s for a place) as before (waits.py).
                if waits.no_list_exit() and not place and not waits.until(
                        page, lambda: waits.shows_a_list(page, f), 300, poll_ms=100) and _keeps_typed(page, el, v):
                    continue                           # a box that only suggests and showed nothing: what was typed
                opts = waits.options_ready(page, f, 3500 if place else 700, fixed_step_ms=700)
                if not opts and len(str(v)) <= 80:
                    # Oracle's address boxes show suggestions only for real keystrokes, and the list comes from a
                    # server.
                    el.fill("")
                    el.press_sequentially(place[0] if place else str(v), delay=70)
                    opts = waits.options_ready(page, f, 3500, fixed_step_ms=700)
                if not opts:
                    el.fill("")
                    opts = waits.options_ready(page, f, 500)
                i = None
                if re.search(r"\bU\.?S\.? citizen", said, re.I):
                    el.fill("")                       # typing "No" filtered a status list: read the whole list
                    opts = waits.options_ready(page, f, 500) or opts
                if re.search(r"\bU\.?S\.? citizen", said, re.I) and not any(re.match(r"(yes|no)\b", o.strip(), re.I) for o in opts):
                    # A status list ("I am a U.S. citizen or permanent resident (Green Card holder)", "I currently
                    # hold an H-1B visa...") where the answer was written for a text box.
                    cit = [k for k, o in enumerate(opts) if re.search(r"\bU\.?S\.? citizen", o, re.I)]
                    if len(cit) == 1:
                        i = cit[0]
                if i is None:
                    i = _place_option(opts, place) if place else _match(opts, str(v))
                if i is None and place:
                    i = _match(opts, str(v))
                if i is None and f.get("prefer"):
                    i = _own_row(opts, str(v), f["prefer"])
                if i is None and re.search(r"universit|school|college|institution|employer|company", f.get("label") or "", re.I):
                    other = [k for k, o in enumerate(opts)
                             if re.match(r"\s*(other|not listed|my (school|employer|company) is not)\b", o, re.I)]
                    if len(other) == 1:
                        i = other[0]
                    elif len(other) > 1:
                        i = _other_kind(opts, other, str(v))
                # A real click on the option (Oracle's cx-select ignores values set by script).
                if i is None or not (_pick_text(page, f, opts[i], scroll=False)
                                     or page.evaluate(COMBO_PICK_JS, [f["jf"], i])):
                    if _keeps_typed(page, el, v):
                        # A text box that only suggests. Nothing on its list matched, and it keeps what is typed when
                        # left: that is its answer.
                        continue
                    page.keyboard.press("Escape")
                    el.fill("")
                    if re.search(r"\bcounty\b", f.get("label") or "", re.I) and _retry < 2 \
                            and not re.search(r"\bcity\b", str(v), re.I):
                        for alt in (f"{v} City", f"City of {v}"):
                            if fill(page, f, alt, resume_path, typed, 2):
                                return True
                        return False
                    if str(v).strip().upper() == "USD" and _retry < 2:
                        # Oracle's Currency Code list searches by name: "USD" found nothing.
                        for alt in ("US Dollar", "United States Dollar"):
                            if fill(page, f, alt, resume_path, typed, 2):
                                return True
                        return False
                    if place and not opts and _retry < 2:
                        # A place service that answers "No results" for every city: wait, then type it again, the
                        # second time as the city alone.
                        page.wait_for_timeout(4000 * (_retry + 1))
                        again = place[0] if _retry else value
                        if fill(page, f, again, resume_path, typed, _retry + 1):
                            return True
                        if _retry == 0:
                            # A box that searches countries only: the country, if the list offers it.
                            return fill(page, f, "United States", resume_path, typed, 2)
                        return False
                    return False
                page.wait_for_timeout(150)
                if len(values) == 1 and not _cx_select_holds(page, el, opts[i] if i is not None and i < len(opts) else v):
                    return False
            return True
        if typed:
            _type_into(el, str(value))
        else:
            el.fill(str(value))
        return True
    except Exception:  # noqa: BLE001 - a control that refuses is a stop, not a crash
        return False


def _check_box(page, box) -> bool:
    """Tick a radio or checkbox the way its page allows, and say whether it is ticked. A drawn control often hides the
    real input: under a label that names it, inside a label, or inside a wrapper that carries the role."""
    def ticked() -> bool:
        try:
            return box.is_checked()
        except Exception:  # noqa: BLE001
            return False
    try:
        box.check(timeout=3000)
    except Exception:  # noqa: BLE001 - not drawn, or covered: the ways below
        pass
    if ticked():
        return True
    bid = None
    try:
        bid = box.get_attribute("id")
    except Exception:  # noqa: BLE001
        pass
    ways = ([page.locator(f'label[for="{bid}"]').first] if bid else []) + [
        box.locator("xpath=ancestor::label[1]"),
        box.locator("xpath=ancestor::*[@role='radio' or @role='checkbox'][1]")]
    for way in ways:
        try:
            if way.count() and way.first.is_visible():
                way.first.click(timeout=3000)
                page.wait_for_timeout(150)
        except Exception:  # noqa: BLE001
            continue
        if ticked():
            return True
    try:
        box.evaluate("e => e.click()")               # the input's own click, drawn or not
        page.wait_for_timeout(150)
    except Exception:  # noqa: BLE001
        pass
    return ticked()


def _keeps_typed(page, el, value) -> bool:
    """Type `value` into a box that offers suggestions, leave the box without picking one, and say whether the text
    is still there. A list that only takes its own options empties itself; a text box with suggestions does not."""
    try:
        if el.evaluate("e => e.tagName") != "INPUT" or el.get_attribute("readonly") is not None:
            return False
        want = " ".join(str(value).split())
        if not want or len(want) > 120:
            return False
        el.fill("")
        el.press_sequentially(want, delay=25)
        page.wait_for_timeout(300)
        el.evaluate("e => e.blur()")
        page.wait_for_timeout(600)
        return " ".join((el.input_value() or "").split()).lower() == want.lower()
    except Exception:  # noqa: BLE001
        return False


def _other_kind(opts: list[str], other: list[int], value: str) -> int | None:
    """Several "Other" rows: the one that describes the employer. A university or lab is Research, a bank or fund is
    Finance, a software company is Tech. Never the row that says there is no employment."""
    kinds = [("research", r"universit|college|institute|laborator|\blab\b|research|school"),
             ("financ", r"bank|capital|trading|fund|invest|securit|asset|financ|insurance|credit"),
             ("tech", r"software|technolog|systems|cloud|\bai\b|labs?\b|robotic|data")]
    for word, rx in kinds:
        if re.search(rx, value, re.I):
            hits = [i for i in other if word in opts[i].lower()
                    and not re.search(r"\bno\b|none|unemploy", opts[i], re.I)]
            if len(hits) == 1:
                return hits[0]
    return None


def _read_only(el) -> bool:
    """A list's box that cannot be typed into."""
    try:
        return el.get_attribute("readonly", timeout=1000) is not None
    except Exception:  # noqa: BLE001
        return False


_MONTH_DATE = re.compile(r"^\s*(January|February|March|April|May|June|July|August|September|October|November|December)"
                         r"(?:\s+(\d{1,2}),?)?\s+(20\d\d)\s*$", re.I)
# One press toward the month asked for, or the day itself: the arrows carry their month as their name ("December 2026").
_CALENDAR_JS = r"""([id, want, day]) => {
  const el = document.querySelector('[data-jf-id="' + id + '"]'); if (!el) return 'none';
  const M = ['january','february','march','april','may','june','july','august','september','october','november','december'];
  const rx = new RegExp('^(' + M.join('|') + ') (\\d{4})$', 'i');
  let box = el.parentElement, nav = [];
  for (let i = 0; box && i < 6; i++) {
    nav = [...box.querySelectorAll('button[aria-label]')].map(b => [rx.exec(b.getAttribute('aria-label').trim()), b])
      .filter(x => x[0]).map(x => [+x[0][2] * 12 + M.indexOf(x[0][1].toLowerCase()), x[1]]).sort((a, c) => a[0] - c[0]);
    if (nav.length) break;
    box = box.parentElement;
  }
  if (!box || !nav.length) return 'none';
  const shown = nav.length > 1 ? Math.round((nav[0][0] + nav[nav.length - 1][0]) / 2) : nav[0][0] - 1;
  if (shown === want) {
    const b = [...box.querySelectorAll('button')].find(x => !x.getAttribute('aria-label') && x.textContent.trim() === String(day) && !x.disabled);
    if (!b) return 'none';
    b.click(); return 'picked';
  }
  const step = want > shown ? nav[nav.length - 1][1] : nav[0][1];
  if (step.disabled) return 'none';
  step.click(); return 'moved';
}"""


def _fill_calendar(page, f: dict, when: re.Match) -> bool:
    """A read-only date box with a month calendar. The arrows are walked to the month and a day clicked: the one given,
    else the 17th, which a month grid shows once."""
    month = [m.lower() for m in ("January", "February", "March", "April", "May", "June", "July", "August", "September",
                                 "October", "November", "December")].index(when.group(1).lower())
    day = int(when.group(2)) if when.group(2) else 17
    try:
        box = page.locator(_sel(f)).first
        box.click(timeout=3000)
        for _ in range(48):
            page.wait_for_timeout(150)
            got = page.evaluate(_CALENDAR_JS, [f["jf"], int(when.group(3)) * 12 + month, day])
            if got == "picked":
                page.wait_for_timeout(300)
                return bool((box.input_value() or "").strip())
            if got != "moved":
                return False
    except Exception:  # noqa: BLE001 - a calendar that will not move leaves the field unfilled
        return False
    return False


def _combo_value(v):
    m = re.match(r"\s*(yes|no)\s*:\s*\S", str(v), re.I)
    return m.group(1).capitalize() if m else v


def _type_into(el, text: str) -> None:
    """Key by key, then leave the field (Tab), as a person does."""
    el.click()
    el.press("Control+a")
    if len(text) > 200:                       # long text: insert it, then one real keystroke
        el.fill(text)
        el.press("End")
        el.press_sequentially(" ")
        el.press("Backspace")
    else:
        el.press("Delete")
        el.press_sequentially(text, delay=12)
    el.press("Tab")


# Where "LinkedIn" lives when a prompt's search does not look inside its
# categories, most likely first.
_CATEGORY_HINTS = [re.compile(p, re.I) for p in (r"social", r"job ?board", r"online|internet|web(?!\s*site)", r"media",
                                                   r"career|advert")]
KINDS_JS = ("(id) => {" + _COMBO_SCOPE +
            "  return opts.map(o => [txt(o), o.getAttribute('data-uxi-multiselectlistitem-hassidecharm') === 'true' ||\n"
            "    !!o.querySelector('[data-uxi-multiselectlistitem-hassidecharm=true], [data-automation-id=promptOptionMore]')]);\n}")


def _hint_rank(text: str) -> int:
    return next((i for i, rx in enumerate(_CATEGORY_HINTS) if rx.search(text)), len(_CATEGORY_HINTS))


def _prompt_results(page, f: dict, timeout: float = 7000) -> list[str]:
    """The results of the search just run, once they have arrived."""
    waited = 0
    opts: list[str] = []
    while waited < timeout:
        page.wait_for_timeout(300)
        waited += 300
        opts = page.evaluate(COMBO_OPTIONS_JS, f["jf"])
        if opts:
            page.wait_for_timeout(250)                 # rows arrive in batches
            return page.evaluate(COMBO_OPTIONS_JS, f["jf"])
    return opts


def _close_prompt(page) -> None:
    """Close a prompt's results without cancelling a pick: click inert text."""
    for sel in ('h3[tabindex="-1"]', 'h2[tabindex="-1"]', "[data-automation-id=jobPostingHeader]", "h1", "h2", "h3"):
        loc = page.locator(sel)
        if loc.count() and loc.first.is_visible():
            try:
                loc.first.click(timeout=2000)
                return
            except Exception:  # noqa: BLE001
                continue


def _skill_same(c, v: str) -> bool:
    """A pill or row that is skill `v`: the same name, or the name and a qualifier ("Java (Programming Language)"),
    never a longer word ("JavaScript" is not "Java", "GitHub" is not "Git")."""
    return bool(re.match(re.escape(v.strip()) + r"(?![\w+#])", str(c).strip(), re.I))


# Whether something else is drawn over an element's middle (where a click would land).
_COVERED_JS = """e => { const r = e.getBoundingClientRect(); if (!r.width || !r.height) return false;
  const t = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
  return !!t && t !== e && !e.contains(t); }"""


def _focus_prompt(box) -> None:
    """Click a search prompt's box, as a person does. Workday's multiselect draws its box see-through under the list of
    picks already made, so with a pick in it that list takes the click and Playwright waited out its 15 s twice. A
    covered box is focused instead, and the typing and Enter that follow go to it."""
    try:
        box.scroll_into_view_if_needed(timeout=2000)
        covered = bool(box.evaluate(_COVERED_JS))
    except Exception:  # noqa: BLE001
        covered = False
    if not covered:
        try:
            box.click(timeout=5000)
            return
        except Exception:  # noqa: BLE001 - covered after all
            pass
    box.focus()


def _fill_prompt(page, f: dict, value) -> bool:
    """Workday's search prompt: type, Enter, pick the matching result (opening a category when the result is one), then
    check the pick shows. With f["pick_any"] each value is searched once and only a row that is that skill is picked
    (_skill_same), one the list does not offer is skipped rather than typed as free text, one that goes wrong does
    not stop the others, and the box counts as filled when it shows at least one pick."""
    pick_any = bool(f.get("pick_any"))
    box = page.locator(_sel(f)).first
    missed = 0
    for v in (value if isinstance(value, list) else [value]):
        v = str(v)
        if pick_any and missed >= 3 and not (read_back(page, f) or []):
            # Three skills in a row the list would not give, and none in: it offers none of them.
            break
        try:
            ok = _prompt_one(page, f, box, v, pick_any)
            missed = 0 if ok else missed + 1
        except Exception:  # noqa: BLE001
            if not pick_any:
                raise
            missed += 1
            try:
                _close_prompt(page)
            except Exception:  # noqa: BLE001
                pass
            continue
        if not ok and not pick_any:
            return False
    if pick_any:
        now = read_back(page, f) or []
        return bool(now)
    return True


def prompt_options(page, f: dict) -> list[str]:
    """The top rows a Workday search prompt offers with nothing typed (its own leaves and category names), read once;
    [] when they cannot be read. run.fill_plan picks a fallback answer from them instead of searching for each in
    turn: Penn State's source list had no "LinkedIn", and trying six other sources one after another, each a search
    and a look through up to four categories, took 165 s."""
    try:
        box = page.locator(_sel(f)).first
        _focus_prompt(box)
        if box.input_value():
            box.fill("")
        box.press("Enter")
        opts = _prompt_results(page, f, timeout=4000)
        _close_prompt(page)
        return [str(o) for o in opts if str(o).strip()]
    except Exception:  # noqa: BLE001 - a list that cannot be read: the caller tries its answers one by one
        try:
            _close_prompt(page)
        except Exception:  # noqa: BLE001
            pass
        return []


def _prompt_one(page, f: dict, box, v: str, pick_any: bool) -> bool:
    """One value into a search prompt (see _fill_prompt); True when it shows as picked."""
    cur = read_back(page, f) or []
    cur = cur if isinstance(cur, list) else [cur]
    same = (lambda c: _skill_same(c, v)) if pick_any else (lambda c: _match([c], v) is not None)
    if any(same(c) for c in cur):
        return True                                  # already chosen (Country Phone Code from Country)
    picked = False
    for query in ((v,) if pick_any else (v, "")):   # the value, then the category list
        _focus_prompt(box)
        if box.input_value():
            box.fill("")                             # no Backspace: on an empty box it deletes a pick
        if query:
            box.press_sequentially(query, delay=15)
        box.press("Enter")
        opts = _prompt_results(page, f)
        if pick_any:                                 # the skill itself, else the skill with a qualifier, never a near name
            i = next((k for k, o in enumerate(opts) if o.strip().lower() == v.strip().lower()), None)
            if i is None:
                i = next((k for k, o in enumerate(opts) if _skill_same(o, v)), None)
        else:
            i = _match(opts, v)
        if i is not None:
            kind = _pick_text(page, f, opts[i], scroll=False)
            if kind == "category":                   # "LinkedIn" was a category name too
                sub = _prompt_results(page, f)
                j = _match(sub, v)
                kind = _pick_text(page, f, sub[j], scroll=False) if j is not None else None
            picked = kind == "leaf"
        elif not query:
            # No search inside categories: open the likely categories, one
            # at a time. Never a plain row: clicking one picks it.
            cats = sorted((t for t, is_cat in page.evaluate(KINDS_JS, f["jf"]) if is_cat), key=_hint_rank)[:4]
            for n, cat in enumerate(cats):
                if n:                                # no back control: close and reopen
                    _close_prompt(page)
                    _focus_prompt(box)
                    box.press("Enter")
                    _prompt_results(page, f)
                if _pick_text(page, f, cat, scroll=False) != "category":
                    continue
                sub = _prompt_results(page, f)
                j = _match(sub, v)
                if j is not None and _pick_text(page, f, sub[j], scroll=False) == "leaf":
                    picked = True
                    break
        if picked:
            break
    page.wait_for_timeout(400)
    _close_prompt(page)
    now = read_back(page, f) or []
    now = now if isinstance(now, list) else [now]
    return picked and any((same(c) if pick_any else (_match([c], v) is not None or v.lower() in c.lower())) for c in now)


def _fill_oracle_date(page, f: dict, value) -> bool:
    """Oracle's date: three dropdowns (month name, day, year), each picked by
    typing and a real click on the exact option."""
    v = str(value).strip()
    iso = as_iso_date(v) or (f"{v}-01-01" if re.fullmatch(r"\d{4}", v) else None)
    if not iso:
        return False
    y, m, d = iso[:4], int(iso[5:7]), int(iso[8:10])
    want = {"Month": _MONTH_NAMES[m - 1], "Day": str(d), "Year": y}
    inputs = page.locator(_sel(f) + " input")
    for i, part in enumerate(f.get("parts") or []):
        box = inputs.nth(i)
        sub = {"jf": f"{f['jf']}-{i}", "kind": "combobox"}
        box.evaluate("(e, id) => e.setAttribute('data-jf-id', id)", sub["jf"])
        box.click()
        box.fill(want[part][:3] if part == "Month" else want[part])
        page.wait_for_timeout(500)
        opts = page.evaluate(COMBO_OPTIONS_JS, sub["jf"])
        j = _match(opts, want[part])
        if j is None and part == "Day":
            j = _match(opts, f"{d:02d}")
        if j is None or not _pick_text(page, sub, opts[j], scroll=False):
            page.keyboard.press("Tab")
            return False
        page.wait_for_timeout(150)
    return True


_MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
                "November", "December"]


def _fill_wd_date(page, f: dict, value) -> bool:
    """Workday's Month / Day / Year boxes: click the first, type the digits
    (it moves on by itself), then leave. Never Backspace inside them."""
    v = str(value).strip()
    iso = as_iso_date(v) or (f"{v}-01-01" if re.fullmatch(r"\d{4}", v) else None)
    if not iso:
        return False
    y, m, d = iso[:4], iso[5:7], iso[8:10]
    parts = f.get("parts") or ["Month", "Year"]
    digits = "".join({"Month": m, "Day": d, "Year": y}.get(p, "") for p in parts)
    first = page.locator(_sel(f) + ' input[data-automation-id^="dateSection"]').first
    try:
        first.click(timeout=4000)
    except Exception:  # noqa: BLE001
        # A work entry's From and To boxes hold a spinbutton 0.1 px wide: it cannot be clicked. A person clicks the
        # "MM" text; focus the input from there.
        shown = page.locator(_sel(f) + f' [data-automation-id="dateSection{parts[0]}-display"]').first
        try:
            shown.click(timeout=4000)
        except Exception:  # noqa: BLE001
            first.evaluate("e => e.focus()")
    page.keyboard.type(digits, delay=40)
    page.keyboard.press("Tab")
    page.wait_for_timeout(200)
    got = read_back(page, f) or ""
    want = "/".join({"Month": m, "Day": d, "Year": y}.get(p, "") for p in parts)
    return got == want


READ_JS = r"""
(id) => {
  const els = [...document.querySelectorAll('[data-jf-id="' + id + '"]')];
  const txt = e => (e.innerText || e.textContent || '').replace(/SVGs? (are )?not supported by this browser\.?/ig, ' ').replace(/\s+/g, ' ').trim();
  const labelOf = e => { const l = e.id && document.querySelector('label[for="' + CSS.escape(e.id) + '"]');
                         return l ? txt(l) : (e.closest('label') ? txt(e.closest('label')) : e.value); };
  if (!els.length) return null;
  const el = els[0];
  if (el.classList && el.classList.contains('standard-dropdown')) {
    const h = el.querySelector('input[type=hidden]');
    return h && h.value ? h.value : null;
  }
  if (el.getAttribute('data-automation-id') === 'dateInputWrapper') {      // Workday date boxes
    const shown = [...el.querySelectorAll('[data-automation-id$="-display"]')].map(txt);
    return shown.length && shown.every(s => /^\d+$/.test(s)) ? shown.join('/') : null;
  }
  if (el.getAttribute('data-uxi-widget-type') === 'selectinput') {          // Workday prompt: its pills
    const c = el.closest('[data-automation-id=multiSelectContainer]') || el.parentElement;
    const pills = [...c.querySelectorAll('[data-automation-id=selectedItem]')]
      .map(p => txt(p.querySelector('[data-automation-id=promptOption]') || p)).filter(Boolean);
    const lab = c.querySelector('[data-automation-id=promptSelectionLabel]');
    const single = lab ? txt(lab) : '';
    return pills.length ? pills : (single || null);
  }
  if (el.type === 'radio') { const c = els.find(e => e.checked); return c ? labelOf(c) : null; }
  if (el.type === 'checkbox' && els.length === 1 && (el.value === 'on' || !labelOf(el))) return el.checked ? 'Yes' : 'No';
  if (el.type === 'checkbox') { const c = els.filter(e => e.checked).map(labelOf); return c.length ? c : null; }
  // A placeholder ("Please Select", "--") is not an answer.
  const blank = s => !s || /^\W*(no answer|no selection|not selected|none selected|please (select|choose)\b.{0,30}|select( one| an option)?|choose( one)?)?\W*$/i.test(s);
  if (el.tagName === 'SELECT') { const o = [...el.selectedOptions].filter(o => o.value !== '' && !blank(txt(o))).map(o => txt(o));
                                 return el.multiple ? o : (o[0] || null); }
  if (el.classList && el.classList.contains('select2-selection')) {
    // select2 shows its pick in __rendered (with a "×" to clear it) and keeps it in the select it stands for: Yello's
    // "I wish to proceed with my application" held "Yes", read as empty, and the posting stopped. Its multi-select
    // shows each pick as a __choice.
    const choices = [...el.querySelectorAll('.select2-selection__choice')].map(c => {
      const k = c.cloneNode(true); k.querySelectorAll('.select2-selection__choice__remove').forEach(x => x.remove()); return txt(k); })
      .filter(Boolean);
    if (choices.length) return choices;
    const r = el.querySelector('.select2-selection__rendered');
    if (r) { const k = r.cloneNode(true); k.querySelectorAll('.select2-selection__clear, .select2-selection__placeholder').forEach(x => x.remove());
             const t = txt(k); if (!blank(t)) return t; }
    return null;
  }
  if (el.getAttribute('role') === 'combobox' || el.closest('[class*="select__control"]')
      || (el.getAttribute('aria-autocomplete') === 'list' && el.closest('.pcty-input-select-full-container'))) {
    const box = el.closest('[class*="select__control"]') || el.closest('.pcty-input-select-full-container') || el.parentElement;
    const v = box.querySelector('[class*="single-value"], [class*="singleValue"], .input-select-input-single-value');
    const multi = [...box.querySelectorAll('[class*="multi-value__label"]')].map(txt);
    if (el.tagName === 'BUTTON' && !multi.length && !v) {
      const shown = el.querySelector('[data-dropdown-value], [data-radix-select-value], span');
      const t = shown ? txt(shown) : txt(el);
      return blank(t) || /^(select|choose)\b/i.test(t) ? null : t;
    }
    if (!/^(INPUT|BUTTON|SELECT|TEXTAREA)$/.test(el.tagName) && !multi.length && !v) {
      // Paylocity: a <div role=combobox> shows its pick as text in itself, beside the list it owns; it has no value,
      // so "No" read back empty and was reported as refused.
      const c = el.cloneNode(true); c.querySelectorAll('[role=listbox], ul, [aria-hidden=true]').forEach(x => x.remove());
      const t = (c.textContent || '').replace(/\s+/g, ' ').trim();
      return blank(t) || /^(select|choose)\b/i.test(t) ? null : t;
    }
    return multi.length ? multi : (v && !blank(txt(v)) ? txt(v) : (blank(el.value) ? null : el.value));
  }
  if (el.matches('[role=radio], [role=checkbox]')) {
    const on = els.filter(b => b.getAttribute('aria-checked') === 'true')
      .map(b => b.getAttribute('aria-label') || b.getAttribute('label') || txt(b));
    return el.getAttribute('role') === 'radio' ? (on[0] || null) : (on.length ? on : null);
  }
  if (el.matches('[aria-haspopup=listbox], [role=combobox]')) { const t = txt(el); return t && !/^(select|choose)/i.test(t) ? t : null; }
  if (el.matches('button[aria-haspopup=true], button[aria-haspopup=menu]')) {      // a menu button shows its pick as its text
    const t = txt(el).replace(/\s*show menu$/i, '').trim(); return t && !/^(please )?(select|choose|pick)\b/i.test(t) ? t : null; }
  if (el.matches('button, [role=button]')) {
    const on = els.find(b => b.getAttribute('aria-pressed') === 'true' || /active|selected/i.test(b.className));
    return on ? txt(on) : null;
  }
  if (el.isContentEditable) return txt(el) || null;
  return el.value || null;
}
"""


READ_JS = shadow.deep(READ_JS)
FILE_LABEL_JS = shadow.deep(FILE_LABEL_JS)


_SHOWN_JS = """(id) => {
  const el = document.querySelector('[data-jf-id="' + id + '"]');
  return !!el && el.getClientRects().length > 0;
}"""


def clear(page, f: dict) -> bool:
    """Empty a text box as a person does (select all, Delete, leave it): a value the site put in a box that is to stay
    empty. True when it reads back empty."""
    try:
        _type_into(page.locator(_sel(f)).first, "")
    except Exception:  # noqa: BLE001
        return False
    return read_back(page, f) in (None, "", [])


def still_shown(page, f: dict) -> bool:
    """False when the field has left the page: removed, or hidden with everything around it. A form that draws a
    follow-up while "Yes" is chosen takes it away again when the answer above becomes "No". A field that cannot be
    checked counts as shown."""
    try:
        return bool(page.evaluate(_SHOWN_JS, f["jf"]))
    except Exception:  # noqa: BLE001
        return True


# The one shown box that now carries a field's name, or else its label: it takes over the field's tag.
_REATTACH_JS = r"""([id, name, label]) => {
  const clean = s => (s || '').replace(/[*\u2731]/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
  const free = e => e && /^(INPUT|SELECT|TEXTAREA)$/.test(e.tagName) && !/^(radio|checkbox|file|hidden)$/.test(e.type)
    && !e.hasAttribute('data-jf-id') && e.getClientRects().length > 0;
  let found = name ? [...document.getElementsByName(name)].filter(free) : [];
  if (found.length !== 1 && label) {
    found = [...new Set([...document.querySelectorAll('label[for]')].filter(l => clean(l.innerText) === clean(label))
      .map(l => document.getElementById(l.htmlFor)).filter(free))];
  }
  if (found.length !== 1) return null;
  found[0].setAttribute('data-jf-id', id);
  return found[0].getAttribute('role') || found[0].tagName.toLowerCase();
}"""


def reattach(page, f: dict) -> bool:
    """True when the field's box is on the page. A form that redraws a box after it was read leaves the field pointing
    at nothing: the one shown box with the same name, or the same label, takes its place. Never radios, tick boxes
    or files, and never a guess between two boxes."""
    try:
        if page.locator(_sel(f)).count():
            return True
        if f.get("shadow") or f.get("control") in ("radio", "checkbox", "buttons", "role-radio", "role-checkbox"):
            return False
        role = page.evaluate(_REATTACH_JS, [f["jf"], f.get("name") or "", f.get("label") or ""])
    except Exception:  # noqa: BLE001 - a page that cannot be read: the field counts as gone
        return False
    if role == "combobox" and f.get("kind") == "text":
        f["kind"] = "combobox"                     # redrawn as a list: it is picked from, not typed into
    return bool(role)


def read_back(page, f: dict):
    """What the field holds now."""
    try:
        held = page.evaluate(READ_JS, f["jf"])
    except Exception:  # noqa: BLE001
        return None
    if held in (None, "", []) and f.get("kind") == "listbutton":
        # Google's "Preferred Location": a button over a list of rows that mark their pick with aria-selected; the
        # pick was made, nothing was read back, and the fill was called refused.
        try:
            held = page.evaluate(_SELECTED_ROWS_JS, f["jf"]) or held
        except Exception:  # noqa: BLE001
            pass
    return held


_SELECTED_ROWS_JS = r"""(id) => {
  const el = document.querySelector('[data-jf-id="' + id + '"]');
  if (!el) return null;
  const ids = ((el.getAttribute('aria-controls') || '') + ' ' + (el.getAttribute('aria-owns') || '')).split(/\s+/).filter(Boolean);
  // Google: aria-controls names an element that is not the list; the list sits beside the button, closed (so its
  // rows have no innerText, only textContent).
  let lists = ids.map(i => document.getElementById(i)).filter(Boolean);
  let c = el.parentElement;
  for (let i = 0; i < 4 && c && !c.querySelector('[role=listbox]'); i++) c = c.parentElement;
  if (c) lists = lists.concat([...c.querySelectorAll('[role=listbox]')]);
  const rows = ls => [...new Set(ls.flatMap(l => [...l.querySelectorAll('[role=option][aria-selected=true]')]))]
    .map(o => (o.textContent || '').replace(/\s+/g, ' ').trim()).filter(Boolean);
  let picked = rows(lists);
  if (!picked.length) {
    // ... and the open list is moved to the end of the page, named only by its own aria-label ("Additional location
    // options list with multiple selection" for "Preferred Location"): a list whose name shares a word with the button's.
    const words = ((el.getAttribute('aria-label') || '') + ' ' + (el.textContent || '')).toLowerCase().match(/[a-z]{5,}/g) || [];
    picked = rows([...document.querySelectorAll('[role=listbox][aria-label]')].filter(l =>
      words.some(w => (l.getAttribute('aria-label') || '').toLowerCase().includes(w))));
  }
  return picked.length ? (picked.length === 1 ? picked[0] : picked) : null;
}"""
