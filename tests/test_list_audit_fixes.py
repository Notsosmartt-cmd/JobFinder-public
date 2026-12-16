import time

import pytest

from jobfinder import campus, offcycle, score, stale
from jobfinder.normalize import Job, is_us, place_or_url_place, workday_place
from jobfinder.store import Store

NOW = int(time.time())
DAY = 86400


# --- 1. "<word> Engineering" titles ---------------------------------------------

@pytest.mark.parametrize("title,family", [
    ("Data Engineering Intern", "data_eng"),
    ("Data and AI Engineering New Grad", "ai_ml"),             # P&G
    ("AI Engineering Intern", "ai_ml"),
    ("Platform Engineering Intern, Summer 2027", "infra"),
    ("Trading System Engineering Intern", "systems_eng"),
    ("Application Engineering Co-op", "swe"),
    # The engineer reading never takes a technical title away...
    ("New Grad 2025: Software Engineer, Game Solutions Engineering", "swe"),
    ("Software Engineering Intern", "swe"),
    # ...nor makes support, sales or technician work technical.
    ("Solutions Engineering Intern", "non_tech"),
    ("Sales Engineering Intern", "non_tech"),
    ("Systems Engineering Technician 1", "non_tech"),
    ("Engineering Technician I", "non_tech"),
])
def test_engineering_titles_read_as_their_engineer_title(title, family):
    assert score.role_family(title) == family


@pytest.mark.parametrize("title", ["Mechanical Engineering Intern", "Manufacturing Engineering Intern",
                                   "Data Engineering Intern", "Systems Engineering Intern"])
def test_engineering_and_engineer_titles_agree(title):
    engineer = title.replace("Engineering", "Engineer")
    assert score.role_family(title) == score.role_family(engineer)
    assert score.is_technical_title(title) == score.is_technical_title(engineer)


def test_as_engineer():
    assert score.as_engineer("Data Engineering Intern") == "Data engineer Intern"
    assert score.as_engineer("Engineering Technician") == "Engineering Technician"


# --- 2. Workday places --------------------------------------------------------

WD = "https://accenture.wd103.myworkdayjobs.com/en-US/accentureCareers/job/{}/Some-Role_14916938-1"


@pytest.mark.parametrize("place,expected,us", [
    ("Madrid", "Madrid", False),
    ("Luxembourg", "Luxembourg", False),
    ("US---MD-Aberdeen", "MD Aberdeen, US", True),
    ("Richmond-VA", "Richmond VA, US", True),
    ("CA---ON-Oakville", "ON Oakville, CAN", False),
    ("QA---Doha", "Doha, QAT", False),
    ("Boise-ID---Main-Site", "Boise ID, Main Site, US", True),
    ("Jacksonville-Florida-United-States", "Jacksonville Florida United States", True),
    ("Remote-Any-State", "Remote Any State", None),
])
def test_workday_place_from_the_url(place, expected, us):
    assert workday_place(WD.format(place)) == expected
    assert is_us(workday_place(WD.format(place))) is us


def test_workday_place_ignores_other_urls():
    assert workday_place("https://job-boards.greenhouse.io/acme/jobs/1") is None
    assert place_or_url_place("Boston, MA", WD.format("Madrid")) == "Boston, MA"


def test_a_location_count_keeps_the_rest_unknown():
    # "2 Locations" starting in London may include the US; starting in the US is US.
    assert place_or_url_place("2 Locations", WD.format("London")) == "London +1"
    assert is_us(place_or_url_place("2 Locations", WD.format("London"))) is None
    assert is_us(place_or_url_place("3 Locations", WD.format("US---NY-New-York"))) is True


def _wd_job(place, location=None, **kw):
    base = dict(company="Accenture", title="Junior Cloud Engineer", url=WD.format(place),
                source="workday:accenture", platform="workday", location=location,
                tiers=["C"], variant="SWE")
    base.update(kw)
    return Job(**base)


