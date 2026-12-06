#!/usr/bin/env python3
"""Enrich Truth Social posts with market, GDELT, and image alt-text data."""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import time as sleep_time
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import requests

TS_TICKERS = {
    "^GSPC": "sp500",
    "DIA": "dia",
    "QQQ": "qqq",
    "DJT": "djt",
    "LMT": "lmt",
    "WAR": "war",
    "CNRG": "cnrg",
    "XLV": "xlv",
    "XPH": "xph",
    "GLD": "gld",
    "USO": "uso",
    "XLI": "xli",
    "EWW": "eww",
    "VGK": "vgk",
    "IBIT": "ibit",
    "FXI": "fxi",
    "TLT": "tlt",
    "UUP": "uup",
}

ET = "America/New_York"
USER_AGENT = "cat-pol-datasets (+https://github.com/chrissoria/cat-pol-datasets)"

# Intraday bars: (yfinance interval, minutes, days back). Yahoo serves 1-minute bars for the last 30 days (at most 7
# a request), 5-minute for 60 and hourly for 730.
INTRADAY = [("1m", 1, 7), ("5m", 5, 59), ("1h", 60, 729)]
RESOLUTION = {1: "1m", 5: "5m", 60: "1h"}
# The five prices per ticker, in minutes from the post. Each is the Close of the latest bar that had ENDED by
# post + offset, so no column holds a price from after its stated time. Found 2026-12-05 by the dataset audit: the
# Close had been stamped with the bar's START, so on hourly rows `at_post` already held up to an hour of the
# market's later move, and the "after" columns were 1.75 h and 2.75 h out.
LOOKUPS = [(-60, "1hr_before"), (-5, "5min_before"), (0, "at_post"), (5, "5min_after"), (60, "1hr_after")]
# A price older than its bar length (15 minutes for 1- and 5-minute bars) is not the price at that time: the row
# gets NaN rather than a bar hours away (yesterday's close; or, for a post before a ticker's first bar, a later
# year's price, which a forward merge with no tolerance had put in ~325k "after" cells; audit 2026-12-05). The
# session's last bar counts for 15 minutes after the close whatever its length, so every resolution treats a
# post-close post alike.
MIN_TOLERANCE_MINUTES = 15

GDELT_URL = "https://data.gdeltproject.org/events/{ymd}.export.CSV.zip"
GDELT_PER_RUN = 30
# A day GDELT still answers 404 for this many days later is a day it never published (2025-06-14..07-01 and six
# others): it goes into gdelt_unavailable.json and is not asked for again. Those days sorted last and took 19 of
# the 30 slots every run (audit 2026-12-05).
GDELT_GIVE_UP_DAYS = 3
# Marks the rows of gdelt_daily.parquet counted with EventRootCode read as text. Before 2026-12-05 the column was
# read as an integer and compared with strings, so the six category counts were 0 on 96% of days. A row without the
# mark has its category counts blanked and is fetched again, newest first, GDELT_PER_RUN a run.
GDELT_FIXED = "gdelt_root_as_text"
GDELT_CATEGORIES = {
    "gdelt_military": ["18", "19", "20"],
    "gdelt_sanctions": ["17"],
    "gdelt_threat": ["13"],
    "gdelt_protest": ["14"],
    "gdelt_force_posture": ["15"],
    "gdelt_diplomatic": ["01", "02", "03", "04", "05", "06", "07", "08"],
}

# Attachments the image step cannot describe. Every URL of a post is checked, not only the end of the joined
# string: 809 video posts and 814 image posts had been given the model's failure text (audit 2026-12-05).
VIDEO_EXTENSIONS = (".mp4", ".qt", ".mov", ".m4v", ".webm")
FAILED_DESCRIPTION = re.compile(r"/var/folders|catpol_dl_|could not be processed", re.I)
REFUSAL = re.compile(r"rate.?limit|limit reached|usage limit|authentication failed|\b(?:401|403|429)\b", re.I)
IMAGE_BATCH = 25  # small, so a refusal stops the step within one batch


