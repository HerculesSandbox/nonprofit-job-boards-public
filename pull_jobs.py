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
PACE = {"default": (4, 0.3), "workday": (4, 0.3), "adp": (3, 0.5), "paylocity": (3, 0.5),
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
# Each entry lists extra addresses to try besides the board page; {id} is the board ID.
SAMPLE_SYSTEMS = {
    "paylocity": ["https://recruiting.paylocity.com/recruiting/v2/api/feed/jobs/{id}"],
    "paycom": [],
    "ukg": [],
    "icims": ["{board}/search?pr=0&in_iframe=1"],
    "isolved": [],
    "jazzhr": [],
    "ukg_ready": [],
    "applicantpro": [],
    "paycor": [],
    "oracle": [],
    "dayforce": [],
    "neogov": ["https://www.governmentjobs.com/careers/home/index?agency={id}&sort=PositionTitle"
               "&isDescendingSort=false"],
    "applitrack": [],
    "rippling": ["https://ats.rippling.com/api/v2/board/{id}/jobs"],
    "taleo": [],
    "applicantstack": [],
    "trinet": [],
    "careerplug": [],
    "gusto": [],
    "hiringthing": [],
    "idealist": [],
    "peopleadmin": [],
    "pinpoint": ["{board}/postings.json"],
    "jobvite": [],
    "zoho": [],
    "hirebridge": [],
    "hireology": [],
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
               "title", "department", "location", "remote", "posted", "job_url", "relevant",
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
    req = urllib.request.Request(url, data=body, headers=req_headers)
    with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def job(platform: str, board_id: str, job_id, title, job_url: str, location="", department="",
        posted="", remote="") -> Dict[str, str]:
    """One job as a row. job_key identifies it across runs: system, board and the system's job ID."""
    return {"job_key": f"{platform}:{board_id}:{job_id}", "platform": platform,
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


# Which reader handles which system.
READERS: Dict[str, Callable[[Dict[str, str]], List[Dict[str, str]]]] = {
    "workday": read_workday, "greenhouse": read_greenhouse, "lever": read_lever, "ashby": read_ashby,
    "bamboohr": read_bamboohr, "smartrecruiters": read_smartrecruiters, "adp": read_adp,
    "workable": read_workable, "recruitee": read_recruitee, "breezy": read_breezy,
}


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
            urls = [b["board_url"]] + [u.format(id=b["board_id"], board=b["board_url"].rstrip("/"))
                                       for u in SAMPLE_SYSTEMS[system]]
            for k, url in enumerate(urls):
                try:
                    final, text = fb.fetch_with_fallback(url)
                except fb.NETWORK_ERRORS as err:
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
    row.update(board_url=board["board_url"], org_name=" | ".join(board["org_names"][:3]), ein=ein,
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
            rows = [tag_job(r, board) for r in reader(board)][:MAX_JOBS_PER_BOARD * 2]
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
