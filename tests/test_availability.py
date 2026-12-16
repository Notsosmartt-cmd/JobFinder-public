"""Is a posting still open?"""
import json
import time

import httpx
import pytest

from jobfinder import availability, focus, stale
from jobfinder.filler import run
from jobfinder.normalize import Job
from jobfinder.store import Store

NOW = int(time.time())
DAY = 86400
HOUR = 3600


def _client_for(monkeypatch, handler):
    monkeypatch.setattr(stale, "RETRY_PAUSE", 0)
    real = httpx.AsyncClient
    monkeypatch.setattr(stale.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))


ICIMS_LIVE = "https://careers-sas.icims.com/jobs/42786/job?mobile=true&needsRedirect=false"
ICIMS_GONE = "https://careers-sas.icims.com/jobs/42797/job?mobile=true&needsRedirect=false"
SMARTR = "https://jobs.smartrecruiters.com/Acme1/743999657685960-engineer"
ORACLE = "https://efds.fa.em5.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/74340"
JIBE = "https://careers.sig.com/jobs/11555?lang=en-us"
AMAZON = "https://www.amazon.jobs/en/jobs/10608155/some-title"
STARTUP = "https://www.workatastartup.com/jobs/123569"
SF = "https://jobs.l3harris.com/job/Palm-Bay-Security-Support-FL-32905/1452019900/"


def test_every_probed_site_is_checkable_and_an_unknown_site_is_not():
    for url in (ICIMS_LIVE, SMARTR, ORACLE, JIBE, AMAZON, STARTUP, SF):
        assert stale.checkable(url), url
    for url in ("https://www.linkedin.com/jobs/view/1/", "https://ats.rippling.com/x/jobs/abc", "https://example.com/careers/4"):
        assert not stale.checkable(url), url


def test_each_site_family_says_gone_only_when_its_own_site_does(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "icims.com/jobs/42797" in u:
            return httpx.Response(410, text="<title>Job Listings at SAS no longer open</title>")
        if "icims.com/jobs/42786" in u:
            return httpx.Response(200, text="<title>Summer 2027 - Data Scientist Intern | Careers</title>")
        if "icims.com/jobs/1" in u:                                   # a 200 that says so in its title
            return httpx.Response(200, text="<title>Job Listings no longer open</title>")
        if "icims.com/jobs/2" in u:
            return httpx.Response(403)
        if "api.smartrecruiters.com" in u:
            return httpx.Response(200 if "743999657685960" in u else 404, json={})
        if "recruitingCEJobRequisitionDetails" in u:
            from urllib.parse import unquote
            return httpx.Response(200, json={"items": [{"Id": 1}] if 'Id="74340"' in unquote(u) else []})
        if "careers.sig.com/jobs/" in u:
            return httpx.Response(200 if "/11555" in u else 404, text="<title>x</title>")
        if "amazon.jobs/en/jobs/" in u:
            return httpx.Response(200 if "10608155" in u else 404, text="<title>Amazon job</title>")
        if "workatastartup.com/jobs/" in u:
            return httpx.Response(200 if "123569" in u else 404, text="<title>x</title>")
        if "jobs.l3harris.com" in u:
            return httpx.Response(200, text="<title>Security Support Job Details | L3HHCM</title>" if "1452019900" in u
                                  else "<title>Working at L3Harris Technologies</title>")
        return httpx.Response(418)

    _client_for(monkeypatch, handler)
    rows = [("live", ICIMS_LIVE), ("gone", ICIMS_GONE),
            ("title", "https://careers-x.icims.com/jobs/1/job"), ("blocked", "https://careers-x.icims.com/jobs/2/job"),
            ("sr", SMARTR), ("sr404", SMARTR.replace("743999657685960", "111111")),
            ("or", ORACLE), ("or0", ORACLE.replace("74340", "1")),
            ("jb", JIBE), ("jb404", JIBE.replace("11555", "999")),
            ("am", AMAZON), ("am404", AMAZON.replace("10608155", "1")),
            ("st", STARTUP), ("st404", STARTUP.replace("123569", "1")),
            ("sf", SF), ("sf404", SF.replace("1452019900", "1452019901"))]
    got = stale.check(rows)
    assert got == {"live": "live", "gone": "gone", "title": "gone", "blocked": "unknown", "sr": "live", "sr404": "gone",
                   "or": "live", "or0": "gone", "jb": "live", "jb404": "gone", "am": "live", "am404": "gone",
                   "st": "live", "st404": "gone", "sf": "live", "sf404": "gone"}


def test_a_block_a_rate_limit_or_a_server_error_is_never_gone(monkeypatch):
    for code in (403, 429, 500, 503, 401, 302):
        _client_for(monkeypatch, lambda request, c=code: httpx.Response(c))
        assert stale.check([("a", ICIMS_GONE), ("b", SMARTR), ("c", AMAZON), ("d", JIBE)]) == {
            "a": "unknown", "b": "unknown", "c": "unknown", "d": "unknown"}, code


def test_oracle_with_no_items_field_or_bad_json_is_unknown(monkeypatch):
    _client_for(monkeypatch, lambda request: httpx.Response(200, text="not json"))
    assert stale.check([("o", ORACLE)]) == {"o": "unknown"}
    _client_for(monkeypatch, lambda request: httpx.Response(200, json={"count": 0}))
    assert stale.check([("o", ORACLE)]) == {"o": "unknown"}


# --- the two-strike close ----------------------------------------------------

def _gh(**kw):
    base = dict(company="Acme", title="Software Engineer I", url="https://job-boards.greenhouse.io/acme/jobs/1",
                source="tracker:simplify", platform="tracker", location="Austin, TX")
    base.update(kw)
    return Job(**base)


def _row(s, jid):
    return s.db.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()


@pytest.fixture()
def one():
    s = Store(":memory:")
    s.set_meta("seeded_at", NOW - 90 * DAY)
    s.upsert([_gh()], now=NOW - 30 * DAY)
    jid = s.db.execute("SELECT id FROM jobs").fetchone()[0]
    return s, jid


def test_one_gone_answer_marks_a_posting_suspect_and_leaves_it_open(one):
    s, jid = one
    res = stale.apply(s, {jid: (stale.GONE, "greenhouse 404")}, run_start=NOW, now=NOW)
    assert tuple(res) == (0, 0, 0) and res.suspect == 1
    row = _row(s, jid)
    assert (row["status"], row["gone_checks"], row["gone_at"], row["check_note"]) == ("new", 1, None, "greenhouse 404")


def test_a_second_gone_answer_too_soon_does_not_close_it(one):
    s, jid = one
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    res = stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW + HOUR)
    assert tuple(res) == (0, 0, 0) and res.suspect == 1
    assert _row(s, jid)["status"] == "new" and _row(s, jid)["gone_first_at"] == NOW


