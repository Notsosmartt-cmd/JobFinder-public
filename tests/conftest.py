"""Shared test setup."""
import os

import pytest

os.environ["JOBFINDER_SETTINGS"] = "no-such-file.yaml"      # the tests read settings.example.yaml, never your own


@pytest.fixture(autouse=True)
def _no_real_model(monkeypatch):
    """No test asks the real LM Studio for a draft or a choice; tests fake them."""
    from jobfinder import decide, drafts
    monkeypatch.setattr(drafts, "_chat", lambda *a, **k: None)
    monkeypatch.setattr(decide, "_ask", lambda *a, **k: None)      # nor the decision model


@pytest.fixture(autouse=True)
def _no_real_word_or_letters(monkeypatch, tmp_path):
    from jobfinder import coverletter
    monkeypatch.setattr(coverletter, "to_pdf", lambda *a, **k: None)
    monkeypatch.setattr(coverletter, "ask_focus", lambda *a, **k: None)
    monkeypatch.setattr(coverletter, "OUT", tmp_path / "cover-letters-out")
    try:
        from jobfinder.filler import runlog
        monkeypatch.setattr(runlog, "DIR", tmp_path / "bot-logs")      # no test writes into the real logs/ folder
    except Exception:  # noqa: BLE001
        pass
    try:
        from jobfinder.filler import cover
        monkeypatch.setattr(cover, "OUT", tmp_path / "cover-letters-out")
    except Exception:  # noqa: BLE001
        pass


@pytest.fixture(autouse=True)
def _no_real_network_checks(monkeypatch):
    """A batch asks whether there is a network and whether the local model is
    running; tests answer both themselves."""
    try:
        from jobfinder.filler import run
    except Exception:  # noqa: BLE001
        return
    monkeypatch.setattr(run, "online", lambda *a, **k: True)
    monkeypatch.setattr(run, "model_running", lambda: True)


@pytest.fixture(autouse=True)
def _no_mail_watcher(monkeypatch):
    """A test that starts the dashboard must not start watching the real inbox."""
    monkeypatch.setenv("JF_MAIL_WATCH", "0")


@pytest.fixture(autouse=True)
def _no_real_credentials(monkeypatch):
    try:
        import keyring
    except Exception:  # noqa: BLE001
        return
    monkeypatch.setattr(keyring, "get_credential", lambda *a, **k: None)
    monkeypatch.setattr(keyring, "get_password", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _no_real_mailbox_or_vault(monkeypatch):
    try:
        from jobfinder.filler import signin
    except Exception:  # noqa: BLE001 - the filler is optional (Playwright, keyring)
        return
    monkeypatch.setattr(signin, "REAL_WAIT_FOR_LINK", signin.wait_for_link, raising=False)   # for the one test of its parsing
    monkeypatch.setattr(signin, "_recent_messages", lambda *a, **k: [])
    monkeypatch.setattr(signin, "REAL_WAIT_FOR_CODE", signin.wait_for_code, raising=False)   # for its parsing tests
    monkeypatch.setattr(signin, "wait_for_code", lambda *a, **k: None)
    monkeypatch.setattr(signin, "wait_for_code_any", lambda *a, **k: None)
    monkeypatch.setattr(signin, "_recent_by_subject", lambda *a, **k: [])
    monkeypatch.setattr(signin, "wait_for_link", lambda *a, **k: None)
    monkeypatch.setattr(signin, "get_password", lambda *a, **k: None)

    def _no_vault(*a, **k):
        raise AssertionError("a test tried to write the real Windows Credential Manager")
    monkeypatch.setattr(signin, "new_password", _no_vault)


@pytest.fixture(autouse=True)
def _fresh_signin_tries(monkeypatch):
    """The per-run cap on sign-in submissions (signin._SUBMITTED) starts empty in every test."""
    from jobfinder.filler import oracle, signin
    monkeypatch.setattr(signin, "_SUBMITTED", {})
    monkeypatch.setattr(signin, "_LINKS_OPENED", {})
    monkeypatch.setattr(signin, "_CODES_TRIED", {})
    # ... and so does the count of emailed codes that did not arrive (oracle._NO_CODE holds new requests back).
    monkeypatch.setattr(oracle, "_NO_CODE", {"misses": 0, "at": 0.0})


@pytest.fixture(autouse=True)
def _own_stop_file(monkeypatch, tmp_path):
    from jobfinder.filler import run
    monkeypatch.setattr(run, "STOP_FILE", tmp_path / "apply.stop")
    # Nor does it write logs/snapshots: its pages ("Radixco", "Deadnextco") landed there, and the snapshot writer's
    # cleanup drops the oldest files past its limit, so test runs pushed out a real run's pages.
    monkeypatch.setattr(run, "SNAPSHOT_DIR", tmp_path / "snapshots")


def pytest_configure(config):
    config.addinivalue_line("markers", "real_waits: the test checks that the bot waits for a slow page; no scaled waits")


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch, request):
    """The filler pauses for real sites to finish redrawing (settle waits of 1 to 15 s). Against the local practice
    pages 85% of a browser test's time was those pauses (Oracle test: 50 of 59 s). Pauses of half a second or more
    are scaled down; shorter ones, which the practice pages' own timers can depend on, are left alone.
    JF_TEST_WAIT_SCALE=1 restores the real waits (a check against a real site or a suspect flaky test)."""
    import os
    scale = float(os.environ.get("JF_TEST_WAIT_SCALE", "0.2"))
    if scale >= 1 or request.node.get_closest_marker("real_waits"):
        return
    try:
        from playwright.sync_api import Page
    except Exception:  # noqa: BLE001 - Playwright is optional
        return
    real = Page.wait_for_timeout

    def short(self, timeout):
        return real(self, max(60, int(timeout * scale)) if timeout >= 500 else timeout)
    monkeypatch.setattr(Page, "wait_for_timeout", short)
    # The event-driven waits (filler/waits.py) give up at their maximum, scaled the same way.
    from jobfinder.filler import waits
    monkeypatch.setattr(waits, "SCALE", scale)