def add_market_timing(df: pd.DataFrame) -> pd.DataFrame:
    """time_eastern, during_market_hours and market_period for every post, by the rule the earlier pipeline used
    (it was replaced in March 2026 and nothing wrote these columns after; found 2026-12-05 by the dataset audit):

        during_market   Monday-Friday, 09:30-15:59 ET
        before_market   Monday-Friday, 00:00-09:29 ET
        after_market    Monday-Friday from 16:00 ET, and all of Saturday and Sunday

    Exchange holidays and early closes are NOT taken into account, as before, so old and new rows agree. For the
    actual session a post can move, use the stock project's events table (session, session_timing)."""
    et = pd.to_datetime(df["datetime"], errors="coerce", utc=True).dt.tz_convert(ET)
    minutes = et.dt.hour * 60 + et.dt.minute
    weekday = et.dt.weekday < 5
    during = weekday & (minutes >= 9 * 60 + 30) & (minutes < 16 * 60)
    before = weekday & (minutes < 9 * 60 + 30)
    out = df.copy()
    out["time_eastern"] = et.dt.strftime("%H:%M:%S").where(et.notna())
    out["during_market_hours"] = during.where(et.notna())
    out["market_period"] = pd.Series("after_market", index=df.index).where(~during, "during_market").where(
        ~before, "before_market").where(et.notna())
    return out


def eastern_date(datetimes: pd.Series) -> pd.Series:
    """The post's calendar day in New York (YYYY-MM-DD). Daily prices and GDELT days are joined on this, not on the
    UTC date, which put 20.7% of posts on the wrong day (audit 2026-12-05)."""
    et = pd.to_datetime(datetimes, errors="coerce", utc=True).dt.tz_convert(ET)
    return et.dt.strftime("%Y-%m-%d").where(et.notna())


# ---------------------------------------------------------------------------------------------------------------
# Intraday bars. A cache holds one row per bar: its start (UTC), Close (`price`) and length in minutes (`interval`).
# ---------------------------------------------------------------------------------------------------------------

def _empty_bars() -> pd.DataFrame:
    return pd.DataFrame({"price": pd.Series(dtype="float64"), "interval": pd.Series(dtype="int64")},
                        index=pd.DatetimeIndex([], tz="UTC", name="start"))


def bar_ends(starts, minutes) -> pd.DatetimeIndex:
    """When each bar's Close was known: start + bar length, but never after 16:00 ET (Yahoo's last hourly bar runs
    15:30-16:00). Early closes are not known here; their last bar is taken to end later than it did, which can only
    make a price look older, never newer."""
    starts = pd.DatetimeIndex(pd.to_datetime(starts, utc=True))
    et = starts.tz_convert(ET)
    close = et.normalize() + pd.Timedelta(hours=16)
    end = et + pd.to_timedelta(np.asarray(minutes, dtype="int64"), unit="m")
    return end.where(end <= close, close).tz_convert("UTC")


def clean_legacy_bars(old: pd.DataFrame) -> pd.DataFrame:
    """An intraday cache written before 2026-12-05 (one `price` column, no interval) as bars with an interval.

    Those caches mixed 1-minute, 5-minute and hourly Closes under the same start stamps (audit 2026-12-05): on a day
    with 1-minute bars 92% of the keys at a multiple of 5 minutes held the 5-minute Close (4 minutes later) and most
    hh:30 keys the hourly Close (an hour later). Which bar a key holds cannot be told, so on a day with 1-minute bars
    only the keys off a 5-minute mark are kept, on a day with 5-minute bars the hh:30 keys are dropped, and a day
    with only hh:30 keys is hourly. A kept key is never labelled finer than the bar it came from."""
    if old.empty:
        return _empty_bars()
    price = old["price"] if "price" in old.columns else old.iloc[:, 0]
    starts = pd.DatetimeIndex(pd.to_datetime(price.index, utc=True))
    et = starts.tz_convert(ET)
    minute = np.asarray(et.hour * 60 + et.minute)
    day = pd.Series(et.date)
    off_five = pd.Series(minute % 5 != 0)
    five_not_half = pd.Series((minute % 5 == 0) & (minute % 60 != 30))
    has_1m = off_five.groupby(day).transform("any").to_numpy(dtype=bool)
    has_5m = five_not_half.groupby(day).transform("any").to_numpy(dtype=bool)
    interval = np.where(has_1m, 1, np.where(has_5m, 5, 60))
    keep = np.where(has_1m, off_five.to_numpy(), np.where(has_5m, minute % 60 != 30, True))
    out = pd.DataFrame({"price": price.to_numpy(dtype="float64"), "interval": interval.astype("int64")},
                       index=starts.rename("start"))
    return out[keep & ~np.isnan(out["price"].to_numpy())]


