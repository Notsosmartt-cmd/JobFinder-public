"""Co-ops and off-cycle internships."""
import time

import pytest

from jobfinder import offcycle
from jobfinder.normalize import Job
from jobfinder.render import brief
from jobfinder.store import Store
from jobfinder.web import server as web

NOW = int(time.time())


@pytest.mark.parametrize("title,description,expected", [
    ("Software Engineering Co-op - Spring 2027", "", "Spring 2027"),
    ("Software Engineering Co-op_Spring 2027", "", "Spring 2027"),
    ("Winter 2027 Test Automation Engineer Co-op", "", "Winter 2027"),
    ("Software Engineer Intern (Winter/Spring 2027)", "", "Spring 2027"),
    ("Software Engineer Intern - January 2027 start", "", "Jan 2027"),
    ("Software Engineer Co-op", "", offcycle.NOT_STATED),
    # The title names a term, and it is not off-cycle.
    ("Software Engineering Intern - Summer 2027", "", None),
    ("Fall 2026 Software Co-op", "", None),
    ("Software Engineer Co-op - Fall 2027", "", None),
    # No term in the title: the first work term in the JD decides.
    ("Software Engineer Intern", "Our Spring 2027 internship runs January to May.", "Spring 2027"),
    ("Software Engineer Intern", "This Summer 2027 internship runs 12 weeks.", None),
    ("Software Engineer Co-op", "The co-op runs Summer 2027, June to December.", None),
    # A graduation date is not the work term.
    ("Software Engineer Intern", "Open to students graduating in Spring 2027 or later.", None),
    # A plain internship with no term is the summer internship it almost always is.
    ("Software Engineer Intern", "", None),
    # Not student roles.
    ("Software Engineer, New Grad", "Start in Spring 2027.", None),
    ("COOP Officer", "", None),
])
def test_term_of(title, description, expected):
    assert offcycle.term_of(title, description) == expected


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * 86400)
    s.mark_sources_seen(["greenhouse:acme"], NOW - 90 * 86400)

    def job(title, n, description=""):
        return Job(company="Acme", title=title, url=f"https://acme.example/jobs/{n}",
                   source="greenhouse:acme", platform="greenhouse", location="Boston, MA",
                   description=description, tiers=["C"], variant="SWE")

    # Found a month ago and still listed: freshness alone would hold it at the
    # 0.1 floor. The second one dropped off its source a month ago.
    s.upsert([job("Software Engineering Co-op - Spring 2027", 1),
              job("Backend Engineer Co-op - Spring 2027", 7)], now=NOW - 30 * 86400)
    s.upsert([
        job("Software Engineering Co-op - Spring 2027", 1),
        job("Software Engineer Co-op", 2),
        job("Software Engineering Intern - Summer 2027", 3),
        job("Marketing Co-op - Spring 2027", 4),
        job("Platform Engineer Co-op - Spring 2027", 5,
            "Requirements: candidates must return to school following the co-op."),
        job("Data Engineer Co-op - Winter 2027", 6),
    ], now=NOW - 3600)
    s.db.execute("UPDATE jobs SET status='applied' WHERE url LIKE '%/6'")
    s.db.commit()
    return s


def _titles(items):
    return [c["row"]["title"] for c in items]


def test_candidates_keep_open_technical_offcycle_postings_however_old(store):
    titles = _titles(offcycle.candidates(store))
    assert "Software Engineering Co-op - Spring 2027" in titles     # a month old
    assert "Software Engineer Co-op" in titles                      # term not stated
    assert "Software Engineering Intern - Summer 2027" not in titles
    assert "Marketing Co-op - Spring 2027" not in titles             # not technical
    assert "Platform Engineer Co-op - Spring 2027" not in titles     # knockout
    assert "Data Engineer Co-op - Winter 2027" not in titles         # already applied
    assert "Backend Engineer Co-op - Spring 2027" not in titles      # gone from its source


def test_fit_ignores_age(store):
    by_title = {c["row"]["title"]: c for c in offcycle.candidates(store)}
    old = by_title["Software Engineering Co-op - Spring 2027"]
    assert old["fit"] >= 0.55, old["fit"]          # it would sit near 0.1 by stored score
    assert old["term"] == "Spring 2027"


def test_web_view_lists_them_with_term_and_fit(store):
    d = web.list_jobs(store, {"view": ["offcycle"]})
    terms = {j["title"]: j["term"] for j in d["jobs"]}
    assert terms["Software Engineering Co-op - Spring 2027"] == "Spring 2027"
    assert terms["Software Engineer Co-op"] == offcycle.NOT_STATED
    assert "Software Engineering Intern - Summer 2027" not in terms
    # Search still narrows the view.
    d = web.list_jobs(store, {"view": ["offcycle"], "q": ["spring"]})
    assert [j["title"] for j in d["jobs"]] == ["Software Engineering Co-op - Spring 2027"]


def test_brief_has_its_own_section(store, tmp_path):
    text = brief.render(store, tmp_path / "daily_brief.md", now=NOW)
    section = text.split("## Co-ops and off-cycle internships", 1)[1].split("\n## ", 1)[0]
    assert "Software Engineering Co-op - Spring 2027" in section
    assert "Spring 2027" in section
    assert "Summer 2027" not in section
