#!/usr/bin/env python3
"""
Write the file Capitol World reads for a county board or a city council: one
body that meets in one room.

It is made from the tables a local body's dataset has (build_sd_county.py
writes them for the San Diego County Board of Supervisors): items, meetings,
agenda_items, votes and the members. The file is world/chamber.json.gz beside
the dataset, and holds everything the app shows, in lists that run in
parallel:

    members   everyone who has sat on the body, with their seat and dates
    items     everything filed: its number, title, kind, subject, and the last
              thing done with it
    meetings  every meeting, newest first
    agenda    one entry per item on a meeting's agenda: what was done, the
              tally, and how each member voted, as one letter per member in
              the order of `members` (see VOTE_LETTERS)

A body's entry in bodies.json may give its room a first day (`from`) and a
length for titles (`titles`): a record of many decades is a download of many
megabytes, so such a room shows the years from that day and the dataset has
the rest.

    python build_chamber_snapshot.py                      # San Diego County, published
    python build_chamber_snapshot.py --body sd-council    # the San Diego City Council
    python build_chamber_snapshot.py --tables sdcounty --no-upload
"""

import argparse
import gzip
import json
import logging
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

import bodies
import build_federal_bills as bills

log = logging.getLogger(__name__)

FILE = "world/chamber.json.gz"
TABLES = ("items", "meetings", "agenda_items", "votes")
# The bodies that have a file: where each one's tables are published and kept here, and what its table of members is called.
BODIES = bodies.chambers()
# A role that says no more than that the person sits on the body, or for which district: "Supervisor", "District II Supervisor".
PLAIN_ROLE = re.compile(r"(district\s+\S+\s+)?(member|councilmember|council member|supervisor)(,?\s+district\s+\S+)?", re.I)

# One letter for each way a member's vote is recorded; "-" where the record has none for them.
VOTE_LETTERS = {"AYE": "A", "NO": "N", "ABSENT": "X", "NOT PRESENT": "X", "EXCUSED": "X", "RECUSED": "R", "ABSTAIN": "S", "ABSTAINED": "S",
                "NON-VOTING": "V"}
# Other spellings of the same ways, which the file's legend does not list (it names each letter once, as above). Until
# 2026-12-05 these showed as "-", no record: 222 RECUSAL in Sacramento, 142 RECUSE, and AWAY and LATE. The kinds are those
# the one dataset gives them (build_ca_county_boards.VOTE_KINDS).
SPELLINGS = {"RECUSAL": "R", "RECUSE": "R", "DISQUALIFIED": "R", "AWAY": "X", "LATE": "X", "ABSTENTION": "S", "PRESENT": "S"}
RESULT_LETTERS = {"Pass": "P", "Fail": "F"}


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def listed(values):
    """The different values of a column, commonest first, and each row's place in that list."""
    values = values.fillna("").astype(str)
    names = values.value_counts().index.tolist()
    place = {name: index for index, name in enumerate(names)}
    return names, [place[value] for value in values]


def family(name):
    """A person's family name, as far as the name shows it: the last word, a rank or a "Jr." after it set aside."""
    name = re.sub(r"\s*\([^)]*\)\s*$", "", name)
    name = re.sub(r",?\s+(Jr|Sr|II|III|IV)\.?$", "", name).strip(" ,")
    return name.split(" ")[-1]


def office(role, seated):
    """What a member's role says beyond the seat itself: "Chair" of "Chair, District 3", nothing of "District II Supervisor"."""
    role = role or ""
    if PLAIN_ROLE.fullmatch(role):
        return ""
    if not seated or not re.search(r"\bdistrict\b", role, re.I):
        return role
    rest = re.sub(r"\b(supervisor|councilmember|council member|member),?", " ", role, flags=re.I)
    rest = re.sub(r"\bdistrict\s+[0-9IVX]+\b", " ", rest, flags=re.I)
    return re.sub(r"\s+", " ", rest).strip(" ,-–·")


