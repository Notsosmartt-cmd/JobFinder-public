"""Closing postings that went quiet on sources that cannot report a closure.

A complete board (Greenhouse, Ashby, Lever, a small Workday board) closes its reqs through
store.close_missing_many(): absent from the board means gone. A keyword-searched Workday board, a GitHub tracker, a
LinkedIn alert or a feed cannot say that - a posting missing from it may simply not have matched this time."""
from __future__ import annotations

import asyncio

from . import aioutil
import json
import re
import time
from urllib.parse import urlsplit

import httpx

from .collectors.enrich import _ASHBY_URL, _GREENHOUSE_URL, _LEVER_URL, cxs_url

DAY = 86400
STALE_DAYS = 7          # unseen this long: worth asking the job site
RECHECK_DAYS = 14       # a posting confirmed live is asked again after this
WINDOW_DAYS = 45        # unseen this long and not confirmed live lately: closed
SCAN_CAP = 400          # checks per scan; `jobfinder stale` has no cap
LISTED_CAP = 150        # more checks per scan for postings only lists carry
SCAN_CONCURRENCY = 4    # alongside a scan's own Workday traffic, on the same hosts

# Sources that can carry a link after the posting is gone: the GitHub lists,
# job feeds, LinkedIn alert emails, JobSpy and Adzuna sweeps, the mail scan.
LIST_SOURCES = ("tracker:", "feed:", "linkedin:", "jobspy:", "adzuna", "mail")
SWEEP_CONCURRENCY = 8   # `jobfinder stale`, which runs on its own; at 12, 9% got no answer
RETRY_PAUSE = 2.0

TIMEOUT = httpx.Timeout(20.0, connect=10.0)
HEADERS = {"Accept": "application/json",
           "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1"}

GONE, LIVE, UNKNOWN = "gone", "live", "unknown"

# Not acted on.
UNTOUCHED = ("status='new' AND applied_at IS NULL AND COALESCE(notes,'')='' "
             "AND COALESCE(referral,0)=0")

# Sites whose own page or API answers plainly for a removed posting. Each pattern captures what its probe needs.
_ICIMS_URL = re.compile(r"https?://([a-z0-9-]+\.icims\.com)/jobs/(\d+)", re.I)
_SMARTR_URL = re.compile(r"smartrecruiters\.com/([^/?#]+)/(\d{6,})", re.I)
_ORACLE_URL = re.compile(r"https?://([a-z0-9.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[A-Za-z_-]+/sites/"
                         r"([A-Za-z0-9_]+)/job/(\d+)", re.I)
_AMAZON_URL = re.compile(r"amazon\.jobs/(?:[a-z-]+/)?jobs/(\d+)", re.I)
_STARTUP_URL = re.compile(r"workatastartup\.com/jobs/(\d+)", re.I)
_JIBE_URL = re.compile(r"https?://([a-z0-9.-]*jibeapply\.com|careers\.sig\.com|careers\.vtgdefense\.com|"
                       r"careers\.gov2x\.com)/jobs/(\d+)", re.I)
_SUCCESSF_URL = re.compile(r"https?://(jobs\.l3harris\.com|careers\.ey\.com)/(?:[^?#]*/)?job/[^?#]+/(\d{6,})/?", re.I)
_PAGE_PROBES = (_ICIMS_URL, _SMARTR_URL, _ORACLE_URL, _AMAZON_URL, _STARTUP_URL, _JIBE_URL, _SUCCESSF_URL)

_CHECKABLE_LIKES = ("%myworkdayjobs.com%", "%greenhouse.io%", "%lever.co%", "%ashbyhq.com%", "%icims.com/jobs/%",
                    "%smartrecruiters.com%", "%oraclecloud.com/hcmUI%", "%amazon.jobs%", "%workatastartup.com/jobs%",
                    "%jibeapply.com%", "%careers.sig.com%", "%careers.vtgdefense.com%", "%careers.gov2x.com%",
                    "%jobs.l3harris.com%", "%careers.ey.com%")
_CHECKABLE_SQL = "(" + " OR ".join(f"url LIKE '{p}'" for p in _CHECKABLE_LIKES) + ")"

# A posting that answers "gone" is a strike. Two strikes, at least GONE_GAP apart, close it; one never does.
GONE_GAP = 6 * 3600
SPIKE_SHARE = 0.30
SPIKE_MIN = 10
SPIKE_ALL = 0.90
HTML_HEADERS = {"Accept": "text/html,application/xhtml+xml",
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                              "Chrome/130 Safari/537.36"}


