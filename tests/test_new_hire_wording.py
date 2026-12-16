import time

import pytest

from jobfinder import score as S
from jobfinder.collectors import jobspy_sweep, workday
from jobfinder.render import market

RET = S.RETURN_KNOCKOUT


# --- internships that want you back in school --------------------------------

@pytest.mark.parametrize("jd", [
    "Must be returning to school at the end of the internship to continue academic "
    "studies for at least one quarter or semester.",
    "Currently enrolled in a degree program and have at least one semester of school "
    "remaining after the internship.",
    # Momentive
    "The candidate must be actively enrolled in an undergraduate or graduate program at "
    "the time of application and for at least one semester following the conclusion of "
    "the internship.",
    "Pursuing a Bachelor's degree in Computer Science, with at least one additional term "
    "after the end of the internship.",
    "Currently pursuing a Bachelor's degree; must remain enrolled in a degree-seeking "
    "program after the internship.",
    "Expected continued enrollment in an accredited college or university following the "
    "internship program / co-op",
    # CoStar
    "Must be planning to return to school following the completion of the Summer 2027 "
    "internship.",
    # Microsoft's standard wording
    "Must have at least one additional quarter/semester of school remaining following the "
    "completion of the internship.",
    # Meta's standard wording
    "Intent to return to degree-program after the completion of the internship/co-op.",
    "Must be enrolled in a bachelor's degree program and have at least one semester of "
    "school remaining post internship",
    # NXP - graduating at the END of the internship does not help a May graduate
    "In order to be considered for a summer internship with NXP you must be returning to "
    "school or graduating at the conclusion of the internship term.",
    "Must remain enrolled as a student throughout the internship period.",
    # Repsol
    "Candidates should not have graduated before the start of the internship.",
    # Rising class, summer 2027: the class of 2028 and later
    "Must be a rising Junior or Senior.",
    "Internships are open to students who are rising seniors (class of 2028).",
])
def test_an_internship_that_wants_a_returning_student_is_knocked_out(jd):
    assert S.must_return_to_school(jd, "Software Engineer Intern"), jd
    assert RET in S.find_knockouts(jd, "Software Engineer Intern")


@pytest.mark.parametrize("jd", [
    "Currently pursuing a Bachelor's degree in Computer Science. Python experience.",
    "We hire interns year round. Send us your resume.",
    # Money and travel, not eligibility (GE Vernova).
    "Students will be reimbursed for documented expenditures incurred while initially "
    "reporting to work and returning to school/home upon completion of the assignment.",
    # An offer, not a requirement.
    "Interns who return to school after the internship may receive a full-time offer.",
    # The opposite requirement.
    "Available for 6-12 months. Cannot be enrolled in university classes during the "
    "internship period.",
    # Listed as preferred.
    "Preferred: Actively pursuing a degree in Computer Science, with intent to return to "
    "school after the internship",
    # Rising language that is a 2026 req or only a preference.
    "For a rising senior (graduating in 2027), the anticipated pay rate is $27.00/hour.",
    "Strong communication skills; rising seniors are preferred.",
    # Marketing, not a requirement.
    "We value cross-disciplinary thinkers and offer rising seniors a true launchpad.",
])
def test_an_internship_without_the_caveat_stays_visible(jd):
    assert not S.must_return_to_school(jd, "Software Engineer Intern"), jd


def test_a_fall_2026_internship_that_wants_you_back_is_fine():
    jd = ("Fall 2026 Software Co-op. Must be returning to school at the end of the co-op "
          "for at least one semester.")
    assert not S.must_return_to_school(jd, "Software Co-op - Fall 2026")


def test_a_school_year_internship_that_ends_by_may_is_fine():
    jd = ("Part-time internship during the academic year. Must remain enrolled as a student "
          "throughout the internship.")
    assert not S.must_return_to_school(jd, "Part-Time Software Intern")
    jd = "Spring 2027 co-op. Must remain enrolled throughout the co-op."
    assert not S.must_return_to_school(jd, "Software Co-op")


def test_a_full_time_job_is_never_read_as_an_internship():
    jd = ("Tuition assistance helps employees who want to return to school after the "
          "program's first year. 0-2 years of experience.")
    assert not S.must_return_to_school(jd, "Software Engineer I")


