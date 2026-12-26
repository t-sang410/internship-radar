# Internship Radar

A tool I'm building for students: pick the role you want (full-stack, backend, data,
ML, ...), paste your resume, and see

- the open internships you're eligible for, each with a fit score
- the skills postings for that role ask for most (Python 60%, TypeScript 25%, ...)
- where your resume is strong and where it's thin: a skill most postings want but you
  only list under coursework shows up as a big gap
- what to work on next: certificates and project ideas aimed at your biggest gaps

This repo has two parts so far: the postings pipeline with the analysis that turns
postings into "what does this role ask for", and a resume reader that scores how strongly
a resume backs up each skill. Matching the two is next.

`Python` · `SQLite` · `httpx` · `Playwright` · `pytest` (407 tests)

How the pieces fit together, the data model and the reasons behind the design are in
[ARCHITECTURE.md](ARCHITECTURE.md).

## What it does

| Step | Where | What happens |
|---|---|---|
| Collect | `tools/scrapers/` | Reads the public Greenhouse, Lever and Ashby job-board APIs for 129 companies, plus four GitHub internship lists (SimplifyJobs, vanshb03, a Canadian list and a Europe tracker). |
| Normalize | `tools/normalize.py`, `tools/level.py` | Cleans titles, locations, dates and salaries, and tags each role's level (intern, new grad, 1–2 years, senior). |
| Filter | `tools/hunt_filter.py`, `config/hunt.yaml` | Drops roles that aren't internships, past terms, and postings with eligibility lines an international student can't meet: citizens or PR only, security clearance, wage-subsidy programs, or no visa sponsorship outside Canada. |
| Dedupe | `tools/hunt.py` | Merges the same role from different sources (same company, cleaned title and region), keeping the copy with the real posting text. |
| Store | `tools/db.py` | Everything goes into SQLite (`.tmp/jobs.db`) with a status: `open`, `filtered` (with the reason) or `duplicate` (pointing at the kept row). |
| Fetch text | `tools/fetch_jd.py` | GitHub-list rows arrive without the posting text. Each posting page is fetched once, cached by URL, with a delay per site, a robots.txt check, and a back-off when a site says slow down. |
| Role family | `tools/role_family.py`, `config/role_families.yaml` | Sorts each posting into one of ten role families (full-stack, backend, frontend, mobile, data science, ML/AI, data engineering, QA/test, DevOps/cloud, embedded) by ordered title rules. Generic titles go to a "general" bucket instead of being guessed. |
| Skills | `tools/skills.py`, `config/keywords.yaml` | Finds the skills each posting mentions and whether they sit under requirements or nice-to-haves. Short names like Go, R and C only count next to other languages. |
| Skill demand | `tools/skill_stats.py` | For each role family, the share of postings that mention each skill, with the number of postings behind it. Families with fewer than 30 postings say "not enough data". |
| Read a resume | `tools/resume.py`, `config/scoring.yaml` | Splits a resume (plain text) into sections and into separate jobs and projects, reads each job's title, employer and dates, and finds skills with the same vocabulary the postings use. Each skill gets what commercial resume parsers report (where it was found, months of use, last used) and an evidence score from 0 to 1: used at a job up to 1.0 (0.78 for a four-month internship, in full from a year), in a project 0.6, coursework 0.3, only in a skills list 0.2, plus 0.15 for each further job or project, and less if it was last used more than two years ago. The resume is handled in memory and never stored, logged or sent anywhere. A resume it cannot read (unrecognised headings, jobs without dates or with years only) is not guessed at: it says what could not be read and what to change. |
| Measure | `eval/` | A labelling script for hand-labelling a random sample of postings, and a command that prints the classifier's accuracy against those labels. For resumes, a command that prints section accuracy, skill precision and recall, and how many job titles, employers and dates were read right, against hand-labelled resumes. |

A full run on 2026-12-25 read about 28,900 postings from the seven sources and kept the
3,444 that are technical internships. 1,339 of those have their posting text so far, which
comes to 1,139 distinct roles at 460 companies.

### What the data says so far

Five of the ten role families have enough postings for a table today (ML/AI, data science,
embedded, data engineering and full-stack). The rest print "not enough data"; backend (27)
and DevOps/cloud (22) are the closest to the 30 needed. Generic titles like "Software
Engineer Intern" have been sorted by their posting text with the optional LLM step. Those
answers have not been checked against hand labels yet, and the full-stack table leans on
them: 20 of its 31 postings were placed by the LLM. Each table's header shows that count.

