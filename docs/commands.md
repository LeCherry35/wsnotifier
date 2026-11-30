# Commands

Every `wsnotifier` subcommand. `build_parser()` in `wsnotifier/cli.py` is the
source of truth; `wsnotifier <command> --help` lists the flags.

## The pipelines

| | Chain | Writes |
| --- | --- | --- |
| `research` | iwwf-research → cwsa-research → export → registry → agent → assemble → validate → checks → ingest | `events`, `reports` |
| `iwwf-research` | EMS calendar → parse → model call → diff → ingest | `events`, `reports` |
| `cwsa-research` | thecwsa.org season lists → parse → model call → diff → ingest | `events`, `reports` |
| `live` | live-export → agent → validate → store | `event_streams`, `stream_watches`, `resource_leads`, `events.resource_id`, `reports` |
| `source` | source-export → targets → agent → validate → upsert | `resources`, `reports` |
| `timecodes` | transcript + start list → agent → validate → replace | `stream_timecodes` |

The agent only ever writes one JSON file; everything before and after it is
plain Python. Each stage is also its own command. When they run:
`docs/schedule.md`. Diagrams: `docs/pipelines.md`.

## Exit codes

| | |
| --- | --- |
| `0` | success, including reported no-ops: `locked_out`, nothing to post, no events today, day already swept |
| `1` | the work failed: agent run, validation, ingest, or a refused send |
| `2` | config error, before anything runs |

A run that reached its agent leaves a `reports` row. The no-ops leave none.

## Agent failures

Every failed agent step is classified (`agent.classify`) from the CLI's JSON
result - `api_error_status`, `is_error`, `terminal_reason`, then the text - and
stored on the row as `failure_kind`, with `error` holding the CLI's message, the
fix, the envelope fields and the log path:

| `failure_kind` | Means |
| --- | --- |
| `auth` | token expired, refused (HTTP 401/403) or absent ("Not logged in") |
| `limit` | subscription usage or rate limit (429) |
| `api_error` | overload, 5xx, network |
| `timeout` | hit `RUN_TIMEOUT_SECONDS` |
| `max_turns`, `exec_error` | the CLI stopped with an error of its own |
| `bad_envelope` | the CLI died without a JSON result; stderr says why |
| `not_installed` | no `claude` executable |
| `no_output`, `invalid_output` | clean exit, but the output file is missing or fails its schema (`failed_validation`) |
| `unknown` | none of the above |

Each failure is also sent as an alert (`wsnotifier/alerts.py`), by default from
the chat bot to every `WSN_BOT_ALLOWED_USER_IDS` user (`docs/bot.md`);
`ALERTS=false` turns them off. Once per kind, a reminder
every `ALERT_REPEAT_HOURS`, an all-clear on the next success. `auth`, `limit`,
`api_error` and `not_installed` count once across all pipelines; the rest per
pipeline. `timecodes` and `results` keep no row but still alert. The
IWWF/CWSA enrichment step alerts without failing `research`.

**`agent-ping`**: one `ping` job (haiku) on each worker. Alerts on failure, the
alert naming the worker; clears only when both answer. Scheduled daily so an
expired token or a dead worker shows even on quiet days.

**`alert-test`**: sends one message to the alert chats.

## Setup and inspection

**`migrate [--revision head] [--config PATH]`**: `alembic upgrade`. The
container runs it on every start.

**`status [--limit 5]`**: runs in flight and the last N finished. Read-only and
lock-free, so safe during a run. The agent prints nothing until it exits, so
progress is the findings count (one file per finished lane). `lock NOT held` on a
`running` row means the run died without closing it; nothing cleans such rows up.

**`telegram-check [--chat-id ID]`**: checks the token, the channel, and whether
the bot can post and pin. Exit 1 if it cannot post.

## Research

**`research`**: the whole chain under an advisory lock, with a `reports` row
committed up front.

1. IWWF research (`iwwf-research`, below), inside the same report row and
   committed on its own. Best effort: EMS down costs only this week's IWWF
   updates, and alerts (`iwwf-source`).
2. CWSA research (`cwsa-research`, below), the same way. When thecwsa.org
   cannot be read or no longer parses, it alerts (`cwsa-source`) and CWSA is
   not owned this run: the registry forces the CWSA row back in as a `web`
   lane, and the agent covers CWSA as it used to.
3. `export`: fatal on failure. It is the only thing stopping the agent
   re-reporting stored events as new. Also writes `iwwf-covered.json`, from the
   table, so it is complete even when step 1 failed: every upcoming event the
   prefetch steps own this run. And `seeds.json`, never fatal: the search lane's
   first pages on the workers (`docs/workers.md`).
