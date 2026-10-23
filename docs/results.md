# Results

Riders and medals come from four sources, recorded in `events.results_source`:

| Source | How | When (`docs/schedule.md`) |
| --- | --- | --- |
| `iwwf` | `iwwfea` start list + `iwwf_ea_podiums` (`docs/iwwf.md` § *Riders and medals*) | `post-today` on the last day from 14:00 at the venue, as soon as the results file is out; once more at `results --yesterday` |
| `cwsa` | `wsnotifier/cwsa.py`, below | `post-today` hourly once the run is over; `results --yesterday`; daily `record-results --all` |
| `rideline` | `wsnotifier/rideline.py` (WWA's scoring app), below | `results --yesterday`; daily `record-results --all`, which also replaces an `agent` podium |
| `agent` | `wsnotifier results` + `results_lane` jobs on `agent-web`, below | `results --yesterday`, then weekly `results --all` |

All four write through `athletes.record_results`, then the final post is edited
in place (`publish.refresh_final`).

## The midday check

`results --yesterday` (daily 12:00) takes every event that ended yesterday (UTC)
with `results_source` null: IWWF-coded ones get one more read of iwwfed-ea.net,
CWSA ones their page, events on Rideline its final scores, the rest the agent
below. A Rideline event whose scores are not final yet goes to the agent too;
`record-results --all` replaces that podium once they are. Then one alert
(`alerts.notify_results_missing`) lists each event still without results and
why: no IWWF results file, no CWSA table, or the lane's note. Nothing missing,
no alert.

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
  `results --yesterday`; `record-results --all` for events that ended in the
  last 30 days. No table yet
  is None: nothing is written and the next pass asks again.

## Rideline (WWA)

No agent. The WWA scores its events in Rideline (app.thewwa.com), a FlutterFlow
app on Firebase project `ridelinev301`. There is no public results page: the
data is in Firestore, readable by any registered account.

- **Login**: `WWA_RIDELINE_LOGIN` / `WWA_RIDELINE_PASSWORD` in `.env`, a plain
  Rideline account, signed in through Firebase Auth with the web app's public
  client key (`rideline.API_KEY`). One sign-in per run. Unset, Rideline is
  skipped and the agent stays the source. A refused login is one
  `rideline-source` alert, cleared by the next run that signs in.
- **Which events**: any finished event that is neither IWWF-coded nor CWSA's,
  matched to Rideline's catalogue (`events`, by `year`) by `rideline.match`:
  the entry starting within a day that shares the most name words with ours,
  at least two; a tie is no match. Sponsor tail, year and plurals are ignored;
  `Wakeboard` entries never match. WWA Japan's own series is not on Rideline.
- **Riders**: every `results` row of the event, name as written less a
  bracketed nickname (`Kendall (keke) Brabender`), all capitals as title case
  (`DONGJUN LEE` is `Dongjun Lee`), country from free text
  (`United States`, `korea`; `Unknown` is none) as an IOC code, gender from
  Men/Women/Boys/Girls in the division. Foil divisions are dropped.
- **Medals**: ranks 1-3 per division (ties share), Pro divisions first, then
  Open, in `events.podiums`. An agent's podium is replaced whole.
- **Final**: until every row has `isFinal`, the event reads as None and the
  next pass asks again.
- **Link**: `results_url` is the event in the web app (`rideline.page_url`);
  readers need a free account to open it.
- **When**: `results --yesterday`, then `record-results --all` for events that
  ended in the last 30 days with no results or only the agent's.

## The agent

```
wsnotifier results --all
  ├─ select   ended 2–30 days ago (--yesterday: yesterday), results_source null,
  │           not CWSA, not IWWF-coded
  ├─ export   results-events.json   (event + its resource's *_url_notes)
  ├─ lanes    one per event         → results-findings/event-NN.json
  │           one results_lane job each on agent-web (docs/workers.md)
  ├─ assemble results.assemble        → results-output.json
  ├─ ingest   athletes.record_results(entrants, podiums, source='agent')
  └─ post     publish.refresh_final
```

- The notes in `resources` guide it (`results_url_notes`, `athletes_url_notes`);
  without them it searches. Improve a platform's notes with `wsnotifier source`.
- A found result counts only if its evidence URLs are in the lane's
  `pages_checked`; otherwise, or when the lane failed, the event is `not_found`.
- `not_found` events are retried weekly until 30 days after the event.
- IWWF-coded events never go to the agent, except named by hand.
- A rider's `country` is the printed flag, or one the event implies (national,
  closed to foreigners); else null, and the rider is kept. A neutral code
  (`IWF`, `AIN`) counts as no flag for the rider and stays on the medal. A no-country name
  attaches to the one stored rider of that name, if exactly one; a later
  flagged sighting fills the country in. The post shows such a rider flagless.
- `listed` is how many riders the results page names, DNS included.
- `name_printed` is a non-Latin name as the page prints it (`羽原俊介`). It is
  looked up first and kept as an alias, so a re-run that romanizes the kanji
  another way (`Hanehara`, `Habara`) still finds the same rider.

## Participants against podiums

Every source (IWWF, CWSA, the agent) is checked after it is stored, never
refused: `athletes.roster_gaps` names the podium riders the participant list
does not hold, and for the agent `listed` must equal the entrants returned.
Either gap is one `alerts.notify_roster_mismatch`: the list was read short and
wants a re-read (`results <event_id> --force`). CWSA builds its podiums from
the same table, so it always agrees; IWWF can miss a late entry who medals.

## Fitting dedupe

A new spelling makes a new rider; `dedupe` merges it and keeps the spelling as
an alias, so the next run matches it. Word order and accents are not a new
spelling: IWWF's surname-first and CWSA's given-name-first names match. So every source writes names in Latin
script as printed and leaves `birth_year` and `gender` null unless printed. A
non-Latin page's romanization is a guess; its printed name is the identity. The
agent makes a club a `locations` row only when its city is printed; otherwise it
stays a team name for `dedupe` to link. CWSA prints no club.

## By hand

```
wsnotifier record-results <event_id>     # IWWF, CWSA or Rideline event
wsnotifier record-results <event_id> --force --dry-run  # which source it would read
wsnotifier results <event_id>            # one event, via the agent
wsnotifier results --all --dry-run       # what is pending
wsnotifier results --yesterday --dry-run # yesterday's events, by source
wsnotifier results --all --from-output   # re-ingest the last output
wsnotifier results <event_id> --force    # redo a recorded event
```

## Tests

`tests/test_cwsa.py` runs on a trimmed results page, a page before results and
the 2026 season list; `tests/test_rideline.py` on Firestore rows trimmed from the
2026 Worlds; `tests/test_results.py` covers selection, ingest, the post and the
output schema. `tests/conftest.py` blocks thecwsa.org and Rideline for the suite.
