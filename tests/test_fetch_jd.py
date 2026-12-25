"""tools/fetch_jd.py against a fake HTTP transport: no network.

Fixtures in tests/fixtures/ are small hand-written files in the shape of the real
responses (a Workday posting JSON, a page with schema.org JobPosting data, a bot-check page).
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tools import db, fetch_jd, hunt

REAL_SITE_DELAYS = dict(fetch_jd.SITE_DELAYS_S)      # the autouse fixture below empties these
REAL_SITE_RUN_CAPS = dict(fetch_jd.SITE_RUN_CAPS)
FIX = Path(__file__).resolve().parent / "fixtures"
LONG = "<html><body><main><h1>Backend Developer Intern</h1><p>" + "We build payment systems in Go and Postgres. " * 30 + "</p></main></body></html>"


class FakeSite:
    """Routes URLs to canned responses and records every request made."""

    def __init__(self, routes: dict[str, httpx.Response | Exception]):
        self.routes = routes
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(url)
        if url.endswith("/robots.txt") and url not in self.routes:
            return httpx.Response(404)
        answer = self.routes.get(url, httpx.Response(404))
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture(autouse=True)
def no_site_specific_delays(monkeypatch):
    """Tests use the default delay everywhere; the Workday override has its own test."""
    monkeypatch.setattr(fetch_jd, "SITE_DELAYS_S", {})
    monkeypatch.setattr(fetch_jd, "SITE_RUN_CAPS", {})


def make_fetcher(routes, **kw):
    site = FakeSite(routes)
    client = httpx.Client(transport=httpx.MockTransport(site), follow_redirects=True)
    slept: list[float] = []
    throttle = fetch_jd.Throttle(sleep=slept.append, clock=lambda: 0.0)
    return fetch_jd.Fetcher(client, throttle=throttle, **kw), site, slept


# ----- routing -----


@pytest.mark.parametrize("url, kind, api", [
    ("https://job-boards.greenhouse.io/octaura/jobs/4662934007", "greenhouse",
     "https://boards-api.greenhouse.io/v1/boards/octaura/jobs/4662934007"),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=123", "greenhouse",
     "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"),
    ("https://jobs.lever.co/acceldata/3b6d3dfe-5e49-41c9-98a5-f732fa63fdf4/apply", "lever",
     "https://api.lever.co/v0/postings/acceldata/3b6d3dfe-5e49-41c9-98a5-f732fa63fdf4"),
    ("https://jobs.ashbyhq.com/georgian/2ae71a4b-dd9d-4068-8ef2-81351ee74cab/application?embed=true", "ashby",
     "https://api.ashbyhq.com/posting-api/job-board/georgian"),
    ("https://clio.wd3.myworkdayjobs.com/en-US/ClioCareerSite/job/Toronto/Software-Developer--Co-op_REQ-1577", "workday",
     "https://clio.wd3.myworkdayjobs.com/wday/cxs/clio/ClioCareerSite/job/Toronto/Software-Developer--Co-op_REQ-1577"),
    ("https://kla.wd1.myworkdayjobs.com/AnnArbor/job/Ann-Arbor-MI/Electrical-Engineering-Intern_2642897-1", "workday",
     "https://kla.wd1.myworkdayjobs.com/wday/cxs/kla/AnnArbor/job/Ann-Arbor-MI/Electrical-Engineering-Intern_2642897-1"),
])
def test_ats_route(url, kind, api):
    route = fetch_jd.ats_route(url)
    assert route.kind == kind and route.api_url == api


@pytest.mark.parametrize("url", [
    "https://boards.greenhouse.io/embed/job_app?token=7905463",   # no board name: nothing to call
    "http://block.xyz/careers/jobs/5108009008?gh_jid=5108009008",
    "https://careers.example.com/jobs/42",
])
def test_ats_route_unknown(url):
    assert fetch_jd.ats_route(url) is None


# ----- single fetches -----


def test_workday_api_gives_text():
    url = "https://acme.wd3.myworkdayjobs.com/en-US/Careers/job/Toronto/Software-Developer--Co-op_REQ-1"
    api = "https://acme.wd3.myworkdayjobs.com/wday/cxs/acme/Careers/job/Toronto/Software-Developer--Co-op_REQ-1"
    f, site, _ = make_fetcher({api: httpx.Response(200, text=(FIX / "workday_cxs_job.json").read_text())})
    r = f.fetch(url)
    assert r.ok and r.method == "ats_api"
    assert r.text.startswith("Software Developer, Co-op\nToronto")
    assert "Nice to have" in r.text and "<p>" not in r.text
    assert url not in site.requests  # the page itself was never loaded


def test_workday_api_obeys_robots():
    url = "https://acme.wd3.myworkdayjobs.com/Careers/job/Toronto/Dev_REQ-1"
    f, site, _ = make_fetcher({
        "https://acme.wd3.myworkdayjobs.com/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /wday/\n"),
    })
    r = f.fetch(url)
    assert r.status == "robots"
    assert site.requests == ["https://acme.wd3.myworkdayjobs.com/robots.txt"]


def test_jsonld_posting_preferred_over_page_text():
    url = "https://careers.example.com/jobs/42"
    f, _, _ = make_fetcher({url: httpx.Response(200, text=(FIX / "jsonld_posting.html").read_text())})
    r = f.fetch(url, title="Data Engineering Intern")
    assert r.ok and r.method == "jsonld"
    assert r.text.startswith("Data Engineering Intern")
    assert "Airflow" in r.text and "Cookies" not in r.text and "<h3>" not in r.text


def test_plain_page_text():
    url = "https://careers.example.com/jobs/7"
    f, _, _ = make_fetcher({url: httpx.Response(200, text=LONG)})
    r = f.fetch(url, title="Backend Developer Intern")
    assert r.ok and r.method == "http" and "payment systems" in r.text


def test_page_about_something_else_is_a_mismatch():
    url = "https://careers.example.com/jobs/7"
    f, _, _ = make_fetcher({url: httpx.Response(200, text=LONG)})
    r = f.fetch(url, title="Firmware Verification Co-op")
    assert r.status == "mismatch" and not r.ok


def test_robots_disallow_means_no_page_request():
    url = "https://careers.example.com/jobs/7"
    f, site, _ = make_fetcher({
        "https://careers.example.com/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /jobs/\n"),
        url: httpx.Response(200, text=LONG),
    })
    assert f.fetch(url).status == "robots"
    assert url not in site.requests


def test_redirect_target_gets_its_own_robots_check():
    short, target = "https://short.example.org/1mU", "https://careers.example.com/jobs/7"
    routes = {short: httpx.Response(302, headers={"Location": target}),
              "https://careers.example.com/robots.txt": httpx.Response(200, text="User-agent: *\nDisallow: /jobs/\n"),
              target: httpx.Response(200, text=LONG)}
    f, site, _ = make_fetcher(routes)
    assert f.fetch(short).status == "robots"
    assert target not in site.requests

    routes["https://careers.example.com/robots.txt"] = httpx.Response(404)
    f, site, _ = make_fetcher(routes)
    r = f.fetch(short, title="Backend Developer Intern")
    assert r.ok and r.url == short and target in site.requests


def test_redirect_loop_gives_up():
    a = "https://a.example.com/x"
    f, site, _ = make_fetcher({a: httpx.Response(302, headers={"Location": a})})
    r = f.fetch(a)
    assert r.status == "error" and "redirects" in r.error
    assert site.requests.count(a) == fetch_jd.MAX_REDIRECTS + 1


def test_refused_robots_txt_counts_as_disallowed():
    url = "https://careers.example.com/jobs/7"
    f, site, _ = make_fetcher({"https://careers.example.com/robots.txt": httpx.Response(403), url: httpx.Response(200, text=LONG)})
    assert f.fetch(url).status == "robots"
    assert url not in site.requests


def test_robots_read_once_per_host_and_crawl_delay_obeyed():
    a, b = "https://careers.example.com/jobs/1", "https://careers.example.com/jobs/2"
    f, site, slept = make_fetcher({
        "https://careers.example.com/robots.txt": httpx.Response(200, text="User-agent: *\nCrawl-delay: 7\n"),
        a: httpx.Response(200, text=LONG), b: httpx.Response(200, text=LONG),
    })
    assert f.fetch(a).ok and f.fetch(b).ok
    assert site.requests.count("https://careers.example.com/robots.txt") == 1
    assert slept == [7.0, 7.0]  # before each page; the clock is frozen, so the full delay each time


@pytest.mark.parametrize("code", [401, 403])
def test_refusal_is_blocked_and_browser_is_not_tried(code, monkeypatch):
    url = "https://careers.example.com/jobs/7"
    called = []
    monkeypatch.setattr(fetch_jd, "fetch_browser", lambda u: called.append(u) or LONG)
    f, _, _ = make_fetcher({url: httpx.Response(code, text="Forbidden")}, use_browser=True)
    r = f.fetch(url)
    assert r.status == "blocked" and r.http_status == code
    assert called == []


def test_bot_check_page_is_blocked(monkeypatch):
    url = "https://careers.example.com/jobs/7"
    called = []
    monkeypatch.setattr(fetch_jd, "fetch_browser", lambda u: called.append(u) or LONG)
    f, _, _ = make_fetcher({url: httpx.Response(200, text=(FIX / "botcheck.html").read_text())}, use_browser=True)
    assert f.fetch(url).status == "blocked"
    assert called == []


def test_gone_and_thin_and_error():
    f, _, _ = make_fetcher({
        "https://a.example.com/jobs/1": httpx.Response(404),
        "https://b.example.com/jobs/1": httpx.Response(200, text="<html><body><div id='root'></div></body></html>"),
        "https://c.example.com/jobs/1": httpx.ConnectError("boom"),
        "https://c.example.com/robots.txt": httpx.Response(404),
    })
    assert f.fetch("https://a.example.com/jobs/1").status == "gone"
    assert f.fetch("https://b.example.com/jobs/1").status == "thin"
    assert f.fetch("https://c.example.com/jobs/1").status == "error"
    assert f.fetch("ftp://c.example.com/x").status == "error"


def test_browser_only_for_javascript_pages(monkeypatch):
    url = "https://b.example.com/jobs/1"
    monkeypatch.setattr(fetch_jd, "fetch_browser", lambda u: LONG)
    f, _, _ = make_fetcher({url: httpx.Response(200, text="<html><body><div id='root'></div></body></html>")},
                           use_browser=True)
    r = f.fetch(url)
    assert r.ok and r.method == "browser"


def test_browser_page_that_is_a_bot_check_is_blocked(monkeypatch):
    url = "https://b.example.com/jobs/1"
    monkeypatch.setattr(fetch_jd, "fetch_browser", lambda u: (FIX / "botcheck.html").read_text())
    f, _, slept = make_fetcher({url: httpx.Response(200, text="<html><body><div id='root'></div></body></html>")},
                               use_browser=True)
    r = f.fetch(url)
    assert r.status == "blocked" and r.method == "browser"
    assert slept == [2.0, 2.0]       # robots.txt, then the page, then the browser visit: each waits its turn


def test_browser_page_prefers_its_job_posting_data(monkeypatch):
    url = "https://b.example.com/jobs/1"
    monkeypatch.setattr(fetch_jd, "fetch_browser", lambda u: (FIX / "jsonld_posting.html").read_text())
    f, _, _ = make_fetcher({url: httpx.Response(200, text="<html><body><div id='root'></div></body></html>")},
                           use_browser=True)
    r = f.fetch(url)
    assert r.ok and r.method == "browser"
    assert r.text == fetch_jd.jsonld_job_text((FIX / "jsonld_posting.html").read_text())


def test_site_of_groups_subdomains_of_one_service():
    assert fetch_jd.site_of("https://clio.wd3.myworkdayjobs.com/x") == "myworkdayjobs.com"
    assert fetch_jd.site_of("https://kla.wd1.myworkdayjobs.com/y") == "myworkdayjobs.com"
    assert fetch_jd.site_of("boards-api.greenhouse.io") == "greenhouse.io"
    assert fetch_jd.site_of("https://careers.example.com:8443/jobs/1") == "example.com"


def test_two_tenants_of_one_service_share_a_delay():
    """Workday counts requests across every company's subdomain (found the hard way)."""
    a = "https://acme.wd3.myworkdayjobs.com/Careers/job/Toronto/Dev_REQ-1"
    b = "https://other.wd1.myworkdayjobs.com/Jobs/job/Ottawa/Dev_REQ-2"
    body = (FIX / "workday_cxs_job.json").read_text()
    f, _, slept = make_fetcher({
        fetch_jd.workday_api_url(a): httpx.Response(200, text=body),
        fetch_jd.workday_api_url(b): httpx.Response(200, text=body),
    })
    assert f.fetch(a).ok and f.fetch(b).ok
    assert slept == [2.0, 2.0, 2.0]   # robots + posting, robots + posting: every request after the first waits