def finest_bars(bars: pd.DataFrame) -> pd.DataFrame:
    """One resolution for each stretch of time, the finest available: a bar is dropped if a finer bar starts inside
    its span. (The old cache let an hourly Close overwrite the 1-minute value at every hh:30.)"""
    if bars.empty:
        return bars
    kept = []
    finer = np.array([], dtype="datetime64[ns]")
    for minutes in sorted(bars["interval"].unique()):
        group = bars[bars["interval"] == minutes].sort_index()
        group = group[~group.index.duplicated(keep="last")]
        starts = group.index.tz_convert("UTC").tz_localize(None).values.astype("datetime64[ns]")
        if len(finer):
            ends = bar_ends(group.index, np.full(len(group), minutes)).tz_localize(None).values.astype("datetime64[ns]")
            pos = np.searchsorted(finer, starts, side="left")
            covered = (pos < len(finer)) & (finer[np.minimum(pos, len(finer) - 1)] < ends)
            group = group[~covered]
            starts = starts[~covered]
        kept.append(group)
        finer = np.sort(np.concatenate([finer, starts]))
    return pd.concat(kept).sort_index()


def merge_bars(cached: pd.DataFrame | None, fresh: list[pd.DataFrame]) -> pd.DataFrame:
    """The cache with this run's bars: a bar fetched now replaces the cached bar of the same start and interval, and
    only the finest resolution is kept for each stretch of time. A cache in the old one-column form is cleaned
    first (clean_legacy_bars)."""
    if cached is not None and not cached.empty and "interval" not in cached.columns:
        cached = clean_legacy_bars(cached)
    frames = [f for f in [cached] + list(fresh) if f is not None and not f.empty]
    if not frames:
        return _empty_bars()
    bars = pd.concat([f[["price", "interval"]] for f in frames])
    bars.index = pd.DatetimeIndex(pd.to_datetime(bars.index, utc=True)).rename("start")
    bars["interval"] = bars["interval"].astype("int64")
    keyed = bars.reset_index().drop_duplicates(subset=["start", "interval"], keep="last").set_index("start")
    return finest_bars(keyed)


def _flat(data: pd.DataFrame) -> pd.DataFrame:
    data = data.droplevel("Ticker", axis=1) if isinstance(data.columns, pd.MultiIndex) else data
    if isinstance(data.columns, pd.MultiIndex):
        data.columns = [c[0] if isinstance(c, tuple) else c for c in data.columns]
    data.columns.name = None
    return data


def fetch_intraday(yf, ticker: str, interval: str, minutes: int, days: int, now: pd.Timestamp,
                   pause: float = 0.0) -> pd.DataFrame:
    """Bars of one interval for the last `days` days. A bar still in progress (ending after `now`) is left out, so a
    run during the session never stores a half-formed Close."""
    chunk = 7 if minutes == 1 else days
    frames = []
    for back in range(days, 0, -chunk):
        # An explicit start inside Yahoo's window. With `period=` yfinance starts a fund younger than the
        # period at its first trading day (IBIT: 2024-01-11), past the 730 days Yahoo serves hourly bars
        # for, and gets nothing (seen 2026-12-03). An empty answer is asked for again: DIA's came back
        # empty once with a TypeError inside yfinance and whole on the next try.
        start = now - pd.Timedelta(days=back)
        end = start + pd.Timedelta(days=chunk)
        if end >= now:
            end = now + pd.Timedelta(days=1)
        data = pd.DataFrame()
        for attempt in range(3):
            data = yf.download(ticker, start=start.strftime("%Y-%m-%d"), end=end.strftime("%Y-%m-%d"),
                               interval=interval, progress=False)
            if not data.empty:
                break
            sleep_time.sleep(5 * (attempt + 1))
        sleep_time.sleep(pause)
        if data.empty:
            continue
        data = _flat(data)
        if "Close" in data.columns:
            frames.append(data[["Close"]].rename(columns={"Close": "price"}))
    if not frames:
        return _empty_bars()
    bars = pd.concat(frames)
    bars.index = pd.DatetimeIndex(pd.to_datetime(bars.index, utc=True)).rename("start")
    bars = bars[~bars.index.duplicated(keep="last")].dropna(subset=["price"])
    bars["interval"] = minutes
    return bars[bar_ends(bars.index, bars["interval"].to_numpy()) <= now]


