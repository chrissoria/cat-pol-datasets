"""build_federal_bills: the Congress rollover, keys that include the Congress, the steps after the bills, and the
fixes of the 2026-12-05 audit (subjects, text, status, law numbers). No network: every request is stubbed."""
import argparse
import json
import logging
import sys
import types
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_committees as committees  # noqa: E402
import build_congress_members as members  # noqa: E402
import build_federal_bills as bills  # noqa: E402
import build_world_snapshot as snapshot  # noqa: E402
import update_federal_votes as votes  # noqa: E402

ROLLOVER = ["2026-12-31", "2027-01-02", "2027-01-03", "2027-01-04"]


# ── The sitting Congress, from the date ──────────────────────────────────────

def test_sitting_congress_turns_over_on_january_3():
    assert [bills.sitting_congress(day) for day in ROLLOVER] == [119, 119, 120, 120]
    assert [members.congress_of(day) for day in ROLLOVER] == [119, 119, 120, 120]
    assert bills.congress_of("2025-01-02") == 118 and bills.congress_of("1935-01-03") == 74


def test_a_finished_congress_is_listed_for_its_first_weeks():
    assert [bills.congresses_to_list(day) for day in ROLLOVER] == [[119], [119], [120, 119], [120, 119]]
    assert bills.congresses_to_list("2027-04-02") == [120, 119]  # day 89
    assert bills.congresses_to_list("2027-04-03") == [120]


def test_votes_read_the_sessions_of_the_sitting_congress():
    # Until 2026-12-05 the votes step flipped to the 120th on January 1 and read only 2027.
    assert [votes.years_to_read(day) for day in ROLLOVER] == [[2025, 2026], [2026], [2026, 2027], [2026, 2027]]
    assert votes.years_to_read("2027-06-01") == [2027]
    assert votes.years_to_read("2028-03-01") == [2027, 2028]


def test_a_vote_on_january_1_belongs_to_the_session_before():
    held = pd.DataFrame({"date_of_vote": ["2013-01-01", "2013-01-03", "2012-12-30"], "congress": ["112", "113", "112"]})
    assert votes.session_years(held).tolist() == [2012, 2013, 2012]


def test_ordinal():
    assert [bills.ordinal(n) for n in (119, 120, 121, 122, 123, 111, 112)] == [
        "119th", "120th", "121st", "122nd", "123rd", "111th", "112th"]


# ── The guard on the listing ────────────────────────────────────────────────

def test_listing_problem():
    assert "121st" in bills.listing_problem(120, 50, 3, "2027-01-04")
    assert bills.listing_problem(120, 0, 0, "2027-01-04") is None  # a Congress not yet convened
    assert "17 days" in bills.listing_problem(120, 0, 0, "2027-01-20")
    assert bills.listing_problem(120, 0, None, "2027-01-04") is None
    assert bills.listing_problem(119, 20000, None, "2026-12-31") is None


def listing(congress, numbers):
    return [{"congress": congress, "type": "HR", "number": str(n), "updateDate": "2027-01-04"} for n in numbers]


def fake_congress_gov(monkeypatch, lists, newer=0):
    """Stub the listing: lists = {congress: (bills, complete)}; newer = what the next Congress lists."""
    asked = []

    def list_bills(congress, limit=None):
        asked.append(congress)
        return lists.get(congress, ([], True))

    monkeypatch.setattr(bills, "list_bills", list_bills)
    monkeypatch.setattr(bills, "count_listed", lambda congress: newer)
    return asked


@pytest.mark.parametrize("day,expect", [
    ("2026-12-31", [119]), ("2027-01-02", [119]), ("2027-01-03", [120, 119]), ("2027-01-04", [120, 119])])
def test_listing_on_the_days_around_the_rollover(monkeypatch, day, expect):
    asked = fake_congress_gov(monkeypatch, {119: (listing(119, [1, 2]), True), 120: (listing(120, [1]), True)})
    found = bills.list_congresses(day)
    assert asked == expect
    assert sorted({b["congress"] for b in found}) == sorted(expect)


def test_a_new_congress_without_bills_warns_for_two_weeks(monkeypatch, caplog):
    fake_congress_gov(monkeypatch, {119: (listing(119, [1]), True)})
    with caplog.at_level(logging.WARNING):
        found = bills.list_congresses("2027-01-03")
    assert [b["congress"] for b in found] == [119]
    assert "no bills of the 120th Congress yet" in caplog.text
    with pytest.raises(bills.BillsFailed):
        bills.list_congresses("2027-01-17")


def test_bills_of_a_later_congress_fail_the_run(monkeypatch):
    # The date says the 119th sits but Congress.gov already lists the 120th: the clock or the rule is wrong.
    fake_congress_gov(monkeypatch, {119: (listing(119, [1]), True)}, newer=12)
    with pytest.raises(bills.BillsFailed):
        bills.list_congresses("2026-12-31")


