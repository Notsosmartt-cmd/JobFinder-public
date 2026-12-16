import time

import pytest

from jobfinder import campus, score
from jobfinder.normalize import Job, is_us
from jobfinder.render import brief
from jobfinder.store import Store
from jobfinder.web import server as web

NOW = int(time.time())


# --- the scoring defects -----------------------------------------------------

@pytest.mark.parametrize("loc,expected", [
    # Cut to a foreign first place: the rest may be American.
    ("London, United Kingdom +4", None),
    ("London, United Kingdom +2", None),
    ("Australia +7", None),
    # Cut to an American first place, or foreign throughout: unchanged.
    ("New York, NY +2", True),
    ("Montreal, QC, Canada; London, UK; Houston, TX +1", True),
    ("London, United Kingdom", False),
    ("Bangalore, India", False),
    # WorldQuant's Hanoi internship ranked as a US role until the city was known.
    ("Hanoi", False),
    ("Ho Chi Minh City, Vietnam", False),
    ("", None),
])
def test_a_truncated_location_list_is_unknown_not_foreign(loc, expected):
    assert is_us(loc) is expected


def _row(**kw):
    base = dict(id="x", title="Software Engineer, New Grad", description="", us=None,
                location="Chicago, IL", first_seen=NOW, tier="E", variant="SWE")
    return {**base, **kw}


def _value(**kw):
    return score.score_row(_row(**kw), now=NOW)[1]


def test_a_truncated_foreign_location_is_worth_half():
    home = _value(us=1)
    cut = _value(location="London, United Kingdom +4", us=0)       # stored by an older ingest
    cut_new = _value(location="London, United Kingdom +4", us=None)  # stored today
    foreign = _value(location="London, United Kingdom", us=0)
    assert home > 0.5
    assert cut == pytest.approx(home * score.TRUNCATED_GEO, abs=0.01)
    assert cut_new == cut
    assert foreign == pytest.approx(home * 0.05, abs=0.01)
    # A truncated list that starts American is a US posting.
    assert _value(location="New York, NY +2", us=1) == home


@pytest.mark.parametrize("title,expected", [
    ("New Grad 2026: Algorithm Developer", True),
    ("Entry Level C++ Software Engineer - December 2026 Graduates", True),
    ("Software Engineer - 2028 Grads", True),
    ("Class of 2026 Software Engineer", True),
    ("Algorithm Developer (Quant Research & Trading) – 2027 Grads", False),
    ("New Grad 2027: Trading System Engineer", False),
    ("Software Engineer - December 2027 Graduates", False),
    # A start year or a program year names no class.
    ("Graduate Software Engineer (2027)", False),
    ("Software Engineer (2026 Start)", False),
    ("Software Engineer, New Grad", False),
    ("2026-2027 New Grad Program", False),
    ("Full-Stack Software Engineer - Product - New Grad - 2026-2027", False),
    ("Software Engineer - New Grad 2026 or 2027", False),
    ("Software Engineer, 2026 / 2027 Grads", False),
    ("Software Engineer - New Grad 2025-2026", True),
    ("Summer 2027 IT Intern (May 2028 Graduates)", True),
    # A program for high-school students.
    ("High School Internship, Software Engineering (Summer 2027)", True),
    ("2027 High School Intern", True),
    ("", False),
])
def test_a_class_year_in_the_title_must_be_2027(title, expected):
    assert score.class_year_excludes_target(title) is expected


@pytest.mark.parametrize("title,family,weight", [
    # A trading firm's production engineers are infrastructure work, not support desk.
    ("Trading Operations Engineer Intern", "infra", 1.0),
    ("Trade Support Engineer Intern", "infra", 1.0),
    ("Campus Full Time 2027 - Trading Operations Engineer", "infra", 1.0),
    ("Trading Operations Engineer", "infra", 0.75),
    ("Senior Trading Operations Engineer", "infra", 0.05),
    # ...but support is still support without the trading word first.
    ("Support Engineer, New Grad", "non_tech", 0.02),
    ("Production Support Engineer Intern", "non_tech", 0.02),
    ("Technical Support Engineer, Trading Platform", "non_tech", 0.02),
    ("Trading Application Support", "non_tech", 0.15),
    ("Cloud Support Engineer Intern", "infra", 1.0),
])
def test_trading_production_engineers_are_infrastructure_roles(title, family, weight):
    assert score.role_family(title) == family
    assert score.merge_llm(title, None, "")[0] == pytest.approx(weight)


