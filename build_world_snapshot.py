#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2025-present Christopher Soria <chrissoria@berkeley.edu>
# SPDX-License-Identifier: GPL-3.0-or-later
"""
Build the Capitol World snapshot from the federal-bills-active cache.

Writes two files and uploads them next to the dataset on Hugging Face:

    world/world.json       members, committees, the bills with an action in the
                           last 30 days and where each one sits, and the moves
                           of the last 7 days
    world/search.json.gz   every bill, as column arrays, for the search box

build_federal_bills.py calls main() after a successful push. A failure here
never affects the dataset.

Usage:
    python build_world_snapshot.py                 # build and upload
    python build_world_snapshot.py --no-upload     # build into ./world only
    python build_world_snapshot.py --cache other.parquet --out /tmp/world --no-upload
"""

import argparse
import gzip
import json
import logging
import re
import unicodedata
from pathlib import Path

import pandas as pd

import build_federal_bills as bills

log = logging.getLogger("world_snapshot")
SCHEMA = 1
WORLD_DAYS = 30
EVENT_DAYS = 7
SUMMARY_CHARS = 320  # in the map file of a finished Congress, whose official summaries run to pages
LIVE_SUMMARY_CHARS = 700  # the current Congress's summaries are a few sentences: keep them whole
TITLE_CHARS = 160  # in the search index, where a title is one line of a list
WORLD_TITLE_CHARS = 600  # on a bill's own card, which scrolls
TEXT_CHARS = 6000  # a summary in the side files the app fetches when a bill is opened
TEXT_FILES = 16  # those files, by bill number modulo this
ACTION_CHARS = 1500  # a referral to many committees runs long; the app shows it in a scrolling box

STATES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA", "Colorado": "CO",
    "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA", "Hawaii": "HI", "Idaho": "ID",
    "Illinois": "IL", "Indiana": "IN", "Iowa": "IA", "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA",
    "Maine": "ME", "Maryland": "MD", "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN",
    "Mississippi": "MS", "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV",
    "New Hampshire": "NH", "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN", "Texas": "TX",
    "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA", "West Virginia": "WV",
    "Wisconsin": "WI", "Wyoming": "WY", "District of Columbia": "DC", "Puerto Rico": "PR", "Guam": "GU",
    "American Samoa": "AS", "Virgin Islands": "VI", "Northern Mariana Islands": "MP",
}
PARTY = {"Republican": "R", "Democratic": "D", "Independent": "I"}
# Used only for bills fetched before the location columns existed.
STATUS_FALLBACK = {
    "Introduced": ("hopper", "origin"),
    "In Committee": ("committee", "origin"),
    "Reported from Committee": ("committee", "origin"),
    "Calendared": ("calendar", "origin"),
    "Senate Floor": ("floor", "Senate"),
    "Passed House": ("other_chamber", "Senate"),
    "Passed Senate": ("other_chamber", "House"),
    "Passed Both Chambers": ("president", ""),
    "Sent to President": ("president", ""),
    "Signed into Law": ("law", ""),
    "Became Private Law": ("law", ""),
    "Vetoed": ("vetoed", ""),
}
SPONSOR = re.compile(r"^(?:Rep\.|Sen\.|Del\.|Resident Commissioner|Rescom\.)?\s*(.+?)\s*\[([A-Z]+)-([A-Z]{2})(?:-(\d+|At Large))?\]\s*$")


def text_of(value):
    return "" if value is None or (isinstance(value, float) and pd.isna(value)) else str(value)


def name_key(last_first):
    """'Cole, Tom' -> a loose key for joining roster names to sponsor names."""
    last = unicodedata.normalize("NFKD", last_first.split(",")[0])
    return re.sub(r"[^a-z]", "", last.lower())


def display_name(last_first):
    parts = [part.strip() for part in last_first.split(",", 1)]
    return f"{parts[1]} {parts[0]}" if len(parts) == 2 else last_first


def congress_years(congress):
    """(first year, last year) of a Congress: the 118th is (2023, 2025)."""
    start = 1789 + 2 * (int(congress) - 1)
    return start, start + 2


def chamber_in(terms, congress):
    """The chamber a member sat in during `congress`, from the terms Congress.gov lists."""
    start, _ = congress_years(congress)
    sat = [t for t in terms if int(t.get("startYear") or 0) <= start + 1 and int(t.get("endYear") or 9999) > start]
    return ((sat or terms)[-1].get("chamber") if terms else "") or ""


