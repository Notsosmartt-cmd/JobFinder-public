"""Board discovery: finding companies' own boards, reading each once, registering the fitting ones into
sources_discovered.yaml. No test reaches a real site: every response here is made up."""
import asyncio
import json

import httpx
import pytest

from jobfinder import config, discovery
from jobfinder.normalize import Job
from jobfinder.store import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = Store(tmp_path / "jobs.db")
    discovery.ensure(s.db)
    monkeypatch.setattr(discovery, "registered", lambda cfg=None: ({("greenhouse", "stripe")}, {"stripe"}))
    monkeypatch.setattr(discovery, "busy", lambda store, root=None: False)
    return s


class Resp:
    def __init__(self, text="", status=200, data=None):
        self.text = text if data is None else json.dumps(data)
        self.status_code = status
        self._data = data

    def json(self):
        return self._data if self._data is not None else json.loads(self.text)


class FakeClient:
    """Answers by URL (a callable may look at params); records what was asked."""
    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def get(self, url, params=None, **_kw):
        self.asked.append((url, params))
        hit = self.pages.get(url)
        if callable(hit):
            return hit(params or {})
        return hit if hit is not None else Resp("", 404)


def polite(pages, delays=None):
    clock = {"t": 0.0}

    def sleep(s):
        (delays if delays is not None else []).append(s)
        clock["t"] += s
    return discovery.Polite(FakeClient(pages), sleep=sleep, clock=lambda: clock["t"])


# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,expect", [
    ("https://boards.greenhouse.io/spacex/jobs/123", ("greenhouse", "spacex")),
    ("https://job-boards.greenhouse.io/klaviyocampus/jobs/9", ("greenhouse", "klaviyocampus")),
    ("https://boards.greenhouse.io/embed/job_app?token=1&for=Figma", ("greenhouse", "figma")),
    ("https://jobs.lever.co/hermeus/0918a728", ("lever", "hermeus")),
    ("https://jobs.ashbyhq.com/Merge%20Labs/abc", ("ashby", "Merge Labs")),
    ("https://apply.workable.com/bask-health-1/j/ABC/", ("workable", "bask-health-1")),
    ("https://ats.rippling.com/acme/jobs/uuid", ("rippling", "acme")),
    ("https://jobs.smartrecruiters.com/oneclick-ui/company/Bosch/publication/1", ("smartrecruiters", "bosch")),
    ("https://kla.wd1.myworkdayjobs.com/en-US/Search/job/x", ("workday", "kla|wd1|Search")),
    ("https://www.linkedin.com/jobs/view/123", None),
    ("https://boards.greenhouse.io/embed/job_board", None),
])
def test_board_of_reads_the_hiring_system_and_slug(url, expect):
    assert discovery.board_of(url) == expect


def test_robots_delay_is_kept_and_never_under_the_floor():
    text = "User-agent: AhrefsBot\nDisallow:\nCrawl-delay: 10\n\nUser-agent: *\nDisallow: /private\n"
    assert discovery.parse_robots(text, 10.0) == (10.0, ["/private"])
    assert discovery.parse_robots("Crawl-delay: 2", 10.0)[0] == 10.0
    assert discovery.parse_robots("Crawl-delay: 30", 10.0)[0] == 30.0


def test_polite_waits_between_requests_to_one_host_and_stops_at_a_challenge():
    delays = []
    p = polite({"https://jobs.x.vc/robots.txt": Resp("User-agent: *\nCrawl-delay: 12\nDisallow: /admin"),
                "https://jobs.x.vc/a": Resp("ok"), "https://jobs.x.vc/b": Resp("ok"),
                "https://jobs.y.vc/robots.txt": Resp("", 404),
                "https://jobs.y.vc/c": Resp("<html><title>Just a moment...</title>", 503)}, delays)
    p.get("https://jobs.x.vc/a")
    p.get("https://jobs.x.vc/b")
    assert delays and all(d >= 10.0 for d in delays) and pytest.approx(sum(delays)) == 24.0
    with pytest.raises(discovery.Blocked):
        p.get("https://jobs.x.vc/admin/x")
    with pytest.raises(discovery.Blocked):
        p.get("https://jobs.y.vc/c")
    with pytest.raises(discovery.Blocked):           # a challenged host is left for the rest of the run
        p.get("https://jobs.y.vc/d")


