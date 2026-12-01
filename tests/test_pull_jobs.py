"""
Tests for pull_jobs.py. They use made-up boards and fake system answers only,
and never touch the internet.

    python3 -m unittest discover -s tests -v
"""

# csv and gzip read the outputs; os and tempfile give each test its own folder.
import csv
import gzip
import os
import sys
import tempfile
import unittest
import urllib.error
# mock swaps the real network calls for fakes.
from unittest import mock

# Let the tests import the scripts from the folder above this one.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pull_jobs as pj  # noqa: E402  (imported after the path change on purpose)

# Fake answers from the systems, by address.
ANSWERS = {
    "https://boards-api.greenhouse.io/v1/boards/exampleorg/jobs": {"jobs": [
        {"id": 11, "title": "Director of Evaluation", "absolute_url": "https://boards.greenhouse.io/exampleorg/jobs/11",
         "location": {"name": "Springfield, IL"}, "updated_at": "2026-11-20T10:00:00Z"},
        {"id": 12, "title": "Line Cook", "absolute_url": "https://boards.greenhouse.io/exampleorg/jobs/12",
         "location": {"name": "Springfield, IL"}, "updated_at": "2026-11-21T10:00:00Z"}]},
    "https://api.lever.co/v0/postings/examplefdn?mode=json": [
        {"id": "abc", "text": "Senior Data Analyst", "hostedUrl": "https://jobs.lever.co/examplefdn/abc",
         "categories": {"location": "Remote", "team": "Impact"}, "createdAt": 1764000000000,
         "workplaceType": "remote"}],
}


def fake_get_json(url, data=None, headers=None):
    """Stand-in for pull_jobs.get_json: serves ANSWERS, Workday pages, or fails like a missing board."""
    if url in ANSWERS:
        return ANSWERS[url]
    if url == "https://example.wd5.myworkdayjobs.com/wday/cxs/example/Careers/jobs":
        # Two pages of 20, then an empty page.
        offset = data["offset"]
        if offset >= 40:
            return {"jobPostings": []}
        return {"total": 40, "jobPostings": [
            {"title": f"Job {offset + i}", "externalPath": f"/job/Springfield/Job-{offset + i}_R{offset + i}",
             "locationsText": "Springfield, IL", "postedOn": "Posted Today"} for i in range(20)]}
    raise urllib.error.HTTPError(url, 404, "Not Found", None, None)


# Sample job_boards.csv rows.
BOARDS = [
    {"ein": "000000001", "name": "EXAMPLE ORG", "state": "IL", "size_tier": "A", "ats_platform": "greenhouse",
     "board_id": "exampleorg", "board_url": "https://boards.greenhouse.io/exampleorg", "careers_url": "", "source": "both"},
    {"ein": "000000002", "name": "EXAMPLE FOUNDATION", "state": "IL", "size_tier": "funder", "ats_platform": "lever",
     "board_id": "examplefdn", "board_url": "https://jobs.lever.co/examplefdn", "careers_url": "", "source": "website crawl"},
    {"ein": "GOV-example.gov", "name": "City of Example", "state": "IL", "size_tier": "B", "ats_platform": "workday",
     "board_id": "example/wd5/Careers", "board_url": "https://example.wd5.myworkdayjobs.com/Careers",
     "careers_url": "", "source": "website crawl"},
    # A board that fails: its jobs from the last run are kept.
    {"ein": "000000004", "name": "BROKEN BOARD ORG", "state": "IL", "size_tier": "C", "ats_platform": "greenhouse",
     "board_id": "brokenboard", "board_url": "https://boards.greenhouse.io/brokenboard", "careers_url": "", "source": "both"},
    # Jobs posted on the organization's own site aren't read here.
    {"ein": "000000005", "name": "OWN SITE ORG", "state": "IL", "size_tier": "C", "ats_platform": "site_page",
     "board_id": "", "board_url": "", "careers_url": "https://ownsite.org/careers", "source": "website crawl"},
]


