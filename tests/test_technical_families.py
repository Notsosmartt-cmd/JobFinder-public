"""Technical roles that are not called "Software Engineer"."""
import pytest

from jobfinder.score import title_verdict, route_variant, names_a_discipline


# --- the family that was invisible -----------------------------------------

@pytest.mark.parametrize("title", [
    "Analytics Engineer Intern",        # the req that prompted this
    "Data Engineer Intern",
    "Data Science Intern",
    "Hardware Engineer Intern",
    "Firmware Engineering Intern",
    "FPGA Engineer Intern",
    "QA Automation Engineer Intern",
    "Compiler Engineer Intern",
    "Computer Engineering Intern",
    "iOS Developer Intern",
    "IT Intern",
])
def test_technical_internships_score_like_swe_internships(title):
    weight, rule = title_verdict(title)
    assert rule == "early_career", f"{title} -> {rule}"
    assert weight == 1.0


@pytest.mark.parametrize("title", [
    "Quantitative Developer Intern",
    "Financial Engineering Intern",
    "Risk Data Engineer, New Grad",
])
def test_technical_finance_roles_are_engineering(title):
    """The user's target list includes finance-adjacent technical work. NON_ENG
    matches `finance`/`risk analyst` broadly, so these need the override."""
    weight, rule = title_verdict(title)
    assert rule != "non_eng", f"{title} was suppressed as non-engineering"
    assert weight >= 0.75


def test_quant_research_is_kept_but_ranked_below_engineering():
    weight, rule = title_verdict("Quantitative Research Intern")
    assert rule == "quant_research" and weight == 0.30


def test_a_technical_title_gets_a_master_not_the_company_default():
    assert route_variant("Data Engineer Intern") == "SWE"
    assert route_variant("Analytics Engineer Intern") == "SWE"
    assert route_variant("Data Science Intern") == "AII"
    assert route_variant("Research Scientist Intern") == "AII"


# --- what the widening must not break --------------------------------------

@pytest.mark.parametrize("title", [
    "Sales Engineer Intern",
    "Solutions Engineer, Data Platform",
    "Technical Support Engineer, Data Platform",   # a suffix does not rescue it
    "Customer Success Intern",
    "Product Manager Intern",
    "Program Manager, Data Engineering",
    "Recruiting Coordinator Intern",
    "Marketing Analytics Intern",
])
def test_engineering_sounding_customer_facing_roles_stay_dead(title):
    """HARD_NON_ENG is the subset NON_ENG exists for: these carry engineering
    words and early-career markers, so without it they score 1.0."""
    assert title_verdict(title) == (0.02, "non_eng")


@pytest.mark.parametrize("title", [
    "Financial Analyst, Security Products",
    "Partner 18, Events Associate, Crypto",
    "Corporate Security Military Development Program",
])
def test_a_technical_sounding_word_is_not_a_discipline(title):
    """The override is deliberately narrower than `is_technical_title`. The SEC
    variant pattern matches a bare "security" and TECHNICAL_SECURITY a bare
    "crypt*" - right for picking a resume master, far too loose for overruling
    a non-engineering verdict. All three of these regressed on the first cut."""
    assert not names_a_discipline(title)
    assert title_verdict(title)[1] == "non_eng"


@pytest.mark.parametrize("title", [
    "Senior Data Engineer",
    "Staff Analytics Engineer",
    "Principal Hardware Engineer",
])
def test_seniority_still_outranks_the_new_families(title):
    assert title_verdict(title)[1] == "senior"


def test_non_technical_internships_are_not_promoted():
    """Widening the net must not turn every internship into a match. These are
    genuinely early-career and genuinely not for us, and stay at the 0.30
    "early_other" floor rather than rising to 1.0."""
    for title in ("Learning & Development Intern", "Treasury Intern",
                  "Credit Risk Intern"):
        weight, rule = title_verdict(title)
        assert rule in ("early_other", "non_eng"), f"{title} -> {rule}"
        assert weight <= 0.30
