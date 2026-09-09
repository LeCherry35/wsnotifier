# The schedule

Everything the container runs on a clock. One file: `docker/crontab`, read by
supercronic, started by `docker/entrypoint.sh`. `docs/pipelines.md` draws the
day-of loop and the broadcast lifecycle below.

Hours are the container's local time — `TZ` from the environment, UTC unless
`.env` sets one. Two things do **not** move with `TZ`: which events count as
"today" is always UTC, and `STREAM_DEADLINE_HOUR` is always read at the venue.

| When | Job | What it does |
| --- | --- | --- |
| Thu + Sun 06:00 | `research` | Finds events. The only job that calls the agent on a fixed schedule, and the only one that costs money. |
| Mon 08:00 | `post-month` | Posts and pins the next 30 days. Deletes the roundup it replaces. |
| Mon 08:10 | `post-week` | Posts everything on the water Mon–Sun, carry-overs marked. |
| Daily 07:02 | `live && live-state && post-today` | Checks today's events for a stream, asks what those broadcasts are doing, then sends or moves one message per event running. |
| Every 15 min | `live-due ; live-state && post-today --refresh` | Re-checks the events that had no stream link yet, asks the streams it already knows about whether they have started or ended, and moves only the posts whose text changed. |

`source` — the platform survey — is not scheduled. Platforms enter the
`resources` table when an operator decides they should (`docs/resources.md`).

## Why these hours

- **Research twice a week, Thursday and Sunday**, three and four days apart, so
  nothing an organizer announces waits longer than four days to be found. Sunday
  is chosen for where it lands: both Monday roundups then go out on data fetched
  the day before. The cost is that a Sunday run which fails has no working day
  after it before they publish — which is what Thursday is the other half of. A
  failed Sunday leaves the roundups three days stale, not a week.
- **08:00 for the month ahead**, so it never races a research run retried by
  hand overnight. It covers a rolling thirty days rather than a calendar month,
  and `docs/telegram.md` is where that is argued.
- **08:10 for the week**, and the order is the point: Telegram appends, so the
  roundup sent last sits at the bottom of the channel, and the long view is the
  one a reader should meet first — the same reason it is pinned. Ten minutes
  rather than an hour because the two are read as a pair.
- **07:02 for the day-of chain**, not 06:00, so the daily check never starts in
  the same minute as a research run. They hold different locks and would not
  block each other — they would just call the agent at once for no reason. The
  two minutes past the hour are that same rule against the quarter-hourly line,
  which the sweep *does* share a lock with: at :00 both fired, and whichever won
  the lock the other stood down.

## `&&`, and the one place it is `;`

The morning line is one job or neither. `post-today` reads the JSON file `live`
has just written, so a `post-today` that ran after a failed check would publish
yesterday's stream links.

**That guard is an exit code, so `live` has to spend one.** A sweep that never
won the lock used to exit `0` and let the chain carry on over a file it had not
written; it now exits non-zero, and the day loses its posts rather than getting
wrong ones. A sweep that finds the day already swept still exits `0` — nothing
is stale in that case, the file is this morning's.

**The quarter-hourly line is deliberately not.** `live-due` is the only job on it
that calls the agent, and it exits non-zero for every reason an agent can fail —
a lapsed token, a rate limit, an event deleted out from under a watch. Under `&&`
each of those took the probe and the post refresh with it, so a broken agent
could leave a finished broadcast open and its post saying LIVE NOW. A failing
retry ladder must cost the tick its retry and nothing else, so the separator
after `live-due` is `;`. The `&&` before `post-today` is real: the post renders
what the probe has just written.

**`live-state` sits in the middle of the morning line, and it belongs there.**
The post takes its phase from the stored row, and at 07:02 nothing has probed
one — so without it the first post of every day rendered as `scheduled` whatever
the video was doing. It costs one GET per stream found, and most days there are
none. Chaining it is safe because it always exits 0: it is the only job here
that talks to a site other than Telegram, and a page that will not load must
cost the tick a badge rather than everything downstream of it.

It has a second half, and that one runs whether or not a stream exists: every
event of the day is asked what iwwfed-ea.net has for it, the start list while the
run is on and the results file once it is over (`docs/iwwf.md`). Affordable
because an event that platform does not carry is stamped and left alone for a
day — otherwise it is the same fruitless lookup ninety-six times over.

