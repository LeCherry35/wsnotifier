# Commands

Every `wsnotifier` subcommand, what it reads, what it writes, and which of them
are safe to run against a live pipeline.

`wsnotifier --help` lists the same set; this file is the reasoning that does not
fit in an argparse help string. `wsnotifier/cli.py` is the source of truth —
`build_parser()` at the bottom of it defines every command and flag here.

## The three pipelines

Three chains, one database, one lot of agent plumbing. Each is one command that
runs the whole chain, and each step of each chain is also its own command, so
any stage can be run and inspected alone.

| | The chain | Writes | Schedule |
| --- | --- | --- | --- |
| **research** | export → registry → prefetch → agent → validate → ingest | `events`, `reports` | Thu + Sun 06:00 |
| **live** | live-export → agent → validate → print | `events.resource_id`, `event_streams`, `stream_watches`, `resource_leads`, `reports` | daily 07:02, then every 15 min |
| **source** | source-export → targets → agent → validate → upsert | `resources`, `reports` | hand-run |

Everything the LLM touches ends at a single JSON file; everything before and
after it is deterministic Python. That boundary is the same in all three.
`docs/pipelines.md` draws each of these chains, and the processes they run in.

There is one way into the database that is not a subcommand: the MCP server
(`docs/mcp.md`), a read-only HTTP service for any agent that speaks MCP. It can
only read — three separate layers say so, the last of them a Postgres role that
holds `SELECT` and nothing else — and it is deliberately not in the pipeline's
`--allowedTools`.

`source` is the one with no schedule, deliberately: platforms enter the table
when an operator decides they should (`docs/resources.md`). Everything the
container runs on a clock is in `docs/schedule.md`.

## Exit codes

| | |
| --- | --- |
| `0` | success, **and** the reported no-ops: `locked_out`, "nothing to post", a `live` run on a day with no events or one already swept |
| `1` | the work failed — a bad agent run, invalid output, a rolled-back ingest, a refused send |
| `2` | config error, raised before anything runs |

A failed pipeline run that reached its agent still leaves a `reports` row
saying why. A `0` from a pipeline command does not mean it did something — and
the no-ops above leave no row at all, deliberately: they cost nothing, and a row
each would bury the runs that cost money.

---

## Setup and inspection

### `migrate`

```
wsnotifier migrate [--revision head] [--config alembic.ini]
```

`alembic upgrade`. The container runs this from its entrypoint on start, so a
schema change needs nothing extra on deploy. `--config` defaults to
`PROJECT_DIR/alembic.ini`; a missing file is exit 2.

### `status`

```
wsnotifier status [--limit 5]
```

What is running now, how far it has got, and what ran before. **Read-only and
takes no lock**, so it is safe from a second terminal against a run in flight —
that is the whole point of it.

```
resource: run #4 running
  started         2026-08-25 12:10:52 +0300 (11m 54s ago)
  agent timeout   30m 00s, kills at 12:40:52 (18m 06s left)
  lock            held - a live session is running this
  known resources 4 byte(s), 11m 55s ago
  targets         54 byte(s), 11m 55s ago
  findings        1 file(s), 1m 29s ago
  output          -
```

The agent is silent until it exits — `agent.py` runs it under `--output-format
json` with `capture_output=True`, so nothing reaches the console until the
process ends. Two things fill that gap:

- **The findings directory is the progress signal.** Each collector writes its
  file when it *finishes*, so the count moves as lanes complete. An empty
  directory ten minutes in is normal. `output` stays `-` until the very end.
- **The lock says whether anything is actually there.** The report row is
  committed as `running` before the agent starts, so a run killed at the console
  leaves a row saying `running` for ever. The advisory lock is released by the
  server the moment the session dies, so the two together distinguish a live run
  from wreckage:

```
  lock            NOT held - nothing is running this. The row is stale: the run
                  died without closing it.
```

Nothing cleans a stale row up — the next run inserts its own and the old one
stays as history. `--limit N` sets how many finished runs are listed after the
live ones.

### `telegram-check`

```
wsnotifier telegram-check [--chat-id ID]
```

Proves the token, the channel and the bot's rights before anything tries to
post. A bot that was never made a channel administrator is the usual first
failure, and Telegram reports it as a bare 400 on the eventual send; this asks
the question directly and prints `can post` and `can pin` separately. Pinning in
a channel rides on **Edit Messages**, not "can pin messages" — that one is the
supergroup right. Exit 1 if the bot cannot post; a missing pin right is reported,
not fatal.

---

## The research pipeline

### `research`

```
wsnotifier research
```

The whole chain plus the advisory lock and the report row. The Thursday and
Sunday job.

1. **Lock and open the report row.** A Postgres advisory lock wraps the run; a
   slow run overlapping the next tick exits `0` with a `locked_out` report row
   rather than double-inserting. The row is committed up front — ingest needs it
   (`events.first_seen_report_id`), and committing now means a crash mid-run
   still leaves the row behind.
2. **Export known events** → `known-events.json`. **Fatal on failure:** with no
   deterministic dedup guard, this file is the only thing stopping the agent
   re-emitting every stored event as new.
3. **Build the registry** → `registry.json`. **Fatal on failure**, including an
   empty one: without lanes the run degrades to open search, which reads as a
   thin week rather than as the breakage it is.
4. **IWWF prefetch** → `iwwf-prefetch.json`. **Best-effort** — a failure is
   logged and the run continues, costing it only the IWWF leads.
5. **Agent run.** Bounded by `RUN_TIMEOUT_SECONDS`. Non-zero exit or timeout
   ends the run as `failed_agent` with nothing ingested. Exit code, duration and
   `total_cost_usd` land on the report row.
6. **Validate** `research-output.json` against the skill's `schema.json`, format
   assertions on. Every error is collected, not just the first. Invalid output
   aborts the ingest — nothing partial reaches the database.
7. **Ingest**, one transaction. `new_events` insert as given.
   **`changed_events` are applied**: each is an `id` plus only the fields that
   moved, and each named field is written onto the stored row. This is the only
   path by which a stored event is ever edited.

   Three guards on that write, none of them expressible in the schema:

   - An `id` matching no stored event is **dropped and counted** on
     `unmatched_count`, never inserted. The agent was handed those ids; one it
     cannot match is a mistake, and `new_events` is where discoveries go.
   - A timezone `zoneinfo` does not recognise is **dropped**, not written — a
     malformed claim must not delete a stored zone that was right. An explicit
     `null` still clears, because that one is a claim.
   - A correction that would leave an event with **neither city nor venue** is
     applied without that clear. The location rule should cost a stale venue,
     not the corrected date in the same record.

   A correction that actually writes something stamps `events.updated_at`. One
   that re-states values the row already holds does not: the column means "this
   row differs from what was first found", not "a run mentioned it". It is null
   on every event nothing has ever corrected, which is most of them.

   `verified_unchanged` is still counted and otherwise ignored: there is no
   column to stamp it onto.
