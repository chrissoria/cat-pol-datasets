"""Truth Social enrichment and labelling: the fixes of the 2026-12-05 audit. No network, no labeller."""

import io
import logging
import sys
import types
import zipfile

import numpy as np
import pandas as pd
import pytest

import classify_truthsocial
import enrich_truthsocial_media as enrich
import pull_truthsocial

log = logging.getLogger("test_truthsocial")


def bars(rows):
    """[(start ET 'YYYY-MM-DD HH:MM', price, minutes)] as a bar table."""
    starts = pd.DatetimeIndex([pd.Timestamp(s, tz=enrich.ET) for s, _, _ in rows]).tz_convert("UTC")
    return pd.DataFrame({"price": [p for _, p, _ in rows], "interval": [m for _, _, m in rows]},
                        index=starts.rename("start"))


def posts(*times_et):
    return pd.Series([pd.Timestamp(t, tz=enrich.ET).tz_convert("UTC") for t in times_et])


# --- intraday prices ----------------------------------------------------------------------------------------------

def test_bar_end_is_start_plus_length_but_never_after_the_close():
    ends = enrich.bar_ends(bars([("2025-12-23 09:30", 1, 60), ("2025-12-23 15:30", 1, 60),
                                 ("2025-12-23 10:14", 1, 1)]).index, [60, 60, 1]).tz_convert(enrich.ET)
    assert [e.strftime("%H:%M") for e in ends] == ["10:30", "16:00", "10:15"]


def test_hourly_close_is_not_used_before_the_hour_has_ended():
    # The audit's example: a post at 09:45 ET; the 09:30 bar's Close is the price at 10:30, 45 minutes later.
    hourly = bars([("2025-12-22 15:30", 6870.0, 60), ("2025-12-23 09:30", 6881.21, 60),
                   ("2025-12-23 10:30", 6894.30, 60), ("2025-12-23 11:30", 6899.93, 60)])
    got = enrich.intraday_prices(posts("2025-12-23 09:45:21"), hourly, "sp500").iloc[0]
    assert np.isnan(got["sp500_at_post"]) and np.isnan(got["sp500_5min_before"])
    assert np.isnan(got["sp500_5min_after"])            # nothing ended between the post and 5 minutes on
    assert got["sp500_1hr_after"] == 6881.21            # the 09:30 bar ended at 10:30, inside the hour after
    assert got["sp500_resolution"] == "1h"
    closing = bars([("2025-12-23 14:30", 6900.0, 60), ("2025-12-23 15:30", 6910.0, 60)])
    after_close = enrich.intraday_prices(posts("2025-12-23 16:10", "2025-12-23 16:40"), closing, "sp500")
    assert list(after_close["sp500_at_post"].fillna(0)) == [6910.0, 0]   # the close counts for 15 minutes only
    later = enrich.intraday_prices(posts("2025-12-23 11:00"), hourly, "sp500").iloc[0]
    assert later["sp500_at_post"] == 6881.21            # price at 10:30, the latest known at 11:00
    assert later["sp500_1hr_after"] == 6894.30


def test_minute_bars_give_the_price_at_each_time_and_nan_overnight():
    day = [(f"2026-11-20 10:{m:02d}", 100 + m, 1) for m in range(0, 30)]
    got = enrich.intraday_prices(posts("2026-11-20 10:10:30"), bars(day), "qqq").iloc[0]
    assert got["qqq_at_post"] == 109          # bar 10:09-10:10
    assert got["qqq_5min_before"] == 104      # bar 10:04-10:05
    assert got["qqq_5min_after"] == 114       # bar 10:14-10:15
    assert np.isnan(got["qqq_1hr_before"]) and np.isnan(got["qqq_1hr_after"])  # 09:10 and 11:10: no bar near
    assert got["qqq_resolution"] == "1m"