def test_list_links_to_unregistered_boards_become_candidates(store):
    store.upsert([
        Job("SpaceX", "Software Engineer New Grad", "https://boards.greenhouse.io/spacex/jobs/1", "tracker:x", "tracker"),
        Job("SpaceX", "Software Engineer Intern", "https://boards.greenhouse.io/spacex/jobs/2", "tracker:x", "tracker"),
        Job("Stripe", "SWE New Grad", "https://boards.greenhouse.io/stripe/jobs/3", "tracker:x", "tracker"),
        Job("Acme", "Engineer", "https://acme.com/careers/1", "tracker:x", "tracker"),
    ])
    res = discovery.from_database(store)
    rows = {(r["platform"], r["slug"]): r for r in store.db.execute("SELECT * FROM board_candidates")}
    assert res["new"] == 1 and set(rows) == {("greenhouse", "spacex")}
    assert rows[("greenhouse", "spacex")]["company"] == "SpaceX"
    assert json.loads(rows[("greenhouse", "spacex")]["evidence"])["name_confirmed"] is True


def _getro_page(job):
    nd = {"props": {"pageProps": {"initialState": {"jobs": {"currentJob": job}}}}}
    return Resp(f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(nd)}</script></html>')


def test_getro_opens_only_entry_level_pages_and_keeps_board_links(store):
    host = "https://jobs.fund.vc"
    sitemap = "".join(f"<url><loc>{host}/companies/{c}/jobs/{i}-{t}</loc></url>" for c, i, t in [
        ("acme", 1, "software-engineer-new-grad"), ("acme", 2, "software-engineer-intern"),
        ("bigco", 3, "senior-staff-engineer"), ("linkco", 4, "security-engineer-intern"),
        ("salesy", 5, "account-executive")])
    pages = {
        f"{host}/robots.txt": Resp("User-agent: AhrefsBot\nCrawl-delay: 10"),
        f"{host}/sitemap.xml": Resp(f'<?xml version="1.0"?><urlset>{sitemap}</urlset>'),
        f"{host}/companies/acme/jobs/1-software-engineer-new-grad": _getro_page({
            "title": "Software Engineer, New Grad", "url": "https://jobs.ashbyhq.com/acme/1",
            "organization": {"name": "Acme", "stage": "series_b", "headCount": 3, "industryTags": ["Fintech"]}}),
        f"{host}/companies/linkco/jobs/4-security-engineer-intern": _getro_page({
            "title": "Security Engineer Intern", "url": "https://www.linkedin.com/jobs/view/9",
            "organization": {"name": "LinkCo"}}),
    }
    p = polite(pages)
    res = discovery.from_getro(store, {"name": "Fund", "host": "jobs.fund.vc"}, p)
    asked = [u for u, _ in p.client.asked]
    assert f"{host}/companies/bigco/jobs/3-senior-staff-engineer" not in asked
    assert f"{host}/companies/acme/jobs/2-software-engineer-intern" not in asked     # one page per company
    assert res["opened"] == 2 and res["boards"] == 1
    row = store.db.execute("SELECT * FROM board_candidates").fetchone()
    assert (row["platform"], row["slug"], row["company"]) == ("ashby", "acme", "Acme")
    ev = json.loads(row["evidence"])
    assert ev["stage"] == "series_b" and ev["investor"] == "Fund" and json.loads(row["found_by"]) == ["getro:Fund"]


def test_getro_sitemap_index_is_followed_one_level(store):
    host = "https://jobs.lux.vc"
    pages = {f"{host}/robots.txt": Resp(""),
             f"{host}/sitemap.xml": Resp(f"<sitemapindex><sitemap><loc>{host}/sitemap_jobs1.xml</loc></sitemap>"
                                         f"<sitemap><loc>{host}/sitemap_main.xml</loc></sitemap></sitemapindex>"),
             f"{host}/sitemap_jobs1.xml": Resp(f"<urlset><url><loc>{host}/companies/z/jobs/7-data-engineer-intern</loc>"
                                               "</url></urlset>")}
    p = polite(pages)
    assert discovery._sitemap_urls(p, "jobs.lux.vc") == [f"{host}/companies/z/jobs/7-data-engineer-intern"]
    assert f"{host}/sitemap_main.xml" not in [u for u, _ in p.client.asked]