def test_sites_that_asked_for_it_start_slower(monkeypatch):
    monkeypatch.setattr(fetch_jd, "SITE_DELAYS_S", {"myworkdayjobs.com": 10.0})
    t = fetch_jd.Throttle(sleep=lambda s: None, clock=lambda: 0.0)
    assert t.delay_for("myworkdayjobs.com") == 10.0 and t.delay_for("example.com") == 2.0


def test_workday_gets_one_request_a_minute_and_a_small_budget_per_run():
    """One request every 10 seconds drew a 429 on the third request, and at one a minute
    the 12th request did (2026-12-25). A posting can cost two requests (robots.txt first),
    so the cap keeps a run under that."""
    assert REAL_SITE_DELAYS["myworkdayjobs.com"] >= 60
    assert REAL_SITE_RUN_CAPS["myworkdayjobs.com"] * 2 <= 11


def test_a_429_slows_down_even_a_site_that_already_waits_a_minute(monkeypatch):
    monkeypatch.setattr(fetch_jd, "SITE_DELAYS_S", {"myworkdayjobs.com": 60.0})
    t = fetch_jd.Throttle(sleep=lambda s: None, clock=lambda: 0.0)
    t.back_off("myworkdayjobs.com", 60)
    assert t.delay_for("myworkdayjobs.com") == 120.0
    for _ in range(5):
        t.back_off("myworkdayjobs.com", 60)
    assert t.delay_for("myworkdayjobs.com") == fetch_jd.MAX_DELAY_S


