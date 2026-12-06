#!/usr/bin/env python3
"""Enrich federal public laws dataset with Congress.gov metadata.

Adds sponsor, cosponsors, party, policy area, bill type/number, and vote
information by cross-referencing the Congress.gov API. Designed to run as
a separate pass after build_federal_dataset.py finishes.

Usage:
    python scripts/enrich_federal_dataset.py
    python scripts/enrich_federal_dataset.py --congress 119    # Only one Congress
    python scripts/enrich_federal_dataset.py --merge-push      # Push enriched dataset to HF

Dependencies:
    pip install -r scripts/requirements.txt
    Requires GOVINFO_API_KEY in .env (same key works for Congress.gov API)
"""

from __future__ import annotations

import argparse
import os
import random
import re
import time
from pathlib import Path

import pandas as pd
import requests
from dotenv import load_dotenv

from lib.logging_utils import redact

CHECKPOINT_DIR = Path(__file__).parent / "checkpoints" / "federal"
CONGRESS_BASE = "https://api.congress.gov/v3"
ENRICHMENT_FILE = CHECKPOINT_DIR / "federal_enrichment.parquet"

HEADERS = {
    "User-Agent": "cat-pol-dataset-builder/1.0 (academic research; chrissoria@berkeley.edu)",
}


def _load_api_key() -> str:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    load_dotenv(env_path, override=True)
    key = os.getenv("GOVINFO_API_KEY") or os.getenv("DATA_GOV_API_KEY")
    if not key:
        key = "DEMO_KEY"
        print("[WARNING] No API key found — using DEMO_KEY")
    return key


def _jittered_sleep(base: float):
    time.sleep(base * (0.7 + 0.6 * random.random()))


def _api_get(url: str, api_key: str, max_retries: int = 3) -> dict | None:
    """GET with retry and rate-limit handling."""
    for attempt in range(max_retries):
        try:
            resp = requests.get(
                url,
                params={"api_key": api_key, "format": "json"},
                headers=HEADERS,
                timeout=60,
            )
            if resp.status_code == 429:
                wait = 60 * (attempt + 1)
                print(f"  Rate limited, waiting {wait}s...")
                time.sleep(wait)
                continue
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
        except requests.exceptions.RequestException as e:
            if attempt < max_retries - 1:
                _jittered_sleep(3 * (attempt + 1))
            else:
                print(f"  API error: {redact(e)}")
    return None


# ---------------------------------------------------------------------------
# Legislative subjects: GovInfo's Bill Status bulk file first, the API second
# ---------------------------------------------------------------------------

BILLSTATUS = "https://www.govinfo.gov/bulkdata/BILLSTATUS/{c}/{t}/BILLSTATUS-{c}{t}{n}.xml"
BULK_HEADERS = {"User-Agent": "cat-pol-dataset-builder/1.0 (academic research)"}
SUBJECTS_LIMIT = 250


def bulk_subjects(congress, bill_type, number) -> str | None:
    """'; '-joined legislative subjects from GovInfo's Bill Status bulk file (108th Congress on), or None when there is
    no file. Same names, same order as the API (checked 2026-12-05), and fast: 0.2 s a file, where the API's subjects
    endpoint took 20-60 s a call and timed out on half of them that day."""
    import xml.etree.ElementTree as ET
    url = BILLSTATUS.format(c=congress, t=str(bill_type).lower(), n=number)
    try:
        r = requests.get(url, headers=BULK_HEADERS, timeout=30)
    except requests.exceptions.RequestException:
        return None
    if r.status_code != 200:
        return None
    try:
        bill = ET.fromstring(r.content).find("bill")
    except ET.ParseError:
        return None
    if bill is None:
        return None
    subj = bill.find("subjects")
    if subj is None:
        return ""
    # the old schema nests subjects/billSubjects/legislativeSubjects, the current one subjects/legislativeSubjects
    return "; ".join(n.text.strip() for ls in subj.iter("legislativeSubjects") for n in ls.iter("name")
                     if n.text and n.text.strip())


def fetch_subjects(congress, bill_type, number, api_key: str) -> str | None:
    """'; '-joined legislative subjects of a bill, or None if neither source answered (leave the row for a retry).
    The bulk file first (108th Congress on), then the API with limit=250: the API pages at 20 items, the policy area and
    19 subjects, so without a limit every bill with more than 19 subjects was cut off (found 2026-12-05)."""
    try:
        if int(congress) >= 108:
            s = bulk_subjects(congress, bill_type, number)
            # Both sources stop at 250 items, the policy area and 249 subjects (H.R. 1968 has 417; 59 public laws, the
            # omnibus and appropriations acts, came back with exactly 249 on 2026-12-05): those are read page by page
            if s is not None and len(s.split("; ")) < SUBJECTS_LIMIT - 1:
                return s
    except (TypeError, ValueError):
        pass
    names, offset = [], 0
    while True:
        data = _api_get(f"{CONGRESS_BASE}/bill/{congress}/{str(bill_type).lower()}/{number}/subjects"
                        f"?limit={SUBJECTS_LIMIT}&offset={offset}", api_key)
        if data is None:
            return None
        subjects = data.get("subjects", [])
        if isinstance(subjects, dict):
            # the API nests them: {"legislativeSubjects": [{"name": ...}], "policyArea": {...}}. Iterating the dict
            # wrote its KEYS, "legislativeSubjects; policyArea", into 5,739 of 5,742 rows (found 2026-12-05 by the
            # dataset audit)
            subjects = subjects.get("legislativeSubjects", [])
        page = [s.get("name", "") if isinstance(s, dict) else str(s)
                for s in subjects if (s.get("name") if isinstance(s, dict) else s)]
        names += page
        offset += SUBJECTS_LIMIT
        if not page or offset >= int((data.get("pagination") or {}).get("count") or 0):
            return "; ".join(names)


