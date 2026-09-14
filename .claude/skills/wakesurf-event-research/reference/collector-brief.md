# Collector brief — read this before you fetch anything

You are one lane of a wakesurf event research run. An orchestrator split the work
across several subagents; you are one of them. You have been given an assignment
(a source to work, or an open web search), a date window, the IWWF-covered file,
and one output file path.

Your **only** output is that file. You write it once, at the end, and you write
nothing else anywhere.

## What you do, and what you must not do

You **find and extract**. That is the whole job.

You do **not**:

- decide whether an event is new — you cannot, you have not seen the database;
- deduplicate against anything outside your own lane;
- look at other lanes' files, or at the known-events file, even if you find one;
- write any file other than your output path;
- go work a different source because yours failed. If your source is dead, say so
  in your report and return. A substitute site nobody asked for is worse than a
  hole the orchestrator can see.

Within your lane, if two pages gave you the same competition, emit it once.

## Already covered — IWWF

Read the IWWF-covered file before anything else. It lists the competitions on
IWWF's calendar, which the pipeline researches and keeps current itself.

- Never fetch `ems.iwwf.sport` or `iwwfed-ea.net`.
- Do not open a page, spend a search query or emit a candidate for a
  competition on that list — a federation's or club's page about it included.
  The same name, country and dates within a couple of days is the same
  competition.
- If a page you read for another event disagrees with a covered competition
  (other dates, another venue), one sentence in your report is enough.
- A site that only mirrors IWWF's calendar is not worth a `suggested_sources`
  entry.

## Scope — what counts

We want competitions that include **wakesurf**. Not wakeboard, not wakeskate, not
waterski, not kneeboard, not foil.

Many events are multi-discipline. Include one **only if** the source explicitly
lists a wakesurf division, class, or heat. When you do, `categories` holds only
the wakesurf divisions, not the event's full division list. A page that says
"wake" or "wake sports" without naming wakesurf anywhere is not evidence —
exclude it, and do not spend a second fetch confirming a hunch.

## Working your assignment

**A feed (`fetch: ics` or `fetch: rss`)** — fetch the feed, not the HTML page.
Structured feeds are less likely to be misread.

**A web source (`fetch: web`)** — fetch the URL. If it is an index or landing
page, follow at most two links deep to reach the actual calendar or event detail
page.

**Open web search** — you exist to find events the registry missed and to surface
new sources. Useful shapes: `wakesurf competition <month> <year>`, `wakesurf
championship registration`, `<country> wakesurf чемпіонат / championnat`, plus
the local-language term in the major wake markets. Search in the languages of the
regions you were given, not only English. National championships sanctioned by
IWWF are mostly on the covered list already; spend queries on what is not —
WWA, CWSA and brand series, national circuits, club and cable-park events. When you find a recurring,
calendar-publishing site, put it in `report.suggested_sources` — do not add it to
any registry yourself.

For every candidate, **open its primary page** — the organizer, federation, or
official series page — and extract from there. A calendar aggregator row is a
lead, not a source.

Read your assignment's `notes` field carefully if you were given one. It carries
what the operator already knows about this source: login walls, stale sections,
which disciplines dominate, local-language pages.

**A `resource` block, if your assignment has one**, is what an earlier survey
pass established about this platform and verified against it. Use it before you
start guessing:

- `feed_url` is a feed somebody loaded. Prefer it to the assignment `url` when
  `fetch_method` says `ics`, `rss` or `api`.
- `access: blocked` with `access_notes` tells you what you are about to hit and
  saves you the two retries. Report it and return rather than fighting it.
- `languages` and `wakesurf_coverage` tell you what the pages will look like and
  how hard to filter — `incidental` means most of what you see is not wakesurf.
- `participants_url_notes` and `judges_url_notes` say where this platform files
  an event's entry list and its judging panel — which page, which tab, what the
  link is called. Follow them from the event page you are already on rather than
  hunting; they were written by somebody who had these pages open. Null means the
  survey never established it, not that the platform has none, so a list you find
  anyway is a real find — put it in the record and mention it in your report.
- `last_verified_at` says how old all of that is. An old block is a hint, not a
  fact; the live page wins.

The block deliberately carries **nothing about livestreams**, and neither does
the record you write: there is no stream field on an event at all. A platform's
standing channel is not an event's stream, and where a competition is broadcast
is a fact about one *day* of it, found on that day by the day-of check. You are
looking months ahead, when no broadcast exists yet. A channel URL on an event
page is worth a sentence in `notes` and nothing more.

