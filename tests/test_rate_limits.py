"""Pacing against shared hosts: boards that share one host are read in its lane, and a throttle is waited out instead
of losing the board. No test reaches a real site."""
import asyncio

import httpx
import pytest

from jobfinder.collectors import extra


def _throttle(status=429, retry_after=None):
    req = httpx.Request("GET", "https://recruiting.paylocity.com/x")
    headers = {"Retry-After": retry_after} if retry_after else {}
    return httpx.HTTPStatusError("throttled", request=req, response=httpx.Response(status, headers=headers, request=req))


@pytest.fixture
def fast(monkeypatch):
    monkeypatch.setattr(extra, "SHARED_HOST_LANES", {"paylocity": (1, 0.02), "workable": (2, 0.0)})
    monkeypatch.setattr(extra, "THROTTLED_PAUSES", (0.01, 0.01, 0.01))
    monkeypatch.setattr(extra, "RETRY_PAUSE", 0.01)


def test_boards_on_a_shared_host_are_read_one_at_a_time_with_a_gap(fast, monkeypatch):
    live, peak, starts = {"n": 0}, {"n": 0}, []

    async def handler(client, company):
        starts.append(asyncio.get_running_loop().time())
        live["n"] += 1
        peak["n"] = max(peak["n"], live["n"])
        await asyncio.sleep(0.01)
        live["n"] -= 1
        return [object()], True
    monkeypatch.setitem(extra.HANDLERS, "paylocity", handler)
    boards = [{"name": f"P{i}", "platform": "paylocity", "guid": str(i)} for i in range(5)]
    results = asyncio.run(extra._run(boards))
    assert all(err is None for _c, _j, err, _done in results)
    assert peak["n"] == 1
    assert all(b - a >= 0.019 for a, b in zip(starts, starts[1:]))


def test_a_throttled_lane_board_is_tried_again_and_kept(fast, monkeypatch):
    calls = {"n": 0}

    async def handler(client, company):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise _throttle()
        return [object()], True
    monkeypatch.setitem(extra.HANDLERS, "paylocity", handler)
    [(_c, jobs, err, _done)] = asyncio.run(extra._run([{"name": "P", "platform": "paylocity", "guid": "g"}]))
    assert err is None and len(jobs) == 1 and calls["n"] == 3


def test_a_board_off_the_lanes_keeps_its_single_retry(fast, monkeypatch):
    calls = {"n": 0}

    async def handler(client, company):
        calls["n"] += 1
        raise _throttle()
    monkeypatch.setitem(extra.HANDLERS, "pinpoint", handler)
    [(_c, _j, err, _done)] = asyncio.run(extra._run([{"name": "N", "platform": "pinpoint", "host": "x"}]))
    assert "429" in err or "throttled" in err
    assert calls["n"] == 2


def test_retry_after_is_honoured_up_to_a_minute():
    assert extra._pause(_throttle(retry_after="7"), 0, True) == 7.0
    assert extra._pause(_throttle(retry_after="600"), 0, True) == extra.RETRY_AFTER_MAX
    assert extra._pause(_throttle(), 1, True) == extra.THROTTLED_PAUSES[1]
    assert extra._pause(_throttle(status=502), 0, True) == extra.RETRY_PAUSE


# --- Workday: one pace for every request ---

from jobfinder.collectors import workday  # noqa: E402


def test_a_429_pauses_every_workday_request_once_and_halves_the_rate(monkeypatch):
    monkeypatch.setattr(workday, "THROTTLE_PAUSE", 30.0)
    monkeypatch.setattr(workday, "THROTTLE_PAUSE_MAX", 300.0)
    monkeypatch.setattr(workday, "BREAKER_AFTER", 3)
    pace = workday.Pace(rate=4.0, burst=2)
    assert pace._reserve() == 0 and pace._reserve() == 0      # the burst
    assert pace._reserve() > 0                                  # then the rate
    pace.answered(True)
    pace.answered(True)                                         # the same burst: still one pause
    assert pace.pauses == 1 and pace.throttles == 2 and pace.rate == 2.0
    assert 29.0 < pace._reserve() <= 30.0                        # nobody sends until the pause ends


