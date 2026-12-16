"""Phases 4-6: parsers, the browser tier, and the application tracker.

Parsers are tested against captured response shapes rather than live calls, so
the suite stays fast and does not depend on anyone's board having postings today.
"""
import csv
import json

import pytest

from jobfinder import watches
from jobfinder.collectors import enrich, extra, feeds
from jobfinder.normalize import Job
from jobfinder.render import tracker
from jobfinder.store import Store


# --- Workday per-requisition URL rewriting ---------------------------------

@pytest.mark.parametrize("apply_url,expected", [
    ("https://capitalone.wd12.myworkdayjobs.com/en-US/Capital_One/job/McLean-VA/"
     "Technology-Development-Program-Associate_R244320-1",
     "https://capitalone.wd12.myworkdayjobs.com/wday/cxs/capitalone/Capital_One/"
     "job/McLean-VA/Technology-Development-Program-Associate_R244320-1"),
    ("https://nvidia.wd5.myworkdayjobs.com/NVIDIAExternalCareerSite/job/US-CA/Eng_JR1",
     "https://nvidia.wd5.myworkdayjobs.com/wday/cxs/nvidia/NVIDIAExternalCareerSite/"
     "job/US-CA/Eng_JR1"),
    ("https://stripe.com/jobs/search?gh_jid=1", None),
])
def test_workday_cxs_url(apply_url, expected):
    assert enrich.cxs_url(apply_url) == expected


# --- extra platform parsers -------------------------------------------------

COMPANY = {"name": "Trail of Bits", "slug": "trailofbits", "tiers": ["X"],
           "variant": "SEC", "platform": "workable"}


def test_oracle_builds_description_from_list_fields():
    """Oracle's list response already carries the requirements text, so no
    per-requisition enrichment is needed - but only if we read all three keys."""
    req = {
        "Id": "210",
        "Title": "Software Engineer Program",
        "PrimaryLocation": "Jersey City, NJ",
        "PostedDate": "2026-08-31",
        "ShortDescriptionStr": "<p>Join our team.</p>",
        "ExternalQualificationsStr": "<p>Python, Java required.</p>",
        "ExternalResponsibilitiesStr": "<p>Build services.</p>",
    }
    payload = {"items": [{"requisitionList": [req]}]}

    class FakeResp:
        @staticmethod
        def raise_for_status():
            pass

        @staticmethod
        def json():
            return payload

    import asyncio

    class FakeClient:
        calls = 0

        async def get(self, url):
            FakeClient.calls += 1
            return FakeResp() if FakeClient.calls == 1 else _empty()

    def _empty():
        class E(FakeResp):
            @staticmethod
            def json():
                return {"items": [{"requisitionList": []}]}
        return E()

    company = {"name": "JPMorgan Chase", "host": "h", "site": "CX_1001",
               "tiers": ["A"], "variant": "SEC", "platform": "oracle_cloud"}
    jobs, complete = asyncio.run(extra._oracle(FakeClient(), company))
    assert len(jobs) == 1
    assert "Python, Java required" in jobs[0].description
    assert "Build services" in jobs[0].description
    assert jobs[0].location == "Jersey City, NJ"
    assert complete is True


def test_phenom_lists_the_whole_board_and_keeps_the_apply_url():
    job = {"title": "Software Engineer", "cityStateCountry": "McLean, Virginia, United States",
           "postedDate": "2026-09-24T00:00:00.000+0000", "jobSeqNo": "MITRUSR117614EXTERNALENUS",
           "reqId": "R117614", "descriptionTeaser": "We are recruiting a Software Engineer "
           "to design, develop, and deliver full-stack applications.",
           "applyUrl": "https://mitre.wd5.myworkdayjobs.com/MITRE/job/McLean-VA/Software-Engineer_R117614"}
    payload = {"refineSearch": {"status": 200, "totalHits": 1, "data": {"jobs": [job]}}}

    class FakeResp:
        @staticmethod
        def raise_for_status():
            pass

        @staticmethod
        def json():
            return payload

    import asyncio

    class FakeClient:
        calls: list = []

        async def post(self, url, json=None):
            FakeClient.calls.append((url, json))
            return FakeResp()

    company = {"name": "MITRE", "host": "careers.mitre.org", "platform": "phenom",
               "tiers": ["C", "F"], "variant": "SEC"}
    jobs, complete = asyncio.run(extra._phenom(FakeClient(), company))
    assert len(jobs) == 1 and complete is True
    j = jobs[0]
    assert j.title == "Software Engineer"
    assert j.url.startswith("https://mitre.wd5.myworkdayjobs.com/MITRE/job/")
    assert j.location == "McLean, Virginia, United States"
    assert j.source == "phenom:careers.mitre.org" and j.external_id == "MITRUSR117614EXTERNALENUS"
    assert j.posted_at is not None
    assert "full-stack" in j.description
    url, body = FakeClient.calls[0]
    assert url == "https://careers.mitre.org/widgets"
    assert body["keywords"] == "" and body["ddoKey"] == "refineSearch"


class _Resp:
    def __init__(self, payload=None, text=""):
        self._payload, self.text = payload, text

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