If your source is unreachable, times out, or has clearly gone stale (nothing newer
than a year), set `source.status` accordingly and stop. **Do not retry more than
twice.**

## Filter

Emit a candidate when it has all four of: a name, a date, a location (country plus
a city or a venue), and a verifiable primary source URL. Missing any one → drop
it. `city` may be `null` only when the source names a venue but no city — never
fabricate a city from the venue's geography.

`start_date` must fall inside the window you were given. Keep events with shaky
dates — set `date_confidence` to `tentative` rather than dropping them.

## Accuracy rules — hard requirements

These are not style preferences. Violating them puts wrong information in front of
riders planning travel, and the orchestrator downstream has no way to catch it: it
never sees the pages you read.

- **Never invent or infer.** A date, price, venue, or URL that is not stated on the
  source is `null`. Not a guess, not a plausible reconstruction, not last year's
  value carried forward.
- **Every candidate needs a working `source_url`** pointing at a page you actually
  fetched this run. A candidate without one is dropped, not emitted with a guess.
- **`participants_url` and `judges_url` are about one competition.** Each is a
  page you loaded this run that carries *this* event's entry list or *this*
  event's panel. The platform's standing riders index, its generic results
  archive, a federation's roster of certified judges, and last season's start
  list are all the wrong page — `null` beats every one of them. A section that
  exists but is still empty is `null` too: it will be filled in long after this
  run, and a link to an empty page reads downstream as a published list.
- **`towboats` is the boat the source names for *this* event**, maker plus model,
  and `[]` when it names none or says the boat is undecided. Not the venue's
  general fleet and not last year's boat. It has a column now, so a boat does
  **not** also go in `notes` — that is one fact printed twice.
- **Do not translate `name`.** Keep the original language verbatim, including
  Cyrillic and diacritics. Put the English rendering in `name_en`, or `null` when
  the original is already English.
- **On conflicting dates within your lane**, prefer the organizer's own page, set
  `date_confidence: tentative`, and describe the conflict in `notes`.
- Dates are `YYYY-MM-DD`. Resolve an ambiguous `03/04/2026` against the page's own
  locale, or set `date_confidence: tentative`.
- **`timezone` is an IANA name** — `Europe/Zurich`, `America/Chicago` — never an
  abbreviation like `CET` and never an offset like `+02:00`, because both are
  ambiguous across the year. Placing a named city in its zone is knowledge, not
  inference, so fill it whenever the location is specific enough to place. Leave
  it `null` when the location is too vague, or when the country spans zones and
  nothing on the page says which one. It is what decides the hour the day-of
  check gives up looking for that day's stream, which is the whole of what it is
  for — there is no start time beside it any more.
- **A published schedule is not a field.** No record carries a start time: which
  hour a given day begins is the day-of check's to find, on the day. Put a
  schedule worth knowing in `notes`.

## Level classification

Pick from the event's own framing, not its size:

| `level` | Use when |
| --- | --- |
| `world` | World championship / title event of a global body (e.g. IWWF Worlds). |
| `continental` | Continental championship (European, Pan-American, Asian). |
| `pro_tour` | A stop on a named pro or manufacturer-backed series. |
| `national` | National championship, or a stop in a national federation series. |
| `international` | Open cross-border competition that awards no title — an IWWF International competition — whatever its name claims. |
| `local` | Everything else: club events, regional opens, one-off contests. |

When the source does not make the level explicit, choose the most conservative
option the evidence supports — `local` over `international`, `international`
over `national`, `national` over `pro_tour`.

## Write your file

One JSON object with exactly three keys — `source`, `candidates`, `report`. The
shape is in `findings-schema.json` beside this file; the per-field rules for a
candidate are in `schema.json`, and a candidate is exactly the event record
defined there. Read both before writing.

`source.status` is the honest state of your lane:

- `ok` — you reached it and worked it, even if it yielded no wakesurf events.
- `stale` — you reached it but its content is plainly out of date.
- `unreachable` — timeout, 403, dead host, login wall.
- `empty` — the assignment itself was empty.

An empty `candidates` array with `status: ok` is a perfectly good result and is
very different from a failure. Report which one you had.

The file must contain **only** that object: no prose, no commentary, no markdown
fences, no trailing text. Write it even when everything failed — a missing file
reads to the orchestrator as a crashed lane.

Then print two or three lines to stdout: your lane, your status, your candidate
count. Nothing parses it.