def checkable(url: str | None) -> bool:
    url = url or ""
    return bool(cxs_url(url) or _GREENHOUSE_URL.search(url) or _LEVER_URL.search(url) or _ASHBY_URL.search(url)
                or any(rx.search(url) for rx in _PAGE_PROBES))


def only_lists(sources_json: str | None) -> bool:
    """Every source that has carried the posting is a list, feed or alert."""
    try:
        srcs = json.loads(sources_json or "[]")
    except ValueError:
        return False
    return bool(srcs) and all(isinstance(s, str) and s.lower().startswith(LIST_SOURCES)
                              for s in srcs)


def candidates(store, now: int | None = None, cap: int | None = SCAN_CAP,
               listed_cap: int | None = LISTED_CAP) -> list[tuple[str, str]]:
    """(id, url) of untouched postings whose site can be asked and that were
    not confirmed live in the last RECHECK_DAYS: those unseen for STALE_DAYS
    (never asked first, then the longest unseen), then up to `listed_cap`
    that only lists carry, however recently they listed them (never asked
    first, then early-career titles, then the best scored)."""
    from .score import is_entry_level_title
    now = now or int(time.time())
    rows = store.db.execute(
        f"""SELECT id, url FROM jobs WHERE {UNTOUCHED} AND last_seen < ?
            AND COALESCE(verified_at, 0) < ? AND {_CHECKABLE_SQL}
            ORDER BY COALESCE(verified_at, 0), last_seen""",
        (now - STALE_DAYS * DAY, now - RECHECK_DAYS * DAY)).fetchall()
    out = [(r["id"], r["url"]) for r in rows if checkable(r["url"])]
    out = out if cap is None else out[:cap]
    # A posting on its first strike is asked again as soon as the second can close it (not counted in the cap).
    struck = store.db.execute(
        f"""SELECT id, url FROM jobs WHERE {UNTOUCHED} AND gone_checks >= 1 AND gone_first_at <= ?
            AND {_CHECKABLE_SQL} ORDER BY gone_first_at""", (now - GONE_GAP,)).fetchall()
    due = [(r["id"], r["url"]) for r in struck if checkable(r["url"])]
    out = due + [x for x in out if x not in due]
    if listed_cap == 0:
        return out
    listed = store.db.execute(
        f"""SELECT id, url, title, sources, score, score_base, verified_at FROM jobs
            WHERE {UNTOUCHED} AND last_seen >= ? AND COALESCE(verified_at, 0) < ?
            AND {_CHECKABLE_SQL}""",
        (now - STALE_DAYS * DAY, now - RECHECK_DAYS * DAY)).fetchall()
    listed = [r for r in listed if only_lists(r["sources"]) and checkable(r["url"])]
    listed.sort(key=lambda r: (r["verified_at"] is not None,
                               not is_entry_level_title(r["title"] or ""),
                               -(r["score_base"] if r["score_base"] is not None
                                 else (r["score"] or 0) * 0.30)))
    extra = [(r["id"], r["url"]) for r in listed]
    return out + (extra if listed_cap is None else extra[:listed_cap])


async def _get(client: httpx.AsyncClient, url: str, headers: dict | None = None):
    """The response, asked twice when the first answer is a timeout, a 429 or a 5xx; None when neither is usable. The
    first sweep got no usable answer for 9% of 22,175 postings, and every one sampled answered when asked again."""
    for attempt in (1, 2):
        try:
            r = await (client.get(url, headers=headers) if headers else client.get(url))
        except Exception:  # noqa: BLE001 - an unreachable site is not an answer
            r = None
        if r is not None and r.status_code != 429 and r.status_code < 500:
            return r
        if attempt == 1:
            await asyncio.sleep(RETRY_PAUSE)
    return None


async def _status(client: httpx.AsyncClient, url: str) -> int | None:
    r = await _get(client, url)
    return None if r is None else r.status_code


def _title(text: str) -> str:
    m = re.search(r"<title[^>]*>(.*?)</title>", text or "", re.I | re.S)
    return " ".join(m.group(1).split()) if m else ""


async def _ashby_board(client, sem, slug: str) -> tuple[str, set | None]:
    """Ashby has no per-posting endpoint; one board read answers all of a
    board's postings. None when the board did not answer."""
    async with sem:
        try:
            r = await client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
            if r.status_code == 200:
                return slug, {str(j.get("id") or "").lower() for j in (r.json().get("jobs") or [])}
        except Exception:  # noqa: BLE001
            pass
    return slug, None


