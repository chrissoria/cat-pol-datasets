#!/usr/bin/env python3
"""Validate and publish a parquet dataset to Hugging Face."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

from lib.hf_utils import get_hf_token, push_hf_dataset
from lib.logging_utils import setup_logging
from lib.validation import (
    validate_required_columns,
    validate_row_count_change,
    validate_unique_key,
)

SCRIPT_DIR = Path(__file__).resolve().parent
LOG_DIR = SCRIPT_DIR / "logs"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Validate and publish a parquet dataset")
    parser.add_argument("--input-parquet", type=Path, required=True, help="Dataset parquet to publish")
    parser.add_argument("--repo", required=True, help="Hugging Face dataset repo id")
    parser.add_argument("--cache-path", type=Path, required=True, help="Local cache parquet to update after publish")
    parser.add_argument(
        "--key-column",
        dest="key_columns",
        action="append",
        default=[],
        help="Column that must be unique. Repeat for composite keys.",
    )
    parser.add_argument(
        "--required-column",
        dest="required_columns",
        action="append",
        default=[],
        help="Column that must exist. Repeat as needed.",
    )
    parser.add_argument(
        "--previous-parquet",
        type=Path,
        help="Optional previous dataset parquet for row-count regression validation",
    )
    parser.add_argument(
        "--min-row-ratio",
        type=float,
        default=0.5,
        help="Minimum allowed current/previous row ratio when --previous-parquet is provided",
    )
    parser.add_argument(
        "--check-published",
        action="store_true",
        help="Refuse unless the table keeps every published column and at least 98%% of the published rows",
    )
    parser.add_argument("--dry-run", action="store_true", help="Run validation only, skip publish")
    return parser.parse_args()


def published_table(repo: str) -> tuple[int, list[str]]:
    """Rows and columns of the table published on Hugging Face, read from the parquet footers only.

    Returns (0, []) when the repository holds no parquet file. Raises when it cannot be read: a
    publisher that cannot see what is there must not overwrite it.
    """
    import pyarrow.parquet as pq
    from huggingface_hub import HfApi, HfFileSystem

    token = get_hf_token()
    files = [f for f in HfApi(token=token).list_repo_files(repo, repo_type="dataset")
             if f.endswith(".parquet") and "train" in f.rsplit("/", 1)[-1]]
    fs = HfFileSystem(token=token)
    rows, columns = 0, []
    for name in sorted(files):
        with fs.open(f"datasets/{repo}/{name}", "rb") as handle:
            meta = pq.ParquetFile(handle).metadata
        rows += meta.num_rows
        columns = columns or list(meta.schema.to_arrow_schema().names)
    return rows, columns


def load_published(repo: str, cache_path: Path, log) -> pd.DataFrame:
    """The published table, from the local cache only while no commit to the repository is newer than it.

    lib.hf_utils.load_hf_dataset returns the cache whenever one exists, however old. Found 2026-12-05:
    a table repaired and published from elsewhere would be overwritten by the next weekly run from
    the old cache (same columns, about the same rows, so no guard would object). The cache is written
    right after each push, so a commit newer than the cache means someone else published.
    Returns an empty frame when neither the cache nor the published table can be read.
    """
    from datetime import datetime, timezone

    published_at = None
    try:
        from huggingface_hub import HfApi
        published_at = HfApi(token=get_hf_token()).dataset_info(repo).last_modified
    except Exception as e:
        log.warning(f"{repo}: could not ask when it was last published ({type(e).__name__}: {e})")
    if cache_path.exists():
        cached_at = datetime.fromtimestamp(cache_path.stat().st_mtime, tz=timezone.utc)
        if published_at is None or published_at <= cached_at:
            log.info(f"Loading from cache: {cache_path}")
            return pd.read_parquet(cache_path)
        log.warning(f"{repo} was published {published_at:%Y-%m-%d %H:%M} UTC, after the cache was written "
                    f"({cached_at:%Y-%m-%d %H:%M}); reading the published table")
    try:
        from huggingface_hub import HfApi, HfFileSystem
        token = get_hf_token()
        files = sorted(f for f in HfApi(token=token).list_repo_files(repo, repo_type="dataset")
                       if f.endswith(".parquet") and "train" in f.rsplit("/", 1)[-1])
        fs = HfFileSystem(token=token)
        frames = []
        for name in files:
            with fs.open(f"datasets/{repo}/{name}", "rb") as handle:
                frames.append(pd.read_parquet(handle))
        df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    except Exception as e:
        log.error(f"{repo}: published table not read ({type(e).__name__}: {e})")
        return pd.read_parquet(cache_path) if cache_path.exists() else pd.DataFrame()
    if not df.empty:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(cache_path, index=False)
        log.info(f"Read {len(df)} published rows of {repo} into {cache_path.name}")
    return df


def check_against_published(df: pd.DataFrame, repo: str, log, min_ratio: float = 0.98) -> bool:
    """False when df would drop published columns or more than (1 - min_ratio) of the published rows.

    Found 2026-12-05: the local caches the weekly job starts from are not always the table on Hugging
    Face (Clovis's and Newport Beach's were April's 127- and 66-row code-section tables, while the
    published tables are 2,343 and 2,719 ordinance rows in another schema). Comparing with the cache
    could never catch that, so the comparison is with what is published.
    """
    try:
        rows, columns = published_table(repo)
    except Exception as e:
        log.error(f"Published table of {repo} could not be read ({type(e).__name__}: {e}); not publishing")
        return False
    if not rows:
        return True
    missing = [c for c in columns if c not in df.columns]
    if missing:
        log.error(f"{repo}: the new table lacks published columns {missing}; not publishing")
        return False
    if len(df) < rows * min_ratio:
        log.error(f"{repo}: the new table has {len(df)} rows against {rows} published; not publishing")
        return False
    return True


def validate_and_publish_dataset(
    df: pd.DataFrame,
    repo: str,
    cache_path: Path,
    log,
    key_columns: list[str] | None = None,
    required_columns: list[str] | None = None,
    previous_df: pd.DataFrame | None = None,
    min_row_ratio: float = 0.5,
    dry_run: bool = False,
    check_published: bool = False,
    min_published_ratio: float = 0.98,
) -> int:
    """Validate an in-memory dataset and publish it if checks pass. 0 only when it was published (or dry run)."""
    key_columns = key_columns or []
    required_columns = required_columns or []

    missing_columns = validate_required_columns(df, required_columns)
    if missing_columns:
        log.error(f"Missing required columns: {', '.join(missing_columns)}")
        return 1

    if key_columns:
        duplicate_count = validate_unique_key(df, key_columns)
        if duplicate_count:
            log.error(
                f"Duplicate rows found for key columns {key_columns}: {duplicate_count}"
            )
            return 1

    if previous_df is not None:
        if not validate_row_count_change(previous_df, df, min_ratio=min_row_ratio):
            log.error(
                f"Row-count validation failed: current={len(df)} previous={len(previous_df)} "
                f"min_ratio={min_row_ratio}"
            )
            return 1

    if check_published and not check_against_published(df, repo, log, min_published_ratio):
        return 1

    if dry_run:
        log.info("Dry run: validation passed, skipping publish")
        return 0

    # This used to return 0 whatever the push did (found 2026-12-05). push_hf_dataset now raises when the
    # table was not published (no token, a failed push, under 98% of the published rows): a failed step.
    try:
        push_hf_dataset(df, repo, cache_path, log)
    except Exception as e:
        log.error(f"Publishing {repo} failed: {type(e).__name__}: {e}")
        return 1
    return 0


def main() -> int:
    args = parse_args()
    from dotenv import load_dotenv
    load_dotenv(SCRIPT_DIR.parent / ".env")  # run by hand, nothing else has loaded the token (update_datasets.py does)
    log = setup_logging(LOG_DIR, logger_name="dataset_publish")

    if not args.input_parquet.exists():
        log.error(f"Input parquet not found: {args.input_parquet}")
        return 1

    df = pd.read_parquet(args.input_parquet)
    log.info(f"Loaded {len(df)} rows from {args.input_parquet}")

    previous_df = None
    if args.previous_parquet:
        if not args.previous_parquet.exists():
            log.error(f"Previous parquet not found: {args.previous_parquet}")
            return 1
        previous_df = pd.read_parquet(args.previous_parquet)

    return validate_and_publish_dataset(
        df=df,
        repo=args.repo,
        cache_path=args.cache_path,
        log=log,
        key_columns=args.key_columns,
        required_columns=args.required_columns,
        previous_df=previous_df,
        min_row_ratio=args.min_row_ratio,
        dry_run=args.dry_run,
        check_published=args.check_published,
    )


if __name__ == "__main__":
    sys.exit(main())