@pytest.fixture(autouse=True)
def _no_real_desktop_notices(monkeypatch):
    """No test raises a Windows notification (jobfinder/notify.py)."""
    monkeypatch.setenv("JF_NOTICES", "0")


@pytest.fixture(autouse=True)
def _no_questions_to_real_job_sites(monkeypatch):
    """A batch does not ask a job site whether its postings are open (availability.precheck_batch); the practice
    links in the tests look like real Greenhouse and Workday ones, and a real site would answer 404 for them.
    tests/test_availability.py turns it back on."""
    monkeypatch.setenv("JF_PRECHECK", "0")


@pytest.fixture(autouse=True)
def _no_metrics_lines(monkeypatch):
    """A test batch writes no line to logs/apply_metrics.jsonl; tests/test_run_metrics.py writes to its own file."""
    monkeypatch.setenv("JF_NO_METRICS", "1")


@pytest.fixture(autouse=True)
def _short_check_grace(monkeypatch):
    """The 45 s the bot watches a check that appeared after Submit (run.CHECK_GRACE_SECONDS) is 2 s in the tests; the
    tests of that wait set their own."""
    try:
        from jobfinder.filler import run
    except Exception:  # noqa: BLE001 - a test file that needs no browser code
        return
    monkeypatch.setattr(run, "CHECK_GRACE_SECONDS", 2)


@pytest.fixture(autouse=True)
def _no_real_model_loading(monkeypatch):
    monkeypatch.setenv("JF_NO_LMS", "1")
    monkeypatch.setenv("JF_NO_EMBED", "1")          # nor the embedding model (bankdb.route; tests fake it)


@pytest.fixture(autouse=True)
def _no_contacts_left_over():
    """rank.CONTACTS is module state set from one store's People list; no test inherits another's."""
    from jobfinder import rank
    rank.CONTACTS = frozenset()
    yield
    rank.CONTACTS = frozenset()


@pytest.fixture(autouse=True)
def _no_snapshots_in_logs(monkeypatch, tmp_path):
    """No test records postings into logs/replays: capture is off, and a test that turns it on writes to its own
    folder."""
    monkeypatch.setenv("JF_CAPTURE", "0")
    monkeypatch.setenv("JF_REPLAYS_DIR", str(tmp_path / "replays"))


@pytest.fixture(autouse=True)
def _own_discovered_registry(monkeypatch, tmp_path):
    from jobfinder import config, discovery
    path = tmp_path / "sources_discovered.yaml"
    monkeypatch.setattr(config, "DISCOVERED", path)
    monkeypatch.setattr(discovery, "DISCOVERED", path)
    monkeypatch.setattr(discovery, "PROBE_GAP", 0)          # the pause between boards is for real sites


@pytest.fixture(autouse=True)
def _fresh_workday_pace(monkeypatch):
    """Workday's one pace is shared state: each test starts with a fresh one that never makes it wait, and a 429 pauses
    for a hundredth of a second. A test of the pace itself sets its own numbers."""
    from jobfinder.collectors import workday
    monkeypatch.setattr(workday, "THROTTLE_PAUSE", 0.01)
    monkeypatch.setattr(workday, "THROTTLE_PAUSE_MAX", 0.05)
    monkeypatch.setattr(workday, "BREAKER_AFTER", 1000)
    workday.PACE.reset(rate=10_000.0, burst=10_000)
    yield
    workday.PACE.reset()
