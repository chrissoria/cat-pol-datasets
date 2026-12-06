#!/usr/bin/env python3
from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import requests
from bs4 import BeautifulSoup

from lib.document_text import jittered_sleep
from lib.logging_utils import redact
from lib.hf_utils import load_hf_dataset, push_hf_dataset

SCRIPT_DIR = Path(__file__).resolve().parent
CHECKPOINT_DIR = SCRIPT_DIR / "checkpoints"
FED_REPO = "chrissoria/federal-public-laws"
FED_CACHE = SCRIPT_DIR / ".fed_cache.parquet"
GOVINFO_BASE = "https://api.govinfo.gov"
MAX_NEW_PER_RUN = 60        # laws fetched with their text per run, newest first; the rest wait for the next run
REQUEST_DEADLINE = 90       # seconds, wall clock, for one request: requests' timeout is per READ, so a server that
                            # trickles bytes never trips it (2026-12-05: a dry run sat on one GovInfo call for 80 min)
STEP_BUDGET = 15 * 60       # seconds for the whole step, so the weekly job never hangs on it


class _Deadline(Exception):
    pass


ENRICH_PER_RUN = 40          # laws given their Congress.gov metadata per run (sponsor, policy area, subjects, ...)
SUBJECTS_REPAIR_PER_RUN = 150   # laws whose subjects hold the old parser's key names, re-read per run
SUBJECTS_BUG = "legislativeSubjects; policyArea"
ENRICH_FIELDS = ["bill_type", "bill_number", "origin_chamber", "sponsor_name", "sponsor_party", "sponsor_state",
                 "cosponsor_count", "policy_area", "introduced_date", "subjects"]
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov",
                                        "dec"], 1)}
_ENACTED = re.compile(r"<<NOTE:\s*([A-Z][a-z]{2})[a-z]*\.?\s+(\d{1,2}),\s+(\d{4})")


def enacted_date(text: str) -> str | None:
    """The enactment date a public law prints in its header ('<<NOTE: Feb. 6, 2026 - [S. 3424]>>'), as YYYY-MM-DD."""
    m = _ENACTED.search(str(text or "")[:4000])
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    return f"{m.group(3)}-{_MONTHS[m.group(1).lower()]:02d}-{int(m.group(2)):02d}"


def law_date(issued: str | None, printed: str | None, previous: str | None) -> str:
    """GovInfo's dateIssued unless it breaks the sequence (earlier than the previous law of the Congress) and the date
    printed in the law does not; dateIssued when there is nothing to compare."""
    if not printed or printed == issued:
        return issued or printed or ""
    if not issued:
        return printed
    if previous and issued < previous <= printed:
        return printed
    return issued


def previous_law_date(existing: pd.DataFrame, new_rows: list[dict], congress, law_num) -> str | None:
    """The date of the highest-numbered law of the same Congress below `law_num`, among the published rows and those
    already built in this run."""
    try:
        n = int(law_num)
    except (TypeError, ValueError):
        return None
    rows = [(r.get("law_number"), r.get("date")) for r in new_rows]
    if len(existing):
        rows += list(zip(existing["law_number"].astype(str), existing["date"].astype(str)))
    best = None
    for ln, d in rows:
        m = re.match(rf"Pub\.L\. {congress}-0*(\d+)$", str(ln or ""))
        if m and int(m.group(1)) < n and d and (best is None or int(m.group(1)) > best[0]):
            best = (int(m.group(1)), str(d)[:10])
    return best[1] if best else None


def _within(deadline: float, fn, *args):
    """fn(*args), abandoned with TimeoutError after `deadline` seconds of wall clock (SIGALRM; main thread)."""
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        return fn(*args)

    def _alarm(signum, frame):
        raise _Deadline()

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, deadline)
    try:
        return fn(*args)
    except _Deadline:
        raise TimeoutError(f"exceeded {deadline}s") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def repair_subjects(df: pd.DataFrame, api_key: str, log, budget_s: float, cap: int = SUBJECTS_REPAIR_PER_RUN
                    ) -> tuple[pd.DataFrame, int]:
    """Re-read the subjects of laws whose `subjects` hold the old parser's key names, newest first, a slice a run
    (5,739 rows on 2026-12-05, repaired in full that day). fetch_subjects reads GovInfo's bulk file (108th Congress
    on, fast), else the Congress.gov API, which took 20-60 s a call."""
    import time
    from enrich_federal_dataset import fetch_subjects
    df = df.copy()
    todo = df[(df["subjects"].astype(str) == SUBJECTS_BUG) & df["bill_type"].astype(str).str.len().gt(0)
              & df["bill_number"].astype(str).str.len().gt(0)].sort_values("date", ascending=False)
    start, done = time.monotonic(), 0
    for idx, row in todo.head(cap).iterrows():
        if time.monotonic() - start > budget_s:
            break
        time.sleep(0.5)   # GovInfo's bulk files answer in 0.2 s: pace them
        try:
            subjects = _within(90, fetch_subjects, row["congress"], row["bill_type"], row["bill_number"], api_key)
        except Exception as e:  # noqa: BLE001
            log.warning(f"[Federal] subjects for {row['law_number']} not fetched: {type(e).__name__}")
            continue
        if subjects is None:
            # nothing came back (a failure, or no such bill): leave the row as it is, so it is asked again, rather
            # than overwrite the marker with an empty value that would never be repaired
            continue
        df.at[idx, "subjects"] = subjects
        done += 1
    left = int(len(todo)) - done
    if done or left:
        log.info(f"[Federal] subjects repaired: {done}, {left} still hold the old parser's key names")
    return df, done