def test_jibe_walks_the_board_and_links_the_public_job_page():
    import asyncio
    page1 = {"totalCount": 2, "jobs": [
        {"data": {"slug": "9172", "req_id": "9172", "title": "Data Scientist",
                  "description": "<p>Support the Navy.</p>",
                  "qualifications": "<p>Bachelor's degree.</p>",
                  "full_location": "Washington, Washington, DC",
                  "posted_date": "2026-09-25T19:07:00+0000"}},
        {"data": {"slug": "9596", "req_id": "9596", "title": "Data Analyst",
                  "full_location": "Springfield, Virginia"}}]}

    class Client:
        urls: list = []

        async def get(self, url):
            Client.urls.append(url)
            return _Resp(page1 if "page=1&" in url else {"jobs": []})

    company = {"name": "VT Group", "host": "careers.vtgdefense.com", "platform": "jibe",
               "tiers": ["F", "C"]}
    jobs, complete = asyncio.run(extra._jibe(Client(), company))
    assert complete is True and len(jobs) == 2 and len(Client.urls) == 1
    assert jobs[0].url == "https://careers.vtgdefense.com/jobs/9172?lang=en-us"
    assert "Bachelor's degree" in jobs[0].description
    assert jobs[0].posted_at is not None


def test_pcsx_walks_each_level_retries_an_empty_answer_and_links_the_job_page(monkeypatch):
    import asyncio
    monkeypatch.setattr(extra, "PCSX_PAUSE", 0)
    entry = {"id": 1970393557043706, "displayJobId": "200062650", "name": "Software Engineer",
             "locations": ["United States, Washington, Redmond"], "postedTs": 1794428150}
    intern = {"id": 1970393557000001, "displayJobId": "200000001", "name": "Software Engineering Intern",
              "locations": ["United States, Washington, Redmond"], "postedTs": 1794428150}

    class Client:
        calls: list = []

        async def get(self, url, params=None):
            Client.calls.append(dict(params))
            if len(Client.calls) == 1:
                return _Resp(None, text="")                     # the empty answer
            level = params.get("filter_seniority")
            pos = [entry] if level == "Entry" else [intern, entry]   # one posting under both levels
            return _Resp({"data": {"positions": pos, "count": len(pos)}}, text="{")

    company = {"name": "Microsoft", "platform": "pcsx", "host": "apply.careers.microsoft.com",
               "domain": "microsoft.com", "seniority": ["Entry", "Intern"], "tiers": ["A", "C", "D"]}
    jobs, complete = asyncio.run(extra._pcsx(Client(), company))
    assert complete is False                                    # a filtered view never closes a req
    assert [j.title for j in jobs] == ["Software Engineer", "Software Engineering Intern"]
    assert jobs[0].url == "https://apply.careers.microsoft.com/careers/job/1970393557043706"
    assert jobs[0].external_id == "200062650" and jobs[0].posted_at == 1794428150
    assert jobs[0].location == "United States, Washington, Redmond"
    assert [c["filter_seniority"] for c in Client.calls] == ["Entry", "Entry", "Intern"]
    assert enrich.eightfold_domain("apply.careers.microsoft.com") == "microsoft.com"   # its JD is fetched later


def test_tier_list_boards_parse_with_their_registered_patterns():
    from jobfinder import config
    reg = {c["name"]: c for c in config.load()["companies"]}
    rentec = ('<a href="/Careers.action?jobs=true&amp;selectedPosition=systemsEngineerJrNy">Junior Systems Engineer</a>'
              '<a href="/Careers.action?jobs=true">Jobs</a>')
    got = extra.parse_html_list(rentec, "https://www.rentec.com/Careers.action?jobs=true",
                                reg["Renaissance Technologies"]["link"])
    assert got == {"https://www.rentec.com/Careers.action?jobs=true&selectedPosition=systemsEngineerJrNy":
                   "Junior Systems Engineer"}
    bb = reg["Bloomberg"]
    page = ('<h3><a href="https://bloomberg.avature.net/careers/JobDetail/2027-Software-Engineer/46300">'
            ' 2027 Software Engineer </a></h3><div><span class="list-item-location">New York, NY</span></div>'
            '<a class="button" href="https://bloomberg.avature.net/careers/JobDetail/2027-Software-Engineer/46300">Apply</a>')
    url = "https://bloomberg.avature.net/careers/SearchJobs/?jobOffset=0"
    href = "https://bloomberg.avature.net/careers/JobDetail/2027-Software-Engineer/46300"
    assert extra.parse_html_list(page, url, bb["link"]) == {href: "2027 Software Engineer"}
    assert extra.parse_html_locations(page, url, bb["link"], bb["loc"]) == {href: "New York, NY"}


def test_ic_careers_keeps_only_the_registered_agency():
    import asyncio
    listing = [
        {"agency": "NSA", "jobNumber": "1263092", "jobTitle":
         "Computer Systems Architect - Entry Level (Maryland)", "location": "Fort Meade, MD",
         "jobPayPlan": "GG", "grade": "07/1 to 09/10",
         "fullDescription": "Enterprise cybersecurity programs.",
         "jobOpenDate": "2026-09-25T00:00:00.000Z"},
        {"agency": "DIA", "jobNumber": "9", "jobTitle": "Analyst"}]

    class Client:
        async def get(self, url):
            assert url == extra.IC_SEARCH
            return _Resp(listing)

    company = {"name": "NSA", "platform": "ic_careers", "agencies": ["NSA"], "tiers": ["F", "C"]}
    jobs, complete = asyncio.run(extra._ic_careers(Client(), company))
    assert [j.title for j in jobs] == ["Computer Systems Architect - Entry Level (Maryland)"]
    assert jobs[0].url == "https://apply.intelligencecareers.gov/job-description/1263092"
    assert jobs[0].description.startswith("Grade GG 07/1 to 09/10.")


