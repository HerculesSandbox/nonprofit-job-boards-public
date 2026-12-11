# Project notes

Working notes for Claude and the repo owner. Claude reads this at the start of every session and
updates it before finishing, so the next session starts from full detail instead of a compressed
chat summary.

**This repo is public.** Notes stay technical: no names of people, no employers, no locations or
search criteria tied to anyone. Personal settings live in GitHub secrets (see below).

Keep entries short and dated. When something is settled, move it from "Open questions" to
"Decisions". When a to-do is finished, delete it and add one line to the session log.

## Where things stand (11 Dec 2026)

- Pipeline stages, in order (details in README.md):
  1. `build_orgs.py`: nonprofit list from the IRS Business Master File plus 990 e-file XML
     (about 103,000 organizations).
  2. `find_websites.py`: websites from Wikidata and domain guessing.
  3. `build_gov.py`: government employers (CISA .gov list, school districts, Census tiers;
     about 14,500).
  4. `find_boards.py`: crawls websites for ATS job boards.
  5. `reverse_boards.py`: Common Crawl reverse search for boards, matched back to organizations.
  6. `pull_jobs.py`: about 25 readers plus the USAJOBS API.
  7. `shortlist.py`: hard filters (settings from secrets).
- Last main run (early Dec): about 183,000 open jobs, about 10,500 confirmed ATS boards plus about
  30,000 organizations' own careers pages.
- Open pull request: **#16 Save full posting text for senior relevant jobs (stage 4b)**
  (`fetch_descriptions.py`), waiting for review.

## Decisions

- Kept separate from any other job-finder project, in its own repo.
- Public repo so GitHub Actions minutes are free; history was scrubbed of personal details.
  An older private repo is kept only as an archive.
- Everything that touches the IRS, Census, Common Crawl, Wikidata or USAJOBS runs in GitHub
  Actions, because Claude's sandbox can't reach those sites.
- Builds push output to `results/...` side branches, never straight to `main`.
- Standard library only, Python 3.8 compatible; tests use sample data and never the internet.
- Government employers (local, state and federal) are included.
- Never drop a job just because it has no salary listed.
- Fit scoring happens outside this repo (a separate ranking model), not in the pipeline code.

## Secrets used (names only)

`EXCLUDE_NAMES`, `USAJOBS_API_KEY`, `USAJOBS_EMAIL`, `SHORTLIST_STATES`, `SHORTLIST_MIN_PAY`.
They could be plain Actions variables, but variables are readable in a public repo, so they're
secrets.

## Terms

- **API vs scraping.** Calling a published data address that returns JSON is *using an API*.
  *Scraping* is reading a web page's HTML that was meant for people. Most readers use APIs; own-site
  careers pages would be scraped.
- **ATS (applicant tracking system).** Software for job postings and applications (Greenhouse,
  Workday, Paycom and so on). An organization's **board** is its page on one.
- **Reader.** Code in `pull_jobs.py` that pulls jobs from one ATS into the shared columns.
- **Business Master File (BMF).** The IRS list of every tax-exempt organization.
- **NTEE code.** The IRS category for a nonprofit's field (health, human services and so on);
  used to pick which organizations to include.
- **Common Crawl.** A free, public archive of web pages; searched in reverse to find which
  organizations link to a job board.
- **Side branch / results branch.** A branch a workflow pushes output to, so `main` stays clean.

## To-do

- [ ] Review and merge PR #16 (full posting text).
- [ ] Add more readers: Paycom is the largest system not read yet.
- [ ] Decide how to read the ~30,000 own-site careers pages.
- [ ] Look at **Adzuna**, a free aggregator API that searches many job boards at once, as an
      extra discovery source.

## Open questions

- Should the shortlist output move to a private repo instead of a side branch here?

## Session log

- 2026-12-11: Created this notes file and the CLAUDE.md rule to read and update it.