class PullJobsTests(unittest.TestCase):

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.boards = os.path.join(self.dir, "job_boards.csv")
        with open(self.boards, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(BOARDS[0]))
            w.writeheader()
            w.writerows(BOARDS)
        self.out = os.path.join(self.dir, "jobs.csv.gz")
        self.relevant = os.path.join(self.dir, "relevant_jobs.csv")

    def run_main(self):
        with mock.patch.object(pj, "get_json", fake_get_json), mock.patch.object(pj.time, "sleep", lambda s: None), \
                mock.patch("builtins.print"):
            pj.main(["--boards", self.boards, "--out", self.out, "--relevant", self.relevant, "--no-samples"])
        with gzip.open(self.out, "rt", newline="") as f:
            return {r["job_key"]: r for r in csv.DictReader(f)}

    def test_full_run(self):
        jobs = self.run_main()
        # 2 Greenhouse + 1 Lever + 40 Workday jobs.
        self.assertEqual(len(jobs), 43)
        evaluation = jobs["greenhouse:exampleorg:11"]
        self.assertEqual(evaluation["relevant"], "evaluat")
        self.assertEqual(evaluation["senior"], "yes")
        self.assertEqual(evaluation["sector"], "nonprofit")
        analyst = jobs["lever:examplefdn:abc"]
        self.assertEqual((analyst["remote"], analyst["department"], analyst["posted"]), ("yes", "Impact", "2025-11-24"))
        workday = jobs["workday:example/wd5/Careers:R5"]
        self.assertEqual(workday["sector"], "government")
        self.assertEqual(workday["job_url"], "https://example.wd5.myworkdayjobs.com/Careers/job/Springfield/Job-5_R5")
        # relevant_jobs.csv holds only the relevant ones.
        with open(self.relevant, newline="") as f:
            self.assertEqual({r["title"] for r in csv.DictReader(f)}, {"Director of Evaluation", "Senior Data Analyst"})

    def test_second_run_keeps_first_seen_and_failed_boards(self):
        self.run_main()
        # Pretend the first run was a week ago, and the broken board had a job then.
        with gzip.open(self.out, "rt", newline="") as f:
            rows = list(csv.DictReader(f))
        for r in rows:
            r["first_seen"] = r["last_seen"] = "2026-11-01"
        rows.append(dict(rows[0], job_key="greenhouse:brokenboard:9", board_url="https://boards.greenhouse.io/brokenboard",
                         title="Evaluation Manager"))
        pj.write_jobs(self.out, rows, compress=True)
        jobs = self.run_main()
        # Still open: first_seen stays, last_seen moves to today.
        self.assertEqual(jobs["greenhouse:exampleorg:11"]["first_seen"], "2026-11-01")
        self.assertNotEqual(jobs["greenhouse:exampleorg:11"]["last_seen"], "2026-11-01")
        # The board failed this run: its job from last time is kept.
        self.assertIn("greenhouse:brokenboard:9", jobs)

    def test_neogov_feed(self):
        feed = """\ufeff<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0" xmlns:joblisting="http://www.neogov.com/namespaces/JobListing"><channel>
<item><guid>https://www.governmentjobs.com/careers/springfield/jobs/5550001-0</guid>
<link>https://www.governmentjobs.com/careers/springfield/jobs/5550001-0</link>
<title>Performance Management Analyst</title><pubDate>Fri, 13 Nov 2026 19:05:51 GMT</pubDate>
<joblisting:jobId>5550001</joblisting:jobId><joblisting:minimumSalary>80000</joblisting:minimumSalary>
<joblisting:maximumSalary>95000</joblisting:maximumSalary><joblisting:salaryInterval>Year</joblisting:salaryInterval>
<joblisting:department>City Manager's Office</joblisting:department>
<joblisting:location>Springfield, IL</joblisting:location></item></channel></rss>"""
        board = {"board_url": "https://www.governmentjobs.com/careers/springfield", "board_id": "springfield"}
        with mock.patch.object(pj, "fetch_text", lambda url, body=None, headers=None: feed):
            rows = pj.read_neogov(board)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual((r["job_key"], r["title"], r["salary"], r["posted"], r["department"]),
                         ("neogov:springfield:5550001", "Performance Management Analyst", "80000-95000 per year",
                          "2026-11-13", "City Manager's Office"))

    def test_usajobs(self):
        answer = {"SearchResult": {"SearchResultItems": [{
            "MatchedObjectId": "800001",
            "MatchedObjectDescriptor": {
                "PositionTitle": "Supervisory Program Evaluation Analyst",
                "PositionURI": "https://www.usajobs.gov/job/800001",
                "PositionLocationDisplay": "Washington, District of Columbia",
                "OrganizationName": "Office of the Secretary", "DepartmentName": "Department of Examples",
                "PublicationStartDate": "2026-11-20T00:00:00.0000",
                "PositionRemuneration": [{"MinimumRange": "139395.0", "MaximumRange": "181216.0",
                                          "Description": "Per Year"}],
                "UserArea": {"Details": {"RemoteIndicator": True}}}}]}}
        seen_headers = []

        def fake_fetch(url, body=None, headers=None):
            seen_headers.append(headers)
            return pj.json.dumps(answer)

        env = {"USAJOBS_API_KEY": "test-key", "USAJOBS_EMAIL": "test@example.com"}
        with mock.patch.dict(os.environ, env), mock.patch.object(pj, "fetch_text", fake_fetch), \
                mock.patch.object(pj.time, "sleep", lambda s: None):
            rows = pj.read_usajobs(dict(pj.USAJOBS_BOARD))
        # One opening, though every keyword's search returned it.
        self.assertEqual(len(rows), 1)
        r = pj.tag_job(rows[0], dict(pj.USAJOBS_BOARD))
        self.assertEqual((r["org_name"], r["salary"], r["remote"], r["sector"], r["posted"]),
                         ("Department of Examples", "139395-181216 per year", "yes", "government", "2026-11-20"))
        # The registered email goes in User-Agent, the key in Authorization-Key.
        self.assertEqual((seen_headers[0]["User-Agent"], seen_headers[0]["Authorization-Key"]),
                         ("test@example.com", "test-key"))

    def test_relevance_flags(self):
        board = {"board_url": "x", "org_names": ["X"], "ein": "1"}
        tagged = pj.tag_job(pj.job("x", "x", 1, "VP, Impact & Learning", ""), board)
        self.assertEqual((tagged["relevant"], tagged["senior"]), ("impact, learning", "yes"))
        self.assertEqual(pj.tag_job(pj.job("x", "x", 2, "Custodian", ""), board)["relevant"], "")


if __name__ == "__main__":
    unittest.main()
