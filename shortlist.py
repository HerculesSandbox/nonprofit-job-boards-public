"""
Stage 4a: narrow the open jobs to a shortlist with hard filters (pass or fail, no scoring yet).

Input:  jobs.csv.gz from pull_jobs.py.
Output: shortlist.csv, the jobs that pass all four filters, best first, with a "why" column:
  1. Topic:    the title mentions impact, evaluation, data, research, learning or similar
               (pull_jobs.py's "relevant" column).
  2. Level:    Senior Manager, Director or above (or a federal "Supervisory" title).
  3. Location: remote, or in one of the allowed states.
  4. Pay:      when a job lists pay, the top of its range reaches the floor. Jobs with no pay
               listed pass, marked "pay not listed".

The allowed states and the pay floor are personal search settings, so they come from
environment variables filled in from GitHub secrets, never from this public code:
  SHORTLIST_STATES     two-letter codes, comma-separated (e.g. "CA,NY,WA")
  SHORTLIST_MIN_PAY    yearly pay in dollars (e.g. "100000")
Without SHORTLIST_STATES only remote jobs pass; without SHORTLIST_MIN_PAY there's no pay floor.

Standard library only; works on Python 3.8+.

    python shortlist.py
"""

# Lets type hints like "list[str]" work on Python 3.8.
from __future__ import annotations

# argparse reads options; collections counts for the summary; csv and gzip read and write files.
import argparse
import collections
import csv
import gzip
# os reads the environment variables and builds paths; re matches titles, places and pay.
import os
import re
# Type hints.
from typing import Dict, List, Optional, Set, Tuple

# The folder this script is in, so default file paths work from anywhere.
HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Level
# ---------------------------------------------------------------------------

# Titles at Senior Manager, Director or above, with a rank used to sort the shortlist
# (higher is more senior). Checked in order; the first match wins.
LEVELS: List[Tuple[int, re.Pattern]] = [
    # "(?<!vice )" skips "president" when "vice " comes right before it.
    (6, re.compile(r"\b(chief|ceo|coo|cso)\b|(?<!vice )\bpresident\b", re.I)),
    (5, re.compile(r"\b(executive vice president|senior vice president|evp|svp)\b", re.I)),
    (4, re.compile(r"\b(vice president|vp|executive director|managing director|head of)\b", re.I)),
    (3, re.compile(r"\b(senior director|sr\.? director|director|deputy director|associate director|"
                   r"supervisory)\b", re.I)),
    (2, re.compile(r"\b(senior manager|sr\.? manager|senior program officer|principal)\b", re.I)),
]
# Titles that contain a level word but aren't at that level ("Assistant to the Director",
# "Director of First Impressions" receptionist titles, internships).
NOT_SENIOR = re.compile(r"\b(assistant to|intern|internship|fellowship|coordinator|"
                        r"administrative assistant|executive assistant)\b", re.I)


def level_of(title: str) -> int:
    """The title's seniority rank (see LEVELS), or 0 if it's below Senior Manager."""
    if NOT_SENIOR.search(title or ""):
        return 0
    for rank, pattern in LEVELS:
        if pattern.search(title or ""):
            return rank
    return 0


# ---------------------------------------------------------------------------
# Location
# ---------------------------------------------------------------------------

# Words that mean the job can be done from anywhere (or at least not at one fixed site).
REMOTE_WORDS = re.compile(r"\b(remote|telework|work from home|wfh|virtual|anywhere|nationwide|"
                          r"location negotiable)\b", re.I)

# State names and two-letter codes, both ways.
STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California",
    "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware", "DC": "District of Columbia",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
    "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota",
    "MS": "Mississippi", "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota",
    "TN": "Tennessee", "TX": "Texas", "UT": "Utah", "VT": "Vermont", "VA": "Virginia",
    "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming", "PR": "Puerto Rico",
}
# Full names, longest first, so "West Virginia" is found before "Virginia".
NAME_PATTERN = re.compile(r"\b(" + "|".join(sorted(STATES.values(), key=len, reverse=True)) + r")\b", re.I)
CODE_BY_NAME = {name.lower(): code for code, name in STATES.items()}
# A two-letter code after a comma ("Austin, TX"), in capitals so "in" or "or" never count.
CODE_PATTERN = re.compile(r",\s*([A-Z]{2})\b")


def states_in(text: str) -> Set[str]:
    """The states a location mentions: "Boston, MA; Washington, District of Columbia" -> {"MA", "DC"}."""
    found = {code for code in CODE_PATTERN.findall(text or "") if code in STATES}
    # "Washington, District of Columbia": the full name wins over the bare word "Washington".
    text_wo_dc = re.sub(r"washington,?\s*(d\.?c\.?|district of columbia)", "District of Columbia", text or "", flags=re.I)
    for name in NAME_PATTERN.findall(text_wo_dc):
        code = CODE_BY_NAME[name.lower()]
        # "Washington" alone is ambiguous (the state or the city); only count it with a comma code.
        if code == "WA" and not re.search(r"washington\s*(state)?\s*$|,\s*washington\b", text_wo_dc, re.I):
            continue
        found.add(code)
    return found


