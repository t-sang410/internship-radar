"""The resume reader: sections, entries, evidence scores, and the optional section fallback.
Every resume here is made up; no real person's resume is in the repo."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import llm_sections, resume

FIX = Path(__file__).resolve().parent / "fixtures" / "resumes"
JORDAN = (FIX / "jordan.txt").read_text()
SAM = (FIX / "sam_no_headings.txt").read_text()


# ----- section headings -----

@pytest.mark.parametrize("line, section, rest", [
    ("EXPERIENCE", "experience", ""),
    ("Work Experience", "experience", ""),
    ("Professional Experience:", "experience", ""),
    ("Research Experience", "experience", ""),
    ("## Projects", "projects", ""),
    ("Project Experience", "projects", ""),                 # the specific word wins
    ("Volunteer Experience", "activities", ""),
    ("LEADERSHIP & ACTIVITIES", "activities", ""),
    ("Education", "education", ""),
    ("Education and Certifications", "education", ""),      # otherwise the first heading word decides
    ("Technical Skills", "skills", ""),
    ("Skills: Python, Java, SQL", "skills", "Python, Java, SQL"),
    ("Relevant Coursework: Data Structures, Algorithms", "education", "Data Structures, Algorithms"),
    ("Certifications", "certifications", ""),
    ("Summary", "other", ""),
])
def test_heading_lines(line, section, rest):
    assert resume.heading_section(line) == (section, rest)


@pytest.mark.parametrize("line", [
    "Languages: Python, Java, TypeScript",                  # a sub-label inside a section, not a new one
    "Tools: Git, Docker",
    "• Experience with Python and SQL",                     # a bullet is never a heading
    "Experience building REST APIs in Python",
    "Northwind Robotics — Software Engineering Intern",
    "Projects 2025",                                        # headings carry no numbers
    "Led the projects team through two launches and a migration",
    "Jordan Lee",
])
def test_lines_that_are_not_headings(line):
    assert resume.heading_section(line) is None


def test_sections_and_entries_of_a_standard_resume():
    a = resume.analyze(JORDAN)
    assert a.sections == {"other": 0, "education": 0, "skills": 0, "experience": 2, "projects": 2,
                          "activities": 1, "certifications": 0}
    by_number = {ln.number: ln for ln in a.lines if not ln.heading}
    assert by_number[1].section == "other" and by_number[1].entry is None          # the name
    assert by_number[14].section == "experience" and by_number[14].entry == by_number[13].entry
    assert by_number[18].entry != by_number[13].entry                              # the second job
    assert by_number[27].section == "projects" and by_number[27].entry != by_number[23].entry
    assert [ln.text for ln in a.lines if ln.heading][:2] == [
        "EDUCATION", "Relevant Coursework: Data Structures, Algorithms, Databases (SQL), Operating Systems (C), Machine Learning"]


def test_a_wrapped_bullet_does_not_start_a_new_job():
    text = """EXPERIENCE
Acme — Intern                                May 2026 – Aug 2026
• Built a REST API in Python that served
  ten thousand requests a day
• Wrote the load tests and
tuned the connection pool
Beta Corp — Intern                           Jan 2026 – Apr 2026
• Maintained a Java service
"""
    a = resume.analyze(text)
    assert a.sections["experience"] == 2
    assert a.evidence["Python"].jobs == 1 and a.evidence["Java"].jobs == 1


def test_entries_without_bullets_split_on_blank_lines_or_dates():
    paragraphs = """PROJECTS
Trail Map: a React app that shows trail conditions.

Course Planner: a Python scheduler backed by SQLite.
"""
    assert resume.analyze(paragraphs).sections["projects"] == 2
    dated = """EXPERIENCE
