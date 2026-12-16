"""People search: searches, the saved list, and drafted notes."""
import pytest

from jobfinder import people as P
from jobfinder.normalize import Job
from jobfinder.store import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.upsert([Job(company="Capital One", title="Software Engineer, New Grad",
                  url="https://boards.greenhouse.io/capitalone/jobs/7654321?gh_jid=7654321",
                  source="greenhouse:capitalone", platform="greenhouse", location="McLean, VA",
                  tiers=["C"], variant="SWE")])
    return s


def _job(store):
    return dict(store.db.execute("SELECT id, company, title, url FROM jobs").fetchone())


def test_search_links_only_build_urls(store, monkeypatch):
    school = {"school_name": "Example State University", "school_slug": "example-state-university"}
    monkeypatch.setitem(P.settings.load(), "outreach", {**P.settings.load()["outreach"], **school})
    links = P.search_links("Capital One", "Security Engineer")
    urls = [l["url"] for l in links]
    assert urls[0] == "https://www.linkedin.com/search/results/people/?keywords=Capital+One&network=%5B%22F%22%5D"
    assert urls[1] == "https://www.linkedin.com/school/example-state-university/people/?keywords=Capital+One"
    assert any("Capital+One+security+engineer" in u and "%22S%22" in u for u in urls)
    assert {l["relation"] for l in links} >= {"connection", "alumni", "second_degree", "recruiter", "hiring_manager"}
    assert all(u.startswith(("https://www.linkedin.com/", "https://www.google.com/search?")) for u in urls)


def test_notes_fit_linkedins_limit_and_name_the_job(store):
    job = _job(store)
    for rel in P.RELATIONS:
        P.add_person(store, f"Pat {rel}", "Capital One", "Engineer",
                     f"https://www.linkedin.com/in/pat-{rel}?trk=1", rel)
    d = P.for_job(store, job["id"])
    assert [p["relation"] for p in d["people"]][0] == "known"           # warmest first
    for p in d["people"]:
        assert len(p["note"]) <= P.NOTE_LIMIT, p["note"]
        assert "7654321" in p["note"] and "Capital One" in p["note"]
        assert "refer" in p["followup"] or p["relation"] == "recruiter"


def test_note_without_a_job_reads_cleanly(store):
    note = P.draft_note({"name": "Sam Lee", "relation": "alumni"}, None, "Verkada")
    assert "a role at Verkada" in note and "role role" not in note


def test_add_person_dedupes_by_profile_link(store):
    a = P.add_person(store, "Jane Doe", "Capital One", "SWE", "https://www.linkedin.com/in/janedoe/?x=1")
    b = P.add_person(store, "Jane Doe", "Capital One", "Senior SWE", "https://linkedin.com/in/janedoe")
    assert a["id"] == b["id"]
    row = store.db.execute("SELECT title, profile_url FROM people").fetchone()
    assert row["title"] == "Senior SWE"
    assert row["profile_url"] == "https://www.linkedin.com/in/janedoe/"
    assert "error" in P.add_person(store, "", "Capital One")
    assert "error" in P.add_person(store, "X", "Capital One", relation="best friend")


def test_connections_csv_skips_linkedins_notes_preamble(store):
    text = ("Notes:\n\"When exporting your connection data, you may notice...\"\n\n"
            "First Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
            "Jane,Doe,https://www.linkedin.com/in/janedoe,,Capital One,Software Engineer,01 Oct 2026\n"
            ",,,,,,\n")
    res = P.import_connections(store, text)
    assert res == {"ok": True, "read": 1, "saved": 1}
    assert store.db.execute("SELECT relation FROM people").fetchone()["relation"] == "connection"


def test_outreach_log_records_status(store):
    pid = P.add_person(store, "Jane Doe", "Capital One")["id"]
    assert P.log_outreach(store, pid, "sent", _job(store)["id"])["ok"]
    assert P.all_people(store)["counts"] == {"sent": 1}
    assert "error" in P.log_outreach(store, pid, "ghosted")
    assert P.remove_person(store, pid)["ok"]
    assert P.all_people(store)["total"] == 0


def test_job_ref():
    assert P.job_ref("https://stripe.com/jobs/search?gh_jid=8128745") == "8128745"
    assert P.job_ref("https://x.wd12.myworkdayjobs.com/en-US/C/job/McLean-VA/TDP_R244320-1") == "R244320-1"
    assert P.job_ref("https://jobs.ashbyhq.com/openai/240d459b") == ""


# --- outreach in the daily flow ---
#
# The People feature held nobody while 581 applications went in cold. These cover what was added so that outreach
# is asked for: contacts who are not LinkedIn finds, the list of postings to write about first, follow-ups due, the
# week's counts, and what ends the bot's optional hold.

