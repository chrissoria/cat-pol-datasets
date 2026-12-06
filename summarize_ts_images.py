#!/usr/bin/env python3
"""Summarize Trump Truth Social images using alt-text format.

Processes posts with images since 2024-11-05 (president-elect onwards) whose
`image_alt_text` is still empty, and merges the summaries back into the dataset.
A description already written is never replaced.

Uses checkpointing to resume if interrupted. The daily job describes new images
itself (enrich_truthsocial_media.describe_images); this is the one-off backfill.
Its model runs on the Hugging Face inference key, which has been refused since
about 2026-04-01 (lib/labeler.py): the first batch with nothing described stops it.

Usage:
    python scripts/summarize_ts_images.py                # Run up to --max images
    python scripts/summarize_ts_images.py --batch-size 50 # Custom batch size
    python scripts/summarize_ts_images.py --dry-run       # Preview without running
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = Path(__file__).parent
CHECKPOINT_PATH = SCRIPTS_DIR / "checkpoints" / "ts_image_alt_text.parquet"

load_dotenv(PROJECT_ROOT / ".env", override=True)

# Ensure fresh imports
for mod in list(sys.modules):
    if "cat_stack" in mod or "cat_pol" in mod:
        del sys.modules[mod]

import cat_pol as pol

from enrich_truthsocial_media import FAILED_DESCRIPTION, REFUSAL, first_image_url

TS_CACHE = SCRIPTS_DIR / ".ts_cache.parquet"
HF_KEY = os.getenv("HUGGINGFACE_API_KEY")
MODEL = "qwen/qwen2.5-vl-72b-instruct:novita"


def usable(text) -> bool:
    """A real description: not empty and not the model's failure text about a temp file path (audit 2026-12-05)."""
    return isinstance(text, str) and bool(text.strip()) and not FAILED_DESCRIPTION.search(text)


def load_checkpoint() -> dict:
    """Load existing checkpoint as {post_id: alt_text}. An empty or failed description is not done: it was stored
    as done before 2026-12-05, so a failed image was never asked again."""
    if CHECKPOINT_PATH.exists():
        df = pd.read_parquet(CHECKPOINT_PATH)
        return {pid: txt for pid, txt in zip(df["post_id"].astype(str), df["image_alt_text"]) if usable(txt)}
    return {}


def save_checkpoint(results: dict):
    """Save checkpoint as parquet."""
    CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
    df = pd.DataFrame([
        {"post_id": pid, "image_alt_text": txt}
        for pid, txt in results.items()
    ])
    df.to_parquet(CHECKPOINT_PATH, index=False)


def summarize_batch(urls: list[str], batch_num: int, total_batches: int) -> tuple[list[str], list[str]]:
    """Summarize a batch of image URLs. Returns the alt-text strings ("" where none) and any refusal messages."""
    print(f"\n[Batch {batch_num}/{total_batches}] Summarizing {len(urls)} images...")

    result = pol.summarize(
        input_data=urls,
        format="alt-text",
        tone=None,
        user_model=MODEL,
        model_source="huggingface",
        api_key=HF_KEY,
        description="Images posted by Donald Trump on Truth Social",
        thinking_budget=0,
        max_retries=2,
        batch_retries=0,
    )
    errors = result["error_message"].fillna("").astype(str) if "error_message" in result.columns else []
    refusals = [e for e in errors if REFUSAL.search(e)]
    if len(result) != len(urls):
        # cat_pol drops an image it could not download, so the replies would not line up with the posts.
        print(f"  -> {len(result)} replies for {len(urls)} images; none kept")
        return [""] * len(urls), refusals

    summaries = []
    for _, row in result.iterrows():
        s = row.get("summary", "")
        summaries.append(s if row.get("processing_status") == "success" and usable(s) else "")

    success = sum(1 for s in summaries if s)
    print(f"  -> {success}/{len(urls)} succeeded")
    return summaries, refusals


