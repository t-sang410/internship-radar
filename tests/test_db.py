import sqlite3

import pytest
from pathlib import Path

from tools import db
from tools.normalize import normalize_row


def _make_db(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    return db.connect(p)


def _raw(**overrides):
    base = {
        "title": "Software Engineer Intern",
        "company": "Jane Street",
        "location": "Hong Kong",
        "application_url": "https://example.com/job/1",
        "jd_text": "Hiring interns. Python.",
        "source": "greenhouse",
    }
    base.update(overrides)
    return base


class TestMigrate:
    def test_creates_tables(self, tmp_path):
        p = tmp_path / "jobs.db"
        db.migrate(p)
        with sqlite3.connect(p) as c:
            tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"jobs", "scraper_runs", "schema_version"}.issubset(tables)
        assert {"jd_fetches", "posting_facts", "posting_skills", "role_skill_stats",
                "role_family_counts", "llm_family_cache"}.issubset(tables)

    def test_version_1_database_is_upgraded_in_place(self, tmp_path):
        """A database made before Phase 1 keeps its rows and gains the new tables."""
        p = tmp_path / "jobs.db"
        with sqlite3.connect(p) as c:
            c.executescript(db.SCHEMA)
            c.execute("INSERT INTO schema_version(version) VALUES (1)")
            c.execute(
                """INSERT INTO jobs (company, title, title_normalized, upsert_key, source,
                                     scraped_date, first_seen_date, last_seen_date)
                   VALUES ('Acme', 'Intern', 'intern', 'k1', 'greenhouse', 'd', 'd', 'd')""")
        db.migrate(p)
        with sqlite3.connect(p) as c:
            assert c.execute("SELECT version FROM schema_version").fetchall() == [(db.SCHEMA_VERSION,)]
            assert c.execute("SELECT company FROM jobs").fetchall() == [("Acme",)]
            c.execute("SELECT * FROM posting_skills")   # exists

    def test_version_2_database_gains_the_llm_count_column(self, tmp_path):
        """Version 2 was pushed, so the new column arrives as its own migration."""
        p = tmp_path / "jobs.db"
        with sqlite3.connect(p) as c:
            c.executescript(db.SCHEMA)
            c.executescript(db.MIGRATIONS[2])
            c.execute("INSERT INTO schema_version(version) VALUES (2)")
            c.execute("INSERT INTO role_family_counts (role_family, n_postings, n_companies, computed_at) "
                      "VALUES ('ml_ai', 5, 4, 'x')")
        db.migrate(p)
        with sqlite3.connect(p) as c:
            assert c.execute("SELECT version FROM schema_version").fetchall() == [(db.SCHEMA_VERSION,)]
            assert c.execute("SELECT n_postings, n_llm FROM role_family_counts").fetchall() == [(5, 0)]

    def test_newer_database_is_refused(self, tmp_path):
        p = tmp_path / "jobs.db"
        db.migrate(p)
        with sqlite3.connect(p) as c:
            c.execute("UPDATE schema_version SET version=?", (db.SCHEMA_VERSION + 1,))
        with pytest.raises(RuntimeError, match="expects"):
            db.migrate(p)

    def test_every_version_has_a_migration(self):
        assert sorted(db.MIGRATIONS) == list(range(2, db.SCHEMA_VERSION + 1))

    def test_idempotent(self, tmp_path):
        p = tmp_path / "jobs.db"
        db.migrate(p)
        db.migrate(p)  # second call must not fail


class TestUpsert:
    def test_insert_then_unchanged(self, tmp_path):
        conn = _make_db(tmp_path)
        row = normalize_row(_raw())
        assert db.upsert_job(conn, row) == "new"
        # Re-upsert the exact same row -> unchanged
        row2 = normalize_row(_raw())
        assert db.upsert_job(conn, row2) == "unchanged"
        n = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert n == 1

    def test_jd_change_marks_updated(self, tmp_path):
        conn = _make_db(tmp_path)
        db.upsert_job(conn, normalize_row(_raw()))
        result = db.upsert_job(conn, normalize_row(_raw(jd_text="Different JD content here.")))
        assert result == "updated"
        # last_seen and jd_updated_at should be set
        row = conn.execute("SELECT last_seen_date, jd_updated_at FROM jobs").fetchone()
        assert row["last_seen_date"]
        assert row["jd_updated_at"]

    def test_different_company_is_separate_row(self, tmp_path):
        conn = _make_db(tmp_path)
        db.upsert_job(conn, normalize_row(_raw()))
        db.upsert_job(conn, normalize_row(_raw(company="Optiver")))
        n = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        assert n == 2


class TestRunRecording:
    def test_start_and_finish(self, tmp_path):
        conn = _make_db(tmp_path)
        run_id = db.start_run(conn, "hunt:greenhouse")
        db.finish_run(
            conn, run_id,
            jobs_found=10, jobs_new=7, jobs_updated=2, jobs_unchanged=1,
            errors=0, last_error=None, status="success",
        )
        row = conn.execute("SELECT * FROM scraper_runs WHERE id=?", (run_id,)).fetchone()
        assert row["status"] == "success"
        assert row["jobs_new"] == 7
        assert row["duration_s"] is not None
