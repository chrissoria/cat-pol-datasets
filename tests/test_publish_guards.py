"""The guards found missing by the audit of 2026-12-05: a failed read of what is published stops a publish instead of
passing for "nothing published", a county is held to 98% of every table, a push that landed despite a timeout counts,
and CivicClerk's supervisors' tables hold the Board's own meetings only. Nothing here reaches the network."""

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import pytest

import build_ca_county_boards as boards
import build_civicclerk_board as civic
import build_sd_county as sd
import council_tables
from lib import hf_utils

log = logging.getLogger("test")


class Timeout(Exception):
    pass


def failing(*args, **more):
    raise Timeout("read timed out")


def absent(*args, **more):
    from huggingface_hub.utils import EntryNotFoundError
    raise EntryNotFoundError("no such file")


def offline(*args, **more):
    from huggingface_hub.utils import LocalEntryNotFoundError
    raise LocalEntryNotFoundError("could not reach the Hub and nothing cached")


@pytest.fixture
def no_waiting(monkeypatch):
    monkeypatch.setattr(hf_utils.time, "sleep", lambda seconds: None)


def test_only_a_file_the_repository_lacks_is_nothing_published(monkeypatch, no_waiting):
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", absent)
    assert hf_utils.download_published("chrissoria/x", "data/a.parquet") is None
    for broken in (failing, offline):  # a timeout, or the Hub not reached at all: an error, never "nothing there"
        monkeypatch.setattr(huggingface_hub, "hf_hub_download", broken)
        with pytest.raises(Exception):
            hf_utils.download_published("chrissoria/x", "data/a.parquet")
    asked = []
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda repo, file, **more: asked.append(more) or "here.parquet")
    assert hf_utils.download_published("chrissoria/x", "data/a.parquet") == "here.parquet" and asked[0]["force_download"]


def test_a_failed_read_of_the_counties_table_is_not_a_table_of_one(monkeypatch, tmp_path, no_waiting):
    import huggingface_hub
    (tmp_path / "data").mkdir()
    pd.DataFrame({"county_fips": ["06001"], "votes": [5]}).to_parquet(tmp_path / "data" / "counties.parquet")
    # Only a dataset that has no counties table yet starts from the one written here.
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", absent)
    assert boards.held_counties(tmp_path)["votes"].tolist() == [5]
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", failing)
    with pytest.raises(Timeout):
        boards.held_counties(tmp_path)
    # The daily run says so once and reads nothing.
    monkeypatch.setattr(boards.bills, "hf_write_problem", lambda repo=None: None)
    monkeypatch.setattr(boards.importlib, "import_module", lambda name: (_ for _ in ()).throw(AssertionError("a reader was called")))
    assert boards.read_some(30, tmp_path) == 1


def test_a_county_is_held_to_98_percent_of_every_table_not_only_votes(monkeypatch, tmp_path):
    row = {"county": "Ventura", "county_fips": "06111", "meetings": 4000, "agenda_items": 82613, "items": 60820, "votes": 0}
    held = pd.DataFrame([{**{column: "" for column in boards.COUNTY.columns}, **row}])
    assert boards.shrunk("ventura-county", row, held) == ""
    assert "100 agenda_items where 82613" in boards.shrunk("ventura-county", {**row, "agenda_items": 100}, held)
    assert boards.shrunk("ventura-county", {**row, "meetings": 3998}, held) == ""  # two meetings struck off: not a loss
    small = pd.DataFrame([{**row, "meetings": 30}])
    assert boards.shrunk("ventura-county", {**row, "meetings": 28}, small) == "" and boards.shrunk("ventura-county", {**row, "meetings": 27}, small)
    # Votes held back (Amador): its votes are not checked, its agendas are.
    amador = {"county": "Amador", "county_fips": "06005", "meetings": 70, "agenda_items": 1984, "items": 1500, "votes": 0}
    published = pd.DataFrame([{**amador, "votes": 537}])
    assert boards.shrunk("amador-county", amador, published) == ""
    assert boards.shrunk("amador-county", {**amador, "agenda_items": 10}, published)
    monkeypatch.setattr(boards, "held_counties", lambda out_dir, kind=None: held)
    monkeypatch.setattr(boards.bills, "hf_write_problem", lambda repo=None: None)
    monkeypatch.setattr(boards, "build_county", lambda key, out_dir, **more: {**row, "agenda_items": 0, "items": 0})
    monkeypatch.setattr(boards, "upload", lambda *args, **more: (_ for _ in ()).throw(AssertionError("published")))
    with pytest.raises(RuntimeError, match="0 agenda_items where 82613 are published"):
        boards.publish_county("ventura-county", tmp_path, tmp_path)


