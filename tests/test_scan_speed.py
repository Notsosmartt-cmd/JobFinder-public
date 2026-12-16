import asyncio
import json
import time
from types import SimpleNamespace

import httpx

from jobfinder import cli, tag
from jobfinder.collectors import workday
from jobfinder.normalize import Job
from jobfinder.score import rescore_all, rescore_ids
from jobfinder.store import Store


def _job(**kw):
    base = dict(company="Acme", title="Software Engineer I", url="https://a",
                source="greenhouse:acme", platform="greenhouse", location="Austin, TX")
    base.update(kw)
    return Job(**base)


# --- close_missing_many ----------------------------------------------------

def test_close_missing_many_closes_what_one_call_per_source_closed():
    rows = [_job(title="Gone A"), _job(title="Kept A"),
            _job(title="Gone B", source="ashby:beta"), _job(title="Kept B", source="ashby:beta"),
            _job(title="Other board", source="lever:gamma")]
    seen_again = [_job(title="Kept A"), _job(title="Kept B", source="ashby:beta")]

    one_by_one = Store(":memory:")
    one_by_one.upsert(rows, now=1000)
    one_by_one.upsert(seen_again, now=2000)
    n1 = sum(one_by_one.close_missing(src, run_start=1500)
             for src in ("greenhouse:acme", "ashby:beta"))

    one_pass = Store(":memory:")
    one_pass.upsert(rows, now=1000)
    one_pass.upsert(seen_again, now=2000)
    n2 = one_pass.close_missing_many(["greenhouse:acme", "ashby:beta"], run_start=1500)

    closed = lambda s: {r["title"] for r in s.db.execute(
        "SELECT title FROM jobs WHERE status='closed'")}
    assert n1 == n2 == 2
    assert closed(one_by_one) == closed(one_pass) == {"Gone A", "Gone B"}


def test_close_missing_many_matches_any_source_of_a_row_ignoring_case():
    s = Store(":memory:")
    # Same req from a tracker and from the board: the board answering closes it.
    s.upsert([_job(source="tracker:simplify", platform="tracker")], now=1000)
    s.upsert([_job(source="ashby:Merge Labs", platform="ashby")], now=1000)
    assert s.close_missing_many(["ashby:merge labs"], run_start=1500) == 1


def test_close_missing_many_leaves_applied_rows_and_handles_nothing():
    s = Store(":memory:")
    s.upsert([_job()], now=1000)
    s.db.execute("UPDATE jobs SET status='applied'")
    assert s.close_missing_many(["greenhouse:acme"], run_start=1500) == 0
    assert s.close_missing_many([], run_start=1500) == 0


# --- rescore_ids -----------------------------------------------------------

def test_rescore_ids_gives_the_same_score_as_a_full_pass():
    s = Store(":memory:")
    s.upsert([_job(title="Software Engineer I"), _job(title="Security Engineer Intern")],
             now=int(time.time()))
    now = int(time.time())
    rescore_all(s, now=now)
    full = {r["id"]: r["score"] for r in s.db.execute("SELECT id, score FROM jobs")}
    s.db.execute("UPDATE jobs SET score=-1")
    one = next(iter(full))
    assert rescore_ids(s, [one, one], now=now) == 1
    after = {r["id"]: r["score"] for r in s.db.execute("SELECT id, score FROM jobs")}
    assert after[one] == full[one]
    assert all(v == -1 for k, v in after.items() if k != one)   # nobody else touched


# --- tag_all only re-tags what changed --------------------------------------

def _taggable_store():
    s = Store(":memory:")
    s.upsert([_job(description="Requirements: Python, Linux, C++ and Kubernetes. "
                               "Experience with TLS and networking.")], now=1000)
    s.db.execute("UPDATE jobs SET score=0.9")
    return s


def test_tag_all_skips_unchanged_rows_and_retags_changed_ones():
    s = _taggable_store()
    assert tag.tag_all(s) == 1
    assert s.db.execute("SELECT tag_sig FROM jobs").fetchone()[0]
    assert tag.tag_all(s) == 0                       # nothing changed
    s.db.execute("UPDATE jobs SET description = description || ' Also Rust.'")
    assert tag.tag_all(s) == 1                       # the JD changed
    assert tag.tag_all(s, force=True) == 1           # `jobfinder tag` re-tags all


def test_tag_signature_follows_the_fact_base(monkeypatch):
    s = _taggable_store()
    tag.tag_all(s)
    monkeypatch.setattr(tag, "inputs_signature", lambda: "factbase edited")
    assert tag.tag_all(s) == 1


# --- Workday: pages fetched together ---------------------------------------

