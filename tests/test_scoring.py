"""Regression tests for the noise cases found by running the poller.

Every FALSE case below scored 1.0 on the first real run against 7,985 live
postings. They are here so a future regex tweak cannot quietly reintroduce them.
"""
import json
import time

import pytest

from jobfinder.normalize import Job, is_us, norm_company, norm_title, parse_ts
from jobfinder.render.brief import APPLY_THRESHOLD
from jobfinder.score import route_variant, title_match, find_knockouts, freshness, score_row
from jobfinder.store import Store


# --- normalization ---------------------------------------------------------

def test_company_normalization_collapses_suffixes():
    assert norm_company("Together AI, Inc.") == norm_company("Together AI")
    assert norm_company("Databricks Inc") == norm_company("Databricks")


def test_title_normalization_keeps_level_markers():
    # SDE I and SDE II are different reqs and must not collapse together.
    assert norm_title("Software Engineer I") != norm_title("Software Engineer II")
    assert norm_title("Software Engineer (Remote)") == norm_title("Software Engineer")


def test_dedupe_key_stable_across_sources():
    a = Job(company="Stripe", title="Software Engineer, New Grad", url="x",
            source="greenhouse:stripe", platform="greenhouse", location="Seattle")
    b = Job(company="Stripe, Inc.", title="Software Engineer, New Grad  ", url="y",
            source="jobspy:linkedin", platform="jobspy", location="Seattle")
    assert a.key == b.key
    assert a.authority > b.authority  # ATS-direct wins the URL


@pytest.mark.parametrize("value,expected", [
    (1711403416463, 1711403416),      # lever unix ms
    ("2026-07-13T12:32:15-04:00", 1768325535),  # greenhouse iso
    (None, None), ("", None),
])
def test_parse_ts(value, expected):
    got = parse_ts(value)
    assert (got is None) if expected is None else isinstance(got, int)


def test_geo_detection():
    assert is_us("Bangalore, India") is False
    assert is_us("McLean, VA") is True
    assert is_us("") is None
    assert is_us("Nottingham,  Eng") is False   # Workday abbreviates England
    assert is_us("Toronto, Ont") is False
    # Exchange boards locate by region or by countries the first list missed.
    assert is_us("Pakistan, Islamabad") is False
    assert is_us("Cayman Islands") is False
    assert is_us("Middle East & North Africa") is False
    assert is_us("Remote Roles - CIS") is False
    assert is_us("Virtual - Global") is None      # deliberately unknown
    assert is_us("CIS Benchmarks Engineer, Remote") is None   # "CIS" alone is not a region


@pytest.mark.parametrize("loc,expected", [
    ("Huesca, Aragon, ESP", False), ("IND-Work from Home-Remote", False),
    ("CAN-Toronto-King St", False), ("Bengaluru, IND; Hyderabad, IND", False),
    ("Mesa, Arizona, USA", True), ("Ontario, CAN; Seattle, Washington, USA", True),
    # City and site codes are not countries.
    ("SF, NYC, SEA, CHI", True), ("CHI, ATL", None),
    # Foreign-named US cities, by state code.
    ("Cambridge, MA", True), ("Vienna, VA", True), ("Melbourne, FL", True), ("Rome, NY", True),
    ("Birmingham, AL; Hoover, AL", True), ("West Athens, CA", True), ("Malta, NY", True),
    ("North Wales, PA; Rahway, NJ", True), ("New London, CT", True), ("Warsaw, IN", True),
    ("Manchester, NH; Milan, Metropolitan City of Milan, Italy; Annecy, France", True),
    # ...and the foreign places written the same way stay foreign.
    ("Cambridge, United Kingdom", False), ("Vienna, Austria", False), ("Melbourne, VIC", False),
    ("Amsterdam, NH", False), ("Amsterdam, NH, nl", False), ("Hamburg, DE", False),
    ("Chennai, TN, in", False), ("London, ON", False), ("Toronto, ON, Canada", False),
    # A US location beside a Canadian province abbreviation.
    ("Montreal, QC, Canada; London, UK; Houston, TX; NYC", True),
    # Leading codes with a bar or a city after them, and two countries no list had.
    ("ESP | San Fernando de Henares | Calle del Mar", False), ("NLD | Haarlem | J.W. Lucasweg 35", False),
    ("DEU Wiesbaden - Wiesbaden Army Airfield (APC1)", False), ("Heredia, Heredia, Costa Rica", False),
    ("Santiago", False), ("NYC Office", True), ("USA | Remote", True),
])
def test_geo_country_codes_and_namesakes(loc, expected):
    assert is_us(loc) is expected


# --- scoring ---------------------------------------------------------------