def test_the_knockout_zeroes_the_score():
    row = {"id": "x", "title": "Software Engineer Intern", "tier": "C", "variant": "SWE",
           "us": 1, "first_seen": int(time.time()),
           "description": "Must be returning to school at the end of the internship."}
    _id, value, _tier, _variant, kos = S.score_row(row)
    assert value == 0 and RET in kos


# --- new-hire titles, however they are worded --------------------------------

@pytest.mark.parametrize("title", [
    "Junior Software Engineer", "Jr. Software Engineer", "Junior Cyber Analyst",
    "DevOps Engineer - Junior", "Software Engineer - Entry-Junior", "Web Engineer - Entry",
    "Data Engineer Co-op", "Software Engineering Co-op_Spring 2027",
    "Software Engineering Interns", "NVIDIA 2027 Internships: Software Engineering",
    "Software Engineer - Early Careers", "Software Engineer - Early In Career",
    "Software Engineer - Emerging Talent", "Graduate Software Engineer",
    "Graduate C++ Developer", "Machine Learning Engineer Graduate - Global E-commerce",
    "Software DevOps Engineer - Grad", "Cyber Security Full Time Employee - Recent Grad 2027",
    "Machine Learning Engineer Trainee", "AI Resident", "AIML Resident - Robot Learning",
    "Software Engineer - Launch Program", "Technology Rotation Program - Multiple Teams",
    "Application Developer Analyst - 2027 EDGE Program", "Software Engineer Apprenticeship",
    "Software Development Engineer I", "Systems Administrator I", "Data Center Technician I",
    "SDET I", "New Graduate Engineer - Software", "Applied AI Intern - University",
])
def test_new_hire_titles_score_as_the_target_band(title):
    weight, rule = S.title_verdict(title)
    assert (weight, rule) == (1.0, "early_career"), f"{title} -> {rule}"
    assert S.is_entry_level_title(title)


@pytest.mark.parametrize("title,rule", [
    ("Senior Software Engineer", "senior"),
    ("Staff Software Engineer", "senior"),
    ("Principal Engineer, Software", "senior"),
    ("Graduate Research Assistant", "degree"),
    ("Graduate Technical Intern", "degree"),
    ("COOP Officer/C5ISR Analyst", "generic"),       # continuity of operations
    ("Data Entry Clerk", "generic"),
    ("Customer Support Engineer (Tier 1)", "non_eng"),
])
def test_look_alikes_are_not_new_hire_roles(title, rule):
    assert S.title_verdict(title)[1] == rule, title


@pytest.mark.parametrize("title", [
    "Software Development Engineer", "Software Dev Engineer", "Software R&D Engineer",
    "Forward Deployed Engineer", "SDET",
])
def test_titles_that_were_not_read_as_engineering_are(title):
    assert S.is_technical_title(title), title
    assert S.title_verdict(title)[0] >= 0.75


@pytest.mark.parametrize("jd", [
    "Basic Qualifications: Bachelor's degree in Computer Science and 0 years of experience.",
    "This is an entry-level position on our platform team.",
    "Requires 0-2 years of professional experience.",
    "New graduates are encouraged to apply.",
    "Candidates graduating between December 2026 and August 2027.",
])
def test_a_plain_title_whose_jd_says_entry_level_is_the_target_band(jd):
    assert S.title_verdict("Software Engineer", jd) == (1.0, "desc_entry")


@pytest.mark.parametrize("jd", [
    "You will mentor junior engineers. 5+ years of experience required.",
    "Graduation date of December 2026 or later.",          # open-ended: intern wording
    "",
])
def test_a_plain_title_stays_generic_without_that_evidence(jd):
    assert S.title_verdict("Software Engineer", jd)[1] == "generic_eng"


def test_a_level_two_title_is_not_lifted_by_its_jd():
    assert S.title_verdict("Software Engineer II", "0-2 years of experience")[1] == "mid"


# --- role families ----------------------------------------------------------

@pytest.mark.parametrize("title,family", [
    ("Security Engineer I", "security"), ("Machine Learning Engineer", "ai_ml"),
    ("AI Engineer, New Grad", "ai_ml"), ("Data Engineer Intern", "data_eng"),
    ("Site Reliability Engineer", "infra"), ("Data Center Technician", "other_tech"),
    ("Software Engineer", "swe"), ("Software Development Engineer", "swe"),
    ("QA Automation Engineer", "qa_test"), ("Firmware Engineer", "hardware"),
    ("Technical Writer", "non_tech"), ("Data Analyst", "non_tech"),
    ("Security Officer", "non_tech"),
])
def test_role_family(title, family):
    assert S.role_family(title) == family


