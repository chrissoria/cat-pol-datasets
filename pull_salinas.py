#!/usr/bin/env python3
"""Weekly pull of Salinas ordinances and resolutions from Legistar.

Changed 2026-12-05: this was a copy of the Legistar puller that skipped any failed API call with
`except Exception: continue` and returned 0, so an outage read as "nothing new". It now runs the shared
puller (pull_legistar_city.pull_legistar): failures and a source gone quiet fail the step, the held
rows of the last 120 days without text or enactment number are read again, and publishing is checked
against the published table. The dataset's classification columns are kept (new rows have them empty
until classify_ordinances.py runs).
"""
from __future__ import annotations

import logging
from pathlib import Path

from pull_legistar_city import by_type, pull_legistar

SCRIPT_DIR = Path(__file__).resolve().parent
SAL_REPO = "chrissoria/salinas-ordinances"
SAL_CACHE = SCRIPT_DIR / ".sal_cache.parquet"
SALINAS = {
    "name": "Salinas",
    "slug": "salinas",
    "repo": SAL_REPO,
    "cache": SAL_CACHE,
    "types": ["Ordinance", "Resolution"],
    "select": by_type,
}


def pull_salinas(log: logging.Logger, dry_run: bool = False) -> int:
    return pull_legistar(SALINAS, log, dry_run=dry_run)
