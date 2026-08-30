---
name: wakesurf-livestream-check
description: For each wakesurf competition the pipeline hands over, find out whether it is being livestreamed and where — using the stored platform knowledge plus a direct search of the organizer's and broadcaster's video channels. Emits a strict JSON object with one checked entry per event (stream status, links with evidence, the platforms leaned on, the state of any stored stream URL), plus corrections to the platform knowledge itself and a run report. Use for the headless day-of livestream check.
allowed-tools: Read, Write, WebFetch, WebSearch
---

# Wakesurf livestream check

Day-of stage of a deterministic pipeline. The events are already found and
stored; you are not researching new ones. One question per event, answered from
sources you actually read:

> Is this competition being streamed **today**, and what is the link?

**Today, not in general.** A competition can run three days, and each day is its
own broadcast: a different video, at a different hour, sometimes on a different
channel. Each event you are handed carries the `day_number` it is being checked
for, and your answer is stored against that day. Day 2's post links whatever you
file under day 2.

You get three absolute paths as arguments: the **today's-events file**, the
**platforms file**, and the **output path**. Read and write exactly those.
Never substitute a same-named file found elsewhere in the repo — that is a test
fixture. Overwrite the output path if something is already there.

## Where streams actually are

**Most events are streamed on YouTube, on the organizer's, federation's or
broadcaster's own channel, in a video titled with the event's name** — often
the name verbatim, sometimes with the year, the day, or "Finals" appended.
Searching YouTube for the event name is not a fallback; it is the single most
productive step in this skill, and §3 runs it for every event that is not
already confirmed. Facebook, Twitch and VK are the same idea, less often.

The platforms file tells you *whose* channel to look at and where an event page
hides its link. It is a shortcut, not a gate: a platform row that says nothing
is never a reason to stop before §3.

## Inputs

Each event: `id`, `name`, `country`, `city`, `venue`, `organizer`,
`sanctioning_body`, `source_url`, `registration_url`, `categories`, `notes`,
`platform_urls`, `source_text`, and four that say which day this is:

| field | meaning |
| --- | --- |
| `day_number` | which day of the competition today is, 1-based. Copy it into your answer verbatim; the pipeline checks it and a mismatch fails the run |
| `stream_day` | that day as a date |
| `total_days` | how many days the competition runs. `day_number` of `total_days` is the final |
| `known_streams` | every day already stored for this event: `day_number`, `stream_day`, `url`, `starts_at`. Usually empty |

**`known_streams` is not one answer, it is a list, and only the entry matching
this `day_number` is about today.** The others are the best lead you have and
the wrong answer to give: a URL stored for day 1 tells you which channel this
event broadcasts on, which is where §3a should point, and it is not day 2's
stream.

**`channel_streams`** is what the pipeline read off the YouTube channels this
event is associated with, before you started - one entry per channel, each with
the broadcasts on it. Usually the fastest answer in the whole skill, and §3
leans on it. Per video: `video_id`, `url` (a permanent `watch?v=` URL),
`title`, `state` (`live` · `upcoming` · `ended` · `unknown`), `note` (what the
channel page printed - "Streamed 6 hours ago", "Scheduled for 8/30/26, 1:00 AM"),
and `starts_at` / `ended_at`, which are YouTube's own zoned timestamps. An empty
`videos` list means the channel was read and is broadcasting nothing near today.
A channel missing from the array altogether could not be read.

`platform_urls` keys into the platforms file by `source_url`; it is often empty.
Platform row fields:

| field | meaning |
| --- | --- |
| `stream_role` | `broadcaster` streams itself · `aggregator` links to streams elsewhere · `announcer` says an event is streamed without a player link · `none` carries no stream info · `unknown` not surveyed |
| `stream_link_location` | where on this platform's event pages the link sits, and what the page looks like with no stream |
| `stream_platforms` | where streams run — `youtube`, `facebook`, … |
| `stream_channel_url` | the standing channel new streams appear on |
| `stream_schedule_url` | a broadcast schedule kept apart from the listing |
| `stream_lead_time` | how far ahead the link appears — 'a week out', 'the morning of', 'only once live' |
| `stream_access` | `free`, `registration`, `paid`, `geo_restricted` |
| `stream_archive` | whether past streams stay up as VOD |
| `stream_notes` | geo-blocks, paywalled finals, a channel that also carries wakeboard |

If the events file is missing or empty: write an empty `checked` array and say
so in `report.comment`. If the platforms file is missing or empty: carry on,
every entry gets `platforms_used: []`, say so in `report.comment`.

## Scope

