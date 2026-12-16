"""Form fields that live inside web components (open shadow roots).

SmartRecruiters' one-click form is built from components (oc-personal-information, spl-input, oc-resume-upload ...).
Their inputs are in shadow roots, which `document.querySelectorAll` does not enter, so fields.discover found one
field on a page of fifteen, nothing was filled and Next never went on. Playwright's own locators do enter open
shadow roots; so the fields only have to be found and tagged, and fields.fill then works on them as on any other."""
from __future__ import annotations

DISCOVER_JS = r"""
() => {
  // The text a person sees, through shadow roots and slots. A label whose words are handed in through a slot
  // (SmartRecruiters' question components: <label><spl-typography-label><slot name="label-content">, the words in a
  // <span slot="label-content"> two components up) has no text of its own: eleven questions were read with empty
  // labels.
  const flat = n => { if (!n) return ''; if (n.nodeType === 3) return n.nodeValue || ''; if (n.nodeType !== 1) return '';
    if (/^(script|style|template|svg|select|option|input|textarea|button)$/i.test(n.tagName)) return '';
    if (n.getAttribute('aria-hidden') === 'true') return '';
    if (n.tagName === 'SLOT') { const a = n.assignedNodes({flatten: true}); return (a.length ? a : [...n.childNodes]).map(flat).join(' '); }
    return [...(n.shadowRoot ? n.shadowRoot.childNodes : n.childNodes)].map(flat).join(' '); };
  // (A required question's label has one text of its own, the star: whichever reading holds more is the label.)
  const txt = el => { if (!el) return ''; const own = (el.innerText || '').replace(/\s+/g, ' ').trim();
    const through = flat(el).replace(/\s+/g, ' ').trim();
    return through.length > own.length ? through : own; };
  const shown = el => { const r = el.getBoundingClientRect(); const s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden' && (r.width > 0 || r.height > 0); };
  const SKIP = /cookie|onetrust|\bchat\b|chat-widget|intercom|recaptcha|captcha|newsletter/i;
  const found = [];
  const walk = (root, hosts) => {
    for (const el of root.querySelectorAll('*')) {
      if (!el.shadowRoot) continue;
      const chain = [...hosts, el];
      if (chain.some(h => SKIP.test(h.tagName + ' ' + (h.className || '') + ' ' + (h.id || '')))) continue;
      for (const c of el.shadowRoot.querySelectorAll('input, select, textarea'))
        if (!c.hasAttribute('data-jf-id') || /^jfs/.test(c.getAttribute('data-jf-id'))) found.push({el: c, hosts: chain});
      walk(el.shadowRoot, chain);
    }
  };
  // Radio questions drawn as components with no input at all: SmartRecruiters' <spl-radio-group> holds <spl-radio
  // role=radio label="Yes"> rows inside a shadow root.
  const roleGroups = new Map();
  const walkRoles = (root, hosts) => {
    for (const el of root.querySelectorAll('*')) {
      if (!el.shadowRoot) continue;
      const chain = [...hosts, el];
      if (chain.some(h => SKIP.test(h.tagName + ' ' + (h.className || '') + ' ' + (h.id || '')))) continue;
      for (const r of el.shadowRoot.querySelectorAll('[role=radio]')) {
        if (r.matches('input') || r.querySelector('input') || r.hasAttribute('data-jf-id') && !/^jfs/.test(r.getAttribute('data-jf-id'))) continue;
        const g = r.closest('[role=radiogroup], spl-radio-group') || r.parentElement;
        if (!roleGroups.has(g)) roleGroups.set(g, {els: [], hosts: chain});
        if (!roleGroups.get(g).els.includes(r)) roleGroups.get(g).els.push(r);
      }
      walkRoles(el.shadowRoot, chain);
    }
  };
  walk(document, []);
  walkRoles(document, []);
  const fields = found.filter(x => !/^(hidden|submit|button|image|reset|search)$/i.test(x.el.type || ''));
  if (!fields.length && !roleGroups.size) return [];
  // The section a control sits in: a title beside its component, in a block that holds no other control.
  const inside = (n, box) => { while (n) { if (n === box) return true; n = n.parentNode || n.host; } return false; };
  const TITLE = ':scope > h1, :scope > h2, :scope > h3, :scope > h4, :scope > h5, :scope > h6, :scope > legend, '
    + ':scope > label, :scope > [class*="title" i], :scope > [data-test*="title" i], :scope > spl-typography-title';
  const sectionTitle = x => {
    let box = x.hosts[0];
    for (let up = 0; up < 5 && box; up++) {
      box = box.parentElement || (box.getRootNode() && box.getRootNode().host) || null;
      if (!box || box === document.body) break;
      if (fields.filter(y => inside(y.el, box)).length > 1) break;
      const t = [...box.querySelectorAll(TITLE)].map(txt).find(Boolean);
      if (t && t.length < 120) return t;
    }
    return '';
  };
  const labelOf = x => {
    const el = x.el, root = el.getRootNode();
    // An upload box is named by its section before its own words: the input's aria-label is the button's ("Choose a
    // file or drop it"), which says nothing about what goes in it.
    if (el.type === 'file') { const t = sectionTitle(x); if (t) return t; }
    const direct = el.getAttribute('aria-label');
    if (direct) return direct;
    const by = (el.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
      .map(i => root.getElementById ? root.getElementById(i) : null).filter(Boolean).map(txt).join(' ').trim();
    if (by) return by;
    if (el.id && root.querySelector) { const l = root.querySelector('label[for="' + CSS.escape(el.id) + '"]'); if (l && txt(l)) return txt(l); }
    const wrap = el.closest('label'); if (wrap && txt(wrap)) return txt(wrap);
    // the components around it, innermost first: their own label attribute, a label slot, a label in their root
    for (const h of [...x.hosts].reverse()) {
      const a = h.getAttribute('label') || h.getAttribute('aria-label') || h.getAttribute('data-label');
      if (a) return a;
      const slot = h.querySelector(':scope > [slot=label], :scope > [slot="label-content"], :scope > label');
      if (slot && txt(slot)) return txt(slot);
      const own = h.shadowRoot && h.shadowRoot.querySelectorAll('input, select, textarea').length === 1
        ? h.shadowRoot.querySelector('label, [part~=label], [class*="label" i], legend') : null;
      if (own && txt(own)) return txt(own);
    }
    { const t = sectionTitle(x); if (t) return t; }
    // a component that holds this one control and names it in plain text ("Resume *" beside a drop zone)
    for (const h of [...x.hosts].reverse()) {
      const r = h.shadowRoot;
      if (!r || r.querySelectorAll('input, select, textarea').length !== 1) continue;
      const t = [...r.querySelectorAll('span, p, div, h1, h2, h3, h4, strong, legend')]
        .filter(e => !e.querySelector('input, select, textarea, button') && !e.closest('button')).map(txt).find(Boolean);
      if (t && t.length < 120) return t;
    }
    return el.getAttribute('placeholder') || el.getAttribute('name') || '';
  };
  const requiredOf = (x, label) => !!(x.el.required || x.el.getAttribute('aria-required') === 'true' || /[*✱]/.test(label)
    || x.hosts.slice(-2).some(h => h.hasAttribute('required') || h.getAttribute('aria-required') === 'true'));
  window.__jfShadow = true;
  const out = []; let n = 0; const done = new Set();
  for (const x of fields) {
    const el = x.el; if (done.has(el)) continue;
    const id = 'jfs' + (n++);
    if (el.type === 'radio' || (el.type === 'checkbox' && el.name)) {
      const root = el.getRootNode();
      const group = fields.filter(y => y.el.type === el.type && y.el.name === el.name && y.el.getRootNode() === root);
      if (el.type === 'radio' || group.length > 1) {
        const opts = group.map((y, i) => { y.el.setAttribute('data-jf-id', id); y.el.setAttribute('data-jf-opt', i); done.add(y.el);
          const l = y.el.closest('label') || (y.el.id && root.querySelector('label[for="' + CSS.escape(y.el.id) + '"]'));
          return (l && txt(l)) || y.el.value; });
        const fs = el.closest('fieldset'); const legend = fs && fs.querySelector('legend') ? txt(fs.querySelector('legend')) : '';
        const hostLabel = [...x.hosts].reverse().map(h => h.getAttribute('label') || h.getAttribute('aria-label')).find(Boolean) || '';
        const label = legend || hostLabel || el.name;
        out.push({jf: id, kind: el.type === 'radio' ? 'select' : 'multiselect', control: el.type, label, options: opts,
                  required: requiredOf(x, label), visible: group.some(y => shown(y.el) || shown(y.el.parentElement)), shadow: true});
        continue;
      }
    }
    el.setAttribute('data-jf-id', id); done.add(el);
    const label = labelOf(x);
    const base = {jf: id, label, options: [], required: requiredOf(x, label), shadow: true, name: el.getAttribute('name') || '',
                  visible: shown(el) || (el.type === 'file' && x.hosts.some(shown))};
    if (el.tagName === 'SELECT') {
      const opts = [...el.options].filter(o => o.value !== '' && txt(o)).map(txt);
      out.push({...base, kind: el.multiple ? 'multiselect' : 'select', control: 'select', options: opts});
    } else if (el.tagName === 'TEXTAREA') out.push({...base, kind: 'longtext', control: 'textarea'});
    else if (el.type === 'file') out.push({...base, kind: 'file', control: 'file'});
    else if (el.type === 'checkbox') out.push({...base, kind: 'boolean', control: 'checkbox-bool'});
    else if (el.type === 'password') out.push({...base, kind: 'text', control: 'input:password'});
    else if (el.getAttribute('role') === 'combobox' || el.getAttribute('aria-autocomplete') === 'list')
      // a box that offers suggestions and keeps only a picked one
      out.push({...base, kind: 'combobox', control: 'input:' + (el.type || 'text')});
    else out.push({...base, kind: 'text', control: 'input:' + (el.type || 'text')});
  }
  for (const [g, x] of roleGroups) {
    const id = 'jfs' + (n++);
    const opts = x.els.map((r, i) => { r.setAttribute('data-jf-id', id); r.setAttribute('data-jf-opt', i);
      return r.getAttribute('aria-label') || r.getAttribute('label') || txt(r); });
    const slotted = g.querySelector(':scope > [slot="label-content"], :scope > [slot=label]');
    const lb = (g.getAttribute('aria-labelledby') || '').split(/\s+/).filter(Boolean)
      .map(i => g.getRootNode().getElementById ? g.getRootNode().getElementById(i) : null).filter(Boolean).map(txt).join(' ').trim();
    const label = (slotted && txt(slotted)) || g.getAttribute('aria-label') || g.getAttribute('label') || lb;
    const required = g.hasAttribute('required') || g.getAttribute('aria-required') === 'true' || /[*✱]/.test(label);
    out.push({jf: id, kind: 'select', control: 'role-radio', label, options: opts, required, shadow: true,
              visible: x.els.some(shown)});
  }
  return out;
}
"""

