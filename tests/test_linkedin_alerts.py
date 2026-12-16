"""LinkedIn job-alert emails as a job source (collectors/linkedin_alerts.py)."""
import time
from email.message import EmailMessage

import pytest

from jobfinder import mail
from jobfinder.collectors import linkedin_alerts as la
from jobfinder.store import Store

# A made-up value in the shape LinkedIn uses; the collector must never store it.
TOKEN = "otpToken=ZmFrZS10ZXN0LXRva2Vu"

# jobalerts-noreply: header, cards separated by a rule, optional badge block.
ALERT = f"""Your job alert for associate in United States
New jobs match your preferences.

Associate Systems Engineer
MITRE
McLean, VA

1 company alum
View job: https://www.linkedin.com/comm/jobs/view/4471857175/?trackingId=abc&{TOKEN}

---------------------------------------------------------

Cybersecurity Analyst – Washington, DC
Cogent Communications
District of Columbia, United States

This company is actively hiring
Apply with resume & profile
View job: https://www.linkedin.com/comm/jobs/view/4471867265/?trackingId=def&{TOKEN}

---------------------------------------------------------

Associate Security Analyst - SOC
Lensa
United States
View job: https://www.linkedin.com/comm/jobs/view/4470000001/?trackingId=ghi

---------------------------------------------------------

See all jobs on LinkedIn:  https://www.linkedin.com/comm/jobs/search-results/?keywords=associate
"""

# jobs-noreply "similar jobs": section headings with a link, no badge block,
# and a bare city where the alert format prints "City, ST".
SIMILAR = """Expand your search

Recommendations based on your activity.

Data jobs
https://www.linkedin.com/comm/jobs/search-results/?keywords=data

Data Analyst
BECU
Virginia
View job: https://www.linkedin.com/comm/jobs/view/4432157500/?trackingId=x

---------------------------------------------------------

Cybersecurity Analyst, Junior
Booz Allen Hamilton
Rome
View job: https://www.linkedin.com/comm/jobs/view/4429122761/?trackingId=y
"""


def test_alert_cards_are_read_title_company_location():
    cards = la.parse(ALERT)
    assert [(c["title"], c["company"], c["location"]) for c in cards] == [
        ("Associate Systems Engineer", "MITRE", "McLean, VA"),
        ("Cybersecurity Analyst – Washington, DC", "Cogent Communications",
         "District of Columbia, United States"),
        ("Associate Security Analyst - SOC", "Lensa", "United States"),
    ]
    assert cards[0]["job_id"] == "4471857175"


def test_the_login_token_in_the_tracking_url_is_never_kept():
    for c in la.parse(ALERT):
        assert c["url"] == f"https://www.linkedin.com/jobs/view/{c['job_id']}/"
        assert "otpToken" not in c["url"] and "?" not in c["url"]


def test_similar_jobs_layout_skips_section_headings():
    cards = la.parse(SIMILAR)
    assert [(c["title"], c["company"]) for c in cards] == [
        ("Data Analyst", "BECU"), ("Cybersecurity Analyst, Junior", "Booz Allen Hamilton")]


def test_crlf_text_straight_off_the_wire_parses_the_same():
    assert la.parse(ALERT.replace("\n", "\r\n")) == la.parse(ALERT)


def test_text_without_cards_is_empty_not_an_error():
    assert la.parse("") == []
    assert la.parse("You have 3 new messages") == []


@pytest.mark.parametrize("loc,expected", [
    ("Rome", "Rome, United States"),        # Rome, NY - not Italy
    ("McLean, VA", "McLean, VA"),
    ("Toronto, ON", "Toronto, ON"),          # a comma means LinkedIn said where
    ("Remote", "Remote"),
    (None, None),
])
def test_bare_city_names_are_pinned_to_the_us(loc, expected):
    assert la.us_location(loc) == expected


def test_repost_aggregators_are_skipped_by_name_not_prefix():
    skips = ["lensa", "dice"]
    assert la.is_skipped("Lensa", skips)
    assert la.is_skipped("Dice - JW", skips)
    assert not la.is_skipped("Dicerna Pharmaceuticals", skips)
    assert not la.is_skipped("Insight Global", skips)   # staffing firm, a real employer


