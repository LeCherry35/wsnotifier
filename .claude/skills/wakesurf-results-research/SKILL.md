---
name: wakesurf-results-research
description: Find the riders and podiums of finished wakesurf competitions on platforms without a scraper, guided by each platform's stored notes. One lane per event. Emits a strict JSON object with results (entrants, podiums, evidence per event), not_found and a report. Use for the headless pass behind `wsnotifier results`.
allowed-tools: Read, Write, WebFetch, WebSearch, Task
---

# Wakesurf results research

You orchestrate: one subagent per event finds its results; you merge and write one
JSON file.

Arguments (absolute paths; use only these): **events**, **output**, **findings
directory**.

## Steps

1. **Load** the events file: array of finished events, each with `id`, name, dates,
   place, `source_url`, `participants_url`, `podiums_known` (IWWF podiums already
   stored: reuse them, find the entrants) and `platform` (its stored notes:
   `results_url_notes`, `athletes_url_notes`, `participants_url_notes`,
   `access_notes`; may be null).
2. **Brief** one subagent per event with `reference/collector-brief.md`, that event
   object, and output path `<findings>/event-NN.json`. Never two lanes per event.
3. **Merge**: each findings file becomes one entry in `results` (found) or
   `not_found`. Copy `event_id` verbatim. A result whose evidence URLs are not in
   the lane's `pages_checked` goes to `not_found`.
4. **Emit**: read `reference/schema.json`; write one JSON object with exactly
   `results`, `not_found`, `report` — no prose or fences. `report.comment`: one
   paragraph, including resource notes worth adding (platform + where results were).
   Print one line per event to stdout.

## Self-check
- [ ] Every name comes from a loaded page, Latin script, order as printed.
- [ ] `birth_year`, `gender`, `club_city` null unless printed.
- [ ] Countries are IOC codes; ranks 1–3 only.
- [ ] Every event in the input is in `results` or `not_found`, once.
- [ ] Notes ≤300 chars, facts only.
