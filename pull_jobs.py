"""
Stage 3: pull the open jobs from every job board found in stages 2 and 2b.

Input:  job_boards.csv (from reverse_boards.py), one row per organization and board.
Output: jobs.csv.gz       every open job: organization, title, location, link, first/last seen.
        relevant_jobs.csv the jobs whose titles mention impact, evaluation, data, research,
                          learning or similar, small enough to open on GitHub.
        samples/          raw pages from systems we don't read yet (see SAMPLE_SYSTEMS), so their
                          readers can be written against real data.

Each hiring system has its own "reader": a function that asks the system's public job feed
for one board's jobs and turns the answer into rows. Most of these feeds are what the board's
own web page calls in the background, so they need no sign-up.

A job first seen today gets today's date in first_seen; one still open keeps its first_seen
from earlier runs, so new postings are easy to spot. A board that fails this run keeps its jobs
from the last run (a failed fetch doesn't mean the jobs closed).

Standard library only; works on Python 3.8+. Run it from GitHub Actions.

    python pull_jobs.py --max-minutes 150
"""

# Lets type hints like "list[str]" work on Python 3.8.
from __future__ import annotations

# argparse reads command-line options; collections groups and counts.
import argparse
import collections
# csv and gzip read and write the job files (gzip shrinks the big one about 10x).
import csv
import gzip
# datetime stamps first_seen and last_seen; json reads the systems' answers.
import datetime
import json
# xml.etree reads RSS feeds (NEOGOV's job feed is one).
import xml.etree.ElementTree as ET
# os builds file paths; re finds IDs in addresses and keywords in titles.
import os
import re
# threading runs the systems side by side; time paces requests and measures the run.
import threading
import time
# urllib builds addresses and sends requests.
import urllib.error
import urllib.parse
import urllib.request
# concurrent.futures runs several boards of one system at once.
from concurrent.futures import ThreadPoolExecutor
# Type hints.
from typing import Callable, Dict, List, Optional, Tuple

# The finder's polite page fetcher (browser headers, retries, certificate fallback).
import find_boards as fb

# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------

# The folder this script is in, so default file paths work from anywhere.
HERE = os.path.dirname(os.path.abspath(__file__))

# Stop reading one board after this many jobs. Big hospital systems list thousands of clinical
# jobs; the cap keeps the file a sensible size. (Workday boards are also searched by keyword,
# below, so relevant jobs on big boards aren't lost to the cap.)
MAX_JOBS_PER_BOARD = 1000

# Seconds to wait for one request.
TIMEOUT = 30

# How many boards of one system to read at once, and the pause after each request.
# Shared hosts (one company serving thousands of boards) get fewer at a time.
PACE = {"default": (4, 0.3), "workday": (4, 0.3), "adp": (2, 1.5), "paylocity": (3, 0.5),
        "greenhouse": (6, 0.1), "lever": (6, 0.1), "ashby": (6, 0.1), "bamboohr": (6, 0.1)}

# Words in a job title that point to impact, data and evaluation work. Matched as whole words
# or word starts ("evaluat" matches evaluation and evaluator).
RELEVANT_WORDS = [
    "evaluat", "impact", "data", "research", "analytic", "analyst", "insight", "measurement",
    "learning", "outcome", "performance", "assessment", "accountability", "metrics", "monitoring",
    "m&e", "mel", "meal", "strategy", "strategic", "planning", "effectiveness", "quality improvement",
    "program officer", "knowledge", "statistic", "epidemiolog", "policy",
]
RELEVANT = re.compile(r"\b(" + "|".join(re.escape(w) for w in RELEVANT_WORDS) + r")", re.IGNORECASE)

# Words that mark a leadership title, flagged in their own column.
SENIOR = re.compile(r"\b(chief|vice president|vp|svp|evp|director|head of|executive director|"
                    r"senior director|associate director|managing director|principal|officer)\b",
                    re.IGNORECASE)

# Systems with no reader yet: the run saves a few raw pages from each into samples/.
# Each entry lists extra addresses to try besides the board page; {id} is the board ID and
# {board} the board address. An entry can be (address, request headers).
SAMPLE_SYSTEMS = {
    "paycom": ["https://www.paycomonline.net/v4/ats/web.php/jobs?clientkey={id}&fromHomepage=1"],
    "ukg_ready": [],
    "dayforce": [],
    "applitrack": [],
    "rippling": ["https://ats.rippling.com/api/v2/board/{id}/jobs", "https://ats.rippling.com/api/board/{id}/jobs"],
    "taleo": [],
    "gusto": [],
    "idealist": [],
    "peopleadmin": ["{board}?page=1"],
    "pinpoint": ["{board}/postings.json", "{board}/api/v1/job_postings"],
    "zoho": [],
    "hireology": ["https://api.hireology.com/v2/public/careers/{id}"],
    "successfactors": [],
    "clearcompany": [],
    "teamtailor": [],
}
# How many boards per system to sample.
SAMPLES_PER_SYSTEM = 3
# Keep this much of each sample page (pages can be huge; the structure shows early).
SAMPLE_BYTES = 150_000

# jobs.csv.gz and relevant_jobs.csv columns.
JOB_COLUMNS = ["job_key", "platform", "board_url", "org_name", "ein", "state", "size_tier", "sector",
               "title", "department", "location", "remote", "posted", "salary", "job_url", "relevant",
               "senior", "first_seen", "last_seen"]


