"""Tier S: startups."""
from jobfinder import config
from jobfinder.score import TIER_WEIGHT, best_tier, tier_weight

POLLABLE = {"greenhouse", "ashby", "lever", "rippling", "workable", "smartrecruiters", "paylocity"}


def test_startup_weight_sits_between_generalist_and_security():
    assert TIER_WEIGHT["C"] < TIER_WEIGHT["S"] < TIER_WEIGHT["B"]


def test_a_security_startup_keeps_the_security_weight():
    assert tier_weight("S,A") == TIER_WEIGHT["A"]
    assert best_tier("S,A") == "A"
    assert best_tier("S,F") == "S"


def test_registry_has_startups_on_pollable_boards():
    rows = config.companies(tiers=["S"])
    assert len(rows) >= 100
    for c in rows:
        assert c["platform"] in POLLABLE | {"workday", "html_list"}, c["name"]


def test_lookalike_slugs_are_not_used():
    by_name = {c["name"]: c for c in config.companies(tiers=["S"])}
    assert by_name["Merge Labs"]["slug"] == "Merge Labs"   # 'merge' is Merge.dev
    assert by_name["Figure AI"]["slug"] == "figureai"      # 'figure' is a fintech
    assert "Radiant" not in by_name                         # 'radiant' is a UK firm
