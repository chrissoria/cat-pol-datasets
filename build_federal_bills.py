#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-present Christopher Soria <chrissoria@berkeley.edu>
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Fetch and update bill metadata for the federal-bills-active dataset.

THIS SCRIPT ONLY HANDLES BILL FETCHING — NOT SUMMARIZATION.
For summarization, run summarize_federal_bills.py separately.

IMPORTANT — ALWAYS USE --incremental:
    As of April 2026, the cache already contains all 14,671 bills from the
    119th Congress. Running without --incremental will re-fetch every single
    bill from the Congress.gov API (thousands of requests, ~15 minutes of
    rate-limited pagination) and gain nothing. There is no reason to do a
    full re-fetch. ALWAYS run with --incremental.

Usage:
    python build_federal_bills.py --incremental          # Standard — fetch only updated bills
    python build_federal_bills.py --incremental --dry-run  # Test without pushing to HuggingFace

It lists the bills of the sitting Congress, worked out from the date (the 120th
from 2027-01-03), and for the first FINISHED_CONGRESS_DAYS days of a Congress
those of the one before. The dataset keeps every Congress's rows: a bill is
(congress, bill_type, bill_number). After the bills come the other steps of the
daily run (roll-call votes first, then the map, committees, executive orders,
the Supreme Court and California), each guarded; the RESULT line names any that
failed.

Data source: https://api.congress.gov/v3/
HuggingFace repo: chrissoria/federal-bills-active
"""

import argparse
import html
import importlib
import json
import logging
import os
import re
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd
import requests
from lib.logging_utils import redact
from dotenv import load_dotenv

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
load_dotenv(PROJECT_ROOT / ".env", override=True)
CACHE_FILE = SCRIPT_DIR / ".federal_bills_cache.parquet"
# Bills too new to have published text. They stay out of the dataset, but the
# Capitol World snapshot counts and lists them (build_world_snapshot.py).
PENDING_FILE = SCRIPT_DIR / ".federal_bills_pending.parquet"
PENDING_COLUMNS = [
    "bill_type", "bill_number", "congress", "title", "status", "last_action_text", "date_last_action",
    "date_introduced", "sponsor_full_name", "sponsor_party", "sponsor_state", "sponsor_bioguide_id",
    "policy_area", "location_kind",
]
VOTES_CACHE = SCRIPT_DIR / ".federal_votes_cache.parquet"
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints" / "federal_bills"
LOG_DIR = SCRIPT_DIR / "logs"
HF_REPO = "chrissoria/federal-bills-active"


def congress_start(congress):
    """The day a Congress began: March 4 until the 73rd, January 3 since the 74th (1935)."""
    congress = int(congress)
    year = 1789 + 2 * (congress - 1)
    return f"{year}-01-03" if congress >= 74 else f"{year}-03-04"


def congress_of(day):
    """The Congress sitting on a day ('YYYY-MM-DD'): 119 for 2026-10-10 and 2027-01-02, 120 from 2027-01-03."""
    day = str(day)[:10]
    guess = (int(day[:4]) - 1789) // 2 + 1
    return guess if day >= congress_start(guess) else guess - 1


def today_in_washington():
    """Today's date where Congress sits, 'YYYY-MM-DD'. A run late on January 2, Pacific time, is January 3 in UTC."""
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("America/New_York")).date().isoformat()
    except Exception:  # no time zone database: UTC is a few hours out at most
        return datetime.now(timezone.utc).date().isoformat()


def sitting_congress(today=None):
    """The Congress sitting today, or on `today`."""
    return congress_of(today or today_in_washington())


def ordinal(number):
    """'119th', '121st', '122nd'."""
    number = int(number)
    suffix = "th" if 10 <= number % 100 <= 20 else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
    return f"{number}{suffix}"


# The sitting Congress, worked out from the date. Every builder reads it from here (committees, the map, the roster,
# the archive). Until 2026-12-05 it was a hard-wired 119, which would have kept all of them on the 119th after the
# 120th began on 2027-01-03 while every run went on reporting success (found by the dataset audit).
CONGRESS = sitting_congress()
# For this many days after a Congress begins, each run lists the one just finished as well: a President signs bills
# up to ten days after they are presented, and Congress.gov goes on adding law numbers, final texts and subjects.
FINISHED_CONGRESS_DAYS = 90
# A new Congress can convene some days after January 3 and introduces no bills before it does. A sitting Congress
# with no bills listed is a warning for this many days after it began, and a failed run after that.
NEW_CONGRESS_GRACE_DAYS = 14


def congresses_to_list(today=None):
    """The Congresses whose bills a run lists, the sitting one first."""
    today = str(today or today_in_washington())[:10]
    congress = congress_of(today)
    days_in = (date.fromisoformat(today) - date.fromisoformat(congress_start(congress))).days
    return [congress, congress - 1] if days_in < FINISHED_CONGRESS_DAYS else [congress]


def listing_problem(sitting, listed, newer, today):
    """Why the newest bill listing is not the sitting Congress's, or None.

    `listed` is how many bills Congress.gov lists for the sitting Congress; `newer` how many it lists for the next one
    (None when it did not answer, which proves nothing).
    """
    today = str(today)[:10]
    if newer:
        return (f"Congress.gov lists {newer} bills of the {ordinal(sitting + 1)} Congress, but by the date ({today}) "
                f"the {ordinal(sitting)} is sitting")
    days_in = (date.fromisoformat(today) - date.fromisoformat(congress_start(sitting))).days
    if not listed and days_in >= NEW_CONGRESS_GRACE_DAYS:
        return f"Congress.gov lists no bills of the {ordinal(sitting)} Congress, {days_in} days after it began"
    return None


def bill_key(congress, bill_type, bill_number):
    """A bill's identity: (congress, type, number), as strings. Numbers start again with each Congress, so a key
    without the Congress would let the 120th Congress's H.R. 1 overwrite the 119th's and inherit its summary
    (found 2026-12-05 by the dataset audit)."""
    return (str(congress), str(bill_type).upper(), str(bill_number))


KEY = ["congress", "bill_type", "bill_number"]


def with_key_columns(df):
    """`df` with the key columns as strings, so rows from the dataset and from the API compare equal."""
    df = df.copy()
    for column in KEY:
        df[column] = df[column].astype(str)
    df["bill_type"] = df["bill_type"].str.upper()
    return df
API_BASE = "https://api.congress.gov/v3"
API_KEY = os.getenv("CONGRESS_API_KEY") or os.getenv("GOVINFO_API_KEY") or os.getenv("DATA_GOV_API_KEY") or "DEMO_KEY"
HF_TOKEN = os.getenv("CATLLM_HUGGINGFACE_TOKEN") or os.getenv("HUGGINGFACE_TOKEN") or os.getenv("HF_TOKEN")
VOTES_REPO = "chrissoria/federal-votes"
# California's counties and cities are routines of their own: run_ca_counties.py and run_ca_cities.py.

LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(LOG_DIR / "federal_bills.log", mode="a"),
    ],
)
log = logging.getLogger(__name__)


