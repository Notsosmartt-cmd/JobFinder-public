from __future__ import annotations

import json
import re
import time
from urllib.parse import parse_qs, urlparse

SCHEMA = """
CREATE TABLE IF NOT EXISTS site_accounts (
  key            TEXT PRIMARY KEY,
  platform       TEXT NOT NULL,
  tenant         TEXT NOT NULL,
  company        TEXT,
  hosts          TEXT,
  status         TEXT NOT NULL,
  status_source  TEXT NOT NULL DEFAULT 'evidence',
  login_hint     TEXT,
  credential_ref TEXT,
  evidence       TEXT,
  first_seen     INTEGER,
  last_seen      INTEGER,
  updated_at     INTEGER,
  notes          TEXT
);
CREATE INDEX IF NOT EXISTS idx_site_accounts_platform ON site_accounts(platform);
-- What the filler did with each account, newest last: created, signed_in,
-- existed (Create Account said it already exists), link_opened, code_entered,
-- sign_in_failed, locked, owner_needed. Never a password, code or link.
CREATE TABLE IF NOT EXISTS account_events (
  id      INTEGER PRIMARY KEY AUTOINCREMENT,
  at      INTEGER NOT NULL,
  key     TEXT NOT NULL,
  company TEXT,
  host    TEXT,
  event   TEXT NOT NULL,
  detail  TEXT
);
CREATE INDEX IF NOT EXISTS idx_account_events_key ON account_events(key);
"""

STATUSES = ("confirmed", "likely", "invited", "passwordless", "none", "locked", "unknown")
_EVIDENCE_RANK = {"unknown": 0, "invited": 1, "likely": 2, "passwordless": 2, "confirmed": 3}
PASSWORDLESS = {"oracle"}
MAX_EVIDENCE = 12


def ensure_schema(store) -> None:
    store.db.executescript(SCHEMA)
    store.db.commit()


# --------------------------------------------------------------------------
# which site a link belongs to
# --------------------------------------------------------------------------

_WD_HOST = re.compile(r"^([a-z0-9-]+)\.wd\d+\.myworkday(?:jobs|site)\.com$")
_WD_BARE = re.compile(r"^(?:www\.)?wd\d+\.myworkday(?:site|jobs)?\.com$")
_TALEO = re.compile(r"^([a-z0-9-]+)\.taleo\.net$")
_ICIMS = re.compile(r"^(?:careers-|jobs-|uscareers-)?([a-z0-9-]+?)\.icims\.com$")
_ORACLE = re.compile(r"^([a-z0-9-]+)\.fa\.[a-z0-9-]+\.oraclecloud\.com$")
_SF = re.compile(r"(?:^|\.)successfactors\.(?:com|eu)$|^career\d*\.sapsf\.com$")
# passport.amazon.jobs asks the email, then hands over to Amazon's candidate sign-in.
_AMAZON_JOBS = re.compile(r"(?:^|\.)amazon\.jobs$|^atozpublic\.idprism-auth\.amazon\.com$")
_META_CAREERS = re.compile(r"(?:^|\.)metacareers\.com$")


def site_of(url: str) -> dict | None:
    """{platform, tenant, host, key} for a link on a system that keeps
    candidate accounts, or None. Pure: no network."""
    try:
        p = urlparse(url or "")
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    parts = [x for x in p.path.split("/") if x]
    m = _WD_HOST.match(host)
    if m:
        return _site("workday", m.group(1), host)
    if _WD_BARE.match(host) and parts:
        tenant = parts[1] if parts[0].lower() == "recruiting" and len(parts) > 1 else parts[0]
        return _site("workday", tenant.lower(), host)
    m = _TALEO.match(host)
    if m:
        return _site("taleo", m.group(1), host)
    m = _ICIMS.match(host)
    if m and m.group(1) not in ("www", "careers", "jobs"):
        return _site("icims", m.group(1), host)
    m = _ORACLE.match(host)
    if m:
        return _site("oracle", m.group(1), host)
    if _AMAZON_JOBS.search(host):
        # Amazon.jobs keeps one careers account of its own (passport.amazon.jobs: email first, then a password or a
        # new account), not an Amazon.com sign-in.
        return _site("amazon", "jobs", host)
    if _META_CAREERS.search(host):
        # Meta Careers keeps an account of its own, made on the application form at Submit.
        return _site("meta", "careers", host)
    if host in EIGHTFOLD_HOSTS:
        # Eightfold careers sites that keep an account of their own, asked for by email first.
        return _site("eightfold", EIGHTFOLD_HOSTS[host], host)
    if _SF.search(host):
        company = (parse_qs(p.query).get("company") or [""])[0].lower()
        if company:
            return _site("successfactors", company, host)
    return None


