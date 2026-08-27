# The livestream check

The second pipeline. Once a day it asks a single question about every
competition running that day:

> Is this being streamed, and what is the link?

`wsnotifier live`. It shares the database, the config and the agent plumbing
with the research pipeline (`docs/commands.md`) and nothing else: separate
skill, separate schema, separate advisory lock, separate handoff files.

It used to work that question out from scratch — open the event page, hunt for a
"watch live" block, fall back to open search — for every event, on every run,
learning nothing between runs. It no longer does. **The check is handed what the
resource survey already knows about each platform**, and that is the whole shape
of this pipeline now.

## What the table buys it

`docs/resources.md` says the `resources` table exists for one field:
`stream_link_location` — where a competition's stream link is found on this
platform. Which page, which section, what the link is labelled, and what the
page looks like when nothing is being streamed. Eight columns sit around it.
Until now nothing read any of them.

Three of them change the answer, not just the effort:

- **`stream_link_location`** turns exploration into navigation. The agent is
  told where to look, and — as importantly — what an absence looks like, so
  "there is no stream" becomes something it can *recognise* rather than fail to
  find.
- **`stream_lead_time`** turns "found nothing" into a judgement. A platform that
  puts the link up an hour before the first heat has told you that an empty page
  at 09:00 is not a finding. That is the `too_early` status, and it is a
  different answer from `none_found`.
- **`stream_channel_url`** is what makes a `likely` verdict defensible without
  the agent constructing a channel URL from an organizer's name — the failure
  mode the accuracy rules exist to prevent.

Real numbers from the first run against the surveyed table: 14 of 17 stored
events resolved to a platform, and the three that did not are platforms nobody
has surveyed — which is a `wsnotifier source` run, not a bug.

## The join

`events.resource_id`, a nullable FK filled by `resources.link_events()`.
Deterministic URL matching, entirely on the Python side: host of the event's
`source_url` against the host of each active resource's `source_url`,
`homepage_url` and `feed_url`. The research skill is never told the resources
table exists.

One host carrying several platform rows is the normal case, not the exception —
a federation routinely runs a calendar, a results portal and a news row on one
domain — so the tiebreak is spelled out rather than left to whichever row the
query returned first:

1. **Longest `source_url` prefix.** A row whose entry point is a prefix of the
   event's URL is describing the section the event actually lives in.
2. **Highest `trust`**, when no row is a prefix or two tie.
3. **Nothing.** An arbitrary pick is a silent wrong answer; a null only costs
   the check that platform's directions.

Retired rows never match. `active: false` is the operator saying the platform is
gone, and linking new events to it would quietly resurrect it.

**`link_events` is re-runnable, and that is the point.** The common case is not
an event arriving before its platform is known — it is a platform being surveyed
*months after* its events were ingested. A once-at-insert fill would leave the
column permanently null for exactly those rows. So it runs from three places,
fills only nulls, and never re-points an existing link:

| called from | why |
| --- | --- |
| `ingest.ingest()` | new events get linked as they land |
| `resources.ingest_resources()` | a survey that adds a platform links the events already waiting for it |
| `livestream.export_events()` | the last chance before the agent runs |

Re-pointing an event at a newer, more specific row is a decision, not a
backfill, and nothing here is entitled to make it.

## Run sequence

`wsnotifier live` (`cli.py`), and each step is its own subcommand.

1. **Resolve the targets.** Before the lock and before any work, so a mistyped
   id costs nothing. See *Aiming it at one event*.

2. **Lock.** `LIVE_LOCK_KEY`, not the research pipeline's key. Two checks would
   fight over the same handoff files, so a slow run overlapping the next tick
   exits; but the check only reads, so making it queue behind a research run
   would cost it its day for nothing. A lockout prints one line and exits `0` —
   there is no report row to record it on.