VOTE_SUMMARY_COLS = [
    "republican_yeas",
    "democrat_yeas",
    "republican_nays",
    "democrat_nays",
    "total_yeas",
    "total_nays",
    "republican_support_pct",
    "democrat_support_pct",
    "is_bipartisan",
]

LEADING_COL_ORDER = [
    "date_last_action",
    "date_introduced",
    "title",
    "text",
    "policy_area",
    "summary_bullets",
    "short_summary",
    "sponsor_full_name",
    "sponsor_party",
    "sponsor_state",
    "num_cosponsors",
    "chamber_of_origin",
    *VOTE_SUMMARY_COLS,
]


API_FAILURES = 0  # requests that failed after all retries; the fetch loop watches this


def api_get(endpoint, params=None, retries=3, timeout=30):
    """Make a Congress.gov API request with retry logic."""
    global API_FAILURES
    params = params or {}
    params["api_key"] = API_KEY
    params["format"] = "json"

    for attempt in range(retries):
        try:
            resp = requests.get(f"{API_BASE}{endpoint}", params=params, timeout=timeout)
            if resp.status_code == 429:
                wait = 2 ** (attempt + 1)
                log.warning(f"Rate limited, waiting {wait}s...")
                time.sleep(wait)
                continue
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as e:
            if attempt < retries - 1:
                time.sleep(2)
                continue
            log.error(f"API request failed: {endpoint} — {redact(e)}")
            API_FAILURES += 1
            return None
    API_FAILURES += 1
    return None


def fetch_bill_list(congress=CONGRESS, limit=250, offset=0, from_date=None):
    """Fetch a page of bills from Congress.gov."""
    params = {"limit": limit, "offset": offset}
    if from_date:
        params["fromDateTime"] = f"{from_date}T00:00:00Z"
    data = api_get(f"/bill/{congress}", params=params)
    if data and "bills" in data:
        return data["bills"], data.get("pagination", {}).get("count", 0)
    return [], 0


def list_bills(congress, limit=None):
    """Every bill Congress.gov lists for a Congress, and whether the listing came back whole."""
    found, offset, total, failures = [], 0, None, API_FAILURES
    while True:
        page, count = fetch_bill_list(congress=congress, limit=250, offset=offset)
        if total is None:
            total = count
            log.info(f"Total bills in {ordinal(congress)} Congress: {total}")
        if not page:
            break
        found.extend(page)
        offset += 250
        log.info(f"Fetched {len(found)}/{total} bill listings...")
        if limit and len(found) >= limit:
            found = found[:limit]
            break
        if offset >= total:
            break
        time.sleep(0.5)  # Rate limiting
    return found, API_FAILURES == failures


def count_listed(congress):
    """How many bills Congress.gov lists for a Congress, or None when it does not answer.

    An empty Congress takes the API up to a minute to answer (/bill/121 on 2026-12-05), hence the long timeout.
    """
    data = api_get(f"/bill/{congress}", params={"limit": 1}, retries=1, timeout=90)
    if data is None:
        return None
    return int((data.get("pagination") or {}).get("count") or len(data.get("bills") or []))


def fetch_bill_detail(congress, bill_type, bill_number):
    """Fetch detailed info for a single bill."""
    data = api_get(f"/bill/{congress}/{bill_type.lower()}/{bill_number}")
    if data and "bill" in data:
        return data["bill"]
    return None


def fetch_bill_text(congress, bill_type, bill_number):
    """Fetch the latest text version of a bill."""
    data = api_get(f"/bill/{congress}/{bill_type.lower()}/{bill_number}/text")
    if data and "textVersions" in data:
        versions = data["textVersions"]
        if versions:
            # Get the latest version
            latest = versions[0]
            for fmt in latest.get("formats", []):
                if fmt.get("type") == "Formatted Text":
                    clean = fetch_formatted_text(fmt["url"])
                    if clean:
                        return clean, latest.get("type", "")
    return "", ""


def fetch_formatted_text(url):
    """Download a bill's formatted text, falling back to GovInfo.

    www.congress.gov can refuse requests from cloud IP addresses. GovInfo serves
    the same file by package id (the file name) with the same API key.
    """
    candidates = [url]
    package_id = url.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if package_id.startswith("BILLS-"):
        candidates.append(f"https://api.govinfo.gov/packages/{package_id}/htm")
    for candidate in candidates:
        try:
            resp = requests.get(candidate, timeout=30, params={"api_key": API_KEY})
        except requests.RequestException:
            continue
        # A block page can come back as 200, so require the text wrapper.
        if resp.status_code == 200 and "<pre>" in resp.text:
            return clean_bill_text(resp.text)
    return ""


def clean_bill_text(page):
    """The text of a formatted-text page: the <pre> wrapper removed, HTML entities decoded, and GPO's file markers
    (<DOC> at the top, <all> at the end) dropped.

    The page escapes the plain text for HTML. Until 2026-12-05 the escapes were kept, so 20,111 texts began with
    '&lt;DOC&gt;' (found by the dataset audit). <DELETED>...</DELETED> stays: it marks text a committee struck.
    """
    body = re.sub(r"<html><body><pre>|</pre></body></html>", "", page)
    body = html.unescape(body)
    body = re.sub(r"^[ \t]*<DOC>[ \t]*(?:\n|$)", "", body, count=1, flags=re.M)
    body = re.sub(r"\s*<all>\s*$", "", body)
    return body.strip()


_VERSION_CODE = re.compile(r"^\[[^\]\n]*\(([A-Z]{2,5})\)\]", re.M)


def text_package_id(congress, bill_type, bill_number, text):
    """GovInfo's package id of a bill text ('BILLS-119hr185enr'), from the version code in the text's header line
    ('[H.R. 185 Enrolled Bill (ENR)]'), or '' when the text has no such line."""
    found = _VERSION_CODE.search(str(text or "")[:500])
    if not found:
        return ""
    return f"BILLS-{congress}{str(bill_type).lower()}{bill_number}{found.group(1).lower()}"


_LAW_NUMBER = re.compile(r"became public law no:?\s*(\d+-\d+)", re.I)


def public_law_number(actions):
    """'119-155' from a 'Became Public Law No: 119-155.' action, or ''. A private law has no public law number."""
    for action in actions or []:
        found = _LAW_NUMBER.search(action.get("text") or "")
        if found:
            return found.group(1)
    return ""


def fetch_bill_subjects(congress, bill_type, bill_number):
    """A bill's legislative subjects, or None when no source answered (the bill is then left for the next run).

    GovInfo's Bill Status file first, then the API with limit=250 (enrich_federal_dataset.fetch_subjects). Asked
    without a limit the API pages at 20 items, the policy area and 19 subjects, so every bill with more than 19 was
    cut off: 230 rows of the dataset had exactly 19 on 2026-12-05 (found by the dataset audit).
    """
    import enrich_federal_dataset
    found = enrich_federal_dataset.fetch_subjects(congress, bill_type, bill_number, API_KEY)
    if found is None:
        return None
    subjects = [subject.strip() for subject in found.split(";") if subject.strip()]
    if len(subjects) < SUBJECTS_PAGE - 1:
        return subjects
    # Both sources stop at one page of 250 items, the policy area and 249 subjects: H.R. 1968 has 417, and eleven
    # bills of the 119th Congress came back with exactly 249 (2026-12-05). Those few are read from the API page by page.
    return api_subjects(congress, bill_type, bill_number)