4. `registry`: fatal when the table has no active row. Zero lanes is a
   search-only run.
5. Agent, bounded by `RUN_TIMEOUT_SECONDS`. It writes `merge.json`, the merge's
   judgement. Failure or timeout ends the run as `failed_agent`.
6. Assemble (`research_merge.assemble`): the judgement and `findings/` into
   `research-output.json`, then validate it against
   `wsnotifier/agents/research/schema.json`. A judgement that breaks its own
   schema, or names an unknown candidate or id, ends the run as
   `failed_validation`.
7. Checks (`research_checks`): a new event outside the window, a no-op
   correction field and a verification of a corrected id are dropped, each
   logged and added to the comment.
8. Ingest in one transaction, with prefetched events protected: anything the
   agent returned about a competition IWWF or CWSA research owns is dropped and
   logged (a `source_url` on their hosts, a correction or verification of an
   owned row, or a new event matching an upcoming one on country, dates within
   two days and a shared distinctive word). `new_events` are inserted;
   `changed_events` (an `id` plus the fields that moved) are written onto stored
   rows. Guards:
   - an `id` matching no stored event is dropped and counted on `unmatched_count`;
   - an unknown timezone is dropped rather than written (explicit `null` still clears);
   - a correction leaving neither city nor venue is applied without that clear.

   A correction that changes something stamps `events.updated_at`.
   `verified_unchanged` is only counted.
9. Close the report row in a fresh session, so it survives a failed ingest.
   Its counts and comment are IWWF's and CWSA's plus the agent's.

It posts nothing.

**`export [--output PATH]`**: every event with `start_date >= today` →
`known-events.json`. Not limited to the lookahead window, so date moves beyond it
are still caught. Also writes `iwwf-covered.json`: the upcoming events IWWF and
CWSA research own, which the agent must leave alone, and `seeds.json`.

**`registry [--output PATH]`**: the `resources` table → `registry.json`, the
agent's lanes (`docs/resources.md`). Exit 1 if the table has no active row; `[]`
when no row makes a lane.

**`iwwf-research [--dry-run]`**: IWWF's EMS calendar straight into `events`, no
skill (`docs/iwwf.md`). Takes the research lock and opens a `kind='iwwf'` report
row. One `claude -p` on `IWWF_MODEL` (default `haiku`, no tools) fills
`name_en`, `city`, `timezone` and `towboats`, only for events that are new or
whose inputs moved - most runs make none. `--dry-run` prints the payload and
writes nothing. Exit 1 if EMS is unreachable or the payload is invalid.

**`cwsa-research [--dry-run]`**: thecwsa.org's season lists straight into
`events`, no skill. Takes the research lock and opens a `kind='cwsa'` report row.
Reads this year's and next year's season lists (a 404 for next year is "not yet
published") and the event page of every card in the window, skipping online
"Drop & 45" cards. Tier to level: Diamond → `world`, Platinum → `continental`,
Gold, Silver and Bronze → `pro_tour`. Organizer, notes, categories and the URL
fields are never written onto a stored event, since CWSA does not publish them.
The same model call as `iwwf-research` fills `name_en`, `city`, `timezone` and
`towboats` when needed. A `Postponed - Until <year>` card sets `cancelled`.
Exit 1, and an alert, when a season list parses to no cards or to fewer than half
of the last run's (the comment's `cwsa cards:` line), or when an event page has
no `Dates`/`Location` block. A stored upcoming event missing from the lists is
alerted and left as it is.

**`agent`**: the research skill alone, no ingest, no report row. Logs to
`agent-manual.log`. Assembles `research-output.json` from its `merge.json`, so
`validate` and `ingest` can follow.

**`validate [--input PATH]`**: schema check, prints the array lengths.

**`ingest [--input PATH]`**: validates again and ingests with its own report row.
The recovery path for a run whose ingest failed.

## The livestream check

**`live [EVENT_ID ...]`**: export → one lane per event → assemble → validate →
store → print.

- Bare, it sweeps every event running today (UTC). With ids, it checks exactly
  those events whatever their dates and writes `livestream-target-output.json`,
  so the day's `livestream-output.json` is untouched; its rows still reach the
  posts. An unknown id fails before any work.
- It has its own lock, and **waits** up to ten minutes for it (a tick may be
  mid-agent-call). Never getting it fails the run, so `post-today` does not
  post a day nobody checked.
- A sweep exits 0 without an agent call when there are no events or today
  already has a finished sweep.
