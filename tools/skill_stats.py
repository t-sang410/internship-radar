"""Per role family: what share of postings mention each skill.

  python -m tools.skill_stats                      # every family, top 15 skills each
  python -m tools.skill_stats --family backend --top 25
  python -m tools.hunt analyze                     # classify + extract + compute + print

What counts as one posting: a role at a company, however many cities or sources list it.
Rows are grouped by company and cleaned title (the same key the dedupe uses, minus the
region) and the copy with the most text stands for the group. Every internship posting
with real text counts, whether or not it passed the eligibility filter: the filter decides
what a student is shown, not what employers ask for.

A family with fewer than MIN_POSTINGS postings prints "not enough data" instead of
percentages. With N = 10 one posting moves a number by ten points, and that is noise.
The number of companies is printed next to N for the same reason: 40 postings from 4
employers say less about the market than 40 from 30.
"""

from __future__ import annotations

import argparse
import sys
from collections import Counter, defaultdict

from tools import db, hunt, hunt_filter, role_family, skills

MIN_POSTINGS = 30
ALL = "all"    # a pseudo-family: every posting with text


def population(conn) -> list[dict]:
    """One representative row per (company, cleaned title) among postings with real text."""
    rows = conn.execute(
        """SELECT j.id, j.company, j.title, length(j.jd_text) AS chars, f.role_family, f.family_method
           FROM jobs j LEFT JOIN posting_facts f ON f.job_id = j.id
           WHERE length(COALESCE(j.jd_text,'')) >= ?""",
        (db.STUB_JD_CHARS,),
    ).fetchall()
    best: dict[tuple[str, str], dict] = {}
    for r in rows:
        key = hunt.dedupe_key(r["company"], r["title"])
        cur = best.get(key)
        if cur is None or (r["chars"], -r["id"]) > (cur["chars"], -cur["id"]):
            best[key] = dict(r)
    return sorted(best.values(), key=lambda r: r["id"])


def compute(conn) -> dict[str, int]:
    """Rebuild role_skill_stats from posting_facts and posting_skills. Returns N per family."""
    pop = population(conn)
    family_of = {r["id"]: r["role_family"] or role_family.OTHER for r in pop}
    n: Counter = Counter(family_of.values())
    n[ALL] = len(pop)
    by_llm: Counter = Counter()          # postings the LLM fallback placed, per family
    for r in pop:
        if r["family_method"] == "llm":
            by_llm[family_of[r["id"]]] += 1
            by_llm[ALL] += 1
    companies: dict[str, set] = defaultdict(set)
    for r in pop:
        name = hunt_filter.norm_company(r["company"])
        companies[family_of[r["id"]]].add(name)
        companies[ALL].add(name)
    mentioned: dict[str, Counter] = defaultdict(Counter)
    required: dict[str, Counter] = defaultdict(Counter)
    for row in conn.execute("SELECT job_id, skill, section FROM posting_skills"):
        fam = family_of.get(row["job_id"])
        if fam is None:
            continue
        for bucket in (fam, ALL):
            mentioned[bucket][row["skill"]] += 1
            if row["section"] == skills.REQUIRED:
                required[bucket][row["skill"]] += 1
    now = db.now_iso()
    conn.execute("DELETE FROM role_skill_stats")
    conn.executemany(
        """INSERT INTO role_skill_stats (role_family, skill, n_postings, n_mentioned, n_required, pct, computed_at)
           VALUES (?,?,?,?,?,?,?)""",
        [(fam, skill, n[fam], k, required[fam][skill], round(100.0 * k / n[fam], 1), now)
         for fam, counter in mentioned.items() for skill, k in counter.items()],
    )
    conn.execute("DELETE FROM role_family_counts")
    conn.executemany(
        """INSERT INTO role_family_counts (role_family, n_postings, n_companies, n_llm, computed_at)
           VALUES (?,?,?,?,?)""",
        [(fam, count, len(companies[fam]), by_llm[fam], now) for fam, count in n.items()])
    conn.commit()
    return dict(n)


def family_counts(conn) -> dict[str, int]:
    return {r["role_family"]: r["n_postings"]
            for r in conn.execute("SELECT role_family, n_postings FROM role_family_counts")}


def company_counts(conn) -> dict[str, int]:
    return {r["role_family"]: r["n_companies"]
            for r in conn.execute("SELECT role_family, n_companies FROM role_family_counts")}


def llm_counts(conn) -> dict[str, int]:
    """Per family, how many of its postings were placed by the LLM fallback."""
    return {r["role_family"]: r["n_llm"]
            for r in conn.execute("SELECT role_family, n_llm FROM role_family_counts")}


def top_skills(conn, family: str, *, top: int = 15, include_domain: bool = False) -> list[dict]:
    kinds = skills.skill_kinds()
    rows = conn.execute(
        """SELECT skill, n_postings, n_mentioned, n_required, pct FROM role_skill_stats
           WHERE role_family = ? ORDER BY n_mentioned DESC, skill""",
        (family,),
    ).fetchall()
    out = [dict(r) for r in rows if include_domain or kinds.get(r["skill"], "skill") == "skill"]
    return out[:top]


def format_family(conn, family: str, *, top: int = 15, include_domain: bool = False,
                  min_postings: int = MIN_POSTINGS) -> str:
    names = {**role_family.families(), ALL: "All postings"}
    n = family_counts(conn).get(family, 0)
    k = company_counts(conn).get(family, 0)
    placed = llm_counts(conn).get(family, 0)
    # Shown so a table that leans on the LLM step says so itself.
    by_llm = f"; {placed} placed by the LLM step" if placed and family != ALL else ""
    title = f"{names.get(family, family)} (N = {n} postings with text, from {k} companies{by_llm})"
    if n < min_postings:
        return f"{title}\n  not enough data: need at least {min_postings} postings\n"
    lines = [title, f"  {'skill':<28}{'mentioned':>12}{'in requirements':>18}"]
    for r in top_skills(conn, family, top=top, include_domain=include_domain):
        req = 100.0 * r["n_required"] / n
        lines.append(f"  {r['skill']:<28}{r['pct']:>6.0f}% ({r['n_mentioned']:>3}){req:>10.0f}% ({r['n_required']:>3})")
    return "\n".join(lines) + "\n"


def format_report(conn, *, families: list[str] | None = None, top: int = 15, include_domain: bool = False,
                  min_postings: int = MIN_POSTINGS) -> str:
    order = families or [*role_family.target_families(), role_family.GENERAL, role_family.OTHER, ALL]
    return "\n".join(format_family(conn, f, top=top, include_domain=include_domain, min_postings=min_postings)
                     for f in order)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Print the per-family skill demand table")
    p.add_argument("--family", help="one family id (see config/role_families.yaml), or 'all'")
    p.add_argument("--top", type=int, default=15)
    p.add_argument("--all-terms", action="store_true", help="include broad domain terms such as Backend and Cloud")
    p.add_argument("--min", type=int, default=MIN_POSTINGS, dest="min_postings")
    a = p.parse_args(argv)
    db.migrate()
    conn = db.connect()
    try:
        if not family_counts(conn):
            print("No stats yet. Run: python -m tools.hunt analyze")
            return 1
        print(format_report(conn, families=[a.family] if a.family else None, top=a.top,
                            include_domain=a.all_terms, min_postings=a.min_postings))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
