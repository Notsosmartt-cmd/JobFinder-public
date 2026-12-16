"""A renamed requisition must be allowed to change its title."""
from jobfinder.normalize import Job
from jobfinder.store import Store


def _job(title, *, source="greenhouse:acme", platform="greenhouse",
         location="NYC", url="https://acme.com/jobs/999?gh_jid=999",
         description=""):
    """Authority is derived from `platform` (greenhouse 100, jobspy 20), so the
    platform is how a test picks a more- or less-authoritative source."""
    return Job(
        company="Acme", title=title, location=location, url=url,
        source=source, platform=platform, description=description,
        tiers=["A"], variant="SWE", remote=False, posted_at=None,
    )


def test_the_same_board_renaming_a_req_updates_the_title(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    store.upsert([_job("Treasury Intern")])
    store.upsert([_job("Crypto Inventory Operations Intern")])

    rows = store.db.execute("SELECT title, title_norm FROM jobs").fetchall()
    assert len(rows) == 1, "the rename must not create a second row"
    assert rows[0]["title"] == "Crypto Inventory Operations Intern"
    assert "crypto" in rows[0]["title_norm"]


def test_a_lower_authority_source_cannot_retitle(tmp_path):
    """Aggregators routinely spell the same req differently. Letting whichever
    polled last win would make the title flap between runs."""
    store = Store(str(tmp_path / "t.db"))
    store.upsert([_job("Data Science Intern", source="greenhouse:acme")])
    store.upsert([_job("Data Science Intern - Strategy, Execution & Analytics",
                       source="jobspy:indeed", platform="jobspy")])

    rows = store.db.execute("SELECT title FROM jobs").fetchall()
    assert len(rows) == 1
    assert rows[0]["title"] == "Data Science Intern"


def test_a_higher_authority_source_may_retitle(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    store.upsert([_job("SWE Intern", source="jobspy:indeed", platform="jobspy")])
    store.upsert([_job("Software Engineer Intern, Platform",
                       source="greenhouse:acme")])

    rows = store.db.execute("SELECT title FROM jobs").fetchall()
    assert len(rows) == 1
    assert rows[0]["title"] == "Software Engineer Intern, Platform"


def test_a_rename_does_not_blank_the_location(tmp_path):
    """An incoming row with no location must not erase the one we have."""
    store = Store(str(tmp_path / "t.db"))
    store.upsert([_job("Treasury Intern", location="New York, NY")])
    store.upsert([_job("Crypto Inventory Operations Intern", location="")])

    row = store.db.execute("SELECT location FROM jobs").fetchone()
    assert row["location"] == "New York, NY"


def test_a_rename_keeps_the_row_identity_and_its_state(tmp_path):
    """The row id is a hash of company|title|location, so a rename would
    otherwise orphan the user's applied/dismissed state onto a dead row."""
    store = Store(str(tmp_path / "t.db"))
    store.upsert([_job("Treasury Intern")])
    jid = store.db.execute("SELECT id FROM jobs").fetchone()["id"]
    store.db.execute("UPDATE jobs SET status='applied' WHERE id=?", (jid,))
    store.db.commit()

    store.upsert([_job("Crypto Inventory Operations Intern")])
    row = store.db.execute("SELECT id, status FROM jobs").fetchone()
    assert row["id"] == jid, "the rename must not move the row"
    assert row["status"] == "applied", "the rename must not lose the decision"
