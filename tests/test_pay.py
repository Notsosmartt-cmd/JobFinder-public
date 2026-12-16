"""Salary answers from data (jobfinder/pay.py): ranges read from job
descriptions, the banked fallback, and how each becomes a form answer.
The wordings are copied from harvested postings."""
import pytest

from jobfinder import answers as A
from jobfinder import pay


@pytest.mark.parametrize("text,want", [
    ("Estimated Annual Pay Range $130,000 — $185,000 USD Verkada Is An Equal Opportunity Employer",
     (130000, 185000, "year")),
    ("The annual salary range for this position is $80,000.00-$133,000.00.", (80000, 133000, "year")),
    ("The base salary range for this role is $188,000 to $275,000.", (188000, 275000, "year")),
    ("discretionary year-end bonus. The annual base salary range for this position is $150,000 — $190,000 USD",
     (150000, 190000, "year")),
    ("The pay range for this role in California (excluding San Francisco Bay Area), Colorado, Illinois, New York, "
     "and Washington is between: $154,000 — $212,000 USD", (154000, 212000, "year")),
    ("Pay Range: San Jose, California | Salary: $149,365.00-198,500.00 per annum.", (149365, 198500, "year")),
    ("Salary: $120K - 150K base", (120000, 150000, "year")),
    ("Compensation: between $100,000 and $120,000 annually", (100000, 120000, "year")),
    ("The hourly pay range for this internship is $25 - $32/hr", (25, 32, "hour")),
    ("Pay rate $45.50/hr - $52.00/hr", (45.5, 52, "hour")),
])
def test_ranges_are_read_from_descriptions(text, want):
    r = pay.posted_range(text)
    assert r and (r["lo"], r["hi"], r["unit"]) == want, (text, r)


@pytest.mark.parametrize("text", [
    "We have raised $60M - $80M in Series C funding from top investors.",
    "The expected salary range for this role is $240,000 CAD - $300,000 CAD.",
    "Anticipated Base Salary Range $14,200 — $186,800 USD",            # a typo in the posting: not a range
    "We automate how over $275B in annualized spend flows through 85,000+ companies.",
    "Our customers range from $1 - $5 billion in revenue.",
])
def test_things_that_are_not_pay_ranges(text):
    assert pay.posted_range(text) is None, text


def test_state_and_kind():
    assert pay.state_of("Columbus, OH") == "OH"
    assert pay.state_of("McLean, Virginia, United States") == "VA"
    assert pay.state_of("Charleston, West Virginia") == "WV"
    assert pay.state_of("New York City") == "NY"
    assert pay.state_of("Remote") is None
    assert pay.kind_of("Software Engineering Intern (Summer 2027)") == "intern"
    assert pay.kind_of("Software Engineer I") == "full_time"


BANK = {"bands": {
    "full_time|SWE|OH": {"n": 20, "unit": "year", "p25": 85000, "p50": 98000, "p75": 115000,
                         "mean": 99000, "sd": 16000, "width": 0.4},
    "full_time|SWE|US": {"n": 400, "unit": "year", "p25": 95000, "p50": 115000, "p75": 135000,
                         "mean": 118000, "sd": 30000},
    "full_time|SEC|WV": {"n": 3, "unit": "year", "p25": 60000, "p50": 70000, "p75": 80000},
    "full_time|SEC|US": {"n": 90, "unit": "year", "p25": 80000, "p50": 95000, "p75": 110000},
    "intern|SWE|US": {"n": 120, "unit": "hour", "p25": 30, "p50": 40, "p75": 50, "mean": 41, "sd": 12},
}}


def test_the_bank_uses_the_state_only_with_enough_postings():
    b, why = pay.band_for({"title": "Software Engineer I", "location": "Columbus, OH", "variant": "SWE"}, BANK)
    assert b["p50"] == 98000 and "OH" in why
    b, why = pay.band_for({"title": "Security Analyst I", "location": "Charleston, WV", "variant": "SEC"}, BANK)
    assert b["p50"] == 95000 and "US" in why          # 3 WV postings is too few


def test_trimmed_stats_ignore_the_long_tail():
    xs = [90_000, 95_000, 100_000, 100_000, 105_000, 110_000, 400_000]
    mean, sd, kept = pay._trimmed(xs)
    assert kept == 6 and mean == 100_000 and sd < 7_000
    assert pay._skew(xs) > 2


@pytest.fixture()
def profile():
    p = A.load_profile(A.PROFILE_EXAMPLE)
    p["preferences"]["salary"] = "auto"
    return p


# $110,000-$130,000: midpoint $120,000, 1 SD = a quarter of the range = $5,000,
# so the default pick (+0.5 SD) is $122,500, shown as $123,000.
JOB = {"title": "Software Engineer, New Grad", "location": "McLean, VA", "variant": "SWE",
       "description": "<p>The base salary range for this role is $110,000 to $130,000.</p>"}