def intraday_prices(post_dt: pd.Series, bars: pd.DataFrame, prefix: str) -> pd.DataFrame:
    """The five prices around each post, and `{prefix}_resolution`: the coarsest bar behind any of them ("1m", "5m",
    "1h"), empty where there is none.

    Each price is the Close of the latest bar that had ended by post + offset, if it ended within the tolerance. The
    two "after" prices must also come from a bar that ended after the post: with hourly bars the price 5 minutes
    after a post is often unknowable, and is then NaN rather than a price from before the post."""
    post_dt = pd.Series(pd.to_datetime(post_dt, utc=True, errors="coerce"), index=post_dt.index) \
        .astype("datetime64[ns, UTC]")
    out = pd.DataFrame(index=post_dt.index)
    bars = finest_bars(bars) if bars is not None and not bars.empty else _empty_bars()
    if bars.empty:
        for _, suffix in LOOKUPS:
            out[f"{prefix}_{suffix}"] = np.nan
        out[f"{prefix}_resolution"] = None
        return out
    table = pd.DataFrame({
        "end": bar_ends(bars.index, bars["interval"].to_numpy()).astype("datetime64[ns, UTC]"),
        "price": bars["price"].to_numpy(dtype="float64"),
        "interval": bars["interval"].to_numpy(dtype="int64"),
    }).sort_values("end", kind="stable").reset_index(drop=True)
    used = pd.Series(np.nan, index=post_dt.index)
    for offset, suffix in LOOKUPS:
        query = pd.DataFrame({"target": post_dt + pd.Timedelta(minutes=offset), "post": post_dt,
                              "row": post_dt.index}).dropna(subset=["target"]).sort_values("target", kind="stable")
        merged = pd.merge_asof(query, table, left_on="target", right_on="end", direction="backward")
        end_et = merged["end"].dt.tz_convert(ET)
        at_close = ((end_et.dt.hour == 16) & (end_et.dt.minute == 0)).to_numpy()
        minutes = np.maximum(merged["interval"].fillna(0).to_numpy(), MIN_TOLERANCE_MINUTES)
        tolerance = pd.to_timedelta(np.where(at_close, MIN_TOLERANCE_MINUTES, minutes), unit="m")
        ok = merged["end"].notna() & ((merged["target"] - merged["end"]) <= tolerance)
        if offset > 0:
            ok &= merged["end"] > merged["post"]
        rows = merged.loc[ok, "row"].to_numpy()
        column = pd.Series(np.nan, index=post_dt.index)
        column.loc[rows] = merged.loc[ok, "price"].round(2).to_numpy()
        out[f"{prefix}_{suffix}"] = column
        length = pd.Series(np.nan, index=post_dt.index)
        length.loc[rows] = merged.loc[ok, "interval"].to_numpy(dtype="float64")
        used = pd.concat([used, length], axis=1).max(axis=1)
    out[f"{prefix}_resolution"] = used.map(lambda m: RESOLUTION.get(int(m)) if pd.notna(m) else None)
    return out


def _order_market_columns(df: pd.DataFrame) -> pd.DataFrame:
    """Each ticker's columns together (open, close, the five prices, resolution), where the market block was."""
    wanted = []
    for prefix in TS_TICKERS.values():
        names = [f"{prefix}_open", f"{prefix}_close"] + [f"{prefix}_{s}" for _, s in LOOKUPS] + [f"{prefix}_resolution"]
        wanted += [c for c in names if c in df.columns]
    if not wanted:
        return df
    first = min(list(df.columns).index(c) for c in wanted)
    rest = [c for c in df.columns if c not in wanted]
    return df[rest[:first] + wanted + rest[first:]]


def daily_by_eastern_day(daily: pd.DataFrame, min_date: str, now_et: pd.Timestamp) -> pd.DataFrame:
    """Open and Close for every calendar day from `min_date` to today (ET). A weekend or holiday takes the latest
    session, as before. Today's bar counts only once the session has closed, and a weekday after the latest bar
    (today before the close) gets nothing rather than yesterday's session (audit 2026-12-05)."""
    today = now_et.strftime("%Y-%m-%d")
    daily = _flat(daily.copy())
    daily.index = pd.to_datetime(daily.index).strftime("%Y-%m-%d")
    if now_et.hour * 60 + now_et.minute < 16 * 60 + 30:
        daily = daily[daily.index < today]
    days = pd.date_range(min_date, today)
    labels = days.strftime("%Y-%m-%d")
    full = daily[["Open", "Close"]].reindex(labels).ffill()
    if not daily.empty:
        full.loc[(labels > daily.index.max()) & (days.weekday < 5)] = np.nan
    return full


