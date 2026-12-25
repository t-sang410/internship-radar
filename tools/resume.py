"""Read a resume: split it into sections, find skills, and score the evidence for each.

    python -m tools.resume my_resume.txt        # or "-" to read from standard input

Three steps, all on plain text:

  1. Sections. A short line made only of heading words ("Work Experience", "Technical
     Skills:") starts a section: experience, projects, education, skills, certifications,
     activities, or other. Lines before the first heading are "other" (name, contact).
  2. Entries. Inside experience, projects and activities, each job or project is one
     entry: a heading line (title, company, dates) followed by its bullet points.
  3. Evidence. Each skill from config/keywords.yaml (the same vocabulary the postings
     use) gets a score from 0 to 1 by where it appears and in how many jobs and projects.
     The weights are in config/scoring.yaml.

The resume is handled in memory only. This module writes no file, no database row and no
log line, and nothing here should start to: a resume is someone's personal data. It is
also never sent anywhere: there is no LLM step.

A resume the rules cannot read (no recognisable headings, no dates) is not guessed at.
`problems()` says what could not be read and what to change, because the resume parsers
employers use depend on the same cues: standard headings, and dates on each job.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
import yaml

from tools import skills

SCORING_PATH = Path(__file__).resolve().parent.parent / "config" / "scoring.yaml"

EXPERIENCE, PROJECTS, EDUCATION, SKILLS = "experience", "projects", "education", "skills"
CERTIFICATIONS, ACTIVITIES, OTHER = "certifications", "activities", "other"
SECTIONS = (EXPERIENCE, PROJECTS, EDUCATION, SKILLS, CERTIFICATIONS, ACTIVITIES, OTHER)
ENTRY_SECTIONS = (EXPERIENCE, PROJECTS, ACTIVITIES)     # sections made of separate jobs / projects
CORE_SECTIONS = (EXPERIENCE, PROJECTS, EDUCATION, SKILLS)


# ----- 1. sections -----

# Words that name a section. A heading is a short line made only of these and of QUALIFIERS.
_KEYWORDS = {
    ACTIVITIES: {"leadership", "volunteer", "volunteering", "extracurricular", "extracurriculars",
                 "activities", "involvement", "community", "clubs"},
    PROJECTS: {"project", "projects", "hackathon", "hackathons"},
    CERTIFICATIONS: {"certification", "certifications", "certificate", "certificates", "licenses", "licences"},
    EDUCATION: {"education", "coursework", "courses", "academics"},
    SKILLS: {"skills", "technologies", "competencies", "proficiencies", "toolkit", "tools", "languages",
             "stack", "frameworks"},
    EXPERIENCE: {"experience", "experiences", "employment", "internship", "internships", "work", "research",
                 "career", "positions"},
    OTHER: {"summary", "objective", "profile", "about", "awards", "honors", "honours", "publications",
            "interests", "references", "achievements", "contact", "hobbies"},
}
_QUALIFIERS = {"relevant", "professional", "technical", "selected", "additional", "other", "key", "related",
               "academic", "personal", "industry", "software", "engineering", "programming", "core",
               "notable", "recent", "side", "team", "and", "of", "history", "highlights", "background",
               "co-op", "coop", "me", "service", "certified"}
_SECTION_OF = {word: section for section, words in _KEYWORDS.items() for word in words}
# "Skills: Python, Java" on one line is a heading with its content. A sub-label such as
# "Languages: Python" or "Tools: Git" is not: it sits inside whatever section it is in.
_INLINE_OK = {"skills", "coursework", "courses", "certifications", "certificates", "education",
              "summary", "objective", "profile"}
MAX_HEADING_WORDS = 5


def heading_section(line: str) -> tuple[str, str] | None:
    """(section, text after the heading on the same line) if the line is a section heading."""
    if skills._BULLET.match(line):
        return None
    raw = line.strip().strip("#*_ ").strip()
    head, colon, rest = raw.partition(":")
    rest = rest.strip()
    if any(ch.isdigit() for ch in head):
        return None
    words = re.sub(r"[^a-z -]", " ", head.lower().replace("&", " and ").replace("/", " ")).split()
    if not words or len(words) > MAX_HEADING_WORDS:
        return None
    if not all(w in _SECTION_OF or w in _QUALIFIERS for w in words):
        return None
    hits = [_SECTION_OF[w] for w in words if w in _SECTION_OF]
    if not hits:
        return None
    if colon and rest and not any(w in _INLINE_OK for w in words):
        return None
    # "Project Experience" is projects and "Volunteer Experience" is activities: the more
    # specific word wins. Otherwise the first heading word decides.
    specific = [s for s in hits if s in (PROJECTS, ACTIVITIES)]
    return (specific[0] if specific else hits[0]), rest


# ----- 2. entries -----

_MONTH = (r"(jan(uary)?|feb(ruary)?|mar(ch)?|apr(il)?|may|june?|july?|aug(ust)?|sep(t(ember)?)?|"
          r"oct(ober)?|nov(ember)?|dec(ember)?)\.?")
_YEAR = r"(19|20)\d\d"
_DATE = re.compile(
    rf"\b{_MONTH}\s+{_YEAR}\b|\b(spring|summer|fall|autumn|winter)\s+{_YEAR}\b|"
    rf"\b{_YEAR}\s*[-–—]\s*({_YEAR}|present|current|now)\b|\b{_YEAR}\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Line:
    number: int            # 1-based line number in the text that was given
    text: str
    section: str
    entry: int | None      # which job or project this line belongs to; None outside those sections
    heading: bool = False  # a section heading (never searched for skills)


def _is_continuation(raw: str) -> bool:
    """A bullet that wrapped onto the next line: indented, or not starting with a capital."""
    stripped = raw.lstrip()
    return raw[:2].isspace() or raw.startswith("\t") or not stripped[:1].isupper()


def _entries(block: list[tuple[str, bool]]) -> list[int]:
    """Entry index for each line of one section. `block` is (raw line, blank line before it)."""
    bullets = [bool(skills._BULLET.match(raw)) for raw, _ in block]
    dated = [bool(_DATE.search(raw)) for raw, _ in block]
    out: list[int] = []
    entry = -1
    if any(bullets):
        # Heading lines (title, company, dates), then bullets. A new run of heading lines
        # is a new entry.
        prev = None
        for (raw, _), is_bullet, has_date in zip(block, bullets, dated):
            body = is_bullet or (prev == "body" and not has_date and _is_continuation(raw))
            if not body and prev != "head":
                entry += 1
            prev = "body" if body else "head"
            out.append(max(entry, 0))
        return out
    paragraphs = sum(1 for _, blank_before in block[1:] if blank_before)
    prev_started = False
    for i, ((raw, blank_before), has_date) in enumerate(zip(block, dated)):
        if paragraphs:
            starts = i == 0 or blank_before
        else:
            starts = i == 0 or (has_date and not prev_started)
        if starts:
            entry += 1
        prev_started = starts
        out.append(entry)
    return out


def parse(text: str) -> list[Line]:
    """The resume's non-empty lines, each with its section and entry."""
    raw_lines = text.splitlines()
    marks: list[tuple[int, str, str, bool]] = []     # (number, raw, section, is heading)
    section = OTHER
    for number, raw in enumerate(raw_lines, start=1):
        if not raw.strip():
            continue
        found = heading_section(raw)
        if found:
            section, rest = found
            marks.append((number, raw, section, True))
            if rest:        # "Skills: Python, Java": the content is its own line of that section
                marks.append((number, rest, section, False))
            continue
        marks.append((number, raw, section, False))

    blank_before = {n for n in range(2, len(raw_lines) + 1) if not raw_lines[n - 2].strip()}
    lines: list[Line] = []
    next_entry = 0
    i = 0
    while i < len(marks):
        j = i
        while j < len(marks) and marks[j][2] == marks[i][2] and not (j > i and marks[j][3]):
            j += 1
        block = marks[i:j]
        content = [m for m in block if not m[3]]
        ids: dict[int, int] = {}
        if block[0][2] in ENTRY_SECTIONS and content:
            local = _entries([(m[1], m[0] in blank_before) for m in content])
            ids = {idx: next_entry + e for idx, e in enumerate(local)}
            next_entry += max(local) + 1
        k = 0
        for number, raw, sec, is_heading in block:
            entry = None
            if not is_heading:
                entry = ids.get(k)
                k += 1
            lines.append(Line(number, raw.strip(), sec, entry, is_heading))
        i = j
    return lines