def test_consider_gives_company_names_only(store):
    host = "https://jobs.big.vc"
    p = polite({f"{host}/robots.txt": Resp(""),
                f"{host}/sitemap.xml": Resp(f"<urlset><url><loc>{host}/company/eka-robotics</loc></url>"
                                            f"<url><loc>{host}/jobs/eka-robotics</loc></url>"
                                            f"<url><loc>{host}/jobs/valon</loc></url>"
                                            f"<url><loc>{host}/company/patch-2</loc></url></urlset>")})
    res = discovery.from_consider(store, {"name": "Big", "host": "jobs.big.vc"}, p)
    assert res["companies"] == 3
    names = {r["company"] for r in store.db.execute("SELECT company FROM board_candidates WHERE platform='name'")}
    assert names == {"Eka Robotics", "Patch", "Valon"}
    assert len(p.client.asked) == 2                  # robots.txt and the sitemap; no job API


def test_common_crawl_falls_back_to_an_older_crawl(store):
    info = [{"id": "CC-NEW", "cdx-api": "https://cc/new"}, {"id": "CC-OLD", "cdx-api": "https://cc/old"}]
    lines = "\n".join(json.dumps({"url": u}) for u in [
        "https://jobs.ashbyhq.com/acme/1", "https://jobs.ashbyhq.com/acme/2", "https://jobs.ashbyhq.com/beta",
        "https://jobs.ashbyhq.com/api/x"])

    def old(params):
        return Resp(data={"pages": 1}) if params.get("showNumPages") else Resp(lines)
    client = FakeClient({discovery.CC_INFO: Resp(data=info), "https://cc/new": Resp("Gateway Time-out", 504),
                         "https://cc/old": old})
    res = discovery.from_common_crawl(store, hosts=("jobs.ashbyhq.com",), client=client, sleep=lambda s: None)
    assert res["hosts"]["jobs.ashbyhq.com"] == {"crawl": "CC-OLD", "slugs": 2, "new": 2}
    assert {r["slug"] for r in store.db.execute("SELECT slug FROM board_candidates")} == {"acme", "beta"}


def test_hacker_news_links_and_name_leads(store):
    item = {"children": [
        {"text": "Acme | Software Engineer | NYC | <a href=\"https:&#x2F;&#x2F;jobs.lever.co&#x2F;acme&#x2F;1\">apply</a>"},
        {"text": "Beta Labs | New grads welcome | San Francisco | email us"},
        {"text": "Gamma | Senior only | Berlin"},
    ]}
    client = FakeClient({discovery.HN_SEARCH: Resp(data={"hits": [{"title": "Ask HN: Who is hiring? (November 2026)",
                                                                    "objectID": "1"}]}),
                         discovery.HN_ITEM.format(id="1"): Resp(data=item)})
    res = discovery.from_hn(store, client=client)
    assert res["boards"] == 1 and res["name_leads"] == 1
    rows = {(r["platform"], r["company"]) for r in store.db.execute("SELECT platform, company FROM board_candidates")}
    assert rows == {("lever", "Acme"), ("name", "Beta Labs")}


def test_funding_headlines_give_company_names():
    xml = ("<rss><channel><title>TechCrunch</title>"
           "<item><title>Acme raises $12M to build payment rails</title></item>"
           "<item><title><![CDATA[Zeta Labs, a security startup, lands $40M Series B]]></title></item>"
           "<item><title>Why seed rounds are shrinking</title></item>"
           "<item><title>Exclusive: Orbit Raises $8M Seed</title></item></channel></rss>")
    assert discovery.funding_names(xml) == ["Acme", "Zeta Labs", "Orbit"]


def _job(title, location="New York, NY", description=""):
    return Job("x", title, "https://x/1", "ashby:x", "ashby", location=location, description=description)


def test_evaluate_counts_us_entry_level_fitting_postings():
    res = discovery.evaluate([_job("Software Engineer, New Grad"), _job("Security Engineer Intern"),
                              _job("Senior Software Engineer"), _job("Account Executive Intern"),
                              _job("Software Engineer Intern", location="London, United Kingdom")])
    assert (res["jobs"], res["us_jobs"], res["fits"]) == (5, 4, 2)
    assert res["titles"] == ["Software Engineer, New Grad", "Security Engineer Intern"]