def add_market_data(updated: pd.DataFrame, log: logging.Logger, checkpoint_dir: Path, tag: str = "[TruthSocial]",
                    minute_days: int = 7, pause: float = 0.0) -> pd.DataFrame:
    """Daily open/close by the post's Eastern day, and the five intraday prices per ticker. `minute_days` (up to 28)
    reaches further back for 1-minute bars, a request a week a ticker; `pause` spaces the Yahoo requests."""
    try:
        import yfinance as yf
    except ImportError:
        log.warning(f"{tag} yfinance not installed, skipping stock data")
        return updated

    updated = updated.copy()
    post_dt = pd.to_datetime(updated["datetime"], utc=True, errors="coerce")
    post_day = eastern_date(updated["datetime"])
    now = pd.Timestamp.now(tz="UTC")
    now_et = now.tz_convert(ET)
    min_date = post_day.dropna().min()
    intervals = [(name, minutes, minute_days if minutes == 1 else days) for name, minutes, days in INTRADAY]

    for yf_ticker, col_prefix in TS_TICKERS.items():
        try:
            daily = pd.DataFrame()
            for attempt in range(3):  # an empty answer is asked for again (see fetch_intraday)
                # `end` is exclusive: through today, since the job runs after the close (it was today, so a post
                # dated today got yesterday's open and close until the next run).
                daily = yf.download(yf_ticker, start=min_date,
                                    end=(now_et + pd.Timedelta(days=1)).strftime("%Y-%m-%d"), progress=False)
                if not daily.empty:
                    break
                sleep_time.sleep(5 * (attempt + 1))
            sleep_time.sleep(pause)
            if not daily.empty:
                daily_full = daily_by_eastern_day(daily, min_date, now_et)
                updated[f"{col_prefix}_open"] = post_day.map(daily_full["Open"]).round(2)
                updated[f"{col_prefix}_close"] = post_day.map(daily_full["Close"]).round(2)

            intraday_cache = checkpoint_dir / f"{col_prefix}_intraday.parquet"
            fresh = [fetch_intraday(yf, yf_ticker, name, minutes, days, now, pause=pause)
                     for name, minutes, days in intervals]
            cached = pd.read_parquet(intraday_cache) if intraday_cache.exists() else None
            bars = merge_bars(cached, fresh)
            if not bars.empty:
                intraday_cache.parent.mkdir(parents=True, exist_ok=True)
                bars.to_parquet(intraday_cache)
            prices = intraday_prices(post_dt, bars, col_prefix)
            updated = pd.concat([updated.drop(columns=[c for c in prices.columns if c in updated.columns]), prices],
                                axis=1)
            log.info(f"{tag} Merged {yf_ticker} ({col_prefix}) data")
        except Exception as e:
            log.warning(f"{tag} Could not merge {yf_ticker}: {e}")
    return _order_market_columns(updated)


# ---------------------------------------------------------------------------------------------------------------
# GDELT
# ---------------------------------------------------------------------------------------------------------------

def gdelt_day_counts(content: bytes, date_str: str) -> dict | None:
    """One day's US-involved event counts from a GDELT 1.0 daily export (the zip's bytes); None if there are none.
    EventRootCode (column 28) is read as text: read as an integer it never matched "18" (audit 2026-12-05)."""
    zf = zipfile.ZipFile(io.BytesIO(content))
    with zf.open(zf.namelist()[0]) as handle:
        events = pd.read_csv(handle, sep="\t", header=None, usecols=[7, 17, 28, 29, 30, 34],
                             dtype={7: str, 17: str, 28: str}, quoting=csv.QUOTE_NONE, on_bad_lines="skip",
                             low_memory=False)
    us = events[(events[7] == "USA") | (events[17] == "USA")]
    if us.empty:
        return None
    root = us[28].astype(str).str.strip().str.zfill(2)
    quad = pd.to_numeric(us[29], errors="coerce")
    goldstein = pd.to_numeric(us[30], errors="coerce")
    tone = pd.to_numeric(us[34], errors="coerce")
    row = {"date": date_str}
    for column, codes in GDELT_CATEGORIES.items():
        row[column] = int(root.isin(codes).sum())
    row.update({
        "gdelt_material_conflict": int((quad == 4).sum()),
        "gdelt_verbal_conflict": int((quad == 3).sum()),
        "gdelt_material_cooperation": int((quad == 2).sum()),
        "gdelt_verbal_cooperation": int((quad == 1).sum()),
        "gdelt_goldstein_avg": round(goldstein.mean(), 2) if goldstein.notna().any() else 0,
        "gdelt_avg_tone": round(tone.mean(), 2) if tone.notna().any() else 0,
        "gdelt_total_events": int(len(us)),
        GDELT_FIXED: True,
    })
    return row


