"""
Tests for build_gov.py. They use made-up sample data only and never touch the internet.

    python3 -m unittest discover -s tests -v
"""

# csv reads the output; json builds a fake school-directory answer; os and tempfile give a folder.
import csv
import json
import os
import sys
import tempfile
import unittest
import urllib.error
# mock swaps the real downloader for one that serves the samples below.
from unittest import mock

# Let the tests import the scripts from the folder above this one.
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import build_gov as bg  # noqa: E402  (imported after the path change on purpose)

# A small .gov list in the real file's format.
DOTGOV = b"""Domain name,Domain type,Organization name,Suborganization name,City,State,Security contact email
springfieldil.gov,City,"City of Springfield, Illinois",,Springfield,IL,(blank)
springfield.gov,City,"City of Springfield, Illinois",,Springfield,IL,(blank)
springfieldpd.gov,City,Springfield Police Department,,Springfield,IL,(blank)
examplecountyemergency.gov,County,Example County,,,IL,(blank)
examplecountyil.gov,County,Example County Information Technology,,,IL,(blank)
illinois-example.gov,State or territory,Illinois Department of Examples,,Springfield,IL,(blank)
exampletransit.gov,Special district,Example Regional Transit Authority,,Springfield,IL,(blank)
examplemud.gov,Special district,Example Municipal Utility District 4,,Springfield,IL,(blank)
example-agency.gov,Federal - Executive,Example Federal Agency,,Washington,DC,(blank)
"""

# A small Census population file in the real file's format (SUMLEV 162 = city, 050 = county).
POPULATION = b"""SUMLEV,STATE,COUNTY,PLACE,NAME,STNAME,POPESTIMATE2023,POPESTIMATE2024
162,17,000,72000,Springfield city,Illinois,113000,114000
050,17,999,00000,Example County,Illinois,300000,301000
"""

# A small school directory answer, split over two pages like the real API.
DISTRICT_PAGES = {
    "https://educationdata.urban.org/api/v1/school-districts/ccd/directory/2024/": {
        "results": [{"leaid": "1700001", "lea_name": "Springfield School District 186",
                     "city_location": "Springfield", "state_location": "IL", "enrollment": 13500,
                     "website": "www.sps186.org"}],
        "next": "https://educationdata.urban.org/api/v1/school-districts/ccd/directory/2024/?page=2"},
    "https://educationdata.urban.org/api/v1/school-districts/ccd/directory/2024/?page=2": {
        "results": [{"leaid": "1700002", "lea_name": "Tiny Rural District",
                     "city_location": "Smalltown", "state_location": "IL", "enrollment": 300}],
        "next": None},
}


def fake_download(url, tries=3):
    """Stand-in for build_gov.download: serves the samples, or fails like a missing file."""
    if url == bg.DOTGOV_URL:
        return DOTGOV
    if url == bg.POPULATION_URLS[1]:
        return POPULATION
    if url in DISTRICT_PAGES:
        return json.dumps(DISTRICT_PAGES[url]).encode()
    raise urllib.error.HTTPError(url, 404, "Not Found", None, None)


class BuildGovTests(unittest.TestCase):

    def test_place_keys_match_census_names(self):
        self.assertEqual(bg.place_key("City of Springfield, Illinois"), bg.place_key("Springfield city"))
        self.assertEqual(bg.place_key("Example County Information Technology", county=True),
                         bg.place_key("Example County", county=True))
        self.assertEqual(bg.place_key("County of Example", county=True), "example")

    def test_dotgov_rows(self):
        rows = {r["name"]: r for r in bg.dotgov_rows(bg.read_csv_bytes(DOTGOV))}
        # Two domains for the same city: the shorter one is kept.
        self.assertEqual(rows["City of Springfield, Illinois"]["website"], "https://springfield.gov")
        # Police departments, emergency-services domains, utility districts and federal agencies are left off.
        self.assertNotIn("Springfield Police Department", rows)
        self.assertNotIn("Example County", rows)
        self.assertNotIn("Example Municipal Utility District 4", rows)
        self.assertNotIn("Example Federal Agency", rows)
        # The county's main site, filed under a department, is kept.
        self.assertEqual(rows["Example County Information Technology"]["website"], "https://examplecountyil.gov")
        self.assertEqual(rows["Example Regional Transit Authority"]["gov_type"], "special district")

    def test_full_build(self):
        out = os.path.join(tempfile.mkdtemp(), "gov_orgs.csv")
        with mock.patch.object(bg, "download", fake_download), mock.patch("builtins.print"):
            bg.main(["--out", out])
        with open(out, newline="") as f:
            rows = {r["ein"]: r for r in csv.DictReader(f)}
        city = rows["GOV-springfield.gov"]
        # The newest estimate column is used: 114,000 people puts the city in tier B.
        self.assertEqual((city["population"], city["size_tier"]), ("114000", "B"))
        self.assertEqual(rows["GOV-examplecountyil.gov"]["size_tier"], "A")
        self.assertEqual(rows["GOV-illinois-example.gov"]["size_tier"], "A")
        # Unknown population: tier C.
        self.assertEqual(rows["GOV-exampletransit.gov"]["size_tier"], "C")
        # The big district gets "http://" added to its website; the tiny one is left off.
        self.assertEqual(rows["LEA-1700001"]["website"], "http://www.sps186.org")
        self.assertEqual(rows["LEA-1700001"]["size_tier"], "C")
        self.assertNotIn("LEA-1700002", rows)
        # The federal government is one row, pointing to USAJobs.
        self.assertEqual(rows["GOV-usajobs.gov"]["gov_type"], "federal")


if __name__ == "__main__":
    unittest.main()