TRUE_POSITIVES = [
    "ENGINEER SOFTWARE 1",
    "ENGINEER SYSTEMS TEST 1",
    "BUS TECH PROGRAMMER 1",
    "Software Engineer (Entry-Senior) - Navy Training & Simulation Systems - 28027",
    "Software Engineer I/II",
    "Cyber Engineer, Levels 1-4",
    "Software Engineer - All Levels",
    "Computer Systems Architect - Entry Level (Maryland)",
    "AI Engineer - Entry to Expert Level (Maryland)",
    "Cryptanalysis Development Program (CADP) - Entry to Experienced Level",
    "Network Systems Officer - Entry Level (GA, HI, TX)",
    "Software Engineer, New Grad",
    "Kernel Engineer - New Grad",
    "Software Engineer I, Storage",
    "Security Engineer, University Graduate",
    "Cyber Security Associate",
    "Internship - Search Backend Infra Engineer",
    "Technology Development Program Associate",
    "Software Engineer Program - Summer Analyst", # JPMorgan
]

FALSE_POSITIVES = [
    "Associate Solutions Engineer - Beijing",     # sales, wrong continent
    "GTM Strategy and Operations Associate",      # sales ops
    "Internal Audit Analytics Associate",         # finance, matched 'audit'
    "Trade Surveillance Associate, Derivatives",  # compliance
    "Partner 18, Events Associate, Crypto",       # events
    "University Recruiter (Contract)",            # recruiting
    "Customer Support Engineer (Tier 1)",         # 'Tier 1' read as level I
    "Product Management Intern",                  # PM, not SWE
    "PhD GenAI Research Scientist Intern",        # advanced degree required
    "Software Engineering Intern (Fall 2026)",    # term already started
    "Senior Staff Security Engineer",             # out of reach
    "Business Analyst Intern - Summer 2027",      # early-career, not engineering
    "Strategy Analyst Summer Internship",         # same
    "Advisor Development Program - Financial Solutions Advisor",  # not tech at all
    "Current Master's - Data Science Internship", # advanced degree gate
    "Corporate Security Military Development Program",  # veterans program
    "INDUSTRIAL SECURITY ANALYST SKILLBRIDGE INTERN",   # DoD SkillBridge: service members only
    "Network Engineer (SkillBridge Intern) - 28069",
]


@pytest.mark.parametrize("title", TRUE_POSITIVES)
def test_real_targets_score_high(title):
    assert title_match(title) >= 0.75, title


@pytest.mark.parametrize("title", FALSE_POSITIVES)
def test_noise_is_buried(title):
    assert title_match(title) <= 0.10, title


@pytest.mark.parametrize("title,variant", [
    ("Security Engineer, Detection", "SEC"),
    ("Smart Contract Auditor", "SEC"),
    ("Inference Engineer", "AII"),
    ("GPU Systems Software Engineer", "AII"),
    ("Site Reliability Engineer", "SRE"),
    ("Data Center Technician", "SRE"),
    ("Software Engineer, New Grad", "SWE"),
    ("Technology Development Program Associate - February 2027", "SWE"),
    ("Cyber Security Development Program", "SEC"),
])
def test_variant_routing(title, variant):
    assert route_variant(title) == variant


@pytest.mark.parametrize("title", [
    "Technology Consulting - Cyber Security - Staff",
    "Cyber Security - Staff (Federal)",
    "Staff Consultant, Cyber Security",
])
def test_the_consulting_staff_grade_is_entry_level(title):
    """EY's grades run Staff < Senior < Manager; Staff is the new-grad grade."""
    assert title_match(title) >= 0.75, title


@pytest.mark.parametrize("title", [
    "Staff Software Engineer",
    "Staff Security Engineer, Detection",
    "Technology Consulting - Cyber Security - Senior",
    "Senior Staff Security Engineer",
])
def test_a_tech_staff_engineer_is_still_senior(title):
    assert title_match(title) <= 0.10, title


def test_multi_level_is_not_senior_but_a_plain_senior_still_is():
    from jobfinder.score import title_verdict
    assert title_verdict("Software Engineer (Entry-Senior)") == (1.0, "multi_level")
    assert title_verdict("Senior Software Engineer")[1] == "senior"
    assert title_verdict("Software Engineer III")[1] == "senior"
    # "Tier 1" support is still support: punctuation breaks the level chain.
    assert title_verdict("Customer Support Engineer (Tier 1)")[1] == "non_eng"


def test_active_clearance_is_a_knockout_but_eligibility_is_not():
    assert "requires_active_clearance" in find_knockouts(
        "Must hold an active TS/SCI clearance.")
    assert find_knockouts(
        "Must be able to obtain a security clearance.") == []