def test_probe_records_verdicts_and_confirms_a_name(store, monkeypatch):
    for slug, src in [("fit", "cc"), ("nofit", "lists"), ("gone", "lists")]:
        discovery.note(store.db, "ashby", slug, None if src == "cc" else slug.title(), src,
                       {} if src == "cc" else {"name_confirmed": True})

    async def read(client, platform, slug):
        return {"fit": ("ok", [_job("Software Engineer Intern")]), "nofit": ("ok", [_job("Staff Engineer")]),
                "gone": ("dead", [])}[slug]

    async def name(client, platform, slug):
        return "Fit Co"
    monkeypatch.setattr(discovery, "_read_board", read)
    monkeypatch.setattr(discovery, "board_name", name)
    res = discovery.probe(store, limit=10)
    got = {r["slug"]: r for r in store.db.execute("SELECT * FROM board_candidates")}
    assert res["asked"] == 3 and got["fit"]["verdict"] == "fits" and got["fit"]["company"] == "Fit Co"
    assert json.loads(got["fit"]["evidence"])["name_confirmed"] is True
    assert got["nofit"]["verdict"] == "no_fit" and got["gone"]["verdict"] == "dead"
    assert discovery.probe(store, limit=10)["asked"] == 0          # nothing is due again the same day


def test_a_system_that_answers_429_is_not_asked_again_in_that_read(store, monkeypatch):
    for i in range(6):
        discovery.note(store.db, "greenhouse", f"g{i}", f"G{i}", "cc", {})
    discovery.note(store.db, "ashby", "a", "A", "cc", {})
    asked = []

    async def read(client, platform, slug):
        asked.append(slug)
        return ("error: HTTP 429", []) if platform == "greenhouse" else ("ok", [_job("Staff Engineer")])
    monkeypatch.setattr(discovery, "_read_board", read)
    res = discovery.probe(store, limit=10, concurrency=1)
    assert res == {"asked": 1, "no_fit": 1, "held": 6}
    assert sum(s.startswith("g") for s in asked) == 1                    # one refusal, then no more of that system
    left = {r["slug"]: r["verdict"] for r in store.db.execute("SELECT * FROM board_candidates")}
    assert left["a"] == "no_fit" and all(v == "new" for s, v in left.items() if s != "a")   # they wait, not "error"


def test_probe_can_be_kept_to_one_system(store, monkeypatch):
    discovery.note(store.db, "ashby", "one", "One", "cc", {})
    discovery.note(store.db, "workable", "two", "Two", "cc", {})
    asked = []

    async def read(client, platform, slug):
        asked.append(platform)
        return "ok", [_job("Staff Engineer")]
    monkeypatch.setattr(discovery, "_read_board", read)
    assert discovery.probe(store, limit=10, platforms=("ashby",))["asked"] == 1 and asked == ["ashby"]
    left = {r["slug"]: r["verdict"] for r in store.db.execute("SELECT * FROM board_candidates")}
    assert left == {"one": "no_fit", "two": "new"}             # the other system's board still waits


def _fit(store, platform, slug, company, confirmed=True, found_by="lists", evidence=None, fits=2):
    ev = {"name_confirmed": confirmed, **(evidence or {})}
    discovery.note(store.db, platform, slug, company, found_by, ev)
    store.db.execute("UPDATE board_candidates SET verdict='fits', fits=?, titles=? WHERE platform=? AND slug=?",
                     (fits, json.dumps(["Software Engineer, New Grad"]), platform, slug))


def test_industry_tags_given_as_rows_do_not_stop_registration(store):
    _fit(store, "ashby", "legalco", "Legal Co", found_by="getro:Accel",
         evidence={"stage": "series_d", "industries": [{"description": "Cyber Security"}, {"description": "Payments"}]})
    row = store.db.execute("SELECT * FROM board_candidates WHERE slug='legalco'").fetchone()
    assert discovery.tiers_for(row) == (["C", "S"], "fintech", "SEC")
    assert [e["slug"] for e in discovery.register(store, dry_run=True)] == ["legalco"]