async def _page_probe(client, url: str, m, name: str) -> tuple[str, str]:
    """The sites whose own page or API answers plainly for a removed posting. (verdict, why). Only an explicit answer
    from the posting's own site is "gone": 404 and 410, an empty Oracle requisition list, iCIMS's "no longer open"
    title, or a SuccessFactors search page where the job's page should be. A block, a login page, a timeout or
    anything else is unknown."""
    if name == "icims":
        r = await _get(client, f"https://{m[1]}/jobs/{m[2]}/job?mobile=true&needsRedirect=false", HTML_HEADERS)
        if r is None:
            return UNKNOWN, "icims: no answer"
        title = _title(r.text).lower()
        if r.status_code in (404, 410) or (r.status_code == 200 and "no longer open" in title):
            return GONE, f"icims HTTP {r.status_code}" + (": no longer open" if r.status_code == 200 else "")
        return (LIVE, "icims 200") if r.status_code == 200 and title else (UNKNOWN, f"icims HTTP {r.status_code}")
    if name == "smartrecruiters":
        code = await _status(client, f"https://api.smartrecruiters.com/v1/companies/{m[1]}/postings/{m[2]}")
        return (LIVE, "smartrecruiters 200") if code == 200 else (GONE, "smartrecruiters 404") if code == 404 \
            else (UNKNOWN, f"smartrecruiters HTTP {code}")
    if name == "oracle":
        r = await _get(client, f"https://{m[1]}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                               f'?expand=all&onlyData=true&finder=ById;Id="{m[3]}",siteNumber={m[2]}')
        if r is None or r.status_code != 200:
            return UNKNOWN, f"oracle HTTP {None if r is None else r.status_code}"
        try:
            items = r.json().get("items")
        except Exception:  # noqa: BLE001
            return UNKNOWN, "oracle: not JSON"
        if items is None:
            return UNKNOWN, "oracle: no items field"
        return (LIVE, "oracle requisition found") if items else (GONE, "oracle: requisition not found")
    if name == "amazon":
        r = await _get(client, f"https://www.amazon.jobs/en/jobs/{m[1]}", HTML_HEADERS)
        if r is None:
            return UNKNOWN, "amazon: no answer"
        if r.status_code in (404, 410) or (r.status_code == 200 and "no longer available" in r.text[:60000].lower()):
            return GONE, f"amazon HTTP {r.status_code}"
        return (LIVE, "amazon 200") if r.status_code == 200 else (UNKNOWN, f"amazon HTTP {r.status_code}")
    if name == "startup":
        r = await _get(client, f"https://www.workatastartup.com/jobs/{m[1]}", HTML_HEADERS)
        if r is None:
            return UNKNOWN, "workatastartup: no answer"
        return (LIVE, "workatastartup 200") if r.status_code == 200 else (GONE, f"workatastartup HTTP {r.status_code}") \
            if r.status_code in (404, 410) else (UNKNOWN, f"workatastartup HTTP {r.status_code}")
    if name == "jibe":
        r = await _get(client, f"https://{m[1]}/jobs/{m[2]}?lang=en-us", HTML_HEADERS)
        if r is None:
            return UNKNOWN, "jibe: no answer"
        return (LIVE, "jibe 200") if r.status_code == 200 else (GONE, f"jibe HTTP {r.status_code}") \
            if r.status_code in (404, 410) else (UNKNOWN, f"jibe HTTP {r.status_code}")
    if name == "successfactors":
        r = await _get(client, url, HTML_HEADERS)
        if r is None:
            return UNKNOWN, "successfactors: no answer"
        if r.status_code in (404, 410):
            return GONE, f"successfactors HTTP {r.status_code}"
        if r.status_code != 200:
            return UNKNOWN, f"successfactors HTTP {r.status_code}"
        # A removed job's address answers 200 with the site's search page; a live one titles itself "... Job Details".
        return (LIVE, "successfactors job page") if "job details" in _title(r.text).lower() \
            else (GONE, "successfactors: search page in place of the job")
    return UNKNOWN, ""


_PROBE_NAMES = ((_ICIMS_URL, "icims"), (_SMARTR_URL, "smartrecruiters"), (_ORACLE_URL, "oracle"),
                (_AMAZON_URL, "amazon"), (_STARTUP_URL, "startup"), (_JIBE_URL, "jibe"),
                (_SUCCESSF_URL, "successfactors"))


async def _ask(client, sem, url: str, ashby: dict) -> tuple[str, str]:
    """(verdict, why) for one posting."""
    m = _ASHBY_URL.search(url)
    if m:
        ids = ashby.get(m["slug"])
        # A board that did not answer says nothing about its postings.
        if ids is None:
            return UNKNOWN, "ashby: board did not answer"
        return (LIVE, "ashby board lists it") if m["id"].lower() in ids else (GONE, "ashby: not on the board")
    async with sem:
        wd = cxs_url(url)
        if wd:
            # The scan's own pace for Workday: these checks share its address limit.
            from .collectors import workday as _wd
            try:
                await _wd.PACE.take()
            except _wd.WorkdayThrottled:
                return UNKNOWN, "workday: paused after 429s"
            code = await _status(client, wd)
            _wd.PACE.answered(code == 429)
            return (LIVE, "workday 200") if code == 200 else (GONE, f"workday HTTP {code}") \
                if code in (403, 404, 410) else (UNKNOWN, f"workday HTTP {code}")
        m = _GREENHOUSE_URL.search(url)
        if m:
            code = await _status(client, "https://boards-api.greenhouse.io/v1/boards/"
                                         f"{m['slug']}/jobs/{m['id']}")
            return (LIVE, "greenhouse 200") if code == 200 else (GONE, "greenhouse 404") if code == 404 \
                else (UNKNOWN, f"greenhouse HTTP {code}")
        m = _LEVER_URL.search(url)
        if m:
            code = await _status(client, f"https://api.lever.co/v0/postings/{m['slug']}/{m['id']}")
            return (LIVE, "lever 200") if code == 200 else (GONE, "lever 404") if code == 404 \
                else (UNKNOWN, f"lever HTTP {code}")
        for rx, name in _PROBE_NAMES:
            m = rx.search(url)
            if m:
                return await _page_probe(client, url, m, name)
    return UNKNOWN, ""


async def _check_all(rows, concurrency: int) -> dict[str, tuple[str, str]]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=HEADERS,
                                 follow_redirects=True) as client:
        slugs = sorted({m["slug"] for _jid, url in rows
                        if (m := _ASHBY_URL.search(url or ""))})
        ashby = dict(await asyncio.gather(*[_ashby_board(client, sem, s) for s in slugs]))
        answers = await asyncio.gather(*[_ask(client, sem, url or "", ashby)
                                         for _jid, url in rows])
    return {jid: a for (jid, _url), a in zip(rows, answers)}