def test_429_is_rate_limited_and_slows_the_site_down():
    url = "https://careers.example.com/jobs/7"
    f, site, slept = make_fetcher({url: httpx.Response(429, headers={"Retry-After": "90"}),
                                   "https://careers.example.com/jobs/8": httpx.Response(200, text=LONG)})
    r = f.fetch(url)
    assert r.status == "rate_limited" and r.retry_after == 90 and not r.ok
    assert f.throttle.delay_for("example.com") == 4.0            # doubled
    slept.clear()
    assert f.fetch("https://careers.example.com/jobs/8").ok
    assert slept == [90.0]                                        # waited as long as the server asked


def test_429_on_robots_txt_stops_before_the_page(monkeypatch):
    """The first version read a 429 on robots.txt as "no robots.txt" and went on to
    request the posting from a server that had just said slow down."""
    url = "https://acme.wd3.myworkdayjobs.com/Careers/job/Toronto/Dev_REQ-1"
    f, site, _ = make_fetcher({"https://acme.wd3.myworkdayjobs.com/robots.txt": httpx.Response(429)})
    r = f.fetch(url)
    assert r.status == "rate_limited" and r.retry_after == fetch_jd.RATE_LIMIT_WAIT_S
    assert r.url == url                                   # reported against the posting, not the API endpoint
    assert site.requests == ["https://acme.wd3.myworkdayjobs.com/robots.txt"]
    # Not remembered as a robots answer: a later fetch asks again.
    site.routes["https://acme.wd3.myworkdayjobs.com/robots.txt"] = httpx.Response(404)
    site.routes[fetch_jd.workday_api_url(url)] = httpx.Response(200, text=(FIX / "workday_cxs_job.json").read_text())
    assert f.fetch(url).ok


