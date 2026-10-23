# IWWF

Two IWWF platforms, both read by Python because the agent cannot read them.

## IWWF research: the EMS calendar

`wsnotifier iwwf-research`, and step 1 of `research`. No skill. It covers about
25 wakesurf competitions a season, mostly European and Asian national
championships found nowhere else.

The agent cannot fetch EMS for two reasons:

1. The events come only from `POST /Calendar/LoadCalendar`; the calendar page is
   an empty DataTables shell, and WebFetch only does GET.
2. Any User-Agent containing `Claude` gets a bodiless 403, including on the
   server-rendered detail pages.

It used to hand the pages to the research agent as text. It no longer does,
because every detail page is one label/value template: reading it again with a
model each week gave a new reading each week (categories with and without
Surf/Skim, `sanctioning_body` switching between IWWF, the federation and null,
"Axix A24"), and the orchestrator's report spent a paragraph declining to apply
them. The `resources` row for IWWF keeps `fetch_method: prefetch`, which now
means "no lane" (`registry.EXCLUDED_FETCH_METHODS`).

### How it works

| Step | Where | |
| --- | --- | --- |
| Fetch grid + detail pages | `iwwf.fetch_leads` | discipline 9, window, cancelled dropped, `local_date` |
| Re-check stored ones the window missed | `iwwf_research.recheck_missing`, `iwwf.fetch_by_id` | one calendar request over two years, kept to those ids, cancelled rows included |
| Read the template | `iwwf.parse_detail` | a value is the line after its label, unless that line is a label |
| Build the record | `iwwf_research.build_candidate` | the rules below |
| Match | `iwwf_research.build_payload` | by EMS id; else adopt a stored row from another source that `iwwf_owned.same_competition` says is this one |
| Ask the model | `prefetch_enrich.enrich` | one batched `prefetch_enrich` job on `agent-no-web`, no tools, `IWWF_MODEL` (default `haiku`) |
| Diff and ingest | `iwwf_research.diff`, `ingest.ingest` | the research `schema.json` contract, validated like the agent's |

**Record rules.**

| Field | From |
| --- | --- |
| `level` | IWWF's own type: World Championships → world, Confederation → continental, National Championships / National competition → national, International competition → international, else local |
| `date_confidence` | `tentative` if pending approval or the grid's dates disagree with its label, else `confirmed` |
| `country`, `venue`, `organizer` | the site block's `Country`, the site name, `Organizer › Name` |
| `sanctioning_body` | always `IWWF` |
| `registration_deadline` | `Deadline`, `dd/mm/yyyy` |
| `judges_url` | the detail page when `Jury Panel` lists anyone |
| `categories` | the disciplines (`Surf`, `Skim`) then the age groups, minus the `IWWF` standard label |
| `wakesurf_only` | false when the name, an attachment or the information block names wakeboard, waterski, kneeboard, wakeskate, slalom or barefoot |
| `notes` | one fixed sentence: type, star rating, foreign skiers, cash prize, competition code |
| `towboats` | `[]` for none or `To Be Advised`; otherwise the model |
| `name_en`, `city`, `timezone` | the model |

**When the model is asked.** A new event: all its model fields. A stored one:
`name_en` only if the name changed, `city` only if the stored city is no longer
in the page's location, `timezone` only if missing or the country changed,
`towboats` only if a word of the stored boat is missing from the page's value.
An unchanged calendar makes no call. A failed call stores null for a new event
and leaves a stored one alone.

**Diffs.** Only fields that differ, sets compared as sets. An empty value is a
clear only for `registration_deadline`, `judges_url` and `towboats`, and only
when the page loaded; a page that failed to load can correct dates, never
delete anything and never create an event.

**`iwwf_ea_code`** is written from the page's `Code:` where it is still null
and iwwfed-ea.net has the competition's page, so `iwwfea` does not have to read
the EMS page for it. EMS gives every competition a code, including ones scored
on other software; a stored code means "on iwwfed-ea" everywhere downstream
(start-list links, results, the results agent standing aside), so a code the
platform does not have, or could not be asked about, is left null.

**Cancelled and postponed.** The window drops cancelled rows and rows outside
it, so a stored competition EMS cancels or postpones would otherwise just stop
appearing and keep its old dates. Every stored, unfinished EMS event missing
from the window is looked up by id. Still listed: it becomes an ordinary lead
and its dates are corrected. Cancelled: `events.cancelled` is set, and every
date-window selection in `publish` and `livestream` skips it; EMS listing it
again clears the flag. Not listed at all: left as stored and named in the run
summary. A failed lookup is logged and costs only the re-check.