# Looks a tagged field up in the page and, where DISCOVER_JS tagged fields inside components, in their shadow roots.
_HELPERS = ("const __qa = sel => { const out = [...document.querySelectorAll(sel)]; if (!window.__jfShadow) return out; "
            "const walk = r => { for (const e of r.querySelectorAll('*')) if (e.shadowRoot) { "
            "out.push(...e.shadowRoot.querySelectorAll(sel)); walk(e.shadowRoot); } }; walk(document); return out; }; "
            "const __q1 = sel => document.querySelector(sel) || (window.__jfShadow ? (__qa(sel)[0] || null) : null); ")


_COUNT = "input:not([type=hidden]), select, textarea"
_ISOLATED_ATTR = "_jf_isolated"


def hides_fields(page, found: int) -> bool:
    """Discovery (the page's own DOM and its open shadow roots) came back with fewer than three fields in view, and
    Playwright's own look-up shows at least three more than that."""
    if found >= 3:
        return False
    try:
        loc = page.locator(_COUNT)
        n = loc.count()
        if n < found + 3:
            return False
        # one by one through Playwright's own look-up: a script handed the whole list runs on the page, where the
        # look-up may be the patched one
        shown = 0
        for i in range(min(n, 16)):
            shown += 1 if loc.nth(i).is_visible() else 0
            if shown >= found + 3:
                return True
        return False
    except Exception:  # noqa: BLE001
        return False


