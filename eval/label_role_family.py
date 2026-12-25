"""Hand-label postings with a role family, to measure the classifier against.

  python -m eval.label_role_family            # label until 150 are done (resumes where you stopped)
  python -m eval.label_role_family --n 50

For each posting you see the company, the title and the start of the posting text, and
type the number of the family. The classifier's own answer is never shown: seeing it
first would pull your label toward it and make the accuracy number look better than it is.

The sample is a plain random draw (fixed seed) from the postings the skill tables count,
so accuracy on it estimates accuracy on that whole set. Label after `fetch-text` has
finished if you can: postings fetched later join the draw, and labels made before then
lean toward the postings that were available early. Labels are saved one at a time to
eval/labels/role_family.csv, so quitting loses nothing.

Label what the intern would actually do. Use "Software engineering (general)" when the
posting really is unspecialised or the intern could land on any team.
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import textwrap
from typing import Callable

from eval import labels
from tools import db, role_family, skill_stats, skills

DEFAULT_N = 150
SEED = 20261225
PREVIEW_CHARS = 1800


def _rank(seed: int, upsert_key: str) -> str:
    return hashlib.sha256(f"{seed}:{upsert_key}".encode()).hexdigest()


def sample(conn, n: int, *, seed: int = SEED) -> list[dict]:
    """A random sample of the postings the skill tables count, that stays put.

    Each posting gets a fixed pseudo-random rank (a hash of the seed and its key) and the
    n lowest ranks are the sample. So the same database gives the same sample, asking for
    a larger n keeps the earlier postings, and when more postings are fetched later the
    ones already labelled keep their place in the order instead of being reshuffled."""
    out = []
    for r in skill_stats.population(conn):
        row = conn.execute("SELECT upsert_key, company, title, jd_text FROM jobs WHERE id=?", (r["id"],)).fetchone()
        out.append(dict(row))
    out.sort(key=lambda row: _rank(seed, row["upsert_key"]))
    return out[:n]


def preview(jd_text: str, chars: int = PREVIEW_CHARS) -> str:
    lines = [line for _, line in skills.split_sections(jd_text)]   # drops blank lines and list headers
    text = "\n".join(lines)[:chars]
    return "\n".join(textwrap.fill(line, 100, subsequent_indent="  ") for line in text.splitlines())


def run(conn, n: int, *, ask: Callable[[str], str] = input, out: Callable[[str], None] = print,
        path=labels.LABELS_PATH) -> int:
    """Returns how many labels were added in this sitting."""
    names = list(role_family.families().items())
    done = {row["upsert_key"] for row in labels.load(path)}
    todo = [r for r in sample(conn, n) if r["upsert_key"] not in done]
    menu = "   ".join(f"{i}={name}" for i, (_, name) in enumerate(names, 1))
    added = 0
    for i, r in enumerate(todo, 1):
        out("\n" + "=" * 100)
        out(f"[{len(done) + added + 1}/{n}]  {r['company']}  |  {r['title']}\n")
        out(preview(r["jd_text"] or ""))
        out("\n" + menu)
        while True:
            answer = ask("family number (s = skip, q = save and quit): ").strip().lower()
            if answer in ("q", "s"):
                break
            if answer.isdigit() and 1 <= int(answer) <= len(names):
                labels.append({"upsert_key": r["upsert_key"], "company": r["company"], "title": r["title"],
                               "family": names[int(answer) - 1][0], "labelled_at": db.now_iso()}, path)
                added += 1
                break
            out(f"  type a number from 1 to {len(names)}, s or q")
        if answer == "q":
            break
    out(f"\n{added} labelled this sitting, {len(done) + added} in total. Now run: python -m eval.role_family")
    return added


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Hand-label postings with a role family")
    p.add_argument("--n", type=int, default=DEFAULT_N, help="how many postings to label in total")
    a = p.parse_args(argv)
    db.migrate()
    conn = db.connect()
    try:
        run(conn, a.n)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