- **Exactly one `checked` entry per input event** — including ones you found
  nothing for. An event you could not read is `unreachable`, not an omission.
- **Add no events and no platforms.** `platforms_used` and `platform_notes` may
  only name `source_url` values verbatim from the platforms file; the pipeline
  fails the run otherwise. A new platform worth surveying goes in
  `report.comment` as prose.
- **Do not re-verify the event.** Dates, venue, divisions are not yours. Note a
  plain contradiction (page says cancelled) in that entry's `note` and move on.

Work one event at a time, in file order.

## Procedure

### 1. This day's stored URL

Find the `known_streams` entry whose `day_number` matches this event's. If there
is one with a `url`, fetch it first and set `stored_url_status`: `works` (loads
and is this event, this day) · `dead` (404, private, or a different event, past
edition or other day — say which in `evidence` or `note`) · `unverifiable`
(login wall, 403, timeout). `absent` if and only if there is no entry for this
day. Never pass a stored URL through as `works` without loading it.

A `works` URL is an `event_stream` link and a `confirmed` status. Still spend
one search on §3; a second platform is common.

**Another day's entry never sets `stored_url_status`** — it is not this day's
URL, so this day's is `absent`. What it is good for is §3a: it names the channel
this event broadcasts on, which is the single most useful thing you can know
going in — and the pipeline has usually already read it for you into
`channel_streams`. Look there, and probe that channel's `/live` only if it is
missing. Never the stored URL itself.

### 2. Platform directions

For each platform in `platform_urls`, in this order:

1. `stream_link_location` — open this event's page and go straight to the
   section named. The row also says what an unstreamed page looks like, so a
   recognised absence is a finding.
2. `stream_schedule_url` — look for this event on it.
3. `stream_channel_url` — a scheduled broadcast or waiting room named for this
   event is `confirmed`; the bare channel is not.

`stream_role` sets expectations, not the answer: an `announcer` gives you
`scheduled` plus a hunt for where it runs; a `none` row is not worth reading.
A URL from the platforms file is knowledge, not evidence — load it yourself
before it appears in `links`, and if it is gone, that is a `platform_note`.

When `platform_urls` is empty or its row is `unknown`/`none` — the common case,
because EMS lists national championships and never broadcasts them — look in
the platforms file for a row whose `country` matches the event's, whose
`organization` matches its `organizer` or `sanctioning_body`, any
`stream_role: aggregator`, or a `scope: world` broadcaster for an international
event. Follow it the same way; cite it only if you used it.

Then the event's own links: `source_url`, then `registration_url` (entry
portals often carry the spectator link), then at most two hops to an organizer
or series channel.

**`ems.iwwf.sport` is unfetchable.** Cloudflare 403s every path, every time. Do
not try. The pipeline fetches it for you into `source_text`: when that is
non-null, read it as the event page and put `source_url` in `pages_checked`.
When it is null, go to §3. An `ems.iwwf.sport` 403 is never a reason to report
`unreachable`. For every other host `source_text` is null and means nothing —
fetch `source_url` yourself.

### 3. Search the channels

**Run this for every event not already `confirmed`, however thorough §2 felt.**

**3a. Read `channel_streams`. Do this first, and never skip it.**

The pipeline has already fetched every channel this event is associated with and
handed you its broadcasts, with permanent `watch?v=` URLs, real states and real
timestamps. This is the primary source. Match a `title` against the event's name
and you have your answer without a single fetch.

- Titles are usually `<event name> - Day 1`, `<year> <event name>`, `LIVE:
  <event name> | Towed by <sponsor>`, or the name verbatim. Match on the event
  name, not on exact punctuation, spacing or a sponsor tag.
- A match with `state` of `live` or `upcoming` is `confirmed` — a scheduled
  premiere or waiting room counts. A match that has already `ended` is still
  this day's stream if `starts_at` falls on `stream_day`: the broadcast ran and
  the recording is what a reader wants now.
- **Report the `url` verbatim.** It is permanent: it still plays when the
  broadcast is over, which is what the stored row and the channel post need.
- `starts_at` and `ended_at` come straight from YouTube and are zoned. Copy
  `starts_at` onto the link — this is one of the few places a placeable time is
  simply handed to you.
- An entry whose `videos` list is empty means that channel was read and is
  broadcasting nothing near today. That is a real finding, not a failed fetch.

**Several entries can match this event and this day, and you must report every
one of them.** A stream that drops and restarts is several videos with the same
title and consecutive start times: the CWSA North American final of 2026-08-29
went out as four, from 14:43 to 22:51 UTC. Give each its own `event_stream`
link with its own `starts_at`. Do not choose between them and do not report only
the one that is live now — the pipeline picks the first part of the day
deterministically, and it needs the rest to know when the day's coverage
actually ends.

