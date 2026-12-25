"""The hand-label file for role families: eval/labels/role_family.csv.

One row per labelled posting. It holds the posting's key, company, title and the family a
person chose after reading it. No posting text is stored here.
"""

from __future__ import annotations

import csv
from pathlib import Path

LABELS_PATH = Path(__file__).resolve().parent / "labels" / "role_family.csv"
FIELDS = ("upsert_key", "company", "title", "family", "labelled_at")


def load(path: Path | str = LABELS_PATH) -> list[dict]:
    p = Path(path)
    if not p.exists():
        return []
    with p.open("r", encoding="utf-8", newline="") as f:
        return [row for row in csv.DictReader(f) if row.get("family")]


def append(row: dict, path: Path | str = LABELS_PATH) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    new = not p.exists()
    with p.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        if new:
            w.writeheader()
        w.writerow({k: row.get(k, "") for k in FIELDS})
