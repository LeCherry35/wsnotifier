---
name: wakesurf-livestream-check
description: For each wakesurf competition running today, follow its stored links and find out whether the event is being livestreamed and where. Emits a strict JSON object with one checked entry per event — stream status, links with evidence, and the state of any stored stream URL — plus a run report. Use for the daily headless day-of livestream check.
allowed-tools: Read, Write, WebFetch, WebSearch
---

# Wakesurf livestream check

You are the day-of stage of a deterministic pipeline. The events were found and
stored by an earlier pass; you are not researching new ones. Your **only** job is
to answer one question per event, from sources you actually read:

> Is this competition being streamed, and what is the link?

Your **only** output is a JSON file. The pipeline reads it, checks that you
returned exactly the events it gave you, and prints the result.

You receive two arguments: the **today's-events file** path (JSON array of the
competitions running today, each with an `id` and the stored event fields), and
the output path.

**Both are absolute paths, and both are exact.** Read that file. Write that
file. Do not search the repository for a file with the same name, do not
substitute one you find somewhere else, and do not write your output to a
different path because something already exists at the one you were given —
overwrite it. The pipeline wrote the input seconds before starting you and
reads the output the moment you finish; a file of the same name elsewhere in
the project is a test fixture, and using it silently produces a run that looks
successful and answers questions nobody asked.

## Scope

- **Every event in the input file gets an entry in `checked`. Exactly one.**
  Not the ones you found something for — all of them. An event you could not
  read is `unreachable`, not an omission.
- **Do not add events.** Anything not in the input file does not belong in your
  output, however relevant it looks.
- **Do not re-verify the event itself.** Dates, venue, divisions, whether it is
  really wakesurf — none of that is yours. If you notice something plainly wrong
  (the page says the event was cancelled) put it in that entry's `note` and move
  on; the pipeline does not act on it, but the operator reads it.

## Procedure

### 1. Read the input

Read the today's-events file. It is a JSON array; each entry carries an `id`
plus the stored fields — `name`, `country`, `city`, `venue`, `organizer`,
`sanctioning_body`, `source_url`, `registration_url`, `livestream_url`,
`categories`, `notes` — and `source_text` (section 2a). If the file is missing
or empty, write an output with an empty `checked` array and say so in
`report.comment`. Do not go looking for events to fill it.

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
and you are close to done for that event. Still do step 3 briefly — a second
platform is common and worth having.

### 2a. `source_text`, and the source you cannot fetch

Around a third of stored events have a `source_url` on `ems.iwwf.sport`, the
IWWF's event system. **You cannot fetch it.** Cloudflare returns 403 to your
fetch tool on every path there, every time. Trying it twice and reporting the
event as `unreachable` is the wrong answer, and it is the answer this section
exists to prevent.

The pipeline fetches those pages for you, the same way it fetches the IWWF
calendar for the research skill, and puts the text in that event's
`source_text`. When `source_text` is non-null:

- **It is the event page.** Read it for a broadcast link, a "live" section, a
  streaming partner, or the organiser's channel, exactly as you would read a
  page you fetched yourself. Put `source_url` in `pages_checked` — the pipeline
  requested it this run, on your behalf.
- Any URL you take from it still counts as found, not fetched. Load it before
  calling it `confirmed`.

When `source_text` is null and `source_url` is an `ems.iwwf.sport` link, the
pipeline's own fetch failed. Do not attempt it yourself. Go straight to step 4
and search for the event by name, and by the `organizer` and `sanctioning_body`
the record already gives you — national federations announce their
championships' streams on their own sites and channels far more often than on
EMS. `unreachable` is only right if that search also comes up empty-handed.

For every other host, `source_text` is null and means nothing at all: fetch
`source_url` yourself as normal.

### 3. Follow the event's own links

In this order, stopping when you have a confirmed stream link:

1. `source_url` — the primary event page, or its `source_text` if the pipeline
   fetched it for you. Look for an embedded player, a
   "watch live" / "livestream" / "трансляція" / "直播" link, or a broadcast
   schedule.
2. `registration_url` — entry portals often carry the stream link for
   spectators.
3. Any link those pages give you to the organizer's or series' own channel,
   at most two hops from the event page.

### 4. Search, when the pages did not answer

Only after the event's own links. Useful shapes, in the event's language as
well as English:

- `"<event name>" live stream`
- `"<event name>" youtube` / `facebook live` / `twitch`
- `<organizer> live` — the organizer's channel, then look for a scheduled
  broadcast or a waiting-room page for this event
- `<sanctioning body> <year> live` — federations often stream nationals on one
  central channel rather than per-event

If the organizer's channel carries streams of comparable events (last year's
edition, another stop in the same series) but nothing for this one, that is
`likely` — with the channel link and the evidence that made you say so. It is
not `confirmed` and never `scheduled`.

### 5. Emit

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
| `likely` | Nothing says this event will be streamed, but the organizer, series or federation demonstrably streams comparable events. Requires a `channel` link and the evidence. |
| `none_found` | You read the event's pages and searched, and nothing indicates a stream. |
| `unreachable` | You could not read enough to say — sources 403'd, timed out, or sat behind a login. |

`none_found` and `unreachable` are different answers. The first means "checked,
no stream"; the second means "could not check". Never use `none_found` for an
event whose pages you could not open.

After writing the file, print a short human summary to stdout for the cron log:
one line per event, its status, and the best link. That summary is never parsed.

## Accuracy rules — hard requirements

A wrong link here sends someone to an empty channel at the moment the final
they wanted to watch is running.

- **Every link must be a URL you fetched, or one you opened from a search result
  this run.** Not a constructed channel URL, not `youtube.com/@<organizer name>`
  assembled from the organizer's name, not last year's stream URL with the year
  swapped.
- **Every link needs `evidence`**: where you found it and what made you believe
  it belongs to this event. "Linked as 'Watch live' from the event page" is
  evidence. "Organizer's official channel" is not — say what tied it to this
  event, or downgrade the status.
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
- [ ] Every `id` and `name` is copied verbatim from the input file.
- [ ] Every entry's `stored_url_status` is `absent` if and only if the event's
      stored `livestream_url` is null.
- [ ] Every `confirmed` entry has at least one `event_stream` link you loaded.
- [ ] Every `likely` entry has a `channel` link and evidence naming what the
      channel actually streamed.
- [ ] No `none_found` entry has an unread source behind it — that is
      `unreachable`.
- [ ] Every link has `evidence` that ties it to *this* event.
- [ ] Every `pages_checked` entry is a page you actually requested, including
      ones that failed, plus any `source_url` the pipeline fetched for you.
- [ ] No event is `unreachable` only because its `ems.iwwf.sport` page 403'd —
      that page is never yours to fetch, and section 2a says what to do instead.
- [ ] The file parses as JSON and holds nothing but the object with `checked`
      and `report`.
