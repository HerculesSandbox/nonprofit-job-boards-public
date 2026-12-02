"""
Stage 4b: save the full posting text for the jobs worth scoring.

Input:  relevant_jobs.csv from pull_jobs.py (by default only rows marked senior).
        descriptions.jsonl.gz from the last run, if any: postings already saved are reused, so each
        day only new jobs are fetched.
Output: descriptions.jsonl.gz, one JSON object per line:
        {"job_key", "job_url", "method", "chars", "fetched", "text"}
        method says how the text was found: a system's API ("workday", "greenhouse", "lever",
        "smartrecruiters"), the page's structured job data ("jsonld"), or the page's visible text ("page").
        Postings whose text is very short (pages that need a browser to show the job) are kept but
        marked with a small "chars" count, so the scorer can tell a thin record from a full one.

    python3 fetch_descriptions.py --max-minutes 40
"""
import argparse                                   # command-line options
import concurrent.futures                         # fetch several postings at once
import csv                                        # read relevant_jobs.csv
import datetime                                   # date stamp for each saved posting
import gzip                                       # the output is gzip-compressed
import json                                       # parse API answers and write JSON lines
import os                                         # check whether the cache file exists
import re                                         # find addresses, IDs and HTML blocks
import sys                                        # exit code
import threading                                  # per-system request limits
import time                                       # pacing and the time limit
from typing import Dict, List, Optional, Tuple    # type hints (Python 3.8 style)

import pull_jobs as pj                            # reuse its polite fetching and HTML-to-text helpers

# Keep at most this many characters of a posting (long ones are mostly benefits boilerplate).
MAX_CHARS = 40_000
# Below this many characters a record is "thin": probably a page that needs a browser.
THIN_CHARS = 400
# Pause after each request a worker makes, so no system is hit hard.
PAUSE_SECONDS = 0.5
# At most this many requests at once to any one system (Workday answered bursts of 8 with errors).
PER_SYSTEM = 2
# Systems that need gentler handling: one request at a time and a longer pause.
# Workday still answered "429 Too Many Requests" at two at a time.
SLOW_SYSTEMS = {"workday": (1, 2.0)}                                  # system -> (requests at once, pause seconds)
LIMITS: Dict[str, threading.Semaphore] = {}                           # one gate per system, made on first use
LIMITS_LOCK = threading.Lock()                                        # guards creating the gates


def system_gate(platform: str) -> threading.Semaphore:
    """The shared gate for one system, so no more than PER_SYSTEM of its requests run at once."""
    with LIMITS_LOCK:
        return LIMITS.setdefault(platform, threading.Semaphore(SLOW_SYSTEMS.get(platform, (PER_SYSTEM, 0))[0]))


# ---------------------------------------------------------------------------
# Where each job's text lives
# ---------------------------------------------------------------------------

def detail_source(row: Dict[str, str]) -> Tuple[str, str]:
    """
    Pick the best address for a job's full text. Returns (method, url).
    Systems with a public API get their API address; everything else gets the posting page.
    """
    platform = row.get("platform", "")                                # e.g. "greenhouse"
    parts = row.get("job_key", "").split(":", 2)                      # "system:board:job id"
    board, job_id = (parts[1], parts[2]) if len(parts) == 3 else ("", "")
    url = row.get("job_url", "")
    if platform == "workday":
        # https://tenant.wd5.myworkdayjobs.com/Site/job/City/Title_R123 -> the JSON detail address.
        m = re.match(r"(https://([a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?([^/?#]+)(/job/.+)$",
                     url, re.IGNORECASE)
        if m:
            host, tenant, site, path = m.groups()
            return "workday", f"{host}/wday/cxs/{tenant}/{site}{path}"
    if platform == "greenhouse" and board and job_id:
        return "greenhouse", f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{job_id}"
    if platform == "lever" and board and job_id:
        return "lever", f"https://api.lever.co/v0/postings/{board}/{job_id}"
    if platform == "smartrecruiters" and board and job_id:
        return "smartrecruiters", f"https://api.smartrecruiters.com/v1/companies/{board}/postings/{job_id}"
    if platform == "oracle":
        # .../hcmUI/CandidateExperience/en/sites/{site}/job/{id} -> the public requisition-details resource.
        m = re.match(r"https://([^/]+)/hcmUI/CandidateExperience/[a-z-]+/sites/([A-Za-z0-9_-]+)/job/(\d+)", url, re.I)
        if m:
            host, site, req = m.groups()
            return "oracle", (f"https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
                              f"?expand=all&onlyData=true&finder=ById;Id=%22{req}%22,siteNumber={site}")
    if platform == "bamboohr":
        # https://{company}.bamboohr.com/careers/{id} -> the JSON the page itself loads.
        m = re.match(r"(https://[a-z0-9-]+\.bamboohr\.com)/careers/(\d+)", url, re.I)
        if m:
            return "bamboohr", f"{m.group(1)}/careers/{m.group(2)}/detail"
    if platform == "workable" and board and job_id:
        return "workable", f"https://apply.workable.com/api/v2/accounts/{board}/jobs/{job_id}"
    if platform == "adp":
        # The posting address carries the company (cid) and requisition (jobId) IDs.
        cid, jid = re.search(r"cid=([0-9a-f-]{36})", url, re.I), re.search(r"jobId=([^&]+)", url)
        if cid and jid:
            return "adp", ("https://workforcenow.adp.com/mascsr/default/careercenter/public/events/staffing/"
                           f"v1/job-requisitions/{jid.group(1)}?cid={cid.group(1)}&lang=en_US&locale=en_US")
    return "page", url                                                # read the posting page itself