- It stores **every** broadcast reported, for any day of the run, filed by
  `streams.file_links` (`docs/telegram.md` § *Streams*), and logs each row moved
  to another day. It writes no event fields except `events.resource_id`.
- A sweep then opens a watch on each unresolved event, a `likely` one included
  (`docs/schedule.md` § *The retry ladder*); a targeted run does not.
- Both add each found stream's YouTube channel to its event's resource
  (`resources.youtube_channels_url`), and propose the channels no row describes
  as leads (`docs/resources.md` § *Leads*).

**`live-due`**: one tick of the retry ladder (`docs/schedule.md`). First opens a
watch, due at once, on each event running today at its venue whose day has no
stream link and no watch. Nothing due → no lock, no agent. Otherwise like a targeted `live`, but its answers
are **merged by event id** into `livestream-output.json`; an event with no new
video keeps its answer (`docs/schedule.md` § *The retry ladder*). A failed run
closes no watch.

**`iwwfea [--day YYYY-MM-DD] [--dry-run]`**: no agent, always exits 0. Reads
iwwfed-ea.net for every event running today and the day after a run ends,
broadcast or not (`docs/iwwf.md`):

| Column | Written |
| --- | --- |
| `iwwf_ea_code` | once, from the event's EMS page, and only if iwwfed-ea has the competition |
| `iwwf_ea_checked_at` | every look; an event with no code is not asked again for a day |
| `iwwf_ea_riders`, `iwwf_ea_countries` | re-read while the run is on |
| `iwwf_ea_results_at` | once, when the results file first exists (asked on the last day from `IWWF_RESULTS_HOUR`) |
| `iwwf_ea_podiums` | each scored final, then all of them once more when the results file appears |

**`stream-times [--since YYYY-MM-DD] [--dry-run]`**: no agent, always exits 0.
Asks the YouTube Data API (`wsnotifier/youtube_api.py`, one `videos.list`
request) about the stored broadcasts of every event from a day before its run to
two days after, `--since` reaching back further for a backfill. Without
`YOUTUBE_API_KEY` it asks nothing and only re-checks the days below. A run
that finds a live broadcast with no viewers asks about it twice more, which
takes it about 10 minutes and a quota unit a read.

| Column | Written |
| --- | --- |
| `started_at` | when YouTube says the broadcast actually began; `starts_at` becomes the same instant |
| `ended_at` | when it ended; the row is not asked about again |
| `live_seen_at` | every read that finds it on air; cleared when it reads `live` with 0 viewers three times, 5 minutes apart |
| `day_number`, `stream_day` | the venue's date of `started_at`, for every row that has one |

A broadcast that began on a date outside the run is left where it is and
logged, and so is a link the API no longer returns or returns as not public.

**Which day a broadcast is filed under** (`render.link_day`, the same for
`live`, `live-due` and `stream-times`), first that applies:

1. `started_at`, at the venue. Final: `streams.upsert` lets no later answer
   move the row or change its start.
2. `starts_at` (the schedule), unless `streams.placeholder_starts` sets it
   aside: still `upcoming` 2h past it, earlier than the day its title names, or
   two `Day N` titles scheduled for one date.
3. Its title's `Day N`, counted from a broadcast of the same event that has
   aired (`render.anchored_day`): `Day 1` on air on day 4 puts `Day 2` on day 5.
4. The lane's `day_number`, else `Day N` counted from `start_date`.

Times come from the pipeline's own read of the video (`streams.read_times`),
not from the lane's copy. A day's verdict is then held to that filing
(`livestream.settle`): `confirmed` or `scheduled` with no broadcast filed under
the asked day becomes `likely` or `none_found`, and its watch stays open.

**`stream-forget EVENT_ID URL`**: deletes one stored broadcast, for a link the
agent got **wrong**. Stored broadcasts are otherwise never deleted. Prefer
Decline in the chat (`docs/ops.md`): a forgotten link can be reported and
stored again, but a declined one stays out.

**`stream-review STREAM_ID verified|declined|pending`**: sets one link's review
state by hand. Use it for a mistake older than the card's one-step Undo.

**`stream-reviews`** runs every tick, before `live-due`. For each review in the
last 24 h, it re-opens today's search when a declined link was the day's only
link, and re-renders the event's post (`docs/ops.md`).

**`live-export [EVENT_ID ...] [--output PATH]`** reads YouTube for each event and
writes two things, after `link_events` (fills `events.resource_id`). No
`ems.iwwf.sport` page is fetched: the row has the organizer and the place.

