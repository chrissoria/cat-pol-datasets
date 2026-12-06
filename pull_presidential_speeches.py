#!/usr/bin/env python3
"""The presidential speeches step of the weekly local updater (update_datasets.py).

Until 2026-12-05 this step only loaded the dataset and reported OK, so chrissoria/presidential-speeches
stood at the 2025 inaugural while every week said it was up to date. It now adds what the American
Presidency Project (www.presidency.ucsb.edu) has published since:

  - State of the Union addresses, and the first-year addresses to a joint session of Congress that
    take their place (the 2025 one among them; those since 1981, which the table had never held,
    come in on the first run), from the Project's table of annual messages, one page;
  - inaugural addresses, from the first page of its list of them.

A speech is read only when the table lacks it: a normal week asks for those two pages and no more.
The table is then tidied as build_presidential_speeches_dataset.tidy_speeches says (one name per
speaker, a party for every president, no "[ ]") and published if anything changed.

The Project's robots.txt (read 2026-12-05) asks other robots to keep 10 seconds between requests
and disallows none of these pages. The step waits 10 seconds before each request, names itself,
and stops at a refusal (401, 403, 429, a bot check) without asking again.

Returns 0 when the table is current (published, or nothing to add) and 1 on any failure.

Usage, by hand:
    python pull_presidential_speeches.py --no-upload --out /tmp/speeches.parquet   # nothing published
    python pull_presidential_speeches.py --write-card     # publish, with README_presidential_speeches.md as the card
"""
from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import requests

SCRIPT_DIR = Path(__file__).resolve().parent
SPEECH_REPO = "chrissoria/presidential-speeches"
SPEECH_CACHE = SCRIPT_DIR / ".speech_cache.parquet"
CARD_FILE = SCRIPT_DIR / "README_presidential_speeches.md"
APP = "https://www.presidency.ucsb.edu"
ANNUAL_MESSAGES = f"{APP}/documents/presidential-documents-archive-guidebook/annual-messages-congress-the-state-the-union"
INAUGURALS = f"{APP}/documents/app-categories/spoken-addresses-and-remarks/presidential/inaugural-addresses"
HEADERS = {"User-Agent": "cat-pol-datasets (+https://github.com/chrissoria/cat-pol-datasets)"}
CRAWL_DELAY = 10  # seconds, as the Project's robots.txt asks
# The table marks a president's first-year address to a joint session with "*". Taft's 1911 and 1912
# messages carry a "*" of another meaning, so only marks from Reagan's of 1981 on are read as such.
FIRST_JOINT_SESSION = 1981
SOTU = "State of the Union"
JOINT = "Joint Session Address"
INAUGURAL = "Inaugural Address"
COLUMNS = ["date", "speaker", "party", "speech_type", "title", "text", "url", "year"]


class Refused(RuntimeError):
    """The host turned the request away (401, 403, 429 or a bot check). Nothing more is asked of it."""


def fetch(session: requests.Session, url: str) -> str:
    time.sleep(CRAWL_DELAY)
    response = session.get(url, headers=HEADERS, timeout=60)
    if response.status_code in (401, 403, 429) or re.search(r"captcha|challenge-platform|cf-chl", response.text[:5000], re.I):
        raise Refused(f"{url.split('/')[2]} answered HTTP {response.status_code} to {url}")
    response.raise_for_status()
    return response.text


def absolute(href: str) -> str:
    return href if href.startswith("http") else f"{APP}{href}"


def annual_message_links(page: str) -> list[dict]:
    """Every link in the table of annual messages: its year, url, and whether it is a first-year address."""
    from bs4 import BeautifulSoup
    links = []
    for cell in BeautifulSoup(page, "html.parser").find_all("td"):
        link = cell.find("a", href=True)
        if link and re.fullmatch(r"\d{4}", link.get_text(strip=True)) and "/documents/" in link["href"]:
            year = int(link.get_text(strip=True))
            links.append({"year": year, "url": absolute(link["href"]),
                          "first_year": "*" in cell.get_text() and year >= FIRST_JOINT_SESSION})
    return links