def test_the_title_knocks_out_a_row_with_no_description():
    assert score.find_knockouts("", "New Grad 2026: Algorithm Developer") == [score.CLASS_YEAR_KNOCKOUT]
    assert score.find_knockouts("", "New Grad 2027: Trading System Engineer") == []
    both = score.find_knockouts("Graduating between December 2027 and June 2028.",
                                "Software Engineer - 2026 Grads")
    assert score.CLASS_YEAR_KNOCKOUT in both and score.GRAD_KNOCKOUT in both


# --- the list ----------------------------------------------------------------

@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * 86400)
    s.mark_sources_seen(["greenhouse:flowdesk", "tracker:simplify-newgrad", "greenhouse:bigco"],
                        NOW - 90 * 86400)

    def job(title, n, company="Flowdesk Trading", location="Chicago, IL", tiers=("E",),
            source="greenhouse:flowdesk"):
        return Job(company=company, title=title, url=f"https://jobs.example/{n}", source=source,
                   platform="greenhouse", location=location, description="", tiers=list(tiers),
                   variant="SWE")

    # First seen 40 days ago and still listed: freshness alone would hold it at
    # the 0.1 floor. The last one dropped off its source a month ago.
    s.upsert([job("Software Engineer, New Grad", 1), job("Backend Developer, New Grad", 9)],
             now=NOW - 40 * 86400)
    s.upsert([
        job("Software Engineer, New Grad", 1),
        job("Software Engineer Intern - Summer 2027", 2),
        job("Quantitative Researcher Intern", 3),
        job("Quantitative Strategy Developer - New Grad", 4),
        job("New Grad 2026: Algorithm Developer", 5),
        job("Software Engineer - December 2026 Graduates", 6),
        job("Software Engineer - 2027 Grads", 7, location="London, United Kingdom +4",
            tiers=("C", "E"), source="tracker:simplify-newgrad"),
        job("Graduate Software Engineer", 8, location="London, UK"),
        job("Software Engineer, New Grad", 10, company="Bigco", tiers=("C",), source="greenhouse:bigco"),
        job("Senior Software Engineer", 11),
        job("Marketing Intern", 12),
        job("Systems Engineer, New Grad", 13),
        job("Trading Operations Engineer Intern", 14),
    ], now=NOW - 3600)
    s.db.execute("UPDATE jobs SET status='applied' WHERE url LIKE '%/13'")
    s.db.commit()
    return s


def _titles(items):
    return [c["row"]["title"] for c in items]


def test_candidates_are_open_early_career_roles_at_trading_firms(store):
    titles = _titles(campus.candidates(store))
    assert "Software Engineer, New Grad" in titles                  # a month old, still listed
    assert "Software Engineer Intern - Summer 2027" in titles
    assert "Quantitative Strategy Developer - New Grad" in titles   # builds software
    assert "Trading Operations Engineer Intern" in titles
    assert "Software Engineer - 2027 Grads" in titles               # London +4: half-known
    assert "Quantitative Researcher Intern" not in titles           # research, not engineering
    assert "New Grad 2026: Algorithm Developer" not in titles       # wrong class
    assert "Software Engineer - December 2026 Graduates" not in titles
    assert "Graduate Software Engineer" not in titles               # London, UK: foreign throughout
    assert "Senior Software Engineer" not in titles
    assert "Marketing Intern" not in titles
    assert "Systems Engineer, New Grad" not in titles               # already applied
    assert "Backend Developer, New Grad" not in titles              # gone from its source
    # The same title at a company that is not a trading firm stays out.
    assert [c["row"]["company"] for c in campus.candidates(store)
            if c["row"]["company"] == "Bigco"] == []