SUBJECTS_PAGE = 250


def api_subjects(congress, bill_type, bill_number):
    """Every legislative subject of a bill, from the API page by page, or None when a page fails."""
    names, offset = [], 0
    while True:
        data = api_get(f"/bill/{congress}/{str(bill_type).lower()}/{bill_number}/subjects",
                       params={"limit": SUBJECTS_PAGE, "offset": offset}, timeout=120)
        if data is None:
            return None
        subjects = data.get("subjects") or {}
        page = (subjects.get("legislativeSubjects") or []) if isinstance(subjects, dict) else []
        names += [item["name"] for item in page if item.get("name")]
        offset += SUBJECTS_PAGE
        if not page or offset >= int((data.get("pagination") or {}).get("count") or 0):
            return names


def fetch_bill_actions(congress, bill_type, bill_number):
    """Fetch action history for a bill."""
    data = api_get(f"/bill/{congress}/{bill_type.lower()}/{bill_number}/actions",
                   params={"limit": 100})
    if data and "actions" in data:
        return data["actions"]
    return []


def determine_status(actions):
    """Determine bill status from its action history."""
    if not actions:
        return "Introduced"

    action_texts = [(a.get("text") or "").lower() for a in actions]

    # A private law (relief for named people) is not a public law, and was counted as one until 2026-12-05.
    if any("became private law" in text for text in action_texts):
        return "Became Private Law"
    for text in action_texts:
        if "became public law" in text or "signed by president" in text:
            return "Signed into Law"
        if "presented to president" in text or "sent to president" in text:
            return "Sent to President"
        if "vetoed" in text:
            return "Vetoed"

    # Passage in each chamber is a separate action, so both are looked for across the whole list. The old test
    # looked for both in one action's text and never matched (found 2026-12-05: 'Passed Both Chambers' 0 times).
    passed = {chamber for text in action_texts for chamber in ("house", "senate")
              if f"passed/agreed to in {chamber}" in text or f"passed {chamber}" in text}
    if passed == {"house", "senate"}:
        return "Passed Both Chambers"

    for text in action_texts:
        if "passed/agreed to in senate" in text:
            return "Passed Senate"
        if "passed/agreed to in house" in text or "passed house" in text:
            return "Passed House"
        if "cloture" in text:
            return "Senate Floor"
        if "placed on" in text and "calendar" in text:
            return "Calendared"
        if "reported by" in text or "ordered to be reported" in text:
            return "Reported from Committee"

    for text in action_texts:
        if "referred to" in text and "committee" in text:
            return "In Committee"

    return "Introduced"


# ── Bill location (where a bill physically sits in the process) ───────────────
# `status` above is kept as published. `location_*` is a separate, stricter reading
# of the action history, used by the Capitol World map (build_world_snapshot.py).

LOCATION_KINDS = (
    "hopper",         # introduced, not yet referred
    "committee",      # referred to, or being worked on by, a committee
    "referral_desk",  # referred, but the committee could not be identified
    "calendar",       # placed on a chamber calendar
    "floor",          # under consideration on the floor
    "other_chamber",  # passed one chamber; received or waiting in the other
    "conference",     # the chambers are resolving differences
    "president",      # passed both chambers; at or on its way to the President
    "law",            # signed or enacted
    "vetoed",
    "adopted",        # a simple or concurrent resolution that was agreed to
)
RECENT_ACTIONS_KEPT = 15
_PASSED = re.compile(
    r"passed/agreed to in (house|senate)|passed (house|senate)|on passage passed|"
    r"agreed to in (house|senate)|resolution agreed to|considered, and agreed to|"
    r"on agreeing to the resolution agreed to|on motion to suspend the rules and (pass|agree)[^.]*agreed to",
    re.I,
)
_TRANSPARENT = re.compile(r"^message on (house|senate) action sent|motion to reconsider|^pursuant to|^sponsor introductory remarks", re.I)
_COMMITTEE_NAME = re.compile(r"(?:Committee on|Subcommittee on) (?:the )?([A-Z][A-Za-z,'\- ]+?)(?:\.|,? and in addition| by | for a period|$)")


def _action_chamber(action):
    """Which chamber took an action: 'House', 'Senate' or ''."""
    source = ((action.get("sourceSystem") or {}).get("name") or "").lower()
    code = str(action.get("actionCode") or "")
    if source.startswith("house") or code.startswith("H"):
        return "House"
    if source == "senate" or code.startswith("S"):
        return "Senate"
    text = action.get("text") or ""
    in_senate, in_house = "Senate" in text, "House" in text
    if in_senate != in_house:
        return "Senate" if in_senate else "House"
    return ""


def _ordered_committee_codes(committees, text):
    """Parent-committee codes for an action, primary first.

    The API does not list the primary committee first, but the action text names
    it first ("Referred to the Committee on Energy and Commerce, and in addition to ...").
    """
    low = text.lower()
    ranked = []
    for index, committee in enumerate(committees or []):
        code = committee.get("systemCode") or ""
        if not code:
            continue
        name = re.sub(r"\b(house|senate|committee|subcommittee|on|the)\b", " ", (committee.get("name") or "").lower())
        name = re.sub(r"\s+", " ", name).strip()
        position = low.find(name) if name else -1
        ranked.append((position if position >= 0 else 10_000 + index, code[:4] + "00"))
    return list(dict.fromkeys(code for _, code in sorted(ranked)))


def compact_actions(actions, keep=None):
    """Reduce API action items to the fields the map needs, newest first, without duplicates.

    Congress.gov lists most actions twice, once from the chamber and once from the
    Library of Congress, and lists a referral to several committees once per
    committee with the same text. Copies are merged into one item.
    """
    seen, out, raw_committees = {}, [], []
    for action in actions or []:
        text = (action.get("text") or "").strip()
        key = (action.get("actionDate") or "", re.sub(r"\W+", "", text.lower()))
        chamber = _action_chamber(action)
        if key in seen:
            kept = out[seen[key]]
            if not kept["chamber"] and chamber:
                kept["chamber"] = chamber
            raw_committees[seen[key]].extend(action.get("committees") or [])
            continue
        seen[key] = len(out)
        raw_committees.append(list(action.get("committees") or []))
        out.append({
            "date": action.get("actionDate") or "",
            "type": action.get("type") or "",
            "code": str(action.get("actionCode") or ""),
            "committees": [],
            "chamber": chamber,
            "text": text,
        })
    for item, committees in zip(out, raw_committees):
        item["committees"] = _ordered_committee_codes(committees, item["text"])
    return out[:keep] if keep else out


