"""How often does the role-family classifier agree with a person?

  python -m eval.role_family              # title rules, from the label file alone
  python -m eval.role_family --stored     # what is stored in the database (includes LLM answers)

Reads eval/labels/role_family.csv (made with `python -m eval.label_role_family`) and prints

  accuracy    share of labelled postings where the classifier chose the same family
  precision   of the postings the classifier put in a family, the share that belong there
  recall      of the postings that belong in a family, the share the classifier found
  the most common mix-ups, and how many specialised roles hide behind a generic title

Precision is what the skill tables depend on: a wrong posting inside "Backend" bends its
percentages. Recall decides how big N gets.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter
from dataclasses import dataclass, field

from eval import labels
from tools import db, role_family


@dataclass
class Report:
    n: int = 0
    correct: int = 0
    per_family: dict[str, dict[str, float]] = field(default_factory=dict)
    confusions: list[tuple[str, str, int]] = field(default_factory=list)   # (truth, predicted, count)
    by_method: dict[str, tuple[int, int]] = field(default_factory=dict)    # method -> (correct, total)
    hidden_specialists: int = 0   # predicted general_swe, person chose one of the ten
    unknown_labels: int = 0

    @property
    def accuracy(self) -> float:
        return self.correct / self.n if self.n else 0.0


def score(pairs: list[tuple[str, str, str]]) -> Report:
    """pairs = (truth, predicted, method)."""
    known = set(role_family.families())
    target = set(role_family.target_families())
    rep = Report()
    tp: Counter = Counter()
    predicted: Counter = Counter()
    actual: Counter = Counter()
    wrong: Counter = Counter()
    method_hits: Counter = Counter()
    method_total: Counter = Counter()
    for truth, pred, method in pairs:
        if truth not in known:
            rep.unknown_labels += 1
            continue
        rep.n += 1
        actual[truth] += 1
        predicted[pred] += 1
        method_total[method] += 1
        if truth == pred:
            rep.correct += 1
            tp[truth] += 1
            method_hits[method] += 1
        else:
            wrong[(truth, pred)] += 1
            if pred == role_family.GENERAL and truth in target:
                rep.hidden_specialists += 1
    for fam in role_family.families():
        if not actual[fam] and not predicted[fam]:
            continue
        rep.per_family[fam] = {
            "precision": tp[fam] / predicted[fam] if predicted[fam] else float("nan"),
            "recall": tp[fam] / actual[fam] if actual[fam] else float("nan"),
            "labelled": actual[fam],
            "predicted": predicted[fam],
        }
    rep.confusions = [(t, p, c) for (t, p), c in wrong.most_common()]
    rep.by_method = {m: (method_hits[m], method_total[m]) for m in method_total}
    return rep


def predictions(rows: list[dict], conn=None) -> list[tuple[str, str, str]]:
    """Title rules by default. With a connection, the decision stored in posting_facts
    (labels whose posting is no longer in the database are skipped)."""
    out = []
    for row in rows:
        if conn is None:
            d = role_family.classify_title(row["title"])
            out.append((row["family"], d.family, d.method))
            continue
        hit = conn.execute(
            """SELECT f.role_family, f.family_method FROM posting_facts f
               JOIN jobs j ON j.id = f.job_id WHERE j.upsert_key = ?""", (row["upsert_key"],)).fetchone()
        if hit is not None:
            out.append((row["family"], hit["role_family"], hit["family_method"]))
    return out


def _pct(x: float) -> str:
    return "   -" if x != x else f"{100 * x:4.0f}%"


def format_report(rep: Report, *, source: str) -> str:
    if rep.n == 0:
        return ("No labels yet. Run `python -m eval.label_role_family` and label some postings first.\n"
                f"(looked in {labels.LABELS_PATH})")
    names = role_family.families()
    lines = [f"Role-family classifier vs hand labels ({source})",
             f"  labelled postings: {rep.n}",
             f"  accuracy: {100 * rep.accuracy:.1f}%  ({rep.correct} of {rep.n})", ""]
    if rep.n < 100:
        lines += [f"  note: with only {rep.n} labels, one posting moves accuracy by {100 / rep.n:.1f} points", ""]
    lines.append(f"  {'family':<32}{'precision':>10}{'recall':>8}{'labelled':>10}{'predicted':>11}")
    for fam, m in rep.per_family.items():
        lines.append(f"  {names[fam]:<32}{_pct(m['precision']):>10}{_pct(m['recall']):>8}"
                     f"{int(m['labelled']):>10}{int(m['predicted']):>11}")
    if len(rep.by_method) > 1 or "llm" in rep.by_method:
        lines += ["", "  by how the decision was made:"]
        for method, (hit, total) in sorted(rep.by_method.items()):
            lines.append(f"    {method:<12}{100 * hit / total:5.1f}%  ({hit} of {total})")
    if rep.confusions:
        lines += ["", "  most common mix-ups (person said -> classifier said):"]
        for truth, pred, count in rep.confusions[:8]:
            lines.append(f"    {count:>3}  {names[truth]} -> {names.get(pred, pred)}")
    lines += ["", f"  specialised roles behind a generic title: {rep.hidden_specialists} of {rep.n}"
                  " (classifier said general, person chose one of the ten families)"]
    if rep.unknown_labels:
        lines.append(f"  skipped {rep.unknown_labels} label(s) naming a family that no longer exists")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Print role-family classifier accuracy against hand labels")
    p.add_argument("--stored", action="store_true",
                   help="score the decisions stored in the database instead of re-running the title rules")
    a = p.parse_args(argv)
    rows = labels.load()
    conn = None
    if a.stored:
        db.migrate()
        conn = db.connect()
    try:
        rep = score(predictions(rows, conn))
    finally:
        if conn is not None:
            conn.close()
    print(format_report(rep, source="decisions stored in the database" if a.stored else "title rules only"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