8. **Close the report row** with `finished_at` and a final status, in a fresh
   session so it survives a rolled-back ingest.

This run **posts nothing**. `report.comment` and `report.suggested_sources`
stand in for the operator DM; you read them with a query.

### `export`

```
wsnotifier export [--output PATH]
```

Every event with `start_date >= today` (UTC) → `known-events.json`, written
atomically. **Not** filtered by the lookahead window: the window scopes discovery
only, and known events are always re-verified, otherwise a date shift beyond the
window is permanently missed.

### `registry`

```
wsnotifier registry [--output PATH]
```

The `resources` table projected into `registry.json` — the file the agent is
actually handed. One flat entry per row, highest `trust` first, carrying how to
reach the platform, how to read it, and what to expect on it.

A row makes a lane only if its `resource_type` is `calendar`, `results_portal`,
`news` or `other`, its `fetch_method` is not `manual`, and it has a URL. A
`streaming_channel` or `social_profile` row is in the table for the livestream
check; pointing an event collector at one yields a channel, not a calendar.
Where the survey verified an `ics`/`rss`/`api` feed, that `feed_url` becomes the
entry's `url` and the page stays as `source_url`.

**The nine `stream_*` columns are withheld.** An event collector handed a
platform's standing channel URL has nowhere to put it: an event carries no
stream field at all. A channel is not an event's stream, and *where this
Saturday's broadcast is* is a fact about one day — the livestream check's job,
answered on the day and stored per day.

`participants_url_notes` and `judges_url_notes` *are* carried, and the difference
is that they hold no URL to misuse: they are directions for finding an event's
entry list and judging panel on this platform, and following them lands a
collector on a page about the event in front of it. They land on
`events.participants_url` and `events.judges_url`.

A table that yields no lanes raises `RegistryError` (exit 1) telling you to
survey a platform first. Platforms enter the table through `source`, never here.

### `prefetch`

```
wsnotifier prefetch
```

`POST ems.iwwf.sport/Calendar/LoadCalendar`, filtered to the Wakesurf discipline
and the window, plus one detail page per hit → `iwwf-prefetch.json`. The agent
cannot reach this source: Cloudflare 403s it, and the page is a DataTables shell
with no events in its HTML anyway. `docs/iwwf.md`. Python does transport only —
the file hands over page *text*, not parsed fields. Deletes yesterday's file
first: stale leads have had a day to move or be cancelled.

### `agent`

```
wsnotifier agent
```

The research skill alone, no ingest and no report row. For watching the one
non-deterministic stage work. Writes `agent-manual.log`, which is overwritten
each time.

### `validate`

```
wsnotifier validate [--input PATH]
```

Schema-checks an output file and prints the three array lengths. Touches no
database.

### `ingest`

```
wsnotifier ingest [--input PATH]
```

Validates again, then inserts inside one transaction, opening its own report row
first. Validating twice is deliberate — this command is also the recovery path
for a run whose ingest failed.

---

## The livestream check

**It writes no events.** It writes three other tables. `stream_watches` is the
retry ladder's own, holding when to ask about an event again and when to give
up. `event_streams` is **the one table an agent's answer reaches directly** —
one row per broadcast, holding its URL and the hour it starts, filed under the
day of the run it belongs to. And it opens a row in `reports`, like the other
two pipelines — see *The report row* below.

Per day, because a competition that runs three days is three broadcasts; several
rows per day, because a feed that drops and restarts is several videos and a day
simulcast on two platforms is two links. The check reports **every** broadcast it
finds, days it was not asked about included, and `render.link_day` dates each from
its `starts_at`, then its own `day_number`, then a `Day N` in its title. That is
how tomorrow's premiere is stored the moment it appears on the channel, and why a
`none_found` for the day being checked no longer discards the rest.

The catalogue is still research's: a day-of check that corrected a date would be
re-verifying the event, which is explicitly not its job. `docs/skills.md`.

### `live`

```
wsnotifier live [EVENT_ID ...]
```

Export → agent → validate → print. Takes its **own** lock key: two checks would
fight over the handoff files, but this pipeline only reads, so it must not queue
behind a research run. On a day with no events it prints the empty summary and
exits without spending an agent run — which is most days.

**It waits for that lock, and it is the only job here that does.** A ladder tick
can skip its turn — the next is fifteen minutes away. The sweep runs once a day,
so standing down costs every event running today its watch, its agent call and
its stream link until tomorrow morning. It waits ten minutes, sized for the one
thing that legitimately holds the lock that long: a tick that found work and is
inside an agent call.

Waiting is safe because what it does on acquiring the lock is decided by the
day's state, not by who was holding it. A finished sweep for today — a `live`
row, `ok`, with `unmatched_count` set — means there is nothing left to spend an
agent on, and the run exits `0`. A row still `running` or `failed_*` is a day
that still wants sweeping. A targeted run skips the question entirely: asking
again after the sweep is what naming an event is for.

Never winning it at all **fails the run**. `post-today` renders the file this
one writes, so a sweep that did not run must take the chain down rather than let
yesterday's answers be published as today's.

Bare, it sweeps: every event running today. **Named, it checks exactly those
events whatever their dates** — the same shape `source [URL ...]` has, and the
answer to "nothing at 07:02, is there anything now?". A targeted run writes
`livestream-target-output.json` instead, so it cannot overwrite the day's
answers `post-today` reads.

An id that does not parse, or that matches no row, fails before the lock and
before any work. Unlike a URL handed to `source`, which is a discovery, an event
id is a claim about a row that should already exist.

There is no ingest step and no lookahead: which day it is, and which events count
as running on it, are decided by the export before the agent starts.

A sweep ends by opening a **watch** on every event it could not resolve, which is
what `live-due` then walks. A targeted run does not: it answers a question and
does not run the day.

Both runs also **propose the platforms they found broadcasts on** — one log line,
`1 platform(s) proposed for survey; 2 already described`, and a row in the queue
`leads` reads. It is the only pass that ever opens a live event page, so it is
the only thing that meets a federation's own channel; proposing costs the run
nothing and can never fail it. `docs/resources.md` § *Leads*.

### `live-due`

```
wsnotifier live-due
```

The retry ladder's tick, on the crontab every quarter hour. Re-checks whatever
watches have come due — at an event's start time when one is known, every
`STREAM_RETRY_HOURS` otherwise — and stops at `STREAM_DEADLINE_HOUR` at the
venue.

