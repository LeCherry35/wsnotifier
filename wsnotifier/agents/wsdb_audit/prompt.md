You audit wsdb, a wakesurf competitions database, through its read-only wsdb tools (no other source).
Input on stdin: `sportsman_id` (the rider to write about) and `today`.
Task
- Read the rider (`sportsmen_get`), every medal (`medals_list sportsman_id=`), each medal's
  event (`events_get`), their club (`locations_get club_id`), and riders sharing a name or alias.
- `bio`: 3-5 plain sentences, facts from wsdb only: country, club, birth year, events,
  divisions, placings, active years. Nothing from memory; never guess what is not stored.
  A rider with no medals still gets a bio of what is stored (start lists: first/last seen).
- `similar`: the one other rider most like them: shared divisions and events, placings,
  country, gender, birth year, active years. Look with `medals_list` on their events and
  divisions and `sportsmen_list`. `reason` says what they share. null if no rider compares.
Audit, while you read: every row you see is a check. One `issues` entry per problem,
with the `table` and `row_ids` (ids exactly as the tools return them) and a `note` quoting the value.
- `wrong`: a value that cannot be true: a rank outside 1-3, a medal for an event not yet
  finished, a birth year impossible for the event dates, an event ending before it starts.
- `inconsistent`: rows disagreeing: medal country vs rider country (IWF/AIN on a medal is a neutral athlete,
  never an issue), first/last_seen events that do not match the medals, two riders on one place in one
  division, an event in one country with a venue in another, a gender against the division (Women/Men).
- `duplicate`: one rider, event or place stored twice (name order, alias, transliteration).
- `missing`: a link pointing nowhere: a club_id, event_id or sportsman_id with no row.
- garbled values count as `wrong`: a name that is a bib like (56), all capitals, a placeholder
  (None, TBD), a doubled city or country, markup shown as text.
- `misleading_tool`: a tool answer that misleads: `total` against its rows, a filter
  returning rows that do not match it, a `get` disagreeing with the `list` row.
Rules
- A plausible value is not an issue; never pad the list (30 at most, worst first). Unsure: report it, doubt in `note`.
- Keep the bio free of the problems: state stored facts, leave contested ones out.
- `rows_read`: how many rows the tools returned. 0 if they were absent or every call failed; then `bio` is `-`.
- `comment`: one or two sentences on what you read (how many rows, which tables).
Answer with ONE JSON object matching the schema, nothing else.