SF_PAGE = """<table>
  <a href="/ey/job/Hoboken-Cyber-Staff-NJ-07030/1430600001/"><span class="icon"></span></a>
  <a class="jobTitle-link" href="/ey/job/Hoboken-Cyber-Staff-NJ-07030/1430600001/">Technology Consulting - Cyber Security - Staff</a>
  <a href="/ey/job/Boston-Tax-Senior-MA-02116/1430600002/#apply">Tax - Senior</a>
  <a href="/ey/search/?q=cyber">Search</a>
</table>"""


def test_html_list_reads_each_posting_once_with_its_title():
    found = extra.parse_html_list(SF_PAGE, "https://careers.ey.com/ey/search/?q=cyber",
                                  r'/ey/job/[^"]+/\d+/(?:#[a-z]+)?')
    assert found == {
        "https://careers.ey.com/ey/job/Hoboken-Cyber-Staff-NJ-07030/1430600001/":
            "Technology Consulting - Cyber Security - Staff",
        "https://careers.ey.com/ey/job/Boston-Tax-Senior-MA-02116/1430600002/": "Tax - Senior",
    }


def test_html_list_stops_paging_at_a_page_that_adds_nothing():
    import asyncio

    class Client:
        calls = 0

        async def get(self, url, headers=None):
            Client.calls += 1
            return _Resp(text=SF_PAGE)          # every page repeats page one

    company = {"name": "EY", "platform": "html_list", "link": r'/ey/job/[^"]+/\d+/',
               "urls": ["https://careers.ey.com/ey/search/?q=cyber&startrow={page}"],
               "pages": 5, "page_start": 0, "page_step": 25, "location": "United States"}
    jobs, complete = asyncio.run(extra._html_list(Client(), company))
    assert Client.calls == 2 and len(jobs) == 2
    assert complete is False                       # keyword views never close reqs
    assert all(j.location == "United States" and j.source == "html:ey" for j in jobs)


JAZZ_PAGE = """<ul>
 <li class="list-group-item"><h3><a href="https://simisinc.applytojob.com/apply/AbC123/Junior-Software-Developer"> Junior Software Developer </a></h3>
  <ul class='list-inline'><li><i class='fa fa-map-marker'></i>Delaware, VA</li></ul></li>
 <li class="list-group-item"><h3><a href="https://simisinc.applytojob.com/apply/XyZ789/Systems-Analyst"> Systems Analyst </a></h3></li>
</ul>"""
JAZZ_LINK = r'https://simisinc\.applytojob\.com/apply/[A-Za-z0-9]+/[^"?#]+'
JAZZ_LOC = r"fa-map-marker'></i>([^<]+)<"


def test_html_list_reads_each_postings_own_location():
    locs = extra.parse_html_locations(JAZZ_PAGE, "https://simisinc.applytojob.com/apply",
                                      JAZZ_LINK, JAZZ_LOC)
    assert locs == {
        "https://simisinc.applytojob.com/apply/AbC123/Junior-Software-Developer": "Delaware, VA"}


SILKROAD_PAGE = """<a id="Jobs_PagedJobList_Job-1676" class="sr-panel" href="/WRSystems/Careers/jobs/1676">
 <div class="sr-panel__title"> Computer Engineer III &ndash; SIGINT/EW Systems </div>
 <div class="sr-panel__location"> <span class="sr-panel__meta">Columbus, OH</span> </div></a>
<a class="sr-panel" href="/WRSystems/Careers/jobs/1656"><div class="sr-panel__title"> Software Engineer </div>
 <div class="sr-panel__location"><span class="sr-panel__meta">Dam Neck, VA</span></div></a>"""


def test_html_list_title_and_location_inside_the_link():
    link, url = r'/WRSystems/Careers/jobs/\d+', "https://jobs.silkroad.com/WRSystems/Careers"
    found = extra.parse_html_list(SILKROAD_PAGE, url, link, r'sr-panel__title">(.*?)</div>')
    assert list(found.values()) == ["Computer Engineer III – SIGINT/EW Systems", "Software Engineer"]
    locs = extra.parse_html_locations(SILKROAD_PAGE, url, link, r'sr-panel__meta">([^<]+)<')
    assert list(locs.values()) == ["Columbus, OH", "Dam Neck, VA"]


def test_html_list_location_skips_a_blank_outer_match():
    """jobs.nassco.com nests the location span: the outer one has no text."""
    page = ('<a class="jobTitle-link" href="/job/Columbus-Engineer-VA-23523/1230237300/">Engineer</a>'
            '<span class="jobLocation visible-phone"> <span class="jobLocation"> Columbus, OH, US, 23523 </span></span>')
    locs = extra.parse_html_locations(page, "https://jobs.nassco.com/search/", r'/job/[^"]+/\d+/',
                                      r'class="jobLocation[^"]*">\s*([^<]*)<')
    assert locs == {"https://jobs.nassco.com/job/Columbus-Engineer-VA-23523/1230237300/":
                    "Columbus, OH, US, 23523"}