# ----- 3. evidence -----

@dataclass(frozen=True)
class Evidence:
    skill: str
    score: float                 # 0 to 1
    best: str                    # the strongest section the skill appears in
    jobs: int                    # how many experience entries use it
    projects: int                # how many project entries use it
    sections: tuple[str, ...]    # every section it appears in, strongest first

    @property
    def why(self) -> str:
        """A plain reason for the score: '2 jobs, 1 project, skills list'."""
        parts = []
        if self.jobs:
            parts.append(f"{self.jobs} job{'s' if self.jobs != 1 else ''}")
        if self.projects:
            parts.append(f"{self.projects} project{'s' if self.projects != 1 else ''}")
        names = {EDUCATION: "coursework", SKILLS: "skills list", CERTIFICATIONS: "certification",
                 ACTIVITIES: "activities", OTHER: "summary"}
        parts += [names[s] for s in self.sections if s in names]
        text = ", ".join(parts)
        return f"{text} only" if len(parts) == 1 and self.best not in (EXPERIENCE, PROJECTS) else text


# Contact details are not skills: "github.com/someone" does not show GitHub experience.
_LINK = re.compile(r"\S+@\S+|https?://\S+|\b[\w-]+(\.[\w-]+)*\.(com|io|dev|org|net|ca|me|app|ai|edu)\b(/\S*)?", re.I)