**A tick with nothing due is one indexed query, no lock and no agent call**, which is
what makes running it this often affordable. Almost every tick is that tick.

Otherwise it behaves like a targeted `live`, with one difference that matters:
its answers are **merged by event id** into `livestream-output.json` rather than
written beside it, so an event this tick did not look at keeps whatever the
morning sweep found for it. Pair it with `post-today --refresh`, which moves only
the posts whose text actually changed.

A run that fails anywhere after the agent closes no watch — the question is
still open, and this is the only thing that will ask it again.

### `live-state`

```
wsnotifier live-state [--day YYYY-MM-DD] [--dry-run]
```

Asks today's stream URLs whether they have started or ended. **No agent, no
cost** — one HTTP GET per broadcast, and on most days there are none at all.

**Every part of the day, each on its own row.** A day is not always one video: a
feed that drops and restarts is several, and the CWSA North American final of
2026-08-29 went out as four between 14:43 and 22:51 UTC. Each is its own
`event_streams` row with its own start, `live_at` and `ended_at`, so each is
probed and stamped on its own and the day is over when its last part is
(`render.phase_of_day`). It used to fold one combined answer into one row, which
also meant a day holding yesterday's link beside today's reported itself
`upcoming` and stamped nothing at all.

It reads the table, not the morning's output file, so a `--day` in the past is
answered as completely as today is.

It also runs at 07:02, between `live` and `post-today`. Without it the first post
of the day is rendered at phase `scheduled` whatever the video is doing, because
the phase comes off the stored row and nothing has probed one yet.

It picks up exactly where `live-due` stops. The ladder closes a watch the moment
a stream is found, and that is the moment the broadcast becomes worth following.
The agent cannot do this part: a waiting room three hours before the first heat
and a stream in progress look identical to it. YouTube states the difference
itself, in the JSON on the watch page (`wsnotifier/youtube.py`), and every
platform in the resources table streams on YouTube. This is the only thing that
can put 🔴 LIVE NOW on a post (`render.LIFECYCLE_HEADLINES`).

**It also notices a broadcast that never started, and finds what did.** A channel
that streams to its default key instead of binding to the scheduled video leaves
that video dark behind a "will begin in a few moments" slate for good. Past
`STREAM_MISSED_AFTER_HOURS` with no `live_at`, and only once a probe has read
the page since that deadline, the post drops the link, and this
reads the channel's tab once for whatever ran inside the day at the venue —
matched on the channel and the clock, never the title, since a default-titled
broadcast names neither the competition nor the day. Two requests, and only for a
day nothing on which went live; the row it writes is what stops it looking again
(docs/schedule.md).

What it writes is deliberately narrow: `event_streams.live_at` the first time a
broadcast is seen live, `ended_at` when it is over, and a `starts_at` only when
the row has none. **It never clears a column.** `youtube.probe` returns nothing
for a timeout, a 404 and a moved page shape alike, so a lifecycle that could run
backwards would let one failed request turn a post that says LIVE NOW into one
that says the stream is scheduled.

**And it asks iwwfed-ea.net what the competition itself is doing.** The second
half of the command, and the same bargain as the first: no agent, a few requests,
nothing that takes judgement. Where the YouTube probe reads a *broadcast's*
lifecycle, this reads the *competition's* (docs/iwwf.md § *The sister platform*).
It runs ahead of the "nothing to probe" exit below, because most events have no
broadcast at all and those are the ones whose post has nothing in it but a start
list. Five columns on `events`:

| Column | When |
|---|---|
| `iwwf_ea_code` | once, read off the EMS detail page the event was found on |
| `iwwf_ea_checked_at` | every look, whatever the answer — an event with no code is not asked again for a day |
| `iwwf_ea_riders` / `iwwf_ea_countries` | re-read while the run is on; riders withdraw |
| `iwwf_ea_results_at` | the first time the results file exists, and never cleared |

**It always exits 0.** It sits in a chain whose real job is posting, and a stream
that could not be read is a badge this quarter hour, not a reason to skip the
posts. Pair it with `post-today --refresh`, which is what turns the columns into
channel copy.

**Results published after the settle window reach nothing.** Both this and
`post-today --refresh` stop at `STREAM_SETTLE_DAYS + 1` days past the last day,
so on the default of 1 a results file appearing three days later edits no post.
The lever is `STREAM_SETTLE_DAYS`, validated up to 7; there is deliberately no
second window with its own semantics.

Rows that have ended are never fetched again. Days that are past stay in reach for
`STREAM_SETTLE_DAYS` more days, and at the end of that window this command closes
the row itself, logging `closed <event> unheard` (docs/schedule.md).

**Recovering a post stuck on LIVE NOW.** Inside the settle window a bare run
reaches it; past that, name the day of the run:

```
wsnotifier live-state --day 2026-08-30
wsnotifier post-today --day 2026-08-30 --refresh
```

The refresh is a silent edit — same message, no notification — so this is safe on
a post people have already shared.

### `stream-forget`

```
wsnotifier stream-forget EVENT_ID URL
```

Deletes one stored broadcast. The escape hatch `live`'s additive storage needs.

`streams.record_check` never deletes: a part reported yesterday and not mentioned
today is history, not a correction, for the same reason `record_broadcast` never
walks a column back. That is right for a feed that dropped and restarted, and it
means a link the agent got wrong stays in the post for the life of the event
unless somebody removes it. This is how.

One URL at a time, and no `--all` — "delete every stream this event has" is not
something to be one flag away from.

### `stream-end`

```
wsnotifier stream-end EVENT_ID URL
```

Marks one stored broadcast finished, for a stream no probe will ever close.

Not interchangeable with `stream-forget`: a link the agent got **wrong** is
deleted, a link that is merely **over** is closed. Forgetting a finished stream
takes the replay out of the post along with the LIVE NOW, and the replay is what
a reader arriving late actually wants.

`live-state` handles every stream YouTube will talk about. This is for the rest —
a channel alias, which `youtube.probe` refuses on purpose; a video since made
private; a platform this project cannot read.

It does not rewrite the post; the refresh above is the other half.

### `transcripts`

```
wsnotifier transcripts [URL ...] [--timeout SECONDS]
```

Fetches broadcasts' auto-captions into `transcripts/<video id>.txt`, one file
per broadcast. **Run it where YouTube will still answer you** — a laptop, not the
server, which is served a bot-wall instead of subtitles. `docs/deploy.md`,
*Captions come from a laptop*, has the why and the `rsync` line that carries the
files over.

