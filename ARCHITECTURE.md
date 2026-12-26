# Architecture

How Internship Radar is put together: what each file does, how they call each other, what
is stored, and why it is built this way. This describes the code as it is today. The parts
still to come are listed at the end.

## What the project does

A student picks a target role and pastes a resume. The tool shows the internships they
are eligible for, the skills that role's postings ask for most, and where the resume is
strong or thin against that demand.

The repository holds two sides so far. The posting side:

1. **Collect** internship postings from public job boards and curated GitHub lists.
2. **Filter** them for eligibility (stored with a reason) and **merge** duplicates.
3. **Fetch** the real posting text for list rows, which arrive as three-line stubs.
4. **Classify** each posting into a role family.
5. **Extract** the skills each posting mentions, and whether they are required or nice to have.
6. **Count**, per role family, the share of postings that mention each skill.

And the resume side, which reads a resume given as text and keeps nothing:

7. **Split** the resume into sections (experience, projects, education, skills and so on)
   and into separate jobs and projects, and read each job's title, employer and dates.
8. **Score** the evidence for each skill, from 0 to 1, by where it appears, in how many
   jobs and projects, for how many months at jobs, and how recently.

The two sides share one skill vocabulary, so a posting's "Python" and a resume's "Python"
are the same thing. Matching them (fit scores, strengths and gaps) is not built yet.

## Data flow

```mermaid
flowchart TD
    subgraph sources [Public sources]
        B[Greenhouse / Lever / Ashby<br/>board APIs, 129 companies]
        L[Four GitHub internship lists<br/>rows are stubs: no posting text]
    end

    B --> S[tools/scrapers/*]
    L --> S
    S -->|raw rows| H[tools/hunt.py<br/>discover]

    H --> N[normalize.py + level.py<br/>clean title, dates, key, level]
    N --> F[hunt_filter.py<br/>eligibility verdict]
    F --> DBJ[(jobs)]
    H -->|dedupe| DBJ

    DBJ -->|stub rows| FJ[fetch_jd.py<br/>once per URL, throttled,<br/>robots.txt, back off on 429]
    FJ --> C[(jd_fetches<br/>cache by URL)]
    FJ -->|real text| DBJ
    FJ -.->|then refilter| F

    DBJ --> RF[role_family.py<br/>title rules]
    RF -.->|generic titles only,<br/>optional| LLM[llm_family.py<br/>Claude Haiku, cached by jd_hash]
    RF --> PF[(posting_facts)]

    DBJ --> SK[skills.py<br/>vocabulary + sections<br/>+ boilerplate removal]
    SK --> PS[(posting_skills)]

    PF --> ST[skill_stats.py<br/>one posting per company + title<br/>N >= 30 or 'not enough data']
    PS --> ST
    ST --> RS[(role_skill_stats<br/>role_family_counts)]

    PF --> EV[eval/role_family.py<br/>accuracy vs hand labels]
    LAB[eval/label_role_family.py<br/>hand labels CSV] --> EV

    KW[config/keywords.yaml<br/>one skill vocabulary] --> SK
    KW --> RES
    CV[A resume as text<br/>in memory only, never stored] --> RES[resume.py<br/>sections, then jobs and projects]
    RES -.->|headings or dates missing| PROB[problems: what could not be read<br/>and what to change]
    RES --> EVID[evidence per skill, 0 to 1<br/>weights in config/scoring.yaml]
    RES --> EVR[eval/resume.py<br/>section accuracy,<br/>skill precision and recall]
```

The same thing as commands:

```bash
python -m tools.hunt discover        # collect, normalize, filter, store, dedupe
python -m tools.hunt fetch-text      # real text for list stubs, then re-run the filter
                                     #   --site myworkdayjobs.com --limit 10: one site, a few postings
python -m tools.hunt analyze         # role family + skills + the per-family table
python -m eval.label_role_family     # hand-label a random sample of postings
python -m eval.role_family           # classifier accuracy against those labels

python -m tools.resume my_resume.txt # sections, skills and evidence scores for one resume
python -m eval.resume                # the resume reader against hand-labelled resumes
```

## Modules

