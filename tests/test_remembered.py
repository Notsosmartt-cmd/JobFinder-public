"""Remember-my-answers (jobfinder/remembered.py) and the consent settings.
The wordings are copied from harvested forms."""
import pytest

from jobfinder import answers as A
from jobfinder import remembered as R
from jobfinder.store import Store


@pytest.fixture()
def store(tmp_path):
    return Store(str(tmp_path / "t.db"))


@pytest.fixture()
def profile():
    return A.load_profile(A.PROFILE_EXAMPLE)


def q(label, options=None, kind=None, required=True, flags=None):
    return {"label": label, "options": options or [], "kind": kind or ("select" if options else "text"),
            "required": required, "flags": flags}


def test_an_answer_given_once_is_used_next_time(store, profile):
    # (A time-zone question is the bank's now, so this uses one nothing in the bank answers.)
    tz = q("Which text editor do you reach for first?", ["Vim", "Emacs", "VS Code", "Other"])
    assert A.resolve(tz, profile)["action"] == "ask"
    assert R.remember(store, tz, "Vim", company="Ramp")
    mem = R.Memory.from_store(store)
    r = A.resolve(tz, profile, company="Stripe", memory=mem)
    assert r["action"] == "choose" and r["value"] == "Vim" and r["remembered"]
    # Different wording of the same question, near-identical: reused.
    r = A.resolve(q("Which text editor do you reach for first? ✱", ["Vim", "Emacs", "Other"]), profile, memory=mem)
    assert r["value"] == "Vim"


def test_a_saved_choice_is_only_used_when_the_form_still_offers_it(store, profile):
    lang = q("Which languages do you speak fluently?", ["English", "Spanish", "French"], kind="multiselect")
    R.remember(store, lang, ["English", "Spanish"])
    mem = R.Memory.from_store(store)
    assert A.resolve(lang, profile, memory=mem)["value"] == ["English", "Spanish"]
    other = q("Which languages do you speak fluently?", ["English", "German"], kind="multiselect")
    assert A.resolve(other, profile, memory=mem)["action"] == "ask"


def test_company_specific_answers_stay_with_their_company(store, profile):
    before = q("Have you interviewed with Ramp before?", ["Yes", "No"])
    R.remember(store, before, "Yes", company="Ramp", category="previously_interviewed")
    mem = R.Memory.from_store(store)
    assert A.resolve(before, profile, company="Ramp", memory=mem)["value"] == "Yes"
    generic = q("Have you interviewed with us before?", ["Yes", "No"])
    R.remember(store, generic, "No", company="Ramp", category="previously_interviewed")
    mem = R.Memory.from_store(store)
    assert A.resolve(generic, profile, company="Ramp", memory=mem)["value"] == "No"
    assert A.resolve(generic, profile, company="Stripe", memory=mem)["action"] == "ask"


def test_essays_the_owner_wrote_are_reused(store, profile):
    essay = q("Tell us about a project you are proud of.", kind="longtext")
    assert A.resolve(essay, profile)["action"] == "draft"
    R.remember(store, essay, "I built a payout reconciliation alarm for a mining pool...")
    mem = R.Memory.from_store(store)
    r = A.resolve(essay, profile, memory=mem)
    assert r["action"] == "fill" and r["value"].startswith("I built")
    banned = dict(essay, flags={"verdict": "policy", "canaries": []})
    assert A.resolve(banned, profile, memory=mem)["action"] == "fill"


def test_traps_and_bot_checks_are_never_remembered(store, profile):
    trap = q("What is to the left of your computer?",
             flags={"verdict": "injection", "canaries": ["Mona Lisa"]})
    assert not R.remember(store, trap, "A lamp")
    bot = q("Which of the following best describes you?", ["I am an AI or automated program", "I am a human being"])
    assert not R.remember(store, bot, "I am a human being", category="bot_check")
    R.remember(store, q("What is to the left of your computer?"), "A lamp")      # saved without the flag...
    mem = R.Memory.from_store(store)
    assert A.resolve(trap, profile, memory=mem)["action"] == "ask"             # ...never used on the flagged one


def test_loose_matches_only_suggest(store, profile):
    R.remember(store, q("What is your preferred work location?"), "Remote or Northern Virginia")
    mem = R.Memory.from_store(store)
    r = A.resolve(q("What location do you intend to work from?"), profile, memory=mem)
    assert r["action"] in ("ask", "draft") and r.get("suggestion") in (None, "Remote or Northern Virginia")


