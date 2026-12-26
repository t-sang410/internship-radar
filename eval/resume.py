"""Measure the resume reader (tools/resume.py) against hand labels.

    python -m eval.resume                         # score every labelled resume in eval/resumes/
    python -m eval.resume --template R.txt        # write R.labels.yaml, ready to fill in

Real resumes are personal data. They live only in eval/resumes/, which is git-ignored, and
are used with their owner's permission. Nothing here prints resume text: the report names
skills, sections and file names only.

A labelled resume is two files side by side:

    eval/resumes/NAME.txt            the resume as plain text
    eval/resumes/NAME.labels.yaml    what a careful reader says is in it:

        sections:                    # the line where each section starts
          - {line: 1, section: other}
          - {line: 5, section: education}
        skills:                      # skills the reader finds in each section
          experience: [Python, Docker]
          skills: [Python, Java, Git]
        jobs:                        # optional: each job under experience, top to bottom
          - {title: Software Intern, employer: Acme, start: 2026-05, end: 2026-08}
          - {title: Research Assistant, employer: Example Lab, start: 2025-09, end: present}

Label by reading the resume, not by running the tool first, or the labels just repeat
the tool's own mistakes. Skill names follow config/keywords.yaml; a skill that is not in
that vocabulary can still be written down, and the report lists it as one the reader
could not have found. Broad domain words (`kind: domain` in the vocabulary, such as
"Backend" or "Cloud") are left out on both sides: they are not skills in the tables either.

Job dates are written YYYY-MM, or YYYY when the resume gives only a year; `end: present`
for a job still running. Leave `jobs` out and that resume is skipped for the job measure.

What is reported:
  section accuracy   share of non-empty lines put in the right section
  skill mentions     precision and recall over (section, skill) pairs
  skills anywhere    the same, ignoring which section: separates "missed the skill" from
                     "found it in the wrong section"
  jobs               of the labelled jobs, how many got the right title, employer and dates
                     (counts only; the report never prints a title or an employer)
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import yaml

from tools import resume, skills

RESUMES_DIR = Path(__file__).resolve().parent / "resumes"
LABEL_SUFFIX = ".labels.yaml"


def load_labels(path: Path) -> dict:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    sections = data.get("sections") or []
    found = data.get("skills") or {}
    for item in sections:
        if item.get("section") not in resume.SECTIONS or not isinstance(item.get("line"), int):
            raise ValueError(f"{path.name}: bad section entry {item!r}")
    for section in found:
        if section not in resume.SECTIONS:
            raise ValueError(f"{path.name}: unknown section {section!r} under skills")
    jobs = data.get("jobs")
    for job in jobs or []:
        if not isinstance(job, dict) or not set(job) <= {"title", "employer", "start", "end"}:
            raise ValueError(f"{path.name}: bad job entry {job!r}")
    return {"sections": sorted(((i["line"], i["section"]) for i in sections)),
            "skills": {s: list(v or []) for s, v in found.items()},
            "jobs": None if jobs is None else list(jobs)}


def _same_text(a, b) -> bool:
    norm = lambda x: " ".join(str(x or "").lower().replace("—", "-").replace("–", "-").split())
    return norm(a) == norm(b)


def _written(entry: resume.Entry) -> tuple[str, str]:
    """An entry's dates the way a labels file writes them."""
    if entry.start is None:
        return "", ""
    if not entry.precise:
        return str(entry.start[0]), str(entry.end[0])
    end = "present" if entry.current else f"{entry.end[0]}-{entry.end[1]:02d}"
    return f"{entry.start[0]}-{entry.start[1]:02d}", end


def _gold_section(boundaries: list[tuple[int, str]], number: int) -> str:
    section = resume.OTHER
    for line, name in boundaries:
        if line > number:
            break
        section = name
    return section