| File | Job | Called by | Calls |
|---|---|---|---|
| `tools/scrapers/ats_common.py` | Shared HTTP client, HTML-to-text, the base class for one-request-per-company board scrapers | the three board scrapers, `fetch_jd` | `config/companies.yaml` |
| `tools/scrapers/greenhouse.py`, `lever.py`, `ashby.py` | Parse one board API response into raw rows with real posting text | `hunt.discover` | `ats_common` |
| `tools/scrapers/simplify.py`, `github_md.py`, `europe.py` | Parse four GitHub lists into raw rows. These rows are stubs (terms, sponsorship note, category) | `hunt.discover` | `ats_common`, `hunt_filter` |
| `tools/normalize.py` | Clean a raw row: normalized title, `upsert_key` (company + title + location), `jd_hash`, dates, salary | `hunt.process_raw`, `fetch_jd`, `llm_family` | none |
| `tools/level.py` | Tag a row intern / new grad / 1–2 years / senior | `hunt.process_raw` | none |
| `tools/hunt_filter.py` | The eligibility filter: title gate, past terms, citizenship and clearance lines, sponsorship, region and company tier. Returns a verdict with a reason | `hunt`, scrapers, `skills` (company-name normalizing) | `config/hunt.yaml`, `config/companies.yaml` |
| `tools/db.py` | SQLite schema, versioned migrations, `upsert_job`, scraper-run log | everything that stores | none |
| `tools/hunt.py` | The command-line entry point and orchestrator: `discover`, `refilter`, `dedupe`, `fetch-text`, `analyze` | you | all of the above and below |
| `tools/fetch_jd.py` | Fetch one posting's text, and `backfill` every stub row. Holds the politeness rules | `hunt.fetch_text` | `db`, `normalize`, `ats_common`, `lever` parser |
| `tools/role_family.py` | Role family from the title, by ordered rules. Hands generic titles to a fallback if one is given | `hunt.analyze`, `eval` | `config/role_families.yaml`, `db` |
| `tools/llm_family.py` | The optional fallback: asks Claude Haiku for a family, constrained to a JSON schema, cached, capped | `hunt.analyze` (new requests only with `--llm`) | `role_family`, `db`, `normalize`, the `anthropic` package |
| `tools/skills.py` | Find skills in posting text, mark required / nice / other, drop company boilerplate | `hunt.analyze`, `eval.label_role_family` | `config/keywords.yaml`, `db`, `hunt` (dedupe key), `hunt_filter` |
| `tools/skill_stats.py` | Per family: N, number of companies, and the share of postings mentioning each skill. Prints the table | `hunt.analyze`, you | `db`, `hunt`, `role_family`, `skills` |
| `eval/label_role_family.py` | Interactive hand-labelling of a random sample | you | `skill_stats.population`, `skills`, `role_family` |
| `eval/role_family.py` | Accuracy, per-family precision and recall, common mix-ups | you | `eval/labels.py`, `role_family`, `db` |

| `tools/resume.py` | Read one resume (text): section headings, jobs and projects with title, employer and dates, skills per section, and per skill an evidence score, months of use and last-used date; a list of problems when it cannot be read. Stores nothing, sends nothing | you, `eval/resume.py` | `skills` (vocabulary and matcher), `config/scoring.yaml` |
| `eval/resume.py` | Section accuracy, skill precision/recall, and how many job titles, employers and dates were read right, against hand-labelled resumes; writes an empty labels template | you | `resume`, `skills` |

`tools/hunt.py` imports the analysis modules inside its functions, so `skills.py` and
`skill_stats.py` can import `hunt` for the dedupe key without an import cycle.

Configuration is data, not code:

| File | Controls |
|---|---|
| `config/companies.yaml` | Which boards to read, and each company's tier |
| `config/hunt.yaml` | Every pattern the eligibility filter uses |
| `config/role_families.yaml` | The families and the ordered title rules |
| `config/keywords.yaml` | The skill vocabulary: aliases, case rules, context rules, which terms are too broad to count |
| `config/scoring.yaml` | The evidence weights: how much a skill counts by where it appears on a resume, for how long and how recently |

## Data model

SQLite, one file (`.tmp/jobs.db`, git-ignored). `tools/db.py` keeps a schema version and
applies each migration once, so an existing database keeps its rows when tables are added.

