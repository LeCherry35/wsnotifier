# The schedule

Everything the container runs on a clock: `docker/crontab`, read by supercronic.
Hours are the container's `TZ` (UTC unless `.env` sets one). Two things ignore
`TZ`: which events count as "today" is always UTC, and `STREAM_DEADLINE_HOUR` is
read at the venue.

| When | Job | What it does |
| --- | --- | --- |
| Thu + Sun 06:00 | `research` | Finds events. Always calls the agent; the day-of jobs call it only when there is something to check. |
| Daily 04:40 | `record-results --all` | Riders and podiums of CWSA events that ended in the last 30 days, once posted; edits their final posts. No agent. |
| Mon 05:00 | `results --all` | Riders and podiums of finished events no scraper covers; edits their final posts. |
| Mon 05:30 | `dedupe` | Merges duplicate riders and places, adds aliases. Calls the agent only for pairs not judged before. |
| Mon 08:00 | `post-month` | Posts and pins the next 30 days, deletes the roundup it replaces. |
| Mon 08:10 | `post-week` | Posts everything on the water Mon–Sun. |
| Daily 07:02 | `live && live-state && post-today` | Checks today's events for streams, probes them, sends one post per event running. |
| Every 15 min | `live-due ; live-state && post-today --refresh` | Re-checks events with no stream yet, probes known streams, moves posts that changed. |

`source` is never scheduled (`docs/resources.md`).

## Why these hours

- **Research Thu + Sun**: nothing waits more than four days to be found, and
  Monday's roundups use data from the day before.
- **Month at 08:00, week at 08:10**: Telegram appends, so the week lands below
  the month; the month is the long view and the one pinned.
- **`record-results` daily at 04:40**: CWSA posts results days to weeks after
  an event, after `post-today --refresh` has stopped looking; before Monday's
  `results`, so a CWSA event is never handed to the agent.
- **07:02, not 06:00 or :00**: the sweep never starts in the same minute as
  research, nor as a quarter-hourly tick it shares a lock with.

## `&&`, and the one `;`

- **Morning line**: `post-today` renders the file `live` just wrote, so it must
  not run after a failed check. A sweep that cannot get its lock exits non-zero
  for this reason; one that finds the day already swept exits 0.
- **After `live-due`, `;`**: it is the only job on the line that calls the
  agent. A failing retry must not stop the probe and the refresh, or a finished
  broadcast stays posted as LIVE NOW.
- **`live-state` always exits 0**, which makes the `&&` after it safe. It sits
  in the morning line because a post takes its phase from the stored row, and
  without a probe the first post of the day always reads `scheduled`.

## Why nothing needs a flag file

Each job reads the state it would otherwise duplicate, so a double fire, a
restart or a manual re-run costs nothing.

| Job | What makes a second run a no-op |
| --- | --- |
| `research` | Advisory lock; the loser records `locked_out`. |
| `post-month`, `post-week` | Keyed on the week's Monday. |
| `live` | Exits 0 if today already has a finished sweep. Watches are unique on (event, day). A targeted run skips the check on purpose. |
| `live-due` | Acts only on watches that are due, checked before taking the lock. |
| `live-state` | `live_at`, `ended_at`, `iwwf_ea_code` and `iwwf_ea_results_at` are write-once. Only `last_probed_at` and `probe_failures` change every tick. |
| `post-today` | Keyed on the event: one post for the whole run, moved rather than re-added. |
| `record-results` | Only events with `athletes_recorded_at` null; a CWSA page with no results yet writes nothing. |
| `results` | Only events with `results_source` null; a recorded event is not looked up again. |
| `dedupe` | A merged row is gone and a "different" verdict is in `not_duplicates`, so neither is a candidate again. |

## The retry ladder

Most events have no stream link at 07:02. The sweep opens a watch
(`stream_watches`, unique on `(event_id, watch_day)`) on every event it could
not resolve, and `live-due` re-asks:

| This day | Next attempt |
| --- | --- |
| has a stored start time still ahead | at that start |
| no start time, or it has passed | in `STREAM_RETRY_HOURS` (3) |

- The start time is this day's `event_streams.starts_at`. The sweep stores its
  answers before seeding watches, so an hour found this run is used at once.
- It gives up at `STREAM_DEADLINE_HOUR` (20:00) at the venue, except for an
  event starting at or after that hour. An event with no `timezone` uses UTC.
- A failed run closes no watch but defers it one interval.
- The "anything due?" query runs **before** the lock. Otherwise an idle tick
  would hold the lock and make the 07:02 sweep stand down (`watches.work_waiting`).

## The broadcast lifecycle

Once a stream is known, `live-state` follows it with no agent: one GET per
broadcast, reading the JSON a YouTube watch page embeds (`startTimestamp` or
the offline slate's scheduled time, `isLiveNow`, `endTimestamp`). Every
broadcast is its own row and is probed on its own. A day's phase is an answer
about all its rows (`render.phase_of_day`): live while any part is live,
finished when all have ended.

| Phase | When | The post shows |
| --- | --- | --- |
| `scheduled` | default | the links, no headline |
| `starting_soon` | within an hour of a known start, until `missed` | the same |
| `live` | a part has been seen live | 🔴 LIVE NOW |
| `finished` | every part has ended | ✅ Finished — replay available |
| `missed` | see below | the link is removed |

**Only observed phases have copy.** A post makes no predictions: no countdown
(it would rewrite the post every tick) and no "starts in an hour".

**Write-once.** `live_at` and `ended_at` are never cleared
(`streams.record_broadcast`). The probe returns nothing for a timeout, a 404 or
a changed page alike, so one failed request cannot walk LIVE NOW back.

**`missed`: a broadcast that never started.** A channel can stream to its
default key and leave the scheduled video dark forever. A row is `missed` only
when all of these hold:

- it is a stored row with a permanent YouTube URL (not a check's link, not a
  `/@handle/live` alias, not Facebook);
- it has a known start, is `STREAM_MISSED_AFTER_HOURS` past it, and has no
  `live_at`;
- a probe **read the page** after that deadline (`last_probed_at`). A page that
  would not load is not evidence, so the link stays.

Then `live-state` looks for what aired instead: it reads the channel's tab once
(`ytchannel.aired_on`) and keeps whatever went live or ended within the day at
the venue. The match is on channel and time, never title. It stops once any part
of the day has a `live_at`, and once the venue's date is more than a day past.

**How the post moves** (`publish.update_day`): every change is a silent
`editMessageText`, except **going live** and **a new day of the run**, which
delete and re-send so readers are notified. The chapter comments under the post
are re-sent with it (`docs/telegram.md`). `telegram_posts.stream_phase` and
`post_day` record what the message shows, so each crossing fires once.

**The end of the run.** When `render.run_is_over` holds, the post becomes its
final version, always by an edit:

| The last day | Goes final on |
| --- | --- |
| broadcast, and the probe saw it end | that tick |
| never streamed | the first tick after the calendar passes it |
| broadcast, but nothing could close it | the settle-window close below |

**The settle window.** `live-state` and `post-today --refresh` keep an event in
view for `STREAM_SETTLE_DAYS` (1, max 7) days past its last day. Otherwise a
stream still open when the run ends is never closed and its post says LIVE NOW
forever. At the end of the window `live-state` closes every still-open row of
the event itself and logs `closed <event> unheard`. `stream-end` does the same
by hand. Results published after the window reach no post.

## Changing it

Edit `docker/crontab` and restart. To shift everything, set `TZ` instead; the
spacing between jobs is deliberate.

```
docker compose --profile cron exec app cat /etc/wsnotifier/crontab   # what is scheduled
docker compose --profile cron logs app                               # what has run
```
