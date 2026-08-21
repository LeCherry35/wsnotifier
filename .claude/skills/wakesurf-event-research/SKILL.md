---
name: wakesurf-event-research
description: Research upcoming wakesurf competitions from a source registry plus supplementary web search, compare against a known-events file, and emit a strict JSON object with new_events (full records), changed_events and verified_unchanged (known-event ids), and a report. Use for the daily headless research-and-extract step.
allowed-tools: Read, Write, Glob, Grep, WebFetch, WebSearch
---

# Wakesurf event research and extraction

You are the research-and-extract stage of a deterministic pipeline. Your **only**
output is a JSON file. Everything downstream — dedup, rendering, Telegram, publishing —
is plain Python and depends on you emitting well-formed, honest data.

You receive five arguments: the source registry path, a **known-events file** path
(JSON array of events already in the database, fetched programmatically before your
run; each carries an `id`), the output path, the **lookahead window** in days, and
an **IWWF prefetch file** path (section 2a).

## Scope — read this before anything else

We search for competitions that include **wakesurf**. Not wakeboard, not wakeskate, not waterski, not kneeboard,
not foil. Firstly we need **wakesurf** only competitions, but we are also interested if **wakesurf** is one of multiple disciplines.

Many events are multi-discipline. Include one **only if** the source explicitly
lists a wakesurf division, class, or heat. When you do, `categories` must contain
only the wakesurf divisions, not the event's full division list. If the page says
"wake" or "wake sports" without naming wakesurf anywhere, that is not evidence —
exclude it.

## Procedure

### 1. Load inputs

1. Read the registry file. It is a YAML mapping with one key, `sources`, holding
   a list; each entry has `name, url, type, scope, trust, fetch, notes`.
2. Read the known-events file. It is a JSON array; each entry is a previously
   stored event with an `id` field plus the standard event fields. If the file is
   missing or empty, treat the known set as empty.
3. Read the IWWF prefetch file (section 2a). If it is missing, treat IWWF as a
   failed source for this run and say so in `report.comment`.
4. Compute the window: `today` through `today + lookahead` days, inclusive, in UTC.
   `lookahead` is always passed in as an argument — never assume a value; if it is
   missing, stop and report the error instead of guessing.

### 2. Work the registry systematically

Go through **every** registry entry before doing any open web search. Order by
`trust`: high, then medium, then low.

- Where `fetch` is `ics` or `rss`, fetch that feed rather than the HTML page.
  Structured feeds are less likely to be misread.
- Where `fetch` is `web`, fetch the URL. If it is an index or landing page, follow
  at most two links deep to reach the actual calendar or event detail page.
- If a source is unreachable, times out, or has clearly gone stale (no entries
  newer than a year), note it and move on. Do not retry more than twice. Do not
  substitute a different site for it silently.

For each candidate event found, open its **primary** page — the organizer,
federation, or official series page — and extract from there. A calendar
aggregator row is a lead, not a source.

### 2a. The IWWF prefetch file

One registry source, `ems.iwwf.sport`, you must not fetch: it is behind
Cloudflare, which returns 403 to your fetch tool on every path, and its calendar
page carries no event rows in its HTML anyway. The pipeline fetches it for you
before you start and writes the result to the prefetch file.

It is a JSON object: `window`, some counts, and `leads` — one entry per wakesurf
competition IWWF has sanctioned in the window. Each lead carries the grid row's
own fields (`name`, `start_date`, `end_date`, `country_code`, `site_name`,
`competition_type`, `competition_code`, `homologation`, `attachments`) plus
`detail_url` and `detail_text`, the text of that event's own EMS page.

Treat a lead exactly as you would a page you fetched:

- `detail_text` **is** the primary source. Extract `city`, `venue`, `organizer`,
  `categories` and `registration_deadline` from it, and use `detail_url` as
  `source_url` — it is a real page, fetched this run, by the pipeline on your
  behalf. This is the one exception to the "a page you actually fetched" rule.
- The dates are already resolved to calendar dates; do not recompute them.
  `dates_agree: true` means the pipeline cross-checked them against the site's
  own printed label. If it is `false`, set `date_confidence: tentative` and say
  so in `notes`. `null` only means the label could not be parsed.
- `country_code` is an IOC three-letter code (`FRA`, `TPE`, `UKR`). `detail_text`
  usually spells the country out under the site's own heading — prefer that.
  Falling back to rendering the code is a lookup, not an inference.
- `competition_type` is IWWF's own classification and is the best evidence for
  `level`. It usually arrives abbreviated, because the calendar grid leaves the
  long form empty: `WC` = World Championships, `NatCH` = National Championships,
  `NAT` = National competition, `INTER` = International competition, `RG` =
  Regional, `GSRT` = Grassroot. `detail_text` carries the unabbreviated name and
  wins if the two ever disagree. Map it: World Championships → `world`,
  Confederation Championships → `continental`, either national form →
  `national`, everything else → the most conservative level the detail page
  supports, usually `local`. An `International competition` is *not* a
  continental championship.
- `sanctioning_body` is IWWF or the national federation named on the page — not
  "IWWF EMS", which is only the calendar system.
- Every lead is already wakesurf: the pipeline filtered on IWWF's own discipline
  field, so you do not need to re-confirm a wakesurf division. Multi-discipline
  events still need `categories` narrowed to the wakesurf divisions, and
  `wakesurf_only` set from the detail page.

