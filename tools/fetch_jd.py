"""Fetch a posting's own text, for GitHub-list rows that arrive as stubs.

  python -m tools.fetch_jd <url> [--out jd.txt]     one posting, printed
  python -m tools.hunt fetch-text [--limit N]       every stub row in the database (see backfill)

How one URL is fetched, cheapest route first:

  1. A job-board API when the URL belongs to one (Greenhouse, Lever, Ashby, Workday):
     the posting comes back as JSON.
  2. Otherwise a plain GET of the page. If the page carries schema.org JobPosting data
     (JSON-LD) that is used; if not, the page's main text.
  3. Optionally (use_browser) headless Chromium, only when the page loaded fine but its
     text is built by JavaScript.

Being polite is part of the design, not an afterthought:

  - every URL is fetched at most once: the result, good or bad, is cached in jd_fetches
  - requests to one site are spaced out (Throttle), and a robots.txt Crawl-delay is obeyed.
    A "site" is the registrable domain, not the hostname: every company's Workday board is
    a different subdomain of one service that counts requests across all of them
  - robots.txt is checked before any page fetch; a disallowed path is recorded, not fetched
  - a refusal (401/403, or a bot-check page) is recorded as "blocked" and never retried
    another way; after a few refusals in a row the rest of that site is left alone
  - "429 Too Many Requests" means slow down: the fetcher waits as long as the server asks,
    doubles its delay for that site, and gives up on the site for this run if it happens
    again. Those postings are tried again on a later run
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from tools import db, normalize
from tools.scrapers.ats_common import USER_AGENT, html_to_text

MIN_CHARS = 600        # shorter than this is not a job description
MAX_CHARS = 20000      # stored text is cut here; real postings are far shorter
MAX_REDIRECTS = 5
PER_SITE_DELAY_S = 2.0
# Sites that have told us the default is too fast. On 2026-12-25 Workday answered 429 at
# one request every 2 seconds, and again at one every 10 seconds (the third request of a
# run), so it gets one request a minute. A posting on a company board not seen yet in the
# run costs two requests: its robots.txt, then the posting.
SITE_DELAYS_S = {"myworkdayjobs.com": 60.0}
# The most postings to ask one site for in a single run. The cache means each URL is only
# ever fetched once, so a small budget per run still works through a backlog over many
# runs. At one request a minute Workday answered 11 requests and refused the 12th and
# 13th (2026-12-25), so a run asks for 5 postings, at most 10 requests, and should
# normally end without being refused at all.
SITE_RUN_CAPS = {"myworkdayjobs.com": 5}
MAX_DELAY_S = 300.0
SITE_BLOCK_LIMIT = 3        # refusals in a row before the rest of a site is skipped this run
SITE_RATE_LIMIT_STOP = 2    # 429s from one site before the rest of it waits for a later run
RATE_LIMIT_WAIT_S = 60.0    # pause after a 429 when the server names no Retry-After
MAX_RETRY_AFTER_S = 300.0
REFUSED = {401, 403, 451}
GONE = {404, 410}

# Result statuses. Only "ok" carries text that is written to a posting.
OK, THIN, MISMATCH, GONE_S, BLOCKED, ROBOTS, ERROR = "ok", "thin", "mismatch", "gone", "blocked", "robots", "error"
RATE_LIMITED = "rate_limited"   # not a final answer: tried again on a later run

# Bot-check and refusal pages that come back with a 200 or 503 and almost no text.
_CHALLENGE = re.compile(
    r"just a moment|attention required|verify (that )?you are (a )?human|are you a robot|captcha|"
    r"access denied|request blocked|pardon our interruption|incapsula|unusual traffic",
    re.I,
)


@dataclass
class FetchResult:
    url: str
    status: str
    method: str | None = None
    http_status: int | None = None
    text: str = ""
    error: str | None = None
    retry_after: float | None = None   # seconds the server asked us to wait (429 only)

    @property
    def ok(self) -> bool:
        return self.status == OK


def site_of(url_or_host: str) -> str:
    """The unit that politeness is counted against: the last two labels of the hostname
    ("clio.wd3.myworkdayjobs.com" and "kla.wd1.myworkdayjobs.com" -> "myworkdayjobs.com").

    Many job boards give each customer a subdomain of one shared service, and that service
    counts requests across all of them. For a suffix like "co.uk" this groups unrelated
    sites together, which only makes the fetcher slower than it needs to be."""
    host = urlsplit(url_or_host).netloc if "//" in url_or_host else url_or_host
    host = host.lower().split("@")[-1].split(":")[0]
    return ".".join(host.split(".")[-2:])


def _retry_after(response: httpx.Response) -> float:
    try:
        return min(max(float(response.headers.get("retry-after", "")), 1.0), MAX_RETRY_AFTER_S)
    except ValueError:
        return RATE_LIMIT_WAIT_S


class Throttle:
    """Keeps at least `delay` seconds between two requests to the same site."""

    def __init__(self, delay: float = PER_SITE_DELAY_S, *, sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.delay = delay
        self._sleep = sleep
        self._clock = clock
        self._last: dict[str, float] = {}
        self._site_delay: dict[str, float] = {k: max(v, delay) for k, v in SITE_DELAYS_S.items()}
        self._not_before: dict[str, float] = {}

    def delay_for(self, site: str) -> float:
        return self._site_delay.get(site, self.delay)

    def set_site_delay(self, site: str, seconds: float) -> None:
        """A site's own Crawl-delay wins when it is longer than ours (up to a cap)."""
        self._site_delay[site] = min(max(seconds, self.delay_for(site)), MAX_DELAY_S)

    def back_off(self, site: str, wait: float) -> None:
        """The site said "too many requests": hold off for `wait` seconds, and from then
        on go half as fast there."""
        self._site_delay[site] = min(self.delay_for(site) * 2, MAX_DELAY_S)
        self._not_before[site] = self._clock() + wait

    def wait(self, site: str) -> None:
        now = self._clock()
        remaining = self._not_before.get(site, now) - now
        last = self._last.get(site)
        if last is not None:
            remaining = max(remaining, self.delay_for(site) - (now - last))
        if remaining > 0:
            self._sleep(remaining)
        self._last[site] = self._clock()