def test_a_blank_workday_location_takes_the_url_place_but_keeps_its_id(tmp_path):
    job = _wd_job("Madrid")
    assert job.us is False
    assert job.stored_location == "Madrid"
    assert job.key == Job(**{**job.__dict__, "url": "https://x"}).key   # id ignores the URL place
    s = Store(str(tmp_path / "t.db"))
    s.upsert([job], now=NOW - DAY)
    s.upsert([job], now=NOW)                                             # same row next scan
    rows = s.db.execute("SELECT location, us FROM jobs").fetchall()
    assert [tuple(r) for r in rows] == [("Madrid", 0)]


def test_existing_blank_workday_rows_are_backfilled_once(tmp_path):
    path = str(tmp_path / "t.db")
    s = Store(path)
    s.upsert([_wd_job("Sofia"), _wd_job("US---VA-Centreville", location="2 Locations",
                                        company="Parsons", source="workday:parsons")], now=NOW)
    # As rows stored before this existed look: no location, us unknown.
    s.db.execute("UPDATE jobs SET location=NULL, us=NULL WHERE company='Accenture'")
    s.db.execute("UPDATE jobs SET us=NULL")
    s.db.execute("DELETE FROM meta WHERE key='workday_places_v1'")
    s.db.commit()
    s = Store(path)
    rows = dict((r["company"], (r["location"], r["us"]))
                for r in s.db.execute("SELECT company, location, us FROM jobs"))
    assert rows == {"Accenture": ("Sofia", 0), "Parsons": ("2 Locations", 1)}
    assert s.backfill_workday_places() == 0          # nothing left to do


# --- 3. co-op terms and order -------------------------------------------------

@pytest.mark.parametrize("title,description,expected", [
    ("June 2027 Co-Op - Software Engineer Intern", "", None),
    ("Software Engineer Co-op", "Murrysville, PA - January to June 2027", "Jan 2027"),
    ("Software Engineer Co-op", "Timeframe: Spring (Jan-May 2027)", "Jan 2027"),
    ("Embedded Software Engineer Co-op",
     "over 7 months from May or June 2027 - December 2027 or Jan 2027 - August 2027", "Jan 2027"),
    ("Data Science Co-op", "in school at the beginning of the co-op term in August 2027", None),
    ("Data Engineer Co-op", "Expected graduation date of December 2026 or later.",
     offcycle.NOT_STATED),
    ("Software Engineer Intern (2027)",
     "Available Terms Winter/Spring (January - May 2027) Summer (May - September 2027)", "Jan 2027"),
])
def test_co_op_terms_read_every_month(title, description, expected):
    assert offcycle.term_of(title, description) == expected


@pytest.fixture()
def coop_store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * DAY)
    s.mark_sources_seen(["greenhouse:draper", "greenhouse:acme"], NOW - 90 * DAY)
    s.upsert([
        # The JD takes CS majors, so score.other_discipline leaves its weight
        # alone and the fit really is higher than the software co-op's.
        Job(company="Draper", title="Electrical Engineering Co-Op (Spring 2027)",
            url="https://jobs.example/1", source="greenhouse:draper", platform="greenhouse",
            location="Cambridge, MA", tiers=["A"], variant="SWE",
            description="Open to Electrical Engineering and Computer Science majors."),
        Job(company="Acme", title="Software Engineering Co-op - Spring 2027",
            url="https://jobs.example/2", source="greenhouse:acme", platform="greenhouse",
            location="Boston, MA", tiers=["C"], variant="SWE"),
    ], now=NOW - 3600)
    return s


def test_software_co_ops_list_before_hardware_whatever_the_fit(coop_store):
    items = offcycle.candidates(coop_store)
    assert [c["row"]["title"] for c in items] == [
        "Software Engineering Co-op - Spring 2027", "Electrical Engineering Co-Op (Spring 2027)"]
    assert items[1]["fit"] > items[0]["fit"]          # tier A outscores tier C, and still lists second


# --- 4. trading firms ---------------------------------------------------------

def test_a_developer_title_naming_quant_research_is_research():
    assert campus.is_research_or_trader("Algorithm Developer (Quant Research & Trading) – 2027 Grads")
    assert not campus.is_research_or_trader("Quantitative Research Engineer Intern")
    assert not campus.is_research_or_trader("Quantitative Strategy Developer - New Grad")