def test_a_second_gone_answer_six_hours_later_closes_it(one):
    s, jid = one
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    res = stale.apply(s, {jid: (stale.GONE, "greenhouse 404")}, run_start=NOW, now=NOW + 6 * HOUR + 5)
    assert tuple(res) == (1, 0, 0)
    row = _row(s, jid)
    assert (row["status"], row["gone_checks"], row["check_note"]) == ("closed", 2, "greenhouse 404")
    assert row["gone_at"] == NOW + 6 * HOUR + 5


def test_a_live_answer_between_two_gone_answers_clears_the_strike(one):
    s, jid = one
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    stale.apply(s, {jid: stale.LIVE}, run_start=NOW, now=NOW + HOUR)
    row = _row(s, jid)
    assert (row["gone_checks"], row["gone_first_at"], row["verified_at"]) == (0, None, NOW + HOUR)
    res = stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW + 8 * HOUR)
    assert tuple(res) == (0, 0, 0) and _row(s, jid)["status"] == "new"      # a first strike again, not a closure


def test_an_unknown_answer_changes_nothing(one):
    s, jid = one
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    stale.apply(s, {jid: stale.UNKNOWN}, run_start=NOW, now=NOW + 7 * HOUR)
    row = _row(s, jid)
    assert (row["status"], row["gone_checks"], row["gone_first_at"]) == ("new", 1, NOW)


def test_a_live_answer_reopens_a_posting_a_check_closed_but_not_one_the_board_closed(one):
    s, jid = one
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW + 7 * HOUR)
    assert _row(s, jid)["status"] == "closed"
    stale.apply(s, {jid: stale.LIVE}, run_start=NOW, now=NOW + 8 * HOUR)
    row = _row(s, jid)
    assert (row["status"], row["gone_at"], row["check_note"], row["gone_checks"]) == ("new", None, None, 0)
    # A posting the board stopped listing carries no check note: the site's live answer does not reopen it.
    s.db.execute("UPDATE jobs SET status='closed', gone_at=? WHERE id=?", (NOW, jid))
    s.db.commit()
    stale.apply(s, {jid: stale.LIVE}, run_start=NOW, now=NOW + 9 * HOUR)
    assert _row(s, jid)["status"] == "closed"


