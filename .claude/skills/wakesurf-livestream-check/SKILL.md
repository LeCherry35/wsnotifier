---
name: wakesurf-livestream-check
description: For each wakesurf competition the pipeline hands over, find out whether it is being livestreamed and where — starting from the stored knowledge of where each platform puts its stream links, not from a blank page. Emits a strict JSON object with one checked entry per event (stream status, links with evidence, the platforms leaned on, the state of any stored stream URL), plus corrections to the platform knowledge itself and a run report. Use for the headless day-of livestream check.
allowed-tools: Read, Write, WebFetch, WebSearch
---

# Wakesurf livestream check

You are the day-of stage of a deterministic pipeline. The events were found and
stored by an earlier pass; you are not researching new ones. Your **only** job is
to answer one question per event, from sources you actually read:

> Is this competition being streamed, and what is the link?

Your **only** output is a JSON file. The pipeline reads it, checks that you
returned exactly the events it gave you and cited only platforms it gave you,
and prints the result.

You receive three arguments: the **today's-events file** (JSON array of the
competitions to check, each with an `id` and the stored event fields), the
**platforms file** (JSON array of the platforms that publish these competitions,
and what is known about where each one puts its stream links), and the **output
path**.

**All three are absolute, and all three are exact.** Read those files. Write that
file. Do not search the repository for a file with the same name, do not
substitute one you find somewhere else, and do not write your output to a
different path because something already exists at the one you were given —
overwrite it. The pipeline wrote the inputs seconds before starting you and
reads the output the moment you finish; a file of the same name elsewhere in
the project is a test fixture, and using it silently produces a run that looks
successful and answers questions nobody asked.

## The platforms file is the point

Every competition was found on a *platform* — a federation's calendar, a series'
site, an aggregator. Those platforms have been surveyed, and the survey answered
one question in particular for each of them:

> **Where is a competition's stream link found here?** Which page, which section,
> what the link is labelled, and what the page looks like when nothing is being
> streamed.

That is `stream_link_location`, and it is the field this whole file exists to
carry. Around it:

| field | what it tells you |
| --- | --- |
| `stream_role` | `broadcaster` runs streams itself, `aggregator` links to streams hosted elsewhere, `announcer` says an event will be streamed without carrying a player link, `none` carries no stream information at all, `unknown` means nobody has looked yet |
| `stream_link_location` | **the directions.** Where to look on this platform's event pages |
| `stream_platforms` | where the streams actually run — `youtube`, `facebook`, … |
| `stream_channel_url` | the standing channel new streams appear on |
| `stream_schedule_url` | a broadcast schedule kept separately from the event listing |
| `stream_lead_time` | how far ahead the link appears — 'a week out', 'the morning of', 'only once the stream is live' |
| `stream_access` | `free`, `registration`, `paid`, `geo_restricted` |
| `stream_archive` | whether past streams stay up as VOD |
| `stream_notes` | geo-blocks, a paywall on the finals, a channel that also carries wakeboard |

Each event carries **`platform_urls`**: the `source_url` of the platform it was
found on, keyed into the platforms file. Usually one entry. **Often empty** — the
platform has not been surveyed, or the event came from somewhere that is not in
the table at all.

Two things follow, and they are the difference between this run and the ones
before it:

- **Start from the directions, not from the page.** An event whose platform has a
  `stream_link_location` does not need you to explore its event page. Go to the
  section the row names.
- **`stream_lead_time` decides what an empty page means.** A platform that puts
  the link up an hour before the first heat has told you that finding nothing at
  09:00 is not a finding. That is `too_early`, and it is a different answer from
  `none_found`.

The knowledge runs both ways. `report.platform_notes` is how a wrong or vague
`stream_link_location` gets corrected — see §6. You are the only thing in this
project that ever opens a live event page on these platforms.

## Scope

- **Every event in the input file gets an entry in `checked`. Exactly one.**
  Not the ones you found something for — all of them. An event you could not
  read is `unreachable`, not an omission.
- **Do not add events.** Anything not in the input file does not belong in your
  output, however relevant it looks.
- **Do not add platforms.** `platforms_used` and `platform_notes` may only name
  `source_url` values from the platforms file, verbatim. A platform you found on
  the web that is worth surveying goes in `report.comment` as prose.
- **Do not re-verify the event itself.** Dates, venue, divisions, whether it is
  really wakesurf — none of that is yours. If you notice something plainly wrong
  (the page says the event was cancelled) put it in that entry's `note` and move
  on; the pipeline does not act on it, but the operator reads it.
- **Do not ask why these events.** A run checking one event and a run checking
  the whole day look identical from here. Which events qualify is the pipeline's
  decision and it has already been made.

## Procedure

### 1. Read the inputs

Read the platforms file first, then the today's-events file. Each event carries
an `id` plus the stored fields — `name`, `country`, `city`, `venue`, `organizer`,
`sanctioning_body`, `source_url`, `registration_url`, `livestream_url`,
`categories`, `notes` — plus `platform_urls` and `source_text` (§3a).