# ----- turning a page into text -----


def _clean(html: str) -> str:
    soup = BeautifulSoup(html, "lxml")
    for tag in soup(["script", "style", "noscript", "nav", "header", "footer", "svg"]):
        tag.decompose()
    main = soup.find("main") or soup.find(attrs={"role": "main"}) or soup.body or soup
    return html_to_text(str(main))


def _find_job_posting(node: Any) -> dict | None:
    if isinstance(node, list):
        for item in node:
            found = _find_job_posting(item)
            if found:
                return found
    elif isinstance(node, dict):
        kind = node.get("@type")
        if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
            return node
        return _find_job_posting(node.get("@graph"))
    return None


def jsonld_job_text(html: str) -> str:
    """The description from a schema.org JobPosting block, if the page has one.

    Career sites publish this block for search engines, so it is the posting itself, with
    none of the page's menus or cookie banners."""
    soup = BeautifulSoup(html, "lxml")
    for tag in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except ValueError:
            continue
        job = _find_job_posting(data)
        if job and job.get("description"):
            return f"{job.get('title') or ''}\n\n{html_to_text(str(job['description']))}".strip()
    return ""


_TITLE_NOISE = {"intern", "interns", "internship", "coop", "student", "summer", "fall", "winter", "spring",
                "term", "month", "months", "undergraduate", "graduate", "university", "program"}


def title_matches(title: str, text: str) -> bool:
    """A scraped page should be about the posting we asked for: at least half of the
    title's meaningful words must appear in it. Closed postings often redirect to a
    careers home page, which has plenty of text and none of the title."""
    words = [w for w in re.findall(r"[a-z]{4,}", (title or "").lower()) if w not in _TITLE_NOISE]
    if not words:
        return True
    low = (text or "").lower()
    return sum(w in low for w in words) * 2 >= len(words)


# ----- job-board APIs -----

_ASHBY = re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)/([0-9a-f-]{36})", re.I)
_GH = re.compile(r"greenhouse\.io/(?:embed/job_app\?for=)?([^/?#&]+)/jobs/(\d+)|[?&]for=([^&]+).*?[?&]token=(\d+)", re.I)
_LEVER = re.compile(r"jobs\.lever\.co/([^/?#]+)/([0-9a-f-]{36})", re.I)
_WORKDAY_HOST = re.compile(r"^([a-z0-9_-]+)\.(wd\d+)\.myworkdayjobs\.com$", re.I)
_LOCALE = re.compile(r"^[a-z]{2}-[A-Z]{2}$")