def fetch_roster(congress=None):
    """Members of a Congress (this one unless told otherwise) from Congress.gov."""
    congress = congress or bills.CONGRESS
    members, offset = [], 0
    while True:
        data = bills.api_get(f"/member/congress/{congress}", {"limit": 250, "offset": offset, "currentMember": "false"})
        page = (data or {}).get("members") or []
        members.extend(page)
        offset += 250
        if len(page) < 250:
            break
    roster = []
    for member in members:
        terms = (member.get("terms") or {}).get("item") or []
        chamber = chamber_in(terms, congress)
        roster.append({
            "id": member.get("bioguideId") or "",
            "name": display_name(member.get("name") or ""),
            "sort": member.get("name") or "",
            "party": PARTY.get(member.get("partyName") or "", (member.get("partyName") or "?")[:1]),
            "state": STATES.get(member.get("state") or "", member.get("state") or ""),
            "district": member.get("district"),
            "chamber": "House" if "House" in chamber else ("Senate" if "Senate" in chamber else ""),
        })
    return [member for member in roster if member["id"]]


def fetch_committees(congress=None):
    """Full committees of a Congress (this one unless told otherwise): {code: {name, chamber}}."""
    found, offset = {}, 0
    while True:
        data = bills.api_get(f"/committee/{congress or bills.CONGRESS}", {"limit": 250, "offset": offset})
        page = (data or {}).get("committees") or []
        for committee in page:
            code = committee.get("systemCode") or ""
            if code.endswith("00") and not committee.get("parent"):
                found[code] = {"name": committee.get("name") or code, "chamber": committee.get("chamber") or ""}
        offset += 250
        if len(page) < 250:
            break
    return found


ROLES_SOURCE = "https://unitedstates.github.io/congress-legislators/"
LEADER_TITLES = {
    "Speaker of the House": "speaker",
    "House Majority Leader": "House",
    "Senate Majority Leader": "Senate",
}


def fetch_roles():
    """Committee chairs and chamber leaders from the public-domain congress-legislators project.

    Returns {"chairs": {committee code: bioguide id}, "leaders": {"House"|"Senate"|"speaker": id},
    "current": {bioguide ids of everyone holding a seat today}}.
    Any failure (the host is not on the cloud allowlist, say) returns empty maps: the map
    then shows robots where it would have shown a chair or leader, and marks no one as gone.
    """
    import requests

    roles = {"chairs": {}, "leaders": {}, "current": set()}
    try:
        committees = requests.get(ROLES_SOURCE + "committee-membership-current.json", timeout=20).json()
        for code, people in committees.items():
            if len(code) != 4:
                continue  # subcommittee
            for person in people:
                if (person.get("title") or "") in ("Chair", "Chairman", "Chairwoman") and person.get("bioguide"):
                    roles["chairs"][code.lower() + "00"] = person["bioguide"]
        legislators = requests.get(ROLES_SOURCE + "legislators-current.json", timeout=30).json()
        roles["current"] = {legislator["id"]["bioguide"] for legislator in legislators if legislator.get("id", {}).get("bioguide")}
        for legislator in legislators:
            for role in legislator.get("leadership_roles") or []:
                slot = LEADER_TITLES.get(role.get("title") or "")
                if slot and not role.get("end"):
                    roles["leaders"][slot] = legislator["id"]["bioguide"]
    except Exception as e:
        log.info(f"Chairs and leaders not available ({e}); the map will use robots for those moves")
    return roles


def role_actor(previous, roles):
    """Who would carry a bill out of `previous` (a location key): (member id, role label) or (None, None)."""
    parts = (previous or "").split(":")
    kind = parts[0]
    if kind == "committee":
        chair = roles["chairs"].get(parts[-1])
        return (chair, "committee chair") if chair else (None, None)
    if kind in ("calendar", "floor"):
        chamber = next((part for part in parts if part in ("House", "Senate")), "")
        leader = roles["leaders"].get(chamber)
        return (leader, "majority leader") if leader else (None, None)
    return None, None


def committee_key(name):
    name = re.sub(r"\b(house|senate|committee|subcommittee|on|the|and)\b", " ", name.lower())
    return re.sub(r"[^a-z]", "", name)