def test_register_writes_the_fitting_boards_and_skips_the_rest(store, monkeypatch):
    monkeypatch.setattr(config, "is_banned", lambda name: name == "Banned Co")
    _fit(store, "ashby", "acme", "Acme", found_by="getro:Multicoin",
         evidence={"stage": "series_a", "industries": ["Crypto", "Web3"]})
    _fit(store, "greenhouse", "stripe2", "Stripe")                       # company already registered
    _fit(store, "lever", "banned", "Banned Co")
    _fit(store, "ashby", "guess", "Guess", confirmed=False)              # name no page confirmed
    _fit(store, "workday", "kla|wd1|Search", "KLA")                       # Workday: a separate list
    out = discovery.register(store, limit=10)
    assert [e["name"] for e in out] == ["Acme"]
    assert out[0]["tiers"] == ["C", "S", "X"] and out[0]["found_by"] == ["getro:Multicoin"]
    verdicts = dict(store.db.execute("SELECT slug, verdict FROM board_candidates").fetchall())
    assert verdicts == {"acme": "registered", "stripe2": "known", "banned": "banned", "guess": "fits",
                        "kla|wd1|Search": "fits"}
    text = discovery.DISCOVERED.read_text(encoding="utf-8")
    assert text.startswith("# Boards found") and 'slug: "acme"' in text


def test_the_registry_takes_in_discovered_boards_and_reject_takes_one_out(store):
    _fit(store, "ashby", "acme-xyz", "Acme Xyz Labs")
    discovery.register(store, limit=5)
    names = {c["name"] for c in config.companies(platforms=["ashby"])}
    assert "Acme Xyz Labs" in names
    assert discovery.reject(store, "ashby", "acme-xyz") is True
    assert "Acme Xyz Labs" not in {c["name"] for c in config.companies(platforms=["ashby"])}
    assert store.db.execute("SELECT verdict FROM board_candidates WHERE slug='acme-xyz'").fetchone()[0] == "rejected"
    discovery.note(store.db, "ashby", "acme-xyz", "Acme Xyz Labs", "cc")  # found again later: stays rejected
    assert store.db.execute("SELECT verdict FROM board_candidates WHERE slug='acme-xyz'").fetchone()[0] == "rejected"
    assert discovery.register(store, limit=5) == []


def test_weekly_cap_counts_what_was_registered_in_the_last_seven_days(store, monkeypatch):
    monkeypatch.setattr(discovery, "_settings", lambda: {"weekly_register": 2})
    for i in range(4):
        _fit(store, "ashby", f"cap{i}", f"Capped Company {i}")
    assert len(discovery.register(store, now=2_000_000)) == 2
    assert len(discovery.register(store, now=2_000_100)) == 0          # the week's room is used
    assert len(discovery.register(store, now=2_000_000 + 8 * 86400)) == 2


def test_nothing_is_written_while_a_batch_or_scan_runs(store, monkeypatch):
    monkeypatch.setattr(discovery, "busy", lambda store, root=None: True)
    assert discovery.run(store, ("lists",), log=lambda m: None) == {"skipped": True}


def test_tiers_for_reads_stage_and_industry():
    row = {"evidence": json.dumps({"industries": ["Payments", "Fintech"]}), "found_by": json.dumps(["lists"])}
    assert discovery.tiers_for(row) == (["C"], "fintech", "SWE")
    row = {"evidence": json.dumps({"stage": "seed", "industries": ["Cybersecurity", "Defense"]}),
           "found_by": json.dumps(["cc"])}
    assert discovery.tiers_for(row) == (["C", "S", "F"], None, "SEC")


def test_same_company_needs_a_whole_name():
    assert discovery.same_company("Merge Labs", "Merge Labs Inc")
    assert not discovery.same_company("Merge Labs", "Merge")
    assert not discovery.same_company("Neon", "Neonode")


def test_the_speedyapply_intern_table_and_ai_lists_are_read():
    from jobfinder.collectors import trackers
    md = {name: paths for name, _repo, _b, paths in trackers.MARKDOWN}
    assert "README.md" in md["speedyapply"] and md["speedyapply-ai"] == ["NEW_GRAD_USA.md", "README.md"]
    assert not any("zapply" in repo for _n, repo, _b, _p in trackers.MARKDOWN)