def enrich_missing(df: pd.DataFrame, api_key: str, log, budget_s: float) -> tuple[pd.DataFrame, int]:
    """Congress.gov metadata for laws that lack it (enrich_federal_dataset.py's lookups), newest first, a few a run.
    The weekly pull adds laws from GovInfo only; without this, every law since early 2026 had no sponsor, policy area
    or subjects (found 2026-12-05 by the dataset audit)."""
    import time
    from enrich_federal_dataset import fetch_bill_details, fetch_bill_for_law
    df = df.copy()
    for c in ENRICH_FIELDS:
        if c not in df.columns:
            df[c] = ""
    blank = df["sponsor_name"].isna() | (df["sponsor_name"].astype(str).str.strip().isin(["", "nan", "None"]))
    # Only the current Congress and the one before. Older laws without a sponsor were not "unmatched": the old lookup
    # gave up on any failed page of the 20-item law listing. With the direct /law/<c>/pub/<n> lookup they were filled
    # once on 2026-12-05; asking for the rest every week would spend the run on nothing.
    congress = pd.to_numeric(df["congress"], errors="coerce")
    recent = congress >= congress.max() - 1
    todo = df[blank & recent & df["law_number"].astype(str).str.match(r"Pub\.L\. \d+-\d+")].sort_values(
        "date", ascending=False)
    start, done = time.monotonic(), 0
    for idx, row in todo.head(ENRICH_PER_RUN).iterrows():
        if time.monotonic() - start > budget_s:
            break
        congress, law = re.match(r"Pub\.L\. (\d+)-(\d+)", row["law_number"]).groups()
        try:
            bill = _within(120, fetch_bill_for_law, int(congress), int(law), api_key)
            if not bill:
                continue
            details = _within(90, fetch_bill_details, bill["bill_url"], api_key)
        except Exception as e:  # noqa: BLE001
            log.warning(f"[Federal] metadata for {row['law_number']} not fetched: {type(e).__name__}: {redact(e)}")
            continue
        for c in ENRICH_FIELDS:
            v = {**bill, **details}.get(c, "")
            df.at[idx, c] = v if c != "cosponsor_count" else (int(v) if str(v).isdigit() else v)
        done += 1
    left = int(len(todo)) - done
    if done or left:
        log.info(f"[Federal] Congress.gov metadata: {done} law(s) filled, {left} still without it")
    return df, done