@dataclass
class ApiRoute:
    kind: str
    api_url: str
    parse: Callable[[Any], str]


def _parse_greenhouse(job: dict) -> str:
    return f"{job.get('title', '')}\n{(job.get('location') or {}).get('name', '')}\n\n" + html_to_text(job.get("content"))


def _parse_lever(job: dict) -> str:
    from tools.scrapers.lever import parse_job
    return f"{job.get('text', '')}\n\n" + parse_job(job, "")["jd_text"]


def _parse_ashby(job_id: str) -> Callable[[Any], str]:
    def parse(board: dict) -> str:
        job = next((j for j in board.get("jobs", []) if j.get("id") == job_id), None)
        if not job:
            return ""
        return f"{job.get('title', '')}\n{job.get('location', '')}\n\n" + (
            job.get("descriptionPlain") or html_to_text(job.get("descriptionHtml")))
    return parse


def _parse_workday(payload: dict) -> str:
    info = payload.get("jobPostingInfo") or {}
    return f"{info.get('title', '')}\n{info.get('location', '')}\n\n" + html_to_text(info.get("jobDescription"))


def workday_api_url(url: str) -> str | None:
    """https://<tenant>.wdN.myworkdayjobs.com/[en-US/]<site>/job/<...>
    -> the JSON endpoint the posting page itself loads (/wday/cxs/<tenant>/<site>/job/<...>)."""
    parts = urlsplit(url)
    m = _WORKDAY_HOST.match(parts.netloc)
    if not m:
        return None
    segs = [s for s in parts.path.split("/") if s]
    if segs and _LOCALE.match(segs[0]):
        segs = segs[1:]
    if len(segs) < 3 or segs[1] != "job":
        return None
    return f"https://{parts.netloc}/wday/cxs/{m.group(1)}/{segs[0]}/{'/'.join(segs[1:])}"


def ats_route(url: str) -> ApiRoute | None:
    """The JSON endpoint for a posting on a known job board, or None."""
    m = _ASHBY.search(url)
    if m:
        org, job_id = m.groups()
        return ApiRoute("ashby", f"https://api.ashbyhq.com/posting-api/job-board/{org}", _parse_ashby(job_id))
    m = _GH.search(url)
    if m:
        board, job_id = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        return ApiRoute("greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}",
                        _parse_greenhouse)
    m = _LEVER.search(url)
    if m:
        org, job_id = m.groups()
        return ApiRoute("lever", f"https://api.lever.co/v0/postings/{org}/{job_id}", _parse_lever)
    wd = workday_api_url(url)
    if wd:
        return ApiRoute("workday", wd, _parse_workday)
    return None


# The three boards below publish these endpoints as their job-board API, for programs to
# read. Workday's endpoint is the one its own posting page calls, so it goes through the
# same robots.txt check as a page.
_DOCUMENTED_APIS = {"greenhouse", "lever", "ashby"}


# ----- the fetcher -----