def test_html_list_falls_back_to_the_registered_location():
    import asyncio

    class Client:
        async def get(self, url, headers=None):
            return _Resp(text=JAZZ_PAGE)

    company = {"name": "SimIS", "platform": "html_list", "link": JAZZ_LINK, "loc": JAZZ_LOC,
               "url": "https://simisinc.applytojob.com/apply", "location": "United States"}
    jobs, _ = asyncio.run(extra._html_list(Client(), company))
    assert {j.title: j.location for j in jobs} == {
        "Junior Software Developer": "Delaware, VA", "Systems Analyst": "United States"}


def _oracle_client(page_sizes):
    """Fake Oracle Recruiting client answering `page_sizes[i]` reqs on call i."""
    class R:
        def __init__(self, n, start):
            self.n, self.start = n, start

        def raise_for_status(self):
            pass

        def json(self):
            return {"items": [{"requisitionList": [
                {"Id": str(self.start + k), "Title": "Software Engineer"}
                for k in range(self.n)]}]}

    class C:
        calls = 0

        async def get(self, url):
            i = C.calls
            C.calls += 1
            n = page_sizes[i] if i < len(page_sizes) else page_sizes[-1]
            return R(n, i * 200)
    return C()


def test_oracle_walks_past_1000_reqs_and_only_then_reports_complete():
    import asyncio
    company = {"name": "SAIC", "host": "h", "site": "CX", "tiers": ["F"], "platform": "oracle_cloud"}
    jobs, complete = asyncio.run(extra._oracle(_oracle_client([200] * 5 + [57]), company))
    assert len(jobs) == 1057 and complete is True
    jobs, complete = asyncio.run(extra._oracle(_oracle_client([200]), company))
    assert len(jobs) == 3000 and complete is False


def test_every_registered_platform_is_polled():
    from jobfinder import cli, config
    platforms = {c.get("platform") for c in config.companies()}
    assert platforms <= set(cli.ALL_PLATFORMS), platforms - set(cli.ALL_PLATFORMS)


def test_amazon_is_reported_as_a_filtered_view():
    """Keyword-driven sources must never drive closed-req detection, or every
    requisition outside the keyword set gets marked closed."""
    import inspect
    src = inspect.getsource(extra._amazon)
    assert "return out, False" in src


# --- feeds ------------------------------------------------------------------

RSS = """<?xml version="1.0"?><rss version="2.0"><channel>
<item><title>Security Engineer at Acme</title>
<link>https://acme.example/jobs/1</link>
<description>&lt;p&gt;Rust and Go.&lt;/p&gt;</description>
<pubDate>Tue, 01 Sep 2026 10:00:00 +0000</pubDate></item>
</channel></rss>"""


def test_rss_splits_role_from_company_the_right_way_round():
    """"Security Engineer at Acme" is role-then-company, not the reverse."""
    jobs = feeds.parse_rss({"name": "Test Feed", "tiers": ["X"]}, RSS)
    assert len(jobs) == 1
    j = jobs[0]
    assert j.company == "Acme"
    assert j.title == "Security Engineer"
    assert j.url == "https://acme.example/jobs/1"
    assert j.posted_at and j.posted_at > 0
    assert "Rust" in j.description


def test_rss_title_without_at_falls_back_to_the_feed_name():
    xml = RSS.replace("Security Engineer at Acme", "Security Engineer")
    j = feeds.parse_rss({"name": "Cryptocurrency Jobs", "tiers": ["X"]}, xml)[0]
    assert j.title == "Security Engineer"
    assert j.company == "Cryptocurrency Jobs"


def test_rss_survives_malformed_xml():
    assert feeds.parse_rss({"name": "x"}, "<not xml") == []


def test_remoteok_skips_the_legal_boilerplate_element():
    data = [{"legal": "notice"},
            {"position": "Backend Engineer", "company": "Acme",
             "url": "https://x/1", "epoch": 1767000000}]
    jobs = feeds.parse_remoteok(data)
    assert len(jobs) == 1 and jobs[0].title == "Backend Engineer"


def test_usajobs_skips_itself_without_a_key(monkeypatch):
    monkeypatch.delenv(feeds.USAJOBS_KEY_ENV, raising=False)
    monkeypatch.delenv(feeds.USAJOBS_EMAIL_ENV, raising=False)
    jobs, errors, counts = feeds.collect_usajobs()
    assert jobs == [] and counts == {}
    assert "developer.usajobs.gov" in errors[0]


# --- browser tier -----------------------------------------------------------

def test_every_unresolved_target_gets_a_watch():
    from jobfinder import config
    plan = watches.targets()
    assert len(plan) == len(config.load()["unresolved"])
    assert all(t["url"].startswith("http") for t in plan)


