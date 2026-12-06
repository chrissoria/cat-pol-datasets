---
license: cc0-1.0
language:
- en
pretty_name: California County Boards of Supervisors
tags:
- government
- local-government
- county-government
- votes
- california
configs:
- config_name: default
  data_files:
  - split: train
    path: data/items/*.parquet
- config_name: meetings
  data_files:
  - split: train
    path: data/meetings/*.parquet
- config_name: agenda_items
  data_files:
  - split: train
    path: data/agenda_items/*.parquet
- config_name: votes
  data_files:
  - split: train
    path: data/votes/*.parquet
- config_name: members
  data_files:
  - split: train
    path: data/members/*.parquet
- config_name: counties
  data_files:
  - split: train
    path: data/counties.parquet
---

# California County Boards of Supervisors

What came before the boards of supervisors of {n_counties} California counties,
what each board did with it, and how each supervisor voted: {n_votes} votes
by member on {n_agenda_items} agenda lines at {n_meetings} meetings, from
{first_vote} to {last_vote}. Every county is in the same tables with the
same columns, to be filtered by `county`.

```python
from datasets import load_dataset

votes = load_dataset("{repo}", "votes", split="train")
fresno = votes.filter(lambda row: row["county"] == "Fresno")

counties = load_dataset("{repo}", "counties", split="train")  # read this first
```

One county alone is one file: `data/votes/fresno.parquet`.

## Read the `counties` table first

The counties are not alike, and two should not be set side by side without
knowing how each was read. One row a county says:

| Column | |
|---|---|
| `county`, `county_fips` | The county and its Census code. |
| `system` | Where the county keeps its record. |
| `read_from` | How its votes came to be here. See below. |
| `site` | The county's own page for it. |
| `first_meeting`, `last_meeting` | The first and last meeting with an agenda here. |
| `first_vote`, `last_vote` | The first and last vote by member. Agendas often go back further than votes. |
| `items`, `meetings`, `agenda_items`, `votes`, `members` | Rows in each table. |
| `serving` | Supervisors now on the board, as the tables have it. |
| `kept_current`, `read_on` | Whether the county is read again each day or by hand, and the day it was last read. |
| `room` | Its room in [Capitol World](https://christophersoria.com/capitol-world/), where there is one. |
| `builder` | The script in cat-pol-datasets that reads it. |
| `note` | What to know of this county in particular. |

### How a vote was read (`read_from`, on every vote)

| | |
|---|---|
| `system` | The clerk entered each supervisor's vote in the county's meeting system, and it is read from there. Nothing is worked out. |
| `minutes page` | Read from the words of minutes the county publishes as a web page ("AYES: ... NOES: ..."). |
| `minutes text` | Read from the text of a PDF of the minutes. A vote block is read whole or not at all: where it could not be, the agenda line has `votes_read` false and a `problem`, and that motion has no rows in `votes`. A line with several motions may still have the votes of those that were read. No document is read by OCR. |
| `margin code` | Read from a row of digits printed in the margin of the minutes, by the key each set of minutes prints (a digit is a supervisor; a letter under it is a no, an abstention or an absence). |
| `count` | Worked out. The minutes give a count, or say "Majority", and name only who was not an aye ("(4-1) (Olsen opposed)", "Approval: Majority NOES: Tryon"); the ayes are the rest of the board as the minutes have it that day. |
| `unanimous` | Worked out. The minutes say "unan." and name nobody; an aye is given to each supervisor the minutes have on the board and in the room. Merced's "AYES: ALL" is of this kind. |

The first is a record. The next three are readings of a document, checked
against the documents by hand in samples and not line by line. The last two
put a vote beside a name the document did not print: leave them out to keep
only what a county printed or entered.

## The counties

{county_list}

{county_notes}

## Tables

`county` and `county_fips` are on every row. An id (`meeting_id`, `item_id`,
`matter_id`) is a county's own: join on it together with `county`.

| Config | One row per | Rows |
|---|---|---|
| `default` (`items`) | item that came before a board | {n_items} |
| `meetings` | meeting | {n_meetings} |
| `agenda_items` | line of a meeting's agenda | {n_agenda_items} |
| `votes` | supervisor and motion voted on | {n_votes} |
| `members` | time a person sat on a board | {n_members} |
| `counties` | county | {n_counties} |

The tables and their first columns are those of every council and board
dataset made this way
([ca-city-councils](https://huggingface.co/datasets/chrissoria/ca-city-councils),
California's city councils, is made the same way, with `city` and `city_fips`
where these say `county` and `county_fips`), so a city's can be set beside a
county's.

### items

`date`, `agenda_date`, `matter_id`, `matter_file`, `doc_type` (`ordinance`,
`resolution` or `other`), `title`, `body`, `status`, `subject`, `year`; the
last thing done with it (`last_action`, `last_action_date`, `result`, `ayes`,
`noes`, `mover`, `seconder`); `passed_date`; `times_on_agenda`; `url`. Then
`item_id`, `meeting_id` and `section` for a county whose system has no record
of an item apart from its line on an agenda (the item is then here once for
each agenda it was on); `action_on` (`item` or `section`: whether the action is
the item's own or that of the consent calendar it sat under); the `number` an
ordinance or resolution was given; and `attachments`, the papers filed with
it, as a JSON list of names and addresses.

### meetings

`meeting_id`, `date`, `time`, `body`, `location`, `url`, `agenda_url`,
`minutes_url`, `items`; then the meeting's `name`, and its `packet_url` and
`video_url` where the county gives them. Committees and commissions are
listed for counties whose system holds them; `body` says which. In CivicClerk
counties only the Board's own meetings have agenda lines and votes. In some
Legistar counties (El Dorado, Humboldt, Tehama, Contra Costa and a few others)
the votes at a commission's meetings are in `votes` too: join `meeting_id` to
`meetings` and keep the Board's `body` to leave them out.

### agenda_items

`item_id`, `meeting_id`, `date`, `body`, `agenda_number`, `sequence`,
`matter_id`, `matter_file`, `title`, `action`, `result`, `mover`, `seconder`,
`ayes`, `noes`, `not_voting`; then `heading` (true for a heading such as
"Consent Calendar", which is not an item), the `section` a line sits under and
that heading's `section_id`, how many `motions` were entered on the line,
`doc_type`, `subject`, `description`, `status`, `number`, `attachments`, and
`votes_read` and `problem` (see `minutes text` above; empty for a county whose
votes come from a system).

### votes

`item_id`, `meeting_id`, `date`, `matter_id`, `matter_file`, `member`, `vote`;
then `vote_kind`, `motion` and `motion_text` where a line had more than one
motion, and `read_from`.

`vote` is `AYE` or `NO`, spelled one way in every county; any other word is
the county's own, in capitals (`ABSTAINED`, `NOT PRESENT`, `AWAY`, ...).
`vote_kind` puts those words in one of a few kinds, the same in every county:
`AYE`, `NO`, `ABSTAIN`, `ABSENT` (absent, excused, away, not present, late),
`RECUSED`, and `OTHER` for a word that is none of these, such as a vacant
seat or a vote the clerk left blank.

### members

`name`, `district`, `role`, `start`, `end`, `serving`, `first_vote`,
`last_vote`, `votes`. Where a county's system keeps terms of office (Legistar),
a person has a row for each term the clerk recorded, and `start` and `end` are
that record: often only the latest term, sometimes with a term missing between
two, so many votes fall outside every recorded term. `first_vote`, `last_vote`
and `votes` are counted from `votes`, each vote on one row (the latest of the
person's terms begun by its date), so summing `votes` counts each vote once;
to know when someone sat, use `first_vote` and `last_vote`. Where a system
keeps no terms, a person has one row and `start` and `end` are empty.

## What to know

- **A count of votes is not a count of roll calls.** A consent calendar is
  voted on once; some clerks enter that vote on the calendar's own line and
  some on every item under it. To count roll calls, count distinct
  `county`, `item_id` and `motion` among lines where `heading` is true or
  `action_on` is not `section`, and expect the counties to differ still.
- **`result` is the clerk's mark where the system has one, and empty where
  it has none.** It is never worked out from a count of names: what number
  carries a motion depends on the motion.
- **`passed_date` is the clerk's date where a Legistar county's clerk entered
  one**, and empty everywhere else; it is never worked out. A motion that
  carried may have been one to deny an item or put it off.
- **`result` is `Pass`, `Fail`, empty, or a county's own word** where its
  system has a third (San Francisco's and Santa Barbara's `Neither`).
- **An item's `date`** is the day it was filed where the system gives one, and
  otherwise its agenda date (or the day it was last acted on): Santa Barbara's
  system gives no filing day for most items of 2010 to 2019.
- **A vote is here only where the record names who voted.** A line that says
  "unanimous" and names nobody has an `action` and no rows in `votes`. The
  exceptions are a few counties whose minutes never list the ayes and do
  print who sat that day: their votes worked out from a count or from
  "unanimous" are marked `count` and `unanimous` in `read_from`.
- **Some counties have agendas and few votes or none.** Ventura and Shasta
  have no votes; Inyo, Trinity, Mono and Butte have them for a few months;
  Marin, Glenn and Butte have them only for the motions whose minutes list
  names, which lean to the divided ones. The notes above say which, and
  `votes`, `first_vote` and `last_vote` in `counties` show it.
- **A supervisor with no row for a motion** was absent, or the record does
  not say; only some counties enter an absence.
- **`district` is empty for many supervisors**, where a county's system does
  not give it.
- **A name is as the clerk typed it.** One person may be under two spellings
  within a county.
- **Each county starts where its record does**, not on a common day, and
  some end: see `first_vote` and `last_vote` in `counties`.
- Meetings to come are listed, with nothing done yet.

## Each reader's own tables

`raw/<county>/` has the five tables as the county's reader wrote them, with
the columns only that reader has: the clerk's marks and codes, the text of a
motion as the minutes have it, which pages were read and when. The files under
`data/` are made from these and lose nothing but those columns.

## How it is made

A reader for each system the counties use, and
[`build_ca_county_boards.py`](https://github.com/chrissoria/cat-pol-datasets/blob/main/build_ca_county_boards.py)
to put what they read in one shape, in
[cat-pol-datasets](https://github.com/chrissoria/cat-pol-datasets). The
records are public records of each county; this compilation is released under
CC0.