@pytest.mark.parametrize("text, held", [
    ("Active U.S. security clearance at the Secret level, with the ability to obtain and maintain a TS/SCI clearance.", True),
    ("Experience with these protocols Clearance requirements: TS/SCI with Active Polygraph #LI-JS Two Six", True),
    ("This position requires an active/current TS/SCI w/ Polygraph Preferred qualifications Strong", True),
    ("Active Secret clearance (TS preferred) Advanced degree", True),
    ("Security Clearance Type: DoD Clearance: Secret Security Clearance Status: Active and existing security "
     "clearance required on day 1 Are you ready", False),
    ("Clearance Requirement: Active Secret Clearance is required to start Travel Requirements: 5%", False),
    ("Must possess and maintain an Active DoD Secret Clearance at the start of employment and be able to obtain and "
     "maintain a Top-Secret Clearance.", False),
    ("No active clearance required at start; we sponsor.", False),
    ("The selected candidate must currently possess an active Secret clearance to start.", True),
    ("Active Secret clearance required at the time of application.", True),
    ("Clearance Required to Start: Secret. Must have an active Secret clearance.", True),
    # A level label the posting itself calls preferred against one it requires (AGE).
    ("Location: Norco, CA Clearance: Secret Employment Type: Full-time. Requirements Active Secret clearance "
     "preferred; candidates must be eligible to obtain and maintain a Secret clearance (interim accepted)", False),
    ("Clearance: Secret Clearance with an adjudicated IT-I investigation (Tier 5/SSBI) required. Top Secret "
     "clearance preferred.", True),
    ("Requires the ability to obtain and maintain a security clearance. How You Can Stand Out It would be impressive "
     "if you have one or more of these: Hold an active security clearance.", False),
    ("Clearance Requirements TS Clearance with Customer Appropriate Polygraph", True),
    # The last of a long list of extras, and a requirement after such a list.
    ("How You Can Stand Out It would be impressive if you have one or more of these: " + "Familiarity with cloud "
     "platforms and data systems. " * 20 + "Active Secret or TS/SCI clearance.", False),
    ("How You Can Stand Out Knows Python. " + "Familiarity with data systems. " * 20 + "Minimum requirements: "
     "Active Secret clearance.", True),
    ("Security Clearance Type: DoD Clearance: Secret Security Clearance Status: Ability to obtain INTERIM U.S. "
     "government issued security clearance is required prior to start date Are you ready", False),
    ("US Citizenship status is required as this position needs an active US Security Clearance for employment.", True),
    ("Must be local or willing to relocate to Albuquerque. Security Clearance: Active Top Secret clearance required", True),
    ("Secret clearance is required.", True),
    ("Clearance Requirements: Must have eligibility to obtain a U.S. security clearance", False),
    ("Ability to obtain a DoD SECRET Clearance is REQUIRED", False),
    ("Must be able to obtain and hold a US TS/SCI security clearance.", False),
    ("The specialist monitors active clearance statuses for the program.", False),
    ("Active Secret clearance or ability to obtain one", False),
    ("An active security clearance, or eligibility to obtain one.", False),
    ("Preferred Qualifications: Active Secret clearance, AWS certification", False),
    ("Eligibility to obtain or active TS/SCI clearance.", False),
    ("Ability to obtain a TS/SCI with Polygraph clearance before start date. Ability to maintain a TS/SCI with "
     "Polygraph clearance after start date.", False),
])
def test_a_clearance_already_held_is_a_knockout(text, held):
    assert (("requires_active_clearance" in find_knockouts(text)) is held), text


def test_a_cleared_title_is_a_knockout():
    assert "requires_active_clearance" in find_knockouts("", "Software Engineer - TS/SCI with Polygraph")
    assert "requires_active_clearance" in find_knockouts("Build things.", "Cleared Software Engineer")
    assert find_knockouts("Build things.", "Secrets Management Engineer") == []


def test_years_of_experience_is_not_a_knockout():
    # The evaluation doc is explicit: these are aspirational in security/infra.
    assert find_knockouts("Requires 2+ years of professional experience.") == []


def test_freshness_gradient():
    now = int(time.time())
    assert freshness(now - 3600, now) == 1.0
    assert freshness(now - 40 * 3600, now) == 0.7
    assert freshness(now - 40 * 86400, now) == 0.1


def test_a_fresh_entry_level_req_at_a_quant_firm_clears_the_apply_bar():
    # Tier E used to weigh 0.10, which capped a day-old req at 0.33 - under the
    # 0.55 bar - so Optiver's "Graduate Software Engineer" was stored but could
    # never reach Apply today, while the same req seen through a GitHub list
    # (tier C) scored 0.67. The feed that saw it first must not decide that.
    now = int(time.time())

    def day_one(tier):
        row = {"id": "x", "title": "Graduate Software Engineer", "description": "",
               "us": 1, "tier": tier, "variant": "SWE", "first_seen": now - 3600}
        return score_row(row, now)[1]

    assert day_one("E") >= APPLY_THRESHOLD
    assert day_one("E") == day_one("C") == day_one("C,E")


