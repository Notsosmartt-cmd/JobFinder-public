"""The optional LLM layer.

Two properties matter more than anything else here:
  1. absence of LM Studio must never break a run;
  2. the model must never be able to influence what may be claimed on a resume.
Everything else is a scoring nicety.
"""
import json

import pytest

from jobfinder import llm
from jobfinder.score import LEVEL_WEIGHT_LLM, merge_llm, title_verdict


# --- degradation ------------------------------------------------------------

def test_no_lm_studio_is_a_normal_state(monkeypatch):
    monkeypatch.setattr(llm, "_get", lambda *a, **k: None)
    assert llm.available_models() == []
    assert llm.pick_model() is None
    assert llm.available() is False


def test_scoring_without_a_verdict_is_the_deterministic_path():
    for title in ("Software Engineer, New Grad", "Senior Staff Engineer",
                  "Customer Support Engineer (Tier 1)"):
        assert merge_llm(title, None)[0] == title_verdict(title)[0]


def test_a_low_confidence_verdict_is_ignored():
    v = {"level": "intern", "variant": "AII", "confidence": 0.2}
    assert merge_llm("Software Engineer", v)[0] == title_verdict("Software Engineer")[0]


# --- the guard rails --------------------------------------------------------

def test_model_cannot_override_a_specific_regex_rule():
    """The model called "Customer Support Engineer (Tier 1)" an entry-level
    engineering role. NON_ENG is right and must win."""
    v = {"level": "entry", "variant": "SWE", "confidence": 0.95}
    weight, variant, why = merge_llm("Customer Support Engineer (Tier 1)", v)
    assert weight == 0.02
    assert why.startswith("non_eng")
    assert variant == "SWE"          # it may still propose the family


@pytest.mark.parametrize("title,expected", [
    ("Senior Staff Security Engineer", 0.05),
    ("PhD Research Scientist Intern", 0.03),
    ("GTM Strategy and Operations Associate", 0.02),
    ("Software Engineering Intern (Fall 2026)", 0.03),
])
def test_trusted_rules_survive_an_enthusiastic_model(title, expected):
    v = {"level": "new_grad", "variant": "SWE", "confidence": 1.0}
    assert merge_llm(title, v)[0] == expected


def test_model_fills_only_the_ambiguous_middle():
    """A plain engineering title is where the regexes are guessing."""
    base, rule = title_verdict("Software Engineer (Libraries Platform)")
    assert rule == "generic_eng" and base == 0.75
    v = {"level": "intern", "variant": "AII", "confidence": 0.9}
    assert merge_llm("Software Engineer (Libraries Platform)", v)[0] == 1.0


def test_unknown_level_defers_to_the_regexes():
    """bonsai labelled every generic title "entry" until the prompt offered an
    explicit "unknown". That answer must mean "keep what you had"."""
    v = {"level": "unknown", "variant": "SEC", "confidence": 0.9}
    weight, variant, _ = merge_llm("Security Engineer", v)
    assert weight == title_verdict("Security Engineer")[0]
    assert variant == "SEC"