def _workday_board(total: int, fail: dict | None = None):
    """A fake board of `total` postings. fail maps offset -> list of status
    codes to answer before succeeding."""
    fail = {k: list(v) for k, v in (fail or {}).items()}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        off = body["offset"]
        calls.append(off)
        if fail.get(off):
            return httpx.Response(fail[off].pop(0))
        page = [{"title": f"Job {i}", "externalPath": f"/job/{i}"}
                for i in range(off, min(off + workday.PAGE, total))]
        return httpx.Response(200, json={"total": total if off == 0 else 0,
                                         "jobPostings": page})
    return handler, calls


def _fetch(handler, company=None):
    company = company or {"name": "Acme", "tenant": "acme", "wd": "wd1", "site": "Ext",
                          "tiers": ["C"]}

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await workday._fetch_one(client, asyncio.Semaphore(1),
                                            asyncio.Semaphore(4), company)
    return asyncio.run(go())


def test_workday_walks_every_page_once(monkeypatch):
    handler, calls = _workday_board(95)
    _company, jobs, err, complete = _fetch(handler)
    assert err is None and complete
    assert len(jobs) == 95
    assert sorted(calls) == [0, 20, 40, 60, 80]     # page 0 is not asked for twice


def test_workday_rides_out_two_429s(monkeypatch):
    monkeypatch.setattr(workday, "RETRY_PAUSES", (0, 0))
    handler, _ = _workday_board(45, fail={0: [429, 429], 20: [429]})
    _company, jobs, err, complete = _fetch(handler)
    assert err is None and len(jobs) == 45 and complete


def test_workday_honours_retry_after_up_to_a_cap():
    exc = httpx.HTTPStatusError("429", request=httpx.Request("POST", "https://x"),
                                response=httpx.Response(429, headers={"Retry-After": "3"}))
    assert workday._pause_for(exc, 0) == 3.0
    exc.response.headers["Retry-After"] = "600"
    assert workday._pause_for(exc, 0) == workday.RETRY_AFTER_MAX
    exc.response.headers["Retry-After"] = "Wed, 21 Oct 2026 07:28:00 GMT"
    assert workday._pause_for(exc, 1) == workday.RETRY_PAUSES[1]


def test_workday_board_with_a_lost_page_is_not_complete(monkeypatch):
    # A missing page would read as closed reqs if the board counted as whole.
    monkeypatch.setattr(workday, "RETRY_PAUSES", (0, 0))
    handler, _ = _workday_board(45, fail={20: [503, 503, 503]})
    _company, jobs, err, complete = _fetch(handler)
    assert err is None and not complete
    assert len(jobs) == 25


def test_workday_large_board_merges_queries_in_order(monkeypatch):
    monkeypatch.setattr(workday, "FULL_WALK_LIMIT", 10)
    handler, _ = _workday_board(30)
    _company, jobs, err, complete = _fetch(handler)
    assert err is None and not complete               # keyword view: never complete
    assert len(jobs) == 30                            # deduped across the queries


# --- collectors side by side -----------------------------------------------

def test_collectors_run_together_but_merge_in_the_old_order(monkeypatch):
    def fake(name, delay, n_complete=False):
        def collect(*_a, **_kw):
            time.sleep(delay)
            jobs = [_job(title=name, source=f"{name}:x")]
            counts = {f"{name}:x": 1}
            if n_complete:
                return jobs, [], counts, set(counts)
            return jobs, [], counts
        return collect

    # The first collector is the slowest: finishing order is the reverse of
    # the merge order.
    monkeypatch.setattr(cli.ats, "collect", fake("ats", 0.3))
    monkeypatch.setattr(cli.workday, "collect", fake("workday", 0.2, n_complete=True))
    monkeypatch.setattr(cli.extra, "collect", fake("extra", 0.1, n_complete=True))
    monkeypatch.setattr(cli.trackers, "collect", fake("trackers", 0.0))
    monkeypatch.setattr(cli.yc, "collect", fake("yc", 0.0))
    monkeypatch.setattr(cli.feeds, "collect", fake("feeds", 0.0))
    monkeypatch.setattr(cli.config, "companies", lambda *a, **k: [])
    monkeypatch.setattr(cli.config, "load", lambda *a, **k: {"feeds": []})
    args = SimpleNamespace(no_trackers=False, no_yc=False, no_feeds=False, jobspy=False)

    t = time.perf_counter()
    jobs, errors, counts, complete = cli._collect_all(args, [])
    took = time.perf_counter() - t

    assert [j.title for j in jobs] == ["ats", "workday", "extra", "trackers", "yc", "feeds"]
    assert complete == {"ats:x", "workday:x", "extra:x"}   # trackers/yc/feeds never
    assert errors == [] and len(counts) == 6
    assert took < 0.55                                  # 0.6 s if run in turn