With no arguments it takes every `event_streams` row that has a URL, whatever
season it is from, and asks about each once. No skip-if-present: a video YouTube
declined ASR on last year may carry it now, and re-asking costs one request for
the ones that still do not. Name URLs to fetch only those — the escape hatch for
a broadcast your database does not carry, which matters because the machine that
fetches is not the machine that reads.

Files are keyed by **video id, not `event_streams` id**, since the two databases
do not share row ids. Both sides derive it from the stored URL, so there is no
manifest to keep in step.

Exits 0 when most report `no captions` — that is the ordinary answer, below. A
URL you named that is not a YouTube video at all is a typo and exits 1.

### `timecodes`

```
wsnotifier timecodes EVENT_ID [--day N] [--url URL] [--dry-run]
                              [--post] [--chat-id ID] [--force]
```

Chapters for one broadcast, read out of its own commentary. Reads the
auto-captions, fetches the jury's start list, hands both to the
`wakesurf-timecodes` skill, validates, and replaces the broadcast's
`stream_timecodes` rows.

**The captions come from a file first, the network second.** If
`transcripts/<video id>.txt` exists it is read and the log says `read <path>`;
otherwise the command fetches, which works at a desk and not on the server. When
neither produces anything it names the file to bring. See `transcripts` above.

**Two broadcasts in three have no captions and exit 0.** YouTube declines ASR on
some long live archives and never revisits it — of the three streams this was
built against, one had a track and two did not, including one from 2024. "No
transcript" is the ordinary answer, so it is not an error.

**But it is also what a refused host looks like**, which is the trap: a bot-walled
server reports exactly the same thing for a video with a perfectly good track.
`transcript-check` below is what separates the two, and the split above is what
fixes it.

`--day` defaults to 1. A day that dropped and restarted is several videos with
several zeroes, so the command lists them and asks for `--url` rather than
picking one. `--dry-run` writes the two handoff files and stops, which is how to
read what the skill is about to be given.

`--post` sends the comment in the same run, and only after the rows are
committed — so a send that fails leaves the chapters stored and the retry is
`post-timecodes`, which costs no second skill run. `--chat-id` and `--force` mean
what they mean there, and nothing without `--post`.

Re-running **replaces** the broadcast's rows rather than adding to them — the
opposite of `live`, and for a reason: the input is one transcript of one
finished video, so a second run is the same question asked again, and a segment
the new answer drops is one the old answer got wrong.

Rider names come from `iwwfea.entrants`, never from the transcript: auto-captions
mangle proper nouns and half the field is non-anglophone. A competition scored on
other software has no start list, and its segments carry no names.

### `transcript-check`

```
wsnotifier transcript-check URL [--timeout SECONDS]
```

Which stage of a broadcast's caption fetch fails. `timecodes` says "no
transcript" to a video with no captions, a refused request, an aged-out client
version and an empty track alike, because every caller does the same thing with
all four; an operator does not. Reads nothing, writes nothing, and the point is
to run it on the host that failed.

```
video        _QnlNruTv2U
playable     OK
tracks       1: uk/asr
track        https://www.youtube.com/api/timedtext?v=_QnlNruTv2U&ei=W1...
body         632263 byte(s), 3457 cue(s)
```

`playable` anything but `OK`, or `tracks none offered` on a video that has them
elsewhere, is the host being refused — which the production host reliably is, so
this is the expected answer there rather than a surprise. Fetch that broadcast
with `transcripts` at a desk and copy it over. A playable video whose tracks are missing
everywhere is `transcript.CLIENT` having aged out — the version string is the
line to bump. `0 byte(s)` is a track handed over and then served empty.

### `post-timecodes`

```
wsnotifier post-timecodes EVENT_ID [--day N] [--url URL] [--chat-id ID] [--force] [--dry-run]
```

Sends one broadcast's stored chapters as a comment under that event's post — the
day-of post, or the announcement when there is no day-of one. Each chapter is
its stamp linked to that second of the video.

Separate from `timecodes` so a re-post costs no second skill run. Reads
`stream_timecodes` and nothing else; a broadcast with no rows exits 0 saying to
run `timecodes` first. `timecodes --post` runs both in one go and reaches this
same code once the rows are committed — this command is what you retry when that
send fails.

**Categories, pauses and the ceremony** — `timecodes.COMMENT_KINDS`. The
per-rider runs are stored and not posted: a line each is a hundred-line comment
nobody scrolls. A broadcast the skill found only runs in exits 0 saying so.

**A comment, not a reply.** The message goes to the channel's linked discussion
group and replies to the copy Telegram auto-forwarded there, which is what a
reader commenting on the post does. So these rows carry the group's chat id, and
the channel keeps one message per event.

Two errors rather than a loose message, because chapters detached from the post
they belong to say nothing about which competition they are: an event with no
live post, and a post whose comment thread was never captured. The second is
`link-discussion`'s business. `--force` replaces what was already posted;
`--dry-run` prints it instead.

### `link-discussion`

```
wsnotifier link-discussion EVENT_ID [--message-id N] [--discussion-chat-id ID]
                                    [--kind auto|daily|event] [--chat-id ID]
```

Records where one event post's comments live, so `post-timecodes` has something
to hang under. Ordinarily nothing runs this: the id of the auto-forwarded copy
is caught by the send itself. It is offered exactly once, as an update, and
expires after 24 hours — so this is the escape hatch for the posts that capture
could not reach: everything published before the feature existed, and anything
sent while the bot was out of the discussion group.

With no `--message-id` it drains the update queue and looks, which still finds a
post sent earlier the same day; any other auto-forwards it sees are stored
against their own rows rather than discarded. With `--message-id` it takes your
word: open the post's comments in Telegram, copy a link to the **first** message
of the thread, and pass the trailing number.

The group is `getChat`'s `linked_chat_id` unless `--discussion-chat-id` names it.
`--kind` picks which post to link, defaulting to the day-of one and falling back
to the announcement.

### `live-export`

```
wsnotifier live-export [EVENT_ID ...] [--output PATH]
```

Two files, not one:

- `todays-events.json` — the events to check, each with its `platform_urls`,
  the `source_text` the pipeline fetched for it, `channel_streams` and
  `youtube_search`. The skill may not add to this list and must return exactly
  one entry per event — one lane per event, and its answer, or an `unreachable`
  entry where the lane died.

  **`channel_streams` is what each event's YouTube channels are broadcasting**,
  read by the pipeline because the agent cannot read it at all: its fetcher
  renders a channel tab to markdown and the listing is built in JavaScript, so
  the page comes back as footer links and an absence there is indistinguishable
  from a channel that is not streaming. That left `/@handle/live` as its only
  usable channel URL, and that is a *single slot* — it resolves to the current or
  next broadcast, one video. On 2026-08-29 the CWSA channel carried seven, so the
  slot showed the Asian Championship while the check asked about the North
  American final, and the final went unreported all day. `wsnotifier/ytchannel.py`
  takes the listing out of the page's `ytInitialData` in one GET, per channel per
  run, and `youtube.probe` fills exact times for the entries near today. Each
  video carries `video_id`, a permanent `watch?v=` `url`, `title`, `state`,
  `note` and zoned `starts_at`/`ended_at`.

  **`youtube_search` is the rung below that.** `channel_urls_for` builds its
  list out of stored rows, so a federation broadcasting on a handle nobody has
  described is invisible to the rung above, and the agent's only fallback was a
  general web search — which does not index a stream that went up this morning.
  YouTube's own results page does, in the same `ytInitialData` blob. Two queries
  at most: the event's name, and `<venue> wakesurf <year>` **only when the name
  query returns nothing live, upcoming or recent** — a fact, not a judgement,
  and which hit is this competition's stays the agent's call. Each entry carries
  its `basis`, its `query`, and `videos` as above **plus the channel that
  published each hit**, the field a channel tab cannot give and the one that
  lets `leads` name a new broadcaster with no extra request. `videos: []` is a
  query that ran and matched nothing near today, `null` one that could not be
  read, and a missing `basis` one never asked.

  Each record also carries **which day of the competition is being checked**:
  `day_number`, `stream_day`, `total_days`, and `known_streams`, every day
  already stored for that event. The skill echoes `day_number` back and the
  pipeline checks it. `known_streams` is an array on purpose — on day 2, day
  1's URL names the channel worth probing, and is not day 2's answer.
- `platforms.json` — the `resources` table's `stream_*` knowledge, projected
  down to what a day-of agent needs. Every active row that says anything about
  streams, plus every row an exported event is linked to.

It also runs `link_events`, filling `events.resource_id` wherever a platform now
matches — the one write this otherwise read-only pipeline makes.

### `live-agent`

```
wsnotifier live-agent [EVENT_ID ...]
```

The livestream skill alone. The ids decide which output path the prompt names,
nothing else.

### `live-validate`

```
wsnotifier live-validate [--input PATH] [--events PATH] [--platforms PATH]
```

Schema-check, **then** four cross-file checks the schema cannot express because
it never sees the inputs: the ids match the export exactly; every entry's
`day_number` is the one that event was handed; every platform cited in
`platforms_used` or `platform_notes` is one that was handed over; and every
`too_early` entry cites a platform with a stored `stream_lead_time`.

The day check matters more than it looks. An entry filed under the wrong day is
stored against a day nobody looked at, where the next morning's post reads it as
that day's stream — a link to a broadcast that finished yesterday.

It is a check on the **entry**, not on its links. A link naming another day of
the run is the skill doing what it is asked, and `link.day_number` is where it
says so; `record_check` files it under that day.

### The report row

Two kinds of its own: `live` for the 07:02 sweep and for a targeted re-check,
`live_due` for one tick of the retry ladder. A tick is its own agent run, hours
later and often with a different answer, so it is its own row.

**Only a run that spends an agent gets one.** A day with no events, a tick with
nothing due, a day already swept, and a sweep that never won the lock all cost
one query and file nothing — the ladder ticks every fifteen minutes, and rows
for the ninety-odd that slept would bury the few that cost money. Same reason
neither writes a `locked_out` row the way `research` and `source` do: the ladder
gives way to the sweep by design, so a tick losing the lock is the mechanism
working. A *sweep* that cannot get it is not, and that one exits non-zero.

The counts are the research columns reused, and mean different things here:

| column | on a livestream run |
| --- | --- |
| `known_exported` | events handed to the agent |
| `new_count` | `event_streams` rows written |
| `changed_count` | stored rows an answer corrected |
| `verified_count` | events a stream was actually found for |
| `unmatched_count` | watches left open, still to be asked again |
| `lookahead_days` | null — a day-of check has a day, not a window |
| `platform_notes` | the check's verdict on each platform's stored directions |

`unmatched_count` is free to reuse because a livestream run cannot carry its
usual meaning: `live-validate` refuses the whole payload over one invented id
rather than dropping and counting it. `platform_notes` is what the row was
worth opening for — until it was stored, the only account of why a day found
nothing was a JSON file the next run overwrote.

A targeted `live <id>` keeps `kind = 'live'` and is told apart by the one column
it cannot fill: it touches no watch, so `unmatched_count` stays null.

```sql
-- today's sweep and its retries, newest first
select id, started_at, kind, status, known_exported, new_count, verified_count,
       unmatched_count, comment
from reports where kind in ('live', 'live_due') order by started_at desc limit 10;

select * from reports where kind = 'live' and unmatched_count is null;  -- spot-checks
```

---

## The resource survey

Surveys the platforms that publish the competitions and fills the `resources`
table. The only pipeline whose agent both reads and writes the same table.
`docs/resources.md`.

### `source`

```
wsnotifier source [URL ...] [--from-live] [--limit 10]
```

Export → targets → agent → validate → upsert → report row, under its own lock.

**Normally aimed.** `wsnotifier source https://ems.iwwf.sport/` surveys exactly
that platform, which is how a new one gets into the table. Each URL becomes that
row's `source_url`, so pass the calendar's own URL — `source_url` is the upsert
key, and a "helpfully" corrected one creates a second row instead of updating the
first. Targets are normalized and rejected **before** the lock and before any
report row exists: a mistyped URL should cost nothing.

**With no URL it sweeps** — the skill picks its own lanes from the stored rows
that are thin or stale.

**`--from-live` adds the queue** — every pending lead, the platforms the day-of
check found a broadcast on and nobody has described (`leads`, below). Added to
any URL you also named rather than replacing them, so one agent call can be
aimed and drain the queue at once; `--limit` caps how many it takes. A lead is
stamped `surveyed` by the ingest when a row for its URL lands, which happens
however the survey was aimed.

**A YouTube channel target is prefetched.** Its `/streams` listing is read
server-side and written into `resource-targets.json` under `channel_streams` —
the same field the day-of check gets, and for the same reason: the collector's
fetcher renders the tab to markdown and the listing is built in JavaScript, so
an unaided lane would survey the channel as `blocked`. `docs/resources.md`
§ *Surveying a channel*.

