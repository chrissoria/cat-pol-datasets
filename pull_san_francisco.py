#!/usr/bin/env python3
"""Weekly pull of new San Francisco ordinances from the Board of Supervisors' list on sf.gov.

Found 2026-12-05: www.sfbos.org/ordinances-<year> now answers 301 to sfbos.archive.sf.gov, an archive
frozen in May 2026 ("Archived website. See current information and services on SF.gov."). The pull
read it, found nothing new, swallowed every error and reported OK for seven months. The Board's list
now lives at www.sf.gov/ordinances, a page per year (www.sf.gov/ordinances-2026), each ordinance a
paragraph of File Number, Enactment Number (linking its PDF on media.api.sf.gov), Effective Date and
Title. sf.gov's robots.txt disallows only /health, /_next/ and preview pages. Years before 2026 stay
on the archive and are already in the dataset.

The step fails (returns 1) when the index or a year page does not answer, answers from another host
(an archive), lists nothing it can read, or when its newest effective date is more than STALE_DAYS
old: an ordinance takes effect about 30 days after the Mayor signs it, so a list that has not moved
for eight weeks has stopped. The signed PDFs are scans: their text is read by OCR (tesseract) when
they have no text of their own.
"""
from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import tempfile
from datetime import date as Date, datetime, timedelta
from pathlib import Path
from urllib.parse import urljoin, urlparse

import pandas as pd
import requests
from bs4 import BeautifulSoup

from lib.document_text import jittered_sleep
from publish_dataset import load_published, validate_and_publish_dataset

SCRIPT_DIR = Path(__file__).resolve().parent
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints"
SF_REPO = "chrissoria/sf-ordinances"
SF_CACHE = SCRIPT_DIR / ".sf_cache.parquet"
SF_INDEX = "https://www.sf.gov/ordinances"
SF_HOST = "www.sf.gov"
SF_HEADERS = {"User-Agent": "cat-pol-datasets (+https://github.com/chrissoria/cat-pol-datasets)"}
COLUMNS = ["date", "file_number", "enactment_number", "doc_type", "title", "text", "pdf_url", "year"]
PAGE_DELAY = 2.0
PDF_DELAY = 1.0
STALE_DAYS = 56
OCR_DPI = 200
OCR_MAX_PAGES = 60


class SourceError(RuntimeError):
    """sf.gov did not answer, answered from elsewhere, refused, or listed nothing readable."""


def fetch(url: str, session: requests.Session, tries: int = 3) -> requests.Response:
    """A page of www.sf.gov, or SourceError. A redirect to any other host (the archive) is an error."""
    last = ""
    for attempt in range(tries):
        try:
            resp = session.get(url, headers=SF_HEADERS, timeout=60)
        except requests.RequestException as e:
            last = f"{type(e).__name__}: {e}"
        else:
            host = urlparse(resp.url).netloc
            if host != SF_HOST:
                raise SourceError(f"{url} answered from {host} ({resp.url}); the list has moved again")
            if resp.status_code in (401, 403, 429):
                raise SourceError(f"{url}: refused with HTTP {resp.status_code}")
            if resp.status_code == 200:
                return resp
            last = f"HTTP {resp.status_code}"
            if resp.status_code == 404:
                break
        if attempt < tries - 1:
            jittered_sleep(5.0 * (attempt + 1))
    raise SourceError(f"{url}: {last}")


def year_pages(html: str, base: str = SF_INDEX) -> dict[int, str]:
    """{year: url} of the year pages the index links to."""
    pages = {}
    for a in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        match = re.search(r"/ordinances-(\d{4})/?$", a["href"])
        if match:
            url = urljoin(base, a["href"])
            if urlparse(url).netloc == SF_HOST:
                pages[int(match.group(1))] = url
    return pages