def classify_location(actions, bill_type="", origin_chamber=""):
    """Say where a bill sits, from its compact action list (newest first).

    Returns {"kind", "chamber", "committee_code", "committee_name", "extra_referrals"}.
    `kind` is one of LOCATION_KINDS, or "" when the list gives no answer.
    """
    bill_type = (bill_type or "").upper()
    resolution_one_chamber = bill_type in ("HRES", "SRES")
    resolution_both = bill_type in ("HCONRES", "SCONRES")
    other = {"House": "Senate", "Senate": "House"}

    def result(kind, chamber="", committees=(), name=""):
        committees = list(dict.fromkeys(committees))
        return {
            "kind": kind,
            "chamber": chamber,
            "committee_code": committees[0] if committees else "",
            "committee_name": name,
            "extra_referrals": max(len(committees) - 1, 0),
        }

    # A bill that became law stays law, whatever is filed after: H.R. 1043 (Public Law 119-68) had a Senate committee
    # report filed six weeks later as its newest action and was placed on the floor (found 2026-12-05).
    for action in actions or []:
        low = (action.get("text") or "").lower()
        if "became public law" in low or "became private law" in low:
            return result("law")

    for index, action in enumerate(actions or []):
        text = action.get("text") or ""
        low = text.lower()
        kind = action.get("type") or ""
        chamber = action.get("chamber") or ""
        if _TRANSPARENT.search(text):
            continue
        if "became public law" in low or "signed by president" in low or "became private law" in low:
            return result("law")
        if kind == "Veto" or "vetoed by president" in low:
            return result("vetoed")
        if "presented to president" in low:
            return result("president")
        if kind == "ResolvingDifferences" or "conference report" in low or "conferees" in low or "resolving differences" in low:
            return result("conference", chamber)
        if _PASSED.search(text):
            if resolution_one_chamber:
                return result("adopted", chamber)
            if not chamber or not origin_chamber or chamber == origin_chamber:
                return result("other_chamber", other.get(chamber or origin_chamber, ""))
            if resolution_both:
                return result("adopted", chamber)
            if "with an amendment" in low or "with amendments" in low or "as amended" in low:
                return result("conference", origin_chamber)
            return result("president")
        if kind == "Calendars" or ("placed on" in low and "calendar" in low):
            return result("calendar", chamber)
        if kind == "Discharge":
            return result("floor", chamber)
        if kind == "Committee" or "referred to" in low or "rereferred to" in low:
            committees = action.get("committees") or []
            if not committees:
                # A subcommittee referral often names no committee code; the bill is
                # still with the committee that an earlier action in this chamber named.
                for earlier in actions[index + 1:]:
                    same_chamber = not chamber or not earlier.get("chamber") or earlier["chamber"] == chamber
                    if earlier.get("committees") and same_chamber:
                        committees = earlier["committees"]
                        break
            found = _COMMITTEE_NAME.search(text)
            name = found.group(1).strip() if found else ""
            if not chamber and committees:
                chamber = "House" if committees[0].startswith("h") else "Senate"
            if committees or name:
                return result("committee", chamber, committees, name)
            return result("referral_desk", chamber)
        if low.startswith("received in the ") or low.startswith("held at the desk"):
            return result("other_chamber", chamber)
        if kind == "Floor":
            return result("floor", chamber)
        if low.startswith("introduced in") or low.startswith("submitted in"):
            return result("hopper", chamber or origin_chamber)
    return result("")


def build_bill_row(bill_summary, detail, text_content, text_version, subjects, actions):
    """Build a row dict mirroring the federal_laws schema + status columns."""
    sponsor = detail.get("sponsors", [{}])[0] if detail.get("sponsors") else {}
    policy_area = detail.get("policyArea", {})
    latest_action = detail.get("latestAction", {})

    bill_type = bill_summary.get("type", "HR").lower()
    bill_number = bill_summary.get("number", "")
    congress = detail.get("congress") or bill_summary.get("congress") or CONGRESS
    origin_chamber = detail.get("originChamber", bill_summary.get("originChamber", ""))
    history = compact_actions(actions)
    location = classify_location(history, bill_type, origin_chamber)

    return {
        # Dates
        "date_last_action": latest_action.get("actionDate", ""),
        "date_introduced": detail.get("introducedDate", ""),
        # The listing's updateDate counts text changes, so store the later of the two
        # detail timestamps; otherwise a text-only update is re-fetched on every run.
        "date_updated": max(str(detail.get("updateDateIncludingText") or ""), str(detail.get("updateDate") or ""))
                        or bill_summary.get("updateDate", ""),
        # Bill identity
        "bill_type": bill_summary.get("type", ""),
        "bill_number": bill_number,
        "congress": str(congress),
        "title": detail.get("title", bill_summary.get("title", "")),
        "status": determine_status(actions),
        "last_action_text": latest_action.get("text", ""),
        # Sponsor
        "sponsor_full_name": sponsor.get("fullName", ""),
        "sponsor_party": sponsor.get("party", ""),
        "sponsor_state": sponsor.get("state", ""),
        "num_cosponsors": detail.get("cosponsors", {}).get("count", 0),
        "chamber_of_origin": detail.get("originChamber", bill_summary.get("originChamber", "")),
        # Classification
        "policy_area": policy_area.get("name", "") if isinstance(policy_area, dict) else "",
        "subjects": "; ".join(subjects) if subjects else "",
        # Vote data (populated later)
        "republican_yeas": None,
        "democrat_yeas": None,
        "republican_nays": None,
        "democrat_nays": None,
        "total_yeas": None,
        "total_nays": None,
        "republican_support_pct": None,
        "democrat_support_pct": None,
        "is_bipartisan": None,
        # Text and metadata
        "text": text_content,
        "bill_text_version": text_version,
        "url": detail.get("legislationUrl", f"https://www.congress.gov/bill/{ordinal(congress)}-congress/{bill_type}-bill/{bill_number}"),
        "doc_type": "bill",
        # Filled from 2026-12-05; written empty before for every row (found by the dataset audit). `pages` has no
        # source here and stays empty: it is in the schema shared with federal-public-laws.
        "public_law_number": public_law_number(actions),
        "package_id": text_package_id(congress, bill_type, bill_number, text_content),
        "pages": "",
        "source": "federal_bills_active",
        # Map fields (see classify_location)
        "sponsor_bioguide_id": sponsor.get("bioguideId", ""),
        "recent_actions": json.dumps(history[:RECENT_ACTIONS_KEPT], ensure_ascii=False),
        "location_kind": location["kind"],
        "location_chamber": location["chamber"],
        "location_committee_code": location["committee_code"],
        "location_committee_name": location["committee_name"],
    }