def test_read_board_uses_the_collectors_adapter(monkeypatch):
    def handler(request):
        if "ashbyhq" in str(request.url):
            return httpx.Response(200, json={"jobs": [{"title": "Data Engineer Intern", "location": "Austin, TX",
                                                       "jobUrl": "https://jobs.ashbyhq.com/acme/1", "id": "1"}]})
        return httpx.Response(404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await discovery._read_board(c, "ashby", "acme"), await discovery._read_board(c, "lever", "nope")
    (s1, jobs), (s2, _) = asyncio.run(go())
    assert s1 == "ok" and jobs[0].title == "Data Engineer Intern" and s2 == "dead"


@pytest.mark.parametrize("title,ok", [
    ("Software Engineer Intern", True), ("Software Engineer, New Grad", True),
    ("Software Engineering Intern (Summer 2026)", False),           # a term already over
    ("Full Stack Software Engineer (Mid-Staff)", False), ("Product Manager Intern", False),
    ("Quantitative Research Intern", False),
])
def test_a_fitting_posting_is_early_career_technical_work_by_the_scorers_own_verdict(title, ok):
    assert discovery.fits(title) is ok


def test_recheck_drops_registered_boards_that_no_longer_fit(store, monkeypatch):
    _fit(store, "ashby", "keep", "Keep Co")
    _fit(store, "ashby", "drop", "Drop Co")
    _fit(store, "ashby", "quiet", "Quiet Co")
    discovery.register(store, limit=10)

    async def read(client, platform, slug):
        return {"keep": ("ok", [_job("Software Engineer Intern")]), "drop": ("ok", [_job("Senior Engineer")]),
                "quiet": ("error: HTTP 503", [])}[slug]
    monkeypatch.setattr(discovery, "_read_board", read)
    res = discovery.recheck(store)
    assert (res["kept"], res["dropped"], res["names"]) == (2, 1, ["Drop Co"])
    text = discovery.DISCOVERED.read_text(encoding="utf-8")
    assert '"keep"' in text and '"quiet"' in text and '"drop"' not in text
    assert store.db.execute("SELECT verdict FROM board_candidates WHERE slug='drop'").fetchone()[0] == "no_fit"


def test_a_run_stops_when_a_batch_starts_and_only_one_run_holds_the_lock(store, monkeypatch, tmp_path):
    calls = {"n": 0}

    def busy(store, root=None):
        calls["n"] += 1
        return calls["n"] > 1                         # free at the start, a batch begins right after
    monkeypatch.setattr(discovery, "busy", busy)
    monkeypatch.setattr(discovery, "_settings", lambda: {"vc_boards": [{"name": "F", "host": "jobs.f.vc",
                                                                         "platform": "getro"}]})
    monkeypatch.setattr(discovery, "from_getro", lambda *a, **k: pytest.fail("no board is read after a batch starts"))
    out = discovery.run(store, ("lists", "getro"), log=lambda m: None, root=tmp_path)
    assert out["stopped"] is True and "lists" in out
    assert not (tmp_path / "logs" / "discovery.lock").exists()        # the lock is let go
    monkeypatch.setattr(discovery, "busy", lambda store, root=None: False)
    import os
    (tmp_path / "logs" / "discovery.lock").write_text(f"{os.getpid()} 1")   # another live run
    assert discovery.run(store, ("lists",), log=lambda m: None, root=tmp_path) == {"skipped": True}


def test_a_registered_board_found_later_on_a_venture_board_gains_its_tiers(store):
    _fit(store, "ashby", "acme", "Acme")
    discovery.register(store, limit=5)
    assert "tiers: [C]," in discovery.DISCOVERED.read_text(encoding="utf-8")
    discovery.note(store.db, "ashby", "acme", "Acme", "getro:Multicoin", {"stage": "series_a", "industries": ["Crypto"]})
    assert discovery.refresh_tiers(store) == 1
    text = discovery.DISCOVERED.read_text(encoding="utf-8")
    assert "tiers: [C, S, X]," in text
    assert any(c["name"] == "Acme" and c["tiers"] == ["C", "S", "X"] for c in config.companies(platforms=["ashby"]))
    assert discovery.refresh_tiers(store) == 0


def test_a_lock_left_by_a_process_that_ended_is_taken_over(tmp_path, monkeypatch):
    lock = tmp_path / "logs" / "discovery.lock"
    lock.parent.mkdir()
    lock.write_text("999999 1")
    import psutil
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: False)
    assert discovery._lock(tmp_path) == lock                       # the dead run's lock is replaced
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: True)
    assert discovery._lock(tmp_path) is None                       # a live holder keeps it
