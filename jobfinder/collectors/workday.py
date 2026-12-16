"""Workday adapter.

Workday's careers pages are React front-ends over a public JSON endpoint:

POST https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs
{"appliedFacets":{},"limit":20,"offset":0,"searchText":""}

Two things make this different from the Phase 1 platforms:

1. `limit` is capped at 20, so a full board means offset pagination."""
from __future__ import annotations

import asyncio
import re
import threading
import time

import httpx

from ..normalize import Job

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
# Workday answers 20 postings per request at ~0.8 s each (1.6 s on a keyword search), and a scan needs ~1,950 of them.
#
# Measured the same evening: 12 overall, no 429s; 16 overall, one 429 in two
# scans; per-host limits allowed to climb to 10 (24 overall) drew 320 429s
# (wd1 219, wd5 101), lost two boards and made Workday slower (135 s), since
# a burst of 429s halved the limit, it climbed back within seconds, and was
# throttled again. Hence the settings below: the old safe total of 16, at most
# 8 per host, one halving per burst, and a cooldown before climbing again.
CONCURRENCY = 16         # boards in progress at once (the host limits do the pacing)
PER_BOARD = 6            # requests in flight to one board
MAX_IN_FLIGHT = 16       # requests in flight to Workday overall - these are POSTs
HOST_START = 6           # requests in flight to one data-center host (wd1, wd5, ...)
HOST_MAX = 8
HOST_MIN = 2
HOST_RAMP_EVERY = 50     # clean answers in a row before a host's limit rises by one
HOST_COOLDOWN = 30.0     # seconds after a halving with no further halving or climbing
THROTTLE_STATUS = {429, 503}
RETRY_STATUS = {429, 500, 502, 503, 504}
# Pauses before the 2nd and 3rd try of a page. At 16 in flight plus the stale checks, Red Hat answered 429 twice in a
# row 2 s apart and its board was lost for the scan; a third try after a longer wait rides that out.
RETRY_PAUSES = (2.0, 6.0, 15.0)   # a board whose first page fails all four is lost
RETRY_AFTER_MAX = 15.0   # longest Retry-After we will honour

# One pace for every request to Workday.
RATE = 2.0
BURST = 6
RATE_MIN = 0.5
RAMP_EVERY = 40
THROTTLE_PAUSE = 60.0
THROTTLE_PAUSE_MAX = 300.0
BREAKER_AFTER = 3        # throttle pauses in one scan before the rest of its Workday requests are given up
BREAKER_HOLD = 1800.0    # seconds a give-up lasts in a long-lived process (the dashboard's open/closed checks)
SCAN_BUDGET = 900        # Workday requests one scan may send; the boards not reached go first next time
LEFT = "left for the next scan"


class WorkdayThrottled(Exception):
    """Workday's edge kept answering 429; the request was not sent."""


