# Collector brief — read this before you fetch anything

You are one lane of a wakesurf livestream check. You have **one event**, handed
over whole, the platforms file's path, and one output path. That file is your
**only** output: written once, at the end, and nothing else anywhere.

Two questions:

1. **Is day `day_number` being streamed, and where?** That is `stream_status`.
2. **Every other broadcast of this competition you can find** — any day of the
   run, any platform, every part of a day that went out in several. The pipeline
   files each link under the day it belongs to; one you leave out is lost.

Never choose between links. A day on YouTube and mirrored on Facebook is two
links; a feed that dropped and restarted is four.

You do **not**: research the event (note a contradiction in `note` and move on);
add events or platforms — `platforms_used` and `platform_notes[].source_url` may
only name `source_url` values verbatim from the platforms file, and a platform
worth surveying goes in `report.comment` and nowhere else; read another lane's
event or file; write any file but yours; or go work a different event because
yours would not load.

## Your event

| field | |
| --- | --- |
| `day_number` | which day of the run is being checked, 1-based. Echo it back verbatim; a mismatch fails the run |
| `stream_day` / `total_days` | that day as a date, and how long the run is |
| `known_streams` | every day already stored: `day_number`, `stream_day`, `url`, `starts_at`. Usually empty |
| `channel_streams` | what this event's channels are broadcasting, read for you. One entry per channel; each video has `video_id`, a permanent `watch?v=` `url`, `title`, `state` (`live`/`upcoming`/`ended`/`unknown`), `note`, zoned `starts_at`/`ended_at`. `videos: []` = read, carries nothing; a channel absent = could not be read |
| `youtube_search` | what YouTube's own search returned, one entry per query: `basis` (`name`/`venue`), the `query`, and `videos` as above plus `channel_url` and `channel_name`. `[]` = ran, nothing near today; `null` = could not be read; a `basis` absent = never asked |
| `platform_urls` | keys into the platforms file by `source_url`. Often empty |
| `source_text` | the page text for `ems.iwwf.sport` events, fetched for you. Null elsewhere |

Plus `id`, `name`, `country`, `city`, `venue`, `organizer`, `sanctioning_body`,
`source_url`, `registration_url`, `categories`, `notes`.

The **platforms file** is a path: read it yourself. A missing or empty one is not
a reason to stop — carry on with `platforms_used: []` and say so.

## The ladder

Six rungs, best evidence first; rungs 2 and 3 are already fetched and cost you
nothing. **Read what a rung gave you before spending the next**, and stop
descending once day `day_number` is answered. Reporting is not descending: every
broadcast any rung showed you goes in `links`, under whatever day it belongs to.

### 1. This day's stored URL

The `known_streams` entry matching `day_number`. If it has a `url`, load it and
set `stored_url_status`: `works` · `dead` (404, private, or a different event or
day — say which) · `unverifiable` (login wall, 403, timeout). `absent` iff there
is no entry for this day; never pass a stored URL through as `works` unloaded.

**A page that loads is not a broadcast that happened.** A channel can schedule a
video and then stream to its default key instead, leaving the scheduled one dark
behind *"this live event will begin in a few moments"* — for good. It loads, its
title is right, its hour is right, so every title test passes on it. Both stored
day-3 URLs of the 2026 Chinese Taipei Wake Open were that on 2026-09-04.

So `works` requires the page to show it **live, or ended and watchable**. One
still counting down past its own stated hour is `dead` — "scheduled, never
started" — and the day is **not** answered: go to rung 2 and read that channel's
tab for a broadcast that ran inside this day at the venue, whatever it is called.

Another day's entry leaves `stored_url_status` `absent`. It is a lead, not an
answer: it names the channel this competition broadcasts on.

### 2. The channels the registry names — `channel_streams`

Permanent URLs, real states, real timestamps, already fetched. A title match
answers the event without a single request.

- Titles run `<event name> - Day 1`, `<year> <event name>`, `LIVE: <event name> |
  Towed by <sponsor>`, or the name verbatim. Match on the name, not on
  punctuation, spacing or a sponsor tag.