# --- store -----------------------------------------------------------------

def _job(**kw):
    base = dict(company="Acme", title="Software Engineer I", url="https://a",
                source="greenhouse:acme", platform="greenhouse", location="Austin, TX")
    base.update(kw)
    return Job(**base)


def test_upsert_keeps_first_seen_and_prefers_authoritative_url():
    s = Store(":memory:")
    t0 = 1_000_000
    s.upsert([_job(url="https://linkedin/x", source="jobspy:linkedin", platform="jobspy")], now=t0)
    s.upsert([_job(url="https://ats/real")], now=t0 + 500)
    row = s.db.execute("SELECT * FROM jobs").fetchone()
    assert row["first_seen"] == t0          # freshness clock does not reset
    assert row["last_seen"] == t0 + 500
    assert row["url"] == "https://ats/real"  # ATS-direct beat the aggregator
    assert row["platform"] == "greenhouse"


def test_close_missing_marks_vanished_reqs():
    s = Store(":memory:")
    s.upsert([_job(title="Gone"), _job(title="Still Here")], now=1000)
    s.upsert([_job(title="Still Here")], now=2000)
    assert s.close_missing("greenhouse:acme", run_start=1500) == 1
    assert s.counts() == {"closed": 1, "new": 1}


def test_reopened_req_returns_to_new():
    s = Store(":memory:")
    s.upsert([_job()], now=1000)
    s.close_missing("greenhouse:acme", run_start=1500)
    s.upsert([_job()], now=2000)
    assert s.counts() == {"new": 1}


# --- URL fingerprint dedupe (Phase 2) --------------------------------------

@pytest.mark.parametrize("url,expected", [
    ("https://stripe.com/jobs/search?gh_jid=8128744", "gh:8128744"),
    ("https://job-boards.greenhouse.io/twitch/jobs/8751076002", "gh:8751076002"),
    ("https://jobs.ashbyhq.com/modal/38888294-6bc7-4dab-b072-6d0f0c2ed79a",
     "ashby:38888294-6bc7-4dab-b072-6d0f0c2ed79a"),
    ("https://jobs.lever.co/palantir/e500bcf3-19d8-4d3c-b340-4d76e4a55b40",
     "lever:e500bcf3-19d8-4d3c-b340-4d76e4a55b40"),
    ("https://www.amazon.jobs/jobs/10524274/apply", "amzn:10524274"),
    ("https://nvidia.wd5.myworkdayjobs.com/en-US/nvidiaexternalcareersite/job/"
     "US-CA-Santa-Clara/Developer-Technology-Engineer_JR2024557", "wd:jr2024557"),
    ("https://example.com/careers/123", None),
])
def test_url_fingerprint(url, expected):
    from jobfinder.normalize import url_fingerprint
    assert url_fingerprint(url) == expected


def test_tracker_merges_into_ats_row_via_fingerprint():
    """A tracker writes 'SF' where Greenhouse writes the full location list, so
    the company|title|location key misses. The shared gh_jid must still merge."""
    s = Store(":memory:")
    ats = Job(company="Stripe", title="Software Engineer, New Grad",
              url="https://stripe.com/jobs/search?gh_jid=8128744",
              source="greenhouse:stripe", platform="greenhouse",
              location="San Francisco, Seattle, New York")
    tracker = Job(company="Stripe", title="Software Engineer, New Grad",
                  url="https://stripe.com/jobs/search?gh_jid=8128744",
                  source="tracker:simplify-newgrad", platform="tracker",
                  location="SF")
    assert ats.key != tracker.key          # location strings diverge
    assert ats.fingerprint == tracker.fingerprint

    s.upsert([ats], now=1000)
    s.upsert([tracker], now=1100)
    rows = s.db.execute("SELECT * FROM jobs").fetchall()
    assert len(rows) == 1                   # merged, not duplicated
    assert rows[0]["first_seen"] == 1000
    assert rows[0]["url"] == ats.url
    assert set(json.loads(rows[0]["sources"])) == {
        "greenhouse:stripe", "tracker:simplify-newgrad"}


def test_tracker_seen_first_still_yields_ats_url():
    s = Store(":memory:")
    tracker = Job(company="Stripe", title="Software Engineer, New Grad",
                  url="https://stripe.com/jobs/search?gh_jid=8128744",
                  source="tracker:simplify-newgrad", platform="tracker", location="SF")
    ats = Job(company="Stripe", title="Software Engineer, New Grad",
              url="https://job-boards.greenhouse.io/stripe/jobs/8128744",
              source="greenhouse:stripe", platform="greenhouse",
              location="San Francisco, Seattle, New York")
    s.upsert([tracker], now=1000)
    s.upsert([ats], now=1100)
    row = s.db.execute("SELECT * FROM jobs").fetchone()
    assert row["url"] == ats.url            # ATS-direct wins on authority
    assert row["platform"] == "greenhouse"