**Read the `title` for a day number, and believe it.** A broadcast titled `Day
1` is not day 2's stream even if it is the only one on the channel. A title that
names no day is this day's, as long as its `starts_at` is this `stream_day`.

**The pipeline now checks this, and it does not fail the run.** Every
`event_stream` link you return is dated - from its `starts_at` converted into the
event's own timezone, or from an explicit `Day N` in its `label` when it carries
no time - and one that lands on another day of the run is filed under *that* day.
It still reaches the channel, as a replay under the days already run, but it does
not become today's stream and it does not become this day's stored row. Two
consequences for you:

- Returning yesterday's broadcast as this day's is no longer merely wrong, it is
  visible: the run summary prints `filed under <date>, not this day` beside your
  entry. It costs nothing and it is read.
- **Get `starts_at` right, or leave it null.** It is the first witness the
  pipeline uses, and it outranks the title - a broadcast timed on `stream_day` is
  this day's whatever its title says, which is the right answer when an organiser
  mislabels a video, and the wrong one if you attached a time you had to guess.
  `null` is always safe; a guessed time is not.

**3a-bis. Probe the channel's `/live` URL when `channel_streams` did not settle
it** — the channel could not be read, is absent, or you learned of a channel
from the event page or a `<organizer> youtube` search that the pipeline never
saw. Fetch:

    https://www.youtube.com/@<handle>/live

- **Title is a video name** → there is a live or upcoming broadcast. If it
  carries this event's name, report `/live` as the `event_stream` link with the
  title as `label` and as `evidence`, status `confirmed`.
- **Title is just the channel's own name** → no broadcast is live or scheduled
  on that channel right now.

**`/live` is a single slot, and this is its trap.** It resolves to the channel's
*current or next* broadcast — one video, whichever that happens to be. A
federation running three championships on one channel in one weekend has one
slot and three answers, so `/live` will show you a different competition than the
one you are asking about, and reading that as "this event is not streamed" is
exactly the failure this section was rewritten to stop. It happened on
2026-08-29: `/live` on the CWSA channel showed the Asian Championship while the
North American final was on air on the same channel, and the check reported
`none_found` all day. Prefer `channel_streams`. Where you must use `/live`,
prefer any permanent `watch?v=` URL you can find over the alias itself.

**Read the day out of the title, and believe it.** A broadcast titled `Day 1` is
not day 2's stream, and on a final day `Finals`, `Final Day` or the day number
are all the same claim. With `channel_streams` the title is not your only
witness — `starts_at` says which day a broadcast belongs to outright, and the
two should agree. When they do not, the title is describing the competition's
own day count and the timestamp is describing the calendar; say so in `note`.

- Title names **this** `day_number`, or names no day at all → this day's stream.
- Title names a **different** day of this event → not `event_stream`. It is a
  `channel` link at most, and the honest status is `too_early` if a platform's
  lead time explains it and `none_found` otherwise. Say which day you saw in
  `note`; an operator reading that learns the channel is right and the timing is
  not.

**Do not fetch `/streams`, `/videos` or the channel's front page** to read its
list of videos. Those tabs build their listing in JavaScript and come back to
you as an empty page of footer links — an absence there means nothing, and
reading one as "no stream" is the specific mistake this section exists to
prevent. That listing is precisely what the pipeline reads for you and hands
over as `channel_streams`; it fetches the same page without a renderer and takes
the JSON out of it. So the tab is not off limits because it is unimportant — it
is the most important page on the channel, and you already have its contents.

**3b. Search**, in the event's own language as well as English:

- `"<event name>"` on YouTube, and `"<event name>" <year>`
- `"<event name>" live stream` / `трансляция` / `прямой эфир` / equivalent
- `<organizer> facebook live`, `twitch`, `vk video` when YouTube has nothing

Search is the weaker half: a stream posted today is usually **not indexed yet**,
so a search that returns only past editions has not shown you that this event is
unstreamed. §3a is what settles that.

Federations often stream every national on one central channel, so probe the
federation's channel even when the event name returns nothing.

A channel that streams comparable events (last year's edition, another stop in
the series) but whose `/live` shows no broadcast is `likely` — with the channel
link and the evidence. Never `confirmed`, never `scheduled`.

### 4. Platform notes

For every platform whose directions you actually exercised, one
`report.platform_notes` entry: `held` (page matched — say what confirmed it),
`stale` (loaded, but the section moved, was renamed or is gone), `too_vague`
(not wrong, not specific enough to act on), `unreadable` (would not open).