# ---------------------------------------------------------------------------
# Fetch bill metadata for a single law
# ---------------------------------------------------------------------------

def _is_public(law: dict, target: str) -> bool:
    # Private and public laws share numbers (Private Law 111-1 and Public Law 111-1). Matching on the number alone
    # gave 17 public laws a private bill's sponsor, policy area and subjects, the American Rescue Plan (117-2) and the
    # Ledbetter Act (111-2) among them (found 2026-12-05 by the audit).
    return law.get("number") == target and str(law.get("type", "")).lower().startswith("public")


def _bill_fields(bill: dict) -> dict:
    # /law/<c>/pub/<n> returns the bill with no "url" (the listing has one): build it, or fetch_bill_details gets ''
    url = bill.get("url") or (f"{CONGRESS_BASE}/bill/{bill.get('congress')}/{str(bill.get('type', '')).lower()}/"
                              f"{bill.get('number')}?format=json" if bill.get("type") and bill.get("number") else "")
    return {
        "bill_type": bill.get("type", ""),
        "bill_number": bill.get("number", ""),
        "bill_congress": bill.get("congress", ""),
        "origin_chamber": bill.get("originChamber", ""),
        "bill_url": url,
    }


def fetch_bill_for_law(congress: int, law_number: int, api_key: str) -> dict | None:
    """Find the bill that became this PUBLIC law: /law/<congress>/pub/<n> names it directly (one call); the listing of
    the Congress's laws is the fallback, paged 250 at a time and matched on number AND type."""
    target = f"{congress}-{law_number}"
    data = _api_get(f"{CONGRESS_BASE}/law/{congress}/pub/{law_number}", api_key)
    bill = (data or {}).get("bill") or {}
    if any(_is_public(law, target) for law in bill.get("laws", [])):
        return _bill_fields(bill)

    data = _api_get(f"{CONGRESS_BASE}/law/{congress}?limit=250", api_key)
    while data:
        for bill in data.get("bills", []):
            if any(_is_public(law, target) for law in bill.get("laws", [])):
                return _bill_fields(bill)
        nxt = data.get("pagination", {}).get("next")
        if not nxt:
            break
        _jittered_sleep(0.3)
        data = _api_get(nxt, api_key)
    return None


def fetch_bill_details(bill_url: str, api_key: str) -> dict:
    """Fetch sponsor, cosponsor count, policy area from a bill URL."""
    result = {
        "sponsor_name": "",
        "sponsor_party": "",
        "sponsor_state": "",
        "cosponsor_count": 0,
        "policy_area": "",
        "introduced_date": "",
        "subjects": "",
    }

    data = _api_get(bill_url, api_key)
    if not data or "bill" not in data:
        return result

    bill = data["bill"]

    # Sponsor
    sponsors = bill.get("sponsors", [])
    if sponsors:
        sp = sponsors[0]
        result["sponsor_name"] = sp.get("fullName", "")
        result["sponsor_party"] = sp.get("party", "")
        result["sponsor_state"] = sp.get("state", "")

    # Cosponsors
    result["cosponsor_count"] = bill.get("cosponsors", {}).get("count", 0)

    # Policy area
    result["policy_area"] = bill.get("policyArea", {}).get("name", "")

    # Introduced date
    result["introduced_date"] = bill.get("introducedDate", "")

    # Subjects (fetch separately: the bulk file, else the API with a page limit; see fetch_subjects)
    if bill.get("subjects", {}).get("url", ""):
        _jittered_sleep(0.5)
        subjects = fetch_subjects(bill.get("congress"), bill.get("type"), bill.get("number"), api_key)
        if subjects is not None:
            result["subjects"] = subjects

    return result


# ---------------------------------------------------------------------------
# Main enrichment loop
# ---------------------------------------------------------------------------