def test_a_post_before_the_first_bar_gets_no_after_price():
    # A forward merge with no tolerance gave every 2022 post the first cached bar's price (May 2023).
    first = bars([("2023-05-05 09:30", 4118.2, 60), ("2023-05-05 10:30", 4123.3, 60)])
    got = enrich.intraday_prices(posts("2022-06-01 12:00", "2022-06-01 22:00"), first, "sp500")
    assert got.drop(columns="sp500_resolution").isna().all().all()
    assert got["sp500_resolution"].isna().all()


def test_legacy_cache_drops_keys_that_may_hold_a_coarser_close():
    old = bars([("2026-11-20 10:29", 1.0, 0), ("2026-11-20 10:30", 9.0, 0), ("2026-11-20 10:31", 2.0, 0),
                ("2026-11-20 10:35", 9.0, 0), ("2026-11-20 10:36", 3.0, 0),           # a 1-minute day
                ("2026-08-03 10:25", 4.0, 0), ("2026-08-03 10:30", 9.0, 0),           # a 5-minute day
                ("2024-03-01 09:30", 5.0, 0), ("2024-03-01 10:30", 6.0, 0)])[["price"]]  # an hourly day
    got = enrich.clean_legacy_bars(old)
    kept = {k.tz_convert(enrich.ET).strftime("%Y-%m-%d %H:%M"): (p, m) for k, p, m in
            zip(got.index, got["price"], got["interval"])}
    assert kept == {"2026-11-20 10:29": (1.0, 1), "2026-11-20 10:31": (2.0, 1), "2026-11-20 10:36": (3.0, 1),
                    "2026-08-03 10:25": (4.0, 5), "2024-03-01 09:30": (5.0, 60), "2024-03-01 10:30": (6.0, 60)}


def test_finest_resolution_wins_and_a_fresh_bar_replaces_the_cached_one():
    cached = bars([("2026-11-20 10:30", 9.0, 60), ("2026-11-20 10:30", 1.0, 1), ("2026-11-20 10:31", 2.0, 1),
                   ("2026-11-20 14:30", 7.0, 60)])
    fresh = [bars([("2026-11-20 10:31", 2.5, 1)])]
    got = enrich.merge_bars(cached, fresh)
    as_et = {k.tz_convert(enrich.ET).strftime("%H:%M"): (p, m) for k, p, m in
             zip(got.index, got["price"], got["interval"])}
    # the hourly 10:30 bar spans 1-minute bars and goes; the 14:30 one spans none and stays
    assert as_et == {"10:30": (1.0, 1), "10:31": (2.5, 1), "14:30": (7.0, 60)}


def test_daily_prices_by_eastern_day():
    daily = pd.DataFrame({"Open": [10.0, 11.0], "Close": [10.5, 11.5]},
                         index=pd.to_datetime(["2026-12-03", "2026-12-04"]))
    full = enrich.daily_by_eastern_day(daily, "2026-12-03", pd.Timestamp("2026-12-07 12:00", tz=enrich.ET))
    assert full.loc["2026-12-05", "Close"] == 11.5   # Saturday: the latest session
    assert np.isnan(full.loc["2026-12-07", "Close"])  # Monday before the close: not Friday's session
    assert enrich.eastern_date(pd.Series(["2026-10-30T02:12:03.000Z"])).iloc[0] == "2026-10-29"


# --- GDELT ----------------------------------------------------------------------------------------------------------

def gdelt_zip(rows):
    lines = []
    for actor1, actor2, root, quad in rows:
        cells = [""] * 58
        cells[7], cells[17], cells[28], cells[29], cells[30], cells[34] = actor1, actor2, root, str(quad), "1.0", "-2"
        lines.append("\t".join(cells))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("20241204.export.CSV", "\n".join(lines) + "\n")
    return buf.getvalue()


def test_gdelt_root_code_is_read_as_text():
    # All-numeric root codes made pandas read the column as integers, and "18" never matched 18.
    content = gdelt_zip([("USA", "", "18", 4), ("", "USA", "01", 1), ("USA", "IRN", "17", 4), ("FRA", "DEU", "18", 4)])
    row = enrich.gdelt_day_counts(content, "2024-12-04")
    assert row["gdelt_military"] == 1 and row["gdelt_diplomatic"] == 1 and row["gdelt_sanctions"] == 1
    assert row["gdelt_material_conflict"] == 2 and row["gdelt_total_events"] == 3
    assert row[enrich.GDELT_FIXED] is True


