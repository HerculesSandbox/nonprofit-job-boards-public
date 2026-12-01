"""
Tests for shortlist.py. They use made-up jobs only and never touch the internet.

    python3 -m unittest discover -s tests -v
"""

# csv and gzip write the sample jobs file; os and tempfile give a folder.
import csv
import gzip
import os
import sys
import tempfile
import unittest
# mock sets the environment variables for one test.
from unittest import mock

# Let the tests import the scripts from the folder above this one.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import shortlist as sl  # noqa: E402  (imported after the path change on purpose)


def job(title, location="", state="IL", remote="", salary="", relevant="evaluat"):
    """A made-up jobs.csv.gz row."""
    return {"job_key": title, "title": title, "org_name": "EXAMPLE ORG", "sector": "nonprofit",
            "location": location, "state": state, "remote": remote, "salary": salary,
            "relevant": relevant, "posted": "", "first_seen": "2026-12-01", "job_url": "", "platform": "x"}


class ShortlistTests(unittest.TestCase):

    def test_levels(self):
        self.assertEqual(sl.level_of("Vice President, Impact"), 4)
        self.assertEqual(sl.level_of("Senior Director of Evaluation"), 3)
        self.assertEqual(sl.level_of("Senior Manager, Data & Learning"), 2)
        self.assertEqual(sl.level_of("Supervisory Program Analyst"), 3)
        self.assertEqual(sl.level_of("Evaluation Coordinator"), 0)
        self.assertEqual(sl.level_of("Executive Assistant to the Director"), 0)

    def test_states_in(self):
        self.assertEqual(sl.states_in("Boston, MA"), {"MA"})
        self.assertEqual(sl.states_in("Washington, District of Columbia"), {"DC"})
        self.assertEqual(sl.states_in("Seattle, Washington"), {"WA"})
        self.assertEqual(sl.states_in("Portland, OR, United States"), {"OR"})
        self.assertEqual(sl.states_in("Springfield"), set())

    def test_pay(self):
        self.assertEqual(sl.top_yearly_pay("115000-125000 per year"), 125000)
        self.assertEqual(sl.top_yearly_pay("50-60 per hour"), 124800)
        self.assertIsNone(sl.top_yearly_pay(""))

    def test_filters(self):
        jobs = [
            job("Director of Evaluation", "Chicago, IL"),                       # passes: allowed state
            job("Director of Evaluation", "Dallas, TX", state="TX"),            # fails: location
            job("Director of Evaluation", "Dallas, TX", state="TX", remote="yes"),  # passes: remote
            job("Director of Evaluation", "", state="IL"),                      # passes: employer's state
            job("Evaluation Coordinator", "Chicago, IL"),                       # fails: level
            job("Director of Facilities", "Chicago, IL", relevant=""),          # fails: topic
            job("Director of Evaluation", "Chicago, IL", salary="90000-100000 per year"),   # fails: pay
            job("VP, Data and Impact", "Chicago, IL", salary="110000-130000 per year"),     # passes: top reaches floor
        ]
        kept, dropped = sl.shortlist(jobs, {"IL"}, 120000)
        self.assertEqual(len(kept), 4)
        self.assertEqual(dict(dropped), {"location": 1, "level": 1, "topic": 1, "pay": 1})
        # Two core words ("data", "impact") sort above one.
        self.assertEqual(kept[0]["title"], "VP, Data and Impact")
        reasons = {k["location_check"] for k in kept}
        self.assertEqual(reasons, {"IL (job location)", "remote", "IL (employer's state)"})

    def test_main_reads_settings_from_environment(self):
        folder = tempfile.mkdtemp()
        path, out = os.path.join(folder, "jobs.csv.gz"), os.path.join(folder, "shortlist.csv")
        rows = [job("Director of Evaluation", "Chicago, IL"), job("Director of Evaluation", "Denver, CO", state="CO")]
        with gzip.open(path, "wt", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        with mock.patch.dict(os.environ, {"SHORTLIST_STATES": "co, ny", "SHORTLIST_MIN_PAY": "$120,000"}), \
                mock.patch("builtins.print"):
            sl.main(["--jobs", path, "--out", out])
        with open(out, newline="") as f:
            kept = list(csv.DictReader(f))
        self.assertEqual([k["location"] for k in kept], ["Denver, CO"])


if __name__ == "__main__":
    unittest.main()
