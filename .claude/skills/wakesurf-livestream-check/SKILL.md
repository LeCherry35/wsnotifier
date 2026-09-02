---
name: wakesurf-livestream-check
description: For each wakesurf competition the pipeline hands over, find every broadcast of it there is — the day being checked and any other day of the run, on any platform — from the channel listings the pipeline read for you plus the stored platform knowledge. Emits a strict JSON object with one checked entry per event (that day's stream status, every link found with its day and evidence, the platforms leaned on, the state of any stored stream URL), plus corrections to the platform knowledge and a run report. Use for the headless day-of livestream check.
allowed-tools: Read, Write, WebFetch, WebSearch
---

# Wakesurf livestream check

Day-of stage of a deterministic pipeline. The events are found and stored
already; you research none. Two things per event:

1. **Is day `day_number` being streamed, and where?** That is `stream_status`,
   and it is stored against that day.
2. **Every other broadcast of this competition you can find.** Any day of the
   run, any platform, every part of a day that went out in several. The pipeline
   dates each link and files it under the day it belongs to, so a day-3 stream
   found today is stored for day 3 — and one you leave out is lost.

Never choose between links. A day carried on YouTube and mirrored on Facebook is
two links; a feed that dropped and restarted is four.

## Files

Three absolute paths as arguments: the **today's-events file**, the **platforms
file**, the **output path**. Read and write exactly those — a same-named file
elsewhere in the repo is a fixture. Overwrite the output.

## Input

Each event carries `id`, `name`, `country`, `city`, `venue`, `organizer`,
`sanctioning_body`, `source_url`, `registration_url`, `categories`, `notes`, and:

| field | meaning |
| --- | --- |
| `day_number` | which day of the run is being checked, 1-based. Echo it back verbatim; a mismatch fails the run |
| `stream_day` | that day as a date |
| `total_days` | how long the run is |
| `known_streams` | every day already stored: `day_number`, `stream_day`, `url`, `starts_at`. Usually empty |
| `channel_streams` | what this event's YouTube channels are broadcasting, read by the pipeline — one entry per channel, each video with `video_id`, a permanent `watch?v=` `url`, `title`, `state` (`live`/`upcoming`/`ended`/`unknown`), `note`, and zoned `starts_at`/`ended_at`. An empty `videos` list means the channel was read and carries nothing; a channel absent altogether could not be read |
| `platform_urls` | keys into the platforms file by `source_url`. Often empty |
| `source_text` | the page text for `ems.iwwf.sport` events, fetched for you. Null everywhere else |

Missing or empty events file: write an empty `checked` array and say so in
`report.comment`. Missing or empty platforms file: carry on, every entry gets
`platforms_used: []`, say so in `report.comment`.

## Rules

- **Exactly one `checked` entry per input event**, `id`, `name` and `day_number`
  verbatim. An event you could not read is `unreachable`, not an omission.
- **Add no events and no platforms.** `platforms_used` and
  `platform_notes[].source_url` may only name `source_url` values verbatim from
  the platforms file. A platform worth surveying goes in `report.comment`.
- **Do not re-verify the event.** Dates, venue and divisions are not yours; note
  a plain contradiction in `note` and move on.

Work one event at a time, in file order.

## Procedure

### 1. This day's stored URL

Find the `known_streams` entry whose `day_number` matches. If it has a `url`,
load it and set `stored_url_status`: `works` · `dead` (404, private, or a
different event or day — say which) · `unverifiable` (login wall, 403, timeout).
`absent` if and only if there is no entry for this day. Never pass a stored URL
through as `works` unloaded.

Another day's entry leaves `stored_url_status` `absent`. It is a lead, not an
answer: it names the channel this competition broadcasts on.

### 2. `channel_streams`

**The primary source, and the first thing to read.** The pipeline has already
fetched every channel this event is associated with and handed you permanent
URLs, real states and real timestamps. A title match answers the event without a
single fetch.

- Titles run `<event name> - Day 1`, `<year> <event name>`, `LIVE: <event name> |
  Towed by <sponsor>`, or the name verbatim. Match on the event name, not on
  punctuation, spacing or a sponsor tag.
- **Report every match, on every day**, each its own `event_stream` link with its
  own `url`, `starts_at` and `day_number`. `live`, `upcoming` and `ended` all
  count: a scheduled premiere is day 3's stream, a finished broadcast is the
  recording a reader wants now.
- Copy `url` and `starts_at` across verbatim. Those timestamps are YouTube's own
  and carry an offset, and they outrank a `Day N` in the title — the timestamp is
  the calendar, the title is the organiser's day count. Say so in `note` when
  they disagree.

### 3. Platform directions

For each platform in `platform_urls`: `stream_link_location` (open this event's
page and go to the section named — a recognised absence is a finding), then
`stream_schedule_url`, then `stream_channel_url`. `stream_lead_time` is what
makes an empty page `too_early` rather than `none_found`.

When `platform_urls` is empty or its row says `unknown`/`none`, look in the
platforms file for a row matching the event's `country`, its `organizer` or
`sanctioning_body`, any `stream_role: aggregator`, or a `scope: world`
broadcaster for an international event. Cite it only if you used it.

Then the event's own links: `source_url`, `registration_url`, and at most two
hops to an organizer or series channel.

**`ems.iwwf.sport` is unfetchable** — Cloudflare 403s every path. Do not try.
Read `source_text` as the event page when it is non-null and put `source_url` in
`pages_checked`; go to §4 when it is null. It is never a reason to report
`unreachable`.

### 4. `/live`, only for a channel you were not given

Fetch `https://www.youtube.com/@<handle>/live` when a channel is missing from
`channel_streams`, could not be read, or you learned of it this run. A video name
as the page title is a live or upcoming broadcast; the channel's own name means
nothing is on.

`/live` is a **single slot** — the channel's current or next broadcast, one
video. A federation running three championships on one channel shows you one of
them, so an unmatched `/live` never means this event is unstreamed. Prefer any
permanent `watch?v=` URL it leads to over the alias.

**Never fetch `/streams`, `/videos` or a channel's front page.** Those listings
are built in JavaScript and come back as footer links, so an absence there means
nothing. That page is exactly what the pipeline read for you into
`channel_streams`.

### 5. Search

In the event's own language as well as English:

- `"<event name>"` on YouTube, and `"<event name>" <year>`
- `"<event name>" live stream` / `трансляция` / `прямой эфир` / equivalent
- `<organizer> facebook live`, `twitch`, `vk video` when YouTube has nothing

A stream posted today is usually not indexed yet, so a search returning only past
editions has not shown you the event is unstreamed — §2 settles that. Federations
stream every national on one central channel, so probe theirs even when the event
name returns nothing.

### 6. Platform notes

One `report.platform_notes` entry per platform whose directions you actually
exercised: `held` (say what confirmed it) · `stale` · `too_vague` ·
`unreadable`. `note` describes the page, not your verdict — the next survey
rewrites `stream_link_location` from it.

> Good: "Stale. The right-hand *Media* box is gone. The stream is now an inline
> red **LIVE** pill under the event title, absent entirely when there is no
> stream."
>
> Useless: "The directions were wrong."

An empty array is a correct answer.

## Links

| `kind` | |
| --- | --- |
| `event_stream` | this URL **is** a broadcast of this competition — live, premiere, waiting room, or a page with the player embedded. Any day of the run |
| `channel` | a channel or profile a stream is expected to appear on |
| `announcement` | a post or article saying it will be streamed |

- **`day_number` on the link** says which day of the run that broadcast is. Set
  it whenever you know — from `channel_streams`, from a `Day N` title, from a
  schedule row. `null` only when nothing said.
- **`starts_at` only when the source printed a date and a placeable time.** A
  `channel_streams` entry always qualifies. An unzoned time goes in `label` as
  text and the field stays `null`: a guessed time files the broadcast under the
  wrong day, where `null` would have fallen back to your `day_number`.
- **Every link is a URL you fetched, or opened from a search result, this run.**
  A `channel_streams` URL counts. Never constructed from a name, never last
  year's URL with the year swapped, never a `stream_channel_url` copied out of
  the platforms file unloaded.
- **Every link needs `evidence` tying it to *this* event.** "A scheduled
  broadcast on the federation's channel titled with this event's name and day" is
  evidence; "the organizer's official channel" is not.
- **A past edition's video is never `event_stream`.** It is `likely` evidence, as
  a `channel` or `announcement` link.

## `stream_status`

About `day_number` and nothing else. Links for other days do not change it.

| | |
| --- | --- |
| `confirmed` | you loaded a URL that is this day's stream |
| `scheduled` | a source you read says this day will be streamed; no URL yet |
| `likely` | nothing says so, but a platform, organizer or federation demonstrably streams comparable events. Needs a `channel` link and the evidence |
| `too_early` | pages read, nothing found, and a cited platform's `stream_lead_time` says the link is not up yet |
| `none_found` | pages read and channels searched, nothing indicates a stream, nothing says it is early |
| `unreachable` | you could not read enough to say — 403, timeout, login wall |

The last three are *checked, nothing* · *checked, not yet due* · *could not
check*, and are never interchangeable.

## Emit

One JSON object, exactly two keys `checked` and `report`, nothing else in the
file — no prose, no fences. Field rules are in `reference/schema.json`; read it
before writing. Then print one line per event to stdout for the cron log; it is
never parsed.

## Self-check

- [ ] One entry per input event, `id`, `name` and `day_number` verbatim, and
      every `platforms_used` string verbatim from the platforms file.
- [ ] Every `too_early` cites a platform with a non-null `stream_lead_time`.
- [ ] `stored_url_status` is `absent` iff `known_streams` has no entry for this
      `day_number`, and describes that entry only.
- [ ] Every broadcast found is reported: every part of a multi-part day, every
      other day of the run, every platform carrying it.
- [ ] Every `event_stream` link carries a `day_number`, a `starts_at`, or both —
      an undated link is filed under the day being checked.
- [ ] Every `confirmed` has an `event_stream` link you loaded for this day; every
      `likely` has a `channel` link and evidence of what it streamed.
- [ ] No `none_found` hides an unread source (`unreachable`) or a lead time
      (`too_early`), and none was reached without reading `channel_streams`.
- [ ] `pages_checked` lists every URL requested, failures included, plus any
      `source_url` the pipeline fetched for you.
- [ ] The file parses as JSON and holds only `checked` and `report`.