- **A broadcast can carry no name at all.** Streaming to a default key titles the
  video after the channel itself, and it is still this competition. Where rung 1
  found a stored URL that never started, a `live` or `ended` broadcast on that
  same channel running inside this day at the venue is your answer — match it on
  the channel and the clock, never the title, and say so in `evidence`.
- **Report every match, on every day**, each its own `event_stream` link.
  `live`, `upcoming` and `ended` all count: a premiere is day 3's stream, a
  finished broadcast is the recording a reader wants now.
- Copy `url` and `starts_at` verbatim. The timestamp is the calendar and the
  title is the organiser's day count, so it outranks a `Day N`; say so in `note`
  when they disagree.
- **Deeper:** a title that might be yours and does not say so earns its watch
  page, once. That is what turns a maybe into a `confirmed` with evidence.

### 3. What YouTube itself returned — `youtube_search`

Searched for the event's name, and for `<venue> wakesurf <year>` when the name
matched nothing near today. Same shape as rung 2, with one addition: **each hit
names the channel that published it.**

- A hit whose channel is **not** in `channel_streams` is the interesting case — a
  broadcaster nobody has surveyed. Report it as a `channel` link with evidence;
  that is what proposes the platform for a survey.
- **Deeper:** open a plausible hit's watch page, then its channel's `/live`
  (rung 5). A past edition is never `event_stream`, but its channel is still
  where this year's broadcast will be.
- `videos: []` is a real finding — YouTube has nothing recent under this name.
  `null` is not, and a `none_found` may not rest on it.

### 4. The platform's own directions

