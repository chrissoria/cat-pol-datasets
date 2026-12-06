"""The city ordinance pullers of the Mac weekly job, after the audit of 2026-12-05: Los Angeles's high-water mark and
ordinance numbers, San Francisco's new source on sf.gov, Fresno's matters by title, a quiet or failing source is a
failed step, and nothing is published over a table of another shape. Nothing here reaches the network."""

import logging
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd
import pytest

import publish_dataset
import pull_la
import pull_legistar_city as plc
import pull_san_francisco as sf

log = logging.getLogger("test")


# Los Angeles -----------------------------------------------------------------------------------------------------

def test_a_mistyped_number_does_not_move_the_la_window():
    held = [str(n) for n in range(188900, 189065)] + ["1888564", "192295", "192103", "283129", "18395", "186108A"]
    assert pull_la.high_water_mark(held) == 189064
    assert pull_la.window_prefixes(189064) == ["1888", "1889", "1890", "1891", "1892", "1893"]


def test_an_la_number_comes_from_the_title_or_the_document_when_the_listing_is_wrong():
    assert pull_la.ordinance_number("18906", "Final Ordinance No. 189065") == "189065"
    assert pull_la.ordinance_number("192103", "Final Ordinance No. 182031") == "182031"
    assert pull_la.ordinance_number("189066", "Final Ordinance No. 189066") == "189066"
    assert pull_la.ordinance_number("1826823", "Final Ordinance No. 1826823", "ORDINANCE NO. 182682 An ordinance") == "182682"
    assert pull_la.ordinance_number("18826", "Final Ordinance No. 18826", "") == ""


def test_an_la_date_far_ahead_is_a_typed_year_and_left_empty():
    assert pull_la.effective_date("11/30/2026", date(2026, 12, 5)) == "2026-11-30"
    assert pull_la.effective_date("02/10/2027", date(2017, 2, 1)) == ""
    assert pull_la.effective_date("TBD", date(2026, 12, 5)) == ""


ROW = ('<tr><td><a href="/onlinedocs/2026/26-0456_ord_{n}_11-30-26.pdf">{n}</a></td>'
       '<td><a href="index.cfm?fa=ccfi.viewrecord&cfnumber=26-0456">26-0456</a></td>'
       '<td>Final Ordinance No. {n}</td><td>11/30/2026</td></tr>')


def test_an_la_results_page_must_hold_the_rows_it_states():
    page = f"<p>Search Results: Top 2 records</p><table>{ROW.format(n=189066)}{ROW.format(n=189067)}</table>"
    rows = pull_la.parse_results(page)
    assert [r["listed"] for r in rows] == ["189066", "189067"]
    assert rows[0]["pdf_url"].startswith("https://cityclerk.lacity.org/onlinedocs/")
    assert pull_la.parse_results("<p>Search Results Your search returned no results</p>") == []
    with pytest.raises(pull_la.SourceError):
        pull_la.parse_results(f"<p>Search Results: Top 3 records</p><table>{ROW.format(n=189066)}</table>")
    with pytest.raises(pull_la.SourceError):
        pull_la.parse_results("<html>maintenance</html>")


def test_a_failed_la_search_fails_the_step(monkeypatch):
    held = pd.DataFrame({"ordinance_number": [str(n) for n in range(189000, 189065)], "text": "", "date": "2026-10-01"})
    monkeypatch.setattr(pull_la, "load_published", lambda *a: held.copy())
    monkeypatch.setattr(pull_la, "jittered_sleep", lambda s: None)

    def down(query, session):
        raise pull_la.SourceError("search 1888*: ConnectionError")
    monkeypatch.setattr(pull_la, "search", down)
    assert pull_la.pull_la(log, dry_run=True) == 1


def test_an_la_listing_that_stopped_moving_fails_the_step(monkeypatch):
    held = pd.DataFrame({"ordinance_number": [str(n) for n in range(189000, 189065)], "text": "x", "date": "2026-01-01"})
    monkeypatch.setattr(pull_la, "load_published", lambda *a: held.copy())
    monkeypatch.setattr(pull_la, "jittered_sleep", lambda s: None)
    old = [{"listed": str(n), "council_file": "x", "title": f"Final Ordinance No. {n}", "date_raw": "01/01/2026",
            "pdf_url": "", "council_file_url": ""} for n in range(189050, 189065)]
    monkeypatch.setattr(pull_la, "search", lambda q, s: old if q == "1890*" else [])
    assert pull_la.pull_la(log, dry_run=True) == 1


