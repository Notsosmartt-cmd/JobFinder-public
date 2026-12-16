"""Y Combinator Work at a Startup: board parsing and the experience filter."""
import html
import json

import pytest

from jobfinder.collectors import yc

META = {"slug": "luminal", "name": "Luminal", "batch": "S25"}
ROWS = [
    {"id": 83575, "title": "Cloud Inference Engineer", "location": "San Francisco, CA, US",
     "jobType": "Full-time", "salaryRange": "$150K - $250K",
     "sponsorsVisa": "US citizen/visa only", "minExperience": "Any (new grads ok)"},
    {"id": 94688, "title": "Senior Compiler Engineer", "location": "Remote (US)",
     "jobType": "Full-time", "minExperience": "6+ years"},
    {"id": 1, "title": "Software Engineer", "location": "NYC", "minExperience": "1+ years"},
]


def _page(company):
    blob = html.escape(json.dumps({"props": {"company": company}}), quote=True)
    return f'<div id="app" data-page="{blob}"></div>'


@pytest.mark.parametrize("text,ok", [
    ("Any (new grads ok)", True), ("1+ years", True), ("2+ years", True),
    ("3+ years", False), ("6+ years", False), ("", True), (None, True),
])
def test_entry_level_ok(text, ok):
    assert yc.entry_level_ok(text) is ok


def test_parse_board_and_jobs():
    company, rows = yc.parse_board(_page({"name": "Luminal", "batch": "S25", "jobs": ROWS}), META)
    jobs = yc.to_jobs(META, company, rows)
    assert [j.title for j in jobs] == ["Cloud Inference Engineer", "Software Engineer"]
    j = jobs[0]
    assert j.url == "https://www.workatastartup.com/jobs/83575"
    assert (j.platform, j.source, j.tiers, j.external_id) == ("yc", "yc:luminal", ["S"], "83575")
    assert "new grads ok" in j.description and len(j.description) < 200
    assert yc.to_jobs(META, company, rows)[1].remote is False
    assert yc.to_jobs(META, company, [ROWS[1]]) == []          # senior-only is dropped


def test_remote_flag_and_missing_page():
    row = dict(ROWS[0], location="Remote (US)")
    assert yc.to_jobs(META, {}, [row])[0].remote is True
    assert yc.parse_board("<html>login</html>", META) == (META, [])
