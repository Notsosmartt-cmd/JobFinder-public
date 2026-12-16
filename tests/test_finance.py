"""Finance, fintech and crypto coverage."""
import asyncio
import time

import pytest
import yaml

from jobfinder import campus, config, score
from jobfinder.collectors import extra, workday
from jobfinder.normalize import Job
from jobfinder.render import brief
from jobfinder.store import Store
from jobfinder.web import server as web

NOW = int(time.time())
DAY = 86400
NAMES = {"goldman sachs", "capital one", "coinbase"}


# --- the registry ------------------------------------------------------------

def test_finance_names_are_sector_tagged_or_crypto(tmp_path):
    p = tmp_path / "sources.yaml"
    p.write_text(yaml.safe_dump({"companies": [
        {"name": "Big Bank", "tiers": ["A", "C"], "sector": "finance", "aliases": ["BB Financial"]},
        {"name": "Pay Co", "tiers": ["C"], "sector": "fintech"},
        {"name": "Chain Co", "tiers": ["X", "S"]},
        {"name": "Trade Co", "tiers": ["E"]},
        {"name": "Tech Co", "tiers": ["C"]},
    ], "unresolved": [{"name": "Watched Bank", "tiers": ["A"], "sector": "finance", "url": "x"}]}))
    from jobfinder.normalize import norm_company
    want = {norm_company(n) for n in ("Big Bank", "BB Financial", "Pay Co", "Chain Co", "Trade Co",
                                      "Watched Bank")}
    assert config.finance_names(p) == want
    assert norm_company("Tech Co") not in want


def test_the_real_registry_covers_the_banks_and_keeps_workday_sources_apart():
    names = config.finance_names()
    for firm in ("wells fargo", "morgan stanley", "citi", "goldman sachs", "american express",
                 "fidelity investments", "mastercard", "paypal", "usaa", "freddie mac", "fannie mae",
                 "navy federal credit union", "capital one", "jpmorgan chase", "coinbase", "paxos"):
        assert firm in names, firm
    seen = {}
    for c in config.companies(platforms=["workday"]):
        src = c.get("source") or f"workday:{c['tenant']}"
        assert src not in seen, f"{c['name']} and {seen[src]} share {src}"
        seen[src] = c["name"]
        # A second site's source must not start with the tenant's own source,
        # or close_missing_many (a prefix match) would close the main board.
        if c.get("source"):
            assert not c["source"].startswith(f"workday:{c['tenant']}")


# --- Workday: bank program searches ------------------------------------------------

def test_finance_boards_also_search_for_bank_program_titles():
    bank = {"tiers": ["A", "C"], "sector": "finance"}
    q = workday.queries_for(bank)
    assert q[-4:] == workday.FINANCE_QUERIES
    assert workday.query_cap(bank, "technology analyst") == workday.FINANCE_QUERY_CAP
    assert workday.query_cap(bank, "security engineer") == workday.QUERY_CAP
    assert not set(workday.FINANCE_QUERIES) & set(workday.queries_for({"tiers": ["A", "C"]}))


def test_a_second_workday_site_reports_its_own_source():
    company = {"name": "Fidelity Investments (campus)", "tenant": "fmr", "wd": "wd1", "site": "targeted",
               "source": "workday-campus:fmr", "tiers": ["A", "C"]}
    jobs = workday._to_jobs(company, [{"title": "Software Engineer Intern", "externalPath": "/job/Boston/SWE_R1",
                                      "locationsText": "Boston, MA"}])
    assert jobs[0].source == "workday-campus:fmr" and jobs[0].platform == "workday"


# --- Oracle: a large board is walked to the end ---------------------------------------