def members_of(table, surnames=None, today=None):
    """
    One entry a person. Someone who has held two seats is given the later one, and the whole of their time. A family name of
    more than one word cannot be told from the name, so it is given: {"Marni von Wilpert": "von Wilpert"}. Someone no longer
    serving whose term the source still has running (to 2200, in one) left when they last voted.
    """
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    people, surnames = [], {slug(name): surname for name, surname in (surnames or {}).items()}
    for name, seats in table.groupby("name", sort=False):
        seats = seats.sort_values(["serving", "start"])
        last = seats.iloc[-1]
        serving = bool(seats["serving"].any())
        ends = [end for end in seats["end"].fillna("") if end]
        firsts = [day for day in seats["first_vote"].fillna("") if day]
        lasts = [day for day in seats["last_vote"].fillna("") if day]
        end = (last["end"] or "") if serving else (max(ends) if ends else "")
        if not serving and end > today:
            end = max(lasts) if lasts else ""
        people.append({
            "id": slug(name),
            "name": name,
            "surname": surnames.get(slug(name)) or family(name),
            "seat": None if pd.isna(last["district"]) else int(last["district"]),
            "role": "" if not serving and len(seats) > 1 else office(last["role"], not pd.isna(last["district"])),
            "start": min(seats["start"].fillna("")) or "",
            "end": end,
            "serving": serving,
            "first_vote": min(firsts) if firsts else "",
            "last_vote": max(lasts) if lasts else "",
            "votes": int(seats["votes"].max()),
        })
    return sorted(people, key=lambda person: (not person["serving"], person["seat"] or 0, person["start"]))


def letter_of(vote):
    return VOTE_LETTERS.get(vote) or SPELLINGS.get(vote, "-")


def entry_key(table, by_meeting):
    """How a vote finds its agenda entry: by meeting and item where both tables say the meeting (an item's id is not
    always unique across meetings: Alpine, Inyo, Long Beach's two systems), else by item."""
    return list(zip(table["meeting_id"], table["item_id"])) if by_meeting else list(table["item_id"])


def votes_by_item(votes, members, agenda=None):
    """For each agenda entry, one letter per member, all from one motion.

    Until 2026-12-05 each member's last row won, so on an item voted on more than once a member could show one motion's
    vote beside another's tally (San Luis Obispo 1026-C-3: NO on the first motion, AYE on the second; the room showed A).
    Now the letters are of one motion: the one whose ayes and noes are the entry's own, or if none or several are, the last.
    """
    seat = {member["name"]: index for index, member in enumerate(members)}
    by_meeting = agenda is not None and "meeting_id" in votes.columns and "meeting_id" in agenda.columns
    keys = entry_key(votes, by_meeting)
    motions = votes["motion"] if "motion" in votes.columns else pd.Series(0, index=votes.index)
    order = lambda motion: (0, int(motion)) if str(motion).strip().lstrip("-").isdigit() else (-1, 0)
    rows = {}
    for key, motion, name, vote in zip(keys, motions, votes["member"], votes["vote"]):
        rows.setdefault(key, {}).setdefault(order(motion), []).append((name, vote))
    tally = {}
    if agenda is not None and {"ayes", "noes"} <= set(agenda.columns):
        for key, ayes, noes in zip(entry_key(agenda, by_meeting), agenda["ayes"], agenda["noes"]):
            tally[key] = (whole(ayes), whole(noes))
    cast = {}
    for key, by_motion in rows.items():
        chosen = sorted(by_motion)
        if len(chosen) > 1 and key in tally:
            same = [motion for motion in chosen if (sum(vote == "AYE" for _, vote in by_motion[motion]),
                                                    sum(vote == "NO" for _, vote in by_motion[motion])) == tally[key]]
            chosen = same if len(same) == 1 else chosen
        letters, seen = ["-"] * len(members), False
        for name, vote in by_motion[chosen[-1]]:
            if name in seat:
                letters[seat[name]], seen = letter_of(vote), True
        if seen:
            cast[key] = "".join(letters)
    return cast