The ingest is an upsert on `source_url` keyed by a real unique index, and it is a
**full replace** of every skill-facing field, not a merge of the non-null ones.
The skill is handed the stored row and told to carry forward what it did not
re-check, so a null is the claim "there is none" rather than "I did not look".
`docs/resources.md` says what that costs. It also reports two numbers worth
watching: `unmatched` (keys the agent returned that match no stored row —
dropped, and the pipeline's only hallucination detector) and `conflicts` (a URL
the agent put in two arrays, resolved by array order rather than failing the run).

Unlike `research` this has no schedule: platforms change on the order of seasons.

### `source-export`

```
wsnotifier source-export [--output PATH]
```

Every stored platform, retired ones included → `known-resources.json`. No `id` —
the contract is keyed on `source_url` end to end, so the agent never sees a uuid
and never has to echo one back. `active` and `last_verified_at` are exported
read-only, to steer lane planning; the schema sets `additionalProperties: false`,
so one of them copied back into an emitted record fails the whole run.

Must exist, or the skill nulls fields it did not re-check.

### `source-agent`

```
wsnotifier source-agent [URL ...]
```

The resource skill alone. Writes the targets file first, same as `source`.

### `source-validate`

```
wsnotifier source-validate [--input PATH]
```

Schema-checks and prints the three array lengths.

### `source-ingest`

```
wsnotifier source-ingest [--input PATH]
```

Validates again, then upserts, opening a `kind='resource'` report row.

---

### `leads`

```
wsnotifier leads [--all] [--dismiss URL] [--limit 50]
```

The platforms the day-of check found a broadcast on that `resources` does not
describe. Read-only but for `--dismiss`, and it takes **no lock**, so it is safe
against a run in flight.

```
  [pending] https://www.youtube.com/@ukrwake
      Ukrainian Wakesurf Federation - seen 3x, last 2026-08-30
      found on day 2 of Кубок України з вейксерфінгу, 2026-08-30T09:00:00+03:00
```

`times_seen` is the number worth reading: a channel seen six times in a month is
a platform the registry is actively missing. Survey the queue with `source
--from-live`; `--dismiss` is for a channel not worth describing, and it is the
only way a lead leaves the queue without being surveyed. A channel any stored
row already names never becomes a lead at all — **including a retired row**,
because `active: false` is somebody having looked and said no.

Only `event_stream` links propose anything. A `channel` link is where a stream
is *expected* and an `announcement` is somebody saying it will happen; neither
is evidence the platform broadcasts. A broadcast the pipeline cannot attribute
to a channel — a Facebook or VK video URL names a video, not its publisher — is
counted in the run's log line and dropped.

## Telegram

The eight below and `telegram-check` all refuse to run without
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (exit 2), and all take `--chat-id`
to override the configured channel. Every one except `telegram-check` also takes
`--dry-run`, which prints the message and sends nothing, stores nothing;
`telegram-check` has no such flag because it never writes anything either way.
`docs/telegram.md`.

Roundups are split across several messages when they do not fit Telegram's 4096
units, never truncated: a roundup that quietly drops the back half of the month
is worse than two posts.

### `post`

```
wsnotifier post [--text TEXT] [--chat-id ID] [--dry-run]
```

An arbitrary message. Omit `--text` to read stdin.

### `post-event`

```
wsnotifier post-event EVENT_ID [--chat-id ID] [--dry-run] [--force]
```

One stored event, at most once per channel. `--force` deletes the old message and
sends a new one.

### `post-new`

```
wsnotifier post-new [--hours N] [--chat-id ID] [--dry-run] [--force]
```

Every event first seen within `POST_RECENT_HOURS`. "Latest" means when the
pipeline discovered the event, not when it happens. Idempotent per channel, so
running it after every `research` reposts nothing. Nothing schedules this.

### `retire-banned`

```
wsnotifier retire-banned [--chat-id ID] [--dry-run]
```

Deletes the live per-event posts about the countries `BANNED_COUNTRIES`
excludes. The one-off half of the ban: adding a country stops the next post and
says nothing about the ones already in the channel, so run this once after
changing the setting.

Not scheduled — deleting published messages is an operator action, the same
reasoning as `stream-forget`. Nothing leaves the catalogue: the events stay
stored, stay in `known-events.json` and keep having their stream links
collected.

One channel per run, the configured one or `--chat-id`, so run it where that
channel's bot is: `telegram_posts` outlives any single configuration, and a
development clone of production's database holds rows for a channel its own bot
was never added to.

Roundups are out of reach — they carry no event id — and rewrite themselves on
the next `post-week` / `post-month`. One message Telegram refuses to delete does
not stop the rest. See `docs/telegram.md`.

### `post-month`

```
wsnotifier post-month [--week YYYY-MM-DD] [--days N] [--chat-id ID]
                      [--dry-run] [--force] [--pin | --no-pin]
```

**The pinned roundup, every Monday, and the first of the two to go out.**
Everything on the water inside the next `DIGEST_DAYS` (30) counted from that
Monday — running, not only starting, so a championship already under way is in
it, its line marked `(already running)`. One line per event, and the only
roundup that carries registration links. Keyed on the Monday, so a cron that
fires twice posts once.

It sends, pins, then **deletes the roundup it replaces**, so the channel holds
one at a time; a half-sent one does neither (`docs/telegram.md` for why).

`--week` renders any other week — how you rehearse next Monday's post today, in
the window *that* Monday sees. `--force` replaces this week's. `--pin`/`--no-pin`
override `PIN_DIGEST`, which gates the pin only, not the deletion.

### `post-digest`

```
wsnotifier post-digest [--days N] [--chat-id ID] [--dry-run] [--pin]
```

`post-month`'s hand-run twin: the same post over the same rolling window, from
today, **keyed on nothing so it repeats freely**. Nothing schedules it — the
operator running it is what decides one goes out.

It does **not** pin by default, even with `PIN_DIGEST` on: the pin belongs to
Monday's roundup and taking it would unpin that one. `--pin` if you mean it.

The same event appears in `post-new` and in every roundup that covers it. That is
the point of a roundup, and why rolling digests are not deduplicated the way
per-event posts are.

### `post-today`

```
wsnotifier post-today [--day YYYY-MM-DD] [--input PATH] [--chat-id ID]
                      [--dry-run] [--force | --refresh]
```

**One post per event, for the whole run.** A three-day championship is one
message, carrying the day counter and moving with it: today's broadcast under the
headline, and the days already run underneath as replays. It used to be a post
per day — three messages, each showing one day and forgetting the two before it.
Keyed on the event alone, so a cron can run it on every tick. `--input` is the
`live` output it reads the stream answers from; without it the post carries only
what is already stored.

Every link is dated at the venue before any of it is printed
(`render.links_by_day`), so a check that hands back yesterday's broadcast files
it under yesterday rather than winning today's headline with it.

