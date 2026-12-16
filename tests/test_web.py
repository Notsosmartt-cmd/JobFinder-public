"""Web UI API.

The server is exercised through its handler rather than over a socket, so the
suite stays fast and does not bind a port on a machine that may already be
running the real thing.
"""
import time

import pytest

from jobfinder.normalize import Job
from jobfinder.store import Store
from jobfinder.web import server as web


NOW = int(time.time())


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    s.set_meta("seeded_at", NOW - 7200)
    # These sources are already established, so their postings are genuinely
    # new rather than a first harvest. Without this the rows are backlog and
    # correctly excluded from "today".
    s.mark_sources_seen(["greenhouse:stripe", "workday:leidos"], NOW - 7200)
    s.upsert([
        Job(company="Stripe", title="Software Engineer, New Grad",
            url="https://stripe.com/jobs/search?gh_jid=1", source="greenhouse:stripe",
            platform="greenhouse", location="Seattle", tiers=["A", "C"], variant="SWE"),
        Job(company="Leidos", title="Senior Cyber Engineer",
            url="https://leidos.wd5.myworkdayjobs.com/en-US/External/job/x_R1",
            source="workday:leidos", platform="workday", location="Reston, VA",
            tiers=["F"], variant="SEC"),
    ], now=NOW - 3600)
    s.db.execute("UPDATE jobs SET score=0.9, knockouts='[]' WHERE company='Stripe'")
    s.db.execute("UPDATE jobs SET score=0.1, knockouts='[\"requires_active_clearance\"]' "
                 "WHERE company='Leidos'")
    s.db.commit()
    return s


def test_summary_counts_only_actionable_postings(store):
    s = web.summary(store)
    assert s["total"] == 2
    assert s["seeded"] is True
    assert s["today"] == 1


def test_today_view_excludes_knockouts(store):
    d = web.list_jobs(store, {"view": ["today"]})
    assert [j["company"] for j in d["jobs"]] == ["Stripe"]


def test_pre_seed_rows_are_hidden_from_today_but_visible_in_all(store):
    store.db.execute("UPDATE jobs SET first_seen=?", (NOW - 20000,))  # pre-seed
    store.db.commit()
    assert web.list_jobs(store, {"view": ["today"]})["count"] == 0
    assert web.list_jobs(store, {"view": ["all"]})["count"] == 2


def test_filters(store):
    assert web.list_jobs(store, {"view": ["all"], "q": ["stripe"]})["count"] == 1
    assert web.list_jobs(store, {"view": ["all"], "variant": ["SEC"]})["count"] == 1
    assert web.list_jobs(store, {"view": ["all"], "tier": ["F"]})["count"] == 1


def test_job_payload_carries_what_the_card_renders(store):
    j = web.list_jobs(store, {"view": ["all"], "q": ["stripe"]})["jobs"][0]
    for key in ("company", "title", "score", "tier", "variant_file", "mirror",
                "gaps", "knockouts", "sources", "status", "has_jd"):
        assert key in j
    assert j["variant_file"] == "Resume"


def test_search_is_parameterized(store):
    """A quote in the search box must not be able to reach the SQL."""
    d = web.list_jobs(store, {"view": ["all"], "q": ["'; DROP TABLE jobs;--"]})
    assert d["count"] == 0
    assert store.db.execute("SELECT COUNT(*) c FROM jobs").fetchone()["c"] == 2


def test_bad_view_name_falls_back_rather_than_erroring(store):
    assert web.list_jobs(store, {"view": ["nonsense"]})["count"] == 2


def test_only_known_commands_can_be_run():
    assert set(web.RUNNABLE) == {"scan", "scan_llm", "scan_full", "brief",
                                 "watches", "tag", "verify",
                                 "mailscan", "mailscan_llm",
                                 "mailscan_all", "mailscan_all_llm",
                                 "mailreapply", "questions",
                                 # the Bot tab: a test run, a real run, accounts from mail
                                 "apply_test", "apply_run", "apply_walk", "apply_mail", "apply_chrome"}
    assert "rm" not in web.RUNNABLE


def test_there_is_exactly_one_scan_action():
    """poll and daily differed only by whether they wrote the output files.
    Poll now always writes them, so offering both was a choice with no
    consequence attached to it."""
    scans = [k for k in web.RUNNABLE if k.startswith("scan")]
    assert scans == ["scan", "scan_llm", "scan_full"]
    assert "poll" not in web.RUNNABLE and "daily" not in web.RUNNABLE
    # Every scan variant is the same underlying command.
    for k in scans:
        assert web.RUNNABLE[k][:3] == ["-m", "jobfinder", "poll"]