class Fetcher:
    def __init__(self, client: httpx.Client | None = None, *, throttle: Throttle | None = None,
                 use_browser: bool = False, respect_robots: bool = True) -> None:
        self._owns_client = client is None
        self.client = client or httpx.Client(timeout=30, follow_redirects=True,
                                             headers={"User-Agent": USER_AGENT})
        self.throttle = throttle or Throttle()
        self.use_browser = use_browser
        self.respect_robots = respect_robots
        self._robots: dict[str, RobotFileParser | None] = {}
        self._robots_wait: float = RATE_LIMIT_WAIT_S
        self._json_cache: dict[str, tuple[int, Any]] = {}

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _get(self, url: str, **kw) -> httpx.Response:
        self.throttle.wait(site_of(url))
        return self.client.get(url, **kw)

    def _rate_limited(self, url: str, requested: str, method: str | None, wait: float) -> FetchResult:
        """`url` is the posting; `requested` is what was actually asked for (an API
        endpoint or robots.txt can live on a different site from the posting's link)."""
        self.throttle.back_off(site_of(requested), wait)
        return FetchResult(url, RATE_LIMITED, method, 429, retry_after=wait)

    # -- robots.txt --

    def robots_verdict(self, url: str) -> str:
        """"allowed", "disallowed" or "rate_limited", from the host's robots.txt (read once
        per run). No robots.txt means allowed; a robots.txt we are refused (401/403) or
        cannot read means disallowed. A 429 is not an answer, so it is not remembered."""
        if not self.respect_robots:
            return "allowed"
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            rp: RobotFileParser | None = RobotFileParser()
            try:
                r = self._get(origin + "/robots.txt")
                if r.status_code == 429:
                    self._robots_wait = _retry_after(r)
                    return "rate_limited"
                if r.status_code in (401, 403) or r.status_code >= 500:
                    rp = None
                elif r.status_code >= 400:
                    rp.parse([])
                else:
                    rp.parse(r.text.splitlines())
                    delay = rp.crawl_delay("*")
                    if delay:
                        self.throttle.set_site_delay(site_of(url), float(delay))
            except httpx.HTTPError:
                rp = None
            self._robots[origin] = rp
        rp = self._robots[origin]
        return "allowed" if rp is not None and rp.can_fetch("*", url) else "disallowed"

    def allowed(self, url: str) -> bool:
        return self.robots_verdict(url) == "allowed"

    # -- routes --

    def _fetch_api(self, url: str, route: ApiRoute) -> FetchResult:
        if route.kind not in _DOCUMENTED_APIS:
            verdict = self.robots_verdict(route.api_url)
            if verdict == "rate_limited":
                return self._rate_limited(url, route.api_url, "ats_api", self._robots_wait)
            if verdict != "allowed":
                return FetchResult(url, ROBOTS, "ats_api")
        try:
            if route.api_url not in self._json_cache:  # one Ashby board serves many postings
                r = self._get(route.api_url, headers={"Accept": "application/json"})
                if r.status_code == 429:
                    return self._rate_limited(url, route.api_url, "ats_api", _retry_after(r))
                payload = r.json() if r.status_code == 200 else None
                self._json_cache[route.api_url] = (r.status_code, payload)
            code, payload = self._json_cache[route.api_url]
        except (httpx.HTTPError, ValueError) as e:
            return FetchResult(url, ERROR, "ats_api", error=f"{type(e).__name__}: {e}"[:300])
        if code in GONE:
            return FetchResult(url, GONE_S, "ats_api", code)
        if code in REFUSED:
            return FetchResult(url, BLOCKED, "ats_api", code)
        if code != 200:
            return FetchResult(url, ERROR, "ats_api", code, error=f"HTTP {code}")
        text = route.parse(payload).strip()[:MAX_CHARS]
        if not text.strip() and route.kind == "ashby":
            return FetchResult(url, GONE_S, "ats_api", code)  # no longer on the company's board
        return FetchResult(url, OK if len(text) >= MIN_CHARS else THIN, "ats_api", code, text)

    def _fetch_page(self, url: str, title: str | None) -> FetchResult:
        # Redirects are followed by hand so that every hop gets its own robots.txt check
        # and its own place in the throttle (list links are often short links).
        hop = url
        for _ in range(MAX_REDIRECTS + 1):
            verdict = self.robots_verdict(hop)
            if verdict == "rate_limited":
                return self._rate_limited(url, hop, None, self._robots_wait)
            if verdict != "allowed":
                return FetchResult(url, ROBOTS)
            try:
                r = self._get(hop, follow_redirects=False)
            except httpx.HTTPError as e:
                return FetchResult(url, ERROR, "http", error=f"{type(e).__name__}: {e}"[:300])
            if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location"):
                hop = urljoin(hop, r.headers["location"])
                continue
            break
        else:
            return FetchResult(url, ERROR, "http", error="too many redirects")
        code = r.status_code
        if code == 429:
            return self._rate_limited(url, hop, "http", _retry_after(r))
        if code in GONE:
            return FetchResult(url, GONE_S, "http", code)
        if code in REFUSED:
            return FetchResult(url, BLOCKED, "http", code)
        html = r.text
        text = jsonld_job_text(html)[:MAX_CHARS]
        if len(text) >= MIN_CHARS:
            return FetchResult(url, OK, "jsonld", code, text)
        text = _clean(html)[:MAX_CHARS]
        if len(text) < MIN_CHARS and _CHALLENGE.search(html[:5000]):
            return FetchResult(url, BLOCKED, "http", code, error="bot-check page")
        if code != 200:
            return FetchResult(url, ERROR, "http", code, error=f"HTTP {code}")
        method = "http"
        if len(text) < MIN_CHARS and self.use_browser:
            # The server answered normally; the text is just built by JavaScript. The
            # browser load is one more visit to the site, so it waits its turn too.
            self.throttle.wait(site_of(hop))
            try:
                rendered = fetch_browser(hop)
            except BrowserUnavailable:
                raise           # our setup is broken, not this page: stop the run, record nothing
            except Exception as e:  # timeout, navigation error, ...
                return FetchResult(url, ERROR, "browser", code, error=f"{type(e).__name__}: {e}"[:300])
            method = "browser"
            text = jsonld_job_text(rendered)[:MAX_CHARS]
            if len(text) < MIN_CHARS:
                text = _clean(rendered)[:MAX_CHARS]
            if len(text) < MIN_CHARS and _CHALLENGE.search(rendered[:5000]):
                # A check that only shows up in a real browser is still a "no".
                return FetchResult(url, BLOCKED, method, code, error="bot-check page")
        if len(text) < MIN_CHARS:
            return FetchResult(url, THIN, method, code, text)
        if title and not title_matches(title, text):
            return FetchResult(url, MISMATCH, method, code, text)
        return FetchResult(url, OK, method, code, text)

    def fetch(self, url: str, *, title: str | None = None) -> FetchResult:
        """Fetch one posting. `title`, when given, is used to check that a scraped page
        is about that posting."""
        if urlsplit(url or "").scheme not in ("http", "https"):
            return FetchResult(url, ERROR, error="not an http(s) URL")
        route = ats_route(url)
        if route:
            return self._fetch_api(url, route)
        return self._fetch_page(url, title)


