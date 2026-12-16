"""Registering a company must reach the rows that arrived before it did.

Simplify's tracker listed Binance's SWE intern on seed day, before Binance was in sources.yaml, so the row got the
tracker's generalist default (tier C)."""
from jobfinder.normalize import Job
from jobfinder.score import best_tier
from jobfinder.store import Store


def _store_with(company, tiers):
    s = Store(":memory:")
    s.set_meta("seeded_at", 1000)
    s.upsert([Job(company=company, title="Software Engineer Intern",
                  url="https://jobs.ashbyhq.com/binance.us/"
                      "c23e9aa3-0000-4000-8000-000000000000",
                  source="tracker:simplify-2027", platform="tracker",
                  location="Remote in USA", tiers=tiers)], now=5000)
    return s


def test_registering_a_company_reaches_rows_that_arrived_before_it():
    s = _store_with("Binance", ["C"])
    n = s.adopt_registry_tiers([{"name": "Binance", "tiers": ["X"]},
                                {"name": "Nobody Here", "tiers": ["A"]}])
    assert n == 1
    tier = s.db.execute("SELECT tier FROM jobs").fetchone()["tier"]
    assert tier == "C,X"
    assert best_tier(tier) == "X"


def test_adoption_is_idempotent():
    s = _store_with("Binance", ["C"])
    s.adopt_registry_tiers([{"name": "Binance", "tiers": ["X"]}])
    assert s.adopt_registry_tiers([{"name": "Binance", "tiers": ["X"]}]) == 0


def test_adoption_only_ever_widens_tiers():
    """A row never loses a weight it already had: union, not replacement."""
    s = _store_with("Leidos", ["A"])
    s.adopt_registry_tiers([{"name": "Leidos", "tiers": ["F"]}])
    tier = s.db.execute("SELECT tier FROM jobs").fetchone()["tier"]
    assert tier == "A,F"
    assert best_tier(tier) == "A"


def test_adoption_matches_the_normalized_company_name():
    s = _store_with("Gemini Inc.", ["C"])
    assert s.adopt_registry_tiers([{"name": "Binance", "tiers": ["X"]}]) == 0
    assert s.adopt_registry_tiers([{"name": "Gemini", "tiers": ["X", "A"]}]) == 1
    assert s.db.execute("SELECT tier FROM jobs").fetchone()["tier"] == "A,C,X"


def test_closed_rows_and_unregistered_companies_are_left_alone():
    s = _store_with("Binance", ["C"])
    s.db.execute("UPDATE jobs SET status='closed'")
    s.db.commit()
    assert s.adopt_registry_tiers([{"name": "Binance", "tiers": ["X"]}]) == 0
    assert s.adopt_registry_tiers([]) == 0
    assert s.adopt_registry_tiers(None) == 0


def test_aliases_and_unpolled_firms_carry_their_tiers(tmp_path):
    """Tracker rows file Wolverine, Akuna and SIG under other spellings; a
    watch-only firm (no API) still hands its tier to those rows."""
    from jobfinder import config
    entries = config.tier_entries()
    by = {c["name"]: c for c in entries}
    assert "Wolverine" in by["Wolverine Trading"]["aliases"]
    assert "Akuna Capital University" in by["Akuna Capital"]["aliases"]
    assert "E" in by["SIG"]["tiers"]
    assert "Susquehanna International Group (SIG)" in by["SIG"]["aliases"]
    assert by["Wolverine Trading"]["platform"] == "pinpoint"