def test_js_heavy_portals_render_and_static_ones_do_not():
    plan = {t["name"]: t for t in watches.targets()}
    assert plan["Apple"]["needs_browser"] is True
    assert plan["Meta"]["needs_browser"] is True
    # Measured: these server-render their results, so skip the browser.
    assert plan["Google"]["needs_browser"] is False
    assert plan["Hudson River Trading"]["needs_browser"] is False


PAGE = """<html><body>
  <a href="/">Home</a>
  <a href="/about">About</a>
  <a href="/careers/jobs/1234567">Security Engineer, New Grad</a>
  <a href="/jobs/5678901?utm_source=x&sessionid=abc">GPU Systems Engineer</a>
  <a href="https://job-boards.greenhouse.io/acme/jobs/8128744">Backend Engineer</a>
  <a href="https://twitter.com/acme">Twitter</a>
  <a href="/careers/jobs/1234567">Security Engineer, New Grad</a>
  <a href="/jobs/search?ss=1">SEARCH OPENINGS</a>
  <a href="/jobs/login?loginOnly=1">Returning Applicants</a>
  <a href="/careers/us/index.html">Careers at Apple</a>
  <a href="/jobs/talent-community/4455667">Join Today</a>
</body></html>"""


def test_link_extraction_keeps_postings_and_drops_navigation():
    from jobfinder.collectors import watch as w
    links = w.extract_links(PAGE, "https://acme.example/careers")
    assert "https://acme.example/careers/jobs/1234567" in links
    assert "https://acme.example/jobs/5678901" in links       # volatile params stripped
    assert "https://job-boards.greenhouse.io/acme/jobs/8128744" in links  # ATS handoff
    assert not any("twitter" in u for u in links)             # offsite social dropped
    assert not any(u.endswith("/about") for u in links)       # nav dropped
    assert len(links) == 3                                    # the duplicate collapsed


def test_careers_page_chrome_is_not_mistaken_for_postings():
    """Portals route their own chrome through job-like URLs. Real examples seen
    in production: "SEARCH OPENINGS" -> /jobs/search, "Returning Applicants" ->
    /jobs/login, "Careers at Apple" -> /careers/us/index.html."""
    from jobfinder.collectors import watch as w
    links = w.extract_links(PAGE, "https://acme.example/careers")
    text = " ".join(links.values()).lower()
    for chrome in ("search openings", "returning applicants", "careers at",
                   "join today"):
        assert chrome not in text, chrome


def test_a_url_without_a_requisition_id_is_not_a_posting():
    """Landing pages and search forms have job-like paths but no requisition
    id. Requiring one removes the whole class in a single rule."""
    from jobfinder.collectors import watch as w
    page = ('<html><body><a href="/jobs/engineering">Engineering Jobs</a>'
            '<a href="/jobs/7761234">Detection Engineer</a></body></html>')
    links = w.extract_links(page, "https://acme.example")
    assert list(links.values()) == ["Detection Engineer"]


def test_volatile_params_do_not_look_like_new_links():
    from jobfinder.collectors import watch as w
    a = w.canonical("/jobs/1?utm_source=a&sessionid=zzz", "https://x.example")
    b = w.canonical("/jobs/1?utm_source=b&sessionid=yyy", "https://x.example")
    assert a == b


def test_first_run_baselines_instead_of_reporting_everything_as_new(monkeypatch):
    """Otherwise the first check reports every link on 25 portals as a find."""
    from jobfinder.collectors import watch as w
    monkeypatch.setattr(w, "fetch", lambda url, browser: (PAGE, "ok"))
    s = Store(":memory:")
    target = {"name": "Acme", "url": "https://acme.example/careers"}
    first = w.check_one(s, target)
    assert first["first_run"] is True and first["new_links"] == []
    second = w.check_one(s, target)
    assert second["first_run"] is False and second["new_links"] == []


def test_a_genuinely_new_link_is_reported_and_becomes_a_job(monkeypatch):
    from jobfinder.collectors import watch as w
    s = Store(":memory:")
    target = {"name": "Acme", "url": "https://acme.example/careers"}
    monkeypatch.setattr(w, "fetch", lambda url, browser: (PAGE, "ok"))
    w.check_one(s, target)

    grown = PAGE.replace("</body>",
                         '<a href="/jobs/9998877">Detection Engineer</a></body>')
    monkeypatch.setattr(w, "fetch", lambda url, browser: (grown, "ok"))
    res = w.check_one(s, target)
    assert [t for _, t in res["new_links"]] == ["Detection Engineer"]

    jobs = w.as_jobs(s, {"Acme": {"tiers": ["A"]}}, since=0)
    assert len(jobs) == 1
    assert jobs[0].title == "Detection Engineer"
    assert jobs[0].platform == "changedetection"
    # Browser-tier rows must lose to an ATS row for the same requisition.
    assert jobs[0].authority < 100


def test_rendered_page_with_no_job_links_is_not_reported_as_ok(monkeypatch):
    """"ok, 0 links" would imply the employer has no openings. Usually it means
    the results grid never rendered."""
    from jobfinder.collectors import watch as w
    navonly = "<html><body>" + "".join(
        f'<a href="/page{i}">Some nav item {i}</a>' for i in range(30)) + "</body></html>"
    monkeypatch.setattr(w, "fetch", lambda url, browser: (navonly, "ok"))
    s = Store(":memory:")
    res = w.check_one(s, {"name": "X", "url": "https://x.example/careers"})
    assert res["status"] == "no_postings_found"