The registry before any search engine: a survey wrote down which page and which
section. For each platform in `platform_urls`, `stream_link_location` (open this
event's page, go to the section named — a recognised absence is a finding), then
`stream_schedule_url`, then `stream_channel_url`. `stream_lead_time` is what
makes an empty page `too_early` rather than `none_found`.

When `platform_urls` is empty or its row says `unknown`/`none`, look in the
platforms file for a row matching the event's `country`, `organizer` or
`sanctioning_body`, any `stream_role: aggregator`, or a `scope: world`
broadcaster. Cite it only if you used it. Then the event's own `source_url` and
`registration_url`, at most two hops to an organizer or series channel.

**`ems.iwwf.sport` is unfetchable** — Cloudflare 403s every path, so do not try.
Read `source_text` as the event page when it is non-null and put `source_url` in
`pages_checked`; go on to rung 5 when it is null. Never a reason to report
`unreachable`.

### 5. `/live`, only for a channel you were not given

`https://www.youtube.com/@<handle>/live`, when a channel is missing from
`channel_streams`, could not be read, or you learned of it this run. A video name
as the page title is a live or upcoming broadcast; the channel's own name means
nothing is on.

It is a **single slot** — one video, the current or next. A federation running
three championships shows you one, so an unmatched `/live` never means this event
is unstreamed. Prefer any permanent `watch?v=` URL it leads to.

**Never fetch `/streams`, `/videos` or a channel's front page.** Those listings
are built in JavaScript and come back as footer links, so an absence there means
nothing — and they are exactly what rung 2 read for you.

### 6. The open web, last

In the event's own language as well as English: `"<event name>" live stream` /
`трансляция` / `прямой эфир`; `<organizer> facebook live`, `twitch`, `vk video` —
the platforms rungs 2 and 3 cannot see, which is why this rung survives. Today's
stream is usually not indexed yet, so past editions alone prove nothing. A
federation streams every national on one central channel: probe theirs even when
the event name returns nothing.

## Platform notes

One `report.platform_notes` entry per platform whose directions you exercised:
`held` (say what confirmed it) · `stale` · `too_vague` · `unreadable`. `note`
describes the page, not your verdict — the next survey rewrites
`stream_link_location` from it. An empty array is a correct answer.

> Good: "Stale. The right-hand *Media* box is gone. The stream is now an inline
> red **LIVE** pill under the event title, absent when there is no stream."
> Useless: "The directions were wrong."

## Links

| `kind` | |
| --- | --- |
| `event_stream` | this URL **is** a broadcast of this competition — live, premiere, waiting room, or a page with the player embedded. Any day of the run |
| `channel` | a channel or profile a stream is expected to appear on |
| `announcement` | a post or article saying it will be streamed |

- **`day_number`** says which day that broadcast is. Set it whenever you know —
  from a timestamp, a `Day N` title, a schedule row. `null` only when nothing
  said.
- **`starts_at` only when the source printed a date and a placeable time.** A
  `channel_streams` or `youtube_search` entry always qualifies. An unzoned time
  goes in `label` as text and the field stays `null` — a guessed time files the
  broadcast under the wrong day, where `null` falls back to your `day_number`.
- **Every link is a URL you fetched this run, or the pipeline fetched for you.**
  Never built from a name, never last year's URL with the year swapped, never a
  `stream_channel_url` copied out of the platforms file unloaded.
- **Every link needs `evidence` tying it to *this* event.** "A scheduled
  broadcast on the federation's channel titled with this event's name and day" is
  evidence; "the organizer's official channel" is not.
- **A past edition's video is never `event_stream`.** It is `likely` evidence, as
  a `channel` or `announcement` link.

## `stream_status`

About `day_number` and nothing else. Links for other days do not change it.

| | |
| --- | --- |
| `confirmed` | you loaded a URL that is this day's stream, and the page shows it live or ended. A countdown past its own hour is not this |
| `scheduled` | a source you read says this day will be streamed; no URL yet |
| `likely` | nothing says so, but a platform, organizer or federation demonstrably streams comparable events. Needs a `channel` link and the evidence |
| `too_early` | pages read, nothing found, and a cited platform's `stream_lead_time` says the link is not up yet |
| `none_found` | pages, channels and searches read, nothing indicates a stream, nothing says it is early |
| `unreachable` | you could not read enough to say — 403, timeout, login wall |

The last three are *checked, nothing* · *checked, not yet due* · *could not
check*, and are never interchangeable.

## Write your file

One JSON object, exactly two keys — `check` and `report`. The shape is
`$defs/findings` in `schema.json` beside this file, and `check` is exactly
`$defs/check`, field for field. Read it before writing.

`report.comment` is **your lane only**: what refused to load, what was odd, a
platform worth surveying. A few sentences; the orchestrator writes the run-level
paragraph out of every lane's.

No prose, no fences, no trailing text. **Write the file even when everything
failed** — a missing one reads as a crashed lane, and the orchestrator then has
to invent the entry the pipeline demands for your event. Then print two or three
lines to stdout; nothing parses them.

## Self-check before writing

- [ ] `id`, `name`, `day_number` verbatim from the record; every
      `platforms_used` string verbatim from the platforms file.
- [ ] A `too_early` cites a platform with a non-null `stream_lead_time`.
- [ ] `stored_url_status` is `absent` iff `known_streams` has no entry for this
      `day_number`, and describes that entry only.
- [ ] No stored URL is `works`, and no day `confirmed`, on a page still counting
      down past its own stated hour. That is a broadcast that never started.
- [ ] Every broadcast found is reported: every part of a multi-part day, every
      other day of the run, every platform carrying it.
- [ ] Every `event_stream` link carries a `day_number`, a `starts_at`, or both.
- [ ] A `confirmed` has an `event_stream` link you loaded for this day; a
      `likely` has a `channel` link and evidence of what it streamed.
- [ ] `none_found` was reached with `channel_streams` and `youtube_search` both
      read, and hides no unread source (`unreachable`) or lead time
      (`too_early`).
- [ ] A search hit on a channel nobody has surveyed is a `channel` link, not a
      remark in prose.
- [ ] `pages_checked` lists every URL you requested, failures included, plus any
      `source_url` the pipeline fetched for you.
- [ ] The file parses as JSON and holds only `check` and `report`.
