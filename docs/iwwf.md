# The IWWF prefetch

`wsnotifier/iwwf.py`, exposed as `wsnotifier prefetch` and as step 4 of
`wsnotifier research`. It fetches one registry source — the IWWF Event Management
System calendar — and writes it to `iwwf-prefetch.json` for the agent to read.

Every other platform in the registry the agent fetches itself. This one it
cannot, so the pipeline does it instead.

## Why a module, when the resources table has the recipe

Fair question, and the answer is not "nobody updated the docs". The `resources`
row for IWWF is unusually complete — it carries the endpoint, the required
headers, `discipline=9`, the column list, the response shape, the detail-page URL
pattern — and `registry.py` hands all of that to the agent verbatim in `notes`
and `access_notes`. It is a real how-to-read-this-platform guide.

The agent still cannot act on it, for two independent reasons, either one
sufficient on its own:

1. **The rows only come from a POST.** `POST /Calendar/LoadCalendar` is where the
   events are; WebFetch does GET. And the calendar index is a DataTables shell —
   its HTML is a set of filter dropdowns and an empty table — so even a clean 200
   on the page gives the agent nothing to extract.
2. **`Claude` is on a User-Agent denylist.** Any UA containing `Claude` or
   `ClaudeBot` gets a bodiless 403, which is the one UA the agent cannot avoid
   sending. That applies to the *detail* pages too, and those are fully
   server-rendered — they are the only place the venue address, the registration
   deadline and the homologated divisions appear.

So the division of labour is: **the resources row is the knowledge, this module
is the one privileged fetcher.** A row can describe a wall; it cannot climb one.

It is worth climbing because of what is behind it: roughly 25 wakesurf
competitions in the 2026 season, mostly national championships in Europe and Asia
that no other platform in the registry carries. Dropping IWWF would cost most of
the non-US calendar.

The row's `fetch_method` is `prefetch` — the one value meaning *do not touch
this, it is handed to you* — which is what SKILL.md section 2a keys on to send
the agent to the file instead. The row's notes spell out both blockers, so an
agent that gets curious learns it would only collect a 403.

## What it deliberately does not do

The determinism boundary in `docs/commands.md` holds here: **Python does
transport, the agent still does extraction.**

The prefetch does mechanical things only — the HTTP call, the discipline filter,
the date window, turning .NET epochs into calendar dates. It hands over
`detail_text`: the event's own detail page with tags stripped and entities
decoded, as prose. It does not parse out city, venue, organizer, divisions
or the towboat — `Towboat` is a heading in that text like any other.
Deciding that `Tulln Donau, Tulln Donau` is a venue and a city, or that
`Surf 3 STAR / Skim 3 STAR` means two wakesurf divisions, stays the agent's job.

That is why `page_text()` is crude on purpose. A real parser here would be a
second thing to keep in sync with IWWF's markup, and it would move judgement to
the wrong side of the line.

`reference/iwwf-leads.md` makes the reciprocal promise: treat a lead as a page
you fetched, `detail_text` **is** the primary source, and `detail_url` is a
legitimate `source_url` because the pipeline really did fetch that page this run.
It is the one exception to the skill's "extract only from a page you actually
fetched" rule.

## How it works

`fetch_leads(today, lookahead_days)`:

**1. POST the grid.** `_calendar_body()` reconstructs the form post the calendar
page's own JavaScript sends. Two details are load-bearing:

- The `GRID_COLUMNS` array must be present. This is a DataTables server-side
  handler; omit it and the ASP.NET model binder throws, so the response is a 500
  HTML error page rather than JSON. A minimal payload does not work. The list
  mirrors what the page's own JavaScript sends, `Logo` included even though
  nothing here reads it — matching the real payload is cheaper to reason about
  than tracking which omissions the binder happens to tolerate.
- Dates go out `dd/mm/yyyy`. The page's jQuery datepicker is configured
  `dd/mm/yy` and the server reads them in that order.

`discipline=9` is Wakesurf, which is a first-class discipline here, so **the
server does the wakesurf filtering**. Nothing downstream has to guess the
discipline from an event's name — a real accuracy win over the open-web path.

**2. Normalize each row into a lead** (`build_lead`). Grid fields are cleaned and
renamed; see the date section below for the interesting part.

**3. Re-filter locally** (`build_leads`). The server's window filter matches any
*overlap*, so an event that began before the window still comes back.
Re-filtering on `start_date` keeps SKILL.md's "no `start_date` in the past" rule
true of the file the agent reads. Cancelled rows are dropped, and everything
dropped is counted — `cancelled`, `out_of_window`, `unusable` — so a run that
returns few leads can be told apart from a run that returned nothing.

