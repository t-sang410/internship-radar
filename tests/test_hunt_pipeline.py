"""discover -> filter -> dedupe -> export, against a temp DB."""

from __future__ import annotations

import json
from collections import Counter

import pytest

from tools import db, hunt, hunt_filter


@pytest.fixture
def conn(tmp_path, monkeypatch):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    c = db.connect(p)
    monkeypatch.setattr(hunt_filter, "_tier_index", lambda: {"google": "top"})
    yield c
    c.close()


def raw(title, company, location, source="greenhouse", jd="A real job description. " * 30):
    return {"title": title, "company": company, "location": location, "source": source,
            "application_url": f"https://x/{company}/{title}".replace(" ", "-"), "jd_text": jd,
            "posting_date_text": "2026-11-27"}


def ingest(conn, rows):
    counts = Counter()
    for r in rows:
        hunt.process_raw(conn, r, counts)
    conn.commit()
    return counts


def statuses(conn):
    return {r["title"] + "@" + r["source"]: r["status"]
            for r in conn.execute("SELECT title, source, status FROM jobs")}


def test_filter_and_title_gate(conn):
    c = ingest(conn, [
        raw("Software Developer Co-op", "Clio", "Vancouver, BC"),
        raw("Software Engineering Intern", "NoName", "Austin, TX"),
        raw("Senior Software Engineer", "Clio", "Vancouver, BC"),  # title gate: never stored
    ])
    assert c["title_gate"] == 1 and c["passed"] == 1
    d = statuses(conn)
    assert d == {"Software Developer Co-op@greenhouse": "open",
                 "Software Engineering Intern@greenhouse": "filtered"}


def test_cross_source_dedupe_prefers_real_jd(conn):
    ingest(conn, [
        raw("Software Engineering Intern", "Google", "Toronto, ON", source="simplify", jd="Terms: Summer 2027"),
        raw("Software Engineering Intern", "Google LLC", "Toronto, Ontario, Canada", source="greenhouse"),
    ])
    assert hunt.dedupe(conn) == 1
    d = statuses(conn)
    assert d["Software Engineering Intern@greenhouse"] == "open"
    assert d["Software Engineering Intern@simplify"] == "duplicate"


def test_github_list_rows_dedupe_and_are_stubs(conn, tmp_path):
    ingest(conn, [
        raw("Software Engineer Intern", "Roblox", "Vancouver, BC", source="negarprh",
            jd="Listed on negarprh/Canadian-Tech-Internships-2027"),
        raw("Software Engineer Intern", "Roblox", "Vancouver, BC, Canada", source="vansh", jd="Season: Summer 2027"),
        raw("Java Developer Co-op", "Global Relay", "Vancouver, BC", source="negarprh",
            jd="Listed on negarprh/Canadian-Tech-Internships-2027"),
    ])
    assert hunt.dedupe(conn) == 1  # same Roblox role from two lists -> one open row
    path, n = hunt.export_open(conn, tmp_path)
    cands = json.loads(path.read_text())
    assert n == 2 and all(c["jd_is_stub"] for c in cands)
    assert {c["source"] for c in cands} <= {"negarprh", "vansh"}


def test_dedupe_is_stable_across_runs(conn):
    ingest(conn, [
        raw("Cloud Engineer Intern", "Aptiv", "Toronto, ON", source="simplify", jd="Terms: Winter 2027"),
        raw("Cloud Engineer Intern", "Aptiv", "Toronto, Canada", source="vansh", jd="Season: Winter 2027"),
    ])
    assert hunt.dedupe(conn) == 1
    first = statuses(conn)
    assert sorted(first.values()) == ["duplicate", "open"]
    assert hunt.dedupe(conn) == 0   # second run must not touch the keeper
    assert statuses(conn) == first
    ingest(conn, [raw("Cloud Engineer Intern", "Aptiv", "Toronto, Ontario", source="negarprh", jd="Listed")])
    hunt.dedupe(conn)                # a third copy arriving later is a duplicate, keeper stays
    assert list(statuses(conn).values()).count("open") == 1


def test_same_title_in_another_region_is_not_a_duplicate(conn):
    ingest(conn, [
        raw("Software Development Engineer Intern", "Google", "Mountain View, CA", source="simplify", jd="Terms: Summer"),
        raw("Software Development Engineer Intern", "Google", "Vancouver, BC, Canada", source="vansh", jd="Season: Summer"),
    ])
    assert hunt.dedupe(conn) == 0