| Table | One row per | Key columns |
|---|---|---|
| `jobs` | posting from one source | `upsert_key` (unique), `company`, `title`, `location`, `jd_text`, `jd_hash`, `source`, `region`, `company_tier`, `status`, `status_reason`, seen dates |
| `scraper_runs` | run of one source | counts, errors, duration, status |
| `jd_fetches` | posting URL ever fetched | `url` (primary key), `status`, `method`, `http_status`, `text`, `fetched_at` |
| `posting_facts` | posting | `role_family`, `family_method` (`title_rule` / `llm` / `default`), `family_rule`, `jd_hash` |
| `posting_skills` | posting × skill | `section` (`required` / `nice` / `other`, the strongest seen), `mentions` |
| `role_skill_stats` | family × skill | `n_postings`, `n_mentioned`, `n_required`, `pct` |
| `role_family_counts` | family | `n_postings`, `n_companies`, `n_llm` (postings the LLM fallback placed; added in schema version 3) |
| `llm_family_cache` | distinct posting text sent to the LLM | `jd_hash` (primary key), `model`, `role_family` |

**Posting status** (`jobs.status`):

| Status | Meaning |
|---|---|
| `open` | passed the eligibility filter and is the kept copy of its role |
| `filtered` | failed the filter; `status_reason` says why |
| `duplicate` | the same role from another source; `status_reason` names the kept row |

**Fetch status** (`jd_fetches.status`):

| Status | Meaning | Tried again? |
|---|---|---|
| `ok` | text fetched and written to the posting | no |
| `thin` | page loaded but had too little text (usually built by JavaScript) | only on request |
| `mismatch` | plenty of text, but not about this posting (often a careers home page after the role closed) | only on request |
| `gone` | 404 / 410, or no longer on the company's board | only on request |
| `error` | network failure or an unexpected status | only on request |
| `robots` | robots.txt does not allow it | never |
| `blocked` | 401 / 403, or a bot-check page | never |
| `rate_limited` | 429: the site said slow down | yes, on the next run |

## Design choices, and why

**Rules first, a measured LLM second.** Role families come from ordered title rules in a
YAML file. Rules are free, instant, and explainable: each decision stores the rule that
made it. About 30% of internship titles name no specialty ("Software Engineer Intern");
those go to a `general_swe` bucket rather than being guessed. An optional LLM step can
read the posting text for exactly those rows. New requests are off by default (`--llm`
turns them on), and its answers are constrained to the known family ids, cached by the hash
of the text, and capped per run. Every later `analyze` reuses the cached answers without
sending anything, so a run without `--llm` gives the same tables as the run with it.
Whether it helps is a number, not an opinion: `eval/role_family.py` reports accuracy per
decision method against hand labels.

**Twelve buckets, ten families.** The product offers ten role families. The classifier
also has `general_swe` and `other` (hardware, security, product, quant). Forcing every
posting into the ten would put wrong postings inside each family and bend its percentages.

**Statistics from every posting, eligibility only for listings.** The eligibility filter
answers "can this student take this job?". The skill tables answer "what do employers
ask for?". A posting that requires citizenship still tells you what backend interns are
expected to know, so `skill_stats` counts every internship posting with real text,
whatever its status.

**One posting per company and title.** The same role listed in five cities, or on a
board and two lists, is one data point. `skill_stats.population` groups by the dedupe key
without the region and keeps the copy with the most text.

**N ≥ 30, or "not enough data".** With ten postings, one posting moves a percentage by
ten points. A family below 30 prints its N and no percentages. The number of companies is
printed beside N, because many postings from few employers say less about the market.

**Company boilerplate is not demand.** A line that repeats across at least half (and at
least three) of a company's different roles is its "about us" text, not a requirement of
the role, so it is skipped unless it sits under a requirements or nice-to-have heading. A
skill that is the company's own name is ignored for that company.

**Short skill names need context.** "Go", "R" and "C" are ordinary words and letters.
They count only when the same line also names another language or a word like
"programming". Names that are also English words ("Excel", "Spark", "Swift", "React")
match case-sensitively. Each rule was written against a real posting line, and that line
is a test.

**Required vs nice-to-have by section.** Postings are read line by line; a heading such
as "Requirements" or "Nice to have" sets the section until the next known heading, and a
line that says "preferred" or "is a plus" is nice-to-have wherever it is. Each skill keeps
the strongest section it appeared in.