# San Francisco ---------------------------------------------------------------------------------------------------

YEAR_PAGE = """<main><p><b>File Number:</b> 250385<br/><b>Enactment Number:</b>
<a href="https://media.api.sf.gov/documents/o0001-26.pdf">0001-26</a><br/><b>Effective Date:</b> 2/8/2026<br/>
<b>Title:</b> Planning Code - Reproductive Health Clinics</p>
<p><b>File Number</b>: 260001<br/><b>Enactment Number</b>: <a href="/documents/54435/o0040-26_20BmGSD.pdf">0040-26</a><br/>
<b>Effective Date</b>: 3/20/2026<br/><b>Title</b>: Settlement of Lawsuit - $55,000</p></main>"""


def test_sf_year_pages_are_read_whichever_side_of_the_label_the_colon_is():
    rows = sf.parse_year(YEAR_PAGE, 2026)
    assert [(r["enactment_number"], r["date"], r["file_number"]) for r in rows] == [
        ("0001-26", "2026-02-08", "250385"), ("0040-26", "2026-03-20", "260001")]
    assert rows[1]["pdf_url"] == "https://www.sf.gov/documents/54435/o0040-26_20BmGSD.pdf"
    assert rows[1]["title"] == "Settlement of Lawsuit - $55,000"
    index = '<a href="https://sfbos.archive.sf.gov/ordinances">old</a><a href="https://www.sf.gov/ordinances-2026">2026</a>'
    assert sf.year_pages(index) == {2026: "https://www.sf.gov/ordinances-2026"}


class Answer:
    def __init__(self, url, status=200, text=""):
        self.url, self.status_code, self.text = url, status, text


class Session:
    def __init__(self, answers):
        self.answers = answers

    def get(self, url, **kw):
        return self.answers[url]


def test_sf_fails_on_a_redirect_to_the_archive():
    session = Session({sf.SF_INDEX: Answer("https://sfbos.archive.sf.gov/ordinances")})
    with pytest.raises(sf.SourceError, match="archive"):
        sf.fetch(sf.SF_INDEX, session)


def test_sf_fails_when_its_newest_ordinance_is_old(monkeypatch):
    monkeypatch.setattr(sf, "jittered_sleep", lambda s: None)
    index = '<a href="/ordinances-2026">2026</a>'
    session = Session({sf.SF_INDEX: Answer(sf.SF_INDEX, text=index),
                       "https://www.sf.gov/ordinances-2026": Answer("https://www.sf.gov/ordinances-2026", text=YEAR_PAGE)})
    assert len(sf.read_source(session, log, today=date(2026, 4, 1))) == 2
    with pytest.raises(sf.SourceError, match="quiet"):
        sf.read_source(session, log, today=date(2026, 12, 5))


# Legistar --------------------------------------------------------------------------------------------------------

def matter(title, kind="Action Item"):
    return {"MatterTitle": title, "MatterTypeName": kind}


def test_fresno_legislation_is_chosen_by_its_title():
    assert plc.fresno_kind(matter("BILL - (For Introduction) - Adding Section 4-118 to Chapter 4")) == "ordinance"
    assert plc.fresno_kind(matter("***BILL B-33 (Introduced November 12, 2026) (For Adoption) - Adding")) == "ordinance"
    assert plc.fresno_kind(matter("HEARING to Adopt Resolutions and Ordinance to Annex Territory")) == "ordinance"
    assert plc.fresno_kind(matter("***RESOLUTION - 17th Amendment to the Annual Appropriation Resolution")) == "resolution"
    assert plc.fresno_kind(matter("Approve a contract with ABC Paving for $1,200,000")) is None
    assert plc.fresno_kind(matter("anything", "Resolution")) == "resolution"