def test_every_mailscan_variant_is_the_same_underlying_command():
    variants = [k for k in web.RUNNABLE if k.startswith("mailscan")]
    assert set(variants) == {"mailscan", "mailscan_llm",
                             "mailscan_all", "mailscan_all_llm"}
    for k in variants:
        assert web.RUNNABLE[k][:3] == ["-m", "jobfinder", "mailscan"]
    for k in variants:
        assert k in web.COOLDOWN
    assert web.COOLDOWN["mailscan_all"] > web.COOLDOWN["mailscan"]


def test_llm_model_only_reaches_commands_that_accept_it(tmp_path, monkeypatch):
    """A model id must never be appended to a command with no --llm flag."""
    monkeypatch.setattr(web, "TASKS", {})
    monkeypatch.setattr(web, "LAST_RUN", {})
    seen = {}
    monkeypatch.setattr(web.subprocess, "Popen",
                        lambda argv, **kw: (_ for _ in ()).throw(OSError("no exec")))
    for cmd in ("scan", "scan_llm"):
        argv = list(web.RUNNABLE[cmd])
        if "--llm" in argv:
            argv += ["--llm-model", "m"]
        seen[cmd] = argv
    assert "--llm-model" not in seen["scan"]
    assert seen["scan_llm"][-2:] == ["--llm-model", "m"]


def test_resolve_refuses_a_term_that_is_not_awaiting_confirmation():
    r = web.resolve_confirm("Kubernetes", "safe", "nope")
    assert r["ok"] is False


def test_resolve_refuses_an_unknown_term():
    r = web.resolve_confirm("Zorblatt", "safe", "")
    assert r["ok"] is False


def _add_brand_new_board(store):
    """A company the fixture did not pre-register, so its harvest is backlog."""
    store.upsert([Job(company="Brand New Co", title="Software Engineer, New Grad",
                      url="https://boards.greenhouse.io/brandnew/jobs/9000001",
                      source="greenhouse:brandnew", platform="greenhouse",
                      location="Austin, TX", tiers=["C"], variant="SWE")],
                 now=NOW - 60)
    store.db.execute("UPDATE jobs SET score=0.9, knockouts='[]' "
                     "WHERE company='Brand New Co'")
    store.db.commit()


def test_a_newly_added_boards_first_harvest_shows_in_today_flagged(store):
    """Hiding a new board's first harvest as "not news" hid it for good: by the time anything but that harvest could
    surface, the 72h window had closed."""
    _add_brand_new_board(store)
    today = {j["company"]: j for j in web.list_jobs(store, {"view": ["today"]})["jobs"]}
    assert "Brand New Co" in today
    assert today["Brand New Co"]["new_board"] is True
    # An established board's genuinely new posting carries no such flag.
    assert today["Stripe"]["new_board"] is False
    # The stats bar counts the same set the list shows.
    assert web.summary(store)["today"] == 2


def test_the_grace_for_a_new_board_lasts_a_week(store):
    """Once the board has been registered for a week, its first harvest is
    plain backlog again: still searchable, no longer in "Apply today"."""
    _add_brand_new_board(store)
    store.db.execute("UPDATE sources_seen SET first_seen=? WHERE source=?",
                     (NOW - 8 * 86400, "greenhouse:brandnew"))
    store.db.commit()
    today = [j["company"] for j in web.list_jobs(store, {"view": ["today"]})["jobs"]]
    assert "Brand New Co" not in today
    assert web.summary(store)["today"] == 1
    every = [j["company"] for j in web.list_jobs(store, {"view": ["all"]})["jobs"]]
    assert "Brand New Co" in every


# --- per-city duplicate collapse -------------------------------------------
# Plaid posted "Software Engineer, Full Stack" three times, once per office;
# Amazon posted its DCEO Technician twice. You apply once, so the brief should
# ask once - but the rows stay distinct in the database, because "SDE I,
# Seattle" and "SDE I, Austin" genuinely can be different requisitions.

def _job(**kw):
    base = dict(id="x", company="Plaid", title="Software Engineer, Full Stack",
                location="SF", url="https://u", score=0.75, tier="A",
                tiers="A", variant="SWE", variant_file="f", status="new",
                referral=None, notes="", first_seen=1, posted_at=None,
                sources=[], mirror=[], gaps=[], knockouts=[], has_jd=False)
    base.update(kw)
    return base


def test_same_requisition_in_several_cities_is_one_card():
    rows = [_job(id="a", location="San Francisco"),
            _job(id="b", location="New York"),
            _job(id="c", location="Austin"),
            _job(id="d", company="Stripe", title="Security Engineer")]
    out = web.collapse_duplicates(rows)
    assert len(out) == 2
    head = out[0]
    assert head["dupes"] == 2
    assert head["also"] == ["b", "c"]
    assert head["locations"] == ["San Francisco", "New York", "Austin"]


