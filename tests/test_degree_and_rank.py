"""PhD-track titles, MS/PhD requirements in the JD, and the order of "Apply today" within a score."""
import json
import time

import pytest

from jobfinder import rank
from jobfinder.normalize import Job
from jobfinder.render import brief
from jobfinder.score import (ADVANCED_DEGREE_KNOCKOUT, advanced_degree_required,
                             bachelors_accepted, find_knockouts, title_verdict)
from jobfinder.store import Store
from jobfinder.web import server as web

NOW = int(time.time())


# --- research-track scientist titles ----------------------------------------

@pytest.mark.parametrize("title", [
    "Research Scientist Intern - GenAI Safety",
    "Research Scientist Intern - Robotic Control Policy",
    "Deep Learning Scientist Intern, LLM, Multimodal and Agentic AI - Summer 2027",
    "Applied Scientist Intern",
    "Machine Learning Scientist Intern",
    "Research Scientist Graduate",
])
def test_phd_track_title_without_a_jd_is_a_degree_program(title):
    assert title_verdict(title) == (0.03, "degree")


def test_phd_track_title_stays_when_the_jd_takes_a_bachelors():
    jd = ("Minimum qualifications: currently pursuing a Bachelor's, Master's or PhD "
          "in Computer Science. This internship runs Summer 2027.")
    assert bachelors_accepted(jd)
    assert title_verdict("Research Scientist Intern", jd) == (1.0, "early_career")


def test_phd_track_title_with_a_phd_jd_is_still_a_degree_program():
    jd = ("Bachelor's degree holders work with our team. Minimum qualifications: "
          "Currently has, or is in the process of obtaining, a PhD degree in "
          "Computer Science or a related field.")
    assert not bachelors_accepted(jd)
    assert title_verdict("Research Scientist Intern", jd)[1] == "degree"


@pytest.mark.parametrize("title", [
    "Data Scientist Intern",          # data science takes a bachelor's
    "Data Science Intern",
    "Research Engineer Intern",       # engineers are not scientists
    "Machine Learning Engineer Intern",
])
def test_neighbouring_titles_are_untouched(title):
    assert title_verdict(title) == (1.0, "early_career")


# --- an MS or PhD required by the JD ----------------------------------------

@pytest.mark.parametrize("sentence", [
    "Currently pursuing a Ph.D.",
    "What we need to see: Recently completed a MS or PhD in Computer Architecture.",  # NVIDIA NCG
    "What we need to see: Pursuing an MS or PhD degree in Computer Science.",
    "Minimum Qualification Currently in the process of obtaining a M.S., or PhD in "
    "Electrical Engineering, Computer Science, or related field.",
    "What it takes: Enrolled in a master’s degree or PhD program in Data Science.",
    "Enrolled in a graduate program (MS, PhD) in Statistics or Computer Science.",
    "Pursuing master's degree in GPU architecture, Computer Engineering or a related field.",
    "Required qualifications Enrolled in a PhD program with a concentration in EE or CS.",
])
def test_advanced_degree_requirements_are_knocked_out(sentence):
    jd = "About the role: build things. " + sentence
    assert advanced_degree_required(jd)
    assert ADVANCED_DEGREE_KNOCKOUT in find_knockouts(jd, "Software Engineer Intern")


@pytest.mark.parametrize("sentence", [
    "Currently pursuing a BS/BA, MS, or PhD in Computer Science or a related field.",
    "Currently pursuing a Bachelor's or Master's degree in Computer Science.",
    "Pursuing a degree in Computer Science (BS, MS, PhD).",
    "Pursuing Master's or PhD (preferred) in Computer Science or a related field.",
    "Students enrolled in PhD, MBA, or JD programs are not eligible to apply.",   # Galaxy
    "Pay depends on education level (undergrad): $21.00 as a freshman, $26.00 if "
    "pursuing a Master's or PhD.",                                          # JPL's pay table
    "Candidates must have mastery of Python and SQL.",
    "You will work with PhD researchers and master's students on our team.",
])
def test_bachelors_routes_and_non_requirements_stay(sentence):
    jd = "About the role: build things. " + sentence
    assert not advanced_degree_required(jd)


def test_a_preferred_section_is_not_a_requirement():
    jd = ("Minimum qualifications\nPursuing a Bachelor's degree in Computer Science.\n"
          "Preferred qualifications\nCurrently pursuing an MS in Computer Science.\n")
    assert not advanced_degree_required(jd)


