"""Settings: the home area, the first-run check, and what the bot says when nothing is filled in."""
import pytest
import yaml

from jobfinder import answers, area, coverletter, people, settings

EMPTY = yaml.safe_load(settings.EXAMPLE.with_name("answers.example.yaml").read_text(encoding="utf-8"))


def _area(monkeypatch, **values):
    monkeypatch.setitem(settings.load(), "local_area", values)


def test_no_home_area_means_nothing_is_local():
    assert not area.enabled() and area.is_local("Columbus, OH") == 0


@pytest.mark.parametrize("location,url,want", [
    ("Columbus, OH", "", 1), ("US-OH-Columbus", "", 1), ("Columbus, Ohio, United States", "", 1),
    ("Columbus, GA", "", 0), ("Columbus", "", 0), ("Remote", "", 0), ("Central Ohio Region", "", 1),
    ("", "https://x.wd1.myworkdayjobs.com/a/job/Columbus-OH/Engineer_R1", 1),
    ("", "https://x.wd1.myworkdayjobs.com/a/job/Columbus-GA/Engineer_R1", 0)])
def test_a_city_needs_its_state(monkeypatch, location, url, want):
    _area(monkeypatch, name="Columbus area", state="OH", state_name="Ohio", cities=["Columbus", "Dublin"],
          regions=["central ohio region"])
    assert area.is_local(location, url) == want


@pytest.mark.parametrize("label", [
    "Are you a U.S. citizen?", "Will you require sponsorship?", "Have you ever been convicted of a felony?",
    "Have you previously worked at Example Corp?", "Are you bound by a non-compete agreement?", "Are you a protected veteran?",
    "Has a professional license of yours ever been revoked?", "Are you willing to relocate?",
    "Do you have any outside business activities?", "Do you have experience using AI tools?",
    "Do you live within commuting distance of Austin, Texas?"])
def test_an_empty_profile_claims_nothing(label):
    q = {"label": label, "kind": "select", "options": ["Yes", "No"], "required": True}
    assert answers.resolve(q, EMPTY, company="Example Corp")["action"] not in ("fill", "choose")


def test_the_bot_lists_what_it_still_needs():
    assert set(answers.missing_facts(EMPTY)) == set(answers.MUST_HAVE)


def test_the_example_letter_is_never_sendable():
    job = {"title": "Software Engineer", "company": "Example Corp", "description": "Python APIs", "location": ""}
    path = settings.ROOT / "cover_letters" / "presets.example.yaml"
    said = []
    assert coverletter.compose(job, use_model=False, path=path, log=said.append) is None
    assert "placeholder" in said[-1]
    assert any("placeholder" in p for p in coverletter.check_presets(path))


def test_a_note_without_settings_makes_no_claim():
    note = people.draft_note({"name": "Sam Lee", "relation": "recruiter"}, {"title": "Engineer", "url": ""}, "Example Corp")
    assert "Sam" in note and "None" not in note and "  " not in note


def test_init_never_overwrites(tmp_path):
    for example in settings.PERSONAL.values():
        (tmp_path / example).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / example).write_text("example", encoding="utf-8")
    (tmp_path / "answers.local.yaml").write_text("mine", encoding="utf-8")
    assert "answers.local.yaml" not in settings.init(tmp_path)
    assert (tmp_path / "answers.local.yaml").read_text(encoding="utf-8") == "mine"


def test_the_pipeline_opens_before_the_first_application(tmp_path):
    from jobfinder import pipeline
    from jobfinder.store import Store
    assert pipeline.records(Store(str(tmp_path / "new.db"))) == []