def test_llm_has_no_route_into_the_fact_base():
    """Structural, not stylistic: the module cannot reach the claims layer.

    Checks imports and calls rather than the text, since the docstring
    legitimately explains WHY it must not touch the fact base."""
    import ast
    import inspect
    tree = ast.parse(inspect.getsource(llm))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(a.name for a in node.names)
    for banned in ("factbase", "tag", "resumes"):
        assert not any(banned in i for i in imported),             f"llm.py must not import {banned}"
    calls = {n.func.id for n in ast.walk(tree)
             if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "tag_job" not in calls


# --- reply parsing ----------------------------------------------------------

@pytest.mark.parametrize("reply", [
    '{"level":"intern","variant":"AII","us_role":true,"confidence":0.9}',
    '```json\n{"level":"intern","variant":"AII","confidence":0.9}\n```',
    '{"level":"intern","variant":"AII","confidence":0.9,}',          # trailing comma
    '<think>hmm</think>{"level":"intern","variant":"AII","confidence":0.9}',
])
def test_lenient_json_handles_local_model_output(reply):
    import re as _re
    cleaned = _re.sub(r"<think>.*?</think>", "", reply, flags=_re.DOTALL)
    data = llm.loads_lenient(cleaned)
    assert data and data["level"] == "intern"


def test_garbage_is_none_not_a_guess():
    assert llm.loads_lenient("I think this is an internship!") is None
    assert llm.loads_lenient("") is None


def test_invalid_verdict_is_discarded(monkeypatch):
    """A malformed verdict is worse than no verdict, so classify returns None."""
    monkeypatch.setattr(llm, "chat", lambda *a, **k:
                        '{"level":"junior-ish","variant":"QQQ","confidence":1}')
    assert llm.classify("A", "B", "C", "", "m") is None


def test_level_weights_agree_between_modules():
    for level, w in llm.LEVEL_WEIGHT.items():
        if w is None:
            assert level not in LEVEL_WEIGHT_LLM   # unknown defers
        else:
            assert LEVEL_WEIGHT_LLM[level] == w


def test_preferred_models_are_the_owners_order():
    assert llm.PREFERRED[0] == "ternary-bonsai-2-27b" and llm.PREFERRED[1].endswith("bonsai-27b")
    assert "qwen3.5-9b" in llm.PREFERRED[2]


# --- context-length control ---------------------------------------------------

# (scripts/pipeline/common.py) - jobfinder's version is REST-only (no `lms`
# CLI dependency) and best-effort: a caller that raises mail scan concurrency
# can use this to make sure the model's loaded context has room to share
# across that many slots, but nothing here is required for the scan to work.

def test_set_context_length_posts_the_right_payload(monkeypatch):
    seen = {}

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["body"] = json.loads(req.data.decode())
        return FakeResp()

    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    ok = llm.set_context_length("bonsai-27b", 16384, url="http://localhost:1234")
    assert ok is True
    assert seen["url"] == "http://localhost:1234/api/v1/models/load"
    assert seen["body"] == {"model": "bonsai-27b", "context_length": 16384}


def test_set_context_length_never_raises_when_lm_studio_is_down(monkeypatch):
    def fake_urlopen(req, timeout=None):
        raise OSError("connection refused")
    monkeypatch.setattr(llm.urllib.request, "urlopen", fake_urlopen)
    assert llm.set_context_length("m", 8192) is False


def test_set_context_length_reports_a_non_2xx_as_failure(monkeypatch):
    class FakeResp:
        status = 404
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(llm.urllib.request, "urlopen",
                        lambda req, timeout=None: FakeResp())
    assert llm.set_context_length("m", 8192) is False


def test_bonsai_2_is_the_default_for_everything_and_old_verdicts_are_kept_until_replaced(monkeypatch, tmp_path):
    from jobfinder.store import Store
    assert llm.PREFERRED[0] == "ternary-bonsai-2-27b" == llm.WRITER_PREFERRED[0] and llm.PREFERRED[0] in llm.KEEP_LOADED
    monkeypatch.setattr(llm, "available_models", lambda url=None: ["laya", "prism-ml/bonsai-27b", "ternary-bonsai-2-27b"])
    assert llm.pick_writer() == llm.pick_model() == "ternary-bonsai-2-27b"
    monkeypatch.setattr(llm, "available_models", lambda url=None: ["laya", "prism-ml/bonsai-27b"])
    assert llm.pick_writer() == llm.pick_model() == "prism-ml/bonsai-27b"            # the fallback
    store = Store(str(tmp_path / "t.db"))
    llm.ensure_schema(store)
    ins = "INSERT INTO llm_verdicts (job_id,model,version,level,variant,us_role,confidence,created_at) VALUES (?,?,?,?,?,?,?,?)"
    store.db.execute(ins, ("a", "prism-ml/bonsai-27b", llm.PROMPT_VERSION, "entry", "SWE", 1, 0.9, 1))
    store.db.execute(ins, ("b", "prism-ml/bonsai-27b", llm.PROMPT_VERSION, "senior", "SEC", 1, 0.9, 1))
    store.db.execute(ins, ("b", "ternary-bonsai-2-27b", llm.PROMPT_VERSION, "new_grad", "SEC", 1, 0.9, 2))
    got = llm.verdicts_for(store, "ternary-bonsai-2-27b")
    assert got["a"]["level"] == "entry" and got["b"]["level"] == "new_grad"         # old kept, new wins
    assert set(llm.verdicts_for(store, "ternary-bonsai-2-27b", fallback=False)) == {"b"}