@pytest.mark.parametrize("title,family,rank", [
    ("Software Engineer, New Grad", "swe", 0),
    ("Junior Trading Systems Engineer", "systems_eng", 0),
    ("Campus AI Research Engineer (Full-Time)", "ai_ml", 1),
    ("Quantitative Strategy Developer - New Grad", "swe", 1),
    ("Graduate FPGA Engineer (2027 Start - Chicago)", "hardware", 2),
])
def test_trading_rank(title, family, rank):
    assert score.role_family(title) == family
    assert campus.rank_of(title, family) == rank


def test_research_roles_list_after_engineering_at_trading_firms(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * DAY)
    s.mark_sources_seen(["greenhouse:jump"], NOW - 90 * DAY)
    titles = ["Campus AI Research Engineer (Full-Time)", "Software Engineer, New Grad",
              "Algorithm Developer (Quant Research & Trading) – 2027 Grads"]
    s.upsert([Job(company="Jump Trading", title=t, url=f"https://jobs.example/{i}",
                  source="greenhouse:jump", platform="greenhouse", location="Chicago, IL",
                  tiers=["E"], variant="SWE") for i, t in enumerate(titles)], now=NOW - 3600)
    items = campus.candidates(s)
    assert [c["row"]["title"] for c in items] == titles[1::-1]      # HRT-style research is out
    assert items[1]["fit"] > items[0]["fit"]                        # the AI/ML floor, still second
    assert titles[2] in [c["row"]["title"] for c in campus.candidates(s, research=True)]


# --- 5. "or prior" --------------------------------------------------------------

def test_graduating_by_a_later_month_or_prior_admits_may_2027():
    jd = "Must be graduating August 2027 or prior. GPA of 3.5 or above."
    assert not score.grad_window_excludes_target(jd)
    assert score.grad_window_excludes_target(
        "an expected graduation date between December 2027 and June 2028")


# --- 6. closed postings and re-posted reqs ----------------------------------------

def _gh(title="Junior Software Engineer", url="https://job-boards.greenhouse.io/acme/jobs/1",
        source="greenhouse:acme", platform="greenhouse", **kw):
    return Job(company="Acme", title=title, url=url, source=source, platform=platform,
               location="Chicago, IL", tiers=["E"], variant="SWE", **kw)


def _status(s, title="Junior Software Engineer"):
    return tuple(s.db.execute("SELECT status, url, gone_at IS NOT NULL FROM jobs WHERE title=?",
                              (title,)).fetchone())


def test_a_board_reposting_a_req_replaces_the_dead_link():
    s = Store(":memory:")
    s.upsert([_gh(url="https://job-boards.greenhouse.io/imc/jobs/4577504101")], now=NOW - DAY)
    s.upsert([_gh(url="https://job-boards.greenhouse.io/imc/jobs/4796143101")], now=NOW)
    assert _status(s)[1].endswith("4796143101")
    assert s.db.execute("SELECT fingerprint FROM jobs").fetchone()[0] == "gh:4796143101"


def test_two_lists_do_not_swap_a_link():
    s = Store(":memory:")
    s.upsert([_gh(url="https://a.example/1", source="tracker:one", platform="tracker")], now=NOW - DAY)
    s.upsert([_gh(url="https://b.example/1", source="tracker:two", platform="tracker"),
              _gh(url="https://b.example/1", source="tracker:one", platform="tracker")], now=NOW)
    assert _status(s)[1] == "https://a.example/1"


def test_a_board_closure_is_not_reopened_by_a_list_but_is_by_the_board():
    s = Store(":memory:")
    s.upsert([_gh(), _gh(source="tracker:simplify", platform="tracker")], now=NOW - 2 * DAY)
    assert s.close_missing_many(["greenhouse:acme"], run_start=NOW - DAY) == 1
    s.upsert([_gh(source="tracker:simplify", platform="tracker")], now=NOW - 3600)
    assert _status(s)[0::2] == ("closed", 1)
    s.upsert([_gh()], now=NOW)
    assert _status(s)[0::2] == ("new", 0)