def test_research_titles_come_back_on_request(store):
    assert "Quantitative Researcher Intern" in _titles(campus.candidates(store, research=True))


def test_new_grad_roles_list_before_internships_at_the_same_fit(store):
    items = [c for c in campus.candidates(store) if c["row"]["title"] in
             ("Software Engineer, New Grad", "Software Engineer Intern - Summer 2027")]
    assert [c["kind"] for c in items] == [campus.KIND_NEW_GRAD, campus.KIND_INTERN]
    assert items[0]["fit"] == pytest.approx(items[1]["fit"])


def test_a_cut_location_ranks_below_the_same_role_at_home(store):
    fits = {c["row"]["title"]: c["fit"] for c in campus.candidates(store)}
    assert fits["Software Engineer - 2027 Grads"] == pytest.approx(
        fits["Software Engineer, New Grad"] * score.TRUNCATED_GEO, abs=0.01)


def test_fit_ignores_age(store):
    old = next(c for c in campus.candidates(store) if c["row"]["title"] == "Software Engineer, New Grad")
    assert old["fit"] >= 0.55, old["fit"]       # near 0.1 by stored score at 40 days


def test_web_view_lists_them_with_kind_and_fit(store):
    d = web.list_jobs(store, {"view": ["campus"]})
    kinds = {j["title"]: j["term"] for j in d["jobs"]}
    assert kinds["Software Engineer, New Grad"] == campus.KIND_NEW_GRAD
    assert kinds["Software Engineer Intern - Summer 2027"] == campus.KIND_INTERN
    assert "New Grad 2026: Algorithm Developer" not in kinds
    # A tracker row tagged "C,E" ties at 0.20 and would read as tier C.
    cut = next(j for j in d["jobs"] if j["title"] == "Software Engineer - 2027 Grads")
    assert cut["tiers"] == "C,E" and cut["tier"] == "E"
    # Search still narrows the view.
    d = web.list_jobs(store, {"view": ["campus"], "q": ["strategy"]})
    assert [j["title"] for j in d["jobs"]] == ["Quantitative Strategy Developer - New Grad"]


def test_brief_has_its_own_section(store, tmp_path):
    text = brief.render(store, tmp_path / "daily_brief.md", now=NOW)
    section = text.split("## Trading-firm campus roles", 1)[1].split("\n## ", 1)[0]
    assert "Software Engineer, New Grad" in section
    assert campus.KIND_NEW_GRAD in section
    assert "Flowdesk Trading" in section
    assert "2026" not in section
    assert "tier C" not in section        # the "C,E" tracker row is labeled E


def test_brief_says_when_apply_today_is_cut_at_60(tmp_path):
    s = Store(str(tmp_path / "cap.db"))
    s.set_meta("seeded_at", NOW - 90 * 86400)
    s.mark_sources_seen(["greenhouse:bigco"], NOW - 90 * 86400)
    # 65 employers, not one: a single employer is capped at rank.PER_COMPANY
    # rows (test_degree_and_rank.py), and this test is about the cut at 60.
    s.upsert([Job(company=f"Bigco {n}", title=f"Software Engineer, New Grad {n}",
                  url=f"https://jobs.example/{n}", source="greenhouse:bigco",
                  platform="greenhouse", location="Chicago, IL", description="",
                  tiers=["A"], variant="SWE") for n in range(65)], now=NOW - 3600)
    score.rescore_all(s, now=NOW)
    text = brief.render(s, tmp_path / "b.md", now=NOW)
    assert "60 of 65 to apply" in text.splitlines()[0]
    assert "Showing the best 60 of 65" in text
    # Under the cap the header is a plain count.
    s.db.execute("DELETE FROM jobs WHERE url LIKE '%/6_'")
    s.db.commit()
    assert "60 of" not in brief.render(s, tmp_path / "b2.md", now=NOW).splitlines()[0]