def resolve_sponsors(df, roster):
    """Return (member list, sponsor id per row). Sponsors missing from the roster get an 'x-' id."""
    by_id = {member["id"]: member for member in roster}
    by_key = {}
    for member in roster:
        by_key.setdefault((name_key(member["sort"]), member["state"]), []).append(member)

    extra, cache, ids = {}, {}, []
    bioguide = df["sponsor_bioguide_id"] if "sponsor_bioguide_id" in df.columns else [None] * len(df)
    for full, known in zip(df["sponsor_full_name"], bioguide):
        full, known = text_of(full), text_of(known)
        if known in by_id:
            ids.append(known)
            continue
        if full in cache:
            ids.append(cache[full])
            continue
        match = SPONSOR.match(full)
        member_id = ""
        if match:
            name, party, state, district = match.groups()
            candidates = by_key.get((name_key(name), state), [])
            if len(candidates) > 1 and district and district.isdigit():
                candidates = [c for c in candidates if str(c["district"]) == district] or candidates
            if len(candidates) > 1:
                first = name.split(",", 1)[1].strip().split(" ")[0].lower() if "," in name else ""
                candidates = [c for c in candidates if c["name"].lower().startswith(first)] or candidates
            if candidates:
                member_id = candidates[0]["id"]
            else:
                member_id = "x-" + re.sub(r"[^a-z0-9]+", "-", f"{name} {state}".lower()).strip("-")
                extra.setdefault(member_id, {
                    "id": member_id, "name": display_name(name), "sort": name, "party": party[:1], "state": state,
                    "district": int(district) if district and district.isdigit() else None,
                    "chamber": "House" if full.startswith(("Rep.", "Del.", "Res")) else "Senate",
                })
        cache[full] = member_id
        ids.append(member_id)
    return list(by_id.values()) + list(extra.values()), ids


def location_key(loc):
    return ":".join(part for part in (loc["kind"], loc["chamber"], loc["committee"]) if part)


def row_location(row, committees_by_key):
    """Where a bill sits: the stored location if there is one, else a guess from its status."""
    kind = text_of(row.get("location_kind"))
    if kind:
        return {
            "kind": kind,
            "chamber": text_of(row.get("location_chamber")),
            "committee": text_of(row.get("location_committee_code")),
        }, False
    origin = text_of(row.get("chamber_of_origin"))
    kind, chamber = STATUS_FALLBACK.get(text_of(row.get("status")), ("referral_desk", "origin"))
    chamber = origin if chamber == "origin" else chamber
    if kind == "other_chamber" and text_of(row.get("bill_type")) in ("HRES", "SRES"):
        kind, chamber = "adopted", origin  # a one-chamber resolution has nowhere else to go
    committee = ""
    if kind == "committee":
        action = text_of(row.get("last_action_text"))
        found = bills._COMMITTEE_NAME.search(action)
        in_senate = "Senate" in action or (origin == "Senate" and "House" not in action)
        if found:
            committee = committees_by_key.get(("Senate" if in_senate else "House", committee_key(found.group(1))), "")
        if committee:
            chamber = "Senate" if committee.startswith("s") else "House"
        else:
            kind = "referral_desk"
    return {"kind": kind, "chamber": chamber, "committee": committee}, True


NAMED_SENATOR = re.compile(r"Senator ([A-Z][\w'\-]+(?: [A-Z][\w'\-]+)?)")
NAMED_MEMBER = re.compile(r"\b(?:Mr|Ms|Mrs|Miss)\. ([A-Z][\w'\-]+(?: [A-Z][\w'\-]+)?)(?: \(([A-Z]{2})\))?")


def make_actor_finder(members):
    """Return find(texts) -> member id for a legislator the action text names, when the name is unambiguous."""
    by_name = {}
    for member in members:
        last = name_key(member["sort"]) if member.get("sort") else re.sub(r"[^a-z]", "", member["name"].split(" ")[-1].lower())
        by_name.setdefault((member["chamber"], last), []).append(member)

    def find(texts):
        for text in texts:
            for pattern, chamber in ((NAMED_SENATOR, "Senate"), (NAMED_MEMBER, "House")):
                for match in pattern.finditer(text):
                    key = re.sub(r"[^a-z]", "", unicodedata.normalize("NFKD", match.group(1)).lower())
                    candidates = by_name.get((chamber, key), [])
                    state = match.group(2) if pattern is NAMED_MEMBER else None
                    if state:
                        candidates = [c for c in candidates if c["state"] == state]
                    if len(candidates) == 1:
                        return candidates[0]["id"]
        return None

    return find