def fetch_gdelt_days(dates: list[str], log: logging.Logger, tag: str = "[TruthSocial]", pause: float = 1.0,
                     today: str | None = None) -> tuple[list[dict], list[str]]:
    """Counts for each date from GDELT's public daily files, a request every `pause` seconds. Returns the rows and
    the dates GDELT will never serve (still 404 GDELT_GIVE_UP_DAYS after the day). A 401, 403 or 429 is a refusal:
    nothing more is asked of GDELT that run."""
    today = today or pd.Timestamp.now(tz=ET).strftime("%Y-%m-%d")
    give_up = (pd.Timestamp(today) - pd.Timedelta(days=GDELT_GIVE_UP_DAYS)).strftime("%Y-%m-%d")
    rows, unavailable = [], []
    session = requests.Session()
    session.headers["User-Agent"] = USER_AGENT
    for date_str in dates:
        try:
            sleep_time.sleep(pause)
            resp = session.get(GDELT_URL.format(ymd=date_str.replace("-", "")), timeout=60)
            if resp.status_code in (401, 403, 429):
                log.warning(f"{tag} GDELT refused ({resp.status_code}); asking nothing more this run")
                break
            if resp.status_code == 404 and date_str < give_up:
                unavailable.append(date_str)
                continue
            if resp.status_code != 200:
                continue
            row = gdelt_day_counts(resp.content, date_str)
            if row is None:
                continue
            rows.append(row)
            log.info(f"{tag} GDELT {date_str}: {row['gdelt_total_events']} events")
        except Exception as e:
            log.warning(f"{tag} GDELT fetch failed for {date_str}: {e}")
    return rows, unavailable


def gdelt_derived(gdelt: pd.DataFrame) -> pd.DataFrame:
    """The _pct, _zscore and _delta columns, over the whole cache. A day counted before the EventRootCode fix has its
    six category counts blanked here, not published as the zeros they were."""
    gd = gdelt.sort_values("date").reset_index(drop=True).copy()
    stale = ~gd[GDELT_FIXED].fillna(False).astype(bool) if GDELT_FIXED in gd.columns else pd.Series(True, gd.index)
    for col in GDELT_CATEGORIES:
        gd[col] = gd[col].astype("float64").where(~stale)
    for col in ["gdelt_military", "gdelt_sanctions", "gdelt_threat", "gdelt_protest", "gdelt_force_posture",
                "gdelt_diplomatic"]:
        gd[col + "_pct"] = (gd[col] / gd["gdelt_total_events"] * 100).round(2)
    for col in ["gdelt_military", "gdelt_sanctions", "gdelt_threat", "gdelt_protest", "gdelt_material_conflict"]:
        mean = gd[col].mean()
        std = gd[col].std()
        gd[col + "_zscore"] = ((gd[col] - mean) / std).round(2) if std > 0 else 0
    for col in ["gdelt_military", "gdelt_sanctions", "gdelt_threat", "gdelt_protest", "gdelt_material_conflict",
                "gdelt_goldstein_avg", "gdelt_avg_tone"]:
        gd[col + "_delta"] = gd[col].diff().round(2)
    return gd