# ---------------------------------------------------------------------------
# Asking the systems
# ---------------------------------------------------------------------------

def get_json(url: str, data: Optional[dict] = None, headers: Optional[Dict[str, str]] = None):
    """
    GET a URL (or POST `data` as JSON) and parse the JSON answer.
    Raises the network error, or ValueError if the answer isn't JSON.
    """
    body = json.dumps(data).encode() if data is not None else None
    req_headers = {"User-Agent": fb.USER_AGENT, "Accept": "application/json",
                   "Accept-Language": "en-US,en;q=0.9"}
    if body is not None:
        req_headers["Content-Type"] = "application/json"
    req_headers.update(headers or {})
    return json.loads(fetch_text(url, body, req_headers))


def fetch_text(url: str, body: Optional[bytes] = None, headers: Optional[Dict[str, str]] = None) -> str:
    """
    Fetch a URL's text. When the system answers "429 Too Many Requests" or "503 Service
    Unavailable" (both mean "slow down"), wait and try again: 20 seconds, then 60.
    """
    req_headers = {"User-Agent": fb.USER_AGENT, "Accept-Language": "en-US,en;q=0.9"}
    req_headers.update(headers or {})
    for wait in (20, 60, None):
        req = urllib.request.Request(url, data=body, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as err:
            if err.code not in (429, 503) or wait is None:
                raise
            time.sleep(wait)
    raise RuntimeError("unreachable")  # The loop always returns or raises.


def job(platform: str, board_id: str, job_id, title, job_url: str, location="", department="",
        posted="", remote="", salary="") -> Dict[str, str]:
    """One job as a row. job_key identifies it across runs: system, board and the system's job ID."""
    return {"job_key": f"{platform}:{board_id}:{job_id}", "platform": platform, "salary": salary,
            "title": " ".join(str(title or "").split()), "job_url": job_url,
            "location": " ".join(str(location or "").split()), "department": str(department or "").strip(),
            "posted": str(posted or "")[:10], "remote": "yes" if remote is True else str(remote or "")}


def place(*parts) -> str:
    """Join the non-empty parts of a location: ("Austin", "TX", "") -> "Austin, TX"."""
    return ", ".join(str(p).strip() for p in parts if p and str(p).strip())


# ---------------------------------------------------------------------------
# Readers, one per system. Each takes a board row and returns a list of jobs.
# ---------------------------------------------------------------------------

def read_workday(board: Dict[str, str]) -> List[Dict[str, str]]:
    """
    Workday: the board page calls POST {host}/wday/cxs/{tenant}/{site}/jobs, 20 jobs a page.
    Boards over the cap are also searched for relevant words, so those jobs are always included.
    """
    # https://tenant.wd5.myworkdayjobs.com/en-US/Site -> host, tenant and site.
    m = re.match(r"(https://([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)",
                 board["board_url"], re.IGNORECASE)
    if not m:
        raise ValueError("not a Workday board address")
    host, tenant, _, site = m.groups()
    api = f"{host}/wday/cxs/{tenant}/{site}/jobs"
    found: Dict[str, Dict[str, str]] = {}

    def search(text: str, limit_jobs: int) -> int:
        # Page through one search; returns the total Workday reports.
        offset, total = 0, None
        while offset < limit_jobs:
            page = get_json(api, {"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": text})
            postings = page.get("jobPostings") or []
            # Workday reports the total on the first page only.
            total = page.get("total", total) or 0
            for p in postings:
                path = p.get("externalPath", "")
                # The job ID is the end of its address ("..._R12345"), stable across runs.
                job_id = path.rsplit("_", 1)[-1] if "_" in path else path
                found[job_id] = job("workday", board["board_id"], job_id, p.get("title"),
                                    f"{host}/{site}{path}", location=p.get("locationsText"),
                                    posted=p.get("postedOn"))
            offset += 20
            if not postings or offset >= total:
                break
            time.sleep(0.2)
        return total

    total = search("", MAX_JOBS_PER_BOARD)
    if total > MAX_JOBS_PER_BOARD:
        # A big board: also search for the relevant words, a few pages each.
        for word in ("evaluation", "impact", "data", "research", "analytics", "learning", "strategy"):
            search(word, 100)
    return list(found.values())


def read_greenhouse(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Greenhouse: a public API lists every job on a board."""
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{board['board_id']}/jobs")
    return [job("greenhouse", board["board_id"], j.get("id"), j.get("title"), j.get("absolute_url", ""),
                location=(j.get("location") or {}).get("name"), posted=j.get("updated_at"))
            for j in data.get("jobs", [])]


def read_lever(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Lever: a public API lists every posting."""
    data = get_json(f"https://api.lever.co/v0/postings/{board['board_id']}?mode=json")
    rows = []
    for j in data if isinstance(data, list) else []:
        cats = j.get("categories") or {}
        # Lever gives the posting time in milliseconds since 1970.
        created = j.get("createdAt")
        posted = (datetime.datetime.fromtimestamp(created / 1000, datetime.timezone.utc).date().isoformat()
                  if created else "")
        rows.append(job("lever", board["board_id"], j.get("id"), j.get("text"), j.get("hostedUrl", ""),
                        location=cats.get("location"), department=cats.get("team") or cats.get("department"),
                        posted=posted, remote=j.get("workplaceType") == "remote"))
    return rows


def read_ashby(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Ashby: a public job-board API."""
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{board['board_id']}")
    return [job("ashby", board["board_id"], j.get("id"), j.get("title"), j.get("jobUrl", ""),
                location=j.get("location"), department=j.get("department") or j.get("team"),
                posted=j.get("publishedAt"), remote=j.get("isRemote"))
            for j in data.get("jobs", [])]


def read_bamboohr(board: Dict[str, str]) -> List[Dict[str, str]]:
    """BambooHR: the careers page loads its list from /careers/list."""
    base = f"https://{board['board_id']}.bamboohr.com"
    data = get_json(f"{base}/careers/list")
    rows = []
    for j in data.get("result", []):
        loc = j.get("location") or {}
        rows.append(job("bamboohr", board["board_id"], j.get("id"), j.get("jobOpeningName"),
                        f"{base}/careers/{j.get('id')}", location=place(loc.get("city"), loc.get("state")),
                        department=j.get("departmentLabel"), remote=j.get("isRemote")))
    return rows


def read_smartrecruiters(board: Dict[str, str]) -> List[Dict[str, str]]:
    """SmartRecruiters: a public postings API, 100 at a time."""
    company = board["board_id"]
    rows, offset = [], 0
    while offset < MAX_JOBS_PER_BOARD:
        data = get_json(f"https://api.smartrecruiters.com/v1/companies/{company}/postings?limit=100&offset={offset}")
        content = data.get("content", [])
        for j in content:
            loc = j.get("location") or {}
            rows.append(job("smartrecruiters", company, j.get("id"), j.get("name"),
                            f"https://jobs.smartrecruiters.com/{company}/{j.get('id')}",
                            location=place(loc.get("city"), loc.get("region")),
                            department=(j.get("department") or {}).get("label"),
                            posted=j.get("releasedDate"), remote=loc.get("remote")))
        offset += 100
        if offset >= data.get("totalFound", 0) or not content:
            break
    return rows


def read_adp(board: Dict[str, str]) -> List[Dict[str, str]]:
    """ADP Workforce Now: the public job-requisitions feed the board page uses, 100 at a time."""
    m = re.search(r"cid=([0-9a-f-]{36})", board["board_url"], re.IGNORECASE)
    if not m:
        # The other kind of ADP board (myjobs.adp.com) isn't read yet.
        raise ValueError("not an ADP Workforce Now board")
    cid = m.group(1)
    feed = ("https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/"
            "v1/job-requisitions?cid={cid}&lang=en_US&locale=en_US&$top=100&$skip={skip}")
    rows, skip = [], 0
    while skip < MAX_JOBS_PER_BOARD:
        data = get_json(feed.format(cid=cid, skip=skip))
        reqs = data.get("jobRequisitions", [])
        for r in reqs:
            locs = r.get("requisitionLocations") or [{}]
            addr = (locs[0] or {}).get("address") or {}
            state = (addr.get("countrySubdivisionLevel1") or {}).get("codeValue")
            job_id = r.get("itemID") or r.get("clientRequisitionID")
            rows.append(job("adp", cid, job_id, r.get("requisitionTitle"),
                            "https://workforcenow.adp.com/mascsr/default/mdf/recruitment/recruitment.html"
                            f"?cid={cid}&jobId={job_id}&lang=en_US",
                            location=place(addr.get("cityName"), state), posted=r.get("postDate")))
        skip += 100
        total = (data.get("meta") or {}).get("totalNumber", 0)
        if not reqs or skip >= total:
            break
    return rows


def read_workable(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Workable: the board page POSTs to /api/v3/accounts/{id}/jobs; pages chain by a token."""
    account = board["board_id"]
    rows, token = [], None
    while len(rows) < MAX_JOBS_PER_BOARD:
        body = {"query": "", "location": [], "department": [], "worktype": [], "remote": []}
        if token:
            body["token"] = token
        data = get_json(f"https://apply.workable.com/api/v3/accounts/{account}/jobs", body)
        for j in data.get("results", []):
            loc = j.get("location") or {}
            rows.append(job("workable", account, j.get("shortcode"), j.get("title"),
                            f"https://apply.workable.com/{account}/j/{j.get('shortcode')}/",
                            location=place(loc.get("city"), loc.get("region")),
                            department=", ".join(j.get("department") or []), posted=j.get("published"),
                            remote=j.get("remote")))
        token = data.get("nextPage")
        if not token or not data.get("results"):
            break
    return rows


def read_recruitee(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Recruitee: a public offers API."""
    data = get_json(f"https://{board['board_id']}.recruitee.com/api/offers/")
    return [job("recruitee", board["board_id"], j.get("id"), j.get("title"), j.get("careers_url", ""),
                location=j.get("location") or place(j.get("city"), j.get("state_code")),
                department=j.get("department"), posted=j.get("published_at"), remote=j.get("remote"))
            for j in data.get("offers", [])]


def read_breezy(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Breezy HR: every board serves its jobs as JSON at /json."""
    data = get_json(f"https://{board['board_id']}.breezy.hr/json")
    rows = []
    for j in data if isinstance(data, list) else []:
        loc = j.get("location") or {}
        rows.append(job("breezy", board["board_id"], j.get("id"), j.get("name"), j.get("url", ""),
                        location=loc.get("name"), department=j.get("department"),
                        posted=j.get("published_date"), remote=loc.get("is_remote")))
    return rows


# Systems whose answer format we've only seen partly: the first answer from each is saved to
# samples/shapes.txt, so the next code change can be checked against real data.
SHAPES: Dict[str, str] = {}
SHAPES_LOCK = threading.Lock()


def note_shape(system: str, url: str, text: str) -> None:
    """Keep the first non-empty answer from a system (its first 3,000 characters)."""
    with SHAPES_LOCK:
        if system not in SHAPES and text.strip():
            SHAPES[system] = f"URL: {url}\n{text[:3000]}"


def clean_text(fragment: str) -> str:
    """Visible text of an HTML fragment: tags removed, "&amp;" turned back into "&", spaces tidied."""
    return " ".join(fb.html.unescape(re.sub(r"<[^>]+>", " ", fragment or "")).split())


# The link reader: systems whose board pages list every job as a link with a recognizable address.
# For each: the job-link pattern (groups: address, job ID, link text), and the page to read
# ({board} is the board address, {page} the page number for boards split over pages).
LINK_SYSTEMS = {
    "jazzhr": (r'href="(https?://[a-z0-9-]+\.applytojob\.com/apply/([A-Za-z0-9]+)/[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "careerplug": (r'href="(/jobs/(\d+)[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "hiringthing": (r'href="(/job/(\d+)/[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "applicantstack": (r'href="(https?://[^"]*applicantstack\.com/x/detail/([a-z0-9]+)[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "hirebridge": (r'href="([^"]*jid=(\d+)[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "trinet": (r'href="([^"]*/jobs/(\d+)[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "jobvite": (r'href="(/[a-z0-9-]+/job/([A-Za-z0-9]+))"[^>]*>(.*?)</a>', "{board}"),
    "paycor": (r'href="([^"]*JobIntroduction\.action[^"]*id=([0-9a-f]+)[^"]*)"[^>]*>(.*?)</a>', "{board}"),
    "icims": (r'href="(https?://[^"]*icims\.com/jobs/(\d+)/[^"]*)"[^>]*>(.*?)</a>',
              "{root}/jobs/search?pr={page}&in_iframe=1"),
}
# Link text that isn't a job title.
NOT_TITLES = re.compile(r"^(learn more|apply( now)?|view( job| details)?|details|read more|more info|share)$", re.I)


def read_links(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Read a board in LINK_SYSTEMS: fetch its page(s) and turn each job link into a row."""
    system = board["ats_platform"]
    pattern, page_url = LINK_SYSTEMS[system]
    # iCIMS addresses end in "/jobs"; its search pages hang off the part before that.
    root = re.sub(r"/jobs/?$", "", board["board_url"].rstrip("/"))
    found: Dict[str, Dict[str, str]] = {}
    for page in range(10 if "{page}" in page_url else 1):
        url = page_url.format(board=board["board_url"], root=root, page=page)
        final, text = fb.fetch_with_fallback(url)
        before = len(found)
        for href, job_id, label in re.findall(pattern, text, re.IGNORECASE | re.DOTALL):
            title = clean_text(label)
            # iCIMS prefixes "Job Title"; CareerPlug appends "Location: ...".
            title = re.sub(r"^Job Title\s+", "", title)
            location = ""
            if " Location: " in title:
                title, location = title.split(" Location: ", 1)
            if not title or NOT_TITLES.match(title):
                continue
            # A job linked twice keeps its first, fuller entry.
            found.setdefault(job_id, job(system, board["board_id"], job_id, title,
                                         urllib.parse.urljoin(final, fb.html.unescape(href)), location=location))
        # No new jobs on this page: the last page was the one before.
        if len(found) == before or len(found) >= MAX_JOBS_PER_BOARD:
            break
    return list(found.values())


def read_paylocity(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Paylocity: the board page embeds its job list as window.pageData = {...}."""
    final, text = fb.fetch_with_fallback(board["board_url"])
    m = re.search(r"window\.pageData\s*=\s*(\{.*?\});\s*\n", text, re.DOTALL)
    if not m:
        raise ValueError("no pageData on the board page")
    data = json.loads(m.group(1))
    jobs = data.get("Jobs") or []
    if jobs:
        note_shape("paylocity", final, json.dumps(jobs[:2]))
    rows = []
    for j in jobs:
        loc = j.get("JobLocation") or {}
        job_id = j.get("JobId")
        rows.append(job("paylocity", board["board_id"], job_id, j.get("JobTitle"),
                        f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{job_id}",
                        location=place(loc.get("City"), loc.get("State")) or j.get("LocationName"),
                        department=j.get("HiringDepartment"), posted=j.get("PublishedDate"),
                        remote=j.get("IsRemote")))
    return rows


# NEOGOV's feed puts its own fields in this XML "namespace" (a prefix that keeps them apart
# from standard RSS fields); ElementTree writes namespaced names as "{namespace}name".
NEOGOV_NS = "{http://www.neogov.com/namespaces/JobListing}"


def read_neogov(board: Dict[str, str]) -> List[Dict[str, str]]:
    """
    NEOGOV (governmentjobs.com, schooljobs.com): every agency has an RSS feed of its open jobs,
    with department, location and salary range.
    """
    host = "https://www.schooljobs.com" if "schooljobs.com" in board["board_url"] else "https://www.governmentjobs.com"
    agency = board["board_id"]
    text = fetch_text(f"{host}/SearchEngine/JobsFeed?agency={agency}", headers={"Accept": "application/rss+xml, */*"})
    # Some feeds start with an invisible byte-order mark, which the XML reader rejects.
    root = ET.fromstring(text.lstrip("\ufeff").encode("utf-8"))
    rows = []
    for item in root.iter("item"):
        def field(name: str) -> str:
            # A NEOGOV field's text, or "" if the item doesn't have it.
            return (item.findtext(NEOGOV_NS + name) or "").strip()
        low, high, per = field("minimumSalary"), field("maximumSalary"), field("salaryInterval")
        salary = f"{low}-{high} per {per.lower()}" if low and high and per else ""
        # The feed's date looks like "Fri, 13 Nov 2026 19:05:51 GMT"; keep it as a plain date.
        try:
            posted = datetime.datetime.strptime((item.findtext("pubDate") or "")[:16], "%a, %d %b %Y").date().isoformat()
        except ValueError:
            posted = ""
        rows.append(job("neogov", agency, field("jobId") or item.findtext("guid"), item.findtext("title"),
                        item.findtext("link") or "", location=field("location"), department=field("department"),
                        posted=posted, salary=salary))
    return rows


def read_ukg(board: Dict[str, str]) -> List[Dict[str, str]]:
    """UKG Pro (UltiPro): the board page POSTs a search to .../JobBoardView/LoadSearchResults, 50 at a time."""
    m = re.match(r"(https://[^/]+)/([A-Za-z0-9]+)/JobBoard/([0-9a-f-]{36})", board["board_url"], re.IGNORECASE)
    if not m:
        raise ValueError("not a UKG Pro board address")
    host, tenant, guid = m.groups()
    api = f"{host}/{tenant}/JobBoard/{guid}/JobBoardView/LoadSearchResults"
    rows, skip = [], 0
    while skip < MAX_JOBS_PER_BOARD:
        data = get_json(api, {"opportunitySearch": {"Top": 50, "Skip": skip, "QueryString": "",
                                                    "OrderBy": [{"Value": "postedDateDesc", "PropertyName": "PostedDate",
                                                                 "Ascending": False}], "Filters": []},
                              "matchCriteria": {"PreferredJobs": [], "Educations": [], "LicenseAndCertifications": [],
                                                "Skills": [], "hasNoLicenses": False, "SkippedSkills": []}})
        if skip == 0:
            note_shape("ukg", api, json.dumps(data)[:3000])
        opps = data.get("opportunities") or []
        for o in opps:
            locs = o.get("Locations") or [{}]
            addr = (locs[0] or {}).get("Address") or {}
            rows.append(job("ukg", board["board_id"], o.get("Id"), o.get("Title"),
                            f"{host}/{tenant}/JobBoard/{guid}/OpportunityDetail?opportunityId={o.get('Id')}",
                            location=place(addr.get("City"), (addr.get("State") or {}).get("Code")),
                            department=o.get("JobCategoryName"), posted=o.get("PostedDate")))
        skip += 50
        if not opps or skip >= (data.get("totalCount") or 0):
            break
    return rows


def read_oracle(board: Dict[str, str]) -> List[Dict[str, str]]:
    """Oracle Recruiting Cloud: the candidate site reads a public REST resource, 200 at a time."""
    m = re.match(r"https://([^/]+)/hcmUI/CandidateExperience/[a-z-]+/sites/([A-Za-z0-9_-]+)", board["board_url"], re.I)
    if not m:
        raise ValueError("not an Oracle candidate site address")
    host, site = m.groups()
    rows, offset = [], 0
    while offset < MAX_JOBS_PER_BOARD:
        url = (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions?onlyData=true"
               f"&expand=requisitionList&finder=findReqs;siteNumber={site},limit=200,offset={offset}")
        data = get_json(url)
        if offset == 0:
            note_shape("oracle", url, json.dumps(data)[:3000])
        items = data.get("items") or [{}]
        reqs = items[0].get("requisitionList") or []
        for r in reqs:
            rows.append(job("oracle", board["board_id"], r.get("Id"), r.get("Title"),
                            f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{r.get('Id')}",
                            location=r.get("PrimaryLocation"), department=r.get("Organization"),
                            posted=r.get("PostedDate"), remote=r.get("WorkplaceType")))
        offset += 200
        if len(reqs) < 200:
            break
    return rows


def read_applicantpro(board: Dict[str, str]) -> List[Dict[str, str]]:
    """
    ApplicantPro and isolved Hire (one platform): the board page names its "domain_id", and the
    page's script loads the jobs from /core/jobs/{domain_id}.
    """
    final, text = fb.fetch_with_fallback(board["board_url"])
    m = re.search(r'"domain_id"\s*:\s*"(\d+)"', text)
    if not m:
        raise ValueError("no domain_id on the board page")
    host = urllib.parse.urlsplit(final).netloc
    # The page hands its script a settings block, "getParams : {...}"; the jobs address takes it
    # as a parameter. Send it back as found (or "{}" if the page has none).
    params = re.search(r"getParams\s*:\s*(\{.*?\})\s*,\s*\n", text, re.DOTALL)
    url = (f"https://{host}/core/jobs/{m.group(1)}?getParams="
           + urllib.parse.quote(params.group(1) if params else "{}"))
    answer = fetch_text(url, headers={"Accept": "application/json", "X-Requested-With": "XMLHttpRequest"})
    note_shape(board["ats_platform"], url, answer)
    data = json.loads(answer)
    # The list may sit at the top or under "data"; accept either.
    jobs = data.get("data", data) if isinstance(data, dict) else data
    jobs = jobs.get("jobs", []) if isinstance(jobs, dict) else jobs
    rows = []
    for j in jobs or []:
        job_id = j.get("id") or j.get("jobId")
        rows.append(job(board["ats_platform"], board["board_id"], job_id, j.get("title") or j.get("jobTitle"),
                        j.get("jobUrl") or f"https://{host}/jobs/{job_id}",
                        location=place(j.get("city"), j.get("abbreviation") or j.get("state")),
                        department=j.get("department") or j.get("categoryName"),
                        posted=j.get("startDate") or j.get("postedDate"), remote=j.get("workplaceType")))
    return rows


# USAJobs search API. It needs a free key and the email it was requested with, both read from
# environment variables (GitHub Actions fills them in from the repo's secrets). Without them,
# USAJobs is skipped.
USAJOBS_API = "https://data.usajobs.gov/api/search"
# Federal jobs are searched by keyword rather than read in full: USAJobs lists tens of thousands
# of openings, most of them far from impact, data and evaluation work.
# USAJobs searches the whole announcement, so single words like "data" match thousands of
# unrelated jobs; phrases keep the results close to impact, data and evaluation work.
USAJOBS_KEYWORDS = ["program evaluation", "evaluation", "impact", "performance measurement",
                    "data analytics", "data scientist", "data analysis", "research analyst",
                    "social science analyst", "statistician", "policy analyst", "program analyst",
                    "learning", "grants management", "performance management"]
# USAJobs is the whole federal government, not one employer's board, so it gets a higher cap.
USAJOBS_MAX_JOBS = 20000
# The most results USAJobs returns per page, and the most pages to read per keyword.
USAJOBS_PAGE_SIZE = 500
USAJOBS_MAX_PAGES = 10
# The board row for USAJobs; it matches the federal row in gov_orgs.csv.
USAJOBS_BOARD = {"ats_platform": "usajobs", "board_id": "usajobs", "board_url": "https://www.usajobs.gov",
                 "org_names": ["U.S. federal government (USAJobs)"], "ein": "GOV-usajobs.gov",
                 "state": "US", "size_tier": "A", "name": "U.S. federal government (USAJobs)"}


def read_usajobs(board: Dict[str, str]) -> List[Dict[str, str]]:
    """USAJobs: search each keyword through the official API and keep each opening once."""
    key, email = os.environ.get("USAJOBS_API_KEY", ""), os.environ.get("USAJOBS_EMAIL", "")
    if not key or not email:
        raise ValueError("USAJOBS_API_KEY or USAJOBS_EMAIL is not set")
    # USAJobs wants the registered email as the User-Agent, and the key in its own header.
    headers = {"Host": "data.usajobs.gov", "User-Agent": email, "Authorization-Key": key,
               "Accept": "application/json"}
    found: Dict[str, Dict[str, str]] = {}
    for keyword in USAJOBS_KEYWORDS:
        for page in range(1, USAJOBS_MAX_PAGES + 1):
            query = urllib.parse.urlencode({"Keyword": keyword, "ResultsPerPage": USAJOBS_PAGE_SIZE, "Page": page})
            data = json.loads(fetch_text(f"{USAJOBS_API}?{query}", headers=headers))
            result = data.get("SearchResult") or {}
            items = result.get("SearchResultItems") or []
            for item in items:
                d = item.get("MatchedObjectDescriptor") or {}
                job_id = item.get("MatchedObjectId") or d.get("PositionID")
                if job_id in found:
                    continue
                pay = (d.get("PositionRemuneration") or [{}])[0]
                low, high = pay.get("MinimumRange"), pay.get("MaximumRange")
                # "Per Year" -> "year"; pay ranges come as text like "98496.0".
                per = (pay.get("Description") or "").replace("Per ", "").lower()
                salary = f"{float(low):.0f}-{float(high):.0f} per {per}" if low and high and per else ""
                details = (d.get("UserArea") or {}).get("Details") or {}
                row = job("usajobs", "usajobs", job_id, d.get("PositionTitle"), d.get("PositionURI", ""),
                          location=d.get("PositionLocationDisplay"), department=d.get("OrganizationName"),
                          posted=d.get("PublicationStartDate"), salary=salary,
                          remote=details.get("RemoteIndicator") is True)
                # Each federal job names its own agency, e.g. "Department of Health and Human Services".
                row["org_name"] = d.get("DepartmentName") or d.get("OrganizationName") or ""
                found[job_id] = row
            # The last page reached: fewer results than a full page.
            if len(items) < USAJOBS_PAGE_SIZE:
                break
            time.sleep(1)
    return list(found.values())


# Which reader handles which system.
READERS: Dict[str, Callable[[Dict[str, str]], List[Dict[str, str]]]] = {
    "workday": read_workday, "greenhouse": read_greenhouse, "lever": read_lever, "ashby": read_ashby,
    "bamboohr": read_bamboohr, "smartrecruiters": read_smartrecruiters, "adp": read_adp,
    "workable": read_workable, "recruitee": read_recruitee, "breezy": read_breezy,
    "paylocity": read_paylocity, "neogov": read_neogov, "ukg": read_ukg, "oracle": read_oracle,
    "applicantpro": read_applicantpro, "isolved": read_applicantpro, "usajobs": read_usajobs,
}
# Every system in LINK_SYSTEMS uses the link reader.
READERS.update({system: read_links for system in LINK_SYSTEMS})


# ---------------------------------------------------------------------------
# Samples from systems without a reader
# ---------------------------------------------------------------------------

def save_samples(boards: List[Dict[str, str]], folder: str) -> int:
    """Save raw pages from a few boards of each system in SAMPLE_SYSTEMS. Returns how many were saved."""
    os.makedirs(folder, exist_ok=True)
    by_system = collections.defaultdict(list)
    for b in boards:
        if b["ats_platform"] in SAMPLE_SYSTEMS and len(by_system[b["ats_platform"]]) < SAMPLES_PER_SYSTEM:
            by_system[b["ats_platform"]].append(b)
    saved = 0
    for system, picks in by_system.items():
        for n, b in enumerate(picks, 1):
            # The board page itself, then any extra addresses for this system.
            # Each extra address is a string, or (address, headers) when it needs request headers.
            probes = [(p, None) if isinstance(p, str) else p for p in SAMPLE_SYSTEMS[system]]
            urls = [(b["board_url"], None)] + [(u.format(id=b["board_id"], board=b["board_url"].rstrip("/")), h)
                                               for u, h in probes]
            for k, (url, headers) in enumerate(urls):
                try:
                    if headers:
                        final, text = url, fetch_text(url, headers=dict(headers, Accept="text/html, */*"))
                    else:
                        final, text = fb.fetch_with_fallback(url)
                except (fb.NETWORK_ERRORS + (TimeoutError,)) as err:
                    final, text = url, f"ERROR: {err!r}"
                name = os.path.join(folder, f"{system}_{n}_{k}.txt")
                with open(name, "w", encoding="utf-8") as f:
                    # The address asked for and the one landed on, then the page.
                    f.write(f"URL: {url}\nFINAL: {final}\n\n{text[:SAMPLE_BYTES]}")
                saved += 1
    return saved


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def boards_to_read(rows: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """
    One entry per board address from job_boards.csv. A board several organizations share
    (a statewide government board, say) lists all their names; the largest tier is kept.
    """
    order = {t: i for i, t in enumerate(fb.TIER_ORDER)}
    boards: Dict[str, Dict[str, str]] = {}
    for r in rows:
        url = r.get("board_url", "")
        if not url or r.get("ats_platform") in ("site_page", "", None):
            continue
        key = url.lower().rstrip("/")
        if key not in boards:
            boards[key] = dict(r, org_names=[r["name"]])
            continue
        b = boards[key]
        if r["name"] not in b["org_names"]:
            b["org_names"].append(r["name"])
        if order.get(r["size_tier"], 9) < order.get(b["size_tier"], 9):
            b.update(ein=r["ein"], size_tier=r["size_tier"], state=r["state"])
    return list(boards.values())


def tag_job(row: Dict[str, str], board: Dict[str, str]) -> Dict[str, str]:
    """Add the board's organization details and the relevance flags to a job row."""
    ein = board.get("ein", "")
    row.update(board_url=board["board_url"], org_name=row.get("org_name") or " | ".join(board["org_names"][:3]), ein=ein,
               state=board.get("state", ""), size_tier=board.get("size_tier", ""),
               sector="government" if ein.startswith(("GOV-", "LEA-")) else "nonprofit")
    # The relevant words found in the title, e.g. "evaluat, data".
    hits = sorted({m.lower() for m in RELEVANT.findall(row["title"])})
    row["relevant"] = ", ".join(hits)
    row["senior"] = "yes" if SENIOR.search(row["title"]) else ""
    return row


def read_system(system: str, boards: List[Dict[str, str]], stop_at: Optional[float],
                results: Dict[str, Tuple[str, List[Dict[str, str]]]], lock: threading.Lock) -> None:
    """Read every board of one system, a few at a time, storing (status, jobs) per board."""
    reader = READERS[system]
    workers, pause = PACE.get(system, PACE["default"])

    def one(board: Dict[str, str]) -> None:
        # Out of time: leave the board unread; its jobs from the last run are kept.
        if stop_at is not None and time.monotonic() > stop_at:
            return
        try:
            # A cap per board keeps one huge board from swamping the file; USAJobs gets its own.
            cap = USAJOBS_MAX_JOBS if system == "usajobs" else MAX_JOBS_PER_BOARD * 2
            rows = [tag_job(r, board) for r in reader(board)][:cap]
            outcome = ("ok", rows)
        except Exception as err:  # Any failure: keep this board's earlier jobs, note the error.
            outcome = (f"error: {type(err).__name__}: {str(err)[:120]}", [])
        with lock:
            results[board["board_url"]] = outcome
        time.sleep(pause)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, boards))


def read_jobs_file(path: str) -> List[Dict[str, str]]:
    """Read jobs.csv.gz from an earlier run; a missing file gives an empty list."""
    if not os.path.exists(path):
        return []
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def write_jobs(path: str, rows: List[Dict[str, str]], compress: bool) -> None:
    """Write a jobs file (gzip-compressed or plain), sorted, through a temporary file."""
    rows = sorted(rows, key=lambda r: (r["sector"], r["org_name"], r["title"]))
    tmp = path + ".tmp"
    opener = gzip.open if compress else open
    with opener(tmp, "wt", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=JOB_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, path)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Pull open jobs from every job board.")
    parser.add_argument("--boards", default=os.path.join(HERE, "job_boards.csv"), help="Input: job_boards.csv.")
    parser.add_argument("--out", default=os.path.join(HERE, "jobs.csv.gz"), help="Output: every open job.")
    parser.add_argument("--relevant", default=os.path.join(HERE, "relevant_jobs.csv"),
                        help="Output: jobs with relevant titles.")
    parser.add_argument("--samples", default=os.path.join(HERE, "samples"), help="Folder for raw samples.")
    parser.add_argument("--systems", default="", help="Comma-separated systems to read. Default: all with a reader.")
    parser.add_argument("--max-minutes", type=float, default=None, help="Stop starting boards after this long.")
    parser.add_argument("--no-samples", action="store_true", help="Skip saving samples.")
    args = parser.parse_args(argv)

    started = time.monotonic()
    stop_at = started + args.max_minutes * 60 if args.max_minutes is not None else None
    today = datetime.date.today().isoformat()

    with open(args.boards, encoding="utf-8", newline="") as f:
        boards = boards_to_read(list(csv.DictReader(f)))
    # USAJobs isn't in job_boards.csv (it's one site for the whole federal government):
    # add it when its key is available.
    if os.environ.get("USAJOBS_API_KEY") and os.environ.get("USAJOBS_EMAIL"):
        boards.append(dict(USAJOBS_BOARD, org_names=list(USAJOBS_BOARD["org_names"])))
    else:
        print("USAJobs skipped: USAJOBS_API_KEY and USAJOBS_EMAIL aren't both set.")
    systems = [s.strip() for s in args.systems.split(",") if s.strip()] or list(READERS)
    print(f"Boards in job_boards.csv: {len(boards)}; with a reader: "
          f"{sum(b['ats_platform'] in READERS for b in boards)}")

    # Raw samples first: quick, and useful even if the run is stopped later.
    if not args.no_samples:
        print(f"Samples saved: {save_samples(boards, args.samples)}")

    # Read each system on its own thread, so a slow system doesn't hold up the rest.
    results: Dict[str, Tuple[str, List[Dict[str, str]]]] = {}
    lock = threading.Lock()
    threads = [threading.Thread(target=read_system, daemon=True,
                                args=(s, [b for b in boards if b["ats_platform"] == s], stop_at, results, lock))
               for s in systems if s in READERS]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # The first answers from systems whose format we've only partly seen.
    if SHAPES and not args.no_samples:
        os.makedirs(args.samples, exist_ok=True)
        with open(os.path.join(args.samples, "shapes.txt"), "w", encoding="utf-8") as f:
            for system, text in sorted(SHAPES.items()):
                f.write(f"===== {system}\n{text}\n\n")

    # Merge with the last run: keep first_seen for jobs still open, and keep the last run's
    # jobs for boards that failed or weren't reached this time.
    earlier = read_jobs_file(args.out)
    first_seen = {r["job_key"]: r.get("first_seen", today) for r in earlier}
    read_ok = {url for url, (status, _) in results.items() if status == "ok"}
    # Boards still on the list; jobs from boards that dropped off it are dropped too.
    listed = {b["board_url"] for b in boards}
    jobs: Dict[str, Dict[str, str]] = {}
    for r in earlier:
        if r["board_url"] not in read_ok and r["board_url"] in listed:
            jobs[r["job_key"]] = r
    for url, (status, rows) in results.items():
        for r in rows:
            r["first_seen"] = first_seen.get(r["job_key"], today)
            r["last_seen"] = today
            jobs[r["job_key"]] = r

    rows = list(jobs.values())
    write_jobs(args.out, rows, compress=True)
    relevant = [r for r in rows if r.get("relevant")]
    write_jobs(args.relevant, relevant, compress=False)

    # Summary, per system: boards read, failed, and jobs found.
    print(f"\nOpen jobs: {len(rows)} ({sum(r['first_seen'] == today for r in rows)} new today); "
          f"with relevant titles: {len(relevant)} ({sum(1 for r in relevant if r.get('senior'))} senior)")
    by_system = collections.defaultdict(lambda: [0, 0, 0])
    errors = collections.Counter()
    system_of = {b["board_url"]: b["ats_platform"] for b in boards}
    for url, (status, found) in results.items():
        system = system_of.get(url, "?")
        by_system[system][0 if status == "ok" else 1] += 1
        by_system[system][2] += len(found)
        if status != "ok":
            errors[(system, status[:60])] += 1
    for system, (ok, failed, count) in sorted(by_system.items(), key=lambda kv: -kv[1][2]):
        print(f"  {system}: {ok} boards read, {failed} failed, {count} jobs")
    if errors:
        print("Most common errors:")
        for (system, status), n in errors.most_common(12):
            print(f"  {n:5} {system}: {status}")
    print(f"Run time: {(time.monotonic() - started) / 60:.0f} min")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