class Pace:
    """A token bucket shared by every thread and event loop that talks to Workday, with a pause after a 429."""

    def __init__(self, rate: float | None = None, burst: int | None = None):
        self._lock = threading.Lock()
        self.reset(rate, burst)

    def reset(self, rate: float | None = None, burst: int | None = None) -> None:
        with self._lock:
            self.base = RATE if rate is None else rate
            self.rate = self.base
            self.burst = BURST if burst is None else burst
            self.tokens = float(self.burst)
            self.updated = time.monotonic()
            self.resume_at = 0.0
            self.clean = 0
            self.pauses = 0
            self.throttles = 0
            self.sent = 0
            self.gave_up_at = 0.0

    @property
    def gave_up(self) -> bool:
        return self.pauses >= BREAKER_AFTER

    def _reserve(self) -> float:
        """0 when a request may go now (its token is taken), else the seconds to wait first."""
        with self._lock:
            now = time.monotonic()
            if self.pauses >= BREAKER_AFTER:
                if now - self.gave_up_at < BREAKER_HOLD:
                    raise WorkdayThrottled(f"Workday answered 429 after {self.pauses} pauses; left for the next scan")
                self.pauses = 0                       # the hold is over: try again, at the lowered rate
            if now < self.resume_at:
                return self.resume_at - now
            self.tokens = min(float(self.burst), self.tokens + (now - self.updated) * self.rate)
            self.updated = now
            if self.tokens >= 1.0:
                self.tokens -= 1.0
                self.sent += 1
                return 0.0
            return (1.0 - self.tokens) / self.rate

    async def take(self) -> None:
        while True:
            wait = self._reserve()
            if wait <= 0:
                return
            await asyncio.sleep(min(wait, 5.0))       # look again: another thread may have seen a 429 meanwhile

    def take_blocking(self) -> None:
        while True:
            wait = self._reserve()
            if wait <= 0:
                return
            time.sleep(min(wait, 5.0))

    def answered(self, throttled: bool, retry_after: float | None = None) -> None:
        with self._lock:
            now = time.monotonic()
            if not throttled:
                self.clean += 1
                if self.clean >= RAMP_EVERY and self.rate < self.base:
                    self.rate, self.clean = min(self.base, self.rate * 1.25), 0
                return
            self.throttles += 1
            self.clean = 0
            if now < self.resume_at:
                return                                # requests already out when the first 429 landed: one pause
            self.pauses += 1
            if self.pauses >= BREAKER_AFTER:
                self.gave_up_at = now
            self.resume_at = now + min(max(THROTTLE_PAUSE, retry_after or 0.0), THROTTLE_PAUSE_MAX)
            self.rate = max(RATE_MIN, self.rate / 2)
            self.tokens = 0.0


PACE = Pace()


def retry_after_of(response) -> float | None:
    try:
        return float(response.headers.get("Retry-After", ""))
    except (ValueError, AttributeError):
        return None
PAGE = 20                # Workday's hard cap
FULL_WALK_LIMIT = 600    # above this, switch to keyword queries
MAX_PAGES = 30

API = "https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs"
APPLY = "https://{tenant}.{wd}.myworkdayjobs.com/en-US/{site}{path}"

TIER_QUERIES = {
    "A": ["security engineer", "cyber security", "information security",
          "threat intelligence", "security analyst", "security researcher",
          "incident response", "investigator"],
    "X": ["security engineer", "cryptography", "blockchain"],
    "B": ["machine learning", "gpu", "inference", "ml infrastructure"],
    "C": ["software engineer", "new grad", "university graduate"],
    "D": ["data center", "server", "systems administrator", "cloud engineer", "cloud support",
          "infrastructure engineer", "network engineer", "site reliability"],
    "E": ["software engineer", "quantitative"],
    "F": ["cyber", "software engineer", "university", "threat intelligence",
          "security analyst", "incident response"],
    "G": ["software engineer", "cyber security", "technology analyst",
          "software developer"],
    "H": ["software engineer", "cyber security", "data engineer",
          "systems engineer"],
    "S": ["software engineer", "new grad", "intern"],
}

_POSTED = [
    (re.compile(r"posted today", re.I), 0),
    (re.compile(r"posted yesterday", re.I), 1),
    (re.compile(r"posted (\d+)\+? days? ago", re.I), None),
    (re.compile(r"posted (\d+)\+? months? ago", re.I), None),
]


def parse_posted_on(text: str | None, now: int | None = None) -> int | None:
    if not text:
        return None
    now = now or int(time.time())
    t = text.strip().lower()
    if "today" in t:
        return now
    if "yesterday" in t:
        return now - 86400
    m = re.search(r"(\d+)\+?\s*day", t)
    if m:
        return now - int(m.group(1)) * 86400
    m = re.search(r"(\d+)\+?\s*month", t)
    if m:
        return now - int(m.group(1)) * 30 * 86400
    return None


# Early-career searches added to every large board.
EARLY_QUERIES = ["internship", "entry level", "junior", "early career"]

# Banks name their entry programs for the corporate rank, not the level: "Technology Analyst Program", "Summer Analyst
# - Engineering", "Campus Hire". None of the tier or early-career searches above match those, so a bank's large board
# was only ever searched for security titles (tier A) and its software programs never arrived. Asked of `sector:
# finance` boards only, and capped at FINANCE_QUERY_CAP results each: the scan's Workday budget is fixed at ~16
# requests in flight, and these four on ~20 large bank boards would otherwise be up to ~800 requests.
FINANCE_QUERIES = ["technology analyst", "summer analyst", "analyst program", "campus"]
FINANCE_QUERY_CAP = 100
QUERY_CAP = 200