def bootstrap_cache_from_hub(repo_id, cache_file):
    """Seed a missing local cache from the published dataset (fresh clone, cloud run).

    Reads the parquet files directly. `load_dataset` casts them to the column
    list on the dataset card, and fails when the card is behind the data.
    """
    if cache_file.exists():
        return
    try:
        from huggingface_hub import HfApi, hf_hub_download
        log.info(f"No local {cache_file.name}; downloading {repo_id}")
        files = sorted(f for f in HfApi(token=HF_TOKEN).list_repo_files(repo_id, repo_type="dataset")
                       if f.startswith("data/train-") and f.endswith(".parquet"))
        if not files:
            raise FileNotFoundError("no data/train-*.parquet files in the dataset")
        df = pd.concat(
            [pd.read_parquet(hf_hub_download(repo_id, f, repo_type="dataset", token=HF_TOKEN)) for f in files],
            ignore_index=True,
        )
        df.to_parquet(cache_file, index=False)
        log.info(f"Seeded {cache_file.name} with {len(df)} rows from {repo_id}")
    except Exception as e:
        log.error(f"Could not download {repo_id}: {e}")


def select_bills_to_fetch(all_bills, existing, max_bills=None):
    """Pick the bills whose listing is newer than the cached copy.

    Each bill is compared with its own cached row, so a capped or interrupted
    run leaves the rest for the next run. The listing gives a date and the cache
    a timestamp, so both are compared as dates. A bill updated today or
    yesterday is fetched again even when the dates match, because it may have
    changed after that day's fetch.
    """
    existing = with_key_columns(existing)
    cached = {
        bill_key(congress, bill_type, number): str(updated or "")[:10]
        for congress, bill_type, number, updated in zip(
            existing["congress"], existing["bill_type"], existing["bill_number"], existing["date_updated"]
        )
    }
    newest_cached = {}  # per Congress: a new Congress's first bills are new, not retries
    for (congress, _, _), updated in cached.items():
        newest_cached[congress] = max(newest_cached.get(congress, ""), updated)
    recent_cutoff = (pd.Timestamp.now(tz="UTC") - pd.Timedelta(days=1)).strftime("%Y-%m-%d")

    def key_of(bill):
        return bill_key(bill.get("congress", CONGRESS), bill.get("type", ""), bill.get("number", ""))

    updated, new, retry = [], [], []
    for bill in all_bills:
        key = key_of(bill)
        listed = str(bill.get("updateDate", ""))[:10]
        if key not in cached:
            # Missing and older than the newest cached update: an earlier run
            # fetched it and dropped it because it had no text yet.
            (retry if listed < newest_cached.get(key[0], "") else new).append(bill)
        elif listed > cached[key] or (listed == cached[key] and listed >= recent_cutoff):
            updated.append(bill)

    def by_date(bill):
        return str(bill.get("updateDate", ""))

    # Bills last fetched before sponsor_bioguide_id, recent_actions and location_* were added (October 2026) have a
    # null recent_actions; every fetch since writes a JSON string there. They are fetched once more to fill those
    # columns: after everything else and inside the same cap, so the backlog drains in the room a normal day leaves.
    # (Found 2026-12-05 by the dataset audit: 77% of rows had no sponsor_bioguide_id.)
    backfill = []
    if "recent_actions" in existing.columns:
        lacking = {bill_key(c, bt, n) for c, bt, n, ra in zip(existing["congress"], existing["bill_type"],
                                                              existing["bill_number"], existing["recent_actions"])
                   if ra is None or ra != ra}
        chosen = {key_of(b) for b in updated + new + retry}
        backfill = [b for b in all_bills if key_of(b) in lacking - chosen]

    ordered = (sorted(updated + new, key=by_date) + sorted(retry, key=by_date, reverse=True)
               + sorted(backfill, key=by_date))
    log.info(f"Incremental: {len(updated)} updated, {len(new)} new, {len(retry)} retries without text, "
             f"{len(backfill)} to backfill (fetched before sponsor ids and actions were kept)")
    if max_bills and len(ordered) > max_bills:
        log.info(f"Capped at {max_bills} bills; {len(ordered) - max_bills} left for the next run")
        ordered = ordered[:max_bills]
    return ordered


def hf_write_problem(repo_id=None):
    """Return why the token cannot write to the dataset, or None if it looks able to.

    Checked before fetching, because a push refused at the end wastes the whole run.
    Only a clear answer stops the run; an unfamiliar response lets it proceed.
    """
    repo_id = repo_id or HF_REPO
    try:
        from huggingface_hub import HfApi
        info = HfApi(token=HF_TOKEN).whoami()
    except Exception as e:
        return f"Hugging Face rejected the token: {e}"
    token = ((info.get("auth") or {}).get("accessToken")) or {}
    if token.get("role") == "read":
        return "the token is read-only"
    scoped = (token.get("fineGrained") or {}).get("scoped")
    if token.get("role") == "fineGrained" and scoped:
        owner = repo_id.split("/")[0]
        granted = set()
        for scope in scoped:
            entity = scope.get("entity") or {}
            if entity.get("name") in (repo_id, owner):
                granted |= set(scope.get("permissions") or [])
        if "repo.write" not in granted:
            return (f"the fine-grained token has no write permission on {repo_id} "
                    f"(it has: {sorted(granted) or 'nothing for this repo'})")
    return None


def load_cache():
    """Load existing cached data."""
    bootstrap_cache_from_hub(HF_REPO, CACHE_FILE)
    if CACHE_FILE.exists():
        df = pd.read_parquet(CACHE_FILE)
        if "summary_threads" in df.columns and "short_summary" not in df.columns:
            df = df.rename(columns={"summary_threads": "short_summary"})
        if "short_title" in df.columns:
            df = df.drop(columns=["short_title"])
        return df
    return pd.DataFrame()


def save_cache(df):
    """Save data to local cache."""
    df.to_parquet(CACHE_FILE, index=False)


def save_pending(rows, pending_file=None):
    """Remember the bills left out for having no text yet. Never fatal."""
    try:
        keep = rows[[c for c in PENDING_COLUMNS if c in rows.columns]].copy()
        for column in keep.columns:
            keep[column] = keep[column].astype("string")
        keep.to_parquet(pending_file or PENDING_FILE, index=False)
    except Exception as e:
        log.warning(f"Could not save the list of bills without text: {e}")


def order_dataset_columns(df):
    """Move the highest-value fields to the front while preserving the rest."""
    if "summary_threads" in df.columns and "short_summary" not in df.columns:
        df = df.rename(columns={"summary_threads": "short_summary"})
    if "short_title" in df.columns:
        df = df.drop(columns=["short_title"])
    leading = [col for col in LEADING_COL_ORDER if col in df.columns]
    trailing = [col for col in df.columns if col not in leading]
    return df[leading + trailing]