- `todays-events.json`: Python's records, one per event: the schema fields,
  `platform_urls`, `day_number`, `stream_day`, `total_days`, `known_streams`
  (every stored day), and what was read (`wsnotifier/ytchannel.py`):
  - `channel_streams`: each channel's broadcasts near today (the `/streams` tab
    merged with its RSS feed, which alone lists a broadcast scheduled ahead,
    and with `YOUTUBE_API_KEY` its uploads playlist), or its last three as
    `recent` when none is near. Each one's state and times are the Data API's
    with a key (`ytchannel.enrich`), the watch page's without. The channels are the
    platform's `stream_channel_url` and `youtube_channels_url`, any channel
    stored for the event, and up to two (six a run) named by search hits,
    marked `found_by: "search"`;
  - `youtube_search`: the event's `name`, its `name_en`, and `<wakesurf in the
    country's language> <city> <year>` (`livestream.LOCAL_TERMS`), then `<venue>
    wakesurf <year>` only if those find nothing near today. `videos: []` is no
    match, `null` unreadable.
  - `known_videos`: with a key, the Data API's read of each stored broadcast no
    listing carried. Not handed to the lane; it dates the stored links.
- `live-events/event-<nn>-<slug>.json`: one `livestream.lane_input` per event,
  what its lane is handed: the event, its channels' videos, the other search
  hits.

**`live-agent [EVENT_ID ...]`**: the lanes on the last export, one `live_lane`
job per event on `agent-no-web`, then `livestream.assemble`.

**`live-validate [--input PATH] [--events PATH]`**: schema check, then: ids match
the export exactly, and each entry's `day_number` is its event's. A link's own
day is not checked; it is filed by date.

**`stream-channels --backfill [--dry-run]`**: adds the channel of every stored
YouTube stream (by oEmbed) to its event's resource. Idempotent; run it once
after the `youtube_channels_url` migration.

### The report row

`kind='live'` for a sweep or targeted run, `live_due` for a tick. Only runs that
call the agent get one. The count columns mean:

| Column | On a livestream run |
| --- | --- |
| `known_exported` | events handed to the agent |
| `new_count` | `event_streams` rows written |
| `changed_count` | stored rows corrected |
| `verified_count` | events answered `confirmed`, `scheduled` or `likely` |
| `unmatched_count` | watches left open; null on a targeted run |
| `comment` | one line per lane |

## Chapters

**`transcripts [URL ...] [--days N] [--upload] [--timeout SECONDS]`**: saves
broadcasts' auto-captions to `transcripts/<video id>.txt`. **Run it on a machine
YouTube answers**, not the server (`docs/deploy.md` § *Captions come from a
laptop*).

- With no URLs it takes every stored broadcast whose `stream_day` falls in the
  last `--days` (default 30; `--days 0` is the whole table), and re-asks each
  time - a video YouTube declined ASR on last fortnight may carry it now.
- `--upload` scp's exactly the files this run wrote to
  `WSN_CAPTIONS_SSH:/transcripts/`, then prints the `timecodes … --post` command
  each of them makes possible on the server. Exit 2 if `WSN_CAPTIONS_SSH` is
  unset, 1 if the copy fails.
- Most report `no captions`; exit 1 otherwise only for a URL that is not a
  YouTube video.

**`timecodes EVENT_ID [--day N] [--url URL] [--dry-run] [--post] [--chat-id ID]
[--force]`**: chapters one broadcast. Parked: it runs only where the Claude CLI
is installed; in `app` it stops at once with "timecodes is parked", except
`--dry-run`, which writes the handoff files (`docs/workers.md` § *Parked*).

- Captions come from `transcripts/<video id>.txt` if present (logs `read
  <path>`), else the network.
- "No transcript" exits 0. It means no captions **or** a refused host;
  `transcript-check` tells which.
- `--day` defaults to 1. A day with several videos needs `--url`.
- `--dry-run` writes the handoff files and stops.
- A run **replaces** the broadcast's `stream_timecodes` rows.
- Rider names come only from the IWWF start list (`iwwfea.entrants`), never
  from the transcript.
- `--post` sends the comment after the rows are committed; `--chat-id` and
  `--force` apply to it.

**`transcript-check URL [--timeout SECONDS]`**: which stage of the caption fetch
fails, run on the host that failed.

- `playable` other than `OK`, or `tracks none offered` for a video that has
  captions elsewhere: the host is refused (expected on the server).
- No tracks anywhere on a playable video: `transcript.CLIENT` needs a newer
  version string.
- `0 byte(s)`: an empty track.

**`post-timecodes EVENT_ID [--day N] [--url URL] [--chat-id ID] [--force]
[--dry-run]`**: sends the stored chapters as a comment under the event's day-of
post (else its announcement). Only divisions, ceremonies and `other` segments
are posted (`timecodes.COMMENT_KINDS`); each is its timestamp linked into the
video. No stored rows → exit 0 with a hint. No live post, or no stored comment
thread → error (see `link-discussion`). `--force` deletes and re-sends. Runs no
agent, so it is the retry for a failed `timecodes --post`.

**`link-discussion EVENT_ID [--message-id N] [--discussion-chat-id ID] [--kind
auto|daily|event] [--chat-id ID]`**: records where a post's comments live, when
the capture at send time missed it. Without `--message-id` it drains the update
queue (works for a post sent the same day). With it, pass the trailing number of
a link to the thread's first message. The group defaults to `getChat`'s
`linked_chat_id`.

## The resource survey

Parked: `source` and `source-agent` run only where the Claude CLI is
installed, and in `app` they stop at once with "source is parked"
(`docs/workers.md` § *Parked*).

**`source [URL ...] [--from-live] [--limit 10]`**: export → targets → agent →
validate → upsert, under its own lock (`docs/resources.md`).

- Each URL becomes that row's `source_url`, the upsert key, so pass the
  calendar's own URL. Bad URLs are rejected before the lock.
- No URL: sweeps stored rows that are thin or stale.
- `--from-live`: also surveys up to `--limit` pending leads.
- A YouTube channel target has its listing prefetched into
  `resource-targets.json`.
- The upsert **replaces** every skill-facing field. It reports `unmatched`
  (keys matching no stored row, dropped) and `conflicts` (a URL in two arrays).

**`source-export [--output PATH]`**: every stored platform → `known-resources.json`,
keyed on `source_url`, no ids.

**`source-agent [URL ...]`**, **`source-validate [--input PATH]`**,
**`source-ingest [--input PATH]`**: the stages alone.

**`leads [--all] [--dismiss URL] [--limit 50]`**: platforms the day-of check
found broadcasts on that `resources` does not describe. Read-only except
`--dismiss`. `times_seen` is the number to watch.

## Telegram

All need `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (else exit 2) and take
`--chat-id`. Every posting command takes `--dry-run`: print, send nothing, store
nothing. What the posts contain: `docs/telegram.md`.