def bill_events(bill_id, row, final, since, find_actor=None, roles=None):
    """Moves in the last EVENT_DAYS days: one event each time the bill's location changes.

    `actor` is the legislator who carried it: the sponsor when the bill is introduced,
    otherwise a member named in that day's action text, otherwise None.
    """
    sponsor = text_of(row.get("sponsor_id")) or None
    try:
        history = json.loads(text_of(row.get("recent_actions")) or "[]")
    except ValueError:
        history = []
    if not history:
        if text_of(row.get("date_last_action")) >= since:
            return [{"bill": bill_id, "date": text_of(row.get("date_last_action")), "from": None,
                     "to": location_key(final), "text": text_of(row.get("last_action_text"))[:140],
                     "actor": None, "actor_role": None}]
        return []
    bill_type, origin = text_of(row.get("bill_type")), text_of(row.get("chamber_of_origin"))
    events, previous = [], None
    oldest_first = history[::-1]
    for count in range(1, len(oldest_first) + 1):
        seen = oldest_first[:count][::-1]
        found = bills.classify_location(seen, bill_type, origin)
        if not found["kind"]:
            continue
        key = location_key({"kind": found["kind"], "chamber": found["chamber"], "committee": found["committee_code"]})
        action = oldest_first[count - 1]
        if key != previous:
            if action["date"] >= since:
                if previous is None:
                    actor, actor_role = sponsor, "sponsor"
                else:
                    same_day = [a["text"] for a in oldest_first[:count] if a["date"] == action["date"]][::-1]
                    actor = find_actor(same_day) if find_actor else None
                    actor_role = "named in the record" if actor else None
                    if not actor and roles:
                        actor, actor_role = role_actor(previous, roles)
                events.append({"bill": bill_id, "date": action["date"], "from": previous, "to": key,
                               "text": action["text"][:140], "actor": actor, "actor_role": actor_role})
            previous = key
    return events


_FAILED_VOTE = re.compile(r"\bfailed\b|not invoked|rejected in (?:the )?(?:senate|house)", re.I)
# How far a bill has got, as one digit per bill in the search index.
STAGES = ("in_committee", "out_of_committee", "failed_floor_vote", "passed_one_chamber", "passed_both_chambers", "law")


def stage_of(status, last_action, kind=""):
    """Index into STAGES. `kind` is the stricter location reading, where a bill has one."""
    if status in ("Signed into Law", "Became Private Law") or kind == "law":
        return 5
    if status in ("Sent to President", "Vetoed", "Passed Both Chambers") or kind in ("president", "vetoed"):
        return 4
    if status in ("Passed House", "Passed Senate") or kind in ("other_chamber", "conference", "adopted"):
        return 3
    if _FAILED_VOTE.search(last_action or ""):
        return 2
    if status in ("Reported from Committee", "Calendared", "Senate Floor") or kind in ("calendar", "floor"):
        return 1
    return 0


# Why a bill is dead, as one character per bill in the search index and a `fate` on the map's bills.
# "." is a bill that is alive or that succeeded. Two causes are events: a veto and a lost floor
# vote. The rest depend on the calendar: in a finished Congress every other bill died where it
# stood on the last day, and in the current one a bill with no action for a year is presumed dead
# (in the 113th to 118th Congresses, 96 in 100 such bills never moved again).
FATES = {
    "v": "vetoed",
    "f": "lost a floor vote",
    "s": "no action in a year",
    "c": "died in committee",
    "w": "died waiting for a floor vote",
    "o": "died in the other chamber",
    "b": "passed both chambers in some form, never became law",
}
SILENT_DAYS = 365


def clipped(text, limit):
    """`text` cut to `limit` characters, with an ellipsis when something was lost."""
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def summary_files(df):
    """The summaries too long for the map file, as {file number: {bill id: summary}}.

    The app shows the short one at once and swaps this in when a bill is opened.
    """
    files = {}
    for congress, kind, number, summary in zip(df["congress"], df["bill_type"], df["bill_number"], df["short_summary"]):
        summary = text_of(summary).strip()
        if len(summary) > SUMMARY_CHARS:
            files.setdefault(int(number) % TEXT_FILES, {})[f"{congress}-{kind.lower()}-{number}"] = clipped(summary, TEXT_CHARS)
    return files


