"""A graduation window is a range, not a year to scan for.

`grad_window_excludes_may_2027` is a hard zero."""
import pytest

from jobfinder.score import grad_window_excludes_target, find_knockouts, GRAD_KNOCKOUT

KO = GRAD_KNOCKOUT


@pytest.mark.parametrize("jd", [
    "graduating between December 2026 and June 2028",
    "expected graduation date in 2027",
    "must graduate by Spring 2027",
    "graduation dates of Fall 2026 through Summer 2028 are eligible",
    "graduation date of December 2026 or later",
    "graduating in May 2027",
    "for students graduating Spring 2027",
    # A start date next to the word is not a graduation bound.
    "Fall 2027 start date for new graduates",
    "graduating in May 2027 with a start date in Fall 2027",
    # Three real reqs that a looser rule zeroed: "start" in the NEXT sentence must not eat the upper bound (F5) ...
    "graduating between December 2026 and September 2027. Must be able to "
    "start no later than September 30, 2027.",
    # ... a typo'd "no later then" is still a ceiling ...
    "Expected graduation date no later then December 2028.",
    # ... and a negated "before" is a floor, not a ceiling.
    "Must be a current student and not graduate before September 2026.",
    # ... and a join date in the same sentence is not a graduation bound (IMC).
    "in your ultimate year of study graduating, and are seeking to join IMC "
    "full-time in February or August 2027",
    # ... a purpose clause after the bound is not a start date (OneImaging) ...
    "hiring Full Stack Software Engineers graduating between December 2026 "
    "and June 2027 to join our engineering team in Miami, starting May or June",
    # ... "not later then" is one more spelling of a ceiling ...
    "Graduation date not later then Dec.2029",
    # ... and the eligible clause can sit a long way after the word.
    "Program Start Dates: January 11, 2027, and June 14, 2027 Graduation "
    "Qualifications: Candidates should have completed their studies in 2025 or "
    "2026, or expect to finish between August 2026 and May 2027.",
])
def test_a_window_containing_may_2027_is_not_a_knockout(jd):
    assert not grad_window_excludes_target(jd), jd
    assert KO not in find_knockouts(jd)


@pytest.mark.parametrize("jd", [
    "with an expected graduation between December 2027 and June 2028",
    "anticipated graduation Fall 2027 or later",
    "candidates must graduate in 2026",
    "expected graduation between December 2024 and June 2026",
    "open to students graduating in 2029 or later",
    "graduation between May 2028 and May 2029",
])
def test_a_window_that_really_excludes_may_2027_still_knocks_out(jd):
    assert grad_window_excludes_target(jd), jd
    assert KO in find_knockouts(jd)


@pytest.mark.parametrize("jd", [
    "Enrolled in a 4-year college/university (or 2+2 program) or master's "
    "degree for Fall 2027",
    "must be returning to school in Fall 2027 after the internship",
])
def test_an_internship_that_wants_you_enrolled_in_fall_2027_is_out(jd):
    assert KO in find_knockouts(jd)


def test_no_graduation_requirement_is_not_a_knockout():
    assert not grad_window_excludes_target(
        "We hire year round. Send us your resume.")
    assert not grad_window_excludes_target("")


def test_a_graduation_mention_with_no_year_is_not_a_knockout():
    """"Upon graduation you will join a cohort" states no window at all."""
    assert not grad_window_excludes_target(
        "Upon graduation you will join a full-time cohort.")


def test_any_eligible_window_saves_the_posting():
    """Reqs commonly list several cohorts. One that fits is enough - throwing
    the posting away because another cohort does not fit is the expensive
    mistake, since a knockout is a hard zero rather than a ranking penalty."""
    jd = ("Track A: graduating between December 2024 and June 2026. "
          "Track B: graduating between December 2026 and June 2028.")
    assert not grad_window_excludes_target(jd)