**`post [--text TEXT]`**: an arbitrary message; reads stdin without `--text`.

**`post-event EVENT_ID [--force]`**: one event's announcement, once per channel.
`--force` deletes and re-sends.

**`post-new [--hours N] [--force]`**: announces every event first seen within
`POST_RECENT_HOURS`. Not scheduled.

**`post-month [--week DATE] [--days N] [--force] [--pin | --no-pin]`**: the
Monday roundup of the next `DIGEST_DAYS`, pinned: an edit of the previous one if
that is still the channel's last post, else a new post (`docs/telegram.md` § *The
roundups*). `--dry-run` also says which. `--week` renders the week containing
DATE; a week before the newest roundup's is refused. `--force` deletes this
week's and sends it again, or edits it once it is over 48 hours old. `--pin`/`--no-pin` override
`PIN_DIGEST`.

**`post-digest [--days N] [--pin]`**: the same roundup from today, repeatable,
unpinned unless `--pin`.

**`post-week [--week DATE] [--force]`**: the roundup of Mon–Sun.

**`post-today [--day DATE] [--force | --refresh]`**: one post per event running,
for its whole run, linking only what `event_streams` holds. Each event's day is
the date at its venue (UTC with no stored `timezone`), so a post is sent, and
moves on, at midnight there. Every send is without a notification.

- Plain: sends posts that do not exist yet; existing ones are left alone.
- `--refresh`: re-renders each post and moves those that changed: an edit in
  place, or a re-send on a new day of the run or when a roundup has landed
  below the post. It skips a day already past with no post, and reaches events
  one day after their run, when it writes the final version.
- `--force`: re-sends every post.
- A re-send deletes the message it replaces unless readers commented under it;
  then that message stays (`docs/telegram.md` § *Chapter comments*).
- `--day`: render that date for every event instead of each venue's own; a post
  is never moved back to an earlier day.
- Prints a tally: posted, edited, replaced, unchanged, skipped, failed.
- On a post's final version, also records its riders and medals
  (`docs/iwwf.md` § *Riders and medals*).