def fate_of(status, last_action, kind, last_date, final, silent_before):
    """One key of FATES, or "." for a bill that is not dead."""
    stage = stage_of(status, last_action, kind)
    if kind == "vetoed" or status == "Vetoed":
        return "v"
    if stage == 5 or kind == "adopted":
        return "."
    if stage == 2:
        return "f"
    if final:
        if kind in ("calendar", "floor"):
            return "w"
        if kind == "other_chamber":
            return "o"
        if kind in ("conference", "president") or stage == 4:
            return "b"
        return "c"
    return "s" if last_date and last_date < silent_before else "."


def read_pending(pending_file, known_ids, congress=None):
    """Bills the dataset leaves out because their text is not published yet (of `congress` only, if given)."""
    try:
        if not pending_file or not Path(pending_file).exists():
            return pd.DataFrame()
        pending = pd.read_parquet(pending_file)
        if pending.empty:
            return pending
        if congress is not None:
            pending = pending[pending["congress"].astype(str) == str(congress)].copy()
        pending["id"] = [f"{c}-{str(t).lower()}-{n}" for c, t, n in
                         zip(pending["congress"], pending["bill_type"], pending["bill_number"])]
        return pending[~pending["id"].isin(known_ids)].drop_duplicates("id").reset_index(drop=True)
    except Exception as e:
        log.warning(f"Could not read the bills without text: {e}")
        return pd.DataFrame()