def test_what_the_owner_acted_on_is_never_struck_or_closed(one):
    s, jid = one
    s.db.execute("UPDATE jobs SET status='applied', applied_at=1 WHERE id=?", (jid,))
    s.db.commit()
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW + 7 * HOUR)
    row = _row(s, jid)
    assert (row["status"], row["gone_checks"]) == ("applied", 0)


def test_a_board_that_listed_it_after_the_check_started_wins(one):
    s, jid = one
    s.db.execute("UPDATE jobs SET sources=?, last_seen=? WHERE id=?",
                 (json.dumps(["greenhouse:acme"]), NOW + 60, jid))
    s.db.commit()
    stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW)
    assert _row(s, jid)["gone_checks"] == 0


# --- the spike guard ----------------------------------------------------------

def test_a_run_of_gone_answers_is_believed_when_a_posting_the_site_called_live_is_still_up(monkeypatch):
    # greenhouse: boards-api.greenhouse.io/v1/boards/acme/jobs/<id>; odd ids 404 (6 of 12 = 50%), id 100 is the control.
    _client_for(monkeypatch, lambda request: httpx.Response(
        404 if int(str(request.url).rsplit("/", 1)[-1]) % 2 and not str(request.url).endswith("/101") else 200, json={}))
    rows = [(f"j{i}", f"https://job-boards.greenhouse.io/acme/jobs/{i}") for i in range(1, 13)]
    control = lambda host: [("c", "https://job-boards.greenhouse.io/acme/jobs/101")]          # noqa: E731  (up)
    got = stale.check_detail(rows, spike_guard=True, controls=control)
    assert sum(v == "gone" for v, _w in got.values()) == 6
    plain = stale.check_detail(rows, spike_guard=False)
    assert sum(v == "gone" for v, _w in plain.values()) == 6


def test_a_run_of_gone_answers_is_held_back_when_a_posting_the_site_called_live_now_says_gone_too(monkeypatch):
    _client_for(monkeypatch, lambda request: httpx.Response(404 if int(str(request.url).rsplit("/", 1)[-1]) % 2 else 200, json={}))
    rows = [(f"j{i}", f"https://job-boards.greenhouse.io/acme/jobs/{i}") for i in range(1, 13)]
    control = lambda host: [("c", "https://job-boards.greenhouse.io/acme/jobs/101")]          # noqa: E731  (404: broken probe)
    got = stale.check_detail(rows, spike_guard=True, controls=control)
    assert {v for v, _w in got.values()} == {"live", "unknown"}
    assert all("spike" in w and "now gone too" in w for v, w in got.values() if v == "unknown")


def test_with_no_control_only_a_site_saying_gone_for_nearly_everything_is_held_back(monkeypatch):
    rows = [(f"j{i}", f"https://job-boards.greenhouse.io/acme/jobs/{i}") for i in range(1, 13)]
    mode = {"all": False}
    _client_for(monkeypatch, lambda request: httpx.Response(
        404 if mode["all"] or int(str(request.url).rsplit("/", 1)[-1]) % 2 else 200, json={}))
    half = stale.check_detail(rows, spike_guard=True)                      # 50 percent, nothing to compare: believed
    assert sum(v == "gone" for v, _w in half.values()) == 6
    mode["all"] = True
    every = stale.check_detail(rows, spike_guard=True)                     # all of them: held
    assert {v for v, _w in every.values()} == {"unknown"} and all("none to compare" in w for _v, w in every.values())
    assert {v for v, _w in stale.check_detail(rows, spike_guard=False).values()} == {"gone"}


def test_a_few_gone_answers_in_a_small_batch_are_believed(monkeypatch):
    _client_for(monkeypatch, lambda request: httpx.Response(404 if str(request.url).endswith("/3") else 200, json={}))
    rows = [(f"j{i}", f"https://job-boards.greenhouse.io/acme/jobs/{i}") for i in range(1, 13)]
    got = stale.check_detail(rows, spike_guard=True)
    assert [k for k, (v, _w) in got.items() if v == "gone"] == ["j3"]