def test_collapse_preserves_order_and_leaves_singletons_alone():
    rows = [_job(id="a", company="Aco", title="One"),
            _job(id="b", company="Bco", title="Two")]
    out = web.collapse_duplicates(rows)
    assert [j["company"] for j in out] == ["Aco", "Bco"]
    assert all(j["dupes"] == 0 and j["also"] == [] for j in out)


def test_a_sibling_with_a_jd_becomes_the_face_of_the_card():
    """If one city's row got enriched and another did not, show the one that
    can actually produce a mirror table."""
    rows = [_job(id="a", location="SF", has_jd=False),
            _job(id="b", location="NYC", has_jd=True, mirror=[{"term": "Go"}])]
    head = web.collapse_duplicates(rows)[0]
    assert head["has_jd"] is True
    assert head["id"] == "b"
    assert head["mirror"] == [{"term": "Go"}]


def test_titles_that_only_differ_cosmetically_still_collapse():
    rows = [_job(id="a", title="Software Engineer, Full Stack"),
            _job(id="b", title="Software Engineer, Full Stack (Remote)")]
    assert len(web.collapse_duplicates(rows)) == 1


def test_different_levels_do_not_collapse():
    """SDE I and SDE II are different requisitions, not one posted twice."""
    rows = [_job(id="a", title="Software Engineer I"),
            _job(id="b", title="Software Engineer II")]
    assert len(web.collapse_duplicates(rows)) == 2


def test_marking_a_collapsed_card_moves_every_row_behind_it(store):
    from jobfinder.normalize import Job
    base = dict(company="Plaid", title="Software Engineer, Full Stack",
                source="greenhouse:stripe", platform="greenhouse",
                tiers=["A"], variant="SWE")
    rows = [Job(url=f"https://boards.greenhouse.io/plaid/jobs/70000{i}",
                location=loc, **base)
            for i, loc in enumerate(["San Francisco", "New York", "Austin"])]
    store.upsert(rows, now=NOW - 60)
    store.db.execute("UPDATE jobs SET score=0.9, knockouts='[]' WHERE company='Plaid'")
    store.db.commit()

    ids = [r["id"] for r in store.db.execute(
        "SELECT id FROM jobs WHERE company='Plaid'")]
    handler = web.make_handler(store.path, __import__("pathlib").Path("."))
    # Exercise the update path directly rather than over a socket.
    inst = handler.__new__(handler)
    inst._store = lambda: store
    inst._update_job(ids[0], {"status": "applied", "also": ids[1:]})

    states = [r["status"] for r in store.db.execute(
        "SELECT status FROM jobs WHERE company='Plaid'")]
    assert states == ["applied"] * 3
    assert all(r[0] for r in store.db.execute("SELECT applied_at FROM jobs WHERE company='Plaid'"))
    # Reset undoes the mark, date included: "Have you applied to X before?" reads the date.
    inst._update_job(ids[0], {"status": "new", "also": ids[1:]})
    assert [tuple(r) for r in store.db.execute("SELECT status, applied_at FROM jobs WHERE company='Plaid'")] \
        == [("new", None)] * 3


# --- stale-server detection -------------------------------------------------
# app.html is read from disk on every request; RUNNABLE is fixed at process
# start. A server left running therefore serves the NEW page from OLD Python,
# and the page's buttons fail with "unknown command".

def test_summary_reports_what_this_process_can_actually_run(store):
    s = web.summary(store)
    assert "commands" in s, "the page needs this to detect a stale process"
    assert "scan" in s["commands"]


def test_the_banner_fires_when_commands_is_missing_entirely():
    """The first version read `s.commands && !s.commands.includes("scan")`.
    An old server does not send `commands` at all, so that short-circuited to
    false and the one case the banner exists for showed nothing."""
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    assert "!s.commands || !s.commands.includes(\"scan\")" in page
    assert "s.commands && !s.commands.includes" not in page


def test_an_unknown_command_tells_you_to_restart():
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    assert "unknown command" in page
    assert "python -m jobfinder serve" in page


def test_legacy_command_names_still_reach_the_new_action():
    """An old cached page against a new server is the other direction of the
    same mismatch, and costs nothing to support."""
    assert web.LEGACY_COMMANDS["poll_llm"] == "scan_llm"
    assert web.LEGACY_COMMANDS["daily_llm"] == "scan_llm"
    assert web.LEGACY_COMMANDS["poll"] == "scan"
    assert all(v in web.RUNNABLE for v in web.LEGACY_COMMANDS.values())


def test_the_ai_toggle_targets_a_command_that_exists():
    """The page turns "scan" into "scan_llm" when the AI box is ticked. That
    name has to be in RUNNABLE or the button is dead."""
    assert "scan_llm" in web.RUNNABLE
    assert "--llm" in web.RUNNABLE["scan_llm"]


# --- mail data functions ----------------------------------------------------

