import pytest

from jobfinder.score import (SEC_FLOOR, TIER_WEIGHT, route_variant, score_row,
                             title_verdict)


@pytest.mark.parametrize("title", [
    "Security Consultant",
    "Security Investigator",
    "Threat Intelligence Analyst",
    "Security Engineer",
    "Security Researcher",
    "Security Research Engineer",
    "Incident Response Analyst",
    "Digital Forensics Analyst",
    "SOC Analyst I",
    "Malware Analyst",
    "Detection Engineer",
    "Cyber Threat Intelligence Analyst",
    "Fraud Investigator, Trust & Safety",
    "IAM Engineer",
])
def test_security_titles_route_to_the_security_master(title):
    assert route_variant(title) == "SEC", title


# --- the false positive found in the audit ---------------------------------

@pytest.mark.parametrize("title", [
    "Security Analyst - Financial Services",
    "Security Consultant - Risk & Resilience - Financial Services",
    "Cyber Security Engineer, Financial Services",
])
def test_financial_services_is_a_sector_not_a_role(title):
    """'Financial Services' names the client sector. It was tripping the
    non-engineering rule and burying bank security roles at 0.02."""
    weight, rule = title_verdict(title)
    assert rule != "non_eng", title
    assert weight >= 0.75


@pytest.mark.parametrize("title", [
    "Financial Advisor",
    "Financial Analyst, Security Products",
])
def test_actual_financial_roles_are_still_not_engineering(title):
    assert title_verdict(title)[1] == "non_eng"


# --- the tier-F floor -------------------------------------------------------

def _row(title, tier, variant=None, first_seen=None, desc=""):
    import time
    return {"id": "x", "title": title, "description": desc, "tier": tier,
            "variant": variant, "us": 1, "first_seen": first_seen or int(time.time()),
            "knockouts": "[]"}


def test_security_role_at_a_defense_contractor_is_not_buried_by_tier_f():
    """22 fresh, clean security postings sat at 0.17 because of company tier alone."""
    sec_at_f = score_row(_row("Security Engineer", "F"))[1]
    swe_at_f = score_row(_row("Software Engineer", "F"))[1]
    assert sec_at_f > swe_at_f * 3
    # Floored at tier B's weight, not promoted all the way to tier A.
    sec_at_a = score_row(_row("Security Engineer", "A"))[1]
    assert sec_at_f == pytest.approx(sec_at_a * SEC_FLOOR / TIER_WEIGHT["A"], abs=0.01)


def test_floor_does_not_lift_non_security_roles():
    assert score_row(_row("Software Engineer", "F"))[1] < 0.2


def test_floor_does_not_lower_an_already_high_tier():
    sec_a = score_row(_row("Security Engineer", "A"))[1]
    assert sec_a == pytest.approx(0.75, abs=0.01)


def test_scored_variant_is_the_routed_one():
    """The variant written back must be the one the floor was computed
    from - otherwise the brief could say 'SEC' while scoring as 'SWE'."""
    assert score_row(_row("Threat Intelligence Analyst", "G", variant="SWE"))[3] == "SEC"


@pytest.mark.parametrize("title", [
    "Business Intelligence Analyst Intern",          # BI, not threat intel
    "Forensic Data & Analytics Intern",              # accounting forensics
    "Workplace Investigator",                        # HR
    "Claims Investigations Specialist",              # insurance
])
def test_look_alike_titles_do_not_route_to_security(title):
    """Each of these scored 0.83 as SEC on the first widened pattern, because
    'intelligence analyst', 'forensic' and 'investigations' matched bare."""
    assert route_variant(title) != "SEC", title


def test_floor_is_title_only_not_description():
    """A JHU APL 'Data Scientist Intern' whose JD merely mentions security was
    being floored as if it were a security role."""
    sec_jd = "We build secure systems; security clearance preferred. " * 20
    r = _row("Software Engineer/Data Scientist Intern", "F", desc=sec_jd)
    assert score_row(r)[1] < 0.2


PHYSICAL_JD = (
    "Our Safe & Secure team. This is a boots-on-the-ground role. Use our "
    "Unified Security Platform to monitor live cameras and review footage. "
    "Trained and certified in first aid, CPR, and AED. Snow removal in winter. "
    "Must be able to lift up to 60 pounds. Requires standing for extended "
    "periods. 1-2 years in a customer service environment.")


@pytest.mark.parametrize("title", [
    "Security Associate - 3rd Shift",
    "Winter Security Associate",
    "Security Associate II",
    "Security Officer",
    "Security Guard",
    "Loss Prevention Specialist",
    "Safe & Secure Lead",
    "Asset Protection Associate",
    "Surveillance Operator",
])
def test_guarding_work_is_buried(title):
    weight, rule = title_verdict(title)
    assert rule == "physical_security", f"{title} -> {rule}"
    assert weight == 0.02


@pytest.mark.parametrize("title", [
    "Security Engineer",
    "Associate Security Engineer",
    "Application Security Engineer",
    "Product Security Engineer",
    "Cloud Security Engineer",
    "Offensive Security Engineer",
    "Security Software Engineer",
    "DevSecOps Engineer",
    "Vulnerability Research Engineer",
    "Exploit Development Engineer",
    "Detection and Response Engineer",
    "Threat Hunter",
    "Security Operations Center Analyst",
    "Cyber Threat Intelligence Analyst",
    "Malware Reverse Engineer",
    "Security Researcher",
    "Security Engineer, Red Team",
])
def test_technical_security_is_not_buried(title):
    weight, rule = title_verdict(title)
    assert rule != "physical_security", f"{title} -> {rule}"
    assert weight >= 0.75
    assert route_variant(title) == "SEC"


def test_a_bare_title_is_decided_by_the_job_description():
    """"Security Specialist II" gives nothing away; the 60lb lift does."""
    plain = title_verdict("Security Specialist II")[1]
    with_jd = title_verdict("Security Specialist II", PHYSICAL_JD)[1]
    assert plain != "physical_security"
    assert with_jd == "physical_security"


def test_a_technical_title_survives_a_physical_sounding_jd():
    """A JD mentioning a driver's license must not bury a Security Engineer."""
    weight, rule = title_verdict("Security Engineer", PHYSICAL_JD)
    assert rule != "physical_security" and weight >= 0.75


def test_the_model_cannot_rescue_a_guarding_job():
    from jobfinder.score import merge_llm
    confident = {"level": "entry", "variant": "SEC", "confidence": 1.0}
    weight, variant, why = merge_llm("Security Associate - 3rd Shift",
                                     confident, PHYSICAL_JD)
    assert weight == 0.02
    assert why.startswith("physical_security")


def test_the_sec_floor_does_not_lift_a_guard_at_a_defense_contractor():
    r = _row("Security Officer", "F", desc=PHYSICAL_JD)
    assert score_row(r)[1] < 0.05
