"""SQLite schema, migration, and upsert for scraped postings.

CLI: `python -m tools.db migrate`  -> creates `.tmp/jobs.db`.

Posting status (jobs.status):
  open       passed the hard filter and is the kept copy of its role
  filtered   failed the hard filter (reason in status_reason)
  duplicate  the same role from another source (status_reason names the kept row)

Tables added in schema version 2 (the skill-demand side):
  jd_fetches        one row per posting URL fetched by tools/fetch_jd.py (the cache)
  posting_facts     each posting's role family and how it was decided
  posting_skills    which skills each posting mentions, and in which kind of section
  role_skill_stats  per role family: how many postings mention each skill
  role_family_counts  per role family: how many postings with text there are (the N)
  llm_family_cache  answers from the optional LLM fallback, keyed by jd_hash
Version 3 adds role_family_counts.n_llm: how many of those postings the LLM fallback placed.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DB_PATH = Path(__file__).resolve().parent.parent / ".tmp" / "jobs.db"

SCHEMA_VERSION = 3

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    -- Identity
    company TEXT NOT NULL,
    title TEXT NOT NULL,
    title_normalized TEXT NOT NULL,
    location TEXT,
    upsert_key TEXT NOT NULL UNIQUE,

    -- Content
    application_url TEXT,
    jd_text TEXT,
    jd_hash TEXT,
    source TEXT NOT NULL,

    -- Dates (ISO-8601 strings)
    posting_date TEXT,
    posting_date_estimated INTEGER NOT NULL DEFAULT 0,
    scraped_date TEXT NOT NULL,
    first_seen_date TEXT NOT NULL,
    last_seen_date TEXT NOT NULL,
    jd_updated_at TEXT,

    -- Enrichment
    category TEXT,
    level TEXT,
    deadline TEXT,
    raw_salary_text TEXT,
    salary_min INTEGER,
    salary_max INTEGER,
    salary_currency TEXT,

    -- Hard filter and dedupe
    region TEXT,
    company_tier TEXT,
    status TEXT,
    status_reason TEXT,
    status_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_source    ON jobs(source);
CREATE INDEX IF NOT EXISTS idx_jobs_company   ON jobs(company);
CREATE INDEX IF NOT EXISTS idx_jobs_last_seen ON jobs(last_seen_date);
CREATE INDEX IF NOT EXISTS idx_jobs_status    ON jobs(status);

CREATE TABLE IF NOT EXISTS scraper_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    run_started_at TEXT NOT NULL,
    run_ended_at TEXT,
    duration_s REAL,
    jobs_found INTEGER NOT NULL DEFAULT 0,
    jobs_new INTEGER NOT NULL DEFAULT 0,
    jobs_updated INTEGER NOT NULL DEFAULT 0,
    jobs_unchanged INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    status TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_runs_source ON scraper_runs(source);
"""

# Schema changes after version 1, applied in order by migrate(). Each script moves the
# database up one version, so an existing .tmp/jobs.db keeps its rows.
MIGRATIONS: dict[int, str] = {
    2: """
CREATE TABLE IF NOT EXISTS jd_fetches (
    url TEXT PRIMARY KEY,
    status TEXT NOT NULL,          -- ok | thin | mismatch | gone | blocked | robots | rate_limited | error
    method TEXT,                   -- ats_api | jsonld | http | browser
    http_status INTEGER,
    chars INTEGER NOT NULL DEFAULT 0,
    text TEXT,
    error TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS posting_facts (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    role_family TEXT NOT NULL,
    family_method TEXT NOT NULL,   -- title_rule | llm | default
    family_rule TEXT,              -- the pattern that matched, for debugging
    jd_hash TEXT,                  -- the text the decision was made on
    classified_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_facts_family ON posting_facts(role_family);

CREATE TABLE IF NOT EXISTS posting_skills (
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    skill TEXT NOT NULL,
    section TEXT NOT NULL,         -- required | nice | other (the strongest one seen)
    mentions INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (job_id, skill)
);
CREATE INDEX IF NOT EXISTS idx_skills_skill ON posting_skills(skill);

CREATE TABLE IF NOT EXISTS role_skill_stats (
    role_family TEXT NOT NULL,
    skill TEXT NOT NULL,
    n_postings INTEGER NOT NULL,   -- postings with real text in this family (the N)
    n_mentioned INTEGER NOT NULL,  -- of those, how many mention the skill
    n_required INTEGER NOT NULL,   -- of those, how many list it in a requirements section
    pct REAL NOT NULL,             -- 100 * n_mentioned / n_postings
    computed_at TEXT NOT NULL,
    PRIMARY KEY (role_family, skill)
);

CREATE TABLE IF NOT EXISTS role_family_counts (
    role_family TEXT PRIMARY KEY,  -- a family id, or 'all'
    n_postings INTEGER NOT NULL,   -- postings with real text, one per company + title
    n_companies INTEGER NOT NULL,  -- how many different companies those postings come from
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_family_cache (
    jd_hash TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    role_family TEXT NOT NULL,
    created_at TEXT NOT NULL
);
""",
    # How many of a family's postings were put there by the LLM fallback, so the printed
    # table can say how much it depends on a step that title rules did not decide.
    3: """
ALTER TABLE role_family_counts ADD COLUMN n_llm INTEGER NOT NULL DEFAULT 0;
""",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def migrate(db_path: Path | str = DB_PATH) -> None:
    """Create the version-1 tables if missing, then apply each later migration once."""
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        row = conn.execute("SELECT version FROM schema_version LIMIT 1").fetchone()
        version = 1 if row is None else row["version"]
        if row is None:
            conn.execute("INSERT INTO schema_version(version) VALUES (1)")
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"DB at version {version}, this code expects {SCHEMA_VERSION} or older. "
                "Update the code, or delete .tmp/jobs.db and run discover again."
            )
        for v in range(version + 1, SCHEMA_VERSION + 1):
            conn.executescript(MIGRATIONS[v])
            conn.execute("UPDATE schema_version SET version=?", (v,))
        conn.commit()
    finally:
        conn.close()