def test_saving_again_replaces_and_forget_removes(store):
    tz = q("Time Zone")
    R.remember(store, tz, "Eastern")
    R.remember(store, tz, "Eastern (UTC-5)")
    rows = R.list_all(store)
    assert len(rows) == 1 and rows[0]["value"] == "Eastern (UTC-5)"
    assert R.forget(store, rows[0]["id"]) and R.list_all(store) == []


def test_consent_settings(profile):
    rec = q("Do you consent to the use of an AI notetaker during your interviews?", ["Yes", "No"])
    assert A.resolve(rec, profile)["action"] == "ask"
    profile["acknowledgements"]["interview_recording"] = True
    assert A.resolve(rec, profile)["value"] == "Yes"
    lam = q("Interview Recording Consent", ["Yes, I consent to be recorded", "Opt out of recording"])
    assert A.resolve(lam, profile)["value"] == "Yes, I consent to be recorded"
    profile["acknowledgements"]["interview_recording"] = False
    assert A.resolve(lam, profile)["value"] == "Opt out of recording"
    ai = q("I agree to AI-powered application analysis", ["I agree"])
    profile["acknowledgements"]["ai_evaluation_consent"] = True
    assert A.resolve(ai, profile)["value"] == "I agree"


def test_ai_policy_is_ticked_only_with_the_no_model_text_condition(profile):
    pol = q("By checking this box, I confirm I have read the Candidate AI Responsible Use Policy.", ["Acknowledge"])
    assert A.resolve(pol, profile)["action"] == "ask"
    profile["acknowledgements"]["ai_policy"] = "acknowledge"
    r = A.resolve(pol, profile)
    assert r["value"] == "Acknowledge" and r["condition"] == "no_model_text"


def test_a_model_pick_is_never_reused_for_a_question_now_the_owners(store, profile):
    late = q("Are you in any late stage processes with competing companies, including offer stage?", ["Yes", "No"])
    assert R.remember(store, late, "No", company="Citadel", source="model")
    mem = R.Memory.from_store(store)
    assert mem.recall(late, company="Citadel") is None
    other = q("Which cloud provider have you used most?", ["AWS", "GCP", "Azure"])
    assert R.remember(store, other, "AWS", company="Citadel", source="model")
    assert R.Memory.from_store(store).recall(other, company="Citadel")["value"] == "AWS"


def test_a_pick_for_a_field_code_or_an_owner_question_is_never_kept(store, profile):
    assert not R.learn(store, q("QA_12794212", ["YES", "NO"]), "NO", company="Bask")
    assert not R.learn(store, q("_2607", ["None", "Some"]), "None", company="X")
    assert not R.learn(store, q("If you completed an internship this summer, did you receive a return offer?",
                                ["Yes", "No"]), "No", company="Citadel")
    assert R.learn(store, q("Which cloud provider have you used most?", ["AWS", "GCP", "Azure"]), "AWS", company="X")

@pytest.mark.parametrize("label,options,value", [
    ("Do you have 2 years of professional software engineering experience building backend services?", ["No", "Yes"], "Yes"),
    ("Full-time or Intern?", ["Full-time", "Internship"], "Internship"),
    ("Do you have at least the basic job requirements listed for this position on the posted job description?",
     ["No", "Yes"], "Yes"),
    ("What types of schedules you are willing to work?", ["Fully remote", "Hybrid", "Onsite/In-office"], "Hybrid"),
    ("Preference 2:", ["Application Engineering", "Platform Engineering", "Systems Engineering"], "Platform Engineering"),
])
def test_a_model_pick_tied_to_one_posting_or_to_the_owner_is_never_kept_or_reused(store, profile, label, options, value):
    assert not R.learn(store, q(label, options), value, company="X")
    # a row saved before the rule existed is never offered either
    R.remember(store, q(label, options), value, source="model")
    mem = R.Memory.from_store(store)
    assert mem.recall(q(label, options)) is None


def test_a_model_pick_for_a_plain_question_is_still_kept_and_its_reuse_is_counted(store, profile):
    ask = q("Which cloud provider have you used most?", ["AWS", "GCP", "Azure"])
    assert R.learn(store, ask, "AWS", company="X")
    mem = R.Memory.from_store(store)
    hit = mem.recall(ask)
    assert hit and hit["value"] == "AWS"
    mem.used(hit["id"])
    assert store.db.execute("SELECT uses FROM remembered_answers WHERE id = ?", (hit["id"],)).fetchone()[0] == 1
