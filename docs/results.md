# Results

Riders and medals come from three sources, recorded in `events.results_source`:

| Source | How | When (`docs/schedule.md`) |
| --- | --- | --- |
| `iwwf` | `iwwfea` start list + `iwwf_ea_podiums` (`docs/iwwf.md` § *Riders and medals*) | `post-today`, when the run is over |
| `cwsa` | `wsnotifier/cwsa.py`, below | `post-today` hourly once the run is over; daily `record-results --all` |
| `agent` | `wsnotifier results` + `wakesurf-results-research`, below | weekly `results --all` |

All three write through `athletes.record_results`, then the final post is edited
in place (`publish.refresh_final`).

## CWSA

No agent. thecwsa.org puts each event's results on its page,
`/events/<season>/<slug>`: a table under `Results`, a heading row per division,
then place, name and flag + country per rider. The season is CWSA's (2026 starts
in October 2025).

- **Which events**: `cwsa.looks_cwsa` — on a thecwsa.org page, linked to a CWSA
  `resources` row, or CWSA in its sanctioning body, organizer or name.
- **Page**: `results_url`, else `source_url`, on thecwsa.org. Otherwise the
  season lists of its year and the next: same start within a day and a
  distinctive word in common (`iwwf_owned.distinctive_words`), or the same name;
  exactly one card. Stored in `results_url` once recorded.
- **Riders**: every row, name as printed, country from the flag as an IOC code
  (`countries.ioc_code`, so `DE` is `GER` as on IWWF). Gender only from
  `Male`/`Female` in the division; no birth year, no club.
- **Medals**: places 1-3 under each division heading (ties share; 101 is a
  non-scorer), in `events.podiums`.
- **When**: `post-today` on the final version, in the first quarter of an hour;
  `record-results --all` for events that ended in the last 30 days. No table yet
  is None: nothing is written and the next pass asks again.

## The agent

```
wsnotifier results --all
  ├─ select   ended 2–30 days ago, results_source null, not CWSA
  ├─ export   results-events.json   (event + its resource's *_url_notes)
  ├─ agent    one lane per event    → results-output.json
  ├─ ingest   athletes.record_results(entrants, podiums, source='agent')
  └─ post     publish.refresh_final
```

- The notes in `resources` guide it (`results_url_notes`, `athletes_url_notes`);
  without them it searches. Improve a platform's notes with `wsnotifier source`.
- `not_found` events are retried weekly until 30 days after the event.
- IWWF-coded events whose start list was missing are included once 2 days old.

## Fitting dedupe

A new spelling makes a new rider; `dedupe` merges it and keeps the spelling as
an alias, so the next run matches it. Word order and accents are not a new
spelling: IWWF's surname-first and CWSA's given-name-first names match. So every source writes names in Latin
script as printed and leaves `birth_year` and `gender` null unless printed. The
agent makes a club a `locations` row only when its city is printed; otherwise it
stays a team name for `dedupe` to link. CWSA prints no club.

## By hand

```
wsnotifier record-results <event_id>     # IWWF or CWSA event
wsnotifier results <event_id>            # one event, via the agent
wsnotifier results --all --dry-run       # what is pending
wsnotifier results --all --from-output   # re-ingest the last output
wsnotifier results <event_id> --force    # redo a recorded event
```

## Tests

`tests/test_cwsa.py` runs on a trimmed results page, a page before results and
the 2026 season list; `tests/test_results.py` covers selection, ingest, the post
and the skill's schema. `tests/conftest.py` blocks thecwsa.org for the suite.
