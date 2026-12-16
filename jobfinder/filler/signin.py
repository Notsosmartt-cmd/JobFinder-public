"""Sign-in helpers: passwords from Windows Credential Manager, one-time codes
and verification links from the mailbox.

Rules (CLAUDE.md, "Accounts and secrets"):
- A password is read from Windows Credential Manager by name (credential_ref)
  and typed only into a password field on the exact host it was saved for. It
  never goes into the database, a log, a prompt or a file.
- New accounts get a fresh random password, saved to Credential Manager first.
- Codes and links are read by plain code (never a model) from the expected
  sender, through the mail scanner's read-only IMAP connection. A link is
  only followed when it points at the expected host. A code is used once and
  never printed.
- One failed sign-in stops the run (Workday locks an account after 5).
"""
from __future__ import annotations

import imaplib
import re
import secrets as _secrets
import string
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

SERVICE = "JobFinder"


def credential_ref(platform: str, tenant: str) -> str:
    return f"{SERVICE}:{platform}:{tenant}".lower()


def host_of(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


def get_password(ref: str, login: str) -> str | None:
    import keyring
    pw = keyring.get_password(ref, login)
    _register_secret(pw)
    return pw


def _register_secret(value) -> None:
    """Every password or code is told to the posting's recording before it is typed: it is blanked out of everything
    the snapshot keeps. Never stored, logged or kept anywhere else."""
    if value:
        try:
            from . import capture
            capture.secret(value)
        except Exception:  # noqa: BLE001 - a recording never stops a sign-in
            pass


def new_password(ref: str, login: str, length: int = 20) -> str:
    """A random password that meets the usual rules (upper, lower, digit,
    symbol), saved to Credential Manager before it is ever typed."""
    import keyring
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*-_=+?"
    while True:
        pw = "".join(_secrets.choice(alphabet) for _ in range(length))
        if (any(c.islower() for c in pw) and any(c.isupper() for c in pw) and any(c.isdigit() for c in pw)
                and any(c in "!@#$%^&*-_=+?" for c in pw)):
            break
    keyring.set_password(ref, login, pw)
    _register_secret(pw)
    return pw


def type_password(page, selector: str, ref: str, login: str, expected_host: str) -> bool:
    """Fill a password field, only on the host the password belongs to."""
    if host_of(page.url) != expected_host.lower():
        return False
    pw = get_password(ref, login)
    if not pw:
        return False
    page.locator(selector).first.fill(pw)
    return True


# ---------------------------------------------------------------------------
# codes and links from the mailbox
# ---------------------------------------------------------------------------

_CODE = re.compile(r"(?<![\w-])([A-Z0-9]{6,8}|\d{6,8})(?![\w-])")


def _read_folders(criteria: str, since: float, limit: int) -> list:
    """Messages that match the IMAP search `criteria` and arrived after `since`, newest first, from the inbox and from
    the spam folder: a code, a verification link or a receipt is filed as spam often enough. Read-only; the newest
    `limit` of each folder. A spam folder that cannot be read leaves what the inbox gave."""
    from .. import mail
    creds = mail.credentials()
    if not creds:
        return []
    conn = mail._open_conn(*creds, "INBOX")          # selects the mailbox readonly
    out = []

    def read(box: str) -> None:
        typ, data = conn.uid("search", None, criteria)
        if typ != "OK" or not data or not data[0]:
            return
        for uid in reversed([int(u) for u in data[0].split()][-limit:]):
            typ, msg = conn.uid("fetch", str(uid), "(BODY.PEEK[])")       # PEEK: leaves the mail unread
            if typ != "OK" or not msg or not isinstance(msg[0], tuple):
                continue
            parsed = mail._parse_rfc822(uid, box, msg[0][1])
            if parsed.received_at and parsed.received_at >= since - 60:
                out.append(parsed)

    try:
        try:
            read("INBOX")
        except imaplib.IMAP4.error:
            return []
        try:
            spam = mail.spam_folder_of(conn)
            if spam and conn.select(spam, readonly=True)[0] == "OK":
                read(spam)
        except Exception:  # noqa: BLE001
            pass
        return sorted(out, key=lambda m: -(m.received_at or 0))
    finally:
        mail._close_conn(conn)


def _since_day(since: float) -> str:
    return datetime.fromtimestamp(since - 86400, tz=timezone.utc).strftime("%d-%b-%Y")


def _recent_messages(sender: str, since: float, limit: int = 8, subject: str | None = None, body: str | None = None):
    """Newest messages from `sender` (or, with `subject`, with that subject from anyone) received after `since`.
    `body`: only messages whose text holds it (searched by the mail server)."""
    day = _since_day(since)
    crit = f'(SINCE {day} SUBJECT "{subject}")' if subject else f'(SINCE {day} FROM "{sender}")'
    if body:
        crit = crit[:-1] + f' BODY "{body}")'
    return _read_folders(crit, since, limit)


def _recent_since(since: float, limit: int = 15):
    """The newest messages received after `since`, from anyone (an application's acknowledgement)."""
    return _read_folders(f"(SINCE {_since_day(since)})", since, limit)


def _recent_by_subject(words: str, since: float, limit: int = 8):
    """Newest messages whose subject contains `words` (Oracle's code mail comes from the employer's own address at
    some tenants)."""
    return _read_folders(f'(SINCE {_since_day(since)} SUBJECT "{words}")', since, limit)


def _code_in(m) -> str | None:
    text = f"{m.subject}\n{m.body or m.snippet}"
    near = re.search(r"(code|passcode|verification|security|identity)[^\n]{0,80}", text, re.I)
    for chunk in ([near.group(0)] if near else []) + [text]:
        for c in _CODE.findall(chunk):
            if any(ch.isdigit() for ch in c):
                return c
    return None


def wait_for_code_any(since: float, senders=(), subject: str | None = None, subject_words=("Confirm Your Identity",),
                      timeout: float = 240, poll: float = 6.0, skip: set | None = None) -> str | None:
    """A one-time code that arrived after `since`, from any of `senders`, or
    with one of `subject_words` in its subject. Never printed or stored."""
    end = time.time() + timeout
    while time.time() < end:
        msgs = [m for s in senders for m in _recent_messages(s, since)]
        msgs += [m for w in subject_words for m in _recent_by_subject(w, since)]
        for m in sorted(msgs, key=lambda m: -(m.received_at or 0)):
            if subject and not re.search(subject, m.subject or "", re.I) and not any(
                    s in (getattr(m, "from_addr", "") or "") for s in senders):
                continue
            c = _code_in(m)
            if c and not (skip and c in skip):
                _register_secret(c)
                return c
        time.sleep(poll)
    return None


def wait_for_code(sender: str, since: float, timeout: float = 240, subject: str | None = None,
                  poll: float = 6.0, skip: set | None = None) -> str | None:
    """A one-time code from `sender` (e.g. "no-reply@greenhouse.io") that
    arrived after `since`, newest first, never one in `skip` (hashes of codes
    already tried). None on timeout."""
    end = time.time() + timeout
    while time.time() < end:
        for m in _recent_messages(sender, since):
            if subject and not re.search(subject, m.subject or "", re.I):
                continue
            text = f"{m.subject}\n{m.body or m.snippet}"
            near = re.search(r"(code|passcode|verification|security)[^\n]{0,80}", text, re.I)
            for chunk in ([near.group(0)] if near else []) + [text]:
                for c in _CODE.findall(chunk):
                    if any(ch.isdigit() for ch in c) and not (skip and _link_key(c) in skip):
                        _register_secret(c)
                        return c
        time.sleep(poll)
    return None


_CODES_TRIED: dict[str, set] = {}       # site key -> hashes of codes typed there this process (never the codes)


# ---------------------------------------------------------------------------
# a sign-in or create-account page
# ---------------------------------------------------------------------------

PW = "input[type=password]"
EMAIL = ("input[type=email], input[autocomplete=email], input[autocomplete=username], input[name*=email i], "
         "input[id*=email i], input[name*=user i], input[data-automation-id=email]")
# Workday shows "Sign in with Google / LinkedIn / email"; the password form appears after "email".
EMAIL_SIGNIN = re.compile(r"^(sign in|continue|log in) with (email|e-mail)$|^use (your )?email$", re.I)
HONEYPOT = re.compile(r"beecatcher|honey-?pot", re.I)
SIGN_IN_BUTTON = re.compile(r"^(sign ?in|log ?in|continue|next|submit)$", re.I)
# "Create new account" was not matched, so the bot stopped at "sign in or create an account" on sites that offered
# exactly that.
CREATE_LINK = re.compile(r"create (an? |a new |new |your |my )?(applicant |candidate )?(account|profile|login)|sign ?up|register"
                         r"|new (user|applicant|candidate)|first[- ]time (user|applicant)|don.?t have an account"
                         r"|not (yet )?registered", re.I)
OWNER_SIGNIN = re.compile(r"(^|\.)account\.ycombinator\.com$|(^|\.)ycombinator\.com$")
SIGN_IN_LINK = re.compile(r"^((user|member|candidate|applicant|returning user) )?(sign ?in|log ?in)$|already have an account",
                          re.I)
CREATE_BUTTON = re.compile(r"^(create( an)? account|sign ?up|register|create|continue|submit)$", re.I)
# Workday: "you may have entered the wrong email address or password or your
# account might be locked" - a failed sign-in, not (yet) a lock.
FAILED = re.compile(r"incorrect|invalid (email|password|credentials)|wrong password|does not match|try again"
                    r"|couldn.?t sign you in|unable to sign in|wrong (email|e-mail)( address)?( or password)?", re.I)
LOCKED = re.compile(r"(account|user) (is|has been) (temporarily )?locked|locked out|too many (failed )?(sign.?in )?attempts",
                    re.I)
EXISTS = re.compile(r"already (exists|registered|in use)|account with (this|that) email", re.I)
# An email step that does not know the address: the site's Sign Up is followed.
NO_ACCOUNT = re.compile(r"(?:don.?t|do not|couldn.?t|could not|can.?t) (?:recognize|find)\b.{0,20}e-?mail"
                        r"|no (?:user|account) (?:found|exists)", re.I)
# A sign-up page with one password box.
SIGNUP_HEAD = re.compile(r"^\s*(?:create (?:your |an |a new )?(?:candidate )?account|sign ?up|register)\b", re.I)


def _is_signup(page, box) -> bool:
    """Whether a page with a single password box is a sign-up form: the box asks for a new password, the address is a
    sign-up one, or the page's heading says so."""
    try:
        if (box.get_attribute("autocomplete") or "").lower() == "new-password":
            return True
        # (not the page's heading: Workday draws "Create Account" above a page that holds the sign-in form too)
        return bool(re.search(r"/(?:u/)?sign-?up\b|/register\b|/signup\.|_signup\.", urlparse(page.url).path, re.I))
    except Exception:  # noqa: BLE001
        return False
# A site turning the password down for what it is made of.
WEAK_PASSWORD = re.compile(r"password (is |was )?(too )?(weak|short|simple|common)|stronger password|password stronger|"
                           r"password (does not|doesn.?t|must|should|needs to) (meet|contain|include|have|be at least)|"
                           r"password (strength|complexity|requirements?) (is |are )?not", re.I)
VERIFY = re.compile(r"verify your (email|account)|check your (email|inbox)|verification (email|link)"
                    r"|confirm your email|activate your account", re.I)
# Workday's verification mail comes from <tenant>@myworkday.com or otp.workday.com.
MAIL_SENDER = {"workday": "workday.com", "successfactors": "successfactors", "taleo": "taleo", "icims": "icims",
               "oracle": "oracle",
               # Amazon.jobs' sign-in code comes from noreply@portal-na.idprism-auth.amazon.dev ("Your Amazon A to Z
               # verification code"); the mailbox's search does not match a bare "amazon" there.
               "amazon": "amazon.dev"}


def _visible(page, selector: str) -> list:
    out = []
    for loc in page.locator(selector).all():
        if not loc.is_visible():
            continue
        ident = " ".join(filter(None, (loc.get_attribute("data-automation-id"), loc.get_attribute("name"),
                                       loc.get_attribute("id"))))
        if not HONEYPOT.search(ident):
            out.append(loc)
    return out


# The button that submits THIS form: the first matching button after the
# password box (Workday has a "Sign In" in the page header too).
_SUBMIT_AFTER_JS = r"""
([rx, flags]) => {
  const re = new RegExp(rx, flags);
  const pw = [...document.querySelectorAll('input[type=password]')].find(e => e.getBoundingClientRect().width > 0);
  const txt = e => (e.innerText || e.value || '').replace(/\s+/g, ' ').trim();
  const cands = [...document.querySelectorAll('button, input[type=submit], [role=button]')]
    .filter(b => b.getBoundingClientRect().width > 0 && re.test(txt(b)));
  const after = pw ? cands.filter(b => pw.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING) : cands;
  const b = after[0] || cands[0];
  document.querySelectorAll('[data-jf-signin]').forEach(e => e.removeAttribute('data-jf-signin'));
  if (!b) return false;
  b.setAttribute('data-jf-signin', '1');
  return true;
}
"""
# Workday's buttons are aria-hidden under a click_filter overlay, so they are
# found by their own ids too (their text is not in the accessibility tree).
_WD_SUBMIT = {"sign": '[data-automation-id="signInSubmitButton"]',
              "create": '[data-automation-id="createAccountSubmitButton"]'}


# Workday's Create Account page also holds the Sign In form (three password boxes in all). The first real account run
# clicked "Sign In" on an inert overlay, found three boxes again, tried four times and gave up on Federal Reserve and
# CME, whose accounts exist. The sign-in form is found as the smallest ancestor of its own submit button that holds
# exactly one password box.
_SCOPE_JS = r"""
(sel) => {
  document.querySelectorAll('[data-jf-scope]').forEach(e => e.removeAttribute('data-jf-scope'));
  const b = document.querySelector(sel);
  if (!b) return false;
  for (let n = b.parentElement; n && n !== document.body; n = n.parentElement) {
    const k = n.querySelectorAll('input[type=password]').length;
    if (k === 1) { n.setAttribute('data-jf-scope', '1'); return true; }
    if (k > 1) return false;
  }
  return false;
}
"""


def _click_submit(page, rx: re.Pattern) -> bool:
    """A real click on this form's submit button (a scripted click does nothing
    on Workday's), through the overlay a person would click."""
    from .workday import click
    try:
        which = "create" if rx is CREATE_BUTTON else "sign"
        wd = page.locator(_WD_SUBMIT[which])
        if wd.count():
            click(page, wd.first)
            return True
        if not page.evaluate(_SUBMIT_AFTER_JS, [rx.pattern, "i"]):
            return False
        click(page, page.locator('[data-jf-signin="1"]').first)
        return True
    except Exception:  # noqa: BLE001
        return False


def _tick(page, box) -> None:
    """Tick a checkbox whose real input hides under a drawn box (Workday's
    "I agree"; unticked, Create Account silently returns to sign-in)."""
    try:
        box.set_checked(True, force=True, timeout=3000)
    except Exception:  # noqa: BLE001
        pass
    try:
        if box.is_checked():
            return
        bid = box.get_attribute("id")
        lab = page.locator(f'label[for="{bid}"]') if bid else None
        try:
            (lab.first if lab is not None and lab.count() else box.locator("xpath=..")).click(timeout=3000)
        except Exception:  # noqa: BLE001
            pass
        if not box.is_checked():
            box.evaluate("e => e.click()")
    except Exception:  # noqa: BLE001 - an unticked box shows as the site's own error, never as a crash
        pass


def _click_text(page, rx: re.Pattern, roles=("button", "link")) -> bool:
    for role in roles:
        loc = page.get_by_role(role, name=rx)
        for i in range(loc.count()):
            if loc.nth(i).is_visible():
                loc.nth(i).click()
                return True
    return False


_ERROR_JS = r"""() => [...document.querySelectorAll('[role=alert], [aria-live=assertive], ' +
    '[data-automation-id*="error" i], [data-automation-id*="Error"], [class*="error" i]')].filter(e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; })
    .map(e => (e.innerText || '').trim()).filter(Boolean).join('\n')"""


def _error_text(page) -> str:
    """The text of the page's visible error elements: where a site says the password was wrong."""
    try:
        return page.evaluate(_ERROR_JS) or ""
    except Exception:  # noqa: BLE001
        return ""


def _body(page) -> str:
    try:
        return page.inner_text("body")[:20000]
    except Exception:  # noqa: BLE001
        return ""


def _site(page) -> dict:
    from .. import accounts
    s = accounts.site_of(page.url)
    if s:
        return s
    host = host_of(page.url)
    return {"platform": "site", "tenant": host, "host": host, "key": f"site:{host}"}


IDENTIFIER_TEXT = re.compile(r"\blog ?in\b|\bsign ?in\b|\bcreate (?:an? |your )?account\b", re.I)
_TEXT_INPUTS = "input[type=text], input[type=email], input[type=tel], input:not([type])"


def _editable(box) -> bool:
    try:
        return bool(box.is_editable(timeout=2000))
    except Exception:  # noqa: BLE001
        return False


def _identifier_first(page) -> bool:
    """A careers-account page that asks for the email alone first (no password box yet). Only on a system the account
    record knows (accounts.site_of), never Workday or Oracle (their own steps), never an application form."""
    from .. import accounts
    site = accounts.site_of(page.url)
    if not site or site["platform"] in ("workday", "oracle"):
        return False
    if _visible(page, PW) or len(_visible(page, EMAIL)) != 1:
        return False
    if len(_visible(page, _TEXT_INPUTS)) > 2:
        return False
    return bool(IDENTIFIER_TEXT.search(_body(page)[:3000]))


SHARED = "{service}:{platform}:shared"
# Account pages that ask for an emailed code (a sign-in second step, Oracle's passwordless sign-in).
CODE_BOX = ('input[autocomplete="one-time-code"], input[name*="code" i], input[id*="code" i], '
            'input[aria-label*="code" i], input[placeholder*="code" i], input[data-automation-id*="erificationCode"]')
CODE_TEXT = re.compile(r"verification code|one[- ]time (pass)?code|security code|enter (the|your) code"
                       r"|(sent|emailed) (you )?a (\d-digit )?code|passcode", re.I)
HUMAN_CHECK = re.compile(r"confirm (that )?you(’|')?re (a )?human|verify (that )?you(’|')?re (a )?human"
                         r"|verify you are (a )?human|are you a robot", re.I)
CODE_BUTTON = re.compile(r"^(verify|submit|continue|next|sign ?in|confirm|done)$", re.I)


def shared_ref(platform: str) -> str:
    return SHARED.format(service=SERVICE, platform=platform).lower()


def _login(profile, platform: str) -> str | None:
    from ..answers import get
    return get(profile, f"accounts.{platform}_login") or get(profile, "identity.email")


def _shared_sites(profile) -> list[str]:
    from ..answers import get
    v = get(profile, "accounts.shared_password_sites")
    return [str(s).lower() for s in (v if isinstance(v, list) else [v] if v else [])]


def _password_for(site: dict, rec: dict, login: str, profile) -> tuple[str, str | None]:
    """(credential_ref, password or None). One shared password for every
    account on a site listed in accounts.shared_password_sites (Workday), else
    the entry recorded for this account, else this tenant's own entry."""
    shared = _shared_sites(profile)
    if site["platform"] in shared:
        ref = shared_ref(site["platform"])
        pw = get_password(ref, login)
        if pw:
            return ref, pw
    if "all" in shared and not rec.get("credential_ref"):
        ref = shared_ref("workday")
        pw = get_password(ref, login)
        if pw:
            return ref, pw
    ref = rec.get("credential_ref") or credential_ref(site["platform"], site["tenant"])
    return ref, get_password(ref, login)


def _code_box(page):
    body = _body(page)
    if HUMAN_CHECK.search(body) or not CODE_TEXT.search(body):
        return None
    boxes = [b for b in _visible(page, CODE_BOX) if (b.get_attribute("type") or "text").lower() in ("text", "tel", "number")]
    return boxes[0] if boxes else None


def _enter_code(page, store, site: dict, since: float, log, company=None) -> bool:
    """Type the code the site just emailed (read from the mailbox by plain
    code, never shown or stored) and submit it."""
    from .. import accounts
    box = _code_box(page)
    if box is None:
        return False
    host = host_of(page.url)
    sender = MAIL_SENDER.get(site["platform"], host.split(".")[-2] if "." in host else host)
    tried = _CODES_TRIED.setdefault(site["key"], set())
    # Twice at most: a code refused is never typed again, and the newest one that arrives is tried once more.
    for attempt in (1, 2):
        code = wait_for_code(sender, since, skip=tried)
        if not code:
            accounts.log_event(store, site["key"], "owner_needed", "no emailed code arrived", company, host)
            return False
        tried.add(_link_key(code))
        box = _code_box(page) or box
        # Typed key by key (a code box drawn by a script may not take a value set in one go), and judged after the
        # page has had time to verify it: Amazon's code page still showed its box 3 s after Verify.
        try:
            box.click()
            box.press("Control+a")
            box.press_sequentially(code, delay=60)
        except Exception:  # noqa: BLE001
            box.fill(code)
        if not _click_submit(page, CODE_BUTTON):
            box.press("Enter")
        ok = False
        for _ in range(12):
            page.wait_for_timeout(1000)
            if _code_box(page) is None:
                ok = True
                break
        accounts.log_event(store, site["key"], "code_entered" if ok else "code_refused", "", company, host)
        if ok:
            log(f"   entered the code {host} emailed")
            return True
    return False


def _tick_agreements(page, profile) -> None:
    from ..answers import get
    if get(profile, "acknowledgements.privacy_notice") != "acknowledge":
        return
    for box in page.locator('input[type=checkbox], [data-automation-id="createAccountCheckbox"]').all():
        seen = box.is_visible() or (box.get_attribute("data-automation-id") == "createAccountCheckbox")
        ident = " ".join(filter(None, (box.get_attribute("name"), box.get_attribute("id"),
                                       box.get_attribute("data-automation-id"))))
        if seen and not box.is_checked() and not HONEYPOT.search(ident):
            _tick(page, box)


# What a registration form may ask besides the login: who the applicant is. Nothing else on such a page is answered.
_IDENTITY = {"first_name", "last_name", "full_name", "preferred_name", "phone", "phone_country_code", "country",
             "state", "city", "zip", "street_address", "location", "hear_about"}


def _fill_identity(page, profile, company=None) -> int:
    """Fill a create-account form's empty name, phone and address boxes from the bank. Email and password boxes are the
    caller's."""
    from .. import answers
    from . import fields as F
    n = 0
    try:
        found = F.discover(page)
    except Exception:  # noqa: BLE001 - a form that will not be read is submitted as before
        return 0
    for f in found:
        label = re.sub(r"\s*[*✱]+\s*$", "", f.get("label") or "").strip()
        if not label or not f.get("visible", True) or f.get("kind") in ("file", "boolean", "guide"):
            continue
        if re.search(r"pass ?word|e-?mail|user ?name|\blogin\b", label, re.I):
            continue
        try:
            if F.read_back(page, f) not in (None, "", []):
                continue
            q = {"label": label, "kind": f["kind"], "required": bool(f.get("required")), "options": f.get("options") or []}
            res = answers.resolve(q, profile, company or "")
            if res.get("category") in _IDENTITY and res.get("action") in ("fill", "choose") and res.get("value"):
                n += bool(F.fill(page, f, res["value"]))
        except Exception:  # noqa: BLE001
            continue
    return n


def _record_for(store, page, site: dict, company) -> dict:
    """What the account record says about this site (by tenant, a near tenant
    name, or the employer's name)."""
    from .. import accounts
    rec = accounts.find(store, page.url, company or "") or {}
    if not rec.get("known"):
        row = accounts._row(store, site["key"]) if _has_accounts(store) else None
        if row:
            rec = {**rec, **accounts._public(row), "known": True}
    return rec


ALLOW_ACCOUNTS = True


# With two applications in flight, sign-ins, registrations and emailed codes happen one at a time:
# a code that arrives must belong to the step that waits for it, and two workers must never spend
# failed sign-ins on one account (five lock a Workday account for 30 minutes).
class _TimedLock:
    """ACCOUNT_LOCK, keeping per thread how long it waited for the lock."""

    def __init__(self):
        self._lock = threading.RLock()
        self._local = threading.local()

    def __enter__(self):
        start = time.time()
        self._lock.acquire()
        self._local.waited = getattr(self._local, "waited", 0.0) + (time.time() - start)
        return self

    def __exit__(self, *exc):
        self._lock.release()
        return False

    def waited(self) -> float:
        """Seconds this thread has spent waiting for the lock, in all."""
        return getattr(self._local, "waited", 0.0)


ACCOUNT_LOCK = _TimedLock()
# Sign-in forms submitted per site in this run. Five failures lock a Workday account for 30 minutes; a
# false "signed in" followed by a second posting at the same employer could spend several in one run.
_SUBMITTED: dict[str, list[float]] = {}
# When this process made each account, and whether a refused sign-in right after it was retried once.
_CREATED_AT: dict[str, float] = {}
_JUST_MADE_RETRIED: dict[str, bool] = {}
# Verification links already opened in this process, per site, as hashes (never the link itself).
_LINKS_OPENED: dict[str, set] = {}
RESEND = re.compile(r"resend|send (?:it |the (?:email|link) )?again|send (?:a )?new (?:verification )?(?:email|link)"
                    r"|request (?:a )?new (?:verification )?(?:email|link)", re.I)
TOKEN_BAD = re.compile(r"invalid token|token (?:has )?expired|link (?:has )?expired|link is (?:no longer )?(?:invalid|valid)",
                       re.I)


def _never_signed_in(store, key: str) -> bool:
    keys = [key]
    if key.startswith("site:") and key.count(".") >= 2:
        keys.append("site:%." + ".".join(key.split(".")[-2:]))
    try:
        seen = {e for (e,) in store.db.execute(
            "SELECT DISTINCT event FROM account_events WHERE key = ? OR key LIKE ?", (keys[0], keys[-1]))}
    except Exception:  # noqa: BLE001 - no account log: nothing to go on
        return False
    return bool(seen & {"created", "create_refused"}) and "signed_in" not in seen


REFUSED_DAYS = 14


def refused_before(store, key: str, now: float | None = None) -> str | None:
    """Why a site's sign-in is not tried again, or None. A sign-in this site refused in the last REFUSED_DAYS days with
    no sign-in since, on an account the bot did not make, or on one the bot made whose verification email never
    came."""
    now = now or time.time()
    try:
        rows = store.db.execute("SELECT event, MAX(at) FROM account_events WHERE key = ? GROUP BY event", (key,)).fetchall()
    except Exception:  # noqa: BLE001 - no account log: nothing to go on
        return None
    last = {e: at or 0 for e, at in rows}
    failed = last.get("sign_in_failed", 0)
    if not failed or now - failed > REFUSED_DAYS * 86400 or last.get("signed_in", 0) > failed:
        return None
    if "created" not in last:
        return "an account the bot did not make, whose sign-in was refused"
    if last.get("no_link", 0) >= last.get("created", 0):
        return "an account the bot made whose verification email never came"
    return None


def _link_key(link: str) -> str:
    import hashlib
    return hashlib.sha256(link.encode("utf-8")).hexdigest()[:16]


def _fresh_link(page, site: dict, host: str, ev, log, company: str | None = None) -> str | None:
    """A verification link not opened before in this run: the newest one in the mailbox, else one the site is asked to
    send again, waited for from the moment it was asked."""
    sender = MAIL_SENDER.get(site["platform"], host.split(".")[-2] if "." in host else host)
    used = _LINKS_OPENED.setdefault(site["key"], set())
    link = wait_for_link(sender, time.time() - 14 * 86400, host, timeout=30 if used else 240, skip=used,
                         same_domain=site["platform"] == "site", employer=company)
    if link:
        return link
    asked = time.time()
    if host_of(page.url) == host and _click_text(page, RESEND, roles=("button", "link")):
        ev("resend", "asked the site to send the verification email again")
        log(f"   asked {host} to send its verification email again")
        page.wait_for_timeout(2000)
        return wait_for_link(sender, asked - 30, host, skip=used)
    return None
MAX_SIGNIN_SUBMITS = 2


def handle(page, store, profile, wait, log=print, company=None, _depth: int = 0) -> str:
    with ACCOUNT_LOCK:
        return _handle(page, store, profile, wait, log, company, _depth)


def _handle(page, store, profile, wait, log=print, company=None, _depth: int = 0) -> str:
    """Sign in, or create an account, on the page in front of us, using the local account record to choose."""
    from .. import accounts
    from . import meta
    if meta.is_form(page.url):
        # Meta's application form ends in its account block; its "Submit" is the application's, so the generic
        # create-account path must never press it. meta.account_step fills the boxes.
        return "none"
    if OWNER_SIGNIN.search(host_of(page.url)):
        accounts.log_event(store, f"site:{host_of(page.url)}", "owner_needed", "owner signs in here", company,
                           host_of(page.url))
        wait(f"Sign in to {host_of(page.url)} in this window (once; the bot's Chrome keeps you signed in), "
             f"then the bot continues.")
        return "owner"
    if not ALLOW_ACCOUNTS:
        from . import workday
        # Any page of a system that keeps candidate accounts (Workday, Oracle...)
        # is behind a sign-in; a posting page there is handed over too.
        if _visible(page, PW) or accounts.site_of(page.url) or workday.is_workday(page):
            wait(f"{host_of(page.url)} asks for a sign-in or a code; this run has accounts switched off "
                 f"(--no-accounts), so it is left for you.")
            return "owner"
        return "none"
    if not _visible(page, PW) and _depth <= 3 and _click_text(page, EMAIL_SIGNIN):
        page.wait_for_timeout(2500)                 # Workday: "Sign in with email" opens the password form
    if not _visible(page, PW) and _depth <= 3 and _identifier_first(page):
        # Amazon.jobs: "Log in or create account" asks for the email alone, then shows a password box, a new-account
        # form or a code page. The address is typed and the next page handled as any other.
        site = _site(page)
        login = _login(profile, site["platform"])
        if login:
            box = _visible(page, EMAIL)[0]
            box.fill(login)
            accounts.log_event(store, site["key"], "email_step", "typed the login address", company, host_of(page.url))
            if not _click_submit(page, SIGN_IN_BUTTON):
                box.press("Enter")
            for _ in range(20):
                page.wait_for_timeout(750)
                if _visible(page, PW) or _code_box(page) is not None or not _identifier_first(page) \
                        or NO_ACCOUNT.search(_error_text(page)):
                    break
            if NO_ACCOUNT.search(_error_text(page)):
                # The site does not know the address: its Sign Up makes the account.
                accounts.log_event(store, site["key"], "no_account", "the site does not know the login; registering",
                                   company, host_of(page.url))
                if _click_text(page, CREATE_LINK):
                    page.wait_for_timeout(2000)
                    return handle(page, store, profile, wait, log, company, _depth + 1)
                wait(f"{host_of(page.url)} does not know the login address and offers no sign-up control.")
                return "owner"
            page.wait_for_timeout(1000)
            return handle(page, store, profile, wait, log, company, _depth + 1)
    if not _visible(page, PW):
        # A code page on an account system (a second sign-in step).
        if _depth <= 3 and accounts.site_of(page.url) and _code_box(page) is not None:
            site = _site(page)
            if host_of(page.url).endswith(".oraclecloud.com"):
                # An Oracle code page reached by this generic path. Oracle's reader types it into the six boxes.
                from . import oracle
                if oracle.enter_code(page, store, time.time() - 600, log, company) == "ok":
                    return "signed_in"
            elif _enter_code(page, store, site, time.time() - 90, log, company):
                return "signed_in"
            wait(f"Enter the code {host_of(page.url)} emailed you.")
            return "owner"
        return "none"
    if _depth > 3:
        return "none"
    site, host = _site(page), host_of(page.url)
    login = _login(profile, site["platform"])
    if not login:
        wait("Sign in on this page (no identity.email set).")
        return "owner"
    rec = _record_for(store, page, site, company)
    exists = rec.get("status") in ("confirmed", "likely")
    kinds = {e.get("kind") for e in rec.get("evidence") or [] if isinstance(e, dict)}
    if exists and rec.get("status") == "likely" and site["platform"] == "workday" and kinds and kinds <= {"applied"}:
        exists = False
    ref, pw = _password_for(site, rec, login, profile)
    ev = lambda event, detail="": accounts.log_event(store, site["key"], event, detail, company, host)  # noqa: E731
    pws = _visible(page, PW)

    scope = page
    if len(pws) >= 2 and exists:
        # A create-account page, but the record says an account exists here (Workday opens some
        # tenants on Create Account): sign in instead, with the sign-in form's own boxes.
        found = None
        if page.locator(_WD_SUBMIT["sign"]).count() and page.evaluate(_SCOPE_JS, _WD_SUBMIT["sign"]):
            found = page.locator('[data-jf-scope="1"]')
            visible_pws = _visible(found, PW)              # a sign-in form that is only in the page, hidden, is no use
            if visible_pws:
                scope, pws = found, visible_pws
            else:
                found = None
        if found is None:
            # The page shows only Create Account (Federal Reserve): its own "Sign In" link switches it.
            # Not _click_text: the first "Sign In" button by name is the page header's.
            from .workday import click
            link = page.locator('[data-automation-id="signInLink"]')
            if link.count():
                click(page, link.first)
            elif not _click_text(page, SIGN_IN_LINK):
                wait(f"Sign in on {host}: the page did not offer its sign-in form.")
                return "owner"
            page.wait_for_timeout(2000)
            return handle(page, store, profile, wait, log, company, _depth + 1)

    if len(pws) == 1 and not _is_signup(page, pws[0]):              # a sign-in form (one box that is no sign-up)
        if not pw:
            if exists:
                ev("owner_needed", "account exists, no saved password")
                wait(f"You have an account on {host} but no saved password. Run `python -m jobfinder accounts "
                     f"password --shared {site['platform']}` once (or sign in yourself); JobFinder never sees it.")
                return "owner"
            if not _click_text(page, CREATE_LINK):
                wait(f"Sign in or create an account on {host}.")
                return "owner"
            page.wait_for_timeout(1500)
            return handle(page, store, profile, wait, log, company, _depth + 1)
        if not exists and _depth == 0 and _click_text(page, CREATE_LINK):
            # No record of an account: register first. If one exists after all,
            # the site says so and the filler signs in (no failed sign-in spent).
            page.wait_for_timeout(1500)
            return handle(page, store, profile, wait, log, company, _depth + 1)
        made = _CREATED_AT.get(site["key"], 0)
        recently_created = time.time() - made < 600 and _never_signed_in(store, site["key"])
        why_not = refused_before(store, site["key"]) if _depth == 0 and not recently_created else None
        if why_not:
            ev("owner_needed", f"not tried again: {why_not}")
            wait(f"{host} refused this sign-in on an earlier run ({why_not}); it is not tried again. Sign in once "
                 f"yourself in the bot's Chrome and later runs go on from there.")
            return "owner"
        boxes = _visible(scope, EMAIL)
        # Amazon's candidate sign-in shows the address from the step before in a read-only box: waiting to type into
        # it timed out (15 s) and failed the posting twice.
        if boxes and _editable(boxes[0]):
            boxes[0].fill(login)
        if host_of(page.url) != host:
            return "owner"
        tried = [t for t in _SUBMITTED.get(site["key"], []) if time.time() - t < 3600]
        if len(tried) >= MAX_SIGNIN_SUBMITS:
            ev("owner_needed", f"sign-in already submitted {len(tried)} times this hour; not trying again")
            wait(f"{host} asked for a sign-in again after {len(tried)} tries this hour; left so the account "
                 f"is not locked. Sign in yourself.")
            return "owner"
        _SUBMITTED[site["key"]] = tried + [time.time()]
        since = time.time()
        pws[0].fill(pw)
        if not _click_submit(page, SIGN_IN_BUTTON):
            pws[0].press("Enter")
        body, gone, verdict = "", 0, ""
        for _ in range(16):
            page.wait_for_timeout(1000)
            body = _body(page)
            # Judge on the site's error elements, plus the whole page only while the sign-in form still shows.
            verdict = _error_text(page) + ("\n" + body if _visible(page, PW) else "")
            if LOCKED.search(verdict) or FAILED.search(verdict) or VERIFY.search(body) or _code_box(page) is not None:
                break
            # The password box can vanish while the page loads and come back with the error: it must stay gone for
            # four polls in a row to count as signed in.
            gone = gone + 1 if not _visible(page, PW) else 0
            if gone >= 4:
                break
        if LOCKED.search(verdict):
            if site["platform"] != "site":
                accounts.set_status(store, site["key"], "locked")
            ev("locked", "the site says the account is locked")
            wait(f"{host} says the account is locked. Nothing more is tried.")
            return "owner"
        failed = bool(FAILED.search(verdict)) or (_visible(page, PW) and not VERIFY.search(body)) or (
            gone < 4 and not VERIFY.search(body) and _code_box(page) is None)
        if failed and _code_box(page) is None:
            # An error message (shown with the box or not), the box still there, or a page that never
            # settled without it: it did not sign in. One attempt, so the account is not locked.
            # What decided it, so a wrong verdict can be told from a wrong password afterwards (no secrets:
            # the site's own error text only, with addresses masked).
            hit = FAILED.search(verdict)
            why = ("error text: " + re.sub(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+", "<email>",
                                           " ".join(verdict[max(0, hit.start() - 50):hit.end() + 50].split()))
                   + (" (in an error element)" if FAILED.search(_error_text(page)) else " (in the page text, box showing)")
                   if hit else "password box still showing" if _visible(page, PW)
                   else "page never settled without the box")
            ev("sign_in_failed", f"one attempt; stopped so the account is not locked ({why})")
            if _never_signed_in(store, site["key"]) \
                    and _depth < 3 and not _JUST_MADE_RETRIED.get(site["key"]):
                _JUST_MADE_RETRIED[site["key"]] = True
                link = _fresh_link(page, site, host, ev, log, company)
                if not link:
                    ev("no_link", "no verification email came; not waited for again")
                if link:
                    _LINKS_OPENED.setdefault(site["key"], set()).add(_link_key(link))
                    ev("link_opened", "verification link for the account made minutes ago")
                    log(f"   {host} refused the new account's sign-in; opened its verification email and trying once more")
                    page.goto(link)
                    page.wait_for_timeout(3000)
                    return _handle(page, store, profile, wait, log, company, _depth + 1)
            outside = rec.get("status") == "likely"
            if outside and hit and re.search(r"wrong|incorrect|invalid|does not match", hit.group(0), re.I):
                # "Likely" came from emails, not from a sign-in: the site now says no such login. Registering next
                # time settles it (the site answers "already exists") without another failed sign-in.
                accounts.mark(store, site, "unknown", "the site rejected the sign-in", company, login, ref)
            if outside:
                wait(f"Sign-in on {host} was turned down once. The bot did not make this account (it is known from "
                     "your own application or your mail), so it most likely has a password of your own, not the "
                     "shared one. Use 'Forgot your password' there to set the shared password, or sign in yourself; "
                     "nothing more is tried, so the account is not locked.")
            else:
                wait(f"Sign-in on {host} failed once; the filler stops so the account is not locked. Sign in yourself.")
            return "owner"
        if _visible(page, PW) and VERIFY.search(body):
            # "Verify your account before you sign in": the password was right, so this try does not count toward the
            # cap that guards against a lockout.
            _SUBMITTED[site["key"]] = _SUBMITTED.get(site["key"], [])[:-1]
            link = _fresh_link(page, site, host, ev, log, company)
            if not link or _depth >= 3:
                ev("owner_needed", "account not verified; no fresh link found")
                wait(f"Open the newest verification email from {host} yourself, then come back.")
                return "owner"
            _LINKS_OPENED.setdefault(site["key"], set()).add(_link_key(link))
            page.goto(link)
            page.wait_for_timeout(2000)
            # Workday draws the page behind the link slowly: looked at after 2 s it had no password box yet, the
            # handler returned, and the sign-in form was then planned as a page of questions.
            for _ in range(20):
                if _visible(page, PW) or TOKEN_BAD.search(_body(page)) or VERIFY.search(_body(page)):
                    break
                page.wait_for_timeout(500)
            page.wait_for_timeout(1000)
            ev("link_opened", "verification link from the mailbox")
            if TOKEN_BAD.search(_body(page)):
                ev("link_refused", "the site says the verification link is invalid or expired")
                log(f"   {host} says that verification link is invalid or expired; asking for a new one")
            return handle(page, store, profile, wait, log, company, _depth + 1)
        if _code_box(page) is not None and not _enter_code(page, store, site, since, log, company):
            wait(f"Enter the code {host} emailed you.")
            return "owner"
        accounts.mark(store, site, "confirmed", "signed in by the filler", company, login, ref)
        ev("signed_in")
        log(f"   signed in to {host}")
        return "signed_in"

    # two or more password boxes, or a sign-up page with one: create an account
    n0 = max(1, len(pws))
    for box in _visible(page, EMAIL):
        box.fill(login)                                             # email and "confirm email"
    if not pw:
        pw = new_password(ref, login)                               # saved to Credential Manager first
    if host_of(page.url) != host:
        return "owner"
    for box in pws:
        box.fill(pw)
    _fill_identity(page, profile, company)
    _tick_agreements(page, profile)
    own_ref = credential_ref(site["platform"], site["tenant"])
    since, body = time.time(), ""
    for attempt in (1, 2):
        since = time.time()
        boxes = _visible(page, PW) or pws
        # Registration widgets may re-render and clear fields as consent is ticked.
        if host_of(page.url) != host:
            return "owner"
        for selector, value in ((EMAIL, login), (PW, pw)):
            for box in _visible(page, selector):
                if not box.input_value():
                    box.fill(value)
        if not _click_submit(page, CREATE_BUTTON):
            boxes[-1].press("Enter")
        from . import waits as _waits

        def _moved() -> bool:
            b = _body(page)
            return len(_visible(page, PW)) < n0 or bool(EXISTS.search(b)) or bool(
                page.locator("[data-automation-id=errorMessage], [role=alert], .ulp-input-error-message")
                .filter(has_text=re.compile(r"\S")).count())          # an empty message holder says nothing yet
        if not _waits.until(page, _moved, 15000, poll_ms=500):
            if not _click_submit(page, CREATE_BUTTON):
                (_visible(page, PW) or boxes)[-1].press("Enter")
            _waits.until(page, _moved, 10000, poll_ms=500)
        body = _body(page)
        if EXISTS.search(body):
            accounts.mark(store, site, "confirmed", "create said the account exists", company, login, ref)
            ev("existed", "Create Account said it already exists; signing in")
            log(f"   {host} already has an account; signing in")
            shown = _visible(page, PW)
            if not shown or len(shown) >= 2 or _is_signup(page, shown[0]):
                _click_text(page, SIGN_IN_LINK)                     # UKG's "Already have an account? Log in"
                page.wait_for_timeout(1500)
            if _visible(page, PW) and _is_signup(page, _visible(page, PW)[0]):
                wait(f"{host} says the account exists but its sign-in form could not be opened. Sign in yourself.")
                return "owner"
            return handle(page, store, profile, wait, log, company, _depth + 1)
        if len(_visible(page, PW)) < n0:
            break                                                   # the form went on: the account was made
        try:
            said = page.evaluate("""() => [...document.querySelectorAll('[data-automation-id=errorMessage], [role=alert], '
                + '[data-automation-id*=error], [id*=error], .error')].map(e => (e.innerText || '').trim())
                .filter(t => t && t.length < 300).slice(0, 4).join(' | ')""")
        except Exception:  # noqa: BLE001
            said = ""
        said = re.sub(r"\s+", " ", said or "")[:300]
        if said:
            log(f"   {host} said: {said}")
        if attempt == 1 and WEAK_PASSWORD.search(said) and ref != own_ref \
                and site["platform"] not in _shared_sites(profile) and host_of(page.url) == host:
            ref = own_ref
            pw = new_password(ref, login)
            # hrsmart hands the form back with its name boxes emptied as well: everything is filled again.
            for box in _visible(page, EMAIL):
                box.fill(login)
            for box in _visible(page, PW):
                box.fill(pw)
            _fill_identity(page, profile, company)
            _tick_agreements(page, profile)
            ev("own_password", "the site turned the shared password down as too weak; a generated one is kept under "
                               "this site's own Credential Manager entry")
            log(f"   {host} turned the shared password down; trying once more with one made for this site "
                f"(Credential Manager entry {ref})")
            continue
        ev("create_refused", "still on Create Account after submitting" + (f": {said}" if said else ""))
        wait(f"{host} did not take the new account (password rules or a missing box); finish it yourself.")
        return "owner"
    accounts.mark(store, site, "confirmed", "account created by the filler", company, login, ref)
    _CREATED_AT[site["key"]] = time.time()
    ev("created")
    log(f"   created an account on {host} (its password is in Windows Credential Manager as {ref})")
    if VERIFY.search(body):
        link = wait_for_link(MAIL_SENDER.get(site["platform"], host.split(".")[-2] if "." in host else host),
                             since, host)
        if not link:
            ev("owner_needed", "no verification link arrived")
            wait(f"Open the verification email from {host} yourself, then come back.")
            return "owner"
        page.goto(link)
        page.wait_for_timeout(2000)
        ev("link_opened", "verification link from the mailbox")
    elif _code_box(page) is not None and not _enter_code(page, store, site, since, log, company):
        wait(f"Enter the code {host} emailed you.")
        return "owner"
    handle(page, store, profile, wait, log, company, _depth + 1)    # sign in with the new account if asked
    return "created"


def describe(page) -> dict:
    """What a sign-in page offers, typing nothing (a test batch): a provider
    choice ("Sign in with email"), a sign-in form, a create-account link,
    password boxes, honeypots, and overlays over the submit buttons."""
    out = {"providers": False, "sign_in": False, "create_link": False, "password_boxes": 0, "honeypots": 0,
           "overlay": False}
    if not _visible(page, PW) and _click_text(page, EMAIL_SIGNIN):
        out["providers"] = True
        page.wait_for_timeout(2500)
    pws = _visible(page, PW)
    out["password_boxes"], out["sign_in"] = len(pws), len(pws) == 1
    for role in ("button", "link"):
        loc = page.get_by_role(role, name=CREATE_LINK)
        out["create_link"] = out["create_link"] or any(loc.nth(i).is_visible() for i in range(loc.count()))
    out["honeypots"] = page.locator('[data-automation-id="beecatcher"], input[name*="honeypot" i]').count()
    out["overlay"] = page.locator('[data-automation-id="click_filter"]').count() > 0
    return out


def _same_tenant(store, site: dict) -> dict:
    """An account recorded under a slightly different name for the same
    employer: mail from "vanguardhr@myworkday.com" names the tenant
    vanguardhr, while the job site is vanguard.wd5.myworkdayjobs.com."""
    tenant = (site.get("tenant") or "").lower()
    if len(tenant) < 5 or not _has_accounts(store):
        return {}
    for r in store.db.execute("SELECT tenant, status, credential_ref FROM site_accounts WHERE platform=? "
                              "AND status IN ('confirmed', 'likely')", (site["platform"],)):
        other = (r["tenant"] or "").lower()
        if len(other) >= 5 and other != tenant and (other.startswith(tenant) or tenant.startswith(other)):
            return {"status": r["status"], "credential_ref": r["credential_ref"], "similar_to": r["tenant"]}
    return {}


def _has_accounts(store) -> bool:
    from .. import accounts
    accounts.ensure_schema(store)
    return True


VERIFY_SUBJECT = "Verify your candidate account"     # Workday's verification mail, whoever sends it


def _read_mail(args: tuple, *tries: dict) -> list:
    """_recent_messages with the first keyword set it takes (a stand-in reader in tests may take fewer)."""
    for kw in tries:
        try:
            return list(_recent_messages(*args, **kw))
        except TypeError:
            continue
    return []


# A mail that asks the applicant to confirm the account it is about (Yello: "Please click here - <link> to confirm your
# account"): the only kind whose link may point at another host of the site's own domain (same_domain).
CONFIRM_TEXT = re.compile(r"\b(confirm|verify|activate|validate)\b.{0,30}\b(your )?(account|e-?mail(?: address)?|registration)\b",
                          re.I)


def wait_for_link(sender: str, since: float, host: str, timeout: float = 240, poll: float = 6.0,
                  skip: set | None = None, same_domain: bool = False, employer: str | None = None) -> str | None:
    """The newest verification link from `sender` that points at `host` exactly, and whose hash is not in `skip`."""
    domain = ".".join(host.lower().split(".")[-2:])
    end = time.time() + timeout
    while time.time() < end:
        # A Workday tenant can send its "Verify your candidate account" mail from the employer's own domain. Mail with
        # that subject is read too; only a link to this very site (host) is ever opened.
        by_subject = _read_mail(("", since), {"subject": VERIFY_SUBJECT, "body": host}, {"subject": VERIFY_SUBJECT})
        from_sender = _read_mail((sender, since), {"body": host}, {})
        by_domain = _read_mail(("", since), {"body": employer}) if (same_domain and employer) else []
        for m in from_sender + by_subject + by_domain:
            urls = [(link.get("url") or "") for link in (m.links or [])]
            urls += re.findall(r"https?://[^\s<>\"')\]]+", f"{m.body or ''}\n{m.snippet or ''}")
            for url in urls:
                if host_of(url) == host.lower() and re.search(r"verif|confirm|activate|token", url, re.I) \
                        and not (skip and _link_key(url) in skip):
                    return url
            # Not from the spam folder: a link that need not point at this very site is taken from the inbox alone.
            if m in by_domain and getattr(m, "mailbox", "INBOX") == "INBOX" \
                    and CONFIRM_TEXT.search(f"{m.body or ''} {m.snippet or ''}"):
                near = list(dict.fromkeys(u for u in urls if host_of(u).endswith("." + domain)
                                          and not (skip and _link_key(u) in skip)))
                if 1 <= len(near) <= 3 and len({host_of(u) for u in near}) == 1:
                    return near[0]               # the mail's link (Yello repeats it), on the site's own domain
        time.sleep(poll)
    return None
