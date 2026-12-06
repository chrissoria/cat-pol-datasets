#!/usr/bin/env python3
"""Pull and normalize Trump Truth Social posts without enrichment or publishing."""

from __future__ import annotations

import argparse
import logging
import re
from html import unescape
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup

from enrich_truthsocial_media import eastern_date
from lib.hf_utils import load_hf_dataset
from lib.logging_utils import setup_logging

SCRIPT_DIR = Path(__file__).resolve().parent
LOG_DIR = SCRIPT_DIR / "logs"
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints" / "truthsocial"
TS_REPO = "chrissoria/trump-truth-social"
TS_CACHE = SCRIPT_DIR / ".ts_cache.parquet"
TS_ARCHIVE_URL = "https://ix.cnn.io/data/truth-social/truth_archive.json"

# Moments in New York time. A term starts and ends at noon on January 20 (20th Amendment). President-elect starts the
# day after election day: the race was called in the early hours of that day, and no post falls between midnight
# and the call (2024: none from 22:00 ET on Nov 5 to midday Nov 6). Both were decided on the UTC date before
# 2026-12-05, which made 29 election-day posts president-elect and one inauguration-morning post president.
_TRUMP_TERMS = [
    ("2017-01-20 12:00", "2021-01-20 12:00"),
    ("2025-01-20 12:00", None),
]

_TRUMP_ELECT_TERMS = [
    ("2016-11-09 00:00", "2017-01-20 12:00"),
    ("2024-11-06 00:00", "2025-01-20 12:00"),
]

_ET = "America/New_York"
_URL = re.compile(r"https?://(?:(?!https?://)[!-~])+")  # printable ASCII, up to the next URL glued onto it
_TS_STATUS = re.compile(r"^(https?://truthsocial\.com/.*?/statuses/\d{1,18})")
_TRAILING = ".,;:!?)]}'\"*"


def _moment(value) -> pd.Timestamp | None:
    """A post's time as a New York timestamp; a bare date is taken as midnight in New York."""
    if value is None or (isinstance(value, float) and pd.isna(value)) or not str(value).strip():
        return None
    try:
        ts = pd.Timestamp(value)
    except (ValueError, TypeError):
        return None
    return ts.tz_localize(_ET) if ts.tzinfo is None else ts.tz_convert(_ET)


def _within(value, spans) -> bool:
    ts = _moment(value)
    if ts is None:
        return False
    for start, end in spans:
        if ts >= pd.Timestamp(start, tz=_ET) and (end is None or ts < pd.Timestamp(end, tz=_ET)):
            return True
    return False


def is_president(value) -> bool:
    """True if the post's time (ISO timestamp, UTC "Z" or with an offset) falls within a Trump presidential term."""
    return _within(value, _TRUMP_TERMS)


def is_president_elect(value) -> bool:
    """True if the post's time falls within a Trump president-elect period."""
    return _within(value, _TRUMP_ELECT_TERMS)


def post_links(text: str) -> str:
    """The URLs in a post's text, "; "-separated, in order, once each. The archive's `content` is plain text, not
    HTML, so the `<a href>` parse this replaced found nothing: `links` was empty in all 38,295 rows while 13,546
    posts carry a URL (audit 2026-12-05). A Truth Social status link with text glued onto its id is cut at the id."""
    links = []
    for found in _URL.finditer(str(text or "")):
        url = found.group(0).rstrip(_TRAILING)
        status = _TS_STATUS.match(url)
        url = status.group(1) if status else url
        if len(url) > len("https://") + 3 and url not in links:
            links.append(url)
    return "; ".join(links)


def html_to_text(html: str) -> str:
    """Convert stored post HTML into plain text."""
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return unescape(soup.get_text()).strip()