3. **Export, and link.** `livestream.py` writes two files.

   `todays-events.json` — `start_date <= today <= coalesce(end_date,
   start_date)` in UTC, the same record shape as `known-events.json` plus
   `platform_urls` and `source_text`.

   *Running today*, not *starting today*: a three-day championship is checked on
   each of its three days. A stream that does not exist on the Friday usually
   does by the Sunday final, and that is exactly the day someone wants the link.

   Today is **UTC**, as everywhere else in this project. An event in UTC+2 with
   a local date of the 22nd first appears in the export at 02:00 its time — long
   before anyone rides, but a reason to schedule the cron tick in the UTC
   morning rather than just after midnight.

   `platforms.json` — the platforms projection, and its membership is a union:

   ```
   active rows where stream_role != 'unknown' OR stream_channel_url IS NOT NULL
     ∪  every row linked to an event in this run's export
   ```

   The union half enforces the file's one invariant: **every `platform_urls`
   entry an event carries is in this file.** A linked platform whose stream
   knowledge is still `unknown`, or one retired since the link was made, would
   otherwise leave an event pointing at a row the agent cannot see. It also puts
   the un-surveyed platforms in front of the agent, which is where
   `platform_notes` earns its keep.

   The columns keep their own names — unlike `registry.py`, which renames them
   for the event collectors — so the survey skill and the check skill argue
   about the same field when they disagree.

   **Zero events short-circuits the run.** Most days nothing is running, and
   spending an agent call to be told so is waste.

4. **Fetch what the agent cannot.** Roughly a third of stored events carry a
   `source_url` on `ems.iwwf.sport`, and WebFetch gets a 403 there every time —
   the same Cloudflare wall `docs/iwwf.md` describes. `attach_source_text()`
   fetches those pages with `iwwf.fetch_detail_text()`, the plain urllib call
   that does get through, and puts the text in the record's `source_text`.

   Without it every IWWF-sanctioned event comes back `unreachable` forever,
   which is most of the national championships in the catalogue. Best-effort: a
   failure leaves `source_text` null and the skill searches around it
   (SKILL.md §3a).

5. **Agent run.** Headless `claude -p` invoking `wakesurf-livestream-check` with
   three arguments: today's events, platforms, output (`docs/commands.md`). Same
   timeout and API-key stripping as the research call — `agent.py` builds both —
   but **absolute paths and a narrower tool list**, `Read,Write,WebFetch,
   WebSearch,Skill`. Both of those are scar tissue; see below. Non-zero exit or
   timeout ends the run; nothing is printed but the failure.

6. **Validate, then cross-check.** Two passes, and the second is the one that
   matters. `jsonschema` against
   `.claude/skills/wakesurf-livestream-check/reference/schema.json` catches
   shape. Then three rules JSON Schema cannot express, because it never sees the
   input files:

   - **`id_errors()`** — exactly one entry per exported event, none added, none
     duplicated. Without it a run that quietly skipped half the events reads as
     a clean pass, and "no stream found" becomes indistinguishable from "never
     looked".
   - **`platform_errors()`, cited platforms** — every `platforms_used` string
     and every `platform_notes[].source_url` must be in `platforms.json`. The
     same hallucination detector `resources.unmatched_count` is, except here it
     fails the run rather than being counted: a platform the agent invented
     invalidates the entry that leaned on it, and that entry is the whole answer
     for one event.
   - **`platform_errors()`, `too_early`** — the status is only available to an
     entry citing a platform whose stored `stream_lead_time` is non-null.
     Without the rule `too_early` decays into a softer `none_found` and the
     distinction stops meaning anything.

   Any mismatch fails the run.

7. **Print.** `render_summary()` renders the answer: a tally, then one line per
   event worst-news-last, each with its best link, a flag when the stored
   `livestream_url` turned out to be dead, and any note. Then the platforms
   worth re-surveying, then the agent's comment.

## What the skill returns

Two keys, `checked` and `report`. Per event: `platforms_used`, `stream_status`,
`stored_url_status`, `links`, `pages_checked`, `note`.

`platforms_used` is the rows whose knowledge actually shaped that entry — not a
list of platforms that looked relevant. It is usually the event's own platform,
and sometimes one found through SKILL.md §4: **EMS lists national championships
and never broadcasts them**, so the federation's own row is what answers those,
and the federation is very often in the file.

The two status fields answer different questions, and both matter:

- `stream_status` — `confirmed` (a URL that *is* this event's stream was
  loaded), `scheduled` (a source says it will be streamed, no URL yet), `likely`
  (nobody said so, but a platform demonstrably streams comparable events),
  `too_early` (checked, and a cited platform's lead time says the link is not up
  yet), `none_found` (checked, nothing), `unreachable` (could not check).

  The last three are deliberately not interchangeable. Collapsing `none_found`
  and `unreachable` would turn a source outage into a confident "no stream";
  collapsing `too_early` into `none_found` throws away the one thing the table
  knows that the page does not.