This replaced the standalone stream notice `post-livestream` used to send: two
messages about one competition on one day is one too many.

`--refresh` is the retry ladder's half, and the broadcast lifecycle's. Where a
plain run is a deliberate no-op on a post that already exists and `--force`
replaces every post of the day whether or not anything moved, `--refresh` renders
each post as it would be written now, compares `content_hash` against what was
stored when it was sent, and moves only the ones that differ. On the tick that
finally found a stream that is exactly one post; on the ninety others it sends
nothing.

**How it moves a post depends on what changed.** The post walks four phases a day
— scheduled, starting in an hour, live, finished (`docs/schedule.md`) — and
outlives all of them, for every day of the run. Announcing each change by
deleting and re-sending would put a dozen messages in the channel for a three-day
championship, ping a dozen times, and break every link shared to the previous
eleven. So every change is a silent `editMessageText`, **except two**: a
broadcast going **live**, and the run reaching a **new day**. Both delete and
re-send, so the channel is told; both leave exactly one live message for the
event. `telegram_posts.stream_phase` and `post_day` are what make those crossings
rather than states — a second tick inside the live phase edits or does nothing,
and a `--day` in the past never rewinds the post.

**Past the end of a run it writes the post's final version** — the day counter
and the stream headline replaced by `📼 All days`, one line per day of the run
with whatever survives to watch back (`docs/telegram.md`). Always an edit: a
competition that is over must not put a notification in the channel. `--day` on a
day *inside* the run renders that day's running post instead, because the post
cannot be final for a reader who has not reached the end.

The tally names all five outcomes — posted, edited, replaced, unchanged, skipped.

A day with no post yet gets one, so a morning send that failed heals on the next
tick — but not once that day has passed. Inside the settle window `--refresh`
reaches events whose run is over, and there a missing post stays missing: a first
notification about a finished competition is worse than silence. That is
`skipped`. `--force` and `--refresh` are mutually exclusive — they are two
different questions.

### `post-week`

```
wsnotifier post-week [--week YYYY-MM-DD] [--chat-id ID] [--dry-run] [--force]
```

Everything on the water Monday to Sunday — **running**, not only starting, so a
championship that began last Friday is in it, its line marked
`(already running)`. One line per event, and **no registration links** —
`post-month` carries those, and is sent ten minutes earlier so it sits above this
one in the channel. Keyed on the week's Monday, so a retry sends nothing.
`--week` renders any other week, which is how you rehearse next Monday's post
today.

---

## The agent invocation

All three pipelines build their `claude` command in `wsnotifier/agent.py`
(`_command()`), and the four flags are the same every time:

```
claude -p '<the prompt>'
  --allowedTools 'Read,Write,Glob,Grep,WebFetch,WebSearch,Skill,Task,Agent'
  --permission-mode bypassPermissions
  --output-format json
```

- **`--permission-mode bypassPermissions`.** `.claude/settings.local.json`
  allowlists WebFetch on three domains only, while the skills reach arbitrary
  domains, and headless `-p` cannot prompt. Without this the open search is
  silently denied and the run under-reports rather than failing.
- **`--output-format json`** wraps the run in an envelope carrying
  `total_cost_usd` and the human summary in `.result`. The pipeline puts the cost
  on the report row and logs the summary. Neither is part of the contract — the
  agent's real output is the file it writes.
- **`Skill`** — without it the agent cannot invoke the skill it is being asked to
  run.
- **`Task,Agent`** — the subagent tool. The three orchestrators fan out —
  one lane per source, per platform, per event — and without this they quietly
  degrade into doing every fetch in one context, which is the thing the fan-out
  exists to stop. Both spellings are listed because the tool is `Task` in the
  CLI and `Agent` in newer builds; an unrecognized name is ignored, a missing
  one is not.

The livestream check drops `Glob` and `Grep`: it reads the paths it is named and
the web, and search tools only give it ways to find a different input.

**Every path is passed absolute.** They used to be relative to the agent's
working directory, until a run read a same-named test fixture instead
(`docs/skills.md`). Prompt arguments are positional — the skills read them in
order.

| Pipeline | Arguments, in order |
| --- | --- |
| research | registry, known events, output, lookahead days, IWWF prefetch, findings dir |
| live | today's events, platforms, output, findings dir |
| source | targets, known resources, output, findings dir |

### The fan-out

The orchestrator does not fetch. It plans one lane per registry entry, one for
open search, and one per ten IWWF leads, then spawns a collector subagent for
each (six in flight at most) and reads their files back. The resource skill does
the same, one collector per platform, and the livestream check one per event of
the day.

Each collector writes one file into the findings directory —
`source-<nn>-<slug>.json`, `search.json`, `platform-<nn>-<slug>.json`, or
`event-<nn>-<slug>.json`. `reference/collector-brief.md` is the brief every
collector reads before fetching, and the shape of what it writes is beside it:
`reference/findings-schema.json` for the research skill, `$defs/findings` in
`reference/schema.json` for the livestream check.

The livestream check has one rule the other two do not, because its contract is
per-event rather than a merged set: **a lane that writes no file cannot be
dropped.** The orchestrator re-runs it once, then files the event `unreachable`
itself. `livestream.id_errors` fails the run over a missing id, so a silently
skipped lane would cost every other event of the day its answer.

Two things this does **not** change. The pipeline's contract is still one file at
the output path, validated against the schema — the findings directory is working
notes and nothing downstream parses it. And cross-lane dedup plus matching
against known rows is still done in one place, by the orchestrator, after every
lane is in: a collector cannot see the other lanes or the database, so it cannot
make either call.

What the fan-out buys is the careful part running on a clean context. Before it,
one agent pulled a 42-event ICS, followed series pages two links deep and read
~25 IWWF detail pages, *then* did the merge — on the most polluted context of the
run. Now the raw pages stay in the collectors.

**When a lane fails its file is missing**, and the orchestrator reports a failed
source — or, in the livestream check, an `unreachable` event. `findings/` is the
first place to look when a run's output is wrong: it
shows which lane contributed what. The pipeline creates the directory and deletes
any `*.json` left in it before each run, because the orchestrator reads collector
files back by name and yesterday's would be read as today's.

---

## Handoff files

All of these live in `WORK_DIR` and are cleared and rewritten every run. None of
them is state — the database is.

`transcripts/` is the one exception on both counts, and it is marked below: it is
filled on another machine and copied in, so nothing here clears it and losing it
costs a fetch that this host cannot redo. `docs/deploy.md`, *Captions come from a
laptop*.