def vote_type_priority(vote_type):
    """Rank roll calls by how representative they are for a bill-level summary."""
    vote_type = (vote_type or "").strip()
    priorities = {
        "On Passage": 0,
        "On Motion to Suspend the Rules and Pass": 1,
        "On Motion to Suspend the Rules and Pass, as Amended": 2,
        "On Passage of the Bill": 3,
        "On the Joint Resolution": 4,
        "On the Concurrent Resolution": 5,
        "On Agreeing to the Resolution": 6,
        "On Agreeing to the Resolution, as Amended": 7,
        "Passage, Objections of the President To The Contrary Notwithstanding": 8,
        "On Motion to Concur in the Senate Amendment": 9,
        "On Motion to Recede and Concur in the Senate Amendment": 10,
        "On the Conference Report": 11,
        "On the Conference Report, as Amended": 12,
        "On the Motion": 20,
        "On the Motion to Proceed": 21,
        "On Cloture on the Motion to Proceed": 22,
        "On the Cloture Motion": 23,
        "On Motion to Recommit": 24,
        "On Motion to Commit with Instructions": 25,
        "On Ordering the Previous Question": 26,
    }
    return priorities.get(vote_type, 50)


def build_vote_aggregates():
    """Build bill-level vote summary columns from the individual federal votes cache."""
    bootstrap_cache_from_hub(VOTES_REPO, VOTES_CACHE)
    if not VOTES_CACHE.exists():
        log.warning("Votes cache not found; skipping vote aggregation")
        return pd.DataFrame()

    votes = pd.read_parquet(VOTES_CACHE)
    if votes.empty:
        log.warning("Votes cache is empty; skipping vote aggregation")
        return pd.DataFrame()

    votes = votes.copy()
    votes["bill_number"] = votes["bill_number"].astype(str)
    votes["congress"] = votes["congress"].astype(str)
    votes["vote_type"] = votes["vote_type"].fillna("")
    votes["date_of_vote"] = votes["date_of_vote"].fillna("")
    votes["roll_call_number"] = pd.to_numeric(votes["roll_call_number"], errors="coerce")

    rollup_keys = ["bill_type", "bill_number", "congress", "date_of_vote", "chamber", "roll_call_number", "vote_type"]

    def count_votes(frame, party, choices):
        mask = frame["party"].eq(party) & frame["vote"].isin(choices)
        return int(mask.sum())

    rows = []
    for keys, frame in votes.groupby(rollup_keys, dropna=False):
        bill_type, bill_number, congress, date_of_vote, chamber, roll_call_number, vote_type = keys
        republican_yeas = count_votes(frame, "R", {"Yea", "Aye"})
        democrat_yeas = count_votes(frame, "D", {"Yea", "Aye"})
        republican_nays = count_votes(frame, "R", {"Nay", "No"})
        democrat_nays = count_votes(frame, "D", {"Nay", "No"})

        republican_total = republican_yeas + republican_nays
        democrat_total = democrat_yeas + democrat_nays

        rows.append({
            "bill_type": bill_type,
            "bill_number": bill_number,
            "congress": congress,
            "date_of_vote": date_of_vote,
            "chamber": chamber,
            "roll_call_number": roll_call_number,
            "vote_type": vote_type,
            "republican_yeas": republican_yeas,
            "democrat_yeas": democrat_yeas,
            "republican_nays": republican_nays,
            "democrat_nays": democrat_nays,
            "total_yeas": republican_yeas + democrat_yeas + int((frame["party"].eq("I") & frame["vote"].isin({"Yea", "Aye"})).sum()),
            "total_nays": republican_nays + democrat_nays + int((frame["party"].eq("I") & frame["vote"].isin({"Nay", "No"})).sum()),
            "republican_support_pct": round((100.0 * republican_yeas / republican_total), 1) if republican_total else None,
            "democrat_support_pct": round((100.0 * democrat_yeas / democrat_total), 1) if democrat_total else None,
            "is_bipartisan": (100.0 * republican_yeas / republican_total) > 10.0 and (100.0 * democrat_yeas / democrat_total) > 10.0
                if republican_total and democrat_total else None,
        })

    if not rows:
        log.warning("No vote rows available for aggregation")
        return pd.DataFrame()

    rollups = pd.DataFrame(rows)
    rollups["_priority"] = rollups["vote_type"].map(vote_type_priority)
    rollups = rollups.sort_values(
        ["bill_type", "bill_number", "congress", "_priority", "date_of_vote", "roll_call_number"],
        ascending=[True, True, True, True, False, False],
        na_position="last",
    )

    best = rollups.drop_duplicates(subset=["bill_type", "bill_number", "congress"], keep="first").copy()
    counts_by_priority = best["_priority"].value_counts().sort_index().to_dict()
    log.info(f"Aggregated vote summaries for {len(best)} bills from votes cache")
    log.info(f"Selected vote priorities: {counts_by_priority}")

    return best.drop(columns=["_priority", "date_of_vote", "chamber", "roll_call_number", "vote_type"])


def sync_card_features(ds, repo_id=None):
    """Make the dataset card list the columns that were just pushed. Never fatal.

    `push_to_hub` keeps the column list already on the card when the dataset has
    one split, so a new column leaves the card behind the data and
    `load_dataset` then refuses to read it.
    """
    try:
        from huggingface_hub import DatasetCard
        repo_id = repo_id or HF_REPO
        card = DatasetCard.load(repo_id, token=HF_TOKEN)
        info = card.data.get("dataset_info")
        wanted = ds.features._to_yaml_list()
        if not isinstance(info, dict) or info.get("features") == wanted:
            return False
        info["features"] = wanted
        card.push_to_hub(repo_id, token=HF_TOKEN, commit_message="Update the column list on the card")
        log.info(f"Updated the column list on the {repo_id} card ({len(wanted)} columns)")
        return True
    except Exception as e:
        log.warning(f"Could not update the column list on the dataset card: {e}")
        return False


def push_to_hf(df):
    """Push dataset to HuggingFace."""
    from datasets import Dataset
    if not HF_TOKEN:
        log.error("No HuggingFace token found. Set CATLLM_HUGGINGFACE_TOKEN, HUGGINGFACE_TOKEN or HF_TOKEN")
        return False
    ds = Dataset.from_pandas(df)
    ds.push_to_hub(HF_REPO, token=HF_TOKEN, private=False)
    log.info(f"Pushed {len(df)} rows to https://huggingface.co/datasets/{HF_REPO}")
    sync_card_features(ds)
    return True


class BillsFailed(RuntimeError):
    """The bills step stopped before publishing. The reason is already in the log."""


