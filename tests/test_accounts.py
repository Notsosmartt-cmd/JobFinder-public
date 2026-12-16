import json

import pytest

from jobfinder import accounts as A
from jobfinder import mail
from jobfinder.store import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    mail.ensure_schema(s)
    return s


def _job(store, jid, company, url, applied_at=None, status="new"):
    store.db.execute(
        "INSERT INTO jobs (id, company, company_norm, title, title_norm, url, source, first_seen, last_seen, "
        "applied_at, status) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (jid, company, company.lower(), "Software Engineer", "software engineer", url, "test",
         1, 2, applied_at, status))


def _mail(store, mid, from_addr, subject, when=1_790_000_000, company_guess=None):
    store.db.execute(
        "INSERT INTO email_events (id, from_addr, subject, received_at, kind, archived_at, company_guess) "
        "VALUES (?,?,?,?,?,?,?)", (mid, from_addr, subject, when, "unknown", when, company_guess))


@pytest.mark.parametrize("url,key", [
    ("https://capitalone.wd12.myworkdayjobs.com/en-US/Capital_One/job/McLean-VA/Engineer_R123", "workday:capitalone"),
    ("https://gdit.wd5.myworkdayjobs.com/External_Career_Site/job/x", "workday:gdit"),
    ("https://wd5.myworkday.com/icf/d/inst/1$9925/9925$123.htmld", "workday:icf"),
    ("https://wd3.myworkdaysite.com/recruiting/nnsy/External/job/x", "workday:nnsy"),
    ("https://acme.taleo.net/careersection/2/jobdetail.ftl?job=1", "taleo:acme"),
    ("https://careers-saic.icims.com/jobs/123/job", "icims:saic"),
    ("https://eihu.fa.us8.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX/job/1", "oracle:eihu"),
    ("https://career4.successfactors.com/career?company=NNS&career_job_req_id=5", "successfactors:nns"),
])
def test_site_of_finds_the_account_scope(url, key):
    assert A.site_of(url)["key"] == key


@pytest.mark.parametrize("url", [
    "https://boards.greenhouse.io/acme/jobs/1", "https://jobs.lever.co/acme/1",
    "https://jobs.ashbyhq.com/acme/1", "not a url", ""])
def test_sites_without_accounts_are_none(url):
    assert A.site_of(url) is None


def test_mail_sender_names_the_workday_tenant():
    site, status = A.mail_site("capitalone@otp.workday.com", "Verify your candidate account")
    assert site["key"] == "workday:capitalone" and status == "confirmed"
    site, status = A.mail_site("GDIT@otp.workday.com", "Reset your password for your candidate account")
    assert site["key"] == "workday:gdit" and status == "confirmed"
    site, status = A.mail_site("icf@myworkday.com", "Create Candidate Home Account!")
    assert site["key"] == "workday:icf" and status == "invited"
    site, status = A.mail_site("Northrop Grumman <ngc@myworkday.com>", "Thanks for your application to Northrop Grumman")
    assert site["key"] == "workday:ngc" and status == "likely"
    site, status = A.mail_site("myworkday@cmegroup.com", "Verify your candidate account")
    assert site["key"] == "workday:cmegroup"
    assert A.mail_site("recruiting@acme.com", "Thanks for your application") is None
    assert A.mail_site("capitalone@otp.workday.com", "Your weekly job alert") is None


def test_seed_builds_the_record_from_mail_and_applied_postings(store):
    _job(store, "j1", "Capital One", "https://capitalone.wd12.myworkdayjobs.com/x/job/1", applied_at=1_780_000_000)
    _job(store, "j2", "GDIT", "https://gdit.wd5.myworkdayjobs.com/External_Career_Site/job/2", applied_at=1_781_000_000)
    _job(store, "j3", "Acme", "https://boards.greenhouse.io/acme/jobs/3", applied_at=1_781_000_000)
    _mail(store, "m1", "capitalone@otp.workday.com", "Verify your candidate account")
    _mail(store, "m2", "blackrock@otp.workday.com", "Verify your candidate account", company_guess="BlackRock")
    store.db.commit()
    c = A.seed(store)
    assert c["new"] == 3
    recs = {r["key"]: r for r in A.list_accounts(store)}
    assert recs["workday:capitalone"]["status"] == "confirmed"      # applied, then verify mail raised it
    assert recs["workday:capitalone"]["company"] == "Capital One"
    assert recs["workday:gdit"]["status"] == "likely"
    assert recs["workday:blackrock"]["company"] == "BlackRock"
    assert "greenhouse:acme" not in recs
    # Running again adds nothing (four pieces of evidence, all already held).
    assert A.seed(store) == {"new": 0, "raised": 0, "kept": 4}


def test_owner_status_is_never_overwritten(store):
    A.set_status(store, "workday:gdit", "none", notes="never made one")
    _job(store, "j2", "GDIT", "https://gdit.wd5.myworkdayjobs.com/x/job/2", applied_at=1_781_000_000)
    _mail(store, "m1", "GDIT@otp.workday.com", "Verify your candidate account")
    store.db.commit()
    A.seed(store)
    rec = A.lookup(store, "https://gdit.wd5.myworkdayjobs.com/x/job/9")
    assert rec["status"] == "none" and rec["status_source"] == "owner"


def test_lookup_answers_sign_in_or_create(store):
    _mail(store, "m1", "pnc@otp.workday.com", "Verify your candidate account")
    store.db.commit()
    A.seed(store)
    assert A.lookup(store, "https://pnc.wd5.myworkdayjobs.com/External/job/1")["status"] == "confirmed"
    unknown = A.lookup(store, "https://newco.wd1.myworkdayjobs.com/External/job/1")
    assert unknown["status"] == "unknown" and not unknown["known"]
    assert A.lookup(store, "https://eihu.fa.us8.oraclecloud.com/hcmUI/x")["status"] == "passwordless"
    assert A.lookup(store, "https://jobs.lever.co/acme/1") is None


def test_no_secret_can_be_stored(store):
    with pytest.raises(ValueError):
        A.set_status(store, "workday:x", "confirmed", login_hint="my password is hunter2")
    rec = A.record_created(store, "https://newco.wd1.myworkdayjobs.com/x", "me@example.com",
                           "jobfinder:workday:newco")
    assert rec["credential_ref"] == "jobfinder:workday:newco" and rec["status"] == "confirmed"
    cols = {r[1] for r in store.db.execute("PRAGMA table_info(site_accounts)")}
    assert not any("pass" in c or "secret" in c for c in cols)
    assert json.dumps(rec).count("hunter2") == 0
