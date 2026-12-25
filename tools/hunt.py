"""Discovery: scrape every source, hard-filter, dedupe across sources, export what's open.

CLI:
  python -m tools.hunt discover                 # every source -> SQLite -> .tmp/hunt/open_*.json
  python -m tools.hunt discover --sources greenhouse,simplify,vansh,negarprh,europe --dry-run
  python -m tools.hunt refilter                 # re-run the hard filter on stored rows (after editing config/hunt.yaml)
  python -m tools.hunt fetch-text [--limit N] [--site S]   # fetch the posting text for GitHub-list stubs, then refilter
  python -m tools.hunt analyze [--llm]          # role family + skills for every posting, then the demand table

Statuses (jobs.status) are described in tools/db.py: open, filtered, duplicate.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from tools import db, hunt_filter, level, normalize

OUT_DIR = Path(__file__).resolve().parent.parent / ".tmp" / "hunt"
JD_CHAR_LIMIT = 8000
# When the same role shows up from several sources, keep the one with a real JD.
SOURCE_PREFERENCE = {"greenhouse": 0, "lever": 0, "ashby": 0, "simplify": 2, "vansh": 2, "negarprh": 2, "europe": 2}
# Curated GitHub lists: rows carry only a few header lines, not the posting text
# (tools/fetch_jd.py can fetch it from the posting's own page).
LIST_SOURCES = {"simplify", "vansh", "negarprh", "europe"}
ALL_SOURCES = ("greenhouse", "lever", "ashby", "simplify", "vansh", "negarprh", "europe")

log = logging.getLogger("hunt")


def _make_scraper(name: str):
    if name == "greenhouse":
        from tools.scrapers.greenhouse import GreenhouseScraper
        return GreenhouseScraper()
    if name == "lever":
        from tools.scrapers.lever import LeverScraper
        return LeverScraper()
    if name == "ashby":
        from tools.scrapers.ashby import AshbyScraper
        return AshbyScraper()
    if name in ("simplify", "vansh"):
        from tools.scrapers.simplify import SIMPLIFY, VANSH, SimplifyScraper
        return SimplifyScraper(repos=(SIMPLIFY if name == "simplify" else VANSH,))
    if name == "negarprh":
        from tools.scrapers.github_md import NEGARPRH, GithubTableScraper
        return GithubTableScraper(lists=(NEGARPRH,))
    if name == "europe":
        from tools.scrapers.europe import EuropeScraper
        return EuropeScraper()
    raise SystemExit(f"unknown source {name!r}; available: {', '.join(ALL_SOURCES)}")


def _apply_verdict(conn, upsert_key: str, v: hunt_filter.Verdict) -> None:
    """Write the hard-filter verdict. A row that passes and was already open or a
    duplicate keeps that status; dedupe() settles which copy is kept."""
    if v.passed:
        conn.execute(
            """UPDATE jobs SET region=?, company_tier=?,
                   status=CASE WHEN status IN ('open','duplicate') THEN status ELSE 'open' END,
                   status_reason=CASE WHEN status='duplicate' THEN status_reason ELSE NULL END,
                   status_at=CASE WHEN status IN ('open','duplicate') THEN status_at ELSE ? END
               WHERE upsert_key=?""",
            (v.region, v.tier, db.now_iso(), upsert_key),
        )
    else:
        conn.execute(
            "UPDATE jobs SET region=?, company_tier=?, status='filtered', status_reason=?, status_at=? WHERE upsert_key=?",
            (v.region, v.tier, v.reason, db.now_iso(), upsert_key),
        )


def process_raw(conn, raw: dict, counts: Counter, *, dry_run: bool = False) -> None:
    """One scraped row: cheap title gate, normalize, filter, upsert, verdict."""
    title = raw.get("title") or ""
    if hunt_filter.title_check(title) is not None:
        counts["title_gate"] += 1
        return  # not stored at all: keeps the DB to internship-shaped rows
    row = normalize.normalize_row(raw)
    level.apply_level(row)
    v = hunt_filter.evaluate(row)
    counts["passed" if v.passed else "filtered:" + v.reason.split(":")[0]] += 1
    if dry_run:
        if v.passed:
            log.info("[pass] %s | %s | %s (%s/%s)", row["company"], row["title"], row["location"], v.region, v.tier)
        return
    result = db.upsert_job(conn, row)
    counts["db_" + result] += 1
    if result == "kept":
        # The stored row kept its real JD; judge that, not the stub (citizenship lines live there).
        stored = conn.execute("SELECT * FROM jobs WHERE upsert_key=?", (row["upsert_key"],)).fetchone()
        v = hunt_filter.evaluate(dict(stored))
    _apply_verdict(conn, row["upsert_key"], v)


_TAGS = re.compile(r"\[[^\]]*\]|\([^)]*\)")
# Student-role words some sources add and others leave out ("Software Developer" on a
# co-op board vs "Software Developer Co-op (Winter 2027)" on a GitHub list). Applied after normalize_title.
_STUDENT_NOISE = re.compile(r"\b(co op|coop|student|work term|placement|winter|fall|spring|autumn|term|\d+ months?)\b")
_GEO = re.compile(r"\b(canada|usa|us|uk|remote|vancouver|toronto|new york|nyc)\b", re.I)
# Bilingual titles ("Stagiaire en développement de logiciels / Software Developer Intern"):
# keep the English half so they match the English-only copy from another source.
_FRENCH = re.compile(r"\b(stagiaire|stage|d[ée]veloppe\w*|ing[ée]nieur\w*|analyste|apprenti\w*|[ée]t[ée]|hiver|automne)\b", re.I)


def _english_part(title: str) -> str:
    parts = [p.strip() for p in re.split(r"\s+/\s+", title or "") if p.strip()]
    if len(parts) > 1 and any(_FRENCH.search(p) for p in parts):
        english = [p for p in parts if not _FRENCH.search(p)]
        if english:
            return english[-1]
    return title or ""


def dedupe_key(company: str, title: str) -> tuple[str, str]:
    """Company + title with bracketed tags, term/level/student noise and place names removed,
    so '[Summer 2027 Canada] SWE Intern, Engine' == 'SWE Intern - Engine' and
    'Software Developer Co-op' == 'Software Developer'."""
    t = normalize.normalize_title(_GEO.sub(" ", _TAGS.sub(" ", _english_part(title))))
    t = " ".join(_STUDENT_NOISE.sub(" ", t).split())
    return hunt_filter.norm_company(company), t


def dedupe(conn) -> int:
    """Collapse cross-source duplicates (same company + normalized title + region).

    Region is part of the key so the same title in two places stays two roles
    (Amazon's Vancouver SDE intern is not a duplicate of its Cupertino one).

    In each group the copy with the best source wins (a company board's real JD beats a
    GitHub-list stub), then the one seen first. It is set to open; the rest become
    duplicate, with status_reason naming the kept row. Running it again gives the same
    result. Returns the number of rows newly marked duplicate.
    """
    rows = conn.execute(
        "SELECT id, company, title, region, source, status, status_reason, first_seen_date "
        "FROM jobs WHERE status IN ('open','duplicate')"
    ).fetchall()
    groups: dict[tuple, list] = {}
    for r in rows:
        groups.setdefault((*dedupe_key(r["company"], r["title"]), r["region"]), []).append(r)

    n = 0
    now = db.now_iso()
    for members in groups.values():
        keeper = min(members, key=lambda m: (SOURCE_PREFERENCE.get(m["source"], 9), m["first_seen_date"], m["id"]))
        if keeper["status"] != "open":
            conn.execute("UPDATE jobs SET status='open', status_reason=NULL, status_at=? WHERE id=?",
                         (now, keeper["id"]))
        reason = f"duplicate of #{keeper['id']}"
        for m in members:
            if m["id"] == keeper["id"] or (m["status"] == "duplicate" and m["status_reason"] == reason):
                continue
            conn.execute("UPDATE jobs SET status='duplicate', status_reason=?, status_at=? WHERE id=?",
                         (reason, now, m["id"]))
            n += 1
    return n


def export_open(conn, out_dir: Path = OUT_DIR) -> tuple[Path, int]:
    """Write every open posting to .tmp/hunt/open_<timestamp>.json."""
    rows = conn.execute(
        """SELECT id, company, title, location, region, company_tier, level, source, application_url,
                  posting_date, deadline, first_seen_date, jd_text
           FROM jobs WHERE status='open'
           ORDER BY CASE region WHEN 'vancouver' THEN 0 WHEN 'toronto' THEN 1 WHEN 'canada_remote' THEN 2
                                WHEN 'canada_other' THEN 3 ELSE 4 END,
                    posting_date DESC"""
    ).fetchall()
    # Copies merged into a row by dedupe (same company + title + region, e.g. Stripe's Dublin
    # and London intern roles) keep their own location; list every city on the kept row.
    merged: dict[int, set] = {}
    for x in conn.execute("SELECT status_reason, location FROM jobs WHERE status='duplicate'"):
        m = re.match(r"duplicate of #(\d+)", x["status_reason"] or "")
        if m and x["location"]:
            merged.setdefault(int(m.group(1)), set()).add(x["location"])
    out = []
    for r in rows:
        d = dict(r)
        d["also_listed_in"] = sorted(merged.get(d["id"], set()) - {d["location"]})
        jd = d.pop("jd_text") or ""
        d["jd_is_stub"] = d["source"] in LIST_SOURCES and len(jd) < db.STUB_JD_CHARS
        d["jd_text"] = jd[:JD_CHAR_LIMIT] + ("\n…[truncated]" if len(jd) > JD_CHAR_LIMIT else "")
        out.append(d)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = out_dir / f"open_{ts}.json"
    path.write_text(json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8")
    return path, len(out)


def discover(sources: list[str], *, dry_run: bool = False) -> dict:
    db.migrate()
    conn = db.connect()
    counts: Counter = Counter()
    failures: dict[str, list[str]] = {}
    try:
        for name in sources:
            scraper = _make_scraper(name)
            run_id = None if dry_run else db.start_run(conn, f"hunt:{name}")
            found = errors = 0
            last_error = None
            status = "success"
            try:
                for raw in scraper.fetch_jobs():
                    found += 1
                    try:
                        process_raw(conn, raw, counts, dry_run=dry_run)
                    except Exception as e:  # one bad row shouldn't stop the source
                        errors += 1
                        last_error = f"{type(e).__name__}: {e}"
                        log.warning("%s row error: %s | %s", name, e, raw.get("title"))
                    if not dry_run and found % 200 == 0:
                        conn.commit()
            except Exception as e:
                status = "failed"
                last_error = f"{type(e).__name__}: {e}"
                log.exception("%s failed", name)
            finally:
                if hasattr(scraper, "close"):
                    scraper.close()
            fails = list(getattr(scraper, "failures", []))
            if status == "failed":
                fails.append(last_error or "failed")
            elif found == 0:
                # Some scrapers log-and-continue per request, so a fully
                # blocked source looks like "success" with nothing in it.
                fails.append("returned 0 rows (blocked or broken? check .tmp/logs)")
            if fails:
                failures[name] = fails
            counts[f"src:{name}"] = found
            if run_id is not None:
                db.finish_run(conn, run_id, jobs_found=found, jobs_new=0, jobs_updated=0, jobs_unchanged=0,
                              errors=errors + len(fails), last_error=last_error or (fails[0] if fails else None),
                              status=status)
            conn.commit()
        if dry_run:
            return {"counts": dict(counts), "failures": failures}
        dupes = dedupe(conn)
        conn.commit()
        path, n = export_open(conn)
        return {"counts": dict(counts), "duplicates": dupes, "open": n,
                "export_file": str(path), "failures": failures}
    finally:
        conn.close()


def refilter() -> dict:
    """Re-run the hard filter on every stored row after a config edit, then dedupe again."""
    hunt_filter.load_config.cache_clear()
    hunt_filter._tier_index.cache_clear()
    conn = db.connect()
    counts: Counter = Counter()
    try:
        rows = conn.execute(
            "SELECT * FROM jobs"
        ).fetchall()
        for r in rows:
            v = hunt_filter.evaluate(dict(r))
            counts["passed" if v.passed else "filtered"] += 1
            _apply_verdict(conn, r["upsert_key"], v)
        counts["duplicates"] = dedupe(conn)
        conn.commit()
    finally:
        conn.close()
    return dict(counts)


def fetch_priority(conn):
    """Which stubs to fetch first on a site that only allows a few requests per run:
    0 for a posting whose title puts it in a target family that has no skill table yet,
    1 for a generic software title (the ones the LLM fallback can move into those
    families), 2 for everything else."""
    from tools import role_family, skill_stats
    cfg = role_family.load_config()
    have = skill_stats.family_counts(conn)
    short = {f for f in role_family.target_families() if have.get(f, 0) < skill_stats.MIN_POSTINGS}

    def priority(row) -> int:
        family = role_family.classify_title(row["title"], cfg).family
        return 0 if family in short else 1 if family == role_family.GENERAL else 2
    return priority


def fetch_text(*, limit: int | None = None, use_browser: bool = False, retry: tuple[str, ...] = (),
               site: str | None = None) -> dict:
    """Fetch the real posting text for GitHub-list stubs (tools/fetch_jd.py), then re-run
    the filter: a posting's own text can carry a citizenship line the stub never had."""
    from tools import fetch_jd
    db.migrate()
    conn = db.connect()
    fetcher = fetch_jd.Fetcher(use_browser=use_browser)
    try:
        counts = fetch_jd.backfill(conn, fetcher, LIST_SOURCES, limit=limit, retry=retry, site=site,
                                   priority=fetch_priority(conn),
                                   progress=lambda msg: log.info("fetch-text: %s", msg))
    finally:
        fetcher.close()
        conn.close()
    return {"fetch": dict(counts), "refilter": refilter()}


def analyze(*, use_llm: bool = False, max_llm_calls: int | None = None) -> tuple[dict, str]:
    """Classify every posting, extract skills from the ones with real text, rebuild the
    per-family demand table. Returns (counts, printable report). Every step replaces its
    own rows, so running it again on the same data gives the same tables."""
    from tools import role_family, skill_stats, skills
    db.migrate()
    conn = db.connect()
    try:
        # Answers the LLM fallback has already given are always used (they are cached by
        # jd_hash). Only --llm allows new requests, which cost API credits.
        from tools import llm_family
        new_calls = 0 if not use_llm else llm_family.MAX_CALLS if max_llm_calls is None else max_llm_calls
        fallback = llm_family.LlmFallback(conn, max_calls=new_calls)
        result: dict = {"families_all_rows": role_family.classify_all(conn, fallback=fallback)}
        result["llm"] = fallback.summary()
        result["skills"] = skills.extract_all(conn)
        result["postings_per_family"] = skill_stats.compute(conn)
        return result, skill_stats.format_report(conn)
    finally:
        conn.close()


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s",
                        stream=sys.stderr)
    p = argparse.ArgumentParser(description="Scrape, filter and dedupe internship postings")
    sub = p.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover")
    d.add_argument("--sources", default=",".join(ALL_SOURCES))
    d.add_argument("--dry-run", action="store_true")
    sub.add_parser("refilter")
    f = sub.add_parser("fetch-text", help="fetch posting text for GitHub-list stubs (once per URL)")
    f.add_argument("--limit", type=int, help="at most this many network fetches")
    f.add_argument("--browser", action="store_true", help="render JavaScript-only pages in headless Chromium")
    f.add_argument("--retry", default="", help="comma-separated cached statuses to try again, e.g. error,thin")
    f.add_argument("--site", help="only this site, e.g. myworkdayjobs.com")
    an = sub.add_parser("analyze", help="role families, skills and the per-family demand table")
    an.add_argument("--llm", action="store_true",
                    help="ask Claude Haiku about generic titles (costs API credits; answers are cached)")
    an.add_argument("--max-llm-calls", type=int, help="cap on new LLM requests in this run")
    args = p.parse_args(argv)
    if args.cmd == "analyze":
        result, report = analyze(use_llm=args.llm, max_llm_calls=args.max_llm_calls)
        print(report)
        print(json.dumps(result, indent=1), file=sys.stderr)
        return 0
    if args.cmd == "discover":
        result = discover([s.strip() for s in args.sources.split(",") if s.strip()], dry_run=args.dry_run)
    elif args.cmd == "fetch-text":
        result = fetch_text(limit=args.limit, use_browser=args.browser, site=args.site,
                            retry=tuple(x.strip() for x in args.retry.split(",") if x.strip()))
    else:
        result = refilter()
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