def plain(table):
    """A table with "" wherever it has nothing. A column of whole numbers or of yes and no that has gaps cannot hold "" as it is."""
    kept = [column for column in table.columns if str(table[column].dtype) in ("Int64", "Float64", "boolean")]
    return table.astype({column: object for column in kept}).fillna("")


def whole(value):
    return int(value) if value != "" else 0


def shortened(title, most):
    """A title of no more than `most` letters, cut at a word and marked as cut."""
    return title if not most or len(title) <= most else title[:most].rsplit(" ", 1)[0].rstrip(" ,;:(") + "…"


def build(tables, today=None, surnames=None, start="", titles=0):
    """The room's file. With `start`, the meetings from that day and the items filed since or on their agendas; with `titles`,
    no title longer than that."""
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    items, meetings, agenda, votes = (plain(tables[name]) for name in TABLES[:4])
    if start:
        meetings = meetings[meetings["date"] >= start]
        agenda = agenda[agenda["meeting_id"].isin(set(meetings["meeting_id"]))]
        items = items[(items["date"] >= start) | items["matter_id"].isin(set(agenda["matter_id"]))]
    if titles:
        items = items.assign(title=[shortened(title, titles) for title in items["title"]])
    members = members_of(tables["members"], surnames, today)
    person = {member["name"]: index for index, member in enumerate(members)}

    items = items.sort_values(["date", "matter_id"], ascending=[False, False]).reset_index(drop=True)
    at = {matter: index for index, matter in enumerate(items["matter_id"])}
    meetings = meetings.sort_values(["date", "meeting_id"], ascending=[False, False]).reset_index(drop=True)
    meeting_at = {meeting: index for index, meeting in enumerate(meetings["meeting_id"])}
    agenda = agenda[agenda["meeting_id"].isin(meeting_at)].copy()
    agenda["meeting"] = agenda["meeting_id"].map(meeting_at)
    agenda = agenda.sort_values(["meeting", "sequence"]).reset_index(drop=True)
    cast = votes_by_item(votes, members, agenda)

    # The lists of names are made once the rows are in their final order, since each row keeps its place in them.
    kinds, kind = listed(items["doc_type"])
    statuses, status = listed(items["status"])
    bodies, body = listed(pd.concat([items["body"], meetings["body"]], ignore_index=True))
    subjects, subject = listed(items["subject"])
    actions, action = listed(pd.concat([items["last_action"], agenda["action"]], ignore_index=True))

    acted = agenda.loc[agenda["action"] != "", "date"]
    data_through = max([d for d in acted if d <= today] or [d for d in meetings["date"] if d <= today] or [today])
    return {
        "schema": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "data_through": data_through,
        "vote_letters": {letter: name.title() for name, letter in VOTE_LETTERS.items() if name != "NOT PRESENT"},
        "members": members,
        "kinds": kinds, "statuses": statuses, "bodies": bodies, "subjects": subjects, "actions": actions,
        "items": {
            "id": items["matter_id"].tolist(),
            "file": items["matter_file"].tolist(),
            "title": items["title"].tolist(),
            "kind": kind,
            "status": status,
            "body": body[:len(items)],
            "subject": subject,
            "filed": items["date"].tolist(),
            "agenda": items["agenda_date"].tolist(),
            "acted": items["last_action_date"].tolist(),
            "action": action[:len(items)],
            "result": [RESULT_LETTERS.get(value, "") for value in items["result"]],
            "ayes": [whole(n) for n in items["ayes"]],
            "noes": [whole(n) for n in items["noes"]],
            "mover": [person.get(name, -1) for name in items["mover"]],
            "seconder": [person.get(name, -1) for name in items["seconder"]],
            "times": [whole(n) for n in items["times_on_agenda"]],
            "has_text": [1 if text else 0 for text in items["text"]] if "text" in items.columns else [0] * len(items),
            "url": items["url"].tolist(),
        },
        "meetings": {
            "id": meetings["meeting_id"].tolist(),
            "date": meetings["date"].tolist(),
            "time": meetings["time"].tolist(),
            "body": body[len(items):],
            "place": meetings["location"].tolist(),
            "url": meetings["url"].tolist(),
            "agenda_url": meetings["agenda_url"].tolist(),
            "minutes_url": meetings["minutes_url"].tolist(),
            "items": [whole(n) for n in meetings["items"]],
        },
        "agenda": {
            "meeting": [int(n) for n in agenda["meeting"]],
            "item": [at.get(matter, -1) for matter in agenda["matter_id"]],
            "number": agenda["agenda_number"].tolist(),
            "action": action[len(items):],
            "result": [RESULT_LETTERS.get(value, "") for value in agenda["result"]],
            "ayes": [whole(n) for n in agenda["ayes"]],
            "noes": [whole(n) for n in agenda["noes"]],
            "votes": [cast.get(key, "") for key in entry_key(agenda, "meeting_id" in votes.columns and "meeting_id" in agenda.columns)],
        },
    }