### Ownership

An event whose `source_url` is an EMS page is IWWF research's. The research
agent is told so, gets `iwwf-covered.json` (written by `export` from the table),
and `ingest(protect=PREFETCH_HOSTS)` drops whatever it returns about one anyway: a
correction or verification of an owned row, a new event on an IWWF host, or a
new event matching an upcoming owned one - same country, dates within two days,
one distinctive word in common across name, English name, venue and city
(`iwwf_owned.same_competition`). Each drop is logged by name.

### The date trap

`StartDate`/`EndDate` are .NET `/Date(ms)/` epochs for **midnight in the
server's timezone** (UTC+2/+3). Read as UTC they are a day early. `local_date()`
adds 12 hours before taking the date, which is right for any offset within ±12h.
Each lead also carries `dates_agree`, comparing with the grid's own date label
(`parse_display_range`): `null` means the label did not parse. `DateTime.MinValue`
is treated as missing.

### Failure policy

Inside `research`, never fatal: `IwwfError` or an invalid payload is logged,
nothing IWWF is written, and the agent still runs. Alone, the `iwwf` report row
closes `failed_ingest` and the command exits 1.

## iwwfed-ea.net: the scoring platform

`wsnotifier/iwwfea.py`. No agent involved. EMS is the calendar; iwwfed-ea.net is
what the jury uses on the day. Its pages are addressed by the competition code:

| Under `https://www.iwwfed-ea.net` | |
| --- | --- |
| `/wakesurf/{CODE}/` | landing page; 404 if the platform does not carry the code |
| `/competition.php?cc=S-{CODE}&page=all_skiers_list` | every entrant |
| `/competition.php?cc=S-{CODE}&page=panel` | the jury panel |
| `/competition.php?cc=S-{CODE}&page=TimeTable` | heats by day; a scored heat has a `results` link |
| `/competition.php?cc=S-{CODE}&page={heat}_startlist_r` | one heat's results; an empty 200 until scored |
| `/wakesurf/{YY}/{CODE}/{CODE}.pdf` | combined results; 404 until the competition is complete |

`{YY}` is the code's first two digits. It is not only Europe-Africa (`26TPE006`,
Chinese Taipei, is there).

- **The code** is read once from the event's EMS page (`source_url`), which
  states `Code: 26UKR003` (`code_from_source`). An event found anywhere else has
  no code and gets no start-list or results line. The EMS page also labels the
  *site* code as `Code`; the competition code must win.
- **Counts**: riders are the flag images on the skiers list, countries their
  distinct `alt` IOC codes.
- **Podiums**: the top three (ties kept) of each timetable row named `… Final`
  that has a `results` link. New finals are read each tick and all of them again
  when `iwwf_ea_results_at` is stamped; stored in `iwwf_ea_podiums`.
- **Results window**: the results file and podiums are asked for only on the
  last day, from `IWWF_RESULTS_HOUR` (14) to midnight at the venue
  (`cli._in_results_window`), then once at the next day's `results --yesterday`.
- **Where it runs**: `iwwfea`, writing the `iwwf_ea_*` columns
  (`docs/commands.md` § *The livestream check*); the post shows them (`docs/telegram.md`).
- **Failures**: every function returns None rather than raising, and None is
  never stored. A 404 is a real answer (False): not carried, or no results yet.
  `iwwf_ea_code` and `iwwf_ea_results_at` are write-once.

## Riders and medals

`wsnotifier/athletes.py`, no agent. When an event's day-of post reaches its final
version (`render.run_is_over`: on the last day, as soon as the results file is
out), its start list and podiums go into `sportsmen` and `medals`, and the post
is edited to show them. Other sources: `docs/results.md`.

- **When**: once, for events with an `iwwf_ea_code` and `iwwf_ea_results_at` (the
  last podium re-read), stamped on `athletes_recorded_at`. `record-results`
  backfills by hand (`docs/commands.md`).
- **Riders**: the skiers list plus anyone on a podium not on it. Identity is the
  name, or one of the rider's `aliases`, plus IOC code; the podium page has
  nothing else. The code is null for a rider no source flagged (the results
  agent only, `docs/results.md`). Words match in any order with accents ignored
  (`athletes.name_key`: `Scokaert Olivier` is `Olivier Scokaert`). An alias
  also matches in another country, since a merge may have kept the other flag. Birth year and gender are filled, never cleared.
- **Neutral athletes**: `IWF` or `AIN` (`countries.NEUTRAL_CODES`) is printed
  for a rider entered without a country - the Russians at the 2026 Worlds.
  It is never a rider's nationality: the rider is matched and stored as if no
  code was printed, so the same person's `RUS` row elsewhere is found, and a
  rider seen only as neutral has a null country. The medal keeps the code.