@dataclass
class Report:
    resumes: int = 0
    lines_right: int = 0
    lines_total: int = 0
    pair_tp: int = 0
    pair_fp: int = 0
    pair_fn: int = 0
    skill_tp: int = 0
    skill_fp: int = 0
    skill_fn: int = 0
    missed: Counter = field(default_factory=Counter)        # (section, skill) the reader did not find
    extra: Counter = field(default_factory=Counter)         # (section, skill) found but not labelled
    wrong_section: Counter = field(default_factory=Counter)  # (labelled section, tool's section)
    unknown: Counter = field(default_factory=Counter)       # labelled skills missing from the vocabulary
    per_resume: list[tuple[str, float, float | None, float | None]] = field(default_factory=list)
    jobs_labelled: int = 0       # jobs in the labels files that have a `jobs` list
    jobs_read: int = 0           # jobs the reader found in those same resumes
    titles_right: int = 0
    employers_right: int = 0
    dates_right: int = 0

    @staticmethod
    def _ratio(a: int, b: int) -> float | None:
        return a / b if b else None

    @property
    def section_accuracy(self) -> float | None:
        return self._ratio(self.lines_right, self.lines_total)

    @property
    def precision(self) -> float | None:
        return self._ratio(self.pair_tp, self.pair_tp + self.pair_fp)

    @property
    def recall(self) -> float | None:
        return self._ratio(self.pair_tp, self.pair_tp + self.pair_fn)

    @property
    def skill_precision(self) -> float | None:
        return self._ratio(self.skill_tp, self.skill_tp + self.skill_fp)

    @property
    def skill_recall(self) -> float | None:
        return self._ratio(self.skill_tp, self.skill_tp + self.skill_fn)


def score_one(name: str, text: str, labels: dict, report: Report, today: date | None = None) -> None:
    lines = resume.parse(text)
    if labels.get("jobs") is not None:
        read = [e for e in resume.read_entries(lines, today) if e.section == resume.EXPERIENCE]
        report.jobs_labelled += len(labels["jobs"])
        report.jobs_read += len(read)
        for gold, got in zip(labels["jobs"], read):       # in order; a split or merged job throws off the rest
            report.titles_right += _same_text(gold.get("title"), got.title)
            report.employers_right += _same_text(gold.get("employer"), got.employer)
            report.dates_right += (_same_text(gold.get("start"), _written(got)[0])
                                   and _same_text(gold.get("end"), _written(got)[1]))
    canonical = {sk.term.lower(): sk.term for sk in skills.load_vocabulary()}
    domain = {sk.term for sk in skills.load_vocabulary() if sk.kind == "domain"}

    right = total = 0
    seen: set[int] = set()
    for ln in lines:
        if ln.number in seen:
            continue
        seen.add(ln.number)
        total += 1
        gold = _gold_section(labels["sections"], ln.number)
        if gold == ln.section:
            right += 1
        else:
            report.wrong_section[(gold, ln.section)] += 1

    gold_pairs: set[tuple[str, str]] = set()
    for section, names in labels["skills"].items():
        for raw in names:
            term = canonical.get(str(raw).lower())
            if term is None:
                report.unknown[str(raw)] += 1
                term = str(raw)
            if term not in domain:
                gold_pairs.add((section, term))
    found_pairs = {(section, term) for section, terms in resume.mentions(lines).items()
                   for term in terms if term not in domain}

    tp, fp, fn = gold_pairs & found_pairs, found_pairs - gold_pairs, gold_pairs - found_pairs
    gold_skills, found_skills = {t for _, t in gold_pairs}, {t for _, t in found_pairs}
    report.resumes += 1
    report.lines_right += right
    report.lines_total += total
    report.pair_tp += len(tp)
    report.pair_fp += len(fp)
    report.pair_fn += len(fn)
    report.skill_tp += len(gold_skills & found_skills)
    report.skill_fp += len(found_skills - gold_skills)
    report.skill_fn += len(gold_skills - found_skills)
    report.missed.update(fn)
    report.extra.update(fp)
    report.per_resume.append((name, right / total if total else 0.0,
                              Report._ratio(len(tp), len(tp) + len(fp)), Report._ratio(len(tp), len(tp) + len(fn))))


def score(directory: Path | str = RESUMES_DIR, today: date | None = None) -> Report:
    report = Report()
    directory = Path(directory)
    for labels_path in sorted(directory.glob(f"*{LABEL_SUFFIX}")):
        text_path = labels_path.with_name(labels_path.name[: -len(LABEL_SUFFIX)] + ".txt")
        if not text_path.exists():
            raise FileNotFoundError(f"{labels_path.name} has no {text_path.name} beside it")
        score_one(text_path.stem, text_path.read_text(encoding="utf-8"), load_labels(labels_path), report, today)
    return report


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{100 * x:.0f}%"


