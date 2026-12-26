# Notes for coding agents

Internship Radar is a tool for students: pick a role, paste a resume, and see eligible
internships with fit scores, the skills that role asks for most, and the resume's strengths
and gaps. This repo currently holds the postings pipeline (collect, filter, dedupe) and the
skill-demand analysis (fetch text, role family, skills, per-family table), and the resume
reader (sections, evidence score per skill); see README.md and ARCHITECTURE.md.

- Run the tests with `python -m pytest -q` before and after a change. Scrapers are tested
  against recorded fixtures in `tools/scrapers/fixtures/`; never hit live APIs in tests.
- Filter behaviour lives in `config/hunt.yaml`. Change patterns there, then add a test case
  in `tests/test_hunt_filter.py` for the posting sentence that motivated it.
- Statuses are `open`, `filtered` and `duplicate` (see `tools/db.py`). `tools/hunt.py dedupe`
  must stay idempotent: running it twice changes nothing.
- Be polite to sources: public endpoints only, a delay between requests, and never work
  around a site that blocks automated requests.
- `tools/fetch_jd.py` holds the politeness rules: once per URL (cached in `jd_fetches`), a
  delay per site, robots.txt, `blocked` and `robots` are never retried, 429 backs off, and
  a slow site gets a per-run cap (`SITE_RUN_CAPS`). Don't loosen them.
- Role-family rules live in `config/role_families.yaml` (order matters) and the skill
  vocabulary in `config/keywords.yaml`. Change a pattern there, then add the title or posting
  line that motivated it to `tests/test_role_family.py` or `tests/test_skills.py`.
- `classify_all`, `extract_all` and `skill_stats.compute` must stay repeatable like dedupe.
- Schema changes go in `db.MIGRATIONS` as a new version; never edit a released migration.
- Keep ARCHITECTURE.md current when modules, tables or design choices change.
- `USER_AGENT` in `tools/scrapers/ats_common.py` and the set of sources (including the
  vanshb03 list, whose rows never get text) are the owner's decisions: ask before changing them.
- The LLM fallback (`analyze --llm`) spends API credits: never run it without being asked.
  A plain `analyze` reuses its cached answers (`llm_family_cache`) and sends nothing.
- Resumes are personal data. `tools/resume.py` must not log, write, cache, store or send
  resume text anywhere (a test checks this), and there is deliberately no LLM step for
  resumes: one it cannot read gets a `Problem` telling the person what to change. Real
  resumes for evaluation go only in `eval/resumes/`, which is git-ignored; test fixtures
  are made-up people.
- The evidence weights live in `config/scoring.yaml`, including the length and recency
  numbers. Tests of the resume reader pass a fixed `today`; anything that reads dates
  must take `today` as an argument, never call `date.today()` deep inside.
- The reader follows the structure commercial resume parsers document (months of use and
  last-used date per skill, title and employer per job). Never describe it as replicating
  an ATS or as "ATS-accurate": vendors do not publish their weights.
- `.tmp/` is git-ignored. It holds fetched posting text that takes hours to collect politely,
  so don't delete `.tmp/jobs.db` casually. `notes/` is private and git-ignored.