def test_throttle_spaces_out_one_host_only():
    now = [0.0]
    slept: list[float] = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    t = fetch_jd.Throttle(2.0, sleep=sleep, clock=lambda: now[0])
    t.wait("a.com")
    t.wait("b.com")        # different host: no wait
    t.wait("a.com")        # same host straight away: full delay
    now[0] += 5
    t.wait("a.com")        # long enough ago: no wait
    assert slept == [2.0]


def test_title_matches():
    assert fetch_jd.title_matches("Software Engineer Intern (Summer 2027)", "... software engineer ...")
    assert fetch_jd.title_matches("Intern", "anything")  # nothing meaningful to check
    assert not fetch_jd.title_matches("Embedded Firmware Co-op", "Join our talent community. Search all jobs.")


# ----- backfill -----


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    c = db.connect(p)
    yield c
    c.close()


def add_job(conn, key, url, *, source="simplify", jd="Terms: Summer 2027\nCategory: Software", title="Backend Developer Intern"):
    conn.execute(
        """INSERT INTO jobs (company, title, title_normalized, upsert_key, application_url, jd_text, source,
                             scraped_date, first_seen_date, last_seen_date)
           VALUES ('Acme', ?, 'x', ?, ?, ?, ?, '2026-12-25', '2026-12-25', '2026-12-25')""",
        (title, key, url, jd, source))
    conn.commit()