Leads still go through section 5's dedup — an IWWF national championship may
also appear on another source.

### 3. Supplement with open search

Only after the registry pass. Open search exists to find events the registry
missed and to surface **new sources**, not as the primary method.

Useful shapes: `wakesurf competition <month> <year>`, `wakesurf championship
registration`, `<country> wakesurf чемпіонат / championnat`, plus the
local-language term in the major wake markets. Search in the languages of the
regions the registry covers, not only English.

If you find a recurring, calendar-publishing site that is not in the registry,
add it to `suggested_sources` in the report (see Emit). **Do not edit
`sources.yaml` yourself** — that file is hand-maintained by the operator.

### 4. Filter

Include an event when it has all four of: a name, a date, a location (country
plus a city or a venue), and a verifiable primary source URL. Missing any one
of those → drop it. `city` may be `null` only when the source names a venue
but no city — never fabricate a city from the venue's geography.

Exclude:
- anything not confirmed as wakesurf per the Scope section

Keep events with shaky dates — set `date_confidence` to `tentative` rather than
dropping them.

### 5. Compare against known events

First collapse duplicates within your own findings: if two sources yielded the
same competition, merge them into one record and keep the primary source as
`source_url`.

Then match each researched event against the known-events list. Two records are the
same event when they plainly refer to the same competition: same or clearly
equivalent name, same country and city, same or shifted edition dates. A date
change or a renamed edition is a match, not a new event.

- **No match** → the event goes to `new_events`, as a full record.
- **Match with differences** → add the known event's `id` (as a string) to
  `changed_events`. You do **not** emit a diff: a separate verification pass
  (different skill, different agent call) re-checks these events. Describe the
  differences you noticed in `report.comment` if they matter to the operator.
- **Match with no differences** → add the known event's `id` (as a string) to
  `verified_unchanged`. The event itself is not repeated; this list only tells
  the pipeline the event was re-verified this run so it can update its
  last-seen timestamp.

### 6. Emit

Write a single JSON object with exactly four keys:

- `new_events` — full records (empty array when nothing qualifies)
- `changed_events` — known-event `id` strings for events that changed
  (empty array when nothing qualifies)
- `verified_unchanged` — known-event `id` strings (empty array when nothing qualifies)
- `report` — an object with two keys:
  - `comment` — your overall assessment of the run: what went smoothly, which
    sources failed or went stale, gaps you noticed, anything the operator
    should know before the next run. A paragraph, not a list of every fetch.
  - `suggested_sources` — calendar-publishing sites you found that are not in
    the registry, each with `name`, `url`, and a one-line `note` on why it
    earns a place. Empty array when you have none.

The file must contain **only** that object: no prose, no commentary, no
markdown fences, no trailing text.

Field-by-field rules are in `reference/schema.json`. Read it before writing.

After writing the file, print a short summary to stdout for the cron log: counts
per array and sources that failed. That summary is for humans and is never
parsed — structured detail belongs in `report`, not here.

## Accuracy rules — hard requirements

These are not style preferences. Violating them puts wrong information in front
of riders planning travel.

- **Never invent or infer.** A date, price, venue, or URL that is not stated on
  the source is `null`. Not a guess, not a plausible reconstruction, not last
  year's value carried forward.
- **Every event needs a working `source_url`** pointing at a primary source. An
  event without one is dropped, not published with a guess. A `detail_url` from
  the IWWF prefetch file counts: the pipeline fetched it this run.
- **Do not translate `name`.** Keep the original language verbatim, including
  Cyrillic and diacritics. Put the English rendering in `name_en`, or `null` when
  the original is already English.
- **On conflicting dates**, prefer the organizer's own page, set
  `date_confidence: tentative`, and describe the conflict in `notes`.

## Level classification

Pick from the event's own framing, not its size:

| `level` | Use when |
| --- | --- |
| `world` | World championship / title event of a global body (e.g. IWWF Worlds). |
| `continental` | Continental championship (European, Pan-American, Asian). |
| `pro_tour` | A stop on a named pro or manufacturer-backed series. |
| `national` | National championship, or a stop in a national federation series. |
| `local` | Everything else: club events, regional opens, one-off contests. |

When the source does not make the level explicit, choose the most conservative
option that the evidence supports — `local` over `national`, `national` over
`pro_tour`.

## Self-check before writing

Walk each array once and confirm each of these. Fix or drop anything that fails.

For `new_events`:

- [ ] Every event is wakesurf, with an explicitly named wakesurf division if the event is multi-discipline.
- [ ] Every `source_url` is a page fetched in this run — by you, or by the pipeline into the IWWF prefetch file.
- [ ] Every `start_date` falls inside the lookahead window and is not in the past.
- [ ] Every field is either present in a source you read, or `null`.
- [ ] Dates are `YYYY-MM-DD`. Ambiguous `03/04/2026`-style dates were resolved against the page's locale, or `date_confidence` is `tentative`.
- [ ] No event matches a known event.
- [ ] No two entries are the same competition found via different sources.

For `changed_events`:

- [ ] Every id exists in the known-events file and the event genuinely differs from its stored record.
- [ ] No id appears here and in `verified_unchanged` at once.

For `verified_unchanged`:

- [ ] Every id exists in the known-events file and you re-verified that event against its source in this run.
- [ ] No id appears here and in `changed_events` at once.

Finally:

- [ ] The file parses as JSON and contains nothing but the object with `new_events`, `changed_events`, `verified_unchanged`, and `report`.
