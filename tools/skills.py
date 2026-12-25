"""Find the skills a posting mentions, and whether each sits under requirements or nice-to-haves.

  python -m tools.skills <file.txt>      # what the extractor finds in one posting's text
  python -m tools.hunt analyze           # extract for every posting with real text

The vocabulary is config/keywords.yaml. A skill matches as a whole word (its name or any
alias), case-insensitively, unless its entry gives its own `pattern`, asks for `case: true`,
or names a `context` (see below).

Short names are the hard part. "Go", "R" and "C" are also ordinary words and letters
("Go/No-Go review", "R&D", "Series C"), so those entries carry a `context` pattern: the
match only counts when the same line also names another language or says "programming".

Sections: a posting is read line by line. A heading such as "Requirements" or "Nice to
have" sets the section for the lines under it, until the next heading the extractor knows.
A line that says "preferred" or "is a plus" is nice-to-have wherever it sits. Each skill is
stored once per posting with the strongest section it was seen in: required > nice > other.

Company boilerplate: most postings carry an "about us" paragraph that is the same on every
role the company posts. One defence company's paragraph says "computer vision" and
"networking", which put both skills on all 30 of its postings. extract_all therefore drops
a line when it repeats across at least half (and at least three) of a company's different
roles and sits outside the requirements and nice-to-have sections. It also ignores a skill
that is simply the company's own name (Snowflake's postings all say "Snowflake").
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from tools import db, hunt, hunt_filter

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "keywords.yaml"

REQUIRED, NICE, OTHER = "required", "nice", "other"
_RANK = {REQUIRED: 2, NICE: 1, OTHER: 0}


@dataclass(frozen=True)
class Skill:
    term: str
    kind: str                       # "skill" (counted in demand tables) or "domain" (too broad to be one)
    regex: re.Pattern
    context: re.Pattern | None = None     # must also match elsewhere on the line
    sure: re.Pattern | None = None        # spellings that need no context ("Golang")


@dataclass(frozen=True)
class Mention:
    skill: str
    section: str
    mentions: int


def _word(text: str) -> str:
    """A literal that must not touch a letter or digit on either side. \\b is no good for
    names that start or end with punctuation (C++, .NET, CI/CD, Node.js)."""
    return rf"(?<![A-Za-z0-9]){re.escape(text)}(?![A-Za-z0-9])"


@lru_cache(maxsize=4)
def load_vocabulary(path: str | None = None) -> tuple[Skill, ...]:
    with Path(path or CONFIG_PATH).open("r", encoding="utf-8") as f:
        raw = yaml.safe_load(f)
    out: list[Skill] = []
    seen: set[str] = set()
    for item in raw["keywords"]:
        term = item["term"]
        if term in seen:
            raise ValueError(f"keywords.yaml lists {term!r} twice")
        seen.add(term)
        flags = 0 if item.get("case") else re.IGNORECASE
        pattern = item.get("pattern") or "|".join(_word(t) for t in [term, *(item.get("aliases") or [])])
        context = re.compile(item["context"], re.IGNORECASE) if item.get("context") else None
        sure = (re.compile("|".join(_word(t) for t in item["unambiguous"]), re.IGNORECASE)
                if item.get("unambiguous") else None)
        kind = item.get("kind", "skill")
        if kind not in ("skill", "domain"):
            raise ValueError(f"keywords.yaml: {term!r} has unknown kind {kind!r}")
        out.append(Skill(term, kind, re.compile(pattern, flags), context, sure))
    return tuple(out)


# ----- sections -----

# Checked in this order: "Preferred qualifications" is nice-to-have although it contains
# "qualifications", and "What you'll do" is not a requirements heading although it starts
# like "What you'll need".
_NICE_HEAD = re.compile(
    r"^(nice[- ]to[- ]haves?|preferred|bonus|plus(es)?|assets?|desired|desirable|good to have|extra credit|"
    r"even better|stand ?out|what sets you apart|not required|it('|’)?s a (plus|bonus)|additional (skills|qualifications))\b", re.I)
_OTHER_HEAD = re.compile(
    r"^(key |core |main |your |job |primary |role )?(responsibilit|duties|accountabilit)|"
    r"^what (you('|’)?ll|you will|you get to) (do|work on|be doing|learn|gain)|^what we offer|^what('|’)?s in it|"
    r"^(about|life at|why|who we are|our (team|company|mission|values|commitment|culture)|meet the team|the (role|team|opportunity|impact|company))\b|"
    r"^(benefits|perks|compensation|salary|pay|location|how to apply|to apply|apply now|equal opportunit|accommodations?|"
    r"additional information|job description|overview|summary|in this role|day[- ]to[- ]day|"
    r"working conditions|interviewing|data privacy|privacy|a final note|please note)", re.I)
_NOUNS = r"(skills|experience|education|background|knowledge|abilities|qualifications?|requirements?)"
_REQUIRED_HEAD = re.compile(
    r"^(the |our |your |minimum |basic |required |key |core |technical |job |essential |education(al)? (and|&) )*"
    r"(qualifications?|requirements?|must[- ]haves?|prerequisites|competenc\w+)\b|"
    # "Skills", "Experience" and "Education" start plenty of ordinary bullets ("Experience
    # with Docker"), so they are headings only when the line is nothing but such nouns.
    rf"^((required|technical|key|minimum|relevant|your|the) )*{_NOUNS}(\s*(and|&|/|,)\s*{_NOUNS})*$|"
    r"^what (you('|’)?ll|you will|you) (need|bring|have)|^what we('|’)?re looking for|^what we are looking for|"
    r"^what we (require|look for|need|value)|^who (you are|we('|’)?re looking for|we are looking for|are we looking for|qualifies)|"
    r"^you (have|are|bring|should have|might be|may be)$|^about you$|^your (background|profile|present skillset)|"
    r"^we('|’)?re looking for$|^ideal candidate|^is this you", re.I)
_INLINE_NICE = re.compile(
    r"\b(nice[- ]to[- ]have|preferred|preferably|a plus|is a plus|are a plus|a bonus|bonus points|an asset|"
    r"is an asset|desirable|ideally|not required|good to have)\b", re.I)
# Lines the GitHub lists add on top of a posting. They are not the posting's words
# ("Category: AI/ML/Data" would otherwise count as an ML mention for every row).
_LIST_HEADER = re.compile(r"^(Terms|Season|Category|Sponsorship \(per [^)]*\)|Listed on [^:\n]*)(:|$)")
_BULLET = re.compile(r"^\s*([-–—•·▪◦●○■□➢►✓✔>]+|\*(?!\*)|\d+[.)])\s*")
_MARKUP = re.compile(r"^[\s*_#]+|[\s*_#:?!]+$")
MAX_HEAD_WORDS = 7
BOILERPLATE_MIN_CHARS = 40   # shorter lines are bullets and headings, which roles legitimately share
BOILERPLATE_MIN_ROLES = 3


def heading_section(line: str) -> str | None:
    """The section a heading line starts, or None when the line is not a heading we know.

    A heading is a short line with no bullet mark and no sentence ending, that starts the
    way section headings do. "Experience with Docker is a plus" is a bullet, not a heading."""
    if _BULLET.match(line):
        return None
    head, _, rest = line.partition(":")
    if rest.strip():
        return None        # "Requirements: Python and SQL" is content; split_sections handles it
    head = _MARKUP.sub("", head)
    if not head or len(head.split()) > MAX_HEAD_WORDS or head.endswith((".", ",", ";")):
        return None
    if _NICE_HEAD.search(head):
        return NICE
    if _OTHER_HEAD.search(head):
        return OTHER
    if _REQUIRED_HEAD.search(head):
        return REQUIRED
    return None


def split_sections(text: str) -> list[tuple[str, str]]:
    """(section, line) for every non-empty content line of a posting."""
    out: list[tuple[str, str]] = []
    section = OTHER
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or _LIST_HEADER.match(line):
            continue
        started = heading_section(line)
        if started is not None:
            section = started
            continue
        if _INLINE_NICE.search(line):
            out.append((NICE, line))
            continue
        label = _MARKUP.sub("", _BULLET.sub("", line).split(":", 1)[0]) if ":" in line else ""
        if label and len(label.split()) <= MAX_HEAD_WORDS:      # "Required skills: Python, SQL" on one line
            if _NICE_HEAD.search(label):
                out.append((NICE, line))
                continue
            if _REQUIRED_HEAD.search(label) and not _OTHER_HEAD.search(label):
                out.append((REQUIRED, line))
                continue
        out.append((section, line))
    return out


# ----- extraction -----


def _count(sk: Skill, line: str) -> int:
    """How many times a line mentions a skill. A name with a `context` only counts when
    the rest of the line (with the name itself blanked out) matches that context."""
    n = sum(1 for _ in sk.regex.finditer(line))
    if n and sk.context is not None and not sk.context.search(sk.regex.sub(" ", line)):
        n = 0
    if sk.sure is not None:
        n += sum(1 for _ in sk.sure.finditer(line))
    return n


def company_boilerplate(texts: list[str]) -> frozenset[str]:
    """Lines shared by at least half (and at least three) of one company's roles.
    `texts` is one posting text per role."""
    if len(texts) < BOILERPLATE_MIN_ROLES:
        return frozenset()
    seen: dict[str, int] = {}
    for text in texts:
        for line in {ln.strip() for ln in text.splitlines()}:
            if len(line) >= BOILERPLATE_MIN_CHARS:
                seen[line] = seen.get(line, 0) + 1
    need = max(BOILERPLATE_MIN_ROLES, len(texts) / 2)
    return frozenset(line for line, n in seen.items() if n >= need)


def extract(text: str, vocabulary: tuple[Skill, ...] | None = None, *,
            boilerplate: frozenset[str] = frozenset(), company: str = "") -> list[Mention]:
    """Skills in one posting. `boilerplate` lines are skipped unless they sit under a
    requirements or nice-to-have heading; a skill named like `company` is ignored."""
    vocabulary = vocabulary or load_vocabulary()
    own_name = hunt_filter.norm_company(company)
    best: dict[str, str] = {}
    count: dict[str, int] = {}
    for section, line in split_sections(text):
        if section == OTHER and line in boilerplate:
            continue
        for sk in vocabulary:
            if own_name and hunt_filter.norm_company(sk.term) == own_name:
                continue
            n = _count(sk, line)
            if not n:
                continue
            count[sk.term] = count.get(sk.term, 0) + n
            if sk.term not in best or _RANK[section] > _RANK[best[sk.term]]:
                best[sk.term] = section
    return [Mention(term, best[term], count[term]) for term in best]


def extract_all(conn) -> dict[str, int]:
    """Rewrite posting_skills for every posting that has real text. Running it again
    gives the same rows."""
    rows = [r for r in conn.execute("SELECT id, company, title, jd_text FROM jobs ORDER BY id")
            if db.has_real_text(r["jd_text"])]
    # One text per role (company + cleaned title), so a posting copied to five cities
    # does not make its own lines look like company boilerplate.
    roles: dict[str, dict[str, str]] = {}
    for r in rows:
        company, title = hunt.dedupe_key(r["company"], r["title"])
        roles.setdefault(company, {}).setdefault(title, r["jd_text"])
    boilerplate = {company: company_boilerplate(list(texts.values())) for company, texts in roles.items()}

    conn.execute("DELETE FROM posting_skills")
    mentions = 0
    for r in rows:
        found = extract(r["jd_text"], boilerplate=boilerplate[hunt_filter.norm_company(r["company"])],
                        company=r["company"])
        mentions += len(found)
        conn.executemany(
            "INSERT INTO posting_skills (job_id, skill, section, mentions) VALUES (?,?,?,?)",
            [(r["id"], m.skill, m.section, m.mentions) for m in found],
        )
    conn.commit()
    return {"postings_with_text": len(rows), "skill_rows": mentions,
            "boilerplate_lines": sum(len(b) for b in boilerplate.values())}


def skill_kinds(vocabulary: tuple[Skill, ...] | None = None) -> dict[str, str]:
    return {s.term: s.kind for s in (vocabulary or load_vocabulary())}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: python -m tools.skills <posting.txt>")
        return 1
    for m in sorted(extract(Path(args[0]).read_text(encoding="utf-8")), key=lambda m: (-_RANK[m.section], m.skill.lower())):
        print(f"{m.section:9} {m.skill}  x{m.mentions}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
