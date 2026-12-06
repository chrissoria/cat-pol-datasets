
# Long Beach ordinances and resolutions (frozen)

Ordinances (724) and resolutions (3,174) of the Long Beach City Council, 2004-03-01 to 2023-10-20, read from the
city's Legistar site.

**This dataset no longer updates.** Long Beach left Legistar for PrimeGov in October 2023. The council's record
since then (meetings, agenda items, votes and members) is in
[`chrissoria/ca-city-councils`](https://huggingface.co/datasets/chrissoria/ca-city-councils), read from PrimeGov.
The weekly job lists this step as RETIRED rather than reporting it up to date.

| Column | Meaning |
|---|---|
| `date` | date of the council action |
| `matter_id` | Legistar matter id |
| `matter_file` | the city's file number |
| `enactment_number` | ordinance or resolution number |
| `doc_type` | `ordinance` or `resolution` |
| `title`, `text` | title, and the attachment's text where it could be read |
| `attachment_url` | the attachment on `legistar2.granicus.com` |
| `year` | year of `date` |

Known gaps: 311 rows have no text, mostly scanned attachments. On 2026-12-06 the 3,883 attachment links, which
pointed at a Legistar address that no longer serves files, were rewritten to `legistar2.granicus.com`.