**`record-results [EVENT_ID ...] [--all] [--force] [--refresh-podiums] [--dry-run]`**: the same
recording, for finished IWWF, CWSA and Rideline (WWA) events (`docs/results.md`).
`--all` takes every IWWF event with a results file, every CWSA event that ended
in the last 30 days, and every event of those 30 days on Rideline with no
results or only the agent's; `--force` redoes recorded ones; `--dry-run` names
the code, page or Rideline event it would read. An agent-recorded event is
re-read from Rideline without `--force`. A CWSA or Rideline event's final post
is edited once recorded; nothing new is sent. `--refresh-podiums` (IWWF) reads
every final again first, bibs included, and skips the event if any will not load.

**`results [EVENT_ID ...] [--all | --yesterday] [--force] [--dry-run | --from-output]`**: finds
riders and podiums of finished events no scraper covers, one lane per event
(a `results_lane` job on `agent-web`), records them (`results_source='agent'`) and
edits the final post (`docs/results.md`). `--all`: events that ended 2–30 days
ago, not IWWF-coded ones; `--force`: no 30-day limit, and named events are
redone. `--yesterday`: the midday check (`docs/results.md` § *The midday
check*): every event that ended yesterday, IWWF, CWSA and Rideline by their
sites, the rest by the agent, then one alert for any still missing.

**`dedupe [--riders] [--places] [--events] [--dry-run | --review | --from-output]`**:
merges duplicates and fills `aliases` (`docs/iwwf.md` § *Duplicates and
aliases*). The flags pick what is asked about: `--riders`, `--places` (with
start-list teams), `--events`. None of them means all three. `--dry-run` writes
`dedupe-candidates.json` only; `--review` runs the agent and prints its verdicts
without applying them; `--from-output` applies the last verdicts without running
it again.

A run that calls the agent keeps one `kind='dedupe'` row:
cost, `failure_kind`, and a `comment` with the trigger (`dedupe` or
`review-feed`), `review`/`apply`, candidate and verdict counts and what was
applied. `--dry-run`, no candidates and `--from-output` keep none.

A run that changed something - a merge, an alias, a new not-duplicate or a
rider given a club - sends the counts, the row's `#id` and one line per merge to
the alert chats.

An event merge moves streams, posts, watches and medals to the keeper. Where both
had a live post, the duplicate's message is deleted. Its `source_url` goes into
`merged_source_urls`, so `iwwf-research` maps that EMS id to the keeper.

**`merge {sportsmen|locations|events} KEEP DUP ...`**: the same merge by hand.

**`alias {sportsman|location} ID NAME ...`**: adds other spellings, e.g.
`alias location <id> BreakWater`, then gives riders whose team now resolves
their club.

**`review-feed [--days 7] [--max-posts 30] [--dry-run] [--force] [--no-dedupe]`**:
reads the channel's last week, at most its newest 30 posts, and has the reviewer (a
`feed_review` job on `agent-no-web`) judge them for
duplicates, drift from the database, and sanity.
- **The posts:** read from the public preview `t.me/s/<channel>`, with each
  post's link-preview card and whether it is a Telegram notice, or from
  `telegram_posts` when the channel is private or the preview fails to load.
  Each is joined to its event and written to `feed.json`.
- **The checks** (`feed.checks`, preview only): every page read is compared
  with `telegram_posts` from its oldest message up. `missing_from_channel` (a
  sent post deleted), `not_in_database` (a post added outside the pipeline),
  `still_visible` (a retired row's message still up) and `text_differs` (a post
  reading differently from its row) are `drift`; `same_event_twice` (one
  event's day posted twice) is `duplicate`; `dead_link` (a link posted in the
  window whose target answers 404 or 410) and `nameless_podium` (a medal line
  in the window naming no rider, just a bib or flag) are `other`. Every check reaches the
  verdict (`feed.enforce`), whether or not the reviewer reported it.
- **The links:** each distinct link in the window is requested once
  (`feed.link_status`, a GET, one retry on a 5xx, 429 or no answer); a YouTube
  video is asked of oEmbed, since its watch page answers 200 when deleted. A
  403, 5xx or timeout is never a dead link. `t.me` links are left to the drift
  checks. t.me escapes an href twice (`&amp;amp;`); the parser undoes it, so
  the links are read as a reader opens them.
- **The result:** one `reports` row with `kind='review'`: `review_passed`,
  `review_cause` (`duplicate`, `drift` or `other`), `review_issues` and `comment`.
- **A failed review:** alerts the chat. A `duplicate` issue that names two or
  more events hands them to the event dedupe, which merges them if the dedupe
  agent agrees and keeps its own `kind='dedupe'` row; `--no-dedupe` stops that.
- **Flags:** without `--force`, a day with no post in the last 24 hours and no
  check exits without calling the agent. `--dry-run` writes `feed.json` only.

