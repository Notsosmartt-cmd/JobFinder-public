import time

from jobfinder.filler import queue, run
from jobfinder.store import Store

GH = "https://job-boards.greenhouse.io/stubhubinc/jobs/5027626101"
SERVICENOW = ("Minimum Qualifications: Currently pursuing a Bachelor's degree in Computer Science, or related field; "
              "with a graduation date no earlier than May 2028 Must be available to work full-time hours, for a 12-week "
              "period, either May – August or June – September in 2027 Experience in leveraging AI.")


def _add(store, jid, url, company, title, status="new", score_=0.9):
    now = int(time.time())
    store.db.execute("INSERT INTO jobs (id, company, company_norm, title, title_norm, url, source, first_seen, last_seen, "
                     "us, score, status, applied_at, description) VALUES (?,?,?,?,?,?,?,?,?,1,?,?,?,?)",
                     (jid, company, company.lower(), title, title.lower(), url, "test", now, now, score_, status,
                      now if status == "applied" else None, "Build software in Python for our product team. " * 20))
    store.db.commit()


def test_one_posting_listed_twice_is_chosen_once_and_never_after_it_was_sent(tmp_path):
    store = Store(str(tmp_path / "t.db"))
    _add(store, "a", GH, "StubHub", "Software Engineer I (New Grad) - Consumer Experience")
    _add(store, "b", GH.replace("job-boards.", "job-boards.eu."), "StubHub Inc",
         "Software Engineer New Grad - Consumer Experience")
    picked = run.select_jobs(store, 5, per_company=5, preview=True)
    assert len(picked) == 1
    queue.ensure_schema(store)
    queue.label(store, picked[0], "submitted", url=picked[0]["url"])
    assert run.select_jobs(store, 5, per_company=5, preview=True) == []
    other = {"id": "b" if picked[0]["id"] == "a" else "a"}
    assert run.sent_through_another_listing(store, other, GH + "?gh_src=x")
    assert not run.sent_through_another_listing(store, picked[0], GH)       # its own row, on a repair round
    assert not run.sent_through_another_listing(store, other, "https://careers.example.com/1")


def test_a_description_asking_for_a_later_graduation_is_not_applied_to():
    assert run.ineligible(SERVICENOW, "Software Engineer Intern")
