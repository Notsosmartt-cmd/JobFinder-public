from __future__ import annotations

import re
import time
from urllib.parse import quote, urlparse

SITES = {
    "apple": {
        "name": "Apple",
        "site": re.compile(r"(?:^|\.)jobs\.apple\.com$", re.I),
        "identity": re.compile(r"(?:^|\.)(?:idmsa|appleid|account)\.apple\.com$", re.I),
        "start": "https://jobs.apple.com/app/en-us/profile/info",
        "apply_path": re.compile(r"^/app/", re.I),
    },
    "google": {
        "name": "Google",
        "site": re.compile(r"^(?:www\.)?google\.com$|(?:^|\.)careers\.google\.com$", re.I),
        "path": re.compile(r"^/about/careers/", re.I),
        "identity": re.compile(r"(?:^|\.)accounts\.google\.com$", re.I),
        "start": "https://accounts.google.com/ServiceLogin?continue="
                 + quote("https://www.google.com/about/careers/applications/", safe=""),
        "apply_path": re.compile(r"^/about/careers/applications/(?:apply|profile|dashboard)", re.I),
    },
    "microsoft": {
        "name": "Microsoft",
        "site": re.compile(r"(?:^|\.)careers\.microsoft\.com$", re.I),
        "identity": re.compile(r"(?:^|\.)(?:login\.microsoftonline\.com|login\.live\.com|account\.live\.com|"
                               r"(?:www\.)?linkedin\.com|accounts\.google\.com|(?:www\.|m\.)?facebook\.com)$", re.I),
        "start": "https://apply.careers.microsoft.com/careers",
        "apply_path": re.compile(r"^/careers/apply", re.I),
    },
}

# Microsoft's careers page draws its sign-in as a dialog on its own host.
MODAL_TEXT = re.compile(r"select a method below to sign in|sign in using (?:microsoft|linkedin|google|facebook)", re.I)
METHOD_BUTTON = {
    "microsoft": re.compile(r"^sign in using microsoft$", re.I),
    "linkedin": re.compile(r"^sign in using linkedin$", re.I),
    "google": re.compile(r"^sign in using google$", re.I),
    "facebook": re.compile(r"^sign in using facebook$", re.I),
}
_METHOD_OF_HOST = (("linkedin", re.compile(r"linkedin\.com$")), ("google", re.compile(r"google\.com$")),
                   ("facebook", re.compile(r"facebook\.com$")), ("microsoft", re.compile(r"(?:live|microsoftonline)\.com$")))
SECRET_BOX = ("input[type=password], input[autocomplete='one-time-code'], input[name*='otc' i], "
              "input[name*='code' i], input[type=email], input[name='loginfmt'], input[name='identifier'], "
              "input#account_name_text_field")

_LIVE: dict[str, float] = {}


def key(site: str) -> str:
    return f"{site}:careers"


def site_for(url: str) -> str | None:
    try:
        p = urlparse(url or "")
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    for name, s in SITES.items():
        if s["site"].search(host) and (not s.get("path") or s["path"].search(p.path or "/")):
            return name
    return None


def on_identity(url: str, site: str) -> bool:
    host = (urlparse(url or "").hostname or "").lower()
    return bool(SITES[site]["identity"].search(host))


def live(url: str, within: float = 3600.0) -> bool:
    site = site_for(url)
    return bool(site) and time.time() - _LIVE.get(site, 0.0) < within


def record(store, site: str) -> dict:
    from .. import accounts
    accounts.ensure_schema(store)
    row = store.db.execute("SELECT * FROM site_accounts WHERE key=?", (key(site),)).fetchone()
    return dict(row) if row else {}


def connected(store, site: str) -> bool:
    return record(store, site).get("status") == "confirmed"


def method(store, site: str) -> str | None:
    m = re.search(r"\bvia (\w+)", record(store, site).get("notes") or "")
    return m.group(1).lower() if m else None


def ask(site: str) -> str:
    return (f"{SITES[site]['name']} applies only through your {SITES[site]['name']} sign-in. Sign in once in the bot's "
            f"Chrome with `python -m jobfinder accounts connect {site}` (the bot never types that password); later runs "
            f"continue by themselves.")


def _visible_count(page, selector: str) -> int:
    try:
        return sum(1 for el in page.locator(selector).all()[:12] if el.is_visible())
    except Exception:  # noqa: BLE001
        return 0


def _body(page, n: int = 4000) -> str:
    try:
        return " ".join((page.inner_text("body") or "").split())[:n]
    except Exception:  # noqa: BLE001
        return ""


def _modal(page) -> bool:
    return bool(MODAL_TEXT.search(_body(page)))


def _on_site(page, site: str) -> bool:
    try:
        url = page.url
    except Exception:  # noqa: BLE001
        return False
    return site_for(url) == site and not on_identity(url, site) and not _modal(page)


def _owner_tile(page, login: str):
    if not login:
        return None
    for sel in (f'[data-identifier="{login}"]', f'[data-email="{login}"]', f'[data-test-id="{login}"]'):
        try:
            loc = page.locator(sel)
            if loc.count() and loc.first.is_visible():
                return loc.first
        except Exception:  # noqa: BLE001
            continue
    try:
        loc = page.get_by_text(login, exact=True)
        for i in range(min(loc.count(), 4)):
            if loc.nth(i).is_visible():
                return loc.nth(i)
    except Exception:  # noqa: BLE001
        pass
    return None