import time

from jobfinder import focus, rank


def _fin_job(store, jid, company, title="Software Engineer, New Grad", score=0.9, age_hours=1.0):
    """An open posting at a tier-X employer (a bank, fintech or crypto firm): in the fin_backend focus segment."""
    now = int(time.time())
    seen = int(now - age_hours * 3600)
    store.db.execute("INSERT INTO jobs (id, company, company_norm, title, title_norm, url, source, first_seen, last_seen, "
                     "us, score, status, tier) VALUES (?,?,?,?,?,?,?,?,?,1,?,'new','X')",
                     (jid, company, company.lower(), title, title.lower(), "https://careers.example.com/" + jid, "test",
                      seen, seen, score))
    store.db.commit()


def test_the_new_relation_types_draft_a_note_that_fits(store):
    job = _job(store)
    for rel in ("professor", "maintainer", "counselor", "event"):
        assert rel in P.RELATIONS
        P.add_person(store, "Pat " + rel, "Capital One", relation=rel)
    notes = {p["relation"]: p["note"] for p in P.for_job(store, job["id"])["people"]}
    assert all(len(n) <= P.NOTE_LIMIT and "Capital One" in n for n in notes.values())
    assert "introduce me" in notes["professor"] and "pull request" in notes["maintainer"]
    followup = P.for_job(store, job["id"])["people"][0]["followup"]
    assert "thank you for getting back to me" in followup


def test_a_person_with_no_employer_counts_where_they_know_people(store):
    job = _job(store)
    assert P.for_job(store, job["id"])["people"] == []
    P.add_person(store, "Dr. Example", "", relation="professor", knows="Capital One; Visa, Stripe")
    assert [p["name"] for p in P.for_job(store, job["id"])["people"]] == ["Dr. Example"]
    assert P.contact_companies(store) == {"capital one", "visa", "stripe"}
    assert P.refresh_rank(store) == set(rank.CONTACTS) == {"capital one", "visa", "stripe"}


def test_an_employer_with_a_contact_ranks_a_little_higher_and_no_further(store):
    row = {"company": "Capital One", "title": "Software Engineer", "score": 0.6, "description": "", "tier": "C",
           "location": "", "url": "", "posted_at": None, "mirror_terms": "[]", "gaps": "[]", "first_seen": 1}
    before = rank.priority(row)
    P.add_person(store, "Pat", "Capital One", relation="known")
    P.refresh_rank(store)
    assert rank.has_contact(row) and rank.priority(row) == pytest.approx(before * rank.CONTACT_BONUS)
    assert rank.priority(dict(row, score=0)) == 0          # the bonus orders; it lifts nothing with no score
    assert not rank.has_contact(dict(row, company="Elsewhere"))


def test_reach_out_first_lists_focus_postings_once_per_employer_with_who_you_have(store):
    _fin_job(store, "v1", "Visa")
    _fin_job(store, "v2", "Visa", "Security Engineer I")
    _fin_job(store, "s1", "Smallco Widgets", score=0.8)
    _fin_job(store, "r1", "Ripple", "Robotics Software Engineer Intern")       # a family the bot skips
    store.db.execute("UPDATE jobs SET tier='C' WHERE id='s1'")                  # not finance: in no focus segment
    store.db.commit()
    P.add_person(store, "Pat", "Visa", relation="alumni")
    reach = P.reach_out_first(store)
    assert [r["company"] for r in reach] == ["Visa"]                            # one per employer, focus only
    assert reach[0]["has_contact"] and [p["name"] for p in reach[0]["people"]] == ["Pat"]
    assert reach[0]["links"] and reach[0]["outreach"] is None


def test_answering_takes_a_posting_off_the_list(store):
    _fin_job(store, "v1", "Visa")
    _fin_job(store, "c1", "Coinbase")
    assert len(P.reach_out_first(store)) == 2
    assert P.set_job_outreach(store, "v1", "wrote a poem")["error"]
    P.set_job_outreach(store, "v1", "none_found")
    assert [r["id"] for r in P.reach_out_first(store)] == ["c1"]
    P.set_job_outreach(store, "c1", "messaged")                                # still listed: a reply may come
    assert P.reach_out_first(store)[0]["outreach"]["label"] == "Messaged someone"
    P.set_job_outreach(store, "v1", None)                                      # cleared: back on the list
    assert {r["id"] for r in P.reach_out_first(store)} == {"v1", "c1"}
    assert P.outreach_answered(store) == {"c1"}


