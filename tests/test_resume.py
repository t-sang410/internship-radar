"""The resume reader: sections, entries (title, employer, dates), evidence scores, and
what it says about a resume it cannot read.
Every resume here is made up; no real person's resume is in the repo."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from tools import resume

FIX = Path(__file__).resolve().parent / "fixtures" / "resumes"
JORDAN = (FIX / "jordan.txt").read_text()
SAM = (FIX / "sam_no_headings.txt").read_text()
TODAY = date(2026, 12, 15)      # lengths and recency are measured against a fixed day
NOW = (2026, 12)


def read(text):
    return resume.analyze(text, today=TODAY)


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
    a = read(JORDAN)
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
    a = read(text)
    assert a.sections["experience"] == 2
    assert a.evidence["Python"].jobs == 1 and a.evidence["Java"].jobs == 1


def test_entries_without_bullets_split_on_blank_lines_or_dates():
    paragraphs = """PROJECTS
Trail Map: a React app that shows trail conditions.

Course Planner: a Python scheduler backed by SQLite.
"""
    assert read(paragraphs).sections["projects"] == 2
    dated = """EXPERIENCE
Acme, Software Intern, May 2026 – Aug 2026
Built a REST API in Python.
Beta Corp, QA Intern, Jan 2026 – Apr 2026
Wrote Selenium tests.
"""
    a = read(dated)
    assert a.sections["experience"] == 2 and a.evidence["Selenium"].jobs == 1


# ----- evidence -----

def test_evidence_follows_where_a_skill_appears():
    ev = read(JORDAN).evidence
    assert (ev["Python"].score, ev["Python"].jobs, ev["Python"].projects) == (1.0, 2, 1)   # strong
    assert ev["Python"].why == "2 jobs (8 months), 1 project, activities, skills list"
    assert (ev["PostgreSQL"].score, ev["PostgreSQL"].why) == (0.78, "1 job (4 months), skills list")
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
    ("EXPERIENCE\nAcme — Intern  May 2026 – Aug 2026\n• Used React\n\n" + _projects("React"), 0.93),
    ("TECHNICAL SKILLS\nReact, Vue", 0.2),
    ("Summary\nFront-end developer who likes React", 0.2),
])
def test_evidence_scores(text, score):
    assert read(text).evidence["React"].score == score


def test_weights_come_from_the_config_file():
    scoring = resume.load_scoring()
    assert set(resume.SECTIONS) <= set(scoring["base"])
    assert scoring["base"]["experience"] > scoring["base"]["projects"] > scoring["base"]["education"] > scoring["base"]["skills"]
    custom = {"base": {**scoring["base"], "skills": 0.5}, "extra_entry": 0.15, "cap": 1.0}
    lines = resume.parse("TECHNICAL SKILLS\nDocker")
    assert resume.evidence(lines, scoring=custom)["Docker"].score == 0.5


def test_contact_links_are_not_skills():
    text = "Jordan Lee\ngithub.com/jordan-example | linkedin.com/in/jordan | jordan@python-fans.example.com\n"
    assert read(text).evidence == {}


def test_short_language_names_need_company_on_the_line():
    """Same rule as for postings: Go, R and C only count next to another language."""
    ev = read("TECHNICAL SKILLS\nLanguages: Python, Go, C, R\n\nSummary\nReady to go on day one").evidence
    assert {"Go", "C", "R", "Python"} <= set(ev)
    assert "Go" not in read("Summary\nReady to go on day one").evidence


def test_the_reader_keeps_nothing():
    """A resume is personal data: read in memory, never logged, never written, never put in
    the database, never sent to an API. The module must not grow a way to do any of that."""
    source = Path(resume.__file__).read_text()
    for banned in ("import logging", "from tools import db", "sqlite3", ".write_text(", ".write(", "print(text",
                   "anthropic", "httpx", "requests"):
        assert banned not in source, f"tools/resume.py contains {banned!r}"


# ----- resumes the rules cannot read: say so, and say what to change -----

def test_a_standard_resume_has_no_problems():
    assert read(JORDAN).problems == []


def test_unrecognised_headings_are_reported_not_guessed():
    a = read(SAM)                       # "WHERE I'VE WORKED", "THINGS I'VE BUILT", ...
    assert a.sections == {"other": 0}
    assert a.evidence["Java"].score == 0.2        # found, but nothing says where it was used
    assert [p.code for p in a.problems] == ["headings"]
    message = a.problems[0].message
    assert "Experience, Projects, Education and Skills" in message and "found: none" in message
    assert "Could not read this well" in resume.format_analysis(a)


def test_fixing_the_headings_fixes_the_reading():
    fixed = (SAM.replace("WHERE I'VE WORKED", "EXPERIENCE").replace("THINGS I'VE BUILT", "PROJECTS")
                .replace("WHAT I KNOW", "SKILLS").replace("SCHOOL", "EDUCATION"))
    a = read(fixed)
    assert a.problems == []
    assert a.sections == {"other": 0, "experience": 1, "projects": 2, "skills": 0, "education": 0}
    assert a.evidence["Java"].score == 0.78 and a.evidence["Java"].why == "1 job (4 months), skills list"
    assert a.evidence["Kotlin"].score == 0.6 and a.evidence["SQL"].score == 0.2


def test_text_that_did_not_copy_is_reported():
    assert [p.code for p in read("Jordan Lee\njordan@example.com\n").problems] == ["too_short"]
    assert [p.code for p in read("").problems] == ["too_short"]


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
    a = read(text)
    assert [p.code for p in a.problems] == ["no_dates"]
    assert "No dates were found under Experience" in a.problems[0].message
    assert a.sections["experience"] == 2          # the bullets still separate the two jobs
    assert a.evidence["Python"].score == 0.7 and a.evidence["Python"].why == "1 job (no dates), skills list"
    one_dated = read(text.replace("Acme — Software Intern", "Acme — Software Intern   May 2026 – Aug 2026"))
    assert "1 of 2 jobs have no dates" in one_dated.problems[0].message


def test_years_without_months_are_reported():
    text = """Pat Doe

