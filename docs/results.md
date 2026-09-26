# Results from platforms without a scraper

Riders and medals come from three sources, recorded in `events.results_source`:

| Source | How | When |
| --- | --- | --- |
| `iwwf` | `iwwfea` start list + `iwwf_ea_podiums` | `post-today`, when the run is over |
| `cwsa` | CWSA scraper | same |
| `agent` | `wsnotifier results` + `wakesurf-results-research` | Mon 05:00 |

## The agent path

```
wsnotifier results --all
  ├─ select   ended 2–30 days ago, results_source null, not a scraper host
  ├─ export   results-events.json   (event + its resource's *_url_notes)
  ├─ agent    one lane per event    → results-output.json
  ├─ ingest   athletes.record_results(entrants, podiums, source='agent')
  └─ post     publish.refresh_final: silent edit of the final post
```

- The notes in `resources` guide it (`results_url_notes`, `athletes_url_notes`);
  without them it searches. Improve a platform's notes with `wsnotifier source`.
- `not_found` events are retried the next Monday until 30 days after the event.
- IWWF-coded events whose start list was missing are included once 2 days old.
- Hosts in `results.SCRAPER_HOSTS` never reach the agent.

## Fitting dedupe

A new spelling makes a new rider; Monday's `dedupe` (05:30) merges it and keeps
the spelling as an alias, so the next run matches it. For that to work the skill
writes names in Latin script as printed, and leaves `birth_year`, `gender` and
`club_city` null unless printed. A club becomes a `locations` row only when its
city is printed; otherwise it stays a team name for `dedupe` to link.

## By hand

```
wsnotifier results <event_id>            # one event
wsnotifier results --all --dry-run       # what is pending
wsnotifier results --all --from-output   # re-ingest the last output
wsnotifier results <event_id> --force    # redo a recorded event
```
