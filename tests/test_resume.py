"""The resume reader: sections, entries, evidence scores, and what it says about a resume
it cannot read.
Every resume here is made up; no real person's resume is in the repo."""

from __future__ import annotations

from pathlib import Path

import pytest

from tools import resume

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
    the database, never sent to an API. The module must not grow a way to do any of that."""
    source = Path(resume.__file__).read_text()
    for banned in ("import logging", "from tools import db", "sqlite3", ".write_text(", ".write(", "print(text",
                   "anthropic", "httpx", "requests"):
        assert banned not in source, f"tools/resume.py contains {banned!r}"


# ----- resumes the rules cannot read: say so, and say what to change -----

def test_a_standard_resume_has_no_problems():
    assert resume.analyze(JORDAN).problems == []


def test_unrecognised_headings_are_reported_not_guessed():
    a = resume.analyze(SAM)                       # "WHERE I'VE WORKED", "THINGS I'VE BUILT", ...
    assert a.sections == {"other": 0}
    assert a.evidence["Java"].score == 0.2        # found, but nothing says where it was used
    assert [p.code for p in a.problems] == ["headings"]
    message = a.problems[0].message
    assert "Experience, Projects, Education and Skills" in message and "found: none" in message
    assert "Could not read this well" in resume.format_analysis(a)


def test_fixing_the_headings_fixes_the_reading():
    fixed = (SAM.replace("WHERE I'VE WORKED", "EXPERIENCE").replace("THINGS I'VE BUILT", "PROJECTS")
                .replace("WHAT I KNOW", "SKILLS").replace("SCHOOL", "EDUCATION"))
    a = resume.analyze(fixed)
    assert a.problems == []
    assert a.sections == {"other": 0, "experience": 1, "projects": 2, "skills": 0, "education": 0}
    assert a.evidence["Java"].score == 1.0 and a.evidence["Java"].why == "1 job, skills list"
    assert a.evidence["Kotlin"].score == 0.6 and a.evidence["SQL"].score == 0.2


def test_text_that_did_not_copy_is_reported():
    assert [p.code for p in resume.analyze("Jordan Lee\njordan@example.com\n").problems] == ["too_short"]
    assert [p.code for p in resume.analyze("").problems] == ["too_short"]


def test_experience_without_dates_is_reported():
    text = """Pat Doe

EXPERIENCE
Acme — Software Intern
• Built a REST API in Python
• Wrote the tests
Beta Corp — QA Intern
• Wrote Selenium tests

EDUCATION
Example University, BSc Computer Science

SKILLS
Python, Java, SQL, Git
"""
    a = resume.analyze(text)
    assert [p.code for p in a.problems] == ["no_dates"]
    assert a.sections["experience"] == 2          # the bullets still separate the two jobs


def test_a_wall_of_text_is_reported_as_one_entry():
    lines = "\n".join(f"Worked on the {name} service in Python and Java" for name in "abcdefghijklm")
    a = resume.analyze(f"EXPERIENCE\nAcme, Intern, May 2026 – Aug 2026\n{lines}\n\nSKILLS\nPython\n")
    assert [p.code for p in a.problems] == ["one_block_experience"]