- `stored_url_status` — what happened when the agent loaded the event's stored
  `livestream_url`: `works`, `dead`, `unverifiable`, or `absent` when there was
  none. That field was written by the research pass, possibly months earlier, and
  a link that has quietly become last year's video is the failure mode this
  catches.

Every link carries `evidence` — what tied it to *this* event. A channel URL with
no evidence beyond "the organizer's official channel" is not allowed to be
`confirmed`; it is `likely` at best. A constructed `youtube.com/@organizer` URL
is not allowed at all, and **neither is a `stream_channel_url` copied out of the
platforms file without loading it**: the survey loaded it months ago, which is
knowledge, not evidence.

## The loop back into `wsnotifier source`

`report.platform_notes` is the second half of the trade, and the reason this
pipeline reads the table rather than being handed a static prompt.

The survey writes `stream_link_location` once and then never looks at a live
event page on that platform again. **This check looks at one every day.** So for
every platform whose directions it exercised, it says what happened:

| `directions` | means |
| --- | --- |
| `held` | the page looked as described |
| `stale` | the page loaded, but the section moved, was renamed, or is gone |
| `too_vague` | not wrong, just not specific enough to act on |
| `unreadable` | the platform would not open, so the directions were never tested |

`note` describes the page, not the verdict — it is what the next survey rewrites
the field from. The run summary surfaces the `stale` and `too_vague` ones as a
short list of platforms to re-survey; `held` is the survey being right, which is
not an action.

Nothing writes those corrections back automatically, and deliberately: the
resources table is the registry, and `docs/resources.md` says nothing automatic
writes it. An operator reads the list and aims the next `wsnotifier source` run.

## Asking again: the retry ladder

The check used to ask its question once a day and throw the answer away. That is
the wrong shape for a stream link, which is the one fact about a competition that
reliably does **not** exist in the morning. A platform whose `stream_lead_time`
reads *"only once the stream is live"* returns `too_early` at 07:00 and a working
URL at 14:00, and nobody was looking at 14:00.

So the morning sweep now leaves a **watch** on every event it could not resolve,
and `wsnotifier live-due` walks them.

```
07:00  wsnotifier live && wsnotifier post-today
*/15   wsnotifier live-due && wsnotifier post-today --refresh
```

### `stream_watches`

One row per event per day: `next_attempt_at`, `deadline_at`, `attempts`,
`last_status`, and a `state` of `pending`, `resolved` or `expired`. Keyed unique
on `(event_id, watch_day)`, which is what `post_day` does for posts — a sweep
that runs twice opens one watch, and a closed one is never reopened.

Deliberately its own table rather than columns on `events`: this is scheduling
state about one day, not a fact about the competition. A three-day championship
earns three watches and keeps one event row.

### When it looks again

| the event | next attempt |
| --- | --- |
| `start_time` known, still ahead | when competition starts |
| `start_time` unknown | in `STREAM_RETRY_HOURS` (3) |
| `start_time` already past | in `STREAM_RETRY_HOURS` — the sweep just looked |
| day two of a multi-day run | in `STREAM_RETRY_HOURS` — `start_time` describes day one only |

and it stops at `STREAM_DEADLINE_HOUR` (20:00) **at the venue**.

With one exception, because the deadline bounds the *guessing*, not the one
attempt somebody actually told us to make: **an event that starts at or after
that hour keeps its look.** An evening final at 21:00 would otherwise be given
up on before the first heat, which is exactly backwards. Its watch is extended
by one interval — enough for the attempt to happen and for the watch to close
straight after it.

`events.start_time` and `events.timezone` are what make the first row possible,
and they arrive from the research skill. Both are nullable and both will be null
on every row ingested before they existed — which is fine, because a null start
time is not a gap, it is the second row of that table.

### The one place this project is not UTC

`deadline_at` is 20:00 *local*, converted to UTC once, when the watch is opened
(`watches.deadline_for`). A single global hour would not do: 20:00 UTC is the
middle of the night in Japan and the middle of the afternoon in California, so
it would stop looking before the first heat for half the catalogue and keep
paying for checks after dark for the other half.

