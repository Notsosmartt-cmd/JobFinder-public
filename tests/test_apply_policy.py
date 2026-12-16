from types import SimpleNamespace
from jobfinder import score, llm, decide
from jobfinder.filler import policy, greenhouse, run, signin


def test_conditional_close_and_employment_state():
    def closed(text):
        return run._gone(SimpleNamespace(inner_text=lambda _: text))
    assert not closed("Applications accepted until the position is filled.")
    assert closed("When this role is filled we notify you. This job is closed.")
    result = run._emp_box({"history": {"employment": [{"location": "Dallas, Texas"}]}},
                          1, "State", {"kind": "select", "options": ["USA-TX", "USA-VA"]})
    assert result["value"] == "USA-TX"


def test_years_scope():
    assert score.years_required("2 years of experience required. 5 years of experience preferred.") == 2
    assert score.years_required("Preferred qualifications:\n5 years of experience") == 0
    assert score.years_required("Preferred qualifications:\n5 years of experience\nMinimum qualifications:\n3 years of experience required.") == 3


def test_evidence(monkeypatch):
    line = "Build pipelines for our operations team."
    monkeypatch.setattr(llm, "chat", lambda *a, **kw: line)
    policy.technical_review.cache_clear()
    assert policy.technical_review("Analytics Intern", line, "test")
    assert not policy.technical_review("Analytics Intern", "Write finance reports.", "test")


def test_weights_and_delays():
    weights = policy.platform_weights([("a","submitted",35), ("b","failed",140)] * 40 + [("new","failed",2)])
    assert .92 <= weights["b"] < 1 < weights["a"] <= 1.08 and "new" not in weights
    assert policy.retry_delay("failed", "No application form was found", 2) == 172800
    assert not policy.retry_delay("failed", "server error", 2)
    assert policy.retry_delay("captcha", "", 2) == 604800


def test_repair():
    assert policy.equivalent("3.5", "gpa", ["3.50", "3.75"]) == "3.50"
    assert not policy.equivalent("3.49", "gpa", ["3.5"])
    assert run._shaped_for_box({"kind":"text","placeholder":"MM/YYYY"},
                               {"category":"graduation","value":"May 2027","action":"fill"})["value"] == "05/2027"


def test_new_options(monkeypatch):
    monkeypatch.setattr(run._ROUTE, "ctx", ({}, {}, None, None), raising=False)
    monkeypatch.setattr(run.F, "combo_options", lambda *a: ["LinkedIn Jobs","Other"])
    monkeypatch.setattr(run.F, "clear_popups", lambda *a: None)
    monkeypatch.setattr(run.answers, "resolve", lambda *a: {"action":"ask"})
    entry = {"res":{"category":"hear_about","value":"LinkedIn"}, "q":{"label":"How did you hear about us?"}}
    monkeypatch.setattr(decide, "pick", lambda q, fact, options: ("LinkedIn Jobs", .99))
    assert run._answer_from_rows(None, {}, entry) == "LinkedIn Jobs"
    monkeypatch.setattr(decide, "pick", lambda *a: ("Other", .51))
    assert run._answer_from_rows(None, {}, entry) is None


def test_notice(monkeypatch):
    msg = SimpleNamespace(received_at=101, from_addr="no-reply@us.greenhouse-mail.io",
                          subject="Security code for your application to Acme")
    monkeypatch.setattr(signin, "_recent_messages", lambda *a: [msg])
    assert "received" in greenhouse.email_notice("Acme", 100)
    assert not greenhouse.application_email([msg], "Acme Labs", 100)
    assert not greenhouse.application_email([msg], "Acme", 102)
    msg.from_addr = "no-reply@us.greenhouse-mail.io.example.com"
    assert not greenhouse.application_email([msg], "Acme", 100)


def test_missing_field_repair(monkeypatch):
    label = "Are you authorized to work in the US?"
    plan = [{"q":{"label":label}, "res":{"value":"Yes"}}]
    field = {"label":label, "kind":"select"}
    job = {"_fact_gate":[{"label":label, "kind":"not_holding"}]}
    monkeypatch.setattr(run.F, "discover", lambda p:[field])
    monkeypatch.setattr(run.F, "read_back", lambda *a:"")
    monkeypatch.setattr(run.F, "fill", lambda p,f,v:v=="Yes")
    assert run._restore_missing(None, plan, job, {})
    monkeypatch.setattr(run.F, "discover", lambda p:[field,field])
    assert not run._restore_missing(None, plan, job, {})


