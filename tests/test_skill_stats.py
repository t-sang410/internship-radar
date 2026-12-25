"""Per-family skill demand: the counting unit, the percentages, and the N >= 30 rule."""

from __future__ import annotations

import pytest

from tools import db, role_family, skill_stats, skills

PAD = " We are a friendly team that ships every week." * 12


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    c = db.connect(p)
    yield c
    c.close()


def add(conn, company, title, jd, *, location="Toronto, ON", status="open"):
    key = f"{company}|{title}|{location}"
    conn.execute(
        """INSERT INTO jobs (company, title, title_normalized, location, upsert_key, jd_text, source, status,
                             scraped_date, first_seen_date, last_seen_date)
           VALUES (?, ?, 'x', ?, ?, ?, 'greenhouse', ?, 'd', 'd', 'd')""",
        (company, title, location, key, jd, status))


def build(conn):
    role_family.classify_all(conn)
    skills.extract_all(conn)
    return skill_stats.compute(conn)


def test_percentages_and_required_share(conn):
    add(conn, "A", "Backend Developer Intern", "Requirements\nPython\nSQL" + PAD)
    add(conn, "B", "Backend Engineer Intern", "Requirements\nPython\n\nNice to have\nSQL" + PAD)
    add(conn, "C", "Software Engineer Intern, Backend", "You will write Go services with Python tooling." + PAD)
    add(conn, "D", "Backend Developer Co-op", "Requirements\nJava" + PAD)
    n = build(conn)
    assert n["backend"] == 4 and n[skill_stats.ALL] == 4
    top = {r["skill"]: r for r in skill_stats.top_skills(conn, "backend")}
    assert (top["Python"]["n_mentioned"], top["Python"]["n_required"], top["Python"]["pct"]) == (3, 2, 75.0)
    assert (top["SQL"]["n_mentioned"], top["SQL"]["n_required"], top["SQL"]["pct"]) == (2, 1, 50.0)
    assert top["Java"]["pct"] == 25.0
    assert [r["skill"] for r in skill_stats.top_skills(conn, "backend", top=1)] == ["Python"]


def test_one_role_counts_once_across_cities_and_sources(conn):
    jd = "Requirements\nPython" + PAD
    add(conn, "Acme", "Backend Developer Intern", jd, location="Toronto, ON")
    add(conn, "Acme", "Backend Developer Intern", jd + " More detail about Kafka.", location="Vancouver, BC")
    add(conn, "Acme Inc.", "[Summer 2027] Backend Developer Intern (Canada)", jd, location="Remote", status="duplicate")
    n = build(conn)
    assert n["backend"] == 1
    # The copy with the most text stands for the role.
    assert "Kafka" in {r["skill"] for r in skill_stats.top_skills(conn, "backend")}


def test_filtered_postings_count_but_stubs_do_not(conn):
    add(conn, "A", "Backend Developer Intern", "Requirements\nPython" + PAD, status="filtered")
    add(conn, "B", "Backend Developer Intern", "Terms: Summer 2027\nCategory: Software")   # a list stub
    n = build(conn)
    assert n["backend"] == 1


def test_domain_terms_hidden_unless_asked(conn):
    add(conn, "A", "Backend Developer Intern", "Backend work in Python on our cloud platform." + PAD)
    build(conn)
    assert [r["skill"] for r in skill_stats.top_skills(conn, "backend")] == ["Python"]
    assert {"Backend", "Cloud", "Python"} == {r["skill"] for r in skill_stats.top_skills(conn, "backend", include_domain=True)}


def test_small_families_say_not_enough_data(conn):
    for i in range(3):
        add(conn, f"Co{i}", "Backend Developer Intern", "Requirements\nPython" + PAD)
    build(conn)
    text = skill_stats.format_family(conn, "backend")
    assert "N = 3 postings with text, from 3 companies" in text
    assert "not enough data" in text and "Python" not in text
    text = skill_stats.format_family(conn, "mobile")
    assert "N = 0" in text and "not enough data" in text

    shown = skill_stats.format_family(conn, "backend", min_postings=3)
    assert "Python" in shown and "100% (  3)" in shown


def test_table_header_says_how_many_postings_the_llm_placed(conn):
    """20 of the first 31 real full-stack postings were placed by the LLM fallback, and the
    printed table did not say so."""
    add(conn, "A", "Full Stack Developer Intern", "Requirements\nReact" + PAD)
    add(conn, "B", "Software Engineer Intern", "You will build our web app in React and Node." + PAD)
    add(conn, "C", "Software Engineer Intern", "You will work across our product teams." + PAD)
    answers = {"B": "full_stack", "C": None}                       # the fallback places B only
    role_family.classify_all(conn, fallback=lambda title, jd: answers["B" if "web app" in jd else "C"])
    skills.extract_all(conn)
    n = skill_stats.compute(conn)
    assert n["full_stack"] == 2 and skill_stats.llm_counts(conn)["full_stack"] == 1
    assert skill_stats.llm_counts(conn)[skill_stats.ALL] == 1

    header = skill_stats.format_family(conn, "full_stack", min_postings=1).splitlines()[0]
    assert header == "Full-stack (N = 2 postings with text, from 2 companies; 1 placed by the LLM step)"
    # A family the LLM did not touch keeps the plain header.
    plain = skill_stats.format_family(conn, "general_swe", min_postings=1).splitlines()[0]
    assert plain.endswith("from 1 companies)")


def test_report_lists_every_family_and_rebuild_is_stable(conn):
    for i in range(2):
        add(conn, f"Co{i}", "Data Engineer Intern", "Requirements\nSQL and Airflow" + PAD)
    first = build(conn)
    report = skill_stats.format_report(conn, min_postings=1)
    for name in role_family.families().values():
        assert name in report
    assert "All postings (N = 2 postings with text, from 2 companies)" in report
    rows = lambda: [tuple(r)[:6] for r in conn.execute("SELECT * FROM role_skill_stats ORDER BY role_family, skill")]
    before = rows()
    assert build(conn) == first and rows() == before