def test_a_note_sent_a_week_ago_with_no_reply_is_due_a_follow_up(store):
    now = int(time.time())
    pid = P.add_person(store, "Pat", "Visa", relation="alumni")["id"]
    P.log_outreach(store, pid, "sent")
    assert P.follow_ups(store, now) == []                                      # sent today
    due = P.follow_ups(store, now + 8 * 86400)
    assert [d["name"] for d in due] == ["Pat"] and due[0]["days"] == 8
    P.log_outreach(store, pid, "replied")
    assert P.follow_ups(store, now + 8 * 86400) == []                          # they answered
    assert P.weekly(store, now) == {"sent": 1, "replies": 1, "referred": 0, "people": 1}


def test_the_people_tab_data_carries_the_overview(store):
    from jobfinder.web import server as web
    _fin_job(store, "v1", "Visa")
    d = web.people_all(store)
    assert d["total"] == 0 and [r["id"] for r in d["reach"]] == ["v1"] and d["follow_ups"] == []
    assert d["week"]["sent"] == 0 and d["hold_hours"] == 0
    assert web.people_job_outreach(store, {"job_id": "v1", "status": "skipped"}) == {"ok": True}
    assert web.people_all(store)["reach"] == []
    assert web.people_add(store, {"name": "Dr. Example", "relation": "professor", "knows": "Visa"})["ok"]
    assert P.contact_companies(store) == {"visa"}


def test_the_bot_holds_a_focus_posting_only_while_the_hold_is_set_and_unanswered(store, monkeypatch):
    from jobfinder.filler import run
    monkeypatch.setattr(focus, "bot_skip_families", lambda: frozenset())
    _fin_job(store, "new", "Visa", age_hours=2)                                 # first seen two hours ago
    _fin_job(store, "old", "Coinbase", age_hours=100)                           # past any 72-hour hold
    _fin_job(store, "other", "Smallco", age_hours=2)
    store.db.execute("UPDATE jobs SET tier='C' WHERE id='other'")               # in no focus segment: never held
    store.db.commit()
    ids = lambda **k: sorted(j["id"] for j in run.select_jobs(store, 10, **k))  # noqa: E731
    assert ids() == ["new", "old", "other"]                                     # no hold by default
    monkeypatch.setattr(focus, "outreach_hold_hours", lambda: 72.0)
    assert ids() == ["old", "other"]
    assert ids(walk=True) == ["new", "old", "other"]
    P.set_job_outreach(store, "new", "none_found")
    assert ids() == ["new", "old", "other"]


def test_the_hold_setting_is_read_from_sources_yaml_and_is_off(monkeypatch):
    from jobfinder import config
    assert focus.outreach_hold_hours() == 0
    monkeypatch.setattr(config, "load", lambda path=None: {"role_focus": {"outreach_hold_hours": 72}})
    assert focus.outreach_hold_hours() == 72.0
    monkeypatch.setattr(config, "load", lambda path=None: {"role_focus": {"outreach_hold_hours": "soon"}})
    assert focus.outreach_hold_hours() == 0


def test_the_brief_prints_the_week_even_when_it_is_all_zeros(store):
    from jobfinder.render import brief
    now = int(time.time())
    lines = brief._week_section(store, now)
    assert lines[0] == "## This week"
    assert "- Outreach: 0 sent, 0 replies, 0 referrals (0 people saved)" in lines
    assert any(line.startswith("- Assessments so far: 0 taken") for line in lines)
    _fin_job(store, "v1", "Visa")
    pid = P.add_person(store, "Pat", "Visa", relation="alumni")["id"]
    P.log_outreach(store, pid, "sent")
    text = chr(10).join(brief._week_section(store, now + 8 * 86400))
    assert "### Follow-ups due" in text and "**Pat** (Visa) - note sent 8d ago" in text
    assert "### Reach out first" in text and "**Visa** - Software Engineer, New Grad - Pat" in text


def test_after_you_applied_lists_recent_applications_once_per_employer(store):
    """The People tab's second list: employers applied to in the last three weeks, newest first, one row each, with
    recruiter and alumni searches and a ready note; an old application is not listed."""
    import time
    now = int(time.time())
    rows = store.db.execute("SELECT id FROM jobs").fetchall()
    store.db.execute("UPDATE jobs SET status='applied', applied_at=?, source='greenhouse:x' WHERE id=?", (now - 3 * 86400, rows[0]["id"]))
    store.db.commit()
    after = P.applied_recent(store, now=now)
    assert [a["id"] for a in after] == [rows[0]["id"]]
    assert after[0]["applied_days"] == 3 and after[0]["note"].startswith("Hi there,")
    assert {l["relation"] for l in after[0]["links"]} <= {"connection", "alumni", "recruiter"}
    store.db.execute("UPDATE jobs SET applied_at=? WHERE id=?", (now - 40 * 86400, rows[0]["id"]))
    store.db.commit()
    assert P.applied_recent(store, now=now) == []