# --- order within a score, and the per-employer cap -------------------------

JD = "Requirements: Python, SQL, Linux. " + "Build and run services. " * 12


def _row(**kw):
    base = {"id": kw.get("title", "x"), "company": "Acme", "title": "Software Engineer Intern",
            "location": "", "description": JD, "mirror_terms": "[]", "gaps": "[]",
            "score": 0.6667, "first_seen": NOW}
    base.update(kw)
    return base


def _mirror(present=0, add=0):
    return json.dumps([{"term": f"p{i}", "action": "present"} for i in range(present)]
                      + [{"term": f"a{i}", "action": "add"} for i in range(add)])


def test_resume_fit():
    assert rank.resume_fit(_row(description="")) is None
    assert rank.resume_fit(_row()) == 0.0
    assert rank.resume_fit(_row(mirror_terms=_mirror(present=3),
                                gaps=json.dumps([{"term": "AWS"}]))) == 0.75
    assert rank.resume_fit(_row(mirror_terms=_mirror(present=1, add=2))) == round(2 / 3, 4)


def test_ties_break_on_jd_then_fit_and_never_reorder_scores():
    rows = [
        _row(id="no-jd", description="", first_seen=NOW),
        _row(id="weak", mirror_terms=_mirror(present=1), gaps=json.dumps([{}, {}, {}])),
        _row(id="strong", mirror_terms=_mirror(present=4)),
        _row(id="higher", score=0.8333, description=""),
    ]
    assert [r["id"] for r in rank.ranked(rows)] == ["higher", "strong", "weak", "no-jd"]


def test_a_posting_that_states_its_level_goes_ahead_of_one_that_does_not(monkeypatch):
    plain = "Build and run services for the platform team. " * 10
    rows = [
        _row(id="plain-high", title="Software Engineer", description=plain, score=1.0, mirror_terms=_mirror(present=6)),
        _row(id="plain-says-0-2", title="Software Engineer", score=0.75,
             description=plain + " Requirements: 0-2 years of experience."),
        _row(id="intern", title="Software Engineer Intern", description=plain, score=0.75),
        _row(id="new-grad", title="Software Engineer, New Grad", description=plain, score=0.8333),
        _row(id="level-one", title="Software Engineer I", description=plain, score=0.8333),
        _row(id="all-levels", title="Software Engineer (All Levels)", description=plain, score=0.6667),
    ]
    order = [r["id"] for r in rank.ranked(rows)]
    assert order[-1] == "plain-high"
    assert set(order[:-1]) == {"plain-says-0-2", "intern", "new-grad", "level-one", "all-levels"}
    monkeypatch.setattr(rank, "STATED_LEVEL_FIRST", False)
    assert [r["id"] for r in rank.ranked(rows)][0] == "plain-high"


@pytest.mark.parametrize("title,stated", [
    ("Software Engineer Intern", True), ("Data Engineer Co-op", True), ("Software Engineer, New Grad", True),
    ("Junior Cybersecurity Analyst", True), ("SDET I", True), ("Software Engineer I/II", True),
    ("Application Developer Analyst - 2027 EDGE Program", True), ("Software Engineer - Associate (AWS)", True),
    ("Technology Consulting - Cyber Security - Staff", True), ("Software Engineer - Early Careers", True),
    ("Software Engineer", False), ("Security Engineer, Detection and Response", False),
    ("Software Engineer II", False), ("Infrastructure Engineer (DevOps)", False),
])
def test_says_entry_level_reads_the_title(title, stated):
    from jobfinder.score import says_entry_level
    assert says_entry_level(title, "") is stated