def list_congresses(today, limit=None):
    """The bills to consider, from the listing of the sitting Congress and, early in a Congress, the one before.

    Raises BillsFailed when the listing cannot be the sitting Congress's: Congress.gov lists bills of a later
    Congress than the date says is sitting, the listing answers for another Congress, the sitting Congress's
    listing failed, or it still lists no bills NEW_CONGRESS_GRACE_DAYS after the Congress began.
    """
    congresses = congresses_to_list(today)
    sitting = congresses[0]
    log.info(f"Sitting Congress on {today}: the {ordinal(sitting)}; listing "
             + " and ".join(f"the {ordinal(c)}" for c in congresses))
    newer = count_listed(sitting + 1)
    if newer is None:
        log.warning(f"Could not ask whether Congress.gov lists bills of the {ordinal(sitting + 1)} Congress")
    all_bills, listed = [], {}
    for congress in congresses:
        found, complete = list_bills(congress, limit)
        other = sorted({str(b.get("congress")) for b in found if str(b.get("congress", congress)) != str(congress)})
        if other:
            log.error(f"The listing of the {ordinal(congress)} Congress holds bills of Congress {', '.join(other)}. "
                      "Nothing fetched or pushed.")
            raise BillsFailed("listing of another Congress")
        if not found and not complete:
            if congress == sitting:
                log.error(f"The bill listing of the {ordinal(congress)} Congress failed; Congress.gov looks down. "
                          "Nothing fetched or pushed.")
                raise BillsFailed("bill listing failed")
            log.warning(f"The bill listing of the {ordinal(congress)} Congress failed; its bills wait for the next run")
        for bill in found:
            bill.setdefault("congress", congress)
        listed[congress] = len(found)
        all_bills.extend(found)
    problem = listing_problem(sitting, listed[sitting], newer, today)
    if problem:
        log.error(f"{problem}. Nothing fetched or pushed.")
        raise BillsFailed(problem)
    if not listed[sitting]:
        log.warning(f"Congress.gov lists no bills of the {ordinal(sitting)} Congress yet (it began "
                    f"{congress_start(sitting)}); the run fails if none are listed {NEW_CONGRESS_GRACE_DAYS} days in")
    log.info(f"Total bill listings: {len(all_bills)}")
    return all_bills


def update_bills(args, started, result):
    """List, fetch, merge and publish federal-bills-active. Fills `result` (fetched, total, pushed) as it goes.

    Raises BillsFailed when a guard stops the step; nothing is then saved or pushed.
    """
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    today = today_in_washington()

    existing = load_cache()
    if not existing.empty and "bill_number" in existing.columns and "bill_type" in existing.columns:
        existing = with_key_columns(existing)
    log.info(f"Existing cache: {len(existing)} bills")
    result.update(fetched=0, total=len(existing), pushed=False)

    if args.incremental and existing.empty:
        # An empty cache would turn this into a full rebuild whose push drops every summary.
        log.error("--incremental found no cache and could not download the dataset; stopping")
        raise BillsFailed("no cache")
    if not args.dry_run and not HF_TOKEN:
        log.error("No HuggingFace token found; stopping before fetching anything")
        raise BillsFailed("no token")
    if not args.dry_run:
        problem = hf_write_problem()
        if problem:
            log.error(f"Cannot publish: {problem}. Stopping before fetching anything.")
            raise BillsFailed(problem)

    all_bills = list_congresses(today, args.limit)

    # Filter to bills needing detail fetch
    if args.incremental and not existing.empty:
        bills_to_fetch = select_bills_to_fetch(all_bills, existing, args.max_bills)
    else:
        bills_to_fetch = all_bills

    # Fetch details for each bill
    rows = []
    failed_in_a_row = 0
    for i, bill in enumerate(bills_to_fetch):
        bill_type = bill.get("type", "HR").lower()
        bill_number = bill.get("number", "")
        congress = bill.get("congress", CONGRESS)

        if i > 0 and i % 50 == 0:
            log.info(f"Processing {i}/{len(bills_to_fetch)}...")

        if args.max_minutes and (time.monotonic() - started) / 60 >= args.max_minutes:
            log.warning(f"Time budget of {args.max_minutes:g} minutes reached after {i} bills; "
                        f"{len(bills_to_fetch) - i} left for the next run")
            break
        if failed_in_a_row >= 10:
            log.error(f"10 bills in a row failed; Congress.gov looks down. Stopping after {i} bills; "
                      f"{len(bills_to_fetch) - i} left for the next run")
            break

        failures_before = API_FAILURES
        detail = fetch_bill_detail(congress, bill_type, bill_number)
        if not detail:
            failed_in_a_row += 1
            continue

        time.sleep(0.3)

        text_content, text_version = fetch_bill_text(congress, bill_type, bill_number)
        time.sleep(0.3)

        subjects = fetch_bill_subjects(congress, bill_type, bill_number)
        time.sleep(0.3)

        actions = fetch_bill_actions(congress, bill_type, bill_number)
        time.sleep(0.3)

        if API_FAILURES > failures_before or subjects is None:
            # A failed text, subjects or actions call would store a wrong status or
            # empty fields under a fresh update date. Leave the bill for the next run.
            log.warning(f"Skipping {bill_type.upper()} {bill_number} ({ordinal(congress)} Congress): "
                        "a request failed; it will be retried")
            failed_in_a_row += 1
            continue
        failed_in_a_row = 0

        row = build_bill_row(bill, detail, text_content, text_version, subjects, actions)
        rows.append(row)

        # Checkpoint every 100 bills
        if len(rows) % 100 == 0:
            checkpoint_df = pd.DataFrame(rows)
            checkpoint_df.to_parquet(CHECKPOINT_DIR / f"checkpoint_{len(rows)}.parquet", index=False)
            log.info(f"Checkpoint: {len(rows)} bills processed")

    if not rows:
        if failed_in_a_row >= 10:
            log.error("No bill could be fetched. Nothing saved or pushed.")
            raise BillsFailed("no bill fetched")
        log.info("No new bills to process.")
        return

    new_df = with_key_columns(pd.DataFrame(rows))
    result["fetched"] = len(new_df)
    log.info(f"Fetched details for {len(new_df)} bills")

    # Merge with existing data. Every key includes the Congress: bill numbers start again with each one.
    if not existing.empty:
        # A failed text download must not erase text the dataset already has.
        old_text = existing.set_index(KEY)[["text", "bill_text_version"]]
        old_text = old_text[~old_text.index.duplicated(keep="last")]
        keys = pd.MultiIndex.from_frame(new_df[KEY])
        known = keys.isin(old_text.index)
        lost_text = known & (new_df["text"].fillna("").astype(str).str.strip() == "").to_numpy()
        if known.sum() >= 20 and lost_text.sum() > 0.5 * known.sum():
            log.error(f"{lost_text.sum()} of {known.sum()} updated bills came back without text; "
                      "the text source looks blocked. Nothing saved or pushed.")
            raise BillsFailed("text source blocked")
        if lost_text.any():
            new_df.loc[lost_text, ["text", "bill_text_version"]] = old_text.loc[keys[lost_text]].to_numpy()
            new_df.loc[lost_text, "package_id"] = [
                text_package_id(c, t, n, x) for c, t, n, x in
                new_df.loc[lost_text, ["congress", "bill_type", "bill_number", "text"]].itertuples(index=False)]
            log.warning(f"Kept the existing text for {lost_text.sum()} bills whose text download failed")

        # Preserve existing summaries before merge — the API-fetched row has no
        # summary fields, so drop_duplicates(keep="last") would otherwise wipe them.
        # `summary_text_version` says which text a summary was written from (summarize_federal_bills.py);
        # kept with it, a bill whose text has since changed shows up there as needing a new one.
        summary_cols = ["short_summary", "summary_bullets", "summary_text_version"]
        existing_summaries = existing.set_index(KEY)[
            [c for c in summary_cols if c in existing.columns]
        ]
        existing_summaries = existing_summaries[~existing_summaries.index.duplicated(keep="last")]
        combined = pd.concat([existing, new_df], ignore_index=True)
        combined = combined.drop_duplicates(subset=KEY, keep="last")
        combined = combined.set_index(KEY)
        for col in summary_cols:
            if col in existing_summaries.columns:
                if col not in combined.columns:
                    combined[col] = None
                mask = combined[col].isna()
                combined.loc[mask, col] = existing_summaries[col]
        combined = combined.reset_index()
    else:
        combined = new_df

    vote_rollups = build_vote_aggregates()
    if not vote_rollups.empty:
        combined["bill_number"] = combined["bill_number"].astype(str)
        combined["congress"] = combined["congress"].astype(str)
        combined = combined.drop(columns=[c for c in VOTE_SUMMARY_COLS if c in combined.columns])
        combined = combined.merge(
            vote_rollups,
            on=["bill_type", "bill_number", "congress"],
            how="left",
        )

    # Normalize column name: API may use either variant
    if "last_action_date" in combined.columns and "date_last_action" not in combined.columns:
        combined = combined.rename(columns={"last_action_date": "date_last_action"})
    if "pdf_url" in combined.columns:
        combined = combined.drop(columns=["pdf_url"])
    if "summary_report" in combined.columns:
        combined = combined.drop(columns=["summary_report"])
    if "summary_threads" in combined.columns and "short_summary" not in combined.columns:
        combined = combined.rename(columns={"summary_threads": "short_summary"})
    if "short_title" in combined.columns:
        combined = combined.drop(columns=["short_title"])
    if "text" in combined.columns:
        before = len(combined)
        has_text = combined["text"].fillna("").astype(str).str.strip() != ""
        save_pending(combined[~has_text])
        combined = combined[has_text].copy()
        dropped = before - len(combined)
        if dropped:
            log.info(f"Dropped {dropped} bills with empty text")
    combined = combined.sort_values("date_last_action", ascending=False).reset_index(drop=True)
    combined = order_dataset_columns(combined)

    # Status summary
    if "status" in combined.columns:
        log.info("Status breakdown:")
        for status, count in combined["status"].value_counts().items():
            log.info(f"  {status}: {count}")
    log.info("Rows by Congress: " + ", ".join(f"{c}: {n}" for c, n in combined["congress"].value_counts().sort_index().items()))

    # Never publish a dataset that lost rows or summaries.
    if not existing.empty:
        def filled(df, col):
            return int((df[col].fillna("").astype(str).str.strip() != "").sum()) if col in df.columns else 0

        if len(combined) < 0.98 * len(existing):
            log.error(f"Row count fell from {len(existing)} to {len(combined)}. Nothing saved or pushed.")
            raise BillsFailed("rows fell")
        for col in ("short_summary", "summary_bullets"):
            if filled(combined, col) < 0.98 * filled(existing, col):
                log.error(f"{col} fell from {filled(existing, col)} to {filled(combined, col)} rows. "
                          "Nothing saved or pushed.")
                raise BillsFailed(f"{col} fell")

    # Summarization is handled separately — run summarize_federal_bills.py
    save_cache(combined)
    result["total"] = len(combined)
    log.info(f"Cached {len(combined)} total bills")

    if args.dry_run:
        log.info("Dry run — skipping HuggingFace push")
        return
    try:
        result["pushed"] = push_to_hf(combined)
    except Exception as e:
        log.error(f"HuggingFace push failed: {e}")
    if not result["pushed"]:
        raise BillsFailed("push failed")