def _row(title, tier="F", desc=""):
    return {"id": "x", "title": title, "description": desc, "tier": tier, "variant": None,
            "us": 1, "first_seen": int(time.time())}


def test_an_ml_req_at_a_defense_contractor_gets_the_ai_ml_floor():
    ml = S.score_row(_row("Machine Learning Engineer I"))[1]
    swe = S.score_row(_row("Software Engineer I"))[1]
    assert ml == pytest.approx(0.25 / 0.30, abs=0.01)
    assert swe == pytest.approx(0.05 / 0.30, abs=0.01)


def test_floors_come_from_sources_yaml(monkeypatch):
    monkeypatch.setattr(S, "_family_floors", {"ai_ml": 0.0, "swe": 0.30})
    assert S.score_row(_row("Machine Learning Engineer I"))[1] == pytest.approx(0.05 / 0.30, abs=0.01)
    assert S.score_row(_row("Software Engineer I"))[1] == pytest.approx(1.0)


def test_sources_yaml_sets_the_default_floors():
    from jobfinder import config
    floors = config.load()["role_focus"]["floors"]
    assert floors == {"security": 0.25, "ai_ml": 0.25, "infra": 0.25, "data_eng": 0.20}


# --- collection --------------------------------------------------------------

def test_large_workday_boards_are_searched_for_new_hire_roles():
    for tiers in (["F"], ["D"], ["A", "C"]):
        queries = workday.queries_for({"tiers": tiers})
        for q in workday.EARLY_QUERIES:
            assert q in queries, (tiers, q)
    # A board with hand-picked queries keeps exactly those.
    assert workday.queries_for({"tiers": ["F"], "queries": ["cyber"]}) == ["cyber"]


def test_jobspy_searches_come_from_sources_yaml():
    from jobfinder import config
    searches = jobspy_sweep.searches_from_config(config.load())
    terms = [t for _v, t, _tiers in searches]
    assert "junior software developer" in terms and "entry level software engineer" in terms
    assert all(v in ("SWE", "SEC", "AII", "SRE") for v, _t, _tiers in searches)
    # Nothing configured: the built-in list.
    assert jobspy_sweep.searches_from_config({}) == jobspy_sweep.SEARCHES
    assert jobspy_sweep.searches_from_config({"jobspy": {"searches": [["SWE"]]}}) == jobspy_sweep.SEARCHES


# --- the market report -------------------------------------------------------

@pytest.mark.parametrize("jd,expected", [
    ("The pay range for this role is $95,000 - $120,000 per year.", (95000, 120000)),
    ("Base salary: $110K-$140K", (110000, 140000)),
    ("Pay: 85,000.00 - 105,000.00 USD", (85000, 105000)),
    ("A $1,500 signing bonus and $25 - $30 per hour.", None),
    ("Nothing about pay.", None),
])
def test_annual_pay(jd, expected):
    assert market.annual_pay(jd) == expected


def test_hourly_pay():
    assert market.hourly_pay("Pay: $25.00 - $35.50 per hour") == (25.0, 35.5)
    assert market.hourly_pay("$120,000 - $150,000") is None


def test_market_collect_counts_families_levels_and_internships():
    rows = [
        {"title": "Software Engineer Intern", "us": 1, "tier": "C",
         "description": "Must be returning to school at the end of the internship. " * 20},
        {"title": "Software Engineer Intern", "us": 1, "tier": "C",
         "description": "Currently pursuing a Bachelor's degree. Pay $30 - $40 per hour. " * 20},
        {"title": "Junior Security Analyst", "us": 1, "tier": "F",
         "description": "Qualifications: experience with Python and AWS. "
                        "Salary $70,000 - $90,000. " * 10},
        {"title": "Senior Security Engineer", "us": 1, "tier": "A", "description": ""},
        {"title": "Software Engineer", "us": 0, "tier": "C", "description": ""},   # non-US
        {"title": "Recruiter", "us": 1, "tier": "C", "description": ""},          # non-tech
    ]
    d = market.collect(rows)
    assert d["interns"]["n"] == 2
    assert d["interns"]["must_return"] == 1 and d["interns"]["currently_enrolled"] == 1
    assert d["families"]["security"]["entry"] == 1 and d["families"]["security"]["senior"] == 1
    assert d["pay"]["security"]["entry"] == [(70000, 90000)]
    assert d["intern_pay"] == [(30.0, 40.0)]
    assert "swe" in d["families"] and d["families"]["swe"]["total"] == 2
    assert d["terms"]["security"]["Python"] == 1