# --- rescore_all keeps unchanged rows' base ---------------------------------

def test_cached_rescore_equals_a_full_recompute_and_follows_changes():
    from jobfinder import score
    s = Store(":memory:")
    now = int(time.time())
    s.upsert([_job(title="Software Engineer I"), _job(title="Security Engineer Intern"),
              _job(title="Senior Staff Engineer", description="10+ years required")],
             now=now - 3 * 86400)
    snap = lambda: {r["id"]: (r["score"], r["variant"], r["knockouts"])
                    for r in s.db.execute("SELECT * FROM jobs")}
    rescore_all(s, now=now)
    first = snap()
    rescore_all(s, now=now)                       # every row from its stored base
    assert snap() == first
    rescore_all(s, now=now, force=True)
    assert snap() == first

    # The clock alone: day 3 -> day 9 drops freshness without recomputing.
    calls = []
    real = score.score_parts
    try:
        score.score_parts = lambda *a, **k: calls.append(1) or real(*a, **k)
        rescore_all(s, now=now + 6 * 86400)
        assert calls == []
        assert all(v[0] <= first[k][0] for k, v in snap().items())
        # A changed JD is recomputed.
        s.db.execute("UPDATE jobs SET description='Must hold an active TS/SCI clearance' "
                     "WHERE title='Software Engineer I'")
        rescore_all(s, now=now + 6 * 86400)
        assert len(calls) == 1
    finally:
        score.score_parts = real


def test_scoring_rules_change_recomputes_every_row(monkeypatch):
    from jobfinder import score
    s = Store(":memory:")
    s.upsert([_job(), _job(title="Data Engineer I")], now=int(time.time()))
    rescore_all(s)
    calls = []
    real = score.score_parts
    monkeypatch.setattr(score, "score_parts", lambda *a, **k: calls.append(1) or real(*a, **k))
    monkeypatch.setattr(score, "inputs_signature", lambda: "tier weights edited")
    rescore_all(s)
    assert len(calls) == 2


# --- stale postings ---------------------------------------------------------

DAY = 86400


def _stale_store(now):
    s = Store(":memory:")
    wd = "https://acme.wd1.myworkdayjobs.com/en-US/Ext/job/Austin/SWE_R1"
    s.upsert([
        _job(title="Quiet Workday", url=wd, source="workday:acme", platform="workday"),
        _job(title="Quiet LinkedIn", url="https://www.linkedin.com/jobs/view/1/",
             source="linkedin:alerts", platform="linkedin_alert"),
        _job(title="Applied Quiet", url="https://www.linkedin.com/jobs/view/2/",
             source="linkedin:alerts", platform="linkedin_alert"),
        _job(title="Recent", url="https://job-boards.greenhouse.io/acme/jobs/123"),
    ], now=now - 50 * DAY)
    s.upsert([_job(title="Recent", url="https://job-boards.greenhouse.io/acme/jobs/123")],
             now=now - 1 * DAY)
    s.db.execute("UPDATE jobs SET applied_at=1, status='applied' WHERE title='Applied Quiet'")
    return s


def test_stale_candidates_are_untouched_quiet_and_checkable():
    from jobfinder import stale
    now = int(time.time())
    s = _stale_store(now)
    rows = stale.candidates(s, now)
    titles = {s.db.execute("SELECT title FROM jobs WHERE id=?", (jid,)).fetchone()[0]
              for jid, _ in rows}
    assert titles == {"Quiet Workday"}     # LinkedIn has no site to ask; Recent was seen


def test_stale_apply_closes_gone_and_protects_live_from_the_window():
    from jobfinder import stale
    now = int(time.time())
    s = _stale_store(now)
    (wd_id, _), = stale.candidates(s, now)
    assert stale.apply(s, {wd_id: stale.LIVE}, run_start=now, now=now) == (0, 1, 0)
    assert stale.close_by_window(s, now) == 1
    status = dict(s.db.execute("SELECT title, status FROM jobs"))
    assert status == {"Quiet Workday": "new", "Quiet LinkedIn": "closed",
                      "Applied Quiet": "applied", "Recent": "new"}
    # Asked again later and gone: closed. Seen again by a scan: reopened.
    assert tuple(stale.apply(s, {wd_id: stale.GONE}, run_start=now + 15 * DAY, now=now + 15 * DAY)) == (0, 0, 0)
    assert tuple(stale.apply(s, {wd_id: stale.GONE}, run_start=now + 15 * DAY,
                             now=now + 15 * DAY + 7 * 3600)) == (1, 0, 0)
    s.upsert([_job(title="Quiet Workday",
                   url="https://acme.wd1.myworkdayjobs.com/en-US/Ext/job/Austin/SWE_R1",
                   source="workday:acme", platform="workday")], now=now + 16 * DAY)
    assert dict(s.db.execute("SELECT title, status FROM jobs"))["Quiet Workday"] == "new"


