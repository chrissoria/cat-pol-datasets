"""The roster reads cabinet posts from Senate nominations, and only those."""

import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import build_executive_roster as roster


def nomination(description, action, day, received="2025-01-20", number=11, part="8"):
    return {"description": description, "latestAction": {"text": action, "actionDate": day}, "receivedDate": received,
            "congress": 119, "number": number, "partNumber": part, "citation": f"PN{number}-{part}", "organization": "Department"}


def test_posts_are_matched_and_lesser_posts_are_not():
    assert roster.post_of("Robert F. Kennedy, Jr., of California, to be Secretary of Health and Human Services.") == (
        "Secretary of Health and Human Services", "Cabinet", "health")
    assert roster.post_of("A B, of Ohio, to be Deputy Secretary of State.") is None
    assert roster.post_of("A B, of Ohio, to be an Assistant Secretary of Defense, vice C D.") is None
    assert roster.post_of("A B, of Ohio, to be Deputy Attorney General.") is None
    assert roster.post_of("A B, of Ohio, to be Secretary of War.") == ("Secretary of Defense", "Cabinet", "defense")
    assert roster.post_of("A B, of Ohio, to be Representative of the United States of America to the Sessions of the General Assembly of the United Nations.") is None


def test_a_successor_makes_the_earlier_holder_former():
    rows = roster.cabinet_rows([
        nomination("Pamela Bondi, of Florida, to be Attorney General.", "Confirmed by the Senate by Yea-Nay Vote. 54 - 46. Record Vote Number: 33.", "2025-02-04"),
        nomination("Todd Blanche, of Florida, to be Attorney General, vice Pamela Bondi.", "Confirmed by the Senate by Voice Vote.", "2026-08-08", "2026-07-01", 1078, None),
        nomination("X Y, of Texas, to be Attorney General.", "Received message of withdrawal of nomination from the President.", "2026-06-01", "2026-05-01", 900, None),
        nomination("Old Hand, of Utah, to be Secretary of Labor.", "Confirmed by the Senate by Voice Vote.", "2021-03-01", "2021-01-20", 5, None),
    ], "2025-01-20")
    assert [(row["name"], row["status"], row["end_date"], row["confirmation_vote"]) for row in rows] == [
        ("Pamela Bondi", "former", "2026-08-08", "54-46"), ("Todd Blanche", "serving", "", "voice vote")]
    assert rows[1]["nomination_url"].endswith("/119th-congress/1078") and rows[0]["nomination_url"].endswith("/119th-congress/11/8")


def test_term_start_and_congresses():
    assert roster.term_start(date(2026, 10, 10)) == "2025-01-20"
    assert roster.term_start(date(2029, 1, 19)) == "2025-01-20"
    assert roster.term_start(date(2029, 1, 20)) == "2029-01-20"
    assert roster.congresses_since("2025-01-20")[0] == 119
    # The 120th Congress begins on 2027-01-03, not on New Year's Day (found 2026-12-05: it was never read).
    assert roster.congresses_since("2025-01-20", "2027-01-02") == [119]
    assert roster.congresses_since("2025-01-20", "2027-01-03") == [119, 120]


def test_a_failed_page_fails_the_listing(monkeypatch):
    pages = {0: {"nominations": [{"number": n} for n in range(250)], "pagination": {"count": 300}}, 250: None}
    monkeypatch.setattr(roster.bills, "api_get", lambda endpoint, params: pages[params["offset"]])
    with pytest.raises(roster.ListingFailed):
        roster.fetch_nominations(119)
    pages[250] = {"nominations": [{"number": n} for n in range(20)], "pagination": {"count": 300}}
    with pytest.raises(roster.ListingFailed):  # 270 of 300
        roster.fetch_nominations(119)
    pages[250] = {"nominations": [{"number": n} for n in range(50)], "pagination": {"count": 300}}
    assert len(roster.fetch_nominations(119)) == 300


def test_a_failed_history_fails_rather_than_reads_as_unconfirmed(monkeypatch):
    monkeypatch.setattr(roster.bills, "api_get", lambda endpoint, params: None)
    tabled = nomination("Keith Sonderling, of Virginia, to be Secretary of Labor.", "Motion to reconsider laid on the table.", "2026-11-01")
    with pytest.raises(roster.ListingFailed):
        roster.cabinet_rows([tabled], "2025-01-20")


def binding(person, name, post, start, end=None):
    item = {"person": {"value": f"http://www.wikidata.org/entity/{person}"}, "personLabel": {"value": name},
            "posLabel": {"value": post}, "start": {"value": f"{start}T00:00:00Z"}}
    if end is not None:
        item["end"] = {"value": f"{end}T00:00:00Z" if end else "http://www.wikidata.org/.well-known/genid/x"}
    return item


def test_white_house_terms_that_ended_are_kept_as_former():
    rows = roster.staff_rows([
        binding("Q1", "Susie Wiles", "White House Chief of Staff", "2025-01-20", "2026-11-06"),
        binding("Q2", "Stephen Miller", "White House Chief of Staff", "2026-11-09"),
        binding("Q2", "Stephen Miller", "White House Deputy Chief of Staff", "2025-01-20"),
        binding("Q2", "Stephen Miller", "Homeland Security Advisor", "2025-01-20"),
        binding("Q3", "Karoline Leavitt", "White House Press Secretary", "2025-01-20", "2026-08-27"),
        binding("Q3", "Karoline Leavitt", "White House Press Secretary", "2025-01-20", "2026-10-09"),
        binding("Q4", "A Counsel", "White House Counsel", "2025-01-20"),
        binding("Q5", "B Counsel", "White House Counsel", "2026-03-01"),
        binding("Q6", "C Adviser", "Senior Advisor to the President of the United States", "2025-01-20"),
        binding("Q7", "D Adviser", "Senior Advisor to the President of the United States", "2025-02-01"),
        binding("Q8", "E Gone", "Director of the National Economic Council", "2025-01-20", ""),
        binding("Q9", "Dan Scavino", "White House Deputy Chief of Staff", "2025-01-20", "2021-01-20"),
    ], today="2026-12-05")
    got = {(row["name"], row["position"]): (row["status"], row["end_date"]) for row in rows}
    assert got[("Susie Wiles", "White House Chief of Staff")] == ("former", "2026-11-06")
    assert got[("Stephen Miller", "White House Chief of Staff")] == ("serving", "")
    # Moved up: the deputy post ends the day the higher one began.
    assert got[("Stephen Miller", "White House Deputy Chief of Staff")] == ("former", "2026-11-09")
    assert got[("Stephen Miller", "Homeland Security Advisor")] == ("serving", "")
    assert got[("Karoline Leavitt", "White House Press Secretary")] == ("former", "2026-10-09")
    assert got[("A Counsel", "White House Counsel")] == ("former", "2026-03-01")
    assert got[("B Counsel", "White House Counsel")] == ("serving", "")
    assert got[("C Adviser", "Senior Advisor to the President of the United States")][0] == "serving"
    assert got[("D Adviser", "Senior Advisor to the President of the United States")][0] == "serving"
    assert got[("E Gone", "Director of the National Economic Council")] == ("former", "")
    assert got[("Dan Scavino", "White House Deputy Chief of Staff")] == ("serving", "")  # an end before the start is another term's
    assert len(rows) == 12 - 1  # Leavitt's two end dates are one term