def location_check(job: Dict[str, str], allowed: Set[str]) -> Tuple[bool, str]:
    """
    Whether a job's location passes, and why: remote; in an allowed state; or, when the job's
    own location names no state, the employer's state (from the org list).
    """
    text = job.get("location", "")
    if job.get("remote") == "yes" or REMOTE_WORDS.search(text):
        return True, "remote"
    states = states_in(text)
    basis = "job location"
    if not states and job.get("state") in STATES:
        # No state in the job's location: use the employer's.
        states, basis = {job["state"]}, "employer's state"
    hits = sorted(states & allowed)
    if hits:
        return True, f"{'/'.join(hits)} ({basis})"
    return False, ""


# ---------------------------------------------------------------------------
# Pay
# ---------------------------------------------------------------------------

# How many of each pay period make a year (2,080 work hours).
PER_YEAR = {"year": 1, "annum": 1, "annual": 1, "month": 12, "biweekly": 26, "week": 52, "hour": 2080,
            "day": 260}


def top_yearly_pay(salary: str) -> Optional[float]:
    """The top of a pay range as yearly dollars: "50-60 per hour" -> 124800. None if not listed."""
    m = re.match(r"\s*([\d.]+)\s*-\s*([\d.]+)\s*per\s+([a-z]+)", salary or "", re.I)
    if not m:
        return None
    period = m.group(3).lower()
    factor = next((f for word, f in PER_YEAR.items() if period.startswith(word)), None)
    if factor is None:
        return None
    return float(m.group(2)) * factor


# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

# Words that point most directly at impact, data and evaluation work; a title with more of
# them sorts higher. (The broader list in pull_jobs.py decides what's "relevant" at all.)
CORE_WORDS = re.compile(r"\b(evaluat\w*|impact|measurement|learning|outcomes?|data|analytics|insights?|"
                        r"research|effectiveness|performance|monitoring|knowledge|mel|meal)\b", re.I)

# shortlist.csv columns: the job's own details, then why it passed.
COLUMNS = ["title", "org_name", "sector", "location", "remote", "salary", "posted", "first_seen", "job_url",
           "level", "location_check", "pay_check", "core_words", "platform", "job_key"]


def read_jobs(path: str) -> List[Dict[str, str]]:
    """Read jobs.csv.gz (gzip-compressed CSV)."""
    with gzip.open(path, "rt", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def shortlist(jobs: List[Dict[str, str]], allowed: Set[str], min_pay: Optional[float]
              ) -> Tuple[List[Dict[str, str]], collections.Counter]:
    """The jobs passing all four filters, best first, and a count of where the rest dropped out."""
    kept, dropped = [], collections.Counter()
    for job in jobs:
        if not job.get("relevant"):
            dropped["topic"] += 1
            continue
        level = level_of(job.get("title", ""))
        if not level:
            dropped["level"] += 1
            continue
        ok, where = location_check(job, allowed)
        if not ok:
            dropped["location"] += 1
            continue
        top = top_yearly_pay(job.get("salary", ""))
        if top is not None and min_pay is not None and top < min_pay:
            dropped["pay"] += 1
            continue
        row = dict(job, level=str(level), location_check=where,
                   pay_check="pay not listed" if top is None else f"top of range ${top:,.0f}/yr",
                   core_words=", ".join(sorted({w.lower() for w in CORE_WORDS.findall(job.get("title", ""))})))
        kept.append(row)
    # Best first: more core words, then more senior, then newest.
    kept.sort(key=lambda r: (-len(r["core_words"].split(", ")) if r["core_words"] else 0,
                             -int(r["level"]), r.get("first_seen", "")), reverse=False)
    return kept, dropped


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Narrow jobs.csv.gz to a shortlist with hard filters.")
    parser.add_argument("--jobs", default=os.path.join(HERE, "jobs.csv.gz"))
    parser.add_argument("--out", default=os.path.join(HERE, "shortlist.csv"))
    args = parser.parse_args(argv)

    # The personal settings, from the environment (GitHub fills these in from secrets).
    allowed = {s.strip().upper() for s in os.environ.get("SHORTLIST_STATES", "").split(",") if s.strip()}
    pay = os.environ.get("SHORTLIST_MIN_PAY", "").replace(",", "").replace("$", "").strip()
    min_pay = float(pay) if pay else None
    print(f"Allowed states: {len(allowed) or 'none (remote only)'}; pay floor: {'set' if min_pay else 'none'}")

    jobs = read_jobs(args.jobs)
    kept, dropped = shortlist(jobs, allowed, min_pay)
    with open(args.out, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(kept)

    print(f"Jobs read: {len(jobs)}; shortlisted: {len(kept)}")
    print("Dropped at each filter:", dict(dropped))
    print("Shortlist by sector:", dict(collections.Counter(r["sector"] for r in kept)))
    print("Remote:", sum(r["location_check"] == "remote" for r in kept),
          "| pay listed:", sum(r["pay_check"] != "pay not listed" for r in kept))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
