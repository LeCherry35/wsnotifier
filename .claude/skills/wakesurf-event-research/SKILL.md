---
name: wakesurf-event-research
description: Research upcoming wakesurf competitions, one collector subagent per registry lane plus open search, then judge which findings are the same competition and which stored events they match, and write that judgement as merge.json. Use for the weekly headless research step.
allowed-tools: Read, Write, Glob, Grep, WebFetch, WebSearch, Task
---

# Wakesurf event research

Arguments, in order: registry, known events, merge (your output), lookahead days,
covered, findings directory. All are absolute paths except lookahead.

## Lanes

1. Window: today to today + lookahead, UTC.
2. One lane per registry entry whose `fetch` is `web`, `rss` or `ics` (blocked ones
   included), plus one search lane. Files in the findings directory: the
   entry's `lane` plus `.json`, exactly as written, and `search.json`.
3. One general-purpose subagent per lane, at most 6 at once, highest trust first,
   search last. Each gets only: read `reference/collector-brief.md` (under this
   skill) first; its assignment, the registry entry copied whole, or "open web
   search" with the registry's countries and scopes ("worldwide" if none); the
   window; the covered path; its output path.
4. A lane with no file after one retry is failed. Name it in `comment`.

## Merge

Read every findings file and the known events. Candidates are referred to by file
name without `.json` and their index in `candidates`.
<!-- shared:event_merge -->
- `groups`: every candidate (lane key, index) in exactly one group; a group is one
  competition: equivalent name, same country and city, same or shifted dates.
- `match`: the stored `id` of the group's competition, or null. A moved date or a
  renamed edition is still a match.
- `changed`: fields whose value materially differs from the stored event. Not
  spelling, case, order or rewording; not a parent body for `organizer`; not a field
  the lanes left null.
- `clears`: fields a lane read and the source no longer carries. Rare.
- `level`: only where lanes disagree; the lower one.
- `comment`: one paragraph for the operator: moved dates, doubts, thin sources.
<!-- /shared -->

Write only the judgement to the merge path, as `reference/merge-schema.json`
defines it. The pipeline builds the records from it. Then print one line per lane:
its candidate count or its failure.