**`wsdb-audit [--sportsman-id N] [--dry-run]`**: checks wsdb the way a reader
of it sees it. A `wsdb_audit` job on `agent-no-web` reads through the wsdb MCP
server (docs/workers.md, *The one MCP kind*), with no internet.
- **The rider:** picked at random by `app` (`audit.pick_sportsman`) among the
  riders no audit has covered yet, or all of them once every one has been;
  `--sportsman-id` picks one by hand. `--dry-run` prints the pick only.
- **The answer:** a 3-5 sentence `bio` from stored facts only, the `similar`
  rider (shared divisions, events, placings, country, age) with its reason,
  `issues`: each row that read `wrong`, `inconsistent`, `duplicate`,
  `missing` or as a `misleading_tool` answer, with its table, ids and a note;
  and `rows_read`. A medal's `IWF`/`AIN` (a neutral athlete) is not an issue.
- **The check:** `rows_read` 0 fails the run (`no_output`: wsdb unreachable,
  so a bio could only be made up). `app` confirms `similar` is a stored rider
  other than the subject and that every id an issue names exists (not for
  `missing`); what does not is listed as `unverified`, never dropped.
- **The result:** one `reports` row with `kind='audit'`, the pick stored up
  front so a failed run still counts as covered; `audit` holds
  `{sportsman_id, bio, similar, issues, rows_read, unverified}`. One message to
  the notifications chat every run: the bio and the similar rider, under a
  warning header with every problem listed when there are any. A failed run
  sends the usual failure alert instead.

**`retire-banned [--dry-run]`**: deletes the live per-event posts about
`BANNED_COUNTRIES`. Run once after changing the setting. Roundups are not
touched; they correct themselves next Monday.

## The agent invocation

Every scheduled agent runs on a worker: `docs/workers.md` has the kinds, their
tools and briefs, and the command each one runs. `app` has no Claude Code CLI.

