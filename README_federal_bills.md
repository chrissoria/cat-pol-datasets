# Federal Bills & Votes Datasets

Two linked datasets tracking U.S. federal legislation from the 119th Congress (2025–2026) on:

- **[chrissoria/federal-bills-active](https://huggingface.co/datasets/chrissoria/federal-bills-active)** — bills with full text, status, sponsors, and bill-level vote breakdowns (20,303 as of 2026-12-05)
- **[chrissoria/federal-votes](https://huggingface.co/datasets/chrissoria/federal-votes)** — one row per member per roll call on a measure (330,140 as of 2026-12-05, from 995 roll calls on 537 measures)

Both datasets update daily (a cloud routine at 13:00 UTC).

Each run pulls the sitting Congress, worked out from the date: the 119th until January 3, 2027, the 120th from then
(and, for the first 90 days of a Congress, the bills of the one just finished, which still move). Rows of earlier
Congresses stay. Bill numbers start again with each Congress, so a bill is identified by `congress` + `bill_type` +
`bill_number`, never by type and number alone.

---

## federal-bills-active — Codebook

### Date Columns

| Column | Type | Description |
|--------|------|-------------|
| `date_last_action` | string | Date of the most recent action on the bill (YYYY-MM-DD). Dataset is sorted by this column, newest first. |
| `date_introduced` | string | Date the bill was first introduced in its chamber of origin. |
| `date_updated` | string | Date the record was last updated in the Congress.gov system. May reflect metadata changes, not substantive action. |

### Bill Identity

| Column | Type | Description |
|--------|------|-------------|
| `bill_type` | string | Type of legislation. See values below. |
| `bill_number` | string | Numeric identifier within the bill type (e.g., "7147"). |
| `congress` | string | The Congress: "119" = 119th Congress (Jan 3, 2025 – Jan 3, 2027), "120" from Jan 3, 2027. Part of the key. |
| `title` | string | Official long title of the bill. |
| `status` | string | Current stage in the legislative process. See values below. |
| `last_action_text` | string | Full text of the most recent action (e.g., "Referred to the Committee on the Judiciary."). |

#### `bill_type` Values

Counts as of 2026-12-05.

| Value | Meaning | Count |
|-------|---------|-------|
| `HR` | House Bill — standard legislation originating in the House | 11,206 |
| `S` | Senate Bill — standard legislation originating in the Senate | 5,816 |
| `HRES` | House Resolution — non-binding, House-only (rules, opinions) | 1,684 |
| `SRES` | Senate Resolution — non-binding, Senate-only | 981 |
| `HJRES` | House Joint Resolution — binding, requires both chambers + President (often constitutional amendments) | 228 |
| `SJRES` | Senate Joint Resolution — same as HJRES but originates in Senate | 221 |
| `HCONRES` | House Concurrent Resolution — non-binding, both chambers (budget, adjournment) | 126 |
| `SCONRES` | Senate Concurrent Resolution — same as HCONRES but originates in Senate | 41 |

#### `status` Values (Legislative Pipeline)

Listed in order of the legislative process, with counts as of 2026-12-05. A status is read from the bill's whole action
list; where several apply, the furthest along wins, except that a later step in one chamber (a calendar placement,
say) can stand for a bill that has passed the other.

| Value | Meaning | Count |
|-------|---------|-------|
| `Introduced` | Filed but no committee assignment yet | 3 |
| `In Committee` | Referred to one or more committees for review | 17,414 |
| `Reported from Committee` | Committee approved the bill (voted to report it) | 402 |
| `Calendared` | Placed on the chamber's legislative calendar (scheduled for floor action) | 836 |
| `Senate Floor` | Active on the Senate floor (cloture votes, debate) but not yet passed | 19 |
| `Passed House` | Approved by the House of Representatives | 736 |
| `Passed Senate` | Approved by the Senate | 682 |
| `Passed Both Chambers` | Approved by both chambers (in some form), not yet presented to the President | 44 |
| `Sent to President` | Presented to the President, not yet signed or vetoed | 8 |
| `Signed into Law` | Became a public law | 155 |
| `Became Private Law` | Became a private law (relief for named people or entities); counted as `Signed into Law` before December 2026 | 2 |
| `Vetoed` | Passed both chambers but vetoed by the President | 2 |

### Sponsor Information

| Column | Type | Description |
|--------|------|-------------|
| `sponsor_full_name` | string | Full name with title, party, and state (e.g., "Rep. Cole, Tom [R-OK-4]"). |
| `sponsor_party` | string | Party of the bill's primary sponsor: `R` (Republican), `D` (Democrat), `I` (Independent). |
| `sponsor_state` | string | Two-letter state abbreviation of the sponsor. |
| `num_cosponsors` | int | Number of cosponsors who signed onto the bill. |
| `chamber_of_origin` | string | `House` or `Senate` — where the bill was introduced. |

### Classification

| Column | Type | Description |
|--------|------|-------------|
| `policy_area` | string | Primary policy area assigned by CRS (Congressional Research Service). Top areas: Taxation, Government Operations, Health, Armed Forces, Crime, International Affairs. |
| `subjects` | string | Semicolon-separated list of CRS legislative subject terms (e.g., "Immigration; Border security; Department of Homeland Security"). Empty until CRS indexes a bill. Until December 2026 lists were cut at 19 terms; they are now whole, from GovInfo's Bill Status file or the Congress.gov API. |
| `short_summary` | string | Short plain-language thread-style summary of the bill text. |

### Vote Data (Selected Roll Call)

These columns are derived from `federal-votes` by selecting one best-available roll call per bill, prioritizing passage-like votes over procedural votes and falling back to the latest recorded floor vote when needed. Null for bills with no recorded roll call in the votes dataset.

| Column | Type | Description |
|--------|------|-------------|
| `republican_yeas` | float | Number of Republican Yea/Aye votes on the selected roll call. |
| `democrat_yeas` | float | Number of Democrat Yea/Aye votes on the selected roll call. |
| `republican_nays` | float | Number of Republican Nay/No votes on the selected roll call. |
| `democrat_nays` | float | Number of Democrat Nay/No votes on the selected roll call. |
| `total_yeas` | float | Total Yea/Aye votes across all parties on the selected roll call. |
| `total_nays` | float | Total Nay/No votes across all parties on the selected roll call. |
| `republican_support_pct` | float | Percentage of voting Republicans who voted Yea (0–100). |
| `democrat_support_pct` | float | Percentage of voting Democrats who voted Yea (0–100). |
| `is_bipartisan` | bool | `True` if both parties had >10% support. |

### Text and Metadata

| Column | Type | Description |
|--------|------|-------------|
| `text` | string | Full text of the bill (latest version), GPO's plain text from Congress.gov or GovInfo. HTML escapes are decoded and the file markers `<DOC>` and `<all>` dropped (until December 2026 the text kept `&lt;DOC&gt;` and similar escapes). `<DELETED>`…`</DELETED>` marks text a committee struck. |
| `bill_text_version` | string | Version of the text (e.g., "Introduced in House", "Engrossed in House", "Enrolled Bill"). |
| `url` | string | Link to the bill page on congress.gov. |
| `doc_type` | string | Always "bill" in this dataset. |
| `public_law_number` | string | "119-155" for a bill that became a public law, read from its "Became Public Law" action; empty otherwise. |
| `package_id` | string | GovInfo's package id of the text in `text` (e.g., "BILLS-119hr185enr"). |
| `pages` | string | Always empty; kept for the schema shared with federal-public-laws. |
| `source` | string | Always "federal_bills_active". |

### Location (for the Capitol World map)

Added October 2026. Filled for a bill the next time it is fetched, so older rows are empty until they change.

| Column | Type | Description |
|--------|------|-------------|
| `sponsor_bioguide_id` | string | The sponsor's Bioguide ID (e.g., "C001053"). |
| `recent_actions` | string | JSON list of the bill's 15 most recent actions, newest first: `date`, `type`, `code`, `committees` (parent committee codes, primary first), `chamber`, `text`. Duplicate entries from the Library of Congress are removed. |
| `location_kind` | string | Where the bill sits, read from its action history: `hopper`, `committee`, `referral_desk`, `calendar`, `floor`, `other_chamber`, `conference`, `president`, `law`, `vetoed`, `adopted`. Stricter than `status`. A bill that became law is at `law` whatever is filed after. |
| `location_chamber` | string | `House` or `Senate` when the location belongs to one chamber. |
| `location_committee_code` | string | Congress.gov system code of the committee holding the bill (e.g., "hsif00"). Subcommittees map to their parent. |
| `location_committee_name` | string | Committee name as written in the action text. |

The repository also holds `world/world.json` and `world/search.json.gz`, the snapshot read by the Capitol World map (`build_world_snapshot.py`). They are not part of the dataset table. They cover one Congress, the sitting one once its first bills are listed. The search file lists every bill of the Congress, including those too new to have published text (which the dataset table leaves out), with its introduction date, sponsor party and how far it has got; the map's Stats tab is counted from it.

---

## federal-votes — Codebook

One row per legislator per roll call on a measure (bills and resolutions of both chambers; votes on nominations, quorum calls and the Journal are left out), read from the House Clerk's and the Senate's own roll-call files. Join to bills on `congress` + `bill_type` + `bill_number`.

| Column | Type | Description |
|--------|------|-------------|
| `date_of_vote` | string | Date the roll call vote occurred (YYYY-MM-DD). Dataset sorted newest first. |
| `bill_type` | string | Bill type (HR, S, HJRES, etc.). Foreign key to bills dataset. |
| `bill_number` | string | Bill number. Foreign key to bills dataset. |
| `congress` | string | The Congress ("119"). |
| `chamber` | string | `House` or `Senate` — where this vote took place. |
| `roll_call_number` | int | Official roll call number; numbering starts again each session (year), in each chamber. |
| `vote_type` | string | What was being voted on. See values below. |
| `vote_outcome` | string | Result of the vote as the file states it: `Passed`, `Failed`, `Agreed to`, `Motion to Proceed Agreed to`, `Cloture on the Motion to Proceed Rejected` and so on. |
| `legislator_full_name` | string | Legislator's name (House: last name only; Senate: "Last, First"). |
| `legislator_id` | string | Official ID (House: name-id attribute; Senate: LIS member ID). |
| `party` | string | `R` (Republican), `D` (Democrat), or `I` (Independent). |
| `state` | string | Two-letter state abbreviation. |
| `district` | string | Always empty: neither chamber's roll-call file gives it. For a House member's district, join `legislator_id` to `bioguide_id` in [chrissoria/congress-members](https://huggingface.co/datasets/chrissoria/congress-members). |
| `vote` | string | Individual vote cast. See values below. |
| `total_yeas` | float | Total Yea/Aye votes on this roll call, as the file reports it. |
| `total_nays` | float | Total Nay/No votes on this roll call, as the file reports it. |

#### `vote` Values

Counts as of 2026-12-05.

| Value | Meaning | Count |
|-------|---------|-------|
| `Yea` | Voted in favor on a yea-and-nay vote (all Senate votes, most House passage votes) | 165,076 |
| `Nay` | Voted against on a yea-and-nay vote | 87,624 |
| `Aye` | Voted in favor on a House recorded vote, the form used mostly for amendments and rules (resolutions) | 29,356 |
| `No` | Voted against on a House recorded vote | 37,296 |
| `Not Voting` | Did not vote (absent, abstained, or recused) | 10,546 |
| `Present` | Voted "present" (neither for nor against) | 242 |

#### `vote_type` Values (Top 10)

Counts as of 2026-12-05.

| Value | Count |
|-------|-------|
| `On Passage` | 73,426 |
| `On Agreeing to the Resolution` | 40,582 |
| `On Agreeing to the Amendment` | 38,825 |
| `On Motion to Suspend the Rules and Pass` | 34,554 |
| `On Motion to Suspend the Rules and Pass, as Amended` | 32,776 |
| `On Motion to Recommit` | 28,489 |
| `On Ordering the Previous Question` | 27,635 |
| `On the Motion to Proceed` | 7,598 |
| `On Cloture on the Motion to Proceed` | 5,199 |
| `On Motion to Suspend the Rules and Agree` | 3,882 |

---

## Joining the Datasets

```python
import pandas as pd
from datasets import load_dataset

bills = load_dataset("chrissoria/federal-bills-active", split="train").to_pandas()
votes = load_dataset("chrissoria/federal-votes", split="train").to_pandas()

# Join: get all individual votes for a specific bill (numbers start again each Congress)
hr7147_votes = votes[(votes["congress"] == "119") & (votes["bill_type"] == "HR") & (votes["bill_number"] == "7147")]

# Voting pattern by party
hr7147_votes.groupby(["party", "vote"]).size().unstack(fill_value=0)

# Join bills with vote summary
merged = bills.merge(
    votes.groupby(["congress", "bill_type", "bill_number"]).size().reset_index(name="num_votes"),
    on=["congress", "bill_type", "bill_number"],
    how="left"
)
```

---

## Data Source

- **API**: [Congress.gov API](https://api.congress.gov/) (bill metadata, actions, subjects, text)
- **House Roll Calls**: [clerk.house.gov](https://clerk.house.gov/) (XML)
- **Senate Roll Calls**: [senate.gov](https://www.senate.gov/legislative/votes.htm) (XML)
- **Subjects**: [GovInfo Bill Status bulk data](https://www.govinfo.gov/bulkdata/BILLSTATUS), else the Congress.gov API
- **Update frequency**: Daily, 13:00 UTC (incremental)
- **Coverage**: the 119th Congress (January 2025) to the present Congress

## License

GPL-3.0-or-later
