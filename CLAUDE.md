# Notes for coding agents

Internship Radar is a tool for students: pick a role, paste a resume, and see eligible
internships with fit scores, the skills that role asks for most, and the resume's strengths
and gaps. This repo currently holds the postings pipeline (collect, filter, dedupe); see
README.md.

- Run the tests with `python -m pytest -q` before and after a change. Scrapers are tested
  against recorded fixtures in `tools/scrapers/fixtures/`; never hit live APIs in tests.
- Filter behaviour lives in `config/hunt.yaml`. Change patterns there, then add a test case
  in `tests/test_hunt_filter.py` for the posting sentence that motivated it.
- Statuses are `open`, `filtered` and `duplicate` (see `tools/db.py`). `tools/hunt.py dedupe`
  must stay idempotent: running it twice changes nothing.
- Be polite to sources: public endpoints only, a delay between requests, and never work
  around a site that blocks automated requests.
- `.tmp/` is disposable output and is git-ignored.