Acme, Software Intern, May 2026 – Aug 2026
Built a REST API in Python.
Beta Corp, QA Intern, Jan 2026 – Apr 2026
Wrote Selenium tests.
"""
    a = resume.analyze(dated)
    assert a.sections["experience"] == 2 and a.evidence["Selenium"].jobs == 1


# ----- evidence -----

def test_evidence_follows_where_a_skill_appears():
    ev = resume.analyze(JORDAN).evidence
    assert (ev["Python"].score, ev["Python"].jobs, ev["Python"].projects) == (1.0, 2, 1)   # strong
    assert ev["Python"].why == "2 jobs, 1 project, activities, skills list"
    assert (ev["React"].score, ev["React"].best) == (0.6, "projects")
    assert (ev["Docker"].score, ev["Docker"].why) == (0.2, "skills list only")              # weak: a claim
    assert (ev["Algorithms"].score, ev["Algorithms"].why) == (0.3, "coursework only")
    assert (ev["AWS"].score, ev["AWS"].why) == (0.3, "certification only")
    assert ev["SQL"].sections == ("projects", "education", "skills")                        # strongest first


def _projects(*stacks):
    return "PROJECTS\n" + "\n".join(f"Project {chr(65 + i)} | {stack}\n• Built it" for i, stack in enumerate(stacks))


@pytest.mark.parametrize("text, score", [
    (_projects("React"), 0.6),
    (_projects("React", "React"), 0.75),                    # + 0.15 for the second project
    (_projects("React", "React", "React"), 0.9),
    (_projects("React", "React", "React", "React", "React"), 1.0),      # capped
    ("EXPERIENCE\nAcme — Intern  May 2026 – Aug 2026\n• Used React\n\n" + _projects("React"), 1.0),
    ("TECHNICAL SKILLS\nReact, Vue", 0.2),
    ("Summary\nFront-end developer who likes React", 0.2),
])
def test_evidence_scores(text, score):
    assert resume.analyze(text).evidence["React"].score == score


def test_weights_come_from_the_config_file():
    scoring = resume.load_scoring()
    assert set(resume.SECTIONS) <= set(scoring["base"])
    assert scoring["base"]["experience"] > scoring["base"]["projects"] > scoring["base"]["education"] > scoring["base"]["skills"]
    custom = {"base": {**scoring["base"], "skills": 0.5}, "extra_entry": 0.15, "cap": 1.0}
    lines = resume.parse("TECHNICAL SKILLS\nDocker")
    assert resume.evidence(lines, scoring=custom)["Docker"].score == 0.5


def test_contact_links_are_not_skills():
    text = "Jordan Lee\ngithub.com/jordan-example | linkedin.com/in/jordan | jordan@python-fans.example.com\n"
    assert resume.analyze(text).evidence == {}


def test_short_language_names_need_company_on_the_line():
    """Same rule as for postings: Go, R and C only count next to another language."""
    ev = resume.analyze("TECHNICAL SKILLS\nLanguages: Python, Go, C, R\n\nSummary\nReady to go on day one").evidence
    assert {"Go", "C", "R", "Python"} <= set(ev)
    assert "Go" not in resume.analyze("Summary\nReady to go on day one").evidence


def test_the_reader_keeps_nothing():
    """A resume is personal data: read in memory, never logged, never written, never put in
    the database. These modules must not grow a way to do any of that."""
    root = Path(resume.__file__).resolve().parent
    for name in ("resume.py", "llm_sections.py"):
        source = (root / name).read_text()
        for banned in ("import logging", "from tools import db", "sqlite3", ".write_text(", ".write(", "print(text"):
            assert banned not in source, f"{name} contains {banned!r}"


# ----- the optional fallback for resumes without recognisable headings -----

SAM_BOUNDARIES = [(1, "other"), (4, "experience"), (9, "projects"), (16, "skills"), (19, "education")]


def test_fallback_is_asked_only_when_headings_are_missing():
    asked = []

    def fake(lines):
        asked.append(lines)
        return SAM_BOUNDARIES

    resume.analyze(JORDAN, fallback=fake)
    assert asked == []                                      # headings were found: nothing is sent
    a = resume.analyze(SAM, fallback=fake)
    assert len(asked) == 1 and asked[0][3] == "WHERE I'VE WORKED"
    assert a.sections == {"other": 0, "experience": 1, "projects": 2, "skills": 0, "education": 0}
    assert a.evidence["Java"].score == 1.0 and a.evidence["Java"].why == "1 job, skills list"
    assert a.evidence["Kotlin"].score == 0.6 and a.evidence["SQL"].score == 0.2


def test_without_a_fallback_an_odd_resume_still_gives_weak_evidence():
    a = resume.analyze(SAM)
    assert a.sections == {"other": 0}
    assert a.evidence["Java"].score == 0.2                  # found, but nothing says where it was used
    assert resume.analyze(SAM, fallback=lambda lines: None).sections == {"other": 0}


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
                               content=[SimpleNamespace(type="text", text=json.dumps(answer))])


def test_llm_fallback_request_hides_contact_details_and_returns_boundaries():
    answer = {"sections": [{"line": n, "section": s} for n, s in SAM_BOUNDARIES]}
    client = FakeClient([answer])
    fb = llm_sections.SectionFallback(client)
    assert fb(SAM.splitlines()) == SAM_BOUNDARIES
    req = client.requests[0]
    sent = req["messages"][0]["content"]
    assert "sam.rivera@example.com" not in sent and "416-555-0199" not in sent
    assert "2: Toronto, ON | [email] | [phone]" in sent and "4: WHERE I'VE WORKED" in sent
    assert req["model"] == "claude-haiku-5-5"
    schema = req["output_config"]["format"]["schema"]
    assert schema["properties"]["sections"]["items"]["properties"]["section"]["enum"] == list(resume.SECTIONS)


def test_llm_fallback_makes_no_client_until_it_is_called():
    assert llm_sections.SectionFallback()._client is None


@pytest.mark.parametrize("answer", [
    RuntimeError("network"),
    SimpleNamespace(stop_reason="refusal", content=[]),
    SimpleNamespace(stop_reason="end_turn", content=[SimpleNamespace(type="text", text="not json")]),
    {"sections": []},
    {"sections": [{"line": 4, "section": "experience"}, {"line": 2, "section": "skills"}]},   # out of order
    {"sections": [{"line": 999, "section": "experience"}]},                                    # past the end
    {"sections": [{"line": 1, "section": "hobbies"}]},                                         # not a section
])
def test_llm_fallback_throws_away_anything_but_a_clean_answer(answer):
    fb = llm_sections.SectionFallback(FakeClient([answer]))
    assert fb(SAM.splitlines()) is None