EXPERIENCE
Acme — Software Intern                       2024 – 2026
• Built a REST API in Python
Beta Corp — QA Intern                        2023
• Wrote Selenium tests

EDUCATION
Example University, BSc Computer Science

SKILLS
Python, Java, SQL, Git
More: Linux, Docker
"""
    a = read(text)
    assert [p.code for p in a.problems] == ["no_months"]
    assert "2 of 2 jobs" in a.problems[0].message
    acme, beta = a.jobs
    assert (acme.start, acme.end, acme.months, acme.precise) == ((2024, 1), (2026, 12), 24, False)
    assert (beta.months, beta.precise, beta.when) == (None, False, "2023")
    assert a.evidence["Python"].months == 24 and a.evidence["Selenium"].months is None


def test_a_wall_of_text_is_reported_as_one_entry():
    lines = "\n".join(f"Worked on the {name} service in Python and Java" for name in "abcdefghijklm")
    a = read(f"EXPERIENCE\nAcme, Intern, May 2026 – Aug 2026\n{lines}\n\nSKILLS\nPython\n")
    assert [p.code for p in a.problems] == ["one_block_experience"]


# ----- what a heading says: dates, job title, employer -----

@pytest.mark.parametrize("text, start, end, months", [
    ("May 2026 – Aug 2026", (2026, 5), (2026, 8), 4),
    ("May 2026 - August 2026", (2026, 5), (2026, 8), 4),
    ("Sept. 2025 to Dec. 2025", (2025, 9), (2025, 12), 4),
    ("May – Aug 2026", (2026, 5), (2026, 8), 4),                # the first month takes the year after it
    ("Nov – Feb 2026", (2025, 11), (2026, 2), 4),               # ... or the year before, across new year
    ("05/2026 – 08/2026", (2026, 5), (2026, 8), 4),
    ("2026-01 - 2026-04", (2026, 1), (2026, 4), 4),
    ("Summer 2026", (2026, 5), (2026, 8), 4),                   # a term is four months
    ("Fall 2025 – Winter 2026", (2025, 9), (2026, 4), 8),
    ("June 2026", (2026, 6), (2026, 6), 1),
    ("Sep 2025 – Present", (2025, 9), NOW, 16),                 # counted up to today
    ("Sep 2026 – Apr 2027", (2026, 9), (2027, 4), 4),           # a job still running: only what has happened
    ("2024 – 2026", (2024, 1), (2026, 12), 24),                 # years only: a rough length
    ("2025", (2025, 1), (2025, 12), None),                      # a single year has no length
    ("Jan 2027 – Apr 2027", (2027, 1), (2027, 4), None),        # has not started
])
def test_date_ranges(text, start, end, months):
    found = resume.read_dates(f"Acme — Intern    {text}", NOW)
    assert found[:2] == (start, end) and found[3] == months


@pytest.mark.parametrize("text", [
    "Acme — Software Intern",
    "Cut the slowest query from 4 s to 300 ms",
    "Marketing team, Decision Sciences",                        # "Mar" and "Dec" are not months here
    "Aug 2026 – May 2026",                                      # ends before it starts: not believed
])
def test_lines_without_a_date(text):
    assert resume.read_dates(text, NOW) is None


@pytest.mark.parametrize("heading, title, employer", [
    (["Northwind Robotics — Software Engineering Intern      May 2026 – Aug 2026"],
     "Software Engineering Intern", "Northwind Robotics"),
    (["Software Engineering Intern, Northwind Robotics, Vancouver, BC   May 2026 – Aug 2026"],
     "Software Engineering Intern", "Northwind Robotics"),
    (["Software Developer Co-op at Maple Ledger | Toronto, ON | Jan 2026 - Apr 2026"],
     "Software Developer Co-op", "Maple Ledger"),
    (["Maple Ledger                                      Toronto, ON",
      "Backend Developer Intern                          Jan 2026 – Apr 2026"],
     "Backend Developer Intern", "Maple Ledger"),               # company and title on separate lines
    (["Student Union Tech Team — Web Developer (Remote)  2025 – 2026"],
     "Web Developer", "Student Union Tech Team"),               # the part that ends with a title noun wins
    (["Acme Corp — Software Engineer II                  May 2026 – Aug 2026"],
     "Software Engineer II", "Acme Corp"),
    (["Acme Corp                                         May 2026 – Aug 2026"], None, "Acme Corp"),
])
def test_title_and_employer(heading, title, employer):
    text = "EXPERIENCE\n" + "\n".join(heading) + "\n• Built a REST API in Python\n"
    (job,) = read(text).jobs
    assert (job.title, job.employer) == (title, employer)


def test_entries_of_a_standard_resume():
    a = read(JORDAN)
    assert [(e.section, e.title, e.employer, e.when) for e in a.entries] == [
        ("experience", "Software Engineering Intern", "Northwind Robotics", "May 2026 to Aug 2026 (4 months)"),
        ("experience", "Research Assistant", "Example University Robotics Lab", "Jan 2026 to Apr 2026 (4 months)"),
        ("projects", "Trail Conditions Map", None, "2026"),
        ("projects", "Course Planner", None, "2025"),
        ("activities", "Workshop Lead", "Example Coding Club", "Sep 2025 to Present (16 months)"),
    ]
    text = resume.format_analysis(a)
    assert "Software Engineering Intern at Northwind Robotics: May 2026 to Aug 2026 (4 months)" in text


# ----- months of use and last used -----

def test_months_of_use_and_last_used():
    ev = read(JORDAN).evidence
    assert (ev["Python"].months, ev["Python"].last_used) == (8, NOW)        # two jobs; the club is still running
    assert (ev["PyTorch"].months, ev["PyTorch"].last_used_text) == (4, "Apr 2026")
    assert (ev["React"].months, ev["React"].last_used) == (None, NOW)       # a project: dated, but no job months
    assert ev["SQLite"].last_used == (2025, 12)                             # a project dated "2025"
    assert (ev["Docker"].months, ev["Docker"].last_used) == (None, None)    # a skills list has no dates


def test_jobs_in_the_same_months_count_once():
    text = """EXPERIENCE
