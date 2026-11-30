"""
Stage 1g: build gov_orgs.csv, the list of government employers.

Sources (all free, no sign-up):
1. The official list of every .gov web address, published by CISA (the agency that runs .gov)
   on GitHub: cities, counties, states and their agencies, special districts (transit, water,
   hospital districts), tribes. Each comes with its website, so the job-board finder can search it.
2. The federal school directory (NCES Common Core of Data, through the Urban Institute's free
   Education Data API): school districts with their enrollment and, where listed, website.
   Most districts use .org or .us addresses, so few are on the .gov list.
3. Census Bureau population estimates, to put cities and counties into size tiers.

Federal agencies aren't listed one by one: nearly all of them hire through USAJobs, so the
federal government is a single row pointing there.

Output: gov_orgs.csv, with the columns the finder needs (ein, name, city, state, size_tier,
website) plus gov_type, population, enrollment and source. The "ein" column holds an ID instead
of a tax ID: "GOV-<domain>" for .gov entries and "LEA-<NCES district ID>" for school districts
("LEA", local education agency, is the federal term for a school district).

Standard library only; works on Python 3.8+. Run it from GitHub Actions.

    python build_gov.py
"""

# Lets type hints like "list[str]" work on Python 3.8.
from __future__ import annotations

# argparse reads command-line options; collections.Counter tallies the summary.
import argparse
import collections
# csv reads the sources and writes gov_orgs.csv; io wraps downloaded bytes as text for csv.
import csv
import io
# json reads the school directory's answers.
import json
# os builds file paths; re cleans up names.
import os
import re
# time pauses between retries.
import time
# urllib downloads the sources.
import urllib.error
import urllib.request
# Type hints.
from typing import Dict, Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

# The folder this script is in, so default file paths work from anywhere.
HERE = os.path.dirname(os.path.abspath(__file__))

# The .gov list: one row per domain, with its type, organization, city and state.
DOTGOV_URL = "https://raw.githubusercontent.com/cisagov/dotgov-data/main/current-full.csv"

# Census population estimates for states, counties, cities and towns (one file covers all).
# Newest first; the first that downloads is used. {y} is the last year in the file.
POPULATION_URLS = [
    # .format(y=y) fills in the year; without it the address would contain a literal "{y}".
    "https://www2.census.gov/programs-surveys/popest/datasets/2020-{y}/cities/totals/sub-est{y}.csv".format(y=y)
    for y in (2025, 2024, 2023)
]

# School districts: the Urban Institute's copy of the federal school directory, one year at a time.
# Newest first; the first year that answers is used.
DISTRICTS_URL = "https://educationdata.urban.org/api/v1/school-districts/ccd/directory/{year}/"
DISTRICT_YEARS = [2024, 2023, 2022]

# The directory above has no website field. NCES's map service (EDGE) publishes district
# administrative data as map layers that can be queried like a database; we try its layers,
# newest school year first, for a website field. {layer} is the layer's name.
EDGE_URL = ("https://nces.ed.gov/opengis/rest/services/School_District_Boundaries/{layer}/MapServer/0/query"
            "?where=1%3D1&outFields=*&returnGeometry=false&f=json&resultOffset={offset}&resultRecordCount=1000")
EDGE_LAYERS = ["EDGE_ADMINDATA_SCHOOLDISTRICTS_SY2425", "EDGE_ADMINDATA_SCHOOLDISTRICTS_SY2324",
               "EDGE_ADMINDATA_SCHOOLDISTRICTS_SY2223", "EDGE_ADMINDATA_SCHOOLDISTRICTS_SY2122"]

# .gov domain types to keep, and the gov_type we record for each.
DOTGOV_TYPES = {
    "City": "city",
    "County": "county",
    "State or territory": "state",
    "Special district": "special district",
    "Tribal": "tribal",
    "School district": "school district",
    "Interstate": "interstate",
}