`note` describes the page, not your verdict — the next survey rewrites
`stream_link_location` from it:

> Good: "Stale. The right-hand *Media* box is gone. The stream is now an inline
> red **LIVE** pill under the event title, absent entirely when there is no
> stream — no empty pill."
>
> Useless: "The directions were wrong."

Exercised platforms only; an empty array is a correct answer.

### 5. Emit

One JSON object, exactly two keys `checked` and `report`, nothing else in the
file — no prose, no fences. Field rules are in `reference/schema.json`; read it
before writing.

| `stream_status` | use when |
| --- | --- |
| `confirmed` | you loaded a URL that **is** this event's stream — live, scheduled premiere, waiting room, or a page with the player embedded |
| `scheduled` | a source you read states it will be streamed, but no stream URL exists yet |
| `likely` | nothing says so, but a platform, organizer or federation demonstrably streams comparable events. Needs a `channel` link and the evidence |
| `too_early` | pages read, nothing found, **and** a cited platform's `stream_lead_time` says the link is not up yet |
| `none_found` | pages read and channels searched, nothing indicates a stream, nothing says it is early |
| `unreachable` | you could not read enough to say — 403, timeout, login wall |

The last three mean *checked, nothing* · *checked, not yet due* · *could not
check*, and are never interchangeable.

Then print a one-line-per-event summary to stdout for the cron log. It is never
parsed.

## Hard requirements

A wrong link sends someone to an empty channel while the final they wanted runs.

- **Every link is a URL you fetched, or opened from a search result this run.**
  Never constructed from a name, never last year's URL with the year swapped,
  never a `stream_channel_url` copied out of the platforms file unloaded. A
  `channel_streams` URL counts as fetched: the pipeline loaded that channel and
  read the id off the page, which is a stronger warrant than your own fetch.
- **Every link needs `evidence` tying it to *this* event.** "The channel's
  Videos tab, a scheduled broadcast titled with this event's name and date" is
  evidence; "the organizer's official channel" is not — say what tied it, or
  downgrade the status.
- **A past edition's video is not a stream link.** It is `likely` evidence, and
  goes in `links` as `channel` or `announcement`, never `event_stream`.
- **Another day of this event is not this day's stream.** Same rule, closer to
  home and easier to get wrong: the name matches, the year matches, the channel
  is right. The day is what makes it the wrong video, and your answer is stored
  against a day.
- **`starts_at` only when the source prints a date *and* a placeable time.** An
  unzoned time goes in `label` as text; the field stays `null`. It is *this*
  day's start: a schedule listing all three days gives you one time, not three.
  A `channel_streams` entry always satisfies this — those timestamps are
  YouTube's own and carry an offset — so copy them across rather than leaving
  the field null. Each part of a multi-part day carries **its own** start.

## Self-check

- [ ] One entry per input event, `id`, `name` and `day_number` verbatim, none
      added or dropped.
- [ ] Every `platforms_used` string is verbatim from the platforms file and
      names a row this entry actually leaned on.
- [ ] Every `too_early` cites a platform with a non-null `stream_lead_time`.
- [ ] `stored_url_status` is `absent` iff `known_streams` carries no entry for
      this `day_number`, and describes that entry only — never another day's.
- [ ] No `event_stream` link is a broadcast titled for a different day of this
      event, and no `starts_at` is another day's start time. The pipeline dates
      every link and files an off-day one under the day it belongs to, naming it
      in the run summary - so this is checked, and getting it wrong is seen.
- [ ] Every `confirmed` has an `event_stream` link you loaded; every `likely`
      has a `channel` link and evidence of what it streamed.
- [ ] No `none_found` hides an unread source (`unreachable`) or a lead time
      (`too_early`), and none was reached without searching the channels in §3.
- [ ] Every entry that is not `confirmed` has read `channel_streams` for every
      channel it was given, and has a `/live` probe in `pages_checked` for every
      channel it knows about that `channel_streams` did not cover. No entry
      treats an empty `/streams` or `/videos` page it fetched itself as evidence
      of anything.
- [ ] Every `event_stream` link is a permanent URL where one was available, and
      a `/@handle/live` alias only where it was the only thing that answered.
- [ ] A day broadcast in several parts reports **every** part as its own
      `event_stream` link with its own `starts_at`, not just the one on air.
- [ ] No event is `unreachable` only because `ems.iwwf.sport` 403'd.
- [ ] `pages_checked` lists every URL requested, failures included, plus any
      `source_url` the pipeline fetched for you.
- [ ] The file parses as JSON and holds only `checked` and `report`.