def format_report(r: Report, *, top: int = 10) -> str:
    if not r.resumes:
        return ("No labelled resumes yet. Put NAME.txt in eval/resumes/, run\n"
                "  python -m eval.resume --template eval/resumes/NAME.txt\n"
                "fill in the labels file it writes, then run python -m eval.resume again.\n")
    out = [
        f"Resume reader on {r.resumes} hand-labelled resume{'s' if r.resumes != 1 else ''}",
        f"  section accuracy   {_pct(r.section_accuracy)}  ({r.lines_right} of {r.lines_total} lines in the right section)",
        f"  skill mentions     precision {_pct(r.precision)}, recall {_pct(r.recall)}"
        f"  ({r.pair_tp} right, {r.pair_fp} extra, {r.pair_fn} missed; a mention is a skill in a section)",
        f"  skills anywhere    precision {_pct(r.skill_precision)}, recall {_pct(r.skill_recall)}"
        f"  ({r.skill_tp} right, {r.skill_fp} extra, {r.skill_fn} missed)",
    ]
    if r.jobs_labelled:
        n = r.jobs_labelled
        out.append(f"  jobs               {n} labelled, {r.jobs_read} read: title right {r.titles_right} of {n}, "
                   f"employer right {r.employers_right} of {n}, dates right {r.dates_right} of {n}")
    out += ["", "  per resume            sections   precision   recall"]
    for name, acc, p, rec in r.per_resume:
        out.append(f"    {name:<20}{_pct(acc):>8}{_pct(p):>12}{_pct(rec):>9}")
    for title, counter in (("missed (labelled, not found)", r.missed), ("extra (found, not labelled)", r.extra)):
        if counter:
            out += ["", f"  {title}:"]
            out += [f"    {n:>3}  {skill} in {section}" for (section, skill), n in counter.most_common(top)]
    if r.wrong_section:
        out += ["", "  lines in the wrong section (labelled -> tool):"]
        out += [f"    {n:>3}  {gold} -> {got}" for (gold, got), n in r.wrong_section.most_common(top)]
    if r.unknown:
        out += ["", "  labelled skills that are not in config/keywords.yaml (counted as missed):",
                "    " + ", ".join(f"{name} ({n})" for name, n in r.unknown.most_common(top * 2))]
    return "\n".join(out) + "\n"


def template(text: str, name: str) -> str:
    """An empty labels file with the resume's numbered lines as comments to label from."""
    out = [
        f"# Hand labels for {name}. Read the resume and fill these in yourself.",
        "# Do not run the tool on it first: labels copied from the tool measure nothing.",
        "#",
        "# sections: the line where each section starts. Sections: " + ", ".join(resume.SECTIONS),
        "sections:",
        "  - {line: 1, section: other}",
        "",
        "# skills: the skills you find in each section, by their names in config/keywords.yaml.",
        "skills:",
    ]
    out += [f"  {section}: []" for section in resume.SECTIONS]
    out += ["",
            "# jobs: each job under experience, top to bottom. Dates as YYYY-MM (YYYY if the resume",
            "# gives only a year); end: present for a job still running. Example:",
            "#   - {title: Software Intern, employer: Acme, start: 2026-05, end: 2026-08}",
            "jobs: []"]
    out += ["", "# The resume, numbered:"]
    out += [f"# {n:>3}: {line}" for n, line in enumerate(text.splitlines(), start=1)]
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Precision, recall and section accuracy of the resume reader")
    p.add_argument("--dir", default=str(RESUMES_DIR), help="folder of NAME.txt + NAME.labels.yaml pairs")
    p.add_argument("--template", metavar="RESUME.txt", help="write an empty labels file next to this resume")
    a = p.parse_args(argv)
    if a.template:
        src = Path(a.template)
        dst = src.with_name(src.stem + LABEL_SUFFIX)
        if dst.exists():
            print(f"{dst} already exists; not overwriting it", file=sys.stderr)
            return 2
        dst.write_text(template(src.read_text(encoding="utf-8"), src.name), encoding="utf-8")
        print(f"Wrote {dst}")
        return 0
    print(format_report(score(a.dir)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