def test_stale_apply_skips_a_posting_the_scan_found_again():
    from jobfinder import stale
    now = int(time.time())
    s = _stale_store(now)
    (wd_id, _), = stale.candidates(s, now)
    s.db.execute("UPDATE jobs SET last_seen=? WHERE id=?", (now + 60, wd_id))
    assert stale.apply(s, {wd_id: stale.GONE}, run_start=now) == (0, 0, 0)


def test_stale_check_reads_each_sites_answer(monkeypatch):
    from jobfinder import stale
    ashby_id = "0f6d2b3e-1111-2222-3333-444455556666"

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "myworkdayjobs" in u:
            return httpx.Response(403 if "Gone" in u else 200, json={})
        if "boards-api.greenhouse.io" in u:
            return httpx.Response(404 if u.endswith("/2") else 200, json={})
        if "api.lever.co" in u:
            return httpx.Response(500)
        if "api.ashbyhq.com" in u:
            return httpx.Response(200, json={"jobs": [{"id": ashby_id.upper()}]})
        return httpx.Response(418)

    monkeypatch.setattr(stale, "RETRY_PAUSE", 0)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(stale.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler)))
    rows = [("w1", "https://acme.wd1.myworkdayjobs.com/en-US/Ext/job/X/Live_R1"),
            ("w2", "https://acme.wd1.myworkdayjobs.com/en-US/Ext/job/X/Gone_R2"),
            ("g1", "https://job-boards.greenhouse.io/acme/jobs/1"),
            ("g2", "https://job-boards.greenhouse.io/acme/jobs/2"),
            ("l1", "https://jobs.lever.co/acme/" + ashby_id),
            ("a1", "https://jobs.ashbyhq.com/acme/" + ashby_id),
            ("a2", "https://jobs.ashbyhq.com/acme/" + ashby_id.replace("6666", "7777"))]
    assert stale.check(rows) == {"w1": "live", "w2": "gone", "g1": "live", "g2": "gone",
                                 "l1": "unknown", "a1": "live", "a2": "gone"}


def test_stale_check_asks_again_after_a_429(monkeypatch):
    from jobfinder import stale
    monkeypatch.setattr(stale, "RETRY_PAUSE", 0)
    answers = [429, 403]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(answers.pop(0) if answers else 500)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(stale.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler)))
    url = "https://acme.wd1.myworkdayjobs.com/en-US/Ext/job/X/Gone_R2"
    assert stale.check([("w", url)]) == {"w": "gone"}


# --- Workday: per-host adaptive limit ---------------------------------------

def test_host_limit_halves_on_throttle_and_ramps_back(monkeypatch):
    monkeypatch.setattr(workday, "HOST_RAMP_EVERY", 3)
    monkeypatch.setattr(workday, "HOST_COOLDOWN", 0)

    async def go():
        h = workday._HostLimit(start=8, low=2, high=10)
        await h.answered(throttled=True)
        assert h.limit == 4
        await h.answered(throttled=True)
        await h.answered(throttled=True)
        assert h.limit == 2                      # never below the floor
        for _ in range(3):
            await h.answered(throttled=False)
        assert h.limit == 3                      # +1 after a clean run
        for _ in range(100):
            await h.answered(throttled=False)
        assert h.limit == 10 and h.throttles == 3   # never above the ceiling
    asyncio.run(go())


def test_one_host_never_has_more_in_flight_than_its_limit(monkeypatch):
    monkeypatch.setattr(workday, "HOST_START", 3)
    monkeypatch.setattr(workday, "HOST_MAX", 3)
    peak = {"now": 0, "max": 0}

    async def slow_post(client, url, search, offset):
        peak["now"] += 1
        peak["max"] = max(peak["max"], peak["now"])
        await asyncio.sleep(0.01)
        peak["now"] -= 1
        return {"total": 100 if offset == 0 else 0,
                "jobPostings": [{"title": f"J{offset}-{i}", "externalPath": f"/j/{offset}/{i}"}
                                for i in range(workday.PAGE)]}
    monkeypatch.setattr(workday, "_post", slow_post)
    boards = [{"name": f"B{i}", "tenant": f"t{i}", "wd": "wd5", "site": "S", "tiers": ["C"]}
              for i in range(4)]
    results = asyncio.run(workday.collect_async(boards))
    assert peak["max"] == 3                       # 4 boards x 6 pages wanted, host allows 3
    assert all(r[2] is None and len(r[1]) == 100 for r in results)
    assert workday.LAST_HOSTS == {"wd5": (3, 0)}