def add_gdelt(updated: pd.DataFrame, log: logging.Logger, checkpoint_dir: Path, tag: str = "[TruthSocial]",
              per_run: int | None = GDELT_PER_RUN, pause: float = 1.0) -> pd.DataFrame:
    """GDELT counts for each post's Eastern day, fetching up to `per_run` days a run (None: all), newest first."""
    updated = updated.copy()
    try:
        gdelt_cache = checkpoint_dir / "gdelt_daily.parquet"
        unavailable_path = checkpoint_dir / "gdelt_unavailable.json"
        gdelt_existing = pd.read_parquet(gdelt_cache) if gdelt_cache.exists() else pd.DataFrame()
        unavailable = set(json.loads(unavailable_path.read_text())) if unavailable_path.exists() else set()
        if not gdelt_existing.empty:
            gdelt_existing = gdelt_existing[[c for c in gdelt_existing.columns
                                             if not c.endswith(("_pct", "_zscore", "_delta"))]].copy()
            if GDELT_FIXED not in gdelt_existing.columns:
                gdelt_existing[GDELT_FIXED] = False
            gdelt_existing[GDELT_FIXED] = gdelt_existing[GDELT_FIXED].fillna(False).astype(bool)

        post_day = eastern_date(updated["datetime"])
        fixed = set(gdelt_existing.loc[gdelt_existing[GDELT_FIXED], "date"]) if not gdelt_existing.empty else set()
        missing_dates = sorted(set(post_day.dropna()) - fixed - unavailable)

        if missing_dates:
            keep = len(missing_dates) if per_run is None else max(0, min(per_run, len(missing_dates)))
            todo = missing_dates[len(missing_dates) - keep:]
            log.info(f"{tag} Fetching GDELT data for {len(todo)} of {len(missing_dates)} missing or stale dates...")
            new_rows, gone = fetch_gdelt_days(todo, log, tag=tag, pause=pause)
            if gone:
                unavailable |= set(gone)
                checkpoint_dir.mkdir(parents=True, exist_ok=True)
                unavailable_path.write_text(json.dumps(sorted(unavailable), indent=0))
                log.info(f"{tag} GDELT has no file for {len(gone)} dates; they are not asked for again")
            if new_rows:
                gdelt_existing = pd.concat([gdelt_existing, pd.DataFrame(new_rows)], ignore_index=True)
                gdelt_existing = gdelt_existing.drop_duplicates(subset=["date"], keep="last")
                gdelt_existing[GDELT_FIXED] = gdelt_existing[GDELT_FIXED].fillna(False).astype(bool)

        if not gdelt_existing.empty:
            checkpoint_dir.mkdir(parents=True, exist_ok=True)
            gdelt_existing.sort_values("date").reset_index(drop=True).to_parquet(gdelt_cache, index=False)
            gd = gdelt_derived(gdelt_existing)
            gd_indexed = gd.set_index("date")
            gdelt_cols = [c for c in gd.columns if c not in ("date", GDELT_FIXED)]
            for col in gdelt_cols:
                updated[col] = post_day.map(gd_indexed[col])
            log.info(f"{tag} Merged {len(gdelt_cols)} GDELT columns")
    except Exception as e:
        log.warning(f"{tag} Could not merge GDELT data: {e}")
    return updated


# ---------------------------------------------------------------------------------------------------------------
# Image descriptions
# ---------------------------------------------------------------------------------------------------------------

def first_image_url(media: str) -> str:
    """The first attachment that is not a video, or "" if every one is."""
    for url in str(media or "").split(";"):
        url = url.strip()
        if url and not url.lower().split("?")[0].endswith(VIDEO_EXTENSIONS):
            return url
    return ""


def images_to_describe(updated: pd.DataFrame) -> pd.DataFrame:
    """Posts since 2024-11-05 with an image and no description yet. Only an empty description is ever filled, so a
    description already written is never replaced."""
    alt = updated["image_alt_text"] if "image_alt_text" in updated.columns else pd.Series("", index=updated.index)
    image = updated["media_urls"].fillna("").map(first_image_url)
    when = pd.to_datetime(updated["datetime"], errors="coerce", utc=True)
    return updated[(image.str.len() > 0) & (alt.fillna("").str.len() == 0)
                   & (when >= pd.Timestamp("2024-11-05", tz="UTC"))]