def test_a_failed_read_of_san_diego_countys_items_stops_the_build(monkeypatch, tmp_path, no_waiting):
    import huggingface_hub
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", failing)
    with pytest.raises(Timeout):
        sd.published_items(tmp_path)
    with pytest.raises(Timeout):
        sd.published("votes")
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", absent)
    assert sd.published("votes") is None and sd.published_items(tmp_path) is None  # never published: a first run
    # A reader's published tables the same way.
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", failing)
    with pytest.raises(Timeout):
        council_tables.published("chrissoria/alpine-county-board", "votes")


def test_a_push_needs_a_token(monkeypatch, tmp_path):
    monkeypatch.delenv("CATLLM_HUGGINGFACE_TOKEN", raising=False)
    monkeypatch.delenv("HUGGINGFACE_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="No HuggingFace token"):
        hf_utils.push_hf_dataset(pd.DataFrame({"a": [1]}), "chrissoria/x", tmp_path / "cache.parquet", log)
    assert not (tmp_path / "cache.parquet").exists()


def fake_hub(monkeypatch, published, commits):
    import datasets
    import huggingface_hub

    class Card:
        def to_dict(self):
            return {"dataset_info": {"splits": [{"name": "train", "num_examples": published}]}}

    class Api:
        def __init__(self, token=None):
            pass

        def dataset_info(self, repo):
            return type("Info", (), {"card_data": Card()})()

        def list_repo_commits(self, repo, repo_type=None):
            return [type("Commit", (), {"title": title})() for title in commits]

    pushed = []

    class Dataset:
        @staticmethod
        def from_pandas(df):
            return Dataset()

        def push_to_hub(self, repo, commit_message=None, **more):
            pushed.append(commit_message)
            commits.insert(0, commit_message)  # the commit lands, and the answer to it times out
            raise Timeout("ReadTimeout")

    monkeypatch.setenv("CATLLM_HUGGINGFACE_TOKEN", "test-token")
    monkeypatch.setattr(huggingface_hub, "HfApi", Api)
    monkeypatch.setattr(datasets, "Dataset", Dataset)
    monkeypatch.setattr(hf_utils.time, "sleep", lambda seconds: None)
    return pushed


def test_a_push_that_landed_before_its_timeout_counts_and_writes_the_cache(monkeypatch, tmp_path):
    commits = ["Upload dataset"]
    pushed = fake_hub(monkeypatch, 3, commits)
    df = pd.DataFrame({"a": [1, 2, 3]})
    assert hf_utils.push_hf_dataset(df, "chrissoria/x", tmp_path / "cache.parquet", log) is True
    assert pushed[0].startswith("Upload dataset (3 rows, ") and len(pd.read_parquet(tmp_path / "cache.parquet")) == 3


def test_a_push_that_did_not_land_raises_and_leaves_the_cache(monkeypatch, tmp_path):
    commits = ["Upload dataset"]
    fake_hub(monkeypatch, 3, commits)
    import datasets
    datasets.Dataset.push_to_hub = lambda self, repo, commit_message=None, **more: failing()
    with pytest.raises(Timeout):
        hf_utils.push_hf_dataset(pd.DataFrame({"a": [1, 2, 3]}), "chrissoria/x", tmp_path / "cache.parquet", log)
    assert not (tmp_path / "cache.parquet").exists()


def test_a_push_of_far_fewer_rows_than_are_published_is_refused(monkeypatch, tmp_path):
    pushed = fake_hub(monkeypatch, 2343, ["Upload dataset"])
    with pytest.raises(RuntimeError, match="127 rows where 2343 are published"):
        hf_utils.push_hf_dataset(pd.DataFrame({"a": range(127)}), "chrissoria/x", tmp_path / "cache.parquet", log)
    assert pushed == []


def test_a_civicclerk_boards_own_meetings_include_its_specials_filed_under_general():
    meetings = pd.DataFrame({
        "meeting_id": ["1", "2", "3", "4", "5", "6"],
        "body": ["Board of Supervisors", "Planning Commission", "General", "General", "General", "Solid Waste Committee"],
        "name": ["Regular", "Planning Commission", "Board of Supervisors Special Meeting", "Fish and Game Commission",
                 "Board of Supervisors Solid Waste Committee", "Board of Supervisors Solid Waste Committee Meeting"]})
    assert civic.boards_meetings(meetings, {"Board of Supervisors"}) == {"1", "3"}


def test_a_civicclerk_run_keeps_only_the_boards_lines_and_votes(monkeypatch, tmp_path):
    from test_civicclerk_board import AGENDA, EVENT, KEY
    events = [dict(EVENT, id=n, agendaId=n + 100) for n in range(1, 12)]
    events += [dict(EVENT, id=50, agendaId=150, categoryName="Planning Commission", eventName="Planning Commission"),
               dict(EVENT, id=51, agendaId=151, categoryName="General", eventName="Board of Supervisors Special Meeting")]
    asked = []

    def fetch(url, **params):
        if url.endswith("/Events"):
            return {"value": events}
        asked.append(url.rsplit("/", 1)[1])
        return AGENDA

    monkeypatch.setattr(civic, "fetch", fetch)
    # What was published before the fix: a commission's line and its votes among the Board's.
    held = {"agenda_items": pd.DataFrame([{**{c: "" for c in civic.AGENDA_COLUMNS}, "meeting_id": "50", "item_id": "9",
                                           "sequence": 1, "ayes": 3, "noes": 0, "not_voting": 0, "motions": 1,
                                           "heading": False, "pass_flag": None}]),
            "votes": pd.DataFrame([{**{c: "" for c in civic.VOTE_COLUMNS}, "meeting_id": "50", "item_id": "9",
                                    "member": "Commissioner", "vote": "AYE", "motion": 1}])}
    monkeypatch.setattr(council_tables, "published", lambda repo, name: held.get(name))
    tables, read = civic.build(KEY, False, True, tmp_path)
    assert "150" not in asked and "151" in asked  # the commission's agenda is not asked for; the Board's special is
    kept = set(tables["votes"]["meeting_id"])
    assert "50" not in kept and "51" in kept and "Commissioner" not in set(tables["votes"]["member"])
    assert "50" not in set(tables["agenda_items"]["meeting_id"]) and "50" in set(tables["meetings"]["meeting_id"])


def test_a_member_with_two_terms_has_each_vote_counted_once():
    members = pd.DataFrame({"name": ["McGourty", "McGourty", "Haschak"], "start": ["2016-03-29", "2020-12-31", "2019-01-07"],
                            "first_vote": "x", "last_vote": "x", "votes": 99})
    votes = pd.DataFrame({"member": ["McGourty"] * 4 + ["Haschak", "Clerk"],
                          "date": ["2016-06-21", "2018-05-01", "2021-01-05", "2024-12-17", "2019-01-22", "2019-01-22"]})
    out = boards.counted(members, votes)
    assert out[["first_vote", "last_vote", "votes"]].values.tolist() == [
        ["2016-06-21", "2018-05-01", 2], ["2021-01-05", "2024-12-17", 2], ["2019-01-22", "2019-01-22", 1]]
    assert out["votes"].sum() == 5  # every vote by a member, once


def test_an_item_with_no_date_takes_its_agenda_date_and_a_result_has_one_spelling():
    items = pd.DataFrame({"date": ["", "2020-01-02", ""], "agenda_date": ["2012-04-03", "2020-01-07", ""],
                          "last_action_date": ["2012-04-03", "", "2015-06-01"], "year": [0, 2020, 0],
                          "result": ["failed", "Pass", "Neither"]})
    out = boards.tidied("items", items)
    assert out["date"].tolist() == ["2012-04-03", "2020-01-02", "2015-06-01"] and out["year"].tolist() == [2012, 2020, 2015]
    assert out["result"].tolist() == ["Fail", "Pass", "Neither"]