def _host(url: str | None) -> str:
    return urlsplit(url or "").netloc.lower()


def check_detail(rows: list[tuple[str, str]], concurrency: int = SCAN_CONCURRENCY,
                 spike_guard: bool = False, controls=None) -> dict[str, tuple[str, str]]:
    """Ask each posting's site whether it is still up. {id: (gone|live|unknown, why)}. Network only - touches no
    database, so it can run beside the collectors.

    `spike_guard`, for the priority checks: when one site says "gone" for more than SPIKE_SHARE of SPIKE_MIN or more
    postings, `controls(host)` (up to two (id, url) the site recently said were live) is asked again. A control that
    answers live clears the site; one that does not means the probe broke, and the site's gone answers are returned
    as unknown ("spike"). Without controls only a site saying gone for SPIKE_ALL of the batch is held. A sweep of
    postings unseen for weeks leaves it off, since most of those are gone."""
    if not rows:
        return {}
    out = aioutil.run(_check_all(rows, concurrency))   # from a batch worker's thread too
    if spike_guard:
        urls = dict(rows)
        by_host: dict[str, list[str]] = {}
        for jid, (verdict, _why) in out.items():
            by_host.setdefault(_host(urls.get(jid)), []).append(jid)
        for host, ids in by_host.items():
            gone = [i for i in ids if out[i][0] == GONE]
            if len(ids) < SPIKE_MIN or len(gone) / len(ids) <= SPIKE_SHARE:
                continue
            ctrl = list(controls(host))[:2] if controls else []
            up = None
            if ctrl:
                again = aioutil.run(_check_all(ctrl, concurrency))
                up = any(v == LIVE for v, _w in again.values())
            held = (up is False) or (up is None and len(gone) / len(ids) >= SPIKE_ALL)
            if held:
                for i in gone:
                    out[i] = (UNKNOWN, f"spike: {len(gone)} of {len(ids)} on {host} said gone"
                              + ("; a posting it called live is now gone too" if up is False else "; none to compare"))
    return out