def _oracle_pages(total, sizes):
    class Resp:
        def __init__(self, reqs):
            self._d = {"items": [{"requisitionList": reqs, "TotalJobsCount": total}]}

        def raise_for_status(self):
            pass

        def json(self):
            return self._d

    class Client:
        offsets = []

        async def get(self, url):
            off = int(url.rsplit("offset=", 1)[1])
            Client.offsets.append(off)
            n = sizes[off // 200] if off // 200 < len(sizes) else 0
            return Resp([{"Id": f"{off + i}", "Title": "Software Engineer"} for i in range(n)])
    return Client()


def test_oracle_walks_a_stated_board_to_the_end_in_parallel():
    company = {"name": "JPMorgan Chase", "host": "h", "site": "CX_1001", "tiers": ["A"], "platform": "oracle_cloud"}
    client = _oracle_pages(7021, [200] * 35 + [21])
    jobs, complete = asyncio.run(extra._oracle(client, company))
    assert len(jobs) == 7021 and complete is True
    assert len(client.offsets) == 36


def test_oracle_short_first_page_is_not_the_end_when_the_board_says_more():
    """BNY's first page held 197 of 1,264 reqs."""
    company = {"name": "BNY", "host": "h", "site": "CX_1001", "tiers": ["A"], "platform": "oracle_cloud"}
    jobs, complete = asyncio.run(extra._oracle(_oracle_pages(1264, [197, 200, 200, 200, 200, 200, 64]), company))
    assert len(jobs) == 1261 and complete is True


def test_oracle_board_of_exact_pages_is_complete():
    company = {"name": "Even", "host": "h", "site": "CX", "tiers": ["A"], "platform": "oracle_cloud"}
    jobs, complete = asyncio.run(extra._oracle(_oracle_pages(1400, [200] * 7), company))
    assert len(jobs) == 1400 and complete is True


def test_workday_collect_counts_and_completes_each_site_under_its_own_source(monkeypatch):
    main = {"name": "Fidelity Investments", "platform": "workday", "tenant": "fmr", "wd": "wd1",
            "site": "FidelityCareers", "tiers": ["A", "C"]}
    camp = dict(main, name="Fidelity Investments (campus)", site="targeted", source="workday-campus:fmr")

    async def fake(targets):
        return [(main, workday._to_jobs(main, [{"title": "Software Engineer", "externalPath": "/job/A/x_R1"}] * 3), None, False),
                (camp, workday._to_jobs(camp, [{"title": "Software Engineer Intern", "externalPath": "/job/A/y_R2"}]), None, True)]
    monkeypatch.setattr(workday, "collect_async", fake)
    jobs, errors, counts, complete = workday.collect([main, camp])
    assert counts == {"workday:fmr": 3, "workday-campus:fmr": 1}
    assert complete == {"workday-campus:fmr"}          # the keyword-searched main board is not


def test_oracle_board_past_the_cap_is_a_partial_view():
    company = {"name": "Huge", "host": "h", "site": "CX", "tiers": ["A"], "platform": "oracle_cloud"}
    jobs, complete = asyncio.run(extra._oracle(_oracle_pages(20000, [200] * 100), company))
    assert len(jobs) == extra.ORACLE_MAX_PAGES * 200 and complete is False


# --- store: one board, several reqs, one title ---------------------------------------

def _req(n, title="Cybersecurity Engineer"):
    return Job(company="Jane Street", title=title, url=f"https://job-boards.greenhouse.io/janestreet/jobs/{n}",
               source="greenhouse:janestreet", platform="greenhouse", location="New York, NY",
               description=f"req {n}", tiers=["E"], variant="SEC")


def test_separate_reqs_with_one_title_keep_separate_rows():
    s = Store(":memory:")
    s.upsert([_req(1)], now=NOW - 30 * DAY)                    # folded together before
    s.upsert([_req(1), _req(2), _req(3)], now=NOW)
    rows = s.db.execute("SELECT fingerprint, first_seen FROM jobs ORDER BY fingerprint").fetchall()
    assert [r["fingerprint"] for r in rows] == ["gh:1", "gh:2", "gh:3"]
    assert {r["first_seen"] for r in rows} == {NOW - 30 * DAY}    # not news
    s.upsert([_req(1), _req(2), _req(3)], now=NOW + DAY)          # and stable
    assert s.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 3


def test_the_board_jd_replaces_a_stale_one_but_a_list_cannot():
    s = Store(":memory:")
    s.upsert([_req(1, title="Cybersecurity Engineer")], now=NOW - DAY)
    s.db.execute("UPDATE jobs SET description=?", ("internship text " * 40,))   # folded in before
    board = _req(1)
    board.description = "Graduating with a Bachelor's degree in Computer Science. " * 8
    s.upsert([board], now=NOW)
    assert s.db.execute("SELECT description FROM jobs").fetchone()[0].startswith("Graduating")
    teaser = _req(1)
    teaser.description = "Short teaser."
    s.upsert([teaser], now=NOW + 60)                        # a teaser does not replace it
    assert s.db.execute("SELECT description FROM jobs").fetchone()[0].startswith("Graduating")
    lst = Job(company="Jane Street", title="Cybersecurity Engineer", url=_req(1).url, source="tracker:simplify",
              platform="tracker", location="New York, NY", description="x" * 300, tiers=["E"])
    s.upsert([lst], now=NOW + 120)                          # a list's shorter text does not either
    assert s.db.execute("SELECT description FROM jobs").fetchone()[0].startswith("Graduating")


def test_one_req_reposted_under_a_new_id_still_relinks():
    s = Store(":memory:")
    s.upsert([_req(1)], now=NOW - DAY)
    s.upsert([_req(9)], now=NOW)
    assert [tuple(r) for r in s.db.execute("SELECT url FROM jobs")] == [
        ("https://job-boards.greenhouse.io/janestreet/jobs/9",)]


# --- the Finance & crypto list ------------------------------------------------------

@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "finance_names", lambda path=None: set(NAMES))
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 90 * DAY)
    srcs = ["greenhouse:gs", "greenhouse:c1", "greenhouse:cb", "greenhouse:other", "greenhouse:jump"]
    s.mark_sources_seen(srcs, NOW - 90 * DAY)

    def job(company, title, n, source, tiers=("A", "C"), description=""):
        return Job(company=company, title=title, url=f"https://jobs.example/{n}", source=source,
                   platform="greenhouse", location="New York, NY", description=description,
                   tiers=list(tiers), variant="SWE")
    s.upsert([
        job("Goldman Sachs", "Summer Analyst Intern - Americas - Engineering", 1, "greenhouse:gs"),
        job("Goldman Sachs", "Associate, Software Engineering", 2, "greenhouse:gs"),
        job("Goldman Sachs", "Quantitative Strategist Intern", 3, "greenhouse:gs"),
        job("Goldman Sachs", "Analyst - Software Engineering - Dallas", 4, "greenhouse:gs"),
        job("Capital One", "Cybersecurity Engineer", 5, "greenhouse:c1",
            description="About you: graduating with a Bachelor's degree in Computer Science in 2027."),
        job("Capital One", "Cloud Security Engineer", 6, "greenhouse:c1",
            description="Five years of experience securing AWS."),
        job("Coinbase", "Software Engineer Intern", 7, "greenhouse:cb", tiers=("X", "A")),
        job("Acme Software", "Software Engineer, New Grad", 8, "greenhouse:other", tiers=("C",)),
        job("Jump Trading", "Campus Software Engineer (Intern)", 9, "greenhouse:jump", tiers=("E",)),
    ], now=NOW - 40 * DAY)
    return s


