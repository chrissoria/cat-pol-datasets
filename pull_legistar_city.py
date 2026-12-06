#!/usr/bin/env python3
"""Generic incremental puller for Legistar-backed city datasets (Oakland, Fresno, Long Beach; Salinas
through pull_salinas.py).

Each run reads every matter of the city's tracked types introduced in the last WINDOW_DAYS, adds the
ones not held, and reads again the held ones of that window that still have no text or no enactment
number (an attachment or a number is often added after the matter first appears).

Changed 2026-12-05, after the audit of that day:
- A failed API call used to be logged and then reported as "No new entries. Up to date." with exit 0.
  Any failure to read the API now fails the step.
- A city whose tracked matters have stopped appearing is a failure, not "Up to date": Long Beach left
  Legistar in October 2023 and Fresno stopped filing under the types read here in 2024, and both were
  reported up to date every week since. No tracked matter introduced in STALE_DAYS fails the step.
- Fresno now files its legislation as 'Action Item' (and some 'Discussion Item') matters, an
  ordinance titled "BILL - (For Introduction) ..." or "***BILL B-33 ... (For Adoption)", a resolution
  "***RESOLUTION - ...". Its matters are chosen by those titles (`select` below).
- attachment_url is stored as the address that answers (Long Beach's API gives
  longbeach.legistar.com/Legislation.aspx<file>, which is 404; build_legistar_dataset._document_url).
- Publishing goes through publish_dataset.validate_and_publish_dataset with the check against the
  published table, and a failed publish fails the step.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date as Date, timedelta
from pathlib import Path

import pandas as pd
import requests

from build_legistar_dataset import _document_url, extract_text_status
from lib.document_text import jittered_sleep
from publish_dataset import load_published, validate_and_publish_dataset

SCRIPT_DIR = Path(__file__).resolve().parent
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints"
PDF_DELAY = 1.0
LEGISTAR_API = "https://webapi.legistar.com/v1"
HEADERS = {"User-Agent": "cat-pol-datasets (+https://github.com/chrissoria/cat-pol-datasets)"}
COLUMNS = ["date", "matter_id", "matter_file", "enactment_number", "doc_type", "title", "text", "attachment_url", "year"]
WINDOW_DAYS = 120  # matters introduced this many days back are read every run
STALE_DAYS = 120   # no tracked matter introduced in this many days: the source has gone quiet


def by_type(matter: dict) -> str | None:
    """'ordinance' or 'resolution' from the matter type, as Legistar cities that use those types file them."""
    kind = (matter.get("MatterTypeName") or "").lower()
    return kind if kind in ("ordinance", "resolution") else None


def fresno_kind(matter: dict) -> str | None:
    """Fresno's legislation, by its title (Fresno files nearly all of it as 'Action Item' since 2021).

    An ordinance is a bill until adopted: "BILL - (For Introduction) ...", "***BILL B-33 (Introduced
    ...) (For Adoption) ...", "Ordinance (for introduction) ...", or a hearing "to adopt Resolutions and
    Ordinance ...". A resolution says so: "***RESOLUTION - ...", "Actions pertaining to ...: 1. RESOLUTION".
    """
    kind = by_type(matter)
    if kind:
        return kind
    title = matter.get("MatterTitle") or ""
    if (re.search(r"\bBILL\b", title) or re.match(r"\W*(bill|ordinance)\b", title, re.I)
            or re.search(r"\b(adopt|introduc)\w*\b.{0,60}\bordinances?\b", title, re.I)):
        return "ordinance"
    if re.search(r"\bresolutions?\b", title, re.I):
        return "resolution"
    return None


LEGISTAR_CITIES = {
    "oak": {
        "name": "Oakland",
        "slug": "oakland",
        "repo": "chrissoria/oakland-ordinances",
        "cache": SCRIPT_DIR / ".oak_cache.parquet",
        "types": ["Ordinance"],
        "select": by_type,
    },
    # Long Beach left Legistar in October 2023 (its council is read from PrimeGov into ca-city-councils);
    # update_datasets.RETIRED keeps this step out of the weekly run. Kept so it can be run by hand.
    "lb": {
        "name": "Long Beach",
        "slug": "longbeach",
        "repo": "chrissoria/long-beach-ordinances",
        "cache": SCRIPT_DIR / ".lb_cache.parquet",
        "types": ["Ordinance", "Resolution"],
        "select": by_type,
    },
    "fre": {
        "name": "Fresno",
        "slug": "fresno",
        "repo": "chrissoria/fresno-ordinances",
        "cache": SCRIPT_DIR / ".fre_cache.parquet",
        "types": ["Ordinance", "Resolution", "Action Item", "Discussion Item"],
        "select": fresno_kind,
    },
}


class SourceError(RuntimeError):
    """The Legistar API did not answer, or refused."""


def api_get(path: str, params: dict | None = None, tries: int = 4) -> list | dict:
    """One Legistar API call, tried again on errors; SourceError when it cannot be had."""
    last = ""
    for attempt in range(tries):
        try:
            resp = requests.get(f"{LEGISTAR_API}/{path}", params=params, headers=HEADERS, timeout=60)
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {e}"
        else:
            if resp.status_code in (401, 403, 429):  # a refusal: asked nothing more this run (CLAUDE.md, hosts rule)
                raise SourceError(f"{path}: refused with HTTP {resp.status_code}")
            if resp.status_code == 200:
                return resp.json()
            last = f"HTTP {resp.status_code}"
        if attempt < tries - 1:
            time.sleep(10 * (attempt + 1))
    raise SourceError(f"{path}: {last}")


def fetch_window(city_slug: str, matter_type: str, since: Date) -> list[dict]:
    """Every matter of one type introduced since a day, all pages."""
    matters, skip = [], 0
    while True:
        page = api_get(f"{city_slug}/matters", {
            "$filter": f"MatterTypeName eq '{matter_type}' and MatterIntroDate ge datetime'{since.isoformat()}'",
            "$orderby": "MatterIntroDate desc,MatterId desc", "$top": 1000, "$skip": skip})
        matters.extend(page)
        if len(page) < 1000:
            return matters
        skip += 1000
        jittered_sleep(1.0)


def newest_intro(city_slug: str, types: list[str]) -> str:
    """The newest introduction date among the tracked types, for the message when a city has gone quiet."""
    dates = []
    for matter_type in types:
        page = api_get(f"{city_slug}/matters", {"$filter": f"MatterTypeName eq '{matter_type}'",
                                                "$orderby": "MatterIntroDate desc", "$top": 1})
        dates += [(m.get("MatterIntroDate") or "")[:10] for m in page]
    return max(dates, default="")


def pick_attachment(attachments: list[dict]) -> str:
    """The attachment that is the measure itself where one is named so, else the first PDF, else anything."""
    links = [(a.get("MatterAttachmentHyperlink") or "", (a.get("MatterAttachmentName") or "").lower()) for a in attachments]
    for url, name in links:
        if url.lower().endswith(".pdf") and re.search(r"ordinance|resolution|\bbill\b", name):
            return _document_url(url)
    for url, _ in links:
        if url.lower().endswith(".pdf"):
            return _document_url(url)
    for url, _ in links:
        if url:
            return _document_url(url)
    return ""


def blank(value) -> bool:
    """Empty, None or NaN (a NaN is truthy, and str() makes it 'nan')."""
    return value is None or (isinstance(value, float) and pd.isna(value)) or str(value).strip() == ""


def refused(status: str) -> None:
    """A document host that answers 401, 403 or 429 is asked nothing more this run."""
    if status.rsplit(":", 1)[-1] in ("401", "403", "429"):
        raise SourceError(f"document host refused: {status}")


def matter_row(matter: dict, doc_type: str) -> dict:
    date = (matter.get("MatterIntroDate") or "")[:10]
    return {"date": date, "matter_id": str(matter["MatterId"]), "matter_file": matter.get("MatterFile") or "",
            "enactment_number": matter.get("MatterEnactmentNumber") or "", "doc_type": doc_type,
            "title": matter.get("MatterTitle") or "", "text": "", "attachment_url": "",
            "year": int(date[:4]) if date[:4].isdigit() else 0}


def pull_legistar(cfg: dict, log: logging.Logger, dry_run: bool = False, today: Date | None = None) -> int:
    """Incremental update of one Legistar city's dataset. 0 when up to date or published, 1 on any failure."""
    tag = f"[{cfg['name']}]"
    today = today or Date.today()
    log.info("=" * 50)
    log.info(f"{tag} Starting update ({'DRY RUN' if dry_run else 'LIVE'})")

    existing_df = load_published(cfg["repo"], cfg["cache"], log)
    if existing_df.empty:
        fallback = CHECKPOINT_DIR / f"{cfg['slug']}_final_dataset.parquet"
        if not fallback.exists():
            log.error(f"{tag} No existing dataset. Run build_legistar_dataset.py {cfg['slug']} first.")
            return 1
        existing_df = pd.read_parquet(fallback)
        log.info(f"{tag} Loaded {len(existing_df)} rows from build checkpoint")
    existing_df["matter_id"] = existing_df["matter_id"].astype(str)
    held = set(existing_df["matter_id"])
    log.info(f"{tag} Existing: {len(existing_df)} rows")

    since = today - timedelta(days=WINDOW_DAYS)
    selected: dict[str, tuple[dict, str]] = {}
    try:
        for matter_type in cfg["types"]:
            matters = fetch_window(cfg["slug"], matter_type, since)
            chosen = [(m, cfg["select"](m)) for m in matters]
            chosen = [(m, kind) for m, kind in chosen if kind]
            log.info(f"{tag}   {matter_type}: {len(matters)} introduced since {since}, {len(chosen)} taken")
            for m, kind in chosen:
                selected[str(m["MatterId"])] = (m, kind)
            jittered_sleep(1.0)
        newest = max(((m.get("MatterIntroDate") or "")[:10] for m, _ in selected.values()), default="")
        if not newest or newest < (today - timedelta(days=STALE_DAYS)).isoformat():
            newest = newest or newest_intro(cfg["slug"], cfg["types"])
            log.error(f"{tag} Source quiet: no {'/'.join(cfg['types'])} matter taken since {newest or 'ever'}")
            return 1
    except SourceError as e:
        log.error(f"{tag} Legistar API failed: {e}")
        return 1

    new_rows = [matter_row(m, kind) for mid, (m, kind) in selected.items() if mid not in held]
    # Held rows of the window with no text or no enactment number are read again.
    text_empty = existing_df["text"].fillna("").str.len() == 0
    number_empty = existing_df["enactment_number"].fillna("").astype(str).str.len() == 0
    revisit = existing_df[existing_df["matter_id"].isin(selected) & (text_empty | number_empty)]
    statuses: dict[str, int] = {}
    session = requests.Session()
    try:
        for row in new_rows:
            row["attachment_url"] = pick_attachment(api_get(f"{cfg['slug']}/matters/{row['matter_id']}/attachments"))
            jittered_sleep(0.3)
            if row["attachment_url"]:
                row["text"], status = extract_text_status(row["attachment_url"], session)
                statuses[status] = statuses.get(status, 0) + 1
                refused(status)
                jittered_sleep(PDF_DELAY)
        changed = 0
        for idx, row in revisit.iterrows():
            matter = selected[row["matter_id"]][0]
            number = matter.get("MatterEnactmentNumber") or ""
            if number and blank(row["enactment_number"]):
                existing_df.at[idx, "enactment_number"] = number
                changed += 1
            if blank(row["text"]):
                url = pick_attachment(api_get(f"{cfg['slug']}/matters/{row['matter_id']}/attachments"))
                jittered_sleep(0.3)
                if url:
                    text, status = extract_text_status(url, session)
                    statuses[status] = statuses.get(status, 0) + 1
                    refused(status)
                    jittered_sleep(PDF_DELAY)
                    if text:
                        existing_df.at[idx, "text"] = text
                        existing_df.at[idx, "attachment_url"] = url
                        changed += 1
    except SourceError as e:
        log.error(f"{tag} Legistar API failed: {e}")
        return 1

    log.info(f"{tag} {len(new_rows)} new, {changed} of {len(revisit)} held rows of the window filled in; "
             f"documents: {statuses or 'none read'}")
    if not new_rows and not changed:
        log.info(f"{tag} Up to date (newest matter taken {newest}).")
        return 0

    new_df = pd.DataFrame(new_rows, columns=COLUMNS)
    if dry_run:
        for _, row in new_df.iterrows():
            log.info(f"  {row['date']} | {row['matter_file']} | {row['doc_type']} | {row['title'][:60]}")
        return 0

    updated = pd.concat([new_df, existing_df], ignore_index=True)
    updated = updated.drop_duplicates(subset=["matter_id"], keep="first")
    updated = updated.sort_values("date", ascending=False).reset_index(drop=True)
    rc = validate_and_publish_dataset(updated, cfg["repo"], cfg["cache"], log, key_columns=["matter_id"],
                                      required_columns=COLUMNS, previous_df=existing_df, min_row_ratio=0.98,
                                      check_published=True)
    if rc == 0:
        log.info(f"{tag} Done. {len(updated)} total rows (+{len(new_df)} new)")
    return rc


def pull_legistar_city(city_key: str, log: logging.Logger, dry_run: bool = False) -> int:
    """Generic incremental update for any Legistar city in LEGISTAR_CITIES."""
    return pull_legistar(LEGISTAR_CITIES[city_key], log, dry_run=dry_run)
