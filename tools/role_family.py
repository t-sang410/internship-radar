"""Role family for each posting: title rules first, an optional LLM for generic titles.

  python -m tools.role_family "Software Engineer Intern, Backend"   # which rule fires
  python -m tools.hunt analyze                                      # classify every posting

Rules live in config/role_families.yaml and are tried in order. They decide every title
that names a specialty. A title that names none ("Software Engineer Intern") is
`general_swe`; with an LLM fallback passed in, the posting's text is read and the role may
be moved into one of the ten target families. Each decision records how it was made
(posting_facts.family_method), so accuracy can be reported per method.
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Callable

import yaml

from tools import db

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "role_families.yaml"
GENERAL = "general_swe"
OTHER = "other"

# An LLM fallback is any function (title, jd_text) -> family id or None.
Fallback = Callable[[str, str], "str | None"]


@dataclass(frozen=True)
class Decision:
    family: str
    method: str          # title_rule | llm | default
    rule: str | None = None


@lru_cache(maxsize=4)
def load_config(path: str | None = None) -> dict[str, Any]:
    with Path(path or CONFIG_PATH).open("r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    families = cfg["families"]
    for r in cfg["rules"]:
        if r["family"] not in families:
            raise ValueError(f"rule {r['name']!r} names unknown family {r['family']!r}")
        r["_re"] = re.compile(r["pattern"], re.IGNORECASE)
    unknown = set(cfg["target"]) - set(families)
    if unknown:
        raise ValueError(f"target lists unknown families: {sorted(unknown)}")
    return cfg


def families(cfg: dict | None = None) -> dict[str, str]:
    """family id -> display name, in config order."""
    return dict((cfg or load_config())["families"])


def target_families(cfg: dict | None = None) -> list[str]:
    return list((cfg or load_config())["target"])


def classify_title(title: str, cfg: dict | None = None) -> Decision:
    cfg = cfg or load_config()
    for r in cfg["rules"]:
        if r["_re"].search(title or ""):
            return Decision(r["family"], "title_rule", r["name"])
    return Decision(OTHER, "default")


def classify(title: str, jd_text: str = "", *, fallback: Fallback | None = None,
             cfg: dict | None = None) -> Decision:
    """Title rules decide. Only a generic software title with real posting text is
    handed to the fallback, and only an answer naming a known family is accepted."""
    cfg = cfg or load_config()
    d = classify_title(title, cfg)
    if d.family == GENERAL and fallback is not None and db.has_real_text(jd_text):
        answer = fallback(title, jd_text)
        if answer in cfg["families"] and answer != GENERAL:
            return Decision(answer, "llm", d.rule)
    return d


def classify_all(conn, *, fallback: Fallback | None = None) -> dict[str, int]:
    """Write posting_facts for every stored posting. Safe to run again: each row is
    replaced, and the same input gives the same family."""
    counts: dict[str, int] = {}
    now = db.now_iso()
    rows = conn.execute("SELECT id, title, jd_text, jd_hash FROM jobs").fetchall()
    for r in rows:
        d = classify(r["title"], r["jd_text"] or "", fallback=fallback)
        conn.execute(
            """INSERT INTO posting_facts (job_id, role_family, family_method, family_rule, jd_hash, classified_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(job_id) DO UPDATE SET role_family=excluded.role_family,
                   family_method=excluded.family_method, family_rule=excluded.family_rule,
                   jd_hash=excluded.jd_hash, classified_at=excluded.classified_at""",
            (r["id"], d.family, d.method, d.rule, r["jd_hash"], now),
        )
        counts[d.family] = counts.get(d.family, 0) + 1
    conn.commit()
    return counts


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        print('usage: python -m tools.role_family "<job title>" [...]')
        return 1
    names = families()
    for title in args:
        d = classify_title(title)
        print(f"{title!r} -> {names[d.family]} [{d.family}] via {d.method}" + (f" ({d.rule})" if d.rule else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