# ---------------------------------------------------------------------------
# Turning each answer into plain text
# ---------------------------------------------------------------------------

def text_from_api(method: str, data) -> str:
    """Plain text of a posting from a system's API answer (already parsed from JSON)."""
    if method == "workday":
        info = data.get("jobPostingInfo") or {}                      # Workday wraps the posting here
        return pj.clean_text(info.get("jobDescription", ""))
    if method == "greenhouse":
        # Greenhouse sends the posting as HTML that is itself HTML-escaped ("&lt;p&gt;"): unescape first.
        return pj.clean_text(pj.fb.html.unescape(data.get("content", "")))
    if method == "lever":
        pieces = [data.get("descriptionPlain", "")]                   # the opening description
        for block in data.get("lists") or []:                         # headed lists: duties, requirements...
            pieces.append(block.get("text", "") + ": " + pj.clean_text(block.get("content", "")))
        pieces.append(data.get("additionalPlain", ""))                # closing notes (pay, benefits)
        return " ".join(p for p in pieces if p)
    if method == "smartrecruiters":
        sections = ((data.get("jobAd") or {}).get("sections") or {})  # company, job, qualifications, more
        order = ["jobDescription", "qualifications", "additionalInformation", "companyDescription"]
        return " ".join(pj.clean_text((sections.get(k) or {}).get("text", "")) for k in order)
    if method == "oracle":
        item = (data.get("items") or [{}])[0]                         # one requisition per answer
        keys = ["ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr", "CorporateDescriptionStr"]
        return " ".join(pj.clean_text(item.get(k) or "") for k in keys).strip()
    if method == "bamboohr":
        opening = ((data.get("result") or {}).get("jobOpening") or {})
        return pj.clean_text(opening.get("description", ""))
    if method == "workable":
        return " ".join(pj.clean_text(data.get(k) or "") for k in ("description", "requirements", "benefits")).strip()
    if method == "adp":
        return pj.clean_text(data.get("requisitionDescription", ""))
    return ""


