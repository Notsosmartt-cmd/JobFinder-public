"""Hard qualifiers move the bot on; soft ones do not."""
import time

import pytest

from jobfinder import hardqual
from jobfinder.filler import run
from jobfinder.store import Store

TECH_JD = ("Summer Intern 2027. You will write software with our engineers: Python and TypeScript services, a Postgres "
           "database and a Kubernetes cloud. " * 4)
COACH_JD = ("Student Success Coach. You will coach students, run onboarding calls, track attendance and help learners "
            "reach their goals in our workforce program. " * 4)


def test_years_of_experience_are_a_hard_disqualifier():
    assert hardqual.disqualifier("Software Engineer", "We need 5+ years of experience building backends.") == \
        "asks for 5+ years of experience"
    assert hardqual.disqualifier("Software Engineer", "2+ years of experience with Python.") is None      # inside the band


def test_a_posting_for_students_keeps_its_years_figure_out_of_it():
    assert hardqual.disqualifier("Software Engineering Intern", "Our team has 6+ years of experience shipping.") is None


def test_a_missing_tool_is_soft():
    jd = TECH_JD + " Nice to have: observability tooling, Datadog, OpenTelemetry and incident response."
    assert hardqual.disqualifier("Software Engineer, New Grad", jd) is None


def test_a_non_technical_role_is_hard_once_its_description_is_read_and_a_stub_is_not_judged():
    assert hardqual.disqualifier("Student Success Coach", COACH_JD) == "not a technical role"
    assert hardqual.disqualifier("Student Success Coach", "YC S22 | Contract | $35 / hourly") is None   # a stub: unread
    assert hardqual.disqualifier("Summer Intern 2027", TECH_JD) is None                       # common words, technical work
    assert hardqual.is_stub("YC F25 | Internship") and not hardqual.is_stub(COACH_JD)


def test_jd_for_keeps_the_stub_when_the_site_cannot_be_read(monkeypatch):
    class S:
        db = None
    job = {"id": "x", "url": "https://example.com/not-a-known-ats", "description": "YC S22 | Contract"}
    assert hardqual.jd_for(S(), job) == "YC S22 | Contract"


def _add(store, jid, company, title, description=""):
    now = int(time.time())
    store.db.execute("INSERT INTO jobs (id, company, company_norm, title, title_norm, url, source, first_seen, last_seen, "
                     "us, score, status, tier, description) VALUES (?,?,?,?,?,?,?,?,?,1,0.9,'new',NULL,?)",
                     (jid, company, company.lower(), title, title.lower(), f"https://careers.example.com/{jid}", "test",
                      now, now, description))
    store.db.commit()


@pytest.fixture()
def store(tmp_path):
    return Store(str(tmp_path / "t.db"))


def test_the_bot_fetches_a_stub_title_of_common_words_and_never_takes_a_coach(store, monkeypatch):
    _add(store, "coach", "Emerge", "Student Success Coach", "YC S22 | Contract")
    _add(store, "intern", "Selfin", "Summer Intern 2027", "YC F25 | Internship")
    _add(store, "named", "Nojd", "Social Media Marketing Intern", "YC S22 | Contract")     # names its function
    _add(store, "senior", "Oldco", "Software Engineer", "We need 6+ years of experience in distributed systems. " * 12)
    _add(store, "good", "Goodco", "Software Engineer, New Grad", TECH_JD)
    texts = {"coach": COACH_JD, "intern": TECH_JD}

    def fake(store_, job, timeout=25.0):
        if job["id"] in texts:
            job["description"] = texts[job["id"]]
        return job.get("description") or ""
    monkeypatch.setattr(hardqual, "jd_for", fake)
    got = sorted(j["id"] for j in run.select_jobs(store, 10))
    assert got == ["good", "intern"], got


def test_ineligible_reads_the_hard_qualifiers_for_the_page_text_too():
    assert run.ineligible("Required: 4+ years of professional experience.", "Software Engineer") == \
        "asks for 4+ years of experience"


def test_a_page_read_without_a_title_is_never_judged_non_technical():
    """The page-text call of run.apply passed no title; an empty title reads as non-technical and every practice page
    was refused as "not a technical role"."""
    assert hardqual.disqualifier("", "A page with few words about a job " * 20) is None


def test_a_stub_row_that_cannot_be_read_is_judged_as_before(store, monkeypatch):
    """"Controls Technician" is in the scorer's neither list; with no reader for its site it stays eligible (a data
    center controls role is a target), while a title naming a business function never is."""
    _add(store, "tech", "Staffco", "Controls Technician", "")
    _add(store, "sales", "Salesco", "Account Executive", "")
    assert sorted(j["id"] for j in run.select_jobs(store, 10)) == ["tech"]


def test_engineer_engineers_and_engineering_count_as_one_word():
    geologist = ("Our engineers and geologists support engineering projects. The field geologist works beside an "
                 "engineer on site logging soil borings and writing field reports. ") * 4
    assert hardqual.jd_is_technical(geologist) is False
    assert hardqual.jd_is_technical(TECH_JD) is True
    from jobfinder import score
    assert score.role_family("Entry-Level Field Geologist", geologist) == "other_engineering"     # the bot skips it


def test_test_automation_and_performance_titles_are_technical():
    from jobfinder import score
    assert score.role_family("AI-Based Scale & Performance Test Automation Intern") == "ai_ml"
    assert score.title_verdict("AI-Based Scale & Performance Test Automation Intern")[0] == 1.0
    assert score.role_family("Performance Engineer Intern") == "swe"
    assert score.role_family("Marketing Automation Intern") == "non_tech"
    assert score.role_family("Mechanical Engineering Co-op") == "other_engineering"