class FakeResponse:
    def __init__(self, status, content=b""):
        self.status_code, self.content = status, content


def test_gdelt_remembers_days_it_never_published_and_stops_at_a_refusal(monkeypatch):
    answers = {"20250620": FakeResponse(404), "20261204": FakeResponse(404), "20261203": FakeResponse(429),
               "20261202": FakeResponse(200, gdelt_zip([("USA", "", "18", 4)]))}
    asked = []

    class Session:
        headers = {}

        def get(self, url, timeout):
            day = url.rsplit("/", 1)[1][:8]
            asked.append(day)
            return answers[day]

    monkeypatch.setattr(enrich.requests, "Session", Session)
    rows, gone = enrich.fetch_gdelt_days(["2025-06-20", "2026-12-04", "2026-12-03", "2026-12-02"], log,
                                         pause=0, today="2026-12-05")
    assert gone == ["2025-06-20"]             # 2026-12-04 may still be published
    assert asked == ["20250620", "20261204", "20261203"] and rows == []


def test_gdelt_stale_rows_are_blanked_and_fetched_again(tmp_path, monkeypatch):
    old = pd.DataFrame({"date": ["2024-12-03", "2024-12-04"], "gdelt_total_events": [100, 200]})
    for col in enrich.GDELT_CATEGORIES:
        old[col] = 0
    for col in ["gdelt_material_conflict", "gdelt_verbal_conflict", "gdelt_material_cooperation",
                "gdelt_verbal_cooperation", "gdelt_goldstein_avg", "gdelt_avg_tone"]:
        old[col] = 1
    old.to_parquet(tmp_path / "gdelt_daily.parquet", index=False)
    (tmp_path / "gdelt_unavailable.json").write_text('["2024-12-02"]')
    asked = []

    def fetch(dates, log, tag, pause):
        asked.extend(dates)
        row = {c: 5 for c in enrich.GDELT_CATEGORIES} | {"date": "2024-12-04", "gdelt_total_events": 50,
                                                          enrich.GDELT_FIXED: True}
        return [row], []

    monkeypatch.setattr(enrich, "fetch_gdelt_days", fetch)
    df = pd.DataFrame({"datetime": ["2024-12-03T15:00:00Z", "2024-12-04T15:00:00Z", "2024-12-02T15:00:00Z"]})
    out = enrich.add_gdelt(df, log, tmp_path, per_run=1)
    assert asked == ["2024-12-04"]                     # newest stale day; the unavailable day is skipped
    assert out.loc[1, "gdelt_military"] == 5
    assert np.isnan(out.loc[0, "gdelt_military"])      # still stale: no zero published
    assert out.loc[0, "gdelt_total_events"] == 100     # the counts that were right stay


# --- image descriptions -------------------------------------------------------------------------------------------

def test_first_image_url_checks_every_attachment():
    assert enrich.first_image_url("https://x/a.mp4; https://x/b.jpg") == "https://x/b.jpg"
    assert enrich.first_image_url("https://x/a.jpg; https://x/b.mp4") == "https://x/a.jpg"
    assert enrich.first_image_url("https://x/a.qt") == ""
    assert enrich.first_image_url("https://x/a.mp4; https://x/b.MP4") == ""


def image_table():
    return pd.DataFrame({
        "datetime": ["2026-12-05T10:00:00Z", "2026-12-05T09:00:00Z", "2026-12-05T08:00:00Z", "2026-12-04T08:00:00Z",
                     "2025-03-03T08:00:00Z"],
        "media_urls": ["https://x/1.jpg", "https://x/2.png; https://x/2.mp4", "https://x/3.mp4", "https://x/4.jpg",
                       "https://x/5.mp4"],
        "image_alt_text": ["", "", "", "kept as it is",
                           "The provided text does not contain ... '/var/folders/89/T/catpol_dl_x/file_0001.mp4'"],
    })