EIGHTFOLD_HOSTS = {"apply.starbucks.com": "starbucks"}


def _site(platform: str, tenant: str, host: str) -> dict:
    tenant = re.sub(r"[^a-z0-9_-]", "", tenant.lower())
    return {"platform": platform, "tenant": tenant, "host": host, "key": f"{platform}:{tenant}"}


# --------------------------------------------------------------------------
# evidence from mail (sender and subject only)
# --------------------------------------------------------------------------

_ACCOUNT_SUBJECT = re.compile(
    r"verify\s+your\s+candidate\s+account|reset\s+your\s+password\s+for\s+your\s+candidate\s+account|"
    r"candidate\s+account\s+(?:created|verification|confirmation)|"
    r"one-time\s+password\s+for\s+candidate\s+account|welcome\s+to\s+(?:your\s+)?candidate\s+home|"
    r"your\s+candidate\s+home\s+account", re.I)
_INVITE_SUBJECT = re.compile(r"create\s+(?:a\s+|your\s+)?candidate\s+(?:home\s+)?account", re.I)
_APPLIED_SUBJECT = re.compile(
    r"thank(?:s|\s+you)\s+for\s+(?:your\s+)?(?:application|applying|your\s+interest)|application\s+"
    r"(?:received|acknowledg\w*|confirmation|submitted)|your\s+application\s+(?:to|with|for)", re.I)


def mail_site(from_addr: str, subject: str) -> tuple[dict, str] | None:
    """(site, evidence status) for one email, judged by sender and subject
    only, or None when it says nothing about an account."""
    m = re.search(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+)", from_addr or "")
    if not m:
        return None
    local, domain = m.group(1).lower(), m.group(2).lower()
    subject = subject or ""
    if _ACCOUNT_SUBJECT.search(subject):
        status = "confirmed"
    elif _INVITE_SUBJECT.search(subject):
        status = "invited"
    elif _APPLIED_SUBJECT.search(subject):
        status = "likely"
    else:
        return None
    if domain in ("myworkday.com", "otp.workday.com", "workday.com"):
        if local in ("noreply", "no-reply", "donotreply", "system", "workday"):
            return None
        return _site("workday", local, ""), status
    if domain.endswith("successfactors.com") or domain.endswith("successfactors.eu"):
        return (_site("successfactors", "unknown", ""), status) if status == "confirmed" else None
    if domain.endswith("taleo.net"):
        return (_site("taleo", local, ""), status) if status != "likely" else None
    # An employer's own domain sending Workday's standard account mail
    # ("myworkday@cmegroup.com", "Verify your candidate account").
    if status in ("confirmed", "invited") and (local.startswith("myworkday") or "candidate account" in subject.lower()):
        sld = domain.split(".")[-2] if domain.count(".") >= 1 else domain
        return _site("workday", sld, ""), status
    return None


def mail_site_any(from_addr: str, subject: str) -> tuple[dict, str] | None:
    """mail_site, plus an employer's own Workday sender whatever the subject
    ("pgworkdaysystem.im@pg.com": "P&G Careers - Invitation to Online
    Assessment"). Mail about an application means an account exists."""
    hit = mail_site(from_addr, subject)
    if hit:
        return hit
    m = re.search(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+)", from_addr or "")
    if m and "workday" in m.group(1).lower() and "workday" not in m.group(2).lower():
        domain = m.group(2).lower()
        sld = domain.split(".")[-2] if domain.count(".") >= 1 else domain
        return _site("workday", sld, ""), "likely"
    return None


# --------------------------------------------------------------------------
# the record
# --------------------------------------------------------------------------

def _row(store, key: str):
    return store.db.execute("SELECT * FROM site_accounts WHERE key=?", (key,)).fetchone()