Acme — Software Intern                       May 2026 – Aug 2026
• Wrote Python services
Beta Corp — Part-time Developer              Jul 2026 – Oct 2026
• Wrote Python scripts
"""
    ev = read(text).evidence["Python"]
    assert (ev.jobs, ev.months) == (2, 6)                   # May to October, not 4 + 4


def _job(dates):
    return f"EXPERIENCE\nAcme — Software Intern    {dates}\n• Used React\n"


@pytest.mark.parametrize("dates, score", [
    ("Aug 2026", 0.7),                                      # one month: the floor
    ("May 2026 – Aug 2026", 0.78),                          # a four-month internship
    ("Jan 2026 – Aug 2026", 0.89),
    ("Jan 2026 – Dec 2026", 1.0),                           # a year counts in full
    ("Jan 2025 – Dec 2026", 1.0),
    ("", 0.7),                                              # no dates: nothing says it was longer
    ("May 2024 – Dec 2024", 0.89),                          # ended 24 months ago: not reduced
    ("May 2024 – Aug 2024", 0.75),                          # 28 months ago: 0.78 x 0.96
    ("May 2022 – Aug 2022", 0.55),                          # 52 months ago: 0.78 x 0.71
    ("May 2019 – Aug 2019", 0.39),                          # more than six years ago: 0.78 x 0.5
])
def test_length_and_recency(dates, score):
    assert read(_job(dates)).evidence["React"].score == score


def test_an_old_project_counts_less_and_an_undated_claim_is_not_reduced():
    old = read("PROJECTS\nTrail Map | React    2019\n• Built it\n\nSKILLS\nVue\n").evidence
    assert old["React"].score == 0.3                        # 0.6 x 0.5
    assert old["Vue"].score == 0.2


def test_length_and_recency_are_optional_in_the_config():
    base = {"base": resume.load_scoring()["base"], "extra_entry": 0.15, "cap": 1.0}
    lines = resume.parse(_job("May 2019 – Aug 2019"))
    assert resume.evidence(lines, scoring=base, today=TODAY)["React"].score == 1.0
    cfg = resume.load_scoring()
    assert 0 < cfg["duration"]["floor"] < 1 and 0 < cfg["recency"]["floor"] < 1