def _searchable(text: str) -> str:
    return _LINK.sub(" ", text)


@lru_cache(maxsize=4)
def load_scoring(path: str | None = None) -> dict:
    with Path(path or SCORING_PATH).open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)["evidence"]
    missing = set(SECTIONS) - set(cfg["base"])
    if missing:
        raise ValueError(f"scoring.yaml has no base weight for: {sorted(missing)}")
    return cfg


def mentions(lines: list[Line], vocabulary: tuple[skills.Skill, ...] | None = None) -> dict[str, set[str]]:
    """section -> the skills found in it."""
    vocabulary = vocabulary or skills.load_vocabulary()
    out: dict[str, set[str]] = {}
    for ln in lines:
        if ln.heading:
            continue
        text = _searchable(ln.text)
        for sk in vocabulary:
            if skills._count(sk, text):
                out.setdefault(ln.section, set()).add(sk.term)
    return out


def evidence(lines: list[Line], vocabulary: tuple[skills.Skill, ...] | None = None,
             scoring: dict | None = None) -> dict[str, Evidence]:
    """skill -> Evidence, for every skill the resume mentions."""
    vocabulary = vocabulary or skills.load_vocabulary()
    scoring = scoring or load_scoring()
    base = scoring["base"]
    found: dict[str, set[str]] = {}
    used_in: dict[str, dict[str, set[int]]] = {}
    for ln in lines:
        if ln.heading:
            continue
        text = _searchable(ln.text)
        for sk in vocabulary:
            if not skills._count(sk, text):
                continue
            found.setdefault(sk.term, set()).add(ln.section)
            if ln.entry is not None and ln.section in (EXPERIENCE, PROJECTS):
                used_in.setdefault(sk.term, {}).setdefault(ln.section, set()).add(ln.entry)
    out: dict[str, Evidence] = {}
    for term, sections in found.items():
        ordered = tuple(sorted(sections, key=lambda s: (-base[s], SECTIONS.index(s))))
        jobs = len(used_in.get(term, {}).get(EXPERIENCE, ()))
        projects = len(used_in.get(term, {}).get(PROJECTS, ()))
        score = base[ordered[0]] + scoring["extra_entry"] * max(0, jobs + projects - 1)
        out[term] = Evidence(term, round(min(scoring["cap"], score), 2), ordered[0], jobs, projects, ordered)
    return out


# ----- what could not be read -----

