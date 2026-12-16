"""Only U.S. postings reach the apply bot. The stored `us` of a row is what the classifier said when the row was first
seen; 26 open rows in Milan, Madrid, Mumbai, Mexico City, Nairobi, Canada and Qatar were still us=1."""
import pytest

from jobfinder.normalize import Job, is_us
from jobfinder.store import Store


@pytest.mark.parametrize("place,expected", [
    ("NYC", True), ("SF", True), ("SF; NYC", True), ("Bay Area", True),
    ("London, UK; NYC", True),                       # a posting that also lists an American office stays American
    ("Washington, DC", True), ("Delaware, VA", True), ("Remote - US", True),
    ("Milano", False), ("Madrid Castellana 85", False), ("India, Mumbai, 400079", False),
    ("Mexico, Mexico City, 11000", False), ("CAN - Sherwood Park AB T8A 4V2", False), ("Doha, QAT", False),
    ("London, United Kingdom +4", None),             # a truncated foreign list may hide an American place
    ("", None), ("Remote", None), ("Hybrid", None),
])
def test_the_classifier_reads_places_the_apply_bot_depends_on(place, expected):
    assert is_us(place) is expected


def test_a_row_stored_as_us_in_a_foreign_city_is_corrected_and_an_unknown_one_is_left(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    store.upsert([Job(company="Acme", title="Engineer", url="https://example.com/1", source="x", location="Milano"),
                  Job(company="Acme", title="Engineer", url="https://example.com/2", source="x", location="Delaware, VA"),
                  Job(company="Acme", title="Engineer", url="https://example.com/3", source="x", location="Remote")])
    store.db.execute("UPDATE jobs SET us = 1")                      # what an older classifier left behind
    store.db.commit()
    changed = store.reclassify_us()
    by_url = {r["url"]: r["us"] for r in store.db.execute("SELECT url, us FROM jobs")}
    assert by_url["https://example.com/1"] == 0                     # Milan is not American
    assert by_url["https://example.com/2"] == 1
    assert by_url["https://example.com/3"] == 1                     # "Remote" says nothing: the old value stays
    assert changed == 1