Only the two [parked](workers.md#parked-timecodes-and-the-resource-survey)
pipelines, `timecodes` and `source`, still build a `claude -p` of their own, in
`wsnotifier/agent.py` (`_command()`), and run it only where the CLI is
installed:

```
claude -p '<prompt>' --allowedTools <set> --permission-mode bypassPermissions --output-format json [--model <model>]
```

| Skill | `--allowedTools` | Arguments, in order |
| --- | --- | --- |
| source | `Read,Write,Glob,Grep,WebFetch,WebSearch,Skill,Task,Agent` | targets, known resources, output, findings dir |
| timecodes | `Read,Write,Skill` | transcript, entrants, output |

- `bypassPermissions`: headless `-p` cannot prompt, and the resource survey
  fetches arbitrary domains. The CLI refuses this flag as root.
- `--output-format json`: carries `total_cost_usd` and `modelUsage`, which says
  which models the run actually spent its tokens on.
- `--model`: present only when that pipeline has a model set (`.env.example`,
  *Models*). The collectors' model is an environment variable, so the log's
  header records it as an `# env` line rather than in the command.
- `Task,Agent`: the subagent tool under both of its names. The resource survey
  runs one collector per platform and merges their files.

## Handoff files

All in `WORK_DIR`, rewritten every run; the database is the state.

| File | Written by | Read by |
| --- | --- | --- |
| `known-events.json` | `export` | `app`, for the merge job |
| `registry.json` | `registry` | `app`, to plan the lanes |
| `iwwf-covered.json` | `export`, `research` | `app`, for every lane |
| `seeds.json` | `export`, `research` | the search lane on the workers |
| `findings/*.json` | `app`, from the research lanes' answers | the merge job's input, `research_merge.assemble` |
| `merge.json` | `app`, from the merge job's answer | `research_merge.assemble` |
| `research-output.json` | `research_merge.assemble` | `validate`, `ingest` |
| `todays-events.json` | `live-export` | `livestream.assemble`, the checks, the leads |
| `live-events/*.json` | `live-export` | you: what each livestream lane is sent |
| `live-findings/*.json` | `app`, from the livestream lanes' answers | `livestream.assemble` |
| `livestream-output.json` | `livestream.assemble` (sweep) | `live-validate`, the next tick's gate |
| `livestream-target-output.json` | `livestream.assemble` (targeted) | you |
| `due-events.json` | `live-due` | `livestream.assemble` |
| `livestream-due-output.json` | `livestream.assemble` (tick) | merged into `livestream-output.json` |
| `known-resources.json` | `source-export` | resource agent |
| `resource-targets.json` | `source`, `source-agent` | resource agent |
| `resource-output.json` | resource agent | `source-validate`, `source-ingest` |
| `resource-findings/*.json` | resource collectors | the orchestrator |
| `transcripts/<video id>.txt` | `transcripts`, on another machine | `timecodes`; never cleared |
| `transcript.txt`, `entrants.json` | `timecodes` | timecodes agent |
| `timecodes-output.json` | timecodes agent | `timecodes` |
| `dedupe-candidates.json` | `dedupe` | `app`, as the dedupe job's input |
| `dedupe-output.json` | `app`, from the dedupe job's answer | `dedupe` |
| `feed.json` | `review-feed` | `app`, as the feed_review job's input |
| `review-output.json` | `app`, from the feed_review job's answer | `review-feed` |
| `audit-output.json` | `app`, from the wsdb_audit job's answer | `wsdb-audit` |
| `results-events.json` | `results` | `app`, one lane input per event |
| `results-findings/*.json` | `app`, from the results lanes' answers | `results` |
| `results-output.json` | `results` (`results.assemble`) | `results`, `--from-output` |
| `agent-<report id>.log` | every agent run | you |
| `agent-iwwf-<report id>.log`, `agent-cwsa-<report id>.log` | the IWWF and CWSA model calls | you |

**Agent logs.** Every worker job's log is fetched back into `WORK_DIR` when
the job ends, on success, failure and timeout: `agent-<report id>.log` for a
one-job run, one `agent-<report id>-<lane>.log` per lane, `agent-ping-<worker>.log`
for the ping. The bare stage commands write `agent-manual.log`, overwritten
each time. `status` and the run's
`agent exit=…` line print the path. Nothing prunes them.

## Running a chain by hand

The same as the one-command form minus the lock and report row, so not while a
scheduled run may be in flight:

```
wsnotifier iwwf-research ; wsnotifier cwsa-research ; wsnotifier export ; wsnotifier registry
wsnotifier agent ; wsnotifier validate ; wsnotifier ingest

wsnotifier live-export ; wsnotifier live-agent ; wsnotifier live-validate

wsnotifier source-export ; wsnotifier source-agent <url>    # parked: needs the CLI
wsnotifier source-validate ; wsnotifier source-ingest
```

A bare `ingest` always protects both prefetched sources, IWWF and CWSA. A run
whose CWSA step failed handed the agent a CWSA lane. Re-ingesting that run's
output by hand therefore drops what the lane found on thecwsa.org; inside
`research`, ownership follows the run.

## Configuration

Environment or `.env`; `config.py` raises `ConfigError` (exit 2) before anything
runs. `.env.example` documents each variable.

| | |
| --- | --- |
| `DATABASE_URL` | required; `postgresql+psycopg://` |
| `LOOKAHEAD_DAYS` | required, no default |
| `RUN_TIMEOUT_SECONDS` | 1800; the only bound on an agent run |
| `CLAUDE_BIN` | `claude` (`claude.cmd` on Windows) |
| `PROJECT_DIR` | the skills and schemas; default `.` |
| `WORK_DIR` | the handoff files; default `PROJECT_DIR` |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | needed only by the Telegram commands |
| `TELEGRAM_COMMENTS` | true; capture each post's comment thread at send time |
| `POST_RECENT_HOURS` | 24; `post-new`'s window |
| `DIGEST_DAYS` | 30; `post-month` and `post-digest`'s window |
| `PIN_DIGEST` | true; `post-month` pins |
| `BANNED_COUNTRIES` | empty; affects posting only (`docs/telegram.md`) |
| `STREAM_DEADLINE_HOUR` | 18 (1–23); when the retry ladder gives up, at the venue |
| `STREAM_RETRY_HOURS` | 3 (≤24); hours between searches after one that found no link |
| `YOUTUBE_API_KEY` | unset; a YouTube Data API v3 key. With it broadcasts are filed by when they began and posts say LIVE NOW (`stream-times`) |
| `WWA_RIDELINE_LOGIN`, `WWA_RIDELINE_PASSWORD` | unset; a Rideline account. With it WWA events' results come from Rideline (`docs/results.md` § *Rideline (WWA)*) |
| `IWWF_RESULTS_HOUR` | 14 (1–23); from when, at the venue, `iwwfea` asks for results on the last day |
| `WSN_MCP_*`, `MCP_DOMAIN` | the MCP server only (`docs/mcp.md`) |
| `CRON_*`, `TZ` | the `app` container's schedule, read at its start (`docs/schedule.md` § *Changing it*) |

There is no Anthropic API key. `agent.py` strips `ANTHROPIC_API_KEY` and
`ANTHROPIC_AUTH_TOKEN` from the agent's environment so it always uses the
subscription login.