def test_a_429_lowers_that_hosts_limit_only(monkeypatch):
    monkeypatch.setattr(workday, "RETRY_PAUSES", (0, 0))
    calls = {"n": 0}

    async def post(client, url, search, offset):
        calls["n"] += 1
        if "t0." in url and calls["n"] <= 2:
            req = httpx.Request("POST", url)
            raise httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))
        return {"total": 20, "jobPostings": [{"title": "J", "externalPath": "/j"}]}
    monkeypatch.setattr(workday, "_post", post)
    boards = [{"name": "A", "tenant": "t0", "wd": "wd5", "site": "S", "tiers": ["C"]},
              {"name": "B", "tenant": "t1", "wd": "wd1", "site": "S", "tiers": ["C"]}]
    results = asyncio.run(workday.collect_async(boards))
    assert all(r[2] is None for r in results)        # both boards still collected
    assert workday.LAST_HOSTS["wd5"][1] >= 1         # wd5 saw the 429 ...
    assert workday.LAST_HOSTS["wd1"] == (workday.HOST_START, 0)   # ... wd1 did not care


# --- scoring on several cores ----------------------------------------------

def test_parallel_scoring_matches_one_core(monkeypatch):
    from jobfinder import score
    s = Store(":memory:")
    now = int(time.time())
    titles = ["Software Engineer I", "Security Engineer Intern", "Senior Staff Engineer",
              "Data Engineering Intern", "Account Executive", "SRE New Grad"]
    s.upsert([_job(title=f"{t} {i}", description="Python and Linux. 2+ years.")
              for i in range(30) for t in titles], now=now)
    snap = lambda: {r["id"]: (r["score"], r["variant"], r["knockouts"], r["score_base"])
                    for r in s.db.execute("SELECT * FROM jobs")}
    monkeypatch.setattr(score, "PARALLEL_MIN_ROWS", 10**9)
    rescore_all(s, now=now, force=True)
    one_core = snap()
    monkeypatch.setattr(score, "PARALLEL_MIN_ROWS", 10)
    monkeypatch.setattr(score, "MAX_WORKERS", 2)
    s.db.execute("UPDATE jobs SET score=NULL, score_base=NULL, score_sig=NULL")
    rescore_all(s, now=now, force=True)
    assert snap() == one_core


# --- mail beside the collectors ----------------------------------------------

def test_mail_scan_alone_uses_its_own_connection(monkeypatch, tmp_path):
    seen = {}

    def fake_poll_mail(store, errors):
        seen["path"] = store.path
        errors.append("Mail skipped: test")
        return "  mail note"
    monkeypatch.setattr(cli, "_poll_mail", fake_poll_mail)
    db = str(tmp_path / "j.db")
    Store(db).db.close()
    assert cli._poll_mail_alone(db) == ("  mail note", ["Mail skipped: test"])
    assert seen["path"] == db


def test_a_burst_of_429s_halves_once_and_holds(monkeypatch):
    monkeypatch.setattr(workday, "HOST_RAMP_EVERY", 1)
    monkeypatch.setattr(workday, "HOST_COOLDOWN", 60)

    async def go():
        h = workday._HostLimit(start=8, low=2, high=8)
        for _ in range(5):
            await h.answered(throttled=True)
        assert h.limit == 4 and h.throttles == 5      # one halving for the burst
        for _ in range(10):
            await h.answered(throttled=False)
        assert h.limit == 4                            # no climbing in the cooldown
    asyncio.run(go())


def test_other_ats_board_gets_one_retry_after_a_429(monkeypatch):
    from jobfinder.collectors import extra
    monkeypatch.setattr(extra, "RETRY_PAUSE", 0)
    calls = []

    async def handler(client, company):
        calls.append(1)
        if len(calls) == 1:
            req = httpx.Request("GET", "https://explore.jobs.netflix.net/api")
            raise httpx.HTTPStatusError("429", request=req, response=httpx.Response(429, request=req))
        return [_job(company="Netflix", source="eightfold:netflix")], True
    monkeypatch.setitem(extra.HANDLERS, "eightfold", handler)

    async def go():
        return await extra._one(None, asyncio.Semaphore(1), {"name": "Netflix", "platform": "eightfold"})
    company, jobs, err, complete = asyncio.run(go())
    assert err is None and len(jobs) == 1 and complete and len(calls) == 2