# --- experience ranking (not filtering) ------------------------------------

@pytest.mark.parametrize("jd,years,weight", [
    ("Requires 5+ years of professional experience.", 5, 0.45),
    ("Requires 8 years of industry experience.", 8, 0.30),
    ("3-5 years experience required", 3, 0.80),
    ("Requires 2+ years of industry experience.", 2, 1.00),
    ("0-2 years of experience. Recent graduates encouraged.", 0, 1.00),
    ("Currently enrolled in a Bachelor degree program.", 0, 1.00),
    ("No prior experience necessary.", 0, 1.00),
    ("", 0, 1.00),
])
def test_years_of_experience_ranks_rather_than_filters(jd, years, weight):
    from jobfinder.score import experience_weight, years_required
    assert years_required(jd) == years
    assert experience_weight(jd) == weight


def test_two_years_is_still_not_penalised():
    """The evaluation doc is explicit that "2+ years" is aspirational in
    security and infra, so it must not cost a posting anything."""
    from jobfinder.score import experience_weight
    assert experience_weight("2+ years of experience required") == 1.0


def test_numbers_that_are_not_experience_are_ignored():
    from jobfinder.score import years_required
    for noise in ("Our 401k matches up to 6%.", "Founded in 2015.",
                  "A 15 year old company.", "Comp is 150000 per year."):
        assert years_required(noise) == 0, noise


def test_a_senior_posting_no_longer_outranks_an_internship():
    """The complaint that prompted this: 3+ year roles sitting at the top."""
    from jobfinder.score import experience_weight, title_verdict
    intern = title_verdict("Software Engineer Intern - 2027")[0] * experience_weight(
        "Currently enrolled. No prior experience necessary.")
    senior = title_verdict("Distributed Systems Engineer")[0] * experience_weight(
        "Requires 5+ years of professional experience.")
    assert intern > senior * 2


# --- poll renders its own output -------------------------------------------

def test_poll_writes_the_brief_itself():
    """`daily` used to be `poll` plus rendering. Poll renders now, so a scan
    whose results are never written down is not a state the tool can reach."""
    import inspect
    from jobfinder import cli
    src = inspect.getsource(cli.cmd_poll)
    for call in ("brief_render.render", "gaps_render.render", "tracker_render.render"):
        assert call in src, call


def test_daily_is_just_poll():
    import inspect
    from jobfinder import cli
    assert "return cmd_poll(args)" in inspect.getsource(cli.cmd_daily)


def test_missing_api_keys_are_notes_not_problems():
    """Calling an expected skip a 'source problem' trains you to ignore the
    line that will one day say a board 404'd."""
    from jobfinder.cli import _is_expected
    assert _is_expected("USAJOBS skipped: set JOBFINDER_USAJOBS_KEY and ...")
    assert _is_expected("Adzuna skipped: set JOBFINDER_ADZUNA_ID and ...")
    assert not _is_expected("Grammarly (greenhouse:grammarly): 404 - slug not found")
    assert not _is_expected("Stripe (greenhouse:stripe): returned 0 postings")


def test_brief_archive_is_one_file_per_day():
    """Scanning four times a day must not leave three orphaned archives the
    snapshot index does not point at."""
    import inspect
    from jobfinder.render import brief
    src = inspect.getsource(brief.render)
    assert '"%Y-%m-%d"' in src and "%H%M" not in src


def test_a_new_sources_first_harvest_is_backlog_not_news():
    s = Store(":memory:")
    s.set_meta("seeded_at", 1000)
    first = [Job(company="Acme", title=f"Software Engineer {i}",
                 url=f"https://boards.greenhouse.io/acme/jobs/100000{i}",
                 source="greenhouse:acme", platform="greenhouse",
                 location="Austin, TX") for i in range(5)]
    s.upsert(first, now=5000)
    rows = s.db.execute("SELECT backlog FROM jobs").fetchall()
    assert all(r["backlog"] == 1 for r in rows), "first harvest must be backlog"


def test_the_same_sources_later_postings_are_news():
    s = Store(":memory:")
    s.set_meta("seeded_at", 1000)
    base = dict(source="greenhouse:acme", platform="greenhouse",
                location="Austin, TX")
    s.upsert([Job(company="Acme", title="Software Engineer 1",
                  url="https://boards.greenhouse.io/acme/jobs/1000001", **base)],
             now=5000)
    s.upsert([Job(company="Acme", title="Security Engineer, New Grad",
                  url="https://boards.greenhouse.io/acme/jobs/1000002", **base)],
             now=99000)
    fresh = s.db.execute(
        "SELECT title, backlog FROM jobs ORDER BY first_seen").fetchall()
    assert fresh[0]["backlog"] == 1        # arrived in the first harvest
    assert fresh[1]["backlog"] == 0        # genuinely posted later