# Offices that are part of a city or county and hire through its job board: the city's or
# county's own entry already covers them, so these are left off to save crawling time.
SUBUNIT_WORDS = re.compile(
    r"\b(police|sheriff|fire|ems|court|courts|judicial|judge|jail|detention|clerk|attorney|constable|"
    r"marshal|elections?|voter|911|emergency|tax|assessor|appraisal|treasurer|recorder|coroner|"
    r"prosecutor|district attorney|public defender|animal|airport|golf|zoo|museum|tourism|visit)\b",
    re.IGNORECASE)

# The same offices, spotted in a domain name ("traviscountyemergency.gov", "votetravis.gov").
# Some counties file their main site under a department, so the domain is checked too.
SUBUNIT_DOMAIN_WORDS = re.compile(
    r"police|sheriff|fire|emergency|ems|court|judicial|jail|clerk|attorney|vote|election|911|"
    r"tax|assessor|appraisal|treasurer|recorder|animal|airport|golf|zoo|museum|tourism|visit")

# Special districts that seldom have office staff, let alone evaluation staff: utility, water,
# drainage, fire and cemetery districts (Texas alone has hundreds of utility districts).
# Transit, hospital, health, housing and library districts stay.
MINOR_DISTRICT_WORDS = re.compile(
    r"\b(utility|utilities|mud|water|wastewater|sewer|sanitary|drainage|levee|irrigation|"
    r"reclamation|conservation|soil|fire|emergency services|esd|cemetery|mosquito|road|lighting|"
    r"improvement district|navigation|groundwater|river authority)\b", re.IGNORECASE)

# Size tiers by population (cities, counties) and enrollment (school districts).
# Same letters as the nonprofit list, so the finder handles both alike.
POPULATION_TIERS = [(250_000, "A"), (50_000, "B")]
ENROLLMENT_TIERS = [(50_000, "A"), (15_000, "B")]
# School districts smaller than this rarely have research or evaluation staff; left off.
MIN_ENROLLMENT = 5_000

# Two-letter codes for the full state names in the Census file.
STATE_CODES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "District of Columbia": "DC",
    "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL",
    "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY",
    "North Carolina": "NC", "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR",
    "Pennsylvania": "PA", "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD",
    "Tennessee": "TN", "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA",
    "Washington": "WA", "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
    "Puerto Rico": "PR",
}

# The single row for the federal government.
FEDERAL_ROW = {"ein": "GOV-usajobs.gov", "name": "U.S. federal government (USAJobs)", "city": "", "zip": "",
               "state": "US", "size_tier": "A", "website": "https://www.usajobs.gov",
               "gov_type": "federal", "population": "", "enrollment": "", "source": "usajobs"}

# gov_orgs.csv columns.
COLUMNS = ["ein", "name", "city", "state", "zip", "size_tier", "website", "gov_type", "population",
           "enrollment", "source"]

# Identify this program to the data sites, with a way to find out more.
USER_AGENT = "nonprofit-job-boards/1.0 (https://github.com/HerculesSandbox/nonprofit-job-boards-public)"


# ---------------------------------------------------------------------------
# Downloading
# ---------------------------------------------------------------------------

