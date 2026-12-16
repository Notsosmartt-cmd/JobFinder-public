"""Noise in "Apply today" found once the per-employer cap let 42 employers in: bank Associate laterals at 1.00 because
rescoring never saw the company, bank Summer Associate graduate programs, trade operations, clearance
administration, a data-center land buyer, city-suffixed duplicates, rows with no JD on Oracle and Eightfold boards,
and foreign rows read as unknown."""
import asyncio
import json
import time

import httpx
import pytest

from jobfinder import normalize, rank, score
from jobfinder.collectors import enrich
from jobfinder.normalize import Job
from jobfinder.store import Store
from jobfinder.web import server as web

NOW = int(time.time())
JD = "Requirements: Python, SQL, Linux. " + "Build and run services. " * 12


def _store(tmp_path, jobs):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * 86400)
    s.mark_sources_seen(sorted({j.source for j in jobs}), NOW - 90 * 86400)
    s.upsert(jobs, now=NOW - 3600)
    return s


def _job(company, title, **kw):
    base = dict(url=f"https://jobs.example/{abs(hash((company, title))) % 10**8}",
                source="greenhouse:x", platform="greenhouse", location="New York, NY",
                description=JD, tiers=["A"], variant="SWE")
    base.update(kw)
    return Job(company=company, title=title, **base)


# --- the rescore reads the company -------------------------------------------

def test_rescore_applies_the_bank_rules_that_need_the_company(tmp_path):
    s = _store(tmp_path, [
        _job("Goldman Sachs", "Associate, Software Engineering"),
        _job("JPMorgan Chase", "2027 Machine Learning Center of Excellence (NLP) - Summer Associate"),
        _job("Capital One", "Associate Software Engineer"),
        _job("Navy Federal Credit Union", "Summer Associate Internship (Security Automation)"),
    ])
    score.rescore_all(s, now=NOW)
    got = dict(s.db.execute("SELECT company, score FROM jobs").fetchall())
    entry = got["Capital One"]
    assert entry > 0.5
    assert got["Goldman Sachs"] == pytest.approx(entry * score.MID_WEIGHT, abs=0.01)
    assert got["JPMorgan Chase"] == pytest.approx(entry * 0.03, abs=0.01)
    assert got["Navy Federal Credit Union"] == entry


def test_company_is_part_of_the_row_signature():
    row = {"company": "Goldman Sachs", "title": "t", "description": "", "tier": "",
           "us": None, "location": ""}
    other = dict(row, company="Capital One")
    assert score._row_signature("x", row, None, None) != score._row_signature("x", other, None, None)


# --- titles ---------------------------------------------------------------------

@pytest.mark.parametrize("title,rule", [
    ("North American Security Settlements- Analyst/ Associate", "non_eng"),
    ("Payments Settlement Operations Analyst", "non_eng"),
    ("Site Development Associate – Data Center Development", "non_eng"),
    ("Data Center Site Selection Analyst", "non_eng"),
    ("Personnel Security Technician I", "physical_security"),
    ("Personnel Security Specialist I", "physical_security"),
    ("Associate, Industrial Security", "physical_security"),
    ("INDUSTRIAL SECURITY ANALYST 1", "physical_security"),
    ("Security Assistant - Personnel Security (PERSEC)", "physical_security"),
])
def test_operations_and_clearance_work_is_not_engineering(title, rule):
    assert score.title_verdict(title) == (0.02, rule)


@pytest.mark.parametrize("title", [
    "Real Estate Software Engineer",                      # a builder word wins
    "Securities Lending Technology Software Engineer",
    "DevOps Engineer I (Ability to Obtain Secret clearance Required)",
    "2027 Technology Development Program - Cybersecurity (Insider Threat)",
    "Claims Adjudication Software Engineer",
    "Trade Support Engineer (New York)",
])
def test_engineering_titles_near_those_words_stay(title):
    assert score.title_verdict(title)[0] >= 0.75


@pytest.mark.parametrize("title,early", [
    ("JSP ETM (Future Opportunity) - COOP & Cyber Continuity Analysts", False),
    ("Continuity of Operations (COOP) Planner", False),
    ("Software Engineering Co-op and Internship", True),
    ("Software Engineer Co-Op (Fall 2027)", True),
])
def test_coop_as_continuity_of_operations_is_not_a_co_op(title, early):
    assert (score.title_verdict(title)[1] == "early_career") is early


@pytest.mark.parametrize("title", [
    "Information System Security Officer (ISSO) I",
    "Information Systems Security Officer (ISSO) / RMF Analyst",
    "1772 - Information System Security Officer",
])
def test_an_isso_is_cyber_not_a_guard(title):
    assert score.title_verdict(title)[1] != "physical_security"
    assert score.title_verdict(title)[0] >= 0.75


# --- JDs for Oracle and Eightfold links -----------------------------------------

def _fetch(url, handler):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await enrich._fetch_by_url(client, asyncio.Semaphore(1),
                                              {"id": "r1", "url": url, "description": ""}, {})
    return asyncio.run(go())