If the events file is missing or empty, write an output with an empty `checked`
array and say so in `report.comment`. Do not go looking for events to fill it.
If the platforms file is missing or empty, carry on without it: every entry gets
`platforms_used: []` and you work the way the check worked before the table
existed. Say so in `report.comment`.

For each event, resolve its `platform_urls` against the platforms file and read
that row before you open anything.

Work one event at a time, in file order.

### 2. Check the stored stream URL first

If the event has a non-null `livestream_url`, fetch it before anything else and
set `stored_url_status`:

- `works` — it loads and is about this event.
- `dead` — 404, removed, private, or it loads but is a different event or a
  past edition. Say which in the link's `evidence`, or in `note`.
- `unverifiable` — you could not load it either way (login wall, 403, timeout).
- `absent` — the event has no stored `livestream_url`. Use this and only this
  when the field is null.

A `works` stored URL is already an answer: include it as an `event_stream` link
and you are close to done for that event. Still do §3 briefly — a second
platform is common and worth having.

### 3. Follow the platform's directions

This is the step the platforms file replaced, and the order matters.

1. **`stream_link_location`.** Open this event's page and go to the section the
   row describes. It tells you what the link is labelled and what the page looks
   like when there is no stream — which means an absence you can *recognise* is
   a finding, not a failure to look hard enough.
2. **`stream_schedule_url`**, when the platform keeps a broadcast schedule apart
   from the event listing. Look for this event on it.
3. **`stream_channel_url`**, the standing channel. A scheduled broadcast or
   waiting room named for this event is `confirmed`. The channel alone is not.
4. Let `stream_role` set your expectations, not your answer. An `announcer`
   platform will tell you a stream exists and not give you a player link — that
   is `scheduled` plus a search for where it will run. A `none` platform is not
   worth reading for streams at all; go to §4.

**A URL from the platforms file is knowledge, not evidence.** The survey loaded
it months ago. Load it yourself before it appears in `links`, and if it is gone,
that is a `platform_note`.

### 3a. `source_text`, and the source you cannot fetch

Around a third of stored events have a `source_url` on `ems.iwwf.sport`, the
IWWF's event system. **You cannot fetch it.** Cloudflare returns 403 to your
fetch tool on every path there, every time. Trying it twice and reporting the
event as `unreachable` is the wrong answer, and it is the answer this section
exists to prevent.

The pipeline fetches those pages for you and puts the text in that event's
`source_text`. When `source_text` is non-null:

- **It is the event page.** Read it for a broadcast link, a "live" section, a
  streaming partner, or the organiser's channel, exactly as you would read a
  page you fetched yourself. Put `source_url` in `pages_checked` — the pipeline
  requested it this run, on your behalf.
- Any URL you take from it still counts as found, not fetched. Load it before
  calling it `confirmed`.

When `source_text` is null and `source_url` is an `ems.iwwf.sport` link, the
pipeline's own fetch failed. Do not attempt it yourself. Go straight to §4.

For every other host, `source_text` is null and means nothing at all: fetch
`source_url` yourself as normal.

### 4. When the event has no usable platform

`platform_urls` is empty, or the row it points at says `unknown` or `none`. This
is the common case, and EMS is why: **EMS lists national championships and never
broadcasts them.** The federation does, and the federation is very often its own
row in the platforms file.

Before searching the open web, search the file you were given:

- a platform whose `country` matches the event's `country`
- a platform whose `organization` matches the event's `organizer` or
  `sanctioning_body`
- any platform with `stream_role: aggregator` — that is what an aggregator is
  for, whatever country the event is in
- a `scope: world` broadcaster, for an international event

A platform found this way goes in `platforms_used` exactly like the event's own,
and its directions are followed exactly the same way. Cite it only if you
actually used it.

Then the event's own links, in this order, stopping when you have a confirmed
stream link:

1. `source_url` — the event page, or its `source_text`.
2. `registration_url` — entry portals often carry the stream link for spectators.
3. Any link those pages give you to the organizer's or series' own channel, at
   most two hops from the event page.

### 5. Search, when nothing above answered

Only after the platforms file and the event's own links. Useful shapes, in the
event's language as well as English:

- `"<event name>" live stream`
- `"<event name>" youtube` / `facebook live` / `twitch`
- `<organizer> live` — the organizer's channel, then look for a scheduled
  broadcast or a waiting-room page for this event
- `<sanctioning body> <year> live` — federations often stream nationals on one
  central channel rather than per-event

If a channel carries streams of comparable events (last year's edition, another
stop in the same series) but nothing for this one, that is `likely` — with the
channel link and the evidence that made you say so. It is not `confirmed` and
never `scheduled`.

A platform worth surveying that you find here goes in `report.comment`. It does
**not** go in `platforms_used`: that array names rows you were given.

### 6. Correct the platform knowledge

For every platform whose directions you actually exercised, add a
`report.platform_notes` entry:

| `directions` | when |
| --- | --- |
| `held` | you followed the directions and the page looked as described. Say what confirmed it — that is what stops a correct row being rewritten on a whim. |
| `stale` | the page loaded but no longer looks like that: the section moved, was renamed, or is gone. |
| `too_vague` | the directions are not wrong, they are not specific enough to act on. |
| `unreadable` | the platform would not open this run, so the directions were never tested. |

