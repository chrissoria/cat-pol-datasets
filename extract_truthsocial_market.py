#!/usr/bin/env python3
"""Market facts from Truth Social posts, for joining posts to prices.

Chris's decision of 2026-12-03: eight columns, extracted from every post made
since the presidency began (2025-01-20), by the labeller in lib/labeler.py
(Claude Sonnet 5.5 on the subscription, low reasoning). They describe the post
only; nothing here reads a price.

    mkt_relevant        0 nothing a market could act on, 1 indirect, 2 direct (a named company,
                        country, sector, tariff, sanction, rate or deal)
    mkt_companies       US-listed tickers of companies the post names, ";"-separated ("AAPL;TSLA")
    mkt_countries       ISO 3166 alpha-2 codes of countries the post is about, other than the US ("CN;MX")
    mkt_sectors         from SECTORS, ";"-separated
    mkt_action          from ACTIONS: the kind of policy the post is about
    mkt_stage           from STAGES: threatened, announced, enacted, paused/reversed, or none
    mkt_tariff_rate     the tariff rate the post states, in percent, if it states one
    mkt_effective_date  the date the post says a measure takes effect (YYYY-MM-DD), if it says one
    mkt_company_tone    the post's tone toward the companies it names: positive, negative, mixed, none
    mkt_model           the model that wrote the row; a row without it is asked again on the next run

A reply that is not valid JSON in this shape leaves the row empty, to be asked
again. Run on its own:

    python extract_truthsocial_market.py --limit 20 --dry-run
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import re

import pandas as pd

from lib import labeler

SINCE = "2025-01-20"
SECTORS = ["Energy", "Materials", "Industrials", "Consumer Discretionary", "Consumer Staples", "Health Care",
           "Financials", "Information Technology", "Communication Services", "Utilities", "Real Estate",
           "Autos", "Semiconductors", "Pharmaceuticals", "Defense", "Steel and Aluminum", "Agriculture",
           "Oil and Gas", "Crypto", "Banks", "Media", "Airlines", "Shipping"]
ACTIONS = ["tariff", "sanction", "export control", "military", "trade deal", "regulation", "deregulation",
           "tax", "interest rates or the Fed", "government spending", "immigration", "energy policy",
           "crypto policy", "company-specific", "other policy", "none"]
STAGES = ["threatened", "announced", "enacted", "paused or reversed", "none"]
TONES = ["positive", "negative", "mixed", "none"]
MAX_FAILURES_IN_A_ROW = 50
COLUMNS = ["mkt_relevant", "mkt_companies", "mkt_countries", "mkt_sectors", "mkt_action", "mkt_stage",
           "mkt_tariff_rate", "mkt_effective_date", "mkt_company_tone", "mkt_model"]

SYSTEM = f"""You extract market-relevant facts from one social media post by the U.S. President.
Reply with one JSON object and nothing else, with exactly these keys:
  "relevant": 0, 1 or 2. 2 = the post names something a market could act on directly (a company, a country's
      trade terms, a sector, a tariff, sanction, export control, interest rates, a deal). 1 = indirect or general
      economic talk. 0 = nothing (politics, people, events, links with no economic content).
  "companies": list of US-listed ticker symbols for companies the post names (e.g. "AAPL"); [] if none.
      Only companies actually named or unmistakably referred to; never guess from a topic.
  "countries": list of ISO 3166 alpha-2 codes for countries the post is about, excluding the US; [] if none.
  "sectors": list chosen only from {json.dumps(SECTORS)}; [] if none.
  "action": one of {json.dumps(ACTIONS)}.
  "stage": one of {json.dumps(STAGES)}. "threatened" = conditional or future warning; "announced" = stated as
      decided but not yet in force; "enacted" = in force or signed; "paused or reversed" = delayed, cut, lifted.
  "tariff_rate": the tariff rate stated, as a number of percent, or null.
  "effective_date": the date stated for a measure to take effect, as YYYY-MM-DD, or null.
  "company_tone": one of {json.dumps(TONES)}, toward the companies named ("none" if no company is named).
Use only what the post says. The post's date is given so relative dates can be resolved."""


