"""Event-driven waits for dropdowns and picks."""
from __future__ import annotations

import os
import time
from pathlib import Path

SCALE = 1.0                       # tests/conftest.py makes this smaller, as it does wait_for_timeout
POLL_MS = 100

_CACHE: dict = {"mtime": None, "event": True, "no_list_exit": False}
_LOCAL = Path(__file__).resolve().parents[2] / "answers.local.yaml"


def _settings() -> dict:
    try:
        mtime = _LOCAL.stat().st_mtime
    except OSError:
        mtime = None
    if _CACHE["mtime"] != mtime:
        event, exit_ = True, False
        try:
            import yaml
            filler = (yaml.safe_load(_LOCAL.read_text(encoding="utf-8")) or {}).get("filler") or {}
            event = filler.get("event_waits") is not False
            exit_ = filler.get("box_no_list_exit") is True
        except Exception:  # noqa: BLE001 - no bank file: the defaults
            pass
        _CACHE.update(mtime=mtime, event=event, no_list_exit=exit_)
    return _CACHE


def enabled() -> bool:
    if os.environ.get("JF_EVENT_WAITS") == "0":
        return False
    return bool(_settings()["event"])


def no_list_exit() -> bool:
    return enabled() and bool(_settings()["no_list_exit"])


def _steps(max_ms: float, poll_ms: float) -> int:
    return max(1, int(round(max_ms * SCALE / max(1.0, poll_ms * SCALE))))


def until(page, check, max_ms: float, poll_ms: float = POLL_MS, fixed_step_ms: float | None = None) -> bool:
    """True the moment check() is true, polling every poll_ms; False at max_ms. With event waits off, the old way:
    sleep fixed_step_ms (default 1 s) at a time and check after each."""
    if not enabled():
        step = fixed_step_ms or 1000
        for _ in range(max(1, int(round(max_ms / step)))):
            page.wait_for_timeout(step * SCALE)
            if _safe(check):
                return True
        return False
    if _safe(check):
        return True
    for _ in range(_steps(max_ms, poll_ms)):
        page.wait_for_timeout(poll_ms * SCALE)
        if _safe(check):
            return True
    return False


def _safe(check) -> bool:
    try:
        return bool(check())
    except Exception:  # noqa: BLE001 - a page mid-redraw: not yet
        return False


def options_ready(page, f: dict, max_ms: float, settle_ms: float = 150, poll_ms: float = POLL_MS,
                  fixed_step_ms: float | None = None) -> list[str]:
    """This field's options as soon as they are listed and have not changed for settle_ms (lists that arrive in
    batches, server searches that narrow as you type); what is there at max_ms otherwise (often nothing). With event
    waits off: sleep the old steps (fixed_step_ms, default max_ms in one) and read after each."""
    from . import fields as F

    def read() -> list[str]:
        try:
            return page.evaluate(F.COMBO_OPTIONS_JS, f["jf"]) or []
        except Exception:  # noqa: BLE001
            return []
    if not enabled():
        step = fixed_step_ms or max_ms
        opts: list[str] = []
        for _ in range(max(1, int(round(max_ms / step)))):
            page.wait_for_timeout(step * SCALE)
            opts = read()
            if opts:
                break
        return opts
    last, same_since, opts = None, None, []
    t0 = time.monotonic()
    for _ in range(_steps(max_ms, poll_ms) + 1):
        opts = read()
        now = time.monotonic()
        if opts and opts == last:
            if same_since is not None and (now - same_since) * 1000 >= settle_ms * SCALE:
                return opts
        else:
            same_since = now
        last = opts
        if (now - t0) * 1000 >= max_ms * SCALE:
            break
        page.wait_for_timeout(poll_ms * SCALE)
    return opts


def shows_a_list(page, f: dict) -> bool:
    """Whether this box opened a list (a listbox, aria-expanded true, or aria-controls naming something drawn)."""
    from . import fields as F
    try:
        return bool(page.evaluate(_LIST_SIGNS_JS, f["jf"]) or page.evaluate(F.COMBO_OPTIONS_JS, f["jf"]))
    except Exception:  # noqa: BLE001
        return True                   # cannot tell: behave as before


_LIST_SIGNS_JS = r"""(id) => { const el = document.querySelector('[data-jf-id="' + id + '"]'); if (!el) return true;
  if (el.getAttribute('aria-expanded') === 'true') return true;
  const c = el.getAttribute('aria-controls') || el.getAttribute('aria-owns');
  if (c) { const b = document.getElementById(c); if (b && b.getBoundingClientRect().height > 0) return true; }
  return [...document.querySelectorAll('[role=listbox]')].some(b => b.getBoundingClientRect().height > 0); }"""


def _deep():
    global _LIST_SIGNS_JS
    from . import shadow
    _LIST_SIGNS_JS = shadow.deep(_LIST_SIGNS_JS)


_deep()