def test_oracle_links_get_the_detail_jd():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"items": [{
            "ExternalDescriptionStr": "<p>Build dashboards.</p>",
            "ExternalQualificationsStr": "<p>Currently enrolled in a PhD or MS program.</p>",
            "ExternalPostedStartDate": "2026-11-01T00:00:00+00:00"}]})

    jid, desc, posted = _fetch(
        "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210780932",
        handler)
    assert "recruitingCEJobRequisitionDetails" in seen[0]
    assert 'Id=%22210780932%22' in seen[0] or 'Id="210780932"' in seen[0]
    assert "siteNumber=CX_1001" in seen[0]
    assert "PhD or MS program" in desc and "Build dashboards" in desc
    assert posted


def test_eightfold_links_get_the_detail_jd():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"job_description": "<p>Currently enrolled in a "
                                                            "Doctorate Degree program.</p>",
                                         "t_create": NOW})

    _jid, desc, _p = _fetch("https://apply.careers.microsoft.com/careers/job/1970393557070079",
                            handler)
    assert seen == ["https://apply.careers.microsoft.com/api/apply/v2/jobs/"
                    "1970393557070079?domain=microsoft.com"]
    assert "Doctorate" in desc


def test_a_workday_site_named_careers_is_not_sent_to_eightfold():
    assert enrich.eightfold_domain("paypal.eightfold.ai") == "paypal.com"
    assert enrich.eightfold_domain("ciena.wd5.myworkdayjobs.com") is None
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(404)

    _fetch("https://ciena.wd5.myworkdayjobs.com/careers/job/Atlanta/Engineer_R1", handler)
    assert seen and all("/api/apply/" not in u for u in seen)


# --- Workday's own country ------------------------------------------------------

@pytest.mark.parametrize("info,us", [
    ({"jobRequisitionLocation": {"country": {"descriptor": "India", "alpha2Code": "IN"}}}, 0),
    ({"country": {"descriptor": "United States of America"}}, 1),
    ({"jobRequisitionLocation": {"country": {"alpha2Code": "IN"}},
      "additionalLocations": ["Irving, TX"]}, None),
    ({}, None),
])
def test_workday_country(info, us):
    assert enrich.workday_us(info) == us


def test_enrich_workday_places_an_address_only_row(tmp_path, monkeypatch):
    s = _store(tmp_path, [_job("Citi", "Full Stack Java Developer Junior",
                               url="https://citi.wd5.myworkdayjobs.com/en-US/2/job/"
                                   "1124-SHIVAJI-GARDENS-MOONLI/Full-Stack-Java-Developer-Junior_1",
                               source="workday:citi", platform="workday",
                               location="1/124, SHIVAJI GARDENS, MOONLI")])
    s.db.execute("UPDATE jobs SET score=1.0")
    s.db.commit()
    assert s.db.execute("SELECT us FROM jobs").fetchone()[0] is None

    async def fake_run(rows):
        return [(r["id"], "a different JD " * 30, None, 0) for r in rows]

    monkeypatch.setattr(enrich, "_run", fake_run)
    changed: list = []
    enrich.enrich_workday(s, changed=changed)
    us, desc = s.db.execute("SELECT us, description FROM jobs").fetchone()
    assert us == 0
    assert desc == JD                     # a real JD is kept, not replaced
    assert len(changed) == 1              # so the poll rescores it


@pytest.mark.parametrize("loc", ["Colombo, Sri Lanka", "ZAGREB, , CROATIA", "Seef  Bahrain",
                                 "Makati City", "Calgary, AB", "Costa Rica, San Jose"])
def test_places_that_read_as_unknown(loc):
    assert normalize.is_us(loc) is False


@pytest.mark.parametrize("loc", ["Ontario, CA", "Jordan, MN", "San Jose, CA",
                                 "San Jose, CA; Heredia, Costa Rica"])
def test_american_namesakes_are_not_foreign(loc):
    assert normalize.is_us(loc) is not False


# --- one card per requisition ------------------------------------------------------

def test_a_city_in_the_title_is_the_same_req():
    a = rank.req_key("BNY", "2027 BNY Summer Internship Program - Engineering (Data Science) - "
                            "Jersey City, NJ", "Jersey City, NJ, United States")
    b = rank.req_key("BNY", "2027 BNY Summer Internship Program - Engineering (Data Science) - "
                            "Lake Mary, FL", "Lake Mary, FL, United States")
    assert a == b
    assert rank.req_title("Associate, Software Engineer", "Alpharetta GA 3") \
        == "associate software engineer"
    assert rank.req_title("Software Engineer - II", "Austin, TX") == "software engineer ii"
    assert rank.req_title("Full-Stack Developer", "Stack, TX") == "full stack developer"


def test_brief_and_web_tab_show_one_card_for_a_city_suffixed_req(tmp_path):
    jobs = [_job("BNY", f"2027 Summer Internship - Engineering - {city}",
                 url=f"https://bny.example/{i}", location=f"{city}, United States")
            for i, city in enumerate(["Jersey City, NJ", "Lake Mary, FL", "Pittsburgh, PA"])]
    jobs.append(_job("BNY", "2027 Summer Internship - Cybersecurity", url="https://bny.example/9"))
    s = _store(tmp_path, jobs)
    s.db.execute("UPDATE jobs SET score=0.8333, knockouts='[]', backlog=0")
    s.db.commit()
    rows = s.query("1=1", (), limit=50)
    picked, held = rank.pick(rows, 60)
    assert len(picked) == 2 and not held
    d = web.list_jobs(s, {"view": ["today"]})
    assert len(d["jobs"]) == 2
    assert max(j["dupes"] for j in d["jobs"]) == 2
    assert json.dumps(d)  # still serialisable