def test_after_too_many_pauses_the_rest_of_the_scan_gives_up(monkeypatch):
    monkeypatch.setattr(workday, "THROTTLE_PAUSE", 0.0)
    monkeypatch.setattr(workday, "BREAKER_AFTER", 2)
    pace = workday.Pace(rate=100.0, burst=10)
    pace.answered(True)
    pace.answered(True)
    with pytest.raises(workday.WorkdayThrottled):
        pace._reserve()
    assert pace.gave_up


def test_the_pace_is_shared_by_threads(monkeypatch):
    import threading
    import time
    pace = workday.Pace(rate=50.0, burst=1)
    stamps, lock = [], threading.Lock()

    def worker():
        for _ in range(5):
            pace.take_blocking()
            with lock:
                stamps.append(time.monotonic())
    threads = [threading.Thread(target=worker) for _ in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stamps.sort()
    assert len(stamps) == 15 and stamps[-1] - stamps[0] >= 14 / 50.0 * 0.9   # 15 sends at 50/s take ~0.28 s


def test_boards_past_the_budget_are_left_for_the_next_scan_in_one_line(monkeypatch):
    monkeypatch.setattr(workday, "SCAN_BUDGET", 2)

    def handler(request):
        import json as _json
        off = _json.loads(request.content)["offset"]
        return httpx.Response(200, json={"total": 5 if off == 0 else 0,
                                         "jobPostings": [{"title": "Job", "externalPath": f"/job/{request.url.host}"}]})
    companies = [{"name": f"C{i}", "tenant": f"t{i}", "wd": "wd1", "site": "S", "platform": "workday", "tiers": ["C"]}
                 for i in range(5)]
    real = httpx.AsyncClient
    monkeypatch.setattr(workday.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    monkeypatch.setattr(workday, "CONCURRENCY", 1)
    jobs, errors, counts, complete = workday.collect(companies)
    assert len(counts) == 2
    assert errors == ["Workday: 3 board(s) left for the next scan (this scan's 2 Workday requests are used); "
                      "boards read longest ago go first"]


def test_workday_boards_are_read_stalest_first(tmp_path):
    from jobfinder.normalize import Job
    from jobfinder.store import Store
    store = Store(tmp_path / "jobs.db")
    store.upsert([Job("A", "x", "https://a.wd1.myworkdayjobs.com/en-US/S/job/1", "workday:a", "workday")], now=300)
    store.upsert([Job("B", "x", "https://b.wd1.myworkdayjobs.com/en-US/S/job/1", "workday:b", "workday")], now=100)
    companies = [{"name": "G", "platform": "greenhouse", "slug": "g"},
                 {"name": "A", "platform": "workday", "tenant": "a"},
                 {"name": "B", "platform": "workday", "tenant": "b"},
                 {"name": "N", "platform": "workday", "tenant": "never"}]
    out = workday.stalest_first(companies, store)
    assert [c["name"] for c in out] == ["G", "N", "B", "A"]


def test_a_give_up_lasts_its_hold_and_then_the_pace_tries_again(monkeypatch):
    monkeypatch.setattr(workday, "THROTTLE_PAUSE", 0.0)
    monkeypatch.setattr(workday, "BREAKER_AFTER", 2)
    monkeypatch.setattr(workday, "BREAKER_HOLD", 60.0)
    pace = workday.Pace(rate=100.0, burst=10)
    pace.answered(True)
    pace.answered(True)
    with pytest.raises(workday.WorkdayThrottled):
        pace._reserve()
    pace.gave_up_at -= 61.0                                     # the hold has passed
    assert pace._reserve() < 1.0 and not pace.gave_up and pace.rate == 25.0   # no give-up: a short wait for a token