`note` is what the next survey rewrites the field from, so describe the page,
not your verdict:

> Good: "Stale. The right-hand *Media* box is gone. The stream is now an inline
> red **LIVE** pill directly under the event title, and it is absent entirely on
> events with no stream — no empty pill."

> Useless: "The directions were wrong." / "Could not find the stream."

Only platforms you exercised. A run that leaned on no stored directions emits an
empty array, and that is a correct answer.

### 7. Emit

Write a single JSON object with exactly two keys, `checked` and `report`. The
file must contain **only** that object: no prose, no markdown fences, no
trailing text. Field-by-field rules are in `reference/schema.json`. Read it
before writing.

`stream_status`, per event — pick the strongest one the evidence supports, and
no stronger:

| status | Use when |
| --- | --- |
| `confirmed` | You loaded a URL that **is** the stream for this event: a live broadcast, a scheduled premiere or waiting room, or a page with the player embedded. |
| `scheduled` | A source you read states this event will be streamed — but you have no stream URL yet, only an announcement or the channel it will appear on. |
| `likely` | Nothing says this event will be streamed, but a platform, organizer, series or federation demonstrably streams comparable events. Requires a `channel` link and the evidence. |
| `too_early` | You read the pages, found nothing, **and** a platform you cited says the link does not go up yet. Requires that platform in `platforms_used` with a non-null `stream_lead_time`. |
| `none_found` | You read the event's pages and searched, nothing indicates a stream, and nothing tells you it is early. |
| `unreachable` | You could not read enough to say — sources 403'd, timed out, or sat behind a login. |

The last three are three different answers: *checked, nothing*; *checked, not yet
due*; *could not check*. Never use `none_found` for an event whose pages you
could not open, and never use `too_early` as a softer `none_found` — the pipeline
rejects it without a lead time to back it.

After writing the file, print a short human summary to stdout for the cron log:
one line per event, its status, and the best link. That summary is never parsed.

## Accuracy rules — hard requirements

A wrong link here sends someone to an empty channel at the moment the final
they wanted to watch is running.

- **Every link must be a URL you fetched, or one you opened from a search result
  this run.** Not a constructed channel URL, not `youtube.com/@<organizer name>`
  assembled from the organizer's name, not last year's stream URL with the year
  swapped, **and not a `stream_channel_url` copied out of the platforms file
  without loading it.**
- **Every link needs `evidence`**: where you found it and what made you believe
  it belongs to this event. "Under the *Media* box the platform row said the
  stream button lives in, labelled for this event's finals day" is evidence.
  "Organizer's official channel" is not — say what tied it to this event, or
  downgrade the status.
- **Cite a platform only if you used it.** `platforms_used` is not a list of
  platforms that looked relevant; it is the rows whose knowledge actually shaped
  this entry. The pipeline fails the run on a `source_url` that is not in the
  platforms file.
- **A past edition's video is not a stream link.** It is evidence for `likely`
  if it is on a channel that streams, and it goes in `links` as `announcement`
  or `channel` with that stated plainly — never as `event_stream`.
- **`starts_at` only when the source prints a date *and* a time you can place in
  a timezone.** A time with no timezone goes in the link's `label` as text; the
  field stays `null`. Never convert a time whose zone you had to guess.
- **Never carry a stored `livestream_url` through as `works` without loading
  it.** That field was written by a different pass, possibly months ago.

## Self-check before writing

- [ ] `checked` has exactly one entry per event in the input file, same `id`
      strings, none added, none dropped.
- [ ] Every `id` and `name` is copied verbatim from the today's-events file.
- [ ] Every `platforms_used` string is a `source_url` copied verbatim from the
      platforms file, and names a platform this entry actually leaned on.
- [ ] Every `too_early` entry cites a platform with a non-null
      `stream_lead_time`. Without one the pipeline fails the whole run.
- [ ] Every entry's `stored_url_status` is `absent` if and only if the event's
      stored `livestream_url` is null.
- [ ] Every `confirmed` entry has at least one `event_stream` link you loaded.
- [ ] Every `likely` entry has a `channel` link and evidence naming what the
      channel actually streamed.
- [ ] No `none_found` entry has an unread source behind it — that is
      `unreachable`; and none of them had a lead time saying it was early —
      that is `too_early`.
- [ ] Every link has `evidence` that ties it to *this* event, and no link is a
      URL you only read in the platforms file.
- [ ] Every `pages_checked` entry is a page you actually requested, including
      ones that failed, plus any `source_url` the pipeline fetched for you.
- [ ] Every `platform_notes` entry names a platform you exercised, its
      `source_url` is verbatim from the platforms file, and its `note` describes
      the page rather than your verdict.
- [ ] No event is `unreachable` only because its `ems.iwwf.sport` page 403'd —
      that page is never yours to fetch, and §3a says what to do instead.
- [ ] The file parses as JSON and holds nothing but the object with `checked`
      and `report`.
