from __future__ import annotations

import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

# A push may not publish a table with fewer rows than this share of the rows published (see push_hf_dataset).
MIN_ROW_RATIO = 0.98


def get_hf_token() -> str | None:
    """Return the Hugging Face repo token used for dataset reads and writes."""
    return os.getenv("CATLLM_HUGGINGFACE_TOKEN") or os.getenv("HUGGINGFACE_TOKEN")


def get_hf_api_key() -> str | None:
    """Return the Hugging Face-compatible API key used by enrichment jobs."""
    return os.getenv("HUGGINGFACE_API_KEY") or os.getenv("HF_API_KEY") or get_hf_token()


def missing_on_hub(error: BaseException) -> bool:
    """Whether a download failed because the repository has no such file, and not because the Hub did not answer.

    hf_hub_download raises LocalEntryNotFoundError, which is a kind of EntryNotFoundError, when it could not ask the Hub
    at all (a timeout, a 5xx, no network) and has no copy cached. That is no answer that the file is absent, and taking it
    for one is how a transient error became an emptier table published over the real one (2026-12-05).
    """
    from huggingface_hub.utils import EntryNotFoundError, LocalEntryNotFoundError
    return isinstance(error, EntryNotFoundError) and not isinstance(error, LocalEntryNotFoundError)


def download_published(repo_id: str, filename: str, token: str | None = None, repo_type: str = "dataset",
                       tries: int = 3, wait: float = 10.0) -> str | None:
    """The local path of a file as published now, or None only if the repository has no such file.

    Any other failure (a timeout, a 429, a 5xx, no network) is tried again and then raised: a caller that read it as
    "nothing published" would publish an emptier table over the real one. Found 2026-12-05: the counties table of
    ca-county-boards (one row) and San Diego County's item texts (about 5,900) were each one failed download from that.
    `force_download` because on a failed HEAD request hf_hub_download quietly returns an older copy from its cache.
    """
    from huggingface_hub import hf_hub_download
    from huggingface_hub.utils import RepositoryNotFoundError, RevisionNotFoundError
    for attempt in range(tries):
        try:
            return hf_hub_download(repo_id, filename, repo_type=repo_type, token=token, force_download=True)
        except Exception as e:
            cause = e.__cause__ or e  # with force_download, a failed HEAD request comes wrapped in a ValueError
            if missing_on_hub(e) or missing_on_hub(cause):
                return None
            # A repository not found (or not readable with this token) will not be found on a second asking.
            if attempt == tries - 1 or isinstance(cause, (RepositoryNotFoundError, RevisionNotFoundError)):
                raise
            time.sleep(wait * (attempt + 1))


def load_hf_dataset(repo_id: str, cache_path: Path, log: logging.Logger) -> pd.DataFrame:
    """Load dataset from Hugging Face with local caching."""
    try:
        from datasets import load_dataset
    except ImportError:
        log.error("datasets package not installed: pip install datasets")
        sys.exit(1)

    if cache_path.exists():
        log.info(f"Loading from cache: {cache_path}")
        return pd.read_parquet(cache_path)

    log.info(f"Downloading from HuggingFace: {repo_id}")
    try:
        ds = load_dataset(repo_id, split="train")
        df = ds.to_pandas()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(cache_path, index=False)
        log.info(f"Cached {len(df)} rows")
        return df
    except Exception as e:
        log.error(f"Failed to load {repo_id}: {e}")
        return pd.DataFrame()


def published_rows(repo_id: str, token: str | None) -> int | None:
    """How many rows the dataset's train split has as published, from the counts push_to_hub writes into its card.
    None if the repository does not exist yet or its card gives no count."""
    from huggingface_hub import HfApi
    from huggingface_hub.utils import RepositoryNotFoundError
    for attempt in range(2):
        try:
            info = HfApi(token=token).dataset_info(repo_id)
            break
        except RepositoryNotFoundError:
            return None
        except Exception:
            if attempt == 1:
                raise
            time.sleep(10)
    card = info.card_data.to_dict() if info.card_data else {}
    configs = card.get("dataset_info") or []
    for config in [configs] if isinstance(configs, dict) else configs:
        if (config.get("config_name") or "default") != "default":
            continue
        for split in config.get("splits") or []:
            if split.get("name") == "train" and split.get("num_examples") is not None:
                return int(split["num_examples"])
    return None


def push_landed(repo_id: str, message: str, token: str | None, log: logging.Logger, tries: int = 6,
                wait: float = 15.0) -> bool:
    """Whether a commit with exactly this message is on the dataset's main branch. A push whose commit call timed out
    may have landed all the same, a little after the error."""
    from huggingface_hub import HfApi
    api = HfApi(token=token)
    for attempt in range(tries):
        try:
            if any(commit.title == message for commit in api.list_repo_commits(repo_id, repo_type="dataset")[:20]):
                return True
        except Exception as e:
            log.warning(f"Could not list the commits of {repo_id}: {type(e).__name__}: {e}")
        if attempt < tries - 1:
            time.sleep(wait)
    return False


def push_hf_dataset(df: pd.DataFrame, repo_id: str, cache_path: Path, log: logging.Logger,
                    min_ratio: float = MIN_ROW_RATIO) -> bool:
    """Push dataset to Hugging Face and update the local cache. Returns True; raises if the table was not published.

    Changed 2026-12-05, after the audit of that day:
    - With no token (or no `datasets`) it used to log an error and return, and every caller then reported success for a
      push that never happened. It raises now.
    - A push_to_hub whose commit call timed out after the commit had landed (Truth Social, 2026-12-05 14:33 PT: a
      ReadTimeout 10 seconds after the POST, the commit on the Hub) failed the run and left the local cache 14 posts
      behind, so the next run took those posts for new. Each push now has a commit message of its own, and after an
      error the Hub is asked whether that commit is there: if it is, the push counts and the cache is written.
    - It refuses a table with fewer than `min_ratio` of the rows published (as the card push_to_hub writes counts them):
      a puller that started from an empty or stale table would otherwise publish it over the whole dataset. Pass
      min_ratio=0 for a deliberate cut.
    Not done: a parent commit for the push. push_to_hub (datasets 4.x) takes none; it reads the head itself just before
    committing and retries on 412, and the callers do not know which revision their table was read from.
    """
    try:
        from datasets import Dataset
    except ImportError as e:
        raise RuntimeError("datasets is not installed: pip install datasets") from e

    token = get_hf_token()
    if not token:
        raise RuntimeError("No HuggingFace token. Set CATLLM_HUGGINGFACE_TOKEN or HUGGINGFACE_TOKEN in .env")

    if min_ratio:
        before = published_rows(repo_id, token)
        if before and len(df) < before * min_ratio:
            raise RuntimeError(f"{repo_id}: {len(df)} rows where {before} are published; not pushing")

    message = f"Upload dataset ({len(df)} rows, {datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ})"
    ds = Dataset.from_pandas(df)
    try:
        ds.push_to_hub(repo_id, token=token, private=False, commit_message=message)
    except Exception as e:
        if not push_landed(repo_id, message, token, log):
            raise
        log.warning(f"push_to_hub raised {type(e).__name__} after its commit had landed on {repo_id}: counted as pushed")
    log.info(f"Pushed {len(df)} rows to https://huggingface.co/datasets/{repo_id}")

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(cache_path, index=False)
    return True