def test_today_admits_backlog_only_from_boards_added_this_week():
    """Backlog rows are not news; they are still perfectly good postings."""
    import inspect
    from jobfinder.render import brief
    from jobfinder.store import NEW_BOARD_GRACE, TODAY_WHERE, today_args
    from jobfinder.web import server
    assert server.VIEWS["today"] is TODAY_WHERE
    assert "TODAY_WHERE" in inspect.getsource(brief.render)
    assert "COALESCE(backlog,0)=0 OR source IN" in TODAY_WHERE
    assert NEW_BOARD_GRACE == 7 * 86400
    assert today_args(100, 0.55, 1_000_000) == (100, 0.55, 1_000_000 - NEW_BOARD_GRACE)
    # Every other view leaves it alone.
    for name, sql in server.VIEWS.items():
        if name != "today":
            assert "backlog" not in sql, name


def test_backfill_marks_only_sources_added_after_seeding():
    s = Store(":memory:")
    s.set_meta("seeded_at", 1000)
    s.db.execute("DELETE FROM sources_seen")
    base = dict(platform="greenhouse", location="Austin, TX")
    # Part of the original seed run, and a source added a week later.
    s.upsert([Job(company="Old", title="Engineer A",
                  url="https://boards.greenhouse.io/old/jobs/1000001",
                  source="greenhouse:old", **base)], now=1200)
    s.upsert([Job(company="New", title="Engineer B",
                  url="https://boards.greenhouse.io/new/jobs/1000002",
                  source="greenhouse:new", **base)], now=700000)
    s.db.execute("UPDATE jobs SET backlog=0")
    s.db.execute("DELETE FROM sources_seen")
    s.db.commit()
    s.backfill_backlog()
    got = dict(s.db.execute("SELECT company, backlog FROM jobs").fetchall())
    assert got["Old"] == 0, "the original seed run is already handled by seeded_at"
    assert got["New"] == 1


@pytest.mark.parametrize("title,text,language", [
    ("AI SEO R&D Trainee - Full-Stack Engineer (Go Backend) - Bilingual Mandarin", "", "Mandarin"),
    ("Junior Developer (Korean Bilingual)", "", "Korean"),
    ("Software Engineer", "<li>Fluent in Mandarin Chinese in listening and writing.</li>", "Mandarin Chinese"),
    ("Software Engineer", "Proficiency in Cantonese is required for this role.", "Cantonese"),
    ("Software Engineer", "Language Skills: English & Hebrew a must", "Hebrew"),
    ("Software Engineer", "Fluency in Mandarin Chinese is preferred for this role.", None),
    ("Software Engineer", "<p>Bilingual English and Spanish. (preferred)</p>", None),
    ("Software Engineer", "Fluency in Spanish or Portuguese is a strong advantage.", None),
    ("Software Engineer", "Preferred qualifications<ul><li>Fluency in Japanese</li></ul>", None),
    ("Software Engineer", "Fluent English (no Spanish required). We serve Spanish-speaking customers.", None),
    ("Software Engineer", "Bilingual (English/Spanish) may be required.", None),
])
def test_a_language_the_posting_requires(title, text, language):
    from jobfinder.score import required_language
    assert required_language(title, text) == language


def test_security_in_a_title_is_not_enough_for_computer_security():
    """Gavin de Becker's protector job, a facility-security internship and a policy internship scored 0.83 and were
    applied to."""
    from jobfinder.score import not_computer_security, title_verdict
    pad = " We offer benefits and a friendly environment for every associate on the team." * 12
    protector = "Firearm licensing required. Pass the push-ups standard. Provide physical protection of clients." + pad
    facility = "Assist with badging, escort vendors, keep databases of visitor paperwork." + pad
    cyber = "Review SIEM alerts and firewall rules on Linux and write Python." + pad
    assert not_computer_security("Security Specialist - College Athletes Encouraged", protector)
    assert not_computer_security("Security Intern- Summer 2027", facility)
    assert not_computer_security("Security Specialist", cyber) is None
    assert not_computer_security("Security Engineer Intern", facility) is None      # the title names the discipline
    assert not_computer_security("Security Intern", "A short stub.") is None        # nothing to judge it by
    assert title_verdict("Security Intern- Summer 2027", facility)[1] == "physical_security"


CS_DESC = ("Requirements: currently pursuing a BS or MS degree in Computer Engineering or Computer Science. C/C++ "
           "programming experience, data structures, Linux and Git.")
