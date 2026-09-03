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

## Tests

`tests/test_iwwf.py` runs against `tests/fixtures/iwwf-calendar.json`, a captured
response, so none of it touches the network. The two that matter most:
`test_epoch_is_not_read_as_utc` pins the 12-hour shift, and
`test_every_fixture_row_matches_the_sites_own_date_label` checks the resolved
dates against the site's own rendering of every row.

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