def test_dedupe_key_ignores_bracket_tags_and_places():
    a = hunt.dedupe_key("Roblox", "[Summer 2027 Canada] Software Engineer Intern, Engine")
    b = hunt.dedupe_key("Roblox", "Software Engineer Intern - Engine")
    assert a == b
    assert hunt.dedupe_key("Roblox", "Software Engineer Intern - Engine") != hunt.dedupe_key("Roblox", "Data Science Intern")


def test_list_stub_never_overwrites_a_real_jd(conn):
    real = raw("Software Engineer, Intern", "Stripe", "Dublin, Ireland")
    ingest(conn, [real])
    stub = dict(real, source="europe", jd_text="Listed on Emjumaev/FAANG-2027-Internships-Tracker-Europe")
    counts = ingest(conn, [stub])
    assert counts["db_kept"] == 1
    row = conn.execute("SELECT source, jd_text FROM jobs").fetchone()
    assert row["source"] == "greenhouse" and len(row["jd_text"]) > 400


def test_kept_row_is_judged_on_its_real_jd(conn):
    real = raw("Software Engineer Intern", "Google", "Seattle, WA",
               jd="Build things. " * 40 + "Applicants must be U.S. citizens.")
    ingest(conn, [real])
    ingest(conn, [dict(real, source="vansh", jd_text="Season: Summer 2027")])
    assert conn.execute("SELECT status FROM jobs").fetchone()[0] == "filtered"


def test_bilingual_title_matches_english_copy():
    a = hunt.dedupe_key("Tower Research Capital",
                        "Stagiaire en développement de logiciels (été 2027) / Software Developer Intern (Summer 2027)")
    b = hunt.dedupe_key("Tower Research Capital", "Software Developer Intern")
    assert a == b
    # a plain "A / B" title isn't split
    assert hunt.dedupe_key("X", "Software / Hardware Engineer Intern") != hunt.dedupe_key("X", "Hardware Engineer Intern")


def test_export_lists_cities_of_merged_copies(conn, tmp_path):
    ingest(conn, [
        raw("Software Engineer, Intern", "Google", "Dublin, Ireland"),
        raw("Software Engineer, Intern", "Google", "London, United Kingdom"),
    ])
    assert hunt.dedupe(conn) == 1
    path, n = hunt.export_open(conn, tmp_path)
    (cand,) = json.loads(path.read_text())
    assert n == 1 and len(cand["also_listed_in"]) == 1
    assert {cand["location"], *cand["also_listed_in"]} == {"Dublin, Ireland", "London, United Kingdom"}


def test_export_sorts_vancouver_first_and_drops_filtered(conn, tmp_path):
    ingest(conn, [raw("ML Intern", "Cohere", "Toronto, ON"),
                  raw("Software Developer Co-op", "Clio", "Vancouver, BC"),
                  raw("Software Engineering Intern", "NoName", "Austin, TX")])
    path, n = hunt.export_open(conn, tmp_path)
    rows = json.loads(path.read_text())
    assert n == 2 and [r["company"] for r in rows] == ["Clio", "Cohere"]


def test_refilter_reopens_a_duplicate_whose_keeper_is_now_filtered(conn):
    ingest(conn, [
        raw("Software Engineering Intern", "Google", "Toronto, ON", source="simplify", jd="Terms: Summer 2027"),
        raw("Software Engineering Intern", "Google", "Toronto, ON, Canada", source="greenhouse"),
    ])
    hunt.dedupe(conn)
    conn.execute("UPDATE jobs SET status='filtered', status_reason='test' WHERE source='greenhouse'")
    hunt.dedupe(conn)
    assert statuses(conn)["Software Engineering Intern@simplify"] == "open"


def test_rescrape_keeps_duplicate_status(conn):
    rows = [raw("Cloud Engineer Intern", "Aptiv", "Toronto, ON", source="simplify", jd="Terms: Winter 2027"),
            raw("Cloud Engineer Intern", "Aptiv", "Toronto, Canada", source="vansh", jd="Season: Winter 2027")]
    ingest(conn, rows)
    hunt.dedupe(conn)
    first = statuses(conn)
    ingest(conn, rows)
    assert statuses(conn) == first