def _job_id(store, company):
    return store.db.execute(
        "SELECT id FROM jobs WHERE company=?", (company,)).fetchone()["id"]


def test_mail_data_reports_unconfigured_with_no_archive_yet(store):
    d = web.mail_data(store, {})
    assert d["configured"] is False
    assert d["groups"] == [] and d["unmatched"] == []


def test_mail_data_groups_events_by_matched_job(store):
    from jobfinder import mail as mail_mod
    mail_mod.ensure_schema(store)
    jid = _job_id(store, "Stripe")
    msg = mail_mod.ParsedMail(
        message_id="<1@x>", uid=1, mailbox="INBOX",
        from_addr="no-reply@greenhouse.io", from_name="Stripe Careers",
        subject="Thanks for applying", received_at=NOW,
        snippet="We have received your application.")
    verdict = mail_mod.rule_classify(msg)
    verdict["company_guess"] = "Stripe"   # force the match deterministically
    verdict["title_guess"] = store.db.execute("SELECT title FROM jobs WHERE id=?", (jid,)).fetchone()["title"]
    mail_mod.archive(store, msg, verdict)

    d = web.mail_data(store, {})
    assert d["configured"] is True
    assert len(d["groups"]) == 1
    assert d["groups"][0]["job_id"] == jid
    assert d["groups"][0]["company"] == "Stripe"
    assert d["unmatched"] == []


def test_mail_data_surfaces_unmatched_separately(store):
    from jobfinder import mail as mail_mod
    mail_mod.ensure_schema(store)
    msg = mail_mod.ParsedMail(
        message_id="<2@x>", uid=2, mailbox="INBOX",
        from_addr="no-reply@greenhouse.io", from_name="Nobody Corp Careers",
        subject="Thanks for applying", received_at=NOW,
        snippet="We have received your application.")
    mail_mod.archive(store, msg, mail_mod.rule_classify(msg))

    d = web.mail_data(store, {})
    assert len(d["groups"]) == 1
    assert d["groups"][0]["company"] == "Nobody Corp"
    assert d["groups"][0]["source"] == mail_mod.PLACEHOLDER_SOURCE
    assert d["groups"][0]["url"] == ""
    assert d["unmatched"] == []

    nameless = mail_mod.ParsedMail(
        message_id="<2b@x>", uid=3, mailbox="INBOX",
        from_addr="no-reply@greenhouse.io", from_name="no-reply@greenhouse.io",
        subject="Thanks for applying", received_at=NOW,
        snippet="We have received your application.")
    mail_mod.archive(store, nameless, mail_mod.rule_classify(nameless))
    d = web.mail_data(store, {})
    assert len(d["unmatched"]) == 1
    assert d["unmatched"][0]["company_guess"] is None


def test_mail_link_attaches_an_unmatched_event_to_a_job(store):
    from jobfinder import mail as mail_mod
    mail_mod.ensure_schema(store)
    jid = _job_id(store, "Stripe")
    msg = mail_mod.ParsedMail(
        message_id="<3@x>", uid=3, mailbox="INBOX",
        from_addr="no-reply@greenhouse.io", from_name="Nobody Corp",
        subject="Thanks for applying", received_at=NOW,
        snippet="We have received your application.")
    mail_mod.archive(store, msg, mail_mod.rule_classify(msg))
    eid = store.db.execute("SELECT id FROM email_events").fetchone()["id"]

    r = web.mail_link(store, eid, jid)
    assert r == {"ok": True}
    row = store.db.execute(
        "SELECT matched_job_id, match_status FROM email_events WHERE id=?",
        (eid,)).fetchone()
    assert row["matched_job_id"] == jid
    assert row["match_status"] == "manual"


def test_mail_link_refuses_an_unknown_event_or_job(store):
    from jobfinder import mail as mail_mod
    mail_mod.ensure_schema(store)
    assert "error" in web.mail_link(store, "nope", _job_id(store, "Stripe"))
    msg = mail_mod.ParsedMail(
        message_id="<4@x>", uid=4, mailbox="INBOX", from_addr="a@b.com",
        from_name="x", subject="s", received_at=NOW, snippet="")
    mail_mod.archive(store, msg, mail_mod.rule_classify(msg))
    eid = store.db.execute("SELECT id FROM email_events").fetchone()["id"]
    assert "error" in web.mail_link(store, eid, "no-such-job")


def test_mail_link_with_no_job_id_detaches(store):
    from jobfinder import mail as mail_mod
    mail_mod.ensure_schema(store)
    jid = _job_id(store, "Stripe")
    msg = mail_mod.ParsedMail(
        message_id="<5@x>", uid=5, mailbox="INBOX", from_addr="a@b.com",
        from_name="x", subject="s", received_at=NOW, snippet="")
    mail_mod.archive(store, msg, mail_mod.rule_classify(msg))
    eid = store.db.execute("SELECT id FROM email_events").fetchone()["id"]
    web.mail_link(store, eid, jid)

    web.mail_link(store, eid, None)
    row = store.db.execute(
        "SELECT matched_job_id, match_status FROM email_events WHERE id=?",
        (eid,)).fetchone()
    assert row["matched_job_id"] is None
    assert row["match_status"] == "none"