def download(url: str, tries: int = 3) -> bytes:
    """Download a file, trying again after a pause if the site is busy. Raises the last error."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, tries + 1):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                return resp.read()
        except urllib.error.HTTPError as err:
            # "404 Not Found" won't change on a retry: the file just isn't there.
            if err.code == 404 or attempt == tries:
                raise
        except (urllib.error.URLError, OSError):
            if attempt == tries:
                raise
        time.sleep(15 * attempt)
    raise RuntimeError("unreachable")  # The loop always returns or raises.


def read_csv_bytes(data: bytes) -> List[Dict[str, str]]:
    """Parse downloaded CSV bytes into a list of dicts. "utf-8-sig" drops a leading byte-order mark."""
    # Census files are Latin-1 (for names like "Española"); decoding as Latin-1 never fails.
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    return list(csv.DictReader(io.StringIO(text)))


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

# Words that say what kind of place it is, removed so "City of Abilene" and the Census's
# "Abilene city" both become "abilene".
PLACE_WORDS = {"city", "town", "village", "borough", "township", "of", "the", "municipality",
               "consolidated", "government", "metropolitan", "unified", "metro", "and"}
COUNTY_WORDS = {"county", "parish", "borough", "of", "the", "government", "and"}


# State names and codes, lowercased, to drop from the end of names like "City of Round Rock, Texas".
STATE_SUFFIX = re.compile(
    r"[,\s]+(" + "|".join(sorted((n.lower() for n in STATE_CODES), key=len, reverse=True))
    + r"|" + "|".join(c.lower() for c in STATE_CODES.values()) + r")\s*$")


def place_key(name: str, county: bool = False) -> str:
    """
    A place's name without the words for its kind or its state:
    "City of San Marcos" -> "san marcos"; "Williamson County Texas" -> "williamson".
    """
    text = STATE_SUFFIX.sub("", (name or "").lower().strip())
    words = re.findall(r"[a-z0-9]+", text)
    # "Travis County Information Technology Services": the county is the words before "county".
    # ("County of Travis" has nothing before it, so the whole name is kept.)
    for marker in ("county", "parish"):
        if county and marker in words and words.index(marker) > 0:
            words = words[:words.index(marker)]
            break
    drop = COUNTY_WORDS if county else PLACE_WORDS
    return " ".join(w for w in words if w not in drop)


def tier_for(size: Optional[int], tiers: List[Tuple[int, str]]) -> str:
    """The size tier for a population or enrollment: the first threshold it reaches, else "C"."""
    for threshold, tier in tiers:
        if size is not None and size >= threshold:
            return tier
    return "C"


# ---------------------------------------------------------------------------
# Source 1: the .gov list
# ---------------------------------------------------------------------------

def dotgov_rows(records: Iterable[Dict[str, str]]) -> List[Dict[str, str]]:
    """
    One row per government on the .gov list. A government with several domains
    ("austintexas.gov", "austinenergy.gov") keeps the shortest one, usually its main site.
    """
    best: Dict[Tuple[str, str, str], Dict[str, str]] = {}
    for rec in records:
        gov_type = DOTGOV_TYPES.get(rec.get("Domain type", ""))
        name = (rec.get("Organization name") or "").strip()
        domain = (rec.get("Domain name") or "").strip().lower()
        if not gov_type or not name or not domain:
            continue
        # Police, courts and similar offices of a city or county share its job board.
        if gov_type in ("city", "county") and (SUBUNIT_WORDS.search(name) or SUBUNIT_DOMAIN_WORDS.search(domain)):
            continue
        if gov_type == "special district" and MINOR_DISTRICT_WORDS.search(name):
            continue
        state = (rec.get("State") or "").strip().upper()
        # The same government, written the same way, in the same state.
        key = (name.lower(), state, gov_type)
        row = {k: "" for k in COLUMNS}
        row.update(ein=f"GOV-{domain}", name=name, city=(rec.get("City") or "").strip(), state=state,
                   website=f"https://{domain}", gov_type=gov_type, source="dotgov")
        # Keep the shortest domain: "GOV-" plus the domain, so comparing the IDs' lengths works.
        if key not in best or len(row["ein"]) < len(best[key]["ein"]):
            best[key] = row
    return list(best.values())


# ---------------------------------------------------------------------------
# Source 2: Census population, for size tiers
# ---------------------------------------------------------------------------

def population_lookup(records: Iterable[Dict[str, str]]) -> Dict[Tuple[str, str, str], int]:
    """
    {(state code, "city" or "county", name key): population} from the Census file.
    SUMLEV is the Census's "summary level": 162 is a city or town, 050 a county, 061 a township.
    """
    # The newest year's estimate column, e.g. "POPESTIMATE2024".
    lookup: Dict[Tuple[str, str, str], int] = {}
    for rec in records:
        state = STATE_CODES.get(rec.get("STNAME", ""))
        level = rec.get("SUMLEV", "")
        estimate_columns = sorted(k for k in rec if k.startswith("POPESTIMATE") and k[11:].isdigit())
        if not state or not estimate_columns:
            continue
        try:
            population = int(rec[estimate_columns[-1]])
        except (TypeError, ValueError):
            continue
        if level == "050":
            key = (state, "county", place_key(rec.get("NAME", ""), county=True))
        elif level in ("162", "061"):
            key = (state, "city", place_key(rec.get("NAME", "")))
        else:
            continue
        # If two places share a key, keep the larger (it's the one with the website, usually).
        lookup[key] = max(population, lookup.get(key, 0))
    return lookup


def add_sizes(rows: List[Dict[str, str]], population: Dict[Tuple[str, str, str], int]) -> int:
    """Fill in population and size tier for each .gov row. Returns how many got a population."""
    matched = 0
    for row in rows:
        size = None
        if row["gov_type"] == "state":
            # State agencies: large employers, top tier.
            row["size_tier"] = "A"
            continue
        if row["gov_type"] in ("city", "county"):
            county = row["gov_type"] == "county"
            # "City of San Marcos" and the Census's "San Marcos city" share the key "san marcos".
            size = population.get((row["state"], row["gov_type"], place_key(row["name"], county=county)))
        if size is not None:
            row["population"] = str(size)
            matched += 1
        row["size_tier"] = tier_for(size, POPULATION_TIERS)
    return matched


# ---------------------------------------------------------------------------
# Source 3: school districts
# ---------------------------------------------------------------------------

def district_rows(records: Iterable[dict]) -> List[Dict[str, str]]:
    """Rows for school districts with at least MIN_ENROLLMENT students."""
    rows = []
    for rec in records:
        try:
            enrollment = int(rec.get("enrollment") or 0)
        except (TypeError, ValueError):
            enrollment = 0
        if enrollment < MIN_ENROLLMENT or not rec.get("leaid"):
            continue
        website = (rec.get("website") or rec.get("url") or "").strip()
        # Some listed websites lack "http://"; add it so the finder can fetch them.
        if website and not website.lower().startswith(("http://", "https://")):
            website = "http://" + website
        row = {k: "" for k in COLUMNS}
        row.update(ein=f"LEA-{rec['leaid']}", name=(rec.get("lea_name") or "").strip(),
                   city=(rec.get("city_location") or rec.get("city_mailing") or "").strip(),
                   state=(rec.get("state_location") or rec.get("state_mailing") or "").strip(),
                   zip=str(rec.get("zip_location") or rec.get("zip_mailing") or "").strip()[:5],
                   size_tier=tier_for(enrollment, ENROLLMENT_TIERS), website=website,
                   gov_type="school district", enrollment=str(enrollment), source="nces")
        rows.append(row)
    return rows


def fetch_districts() -> Tuple[List[dict], str]:
    """
    Every school district in the newest year the school directory answers for.
    Returns (records, year). The API returns pages of results, each with the address of the next.
    """
    for year in DISTRICT_YEARS:
        url: Optional[str] = DISTRICTS_URL.format(year=year)
        records: List[dict] = []
        try:
            while url:
                page = json.loads(download(url))
                records += page.get("results", [])
                url = page.get("next")
        except (urllib.error.URLError, OSError, ValueError) as err:
            print(f"School directory {year}: {err}")
            continue
        if records:
            return records, str(year)
    return [], ""


def edge_websites() -> Dict[str, str]:
    """
    {district ID: website} from NCES's map service, or {} if no layer answers or none has a
    website field. Prints the fields it found either way, so a missing field shows in the log.
    """
    for layer in EDGE_LAYERS:
        sites: Dict[str, str] = {}
        offset = 0
        try:
            while True:
                page = json.loads(download(EDGE_URL.format(layer=layer, offset=offset), tries=2))
                if "error" in page:
                    raise ValueError(page["error"])
                # Each feature's "attributes" holds one district's fields.
                rows = [f.get("attributes", {}) for f in page.get("features", [])]
                if offset == 0:
                    print(f"School map service {layer}: fields {sorted(rows[0]) if rows else 'none'}")
                for attrs in rows:
                    # Field names differ by year; match them without regard to case.
                    lower = {k.lower(): v for k, v in attrs.items()}
                    lea = str(lower.get("leaid") or "").strip()
                    site = str(lower.get("website") or lower.get("url") or "").strip()
                    if lea and site and site.lower() not in ("none", "n/a", "m"):
                        sites[lea] = site
                # The service says when more records remain past this page.
                if not rows or not page.get("exceededTransferLimit"):
                    break
                offset += len(rows)
        except (urllib.error.URLError, OSError, ValueError) as err:
            print(f"School map service {layer}: {err}")
            continue
        if sites:
            return sites
    return {}


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def write_rows(path: str, rows: List[Dict[str, str]]) -> None:
    """Write gov_orgs.csv, largest tiers first, through a temporary file so it's never half-written."""
    order = {"A": 0, "B": 1, "C": 2}
    rows = sorted(rows, key=lambda r: (order.get(r["size_tier"], 9), r["state"], r["name"]))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Build gov_orgs.csv, the list of government employers.")
    parser.add_argument("--out", default=os.path.join(HERE, "gov_orgs.csv"))
    parser.add_argument("--no-districts", action="store_true", help="Skip school districts (quick test).")
    args = parser.parse_args(argv)

    # 1. The .gov list. Required: without it there's nothing to build.
    gov = dotgov_rows(read_csv_bytes(download(DOTGOV_URL)))
    print(f".gov governments kept: {len(gov)}", dict(collections.Counter(r["gov_type"] for r in gov)))

    # 2. Population for size tiers. Optional: without it, every city and county is tier C.
    population: Dict[Tuple[str, str, str], int] = {}
    for url in POPULATION_URLS:
        try:
            population = population_lookup(read_csv_bytes(download(url)))
            print(f"Population estimates: {url.rsplit('/', 1)[-1]} ({len(population)} places)")
            break
        except (urllib.error.URLError, OSError) as err:
            print(f"Population file not available: {url.rsplit('/', 1)[-1]} ({err})")
    matched = add_sizes(gov, population)
    cities_counties = sum(r["gov_type"] in ("city", "county") for r in gov)
    print(f"Cities and counties with a population: {matched} of {cities_counties}")

    # 3. School districts. Optional too.
    districts: List[Dict[str, str]] = []
    if not args.no_districts:
        records, year = fetch_districts()
        if records:
            # Show which fields the directory has, so a renamed field is easy to spot in the log.
            print(f"School directory {year}: {len(records)} districts; fields: {sorted(records[0])}")
        districts = district_rows(records)
        # Websites from the map service, where the directory had none.
        sites = edge_websites() if districts else {}
        for d in districts:
            site = sites.get(d["ein"][len("LEA-"):], "")
            if site and not d["website"]:
                d["website"] = site if site.lower().startswith(("http://", "https://")) else "http://" + site
        print(f"School districts with {MIN_ENROLLMENT}+ students: {len(districts)}; "
              f"with a website: {sum(1 for d in districts if d['website'])}")

    rows = gov + districts + [dict(FEDERAL_ROW)]
    write_rows(args.out, rows)
    print(f"\nWrote {len(rows)} government employers to {os.path.basename(args.out)}")
    print("By tier:", dict(collections.Counter(r["size_tier"] for r in rows)))
    print("By type:", dict(collections.Counter(r["gov_type"] for r in rows)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
