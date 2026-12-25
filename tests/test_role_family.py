"""Role-family classifier: title rules, the fallback hook, and the cached LLM wrapper.
No network: the LLM client is a fake object."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from tools import db, llm_family, role_family

REAL_JD = "We are hiring an intern to work on our product. " * 20


@pytest.mark.parametrize("title, family", [
    ("Full Stack Developer Co-op", "full_stack"),
    ("Software Engineer Intern - Fullstack", "full_stack"),
    ("Software Engineer Intern (Backend)", "backend"),
    ("Back-End Developer Intern", "backend"),
    ("Front-End Software Engineering Intern", "frontend"),
    ("Web Developer Co-op", "frontend"),
    ("Software Engineering Intern, iOS (Summer 2027)", "mobile"),
    ("Android Platform Software Engineer Intern", "mobile"),
    ("Data Scientist Intern", "data_science"),
    ("Business Intelligence Co-op", "data_science"),
    ("Wealth Management Data Analyst Intern", "data_science"),
    ("Machine Learning Engineer Intern", "ml_ai"),
    ("AI Engineer Intern", "ml_ai"),
    ("Data Science & Machine Learning Intern", "ml_ai"),          # ML rule comes first
    ("Software Engineer Intern, ML Infrastructure", "ml_ai"),
    ("Data Engineer Intern", "data_engineering"),
    ("Analytics Engineer Co-op", "data_engineering"),             # not data science
    ("Data Platform Engineer Intern", "data_engineering"),
    ("Software Engineer in Test Intern", "qa_test"),
    ("QA Automation Co-op", "qa_test"),
    ("SDET Intern", "qa_test"),
    ("Site Reliability Engineering Intern", "devops_cloud"),
    ("Cloud Software Engineer Intern", "devops_cloud"),
    ("DevOps Co-op", "devops_cloud"),
    ("Embedded Software Engineer Intern", "embedded"),            # not general_swe
    ("Firmware Test Engineer Intern", "embedded"),                # not QA
    ("Software Engineer Intern", "general_swe"),
    ("Software Developer Co-op (Winter 2027)", "general_swe"),
    ("Software Engineer, Internship - Data Connectors", "general_swe"),  # "data" alone is not data science
    ("Hardware Test Engineer Intern", "other"),                   # not QA
    ("ASIC Design Verification Intern", "other"),
    ("Electrical Engineer Intern", "other"),
    ("Cyber Security Intern", "other"),
    ("Product Management Intern", "other"),
    ("Quantitative Research Intern", "other"),
    ("Research Intern - High-Voltage Conditioning & Testing", "other"),
])
def test_title_rules(title, family):
    assert role_family.classify_title(title).family == family


def test_decision_records_how_it_was_made():
    d = role_family.classify_title("Embedded Software Engineer Intern")
    assert (d.method, d.rule) == ("title_rule", "embedded")
    d = role_family.classify_title("IT Intern")
    assert (d.family, d.method, d.rule) == ("other", "default", None)


def test_config_is_consistent():
    cfg = role_family.load_config()
    assert len(cfg["target"]) == 10
    assert set(cfg["target"]) < set(cfg["families"])
    assert {"general_swe", "other"} <= set(cfg["families"])


def test_fallback_only_for_generic_titles_with_real_text():
    seen = []

    def fb(title, jd):
        seen.append(title)
        return "backend"

    assert role_family.classify("Data Engineer Intern", REAL_JD, fallback=fb).family == "data_engineering"
    assert role_family.classify("Software Engineer Intern", "Terms: Summer 2027", fallback=fb).family == "general_swe"
    assert seen == []                                   # a named specialty, and a stub: never asked
    d = role_family.classify("Software Engineer Intern", REAL_JD, fallback=fb)
    assert (d.family, d.method) == ("backend", "llm") and seen == ["Software Engineer Intern"]


@pytest.mark.parametrize("answer", [None, "general_swe", "wizard"])
def test_fallback_answers_that_change_nothing(answer):
    d = role_family.classify("Software Engineer Intern", REAL_JD, fallback=lambda t, j: answer)
    assert (d.family, d.method) == ("general_swe", "title_rule")


# ----- database -----


@pytest.fixture
def conn(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    c = db.connect(p)
    yield c
    c.close()


def add_job(conn, key, title, jd=REAL_JD):
    from tools.normalize import jd_hash
    conn.execute(
        """INSERT INTO jobs (company, title, title_normalized, upsert_key, jd_text, jd_hash, source,
                             scraped_date, first_seen_date, last_seen_date)
           VALUES ('Acme', ?, 'x', ?, ?, ?, 'greenhouse', '2026-12-25', '2026-12-25', '2026-12-25')""",
        (title, key, jd, jd_hash(jd)))
    conn.commit()


def test_classify_all_is_repeatable(conn):
    add_job(conn, "a", "Data Engineer Intern")
    add_job(conn, "b", "Software Engineer Intern")
    first = role_family.classify_all(conn)
    assert first == {"data_engineering": 1, "general_swe": 1}
    assert role_family.classify_all(conn) == first
    rows = conn.execute("SELECT role_family, family_method FROM posting_facts ORDER BY job_id").fetchall()
    assert [tuple(r) for r in rows] == [("data_engineering", "title_rule"), ("general_swe", "title_rule")]


# ----- the LLM wrapper, with a fake client -----


class FakeClient:
    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = []
        self.messages = self

    def create(self, **kw):
        self.requests.append(kw)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, SimpleNamespace):
            return answer
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=json.dumps({"family": answer}))])


def test_llm_request_shape_and_cache(conn):
    client = FakeClient(["backend"])
    fb = llm_family.LlmFallback(conn, client)
    assert fb("Software Engineer Intern", REAL_JD) == "backend"
    assert fb("Software Engineer Intern", REAL_JD + "  ") == "backend"   # same text, whitespace aside: cached
    assert len(client.requests) == 1 and fb.summary()["llm_cache_hits"] == 1

    req = client.requests[0]
    assert req["model"] == "claude-haiku-5-5"
    schema = req["output_config"]["format"]["schema"]
    assert set(schema["properties"]["family"]["enum"]) == set(role_family.families())
    assert "Software Engineer Intern" in req["messages"][0]["content"]
    for fid in role_family.families():
        assert fid in req["system"]

    # A new wrapper on the same database still finds the cached answer.
    again = llm_family.LlmFallback(conn, FakeClient([]))
    assert again("Software Engineer Intern", REAL_JD) == "backend"


def test_llm_call_cap(conn):
    client = FakeClient(["backend", "frontend"])
    fb = llm_family.LlmFallback(conn, client, max_calls=1)
    assert fb("Software Engineer Intern", REAL_JD) == "backend"
    assert fb("Software Engineer Intern", REAL_JD + " different posting") is None
    assert len(client.requests) == 1 and fb.summary()["llm_skipped_cap"] == 1


def test_llm_failures_are_not_cached(conn):
    refusal = SimpleNamespace(stop_reason="refusal", content=[])
    garbled = SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="not json")])
    fb = llm_family.LlmFallback(conn, FakeClient([RuntimeError("network"), refusal, garbled, "mobile"]))
    assert [fb("Software Engineer Intern", REAL_JD) for _ in range(4)] == [None, None, None, "mobile"]
    assert fb.summary()["llm_failed"] == 3
    assert conn.execute("SELECT COUNT(*) FROM llm_family_cache").fetchone()[0] == 1


def test_cached_answers_are_used_without_a_client_or_new_calls(conn):
    """A plain `analyze` must not undo an `analyze --llm`: it reuses the cache, asks nothing."""
    paid = llm_family.LlmFallback(conn, FakeClient(["backend"]))
    assert paid("Software Engineer Intern", REAL_JD) == "backend"
    conn.commit()

    free = llm_family.LlmFallback(conn, max_calls=0)          # no client given, none made
    assert free("Software Engineer Intern", REAL_JD) == "backend"
    assert free("Software Engineer Intern", REAL_JD + " More text never seen before.") is None
    assert free._client is None
    assert free.summary() == {"llm_calls": 0, "llm_cache_hits": 1, "llm_skipped_cap": 1, "llm_failed": 0}


def test_classify_all_with_llm(conn):
    add_job(conn, "a", "Software Engineer Intern")
    fb = llm_family.LlmFallback(conn, FakeClient(["full_stack"]))
    assert role_family.classify_all(conn, fallback=fb) == {"full_stack": 1}
    row = conn.execute("SELECT role_family, family_method, family_rule FROM posting_facts").fetchone()
    assert tuple(row) == ("full_stack", "llm", "generic_software")