Converting at seed time is what keeps that contained. **All the timezone
arithmetic in the pipeline lives in `watches.py`**, and everything downstream —
the ticker's query, the summary — compares UTC timestamps like the rest of the
codebase. An event whose `timezone` is null deadlines at 20:00 UTC.

### Why a ticker and not a cron line per event

Writing a one-shot crontab entry per pending event is the obvious reading of
"schedule a retry", and supercronic would even reload it (`SIGUSR2`, or
`-inotify`). It is still the wrong build:

- **`live` makes one agent call for every event it is handed.** A cron line per
  event makes one per event *per retry* — five unresolved events on a 3-hour
  ladder is roughly 20 agent calls against 4 for the same work, and agent calls
  are the only thing here that costs money.
- **`cmd_live` exits rather than queues on lock contention.** Two events retrying
  in the same minute would leave one silently unchecked, reporting success. The
  ticker handles every due event in one process under one lock.
- Cron has no one-shot. Every line would need reaping, and a crash between
  writing and reaping leaves an entry that fires again next year.
- The crontab is baked into the image as root and the container runs as `wsn`,
  so it would need a chown and a volume — persisting scheduling state in a text
  file next to a Postgres that is already there.

What the ticker gives up is precision: it fires up to 15 minutes late. Against
`stream_lead_time` values that read *"the morning of"*, that is not a cost.

**A tick with nothing due is one indexed query and no agent call.** That is what
makes a quarter-hourly schedule affordable, and it is what
`tests/test_live_due.py` pins first.

### Merging, not overwriting

`post-today` reads one file for the whole day, so a retry that re-checked two
events cannot simply write `livestream-output.json` — the other twelve would lose
their stream sections. That is the hazard `livestream-target-output.json` avoids
by writing somewhere else entirely, which is right for an operator's ad-hoc
question and wrong for the ladder, whose whole purpose is to improve the day's
answer.

`livestream.merge_checked` folds the tick's entries in **by event id**. An event
this run did not look at keeps whatever the sweep found; an event it did look at
is replaced outright, because the newer check looked more recently and half of
one answer plus half of another describes no run that ever happened.

The merge happens only after the payload has passed the schema and both
cross-checks. **A failed run closes no watch** — the question is still open, and
the ladder is the only thing that will ask it again.

It does *defer* them by one interval, though. A watch left due is picked up by
the very next tick, so an agent that is broken rather than unlucky would be run
every fifteen minutes until the deadline, failing every time. Deferring costs a
transient failure three hours and caps a persistent one at what an ordinary
day's ladder would have spent. Nothing is counted and no status is recorded:
no attempt was made.

### Replacing the post

When a tick finds a stream, that event's day-of post is already in the channel
and is now wrong. `post-today --refresh` fixes exactly it and nothing else:
render each post as it would be written now, compare `content_hash` against the
value stored when it was sent, and delete-and-resend only where they differ.

That column exists for this question. `--force` is the blunt version — it
replaces every post of the day whether or not anything moved — and plain
`post-today` is the other extreme, a deliberate no-op the second time. The two
flags are mutually exclusive at the parser.

A day with no post yet gets one, so a morning send that failed heals on the next
tick rather than leaving the event silent all day.

## Aiming it at one event

```powershell
wsnotifier live                   # every event running today
wsnotifier live <uuid> [<uuid>]   # exactly those, whatever their dates
```

The same shape `wsnotifier source [<url> ...]` has. A targeted run **ignores
dates entirely** — that is the whole point of naming an event. "Nothing at
07:00" is a question worth asking again at 14:00, and next week's event is worth
checking today.

An id that does not parse, or that matches no row, fails before the lock and
before any work. Unlike a URL handed to `source`, which is a discovery, an event
id is a claim about a row that should already exist; checking the rest and
saying nothing would answer a question nobody asked.

**A targeted run writes `livestream-target-output.json`.** `post-today` reads
`livestream-output.json` for the whole day's posts, so a one-event re-check in
the afternoon writing there would strip the stream section from every other
event's post. A targeted run answers a question; it does not replace the day's
answer.

**And it touches no watches**, neither opening nor closing one. The ladder
belongs to the sweep. An operator spot-checking next week's event has no
business ending today's retries for it, and one asking "is it up yet?" at 14:00
is not making a scheduling decision — `live-due` is already going to ask.

## Publishing the answers

The check's answers reach the channel inside the day-of post, not as a message
of their own. `wsnotifier post-today` sends one post per event running today and
folds this check's stream section into it (`docs/telegram.md`).

