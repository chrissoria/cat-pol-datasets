#!/usr/bin/env python3
"""Weekly pull of new Los Angeles ordinances from the City Clerk's search (cityclerk.lacity.org).

The search takes an ordinance-number prefix ("1890*") and lists number, council file, title, the
Clerk's "Effective" date (often weeks after the ordinance is posted, so `date` can be later than the
day it was read) and the PDF. Each run asks for every 100-number block from 200 below the newest
number held to 300 above it, so a missed week, or an ordinance posted late, is still found.

Found 2026-12-05: the high-water mark used to be max() over every numeric ordinance_number, and one
the Clerk mistyped (1888564, for 188564) put the search window entirely below the real numbers. The
step reported OK every week and found nothing after the October backfill. The mark now ignores
numbers that do not sit among their neighbours, and a number the Clerk lists malformed is taken from
the title ("Final Ordinance No. 189065") or the document, never stored as listed.

Also found 2026-12-05: on 2026-10-26 the Clerk retired the Council File Management System for the
Legislative Management System at lms.lacity.gov, whose robots.txt disallows everything. Every
cityclerk.lacity.org/onlinedocs PDF link (all of pdf_url) now answers 301 to a "moved" page and every
council-file link 302s to lms.lacity.gov, so new rows get no text. The ordinance search itself still
answers; if the Clerk stops adding to it, the STALE_DAYS check fails the step.
"""
from __future__ import annotations

import logging
import re
from datetime import date as Date, datetime, timedelta
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup

from lib.document_text import extract_pdf_text, jittered_sleep
from publish_dataset import load_published, validate_and_publish_dataset

SCRIPT_DIR = Path(__file__).resolve().parent
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints"
LA_REPO = "chrissoria/la-ordinances"
LA_CACHE = SCRIPT_DIR / ".la_cache.parquet"
SEARCH_URL = "https://cityclerk.lacity.org/lacityclerkconnect/index.cfm"
HEADERS = {"User-Agent": "cat-pol-datasets (+https://github.com/chrissoria/cat-pol-datasets)"}
COLUMNS = ["date", "ordinance_number", "council_file", "doc_type", "title", "text", "pdf_url", "council_file_url"]

VALID = re.compile(r"\d{6}")
BELOW, ABOVE = 200, 300   # numbers searched below and above the newest one held (LA adopts ~6 a week)
RESULT_CAP = 500          # the search lists at most this many rows
STALE_DAYS = 30           # effective dates normally run weeks ahead of the day an ordinance is listed, so a newest
                          # date this far in the past means the listing has stopped
FUTURE_DAYS = 180         # an effective date further ahead than this is a typed year (2-10-27 for 2-10-17)


class SourceError(RuntimeError):
    """The Clerk's search did not answer, answered something unexpected, or refused."""


def high_water_mark(numbers) -> int:
    """The newest ordinance number that sits among its neighbours.

    At least 5 of the 20 numbers below it must also be held, so a lone mistyped number
    (1888564, 192295, 283129) cannot move the window.
    """
    held = {int(n) for n in map(str, numbers) if VALID.fullmatch(n)}
    for n in sorted(held, reverse=True):
        if sum((n - k) in held for k in range(1, 21)) >= 5:
            return n
    raise ValueError("no ordinance number sits among its neighbours")