class BrowserUnavailable(RuntimeError):
    """Headless Chromium cannot start here (Playwright or its browser is not installed)."""


def fetch_browser(url: str) -> str:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise BrowserUnavailable("Playwright is not installed: pip install playwright") from e
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(headless=True)
        except Exception as e:
            raise BrowserUnavailable(
                f"Chromium could not start; run `python -m playwright install chromium` ({e})"[:400]) from e
        try:
            page = b.new_page(user_agent=USER_AGENT)
            page.goto(url, wait_until="networkidle", timeout=45000)
            return page.content()
        finally:
            b.close()


def fetch(url: str) -> str:
    """One posting's text, or "" when it could not be read."""
    f = Fetcher(use_browser=True)
    try:
        r = f.fetch(url)
    finally:
        f.close()
    return r.text if r.ok else ""


# ----- backfill: every stub row in the database -----


def _round_robin(rows: Iterable[Any], priority: Callable[[Any], int] | None = None) -> list[Any]:
    """Order rows so consecutive requests go to different sites where possible; the
    per-site delay then rarely has to sleep. Within one site, rows with a lower
    `priority` number come first, which matters when the site has a per-run cap."""
    by_site: dict[str, list[Any]] = {}
    for r in rows:
        by_site.setdefault(site_of(r["application_url"]), []).append(r)
    if priority is not None:
        for q in by_site.values():
            q.sort(key=priority)        # stable: equal priorities keep their order
    out: list[Any] = []
    queues = sorted(by_site.values(), key=len, reverse=True)
    while queues:
        out.extend(q.pop(0) for q in queues)
        queues = [q for q in queues if q]
    return out


def _apply_text(conn, job_id: int, stub: str, text: str) -> None:
    """Put fetched text on a posting. The list's own header lines (terms, sponsorship)
    stay on top because the eligibility filter reads them."""
    jd = f"{stub.strip()}\n\n{text}".strip()
    conn.execute("UPDATE jobs SET jd_text=?, jd_hash=?, jd_updated_at=? WHERE id=?",
                 (jd, normalize.jd_hash(jd), db.now_iso(), job_id))