def continue_session(page, store, site: str, profile, log=print, company: str | None = None,
                     timeout_s: float = 25.0) -> str:
    from .. import accounts
    from ..answers import get
    try:
        url = page.url
    except Exception:  # noqa: BLE001
        return "none"
    if not on_identity(url, site) and not _modal(page):
        if site_for(url) == site:
            _LIVE[site] = time.time()
        return "none"
    login = get(profile, "identity.email") or ""
    ev = lambda event, detail="": accounts.log_event(store, key(site), event, detail, company,  # noqa: E731
                                                    (urlparse(page.url).hostname or ""))
    pressed = 0
    end = time.time() + timeout_s
    while time.time() < end:
        if _on_site(page, site):
            _LIVE[site] = time.time()
            ev("signed_in", "the owner's session carried the page on")
            log(f"   {SITES[site]['name']}: signed in with your session")
            return "ok"
        if pressed < 2 and _modal(page):
            how = method(store, site)
            rx = METHOD_BUTTON.get(how or "")
            btn = None
            if rx is not None:
                try:
                    cand = page.get_by_role("button", name=rx)
                    btn = cand.first if cand.count() and cand.first.is_visible() else None
                except Exception:  # noqa: BLE001
                    btn = None
            if btn is None:
                break
            btn.click()
            pressed += 1
            page.wait_for_timeout(2500)
            continue
        if on_identity(page.url, site):
            tile = _owner_tile(page, login)
            if tile is not None and pressed < 3:
                tile.click()
                pressed += 1
                page.wait_for_timeout(3000)
                continue
            if _visible_count(page, SECRET_BOX):
                break
        page.wait_for_timeout(1000)
    ev("owner_needed", f"{SITES[site]['name']} session gone or never connected")
    if connected(store, site):
        accounts.set_status(store, key(site), "unknown", notes=f"session gone ({time.strftime('%Y-%m-%d')}); "
                                                                f"connect again")
    log(f"   {SITES[site]['name']}: your sign-in is needed (accounts connect {site})")
    return "signed_out"


_URL_LIKE = {"apple": "%jobs.apple.com/%", "google": "%google.com/about/careers/%", "microsoft": "%careers.microsoft.com/%"}


def waiting(store) -> dict:
    """Open U.S. postings on each site that is not connected yet: {site: count}."""
    out = {}
    for name, like in _URL_LIKE.items():
        if connected(store, name):
            continue
        n = store.db.execute("SELECT COUNT(*) FROM jobs WHERE url LIKE ? AND us = 1 AND gone_at IS NULL AND score > 0 "
                             "AND COALESCE(status, 'new') NOT IN ('applied', 'closed')", (like,)).fetchone()[0]
        if n:
            out[name] = n
    return out


def _start_url(store, site: str) -> str:
    """Where `connect` opens: an open posting's own apply page when one is stored (it returns there after sign-in)."""
    if site == "apple":
        row = store.db.execute("SELECT url FROM jobs WHERE url LIKE 'https://jobs.apple.com/%/details/%' AND gone_at IS "
                               "NULL AND COALESCE(status,'new') NOT IN ('closed','applied') ORDER BY score DESC LIMIT 1"
                               ).fetchone()
        m = re.search(r"/details/([\w-]+)", row[0]) if row else None
        if m:
            return f"https://jobs.apple.com/app/en-us/apply/{m.group(1)}"
    if site == "microsoft":
        row = store.db.execute("SELECT url FROM jobs WHERE url LIKE 'https://apply.careers.microsoft.com/careers/job/%' "
                               "AND gone_at IS NULL AND COALESCE(status,'new') NOT IN ('closed','applied') ORDER BY "
                               "score DESC LIMIT 1").fetchone()
        m = re.search(r"/job/(\d+)", row[0]) if row else None
        if m:
            return f"https://apply.careers.microsoft.com/careers/apply?pid={m.group(1)}"
    return SITES[site]["start"]


def connect(store, site: str, wait_s: float = 900.0, poll_s: float = 3.0, session=None, say=print) -> bool:
    from .. import accounts
    from .browser import Session
    own = session is None
    sess = session or Session().__enter__()
    try:
        page = sess.new_page()
        page.goto(_start_url(store, site), wait_until="domcontentloaded", timeout=60000)
        try:
            page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        say(f"Sign in to {SITES[site]['name']} in the bot's Chrome window that just opened (tick 'keep me signed in' "
            f"or 'trust this browser' if offered). Waiting up to {int(wait_s // 60)} minutes...")
        seen_identity: list[str] = []
        began = time.time()
        end = began + wait_s
        while time.time() < end:
            page.wait_for_timeout(int(poll_s * 1000))
            try:
                url = page.url
            except Exception:  # noqa: BLE001
                say("The sign-in tab was closed; nothing recorded.")
                return False
            host = (urlparse(url).hostname or "").lower()
            if on_identity(url, site) and host not in seen_identity:
                seen_identity.append(host)
            # Signed in: back on the site's own pages after the identity page, or there from the start (a session
            # the profile already held) once the page has had time to send a signed-out visitor away.
            if _on_site(page, site) and (seen_identity or time.time() - began > 12):
                how = next((name for name, rx in _METHOD_OF_HOST if any(rx.search(h) for h in seen_identity)), None)
                note = f"owner session via {how}" if how else "owner session"
                accounts.set_status(store, key(site), "confirmed", notes=note)
                accounts.log_event(store, key(site), "connected", note, None, host)
                _LIVE[site] = time.time()
                say(f"{SITES[site]['name']} connected ({note}). Runs now continue past its sign-in; the tab is left "
                    f"open.")
                return True
        say(f"No sign-in seen in {int(wait_s // 60)} minutes; nothing recorded.")
        return False
    finally:
        if own:
            sess.__exit__(None, None, None)