def isolated(page) -> bool:
    return bool(getattr(page, _ISOLATED_ATTR, False))


def isolate(page) -> bool:
    """From now on this page's `evaluate` runs in a script world of its own (Chromium only). False when it cannot."""
    if isolated(page):
        return True
    try:
        session = page.context.new_cdp_session(page)
    except Exception:  # noqa: BLE001 - not Chromium, or the page is gone
        return False
    import json
    own = page.evaluate

    def evaluate(expression: str, arg=None):
        try:
            call = "undefined" if arg is None else json.dumps(arg)
        except TypeError:                        # an element handed over as the argument: Playwright's own way
            return own(expression, arg)
        frame = session.send("Page.getFrameTree")["frameTree"]["frame"]["id"]
        world = session.send("Page.createIsolatedWorld", {"frameId": frame, "worldName": "jobfinder"})["executionContextId"]
        wrapped = f"(() => {{ const __f = ({expression}\n); return typeof __f === 'function' ? __f({call}) : __f; }})()"
        got = session.send("Runtime.evaluate", {"expression": wrapped, "contextId": world, "returnByValue": True,
                                                "awaitPromise": True})
        if got.get("exceptionDetails"):
            d = got["exceptionDetails"]
            raise RuntimeError(((d.get("exception") or {}).get("description") or d.get("text") or "script error")[:300])
        return (got.get("result") or {}).get("value")

    try:
        if evaluate("1 + 1") != 2:
            return False
        page.evaluate = evaluate                 # this page object only; every other page keeps Playwright's own
        setattr(page, _ISOLATED_ATTR, True)
        return True
    except Exception:  # noqa: BLE001
        return False


def deep(js: str, also: tuple[str, ...] = ()) -> str:
    """`js` (an arrow function with a block body) with its `[data-jf-id=...]` look-ups, and any selector literal in
    `also`, searching open shadow roots too."""
    out = (js.replace("document.querySelectorAll('[data-jf-id=", "__qa('[data-jf-id=")
             .replace("document.querySelector('[data-jf-id=", "__q1('[data-jf-id="))
    for sel in also:
        out = out.replace(f"document.querySelectorAll({sel})", f"__qa({sel})")
    arrow = out.index("=>")
    brace = out.index("{", arrow)
    return out[:brace + 1] + " " + _HELPERS + out[brace + 1:]
