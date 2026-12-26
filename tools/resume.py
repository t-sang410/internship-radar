"""Read a resume: split it into sections, find skills, and score the evidence for each.

    python -m tools.resume my_resume.txt        # or "-" to read from standard input

Three steps, all on plain text:

  1. Sections. A short line made only of heading words ("Work Experience", "Technical
     Skills:") starts a section: experience, projects, education, skills, certifications,
     activities, or other. Lines before the first heading are "other" (name, contact).
  2. Entries. Inside experience, projects and activities, each job or project is one
     entry: a heading line (title, company, dates) followed by its bullet points. From
     the heading the reader takes the job title, the employer and the date range.
  3. Evidence. Each skill from config/keywords.yaml (the same vocabulary the postings
     use) gets a score from 0 to 1 by where it appears, in how many jobs and projects,
     for how many months at jobs, and how recently. The weights are in config/scoring.yaml.

Per skill this gives what commercial resume parsers document as their output: where the
skill was found, the months it was used, and when it was last used. The numbers that turn
those into one score are this project's own; no vendor publishes theirs.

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
from datetime import date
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


# ----- 2b. what each entry's heading says: dates, job title, employer -----

YM = tuple[int, int]        # (year, month)

_MONTH_NUMBER = {name: n for n, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_MONTH_TEXT = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
# A term is four months. "Spring" is January to April here (a US spring semester, SFU's
# spring term); some schools use it for May to August, which this gets wrong.
_SEASONS = {"winter": (1, 4), "spring": (1, 4), "summer": (5, 8), "fall": (9, 12), "autumn": (9, 12)}
_MON = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
        r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?")
_YR = r"(?:19|20)\d\d"
_PRESENT = r"(?:present|current|now|ongoing|today)"
_POINT = (rf"(?:{_MON},?\s+{_YR}|(?:spring|summer|fall|autumn|winter)\s+{_YR}|"
          rf"(?:0?[1-9]|1[0-2])/{_YR}|{_YR}[-/](?:0[1-9]|1[0-2])(?!\d)|{_YR})")
_RANGE = re.compile(rf"(?<![\w/])(?P<a>{_POINT}|{_MON})\s*(?:[-–—]+|\bto\b|\buntil\b|\bthrough\b)\s*"
                    rf"(?P<b>{_POINT}|{_PRESENT})(?![\w/])", re.IGNORECASE)
_SINGLE = re.compile(rf"(?<![\w/])(?P<a>{_POINT})(?![\w/])", re.IGNORECASE)


def _point(text: str) -> tuple[YM, YM, bool] | None:
    """(first month, last month, months were given) for one written date."""
    t = text.lower().strip()
    year = re.search(_YR, t)
    if not year:
        return None
    y = int(year.group())
    word = re.match(r"[a-z]+", t)
    if word and word.group() in _SEASONS:
        first, last = _SEASONS[word.group()]
        return (y, first), (y, last), True
    if word:
        m = _MONTH_NUMBER[word.group()[:3]]
        return (y, m), (y, m), True
    numeric = re.fullmatch(r"(\d{1,2})/\d{4}|\d{4}[-/](\d{2})", t)
    if numeric:
        m = int(numeric.group(1) or numeric.group(2))
        return (y, m), (y, m), True
    return (y, 1), (y, 12), False


def _count_months(start: YM, end: YM) -> int:
    return (end[0] - start[0]) * 12 + (end[1] - start[1]) + 1


def _ym_text(ym: YM) -> str:
    return f"{_MONTH_TEXT[ym[1] - 1]} {ym[0]}"


def read_dates(text: str, today: YM) -> tuple[YM, YM, bool, int | None, bool] | None:
    """(start, end, still current, months, precise) for the first date range in `text`,
    or for a single date if there is no range.

    `months` stops at `today`, so a job that runs "to Present" or ends next year counts
    only what has happened. `precise` is False when only years were given: "2024 - 2026"
    counts as 24 months, and a single year has no length at all (months is None)."""
    m = _RANGE.search(text)
    if m:
        current = bool(re.fullmatch(_PRESENT, m["b"], re.IGNORECASE))
        b = (today, today, True) if current else _point(m["b"])
        a = _point(m["a"])
        if a is None:                        # "May - Aug 2026": the first month has no year
            month = _MONTH_NUMBER[m["a"].lower()[:3]]
            y = b[0][0] if month <= b[0][1] else b[0][0] - 1      # "Nov - Feb 2026" starts in 2025
            a = ((y, month), (y, month), True)
        start, end, precise = a[0], b[1], a[2] and b[2]
        if end < start:
            return None
        if precise:
            months = _count_months(start, min(end, today)) if start <= today else None
        else:
            months = (end[0] - start[0]) * 12 or None
        return start, end, current, months, precise
    m = _SINGLE.search(text)
    if not m:
        return None
    start, end, precise = _point(m["a"])
    months = _count_months(start, min(end, today)) if precise and start <= today else None
    return start, end, False, months, precise


@dataclass(frozen=True)
class Entry:
    """One job, project or activity, as read from its heading lines."""
    index: int
    section: str
    title: str | None = None       # the job title; for a project, its name
    employer: str | None = None    # experience and activities only
    start: YM | None = None
    end: YM | None = None          # as written; may be in the future
    current: bool = False          # "to Present"
    months: int | None = None      # length up to today; None with no dates or only a single year
    precise: bool = False          # the dates give months, not only years

    @property
    def when(self) -> str:
        if self.start is None:
            return "no dates"
        if not self.precise:
            years = str(self.start[0]) if self.start[0] == self.end[0] else f"{self.start[0]} to {self.end[0]}"
            return years + (f" ({self.months} months, from years only)" if self.months else "")
        end = "Present" if self.current else _ym_text(self.end)
        span = _ym_text(self.start) if (self.start == self.end and not self.current) else f"{_ym_text(self.start)} to {end}"
        return span + (f" ({self.months} month{'s' if self.months != 1 else ''})" if self.months else "")


# The noun a job title is built around. A title usually ends with it ("Software Engineering
# Intern", "Research Assistant"), which is how a title is told from an employer.
_TITLE_WORDS = frozenset("""
    intern internship co-op coop engineer developer programmer analyst scientist researcher
    assistant associate lead manager consultant designer architect administrator tutor
    instructor mentor technician specialist fellow student director president coordinator
    founder co-founder captain member officer representative ambassador tester volunteer
    trainee apprentice supervisor clerk cashier barista receptionist lifeguard ta ra swe sde
    sdet marker grader organizer organiser editor writer advisor counsellor counselor
    executive chair treasurer secretary head