def test_the_controls_are_postings_the_same_site_called_live_in_the_last_days(pool):
    now = int(time.time())
    pool.db.execute("UPDATE jobs SET verified_at=? WHERE id IN ('a', 'b')", (now - HOUR,))
    pool.db.execute("UPDATE jobs SET verified_at=? WHERE id='c'", (now - 5 * DAY,))
    pool.db.commit()
    got = {i for i, _u in availability._controls(pool, "job-boards.greenhouse.io", now)}
    assert got == {"a", "b"}                                   # c was confirmed too long ago
    assert availability._controls(pool, "careers.example.org", now) == []


# --- what to ask first ----------------------------------------------------------

def _add(s, jid, company, title, url, score, source="tracker:simplify", verified=None, last_seen=None, **cols):
    s.db.execute("INSERT INTO jobs (id, company, company_norm, title, title_norm, url, source, sources, first_seen, "
                 "last_seen, us, score, status, verified_at, tier, platform) VALUES (?,?,?,?,?,?,?,?,?,?,1,?,'new',?,?,?)",
                 (jid, company, company.lower(), title, title.lower(), url, source, json.dumps([source]),
                  NOW - 10 * DAY, last_seen or NOW - 2 * DAY, score, verified, "C", "tracker"))
    for k, v in cols.items():
        s.db.execute(f"UPDATE jobs SET {k}=? WHERE id=?", (v, jid))
    s.db.commit()


@pytest.fixture()
def pool(monkeypatch):
    monkeypatch.setattr(focus, "bot_skip_families", lambda: frozenset({"robotics", "hardware", "qa_test", "other_tech"}))
    monkeypatch.setattr(focus, "bot_min_score", lambda: 0.4)
    s = Store(":memory:")
    gh = "https://job-boards.greenhouse.io/acme/jobs/"
    _add(s, "a", "Acme", "Software Engineer, New Grad", gh + "1", 0.95)                          # top, never asked
    _add(s, "b", "Beta", "Security Engineer I", gh + "2", 0.90, verified=NOW - 2 * HOUR)         # top, asked 2 h ago
    _add(s, "c", "Gamma", "Software Engineer Intern", gh + "3", 0.80, verified=NOW - 2 * DAY)    # top, asked 2 days ago
    _add(s, "d", "Delta", "Software Engineer I", "https://www.linkedin.com/jobs/view/4/", 0.85)  # no way to ask
    _add(s, "e", "Eps", "Robotics Software Engineer", gh + "5", 0.99)                            # a family the bot skips
    _add(s, "f", "Zeta", "Software Engineer II", gh + "6", 0.20)                                 # below the bot's bar
    _add(s, "g", "Eta", "Cloud Engineer I", gh + "7", 0.70, source="greenhouse:eta",
         last_seen=NOW - HOUR)                                                                    # its board listed it an hour ago
    _add(s, "h", "Theta", "Backend Engineer I", gh + "8", 0.75, gone_checks=1, gone_first_at=NOW - 7 * HOUR)  # a strike
    return s


def test_the_priority_order_asks_struck_postings_then_the_top_then_the_rest(pool):
    got = [jid for jid, _u in availability.priority_rows(pool, NOW, top_n=2)]
    # h: a first strike a second can close; a: top, never asked; c: past the top window (a day) as the 3rd by rank.
    assert got[0] == "h"
    assert "a" in got and "c" not in got[:1]
    assert "b" not in got                       # asked two hours ago, inside the day
    assert "d" not in got and "e" not in got and "f" not in got
    assert "g" not in got                       # its own board listed it within the window


def test_a_top_posting_is_asked_again_after_a_day_and_the_rest_after_three(pool):
    pool.db.execute("UPDATE jobs SET verified_at=? WHERE id='c'", (NOW - 2 * DAY,))
    pool.db.commit()
    top = [j for j, _u in availability.priority_rows(pool, NOW, top_n=10)]
    assert "c" in top                           # inside the top 10: a day is the window
    rest = [j for j, _u in availability.priority_rows(pool, NOW, top_n=0)]
    assert "c" not in rest                      # outside it: three days
    pool.db.execute("UPDATE jobs SET verified_at=? WHERE id='c'", (NOW - 4 * DAY,))
    pool.db.commit()
    assert "c" in [j for j, _u in availability.priority_rows(pool, NOW, top_n=0)]


