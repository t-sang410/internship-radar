"""Skill extractor: vocabulary matching, the short-name traps, and section detection.

The trap lines are real posting sentences found while auditing the extractor against
fetched postings on 2026-12-25 (company names removed).
"""

from __future__ import annotations

import pytest

from tools import db, skills


def found(text: str) -> set[str]:
    return {m.skill for m in skills.extract(text)}


def sections(text: str) -> dict[str, str]:
    return {m.skill: m.section for m in skills.extract(text)}


# ----- vocabulary -----


def test_vocabulary_loads_and_names_are_unique():
    voc = skills.load_vocabulary()
    assert len(voc) > 100
    assert len({s.term for s in voc}) == len(voc)
    kinds = skills.skill_kinds()
    assert kinds["Python"] == "skill" and kinds["Backend"] == "domain" and kinds["Cloud"] == "domain"


@pytest.mark.parametrize("line, expected", [
    ("Proficiency in Python, Java, or C++", {"Python", "Java", "C++"}),
    ("Experience with JavaScript/TypeScript and Node.js", {"JavaScript", "TypeScript", "Node.js"}),
    ("Varying languages, including Java and Go for backend and Typescript for frontend",
     {"Java", "Go", "TypeScript", "Backend", "Frontend"}),
    ("Familiarity with CI/CD, Docker and Kubernetes (K8s)", {"CI/CD", "Docker", "Kubernetes"}),
    ("Build services on .NET and C#", {".NET", "C#"}),
    ("Postgres, Redis and AWS experience", {"PostgreSQL", "Redis", "AWS"}),
    ("We use React and React Native", {"React", "React Native"}),
    ("PyTorch or TensorFlow; scikit-learn; pandas", {"PyTorch", "TensorFlow", "scikit-learn", "pandas"}),
    ("Experience with Golang", {"Go"}),
])
def test_plain_matches(line, expected):
    assert found(line) == expected


@pytest.mark.parametrize("line, skill", [
    # Go
    ("Go home knowing that your work today is meaningful", "Go"),
    ("Take part in the Go/No-Go review before launch", "Go"),
    ("Own the go-to-market plan for Python tooling", "Go"),
    # R
    ("Hands-on experience with R/C and/or autonomous flight vehicles", "R"),
    ("Join the R&D group working on Python tooling", "R"),
    # C
    ("Costs must fall to stay on the 1.5°C pathway", "C"),
    ("(iii) Refugee under 8 U.S.C. § 1157", "C"),
    ("C’est pourquoi nous favorisons une culture ouverte", "C"),
    ("Project Intern (Shop - Platform Campaign C) - 2026 Start", "C"),
    ("We just closed our Series C and are hiring", "C"),
    # words that are also tools
    ("An inclusive culture where everyone can excel", "Excel"),
    ("Students who excel in this position enjoy maintaining tools", "Excel"),
    ("Social and networking events with company leaders", "Networking"),
    ("You react quickly to incidents", "React"),
    ("Ideas that spark innovation", "Spark"),
    ("Experience training transformers or diffusion models", "Hugging Face"),
    ("Use AI tools (e.g., GitHub Copilot, ChatGPT, Claude) to write code", "Anthropic API"),
    ("A swift and thorough review process", "Swift"),
    ("JavaScript developer wanted", "Java"),
])
def test_traps_do_not_match(line, skill):
    assert skill not in found(line)


@pytest.mark.parametrize("line, skill", [
    ("Strong programming skills in at least one of: Python, Go, or Java", "Go"),
    ("Develop features in C, C++, and Go to build the embedded software", "Go"),
    ("Proficiency in Python or Go and strong software development skills", "Go"),
    ("Visualizations using tools such as Python and/or R.", "R"),
    ("Experience with SQL, R; standard data science libraries (NumPy)", "R"),
    ("Strong scientific programming in Python, R or Matlab.", "R"),
    ("Solid C coding ability for embedded systems", "C"),
    ("Proficiency in a language such as Java, Rust, Scala, C++, or C", "C"),
    ("Strong programming fundamentals in C/C++", "C"),
    ("Experience with C programming required.", "C"),
    ("Proficiency in Microsoft Excel and Visio", "Excel"),
    ("Experience with compute, storage, networking and platform engineering", "Networking"),
    ("Knowledge of TCP/IP", "Networking"),
    ("Experience with Apache Spark or Flink", "Spark"),
    ("Projects using PyTorch or Hugging Face", "Hugging Face"),
])
def test_short_and_ambiguous_names_match_in_context(line, skill):
    assert skill in found(line)