def jd_of(conn, key):
    return conn.execute("SELECT jd_text, jd_hash FROM jobs WHERE upsert_key=?", (key,)).fetchone()


def test_backfill_writes_text_keeps_stub_header_and_caches(conn):
    url = "https://careers.example.com/jobs/7"
    add_job(conn, "k1", url)
    add_job(conn, "k2", url, source="vansh")                       # same posting on a second list
    add_job(conn, "k3", "https://x.example.com/j/1", source="greenhouse")  # not a list source
    f, site, _ = make_fetcher({url: httpx.Response(200, text=LONG)})

    counts = fetch_jd.backfill(conn, f, ["simplify", "vansh"])
    assert counts["ok"] == 1 and counts["cached_ok"] == 1          # one request served both rows
    assert site.requests.count(url) == 1
    for key in ("k1", "k2"):
        row = jd_of(conn, key)
        assert row["jd_text"].startswith("Terms: Summer 2027\nCategory: Software\n\n")
        assert "payment systems" in row["jd_text"] and row["jd_hash"]
    assert jd_of(conn, "k3")["jd_text"].startswith("Terms")         # untouched

    # A second run finds no stubs left and makes no requests at all.
    before = len(site.requests)
    assert sum(fetch_jd.backfill(conn, f, ["simplify", "vansh"]).values()) == 0
    assert len(site.requests) == before


def test_backfill_remembers_failures_and_never_retries_blocked(conn):
    blocked, broken = "https://a.example.com/jobs/1", "https://b.example.com/jobs/1"
    add_job(conn, "k1", blocked)
    add_job(conn, "k2", broken)
    f, site, _ = make_fetcher({blocked: httpx.Response(403), broken: httpx.Response(500)})
    counts = fetch_jd.backfill(conn, f, ["simplify"])
    assert counts["blocked"] == 1 and counts["error"] == 1
    assert jd_of(conn, "k1")["jd_text"] == "Terms: Summer 2027\nCategory: Software"

    counts = fetch_jd.backfill(conn, f, ["simplify"])
    assert counts == {"cached_blocked": 1, "cached_error": 1}
    assert site.requests.count(blocked) == 1 and site.requests.count(broken) == 1

    site.routes[broken] = httpx.Response(200, text=LONG)
    counts = fetch_jd.backfill(conn, f, ["simplify"], retry=["error", "blocked"])
    assert counts["ok"] == 1 and counts["cached_blocked"] == 1      # blocked stays blocked
    assert site.requests.count(blocked) == 1