def entry_of(key):
    """How the one dataset of county boards or of city councils keeps a body (its earlier record, the bodies that are the
    board, votes held back), or None for a body in neither (San Diego County, in a dataset of its own)."""
    if not key:
        return None
    import build_ca_city_councils as cities
    import build_ca_county_boards as boards
    return {**boards.COUNTIES, **cities.CITIES}.get(key)


def as_published(tables, entry, earlier=None):
    """A body's own tables (raw/<place>/) made what its dataset publishes from them (build_ca_county_boards.build_county).

    Until 2026-12-05 a room was made from the reader's own tables as they were, so Long Beach's left out its earlier record
    (Legistar, 2004 to 2023: 98.6% of its votes), Monterey's and Solano's held every body of the county where the dataset
    has the Board's meetings only, and a room's votes were not held back where the dataset's are.
    """
    import build_ca_county_boards as boards
    own = dict(tables)
    if entry.get("earlier"):
        if earlier is None:
            raise FileNotFoundError("the body has an earlier record and its tables were not found")
        own = boards.with_earlier(own, earlier, entry["earlier"])
    if entry.get("bodies"):
        own = boards.the_board(own, entry["bodies"])
    if entry.get("hold_votes"):
        own = boards.without_votes(own)
    return own


def read_tables(body, folder=None, key=None):
    """A body's tables as last written here, or as published, made what its dataset publishes. Its table of members is
    given the one name, "members". A body with an earlier record has that record's tables in earlier/ beside its own (as
    published), or in the folder its entry names (here)."""
    files = {**{name: name for name in TABLES}, "members": body["members"]}
    entry = entry_of(key)
    later = bool(entry and entry.get("earlier"))
    if folder:
        own = {name: pd.read_parquet(Path(folder) / f"{file}.parquet") for name, file in files.items()}
        place = Path(folder) / "earlier"
        if later and not place.is_dir():
            place = bills.SCRIPT_DIR / entry["earlier"]["folder"].format(key=key)
        earlier = {name: pd.read_parquet(place / f"{name}.parquet") for name in files} if later else None
    else:
        from huggingface_hub import hf_hub_download
        where = body.get("tables", "data")  # a county board's are under raw/<county>/ in the one dataset of county boards
        fetch = lambda path: pd.read_parquet(hf_hub_download(body["repo"], path, repo_type="dataset", token=bills.HF_TOKEN))
        own = {name: fetch(f"{where}/{file}.parquet") for name, file in files.items()}
        earlier = {name: fetch(f"{where}/earlier/{name}.parquet") for name in files} if later else None
    return as_published(own, entry, earlier) if entry else own


def write(snapshot, out_dir):
    path = Path(out_dir) / FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(path, "wt", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, separators=(",", ":"))
    return path


def upload(path, repo, file=FILE):
    problem = bills.hf_write_problem(repo)
    if problem:
        log.error(f"Chamber file not uploaded: {problem}")
        return False
    from huggingface_hub import HfApi
    HfApi(token=bills.HF_TOKEN).upload_file(path_or_fileobj=str(path), path_in_repo=file, repo_id=repo, repo_type="dataset",
                                            commit_message="Update the file Capitol World reads")
    return True