INTERN = {"title": "Software Engineering Intern", "location": "Austin, TX", "variant": "SWE",
          "description": "The hourly pay range for this internship is $25 - $32/hr"}


def ask(profile, label, job=JOB, kind="text", options=None):
    q = {"label": label, "kind": kind, "required": True}
    if options:
        q.update(kind="select", options=options)
    return A.resolve(q, profile, job=job)


def test_the_pick_is_standard_deviations_from_the_posted_midpoint(profile):
    r = ask(profile, "What are your salary expectations?")
    assert r["value"] == "$123,000" and "quarter of the range" in r["why"]
    assert ask(profile, "Desired salary", kind="number")["value"] == "123000"
    assert ask(profile, "Desired salary range")["value"] == "$120,000-$125,000"
    opts = ["90,000 to 100,000 USD", "100,000 to 110,000 USD", "110,000 to 120,000 USD", "120,000 to 130,000 USD"]
    # minimum = pick - 1 SD = $117,500
    assert ask(profile, "What is the minimum annual salary desired (in USD)?", options=opts)["value"] \
        == "110,000 to 120,000 USD"
    assert ask(profile, "Do you accept the listed salary range for this position?",
               options=["Yes", "No"])["value"] == "Yes"


def test_the_sd_setting_moves_the_pick_and_stays_in_the_range(profile):
    profile["preferences"]["salary_sd"] = 0
    assert ask(profile, "Expected salary")["value"] == "$120,000"
    profile["preferences"]["salary_sd"] = -1
    assert ask(profile, "Expected salary")["value"] == "$115,000"
    profile["preferences"]["salary_sd"] = 3          # past the top: held at the posted maximum
    assert ask(profile, "Expected salary")["value"] == "$130,000"


def test_pay_is_converted_to_the_unit_the_form_asks_for(profile):
    # annual posting, hourly question: $120,000 / 2,080 = $57.69, SD $2.40, pick $58.89 -> $59
    assert ask(profile, "What is your expected hourly rate?")["value"] == "$59 per hour"
    # annual posting, monthly question: pick $122,500 / 12 = $10,208 -> $10,200
    assert ask(profile, "What is your expected monthly salary?")["value"] == "$10,200 per month"
    # hourly posting ($25-$32), annual question: ($28.50 + 0.5 x $1.75) x 2,080 = $61,100 -> $61,000
    assert ask(profile, "Expected annual salary", job=INTERN)["value"] == "$61,000"
    # hourly posting, no unit in the question: stays hourly ($29.375 -> $29.50)
    assert ask(profile, "Salary Expectations?", job=INTERN)["value"] == "$29.50 per hour"
    # hourly options decide the unit even when the label does not say
    assert ask(profile, "Compensation expectations", job=INTERN,
               options=["$20-25/hr", "$25-30/hr", "$30-35/hr"])["value"] == "$25-30/hr"
    assert ask(profile, "Compensation expectations",
               options=["$40-50/hr", "$50-60/hr", "$60-70/hr"])["value"] == "$50-60/hr"


def test_auto_salary_falls_back_to_the_trimmed_bank(profile, monkeypatch):
    monkeypatch.setattr(pay, "load_bank", lambda path=None: BANK)
    job = {"title": "Software Engineer I", "location": "Columbus, OH", "variant": "SWE",
           "description": "No pay information here."}
    r = ask(profile, "Expected salary", job=job)
    assert r["value"] == "$104,000" and "OH" in r["why"] and "trimmed" in r["why"]   # 99,000 + 0.5 x 9,900
    intern = dict(INTERN, description="")
    assert ask(profile, "What is your expected hourly rate?", job=intern)["value"] == "$42.50 per hour"   # 41 + 0.5 x (41 x 0.32 / 4)


def test_numbers_only_and_other_currencies(profile, monkeypatch):
    monkeypatch.setattr(pay, "load_bank", lambda path=None: BANK)
    job = {"title": "Software Engineer", "location": "San Francisco", "variant": "SWE",
           "description": "The base salary range for this role is $150,000 to $170,000."}
    r = ask(profile, "What is your expected annual salary (USD, Gross Amount)? Please put numbers only.", job=job)
    assert r["value"] == "163000"
    r = ask(profile, "What is your expected annual salary (GBP, Gross Amount)? Please put numbers only.", job=job)
    assert r["action"] == "ask"
    assert pay.state_of("San Francisco") == "CA" and pay.state_of("Seattle") == "WA"


def test_without_auto_salary_still_asks_or_uses_the_text():
    p = A.load_profile(A.PROFILE_EXAMPLE)
    assert A.resolve({"label": "Salary expectations", "kind": "text", "required": True}, p, job=JOB)["action"] == "ask"
    p["preferences"]["salary"] = "$100,000"
    assert A.resolve({"label": "Salary expectations", "kind": "text", "required": True}, p,
                     job=JOB)["value"] == "$100,000"