def test_backfill_gives_a_rate_limiting_site_a_rest_and_retries_next_run(conn):
    urls = [f"https://t{i}.example.com/jobs/1" for i in range(5)]   # five subdomains, one site
    for i, u in enumerate(urls):
        add_job(conn, f"k{i}", u)
    f, site, _ = make_fetcher({u: httpx.Response(429) for u in urls})
    counts = fetch_jd.backfill(conn, f, ["simplify"])
    assert counts["rate_limited"] == fetch_jd.SITE_RATE_LIMIT_STOP
    assert counts["skipped_site_rate_limited"] == len(urls) - fetch_jd.SITE_RATE_LIMIT_STOP

    # Next run: the site has recovered, and the rate-limited URLs are tried again unasked.
    for u in urls:
        site.routes[u] = httpx.Response(200, text=LONG)
    f2, _, _ = make_fetcher(site.routes)
    counts = fetch_jd.backfill(conn, f2, ["simplify"])
    assert counts["ok"] == len(urls)


def test_backfill_leaves_a_host_alone_after_repeated_refusals(conn):
    urls = [f"https://a.example.com/jobs/{i}" for i in range(6)]
    for i, u in enumerate(urls):
        add_job(conn, f"k{i}", u)
    f, site, _ = make_fetcher({u: httpx.Response(403) for u in urls})
    counts = fetch_jd.backfill(conn, f, ["simplify"])
    assert counts["blocked"] == fetch_jd.SITE_BLOCK_LIMIT
    assert counts["skipped_site_blocked"] == len(urls) - fetch_jd.SITE_BLOCK_LIMIT
    assert sum(u in site.requests for u in urls) == fetch_jd.SITE_BLOCK_LIMIT


def test_backfill_limit(conn):
    urls = [f"https://h{i}.example.com/jobs/1" for i in range(4)]
    for i, u in enumerate(urls):
        add_job(conn, f"k{i}", u)
    f, _, _ = make_fetcher({u: httpx.Response(200, text=LONG) for u in urls})
    counts = fetch_jd.backfill(conn, f, ["simplify"], limit=2)
    assert counts["ok"] == 2 and counts["not_fetched_limit"] == 2


def test_backfill_site_cap_spreads_a_backlog_over_runs(conn):
    urls = [f"https://t{i}.example.com/jobs/1" for i in range(5)]   # five boards, one site
    other = "https://jobs.other.test/1"
    for i, u in enumerate(urls + [other]):
        add_job(conn, f"k{i}", u)
    f, site, _ = make_fetcher({u: httpx.Response(200, text=LONG) for u in urls + [other]})
    caps = {"example.com": 2}

    counts = fetch_jd.backfill(conn, f, ["simplify"], site_caps=caps)
    assert counts["ok"] == 3 and counts["not_fetched_site_cap"] == 3   # 2 from the capped site, 1 from the other
    assert sum(u in site.requests for u in urls) == 2

    counts = fetch_jd.backfill(conn, f, ["simplify"], site_caps=caps)
    assert counts["ok"] == 2 and counts["not_fetched_site_cap"] == 1   # the next two; nothing asked for twice
    counts = fetch_jd.backfill(conn, f, ["simplify"], site_caps=caps)
    assert counts["ok"] == 1 and "not_fetched_site_cap" not in counts
    assert all(site.requests.count(u) == 1 for u in urls)