def build(cache_file, roster=None, committees=None, roles=None, pending_file=None, congress=None, world_days=WORLD_DAYS,
          final=False):
    """Build the map file and the search index from a bills table.

    `congress` names a finished Congress to build instead of the current one,
    `world_days=None` puts every bill on the map rather than the recently active
    ones, and `final` says the Congress has ended, so every bill that did not
    succeed is dead.
    """
    wanted = [
        "bill_type", "bill_number", "congress", "title", "status", "last_action_text", "date_last_action",
        "date_introduced", "sponsor_full_name", "sponsor_party", "sponsor_state", "num_cosponsors",
        "chamber_of_origin", "policy_area", "short_summary", "url", "sponsor_bioguide_id", "recent_actions",
        "location_kind", "location_chamber", "location_committee_code", "location_committee_name",
    ]
    import pyarrow.parquet as pq
    available = set(pq.ParquetFile(cache_file).schema.names)
    df = pd.read_parquet(cache_file, columns=[c for c in wanted if c in available])
    # From 2027 the table holds more than one Congress; the map shows one (found 2026-12-05 by the dataset audit).
    present = sorted({int(c) for c in df["congress"].astype(str) if c.isdigit()})
    if congress is None:
        congress = int(bills.CONGRESS)
        if present and congress not in present:
            # A new Congress before its first bills are listed: the map stays on the newest one with bills.
            congress = max([c for c in present if c < congress] or present)
            log.info(f"No bills of the {bills.ordinal(bills.CONGRESS)} Congress yet; the map shows the "
                     f"{bills.ordinal(congress)}")
    congress = int(congress)
    df = df[df["congress"].astype(str) == str(congress)]
    df = df.sort_values(["date_last_action", "bill_type", "bill_number"], ascending=[False, True, True]).reset_index(drop=True)

    roster = fetch_roster(congress) if roster is None else roster
    committees = fetch_committees(congress) if committees is None else committees
    if not roster:
        raise RuntimeError("member roster came back empty")
    committees_by_key = {(info["chamber"], committee_key(info["name"])): code for code, info in committees.items()}

    members, sponsor_ids = resolve_sponsors(df, roster)
    df["sponsor_id"] = sponsor_ids
    df["id"] = [f"{c}-{t.lower()}-{n}" for c, t, n in zip(df["congress"], df["bill_type"], df["bill_number"])]

    data_through = text_of(df["date_last_action"].max())
    world_since = "" if world_days is None else (pd.Timestamp(data_through) - pd.Timedelta(days=world_days)).strftime("%Y-%m-%d")
    event_since = (pd.Timestamp(data_through) - pd.Timedelta(days=EVENT_DAYS)).strftime("%Y-%m-%d")
    silent_before = (pd.Timestamp(data_through) - pd.Timedelta(days=SILENT_DAYS)).strftime("%Y-%m-%d")

    find_actor = make_actor_finder(members)
    roles = fetch_roles() if roles is None else roles
    known = {member["id"] for member in members}
    # The roster has everyone who sat in this Congress, so a seat that changed hands has two people in it. The app
    # lists someone marked "left" but does not count or seat them. Only for the Congress now sitting (the list is of
    # today's members), and only if the list arrived and looks whole.
    current = roles.get("current") or set()
    gone = known - current
    if not final and congress == int(bills.CONGRESS) and current and len(gone) < len(known) / 4:
        for member in members:
            if member["id"] in gone:
                member["left"] = True
        log.info(f"{len(gone)} members of the roster no longer hold a seat")
    roles = {
        "chairs": {code: who for code, who in roles["chairs"].items() if who in known},
        "leaders": {slot: who for slot, who in roles["leaders"].items() if who in known},
    }
    world_bills, events, used_committees, guessed = [], [], {}, 0
    for row in df[df["date_last_action"] >= world_since].to_dict("records"):
        loc, was_guess = row_location(row, committees_by_key)
        guessed += was_guess
        if loc["committee"]:
            used_committees[loc["committee"]] = used_committees.get(loc["committee"], 0) + 1
        summary = text_of(row.get("short_summary")).strip()
        fate = fate_of(text_of(row.get("status")), text_of(row.get("last_action_text")), loc["kind"],
                       text_of(row.get("date_last_action")), final, silent_before)
        world_bills.append({
            "id": row["id"],
            "type": row["bill_type"],
            "number": text_of(row["bill_number"]),
            "title": clipped(text_of(row.get("title")), WORLD_TITLE_CHARS),
            "sponsor": row["sponsor_id"],
            "cosponsors": int(row.get("num_cosponsors") or 0),
            "policy_area": text_of(row.get("policy_area")),
            "status": text_of(row.get("status")),
            "loc": loc,
            "last_action": {"date": text_of(row.get("date_last_action")), "text": text_of(row.get("last_action_text"))[:ACTION_CHARS]},
            "introduced": text_of(row.get("date_introduced")),
            "summary": clipped(summary, SUMMARY_CHARS if final else LIVE_SUMMARY_CHARS),
            "url": text_of(row.get("url")),
            **({"fate": fate} if fate != "." else {}),
        })
        events.extend(bill_events(row["id"], row, loc, event_since, find_actor, roles))
    events.sort(key=lambda event: event["date"])
    for seq, event in enumerate(events):
        event["seq"] = seq

    in_world = pd.Series([bill["sponsor"] for bill in world_bills]).value_counts().to_dict()
    in_total = df["sponsor_id"].value_counts().to_dict()
    committee_names = {code: info["name"] for code, info in committees.items()}
    titles = {}
    for code, who in roles["chairs"].items():
        titles.setdefault(who, f"Chair, {committee_names.get(code, code)}")
    for slot, who in roles["leaders"].items():
        titles[who] = "Speaker of the House" if slot == "speaker" else f"{slot} Majority Leader"
    for member in members:
        member["n_world"] = int(in_world.get(member["id"], 0))
        member["n_total"] = int(in_total.get(member["id"], 0))
        member["role"] = titles.get(member["id"], "")
        member.pop("sort", None)
    committee_list = [
        {"code": code, "name": info["name"], "chamber": info["chamber"], "n_bills": used_committees.get(code, 0)}
        for code, info in sorted(committees.items())
    ]
    for code, count in used_committees.items():
        if code not in committees:
            committee_list.append({"code": code, "name": code, "chamber": "Senate" if code.startswith("s") else "House",
                                   "n_bills": count})

    world = {
        "schema": SCHEMA,
        "generated_at": pd.Timestamp.now(tz="UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_through": data_through,
        "congress": congress,
        "window": {"world_since": world_since, "events_since": event_since},
        "counts": {
            "total": int(len(df)),
            "world": len(world_bills),
            "events": len(events),
            "guessed_locations": int(guessed),
            "by_status": {k: int(v) for k, v in df["status"].value_counts().items()},
            "by_kind": pd.Series([bill["loc"]["kind"] for bill in world_bills]).value_counts().to_dict(),
        },
        "roles": roles,
        "members": members,
        "committees": committee_list,
        "bills": world_bills,
        "events": events,
    }

    # The search index covers every bill, including the ones too new to have text.
    pending = read_pending(pending_file, set(df["id"]), congress)
    if len(pending):
        bioguide = pending["sponsor_bioguide_id"] if "sponsor_bioguide_id" in pending else pd.Series("", index=pending.index)
        pending["sponsor_id"] = [s if s in known else "" for s in bioguide.fillna("")]
        index_df = pd.concat([df, pending], ignore_index=True)
    else:
        index_df = df
    world["counts"]["pending"] = int(len(pending))
    if final:
        world["final"] = True
        world["years"] = list(congress_years(congress))

    def column(name):
        return index_df[name].fillna("").astype(str) if name in index_df else pd.Series("", index=index_df.index)

    fates = "".join(fate_of(s, a, k, d, final, silent_before) for s, a, k, d in
                    zip(column("status"), column("last_action_text"), column("location_kind"), column("date_last_action")))
    world["counts"]["dead"] = {code: fates.count(code) for code in FATES if code in fates}
    names = {member["id"]: f"{member['name']} ({member['party']}-{member['state']})" for member in members}
    sponsors = sorted({s for s in index_df["sponsor_id"] if s in known})
    sponsor_index = {member_id: i for i, member_id in enumerate(sponsors)}
    statuses = sorted(s for s in column("status").unique() if s)
    areas = sorted(a for a in column("policy_area").unique() if a)
    search = {
        "schema": SCHEMA,
        "data_through": data_through,
        "pending": int(len(pending)),
        "sponsors": sponsors,
        "sponsor_names": [names.get(s, "") for s in sponsors],
        "fates": FATES,
        "statuses": statuses,
        "policy_areas": areas,
        "stages": list(STAGES),
        "id": index_df["id"].tolist(),
        "title": [text_of(t)[:TITLE_CHARS] for t in index_df["title"]],
        "sponsor": [sponsor_index.get(s, -1) for s in index_df["sponsor_id"]],
        "status": [statuses.index(s) if s in statuses else -1 for s in column("status")],
        "policy_area": [areas.index(a) if a in areas else -1 for a in column("policy_area")],
        "date": column("date_last_action").tolist(),
        "introduced": [d[:10] for d in column("date_introduced")],
        # One character per bill: the sponsor's party, and how far the bill has got.
        "party": "".join(p[:1].upper() if p[:1].upper() in ("D", "R", "I") else "?" for p in column("sponsor_party")),
        "stage": "".join(str(stage_of(s, a, k)) for s, a, k in
                         zip(column("status"), column("last_action_text"), column("location_kind"))),
        # One character per bill: why it is dead (a key of `fates`), or "." if it is not.
        "fate": fates,
    }
    return world, search


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build the Capitol World snapshot")
    parser.add_argument("--cache", default=str(bills.CACHE_FILE), help="bills parquet to read")
    parser.add_argument("--out", default=str(bills.SCRIPT_DIR / "world"), help="directory to write into")
    parser.add_argument("--pending", default=str(bills.PENDING_FILE), help="bills left out for having no text yet")
    parser.add_argument("--no-upload", action="store_true", help="write the files but do not upload them")
    args = parser.parse_args(argv)

    world, search = build(args.cache, pending_file=args.pending)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    world_file, search_file = out / "world.json", out / "search.json.gz"
    world_file.write_text(json.dumps(world, ensure_ascii=False, separators=(",", ":")))
    with gzip.open(search_file, "wt", encoding="utf-8") as handle:
        json.dump(search, handle, ensure_ascii=False, separators=(",", ":"))
    counts = world["counts"]
    log.info(f"World snapshot: {counts['world']} bills, {len(world['members'])} members, {counts['events']} events, "
             f"{counts['guessed_locations']} guessed locations; world.json {world_file.stat().st_size // 1024} KB, "
             f"search.json.gz {search_file.stat().st_size // 1024} KB")

    if args.no_upload:
        return 0
    if not bills.HF_TOKEN:
        log.error("No HuggingFace token; snapshot written locally but not uploaded")
        return 1
    from huggingface_hub import HfApi
    api = HfApi(token=bills.HF_TOKEN)
    for path in (world_file, search_file):
        api.upload_file(path_or_fileobj=str(path), path_in_repo=f"world/{path.name}", repo_id=bills.HF_REPO,
                        repo_type="dataset", commit_message=f"Update world/{path.name}")
    log.info(f"Uploaded world snapshot to {bills.HF_REPO}/world")
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