def has_real_text(jd_text: str | None) -> bool:
    """True when jd_text is a posting's own description, not a GitHub-list stub."""
    return len(jd_text or "") >= STUB_JD_CHARS


# Columns that an incoming scraped row may set on insert/update. `id`, the seen dates
# and the status columns are managed here and by the hunt, not by scrapers.
INCOMING_COLUMNS = (
    "company",
    "title",
    "title_normalized",
    "location",
    "upsert_key",
    "application_url",
    "jd_text",
    "jd_hash",
    "source",
    "posting_date",
    "posting_date_estimated",
    "scraped_date",
    "category",
    "level",
    "deadline",
    "raw_salary_text",
    "salary_min",
    "salary_max",
    "salary_currency",
)


STUB_JD_CHARS = 400  # below this an incoming jd_text is a list stub, not a description


def upsert_job(conn: sqlite3.Connection, row: dict[str, Any]) -> str:
    """Insert or update a job row.

    Returns one of: "new", "updated", "unchanged", "kept". "updated" means the existing
    row matched on upsert_key but jd_hash changed (or was previously null). "kept" means
    the incoming row was a stub and the stored, longer JD was left as it was.
    """
    required = {"company", "title", "title_normalized", "upsert_key", "source", "scraped_date"}
    missing = required - row.keys()
    if missing:
        raise ValueError(f"upsert_job missing required fields: {sorted(missing)}")

    now = row["scraped_date"]
    existing = conn.execute(
        "SELECT id, jd_hash, first_seen_date, length(COALESCE(jd_text,'')) AS jd_len FROM jobs WHERE upsert_key = ?",
        (row["upsert_key"],),
    ).fetchone()

    # A GitHub-list stub (a few header lines, no JD) must not replace a real JD that is
    # already stored (scraped from the company's board, or fetched with tools/fetch_jd.py).
    # Keep the stored content and source; just record the sighting.
    incoming_len = len(row.get("jd_text") or "")
    if existing is not None and incoming_len < STUB_JD_CHARS and existing["jd_len"] > incoming_len:
        conn.execute("UPDATE jobs SET last_seen_date=? WHERE id=?", (now, existing["id"]))
        return "kept"

    if existing is None:
        cols = list(INCOMING_COLUMNS) + ["first_seen_date", "last_seen_date", "jd_updated_at"]
        values = [row.get(c) for c in INCOMING_COLUMNS] + [now, now, now if row.get("jd_hash") else None]
        placeholders = ",".join("?" * len(cols))
        conn.execute(f"INSERT INTO jobs ({','.join(cols)}) VALUES ({placeholders})", values)
        return "new"

    # Existing row: always bump last_seen_date and refresh enrichment fields.
    jd_changed = row.get("jd_hash") is not None and row.get("jd_hash") != existing["jd_hash"]
    update_cols = list(INCOMING_COLUMNS) + ["last_seen_date"]
    update_values = [row.get(c) for c in INCOMING_COLUMNS] + [now]
    if jd_changed:
        update_cols.append("jd_updated_at")
        update_values.append(now)
    set_clause = ",".join(f"{c}=?" for c in update_cols)
    update_values.append(existing["id"])
    conn.execute(f"UPDATE jobs SET {set_clause} WHERE id=?", update_values)
    return "updated" if jd_changed else "unchanged"


def start_run(conn: sqlite3.Connection, source: str) -> int:
    cur = conn.execute(
        "INSERT INTO scraper_runs (source, run_started_at, status) VALUES (?, ?, 'running')",
        (source, now_iso()),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    *,
    jobs_found: int,
    jobs_new: int,
    jobs_updated: int,
    jobs_unchanged: int,
    errors: int,
    last_error: str | None,
    status: str,
) -> None:
    ended = now_iso()
    started_row = conn.execute("SELECT run_started_at FROM scraper_runs WHERE id=?", (run_id,)).fetchone()
    duration = None
    if started_row:
        try:
            started = datetime.fromisoformat(started_row["run_started_at"])
            duration = (datetime.fromisoformat(ended) - started).total_seconds()
        except ValueError:
            duration = None
    conn.execute(
        """
        UPDATE scraper_runs
        SET run_ended_at=?, duration_s=?, jobs_found=?, jobs_new=?, jobs_updated=?,
            jobs_unchanged=?, errors=?, last_error=?, status=?
        WHERE id=?
        """,
        (ended, duration, jobs_found, jobs_new, jobs_updated, jobs_unchanged, errors, last_error, status, run_id),
    )
    conn.commit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DB administration")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate", help="Create the SQLite schema.")
    args = parser.parse_args(argv)

    if args.cmd == "migrate":
        migrate()
        print(f"Migrated schema (version {SCHEMA_VERSION}) at {DB_PATH}")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