def check(rows: list[tuple[str, str]], concurrency: int = SCAN_CONCURRENCY) -> dict[str, str]:
    """{id: gone|live|unknown}: check_detail without the reasons."""
    return {jid: v for jid, (v, _why) in check_detail(rows, concurrency).items()}


class Applied(tuple):
    """(closed, live, unknown), which callers unpack; `.suspect` counts the postings that got a first strike."""
    suspect = 0


def apply(store, answers: dict, run_start: int, now: int | None = None, notes: dict | None = None) -> Applied:
    """Record the answers. A "gone" answer is a strike, not a closure: the first marks the posting "may be closed"
    (gone_checks 1, still open and clickable); a second one, GONE_GAP or more later, closes it, stamping `gone_at`
    and the reason in `check_note`. A "live" answer stamps `verified_at`, clears the strikes, and reopens a posting an
    earlier check closed. A posting a board or careers page found again after the check started is left alone; one
    only lists carry can still be struck. Only untouched postings are changed. `answers` maps id -> verdict or
    (verdict, why). Returns (closed, live, unknown) with `.suspect`."""
    now = now or int(time.time())
    why = dict(notes or {})
    verdicts = {}
    for jid, a in answers.items():
        if isinstance(a, tuple):
            verdicts[jid] = a[0]
            why.setdefault(jid, a[1])
        else:
            verdicts[jid] = a
    gone_ids = [jid for jid, a in verdicts.items() if a == GONE]
    # A list re-finding a posting during this scan says nothing about it; a
    # board or careers page re-finding it does, and wins over the answer.
    listed = set()
    for i in range(0, len(gone_ids), 500):
        chunk = gone_ids[i:i + 500]
        listed |= {r["id"] for r in store.db.execute(
            f"SELECT id, sources FROM jobs WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            if only_lists(r["sources"])}
    closed = suspect = 0
    for jid in gone_ids:
        row = store.db.execute(
            f"SELECT gone_checks, gone_first_at FROM jobs WHERE id=? AND {UNTOUCHED} AND last_seen < ?",
            (jid, run_start if jid not in listed else now + 1)).fetchone()
        if row is None:
            continue
        strikes, first = row["gone_checks"] or 0, row["gone_first_at"]
        if strikes >= 1 and first is not None and now - first >= GONE_GAP:
            store.db.execute("UPDATE jobs SET status='closed', gone_at=?, gone_checks=?, check_note=? WHERE id=?",
                             (now, strikes + 1, why.get(jid) or "gone", jid))
            closed += 1
        elif strikes >= 1 and first is not None:
            suspect += 1                     # asked again too soon: it is still on its first strike
        else:
            store.db.execute("UPDATE jobs SET gone_checks=1, gone_first_at=?, check_note=? WHERE id=?",
                             (now, why.get(jid) or "gone", jid))
            suspect += 1
    live = [jid for jid, a in verdicts.items() if a == LIVE]
    for jid in live:
        store.db.execute("UPDATE jobs SET verified_at=?, gone_checks=0, gone_first_at=NULL WHERE id=?", (now, jid))
        # A posting a check closed, and the site now says is up, is open again (a wrong closure repairs itself).
        store.db.execute(
            "UPDATE jobs SET status='new', gone_at=NULL, check_note=NULL WHERE id=? AND status='closed' "
            "AND check_note IS NOT NULL AND applied_at IS NULL AND COALESCE(notes,'')='' AND COALESCE(referral,0)=0",
            (jid,))
    store.db.commit()
    out = Applied((closed, len(live), sum(1 for a in verdicts.values() if a == UNKNOWN)))
    out.suspect = suspect
    return out


def close_by_window(store, now: int | None = None, days: int = WINDOW_DAYS) -> int:
    """Close untouched postings unseen for `days` that the site has not
    confirmed live in the last RECHECK_DAYS."""
    now = now or int(time.time())
    cur = store.db.execute(
        f"""UPDATE jobs SET status='closed' WHERE {UNTOUCHED} AND last_seen < ?
            AND COALESCE(verified_at, 0) < ?""",
        (now - days * DAY, now - RECHECK_DAYS * DAY))
    store.db.commit()
    return cur.rowcount