def test_watch_events_round_trip(monkeypatch):
    from jobfinder.collectors import watch as w
    s = Store(":memory:")
    monkeypatch.setattr(w, "fetch", lambda url, browser: (PAGE, "ok"))
    t = {"name": "Acme", "url": "https://acme.example/careers"}
    w.check_one(s, t)
    grown = PAGE.replace("</body>", '<a href="/jobs/7712345">Cloud Engineer</a></body>')
    monkeypatch.setattr(w, "fetch", lambda url, browser: (grown, "ok"))
    w.check_one(s, t)
    assert len(watches.recent_events(s, since=0)) == 1
    assert watches.mark_checked(s) == 1
    assert watches.recent_events(s, since=0) == []


# --- application tracker ----------------------------------------------------

def _seed(tmp_path):
    s = Store(":memory:")
    s.set_meta("seeded_at", 1000)
    s.upsert([Job(company="Stripe", title="Software Engineer, New Grad",
                  url="https://stripe.com/jobs/search?gh_jid=1",
                  source="greenhouse:stripe", platform="greenhouse",
                  location="Seattle", tiers=["A", "C"], variant="SWE")], now=2000)
    s.db.execute("UPDATE jobs SET score=0.9, tier='A,C', variant='SWE', knockouts='[]'")
    s.db.commit()
    return s


def test_tracker_writes_the_evaluation_docs_columns(tmp_path):
    s = _seed(tmp_path)
    out = tmp_path / "applications.csv"
    tracker.render(s, out)
    rows = list(csv.DictReader(open(out, encoding="utf-8")))
    assert len(rows) == 1
    for col in ("Company", "Role", "Tier", "Date applied", "Channel",
                "Referral (Y/N)", "Resume variant", "OA status",
                "Interview status", "Outcome"):
        assert col in rows[0]
    assert rows[0]["Channel"] == "ATS direct (greenhouse)"
    assert rows[0]["Resume variant"] == "Resume"


def test_tracker_never_overwrites_hand_entered_columns(tmp_path):
    s = _seed(tmp_path)
    out = tmp_path / "applications.csv"
    tracker.render(s, out)

    rows = list(csv.DictReader(open(out, encoding="utf-8")))
    rows[0]["Date applied"] = "2026-09-03"
    rows[0]["Outcome"] = "Rejected"
    with open(out, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=tracker.COLUMNS)
        w.writeheader()
        w.writerows(rows)

    tracker.render(s, out)          # re-run must not clobber the edits
    again = list(csv.DictReader(open(out, encoding="utf-8")))
    assert len(again) == 1
    assert again[0]["Date applied"] == "2026-09-03"
    assert again[0]["Outcome"] == "Rejected"


def test_tracker_excludes_the_pre_seed_backlog(tmp_path):
    """Without this the first run appends every open req on 62 sources."""
    s = _seed(tmp_path)
    s.db.execute("UPDATE jobs SET first_seen=500")   # before seeded_at=1000
    s.db.commit()
    out = tmp_path / "applications.csv"
    tracker.render(s, out)
    assert list(csv.DictReader(open(out, encoding="utf-8"))) == []
    tracker.render(s, out, include_backlog=True)
    assert len(list(csv.DictReader(open(out, encoding="utf-8")))) == 1


def test_tracker_excludes_knockouts(tmp_path):
    s = _seed(tmp_path)
    s.db.execute("UPDATE jobs SET knockouts=?", (json.dumps(["requires_active_clearance"]),))
    s.db.commit()
    out = tmp_path / "applications.csv"
    tracker.render(s, out)
    assert list(csv.DictReader(open(out, encoding="utf-8"))) == []


# --- discovery (scripts/discover.py) ---------------------------------------