It is a separate command, not part of `live`: the check is read-only apart from
the link column, and posting is not.

`post-today` reads `livestream-output.json` directly, so it has to run before
the next sweep overwrites that file. (`live-due` merges into it rather than
overwriting, which is the whole difference — see *Asking again*.)

```
wsnotifier live
wsnotifier post-today --dry-run    # read them first
wsnotifier post-today
```

Only `confirmed`, `scheduled` and `likely` reach the channel. `too_early`,
`none_found` and `unreachable` stay in the run summary, where the operator reads
them — the day-of post still goes out, carrying whatever `livestream_url` is
stored. `render.py:POSTABLE_STATUSES` is a whitelist on purpose: a status added
to the check later stays out of the channel until someone decides it belongs
there, which is the safe default when the alternative is promising a stream that
does not exist.

Reading the file is best-effort. If `live` has not run today, or its output is
unreadable, the posts lose their stream section and nothing else.

The standalone `post-livestream` command that used to do this is gone: it sent a
second message about a competition that already had one that day.

## Determinism boundary

Same line as the research pipeline, in the same place. **The skill never
receives a clock, and never decides which events it is checking.** The export
decides what "today" means, or reads the ids the operator named, and hands over
the events; the agent only checks the list it is given and may not add to it.
A targeted run and a sweep look identical from inside the skill.

The platforms file sits on the same side of that line, and this is the part
worth being clear about: **the table tells the agent where to look; it never
tells it what it found.** A `stream_channel_url` is a starting point that must
be loaded before it can appear in an answer, and `stream_lead_time` licenses a
status only when the agent has actually read the pages and found nothing.

`source_text` sits on the Python side too, exactly as the IWWF prefetch does:
transport only. The pipeline fetches the page; deciding whether anything on it is
a broadcast link is still the agent's.

## Why the prompt spells everything out

The first live run, 2026-08-21, cost $1.34 and answered the wrong question. The
prompt named its files relatively — `todays-events.json` — the agent had `Glob`,
and `tests/fixtures/todays-events.json` existed. It found the fixture, decided
that was the input, researched four sample events including two RFC 2606 example
domains, and then declined to write to `livestream-output.json` in case it was
clobbering a fixture. Exit code 0.

Three things changed, and all three are load-bearing:

- **Absolute paths in the prompt** (`agent.py:_agent_path`). A bare filename is
  a question. An absolute path is not. This applies to the research prompt too —
  `tests/fixtures/research-output.json` is the same trap, still unsprung.
- **No `Glob` or `Grep` for this call** (`LIVE_ALLOWED_TOOLS`). The skill reads
  three named files and the web. Search tools only offer it ways to find a
  different file.
- **The fixtures are named `*.sample.json`**, so no decoy with a live handoff
  name exists in the repo at all.

The run was still not a silent failure, and that part worked: the pipeline
demanded `livestream-output.json`, did not find it, and exited 1. Every layer
after the agent assumes the agent may be wrong.

## Failure modes

| | Result |
| --- | --- |
| Another check running | one line, exit `0` |
| No events today | summary says so, no agent call, exit `0` |
| An event id that does not parse | one line, exit `1`, before the lock |
| An event id matching no row | one line, exit `1`, before the agent |
| Agent non-zero or timeout | logged, exit `1` |
| Output fails the schema | every error listed, exit `1` |
| Ids do not match the export | every mismatch listed, exit `1` |
| A cited platform was never handed over | every mismatch listed, exit `1` |
| `too_early` with no lead time behind it | listed, exit `1` |
| `live-due` with nothing due | one line, exit `0`, **no agent call** |
| `live-due` on an event deleted under its watch | the watch is closed, exit `1` |
| `live-due` failing at or after the agent | watches deferred one interval, still `pending`, exit `1` |

The only thing that writes to `events` is `link_events`, and it only ever fills a
null `resource_id` from deterministic URL matching. **Nothing the agent returns
reaches the events table** — that boundary still holds.

What the agent returns does now reach `stream_watches`, in one narrow shape: a
`stream_status` decides whether a watch is resolved or re-armed, and is kept in
`last_status` for the operator. That is scheduling state about one day, not a
claim about the competition, which is why it is a separate table and why the
catalogue is still written only by the research pipeline.