def test_enrich_keeps_unknowns_and_persists_only_real_descriptions(tmp_path, monkeypatch):
    import sqlite3
    from jobfinder.collectors import enrich
    db = sqlite3.connect(tmp_path / "jobs.db")
    db.execute("create table jobs(id,description,posted_at)")
    db.execute("insert into jobs values ('a','',NULL)")
    rows = [{"id":"a","url":"https://example.org/a"}, {"id":"b","url":"https://example.org/b"}]
    monkeypatch.setenv("JF_PRECHECK", "1")
    monkeypatch.setattr(enrich, "fetchable", lambda u: True)

    async def fetch(items):
        assert len(items) == 2
        return [("a","Required: 5 years of experience. " + "work " * 100, 10), ("b",None,None)]

    monkeypatch.setattr(enrich, "_run_by_url", fetch)
    assert policy.enrich_candidates(SimpleNamespace(db=db), rows, print) == {"a"}
    assert db.execute("select posted_at from jobs").fetchone()[0] == 10
    assert run.ineligible(rows[0]["description"], "Software Engineer")
    assert "description" not in rows[1]
    db.close()


def test_diagnostics_and_screening():
    assert policy.probe_url("https://job-boards.greenhouse.io/embed/job_app?token=123&for=acme") == (
        "https://job-boards.greenhouse.io/acme/jobs/123")
    diag = policy.recovery_context({"kind":"select", "error":"Select a valid option. secret"}, "private", True)
    assert "secret" not in str(diag) and diag["previous_rejected"] and "choose listed option" in diag["validation"]
    line = policy.batch_summary(["submitted","gone","failed","captcha","ineligible"],3600,6)
    assert "eligible 1/3" in line and "1/2 (50.0%)" in line and "submissions/hour 1.0" in line


def test_recovery_requires_readback():
    field = {"kind":"combobox"}
    fake = SimpleNamespace(reattach=lambda *a:True, clear_popups=lambda *a:None,
                           combo_options=lambda *a,**kw:["Other","Boston"], fill=lambda *a,**kw:True)
    for platform in ("ashby","greenhouse","smartrecruiters","workday","oracle"):
        for stored in ("Boston","Other"):
            values = iter(["",stored])
            fake.read_back = lambda *a: next(values)
            assert policy.retry_control(None, field, "Boston", platform, fake) == (stored=="Boston")


def test_ashby_limit_outranks_success():
    url = "https://jobs.ashbyhq.com/api/non-user-graphql?op=ApiSubmitMultipleFormsAction"
    result = {"applicationFormResult": {"__typename": "FormSubmitSuccess"}, "messages": None}
    reply = {"data": {"submitMultipleFormsAction": result}}
    assert run.ashby_accepted(url, reply)
    result["messages"] = {"blockMessageForCandidateHtml": "<p>Application limit reached</p>"}
    assert not run.ashby_accepted(url, reply)
    assert run.ashby_block(url, reply).startswith("Ashby employer limit")
    assert not run.ashby_block("https://example.com", reply)


def test_receipt_versus_interview():
    from jobfinder import mail
    assert not mail._interview_scheduled("If selected for an interview, a recruiter will reach out to schedule a call.")
    assert mail._interview_scheduled("Please schedule a call with us.")
    assert mail._interview_scheduled("If selected, someone will call. Please schedule a call with us.")


def test_recent_receipt_requires_unique_employer_and_title():
    import sqlite3
    from jobfinder import mail
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    store = SimpleNamespace(db=db)
    text = "Thanks for applying at Exampleco for Software Engineer."
    assert not mail.recent_receipt_job(store, 1000, "", text)
    db.execute("create table apply_queue(job_id, company, title, url, state, updated_at)")
    for i in (1, 2):
        db.execute("insert into apply_queue values (?, 'Exampleco','Software Engineer','','submitted',990)", (i,))
        assert mail.recent_receipt_job(store, 1000, "", text) == (1 if i == 1 else None)
        assert not mail.recent_receipt_job(store, 2000, "", text)


def test_ai_work_and_attestation():
    from jobfinder import answers
    assert answers.asks_about_ai_work("What is your experience with AI coding tools like Codex?")
    assert not answers.asks_about_ai_work("Please confirm your application was written by AI.")


def test_transient_decision_outage_is_retried(monkeypatch):
    import time
    monkeypatch.setattr(decide, "_cache", {})
    now = [0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(llm, "available_models", lambda *a, **kw: [] if not now[0] else [decide.MODEL])
    assert not decide.available()
    now[0] = 31
    assert decide.available()


def test_completed_school_and_inverted_sponsorship():
    from jobfinder import answers
    assert answers.rule_category("What is your highest COMPLETED educational degree ?") == "highest_education"
    assert answers.asks_free_to_work("Authorized to work without the need for current or future employment visa sponsorship.")
    q = {"label": "ITAR eligibility requirements", "required": True, "kind": "select",
         "options": ["Yes, send text messages", "No, do not send text messages"]}
    assert answers.resolve(q, {})["category"] == "unread"


def test_open_ended_graduation_terms():
    from jobfinder import answers
    choices = ["Before Fall 2027", "Fall 2027", "After Summer 2028"]
    assert answers.graduation_boundary("2027-05", choices) == choices[0]
    assert answers.graduation_boundary("2027-10", choices) is None
    assert answers.graduation_boundary("2028-09", choices) == choices[-1]