def listed_documents(page: str) -> list[dict]:
    """The documents on a page of one of the Project's category lists: date and url."""
    from bs4 import BeautifulSoup
    found = []
    for row in BeautifulSoup(page, "html.parser").select("div.views-row"):
        day, link = row.select_one("span.date-display-single"), row.select_one("div.field-title a[href]")
        if day is not None and link is not None:
            found.append({"date": (day.get("content") or "")[:10], "url": absolute(link["href"])})
    return found


def document(page: str, url: str) -> dict:
    """A speech's page as a row of the table, with the categories the Project files it under."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(page, "html.parser")
    day = soup.select_one("span.date-display-single")
    date = (day.get("content") or "")[:10] if day is not None else ""
    if not date and day is not None:
        date = datetime.strptime(day.get_text(strip=True), "%B %d, %Y").strftime("%Y-%m-%d")
    speaker = soup.select_one("h3.diet-title") or soup.select_one("div.field-title")
    title = soup.select_one("div.field-ds-doc-title")
    body = soup.select_one("div.field-docs-content")
    text = body.get_text("\n") if body is not None else ""
    text = re.sub(r"\n\s*\n+", "\n\n", re.sub(r"[ \t]+\n", "\n", text)).strip()
    return {"date": date, "speaker": speaker.get_text(strip=True) if speaker is not None else "", "party": "",
            "title": title.get_text(strip=True) if title is not None else "", "text": text, "url": url,
            "year": int(date[:4]) if date[:4].isdigit() else 0,
            "categories": [a.get_text(strip=True) for a in soup.select("div.group-meta a")]}


def wanted(existing: pd.DataFrame, links: list[dict], inaugurals: list[dict]) -> list[tuple[str, dict]]:
    """(list it came from, link) for each speech the table lacks."""
    have = set(existing["url"].fillna(""))
    annual = existing[existing["speech_type"].isin([SOTU, JOINT])]
    newest_year = int(annual["year"].max()) if len(annual) else 0
    joint_years = set(existing.loc[existing["speech_type"] == JOINT, "year"])
    out = [("annual", link) for link in links if link["url"] not in have
           and (link["year"] > newest_year or (link["first_year"] and link["year"] not in joint_years))]
    newest_inaugural = existing.loc[existing["speech_type"] == INAUGURAL, "date"].max() if len(existing) else ""
    out += [(INAUGURAL, item) for item in inaugurals if item["url"] not in have and item["date"] > (newest_inaugural or "")]
    return out


def read_published(log: logging.Logger) -> pd.DataFrame:
    """The table as published. Always from the Hub: the Mac's cache stood at March 2026 on 2026-12-05."""
    from huggingface_hub import hf_hub_download
    from lib.hf_utils import get_hf_token
    path = hf_hub_download(SPEECH_REPO, "data/train-00000-of-00001.parquet", repo_type="dataset", token=get_hf_token())
    df = pd.read_parquet(path)
    log.info(f"Speeches: {len(df)} published, newest {df['date'].max()}")
    return df