def test_market_render_writes_the_report(tmp_path):
    from jobfinder.normalize import Job
    from jobfinder.store import Store
    s = Store(str(tmp_path / "t.db"))
    s.upsert([Job(company="Leidos", title="Junior Software Engineer",
                  url="https://x.example/1", source="workday:leidos", platform="workday",
                  location="Reston, VA", tiers=["F"], variant="SWE",
                  description="Salary $80,000 - $100,000. Experience with Python. " * 10)])
    out = tmp_path / "market.md"
    text = market.render(s, out)
    assert out.read_text(encoding="utf-8") == text
    assert "# Market check" in text and "Software (general)" in text


# --- the dashboard filters use the scorer's own readings ---------------------

def test_dashboard_filters_agree_with_the_scorer(tmp_path):
    from jobfinder.normalize import Job
    from jobfinder.store import Store
    from jobfinder.web import server as web
    s = Store(str(tmp_path / "t.db"))
    titles = ["Junior Software Engineer", "Software Development Engineer I",
              "Senior Machine Learning Engineer", "Machine Learning Engineer, New Grad",
              "Security Engineer", "Recruiter"]
    s.upsert([Job(company="Acme", title=t, url=f"https://acme.example/{i}",
                  source="greenhouse:acme", platform="greenhouse", location="Remote, US",
                  tiers=["C"], variant="SWE") for i, t in enumerate(titles)])
    early = {j["title"] for j in web.list_jobs(s, {"view": ["all"], "level": ["early"]})["jobs"]}
    assert early == {"Junior Software Engineer", "Software Development Engineer I",
                     "Machine Learning Engineer, New Grad"}
    ml = {j["title"] for j in web.list_jobs(s, {"view": ["all"], "family": ["ai_ml"]})["jobs"]}
    assert ml == {"Senior Machine Learning Engineer", "Machine Learning Engineer, New Grad"}
    card = web.list_jobs(s, {"view": ["all"], "q": ["Security"]})["jobs"][0]
    assert card["family"] == "security"


@pytest.mark.parametrize("jd", [
    # Microsoft's internship eligibility page
    "Candidate must be returning to school for 1 full academic term post internship.",
    # HII Ingalls
    "Attend a college/university in an engineering program in the fall following the internship.",
    # CIA
    "Attending school on a full-time basis before/following this internship.",
    # NSA, with no "after the internship"
    "Must be a college junior, senior, or graduate student with at least one semester remaining.",
    # RTX
    "Must be actively enrolled through completion of the internship / co-op session.",
    # Amazon's window says "conferral", not "graduate"
    "Expected degree conferral date between October 2027 - September 2029.",
    # A later class named outright
    "This program is for the Class of 2028.",
])
def test_employer_wordings_from_the_research_are_knocked_out(jd):
    kos = S.find_knockouts(jd, "Software Engineer Intern")
    assert S.RETURN_KNOCKOUT in kos or S.GRAD_KNOCKOUT in kos, jd


@pytest.mark.parametrize("jd", [
    "At least 3 semesters remaining at the time the internship ends is preferred.",
    "Open to the Class of 2027 and the Class of 2028.",
    "Final graduation date of May 2027 or later.",              # Amazon new grad
    "Expected degree conferral date between December 2026 and June 2027.",
])
def test_and_these_stay_open(jd):
    assert S.find_knockouts(jd, "Software Engineer Intern") == [], jd


@pytest.mark.parametrize("title", [
    "Leadership Development Program - Engineering, Software (Starts June 2027)",
    "Software Engineer - ELDP", "Software Engineer, New Professionals",
])
def test_defense_cohort_programs_are_new_hire_roles(title):
    assert S.title_verdict(title) == (1.0, "early_career"), title