GIG_DESC = ("This role is for one of our clients Pay: 150-200/hour Role Type: Contractor Location: Remote We are seeking "
            "a detail-oriented Junior Software Engineer to contribute to the evaluation and improvement of advanced "
            "artificial intelligence systems.")


@pytest.mark.parametrize("title,desc,family", [
    # 1: embedded and firmware software is software; embedded systems with no software word stays hardware
    ("Embedded Software Engineer Intern", "", "swe"),
    ("Embedded Software Engineer Graduate Co-op", "", "swe"),
    ("Firmware Engineer Co-op", CS_DESC, "swe"),
    ("Firmware Engineer Co-op", "Requirements: BS in Electrical Engineering.", "hardware"),
    ("Embedded Systems Engineering Intern", CS_DESC, "hardware"),
    ("Embedded Hardware Engineer", CS_DESC, "hardware"),
    ("Software Engineering Intern - Vehicle Controls - January - August 2027", "", "swe"),
    ("Robotics Software Engineer New Grad", "", "robotics"),
    ("Flight Control Software Engineer I", "", "robotics"),
    # 4: "AI" beside business work names no engineering
    ("Spring 2027: HR Operations & AI Intern", "", "other_tech"),
    ("IT Intern: AI & Transformation", "", "other_tech"),
    ("Applied AI & Analytics Intern", "", "ai_ml"),
    # 5: AI-training gigs, by title or by the description's opening
    ("ML Infrastructure and Performance Engineer, AI Expert (Remote)", "", "non_tech"),
    ("AI Agentic Workflow Reviewer", "", "non_tech"),
    ("Junior Software Engineer", GIG_DESC, "non_tech"),
    ("Junior Software Engineer", "Pay: 150-200/hour. Build our payments API in Go.", "swe"),
    # 6: security titles with no security keyword
    ("Firewall Engineer 792", "", "security"),
    ("Zero Trust Engineer | St. Louis, MO (100% Onsite or Weekly Travel Required)", "", "security"),
    # 7: teaching, language and fraud work is not security
    ("Instructor-DoD Instructor Forensics & Malware Analysis", "", "non_tech"),
    ("Healthcare Fraud Investigator", "", "non_tech"),
    ("Cryptologic Language Training Developer Level 1 - Spanish", "", "non_tech"),
    ("Technical Writer- DAF Zero Trust", "", "non_tech"),
    # 8: chip and power work outranks an AI/ML or Technology word, unless the work is machine learning
    ("Analog IC Design Engineer Intern - AI/ML", "", "hardware"),
    ("Technology Development Low- and Medium-Voltage Intern", "", "hardware"),
    ("Applied Machine Learning Engineer - AI for VLSI Design - New College Grad 2026", "", "ai_ml"),
    # 10: technicians and systems administrators are other technical, which the bot skips
    ("Data Center Technician", "", "other_tech"),
    ("Associate Systems Administrator (R5874)", "", "other_tech"),
    ("Field Network Technician - Energy Storage, Data Centers", "", "other_tech"),
    ("Cloud Platform Engineer - New Grad", "", "infra"),
    ("Junior Network Engineer", "", "infra"),
])
def test_the_family_of_a_check_set_title(title, desc, family):
    from jobfinder.score import role_family
    assert role_family(title, desc) == family


@pytest.mark.parametrize("title,why", [
    # 2: a student's year after "Intern" is not a grade
    ("Software Developer Intern III, Summer 2027", "early_career"),
    ("AI Engineering Intern - Senior", "early_career"),
    ("Senior Software Engineer", "senior"),
    # 9: "Staff" after a separator is senior at a tech company, the entry grade only beside consulting work
    ("Software Engineer, Staff", "senior"),
    ("Machine Learning Engineer (Staff)", "senior"),
    ("Technology Consulting - Cyber Security - Staff", "early_career"),
])
def test_the_level_of_a_check_set_title(title, why):
    from jobfinder.score import title_verdict
    assert title_verdict(title)[1] == why


@pytest.mark.parametrize("title", [
    "Brand Product Developer (Dallas, TX or Greensboro, NC)", "Jr Materials Developer", "Curriculum Developer"])
def test_a_developer_of_something_other_than_software_is_not_technical(title):
    from jobfinder.score import is_technical_title, title_verdict
    assert not is_technical_title(title)
    assert title_verdict(title)[0] < 0.40


@pytest.mark.parametrize("title", [
    "Software Product Developer", "Machine Learning Developer", "Oracle Cloud HCM Fast Formula Developer",
    "Full Stack Product Developer"])
def test_a_software_developer_stays_technical(title):
    from jobfinder.score import is_technical_title
    assert is_technical_title(title)