def backfill(conn, fetcher: Fetcher, sources: Iterable[str], *, limit: int | None = None,
             retry: Iterable[str] = (), progress: Callable[[str], None] | None = None,
             site: str | None = None, site_caps: dict[str, int] | None = None,
             priority: Callable[[Any], int] | None = None) -> Counter:
    """Fetch text for every stored list row that is still a stub.

    Each URL is requested once, ever: jd_fetches remembers the outcome, so a second run
    only fetches postings that are new since the first. `retry` names statuses to try
    again (for example "error"); "blocked" and "robots" are never retried, and
    "rate_limited" always is, because a 429 says "later", not "no".
    `limit` caps the number of network fetches. `site` restricts the run to one site
    (for example "myworkdayjobs.com"). `site_caps` is the most postings to ask each
    site for in this run (default SITE_RUN_CAPS), and `priority` decides which of a
    site's postings go first when a cap or a limit means not all of them will be fetched.
    Returns counts by outcome.
    """
    sources = list(sources)
    site_caps = SITE_RUN_CAPS if site_caps is None else site_caps
    retry = (set(retry) - {BLOCKED, ROBOTS}) | {RATE_LIMITED}
    marks = ",".join("?" * len(sources))
    rows = conn.execute(
        f"""SELECT id, title, application_url, jd_text FROM jobs
            WHERE source IN ({marks}) AND application_url IS NOT NULL
              AND length(COALESCE(jd_text,'')) < ?""",
        (*sources, db.STUB_JD_CHARS),
    ).fetchall()
    counts: Counter = Counter()
    refused_in_a_row: Counter = Counter()
    rate_limits: Counter = Counter()
    fetched_from: Counter = Counter()
    fetched = 0
    if site is not None:
        rows = [r for r in rows if site_of(r["application_url"]) == site]
    for row in _round_robin(rows, priority):
        url = row["application_url"]
        site = site_of(url)
        cached = conn.execute("SELECT status, text FROM jd_fetches WHERE url=?", (url,)).fetchone()
        if cached is not None and cached["status"] not in retry:
            counts["cached_" + cached["status"]] += 1
            if cached["status"] == OK:
                _apply_text(conn, row["id"], row["jd_text"] or "", cached["text"])
            continue
        if refused_in_a_row[site] >= SITE_BLOCK_LIMIT:
            counts["skipped_site_blocked"] += 1
            continue
        if rate_limits[site] >= SITE_RATE_LIMIT_STOP:
            counts["skipped_site_rate_limited"] += 1
            continue
        if limit is not None and fetched >= limit:
            counts["not_fetched_limit"] += 1
            continue
        if fetched_from[site] >= site_caps.get(site, float("inf")):
            counts["not_fetched_site_cap"] += 1
            continue
        res = fetcher.fetch(url, title=row["title"])
        fetched += 1
        fetched_from[site] += 1
        counts[res.status] += 1
        if res.status == RATE_LIMITED:
            rate_limits[site] += 1
        elif res.status == BLOCKED:
            refused_in_a_row[site] += 1
        else:
            refused_in_a_row[site] = 0
        conn.execute(
            """INSERT INTO jd_fetches (url, status, method, http_status, chars, text, error, fetched_at)
               VALUES (?,?,?,?,?,?,?,?)
               ON CONFLICT(url) DO UPDATE SET status=excluded.status, method=excluded.method,
                   http_status=excluded.http_status, chars=excluded.chars, text=excluded.text,
                   error=excluded.error, fetched_at=excluded.fetched_at""",
            (url, res.status, res.method, res.http_status, len(res.text),
             res.text if res.ok else None, res.error, db.now_iso()),
        )
        if res.ok:
            _apply_text(conn, row["id"], row["jd_text"] or "", res.text)
        # Commit after every fetch: SQLite allows one writer at a time, and a transaction
        # left open across slow network calls would lock everyone else out for minutes.
        conn.commit()
        if fetched % 20 == 0 and progress:
            progress(f"{fetched} fetched: {dict(counts)}")
    conn.commit()
    return counts


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Fetch one posting's text")
    p.add_argument("url")
    p.add_argument("--out")
    a = p.parse_args(argv)
    text = fetch(a.url)
    if a.out:
        Path(a.out).write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0 if len(text) >= MIN_CHARS else 2


if __name__ == "__main__":
    sys.exit(main())