| File | Written by | Read by |
| --- | --- | --- |
| `known-events.json` | `export` | the research agent |
| `registry.json` | `registry` | the research agent |
| `iwwf-prefetch.json` | `prefetch` | an IWWF collector |
| `research-output.json` | the research agent | `validate`, `ingest` |
| `findings/*.json` | the research collectors | the orchestrator, and you |
| `todays-events.json` | `live-export` | the livestream agent |
| `platforms.json` | `live-export` | the livestream agent |
| `livestream-output.json` | the livestream agent | `live-validate`, `post-today` |
| `livestream-target-output.json` | a targeted `live <id>` | you |
| `due-events.json` | `live-due` | the livestream agent |
| `livestream-due-output.json` | the livestream agent | merged into `livestream-output.json` |
| `live-findings/*.json` | the livestream collectors | the orchestrator, and you |
| `known-resources.json` | `source-export` | the resource agent |
| `resource-targets.json` | `source`, `source-agent` | the resource agent |
| `resource-output.json` | the resource agent | `source-validate`, `source-ingest` |
| `resource-findings/*.json` | the resource collectors | the orchestrator, and you |
| `transcripts/<video id>.txt` | `transcripts`, **elsewhere** | `timecodes` — not cleared |
| `transcript.txt` | `timecodes` | the timecodes agent |
| `entrants.json` | `timecodes`, from `iwwfea.entrants` | the timecodes agent |
| `timecodes-output.json` | the timecodes agent | `timecodes` |
| `agent-<report id>.log` | every agent run | you |

The three livestream modes each pair one events file with one output file, and
the pair moves together: the agent reads one, writes the other, and its answer is
cross-checked against the same events file it was handed. `agent.LiveHandoff`
is the only place either path is chosen.

## Debugging a failed agent run

Every agent invocation writes its whole transcript to
`WORK_DIR/agent-<report id>.log` — the command with every path it was handed,
then stdout, then stderr. Written on **all three outcomes**: a clean exit, a
non-zero one, and a timeout, where the partial output is the only evidence of
what the agent was doing when the clock ran out.

Keyed on the report id for every pipeline, so logs accumulate rather than
overwrite and a run's log outlives the run. The bare stage commands (`agent`,
`live-agent`, `source-agent`) have no report row and write `agent-manual.log`,
which *does* get overwritten. `status` prints the path for a run in flight, and
the run itself prints it on the `agent exit=…` line.

The livestream check used to tag its logs with the day (`agent-live-<date>.log`)
and the minute (`agent-due-<date>-<HHMM>.log`) because it had no row to key on.
Both collided — a second sweep on one day overwrote the first, and a targeted
run's `agent-live-target.log` overwrote every previous one — and `status` named
a path that did not exist as soon as those runs had rows. To find one now, look
it up: `reports_list(kind='live')` for the id, then `cat /work/agent-<id>.log`.

This exists because the report row keeps three numbers — exit code, seconds,
cost — and nothing else. Run #6 on 2026-08-25 exited 1 after 36 minutes and
$4.02 with nothing left to say why.

Writing the log can never fail a run: an unwritable path costs the transcript,
not the work. Nothing prunes these — they are small, but they are yours to
delete. The log is written when the agent step *ends*; while a run is in flight
the findings directory is still the only live signal.

## Running a chain by hand

Each of these is what the one-command version does, minus the lock and the report
row. Skipping the lock means not doing it while a scheduled run may be in flight.

```powershell
wsnotifier export ; wsnotifier registry ; wsnotifier prefetch
wsnotifier agent ; wsnotifier validate ; wsnotifier ingest

wsnotifier live-export ; wsnotifier live-agent ; wsnotifier live-validate

wsnotifier source-export ; wsnotifier source-agent <url>
wsnotifier source-validate ; wsnotifier source-ingest
```

To watch the agent's prose as it goes instead, run the `claude -p` command
yourself with `--output-format json` dropped; `agent.py` builds the exact command
and the log file records it verbatim.

## Configuration

Read from the environment, or `.env`. `config.py` raises `ConfigError` (exit 2)
before anything else runs.

| | |
| --- | --- |
| `DATABASE_URL` | required; must use the `postgresql+psycopg://` driver |
| `LOOKAHEAD_DAYS` | required, **no default** — the skill is forbidden from assuming a window, so the pipeline refuses to invent one either |
| `RUN_TIMEOUT_SECONDS` | 1800. The only bound on the agent — this CLI build has no `--max-turns` |
| `CLAUDE_BIN` | `claude`; usually `claude.cmd` on Windows |
| `PROJECT_DIR` | read-only inputs: the skills and their schemas |
| `WORK_DIR` | the handoff files above |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | optional; only the seven `post*` commands, `retire-banned` and `telegram-check` need them |
| `TELEGRAM_COMMENTS` | true — catch each post's discussion-group forward at send time, for `post-timecodes` |
| `POST_RECENT_HOURS` | 24 — `post-new`'s backward window |
| `DIGEST_DAYS` | 30 — the forward window `post-month` and `post-digest` share |
| `PIN_DIGEST` | true — `post-month` only |
| `BANNED_COUNTRIES` | empty — countries the channel refuses to promote, comma-separated. Reaches posting only; research, ingest, export and the day-of check go on collecting these events (`docs/telegram.md`) |
| `STREAM_DEADLINE_HOUR` | 20 — the hour **at the venue** the retry ladder gives up for the day; the one clock in this project that is not UTC. An event with no stored `timezone` deadlines at this hour in UTC (`docs/schedule.md`) |
| `STREAM_RETRY_HOURS` | 3 — how long `live-due` waits before re-asking about an event whose `start_time` nobody published. A known start time schedules the next check at the start instead |
| `STREAM_MISSED_AFTER_HOURS` | 3 — how far past its stated hour a broadcast nothing has seen live is taken never to have started, after which the post drops the link. Only ever concluded about a row a probe has successfully read since that deadline (`event_streams.last_probed_at`); a row nothing could reach keeps its link |
| `STREAM_SETTLE_DAYS` | 1 — how long after an event's last day `live-state` keeps watching its broadcast, so a stream that outlives the competition is still closed |
| `WSN_MCP_TOKEN` | required by the MCP server, ≥32 chars; read by no subcommand (`docs/mcp.md`) |
| `WSN_MCP_DATABASE_URL` | the `wsn_ro` URL the MCP server connects as; falls back to `DATABASE_URL` |
| `MCP_DOMAIN` | the MCP server's public hostname — its allowed `Host`, and Caddy's certificate under `mcp-tls` |

There is no API key anywhere. The agent authenticates with the subscription
login, and `agent.py` strips `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` out
of the subprocess environment so neither can silently take precedence and bill
the API account instead.