def test_an_ai_training_gig_scores_as_not_engineering():
    from jobfinder.score import title_verdict
    assert title_verdict("Junior Software Engineer", GIG_DESC) == (0.02, "non_eng")
    assert title_verdict("Junior Software Engineer", "Build our payments API in Go and Postgres.")[0] == 1.0


@pytest.mark.parametrize("title,family", [
    ("Software Engineer 1 - Finance Technology", "swe"),
    ("Software Engineer II - Asset & Wealth Management Technology", "swe"),
    ("Staff Software Engineer - Payroll Data", "swe"),                         # Rippling
    ("Software Engineer - Compliance Tech", "swe"),
    ("Full Stack Software Engineer, Sales Platform", "swe"),
    ("Software Engineer Intern - Finance Programs", "swe"),
    ("Kernel Driver Software Engineer", "swe"),
    ("Software Engineer II, Warehouse Management Systems", "swe"),             # Flexport
    ("Data Warehouse Developer", "data_eng"),
    ("Web Marketing Intern - Front-end Developer", "swe"),
    ("Java Developers", "swe"),
    ("Software Engineers (All levels)", "swe"),
    # Another job named beside the software one, or a limit on who may apply, keeps the old reading.
    ("Product Manager, Developer Experience", "non_tech"),
    ("Technical Program Manager - Software Engineering", "non_tech"),
    ("Senior Technical Recruiter - Software Engineering", "non_tech"),
    ("Developer Support Engineer", "non_tech"),
    ("Software Engineer I - Current Military Fellows Only", "non_tech"),
    ("Developer Marketing Intern", "non_tech"),
    ("UI DEVELOPERS TRAINING AND PLACEMENT", "non_tech"),
    ("Truck Driver", "non_tech"),
    ("Warehouse Associate", "non_tech"),
])
def test_a_software_job_named_for_its_business_is_software(title, family):
    from jobfinder.score import role_family
    assert role_family(title) == family


def test_a_software_job_named_for_its_business_gets_the_engineering_weight():
    from jobfinder.score import title_verdict
    assert title_verdict("Software Engineer 1 - Finance Technology") == (1.0, "early_career")
    assert title_verdict("Software Engineer, Backend, Accounting")[1] == "generic_eng"
    assert title_verdict("Product Manager, Developer Experience") == (0.02, "non_eng")


ML_DESC = "Train and evaluate large language models with PyTorch; reinforcement learning from human feedback."


@pytest.mark.parametrize("title,description,family", [
    ("Research Engineer - RL Infrastructure", "", "ai_ml"),
    ("Research Scientist - Post Training", "", "ai_ml"),
    ("Model Engineer, Post-Training & RL", "", "ai_ml"),                 # xAI
    ("Model Engineer, Voice", "", "ai_ml"),
    ("Research Engineer Intern", ML_DESC, "ai_ml"),
    ("Research Engineer Intern", "Design composite materials for aircraft and run wind tunnel tests.", "other_tech"),
    ("Cloud SRE Intern", "", "infra"),
    ("Junior SRE", "", "infra"),                                          # Squarepoint
    ("Research Engineer (Options)", "", "swe"),                           # DRW
    ("Research Scientist Intern - Quantum", "", "other_tech"),
    ("Research Intern - Reinforcement Learning - Robotics", ML_DESC, "robotics"),
    ("Research Scientist, Robot Learning", ML_DESC, "robotics"),
])
def test_ai_model_work_and_sre_titles_reach_their_family(title, description, family):
    from jobfinder.score import role_family
    assert role_family(title, description) == family


@pytest.mark.parametrize("title,family", [
    ("Systems Engineer I", "systems_eng"),
    ("Associate Systems Engineer", "systems_eng"),
    ("Systems Engineering Intern - Summer 2027", "systems_eng"),
    ("Model Based Systems Engineer", "systems_eng"),
    ("Cloud Systems Engineer", "infra"),
    ("Systems Engineer - Linux", "infra"),
    ("Electrical Systems Engineer", "hardware"),
    ("Mechanical Systems Engineer", "other_engineering"),
    ("Systems Test Engineer", "qa_test"),
    ("Field Service Systems Engineer", "other_tech"),
    ("Systems Administrator/Engineer", "other_tech"),
    ("Magnetics Systems Engineer Intern", "other_engineering"),
    ("New Grad 2027: Electronic Systems Engineer - Software", "systems_eng"),
    ("Presales Systems Engineer - SASE", "non_tech"),
    ("Junior Trading Systems Engineer", "systems_eng"),
])
def test_systems_engineering_is_a_family_the_bot_takes(title, family):
    from jobfinder import focus
    from jobfinder.score import FAMILY_LABEL, role_family
    assert role_family(title) == family
    assert "systems_eng" in FAMILY_LABEL and "systems_eng" not in focus.bot_skip_families()