def test_a_registered_company_keeps_its_tiers():
    registry = {"caci": ["G", "F"], "mitre": ["C", "F"]}
    assert la.tiers_for("CACI International Inc", registry) == ["G", "F"]
    assert la.tiers_for("MITRE", registry) == ["C", "F"]
    assert la.tiers_for("Volexity", registry) == ["C"]


def _cfg():
    return {"linkedin_alerts": {"max_age_days": 45, "skip_companies": ["Lensa"]}}


def test_ingest_dates_rows_by_the_email_and_skips_aggregators(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    now = int(time.time())
    sent = now - 2 * 86400
    stats = la.ingest(store, [(sent, ALERT)], cfg=_cfg(), now=now)
    assert stats["cards"] == 3 and stats["new"] == 2
    assert stats["skipped_aggregators"] == 1
    rows = store.db.execute("SELECT * FROM jobs ORDER BY company").fetchall()
    assert [r["company"] for r in rows] == ["Cogent Communications", "MITRE"]
    for r in rows:
        assert r["first_seen"] == sent            # not "now": no fake freshness
        assert r["source"] == la.SOURCE
        assert r["fingerprint"].startswith("li:")
        assert r["score"] is not None


def test_emails_older_than_the_window_are_ignored(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    now = int(time.time())
    stats = la.ingest(store, [(now - 60 * 86400, ALERT)], cfg=_cfg(), now=now)
    assert stats["too_old"] == 1 and stats["new"] == 0
    assert store.db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_the_same_posting_from_jobspy_and_an_alert_is_one_row(tmp_path):
    from jobfinder.normalize import Job
    store = Store(str(tmp_path / "t.db"))
    now = int(time.time())
    store.upsert([Job(company="MITRE", title="Associate Systems Engineer",
                      url="https://www.linkedin.com/jobs/view/4471857175",
                      source="jobspy:linkedin", platform="jobspy",
                      location="McLean, Virginia, United States",
                      description="Full JD text from JobSpy.")], now=now - 86400)
    la.ingest(store, [(now, ALERT)], cfg=_cfg(), now=now)
    rows = store.db.execute(
        "SELECT sources, description FROM jobs WHERE company='MITRE'").fetchall()
    assert len(rows) == 1
    assert la.SOURCE in rows[0]["sources"] and "jobspy:linkedin" in rows[0]["sources"]
    assert rows[0]["description"] == "Full JD text from JobSpy."


def _raw(sender, text):
    m = EmailMessage()
    m["From"] = f"LinkedIn <{sender}>"
    m["Subject"] = "MITRE is hiring a Associate Systems Engineer"
    m["Message-ID"] = "<a@b>"
    m["Date"] = "Sat, 26 Sep 2026 09:00:00 +0000"
    m.set_content(text)
    return m.as_bytes()


def test_the_mail_parser_keeps_full_text_only_for_alert_senders():
    alert = mail._parse_rfc822(1, "INBOX", _raw("jobalerts-noreply@linkedin.com", ALERT))
    assert "View job" in alert.alert_text
    assert len(la.parse(alert.alert_text)) == 3
    other = mail._parse_rfc822(2, "INBOX", _raw("invitations@linkedin.com", ALERT))
    assert other.alert_text == ""


def test_a_poll_without_mail_credentials_notes_it_and_carries_on(monkeypatch, tmp_path):
    from jobfinder import cli
    monkeypatch.setattr(mail, "credentials", lambda: None)
    errors: list = []
    assert cli._poll_mail(Store(str(tmp_path / "t.db")), errors) == ""
    assert len(errors) == 1 and cli._is_expected(errors[0])


def test_one_alert_that_cannot_be_stored_does_not_end_the_mail_scan(tmp_path, monkeypatch):
    import sqlite3
    store = Store(str(tmp_path / "t.db"))
    now = int(time.time())
    real = store.upsert
    calls = []

    def flaky(jobs, now=None):
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.IntegrityError("UNIQUE constraint failed: jobs.id")
        return real(jobs, now=now)
    monkeypatch.setattr(store, "upsert", flaky)
    stats = la.ingest(store, [(now - 3600, ALERT), (now - 1800, ALERT)], cfg=_cfg(), now=now)
    assert stats["unstorable"] == 1 and stats["new"] > 0
