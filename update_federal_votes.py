#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-present Christopher Soria
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Keep chrissoria/federal-votes current, from the chambers' own roll-call files.

One row per member per recorded vote on a measure (bills and resolutions of
both chambers), in the columns the dataset is published in. Votes on
nominations, quorum calls and the Journal are not measures and are left out.

The House Clerk and the Senate publish every roll call as an XML file numbered
in order within a session:
    https://clerk.house.gov/evs/<year>/roll<NNN>.xml
    https://www.senate.gov/legislative/LIS/roll_call_votes/vote<congress><session>/vote_<congress>_<session>_<NNNNN>.xml
Each run starts after the newest roll call already published for each chamber
and session of the sitting Congress (and, for the first weeks of a Congress,
the last session of the one before), reads files until three in a row are
missing, and publishes. --full reads every roll call of the Congress again
(the old bill-by-bill builder, build_federal_votes.py, skipped any bill it had
already seen, so later votes on those bills were missed; a full read restores
them). A table with fewer rows than the published one is never published.

Usage:
    python update_federal_votes.py               # the daily update
    python update_federal_votes.py --full        # read the whole Congress again
    python update_federal_votes.py --no-upload   # work it out, do not publish
"""

import argparse
import logging
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime

import pandas as pd
import requests

import build_federal_bills as bills

log = logging.getLogger(__name__)

HF_REPO = "chrissoria/federal-votes"
VOTES_CACHE = bills.VOTES_CACHE
HEADERS = {"User-Agent": "cat-pol-datasets (+https://github.com/chrissoria/cat-pol-datasets)"}
COLUMNS = ["date_of_vote", "bill_type", "bill_number", "congress", "chamber", "roll_call_number", "vote_type",
           "vote_outcome", "legislator_full_name", "legislator_id", "party", "state", "district", "vote",
           "total_yeas", "total_nays"]
MEASURES = {"HR", "S", "HRES", "SRES", "HJRES", "SJRES", "HCONRES", "SCONRES"}
KEY = ["chamber", "congress", "session_year", "roll_call_number", "legislator_id"]


def congress_of(year):
    """The Congress a year's session belongs to: roll calls are numbered by session, in the year it began.

    Not the Congress sitting on a day, which changes on January 3 (bills.congress_of). This function alone picked
    the sitting Congress until 2026-12-05, so on 2027-01-01 and 02 a run would have read the 120th's files and
    skipped the 119th's last ones (found by the dataset audit).
    """
    return (year - 1789) // 2 + 1


def years_to_read(today):
    """The session years whose roll calls a run reads on `today` ('YYYY-MM-DD'): those of the sitting Congress and,
    while bills.congresses_to_list still lists it, the last session of the one before (votes taken on January 1-3
    are numbered in that session)."""
    congresses = bills.congresses_to_list(today)
    year = int(str(today)[:4])
    return [y for y in (year - 1, year) if congress_of(y) in congresses]


def session_years(votes):
    """The session each published vote belongs to: its year, or the year before for a vote of the old Congress
    taken on January 1 or 2 (2013's fiscal-cliff votes are roll calls of 2012)."""
    year = votes["date_of_vote"].str[:4].astype(int)
    return year.mask(pd.to_numeric(votes["congress"], errors="coerce") < year.map(congress_of), year - 1)


def measure(label):
    """'H R 556', 'H.R. 7147', 'S.J.Res. 12' -> ('HR', '556'); anything else -> None."""
    found = re.fullmatch(r"\s*([A-Za-z. ]+?)\.?\s*(\d+)\s*", label or "")
    if not found:
        return None
    kind = re.sub(r"[^A-Z]", "", found.group(1).upper())
    return (kind, found.group(2)) if kind in MEASURES else None


def fetch(session, url):
    """The file's root element, or None when there is no such roll call."""
    for attempt in range(3):
        try:
            response = session.get(url, timeout=30)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            if not response.text.lstrip().startswith("<?xml"):
                return None  # a page, not a roll call: the number is past the last one
            return ET.fromstring(response.content)
        except requests.exceptions.ProxyError:
            raise  # the host is not on the allowlist; asking again changes nothing
        except (requests.RequestException, ET.ParseError) as e:
            if attempt == 2:
                raise
            log.info(f"Retrying {url} after {e.__class__.__name__}")
            time.sleep(3 * (attempt + 1))


def text(node, path):
    found = node.find(path)
    return (found.text or "").strip() if found is not None else ""


def house_rows(root, year):
    md = root.find("vote-metadata")
    bill = measure(text(md, "legis-num"))
    if bill is None:
        return []
    when = datetime.strptime(text(md, "action-date"), "%d-%b-%Y").date().isoformat()
    totals = md.find(".//totals-by-vote")
    yeas = float(text(totals, "yea-total") or "nan") if totals is not None else float("nan")
    nays = float(text(totals, "nay-total") or "nan") if totals is not None else float("nan")
    base = dict(date_of_vote=when, bill_type=bill[0], bill_number=bill[1], congress=text(md, "congress"),
                chamber="House", roll_call_number=int(text(md, "rollcall-num")), vote_type=text(md, "vote-question"),
                vote_outcome=text(md, "vote-result"), total_yeas=yeas, total_nays=nays, session_year=year)
    rows = []
    for rv in root.iter("recorded-vote"):
        leg = rv.find("legislator")
        rows.append({**base, "legislator_full_name": (leg.text or "").strip(), "legislator_id": leg.get("name-id", ""),
                     "party": leg.get("party", ""), "state": leg.get("state", ""), "district": "",
                     "vote": text(rv, "vote")})
    return rows


def senate_rows(root, year):
    doc = root.find("document")
    bill = measure(f"{text(doc, 'document_type')} {text(doc, 'document_number')}") if doc is not None else None
    if bill is None:
        return []
    day = re.match(r"\s*([A-Za-z]+ \d{1,2}, \d{4})", text(root, "vote_date"))  # "March 26, 2026,  01:39 PM"
    when = datetime.strptime(day.group(1), "%B %d, %Y").date().isoformat()
    base = dict(date_of_vote=when, bill_type=bill[0], bill_number=bill[1], congress=text(root, "congress"),
                chamber="Senate", roll_call_number=int(text(root, "vote_number")), vote_type=text(root, "question"),
                vote_outcome=text(root, "vote_result"), total_yeas=float(text(root, "count/yeas") or "nan"),
                total_nays=float(text(root, "count/nays") or "nan"), session_year=year)
    rows = []
    for m in root.iter("member"):
        last, first = text(m, "last_name"), text(m, "first_name")
        rows.append({**base, "legislator_full_name": f"{last}, {first}" if first else last,
                     "legislator_id": text(m, "lis_member_id"), "party": text(m, "party"),
                     "state": text(m, "state"), "district": "", "vote": text(m, "vote_cast")})
    return rows


def read_chamber(session, chamber, year, start):
    """Every measure vote of one chamber and session from roll call `start` on."""
    congress, sess = congress_of(year), 1 if year % 2 else 2
    rows, number, missing, read = [], start, 0, 0
    while missing < 3:
        if chamber == "House":
            url = f"https://clerk.house.gov/evs/{year}/roll{number:03d}.xml"
        else:
            url = (f"https://www.senate.gov/legislative/LIS/roll_call_votes/vote{congress}{sess}/"
                   f"vote_{congress}_{sess}_{number:05d}.xml")
        root = fetch(session, url)
        if root is None:
            missing += 1
        else:
            missing, read = 0, read + 1
            rows += house_rows(root, year) if chamber == "House" else senate_rows(root, year)
        number += 1
        time.sleep(0.4)
    log.info(f"{chamber} {year}: read {read} roll calls from {start}, {len(rows)} member votes on measures")
    return rows


def published():
    from huggingface_hub import HfApi, hf_hub_download
    files = sorted(f for f in HfApi(token=bills.HF_TOKEN).list_repo_files(HF_REPO, repo_type="dataset")
                   if f.startswith("data/") and f.endswith(".parquet"))
    return pd.concat([pd.read_parquet(hf_hub_download(HF_REPO, f, repo_type="dataset", token=bills.HF_TOKEN))
                      for f in files], ignore_index=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--full", action="store_true", help="read every roll call of the current Congress again")
    parser.add_argument("--no-upload", action="store_true", help="work out the update but do not publish it")
    args = parser.parse_args(argv)

    old = published()
    old["session_year"] = session_years(old)
    years = years_to_read(bills.today_in_washington())

    session = requests.Session()
    session.headers.update(HEADERS)
    new = []
    for chamber in ("House", "Senate"):
        for year in years:
            have = old[(old["chamber"] == chamber) & (old["session_year"] == year)]["roll_call_number"]
            start = 1 if args.full or have.empty else int(have.max()) + 1
            try:
                new += read_chamber(session, chamber, year, start)
            except requests.exceptions.ProxyError as e:
                log.error(f"{chamber} roll calls not reached (host not on the network allowlist?): {e}")
                return 1
    fresh = pd.DataFrame(new, columns=COLUMNS + ["session_year"])
    table = pd.concat([old, fresh], ignore_index=True).drop_duplicates(KEY, keep="last")
    table = table.sort_values(["date_of_vote", "chamber", "roll_call_number"], ascending=[False, True, False])
    table = table[COLUMNS].reset_index(drop=True)
    added = len(table) - len(old)
    newest = table["date_of_vote"].max()

    pushed = False
    if len(table) < len(old):
        log.error(f"The new table is shorter than the published one ({len(table)} < {len(old)}); not publishing")
    elif added == 0:
        log.info("No new votes on measures")
    elif not args.no_upload:
        table.to_parquet(VOTES_CACHE, index=False)  # the bills pull rolls its vote columns up from this
        from datasets import Dataset
        Dataset.from_pandas(table, preserve_index=False).push_to_hub(HF_REPO, token=bills.HF_TOKEN, private=False)
        pushed = True
    log.info(f"RESULT: federal-votes total={len(table)} added={added} newest={newest} pushed={pushed}")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.exit(main())