def test_image_step_fills_only_empty_rows_and_rejects_failure_text(monkeypatch):
    calls = []

    def summarize(input_data, **kwargs):
        calls.append(list(input_data))
        return pd.DataFrame({"summary": ["A flag.", "The provided text ... file path '/var/folders/x/catpol_dl_1'"],
                             "processing_status": ["success", "success"], "error_message": ["", ""]})

    monkeypatch.setitem(sys.modules, "cat_pol", types.SimpleNamespace(summarize=summarize))
    out = enrich.describe_images(image_table(), log)
    assert calls == [["https://x/1.jpg", "https://x/2.png"]]   # the video-only post is not sent
    assert list(out["image_alt_text"]) == ["A flag.", "", "", "kept as it is", ""]  # failure text emptied


def test_image_step_stops_at_the_first_refusal(monkeypatch):
    calls = []
    table = pd.concat([image_table().iloc[[0]]] * 60, ignore_index=True)

    def summarize(input_data, **kwargs):
        calls.append(len(input_data))
        return pd.DataFrame({"summary": [""] * len(input_data), "processing_status": ["error"] * len(input_data),
                             "error_message": ["rate-limited: five_hour limit reached"] * len(input_data)})

    monkeypatch.setitem(sys.modules, "cat_pol", types.SimpleNamespace(summarize=summarize))
    out = enrich.describe_images(table, log)
    assert calls == [enrich.IMAGE_BATCH]
    assert (out["image_alt_text"] == "").all()


# --- classification -----------------------------------------------------------------------------------------------

def test_classification_is_capped_newest_first_and_stops_when_nothing_is_labelled(monkeypatch, tmp_path):
    n = 80
    table = pd.DataFrame({
        "datetime": [f"2026-12-0{1 + i % 5}T{i % 24:02d}:00:00Z" for i in range(n)],
        "text": ["A long enough post about tariffs and trade." for _ in range(n)],
        "cat_other": [np.nan] * (n - 1) + [1.0],
    })
    calls = []

    def classify(input_data, **kwargs):
        calls.append(len(input_data))
        ok = len(calls) == 1
        out = {"processing_status": ["success" if ok else "error"] * len(input_data)}
        for i in range(1, 10):
            out[f"category_{i}_consensus"] = [1 if ok else None] * len(input_data)
        return pd.DataFrame(out)

    monkeypatch.setitem(sys.modules, "cat_pol", types.SimpleNamespace(classify=classify))
    monkeypatch.setattr(classify_truthsocial, "CLASSIFY_PER_RUN", 60)
    out = classify_truthsocial.classify_truthsocial_posts(table, log, tmp_path, None)
    assert calls == [25, 25]                       # capped at 60, stopped after the chunk with nothing labelled
    assert out["cat_model"].notna().sum() == 25
    assert out.loc[n - 1, "cat_other"] == 1.0      # an existing label is untouched


# --- pull ---------------------------------------------------------------------------------------------------------

def test_links_come_from_the_text():
    text = "RT: https://truthsocial.com/users/realDonaldTrump/statuses/109922755039304611I AM YOUR VOICE. " \
           "See:https://www.wsj.com/opinion/x-04608ab0, and https://a.com/b."
    assert pull_truthsocial.post_links(text) == ("https://truthsocial.com/users/realDonaldTrump/statuses/"
                                                 "109922755039304611; https://www.wsj.com/opinion/x-04608ab0; "
                                                 "https://a.com/b")
    assert pull_truthsocial.post_links("no link") == ""


@pytest.mark.parametrize("when, president, elect", [
    ("2024-11-05T23:00:00.000Z", False, False),   # election day, result not known
    ("2024-11-06T15:00:00.000Z", False, True),
    ("2025-01-20T13:17:00.000Z", False, True),    # inauguration morning, before noon ET
    ("2025-01-20T17:00:00.000Z", True, False),
])
def test_presidency_is_decided_by_the_moment(when, president, elect):
    assert pull_truthsocial.is_president(when) is president
    assert pull_truthsocial.is_president_elect(when) is elect
