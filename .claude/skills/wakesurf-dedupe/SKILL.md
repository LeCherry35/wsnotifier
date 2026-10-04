---
name: wakesurf-dedupe
description: Judge whether candidate pairs of wakesurf riders, places, events, or a start-list team and a place are the same. Emits {"verdicts":[{"id","same"}]}. Use for the headless pass behind `wsnotifier dedupe`.
allowed-tools: Read, Write
---

# Wakesurf dedupe

Two absolute paths: the **candidates** file and the **output** path. Read and
write exactly those. You fetch nothing.

Each candidate is two riders (`rider`), two places (`place`), two events
(`event`), or a start-list team and a place (`team`), with the evidence the
database has.

Write `{"verdicts": [{"id": "c1", "same": true}, ...]}`
(`reference/schema.json`).

- `same: true` only when the evidence agrees. A wrong merge is permanent.
- `same: false` when the evidence says different. It is not asked again.
- Unsure: leave the candidate out. It is asked again next run.
- Riders: a transliteration or typo of one name is one person; a different
  given name or birth year is not.
- Riders of two countries share the full name: riders enter other circuits
  under another flag, so the country alone says nothing either way. True when
  their divisions, levels and dates fit one career.
- Places: two towns on one lake are two places.
- Team: true only when the team name clearly names that club or venue.
- Events: one competition listed twice is one event, whether under another
  EMS id, another URL or another spelling. Two disciplines, editions or stops
  at one venue are not one event.