def run_step(name, run, failed):
    """Run one step of the daily run. A step that returns non-zero, or raises anything at all (a panic in a library's
    import included, but not KeyboardInterrupt), is logged and added to `failed`; the next step starts regardless."""
    try:
        code = run()
    except KeyboardInterrupt:
        raise
    except BillsFailed:
        failed.append(name)
        return
    except BaseException as e:
        log.error(f"Step {name} failed: {type(e).__name__}: {redact(e)}")
        failed.append(name)
        return
    if code not in (None, 0):
        log.warning(f"Step {name} ended with exit code {code}")
        failed.append(name)


def step_main(module, argv):
    """A step that calls another script's main(argv), imported only when the step runs."""
    return lambda: importlib.import_module(module).main(argv)


# Steps after the bills. Each is another dataset from another source, so each runs whatever happened to the bills.
# Until 2026-12-05 a run with nothing new to fetch (or with Congress.gov down) returned before them and skipped them
# all while reporting OK (found by the dataset audit).
OTHER_STEPS = [
    # The committee tables are their own dataset, with world/committees.json for the map.
    ("committees", "build_committees", ["--max-minutes", "10"]),
    # Executive orders, from the Federal Register.
    ("executive-orders", "update_executive_orders", []),
    # The Supreme Court's cases and applications, from Oyez and the Court's dockets.
    ("supreme-court", "build_supreme_court", []),
    # California's bills, from the Legislature's own nightly export.
    ("california", "build_california_bills", []),
]


def main():
    parser = argparse.ArgumentParser(description="Build federal-bills-active dataset")
    parser.add_argument("--incremental", action="store_true",
                        help="Only fetch recently updated bills")
    parser.add_argument("--dry-run", action="store_true",
                        help="Don't push to HuggingFace (and skip the steps that publish other datasets)")
    parser.add_argument("--limit", type=int, default=None,
                        help="Max bills to fetch (for testing)")
    parser.add_argument("--max-bills", type=int, default=None,
                        help="With --incremental: fetch at most this many bills, oldest update first; "
                             "the rest wait for the next run")
    parser.add_argument("--max-minutes", type=float, default=None,
                        help="Stop fetching after this many minutes and publish what was fetched; "
                             "the rest wait for the next run")
    args = parser.parse_args()
    started = time.monotonic()

    LOG_DIR.mkdir(parents=True, exist_ok=True)

    log.info("=" * 60)
    log.info(f"Federal Bills builder starting (congress={CONGRESS})")

    failed, result = [], {"fetched": 0, "total": 0, "pushed": False}
    # Roll-call votes first (update_federal_votes.py: the chambers' own XML files), so the vote columns the bills
    # step rolls up are current.
    if not args.dry_run:
        run_step("votes", step_main("update_federal_votes", []), failed)
    run_step("bills", lambda: update_bills(args, started, result), failed)
    if result["pushed"]:
        # The map snapshot is made from the bills just pushed.
        run_step("world-map", step_main("build_world_snapshot", []), failed)
    if not args.dry_run:
        for name, module, argv in OTHER_STEPS:
            run_step(name, step_main(module, argv), failed)

    log.info(f"RESULT: federal-bills fetched={result['fetched']} total={result['total']} pushed={result['pushed']} "
             f"failed={','.join(failed) or 'none'}")
    log.info("Done.")
    # The exit code is the bills' own, as before: 1 when a guard stopped them. The other steps are named in failed=.
    if "bills" in failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