""".split())
_LEVELS = {"i", "ii", "iii", "iv", "jr", "sr"}
_REGIONS = frozenset("""
    AB BC MB NB NL NS NT NU ON PE QC SK YT
    AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ
    NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC
""".split())
_PLACE_WORDS = {"remote", "hybrid", "on-site", "onsite", "canada", "usa", "united states", "us", "u.s."}
_HEAD_SPLIT = re.compile(r"\s+[-–—]+\s+|[–—|•·]|\t|\s{2,}|\s+at\s+|\s+@\s+")
MAX_HEAD_LINES = 3


def _head_parts(head: list[str], *, split_colon: bool = False) -> list[str]:
    """The pieces of an entry's heading lines, with dates and places taken out."""
    parts: list[str] = []
    for raw in head:
        text = _SINGLE.sub(" ", _RANGE.sub("  ", raw))
        text = re.sub(r"\(([^)]*)\)", lambda m: " " if m[1].strip().lower() in _PLACE_WORDS else m[0], text)
        if split_colon:
            text = text.replace(":", "  ")
        for segment in _HEAD_SPLIT.split(text):
            pieces = [p.strip(" ,;:*_#") for p in segment.split(",")]
            pieces = [p[1:-1].strip() if p.startswith("(") and p.endswith(")") else p for p in pieces]
            kept: list[str] = []
            for piece in pieces:
                if piece in _REGIONS:                    # "Vancouver, BC": drop the city with it
                    if kept:
                        kept.pop()
                elif piece and piece.lower() not in _PLACE_WORDS and any(ch.isalpha() for ch in piece):
                    kept.append(piece)
            parts += kept
    return parts


def _title_rank(part: str) -> int:
    """2 if the part ends with a title noun, 1 if it only contains one, 0 otherwise."""
    words = [w for w in re.findall(r"[a-z][a-z.-]*", part.lower()) if w.strip(".") not in _LEVELS]
    words = [w.strip(".-") for w in words]
    if not words:
        return 0
    if words[-1] in _TITLE_WORDS:
        return 2
    return 1 if any(w in _TITLE_WORDS for w in words) else 0


