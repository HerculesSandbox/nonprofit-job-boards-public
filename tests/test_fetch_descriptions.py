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
        row = {"platform": "paylocity", "job_key": "paylocity:x:9", "job_url": "https://recruiting.paylocity.com/Recruiting/Jobs/Details/9"}
        self.assertEqual(fd.detail_source(row), ("page", "https://recruiting.paylocity.com/Recruiting/Jobs/Details/9"))


class FeedSourceTests(unittest.TestCase):
    def test_oracle_bamboohr_workable_adp_use_their_feeds(self):
        # Each page address should map to the feed its page loads.
        cases = [
            ({"platform": "oracle", "job_key": "oracle:b:7", "job_url": "https://abc.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/7"},
             "https://abc.fa.us2.oraclecloud.com/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails?expand=all&onlyData=true&finder=ById;Id=%227%22,siteNumber=CX_1"),
            ({"platform": "bamboohr", "job_key": "bamboohr:x:59", "job_url": "https://x.bamboohr.com/careers/59"},
             "https://x.bamboohr.com/careers/59/detail"),
            ({"platform": "workable", "job_key": "workable:acct:ABC123", "job_url": "https://apply.workable.com/acct/j/ABC123/"},
             "https://apply.workable.com/api/v2/accounts/acct/jobs/ABC123"),
            ({"platform": "adp", "job_key": "adp:c:9", "job_url": "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html?cid=08f35822-69be-4d43-a247-0563a1b2c3d4&jobId=9001&lang=en_US"},
             "https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions/9001?cid=08f35822-69be-4d43-a247-0563a1b2c3d4&lang=en_US&locale=en_US"),
        ]
        for row, url in cases:
            self.assertEqual(fd.detail_source(row), (row["platform"], url))

    def test_feed_texts(self):
        # Oracle joins description and qualifications; empty fields add only spaces, which are trimmed.
        self.assertEqual(" ".join(fd.text_from_api("oracle", {"items": [{"ExternalDescriptionStr": "<p>Lead MEL.</p>",
                                                                      "ExternalQualificationsStr": "PhD"}]}).split()),
                         "Lead MEL. PhD")
        self.assertIn("Lead MEL.", fd.text_from_api("oracle", {"items": [{"ExternalDescriptionStr": "<p>Lead MEL.</p>"}]}))
        self.assertEqual(fd.text_from_api("bamboohr", {"result": {"jobOpening": {"description": "<p>Run evaluation.</p>"}}}), "Run evaluation.")
        self.assertEqual(fd.text_from_api("workable", {"description": "<p>A</p>", "requirements": "<li>B</li>"}), "A B")
        self.assertEqual(fd.text_from_api("adp", {"requisitionDescription": "<b>C</b>"}), "C")

    def test_failure_records_http_code(self):
        err = fd.pj.urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)
        with mock.patch.object(fd.pj, "get_json", side_effect=err), mock.patch.object(fd, "PAUSE_SECONDS", 0):
            rec = fd.fetch_one({"job_key": "lever:a:1", "platform": "lever", "job_url": "u"})
        self.assertEqual(rec["method"], "lever (failed: HTTPError 429)")


class LimitTests(unittest.TestCase):
    def test_workday_one_at_a_time_others_two(self):
        # Workday gets a gate of 1; other systems get PER_SYSTEM.
        self.assertEqual(fd.system_gate("workday")._value, 1)
        self.assertEqual(fd.system_gate("lever")._value, fd.PER_SYSTEM)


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

    def test_jsonld_escaped_html_is_cleaned(self):
        # Escaped tags inside structured data must not leak into the text.
        page = '<script type="application/ld+json">{"@type": "JobPosting", "description": "&lt;p&gt;Lead the &lt;b&gt;MEL&lt;/b&gt; team.&lt;/p&gt;"}</script>'
        self.assertEqual(fd.jsonld_text(page), "Lead the MEL team.")

    def test_ukg_embedded_posting(self):
        page = '<script>var o = new US.Opportunity.CandidateOpportunityDetail({"Description": "<p>Run the data team.</p>", "Qualifications": "<li>10 years</li>"});</script>'
        self.assertEqual(fd.ukg_text(page), "Run the data team. 10 years")

    def test_template_code_is_not_a_posting(self):
        self.assertTrue(fd.looks_like_code("on : 0 --> 1 && showAllLocations() == false, text: $.t('Opportunity')"))
        self.assertFalse(fd.looks_like_code("Director of Evaluation. Lead the team and build systems."))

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
