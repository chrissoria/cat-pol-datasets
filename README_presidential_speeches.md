# U.S. Presidential Speeches: State of the Union, Joint Session and Inaugural Addresses

Every State of the Union address and message from 1790, every inaugural
address from 1789, and the address to a joint session of Congress that a
president gives in place of a State of the Union in the first year of a term
(from 1981). One row per speech, newest first.

## Where it comes from

- **State of the Union addresses to 2024** come from
  [jsulz/state-of-the-union-addresses](https://huggingface.co/datasets/jsulz/state-of-the-union-addresses),
  which collected them from the American Presidency Project.
- **Inaugural addresses, first-year joint session addresses, and State of the
  Union addresses since 2025** come from the
  [American Presidency Project](https://www.presidency.ucsb.edu/) at UC Santa
  Barbara: its table of annual messages to Congress and its list of inaugural
  addresses.

The speeches themselves are works of the U.S. government.

## Columns

| Column | Description |
|---|---|
| `date` | The day the speech was given or the message sent (YYYY-MM-DD). |
| `speaker` | The president, as the American Presidency Project spells the name ("Harry S Truman", "George Bush" for the 41st president, "Joseph R. Biden, Jr."). One name per person: Donald J. Trump's two terms share one. |
| `party` | The president's party; "Unaffiliated" for George Washington, who had none. |
| `speech_type` | "State of the Union", "Joint Session Address" or "Inaugural Address". |
| `title` | "State of the Union Address (YYYY)" for a State of the Union; otherwise the title the American Presidency Project gives it. |
| `text` | The full text. |
| `url` | The speech's page at the American Presidency Project; empty for the State of the Union rows from the 2024 collection. |
| `year` | The year of `date`. |

## Things to know

- A **"Joint Session Address"** is a first-year address to Congress, such as
  the one of 2025-03-04. It is not formally a State of the Union, and the
  American Presidency Project lists it apart; these rows are the ones its table
  of annual messages marks with an asterisk, 1981 on. Other addresses to joint
  sessions (on a war, say) are not included.
- Some years have more than one State of the Union row: a written message and
  a spoken address in the same year, or a message sent in parts (1973).
- **Audience notes.** Rows from the American Presidency Project keep its notes
  on the audience, such as "[Laughter]" and "[Applause]". The 2024 collection
  had removed the words and left "[ ]"; those marks are taken out.
- There are no opposition responses to the State of the Union, though the
  build script once said there would be.
- Before December 2026 the table stopped at the 2025 inaugural, some parties
  were blank or the word "None", Trump and Biden each had more than one name,
  and 27 texts carried "[ ]".

## Updates

`pull_presidential_speeches.py` in
[cat-pol-datasets](https://github.com/chrissoria/cat-pol-datasets) runs weekly.
It reads the American Presidency Project's two lists, ten seconds apart as its
robots.txt asks, and adds the speeches the table lacks. It never publishes a
table with fewer rows than the one already here.