def _get_bounded(url: str, params: dict, deadline: float = REQUEST_DEADLINE) -> requests.Response:
    """GET that cannot outlast `deadline` seconds of wall clock. requests' timeout bounds each socket read, so a
    server that trickles bytes never trips it; a SIGALRM interrupts the read itself (main thread, Unix: how the weekly
    job runs). Raises TimeoutError past the deadline."""
    import signal
    import threading
    if threading.current_thread() is not threading.main_thread():
        return requests.get(url, params=params, timeout=(10, 30))

    def _alarm(signum, frame):
        raise _Deadline()

    previous = signal.signal(signal.SIGALRM, _alarm)
    signal.setitimer(signal.ITIMER_REAL, deadline)
    try:
        r = requests.get(url, params=params, timeout=(10, 30))
        r.content            # read the whole body inside the deadline
        return r
    except _Deadline:
        raise TimeoutError(f"{url} exceeded {deadline}s") from None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def pull_federal_laws(log: logging.Logger, dry_run: bool = False) -> int:
    api_key = os.getenv("GOVINFO_API_KEY") or os.getenv("DATA_GOV_API_KEY") or "DEMO_KEY"
    existing_df = load_hf_dataset(FED_REPO, FED_CACHE, log)
    if existing_df.empty:
        fallback = CHECKPOINT_DIR / "federal" / "federal_final_dataset.parquet"
        if fallback.exists():
            existing_df = pd.read_parquet(fallback)
        else:
            log.error(f"[Federal] {FED_REPO} could not be read and there is no local fallback")
            return 1
    existing_ids = set(existing_df["package_id"].astype(str).tolist())
    since_str = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%dT00:00:00Z")
    try:
        all_pkgs = []
        offset = 0
        throttled = 0
        while True:
            resp = _get_bounded(f"{GOVINFO_BASE}/collections/PLAW/{since_str}", {"offset": offset, "pageSize": 100, "api_key": api_key})
            if resp.status_code == 429:
                # rate-limited: wait a little, a few times, then give up until the next run (2026-12-05: an unbounded
                # retry here slept for over an hour)
                throttled += 1
                if throttled > 3:
                    log.error(f"[Federal] GovInfo rate limit (HTTP 429) four times; leaving it for the next run")
                    return 1
                import time
                time.sleep(30 * throttled)
                continue
            resp.raise_for_status()
            data = resp.json()
            pkgs = data.get("packages", [])
            if not pkgs:
                break
            all_pkgs.extend(pkgs)
            offset += 100
            if not data.get("nextPage"):
                break
            jittered_sleep(0.5)
    except Exception as e:
        log.error(f"[Federal] GovInfo listing failed at offset {offset}: {type(e).__name__}: {redact(e)}")
        return 1
    public_pkgs = [p for p in all_pkgs if p.get("docClass", "").upper() == "PUBLIC"]
    new_pkgs = [p for p in public_pkgs if p["packageId"] not in existing_ids]
    new_pkgs.sort(key=lambda p: p.get("dateIssued", ""), reverse=True)
    if len(new_pkgs) > MAX_NEW_PER_RUN:
        log.info(f"[Federal] {len(new_pkgs)} new laws; fetching the newest {MAX_NEW_PER_RUN} this run")
        new_pkgs = new_pkgs[:MAX_NEW_PER_RUN]
    import time
    step_start = time.monotonic()
    new_rows = []
    for pkg in new_pkgs:
        if time.monotonic() - step_start > STEP_BUDGET:
            log.warning(f"[Federal] step budget of {STEP_BUDGET // 60} min used; {len(new_pkgs) - len(new_rows)} laws wait for the next run")
            break
        pid = pkg["packageId"]
        match = re.match(r"PLAW-(\d+)publ(\d+)", pid)
        congress_num = match.group(1) if match else ""
        law_num = match.group(2) if match else ""
        short_title = pages = pdf_url = ""
        try:
            sr = _get_bounded(f"{GOVINFO_BASE}/packages/{pid}/summary", {"api_key": api_key})
            if sr.status_code == 200:
                sd = sr.json()
                st = sd.get("shortTitle", [])
                if st and isinstance(st, list):
                    short_title = st[0].get("title", "")
                pages = str(sd.get("pages", ""))
                pdf_url = sd.get("download", {}).get("pdfLink", "")
            jittered_sleep(0.5)
        except Exception:
            pass
        text = ""
        try:
            tr = _get_bounded(f"{GOVINFO_BASE}/packages/{pid}/htm", {"api_key": api_key})
            if tr.status_code == 200:
                soup = BeautifulSoup(tr.text, "html.parser")
                for t in soup(["script", "style"]):
                    t.decompose()
                text = re.sub(r"\n{3,}", "\n\n", soup.get_text(separator="\n")).strip()
            jittered_sleep(1.0)
        except Exception:
            pass
        # Law numbers unpadded ('106-032' missed every join). The date: GovInfo's dateIssued, or the enactment date
        # printed in the law when they disagree, whichever keeps the law in sequence after the previous law of its
        # Congress. Both sources err: dateIssued put 119-76 a year early, and 108-199's own header misprints 2003 for
        # 2004 (found 2026-12-05).
        law_num = law_num.lstrip("0") or law_num
        new_rows.append({"date": law_date(pkg.get("dateIssued", "")[:10], enacted_date(text),
                                          previous_law_date(existing_df, new_rows, congress_num, law_num)),
                         "congress": str(congress_num), "law_number": f"Pub.L. {congress_num}-{law_num}" if law_num else "", "package_id": pid, "doc_type": "public_law", "title": pkg.get("title", ""), "short_title": short_title, "pages": pages, "text": text, "url": f"https://www.govinfo.gov/app/details/{pid}", "pdf_url": pdf_url})
    new_df = pd.DataFrame(new_rows)
    updated = pd.concat([new_df, existing_df], ignore_index=True) if len(new_df) else existing_df.copy()
    updated = updated.drop_duplicates(subset=["package_id"], keep="first")
    updated = updated.sort_values("date", ascending=False).reset_index(drop=True)
    updated, enriched = enrich_missing(updated, api_key, log, budget_s=max(60.0, STEP_BUDGET - (time.monotonic() - step_start)))
    updated, repaired = repair_subjects(updated, api_key, log, budget_s=max(60.0, STEP_BUDGET - (time.monotonic() - step_start)))
    if dry_run or (new_df.empty and not enriched and not repaired):
        return 0
    push_hf_dataset(updated, FED_REPO, FED_CACHE, log)
    return 0
