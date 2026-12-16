"""Answer bank storage v2. No model is asked."""
import json
from array import array

import pytest

from jobfinder import answers as A
from jobfinder import bankdb
from jobfinder import remembered as R
from jobfinder.store import Store


@pytest.fixture()
def store(tmp_path):
    s = Store(str(tmp_path / "t.db"))
    bankdb.ensure_schema(s)
    return s


@pytest.fixture()
def profile():
    p = A.load_profile(A.PROFILE_EXAMPLE)
    p["storage"] = {k: None for k in bankdb.LAYERS}
    return p


YN = ["Yes", "No"]


def test_every_layer_has_a_switch_and_rollback_turns_them_off(profile, monkeypatch):
    assert bankdb.enabled(profile, "facts") and bankdb.enabled(profile, "routing")
    assert not bankdb.enabled(profile, "focused_prompts")          # off until the A/B says otherwise
    profile["storage"]["facts"] = False
    assert not bankdb.enabled(profile, "facts")
    monkeypatch.setenv("JF_STORAGE_V2", "0")
    assert not any(bankdb.enabled(profile, k) for k in bankdb.LAYERS)


def test_the_ledger_records_each_answer_and_finds_the_applications_that_sent_it(store):
    summary = [{"label": "When do you graduate?", "category": "graduation", "action": "choose",
                "source": "decided", "value": "Sept - Dec 2027", "verified": True},
               {"label": "First name", "category": "first_name", "action": "fill", "source": "bank", "value": None}]
    assert bankdb.record_run(store, 7, {"id": "j1", "company": "Verkada", "title": "Intern"}, "submitted", summary) == 2
    hits = bankdb.where(store, label="graduate", value="sept", sent_only=True)
    assert [(h["company"], h["source"], h["run_id"]) for h in hits] == [("Verkada", "decided", 7)]


def test_the_ledger_is_backfilled_from_the_saved_runs(store):
    store.db.execute("CREATE TABLE IF NOT EXISTS fill_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT, url TEXT, "
                     "at INTEGER, outcome TEXT, filled INTEGER, stops INTEGER, model_texts INTEGER, fields TEXT, "
                     "seconds REAL, resume TEXT)")
    store.db.execute("INSERT INTO fill_runs (job_id, at, outcome, fields) VALUES (?,?,?,?)",
                     ("j1", 1795400000, "submitted", json.dumps([{"label": "Q", "action": "choose", "value": "No",
                                                                    "source": "bank"}])))
    store.db.commit()
    assert bankdb.backfill(store) == 1 and bankdb.backfill(store) == 0          # never twice
    assert bankdb.where(store, label="q")[0]["at"] == 1795400000


_KINDS = ["Academic coursework only", "Personal projects only",
          "Academic coursework and personal projects (no professional use)",
          "Internship or professional work experience", "No experience with {s}"]


def test_a_used_skills_no_experience_row_is_never_picked_when_no_kind_fits():
    opts = ["Beginner", "Intermediate", "Advanced", "No experience with C++"]
    out = bankdb.skill_answer({"label": "Which best describes your experience level with C++?", "options": opts,
                               "kind": "select"})
    assert out is None or out["value"] != "No experience with C++", out


def test_a_skills_question_about_years_or_a_licence_is_not_the_fact_bases():
    for label in ("Do you have 3 years of experience with Python?", "Do you have experience holding a Series 7 licence?"):
        assert bankdb.skill_answer({"label": label, "options": YN, "kind": "select"}) is None


def test_the_fact_base_layer_switched_off_answers_nothing(profile):
    profile["storage"]["facts"] = False
    out = A.resolve({"label": "Do you have experience with Kubernetes?", "options": YN, "required": True, "kind": "select"},
                    profile)
    assert out.get("method") != "facts"


def test_a_question_no_rule_names_takes_the_topic_of_its_nearest_examples(store, profile, monkeypatch):
    from jobfinder.answers import SAFE_FOR_SIMILAR
    safe = next(t for t in sorted(SAFE_FOR_SIMILAR) if t not in bankdb.ROUTE_NEVER)
    rows = [("example one", "Example one", safe, [1.0, 0.0, 0.0]), ("example two", "Example two", safe, [0.98, 0.2, 0.0]),
            ("example three", "Example three", safe, [0.97, 0.24, 0.0]),
            ("country of residence", "Country of residence", "country", [0.0, 1.0, 0.0]),
            ("country you live in", "Which country do you live in", "country", [0.05, 0.99, 0.0]),
            ("nation of residence", "Nation of residence", "country", [0.0, 0.98, 0.2])]
    for ln, lab, t, v in rows:
        store.db.execute("INSERT INTO question_examples (label_norm, label, topic, source, model, vec, added_at) "
                         "VALUES (?,?,?,?,?,?,0)", (ln, lab, t, "rule", "fake", array("f", bankdb._unit(v)).tobytes()))
    store.db.commit()
    bankdb._INDEX["rows"] = None
    bankdb._EMBED_CACHE.clear()
    vec = {"zzq wording one": [0.99, 0.1, 0.0], "zzq wording two": [0.0, 0.99, 0.1]}
    monkeypatch.setattr(bankdb, "embed", lambda texts, url=None, model=None, timeout=30.0: [vec[texts[0]]])
    sorter = A.Sorter([("Zebra crossing", "unknown_a"), ("Quartz watch", "unknown_b")])
    sorter.store = store
    try:
        t, sim, near = bankdb.route(store, "zzq wording one")
        assert t == safe and sim > bankdb.ROUTE_MIN
        q = {"label": "zzq wording one", "options": [], "required": True, "kind": "text"}
        assert A.resolve(q, profile, sorter=sorter)["method"] == "semantic"
        # a topic never taken from a similar wording (country) is left to the rules
        q2 = {"label": "zzq wording two", "options": [], "required": True, "kind": "text"}
        assert A.resolve(q2, profile, sorter=sorter).get("method") != "semantic"
        profile["storage"]["routing"] = False                     # switched off: not routed by meaning
        assert A.resolve(q, profile, sorter=sorter).get("method") != "semantic"
    finally:
        bankdb._INDEX["rows"] = None
        bankdb._EMBED_CACHE.clear()


def test_a_kept_model_pick_is_not_reused_until_reviewed(store, profile):
    q = {"label": "Which text editor do you reach for first?", "options": ["Vim", "Emacs", "Other"], "required": True,
         "kind": "select"}
    R.remember(store, q, "Vim", source="model")
    mem = R.Memory.from_store(store)
    assert A.resolve(q, profile, memory=mem).get("remembered") is None
    profile["storage"]["review_before_reuse"] = False
    assert A.resolve(q, profile, memory=mem).get("value") == "Vim"


def test_reviewed_answers_are_mirrored_and_their_uses_counted(store, profile):
    profile["known"] = [{"id": "finance", "ask": "FINRA", "answer": "No", "topic": "licenses"}]
    assert bankdb.sync_rules(store, profile) == 1
    out = A.resolve({"label": "Are you registered with FINRA?", "options": YN, "required": True, "kind": "select"}, profile)
    assert out["known_id"] == "finance"
    bankdb.rule_used(store, out["known_id"])
    assert store.db.execute("SELECT uses FROM answer_rules WHERE id = 'finance'").fetchone()[0] == 1