def main():
    parser = argparse.ArgumentParser(description="Summarize Trump Truth Social images")
    parser.add_argument("--batch-size", type=int, default=25, help="Images per batch (default 25)")
    parser.add_argument("--max", type=int, default=300, help="Images asked for this run, newest first (default 300)")
    parser.add_argument("--dry-run", action="store_true", help="Preview without running")
    args = parser.parse_args()

    if not HF_KEY:
        print("Error: HUGGINGFACE_API_KEY not found in .env")
        sys.exit(1)

    # Load dataset
    df = pd.read_parquet(TS_CACHE)
    if "image_alt_text" not in df.columns:
        df["image_alt_text"] = ""
    # Every attachment is checked for video (.mp4, .qt, ...), not only the end of the joined string, and a post that
    # already has a description is left alone.
    since_elect = df[
        (pd.to_datetime(df["datetime"], errors="coerce", utc=True) >= pd.Timestamp("2024-11-05", tz="UTC")) &
        (df["media_urls"].fillna("").map(first_image_url).str.len() > 0) &
        (df["image_alt_text"].fillna("").str.len() == 0)
    ].copy()
    print(f"Total images to process: {len(since_elect)}")

    # Load checkpoint
    completed = load_checkpoint()
    print(f"Already completed: {len(completed)}")

    # Filter to remaining, newest first, at most --max
    remaining = since_elect[~since_elect["post_id"].astype(str).isin(completed)]
    remaining = remaining.sort_values("datetime", ascending=False).head(args.max)
    print(f"Remaining this run: {len(remaining)}")

    if args.dry_run:
        print("\n[DRY RUN] Would process these URLs:")
        for _, row in remaining.head(5).iterrows():
            print(f"  {row['date']} | {first_image_url(row['media_urls'])[:80]}...")
        return

    if remaining.empty:
        print("All images already processed!")
    else:
        urls_list = [first_image_url(u) for u in remaining["media_urls"].tolist()]
        post_ids = remaining["post_id"].astype(str).tolist()
        total_batches = (len(urls_list) + args.batch_size - 1) // args.batch_size

        for batch_idx in range(total_batches):
            start = batch_idx * args.batch_size
            end = min(start + args.batch_size, len(urls_list))
            batch_urls = urls_list[start:end]
            batch_ids = post_ids[start:end]

            summaries, refusals = summarize_batch(batch_urls, batch_idx + 1, total_batches)

            # Update checkpoint
            for pid, summary in zip(batch_ids, summaries):
                if summary:
                    completed[pid] = summary
            save_checkpoint(completed)
            print(f"  Checkpoint saved ({len(completed)} total)")
            if refusals or not any(summaries):
                # A dead key or a usage limit: every later batch would fail the same way (audit 2026-12-05).
                print(f"Stopping: {refusals[0][:200] if refusals else 'nothing in the batch was described'}")
                break

    # Merge into dataset: only rows still without a description
    print(f"\nMerging {len(completed)} alt-text descriptions into dataset...")
    empty = df["image_alt_text"].fillna("").str.len() == 0
    found = df["post_id"].astype(str).map(completed)
    df.loc[empty & found.notna(), "image_alt_text"] = found[empty & found.notna()]

    # Update cache and push
    df.to_parquet(TS_CACHE, index=False)
    print(f"Updated local cache: {TS_CACHE}")

    # update_datasets never defined push_hf_dataset, so this import failed after every backfill (audit 2026-12-05).
    from lib.hf_utils import push_hf_dataset
    from lib.logging_utils import setup_logging
    from pull_truthsocial import TS_REPO
    log = setup_logging(SCRIPTS_DIR / "logs", logger_name="ts_images")
    push_hf_dataset(df, TS_REPO, TS_CACHE, log)
    print("Done! Dataset updated with image_alt_text column.")


if __name__ == "__main__":
    main()