def _add_evidence(store, site: dict, status: str, ev: dict, company: str = "",
                  now: int | None = None) -> str:
    """Merge one piece of evidence. Returns 'new', 'raised' or 'kept'."""
    now = now or int(time.time())
    if site["platform"] in PASSWORDLESS:
        status = "passwordless"
    row = _row(store, site["key"])
    at = ev.get("at") or now
    if row is None:
        store.db.execute(
            "INSERT INTO site_accounts (key, platform, tenant, company, hosts, status, status_source, "
            "evidence, first_seen, last_seen, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (site["key"], site["platform"], site["tenant"], company or None,
             json.dumps([site["host"]] if site.get("host") else []), status, "evidence",
             json.dumps([ev]), at, at, now))
        return "new"
    evidence = json.loads(row["evidence"] or "[]")
    sig = (ev.get("kind"), ev.get("ref"))
    if any((e.get("kind"), e.get("ref")) == sig for e in evidence):
        return "kept"
    evidence = sorted(evidence + [ev], key=lambda e: -(e.get("at") or 0))[:MAX_EVIDENCE]
    hosts = json.loads(row["hosts"] or "[]")
    if site.get("host") and site["host"] not in hosts:
        hosts.append(site["host"])
    new_status = row["status"]
    raised = False
    if row["status_source"] != "owner" and _EVIDENCE_RANK.get(status, 0) > _EVIDENCE_RANK.get(row["status"], 0):
        new_status, raised = status, True
    store.db.execute(
        "UPDATE site_accounts SET status=?, evidence=?, hosts=?, company=COALESCE(company, ?), "
        "first_seen=MIN(COALESCE(first_seen, ?), ?), last_seen=MAX(COALESCE(last_seen, 0), ?), updated_at=? "
        "WHERE key=?",
        (new_status, json.dumps(evidence), json.dumps(hosts), company or None, at, at, at, now, site["key"]))
    return "raised" if raised else "kept"


def _companies(store) -> dict[str, str]:
    """Tenant -> company, from the postings JobFinder collected (the most
    common company name on each tenant's links)."""
    from collections import Counter
    seen: dict[str, Counter] = {}
    for r in store.db.execute("SELECT company, url FROM jobs WHERE url LIKE '%myworkday%' "
                              "OR url LIKE '%taleo.net%' OR url LIKE '%icims.com%' "
                              "OR url LIKE '%oraclecloud.com%' OR url LIKE '%successfactors%'"):
        s = site_of(r["url"])
        if s and r["company"]:
            seen.setdefault(s["key"], Counter())[r["company"]] += 1
    return {k: c.most_common(1)[0][0] for k, c in seen.items()}


def name_companies(store, company_of: dict[str, str] | None = None) -> int:
    """Give unnamed records a company: the same tenant's postings, else a near
    tenant name (mail names "vanguardhr", postings live on "vanguard")."""
    company_of = company_of if company_of is not None else _companies(store)
    n = 0
    for r in store.db.execute("SELECT key, platform, tenant FROM site_accounts WHERE company IS NULL").fetchall():
        name = company_of.get(r["key"])
        if not name and len(r["tenant"] or "") >= 2:
            near = [v for k, v in company_of.items() if k.startswith(r["platform"] + ":")
                    and (lambda t: len(t) >= 2 and (t.startswith(r["tenant"]) or r["tenant"].startswith(t))
                         and min(len(t), len(r["tenant"])) >= 5)(k.split(":", 1)[1])]
            name = near[0] if len(set(near)) == 1 else None
        if name:
            store.db.execute("UPDATE site_accounts SET company=? WHERE key=?", (name, r["key"]))
            n += 1
    store.db.commit()
    return n


def seed(store) -> dict:
    """Build or refresh the record from mail and applied postings."""
    ensure_schema(store)
    counts = {"new": 0, "raised": 0, "kept": 0}
    # Tenants seen on postings, to name companies for mail-only evidence.
    company_of = _companies(store)
    for r in store.db.execute(
            "SELECT id, company, url, applied_at FROM jobs WHERE applied_at IS NOT NULL OR status='applied'"):
        s = site_of(r["url"])
        if not s:
            continue
        ev = {"kind": "applied", "ref": r["id"], "at": r["applied_at"], "what": "marked applied in JobFinder"}
        counts[_add_evidence(store, s, "likely", ev, r["company"])] += 1
    have_mail = store.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='email_events'").fetchone()
    if have_mail:
        for r in store.db.execute("SELECT id, from_addr, subject, received_at, company_guess FROM email_events"):
            hit = mail_site_any(r["from_addr"], r["subject"])
            if not hit:
                continue
            s, status = hit
            ev = {"kind": "mail", "ref": r["id"], "at": r["received_at"],
                  "what": re.sub(r"\s+", " ", r["subject"] or "")[:90]}
            company = company_of.get(s["key"]) or r["company_guess"] or ""
            counts[_add_evidence(store, s, status, ev, company)] += 1
    store.db.commit()
    name_companies(store, company_of)
    return counts