# --- mail tally ---------------------------------------------------------------

def _archive(store, mail_mod, uid, kind, matched_job_id=None, company_guess=None):
    """Insert one email_events row directly, bypassing rule_classify, so the
    tally tests exercise exactly the kind/identity combination they name."""
    mail_mod.ensure_schema(store)
    eid = mail_mod._event_id(f"<{uid}@x>")
    store.db.execute(
        """INSERT INTO email_events
           (id,message_id,uid,mailbox,from_addr,subject,received_at,snippet,
            kind,classifier,confidence,company_guess,title_guess,
            matched_job_id,match_confidence,match_status,archived_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (eid, f"<{uid}@x>", uid, "INBOX", "a@b.com", "s", NOW, "",
         kind, "rule", 0.9, company_guess, None,
         matched_job_id, 1.0 if matched_job_id else None,
         "auto" if matched_job_id else "none", NOW))
    store.db.commit()


def test_tally_counts_distinct_applications_not_raw_emails(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    # Two "still under review" style applied confirmations for the SAME job
    # must count as one application, not two.
    _archive(store, mail_mod, 1, "applied", matched_job_id=jid)
    _archive(store, mail_mod, 2, "applied", matched_job_id=jid)
    t = web.mail_tally(store)
    assert t["applied"] == 1


def test_a_job_can_be_both_applied_and_rejected(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    _archive(store, mail_mod, 1, "applied", matched_job_id=jid)
    _archive(store, mail_mod, 2, "rejected", matched_job_id=jid)
    t = web.mail_tally(store)
    assert t["applied"] == 1 and t["rejected"] == 1


def test_unmatched_emails_still_count_by_company_guess(store):
    from jobfinder import mail as mail_mod
    _archive(store, mail_mod, 1, "applied", company_guess="Some Startup")
    _archive(store, mail_mod, 2, "applied", company_guess="some startup inc")
    t = web.mail_tally(store)
    assert t["applied"] == 1, "the same company normalized should not double count"


def test_unknown_kind_events_are_excluded_from_the_tally(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    _archive(store, mail_mod, 1, "unknown", matched_job_id=jid)
    t = web.mail_tally(store)
    assert t["applied"] == 0 and t["rejected"] == 0


def test_response_rate_is_none_with_no_applications(store):
    assert web.mail_tally(store)["response_rate"] is None


def test_response_rate_reflects_heard_back_share(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    jid2 = _job_id(store, "Leidos")
    _archive(store, mail_mod, 1, "applied", matched_job_id=jid)
    _archive(store, mail_mod, 2, "rejected", matched_job_id=jid)
    _archive(store, mail_mod, 3, "applied", matched_job_id=jid2)
    t = web.mail_tally(store)
    assert t["applied"] == 2 and t["rejected"] == 1
    assert t["response_rate"] == 0.5


def test_mail_data_carries_the_tally_through(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    _archive(store, mail_mod, 1, "applied", matched_job_id=jid)
    d = web.mail_data(store, {})
    assert d["tally"]["applied"] == 1


def test_unconfigured_mail_data_has_a_zeroed_tally(store):
    d = web.mail_data(store, {})
    assert d["tally"] == {"applied": 0, "rejected": 0, "interview": 0,
                          "offer": 0, "assessment": 0, "followup": 0, "response_rate": None,
                          "emails": {"applied": 0, "rejected": 0, "interview": 0,
                                     "offer": 0, "assessment": 0, "followup": 0, "unknown": 0}}


# --- queue clear ---------------------------------------------------------------

def test_queue_clear_sends_queued_rows_back_to_new(store):
    store.db.execute("UPDATE jobs SET status='queued'")
    store.db.commit()
    r = web.queue_clear(store)
    assert r == {"ok": True, "cleared": 2}
    statuses = {row["status"] for row in store.db.execute("SELECT status FROM jobs")}
    assert statuses == {"new"}


def test_queue_clear_leaves_other_statuses_alone(store):
    ids = [row["id"] for row in store.db.execute("SELECT id FROM jobs")]
    store.db.execute("UPDATE jobs SET status='queued' WHERE id=?", (ids[0],))
    store.db.execute("UPDATE jobs SET status='applied' WHERE id=?", (ids[1],))
    store.db.commit()
    r = web.queue_clear(store)
    assert r["cleared"] == 1
    row1 = store.db.execute("SELECT status FROM jobs WHERE id=?", (ids[0],)).fetchone()
    row2 = store.db.execute("SELECT status FROM jobs WHERE id=?", (ids[1],)).fetchone()
    assert row1["status"] == "new"
    assert row2["status"] == "applied"


def test_queue_clear_on_an_empty_queue_is_a_harmless_noop(store):
    assert web.queue_clear(store) == {"ok": True, "cleared": 0}


# --- unbuffered child process --------------------------------------------------
# Diagnosed live: a scan or mail scan produced zero visible output in the log
# panel until it finished. A piped (non-tty) stdout is fully block-buffered by
# Python's own C stdio layer by default - the child's print() calls sat in the
# CHILD's buffer regardless of how the parent read the pipe, and only flushed
# once the buffer filled or the process exited.

def test_the_child_process_runs_unbuffered(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "TASKS", {})
    monkeypatch.setattr(web, "LAST_RUN", {})
    captured = {}

    class FakeProc:
        stdout = iter(())
        def wait(self): return 0
        returncode = 0

    def fake_popen(argv, **kw):
        captured["argv"] = argv
        return FakeProc()

    monkeypatch.setattr(web.subprocess, "Popen", fake_popen)
    task_id = web.start_task("tag", tmp_path)
    assert isinstance(task_id, str)
    import time as _t
    for _ in range(50):
        if "argv" in captured:
            break
        _t.sleep(0.02)
    assert captured["argv"][0] == web.sys.executable
    assert captured["argv"][1] == "-u", (
        "the child's own stdout buffering, not the parent's pipe reading, is "
        "what hid output until the process exited - '-u' must be the first "
        "argument after the interpreter")


def test_emails_with_no_identity_count_individually_in_the_tally(store):
    """Diagnosed live: 170 applied emails showed as 55 because every row
    with neither a matched job nor a company guess collapsed onto the same
    identity ("guess:")."""
    from jobfinder import mail as mail_mod
    for uid in (1, 2, 3):
        _archive(store, mail_mod, uid, "applied")   # no job, no company guess
    t = web.mail_tally(store)
    assert t["applied"] == 3
    assert t["emails"]["applied"] == 3


def test_tally_reports_raw_email_counts_next_to_distinct_applications(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    _archive(store, mail_mod, 1, "applied", matched_job_id=jid)
    _archive(store, mail_mod, 2, "applied", matched_job_id=jid)
    _archive(store, mail_mod, 3, "unknown", matched_job_id=jid)
    t = web.mail_tally(store)
    assert t["applied"] == 1                 # one application...
    assert t["emails"]["applied"] == 2       # ...two emails about it
    assert t["emails"]["unknown"] == 1


def test_mail_dismiss_marks_a_row_manual_and_unlinked(store):
    from jobfinder import mail as mail_mod
    jid = _job_id(store, "Stripe")
    _archive(store, mail_mod, 1, "interview", matched_job_id=jid)
    eid = store.db.execute("SELECT id FROM email_events").fetchone()["id"]
    assert web.mail_dismiss(store, eid) == {"ok": True}
    row = store.db.execute(
        "SELECT kind, classifier, matched_job_id FROM email_events").fetchone()
    assert (row["kind"], row["classifier"], row["matched_job_id"]) == ("unknown", "manual", None)
    assert "error" in web.mail_dismiss(store, "nope")


def test_a_stopped_server_is_not_reported_as_stale_code():
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    assert "JobFinder is not running" in page and "JobFinder.bat" in page
    assert "location.reload()" in page                       # reconnects by itself
    assert "if (sum.error) return serverError(sum.error)" in page   # a 500 shows its text
    body = page[page.index("async function render()"):]
    assert body.index("sum.error") < body.index("renderStats()")   # checked before the stale test


def test_a_request_that_raises_is_logged_for_the_console_window(store, capsys):
    import pathlib

    handler = web.make_handler(store.path, pathlib.Path("."))

    class Boom(handler):
        def __init__(self):
            self.path = "/api/summary"
            self.sent = None

        def _json(self, obj, code=200):
            self.sent = (code, obj)

    h = Boom()
    original = web.summary
    web.summary = lambda s: (_ for _ in ()).throw(RuntimeError("database is locked"))
    try:
        h.do_GET()
    finally:
        web.summary = original
    assert h.sent == (500, {"error": "RuntimeError: database is locked"})
    err = capsys.readouterr().err
    assert "/api/summary failed: RuntimeError: database is locked" in err and "Traceback" in err


# --- the nav ---------------------------------------------------------------

def test_the_nav_puts_every_tab_in_one_of_four_groups():
    """Thirteen tabs in one row were too many to scan, so they sit in four groups with a second row of tabs. Nothing
    may drop out of the nav in the move, and every id still has something to open."""
    import pathlib
    import re
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    block = page[page.index("const NAV = ["):page.index("const GROUP_OF")]
    ids = re.findall(r'\["(\w+)","[^"]+"\]', block)
    assert re.findall(r'^\s*\["(\w+)", \[', block, re.M) == [
        "Jobs", "Applications", "Prepare", "Reports"]
    assert len(ids) == len(set(ids)) == 17
    assert set(ids) == {"today", "watchlist", "offcycle", "campus", "finance", "hr", "robotics", "all",
                        "bot", "queued", "applied", "mail", "pipeline", "people", "answers", "brief",
                        "sources"}
    # The job lists share one loader; every other tab has its own.
    body = page[page.index("async function render()"):]
    for tab in ("sources", "brief", "mail", "pipeline", "people", "answers", "bot"):
        assert f'tab === "{tab}"' in body
    # The group buttons and the second row are what the click handler reads.
    assert 'data-group="${g}"' in page and 'id="subnav"' in page


def test_memo_reuses_a_value_until_the_stamp_changes():
    calls = []

    def make():
        calls.append(1)
        return {"n": len(calls)}

    a = web.memo(("t-stamp",), ("s1",), make)
    assert web.memo(("t-stamp",), ("s1",), make) is a and len(calls) == 1
    assert web.memo(("t-stamp",), ("s2",), make)["n"] == 2        # the stamp moved


def test_memo_expires_with_its_time_limit(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web.time, "time", lambda: clock[0])
    calls = []

    def make():
        calls.append(1)
        return len(calls)

    assert web.memo(("t-ttl",), ("s",), make, ttl=60) == 1
    clock[0] += 59
    assert web.memo(("t-ttl",), ("s",), make, ttl=60) == 1
    clock[0] += 2
    assert web.memo(("t-ttl",), ("s",), make, ttl=60) == 2


def test_a_write_to_the_database_changes_its_stamp(store):
    before = web.db_stamp(store)
    assert web.db_stamp(store.path) == before                       # a path works too
    time.sleep(0.05)
    store.set_meta("probe", str(time.time()))
    assert web.db_stamp(store) != before


def test_blank_filters_share_a_key_with_none():
    assert web._params_key({"view": ["all"], "tier": [""], "q": [""]}) == web._params_key({"view": ["all"]})
    assert web._params_key({"view": ["all"], "q": ["acme"]}) != web._params_key({"view": ["all"]})


def test_cached_jobs_follow_the_database(store):
    web._MEMO.clear()
    a = web.cached_list_jobs(store, {"view": ["all"]})
    assert web.cached_list_jobs(store, {"view": ["all"], "tier": [""], "q": [""]}) is a
    assert {j["company"] for j in a["jobs"]} == {"Stripe", "Leidos"}
    time.sleep(0.05)
    store.db.execute("UPDATE jobs SET status='applied' WHERE company='Stripe'")
    store.db.commit()
    b = web.cached_list_jobs(store, {"view": ["all"]})
    assert b is not a and {j["status"] for j in b["jobs"] if j["company"] == "Stripe"} == {"applied"}


def test_cached_summary_keeps_the_live_fields_live(store, monkeypatch):
    web._MEMO.clear()
    first = web.cached_summary(store)
    monkeypatch.setattr(web, "code_changed_since_start", lambda: 12345)
    again = web.cached_summary(store)
    assert again["code_changed_at"] == 12345
    assert again["today"] == first["today"] and again["counts"] == first["counts"]
    assert web.summary(store)["counts"] == again["counts"]          # the plain function still works


def test_the_summary_says_whether_a_restart_is_automatic_and_what_it_waits_for(store, monkeypatch):
    web._MEMO.clear()
    monkeypatch.setattr(web, "SUPERVISED", True)
    monkeypatch.setattr(web, "TASKS", {"t1": {"key": "apply_run", "state": "running"},
                                       "t2": {"key": "scan", "state": "done"}})
    s = web.cached_summary(store)
    assert s["supervised"] is True and s["busy_with"] == ["apply_run"]
    monkeypatch.setattr(web, "SUPERVISED", False)
    monkeypatch.setattr(web, "TASKS", {})
    s = web.cached_summary(store)
    assert s["supervised"] is False and s["busy_with"] == []


def test_warm_fills_the_memo_and_survives_a_failing_view(store, monkeypatch):
    web._MEMO.clear()
    n = web.warm(store)
    assert n == 5 + len(web.WARM_VIEWS)             # summary, sources, mail, assessments, answers + the job views
    assert ("jobs", web._params_key({"view": ["campus"]})) in web._MEMO
    web._MEMO.clear()
    monkeypatch.setattr(web, "sources_data", lambda s: 1 / 0)
    assert web.warm(store) == n - 1                                 # one failing does not stop the rest


def test_config_load_parses_once_until_the_file_changes(tmp_path, monkeypatch):
    from jobfinder import config
    f = tmp_path / "sources.yaml"
    f.write_text("companies: []\n", encoding="utf-8")
    parses = []
    real = config.yaml.safe_load
    monkeypatch.setattr(config.yaml, "safe_load", lambda fh: parses.append(1) or real(fh))
    a = config.load(f)
    a["companies"].append("edited by a caller")
    assert config.load(f) == {"companies": []}                     # each caller gets its own copy
    assert len(parses) == 1
    time.sleep(0.05)
    f.write_text("companies: [x]\nunresolved: []\n", encoding="utf-8")
    assert config.load(f)["companies"] == ["x"] and len(parses) == 2


def test_the_page_drops_replies_a_newer_click_overtook():
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    assert "let renderSeq = 0, viewSeq = 0;" in page
    body = page[page.index("async function render()"):]
    assert body.index("if (seq !== renderSeq) return;") < body.index("renderStats()")
    for loader in ("loadJobs", "loadSources", "loadBrief", "loadMail",
                   "loadPeople", "loadAnswers"):
        head = page[page.index(f"async function {loader}("):][:700]
        assert "const mine = ++viewSeq;" in head, loader
        assert "if (mine !== viewSeq) return;" in head, loader
    # The old view dims and a bar runs until the new one is in.
    assert 'classList.add("busy")' in page and 'classList.remove("busy")' in page
    assert "body.busy #view" in page and 'id="busybar"' in page


def test_a_reload_after_a_restart_comes_back_to_the_same_tab():
    """The page reloads itself when the server restarts after a code update. It used to land on the first tab every
    time. The tab is remembered for every load, and an automatic reload also carries the filters, sub-view and
    scroll position."""
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    assert 'localStorage.setItem("jf_tab", tab)' in page
    assert 'localStorage.getItem("jf_tab"); if (t && GROUP_OF[t]) tab = t' in page
    assert page.count("location.reload()") == 1                    # only inside reloadInPlace
    body = page[page.index("function reloadInPlace()"):page.index("function resumeAfterReload()")]
    assert "location.reload()" in body and "jf_resume" in body and "scroll: window.scrollY" in body
    assert page.index("resumeAfterReload();\nrender();") > page.index("function resumeAfterReload()")


# --- the Bot tab's "Left for you" -------------------------------------------

def test_left_for_you_lists_what_the_bot_did_not_send_with_the_reason(store):
    from jobfinder.filler import queue
    stripe, leidos = _job_id(store, "Stripe"), _job_id(store, "Leidos")
    job = lambda i: dict(store.db.execute("SELECT * FROM jobs WHERE id=?", (i,)).fetchone())  # noqa: E731
    asked = [{"label": "What is beside your computer?", "options": [str(n) for n in range(20)], "why": "Yours."}]
    queue.label(store, job(stripe), "needs_answers", "Answer the outlined questions in the browser.", asked,
                url="javascript:alert(1)")
    queue.label(store, job(leidos), "ineligible", "The posting requires an active clearance; the bot does not apply.")
    d = web.bot_left(store, {})
    assert d["total"] == 2 and d["counts"] == {"needs_answers": 1, "ineligible": 1} and d["more"] == 0
    cards = {c["company"]: c for c in d["jobs"]}
    why = cards["Stripe"]["bot"]
    assert why["state"] == "needs_answers" and why["tries"] == 1 and why["url"] == ""      # never a script address
    assert why["questions"][0]["label"] == "What is beside your computer?" and why["questions"][0]["more"] == 8
    assert cards["Leidos"]["bot"]["reason"].startswith("The posting requires an active clearance")
    assert cards["Leidos"]["score"] == 0.1                                  # a card like Apply today's
    only = web.bot_left(store, {"state": ["ineligible"]})
    assert [c["company"] for c in only["jobs"]] == ["Leidos"] and only["counts"]["needs_answers"] == 1
    assert web.bot_left(store, {"q": ["strip"]})["total"] == 1
    assert web.bot_left(store, {"limit": ["1"]})["more"] == 1
    store.db.execute("UPDATE jobs SET status='applied' WHERE id=?", (stripe,))       # applied by hand: off the list
    queue.label(store, job(leidos), "gone", "Closed.")                               # closed: off the list
    store.db.commit()
    assert web.bot_left(store, {})["total"] == 0


def test_the_bot_tab_has_a_left_for_you_sub_tab():
    import pathlib
    page = (pathlib.Path(__file__).resolve().parent.parent
            / "jobfinder" / "web" / "app.html").read_text(encoding="utf-8")
    assert '["left", "Left for you"]' in page and 'api("/api/bot/left?" + p)' in page
    assert "${j.bot ? botWhy(j.bot) : \"\"}" in page
    assert "restarts by itself once the current run has ended" in page            # an older server says so