## Why nothing needs a flag file

Every job is idempotent on its own terms — each by reading the state it would
otherwise duplicate, never a marker on disk — so a tick that fires twice, a
container restarted mid-morning, and a manual re-run all cost nothing.

| Job | What makes a second run a no-op |
| --- | --- |
| `research` | Takes an advisory lock; a second run records a `locked_out` report rather than double-inserting. |
| `post-month` | Keyed on the week's Monday. It retires last week's only on a run that sent one whole. |
| `post-week` | Keyed on the same Monday, under its own `kind`. |
| `live` | Checks whether the day has a finished sweep already and exits `0` if it has, so a second sweep costs one query. A watch is keyed on (event, day) besides, so re-opening one is impossible either way. A *targeted* run skips that check by design — naming an event is how you ask again. |
| `live-due` | Acts only on watches whose own clock says they are due, and asks that before it touches the shared lock. A tick with nothing due is one query — no lock, no agent, no row. |
| `live-state` | Writes `live_at` and `ended_at` once each and never clears them, so a second probe of a live stream changes nothing. `last_probed_at` and `probe_failures` are the exception and are rewritten every tick — they record the looking rather than the broadcast, which is why they are the only columns here that are not write-once. Each part of a day is its own row and is probed on its own, so a day ends when its last part does, not its first. Recovering a stood-up day is keyed on the URL, and the row it writes is what stops it looking again. On the iwwfed-ea.net side, `iwwf_ea_code` and `iwwf_ea_results_at` are written once and never cleared, and a competition with both is skipped outright. |
| `post-today` | Keyed on the event — one post for the whole run — so a second pass moves the post it already sent rather than adding another. `--refresh` moves only a post whose text has actually changed. |

## The retry ladder

A stream link is the one fact about a competition that reliably does *not* exist
in the morning. So the 07:02 sweep opens a **watch** on every event it could not
resolve, and `live-due` walks them.

`stream_watches` holds one row per event per day, unique on `(event_id,
watch_day)` — a sweep that runs twice opens one watch, and a closed one is never
reopened. A three-day championship earns three watches and keeps one event row.

| This day | Next attempt |
| --- | --- |
| a start time stored for it, still ahead | when the broadcast starts |
| no start time, or one already past | in `STREAM_RETRY_HOURS` (3) |

The start time comes from this day's `event_streams` row, which is what makes
the table worth having twice over. It used to be `events.start_time`, one column
describing the first day and nothing else, so day two of a championship fell
back to the interval however clearly its schedule said 09:00. Every day can now
be waited on for its own start.

The sweep stores the check's answer *before* it seeds watches, and the order is
load-bearing: an event nothing was resolved for can still have had a start time
found for it this very run — a `scheduled` broadcast with an hour and no link
yet — and that hour is exactly when it is worth looking again.

It stops at `STREAM_DEADLINE_HOUR` (20:00) **at the venue**, with one exception:
an event starting at or after that hour keeps its look, or an evening final
would be given up on before the first heat. The venue's zone comes from
`events.timezone`, and that conversion is the timezone arithmetic left in
`watches.py`; it happens once, when the watch is opened. A stored `starts_at` is
an instant already: the check emits an offset or emits nothing, and the probe
converts before it writes.

A failed run closes no watch — the question is still open — but does defer it by
one interval, so a broken agent costs one ladder's worth of calls instead of one
every fifteen minutes until the deadline.

Almost every tick does nothing, and that is what makes a quarter-hourly schedule
affordable: with no watch due, `live-due` is one indexed query — no lock taken
and no agent call at all.

**That query comes before the lock, not after it**, and the order is what keeps
the ticker out of the sweep's way. A tick that took the shared lock and only then
found nothing due would make the sweep stand down for a job about to do nothing,
and the day would lose its 07:02 sweep entirely — no watch opened, no agent
called, and every job reporting success. One pending watch is due whenever
`next_attempt_at` has passed, deadline included (a pending watch always has its
next attempt before its deadline), so one indexed look answers whether the lock
is worth taking (`watches.work_waiting`).

## The broadcast lifecycle

The ladder above closes a watch the moment a stream is found. That is exactly
when the broadcast becomes worth following, so a second and much cheaper loop
picks it up: `live-state` asks each of today's stored stream URLs what it is
doing, and `post-today --refresh` moves the post to match.

