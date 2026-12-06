#!/usr/bin/env python3
from __future__ import annotations

import logging
from datetime import date, timedelta
from pathlib import Path

import pandas as pd
import requests

from lib.document_text import extract_pdf_text, jittered_sleep
from lib.hf_utils import load_hf_dataset, push_hf_dataset

SCRIPT_DIR = Path(__file__).resolve().parent
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints"
SD_REPO = "chrissoria/san-diego-ordinances"
SD_CACHE = SCRIPT_DIR / ".sd_cache.parquet"
SD_MAX_PAGES = 20
PAGE_DELAY = 2.0
PDF_DELAY = 1.0
PAGE_TRIES = 3  # a page that fails is asked again before it is given up
# A document the Clerk lists before its PDF is up (a 404), or whose fetch failed, came in with no text and, being held,
# was never fetched again (2026-12-05: R-317009, R-316995 and three more of Oct-Nov 2026). Recent ones are tried again.
RETRY_DAYS = 120
RETRY_MAX = 40
SHORT_TEXT = 100


def listing_page(page_num: int, session: requests.Session, log: logging.Logger, tag: str):
    """One page of the Clerk's listing, asked for up to PAGE_TRIES times. None if every try failed."""
    from build_san_diego_dataset import scrape_page as sd_scrape_page

    for attempt in range(PAGE_TRIES):
        try:
            return sd_scrape_page(page_num, session)
        except Exception as e:
            log.warning(f"{tag} Page {page_num} failed (try {attempt + 1} of {PAGE_TRIES}): {e}")
            jittered_sleep(PAGE_DELAY * 3 * (attempt + 1))
    return None


def retry_texts(df: pd.DataFrame, log: logging.Logger, tag: str) -> int:
    """Read again the recent documents that have no text, with build_san_diego's reader (OCR where a page has no text of
    its own). Fills `text` (and how it was read) in place where a text is found. Returns how many were filled."""
    from build_san_diego import read_document

    since = (date.today() - timedelta(days=RETRY_DAYS)).isoformat()
    text = df["text"].fillna("").astype(str).str.strip()
    todo = df.index[(text.str.len() < SHORT_TEXT) & (df["pdf_url"].fillna("") != "") & (df["date"].fillna("").astype(str) >= since)]
    filled, unfetched = 0, 0
    for at in todo[:RETRY_MAX]:
        got = read_document(df.at[at, "pdf_url"])
        if len(got["text"].strip()) >= SHORT_TEXT:
            df.at[at, "text"] = got["text"]
            for column in ("text_source", "pages", "ocr_confidence"):
                if column in df.columns:
                    df.at[at, column] = got[column]
            filled += 1
        unfetched = unfetched + 1 if got["problem"].startswith("not fetched") else 0
        if unfetched >= 3:
            log.warning(f"{tag} documents not answering; the rest wait for the next run")
            break
        jittered_sleep(PDF_DELAY)
    log.info(f"{tag} {len(todo)} recent documents without text, {min(len(todo), RETRY_MAX)} tried again, {filled} now read")
    return filled


def pull_san_diego(log: logging.Logger, dry_run: bool = False) -> int:
    """Add the documents the Clerk listed since the last run. Returns 1 if a page of the listing could not be read.

    Until 2026-12-05 a page that failed was passed over and the run still ended "Up to date" and OK (11-01: page 0, a DNS
    failure; 11-08 and 11-15: page 1), so a week's documents could be missed with nothing said.
    """
    tag = "[San Diego]"
    log.info("=" * 50)
    log.info(f"{tag} Starting update ({'DRY RUN' if dry_run else 'LIVE'})")
    existing_df = load_hf_dataset(SD_REPO, SD_CACHE, log)
    if existing_df.empty:
        fallback = CHECKPOINT_DIR / "final_dataset.parquet"
        if fallback.exists():
            existing_df = pd.read_parquet(fallback)
            log.info(f"{tag} Loaded {len(existing_df)} rows from build checkpoint")
        else:
            log.error(f"{tag} No existing dataset. Run build_san_diego_dataset.py first.")
            return 1

    existing_ids = set(existing_df["doc_num"].tolist())
    session = requests.Session()
    new_rows, failed = [], []
    for page_num in range(SD_MAX_PAGES):
        log.info(f"{tag} Scraping page {page_num}...")
        rows = listing_page(page_num, session, log, tag)
        if rows is None:
            log.error(f"{tag} Page {page_num} failed {PAGE_TRIES} times; going on to the next")
            failed.append(page_num)
            continue
        if not rows:
            if page_num == 0:  # the first page always lists something: an empty one is a page that did not load right
                log.error(f"{tag} Page 0 of the listing had no rows")
                failed.append(page_num)
            break
        page_new = [r for r in rows if r["doc_num"] not in existing_ids]
        page_overlap = len(rows) - len(page_new)
        for row in page_new:
            if row["pdf_url"]:
                row["text"] = extract_pdf_text(row["pdf_url"], session)
                jittered_sleep(PDF_DELAY)
        new_rows.extend(page_new)
        # A page that overlaps what is held means the rest is held too, unless a page before it was missed.
        if not failed and (page_overlap == len(rows) or (page_overlap > len(rows) * 0.5 and page_num > 0)):
            break
        jittered_sleep(PAGE_DELAY)
    if failed:
        log.error(f"{tag} Listing pages not read: {', '.join(map(str, failed))}; what they hold waits for the next run")
    if dry_run:
        log.info(f"{tag} DRY RUN: {len(new_rows)} new entries")
        return 1 if failed else 0
    existing_df = existing_df.copy()
    refilled = retry_texts(existing_df, log, tag)
    if not new_rows and not refilled:
        log.info(f"{tag} No new entries." + ("" if failed else " Up to date."))
        return 1 if failed else 0
    updated = pd.concat([pd.DataFrame(new_rows), existing_df], ignore_index=True) if new_rows else existing_df
    updated = updated.drop_duplicates(subset=["doc_num"], keep="first")
    updated = updated.sort_values("date", ascending=False).reset_index(drop=True)
    log.info(f"{tag} {len(new_rows)} new entries, {refilled} texts filled in")
    push_hf_dataset(updated, SD_REPO, SD_CACHE, log)
    return 1 if failed else 0