def test_a_listing_that_answers_for_another_congress_fails_the_run(monkeypatch):
    fake_congress_gov(monkeypatch, {120: (listing(119, [1]), True)})
    with pytest.raises(bills.BillsFailed):
        bills.list_congresses("2027-01-04")


def test_a_failed_listing_of_the_sitting_congress_fails_the_run(monkeypatch):
    fake_congress_gov(monkeypatch, {119: ([], False)})
    with pytest.raises(bills.BillsFailed):
        bills.list_congresses("2026-12-31")


# ── Keys include the Congress ────────────────────────────────────────────────

def existing_119():
    return pd.DataFrame([
        {"congress": "119", "bill_type": "HR", "bill_number": "1", "date_updated": "2026-12-01T10:00:00Z",
         "title": "119th H.R. 1", "text": "old text", "bill_text_version": "Enrolled Bill",
         "short_summary": "The 119th's H.R. 1 summary.", "summary_bullets": None, "recent_actions": "[]",
         "date_last_action": "2026-12-01", "status": "Signed into Law"},
        {"congress": "119", "bill_type": "HR", "bill_number": "2", "date_updated": "2026-12-01T10:00:00Z",
         "title": "119th H.R. 2", "text": "text 2", "bill_text_version": "Introduced in House",
         "short_summary": "Two.", "summary_bullets": None, "recent_actions": "[]",
         "date_last_action": "2026-11-01", "status": "In Committee"},
    ])


def test_a_new_congress_bill_with_a_reused_number_is_new(monkeypatch):
    listed = listing(120, [1]) + [{"congress": 119, "type": "HR", "number": "1", "updateDate": "2026-12-01"}]
    chosen = bills.select_bills_to_fetch(listed, existing_119())
    assert [(b["congress"], b["number"]) for b in chosen] == [(120, "1")]


def test_the_merge_keeps_the_119th_and_gives_the_120th_nothing_of_it(monkeypatch, tmp_path):
    saved = {}
    monkeypatch.setattr(bills, "today_in_washington", lambda: "2027-01-04")
    monkeypatch.setattr(bills, "load_cache", existing_119)
    monkeypatch.setattr(bills, "list_congresses", lambda today, limit=None: listing(120, [1]))
    monkeypatch.setattr(bills, "fetch_bill_detail", lambda c, t, n: {
        "congress": c, "title": f"{c}th H.R. {n}", "introducedDate": "2027-01-04",
        "latestAction": {"actionDate": "2027-01-04", "text": "Referred to the House Committee on Ways and Means."}})
    monkeypatch.setattr(bills, "fetch_bill_text", lambda c, t, n: ("", ""))  # no text yet
    monkeypatch.setattr(bills, "fetch_bill_subjects", lambda c, t, n: [])
    monkeypatch.setattr(bills, "fetch_bill_actions", lambda c, t, n: [])
    monkeypatch.setattr(bills, "build_vote_aggregates", lambda: pd.DataFrame())
    monkeypatch.setattr(bills, "save_pending", lambda rows, pending_file=None: saved.setdefault("pending", rows))
    monkeypatch.setattr(bills, "save_cache", lambda df: saved.setdefault("cache", df))
    monkeypatch.setattr(bills.time, "sleep", lambda s: None)
    monkeypatch.setattr(bills, "CHECKPOINT_DIR", tmp_path)
    args = argparse.Namespace(incremental=True, dry_run=True, limit=None, max_bills=None, max_minutes=None)
    result = {}
    bills.update_bills(args, 0, result)
    cache = saved["cache"]
    # The 120th's H.R. 1 has no text yet, so it waits in the pending list; it did not take the 119th's text.
    assert sorted(zip(cache["congress"], cache["bill_number"])) == [("119", "1"), ("119", "2")]
    assert cache.loc[cache["bill_number"] == "1", "short_summary"].item() == "The 119th's H.R. 1 summary."
    pending = saved["pending"]
    assert list(zip(pending["congress"], pending["bill_number"])) == [("120", "1")]
    assert pending["short_summary"].isna().all()
    assert result == {"fetched": 1, "total": 2, "pushed": False}


# ── Steps after the bills ────────────────────────────────────────────────────

def run_main(monkeypatch, bills_step, codes):
    ran = []

    def fake_module(name):
        def main(argv):
            ran.append(name)
            code = codes.get(name, 0)
            if isinstance(code, BaseException):
                raise code
            return code
        return types.SimpleNamespace(main=main)

    monkeypatch.setattr(bills, "step_main", lambda module, argv: lambda: fake_module(module).main(argv))
    monkeypatch.setattr(bills, "update_bills", bills_step)
    monkeypatch.setattr(sys, "argv", ["build_federal_bills.py", "--incremental"])
    return ran