No agent is involved. Every platform in the resources table streams on YouTube,
and a YouTube watch page states all three facts in the JSON it embeds —
`startTimestamp`, `isLiveNow`, `endTimestamp` — so this is one HTTP GET per
broadcast that runs today (`wsnotifier/youtube.py`).

The start is read from two places, because the page moves it: `startTimestamp`
appears when a stream does, and until then the scheduled hour sits on the offline
slate as a unix timestamp. Reading only the first returned nothing for every
broadcast that had not started — precisely when a day-of post needs an hour,
since `starts_at` is what orders the parts of a day and tells a mirror from a
part.

**A broadcast can be scheduled and never go out.** A channel that streams to its
default key instead of binding to the scheduled video leaves that video dark
behind *"this live event will begin in a few moments"* — permanently — and goes
out on a different one under the channel's own default title. On 2026-09-04 both
day-3 links of the 2026 Chinese Taipei Wake Open were that: right titles, right
hours, nothing behind them. The page cannot tell you, since it loads either way;
only the clock separates a broadcast a minute from starting from one abandoned
nine hours ago. So `phase_of` returns `missed` past `STREAM_MISSED_AFTER_HOURS`
with no `live_at`, and the post drops the link (docs/telegram.md).

It is the one verdict built on an *absence*, so it is fenced: asked only of a
stored row — never of a check's link, which carries no `live_at` however well its
broadcast went — and only of a permanent YouTube URL, the one thing this follows.
A Facebook stream or a `/@handle/live` alias can never be stamped live, so
judging one would delete a working link.

**And fenced a third time, by evidence.** Both fences above ask whether a row is
the *kind* of thing the probe follows. Neither asked whether it ever actually
did, and that is the gap that cost a post: `probe_page` answers None for a
timeout, a 404, an interstitial and a moved page shape alike, so a run of failed
requests leaves a row indistinguishable from one watched all afternoon and dark
throughout. On 2026-09-09 the Nautique Masters day-1 post dropped its link three
hours into a broadcast that was on air — right URL, working parser, and nothing
written to the row since the morning. `event_streams.last_probed_at` is when a
probe last *read* the page, whatever it said, and `phase_of` now requires a read
from at or after the deadline before it will call a broadcast a no-show. Absent
that, the verdict is `starting_soon` and the link stays up, which is the cheaper
error by design (`STREAM_MISSED_AFTER_HOURS`). `probe_failures` counts the
consecutive unreadable ticks beside it and deliberately decides nothing — a
failure to load is not an observation.

`live-state` then looks for what went out instead, in **two requests**: the
channel comes off the page it already fetched (`youtube.probe_page`), and
`ytchannel.aired_on` reads that channel's tab once, keeping whatever ran inside
the day at the venue. Filtering to `live`/`ended` before any watch-page request
is what makes it cheap — the dead waiting rooms are all `upcoming` and cost
nothing. It is skipped for a day any part of which went live, skipped once the venue's
own date is more than a day past, and the row it writes carries a `live_at` —
which is the condition that switches it off. Matched on the channel and the clock, never the
title: the broadcast that prompted this was called 「嘻嘻哈哈國際滑水學校」正在直
播！and named neither the competition nor the day.

**Per broadcast, not per day.** A feed that drops and restarts is several videos,
each with its own row, and each is probed and stamped on its own. The day's phase
is then an answer about the set (`render.phase_of_day`): live while any part is
running, finished only once every part has ended.