def repo_files(repo):
    from huggingface_hub import HfApi
    return {f.path: f.last_commit.date for f in HfApi(token=bills.HF_TOKEN).list_repo_tree(
        repo, repo_type="dataset", recursive=True, expand=True) if hasattr(f, "size") and f.last_commit}


def orphan_rooms(repo, files=None):
    """Room files of a dataset that no body's entry in bodies.json names: nothing rebuilds them, so they stand as they were.
    Amador's (2026-10-13) still shows per-member votes the dataset has held back since 2026-10-14. Named, never deleted
    here: taking a published file down is for its owner to do."""
    files = files if files is not None else repo_files(repo)
    named = {body.get("file", FILE) for body in BODIES.values() if body["repo"] == repo}
    return sorted(path for path in files if path.startswith("world/") and path.endswith("/chamber.json.gz") and path not in named)


def stale_bodies(repo, files=None):
    """The bodies of a dataset whose room file is older than their tables there, or missing.

    The daily county and city runs publish each body's tables under raw/<place>/ but, before
    2026-12-03, only San Diego's builders rebuilt a room afterwards: the other rooms of
    ca-county-boards and ca-city-councils stood at 2026-10-13/14 while their tables moved on.
    """
    files = files if files is not None else repo_files(repo)
    stale = []
    for key, body in BODIES.items():
        if body["repo"] != repo or not body.get("tables", "").startswith("raw/"):
            continue
        tables = [when for path, when in files.items() if path.startswith(body["tables"] + "/")]
        room = files.get(body.get("file", FILE))
        if tables and (room is None or max(tables) > room):
            stale.append(key)
    return stale


def refresh(repo):
    """Rebuild every room of `repo` that is behind its tables. A body that fails is logged and the rest go on. A room file
    no body names is reported, not touched."""
    files = repo_files(repo)
    stale = stale_bodies(repo, files)
    failed = [key for key in stale if main(["--body", key]) != 0]
    orphans = orphan_rooms(repo, files)
    if orphans:
        log.warning(f"Room files no body in bodies.json names, left as they are: {', '.join(orphans)}")
    log.info(f"RESULT: chamber-files repo={repo} stale={len(stale)} rebuilt={len(stale) - len(failed)} "
             f"failed={','.join(failed) or 'none'} orphans={','.join(orphans) or 'none'}")
    return 1 if failed else 0


def main(argv=None):
    if argv and argv[0] == "--stale":  # run_ca_counties / run_ca_cities: python build_chamber_snapshot.py --stale <repo>
        return refresh(argv[1])
    parser = argparse.ArgumentParser(description="Write the file Capitol World reads for a local body")
    parser.add_argument("--body", choices=sorted(BODIES), default="sd-county", help="whose file to write")
    parser.add_argument("--tables", help="directory holding the tables (default: read them as published)")
    parser.add_argument("--out", help="directory to write world/chamber.json.gz under (default: the body's own)")
    parser.add_argument("--no-upload", action="store_true", help="write the file but do not publish it")
    args = parser.parse_args(argv)
    body = BODIES[args.body]
    try:
        snapshot = build(read_tables(body, args.tables, args.body), surnames=body["surnames"], start=body.get("from", ""),
                         titles=body.get("titles", 0))
    except Exception as e:
        log.error(f"Chamber file not built: {type(e).__name__}: {e}")
        return 1
    path = write(snapshot, args.out or bills.SCRIPT_DIR / body["folder"])
    pushed = False if args.no_upload else upload(path, body["repo"], body.get("file", FILE))
    log.info(f"RESULT: chamber-file body={args.body} members={len(snapshot['members'])} items={len(snapshot['items']['id'])} "
             f"meetings={len(snapshot['meetings']['id'])} agenda={len(snapshot['agenda']['item'])} "
             f"through={snapshot['data_through']} kilobytes={path.stat().st_size // 1024} pushed={pushed}")
    return 0 if args.no_upload or pushed else 1


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    sys.exit(main())