def jsonld_text(page: str) -> str:
    """
    Many job pages carry the posting as structured data for search engines
    (<script type="application/ld+json"> with "@type": "JobPosting"). Use it when present:
    it's the posting alone, without menus and footers.
    """
    for block in re.findall(r'<script[^>]*application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue                                                  # malformed block: try the next one
        # The data may be one object, a list, or an object with an "@graph" list.
        items = data if isinstance(data, list) else data.get("@graph", [data]) if isinstance(data, dict) else []
        for item in items:
            if isinstance(item, dict) and "JobPosting" in str(item.get("@type", "")):
                fields = [item.get(k, "") for k in ("description", "responsibilities", "qualifications",
                                                     "skills", "educationRequirements", "experienceRequirements")]
                # Some sites escape the HTML inside the data ("&lt;p&gt;"): unescape first, then strip tags.
                text = " ".join(pj.clean_text(pj.fb.html.unescape(f)) for f in fields if isinstance(f, str) and f)
                if text:
                    return text
    return ""


def ukg_text(page: str) -> str:
    """UKG Pro Recruiting pages build the posting from data in a script ("CandidateOpportunityDetail({...})")."""
    m = re.search(r"CandidateOpportunityDetail\((\{.*?\})\)\s*[;,)]", page, re.S)
    if not m:
        return ""
    try:
        data = json.loads(m.group(1))                                 # the opportunity's fields
    except ValueError:
        return ""
    keys = ["Description", "Responsibilities", "Qualifications", "PreferredQualifications", "RequiredQualifications"]
    parts = (pj.clean_text(pj.fb.html.unescape(data.get(k) or "")) for k in keys)
    return " ".join(p for p in parts if p)                            # skip empty fields (no double spaces)


def looks_like_code(text: str) -> bool:
    """Page-template code (knockout bindings, script fragments) that slipped through as 'visible text'."""
    return bool(re.search(r"\$\.t\(|function\s*\(|data-bind|&&\s*\w+\(\)", text[:2000]))


def page_text(page: str) -> str:
    """Visible text of a whole page, without scripts, styles, menus, headers and footers."""
    page = re.sub(r"<(script|style|noscript|nav|header|footer|svg)\b.*?</\1>", " ", page, flags=re.S | re.I)
    return pj.clean_text(page)


def fetch_text_for(method: str, url: str) -> Tuple[str, str]:
    """Fetch and convert one posting. Returns (text, method actually used); raises on errors."""
    if method == "page":
        raw = pj.fetch_text(url)                                      # the posting page's HTML
        text = jsonld_text(raw)                                       # structured job data first
        if len(text) >= THIN_CHARS:
            return text, "jsonld"
        text = ukg_text(raw)                                          # UKG's embedded posting data
        if len(text) >= THIN_CHARS:
            return text, "ukg"
        text = page_text(raw)                                         # otherwise the page's visible text
        return ("", "page (template code only)") if looks_like_code(text) else (text, "page")
    return text_from_api(method, pj.get_json(url)), method            # a system's API


def fetch_one(row: Dict[str, str]) -> Dict[str, str]:
    """Fetch one job's text. Never raises: a failure is saved as an empty, marked record."""
    method, url = detail_source(row)
    record = {"job_key": row["job_key"], "job_url": row.get("job_url", ""), "method": method,
              "fetched": datetime.date.today().isoformat(), "text": "", "chars": 0}
    try:
        with system_gate(row.get("platform", "")):                    # wait for this system's turn
            text, record["method"] = fetch_text_for(method, url)
    except Exception as err:                                          # network error, bad JSON, removed job...
        code = getattr(err, "code", None)                             # HTTP status when there is one (404, 429...)
        record["method"] += f" (failed: {type(err).__name__}{' ' + str(code) if code else ''})"
        text = ""
    record["text"] = text[:MAX_CHARS]                                 # long postings are mostly boilerplate
    record["chars"] = len(record["text"])
    slow_pause = SLOW_SYSTEMS.get(row.get("platform", ""), (0, 0.0))[1]   # longer pause for touchy systems
    time.sleep(max(PAUSE_SECONDS, slow_pause) if PAUSE_SECONDS else 0)    # be polite to the next request
    return record


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

def read_cache(path: str) -> Dict[str, Dict[str, str]]:
    """Postings saved by the last run, by job_key. Thin or failed ones are dropped so they're retried."""
    if not os.path.exists(path):
        return {}
    saved = {}
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            rec = json.loads(line)
            if rec.get("chars", 0) >= THIN_CHARS:                     # keep only real postings
                saved[rec["job_key"]] = rec
    return saved


def write_records(path: str, records: List[Dict[str, str]]) -> None:
    """Write the records as gzip-compressed JSON lines, sorted by job_key so files diff cleanly."""
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for rec in sorted(records, key=lambda r: r["job_key"]):
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def jobs_to_fetch(relevant_path: str, scope: str) -> List[Dict[str, str]]:
    """The relevant jobs in scope: senior ones only (default) or every relevant one."""
    with open(relevant_path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    if scope == "senior":
        rows = [r for r in rows if str(r.get("senior", "")).lower() in ("true", "1", "yes")]
    return rows


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Save the full posting text for relevant jobs.")
    parser.add_argument("--relevant", default="relevant_jobs.csv", help="pull_jobs.py's relevant jobs")
    parser.add_argument("--cache", default="descriptions.jsonl.gz", help="the last run's postings, reused")
    parser.add_argument("--out", default="descriptions.jsonl.gz", help="where to write the postings")
    parser.add_argument("--scope", choices=["senior", "relevant"], default="senior", help="which jobs")
    parser.add_argument("--max-minutes", type=float, default=40, help="stop starting new fetches after this")
    parser.add_argument("--workers", type=int, default=8, help="postings fetched at once")
    args = parser.parse_args(argv)

    rows = jobs_to_fetch(args.relevant, args.scope)
    cache = read_cache(args.cache)
    keep = {r["job_key"]: cache[r["job_key"]] for r in rows if r["job_key"] in cache}   # still-open jobs only
    todo = [r for r in rows if r["job_key"] not in keep]                                # new or retried jobs
    print(f"Jobs in scope: {len(rows)}; already saved: {len(keep)}; to fetch: {len(todo)}")

    stop_at = time.time() + args.max_minutes * 60                     # stop starting new fetches after this
    fetched: List[Dict[str, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        pending = set()
        queue = list(todo)
        while queue or pending:
            # Keep the workers busy until the time limit; then just let running fetches finish.
            while queue and len(pending) < args.workers and time.time() < stop_at:
                pending.add(pool.submit(fetch_one, queue.pop(0)))
            if not pending:
                break                                                 # time's up and nothing is running
            done, pending = concurrent.futures.wait(pending, return_when=concurrent.futures.FIRST_COMPLETED)
            fetched.extend(f.result() for f in done)
    if queue:
        print(f"Time limit reached: {len(queue)} jobs left for the next run")

    write_records(args.out, list(keep.values()) + fetched)

    # Summary: how each system fared, so readers that need work stand out.
    by: Dict[str, List[int]] = {}                                     # system -> [full, thin or failed]
    for rec in fetched:
        platform = rec["job_key"].split(":", 1)[0]                    # the system is the key's first part
        by.setdefault(platform, [0, 0])[0 if rec["chars"] >= THIN_CHARS else 1] += 1
    full = sum(1 for r in list(keep.values()) + fetched if r["chars"] >= THIN_CHARS)
    print(f"Postings saved: {len(keep) + len(fetched)} ({full} with full text)")
    for platform, (ok, thin) in sorted(by.items(), key=lambda kv: -sum(kv[1])):
        print(f"  {platform}: {ok} full, {thin} thin or failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
