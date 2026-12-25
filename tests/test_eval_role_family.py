"""The labelling script and the accuracy eval, on a small label file written for the tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval import label_role_family, labels, role_family as ev
from tools import db, role_family

FIX = Path(__file__).resolve().parent / "fixtures" / "role_family_labels.csv"
PAD = " We are a friendly team that ships every week." * 12


def test_title_rule_scores_on_fixture_labels():
    rows = labels.load(FIX)
    assert len(rows) == 10
    rep = ev.score(ev.predictions(rows))
    # Wrong on purpose in the fixture: two specialists behind generic titles (k02, k09),
    # and "AI Product Intern", which the ML rule claims but the labeller called other (k07).
    assert (rep.n, rep.correct) == (10, 7) and rep.accuracy == pytest.approx(0.7)
    assert rep.hidden_specialists == 2
    assert rep.per_family["backend"] == {"precision": 1.0, "recall": 0.5, "labelled": 2, "predicted": 1}
    assert rep.per_family["ml_ai"]["precision"] == 0.5 and rep.per_family["ml_ai"]["recall"] == 1.0
    assert rep.per_family["general_swe"]["precision"] == pytest.approx(1 / 3)
    assert ("other", "ml_ai", 1) in rep.confusions
    text = ev.format_report(rep, source="title rules only")
    assert "accuracy: 70.0%  (7 of 10)" in text
    assert "one posting moves accuracy by 10.0 points" in text
    assert "specialised roles behind a generic title: 2 of 10" in text


def test_perfect_and_empty():
    rep = ev.score([("backend", "backend", "title_rule")] * 3)
    assert rep.accuracy == 1.0 and rep.confusions == []
    assert "No labels yet" in ev.format_report(ev.score([]), source="x")


def test_labels_for_removed_families_are_skipped():
    rep = ev.score([("wizard", "backend", "title_rule"), ("backend", "backend", "title_rule")])
    assert rep.n == 1 and rep.unknown_labels == 1


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    c = db.connect(p)
    titles = ["Backend Developer Intern", "Software Engineer Intern", "Data Engineer Intern",
              "Machine Learning Intern", "QA Automation Intern", "Firmware Intern"]
    for i, title in enumerate(titles):
        c.execute(
            """INSERT INTO jobs (company, title, title_normalized, upsert_key, jd_text, source,
                                 scraped_date, first_seen_date, last_seen_date)
               VALUES (?, ?, 'x', ?, ?, 'greenhouse', 'd', 'd', 'd')""",
            (f"Co{i}", title, f"key{i}", f"Category: Software\nAbout the role\nYou will build {title} things." + PAD))
    c.execute("""INSERT INTO jobs (company, title, title_normalized, upsert_key, jd_text, source,
                                   scraped_date, first_seen_date, last_seen_date)
                 VALUES ('Stub', 'Software Intern', 'x', 'stub', 'Terms: Summer 2027', 'simplify', 'd', 'd', 'd')""")
    c.commit()
    yield c
    c.close()


def test_sample_is_repeatable_grows_as_a_prefix_and_skips_stubs(conn):
    three = label_role_family.sample(conn, 3)
    assert [r["upsert_key"] for r in label_role_family.sample(conn, 3)] == [r["upsert_key"] for r in three]
    six = label_role_family.sample(conn, 6)
    assert [r["upsert_key"] for r in six[:3]] == [r["upsert_key"] for r in three]
    assert len(label_role_family.sample(conn, 50)) == 6 and "stub" not in {r["upsert_key"] for r in six}

    # More postings arrive later: the ones already in the sample keep their relative order.
    conn.execute("""INSERT INTO jobs (company, title, title_normalized, upsert_key, jd_text, source,
                                      scraped_date, first_seen_date, last_seen_date)
                    VALUES ('New Co', 'Cloud Engineer Intern', 'x', 'later', ?, 'greenhouse', 'd', 'd', 'd')""",
                 ("You will run our cloud platform." + PAD,))
    seven = [r["upsert_key"] for r in label_role_family.sample(conn, 50)]
    assert [k for k in seven if k != "later"] == [r["upsert_key"] for r in six]


def test_labelling_saves_each_answer_resumes_and_never_shows_a_prediction(conn, tmp_path):
    path = tmp_path / "labels.csv"
    shown: list[str] = []
    families = list(role_family.families())
    backend_no = str(families.index("backend") + 1)

    answers = iter(["99", backend_no, "s", "q"])
    added = label_role_family.run(conn, 6, ask=lambda _: next(answers), out=shown.append, path=path)
    assert added == 1
    saved = labels.load(path)
    assert len(saved) == 1 and saved[0]["family"] == "backend" and saved[0]["labelled_at"]
    assert any("type a number" in s for s in shown)
    screen = "\n".join(shown)
    assert "title_rule" not in screen and "Category: Software" not in screen   # no prediction, no list header

    # Second sitting: the labelled posting is not asked again.
    asked: list[str] = []
    answers = iter(["1"] * 10)
    added = label_role_family.run(conn, 6, ask=lambda _: next(answers), out=asked.append, path=path)
    assert added == 5 and len(labels.load(path)) == 6
    assert len({r["upsert_key"] for r in labels.load(path)}) == 6


def test_stored_decisions_include_llm_and_report_by_method(conn):
    role_family.classify_all(conn, fallback=lambda title, jd: "backend")   # stands in for the LLM
    rows = [{"upsert_key": "key0", "title": "x", "family": "backend"},
            {"upsert_key": "key1", "title": "x", "family": "backend"},       # generic title, moved by the fallback
            {"upsert_key": "key2", "title": "x", "family": "data_science"},  # the rule says data_engineering
            {"upsert_key": "gone", "title": "x", "family": "backend"}]       # no longer in the database
    rep = ev.score(ev.predictions(rows, conn))
    assert (rep.n, rep.correct) == (3, 2)
    assert rep.by_method == {"title_rule": (1, 2), "llm": (1, 1)}
    assert "by how the decision was made" in ev.format_report(rep, source="stored")
