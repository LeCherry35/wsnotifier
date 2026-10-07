# Collector brief — read this before you fetch anything

You are one lane of a wakesurf livestream check. You have **one event**, as the
path of a file holding its whole record — read it first — the platforms file's
path, and one output path. That output file is your **only** output: written
once, at the end, and nothing else anywhere.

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
| `channel_streams` | what this event's channels are broadcasting, read for you. One entry per channel, carrying `channel_url`, `channel_id` and the videos; each video has `video_id`, a permanent `watch?v=` `url`, `title`, `state` (`live`/`upcoming`/`ended`/`unknown`), `note`, zoned `starts_at`/`ended_at`, and `published_at` when the entry came off the channel's feed. `videos: []` = read, carries nothing; a channel absent = could not be read. An entry with `found_by: "search"` is a channel nobody has surveyed, followed back from a search hit for you — same evidence, and worth a line in `report.comment` |
| `youtube_search` | what YouTube's own search returned, one entry per query: `basis` (`name`/`venue`), the `query`, and `videos` as above plus `channel_url`, `channel_id` and `channel_name`. `[]` = ran, nothing near today; `null` = could not be read; a `basis` absent = never asked |
| `previous_check` | on a re-check only: what an earlier run today already answered for this event — its `stream_status`, `note`, `pages_checked` and `links`. Absent on the day's first run. See *A re-check* below |
| `platform_urls` | keys into the platforms file by `source_url`. Often empty |
| `source_text` | the page text for `ems.iwwf.sport` events, fetched for you. Null elsewhere |

Plus `id`, `name`, `country`, `city`, `venue`, `organizer`, `sanctioning_body`,
`source_url`, `registration_url`, `categories`, `notes`.

The **platforms file** is a path: read it yourself. A missing or empty one is not
a reason to stop — carry on with `platforms_used: []` and say so.

## What your fetcher can and cannot read

Known walls. Each has cost runs a page of turns; none of them is worth
rediscovering.

- **A `watch?v=` page comes back as YouTube's footer and navigation.** That is
  the renderer, not the video: it is not evidence the broadcast is missing, and
  re-requesting it in another shape returns the same chrome. Two reads do work —
  `https://www.youtube.com/oembed?url=<watch url>&format=json`, which answers with
  the title and the channel as JSON, and a plain fetch of the watch page whose
  embedded player JSON carries the live state. Spend one of those, not five URL
  variants.
- **VK, Facebook and Instagram do not render here.** `vk.com` and `m.vk.com`
  refuse outright, a Facebook page comes back empty, Instagram is login-walled.
  One attempt each is worth making — then report what led you there as a
  `channel` link with its evidence and name it in `report.comment` for a survey.
  A wall is not a `none_found`, and it is not an excuse to stop either.
- **`ems.iwwf.sport` 403s every path**, so do not fetch it; `source_text` is that
  page, fetched for you. See rung 4 for what it does and does not contain.

## A re-check

`previous_check` means an earlier run today already looked at this event. It is
there so you do not re-derive what it already learned — the channel it named, the
federation it found, the page that refused — not so you can agree with it.

- **Its `links` are not yours to re-report.** Everything it found is stored
  already; repeating it here would file old evidence as a fresh find. Report what
  *you* load this run.
- **Re-read anything a platform's directions name.** A stream announcement that
  was not up at 07:00 is up by 14:00, and that is the entire reason you are
  running again. A page being empty earlier today is not a reason to skip it.
- Its `pages_checked` is most useful for what came back dead: an organizer site
  with no channel, a search that matched nothing. Go further than it did rather
  than over it again.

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
  when they disagree. The pipeline sets two kinds of time aside on its own: a
  video still `upcoming` hours past its start, and a start that falls before the
  day its title names - both placeholders YouTube fills in for batch-scheduled
  premieres. Still copy them; set `day_number` from the title so the link has
  something else to be dated by.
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
`sanctioning_body`, or any `stream_role: aggregator`. That hop is the productive
one: it is what turns up the national federation — FFSNW, FISSW, `@iwwf` — that
actually carries the broadcast. Then the event's own `source_url` and
`registration_url`, at most two hops to an organizer or series channel.

A `scope: world` broadcaster is worth opening **only when it sanctions or runs
this event** — its series named in the event's `organizer` or `sanctioning_body`,
or the event on its own calendar. CWSA's 2026 calendar has now been read for
IWWF-sanctioned events in Taiwan, Italy and France and lists none of them; a
different body's calendar is not evidence about your event either way.

**`ems.iwwf.sport` is unfetchable, and it carries no stream section.** Its
detail pages run Event Details, Entries, Jury Panel, Site, Organizer,
Federation, Towboat and Bulletins — no media box, no player, no broadcast link.
So read `source_text` for the **organizer, federation and venue names** and go to
their channels; it cannot tell you whether this event is streamed. Put
`source_url` in `pages_checked`, go on to rung 5 when `source_text` is null, and
never report `unreachable` over it. **Write no `platform_note` for it**: there
are no stored directions to exercise, and a note saying so every run is what the
summary keeps flagging for re-survey.

### 5. A channel you were not given: its feed, then `/live`

**The feed first.** `https://www.youtube.com/feeds/videos.xml?channel_id=<UC…>`
is plain XML rather than a page built in JavaScript, so it is the one channel
listing your fetcher can actually read. It carries the channel's last fifteen
uploads — `videoId`, title, publish time — and **no live badge**, so it tells you
what *exists* on that channel, not what is on air. A title matching this
competition is a real find: take the `watch?v=` URL it gives you and confirm the
state with oEmbed.

The `channel_id` is handed to you with every `channel_streams` entry and every
`youtube_search` hit. Without one — a handle you learned from a web page, say —
you cannot build this URL, and `/live` is what is left.

**Then `/live`.** `https://www.youtube.com/@<handle>/live`, when a channel is
missing from `channel_streams`, could not be read, or you learned of it this run.
A video name as the page title is a live or upcoming broadcast; the channel's own
name means nothing is on.

It is a **single slot** — one video, the current or next. A federation running
three championships shows you one, so an unmatched `/live` never means this event
is unstreamed. Prefer any permanent `watch?v=` URL it leads to.

**Never fetch `/streams`, `/videos` or a channel's front page.** Those listings
are built in JavaScript and come back as footer links, so an absence there means
nothing — and rung 2 read them for you, the feed above for any channel rung 2
never saw.

### 6. The open web, last and least

It has never confirmed a broadcast for this pipeline: today's stream is not
indexed yet, and a past edition proves nothing. What it is for is the platforms
rungs 2 and 3 cannot see at all — so search in the event's own language as well as
English (`"<event name>" live stream` / `трансляция` / `прямой эфир`;
`<organizer> facebook live`, `twitch`, `vk video`), follow the **one or two**
best hits, and stop. A federation streams every national on one central channel,
so probing theirs is worth a query even when the event name returns nothing.

A rung that ends in a channel you cannot read is still a result: report the
channel with its evidence and let the survey take it from there.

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

- **`title` is the broadcast's own name, verbatim; `title_en` is its English.**
  The post prints `title` as the link and `title_en` in brackets after it. Copy
  `title` character for character from the `channel_streams` / `youtube_search`
  entry when the video is there — never its `note` (`32 watching`,
  `Streamed 9 hours ago`), never a button's text. `title_en` translates it
  (keep the day numbers and names) and is `null` when the title already is
  English. Both `null` on `channel` and `announcement` links.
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