def test_long_beach_attachments_are_stored_at_the_address_that_answers():
    url = "https://longbeach.legistar.com/Legislation.aspxae116c2d-a988-49a4-86f0-6ea62c76d2c9.pdf"
    assert plc.pick_attachment([{"MatterAttachmentHyperlink": url, "MatterAttachmentName": "Ordinance"}]) == \
        "https://legistar2.granicus.com/longbeach/attachments/ae116c2d-a988-49a4-86f0-6ea62c76d2c9.pdf"


def held_city(tmp_path):
    return {"name": "Test", "slug": "test", "repo": "x/test", "cache": tmp_path / "c.parquet",
            "types": ["Ordinance"], "select": plc.by_type}


HELD = pd.DataFrame({"date": ["2026-01-01"], "matter_id": ["1"], "matter_file": ["1"], "enactment_number": ["1"],
                     "doc_type": ["ordinance"], "title": ["t"], "text": ["t"], "attachment_url": [""], "year": [2026]})


def test_a_failed_legistar_call_fails_the_step(monkeypatch, tmp_path):
    monkeypatch.setattr(plc, "load_published", lambda *a: HELD.copy())

    def down(*a):
        raise plc.SourceError("matters: HTTP 500")
    monkeypatch.setattr(plc, "fetch_window", down)
    assert plc.pull_legistar(held_city(tmp_path), log, dry_run=True) == 1


def test_a_legistar_city_gone_quiet_fails_the_step(monkeypatch, tmp_path):
    monkeypatch.setattr(plc, "load_published", lambda *a: HELD.copy())
    monkeypatch.setattr(plc, "jittered_sleep", lambda s: None)
    monkeypatch.setattr(plc, "fetch_window", lambda *a: [])
    monkeypatch.setattr(plc, "newest_intro", lambda *a: "2023-10-20")
    assert plc.pull_legistar(held_city(tmp_path), log, dry_run=True, today=date(2026, 12, 5)) == 1


def test_a_legistar_city_with_nothing_new_is_up_to_date(monkeypatch, tmp_path):
    monkeypatch.setattr(plc, "load_published", lambda *a: HELD.copy())
    monkeypatch.setattr(plc, "jittered_sleep", lambda s: None)
    monkeypatch.setattr(plc, "fetch_window", lambda *a: [{"MatterId": 1, "MatterTypeName": "Ordinance",
                                                          "MatterIntroDate": "2026-11-20T00:00:00"}])
    assert plc.pull_legistar(held_city(tmp_path), log, dry_run=True, today=date(2026, 12, 5)) == 0


# Publishing ------------------------------------------------------------------------------------------------------

def test_a_table_of_another_shape_or_far_fewer_rows_is_not_published(monkeypatch, tmp_path):
    published = (2343, ["ordinance_number", "doc_type", "title", "disposition", "date", "text", "year"])
    monkeypatch.setattr(publish_dataset, "published_table", lambda repo: published)
    pushed = []
    monkeypatch.setattr(publish_dataset, "push_hf_dataset", lambda *a, **k: pushed.append(a))
    sections = pd.DataFrame({"section_id": ["a"], "text": ["t"], "url": ["u"]})
    assert publish_dataset.validate_and_publish_dataset(sections, "x/clovis", tmp_path / "c", log, check_published=True) == 1
    short = pd.DataFrame({c: ["v"] * 100 for c in published[1]})
    assert publish_dataset.validate_and_publish_dataset(short, "x/clovis", tmp_path / "c", log, check_published=True) == 1
    whole = pd.DataFrame({c: ["v"] * 2400 for c in published[1]})
    assert publish_dataset.validate_and_publish_dataset(whole, "x/clovis", tmp_path / "c", log, check_published=True) == 0
    assert len(pushed) == 1


def test_a_push_that_raises_is_a_failed_step(monkeypatch, tmp_path):
    def refused(*a, **k):
        raise RuntimeError("No HuggingFace token")
    monkeypatch.setattr(publish_dataset, "push_hf_dataset", refused)
    assert publish_dataset.validate_and_publish_dataset(HELD, "x/test", tmp_path / "c", log) == 1