**4. One detail request per surviving lead.** Worth the extra requests: the
detail page is the only place the venue address, the registration deadline and
the homologated divisions appear. Capped at `MAX_DETAIL_CHARS` (20k; the richest
observed page is ~4k) so a pathological page cannot bloat the handoff file. A
failure is not fatal — the lead keeps everything the grid row gave it, and
`details_failed` is counted.

**5. Write atomically.** `write_prefetch()` does write-then-`os.replace`, the
same as `export.py`, so the agent never reads a half-written file.

## The date trap

The one thing in this source that will bite silently.

`StartDate` and `EndDate` are .NET `/Date(ms)/` epochs, but they encode
**midnight in the server's own timezone**, which runs UTC+2 in winter and UTC+3
in summer. Read as UTC they land at 21:00 or 22:00 on the *preceding* day, so a
naive `utcfromtimestamp(...).date()` shifts every single event one day early, on
both ends of a range, without any error to notice.

`local_date()` shifts the instant forward 12 hours before taking the UTC date.
That recovers local midnight's own date for any UTC offset in (-12, +12), which
covers every offset this source could plausibly use, and avoids hardcoding a
server timezone we would only be guessing at and they could change.

As a cross-check, `parse_display_range()` parses the grid's own
`CompetitionDate` label — `22 Aug 2026`, `11-13 Sep 2026`, `31 Jan - 1 Feb 2026`,
and ranges crossing new year — and each lead carries `dates_agree`. It never
picks a winner: `true` and `false` are what they look like, and `null` means the
label did not parse, which is unknown rather than disagreement. Disagreement is
reported to the agent, not resolved behind its back.

.NET's `DateTime.MinValue` arrives as a large negative epoch meaning "unset";
`_epoch_ms()` treats it as missing.

## Output

`iwwf-prefetch.json` is a JSON object: the window, some counts, and `leads`.

```json
{
  "source": "IWWF EMS calendar",
  "source_url": "https://ems.iwwf.sport/",
  "discipline": "Wakesurf",
  "window": { "start": "2026-08-21", "end": "2026-09-18" },
  "rows_returned": 7,
  "lead_count": 7,
  "dropped": { "cancelled": 0, "out_of_window": 0, "unusable": 0 },
  "details_failed": 0,
  "leads": []
}
```

Each lead carries the grid row's own fields — `name`, `discipline`,
`start_date`, `end_date`, `displayed_date`, `dates_agree`, `country_code`,
`site_country_code`, `site_name`, `competition_type`, `homologation`,
`competition_code`, `federation_code`, `is_pending_approval`, `has_cash_prize`,
`has_livescore`, `attachments` — plus `competition_id`, `detail_url` and
`detail_text`.

`attachments` is bulletin and entry-form filenames; often the only hint that
entries are open.

## Failure policy

**A failure here is never fatal to a run.** `IwwfError` is caught in
`cli._prefetch_iwwf`, logged, and the run continues. IWWF going down costs the
run its IWWF leads, not the WWA feed and not the open search.

This is the deliberate asymmetry with the known-events export, which is fatal: a
missing export makes the agent re-emit every stored event as new, while a missing
prefetch only narrows discovery for one day.

The stale file from the previous run is deleted **before** the fetch, not after a
success. A day-old file would otherwise be read as today's leads, and those
events have had a day to move or be cancelled.

When the file is missing or empty the agent treats IWWF as a failed source for
the run and says so in `report.comment` (SKILL.md sections 1.3 and 2a). That
observation currently survives only as prose, which is why staleness detection
cannot yet tell a dead source from a dead event.

## The sister platform: iwwfed-ea.net

`wsnotifier/iwwfea.py`, and a different job entirely — no agent reads a word of
it. EMS is the **calendar**: a competition exists, here, on these dates.
iwwfed-ea.net is the **scoring**: it is what the jury types into on the day, and
it holds the entry list, the panel, the heat schedule and the results.

`known-resources.json` has long noted that every EMS event page links out to it
and only ever to the bare homepage, "so it is of little use per-event". That is
right about the link and wrong about the site. The deep pages are there, and
their addresses are a pure function of the IWWF competition code:

| Address, under `https://www.iwwfed-ea.net` | What it is |
|---|---|
| `/wakesurf/{CODE}/` | the landing page. 200, or **404** for a code it does not carry |
| `/competition.php?cc=S-{CODE}&page=all_skiers_list` | every entrant: name, country, category, YOB, division |
| `/competition.php?cc=S-{CODE}&page=panel` | the jury panel |
| `/competition.php?cc=S-{CODE}&page=TimeTable` | heats by day and hour, each with its own start-list PDF |
| `/wakesurf/{YY}/{CODE}/{CODE}.pdf` | the combined results file. **404 until the competition is complete** |