def _titles(items):
    return [c["row"]["title"] for c in items]


def test_finance_list_is_bank_fintech_and_crypto_early_career_tech(store):
    titles = _titles(campus.finance_candidates(store))
    assert "Summer Analyst Intern - Americas - Engineering" in titles      # a program title
    assert "Analyst - Software Engineering - Dallas" in titles             # the bank's entry rank
    assert "Cybersecurity Engineer" in titles                              # the JD says new grad
    assert "Software Engineer Intern" in titles                            # crypto, tier X
    assert "Associate, Software Engineering" not in titles                 # mid-level rank
    assert "Quantitative Strategist Intern" not in titles                  # quant research
    assert "Cloud Security Engineer" not in titles                         # five years
    assert "Software Engineer, New Grad" not in titles                     # not a finance firm
    assert "Campus Software Engineer (Intern)" not in titles               # Jump is not in this fixture's names


def test_finance_list_ignores_age(store):
    item = next(c for c in campus.finance_candidates(store) if c["row"]["title"] == "Software Engineer Intern")
    assert item["fit"] >= 0.55


def test_web_view_and_brief_section(store, tmp_path):
    d = web.list_jobs(store, {"view": ["finance"]})
    kinds = {j["title"]: j["term"] for j in d["jobs"]}
    assert kinds["Summer Analyst Intern - Americas - Engineering"] == campus.KIND_INTERN
    assert kinds["Cybersecurity Engineer"] == campus.KIND_NEW_GRAD
    text = brief.render(store, tmp_path / "daily_brief.md", now=NOW)
    section = text.split("## Finance, fintech and crypto roles", 1)[1].split("\n## ", 1)[0]
    assert "Goldman Sachs" in section and "Coinbase" in section and "Acme Software" not in section


# --- scoring: a JD that addresses the new graduate ----------------------------------

@pytest.mark.parametrize("text,entry", [
    ("About You Graduating with a Bachelor's degree in Computer Science, Engineering", True),
    ("About You Graduating with a Bachelor’s degree in Information Systems", True),
    ("Currently pursuing a Bachelor's degree, graduating in May 2028", False),
    ("5+ years of experience securing cloud infrastructure", False),
])
def test_jd_that_addresses_a_graduating_candidate_is_entry_level(text, entry):
    assert score.entry_in_description(text) is entry


# --- scoring: bank title ranks -----------------------------------------------------

@pytest.mark.parametrize("company,title,entry", [
    ("Goldman Sachs", "Associate, Software Engineering", False),
    ("JPMorgan Chase", "Global Security Investigator - Associate", False),
    ("Capital One", "Associate Software Engineer", True),
    ("PwC", "Cybersecurity - Associate", True),
    ("Morgan Stanley", "Technology Analyst Program", True),
    # A bank's Summer Associate is the graduate-school internship; JPMorgan's ML Center of Excellence ones require "a
    # PhD or MS program". Undergraduates are Summer Analysts.
    ("Goldman Sachs", "Summer Associate - Engineering", False),
    ("Goldman Sachs", "Summer Analyst - Engineering", True),
    ("Navy Federal Credit Union", "Summer Associate Internship (Security Automation)", True),
])
def test_bank_associate_rank(company, title, entry):
    assert score.is_entry_level_title(title, company) is entry
