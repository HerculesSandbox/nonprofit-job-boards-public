"""
Tests for fetch_descriptions.py. They use made-up postings only and never touch the internet.

    python3 -m unittest discover -s tests -v
"""
import csv                 # write a sample relevant_jobs.csv
import gzip                # read and write the sample cache file
import json                # build sample API answers and cache lines
import os                  # paths
import sys                 # import path
import tempfile            # a scratch folder per test
import unittest            # the test framework
from unittest import mock  # replace network calls with canned answers

# Let the tests import the scripts from the folder above this one.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import fetch_descriptions as fd  # noqa: E402  (imported after the path change on purpose)


class SourceTests(unittest.TestCase):
    def test_workday_page_becomes_api_address(self):
        # A Workday job page should map to its JSON detail address.
        row = {"platform": "workday", "job_key": "workday:b:R1",
               "job_url": "https://exampleorg.wd5.myworkdayjobs.com/Careers/job/Remote/Director_R1"}
        self.assertEqual(fd.detail_source(row),
                         ("workday", "https://exampleorg.wd5.myworkdayjobs.com/wday/cxs/exampleorg/Careers/job/Remote/Director_R1"))

    def test_greenhouse_and_lever_use_their_apis(self):
        # The board and job IDs come from the job_key.
        self.assertEqual(fd.detail_source({"platform": "greenhouse", "job_key": "greenhouse:exampleorg:123"})[1],
                         "https://boards-api.greenhouse.io/v1/boards/exampleorg/jobs/123")
        self.assertEqual(fd.detail_source({"platform": "lever", "job_key": "lever:exampleorg:abc"})[1],
                         "https://api.lever.co/v0/postings/exampleorg/abc")

    def test_other_systems_read_the_page(self):
        row = {"platform": "bamboohr", "job_key": "bamboohr:x:9", "job_url": "https://x.bamboohr.com/careers/9"}
        self.assertEqual(fd.detail_source(row), ("page", "https://x.bamboohr.com/careers/9"))


class TextTests(unittest.TestCase):
    def test_greenhouse_double_escaped_html(self):
        # Greenhouse's content is escaped HTML; the result should be plain words.
        data = {"content": "&lt;p&gt;Lead &lt;b&gt;evaluation&lt;/b&gt; &amp;amp; learning.&lt;/p&gt;"}
        self.assertEqual(fd.text_from_api("greenhouse", data), "Lead evaluation & learning.")

    def test_lever_joins_lists(self):
        data = {"descriptionPlain": "About the role.", "lists": [{"text": "Requirements", "content": "<li>10 years</li>"}],
                "additionalPlain": "Pay: $150k."}
        self.assertEqual(fd.text_from_api("lever", data), "About the role. Requirements: 10 years Pay: $150k.")

    def test_workday_description(self):
        data = {"jobPostingInfo": {"jobDescription": "<p>Build the MEL system.</p>"}}
        self.assertEqual(fd.text_from_api("workday", data), "Build the MEL system.")

    def test_jsonld_job_posting(self):
        # Structured data in a page should be used, ignoring other JSON-LD blocks.
        page = ('<script type="application/ld+json">{"@type": "Organization"}</script>'
                '<script type="application/ld+json">{"@graph": [{"@type": "JobPosting", '
                '"description": "<p>Direct evaluation.</p>", "qualifications": "PhD"}]}</script>')
        self.assertEqual(fd.jsonld_text(page), "Direct evaluation. PhD")

    def test_page_text_drops_menus_and_scripts(self):
        page = "<nav>Home Jobs</nav><script>var x=1;</script><main><h1>Director</h1><p>Lead the team.</p></main><footer>(c)</footer>"
        self.assertEqual(fd.page_text(page), "Director Lead the team.")


class RunTests(unittest.TestCase):
    def test_reuses_cache_and_fetches_only_new_senior_jobs(self):
        with tempfile.TemporaryDirectory() as tmp:
            rel = os.path.join(tmp, "relevant_jobs.csv")
            with open(rel, "w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=["job_key", "platform", "job_url", "senior"])
                w.writeheader()
                w.writerow({"job_key": "lever:a:1", "platform": "lever", "job_url": "u1", "senior": "True"})   # cached
                w.writerow({"job_key": "lever:a:2", "platform": "lever", "job_url": "u2", "senior": "True"})   # new
                w.writerow({"job_key": "lever:a:3", "platform": "lever", "job_url": "u3", "senior": "False"})  # out of scope
            cache = os.path.join(tmp, "cache.jsonl.gz")
            with gzip.open(cache, "wt") as f:
                f.write(json.dumps({"job_key": "lever:a:1", "chars": 500, "text": "x" * 500}) + "\n")
                f.write(json.dumps({"job_key": "lever:a:9", "chars": 500, "text": "closed job"}) + "\n")
            out = os.path.join(tmp, "out.jsonl.gz")
            answer = {"descriptionPlain": "y" * 600}
            with mock.patch.object(fd.pj, "get_json", return_value=answer) as get, \
                    mock.patch.object(fd, "PAUSE_SECONDS", 0):
                fd.main(["--relevant", rel, "--cache", cache, "--out", out, "--workers", "2"])
            self.assertEqual(get.call_count, 1)                       # only the new senior job was fetched
            with gzip.open(out, "rt") as f:
                keys = [json.loads(line)["job_key"] for line in f]
            self.assertEqual(keys, ["lever:a:1", "lever:a:2"])        # closed job dropped, new one added

    def test_failure_is_recorded_not_raised(self):
        row = {"job_key": "lever:a:1", "platform": "lever", "job_url": "u"}
        with mock.patch.object(fd.pj, "get_json", side_effect=OSError("down")), mock.patch.object(fd, "PAUSE_SECONDS", 0):
            rec = fd.fetch_one(row)
        self.assertEqual(rec["chars"], 0)
        self.assertIn("failed", rec["method"])


if __name__ == "__main__":
    unittest.main()