def test_nothing_to_fetch_still_runs_every_other_step(monkeypatch, caplog):
    ran = run_main(monkeypatch, lambda args, started, result: None, {})
    with caplog.at_level(logging.INFO):
        bills.main()
    assert ran == ["update_federal_votes", "build_committees", "update_executive_orders", "build_supreme_court",
                   "build_california_bills"]
    assert "pushed=False failed=none" in caplog.text


def test_failed_bills_and_steps_are_named_and_the_rest_still_run(monkeypatch, caplog):
    def broken(args, started, result):
        raise bills.BillsFailed("Congress.gov down")

    ran = run_main(monkeypatch, broken, {"update_federal_votes": 1, "build_supreme_court": RuntimeError("boom"),
                                         "build_committees": SystemExit(2)})
    with caplog.at_level(logging.INFO), pytest.raises(SystemExit) as stopped:
        bills.main()
    assert stopped.value.code == 1
    assert ran[-1] == "build_california_bills" and "build_world_snapshot" not in ran
    assert "failed=votes,bills,committees,supreme-court" in caplog.text


def test_a_pushed_run_builds_the_map(monkeypatch, caplog):
    def pushed(args, started, result):
        result.update(fetched=3, total=10, pushed=True)

    ran = run_main(monkeypatch, pushed, {"build_world_snapshot": 1})
    with caplog.at_level(logging.INFO):
        bills.main()  # a failed map step names itself but does not fail the run
    assert "build_world_snapshot" in ran
    assert "RESULT: federal-bills fetched=3 total=10 pushed=True failed=world-map" in caplog.text


# ── Subjects, text, status, law numbers ──────────────────────────────────────

def test_subjects_come_whole_from_the_shared_fetcher(monkeypatch):
    import enrich_federal_dataset
    many = "; ".join(f"Subject {i}" for i in range(31))
    monkeypatch.setattr(enrich_federal_dataset, "fetch_subjects", lambda c, t, n, key: many)
    assert len(bills.fetch_bill_subjects(119, "hr", "1")) == 31
    monkeypatch.setattr(enrich_federal_dataset, "fetch_subjects", lambda c, t, n, key: None)
    assert bills.fetch_bill_subjects(119, "hr", "1") is None
    monkeypatch.setattr(enrich_federal_dataset, "fetch_subjects", lambda c, t, n, key: "")
    assert bills.fetch_bill_subjects(119, "hr", "1") == []


def test_a_bill_at_the_249_cap_is_read_from_the_api_page_by_page(monkeypatch):
    import enrich_federal_dataset
    first = [f"Subject {i:03d}" for i in range(249)]
    monkeypatch.setattr(enrich_federal_dataset, "fetch_subjects", lambda c, t, n, key: "; ".join(first))
    pages = {0: first, 250: [f"Subject {i:03d}" for i in range(249, 417)]}
    asked = []

    def api_get(endpoint, params=None, retries=3, timeout=30):
        asked.append(params["offset"])
        return {"subjects": {"legislativeSubjects": [{"name": n} for n in pages[params["offset"]]],
                             "policyArea": {"name": "Economics and Public Finance"}},
                "pagination": {"count": 418}}

    monkeypatch.setattr(bills, "api_get", api_get)
    assert len(bills.fetch_bill_subjects(119, "hr", "1968")) == 417 and asked == [0, 250]
    monkeypatch.setattr(bills, "api_get", lambda *a, **k: None)
    assert bills.fetch_bill_subjects(119, "hr", "1968") is None


def test_text_is_unescaped_and_loses_the_file_markers():
    page = ("<html><body><pre>\n[Congressional Bills 119th Congress]\n[S. 388 Engrossed in Senate (ES)]\n\n"
            "&lt;DOC&gt;\n\n119th CONGRESS\n&lt;DELETED&gt;struck&lt;/DELETED&gt; the term &quot;x&quot; &amp; y\n"
            "                                 &lt;all&gt;\n</pre></body></html>")
    text = bills.clean_bill_text(page)
    assert "&lt;" not in text and "<DOC>" not in text and "<all>" not in text
    assert '<DELETED>struck</DELETED> the term "x" & y' in text
    assert text.startswith("[Congressional Bills 119th Congress]") and text.endswith("& y")
    assert bills.text_package_id(119, "S", 388, text) == "BILLS-119s388es"
    assert bills.text_package_id(119, "S", 388, "no header") == ""


def act(text, date="2026-01-01"):
    return {"text": text, "actionDate": date}