def test_a_closed_row_reopens_on_a_new_board_and_takes_its_link():
    s = Store(":memory:")
    s.upsert([_gh()], now=NOW - 2 * DAY)
    s.db.execute("UPDATE jobs SET status='closed', authority=0, gone_at=?", (NOW - DAY,))
    ashby = "https://jobs.ashbyhq.com/acme/0b9c7a1e-1111-2222-3333-444455556666"
    s.upsert([_gh(url=ashby, source="ashby:acme", platform="ashby")], now=NOW)
    assert _status(s) == ("new", ashby, 0)


def test_closed_rows_get_gone_at_when_the_column_arrives(tmp_path):
    path = str(tmp_path / "t.db")
    s = Store(path)
    s.upsert([_gh(), _gh(title="Still Open", url="https://job-boards.greenhouse.io/acme/jobs/2")],
             now=NOW)
    s.db.execute("UPDATE jobs SET status='closed' WHERE title='Junior Software Engineer'")
    s.db.execute("ALTER TABLE jobs DROP COLUMN gone_at")
    s.db.execute("DELETE FROM meta WHERE key='gone_at_backfill_v1'")
    s.db.commit()
    s = Store(path)
    gone = dict(s.db.execute("SELECT title, gone_at IS NOT NULL FROM jobs"))
    assert gone == {"Junior Software Engineer": 1, "Still Open": 0}


def test_the_closed_row_backfill_runs_where_the_column_already_exists(tmp_path):
    path = str(tmp_path / "t.db")
    s = Store(path)
    s.upsert([_gh()], now=NOW)
    s.db.execute("UPDATE jobs SET status='closed', gone_at=NULL")
    s.db.execute("DELETE FROM meta WHERE key='gone_at_backfill_v1'")
    s.db.commit()
    s = Store(path)
    assert _status(s)[0::2] == ("closed", 1)
    s.db.execute("UPDATE jobs SET gone_at=NULL")       # once only
    s.db.commit()
    assert _status(Store(path))[0::2] == ("closed", 0)


def _listed_store():
    s = Store(":memory:")
    s.upsert([
        _gh(title="Junior Software Engineer", source="tracker:simplify", platform="tracker"),
        _gh(title="Senior Staff Engineer", url="https://job-boards.greenhouse.io/acme/jobs/2",
            source="tracker:simplify", platform="tracker"),
        _gh(title="Software Engineer Intern", url="https://job-boards.greenhouse.io/acme/jobs/3"),
        _gh(title="Data Engineer Intern", url="https://acme.example/careers/4",
            source="tracker:simplify", platform="tracker"),
    ], now=NOW - DAY)
    return s


def _titles(s, rows):
    return [s.db.execute("SELECT title FROM jobs WHERE id=?", (jid,)).fetchone()[0] for jid, _ in rows]


def test_postings_only_lists_carry_are_asked_about_early_career_first():
    s = _listed_store()
    # Not the board's own row (the board closes it), not a link no site answers for.
    assert _titles(s, stale.candidates(s, NOW)) == ["Junior Software Engineer", "Senior Staff Engineer"]
    assert _titles(s, stale.candidates(s, NOW, listed_cap=1)) == ["Junior Software Engineer"]
    assert stale.candidates(s, NOW, listed_cap=0) == []


def test_a_gone_answer_closes_a_list_only_posting_the_lists_still_carry():
    s = _listed_store()
    jid = dict((t, i) for i, t in s.db.execute("SELECT id, title FROM jobs"))["Junior Software Engineer"]
    # The list found it again during this scan; the site's answer still wins.
    s.upsert([_gh(source="tracker:simplify", platform="tracker")], now=NOW + 60)
    assert tuple(stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW + 120)) == (0, 0, 0)
    assert tuple(stale.apply(s, {jid: stale.GONE}, run_start=NOW, now=NOW + 120 + 7 * 3600)) == (1, 0, 0)
    s.upsert([_gh(source="tracker:simplify", platform="tracker")], now=NOW + DAY)
    assert _status(s)[0::2] == ("closed", 1)
    # Live: stamped, and not asked again for two weeks.
    other = dict((t, i) for i, t in s.db.execute("SELECT id, title FROM jobs"))["Senior Staff Engineer"]
    stale.apply(s, {other: stale.LIVE}, run_start=NOW, now=NOW)
    assert "Senior Staff Engineer" not in _titles(s, stale.candidates(s, NOW + DAY))
