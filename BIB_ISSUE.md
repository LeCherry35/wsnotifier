# Bib numbers stored as rider names (2026 Worlds, 2026-10-18)

## What happened

On **2026-10-18 at 11:04 UTC**, `record-results` ran for the 2026 IWWF World Wakesurf
Championships (`26IWWF10`, event `c4266a62-156b-4abf-bc02-82b34122bb44`). This was right
after the podium bib fix (367575c) was deployed.

The Worlds start list (`all_skiers_list`) starts every row with the rider's bib:

```
(56) | Chalaupka Luis | AUT | <flag> | U18 M | 2010 | Wake Surf
```

`iwwfea._entrant` read the first cell as the name and the second as the club. The bib
became the rider's name and the real name became their "team":

```
Entrant(name='(56)', club='Chalaupka Luis', country='AUT', ...)
```

The podium fix in 367575c covered only results pages (`_placing`). The start-list reader
had the same flaw, and nothing checked what it produced before it was written.

### How it spread

1. **`sportsmen`:** 120 riders were created with names `(51)` … `(174)` (ids 562–681).
   Each has the real name as its only `teams` entry. Their birth year and gender are
   correct.
2. **Duplicates:** the podiums were read correctly, so the medal step could not match
   `Walters Beau` to `(164)`. It created 28 new, correctly named riders (ids 682–712)
   or matched older rows. **88 people now exist twice**: once as a bib with the
   start-list data, once by name with the medals.
3. **`not_duplicates`:** the 22:00 `dedupe` run (report **#119**) offered each
   unresolved "team" as a possible club for every place in its country. That's 152
   rider names posing as clubs. The agent correctly answered "different" to all of
   them, which wrote **152 `team:<IOC>:<rider name>` rows**, e.g.
   `team:ITA:alessi anghini mia`.
   The same run also wrote **18 rider "different" verdicts** between riders that
   include the new twins. They are worth judging again once the twins are merged.

The dedupe pipeline didn't fail; it worked on bad input.

### What was not affected

- **Channel posts:** they render podiums from `events.iwwf_ea_podiums`, which holds the
  correct names. Post 121 (the Worlds final post) is correct.
- **Medals:** all 57 Worlds medals point at correctly named riders.
- **Rider merges:** the 4 merges in report #119 are correct (e.g. Hall Brynnlee →
  Brynlee Hall).
- **Places:** no place was given a rider's name as an alias.

## Code fix (done: 1bbf9de)

- `iwwfea._entrant` reads the name and club past a bib-shaped first cell `(\d+)`.
  Covered by the fixture `tests/fixtures/iwwfea-skiers-list-bibs.html`.
- **Name guard:** `athletes.record_results` checks every rider name it would store,
  from the start list and the podiums, before writing anything.
  - Allowed: letters in any script, joined by a space, `-` or `'`.
  - Anything else raises `BadRiderNames`. Nothing is stored for that event, and it
    stays unrecorded and is retried next run. Other events in the run go on.
  - `alerts.notify_bad_rider_names` sends a Telegram alert naming the event and the
    names.
  - This applies to the IWWF start list, CWSA pages and the results agent.
- Side effect: `Kee Chuan Jia, Marcus` (#398) has a comma, so its event will be refused
  if it's ever re-read.

## What still needs fixing in the prod DB

Deploy the code fix **first**, so the next results run can't recreate the rows.

1. **32 bib rows with no named twin:** set `name` to the value in `teams`, and set
   `teams` to `[]`.
2. **88 bib rows with a named twin** (same country, twin's name = the bib row's team):
   - Copy `birth_year` and `gender` to the twin where the twin has none.
   - Move any medals and the `first_seen_event_id` / `first_seen_at` history to the twin.
   - Delete the bib row.
   - **Do not use `wsnotifier merge sportsman` for this.** It would add `(164)` to the
     twin's `aliases` and the rider's own name to its `teams`, and the next dedupe
     would bring the bogus teams back.
3. **`not_duplicates`:** delete the 152 rows where `created_at` is 2026-10-18 and the
   key starts with `team:`. Also delete the 18 `sportsman` rows from that day, so
   dedupe asks about those pairs again against clean rows.
4. Run `dedupe --riders` once and check that its candidates look sane.
5. Check: no `sportsmen.name` matching `^\(\d+\)$`, no `teams` entry equal to a
   rider's name in the same country, and a Worlds rider count of 120 entrants.

Prefer a one-off command with `--dry-run` that prints every change over hand-written
SQL. About 120 renames and merges by hand is error-prone.

## Open problem: how to stop bad data getting into the DB

The name guard covers only rider names on the results path. This incident showed a
wider gap: **a parser can misread a page, and the DB accepts whatever it's handed.**
One bad write then spreads: dedupe judged it and recorded verdicts, and duplicates
formed. We need a mechanism, not just one more check. To decide:

- **Validate at every write boundary**, not just riders: locations, events, teams and
  aliases. One shared validator per table, used by ingest, the agents' output and
  manual commands.
- **Sanity checks on a whole batch before commit.** For example: entrants should
  match `iwwf_ea_riders`; the share of new riders should be unusual if most of an
  event's riders are new; no rider's team should equal another rider's name. If a
  check fails, the batch is refused and an alert is sent.
- **Quarantine instead of write:** a suspicious batch lands in a staging table and
  waits for review or a `--force`.
- **Make derived pipelines stop on bad input:** dedupe should refuse candidates
  built from invalid rows instead of recording verdicts about them.
- **Reversibility:** tag rows with the run or report that wrote them, so one bad run
  can be found and rolled back as a unit.
- **Fixture per source shape:** every new page layout (national, international,
  world championship with bibs) gets a captured fixture and a test before it's
  trusted.