def window_prefixes(hwm: int) -> list[str]:
    """Four-digit prefixes ("1888*" ... "1893*") covering hwm - BELOW to hwm + ABOVE."""
    return [str(p) for p in range((hwm - BELOW) // 100, (hwm + ABOVE) // 100 + 1)]


def search(query: str, session: requests.Session, tries: int = 3) -> list[dict]:
    """Every row the search lists for one prefix. Raises SourceError rather than return a partial list."""
    resp = None
    for attempt in range(tries):
        try:
            resp = session.post(f"{SEARCH_URL}?fa=vord.doSearch&s=2",
                                data={"DOCIDSearch": query, "StartDate": "", "EndDate": ""},
                                headers=HEADERS, timeout=60)
        except requests.RequestException as e:
            if attempt == tries - 1:
                raise SourceError(f"search {query}: {type(e).__name__}: {e}") from e
            jittered_sleep(5.0 * (attempt + 1))
            continue
        if resp.status_code in (401, 403, 429):
            raise SourceError(f"search {query}: refused with HTTP {resp.status_code}")
        if resp.status_code == 200:
            break
        if attempt == tries - 1:
            raise SourceError(f"search {query}: HTTP {resp.status_code}")
        jittered_sleep(5.0 * (attempt + 1))
    return parse_results(resp.text, query)


def parse_results(html: str, query: str = "") -> list[dict]:
    """Rows of one results page. The page states its count, and the rows read must match it."""
    soup = BeautifulSoup(html, "html.parser")
    page = soup.get_text(" ", strip=True)
    if "returned no results" in page:
        return []
    stated = re.search(r"Top\s+(\d+)\s+records", page)
    if not stated:
        raise SourceError(f"search {query}: no result count on the page (layout changed?)")
    rows = []
    for tr in soup.find_all("tr"):
        cells = tr.find_all("td")
        if len(cells) < 4:
            continue
        listed = cells[0].get_text(strip=True)
        if not listed or not listed[0].isdigit():
            continue
        pdf_url = ""
        pdf_link = cells[0].find("a")
        if pdf_link and pdf_link.get("href", "").lower().endswith(".pdf"):
            pdf_url = pdf_link["href"]
            if not pdf_url.startswith("http"):
                pdf_url = f"https://cityclerk.lacity.org{pdf_url}"
        cf_url = ""
        cf_link = cells[1].find("a")
        if cf_link and cf_link.get("href"):
            href = cf_link["href"]
            cf_url = href if href.startswith("http") else f"https://cityclerk.lacity.org/lacityclerkconnect/{href}"
        rows.append({"listed": listed, "council_file": cells[1].get_text(strip=True),
                     "title": cells[2].get_text(strip=True), "date_raw": cells[3].get_text(strip=True),
                     "pdf_url": pdf_url, "council_file_url": cf_url})
    if len(rows) != int(stated.group(1)):
        raise SourceError(f"search {query}: page states {stated.group(1)} records, {len(rows)} read")
    if len(rows) >= RESULT_CAP:
        raise SourceError(f"search {query}: {len(rows)} rows, the search's cap; results are cut off")
    return rows


def ordinance_number(listed: str, title: str, text: str = "") -> str:
    """The six-digit number, where the Clerk's listing can be trusted for it; "" when it cannot be told.

    The title is checked first: in every mismatch found in the published table it was the title
    that was right (18395 / "Final Ordinance No. 183595", 192103 / "No. 182031").
    """
    in_title = re.search(r"\bNo\.\s*(\d{6})\b", title or "")
    if in_title:
        return in_title.group(1)
    if VALID.fullmatch(listed):
        return listed
    in_text = re.search(r"ORDINANCE\s+NO\.?\s*(\d{6})\b", (text or "")[:2000], re.I)
    return in_text.group(1) if in_text else ""


def effective_date(raw: str, today: Date | None = None) -> str:
    """YYYY-MM-DD, or "" for a value that is not a date or lies implausibly far ahead."""
    try:
        day = datetime.strptime(raw.strip(), "%m/%d/%Y").date()
    except (ValueError, TypeError, AttributeError):
        return ""
    if day > (today or Date.today()) + timedelta(days=FUTURE_DAYS):
        return ""
    return day.isoformat()


def pull_la(log: logging.Logger, dry_run: bool = False) -> int:
    tag = "[Los Angeles]"
    log.info("=" * 50)
    log.info(f"{tag} Starting update ({'DRY RUN' if dry_run else 'LIVE'})")
    existing_df = load_published(LA_REPO, LA_CACHE, log)
    if existing_df.empty:
        fallback = CHECKPOINT_DIR / "la" / "la_final_dataset.parquet"
        if not fallback.exists():
            log.error(f"{tag} No existing dataset and no build checkpoint")
            return 1
        existing_df = pd.read_parquet(fallback)
    existing_df["ordinance_number"] = existing_df["ordinance_number"].astype(str)
    held = set(existing_df["ordinance_number"])
    hwm = high_water_mark(held)
    prefixes = window_prefixes(hwm)
    log.info(f"{tag} Existing: {len(existing_df)} rows; newest number {hwm}; searching {prefixes[0]}* to {prefixes[-1]}*")

    session = requests.Session()
    listed: list[dict] = []
    try:
        for prefix in prefixes:
            rows = search(f"{prefix}*", session)
            log.info(f"{tag}   {prefix}*: {len(rows)} listed, {sum(r['listed'] not in held for r in rows)} not held as listed")
            listed.extend(rows)
            jittered_sleep(3.0)
    except SourceError as e:
        log.error(f"{tag} {e}")
        return 1

    today = Date.today()
    found: dict[str, dict] = {}
    unresolved = renamed = 0
    for r in listed:
        number = ordinance_number(r["listed"], r["title"])
        text = ""
        if not number and r["pdf_url"]:
            text = extract_pdf_text(r["pdf_url"], session)
            number = ordinance_number(r["listed"], r["title"], text)
        if not number:
            unresolved += 1
            log.warning(f"{tag} Listed number {r['listed']!r} (council file {r['council_file']}) is not a "
                        f"six-digit number and neither the title nor the document gives one; left out")
            continue
        if number != r["listed"]:
            log.warning(f"{tag} Listed as {r['listed']!r}; stored as {number} (from the title or document)")
            if r["listed"] in held and number not in held:
                # Held under the mistyped number (1888564 for 188564): correct the held row, do not add a second one.
                existing_df.loc[existing_df["ordinance_number"] == r["listed"], "ordinance_number"] = number
                held = (held - {r["listed"]}) | {number}
                renamed += 1
        found.setdefault(number, {
            "date": effective_date(r["date_raw"], today), "ordinance_number": number,
            "council_file": r["council_file"], "doc_type": "ordinance", "title": r["title"],
            "text": text, "pdf_url": r["pdf_url"], "council_file_url": r["council_file_url"],
        })

    # The source is quiet when nothing near the top of the window takes effect within STALE_DAYS.
    top = max([int(n) for n in found] + [hwm])
    recent = [row["date"] for n, row in found.items() if int(n) >= top - 30 and row["date"]]
    newest = max(recent) if recent else ""
    if not newest or newest < (today - timedelta(days=STALE_DAYS)).isoformat():
        log.error(f"{tag} Source quiet: the newest ordinance listed near {top} takes effect {newest or 'on no date'}")
        return 1

    new_rows = [row for n, row in found.items() if n not in held]
    # Revisit held rows of the window that have no text yet: a PDF posted late is read now.
    retry = existing_df[existing_df["ordinance_number"].isin(found)
                        & (existing_df["text"].fillna("").str.len() == 0)]
    for row in new_rows:
        if row["pdf_url"] and not row["text"]:
            row["text"] = extract_pdf_text(row["pdf_url"], session)
            jittered_sleep(0.3)
    filled = 0
    for idx, row in retry.iterrows():
        url = row["pdf_url"] if isinstance(row["pdf_url"], str) and row["pdf_url"] else found[row["ordinance_number"]]["pdf_url"]
        text = extract_pdf_text(url, session) if url else ""
        if text:
            existing_df.at[idx, "text"] = text
            filled += 1
        jittered_sleep(0.3)
    log.info(f"{tag} {len(new_rows)} new, {renamed} held rows renumbered, {unresolved} left out, "
             f"{filled} of {len(retry)} held rows without text now read")
    no_text = sum(not row["text"] for row in new_rows)
    if no_text:
        log.warning(f"{tag} {no_text} new ordinances without text: the Clerk's documents moved to lms.lacity.gov "
                    f"on 2026-10-26 (its robots.txt disallows all; not read)")
    if not new_rows and not filled and not renamed:
        log.info(f"{tag} Up to date (newest {top}, effective {newest}).")
        return 0
    if dry_run:
        for row in new_rows:
            log.info(f"  {row['date']} | {row['ordinance_number']} | {row['council_file']} | {row['title'][:60]}")
        return 0
    updated = pd.concat([pd.DataFrame(new_rows, columns=COLUMNS), existing_df], ignore_index=True)
    updated = updated.drop_duplicates(subset=["ordinance_number"], keep="first")
    updated = updated.sort_values("date", ascending=False).reset_index(drop=True)
    rc = validate_and_publish_dataset(updated, LA_REPO, LA_CACHE, log, key_columns=["ordinance_number"],
                                      required_columns=COLUMNS, previous_df=existing_df, min_row_ratio=0.98,
                                      check_published=True)
    if rc == 0:
        log.info(f"{tag} Done. {len(updated)} total rows (+{len(new_rows)} new)")
    return rc