def test_an_unreadable_published_table_stops_the_publish(monkeypatch, tmp_path):
    def unreadable(repo):
        raise TimeoutError("hub")
    monkeypatch.setattr(publish_dataset, "published_table", unreadable)
    assert publish_dataset.validate_and_publish_dataset(HELD, "x/test", tmp_path / "c", log, check_published=True) == 1


def test_retired_steps_are_known_slugs():
    import update_datasets
    assert set(update_datasets.RETIRED) <= set(update_datasets.ALL_CITIES)
    assert {"lb", "clovis", "nb"} == set(update_datasets.RETIRED)


def test_an_la_row_held_under_a_mistyped_number_is_renumbered_not_added_twice(monkeypatch):
    numbers = [str(n) for n in range(189000, 189065)] + ["1888564"]
    held = pd.DataFrame({"ordinance_number": numbers, "text": "x", "date": "2026-11-20"})
    monkeypatch.setattr(pull_la, "load_published", lambda *a: held.copy())
    monkeypatch.setattr(pull_la, "jittered_sleep", lambda s: None)
    published = []
    monkeypatch.setattr(pull_la, "validate_and_publish_dataset", lambda df, *a, **k: published.append(df) or 0)
    listing = [{"listed": "1888564", "council_file": "14-0943", "title": "Final Ordinance of Intention No. 188564",
                "date_raw": "05/08/2025", "pdf_url": "", "council_file_url": ""},
               {"listed": "189064", "council_file": "26-0204", "title": "Final Ordinance No. 189064",
                "date_raw": "11/20/2026", "pdf_url": "", "council_file_url": ""}]
    monkeypatch.setattr(pull_la, "search", lambda q, s: [r for r in listing if r["listed"].startswith(q[:-1])])
    monkeypatch.setattr(pull_la, "Date", type("D", (), {"today": staticmethod(lambda: date(2026, 12, 5))}))
    assert pull_la.pull_la(log) == 0
    out = published[0]
    assert "188564" in set(out.ordinance_number) and "1888564" not in set(out.ordinance_number)
    assert len(out) == len(held)


def test_a_held_legistar_row_with_no_text_or_number_is_filled_in(monkeypatch, tmp_path):
    held = HELD.assign(text=pd.Series([float("nan")], dtype=object), enactment_number=[None])
    monkeypatch.setattr(plc, "load_published", lambda *a: held.copy())
    monkeypatch.setattr(plc, "jittered_sleep", lambda s: None)
    monkeypatch.setattr(plc, "fetch_window", lambda *a: [{"MatterId": 1, "MatterTypeName": "Ordinance",
                                                          "MatterIntroDate": "2026-11-20T00:00:00",
                                                          "MatterEnactmentNumber": "13800 CMS"}])
    monkeypatch.setattr(plc, "api_get", lambda *a, **k: [{"MatterAttachmentHyperlink": "https://x/a.pdf",
                                                          "MatterAttachmentName": "Ordinance"}])
    monkeypatch.setattr(plc, "extract_text_status", lambda url, session: ("the ordinance", "text"))
    published = []
    monkeypatch.setattr(plc, "validate_and_publish_dataset", lambda df, *a, **k: published.append(df) or 0)
    assert plc.pull_legistar(held_city(tmp_path), log, today=date(2026, 12, 5)) == 0
    row = published[0].iloc[0]
    assert (row["text"], row["enactment_number"], row["attachment_url"]) == ("the ordinance", "13800 CMS", "https://x/a.pdf")


def test_a_document_host_that_answers_429_stops_the_step(monkeypatch, tmp_path):
    monkeypatch.setattr(plc, "load_published", lambda *a: HELD.copy())
    monkeypatch.setattr(plc, "jittered_sleep", lambda s: None)
    monkeypatch.setattr(plc, "fetch_window", lambda *a: [{"MatterId": 2, "MatterTypeName": "Ordinance",
                                                          "MatterIntroDate": "2026-11-20T00:00:00"}])
    monkeypatch.setattr(plc, "api_get", lambda *a, **k: [{"MatterAttachmentHyperlink": "https://x/b.pdf"}])
    monkeypatch.setattr(plc, "extract_text_status", lambda url, session: ("", "download_failed:429"))
    assert plc.pull_legistar(held_city(tmp_path), log, today=date(2026, 12, 5)) == 1
