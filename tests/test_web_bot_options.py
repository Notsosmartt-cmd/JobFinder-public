"""The Bot tab's options become `apply batch` flags; the page is not trusted with a command line."""
from jobfinder.web.server import RUNNABLE, batch_flags


def test_the_default_options_are_a_limit_a_per_employer_cap_and_the_number_to_send():
    assert batch_flags() == ["--limit", "10", "--per-company", "2", "--until-submitted", "10"]
    assert batch_flags(walk=True) == ["--limit", "10", "--per-company", "2"]


def test_every_option_becomes_its_flag():
    f = batch_flags(25, 0, {"workers": 3, "min_score": 0.5, "platforms": "Workday, Oracle", "wait": 5,
                            "accounts": False, "retry": True, "no_scan": True})
    assert f == ["--limit", "25", "--per-company", "0", "--workers", "3", "--min-score", "0.5",
                 "--platforms", "workday,oracle", "--wait", "5.0", "--no-accounts", "--until-submitted", "25",
                 "--retry", "--no-scan"]


def test_values_are_clamped_and_a_bad_system_list_is_dropped():
    f = batch_flags(9999, 500, {"workers": 99, "platforms": "workday; rm -rf", "min_score": 7})
    assert f[:4] == ["--limit", "500", "--per-company", "50"]
    assert "--platforms" not in f and f[f.index("--workers") + 1] == "4" and f[f.index("--min-score") + 1] == "1.0"
    assert "--no-accounts" not in batch_flags(10, 2, {"accounts": True})


def test_the_walk_is_a_runnable_command():
    assert RUNNABLE["apply_walk"][-2:] == ["batch", "--walk"]


def test_the_age_preference_is_a_clamped_flag_and_empty_leaves_the_default():
    assert batch_flags(10, 2, {"prefer_days": 14})[-2:] == ["--prefer-days", "14"]
    assert batch_flags(10, 2, {"prefer_days": 9999})[-2:] == ["--prefer-days", "365"]
    assert batch_flags(10, 2, {"prefer_days": 0})[-2:] == ["--prefer-days", "0"]


def test_postings_per_run_is_the_number_to_submit():
    f = batch_flags(30, 5, {"until_submitted": 3})
    assert f[f.index("--until-submitted") + 1] == "30" and f.count("--until-submitted") == 1
    assert batch_flags(500, 2)[-2:] == ["--until-submitted", "500"]          # the box's own maximum, no lower cap
    assert "--prefer-days" not in batch_flags(10, 2, {"prefer_days": ""})