def pull_truthsocial_dataset(
    log: logging.Logger,
    repo_id: str = TS_REPO,
    cache_path: Path = TS_CACHE,
    archive_url: str = TS_ARCHIVE_URL,
    checkpoint_path: Path = CHECKPOINT_DIR / "trump_truths.parquet",
    dry_run: bool = False,
) -> tuple[int, pd.DataFrame, pd.DataFrame]:
    """Fetch the Truth Social archive, normalize rows, and merge with existing data."""
    tag = "[TruthSocial]"
    log.info("=" * 50)
    log.info(f"{tag} Starting pull ({'DRY RUN' if dry_run else 'LIVE'})")

    existing_df = load_hf_dataset(repo_id, cache_path, log)
    if existing_df.empty and checkpoint_path.exists():
        existing_df = pd.read_parquet(checkpoint_path)
        log.info(f"{tag} Loaded {len(existing_df)} posts from local checkpoint")

    existing_ids = set()
    if not existing_df.empty:
        existing_ids = set(existing_df["post_id"].astype(str).tolist())
    log.info(f"{tag} Existing: {len(existing_ids)} posts")

    log.info(f"{tag} Fetching archive from CNN...")
    try:
        resp = requests.get(archive_url, timeout=60)
        resp.raise_for_status()
        data = resp.json()
    except Exception as e:
        log.error(f"{tag} Failed to fetch archive: {e}")
        return 1, existing_df, pd.DataFrame()

    log.info(f"{tag} Archive contains {len(data)} posts")

    new_rows: list[dict] = []
    for post in data:
        pid = str(post.get("id", ""))
        if pid in existing_ids:
            continue

        content_html = post.get("content", "")
        media = post.get("media", [])
        media_urls = [
            item.get("url", "") if isinstance(item, dict) else str(item)
            for item in media
            if item
        ]
        created = post.get("created_at", "")

        text = html_to_text(content_html)
        new_rows.append({
            "date": eastern_date(pd.Series([created])).iloc[0] if created else "",
            "datetime": created,
            "text": text,
            "content_html": content_html,
            "url": post.get("url", ""),
            "post_id": pid,
            "replies_count": post.get("replies_count", 0),
            "reblogs_count": post.get("reblogs_count", 0),
            "favourites_count": post.get("favourites_count", 0),
            "media_urls": "; ".join(media_urls) if media_urls else "",
            "links": post_links(text),
            "has_media": len(media_urls) > 0,
            "is_president": is_president(created),
            "is_president_elect": is_president_elect(created),
            "day_of_week": _moment(created).day_name() if _moment(created) is not None else "",
            "time": created[11:19] if created and len(created) >= 19 else "",
        })

    new_df = pd.DataFrame(new_rows) if new_rows else pd.DataFrame()
    log.info(f"{tag} Found {len(new_df)} new posts")

    if dry_run:
        if not new_df.empty:
            for _, row in new_df.head(10).iterrows():
                log.info(f"  {row['date']} | {row['text'][:60]}")
        else:
            log.info(f"{tag} No new posts. Up to date.")
        return 0, existing_df, new_df

    if not existing_df.empty:
        archive_map = {str(post["id"]): post for post in data}
        for idx, row in existing_df.iterrows():
            pid = str(row["post_id"])
            if pid in archive_map:
                post = archive_map[pid]
                existing_df.at[idx, "replies_count"] = post.get("replies_count", 0)
                existing_df.at[idx, "reblogs_count"] = post.get("reblogs_count", 0)
                existing_df.at[idx, "favourites_count"] = post.get("favourites_count", 0)
                media = post.get("media", [])
                urls = [
                    item.get("url", "") if isinstance(item, dict) else str(item)
                    for item in media
                    if item
                ]
                existing_df.at[idx, "media_urls"] = "; ".join(urls) if urls else ""
                existing_df.at[idx, "has_media"] = len(urls) > 0

    updated = pd.concat([new_df, existing_df], ignore_index=True) if not new_df.empty else existing_df.copy()
    updated = updated.drop_duplicates(subset=["post_id"], keep="first")
    updated = updated.sort_values("datetime", ascending=False).reset_index(drop=True)
    # Recomputed for every row, so rows written before 2026-12-05 are corrected too. `date` and `day_of_week` are
    # the New York day (they were the UTC day, wrong for 20.7% of posts); `time` stays the UTC time it always was.
    updated["date"] = eastern_date(updated["datetime"]).fillna(updated["date"])
    updated["day_of_week"] = pd.to_datetime(updated["date"], errors="coerce").dt.day_name()
    updated["is_president"] = updated["datetime"].apply(is_president)
    updated["is_president_elect"] = updated["datetime"].apply(is_president_elect)
    updated["time"] = pd.to_datetime(updated["datetime"], errors="coerce").dt.strftime("%H:%M:%S").fillna("")
    updated["links"] = updated["text"].map(post_links)

    checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
    updated.to_parquet(checkpoint_path, index=False)
    log.info(f"{tag} Saved normalized checkpoint: {checkpoint_path}")
    return 0, updated, new_df


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull and normalize Truth Social posts")
    parser.add_argument("--dry-run", action="store_true", help="Fetch and inspect without writing checkpoint")
    args = parser.parse_args()

    log = setup_logging(LOG_DIR, logger_name="truthsocial_pull")
    rc, _, _ = pull_truthsocial_dataset(log, dry_run=args.dry_run)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