def test_backfill_can_be_limited_to_one_site(conn):
    here, there = "https://a.example.com/jobs/1", "https://jobs.other.test/1"
    add_job(conn, "k1", here)
    add_job(conn, "k2", there)
    f, site, _ = make_fetcher({here: httpx.Response(200, text=LONG), there: httpx.Response(200, text=LONG)})
    counts = fetch_jd.backfill(conn, f, ["simplify"], site="other.test")
    assert counts == {"ok": 1}
    assert there in site.requests and here not in site.requests


def test_backfill_fetches_lower_priority_numbers_first_within_a_site(conn):
    urls = {t: f"https://t{i}.example.com/jobs/1" for i, t in enumerate(
        ["Machine Learning Intern", "Software Engineer Intern", "Data Engineer Intern"])}
    for i, (title, u) in enumerate(urls.items()):
        add_job(conn, f"k{i}", u, title=title)
    f, site, _ = make_fetcher({u: httpx.Response(200, text=LONG) for u in urls.values()})
    rank = {"Data Engineer Intern": 0, "Software Engineer Intern": 1, "Machine Learning Intern": 2}
    fetch_jd.backfill(conn, f, ["simplify"], site_caps={"example.com": 2},
                      priority=lambda row: rank[row["title"]])
    asked = [u for u in site.requests if not u.endswith("/robots.txt")]
    assert asked == [urls["Data Engineer Intern"], urls["Software Engineer Intern"]]


def test_fetch_priority_puts_families_without_a_table_first(conn):
    """Data engineering has 19 postings with text (no table yet), ML/AI has 209."""
    conn.executemany(
        "INSERT INTO role_family_counts (role_family, n_postings, n_companies, computed_at) VALUES (?,?,?,?)",
        [("data_engineering", 19, 18, "x"), ("ml_ai", 209, 114, "x")])
    priority = hunt.fetch_priority(conn)
    assert priority({"title": "Data Engineer Intern"}) == 0        # target family under 30
    assert priority({"title": "Software Engineer Intern"}) == 1    # generic: the LLM fallback may place it
    assert priority({"title": "Machine Learning Intern"}) == 2     # already has a table
    assert priority({"title": "Hardware Engineer Intern"}) == 2    # not one of the ten families


def test_a_missing_browser_stops_the_run_and_records_nothing(conn, monkeypatch):
    """Found on the first real --browser run: Chromium was not installed for this Playwright
    version, and each page was written down as its own `error`, as if the page had failed."""
    url = "https://b.example.com/jobs/1"
    add_job(conn, "k1", url)

    def no_browser(u):
        raise fetch_jd.BrowserUnavailable("Chromium could not start")
    monkeypatch.setattr(fetch_jd, "fetch_browser", no_browser)
    f, _, _ = make_fetcher({url: httpx.Response(200, text="<html><body><div id='root'></div></body></html>")},
                           use_browser=True)
    with pytest.raises(fetch_jd.BrowserUnavailable):
        fetch_jd.backfill(conn, f, ["simplify"])
    assert conn.execute("SELECT COUNT(*) FROM jd_fetches").fetchone()[0] == 0


def test_stub_from_a_later_scrape_does_not_wipe_fetched_text(conn):
    """discover runs daily; the list still sends the stub. The fetched text must survive."""
    from tools.normalize import normalize_row
    raw = {"title": "Backend Developer Intern", "company": "Acme", "location": "Toronto, ON", "source": "simplify",
           "application_url": "https://careers.example.com/jobs/7", "jd_text": "Terms: Summer 2027"}
    assert db.upsert_job(conn, normalize_row(raw)) == "new"
    f, _, _ = make_fetcher({raw["application_url"]: httpx.Response(200, text=LONG)})
    fetch_jd.backfill(conn, f, ["simplify"])
    assert db.upsert_job(conn, normalize_row(raw)) == "kept"
    assert "payment systems" in conn.execute("SELECT jd_text FROM jobs").fetchone()["jd_text"]