def test_status_private_law_and_both_chambers():
    private = [act("Became Private Law No: 119-1."), act("Signed by President."),
               act("Passed/agreed to in Senate: Passed Senate without amendment by Unanimous Consent.")]
    assert bills.determine_status(private) == "Became Private Law"
    both = [act("Message on Senate action sent to the House."),
            act("Passed/agreed to in Senate: Passed Senate without amendment by Unanimous Consent."),
            act("Received in the Senate."),
            act("Passed/agreed to in House: On motion to suspend the rules and pass the bill Agreed to by voice vote.")]
    assert bills.determine_status(both) == "Passed Both Chambers"
    assert bills.determine_status([act("Presented to President.")] + both) == "Sent to President"
    assert bills.determine_status(both[2:]) == "Passed House"
    assert bills.determine_status([act("Became Public Law No: 119-68."), act("Signed by President.")]) == "Signed into Law"


def test_a_law_stays_law_whatever_is_filed_after():
    actions = [{"text": "By Senator Lee from Committee on Energy and Natural Resources filed written report.",
                "type": "Floor", "chamber": "Senate", "date": "2026-02-11"},
               {"text": "Became Public Law No: 119-68.", "type": "President", "chamber": "", "date": "2025-12-29"}]
    assert bills.classify_location(actions, "HR", "House")["kind"] == "law"


def test_public_law_number():
    assert bills.public_law_number([act("Became Public Law No: 119-155.")]) == "119-155"
    assert bills.public_law_number([act("Became Private Law No: 119-2.")]) == ""


# ── Committees and the map ───────────────────────────────────────────────────

def test_select_committee_seats_take_the_api_codes():
    listed = pd.DataFrame({"committee_code": ["hlzs00", "hlqj00", "hsif00"]})
    seats = pd.DataFrame({"committee_code": ["hszs00", "hsqj00", "hsif00", "hsxx00"], "bioguide_id": list("abcd")})
    assert committees.api_codes(seats, listed)["committee_code"].tolist() == ["hlzs00", "hlqj00", "hsif00", "hsxx00"]


@pytest.mark.parametrize("listed_update", ["u1", "u2"])
def test_a_meeting_listed_twice_is_kept_once(monkeypatch, listed_update):
    # The paged list shifted while it was read and named event 337761 twice; the table held it twice.
    monkeypatch.setattr(committees, "list_meetings",
                        lambda chamber, congress: [("337761", listed_update)] * 2 if chamber == "senate" else [])
    monkeypatch.setattr(committees.bills, "api_get", lambda *a, **k: {"committeeMeeting": {
        "eventId": 337761, "date": "2025-12-09T15:00:00Z", "updateDate": "u2", "chamber": "Senate"}})
    held = pd.DataFrame([committees.meeting_row({"eventId": 337761, "date": "2025-12-09T15:00:00Z", "updateDate": "u1"},
                                                "senate", 119)] * 2)
    table, fetched, left = committees.fetch_meetings(held, congress=119)
    assert len(table) == 1 and table["update_date"].item() == listed_update


def test_the_map_shows_one_congress_and_waits_for_the_new_one(monkeypatch, tmp_path):
    rows = []
    for congress, number, day in (("119", "5", "2026-12-20"), ("119", "6", "2026-12-21")):
        rows.append({"bill_type": "HR", "bill_number": number, "congress": congress, "title": "t", "status": "In Committee",
                     "last_action_text": "Referred to the House Committee on Ways and Means.", "date_last_action": day,
                     "date_introduced": day, "sponsor_full_name": "Rep. Cole, Tom [R-OK-4]", "sponsor_party": "R",
                     "sponsor_state": "OK", "num_cosponsors": 0, "chamber_of_origin": "House", "policy_area": "",
                     "short_summary": "", "url": "", "sponsor_bioguide_id": "C000001", "recent_actions": "[]",
                     "location_kind": "committee", "location_chamber": "House", "location_committee_code": "hswm00",
                     "location_committee_name": "Ways and Means"})
    cache = tmp_path / "bills.parquet"
    pd.DataFrame(rows).to_parquet(cache)
    def roster():  # build() takes the roster's members as its own
        return [{"id": "C000001", "name": "Tom Cole", "sort": "Cole, Tom", "party": "R", "state": "OK", "district": 4,
                 "chamber": "House"}]

    roles = {"chairs": {}, "leaders": {}}
    monkeypatch.setattr(bills, "CONGRESS", 120)
    world, search = snapshot.build(cache, roster=roster(), committees={}, roles=roles)
    assert world["congress"] == 119 and world["counts"]["total"] == 2  # no 120th bills yet
    rows[1]["congress"] = "120"
    pd.DataFrame(rows).to_parquet(cache)
    world, search = snapshot.build(cache, roster=roster(), committees={}, roles=roles)
    assert world["congress"] == 120 and search["id"] == ["120-hr-6"]
    assert json.dumps(world)  # serialisable
