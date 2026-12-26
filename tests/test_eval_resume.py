"""The resume eval: section accuracy and skill precision/recall against hand labels."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
import yaml

from eval import resume as eval_resume
from tools import resume

FIX = Path(__file__).resolve().parent / "fixtures" / "resumes"


def test_scores_a_labelled_resume():
    r = eval_resume.score(FIX)
    assert r.resumes == 1                                   # sam_no_headings.txt has no labels file
    assert (r.lines_right, r.lines_total) == (28, 28)
    # The labels were written by reading the resume, so they disagree with the tool:
    assert set(r.missed) == {("experience", "Machine Learning"), ("experience", "Computer Vision"),
                             ("certifications", "Cloud Practitioner")}
    assert set(r.extra) == {("experience", "API"), ("experience", "Dashboards"),
                            ("projects", "API"), ("projects", "GitHub")}
    assert (r.pair_tp, r.pair_fp, r.pair_fn) == (33, 4, 3)
    assert round(r.precision, 2) == 0.89 and round(r.recall, 2) == 0.92
    assert r.unknown == {"Cloud Practitioner": 1}           # not in the vocabulary: counted as missed
    assert (r.jobs_labelled, r.jobs_read, r.titles_right, r.employers_right, r.dates_right) == (2, 2, 2, 2, 2)
    text = eval_resume.format_report(r)
    assert "2 labelled, 2 read: title right 2 of 2, employer right 2 of 2, dates right 2 of 2" in text
    assert "section accuracy   100%" in text and "precision 89%, recall 92%" in text
    assert "Cloud Practitioner (1)" in text
    assert "Northwind" not in text and "Jordan Lee" not in text      # the report never quotes the resume


def test_wrong_sections_are_counted(tmp_path):
    (tmp_path / "x.txt").write_text("Pat Doe\n\nEXPERIENCE\nAcme — Intern  May 2026 – Aug 2026\n• Used Python\n")
    (tmp_path / "x.labels.yaml").write_text(
        "sections:\n  - {line: 1, section: other}\n  - {line: 3, section: projects}\n"
        "skills:\n  projects: [python]\n")                  # lower case is matched to the vocabulary's spelling
    r = eval_resume.score(tmp_path)
    assert (r.lines_right, r.lines_total) == (1, 4)
    assert r.wrong_section == {("projects", "experience"): 3}
    assert (r.pair_tp, r.pair_fp, r.pair_fn) == (0, 1, 1)   # right skill, wrong section
    assert (r.skill_tp, r.skill_fp, r.skill_fn) == (1, 0, 0)


def test_jobs_are_scored_against_labels(tmp_path):
    (tmp_path / "x.txt").write_text(
        "Pat Doe\n\nEXPERIENCE\n"
        "Acme — Software Intern                 Sep 2025 – Present\n• Used Python\n"
        "Beta Corp — Platform Wrangler          2024\n• Used Java\n")
    (tmp_path / "x.labels.yaml").write_text(
        "sections:\n  - {line: 1, section: other}\n  - {line: 3, section: experience}\n"
        "skills:\n  experience: [Python, Java]\n"
        "jobs:\n"
        "  - {title: software intern, employer: Acme, start: 2025-09, end: present}\n"
        "  - {title: Platform Wrangler, employer: Beta Corp, start: 2024, end: 2024}\n"
        "  - {title: Tutor, employer: Example University, start: 2023-09, end: 2023-12}\n")
    r = eval_resume.score(tmp_path, today=date(2026, 12, 15))
    # Job 2's title has no title noun ("Wrangler"), so it is not recognised; its employer
    # still is. Job 3 is in the labels but not in the resume.
    assert (r.jobs_labelled, r.jobs_read) == (3, 2)
    assert (r.titles_right, r.employers_right, r.dates_right) == (1, 2, 2)
    text = eval_resume.format_report(r)
    assert "title right 1 of 3" in text and "Acme" not in text and "Wrangler" not in text


def test_a_resume_without_job_labels_is_left_out_of_the_job_measure(tmp_path):
    (tmp_path / "x.txt").write_text("Pat Doe\n\nEXPERIENCE\nAcme — Intern  May 2026 – Aug 2026\n• Used Python\n")
    (tmp_path / "x.labels.yaml").write_text("sections:\n  - {line: 3, section: experience}\nskills:\n  experience: [Python]\n")
    r = eval_resume.score(tmp_path)
    assert r.jobs_labelled == 0 and "labelled," not in eval_resume.format_report(r)
    (tmp_path / "x.labels.yaml").write_text("sections: []\njobs:\n  - {title: Intern, company: Acme}\n")
    with pytest.raises(ValueError, match="bad job entry"):
        eval_resume.score(tmp_path)


def test_no_labels_yet(tmp_path):
    r = eval_resume.score(tmp_path)
    assert r.resumes == 0 and "No labelled resumes yet" in eval_resume.format_report(r)


def test_bad_labels_are_refused(tmp_path):
    (tmp_path / "x.txt").write_text("Pat Doe\n")
    (tmp_path / "x.labels.yaml").write_text("sections:\n  - {line: 1, section: hobbies}\n")
    with pytest.raises(ValueError, match="bad section"):
        eval_resume.score(tmp_path)
    (tmp_path / "y.labels.yaml").write_text("sections: []\n")
    (tmp_path / "x.labels.yaml").unlink()
    with pytest.raises(FileNotFoundError):
        eval_resume.score(tmp_path)


def test_template_is_empty_labels_plus_the_numbered_resume():
    text = eval_resume.template("Pat Doe\n\nSKILLS\nPython\n", "pat.txt")
    data = yaml.safe_load(text)
    assert data["sections"] == [{"line": 1, "section": "other"}]
    assert data["skills"] == {s: [] for s in resume.SECTIONS}        # nothing pre-filled from the tool
    assert data["jobs"] == []
    assert "#   3: SKILLS" in text and "#   4: Python" in text