def read_entries(lines: list[Line], today: date | None = None) -> list[Entry]:
    """Title, employer and dates for each job, project and activity."""
    today = today or date.today()
    now: YM = (today.year, today.month)
    grouped: dict[int, list[Line]] = {}
    for ln in lines:
        if ln.entry is not None and not ln.heading:
            grouped.setdefault(ln.entry, []).append(ln)
    out: list[Entry] = []
    for index, body in sorted(grouped.items()):
        section = body[0].section
        texts = [ln.text for ln in body]
        bulleted = [bool(skills._BULLET.match(t)) for t in texts]
        if any(bulleted):
            head = texts[: bulleted.index(True)][:MAX_HEAD_LINES]
            dated = head
        else:                       # no bullets: the title is the first line, the dates near it
            head, dated = texts[:1], texts[:MAX_HEAD_LINES]
        found = next((d for d in (read_dates(t, now) for t in dated) if d), None)
        parts = _head_parts(head, split_colon=section == PROJECTS)
        title = employer = None
        if section == PROJECTS:
            title = parts[0] if parts else None
        elif parts:
            ranked = max(parts, key=_title_rank)          # the first of the best
            title = ranked if _title_rank(ranked) else None
            employer = next((p for p in parts if p != title), None)
        start, end, current, months, precise = found or (None, None, False, None, False)
        out.append(Entry(index, section, title, employer, start, end, current, months, precise))
    return out


def _span(entry: Entry) -> set[YM]:
    """The calendar months an entry counts for."""
    if entry.start is None or not entry.months:
        return set()
    y, m = entry.start
    out = set()
    for _ in range(entry.months):
        out.add((y, m))
        y, m = (y, m + 1) if m < 12 else (y + 1, 1)
    return out


# ----- 3. evidence -----

@dataclass(frozen=True)
class Evidence:
    skill: str
    score: float                 # 0 to 1
    best: str                    # the strongest section the skill appears in
    jobs: int                    # how many experience entries use it
    projects: int                # how many project entries use it
    sections: tuple[str, ...]    # every section it appears in, strongest first
    months: int | None = None    # calendar months of jobs that use it; None if no job gives a length
    last_used: YM | None = None  # the latest dated job, project or activity that uses it

    @property
    def last_used_text(self) -> str:
        return _ym_text(self.last_used) if self.last_used else ""

    @property
    def why(self) -> str:
        """A plain reason for the score: '2 jobs (8 months), 1 project, skills list'."""
        parts = []
        if self.jobs:
            length = f"{self.months} month{'s' if self.months != 1 else ''}" if self.months else "no dates"
            parts.append(f"{self.jobs} job{'s' if self.jobs != 1 else ''} ({length})")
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


def _duration_factor(months: int | None, cfg: dict | None) -> float:
    """Share of the experience base a skill gets for `months` of use at jobs."""
    if not cfg:
        return 1.0
    floor, full = cfg["floor"], cfg["full_months"]
    if not months or months <= 1:
        return floor                 # one month, or jobs with no dates: nothing says it was longer
    return min(1.0, floor + (1.0 - floor) * (months - 1) / (full - 1))


def _recency_factor(months_ago: int, cfg: dict | None) -> float:
    if not cfg or months_ago <= cfg["full_within_months"]:
        return 1.0
    if months_ago >= cfg["floor_at_months"]:
        return cfg["floor"]
    share = (months_ago - cfg["full_within_months"]) / (cfg["floor_at_months"] - cfg["full_within_months"])
    return 1.0 - (1.0 - cfg["floor"]) * share


def evidence(lines: list[Line], vocabulary: tuple[skills.Skill, ...] | None = None,
             scoring: dict | None = None, entries: list[Entry] | None = None,
             today: date | None = None) -> dict[str, Evidence]:
    """skill -> Evidence, for every skill the resume mentions.

    score = (base for the best place it appears, scaled by months of use when that place
             is a job, + extra_entry for each further job or project, capped)
            x a recency factor when the skill was last used long ago."""
    vocabulary = vocabulary or skills.load_vocabulary()
    scoring = scoring or load_scoring()
    today = today or date.today()
    now: YM = (today.year, today.month)
    by_index = {e.index: e for e in (read_entries(lines, today) if entries is None else entries)}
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
            if ln.entry is not None:
                used_in.setdefault(sk.term, {}).setdefault(ln.section, set()).add(ln.entry)
    out: dict[str, Evidence] = {}
    for term, sections in found.items():
        ordered = tuple(sorted(sections, key=lambda s: (-base[s], SECTIONS.index(s))))
        where = used_in.get(term, {})
        jobs = len(where.get(EXPERIENCE, ()))
        projects = len(where.get(PROJECTS, ()))
        worked: set[YM] = set()          # a set, so two jobs in the same months count once
        for index in where.get(EXPERIENCE, ()):
            worked |= _span(by_index[index])
        months = len(worked) or None
        ends = [min(e.end, now) for indexes in where.values() for e in (by_index[i] for i in indexes)
                if e.start is not None and e.start <= now]
        last_used = max(ends) if ends else None

        score = base[ordered[0]]
        if ordered[0] == EXPERIENCE:
            score *= _duration_factor(months, scoring.get("duration"))
        score = min(scoring["cap"], score + scoring["extra_entry"] * max(0, jobs + projects - 1))
        if last_used:
            score *= _recency_factor(_count_months(last_used, now) - 1, scoring.get("recency"))
        out[term] = Evidence(term, round(score, 2), ordered[0], jobs, projects, ordered, months, last_used)
    return out