# ----- sections -----

POSTING = """Terms: Summer 2027
Sponsorship (per Simplify): Other
Category: AI/ML/Data

Backend Developer Intern

About the role
You will build internal tools with our platform team.

What you'll do
- Ship features in Django
- Write unit tests

Requirements
- Strong Python and SQL
- Comfortable with Git
- Experience with Docker is a plus

Nice to have
- AWS
- Python packaging experience

Benefits
- Free lunch, and a culture where you can excel
"""


def test_sections_and_strongest_wins():
    s = sections(POSTING)
    assert s["Python"] == "required"          # also under nice-to-have: the strongest section is kept
    assert s["SQL"] == "required" and s["Git"] == "required"
    assert s["Docker"] == "nice"              # "is a plus" inside the requirements list
    assert s["AWS"] == "nice"
    assert s["Django"] == "other" and s["Unit testing"] == "other"
    assert "Excel" not in s


def test_list_header_lines_are_not_posting_text():
    # "Category: AI/ML/Data" is the GitHub list's label, not the employer's words.
    assert "Machine Learning" not in sections(POSTING)
    assert found("Category: AI/ML/Data") == set()
    assert found("We apply ML to logistics") == {"Machine Learning"}


def test_mentions_are_counted():
    m = {x.skill: x.mentions for x in skills.extract(POSTING)}
    assert m["Python"] == 2 and m["SQL"] == 1


@pytest.mark.parametrize("heading, section", [
    ("Requirements", "required"), ("Minimum Qualifications:", "required"), ("What you'll need", "required"),
    ("What We Require", "required"), ("Who you are", "required"), ("Basic Qualifications", "required"),
    ("**Required Skills**", "required"), ("What we’re looking for", "required"),
    ("Preferred Qualifications", "nice"), ("Nice to haves", "nice"), ("Bonus points", "nice"),
    ("Assets", "nice"), ("Preferred skills and experience", "nice"),
    ("Responsibilities", "other"), ("What you’ll do", "other"), ("About us", "other"), ("Benefits", "other"),
    ("Core Responsibilities", "other"), ("Life at Acme", "other"),
    ("Experience", "required"), ("Skills and Experience", "required"), ("Education & Experience", "required"),
])
def test_headings(heading, section):
    assert skills.heading_section(heading) == section


@pytest.mark.parametrize("line", [
    "Strong Python and SQL",                                    # a bullet, not a heading
    "Experience with Golang",                                   # starts like "Experience", still a bullet
    "- Experience with Docker is a plus",                       # says "plus", still a bullet
    "Skills in Python and SQL",
    "Python",                                                   # a one-word bullet must not reset the section
    "You will work with experienced engineers on real problems every single day.",
    "Requirements: Python and SQL",                             # content on the same line
    "",
])
def test_not_headings(line):
    assert skills.heading_section(line) is None


def test_one_line_requirement_label():
    assert sections("Required skills: Python, SQL")["Python"] == "required"
    assert sections("Preferred: experience with Kafka")["Kafka"] == "nice"


def test_one_word_bullets_keep_their_section():
    text = "Requirements\nPython\nReact\n\nNice to have\nKafka"
    assert sections(text) == {"Python": "required", "React": "required", "Kafka": "nice"}


# ----- database -----