def describe_images(updated: pd.DataFrame, log: logging.Logger, tag: str = "[TruthSocial]") -> pd.DataFrame:
    """Alt-text for new images on the Claude subscription (lib/labeler.py): IMAGES_PER_RUN a run, newest first, in
    batches of IMAGE_BATCH, stopping at the first refusal."""
    updated = updated.copy()
    if "image_alt_text" not in updated.columns:
        updated["image_alt_text"] = ""
    # A stored failure reply is no description: emptied, so the image is asked for again and a video stays empty.
    failed = updated["image_alt_text"].fillna("").astype(str).str.contains(FAILED_DESCRIPTION)
    if failed.any():
        updated.loc[failed, "image_alt_text"] = ""
        log.info(f"{tag} Emptied {int(failed.sum())} image descriptions that were the model's failure text")
    try:
        import cat_pol as pol

        from lib import labeler

        needs_summary = images_to_describe(updated)
        if len(needs_summary) > labeler.IMAGES_PER_RUN:
            # A few seconds an image on the subscription: a backlog is worked off a run at a time, newest first,
            # so it never holds up the labels and market facts that follow.
            log.info(f"{tag} {len(needs_summary)} images wait; describing the newest {labeler.IMAGES_PER_RUN} this run")
        when = pd.to_datetime(needs_summary["datetime"], errors="coerce", utc=True)
        needs_summary = needs_summary.assign(_when=when).sort_values("_when", ascending=False) \
            .head(labeler.IMAGES_PER_RUN).drop(columns="_when")
        if len(needs_summary) == 0:
            log.info(f"{tag} No new images to summarize")
            return updated
        log.info(f"{tag} Summarizing {len(needs_summary)} new images...")
        written = rejected = 0
        for batch_start in range(0, len(needs_summary), IMAGE_BATCH):
            batch = needs_summary.iloc[batch_start:batch_start + IMAGE_BATCH]
            try:
                result = pol.summarize(
                    input_data=[first_image_url(media) for media in batch["media_urls"].tolist()],
                    format="alt-text",
                    tone=None,
                    user_model=labeler.MODEL,
                    model_source=labeler.SOURCE,
                    description="Images posted by Donald Trump on Truth Social",
                    thinking_budget=labeler.THINKING_BUDGET,
                    max_workers=labeler.WORKERS,
                )
            except Exception as e:
                log.warning(f"{tag} Image batch failed: {e}; the rest wait for the next run")
                break
            errors = result["error_message"].fillna("").astype(str) if "error_message" in result.columns \
                else pd.Series(dtype=str)
            refusals = [e for e in errors if REFUSAL.search(e)]
            if len(result) != len(batch) and not refusals:
                # cat_pol drops an image it could not download, so the replies no longer line up with the posts
                # (seen in its _download_urls, 2026-12-05): write none of them rather than describe the wrong post.
                log.warning(f"{tag} Image batch {batch_start // IMAGE_BATCH + 1}: {len(result)} replies for "
                            f"{len(batch)} images; none written, the batch waits for the next run")
                continue
            described = 0
            for i, (orig_idx, _) in enumerate(batch.iterrows()):
                if i < len(result) and result.iloc[i].get("processing_status") == "success":
                    summary = str(result.iloc[i].get("summary", "") or "")
                    # The model's own failure text ("a file path '/var/folders/...'") is not a description. It is
                    # left empty so the image is asked for again (1,623 were published; audit 2026-12-05).
                    if not summary.strip() or FAILED_DESCRIPTION.search(summary):
                        rejected += 1
                        continue
                    updated.at[orig_idx, "image_alt_text"] = summary
                    described += 1
            written += described
            log.info(f"{tag} Image batch {batch_start // IMAGE_BATCH + 1}: {described} of {len(batch)} described")
            if described == 0 or refusals:
                # A usage limit or a dead key: every later batch would fail the same way and spend the window the
                # cloud routines share (a run on 2026-12-04 took 7.5 h like this; audit 2026-12-05).
                reason = refusals[0][:200] if refusals else "no image in the batch was described"
                log.warning(f"{tag} Stopping the image step: {reason}")
                break
        log.info(f"{tag} Images: {written} described, {rejected} failure replies left empty")
    except Exception as e:
        log.warning(f"{tag} Could not summarize images: {e}")
    return updated


def enrich_truthsocial_media(
    updated: pd.DataFrame,
    log: logging.Logger,
    checkpoint_dir: Path,
    hf_api_key: str | None,
    tag: str = "[TruthSocial]",
) -> pd.DataFrame:
    """Add market, GDELT, and alt-text enrichments to a Truth Social dataset."""
    updated = add_market_timing(updated)
    updated = add_market_data(updated, log, checkpoint_dir, tag=tag)
    updated = add_gdelt(updated, log, checkpoint_dir, tag=tag)
    updated = describe_images(updated, log, tag=tag)
    return updated