def lookup(store, url: str) -> dict | None:
    """The record for the site behind `url`, so a filler knows whether to sign
    in, create an account, or stop. None when the site keeps no accounts."""
    ensure_schema(store)
    s = site_of(url)
    if not s:
        return None
    row = _row(store, s["key"])
    if row is None:
        return {**s, "status": "passwordless" if s["platform"] in PASSWORDLESS else "unknown",
                "known": False}
    return {**s, **_public(row), "known": True}


def set_status(store, key: str, status: str, login_hint: str | None = None,
               credential_ref: str | None = None, notes: str | None = None) -> dict:
    if status not in STATUSES:
        raise ValueError(f"status must be one of {', '.join(STATUSES)}")
    if login_hint and re.search(r"\s", login_hint):
        raise ValueError("login_hint is an address or username, not a sentence")
    ensure_schema(store)
    platform, _, tenant = key.partition(":")
    if not tenant:
        raise ValueError("key looks like 'workday:capitalone'")
    now = int(time.time())
    if _row(store, key) is None:
        store.db.execute(
            "INSERT INTO site_accounts (key, platform, tenant, status, status_source, evidence, "
            "first_seen, last_seen, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (key, platform, tenant, status, "owner", json.dumps([]), now, now, now))
    store.db.execute(
        "UPDATE site_accounts SET status=?, status_source='owner', updated_at=?, "
        "login_hint=COALESCE(?, login_hint), credential_ref=COALESCE(?, credential_ref), "
        "notes=COALESCE(?, notes) WHERE key=?",
        (status, now, login_hint, credential_ref, notes, key))
    store.db.commit()
    return _public(_row(store, key))


def record_created(store, url: str, login_hint: str, credential_ref: str) -> dict:
    """For the future filler: an account was just created on `url`'s site.
    Stores where the secret lives, never the secret."""
    s = site_of(url)
    if not s:
        raise ValueError("not a site that keeps candidate accounts")
    ensure_schema(store)
    _add_evidence(store, s, "confirmed",
                  {"kind": "created", "ref": f"created:{int(time.time())}", "at": int(time.time()),
                   "what": "account created by the filler"})
    store.db.execute(
        "UPDATE site_accounts SET status='confirmed', login_hint=?, credential_ref=? WHERE key=?",
        (login_hint, credential_ref, s["key"]))
    store.db.commit()
    return _public(_row(store, s["key"]))


def _public(row) -> dict:
    d = dict(row)
    for k in ("hosts", "evidence"):
        try:
            d[k] = json.loads(d.get(k) or "[]")
        except ValueError:
            d[k] = []
    return d


def log_event(store, key: str, event: str, detail: str = "", company: str | None = None,
              host: str | None = None) -> None:
    """One line in the account log. `detail` is plain words, never a secret."""
    ensure_schema(store)
    store.db.execute("INSERT INTO account_events (at, key, company, host, event, detail) VALUES (?,?,?,?,?,?)",
                     (int(time.time()), key, company, host, event, (detail or "")[:200]))
    store.db.commit()


def events(store, key: str | None = None, company: str | None = None, limit: int = 50) -> list[dict]:
    ensure_schema(store)
    q, args = "SELECT * FROM account_events", []
    if key:
        q, args = q + " WHERE key=?", [key]
    elif company:
        q, args = q + " WHERE lower(company) LIKE ?", [f"%{company.lower()}%"]
    q += " ORDER BY id DESC LIMIT ?"
    return [dict(r) for r in store.db.execute(q, (*args, limit))]


def mark(store, site: dict, status: str, what: str, company: str | None = None,
         login_hint: str | None = None, credential_ref: str | None = None) -> None:
    """The filler's own evidence: it signed in, or made the account, here."""
    ensure_schema(store)
    now = int(time.time())
    _add_evidence(store, site, status, {"kind": "filler", "ref": f"{what}:{now}", "at": now, "what": what},
                  company or "")
    if _row(store, site["key"])["status_source"] != "owner":
        store.db.execute("UPDATE site_accounts SET status=? WHERE key=?", (status, site["key"]))
    store.db.execute("UPDATE site_accounts SET login_hint=COALESCE(?, login_hint), "
                     "credential_ref=COALESCE(?, credential_ref), company=COALESCE(company, ?) WHERE key=?",
                     (login_hint, credential_ref, company, site["key"]))
    store.db.commit()


def find(store, url: str = "", company: str = "") -> dict | None:
    """The account record for a posting: by its site's tenant, else a record
    under a near tenant name (mail from "vanguardhr" for the site "vanguard"),
    else one with the same company name."""
    ensure_schema(store)
    s = site_of(url) if url else None
    if s:
        row = _row(store, s["key"])
        if row:
            return {**s, **_public(row), "known": True}
        t = s["tenant"]
        if len(t) >= 5:
            for r in store.db.execute("SELECT * FROM site_accounts WHERE platform=? AND key<>?", (s["platform"], s["key"])):
                other = (r["tenant"] or "").lower()
                if len(other) >= 5 and (other.startswith(t) or t.startswith(other)):
                    return {**s, **_public(r), "known": True, "similar_to": r["key"]}
    if company:
        from .normalize import norm_company
        want = norm_company(company)
        rows = store.db.execute("SELECT * FROM site_accounts WHERE company IS NOT NULL" +
                                (" AND platform=?" if s else ""), ((s["platform"],) if s else ())).fetchall()
        exact = [r for r in rows if norm_company(r["company"]) == want]
        part = [r for r in rows if want and len(want) >= 4 and want in norm_company(r["company"])]
        hit = exact[0] if exact else (part[0] if len(part) == 1 else None)
        if hit:
            return {**(s or {}), **_public(hit), "known": True, "similar_to": hit["key"]}
    if s:
        return {**s, "status": "passwordless" if s["platform"] in PASSWORDLESS else "unknown", "known": False}
    return None


def scan_mailbox(store, mail_module=None, days: int | None = None) -> dict:
    """Read the mailbox's Workday mail by header only (From, Subject, Date;
    read-only, nothing marked read, no body, link or code) and add it to the
    record as evidence. Returns counts."""
    import email
    import email.utils
    from email.header import decode_header, make_header
    if mail_module is None:
        from . import mail as mail_module
    creds = mail_module.credentials()
    if not creds:
        return {"error": "no mail credentials"}
    ensure_schema(store)
    conn = mail_module._open_conn(*creds, "INBOX")
    try:
        typ, boxes = conn.list()
    finally:
        mail_module._close_conn(conn)
    names = []
    for b in boxes or []:
        line = b.decode(errors="replace")
        m = re.search(r'"([^"]*)"\s*$', line) or re.search(r"\s(\S+)$", line)
        if m and "\\Noselect" not in line and not re.search(r"draft|sent|trash|deleted", m.group(1), re.I):
            names.append(m.group(1))
    dec = lambda v: str(make_header(decode_header(v or "")))  # noqa: E731
    since = ""
    if days:
        since = " SINCE " + time.strftime("%d-%b-%Y", time.gmtime(time.time() - days * 86400))
    counts = {"messages": 0, "new": 0, "raised": 0, "kept": 0}
    for box in names:
        try:
            conn = mail_module._open_conn(*creds, box)          # selected read-only
        except Exception:  # noqa: BLE001
            continue
        try:
            uids = set()
            for crit in ('FROM "workday"', 'SUBJECT "candidate account"', 'SUBJECT "Candidate Home"'):
                typ, data = conn.uid("search", None, f"({crit}{since})")
                if typ == "OK" and data and data[0]:
                    uids |= {int(u) for u in data[0].split()}
            for uid in sorted(uids):
                typ, msg = conn.uid("fetch", str(uid), "(BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])")
                if typ != "OK" or not msg or not isinstance(msg[0], tuple):
                    continue
                h = email.message_from_bytes(msg[0][1])
                frm, subj = dec(h.get("From")), dec(h.get("Subject"))
                try:
                    at = int(email.utils.parsedate_to_datetime(h.get("Date")).timestamp())
                except Exception:  # noqa: BLE001
                    at = None
                counts["messages"] += 1
                hit = mail_site_any(frm, subj)
                if not hit:
                    continue
                s, status = hit
                ev = {"kind": "mailbox", "ref": f"{box}:{uid}", "at": at, "what": re.sub(r"\s+", " ", subj)[:90]}
                counts[_add_evidence(store, s, status, ev)] += 1
        finally:
            mail_module._close_conn(conn)
    store.db.commit()
    name_companies(store)
    return counts


def list_accounts(store, platform: str | None = None) -> list[dict]:
    ensure_schema(store)
    q = "SELECT * FROM site_accounts"
    args: tuple = ()
    if platform:
        q += " WHERE platform=?"
        args = (platform,)
    q += " ORDER BY platform, CASE status WHEN 'confirmed' THEN 0 WHEN 'likely' THEN 1 ELSE 2 END, tenant"
    return [_public(r) for r in store.db.execute(q, args)]