# ----- what could not be read -----

@dataclass(frozen=True)
class Problem:
    code: str         # stable id, for tests and a future front end
    message: str      # what to tell the person


MIN_LINES = 8          # fewer non-empty lines than this is not a whole resume
MIN_LINES_FOR_SECTIONS = 12


def problems(lines: list[Line], entries: list[Entry] | None = None) -> list[Problem]:
    """Why this resume could not be read well, in plain words, with what to change.

    Nothing here is guessed at or patched over. The advice is the same a careful reader
    would give, and it matters beyond this tool: resume parsers used by employers also
    rely on standard headings and on dates to tell jobs apart."""
    out: list[Problem] = []
    entries = read_entries(lines) if entries is None else entries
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
        if section == EXPERIENCE and body:
            jobs = [e for e in entries if e.section == EXPERIENCE]
            undated = sum(1 for e in jobs if e.start is None)
            years_only = sum(1 for e in jobs if e.start is not None and not e.precise)
            if undated:
                count = "No dates were found" if undated == len(jobs) else f"{undated} of {len(jobs)} jobs have no dates"
                out.append(Problem("no_dates",
                                   f"{count} under Experience. Put a date range such as May 2026 - Aug 2026 "
                                   "on each job's title line: dates are how a reader, or a parser, tells one "
                                   "job from the next, how long it lasted and how recent it was. A job "
                                   "without dates is counted at the minimum length."))
            if years_only:
                out.append(Problem("no_months",
                                   f"{years_only} of {len(jobs)} jobs under Experience give years without months. "
                                   "Write the months too, such as May 2025 - Aug 2025: from years alone the "
                                   "length of a job can only be guessed."))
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
    entries: list[Entry]

    @property
    def problems(self) -> list[Problem]:
        return problems(self.lines, self.entries)

    @property
    def jobs(self) -> list[Entry]:
        return [e for e in self.entries if e.section == EXPERIENCE]

    @property
    def sections(self) -> dict[str, int]:
        """section -> number of entries (0 for sections that are not made of entries)."""
        seen: dict[str, set[int]] = {}
        for ln in self.lines:
            entries = seen.setdefault(ln.section, set())
            if ln.entry is not None:
                entries.add(ln.entry)
        return {section: len(entries) for section, entries in seen.items()}


def analyze(text: str, today: date | None = None) -> Analysis:
    """Read one resume. `today` is the date lengths and recency are measured against."""
    lines = parse(text)
    entries = read_entries(lines, today)
    return Analysis(lines, evidence(lines, entries=entries, today=today), entries)


def format_analysis(a: Analysis, *, include_domain: bool = False) -> str:
    kinds = skills.skill_kinds()
    parts = [f"{s} ({n} entr{'y' if n == 1 else 'ies'})" if s in ENTRY_SECTIONS else s
             for s, n in a.sections.items()]
    out = ["Sections found: " + ", ".join(parts)]
    for problem in a.problems:
        out += ["", "Could not read this well: " + problem.message]
    if a.entries:
        out += ["", "Jobs, projects and activities read:"]
        for entry in a.entries:
            if entry.section == PROJECTS:
                name = entry.title or "(name not read)"
            else:
                name = f"{entry.title or '(title not recognised)'} at {entry.employer or '(employer not read)'}"
            out.append(f"  {entry.section:<11} {name}: {entry.when}")
    out += ["", f"  {'skill':<26}{'evidence':>9}{'months':>8}   {'last used':<10} why"]
    ranked = sorted(a.evidence.values(), key=lambda e: (-e.score, e.skill.lower()))
    for e in ranked:
        if include_domain or kinds.get(e.skill, "skill") == "skill":
            out.append(f"  {e.skill:<26}{e.score:>9.2f}{e.months or '':>8}   {e.last_used_text:<10} {e.why}")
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