def queries_for(company: dict) -> list[str]:
    if company.get("queries"):
        return company["queries"]
    seen, out = set(), []
    for tier in company.get("tiers", []) or ["C"]:
        for q in TIER_QUERIES.get(tier, []):
            if q not in seen:
                seen.add(q)
                out.append(q)
    out = out or ["software engineer"]
    out += [q for q in EARLY_QUERIES if q not in seen]
    if company.get("sector") == "finance":
        out += [q for q in FINANCE_QUERIES if q not in out]
    return out


def query_cap(company: dict, query: str) -> int:
    if company.get("sector") == "finance" and query in FINANCE_QUERIES:
        tier_queries = {q for t in company.get("tiers", []) for q in TIER_QUERIES.get(t, [])}
        if query not in tier_queries:
            return FINANCE_QUERY_CAP
    return QUERY_CAP


def _to_jobs(company: dict, postings: list[dict]) -> list[Job]:
    tenant, wd, site = company["tenant"], company["wd"], company["site"]
    # A second site of the same tenant needs its own source: a complete small site would otherwise close the main
    # board's reqs (store.close_missing_many matches by source prefix). Its name must not start with
    # "workday:<tenant>".
    src = company.get("source") or f"workday:{tenant}"
    out = []
    for p in postings:
        path = p.get("externalPath") or ""
        loc = p.get("locationsText")
        out.append(Job(
            company=company["name"],
            title=(p.get("title") or "").strip(),
            url=APPLY.format(tenant=tenant, wd=wd, site=site, path=path),
            source=src,
            platform="workday",
            location=loc,
            description="",   # the list endpoint has no JD; Phase 3 can fetch per-req
            posted_at=parse_posted_on(p.get("postedOn")),
            remote=bool(loc and "remote" in loc.lower()),
            tiers=company.get("tiers", []),
            variant=company.get("variant"),
            external_id=p.get("bulletFields", [None])[0] or path,
        ))
    return out


async def _post(client: httpx.AsyncClient, url: str, search: str, offset: int) -> dict:
    r = await client.post(url, json={
        "appliedFacets": {}, "limit": PAGE, "offset": offset, "searchText": search,
    })
    r.raise_for_status()
    return r.json()


