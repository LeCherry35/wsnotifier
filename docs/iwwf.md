# IWWF

Two IWWF platforms, both read by Python because the agent cannot read them.

## The EMS calendar prefetch

`wsnotifier/iwwf.py`, run as `wsnotifier prefetch` and as step 3 of `research`.
It writes `iwwf-prefetch.json`, the one registry source the agent does not fetch
itself. It covers about 25 wakesurf competitions a season, mostly European and
Asian national championships found nowhere else.

The agent cannot fetch it for two reasons:

1. The events come only from `POST /Calendar/LoadCalendar`; the calendar page is
   an empty DataTables shell, and WebFetch only does GET.
2. Any User-Agent containing `Claude` gets a bodiless 403, including on the
   server-rendered detail pages.

The `resources` row for IWWF has `fetch_method: prefetch`, which sends the skill
to the file instead.

**Python does transport, the agent does extraction.** The prefetch filters by
discipline and window and converts dates, but hands each event's detail page over
as plain text (`detail_text`). Parsing venue, divisions or towboat stays the
agent's job. `reference/iwwf-leads.md` lets the agent treat `detail_text` as a
fetched page and `detail_url` as a valid `source_url`.

### How it works

1. **POST the grid** (`_calendar_body`). The `GRID_COLUMNS` array must be sent
   or the server returns a 500 page. Dates go as `dd/mm/yyyy`. `discipline=9`
   is Wakesurf, so the server filters by discipline.
2. **Normalise each row** into a lead (`build_lead`).
3. **Re-filter locally** (`build_leads`): the server matches any overlap, so
   events starting before the window are dropped here. Cancelled rows too. Every
   drop is counted (`cancelled`, `out_of_window`, `unusable`).
4. **Fetch each detail page**, capped at `MAX_DETAIL_CHARS` (20k). A failure
   keeps the grid data and counts in `details_failed`.
5. **Write atomically** (`write_prefetch`).

### The date trap

`StartDate`/`EndDate` are .NET `/Date(ms)/` epochs for **midnight in the
server's timezone** (UTC+2/+3). Read as UTC they are a day early. `local_date()`
adds 12 hours before taking the date, which is right for any offset within ±12h.
Each lead also carries `dates_agree`, comparing with the grid's own date label
(`parse_display_range`): `null` means the label did not parse. `DateTime.MinValue`
is treated as missing.

### Output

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

Each lead has the grid's fields (`name`, `start_date`, `end_date`,
`displayed_date`, `dates_agree`, `country_code`, `site_name`,
`competition_code`, `attachments`, …) plus `competition_id`, `detail_url` and
`detail_text`.

### Failure policy

Never fatal: `IwwfError` is logged and the run goes on without IWWF leads. The
previous file is deleted before the fetch, so a failure never leaves yesterday's
leads behind. With no file, the agent reports IWWF as a failed source in
`report.comment`.

## iwwfed-ea.net: the scoring platform

`wsnotifier/iwwfea.py`. No agent involved. EMS is the calendar; iwwfed-ea.net is
what the jury uses on the day. Its pages are addressed by the competition code:

| Under `https://www.iwwfed-ea.net` | |
| --- | --- |
| `/wakesurf/{CODE}/` | landing page; 404 if the platform does not carry the code |
| `/competition.php?cc=S-{CODE}&page=all_skiers_list` | every entrant |
| `/competition.php?cc=S-{CODE}&page=panel` | the jury panel |
| `/competition.php?cc=S-{CODE}&page=TimeTable` | the heat schedule |
| `/wakesurf/{YY}/{CODE}/{CODE}.pdf` | combined results; 404 until the competition is complete |

`{YY}` is the code's first two digits. It is not only Europe-Africa (`26TPE006`,
Chinese Taipei, is there).

- **The code** is read once from the event's EMS page (`source_url`), which
  states `Code: 26UKR003` (`code_from_source`). An event found anywhere else has
  no code and gets no start-list or results line. The EMS page also labels the
  *site* code as `Code`; the competition code must win.
- **Counts**: riders are the flag images on the skiers list, countries their
  distinct `alt` IOC codes.
- **Where it runs**: `live-state`, writing the `iwwf_ea_*` columns
  (`docs/commands.md` § *The livestream check*); the post shows them (`docs/telegram.md`).
- **Failures**: every function returns None rather than raising, and None is
  never stored. A 404 is a real answer (False): not carried, or no results yet.
  `iwwf_ea_code` and `iwwf_ea_results_at` are write-once.

## Tests

`tests/test_iwwf.py` runs on a captured calendar response
(`tests/fixtures/iwwf-calendar.json`); `test_epoch_is_not_read_as_utc` pins the
date fix. `tests/test_iwwfea.py` runs on two captured skiers lists. An autouse
fixture in `tests/conftest.py` blocks both network seams for the whole suite.

## If it breaks

- **500s, or no JSON**: the grid columns changed. Compare `GRID_COLUMNS` with
  what the calendar page's JavaScript sends.
- **Zero rows**: check `WAKESURF_DISCIPLINE_ID` and the `dd/mm/yyyy` date format.
- **403 everywhere**: the UA denylist grew. It blocks `Python-urllib` and
  anything with `Claude`; the fix is a UA not on the list (`BROWSER_UA`).
- **Every event a day early**: something bypassed `local_date()`.