@dataclass(frozen=True)
class Problem:
    code: str         # stable id, for tests and a future front end
    message: str      # what to tell the person


MIN_LINES = 8          # fewer non-empty lines than this is not a whole resume
MIN_LINES_FOR_SECTIONS = 12


def problems(lines: list[Line]) -> list[Problem]:
    """Why this resume could not be read well, in plain words, with what to change.

    Nothing here is guessed at or patched over. The advice is the same a careful reader
    would give, and it matters beyond this tool: resume parsers used by employers also
    rely on standard headings and on dates to tell jobs apart."""
    out: list[Problem] = []
    content = [ln for ln in lines if not ln.heading]
    if len(content) < MIN_LINES:
        out.append(Problem("too_short",
                           "Very little text was read. If you pasted from a PDF, check that the text "
                           "copied: a resume saved as an image or built from text boxes often does not."))
        return out
    found = [s for s in CORE_SECTIONS if any(ln.heading and ln.section == s for ln in lines)]
    if len(content) >= MIN_LINES_FOR_SECTIONS and len(found) < 2:
        names = ", ".join(found) if found else "none"
        out.append(Problem("headings",
                           f"Section headings were not recognised (found: {names}). Put standard headings "
                           "on their own lines, such as Experience, Projects, Education and Skills. "
                           "Without them, every skill can only be counted as a claim, not as something "
                           "you used in a job or project."))
    for section, label in ((EXPERIENCE, "Experience"), (PROJECTS, "Projects")):
        body = [ln for ln in content if ln.section == section]
        if section == EXPERIENCE and body and not any(_DATE.search(ln.text) for ln in body):
            out.append(Problem("no_dates",
                               "No dates were found under Experience. Give each job a date range such as "
                               "May 2026 - Aug 2026: dates are how a reader, or a parser, tells one job "
                               "from the next and sees how recent it was."))
        entries = {ln.entry for ln in body}
        if len(body) >= 12 and len(entries) == 1:
            out.append(Problem(f"one_block_{section}",
                               f"Everything under {label} was read as a single entry. Start each one with "
                               "its own title line and put what you did in bullet points below it."))
    return out


@dataclass(frozen=True)
class Analysis:
    lines: list[Line]
    evidence: dict[str, Evidence]

    @property
    def problems(self) -> list[Problem]:
        return problems(self.lines)

    @property
    def sections(self) -> dict[str, int]:
        """section -> number of entries (0 for sections that are not made of entries)."""
        seen: dict[str, set[int]] = {}
        for ln in self.lines:
            entries = seen.setdefault(ln.section, set())
            if ln.entry is not None:
                entries.add(ln.entry)
        return {section: len(entries) for section, entries in seen.items()}


def analyze(text: str) -> Analysis:
    lines = parse(text)
    return Analysis(lines, evidence(lines))


def format_analysis(a: Analysis, *, include_domain: bool = False) -> str:
    kinds = skills.skill_kinds()
    parts = [f"{s} ({n} entr{'y' if n == 1 else 'ies'})" if s in ENTRY_SECTIONS else s
             for s, n in a.sections.items()]
    out = ["Sections found: " + ", ".join(parts)]
    for problem in a.problems:
        out += ["", "Could not read this well: " + problem.message]
    out += ["", f"  {'skill':<26}{'evidence':>9}   why"]
    ranked = sorted(a.evidence.values(), key=lambda e: (-e.score, e.skill.lower()))
    for e in ranked:
        if include_domain or kinds.get(e.skill, "skill") == "skill":
            out.append(f"  {e.skill:<26}{e.score:>9.2f}   {e.why}")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Sections, skills and evidence scores for one resume (text)")
    p.add_argument("path", help="a text file, or - for standard input")
    p.add_argument("--all-terms", action="store_true", help="include broad domain terms such as Backend and Cloud")
    a = p.parse_args(argv)
    text = sys.stdin.read() if a.path == "-" else Path(a.path).read_text(encoding="utf-8")
    print(format_analysis(analyze(text), include_domain=a.all_terms))
    return 0


if __name__ == "__main__":
    sys.exit(main())