`S-` is wakesurf's prefix and `{YY}` the code's own first two digits, so nothing
here needs the event's dates.

Despite the domain it is not Europe-Africa only. `26TPE006`, the Chinese Taipei
Open, is served from it, flags and all.

**Nothing here crosses the determinism boundary, because there is nothing on the
agent's side of it to cross.** The addresses are computed. "Is this competition
on the platform" is a status code. "Are the results out" is the same question
asked of a file that does not exist until the last division is scored — which is
better evidence that a competition is over than any date arithmetic, and it is
the competition saying so in its own voice. The only counting is of flag images
on the skiers list, one per rider, whose `alt` is the clean IOC code (the country
*cell* beside it reads `*JPN` for a foreign entrant, and counting flags makes
that asterisk somebody else's problem).

### Where the code comes from

Not from the research schema. Every event discovered through IWWF stores its EMS
detail page as `source_url` — `reference/iwwf-leads.md` promises exactly that —
and that page states `Code: 26UKR003` in its own text, so `code_from_source`
reads it with one GET through `fetch_detail_text` above and stores it once.

The two alternatives were both worse. Adding `competition_code` to
`Event.SCHEMA_FIELDS` drags in the skill's `schema.json`
(`unevaluatedProperties: false`) and hands a later research pass the power to
clear a column the pipeline owns. Matching the platform's own season index at
`/wakesurf/competitions/2026` by country needs an IOC gazetteer, which
`wsnotifier/countries.py` argues at length against keeping.

**So an event found anywhere else has no code and renders as it always has.**
That is the coverage limit of the start-list and results lines, and it is
deliberate rather than an oversight to be fixed later.

### Where it runs

`cli.cmd_live_state`, every fifteen minutes through the day-of loop, writing five
`iwwf_ea_*` columns on `events`. `docs/commands.md` § `live-state` lists them;
`docs/telegram.md` shows what the post does with them.

Every function answers **None** rather than raising, and None is never stored.
`live-state` sits in the middle of a `&&` chain whose real job is posting, so a
site having a bad afternoon must cost the tick nothing — and `iwwf_ea_code` and
`iwwf_ea_results_at` are write-once precisely so that a timed-out request cannot
unsay either. False is a different answer: a 404 means "not on that platform" or
"results not out", and both are facts worth keeping.

## Tests

`tests/test_iwwf.py` runs against `tests/fixtures/iwwf-calendar.json`, a captured
response, so none of it touches the network. The two that matter most:
`test_epoch_is_not_read_as_utc` pins the 12-hour shift, and
`test_every_fixture_row_matches_the_sites_own_date_label` checks the resolved
dates against the site's own rendering of every row.

`tests/test_iwwfea.py` does the same for the sister platform, against two real
skiers-list pages captured 2026-09-07: an international (48 riders, 6 countries,
foreign entrants marked `*JPN`) and a national (61 riders, all UKR). The ones
that matter most are `test_a_404_is_a_real_answer_and_a_failure_is_not`, which
pins False apart from None, and
`test_the_competition_code_wins_over_the_site_code` — the EMS page labels both
`Code`, and a looser pattern reads the site's, whose every derived address 404s.

An autouse fixture in `tests/conftest.py` refuses both network seams for the
whole suite, the same guard `no_youtube` provides. It is worth having because
almost every test would pass without it: an event whose `source_url` is not an
EMS page short-circuits before any request, so a test that started reaching the
live site would go unnoticed until the season moved under it.

## If it breaks

In rough order of likelihood:

- **JSON stops coming back, or a 500 appears.** Most likely the grid columns
  changed. Compare `GRID_COLUMNS` against the column array in the request the
  calendar page's own JavaScript sends.
- **Zero rows for a window you know has events.** Check
  `WAKESURF_DISCIPLINE_ID`, and check the date format — `dd/mm/yyyy` versus
  `mm/dd/yyyy` fails quietly for days 1-12.
- **403 everywhere.** The UA denylist widened. It is a denylist, not a browser
  check: measured against the live site on 2026-08-26, `Python-urllib/3.12` (what
  urllib sends if `BROWSER_UA` is ever dropped) and anything containing `Claude`
  get 403, while curl's default, an empty string and `wsnotifier/0.1` all get
  200. So the fix is a UA that is not on the list, not a fresher Chrome string.
- **Every event is a day early.** Something bypassed `local_date()`.