def parse_date(raw: str) -> str:
    """YYYY-MM-DD from the date a value starts with ("12/6/11 pursuant to the Certification ...",
    "2/12/2025 (Section 4)3/14/2025 (All Sections)"), or "" ("TBD", "Did not pass", "12/14/2/13")."""
    match = re.match(r"\s*(\d{1,2}/\d{1,2}/(?:\d{4}|\d{2}))(?![\d/])", raw or "")
    if not match:
        return ""
    for fmt in ("%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(match.group(1), fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return ""


def parse_year(html: str, year: int) -> list[dict]:
    """The ordinances on one year page, a paragraph each with bold labels."""
    rows = []
    for p in BeautifulSoup(html, "html.parser").find_all("p"):
        if "File Number:" not in p.get_text():
            continue
        fields = {}
        for label in p.find_all("b"):
            parts = []
            for sibling in label.next_siblings:
                if getattr(sibling, "name", None) in ("br", "b"):
                    break
                parts.append(sibling.get_text(" ", strip=True) if hasattr(sibling, "get_text") else str(sibling).strip())
            # The colon is inside the bold label on most records and after it on some ("<b>Title</b>: ...")
            value = " ".join(x for x in parts if x).strip().lstrip(":").strip()
            fields[label.get_text(strip=True).rstrip(":").strip().lower()] = value
        # "0079-26 - Supersedes Ordinance Nos. 0207-24, ...": the number is the first; the note goes with the title,
        # as the archive's titles carried theirs ("... – Superseded by Ordinance No. 131-25").
        # "o0017-26" once: the letter is the file name's, not the number's. A file not yet enacted has no number: skipped.
        number = re.match(r"\s*o?(\d{4}-\d{2})\b\s*[-–]?\s*(.*)", fields.get("enactment number", ""))
        if not number:
            continue
        enactment, note = number.group(1), number.group(2).strip()
        link = next((a["href"] for a in p.find_all("a", href=True) if a.get_text(strip=True).lstrip("o") == enactment), None)
        title = fields.get("title", "") + (f" – {note}" if note else "")
        rows.append({"date": parse_date(fields.get("effective date", "")), "file_number": fields.get("file number", ""),
                     "enactment_number": enactment, "doc_type": "ordinance", "title": title,
                     "text": "", "pdf_url": urljoin(f"https://{SF_HOST}/", link) if link else "", "year": year})
    return rows


def ocr_pdf(body: bytes) -> str:
    """Tesseract's reading of each page; "" when tesseract or pypdfium2 is not installed."""
    try:
        import pypdfium2
    except ImportError:
        return ""
    texts = []
    document = pypdfium2.PdfDocument(body)
    with tempfile.TemporaryDirectory() as folder:
        for index in range(min(len(document), OCR_MAX_PAGES)):
            picture, out = os.path.join(folder, "page.png"), os.path.join(folder, "out")
            document[index].render(scale=OCR_DPI / 72, grayscale=True).to_pil().save(picture)
            try:
                subprocess.run(["tesseract", picture, out, "-l", "eng"], capture_output=True, timeout=180,
                               env={**os.environ, "OMP_THREAD_LIMIT": "1"})
                with open(out + ".txt", encoding="utf-8", errors="replace") as f:
                    texts.append(f.read().replace("\f", "").strip())
            except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
                return ""
    return "\n\n".join(t for t in texts if t)


def document_text(url: str, session: requests.Session) -> tuple[str, str]:
    """(text, how): how is pdf, ocr, or why there is none."""
    if not url:
        return "", "no_pdf"
    try:
        resp = session.get(url, headers=SF_HEADERS, timeout=60)
    except requests.RequestException as e:
        return "", f"not_fetched:{type(e).__name__}"
    if resp.status_code != 200 or not resp.content.startswith(b"%PDF"):
        return "", f"not_fetched:{resp.status_code}"
    try:
        import pdfplumber
        with pdfplumber.open(io.BytesIO(resp.content)) as pdf:
            own = "\n\n".join(t for t in (page.extract_text() or "" for page in pdf.pages) if t.strip())
    except Exception:
        own = ""
    if len(re.sub(r"\s", "", own)) >= 200:
        return own, "pdf"
    text = ocr_pdf(resp.content)
    return (text, "ocr") if text else ("", "no_text")


def read_source(session: requests.Session, log: logging.Logger, today: Date | None = None) -> list[dict]:
    """Every ordinance on this year's page (and last year's in January). Raises SourceError."""
    today = today or Date.today()
    pages = year_pages(fetch(SF_INDEX, session).text)
    wanted = [today.year] + ([today.year - 1] if today.month == 1 else [])
    if today.year not in pages and today.month > 1:
        raise SourceError(f"{SF_INDEX} links no page for {today.year} (it links {sorted(pages)})")
    rows = []
    for year in wanted:
        if year not in pages:
            log.warning(f"[San Francisco] {SF_INDEX} links no page for {year} yet")
            continue
        jittered_sleep(PAGE_DELAY)
        page_rows = parse_year(fetch(pages[year], session).text, year)
        log.info(f"[San Francisco]   {pages[year]}: {len(page_rows)} ordinances listed")
        if not page_rows:
            raise SourceError(f"{pages[year]} lists no ordinance that could be read (layout changed?)")
        rows.extend(page_rows)
    if not rows:
        raise SourceError("no year page was read")
    newest = max((r["date"] for r in rows if r["date"]), default="")
    if not newest or newest < (today - timedelta(days=STALE_DAYS)).isoformat():
        raise SourceError(f"source quiet: the newest effective date listed is {newest or 'none'}")
    return rows


def pull_san_francisco(log: logging.Logger, dry_run: bool = False) -> int:
    tag = "[San Francisco]"
    log.info("=" * 50)
    log.info(f"{tag} Starting update ({'DRY RUN' if dry_run else 'LIVE'})")
    existing_df = load_published(SF_REPO, SF_CACHE, log)
    if existing_df.empty:
        fallback = CHECKPOINT_DIR / "sf_final_dataset.parquet"
        if not fallback.exists():
            log.error(f"{tag} No existing dataset and no build checkpoint")
            return 1
        existing_df = pd.read_parquet(fallback)
    existing_ids = set(existing_df["enactment_number"].astype(str))
    log.info(f"{tag} Existing: {len(existing_df)} rows")

    session = requests.Session()
    try:
        listed = read_source(session, log)
    except SourceError as e:
        log.error(f"{tag} {e}")
        return 1

    new_rows = [r for r in listed if r["enactment_number"] not in existing_ids]
    # Revisit held rows of the year(s) read that still have no text.
    listed_by_id = {r["enactment_number"]: r for r in listed}
    retry = existing_df[existing_df["enactment_number"].astype(str).isin(listed_by_id)
                        & (existing_df["text"].fillna("").str.len() == 0)]
    how: dict[str, int] = {}
    for row in new_rows:
        row["text"], kind = document_text(row["pdf_url"], session)
        how[kind] = how.get(kind, 0) + 1
        jittered_sleep(PDF_DELAY)
    filled = 0
    for idx, row in retry.iterrows():
        text, kind = document_text(listed_by_id[str(row["enactment_number"])]["pdf_url"], session)
        how[kind] = how.get(kind, 0) + 1
        if text:
            existing_df.at[idx, "text"] = text
            filled += 1
        jittered_sleep(PDF_DELAY)
    log.info(f"{tag} {len(listed)} listed, {len(new_rows)} new, {filled} of {len(retry)} held rows without text now read; "
             f"texts: {how or 'none read'}")
    if not new_rows and not filled:
        log.info(f"{tag} Up to date.")
        return 0
    if dry_run:
        for row in new_rows:
            log.info(f"  {row['date']} | {row['enactment_number']} | {row['title'][:60]}")
        return 0
    updated = pd.concat([pd.DataFrame(new_rows, columns=COLUMNS), existing_df], ignore_index=True)
    updated = updated.drop_duplicates(subset=["enactment_number"], keep="first")
    updated = updated.sort_values("date", ascending=False).reset_index(drop=True)
    rc = validate_and_publish_dataset(updated, SF_REPO, SF_CACHE, log, key_columns=["enactment_number"],
                                      required_columns=COLUMNS, previous_df=existing_df, min_row_ratio=0.98,
                                      check_published=True)
    if rc == 0:
        log.info(f"{tag} Done. {len(updated)} total rows (+{len(new_rows)} new)")
    return rc