def enrich_dataset(api_key: str, congress_filter: int = None, api_delay: float = 1.0) -> pd.DataFrame:
    """Enrich the federal dataset with Congress.gov metadata."""
    # Load the base dataset
    base_path = CHECKPOINT_DIR / "federal_final_dataset.parquet"
    if not base_path.exists():
        print("No federal dataset found. Run build_federal_dataset.py first.")
        return pd.DataFrame()

    df = pd.read_parquet(base_path)
    print(f"Loaded {len(df)} laws from base dataset")

    if congress_filter is not None:
        df = df[df["congress"].astype(str) == str(congress_filter)]
        print(f"Filtered to Congress {congress_filter}: {len(df)} laws")

    # Load existing enrichment data to skip already-done
    existing = {}
    if ENRICHMENT_FILE.exists():
        existing_df = pd.read_parquet(ENRICHMENT_FILE)
        existing = set(existing_df["package_id"].tolist())
        print(f"Already enriched: {len(existing)} laws")

    enrichment_rows = []
    # Also load existing rows to preserve
    if ENRICHMENT_FILE.exists():
        enrichment_rows = pd.read_parquet(ENRICHMENT_FILE).to_dict("records")

    new_count = 0
    for idx, row in df.iterrows():
        pid = row["package_id"]
        if pid in existing:
            continue

        # Parse congress and law number from package_id
        match = re.match(r"PLAW-(\d+)publ(\d+)", pid)
        if not match:
            continue

        congress = int(match.group(1))
        law_num = int(match.group(2))

        # Step 1: Find the bill
        bill_info = fetch_bill_for_law(congress, law_num, api_key)
        _jittered_sleep(api_delay)

        enrichment = {
            "package_id": pid,
            "bill_type": "",
            "bill_number": "",
            "origin_chamber": "",
            "sponsor_name": "",
            "sponsor_party": "",
            "sponsor_state": "",
            "cosponsor_count": 0,
            "policy_area": "",
            "introduced_date": "",
            "subjects": "",
        }

        if bill_info:
            enrichment.update({
                "bill_type": bill_info["bill_type"],
                "bill_number": bill_info["bill_number"],
                "origin_chamber": bill_info["origin_chamber"],
            })

            # Step 2: Get bill details (sponsor, policy area, etc.)
            if bill_info.get("bill_url"):
                details = fetch_bill_details(bill_info["bill_url"], api_key)
                _jittered_sleep(api_delay)
                enrichment.update(details)

        enrichment_rows.append(enrichment)
        new_count += 1

        if new_count % 25 == 0 or new_count == 1:
            print(f"  Enriched {new_count} new ({row['law_number']}): {enrichment['sponsor_name'] or '(no sponsor)'} — {enrichment['policy_area'] or '(no area)'}")

        # Checkpoint every 50
        if new_count % 50 == 0:
            edf = pd.DataFrame(enrichment_rows)
            edf.to_parquet(ENRICHMENT_FILE, index=False)
            print(f"  [checkpoint] Saved {len(edf)} enrichment rows")

    # Final save
    if new_count > 0:
        edf = pd.DataFrame(enrichment_rows)
        edf.to_parquet(ENRICHMENT_FILE, index=False)
        print(f"\nSaved {len(edf)} total enrichment rows ({new_count} new)")

    return pd.DataFrame(enrichment_rows)


def merge_and_push(repo_id: str):
    """Merge enrichment data into the base dataset and push to HF."""
    base_path = CHECKPOINT_DIR / "federal_final_dataset.parquet"
    if not base_path.exists() or not ENRICHMENT_FILE.exists():
        print("Missing base dataset or enrichment file.")
        return

    df = pd.read_parquet(base_path)
    enrich = pd.read_parquet(ENRICHMENT_FILE)

    print(f"Base: {len(df)} rows, Enrichment: {len(enrich)} rows")

    # Merge on package_id
    merged = df.merge(enrich, on="package_id", how="left")
    print(f"Merged: {len(merged)} rows")
    print(f"With sponsor: {(merged['sponsor_name'].str.len() > 0).sum()}")
    print(f"With policy area: {(merged['policy_area'].str.len() > 0).sum()}")

    # Save merged
    merged.to_parquet(base_path, index=False)
    print(f"Saved merged dataset to {base_path}")

    # Push to HF
    try:
        from datasets import Dataset
        from huggingface_hub import HfApi
    except ImportError:
        raise ImportError("datasets and huggingface_hub required")

    env_path = Path(__file__).resolve().parent.parent / ".env"
    load_dotenv(env_path, override=True)
    token = os.getenv("CATLLM_HUGGINGFACE_TOKEN") or os.getenv("HUGGINGFACE_TOKEN")
    if not token:
        raise RuntimeError("No HuggingFace token found in .env")

    api = HfApi(token=token)
    api.whoami()

    ds = Dataset.from_pandas(merged)
    ds.push_to_hub(repo_id, token=token, private=False)
    print(f"Pushed {len(merged)} rows to https://huggingface.co/datasets/{repo_id}")


def main():
    parser = argparse.ArgumentParser(description="Enrich federal dataset with Congress.gov metadata")
    parser.add_argument("--congress", type=int, default=None, help="Only enrich a specific Congress")
    parser.add_argument("--api-delay", type=float, default=1.0)
    parser.add_argument("--merge-push", action="store_true", help="Merge enrichment and push to HF")
    parser.add_argument("--repo-id", default="chrissoria/federal-public-laws")
    args = parser.parse_args()

    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)
    api_key = _load_api_key()

    if args.merge_push:
        merge_and_push(args.repo_id)
    else:
        enrich_dataset(
            api_key=api_key,
            congress_filter=args.congress,
            api_delay=args.api_delay,
        )


if __name__ == "__main__":
    main()
