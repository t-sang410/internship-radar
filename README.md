# Internship Radar

A tool I'm building for students: pick the role you want (full-stack, backend, data,
ML, ...), paste your resume, and see

- the open internships you're eligible for, each with a fit score
- the skills postings for that role ask for most (Python 60%, TypeScript 25%, ...)
- where your resume is strong and where it's thin: a skill most postings want but you
  only list under coursework shows up as a big gap
- what to work on next: certificates and project ideas aimed at your biggest gaps

This repo has the first part, the postings pipeline that everything else is built on.
The resume analysis is in progress.

`Python` · `SQLite` · `httpx` · `Playwright` · `pytest` (163 tests)

## What it does

| Step | Where | What happens |
|---|---|---|
| Collect | `tools/scrapers/` | Reads the public Greenhouse, Lever and Ashby job-board APIs for 129 companies, plus four GitHub internship lists (SimplifyJobs, vanshb03, a Canadian list and a Europe tracker). |
| Normalize | `tools/normalize.py`, `tools/level.py` | Cleans titles, locations, dates and salaries, and tags each role's level (intern, new grad, 1–2 years, senior). |
| Filter | `tools/hunt_filter.py`, `config/hunt.yaml` | Drops roles that aren't internships, past terms, and postings with eligibility lines an international student can't meet: citizens or PR only, security clearance, wage-subsidy programs, or no visa sponsorship outside Canada. |
| Dedupe | `tools/hunt.py` | Merges the same role from different sources (same company, cleaned title and region), keeping the copy with the real posting text. |
| Store | `tools/db.py` | Everything goes into SQLite (`.tmp/jobs.db`) with a status: `open`, `filtered` (with the reason) or `duplicate` (pointing at the kept row). |

So far it has stored about 6,000 postings.

## Quick start

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m playwright install chromium   # only for tools/fetch_jd.py on JS-rendered pages

.venv/bin/python -m tools.hunt discover --dry-run  # scrape and filter, write nothing
.venv/bin/python -m tools.hunt discover            # scrape -> SQLite -> .tmp/hunt/open_<time>.json
.venv/bin/python -m tools.hunt refilter            # re-run the filter after editing config/hunt.yaml
.venv/bin/python -m tools.fetch_jd <url>           # fetch one posting's text (for GitHub-list rows)
.venv/bin/python -m pytest -q
```

`discover --sources greenhouse,simplify` runs only some sources. No API keys are needed.

## Configuration

| File | What it controls |
|---|---|
| `config/companies.yaml` | Companies to scrape (`board_token` for Greenhouse, Lever or Ashby) and their tier. `tier-only` entries let big names from the GitHub lists through. |
| `config/hunt.yaml` | The filter: internship title patterns, eligibility and sponsorship phrases, and which company tiers count in each region. |
| `config/keywords.yaml` | A skill vocabulary with aliases, the starting point for the skill extractor. |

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

## Layout

```
tools/
  scrapers/        greenhouse, lever, ashby, simplify (+ vanshb03), github_md (Canadian list), europe
  normalize.py     titles, locations, dates, salaries
  level.py         intern / new grad / 1-2 years / senior
  hunt_filter.py   the eligibility filter
  hunt.py          discover, dedupe, export, refilter
  db.py            SQLite schema and upsert
  fetch_jd.py      fetch one posting's text (HTTP first, headless Chromium if needed)
config/            companies, filter rules, skill vocabulary
tests/             pytest, with recorded API fixtures in tools/scrapers/fixtures/
```

## Licence

MIT