@pytest.mark.parametrize("title,stated", [
    ("Associate Director/Director, Inference Engineering", False),
    ("Avionics Production Engineer (Senior-Staff)", False),
    ("Senior Engineer I", False), ("Principal Software Engineer I - Snowhouse Foundation", False),
    ("Senior Associate - Software Engineering", False), ("Principal Associate, Data Science - Model Risk Office", False),
    ("2027 Principal Guidance Navigation Control Engineer - Dulles VA", False),
    ("Development Program Manager (Electrical Engineering)", False),
    ("University Recruiting Manager - Programs and Engagement", False),
    ("Machine Learning Engineer (II-III), Space Agentic AI", False),
    ("Staff Psychiatrist (MD or DO) - Remote | Full-Time or Part-Time", False),
    ("Principal Transmission Line Engineer (Part-time)", False),
    ("Part Time Branch Ambassador - NYC", False),
    # Student roles stay, whatever grade word sits in them.
    ("Product Manager Intern", True), ("Member of Technical Staff Intern", True),
    ("Machine Learning Engineer Intern - Lead Ads", True), ("Part-Time Student Software Developer", True),
    # A range that ends at Staff is a tech company's band, not the consulting entry grade.
    ("Full Stack Software Engineer (Mid-Staff)", False), ("RF Test Engineer (Senior - Staff)", False),
    ("Technology Consulting - Cyber Security - Staff", True),
    # An entry word or an entry-to-senior range beside a senior word still counts.
    ("Software Engineer (Entry-Senior)", True), ("Junior Product Lead", True),
])
def test_a_senior_grade_or_part_time_is_not_entry_level(title, stated):
    from jobfinder.score import says_entry_level
    assert says_entry_level(title, "") is stated


def test_a_senior_title_is_not_entry_level_by_its_description():
    from jobfinder.score import says_entry_level
    jd = "Requirements: Bachelor's degree and 0 years of experience. This is an entry-level position."
    assert says_entry_level("Sr. BMS Electrical Engineer, Power Electronics", jd) is False
    assert says_entry_level("Electrical Engineer, Power Electronics", jd) is True


def test_pick_caps_each_employer_and_collapses_city_duplicates():
    rows = ([_row(id=f"meta{i}", company="Meta", title=f"Research Intern {i}") for i in range(5)]
            + [_row(id="dup1", company="Schwab", title="Jr. Software Developer"),
               _row(id="dup2", company="Schwab", title="Jr. Software Developer"),
               _row(id="acme", company="Acme", title="Backend Engineer, New Grad")])
    picked, held = rank.pick(rows, limit=60)
    ids = [r["id"] for r in picked]
    assert sum(i.startswith("meta") for i in ids) == 2
    assert held == {"Meta": 3}
    assert sum(i.startswith("dup") for i in ids) == 1          # one card per req
    assert "acme" in ids


def test_a_second_board_of_one_employer_shares_its_cap():
    rows = [_row(id="main", company="Fidelity Investments", title="Leap Software Engineer"),
            _row(id="campus", company="Fidelity Investments (campus)",
                 title="Leap Software Engineer"),
            _row(id="other", company="Fidelity Investments (campus)", title="Leap Data Engineer"),
            _row(id="third", company="Fidelity Investments", title="Leap Security Engineer")]
    picked, held = rank.pick(rows, limit=60)
    assert len(picked) == 2                    # the repeated req is one card
    assert held == {"Fidelity Investments": 1}


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * 86400)
    s.mark_sources_seen(["greenhouse:acme", "tracker:list"], NOW - 90 * 86400)
    jobs = [Job(company="Bigco", title=f"{team} Engineer Intern",
                url=f"https://list.example/{i}", source="tracker:list", platform="tracker",
                location="Menlo Park, CA", description="", tiers=["A"], variant="SWE")
            for i, team in enumerate(["Backend", "Frontend", "Platform", "Data", "Security"])]
    jobs.append(Job(company="Acme", title="Software Engineer, New Grad",
                    url="https://acme.example/1", source="greenhouse:acme",
                    platform="greenhouse", location="Boston, MA", description=JD,
                    tiers=["C"], variant="SWE"))
    s.upsert(jobs, now=NOW - 3600)
    # Equal scores, so only the tie-break separates them.
    s.db.execute("UPDATE jobs SET score=0.6667, knockouts='[]', backlog=0")
    s.db.commit()
    return s


def test_brief_caps_one_employer_and_puts_the_read_jd_first(store, tmp_path):
    text = brief.render(store, tmp_path / "daily_brief.md", now=NOW)
    section = text.split("## Apply today", 1)[1].split("\n## ", 1)[0]
    assert section.count("**Bigco**") == rank.PER_COMPANY
    assert section.index("**Acme**") < section.index("**Bigco**")
    assert "Held back by the per-employer cap (in the web tab): Bigco 3." in section


def test_web_tab_orders_the_same_way_but_keeps_every_row(store):
    d = web.list_jobs(store, {"view": ["today"]})
    companies = [j["company"] for j in d["jobs"]]
    assert companies[0] == "Acme"
    assert companies.count("Bigco") == 5