def _clean(reply: str) -> dict | None:
    """The reply as one row of the columns, or None if it is not the shape asked for."""
    found = re.search(r"\{.*\}", reply or "", re.S)
    if not found:
        return None
    try:
        got = json.loads(found.group(0))
    except json.JSONDecodeError:
        return None
    try:
        relevant = int(got["relevant"])
        if relevant not in (0, 1, 2) or got["action"] not in ACTIONS or got["stage"] not in STAGES \
                or got["company_tone"] not in TONES:
            return None
        tickers = [str(t).upper().strip() for t in got.get("companies") or [] if re.fullmatch(r"[A-Za-z.\-]{1,6}", str(t).strip())]
        countries = [str(c).upper().strip() for c in got.get("countries") or [] if re.fullmatch(r"[A-Za-z]{2}", str(c).strip())]
        sectors = [s for s in got.get("sectors") or [] if s in SECTORS]
        rate = got.get("tariff_rate")
        rate = float(rate) if isinstance(rate, (int, float)) or (isinstance(rate, str) and re.fullmatch(r"\d+(\.\d+)?", rate)) else None
        when = got.get("effective_date")
        when = when if isinstance(when, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", when) else None
    except (KeyError, TypeError, ValueError):
        return None
    return {"mkt_relevant": relevant, "mkt_companies": ";".join(dict.fromkeys(tickers)),
            "mkt_countries": ";".join(dict.fromkeys(c for c in countries if c != "US")),
            "mkt_sectors": ";".join(dict.fromkeys(sectors)), "mkt_action": got["action"], "mkt_stage": got["stage"],
            "mkt_tariff_rate": rate, "mkt_effective_date": when, "mkt_company_tone": got["company_tone"],
            "mkt_model": labeler.MODEL}


def _ask(client, date: str, text: str) -> dict | None:
    for _ in range(2):
        reply, error = client.complete([{"role": "system", "content": SYSTEM},
                                        {"role": "user", "content": f"Posted {date}:\n\n{text[:6000]}"}],
                                       force_json=True, thinking_budget=labeler.THINKING_BUDGET)
        row = _clean(reply) if not error else None
        if row:
            return row
    return None


def extract_market_fields(updated: pd.DataFrame, log: logging.Logger, tag: str = "[TruthSocial]",
                          limit: int | None = None) -> pd.DataFrame:
    """Fill the mkt_ columns for presidency posts that lack them. Rows that fail stay empty for the next run."""
    from catstack._providers import UnifiedLLMClient

    updated = updated.copy()
    for column in COLUMNS:
        if column not in updated.columns:
            updated[column] = pd.NA
    when = pd.to_datetime(updated["datetime"], errors="coerce", utc=True)
    todo = updated[(when >= pd.Timestamp(SINCE, tz="UTC")) & updated["mkt_model"].isna()
                   & (updated["text"].fillna("").str.strip().str.len() > 20)]
    cap = limit or labeler.MARKET_FACTS_PER_RUN
    if len(todo) > cap:
        log.info(f"{tag} Market facts: {len(todo)} wait; asking the newest {cap} this run")
        todo = todo.assign(_when=when[todo.index]).sort_values("_when", ascending=False).drop(columns="_when").head(cap)
    if todo.empty:
        log.info(f"{tag} Market facts: nothing new to extract")
        return updated
    log.info(f"{tag} Market facts: extracting from {len(todo)} posts ({labeler.MODEL} via {labeler.SOURCE})")
    client = UnifiedLLMClient(labeler.SOURCE, None, labeler.MODEL)
    done = failed = streak = 0
    with concurrent.futures.ThreadPoolExecutor(labeler.WORKERS) as pool:
        futures = {pool.submit(_ask, client, str(row["date"]), str(row["text"])): index for index, row in todo.iterrows()}
        for future in concurrent.futures.as_completed(futures):
            index = futures[future]
            try:
                row = future.result()
            except Exception:
                row = None
            if row:
                for column, value in row.items():
                    updated.at[index, column] = value
                done += 1
                streak = 0
            else:
                failed += 1
                streak += 1
            if streak >= MAX_FAILURES_IN_A_ROW:
                # Every call refused in a row is a usage limit or an outage, not bad posts: stop asking.
                for pending in futures:
                    pending.cancel()
                log.warning(f"{tag} Market facts: {streak} failures in a row; stopping, the rest wait for the next run")
                break
            if (done + failed) % 500 == 0:
                log.info(f"{tag} Market facts: {done + failed} of {len(todo)} asked, {failed} failed")
    log.info(f"{tag} Market facts: {done} of {len(todo)} posts extracted, {len(todo) - done} left for the next run")
    for column in ("mkt_relevant",):
        updated[column] = pd.to_numeric(updated[column], errors="coerce").astype("Int64")
    updated["mkt_tariff_rate"] = pd.to_numeric(updated["mkt_tariff_rate"], errors="coerce")
    return updated


def main(argv=None):
    parser = argparse.ArgumentParser(description="Extract market facts from Truth Social posts (sample run)")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument("--dry-run", action="store_true", help="print the rows, publish nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    from pathlib import Path
    checkpoint = Path(__file__).resolve().parent / "checkpoints" / "truthsocial" / "trump_truths.parquet"
    df = pd.read_parquet(checkpoint)
    out = extract_market_fields(df, logging.getLogger("extract"), limit=args.limit)
    shown = out[out["mkt_model"].notna()][["date", "text"] + COLUMNS[:-1]]
    shown = shown.assign(text=shown["text"].str.slice(0, 70))
    print(shown.tail(args.limit).to_string())


if __name__ == "__main__":
    main()