def test_the_priority_run_closes_nothing_on_one_answer_and_stays_out_of_a_running_batch(pool, monkeypatch, tmp_path):
    monkeypatch.setattr(availability, "run_active", lambda root=None, now=None: False)
    monkeypatch.setattr(stale, "check_detail", lambda rows, c=4, spike_guard=False, controls=None: {
        jid: (stale.GONE, "greenhouse 404") for jid, _u in rows})
    out = availability.run_priority(pool, NOW, log=lambda m: None)
    assert out["asked"] >= 2 and out["closed"] >= 1               # h had its first strike an hour ago: its second closes it
    assert pool.db.execute("SELECT status FROM jobs WHERE id='h'").fetchone()[0] == "closed"
    assert pool.db.execute("SELECT status, gone_checks FROM jobs WHERE id='a'").fetchone()[:] == ("new", 1)
    monkeypatch.setattr(availability, "run_active", lambda root=None, now=None: True)
    assert availability.run_priority(pool, NOW, log=lambda m: None) == {"skipped": True}


def test_a_running_batch_is_one_whose_log_was_written_lately(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    assert not availability.run_active(tmp_path)
    f = logs / "apply_batch-walk_x.log"
    f.write_text("x")
    assert availability.run_active(tmp_path)
    assert not availability.run_active(tmp_path, now=time.time() + 3600)


# --- the bot ---------------------------------------------------------------------

def test_the_batch_precheck_drops_closed_postings_and_the_bot_does_not_choose_them_again(pool, monkeypatch):
    monkeypatch.delenv("JF_PRECHECK")
    monkeypatch.setattr(stale, "check_detail", lambda rows, c=4, spike_guard=False, controls=None: {
        jid: ((stale.GONE, "greenhouse 404") if jid == "a" else (stale.LIVE, "greenhouse 200")) for jid, _u in rows})
    jobs = run.select_jobs(pool, 3)
    assert "a" in [j["id"] for j in jobs]
    kept, dropped = availability.precheck_batch(pool, jobs, log=lambda m: None)
    assert dropped == 1 and "a" not in [j["id"] for j in kept]
    assert pool.db.execute("SELECT gone_checks FROM jobs WHERE id='a'").fetchone()[0] == 1
    assert "a" not in [j["id"] for j in run.select_jobs(pool, 3)]          # struck: left out of the next choice
    # A posting a site confirmed minutes ago is not asked again.
    pool.db.execute("UPDATE jobs SET verified_at=? WHERE id='c'", (int(time.time()) - 60,))
    pool.db.commit()
    asked = []
    monkeypatch.setattr(stale, "check_detail", lambda rows, c=4, spike_guard=False, controls=None: asked.extend(r[0] for r in rows) or {})
    availability.precheck_batch(pool, [{"id": "c", "url": "https://job-boards.greenhouse.io/acme/jobs/3"}], log=lambda m: None)
    assert asked == []


# --- one click ----------------------------------------------------------------------

def test_the_click_check_blocks_only_a_posting_its_site_says_is_gone(pool, monkeypatch):
    answers = {"a": (stale.GONE, "greenhouse 404"), "c": (stale.LIVE, "greenhouse 200"), "g": (stale.UNKNOWN, "greenhouse HTTP 500")}
    monkeypatch.setattr(stale, "check_detail", lambda rows, c=4, spike_guard=False, controls=None: {rows[0][0]: answers[rows[0][0]]})
    gone = availability.check_one(pool, "a")
    assert (gone["block"], gone["state"], gone["verdict"]) == (True, "suspect", "gone")       # greyed now, closed on a second ask
    assert availability.check_one(pool, "c")["block"] is False
    unknown = availability.check_one(pool, "g")
    assert unknown["block"] is False and unknown["verdict"] == "unknown"
    cannot = availability.check_one(pool, "d")                          # LinkedIn: no way to ask, so it opens
    assert (cannot["block"], cannot["checked"]) == (False, False)
    assert availability.check_one(pool, "nope") == {"error": "not found"}
    # A second click six hours later closes it, and a later live answer reopens it.
    pool.db.execute("UPDATE jobs SET gone_first_at=? WHERE id='a'", (int(time.time()) - 7 * HOUR,))
    pool.db.commit()
    assert availability.check_one(pool, "a")["state"] == "closed"
    answers["a"] = (stale.LIVE, "greenhouse 200")
    assert availability.check_one(pool, "a")["state"] == "live"


def test_the_audit_reopens_what_a_check_closed_wrongly_and_reports_the_rate(pool, monkeypatch):
    for jid in ("a", "c"):
        pool.db.execute("UPDATE jobs SET status='closed', gone_at=?, check_note='greenhouse 404', gone_checks=2 WHERE id=?",
                        (NOW - DAY, jid))
    pool.db.commit()
    monkeypatch.setattr(stale, "check_detail", lambda rows, c=4, spike_guard=False, controls=None: {
        jid: ((stale.LIVE, "x") if jid == "a" else (stale.GONE, "x")) for jid, _u in rows})
    out = availability.audit(pool, n=10, now=NOW, log=lambda m: None)
    assert (out["asked"], out["reopened"], out["still_gone"]) == (2, 1, 1) and out["rate"] == 0.5
    assert pool.db.execute("SELECT status FROM jobs WHERE id='a'").fetchone()[0] == "new"
    assert pool.db.execute("SELECT status FROM jobs WHERE id='c'").fetchone()[0] == "closed"


# --- the batch's mix ----------------------------------------------------------------

@pytest.fixture()
def mix(monkeypatch):
    monkeypatch.setattr(focus, "bot_skip_families", lambda: frozenset())
    monkeypatch.setattr(focus, "bot_min_score", lambda: 0.4)
    from jobfinder import config
    monkeypatch.setattr(config, "finance_names", lambda path=None: {"bank one", "bank two", "bank three", "bank four"})
    s = Store(":memory:")
    for i, (co, title, sc) in enumerate([
            ("Bank One", "Software Engineer I", 0.99), ("Bank Two", "Software Engineer I", 0.98),
            ("Bank Three", "Software Engineer I", 0.97), ("Bank Four", "Software Engineer I", 0.96),
            ("Tech A", "Software Engineer I", 0.50), ("Tech B", "Security Engineer I", 0.49),
            ("Tech C", "Machine Learning Engineer I", 0.48), ("Tech D", "Site Reliability Engineer I", 0.47)]):
        _add(s, f"m{i}", co, title, f"https://careers.example.com/m{i}", sc)
    return s


def test_the_caps_hold_finance_and_one_family_to_their_share_and_the_rest_fill_the_batch(mix, monkeypatch):
    monkeypatch.setattr(focus, "bot_family_share", lambda: 1.0)
    monkeypatch.setattr(focus, "bot_finance_share", lambda: 1.0)
    assert [j["company"] for j in run.select_jobs(mix, 4)] == ["Bank One", "Bank Two", "Bank Three", "Bank Four"]
    monkeypatch.setattr(focus, "bot_finance_share", lambda: 0.5)
    got = [j["company"] for j in run.select_jobs(mix, 4)]
    assert sum(c.startswith("Bank") for c in got) == 2 and len(got) == 4          # two banks, then the others
    monkeypatch.setattr(focus, "bot_finance_share", lambda: 1.0)
    monkeypatch.setattr(focus, "bot_family_share", lambda: 0.5)
    fam = [focus.family(j) for j in run.select_jobs(mix, 4)]
    assert fam.count("swe") == 2 and len(fam) == 4


def test_a_cap_is_soft_when_the_pool_has_nothing_else(mix, monkeypatch):
    mix.db.execute("UPDATE jobs SET status='skipped' WHERE company LIKE 'Tech%'")
    mix.db.commit()
    monkeypatch.setattr(focus, "bot_family_share", lambda: 0.5)
    monkeypatch.setattr(focus, "bot_finance_share", lambda: 0.5)
    assert len(run.select_jobs(mix, 4)) == 4


# --- the page ----------------------------------------------------------------------

def test_the_job_payload_says_when_a_posting_may_be_closed(pool):
    from jobfinder.web import server as web
    row = pool.db.execute("SELECT * FROM jobs WHERE id='h'").fetchone()
    assert web._row_to_job(row)["suspect"] is True
    assert web._row_to_job(pool.db.execute("SELECT * FROM jobs WHERE id='a'").fetchone())["suspect"] is False


def test_a_board_listing_a_struck_posting_clears_its_strikes(one):
    s, jid = one
    stale.apply(s, {jid: (stale.GONE, "greenhouse 404")}, run_start=NOW, now=NOW)
    s.upsert([_gh(source="greenhouse:acme", platform="greenhouse")], now=NOW + HOUR)
    row = _row(s, jid)
    assert (row["gone_checks"], row["gone_first_at"], row["check_note"], row["status"]) == (0, None, None, "new")
    # A list carrying the link again says nothing: the strike stays.
    stale.apply(s, {jid: stale.GONE}, run_start=NOW + 2 * HOUR, now=NOW + 2 * HOUR)
    s.upsert([_gh(source="tracker:simplify", platform="tracker")], now=NOW + 3 * HOUR)
    assert _row(s, jid)["gone_checks"] == 1
