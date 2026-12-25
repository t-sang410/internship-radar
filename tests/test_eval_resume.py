"""The resume eval: section accuracy and skill precision/recall against hand labels."""

from __future__ import annotations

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
    text = eval_resume.format_report(r)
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
    assert "#   3: SKILLS" in text and "#   4: Python" in text