def test_extract_all_skips_stubs_and_is_repeatable(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    conn = db.connect(p)
    long_jd = POSTING + ("We are a friendly team. " * 20)
    for key, jd in (("a", long_jd), ("b", "Terms: Summer 2027\nCategory: Software")):
        conn.execute(
            """INSERT INTO jobs (company, title, title_normalized, upsert_key, jd_text, source,
                                 scraped_date, first_seen_date, last_seen_date)
               VALUES ('Acme', 'Backend Developer Intern', 'x', ?, ?, 'simplify', 'd', 'd', 'd')""", (key, jd))
    first = skills.extract_all(conn)
    assert first["postings_with_text"] == 1
    rows = lambda: [tuple(r) for r in conn.execute("SELECT job_id, skill, section FROM posting_skills ORDER BY skill")]
    before = rows()
    assert ("Python" in {r[1] for r in before}) and len({r[0] for r in before}) == 1
    assert skills.extract_all(conn) == first and rows() == before
    conn.close()


# ----- company boilerplate -----

ABOUT = "Acme builds autonomy with computer vision, sensor fusion and networking technology for everyone."
SHARED_REQ = "Proficiency in at least one of Python, Java or C++ from coursework or projects"


def role(extra: str) -> str:
    return f"{ABOUT}\n\nThe role\n{extra}\n\nRequirements\n{SHARED_REQ}\n" + ("Join a friendly team. " * 20)


def test_boilerplate_needs_three_roles_and_half_the_company():
    texts = [role("Build Kafka pipelines"), role("Tune PostgreSQL"), role("Ship React screens")]
    assert skills.company_boilerplate(texts[:2]) == frozenset()
    found_lines = skills.company_boilerplate(texts)
    assert ABOUT in found_lines and SHARED_REQ in found_lines      # both repeat; extract() treats them differently
    assert "The role" not in found_lines                            # too short to be a paragraph
    others = [f"Posting number {i} says something else entirely. " * 5 for i in range(4)]
    assert skills.company_boilerplate(texts + others) == frozenset()   # 3 of 7 roles is under half


def test_about_paragraph_is_dropped_but_shared_requirements_stay():
    texts = [role("Build Kafka pipelines"), role("Tune PostgreSQL"), role("Ship React screens")]
    bp = skills.company_boilerplate(texts)
    plain = {m.skill for m in skills.extract(texts[0])}
    cleaned = {m.skill: m.section for m in skills.extract(texts[0], boilerplate=bp)}
    assert {"Computer Vision", "Networking"} <= plain
    assert "Computer Vision" not in cleaned and "Networking" not in cleaned
    assert cleaned["Kafka"] == "other"
    assert cleaned["Python"] == "required" and cleaned["Java"] == "required"   # repeated, but a requirement


def test_company_named_like_a_skill():
    line = "At Snowflake you will work on the Snowflake platform with Python."
    assert found(line) == {"Snowflake", "Python"}
    assert {m.skill for m in skills.extract(line, company="Snowflake Inc.")} == {"Python"}
    assert "Snowflake" in {m.skill for m in skills.extract(line, company="Acme")}


def test_extract_all_applies_boilerplate_per_company(tmp_path):
    p = tmp_path / "jobs.db"
    db.migrate(p)
    conn = db.connect(p)
    jobs = [("Acme", "Data Engineer Intern", role("Build Kafka pipelines")),
            ("Acme", "Database Intern", role("Tune PostgreSQL")),
            ("Acme", "Frontend Intern", role("Ship React screens")),
            ("Acme", "Frontend Intern (Toronto)", role("Ship React screens")),   # same role, second city
            ("Other Co", "Vision Intern", role("Detect things"))]                # one role: nothing is boilerplate
    for i, (company, title, jd) in enumerate(jobs):
        conn.execute(
            """INSERT INTO jobs (company, title, title_normalized, upsert_key, jd_text, source,
                                 scraped_date, first_seen_date, last_seen_date)
               VALUES (?, ?, 'x', ?, ?, 'greenhouse', 'd', 'd', 'd')""", (company, title, f"k{i}", jd))
    out = skills.extract_all(conn)
    assert out["postings_with_text"] == 5
    assert out["boilerplate_lines"] == 3   # the about line, the shared requirement, the closing padding
    cv = {r[0] for r in conn.execute(
        "SELECT j.company FROM posting_skills s JOIN jobs j ON j.id = s.job_id WHERE s.skill = 'Computer Vision'")}
    assert cv == {"Other Co"}
    conn.close()