**Polite fetching is part of the design.** Each URL is fetched once and the outcome is
cached, good or bad. Requests are spaced per *site* (the registrable domain: every
company's Workday board is a subdomain of one service that counts requests across all of
them). robots.txt is checked on every hop of a redirect and its Crawl-delay obeyed. A 401/403 or bot-check page is
final and is never retried another way. A 429 makes the fetcher wait as long as the server
asks, halve its pace for that site, and stop asking that site after a second 429 until a
later run. A site that has shown it needs more room gets its own starting delay and a cap
on postings per run (Workday: one request a minute, 5 postings a run). Because every URL
is fetched only once, a small budget per run still works through a backlog over several
days. When a cap means only some of a site's postings can be fetched, `hunt.fetch_priority`
puts postings from role families that have no skill table yet first, then generic software
titles, then the rest. Headless Chromium is opt-in (`--browser`) and used only when a page loaded normally and its
text is built by JavaScript. The browser visit waits its turn like any other request, a bot
check that only appears in the browser is recorded as `blocked`, and a browser that cannot
start stops the run instead of being written down as a failure of each page.

**Idempotent steps.** `dedupe`, `classify_all`, `extract_all` and `compute` each replace
their own output and give the same result when run twice on the same data. A daily job can
then be re-run after a failure without cleaning up first.

**SQLite now, Postgres later.** One writer on one laptop, nothing to install, and a fresh
database per test in milliseconds. Postgres arrives with the API and Docker, when several
processes need to write at once. Until then migrations are plain SQL scripts keyed by
schema version, which is the same shape they will have in Postgres.

**Configuration in YAML.** Filter phrases, family rules and the skill vocabulary change
far more often than the code that applies them, and each change should come with the
posting sentence that motivated it as a test.

**Evidence is scored by where a skill appears, not whether.** A skill named only in a
skills list is a claim (0.2); the same skill used at a job is a track record (up to 1.0).
A project counts 0.6 and coursework 0.3, and each further job or project that uses the
skill adds 0.15, up to 1.0. The weights are judgement calls, so they live in
`config/scoring.yaml` with their reasons and can be changed without touching code. Each
score comes with a plain reason ("1 job (4 months), 2 projects, skills list") so it can be
shown to the person and argued with.