class _HostLimit:
    """Requests in flight to one Workday data-center host, under a limit that
    halves when the host says 429/503 and rises by one after HOST_RAMP_EVERY
    clean answers in a row (additive increase, multiplicative decrease)."""

    def __init__(self, start: int | None = None, low: int | None = None,
                 high: int | None = None):
        # Read the module settings now, not at import, so a change to them
        # (or a test's monkeypatch) takes effect.
        self.limit = HOST_START if start is None else start
        self.low = HOST_MIN if low is None else low
        self.high = HOST_MAX if high is None else high
        self.in_flight = 0
        self.clean = 0
        self.throttles = 0
        self.quiet_until = 0.0       # no halving or climbing before this (monotonic)
        self._cond = asyncio.Condition()

    async def __aenter__(self):
        async with self._cond:
            await self._cond.wait_for(lambda: self.in_flight < self.limit)
            self.in_flight += 1

    async def __aexit__(self, *_exc):
        async with self._cond:
            self.in_flight -= 1
            self._cond.notify_all()

    async def answered(self, throttled: bool) -> None:
        """Requests already in flight when the first 429 lands come back as a
        burst of 429s; that burst halves the limit once, not once per answer."""
        now = time.monotonic()
        async with self._cond:
            if throttled:
                self.throttles += 1
                self.clean = 0
                if now >= self.quiet_until:
                    self.limit = max(self.low, self.limit // 2)
                    self.quiet_until = now + HOST_COOLDOWN
                return
            if now < self.quiet_until:
                return
            self.clean += 1
            if self.clean >= HOST_RAMP_EVERY and self.limit < self.high:
                self.limit += 1
                self.clean = 0
                self._cond.notify_all()


class _Gate:
    """The three request caps a page fetch waits on: this board's, its
    data-center host's, and the whole scan's."""

    def __init__(self, in_flight: asyncio.Semaphore, host: _HostLimit | None = None,
                 per_board: int = PER_BOARD):
        self.in_flight = in_flight
        self.host = host or _HostLimit()
        self.board = asyncio.Semaphore(per_board)


def _transient(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRY_STATUS
    return isinstance(exc, httpx.TransportError)


def _pause_for(exc: Exception, attempt: int) -> float:
    """Workday's own Retry-After when it sends one, else the next back-off."""
    if isinstance(exc, httpx.HTTPStatusError):
        try:
            return min(float(exc.response.headers.get("Retry-After", "")), RETRY_AFTER_MAX)
        except ValueError:
            pass
    return RETRY_PAUSES[attempt]


async def _request(client: httpx.AsyncClient, gate: _Gate, url: str, search: str,
                   offset: int) -> dict:
    """One page, tried up to three times on a timeout, a 429 or a 5xx, with a
    longer pause each time. The pause is taken outside both caps so it holds
    no slot. Every send waits for PACE first; a 429 pauses all of Workday (PACE.answered), and the next try waits for
    that pause instead of a short one of its own."""
    for attempt in range(len(RETRY_PAUSES) + 1):
        async with gate.board, gate.host, gate.in_flight:
            await PACE.take()
            try:
                page = await _post(client, url, search, offset)
            except Exception as exc:  # noqa: BLE001 - classified just below
                throttled = (isinstance(exc, httpx.HTTPStatusError)
                             and exc.response.status_code in THROTTLE_STATUS)
                if throttled:
                    await gate.host.answered(throttled=True)
                if throttled and exc.response.status_code == 429:     # the edge's limit; a 503 is one tenant's trouble
                    PACE.answered(True, retry_after_of(exc.response))
                if attempt == len(RETRY_PAUSES) or not _transient(exc):
                    raise
                pause = 0.0 if (throttled and exc.response.status_code == 429) else _pause_for(exc, attempt)
            else:
                await gate.host.answered(throttled=False)
                PACE.answered(False)
                return page
        if pause:
            await asyncio.sleep(pause)
    raise RuntimeError("unreachable")


async def _walk(client: httpx.AsyncClient, gate: _Gate, url: str, search: str, cap: int,
                first: dict | None = None) -> tuple[list[dict], bool]:
    """Every posting up to `cap`, and whether every page arrived.

    The first page gives the total, then the remaining pages are requested
    together (the gate keeps them to PER_BOARD at a time). `first` reuses a
    page 0 the caller already has instead of asking for it twice."""
    if first is None:
        first = await _request(client, gate, url, search, 0)
    total = int(first.get("total") or 0)
    pages = min((min(total, cap) + PAGE - 1) // PAGE, MAX_PAGES)

    async def page(i: int) -> tuple[list[dict], bool]:
        try:
            got = await _request(client, gate, url, search, i * PAGE)
        except Exception:      # noqa: BLE001 - keep whatever the other pages had
            return [], False
        return list(got.get("jobPostings") or []), True

    postings, complete = list(first.get("jobPostings") or []), True
    for got, ok in await asyncio.gather(*[page(i) for i in range(1, pages)]):
        postings.extend(got)
        complete = complete and ok
    return postings, complete


async def _fetch_one(client, sem, in_flight: asyncio.Semaphore, company: dict,
                     hosts: dict | None = None):
    """Returns (company, jobs, error, complete) - complete=False for a
    keyword-filtered view, which must not drive closed-req detection.
    `hosts` maps a data-center host (company["wd"]) to its shared limit."""
    url = API.format(tenant=company["tenant"], wd=company["wd"], site=company["site"])
    async with sem:
        if PACE.gave_up:
            return company, [], f"{LEFT} (Workday kept answering 429)", False
        if SCAN_BUDGET and PACE.sent >= SCAN_BUDGET:
            return company, [], f"{LEFT} (this scan's {SCAN_BUDGET} Workday requests are used)", False
        host = hosts.setdefault(company["wd"], _HostLimit()) if hosts is not None else None
        gate = _Gate(in_flight, host)
        try:
            probe = await _request(client, gate, url, "", 0)
        except WorkdayThrottled:
            return company, [], f"{LEFT} (Workday kept answering 429)", False
        except Exception as exc:  # noqa: BLE001
            return company, [], f"{type(exc).__name__}: {exc}", False

        total = int(probe.get("total") or 0)
        if total == 0:
            return company, [], "returned 0 postings (wrong site id, or ATS migration?)", False

        if total <= FULL_WALK_LIMIT:
            postings, every_page = await _walk(client, gate, url, "", FULL_WALK_LIMIT,
                                               first=probe)
            return company, _to_jobs(company, postings), None, every_page

        # Large board: query it instead of walking it. The queries run side by
        # side and are merged in queries_for() order, as when they ran in turn.
        seen, postings = set(), []
        walks = await asyncio.gather(
            *[_walk(client, gate, url, q, query_cap(company, q)) for q in queries_for(company)],
            return_exceptions=True)
        for walk in walks:
            if isinstance(walk, BaseException):
                continue          # one bad query must not lose the rest
            for p in walk[0]:
                key = p.get("externalPath")
                if key and key not in seen:
                    seen.add(key)
                    postings.append(p)
        return company, _to_jobs(company, postings), None, False


# Per host, after the last collect(): (limit it ended at, 429/503s seen).
LAST_HOSTS: dict[str, tuple[int, int]] = {}


async def collect_async(companies: list[dict]):
    sem = asyncio.Semaphore(CONCURRENCY)
    in_flight = asyncio.Semaphore(MAX_IN_FLIGHT)
    hosts: dict[str, _HostLimit] = {}
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) jobfinder/0.1",
    }
    async with httpx.AsyncClient(timeout=TIMEOUT, headers=headers,
                                 follow_redirects=True) as client:
        results = await asyncio.gather(*[_fetch_one(client, sem, in_flight, c, hosts)
                                         for c in companies])
    LAST_HOSTS.clear()
    LAST_HOSTS.update({wd: (h.limit, h.throttles) for wd, h in hosts.items()})
    return results


def collect(companies: list[dict]):
    """Returns (jobs, errors, counts, complete_sources)."""
    targets = [c for c in companies if c.get("platform") == "workday"]
    if not targets:
        return [], [], {}, set()

    jobs, errors, counts, complete = [], [], {}, set()
    if time.monotonic() >= PACE.resume_at:
        PACE.reset()                      # a new scan starts at the base rate unless a pause is still running
    left: dict[str, int] = {}
    for company, found, err, is_complete in asyncio.run(collect_async(targets)):
        # The same source the jobs carry (_to_jobs): a tenant's second site
        # must not report the main board's source as complete.
        src = company.get("source") or f"workday:{company['tenant']}"
        if err and err.startswith(LEFT):
            left[err] = left.get(err, 0) + 1
            continue
        if err:
            errors.append(f"{company['name']} ({src}): {err}")
            continue
        counts[src] = len(found)
        if is_complete:
            complete.add(src)
        jobs.extend(found)
    if PACE.throttles:
        errors.append(f"Workday: {PACE.throttles} answer(s) 429 in {PACE.pauses} pause(s) at {PACE.base:g}/s, "
                      f"after {PACE.sent} request(s)")
    for why, n in left.items():
        errors.append(f"Workday: {n} board(s) {why}; boards read longest ago go first")
    return jobs, errors, counts, complete


def stalest_first(companies: list[dict], store) -> list[dict]:
    """The registry's Workday boards in the order they were last read (never read first, then the one read longest ago),
    in the places the Workday boards held; every other board keeps its place. With SCAN_BUDGET and the give-up after
    429s, a board one scan could not reach is read first by the next, so every board is refreshed in turn."""
    try:
        seen = {src: ts for src, ts in store.db.execute(
            "SELECT source, MAX(last_seen) FROM jobs WHERE source LIKE 'workday%' GROUP BY source")}
    except Exception:  # noqa: BLE001 - no database, no order
        return companies
    wd = [c for c in companies if c.get("platform") == "workday"]
    order = iter(sorted(wd, key=lambda c: seen.get(c.get("source") or f"workday:{c.get('tenant')}") or 0))
    return [next(order) if c.get("platform") == "workday" else c for c in companies]