def test_slug_generation_covers_the_shapes_that_worked():
    """Every one of these was found live by guessing from the company name."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from discover import slugs
    for name, expected in [
        ("Rocket Lab", "rocketlab"),
        ("Applied Intuition", "applied"),
        ("Arista Networks", "aristanetworks"),
        ("Second Front Systems", "second-front-systems"),
        ("Pure Storage", "purestorage"),
    ]:
        assert expected in slugs(name), f"{name} -> {slugs(name)}"


def test_slug_generation_is_deduplicated_and_skips_single_letters():
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from discover import slugs
    got = slugs("X Corp")
    assert len(got) == len(set(got))
    assert all(len(s) > 1 for s in got)


# --- smartrecruiters --------------------------------------------------------

def test_smartrecruiters_is_a_complete_board():
    """It paginates to exhaustion, so absence really does mean closed."""
    import inspect
    src = inspect.getsource(extra._smartrecruiters)
    assert "return out, True" in src


def test_smartrecruiters_urls_are_enrichable():
    """The list endpoint has no JD; enrich_by_url must recognise the URL it
    builds, or those postings never get a mirror table."""
    from jobfinder.collectors.enrich import _SMARTR_URL
    m = _SMARTR_URL.search("https://jobs.smartrecruiters.com/Jobsbridge1/88661424")
    assert m and m.group("slug") == "Jobsbridge1" and m.group("id") == "88661424"


# --- URL-dispatched enrichment ---------------------------------------------

@pytest.mark.parametrize("url,pattern,slug,jid", [
    ("https://job-boards.greenhouse.io/stripe/jobs/8128744",
     "_GREENHOUSE_URL", "stripe", "8128744"),
    ("https://boards.greenhouse.io/acme/jobs/12345",
     "_GREENHOUSE_URL", "acme", "12345"),
    ("https://jobs.lever.co/palantir/e500bcf3-19d8-4d3c-b340-4d76e4a55b40",
     "_LEVER_URL", "palantir", "e500bcf3-19d8-4d3c-b340-4d76e4a55b40"),
    ("https://jobs.ashbyhq.com/modal/38888294-6bc7-4dab-b072-6d0f0c2ed79a",
     "_ASHBY_URL", "modal", "38888294-6bc7-4dab-b072-6d0f0c2ed79a"),
])
def test_enrich_recognises_every_tracker_link_shape(url, pattern, slug, jid):
    """586 high-scoring postings had no JD purely because they arrived from a
    tracker as a bare link."""
    from jobfinder.collectors import enrich
    m = getattr(enrich, pattern).search(url)
    assert m and m.group("slug") == slug and m.group("id") == jid


@pytest.mark.parametrize("url,ok", [
    ("https://apply.careers.microsoft.com/careers/job/1970393557043706", True),
    ("https://job-boards.greenhouse.io/stripe/jobs/8128744", True),
    ("https://nvidia.wd5.myworkdayjobs.com/en-US/NVIDIAExternalCareerSite/job/Santa-Clara/Engineer_JR1", True),
    ("https://go.vansh.nyc/1A4?s=A", False),
    ("https://www.linkedin.com/jobs/view/4487772607/", False),
    ("https://www.somecompany.com/careers/job/123", False),        # /careers/job/ alone is not Eightfold
])
def test_the_url_pass_takes_only_links_it_can_read(url, ok):
    assert enrich.fetchable(url) is ok


def test_the_url_pass_skips_unreadable_links_before_the_cap(monkeypatch):
    seen = []

    class FakeStore:
        db = type("DB", (), {"executemany": lambda *a: None, "commit": lambda *a: None})()

        def query(self, where, params, order, limit):
            return [{"id": i, "url": "https://go.vansh.nyc/x", "description": ""} for i in range(5)] + [
                {"id": 9, "url": "https://apply.careers.microsoft.com/careers/job/1", "description": ""}]

    async def fake_run(rows):
        seen.extend(r["id"] for r in rows)
        return []

    monkeypatch.setattr(enrich, "_run_by_url", fake_run)
    enrich.enrich_by_url(FakeStore(), cap=2)
    assert seen == [9]


def test_enrich_all_includes_the_url_pass():
    import inspect
    from jobfinder.collectors import enrich
    assert "enrich_by_url" in inspect.getsource(enrich.enrich_all)


@pytest.mark.parametrize("page", [
    "<html><body>Just a moment... Performing security verification.</body></html>",
    "<html><body>Checking your browser before accessing the site.</body></html>",
    "<html><body>Enable JavaScript and cookies to continue</body></html>",
    "<html><body>Attention Required! | Cloudflare</body></html>",
    "<html><body>Verify you are human by completing the action.</body></html>",
])
def test_a_bot_challenge_is_blocked_not_empty(page):
    from jobfinder.collectors.watch import looks_like_a_challenge
    assert looks_like_a_challenge(page)


def test_a_real_careers_page_is_not_a_challenge():
    from jobfinder.collectors.watch import looks_like_a_challenge
    assert not looks_like_a_challenge(
        "<html><body>Search our open roles. Software Engineer Intern, "
        "Security Engineer, Threat Intelligence Analyst.</body></html>")


def test_a_large_page_is_never_treated_as_a_challenge():
    """Challenge pages are small. A 2MB rendered board that happens to contain
    the phrase must not be thrown away."""
    from jobfinder.collectors.watch import looks_like_a_challenge
    big = "<html><body>" + ("Software Engineer. " * 30000) + "just a moment</body></html>"
    assert not looks_like_a_challenge(big)


@pytest.mark.parametrize("text", [
    "Read More", "View Details", "See more", "Details", "Apply here",
    "Click here", "Full description", "View job",
])
def test_generic_card_link_text_is_not_a_job_title(text):
    from jobfinder.collectors.watch import NAV_TEXT
    assert NAV_TEXT.match(text), text


@pytest.mark.parametrize("text", [
    "Cyber Software Engineer Intern", "Security Engineer",
    "2027 Spring Co-op Cyber Software Engineer Intern",
])
def test_real_titles_survive_the_generic_text_filter(text):
    from jobfinder.collectors.watch import NAV_TEXT
    assert not NAV_TEXT.match(text), text


def test_playwright_hint_names_the_running_interpreter():
    """Thirty identical needs_browser lines told the user nothing. The usual
    cause is Playwright installed for a different Python than the one running."""
    import sys
    from jobfinder.collectors.watch import playwright_hint
    hint = playwright_hint()
    assert sys.executable in hint
    assert "-m pip install playwright" in hint
    assert "playwright install chromium" in hint


def test_northrop_links_are_rewritten_to_the_host_that_serves_them():
    from jobfinder.watches import rewrite_link, target_map
    assert rewrite_link("Northrop Grumman",
                        "https://www.northropgrumman.com/careers/job/1340074462660") == \
        "https://jobs.northropgrumman.com/careers/job/1340074462660"
    assert target_map()["Northrop Grumman"]["rewrites"]
    assert rewrite_link("Citi", "https://jobs.citi.com/job/x/1") == "https://jobs.citi.com/job/x/1"


def test_successfactors_category_pages_are_not_postings():
    from jobfinder.collectors import watch as w
    html = ('<a href="/go/Careers-in-Europe/9641600">Careers in Europe</a>'
            '<a href="/job/Columbus-Software-Engineer-3-Virg/1423481800/">Software Engineer 3</a>')
    links = w.extract_links(html, "https://jobs.hii-tsd.com/search/")
    assert list(links) == ["https://jobs.hii-tsd.com/job/Columbus-Software-Engineer-3-Virg/1423481800"]


@pytest.mark.parametrize("loc,expected", [
    ({"name": "USA Remote - Central Time"}, "Remote - Central Time, United States"),
    ({"name": "PHL Manila", "city": "Manila"}, "Manila, Philippines"),
    ({"name": "GBR London", "city": "London"}, "London, United Kingdom"),
    (None, None),
])
def test_pinpoint_locations_spell_out_the_country(loc, expected):
    assert extra.pinpoint_location(loc) == expected


def test_pinpoint_reads_the_whole_board_with_descriptions():
    import asyncio
    feed = {"data": [{"id": "480774", "title": "Security Consultant",
                      "url": "https://nccgroup.pinpointhq.com/en/postings/da5fb3f3-d2a2-4856-9d25-4d400006505c",
                      "location": {"name": "USA Remote - Central Time"}, "workplace_type": "remote",
                      "description": "<p>Cryptography services.</p>"}]}

    class Client:
        async def get(self, url):
            assert url == "https://nccgroup.pinpointhq.com/postings.json"
            return _Resp(feed)

    jobs, complete = asyncio.run(extra._pinpoint(Client(), {
        "name": "NCC Group", "host": "nccgroup.pinpointhq.com", "platform": "pinpoint", "tiers": ["X"]}))
    assert complete and len(jobs) == 1
    assert jobs[0].fingerprint == "pinpoint:da5fb3f3-d2a2-4856-9d25-4d400006505c"
    assert "Cryptography services" in jobs[0].description and jobs[0].remote


# --- one requisition, two links ---

def test_a_jibe_posting_and_the_lists_icims_link_are_one_row():
    """SIG's postings arrived twice: the new-grad lists link careers-sig.icims.com/jobs/<id>, its Jibe board
    careers.sig.com/jobs/<id>, under other company and title spellings. The board's own iCIMS link ties them."""
    s = Store(":memory:")
    s.set_meta("seeded_at", 1000)
    board = Job(company="SIG", title="Machine Learning Engineering Internship: Summer 2027",
                url="https://careers.sig.com/jobs/11555?lang=en-us", source="jibe:careers.sig.com", platform="jibe",
                location="Bala Cynwyd (Philadelphia Area), Pennsylvania", tiers=["E"],
                apply_url="https://careers-sig.icims.com/jobs/11555/login")
    listed = Job(company="Susquehanna International Group", title="Machine Learning Engineer Intern",
                 url="https://careers-sig.icims.com/jobs/11555/job?mobile=true&needsRedirect=false",
                 source="tracker:simplify-2027", platform="tracker", location="Bala Cynwyd, PA")
    for first, second in ((listed, board), (board, listed)):
        s.db.execute("DELETE FROM jobs")
        s.upsert([first], now=2000)
        s.upsert([second], now=2001)
        rows = s.db.execute("SELECT url, sources FROM jobs").fetchall()
        assert len(rows) == 1
        assert rows[0]["url"].startswith("https://careers.sig.com/jobs/11555")   # the board's link wins
        assert set(json.loads(rows[0]["sources"])) == {"jibe:careers.sig.com", "tracker:simplify-2027"}


def test_icims_req_ids_are_kept_apart_by_portal():
    from jobfinder.normalize import url_fingerprint
    assert url_fingerprint("https://careers-sig.icims.com/jobs/11555/job") == "icims:careers-sig.icims.com/jobs/11555"
    assert url_fingerprint("https://careers-sas.icims.com/jobs/11555/job") != url_fingerprint(
        "https://careers-sig.icims.com/jobs/11555/job")

def test_adzuna_links_lose_the_account_id():
    """The redirect link names the API account; the exports that hold links are tracked in git."""
    from jobfinder.collectors.feeds import without_tracking
    assert without_tracking("https://www.adzuna.com/details/1?utm_medium=api&utm_source=abc")         == "https://www.adzuna.com/details/1"
    assert without_tracking("https://www.adzuna.com/land/ad/1?se=x&utm_medium=api&utm_source=abc&v=Y")         == "https://www.adzuna.com/land/ad/1?se=x&v=Y"
    assert without_tracking("https://x.test/a?id=5") == "https://x.test/a?id=5"