**Each skill also gets months of use and a last-used date, as commercial parsers report.**
The documented output of a commercial resume parser (Textkernel's) is, per skill, where it
was found, how many months it was used and when it was last used. The reader produces the
same three facts. Months are the calendar months of the jobs that mention the skill, with
overlapping jobs counted once; last used is the end of the latest dated job, project or
activity that mentions it. Both stop at today, so a job "to Present" or one ending next
year counts only what has happened. They feed the score in two places: a job's base is
scaled by length (one month 0.7, four months 0.78, a year or more in full), and a skill
last used more than two years ago is reduced, down to half at six years. This follows the
structure parsers and matching engines document. The numbers are this project's own: no
vendor publishes its weights, and there is no single "ATS score" to copy.

**Job title, employer and dates come from each job's heading lines.** Dates are read
first and taken out (month and year, numeric months, terms such as "Summer 2026", year
ranges, "Present"). What is left is split on dashes, pipes, commas and wide gaps, places
are dropped ("Vancouver, BC", "Remote"), and the title is the piece that ends with a
title noun such as Intern, Engineer or Assistant; the employer is the first other piece.
The title is kept because matching a resume to a posting will compare job titles as well
as skills. A title with no title noun is left unread, not guessed.

**The resume reader uses rules, with headings as the anchor.** A section heading is a
short line made only of heading words, so "Work Experience" starts a section and
"Experience building REST APIs" does not. Jobs and projects are split on their title lines,
with wrapped bullets kept with their bullet. Rules are free, instant and explainable, and
they keep the resume on the machine.

**A resume the rules cannot read is reported, not guessed at.** There is no LLM step for
resumes. When headings are not recognised, when jobs carry no dates or only years, or
when a section reads as one block, `resume.problems()` says so in plain words and says
what to change. A job without dates is counted at the minimum length.
An earlier version handed such resumes to an LLM to find the sections; it was removed
because the honest and more useful answer is to tell the person. Commercial resume
parsers, which most employers' applicant tracking systems rely on, depend on the same
cues, so a resume this tool cannot read is one to fix, not to work around.

**A resume is never stored.** `tools/resume.py` takes text and returns a result; it has no
database access, writes no file, logs nothing and calls no API, and a test fails if that
changes. The only resumes on disk are the hand-labelled ones used for evaluation, in
`eval/resumes/`, which is git-ignored.

**Privacy and limits.** The database, with posting text, stays local and git-ignored;
full posting text is never published. Only public endpoints are read, and no source that
blocks automated requests is worked around.

## Testing

`python -m pytest -q` runs everything offline. Scrapers parse recorded API responses.
The fetcher runs against a fake HTTP transport with a fake clock, so the throttle,
robots.txt handling, 429 back-off and the cache are tested without a network or a real
delay. The LLM wrapper is tested with a fake client. Classifier, extractor and statistics
tests use small hand-written postings, and the awkward cases are real posting lines.
The resume reader is tested on made-up resumes (no real person's resume is in the repo),
including one hand-labelled the way a person would label it, so the eval's own arithmetic
is checked against labels that disagree with the tool.

## Known limits

- Section detection depends on headings it recognises; a posting with unusual headings
  has all its skills counted as "mentioned" and none as "required".
- Skill matching is vocabulary-based: a skill missing from `config/keywords.yaml` is not
  counted, and a degree line ("a degree in Statistics") counts as a mention.
- Pages that disallow crawlers or sit behind a bot check are not fetched, so employers on
  those systems are under-represented. Pages that need JavaScript are only read when
  `fetch-text --browser` is run (2026-12-26: 237 of 258 such pages rendered).
- One list (vanshb03) links every posting through a short-link host whose robots.txt
  disallows crawlers, so its 1,185 rows never get text and never count in a skill table.
  The list is kept as a source anyway: on 2026-12-26, 140 of the 659 open roles appeared on
  no other source.
- A rendered page can belong to a posting that has closed: some sites keep the description
  up under a "no longer available" banner (7 of 237 rendered pages). Those still count in
  the skill tables, and nothing yet marks the posting as closed.
- Workday postings mostly have no text. Workday answered 429 at one request every 2 seconds
  and at one every 10 seconds; at one a minute it answered 11 requests and then refused.
  The fetcher now asks it for 5 postings a run, short role families first, so the backlog
  (about 575 postings at about 240 employers on 2026-12-25) shrinks slowly if at all, and
  large employers that use Workday count for less in the tables than they should.
- The resume reader has not been measured on real resumes yet. `eval/resume.py` is built
  and tested, but `eval/resumes/` is empty until resumes are hand-labelled.
- It only finds what is written. "Trained a PyTorch model to classify camera frames" gives
  PyTorch, and neither Machine Learning nor Computer Vision.
- Headings must be made of known heading words; a resume with inventive headings ("Things
  I've built") is read as one block, where every skill scores as a bare claim. The person
  is told which headings to use.
- Splitting jobs and projects relies on bullets, dates and blank lines. A resume pasted as
  one unbroken paragraph per section counts as one job or project.
- Three evidence weights (activities, certifications, summary lines) were not in the
  original design and were set by analogy. The length and recency numbers were added later
  and are also judgement calls; none of them has been checked against real resumes.
- Months of use count the whole job for every skill the job mentions, whether the skill
  was used daily or once. Projects carry no months, only a last-used date, and a project
  dated with a year alone is taken to run to the end of that year.
- Year-only dates give a rough length ("2024 - 2026" counts as 24 months) and a single
  year gives none. "Spring" is read as January to April, which is wrong for schools whose
  spring term is May to August.
- Titles are recognised by a list of title nouns, so an unusual title ("Platform
  Wrangler") is not read, and a team name after the title can be taken for the employer.
  How often this happens on real resumes is not measured yet.
- Without the LLM fallback, roles with generic titles stay in `general_swe`, which keeps
  full-stack, backend, frontend and mobile small. With it (388 postings read by
  2026-12-26, 187 moved out of `general_swe`), those families are larger, but its answers
  have not been measured against hand labels yet, and some tables depend on them heavily:
  20 of the 31 full-stack postings and 19 of the 27 backend postings were placed by it.
  Each table's header says how many of its postings the LLM placed.

## Not built yet

Matching a resume against postings (fit scores, the role skill table beside the resume's
evidence, strengths and gaps), the certificate and project suggestions, the API, Docker,
CI, the web front end, and the move to Postgres.