def update(existing: pd.DataFrame, log: logging.Logger, session: requests.Session | None = None) -> pd.DataFrame:
    """The table with the speeches the Project has published since, tidied. Raises Refused or a requests error."""
    from build_presidential_speeches_dataset import tidy_speeches
    session = session or requests.Session()
    links = annual_message_links(fetch(session, ANNUAL_MESSAGES))
    inaugurals = listed_documents(fetch(session, INAUGURALS))
    if not links or not inaugurals:
        raise RuntimeError(f"the Project's lists came back empty ({len(links)} annual messages, {len(inaugurals)} inaugurals)")
    rows = []
    for source, link in wanted(existing, links, inaugurals):
        row = document(fetch(session, link["url"]), link["url"])
        if not row["text"] or not row["date"]:
            log.warning(f"Speeches: {link['url']} has no text or date; left for the next run")
            continue
        if source == INAUGURAL:
            row["speech_type"] = INAUGURAL
        elif any("State of the Union" in category for category in row["categories"]):
            row["speech_type"], row["title"] = SOTU, f"State of the Union Address ({row['date'][:4]})"  # as the table names them
        else:
            row["speech_type"] = JOINT
        log.info(f"Speeches: adding {row['date']} {row['speech_type']} ({row['speaker']})")
        rows.append({column: row[column] for column in COLUMNS})
    table = pd.concat([existing[COLUMNS], pd.DataFrame(rows, columns=COLUMNS)], ignore_index=True)
    table = tidy_speeches(table)
    table["year"] = pd.to_numeric(table["year"], errors="coerce").fillna(0).astype("int64")
    return table.sort_values("date", ascending=False, kind="stable").reset_index(drop=True)


def publish(table: pd.DataFrame, log: logging.Logger, write_card: bool = False) -> None:
    from datasets import Dataset
    from huggingface_hub import DatasetCard
    from lib.hf_utils import get_hf_token
    token = get_hf_token()
    if not token:
        raise RuntimeError("no Hugging Face token")
    Dataset.from_pandas(table, preserve_index=False).push_to_hub(SPEECH_REPO, token=token, private=False)
    if write_card and CARD_FILE.exists():
        card = DatasetCard.load(SPEECH_REPO, token=token)
        card.text = CARD_FILE.read_text()
        card.data["pretty_name"] = "U.S. Presidential Speeches: State of the Union, Joint Session and Inaugural Addresses"
        card.push_to_hub(SPEECH_REPO, token=token, commit_message="Describe the dataset")
    table.to_parquet(SPEECH_CACHE, index=False)
    log.info(f"Pushed {len(table)} rows to https://huggingface.co/datasets/{SPEECH_REPO}")


def pull_presidential_speeches(log: logging.Logger, dry_run: bool = False, write_card: bool = False,
                               out: Path | None = None) -> int:
    try:
        existing = read_published(log)
    except Exception as e:
        log.error(f"Speeches not updated: the published table could not be read ({e})")
        return 1
    try:
        table = update(existing, log)
    except Refused as e:
        log.error(f"Speeches not updated: refused ({e}); the Project is not asked again this run")
        return 1
    except Exception as e:
        log.error(f"Speeches not updated: the American Presidency Project could not be read ({e})")
        return 1
    added = len(table) - len(existing)
    if added < 0:
        log.error(f"Speeches not updated: the table would shrink from {len(existing)} to {len(table)} rows")
        return 1
    # Rows the tidying changes (names, parties, "[ ]"): published once, the same every week after.
    from build_presidential_speeches_dataset import tidy_speeches
    before = existing[COLUMNS].reset_index(drop=True)
    tidied = int((tidy_speeches(before).astype(str).values != before.astype(str).values).any(axis=1).sum())
    if out is not None:
        table.to_parquet(out, index=False)
    pushed = False
    if (added or tidied or write_card) and not dry_run:
        try:
            publish(table, log, write_card=write_card)
            pushed = True
        except Exception as e:
            log.error(f"Speeches not updated: publishing failed ({e})")
            return 1
    log.info(f"RESULT: presidential-speeches total={len(table)} new={added} tidied={tidied} "
             f"newest={table['date'].max()} pushed={pushed}")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Add new State of the Union, joint session and inaugural addresses")
    parser.add_argument("--no-upload", action="store_true", help="work out the update but do not publish it")
    parser.add_argument("--write-card", action="store_true", help="also publish README_presidential_speeches.md as the card")
    parser.add_argument("--out", help="also write the table to this parquet file")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    from dotenv import load_dotenv
    load_dotenv(SCRIPT_DIR.parent / ".env")
    sys.exit(pull_presidential_speeches(logging.getLogger("speeches"), dry_run=args.no_upload, write_card=args.write_card,
                                        out=Path(args.out) if args.out else None))
