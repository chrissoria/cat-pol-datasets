"""pull_presidential_speeches adds only the speeches the table lacks; the builder's tidying is the same every run."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd

import build_presidential_speeches_dataset as build
import pull_presidential_speeches as pull

TABLE = """<table>
<tr><td><strong>Donald J. Trump - II</strong></td><td><em>2025-present</em></td>
<td><a href="https://www.presidency.ucsb.edu/documents/address-before-joint-session-the-congress-4">2025</a>*</td>
<td><a href="https://www.presidency.ucsb.edu/documents/address-before-joint-session-the-congress-the-state-the-union-31">2026</a></td></tr>
<tr><td><strong>Joseph R. Biden</strong></td><td><em>2021-2025</em></td>
<td><a href="https://www.presidency.ucsb.edu/documents/address-before-joint-session-the-congress-3">2021</a>*</td>
<td><a href="https://www.presidency.ucsb.edu/documents/sotu-2024">2024</a></td></tr>
<tr><td><strong>William Howard Taft</strong></td><td><a href="/documents/third-annual-message-17">1911</a>*</td></tr>
</table>"""

LIST = """<div class="views-row"><span class="date-display-single" content="2025-01-20T00:00:00+00:00">January 20, 2025</span>
<div class="field-title"><p><a href="/documents/inaugural-address-54">Inaugural Address</a></p></div></div>"""

PAGE = """<span class="date-display-single" content="2026-02-24T21:00:00+00:00">February 24, 2026</span>
<h3 class="diet-title">Donald J. Trump (2nd Term)</h3>
<div class="field-ds-doc-title">Address Before a Joint Session of the Congress on the State of the Union</div>
<div class="field-docs-content"><p>The President.</p><p>Well, thank you. [<i>Laughter</i>]</p></div>
<div class="group-meta"><a>Presidential</a><a>State of the Union Addresses</a></div>"""


def existing():
    return pd.DataFrame([
        {"date": "2024-03-07", "speaker": "Joseph R. Biden", "party": "", "speech_type": "State of the Union",
         "title": "State of the Union Address (2024)", "text": "Folks—[ ]. Thank you.", "url": "", "year": 2024},
        {"date": "2025-01-20", "speaker": "Donald J. Trump (2nd Term)", "party": "Republican", "speech_type": "Inaugural Address",
         "title": "Inaugural Address", "text": "Thank you. [\nApplause\n] Wow.",
         "url": "https://www.presidency.ucsb.edu/documents/inaugural-address-54", "year": 2025},
        {"date": "1790-01-08", "speaker": "George Washington", "party": "None", "speech_type": "State of the Union",
         "title": "State of the Union Address (1790)", "text": "Fellow-Citizens", "url": "", "year": 1790},
    ])


def test_the_table_of_annual_messages_is_read_with_its_first_year_marks():
    links = pull.annual_message_links(TABLE)
    assert [(link["year"], link["first_year"]) for link in links] == [(2025, True), (2026, False), (2021, True), (2024, False), (1911, False)]
    assert links[4]["url"] == "https://www.presidency.ucsb.edu/documents/third-annual-message-17"


def test_only_speeches_the_table_lacks_are_asked_for():
    want = pull.wanted(existing(), pull.annual_message_links(TABLE), pull.listed_documents(LIST))
    # 2025 and 2026 are newer than the newest annual message; 2021 is a first-year address the table lacks;
    # the 2024 address is held (by year), Taft's "*" is not a first-year mark, and the inaugural is held (by url).
    assert [(source, link["url"].rsplit("/", 1)[-1]) for source, link in want] == [
        ("annual", "address-before-joint-session-the-congress-4"),
        ("annual", "address-before-joint-session-the-congress-the-state-the-union-31"),
        ("annual", "address-before-joint-session-the-congress-3")]


def test_a_speech_page_becomes_a_row():
    row = pull.document(PAGE, "https://www.presidency.ucsb.edu/documents/x")
    assert (row["date"], row["year"], row["speaker"]) == ("2026-02-24", 2026, "Donald J. Trump (2nd Term)")
    assert row["text"].startswith("The President.") and "[\nLaughter\n]" not in build.tidy_speeches(pd.DataFrame([row]))["text"].iloc[0]
    assert "State of the Union Addresses" in row["categories"]


def test_tidying_gives_one_name_a_party_and_no_empty_notes():
    tidy = build.tidy_speeches(existing())
    assert tidy["speaker"].tolist() == ["Joseph R. Biden, Jr.", "Donald J. Trump", "George Washington"]
    assert tidy["party"].tolist() == ["Democratic", "Republican", "Unaffiliated"]
    assert tidy["text"].tolist() == ["Folks—. Thank you.", "Thank you. [Applause] Wow.", "Fellow-Citizens"]
    assert build.tidy_speeches(tidy).equals(tidy)  # the same every week after the first
    assert build.without_empty_notes("Six—[ ]—thank you. home now. [ ] Mr. Speaker") == "Six—thank you. home now. Mr. Speaker"


def test_a_refusal_stops_the_step(monkeypatch):
    class Answer:
        status_code, text, url = 403, "Forbidden", ""

    class Session:
        def get(self, *args, **kwargs):
            return Answer()

    monkeypatch.setattr(pull, "CRAWL_DELAY", 0)
    monkeypatch.setattr(pull, "read_published", lambda log: existing())
    monkeypatch.setattr(pull.requests, "Session", Session)
    import logging
    assert pull.pull_presidential_speeches(logging.getLogger("test"), dry_run=True) == 1