- **Namesakes**: riders of one name and country born in different years are two
  rows (`uq_sportsmen_identity` includes `birth_year`): Solovev Andrei, entered
  as IWF, 1985 and 2014, at the 2026 Worlds. A lookup skips a rider born in another
  year, and a new one is alerted (`namesakes stored`), since a mistyped year
  splits a rider too and dedupe never pairs riders born apart. A medal goes to
  a start-list rider by bib (a world championship prints it on the list and the
  final), else by name. The event is refused, `AmbiguousRiders`, when a name
  fits two namesakes with nothing to choose between them, or when a stored
  rider with no birth year could be either. Settle it by giving that rider its
  year, then `record-results --force`.
- **Teams and clubs**: a national list's club column is appended to `teams`, which
  only grows; an international list repeats the country there, which is dropped.
  A team becomes `club_id` only if it names exactly one `locations` row (club name,
  venue or alias) in the rider's country, so every club has a location.
- **Medals**: top three of every scored final, ties sharing a rank, rewritten whole
  per event. A placing keeps its bib (`bib`) when the final prints one. Each medal keeps the `country` of its own podium placing, which a
  merged rider's row may not match (`FRA` on the IWWF list, `BEL` at CWSA;
  `IWF` for a neutral athlete).
  The post still shows only Open/Pro.
- **Failures**: an unreadable start list writes and stamps nothing; the next tick
  retries. IWWF events never go to the results agent: what `results --yesterday`
  still cannot read is an alert (`docs/results.md`).
  Any other failure is logged and never costs the post.

## Duplicates and aliases

`wsnotifier dedupe` (`wsnotifier/dedupe.py`, weekly; `--riders`, `--places`,
`--events` pick what is asked). Python pairs:
- riders of one country with a similar name and no conflicting birth year or
  gender;
- riders of two countries with the same name words, the same conflicts ruled
  out;
- places of one country, and unresolved teams with their country's places;
- events of the last 30 days that `iwwf_owned.same_competition` matches, IWWF
  rows included, plus the event pairs a failed `review-feed` names.

The `dedupe` job on `agent-no-web` answers only `same` true or false per pair. For
riders and places Python then keeps the row with more medals or events (older on
a tie), moves medals, events and clubs onto it, puts the other row's names in its `aliases`, and deletes it.
A team judged the same becomes a place alias, then `relink_clubs` gives riders
their club. A `false` goes to `not_duplicates` and is not asked again; an
omitted pair is. `merge` and `alias` do the same by hand (`docs/commands.md`).

Event duplicates come from EMS re-listing one competition under a second id
(the Portuguese nationals, 2026-10-03). An event merge keeps the row with a code
(else more posts, else older) and moves the other's streams, posts, watches and
medals onto it. Where both had a live post, the other's is deleted. Its
`source_url` goes into `merged_source_urls`, and `build_payload` maps that EMS
id back to the keeper, or skips it, named in the summary, while EMS lists both.

## Tests

`tests/test_iwwf.py` runs on a captured calendar response
(`tests/fixtures/iwwf-calendar.json`); `test_epoch_is_not_read_as_utc` pins the
date fix. `tests/test_iwwf_parse.py` reads seven captured detail pages
(`tests/fixtures/iwwf-leads.sample.json`); `tests/test_iwwf_research.py` runs the
whole step and the `research` wiring against the database with EMS and the
model faked. `tests/test_iwwfea.py` runs on two captured skiers lists, a
timetable and a heat's results; `tests/test_athletes.py` and
`tests/test_locations.py` cover riders, medals and places,
`tests/test_dedupe.py` duplicates and aliases. Autouse fixtures in
`tests/conftest.py` block EMS, the model call and iwwfed-ea.net for the whole
suite.

## If it breaks

- **500s, or no JSON**: the grid columns changed. Compare `GRID_COLUMNS` with
  what the calendar page's JavaScript sends.
- **Zero rows**: check `WAKESURF_DISCIPLINE_ID` and the `dd/mm/yyyy` date format.
- **403 everywhere**: the UA denylist grew. It blocks `Python-urllib` and
  anything with `Claude`; the fix is a UA not on the list (`BROWSER_UA`).
- **Every event a day early**: something bypassed `local_date()`.
- **Fields suddenly null or wrong on every IWWF event**: the detail template
  changed. Run `wsnotifier iwwf-research --dry-run` and compare
  `iwwf.DETAIL_LABELS` and `parse_detail` with a page's `page_text`.