```
ML / AI (N = 261 postings with text, from 139 companies; 20 placed by the LLM step)
  skill                          mentioned   in requirements
  Python                          72% (188)        44% (116)
  Machine Learning                68% (177)        36% ( 95)
  LLM                             46% (120)        16% ( 41)
  AI agents                       39% (101)        12% ( 32)
  PyTorch                         36% ( 95)        21% ( 55)
  Deep Learning                   27% ( 71)        14% ( 36)

Backend (N = 27 postings with text, from 21 companies; 19 placed by the LLM step)
  not enough data: need at least 30 postings
```

"Mentioned" counts a skill anywhere in the posting; "in requirements" counts it only under
a requirements heading. These are early numbers from one day's postings.

## Quick start

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium   # only for tools/fetch_jd.py on JS-rendered pages

.venv/bin/python -m tools.hunt discover --dry-run  # scrape and filter, write nothing
.venv/bin/python -m tools.hunt discover            # scrape -> SQLite -> .tmp/hunt/open_<time>.json
.venv/bin/python -m tools.hunt refilter            # re-run the filter after editing config/hunt.yaml
.venv/bin/python -m tools.hunt fetch-text          # fetch posting text for GitHub-list rows (slow on purpose)
.venv/bin/python -m tools.hunt fetch-text --site myworkdayjobs.com   # one site only
.venv/bin/python -m tools.hunt fetch-text --browser --retry thin     # render pages whose text is built by JavaScript
.venv/bin/python -m tools.hunt analyze             # role families, skills, and the per-family skill table
.venv/bin/python -m tools.skill_stats --family ml_ai --top 20
.venv/bin/python -m eval.label_role_family         # hand-label postings to measure the classifier
.venv/bin/python -m eval.role_family               # print classifier accuracy
.venv/bin/python -m tools.resume my_resume.txt     # sections, skills and evidence scores for one resume
.venv/bin/python -m eval.resume                    # resume reader vs hand-labelled resumes (eval/resumes/, private)
.venv/bin/python -m pytest -q
```

`discover --sources greenhouse,simplify` runs only some sources. No API keys are needed.
`analyze --llm` is optional: it asks Claude Haiku about postings whose title names no
specialty, which needs `pip install anthropic` and an API key, and costs credits. Its
answers are saved, so a later plain `analyze` reuses them and sends nothing.

## Configuration

| File | What it controls |
|---|---|
| `config/companies.yaml` | Companies to scrape (`board_token` for Greenhouse, Lever or Ashby) and their tier. `tier-only` entries let big names from the GitHub lists through. |
| `config/hunt.yaml` | The filter: internship title patterns, eligibility and sponsorship phrases, and which company tiers count in each region. |
| `config/role_families.yaml` | The role families and the ordered title rules that assign them. |
| `config/keywords.yaml` | The skill vocabulary: aliases, case rules, and the context rules for short names. |
| `config/scoring.yaml` | How much a skill counts by where it appears on a resume, for how long and how recently. |

## How the filter decides

It only removes what is clearly out. A posting that says "Canadian citizens and
permanent residents only" is filtered; one that says "citizens preferred, international
students welcome" is kept. Hedged lines ("may require access to export-controlled
information") are kept too, because an export licence can cover a non-U.S. person. The
reason for every filtered row is stored, so `refilter` after a config change shows
exactly what moved.

## Being polite to the sources

Board APIs are public and read once per run, with a pause between companies. GitHub lists
are read from their raw README or JSON files.

Posting pages are fetched once each and the result is cached, so a second run only asks
for postings that are new. Requests are spaced per site, robots.txt is obeyed, and a page
that refuses (401, 403 or a bot check) is recorded and left alone. On a 429 the fetcher
waits as long as the server asks, slows down for that site, and stops asking it for the
rest of the run. Pages that can't be fetched politely are simply missing from the skill
tables.

## Layout

```
tools/
  scrapers/        greenhouse, lever, ashby, simplify (+ vanshb03), github_md (Canadian list), europe
  normalize.py     titles, locations, dates, salaries
  level.py         intern / new grad / 1-2 years / senior
  hunt_filter.py   the eligibility filter
  hunt.py          discover, dedupe, export, refilter
  db.py            SQLite schema, migrations and upsert
  fetch_jd.py      fetch posting text: one URL, or every stub row (cached, throttled)
  role_family.py   role family from the title, by ordered rules
  llm_family.py    optional LLM fallback for generic titles (cached, capped)
  skills.py        skills per posting, required vs nice-to-have
  skill_stats.py   per-family skill demand table
  resume.py        read a resume: sections, jobs (title, employer, dates), evidence per skill
eval/              hand-labelling script, classifier accuracy, resume-reader accuracy
config/            companies, filter rules, role families, skill vocabulary, evidence weights
tests/             pytest; recorded API fixtures in tools/scrapers/fixtures/, others in tests/fixtures/
```

## Licence

MIT