| Phase | When | The post says |
| --- | --- | --- |
| `missed` | `STREAM_MISSED_AFTER_HOURS` past a known start, never seen live, and read by a probe since that deadline | nothing — and the link is dropped |
| `scheduled` | default | nothing — the links stand on their own |
| `starting_soon` | within an hour of a known start, and up to `missed` after it | nothing |
| `live` | the probe has seen a part live | 🔴 LIVE NOW |
| `finished` | every part has ended | ✅ Finished — replay available (on the run's last day the post goes final instead, below) |

**Only the two phases the probe watched happen have any copy.** `scheduled` means
nothing has been learned yet; `starting_soon` means a published start time came
round, which is not a broadcast starting — and `phase_of` holds it once that time
is *past*, so anything hung on it prints for as long as the stream is late (⏳
*Starts in an hour* sat over the Chinese Taipei day-3 post for four hours). A
post makes no predictions, which is why it carries no start times either.
`missed` is the strictest case of the same rule: concluded rather than read, so
it takes the link away and says nothing in its place.

**One message per event, for the whole run, edited in place.** A phase change is
an `editMessageText`, which keeps the message's id, its position in the channel
and every link anyone has shared to it — and notifies nobody. There are two
exceptions, and both delete and re-send so the channel is actually told: a
broadcast **going live**, and the run reaching a **new day**.
`telegram_posts.stream_phase` and `post_day` record what the live message is
currently showing, which is what makes those crossings rather than states:
without them, every tick of a two-hour broadcast would repost.

The days already run stay in the message underneath, as replays — every part of
each, on one line per day. They survive nowhere else: the check's output file is
overwritten every morning, so `event_streams` is the archive.

**There is a fifth state past the four in the table: the run itself being over.**
`render.run_is_over` asks it, and the post becomes its final version — `📼 All
days`, a line per day of the run (`docs/telegram.md`). Which tick writes it
depends on how the run ended:

| The last day | Goes final on |
| --- | --- |
| broadcast, and the probe saw it end | that tick, minutes after the final |
| was never streamed | the first tick after the calendar passes it |
| broadcast, but no probe could close it | the settle-window tick below, which force-closes the row |

Neither exception above can fire once the run is over, so this is always an edit:
`post_day` is clamped to the run's last day, and `going_live` is refused outright
(`publish.update_day`).

**The lifecycle only moves forwards.** `youtube.probe` answers `None` for a
timeout, a 404 and a page whose shape has changed alike, so `event_streams.live_at`
and `ended_at` are written once and never cleared (`streams.record_broadcast`). A
post that says LIVE NOW can never be walked back to "scheduled" by one failed
request.

**No countdown, ever.** The copy is fixed inside each phase. `post-today --refresh`
re-sends a post whose `content_hash` has moved and the ticker renders every event
every quarter of an hour, so "starts in 43 minutes" would rewrite the post on
every single tick.

A stream that has ended is never fetched again. A day that is past stays in reach
for `STREAM_SETTLE_DAYS` more days, and that window is not an optimisation.

**Forwards only cuts both ways.** A lifecycle that a failed request cannot walk
back is also one that nobody walks forwards. The probe writes `ended_at` and
`post-today --refresh` reads it, and both stop at `publish.select_events_on` —
"which events are running today" — so a broadcast still open when its run ends
has nothing left to close it. UTC passes the final day, the row freezes holding
`live_at` with no `ended_at`, and `phase_of_day` reads that as LIVE NOW for good.
The CWSA Asian Championship of 2026-08-30 sat in the channel that way.

The window is those two jobs keeping an event in view for a day after its last.
It costs nothing on an ordinary day: the query returns only broadcasts that are
still open, and on most days there are none.

**At the end of it `live-state` closes the row itself**, recording when it
concluded rather than an end it never saw, and logging `closed <event> unheard`.
The one place this pipeline concludes instead of reading, because being wrong
about the minute a stream ended is cheaper than being wrong about whether it is
still running. `stream-end` is the manual form, for a URL no probe can finish.

That close asks its own question rather than reusing the probe's working set, and
the difference is a bug that ran for a long time. The probe selects on the row's
`stream_day` because it runs every quarter hour and must stay small; the close
fires on the *event's* last day. Those are the same date only on the last day of
a run, so a day-1 row of a five-day run left the probe's window three days before
the close became eligible for it and was never a candidate to be closed at all —
and a row nothing can close is a post that can say LIVE NOW forever. Four
Chinese Taipei rows from 2026-09-04 are open in production for exactly that
reason. The close now runs over every open row of the events in hand, and runs
before the "nothing to probe" exit, since a run whose every open row has aged out
of view is precisely the case where there is nothing left to probe.

## Changing it

Edit `docker/crontab` and restart. The spacing between jobs is deliberate —
moving one hour at a time breaks it. To shift everything, set `TZ` in `.env`
instead.

```
docker compose --profile cron exec app cat /etc/wsnotifier/crontab   # what is running
docker compose --profile cron logs app                               # what has run
```
