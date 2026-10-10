# The schedule

Everything the container runs on a clock: `docker/crontab`, read by supercronic.
Hours are the container's `TZ` (UTC unless `.env` sets one). Two things ignore
`TZ`: which events count as "today" is always UTC, and `STREAM_DEADLINE_HOUR` and
`IWWF_RESULTS_HOUR` are read at the venue.

| When | Job | What it does |
| --- | --- | --- |
| Thu + Sun 06:00 | `research` | Finds events. Always calls the agent; the day-of jobs call it only when there is something to check. |
| Daily 04:40 | `record-results --all` | Riders and podiums of CWSA events that ended in the last 30 days, once posted; edits their final posts. No agent. |
| Mon 05:00 | `results --all` | Retries finished events no scraper covers (not IWWF-coded ones) by the agent; edits their final posts. |
| Daily 12:00 | `results --yesterday` | Every event that ended yesterday without results: IWWF read once more, CWSA's page, the agent for the rest; one alert lists what is still missing. |
| Mon 05:30 | `dedupe` | Merges duplicate riders, places and events, adds aliases. Calls the agent only for pairs not judged before. |
| Daily 05:50 | `agent-ping` | One trivial agent call on each worker; alerts if the token expired, the subscription is spent or a worker is down. |
| Mon 08:00 | `post-month` | Posts and pins the next 30 days, deletes the roundup it replaces. |
| Mon 08:10 | `post-week` | Posts everything on the water Mon–Sun. |
| Daily 07:02 | `live && iwwfea && post-today` | Checks today's events for streams, reads iwwfed-ea.net, sends one post per event running. |
| Every 15 min | `live-due ; iwwfea && post-today --refresh` | Re-checks events with no stream yet, re-reads iwwfed-ea.net, moves posts that changed. |
| Daily 08:30 | `review-feed` | Reads the channel's last 7 days (newest 30 posts at most) for duplicates, drift from `telegram_posts` and mistakes; alerts if the review fails and merges duplicate events. No agent if nothing was posted in 24 hours and the channel matches the database. |

`source` is never scheduled (`docs/resources.md`).

## Why these hours

- **Research Thu + Sun**: nothing waits more than four days to be found, and
  Monday's roundups use data from the day before.
- **Month at 08:00, week at 08:10**: Telegram appends, so the week lands below
  the month; the month is the long view and the one pinned.
- **`record-results` daily at 04:40**: CWSA posts results days to weeks after
  an event, after `post-today --refresh` has stopped looking; before Monday's
  `results`, so a CWSA event is never handed to the agent.
- **`results --yesterday` at 12:00**: the IWWF file and the CWSA table have had
  the night and the morning to appear, so what is missing by then is worth an
  alert. The Monday run retries the agent's misses up to 30 days.
- **`review-feed` at 08:30**: after every post a day can bring, the 07:02
  day-of posts and Monday's 08:00/08:10 roundups.
- **07:02, not 06:00 or :00**: the sweep never starts in the same minute as
  research, nor as a quarter-hourly tick it shares a lock with.

## `&&`, and the one `;`

- **Morning line**: `post-today` renders the rows `live` just stored, so it must
  not run after a failed check. A sweep that cannot get its lock exits non-zero
  for this reason; one that finds the day already swept exits 0.
- **After `live-due`, `;`**: it is the only job on the line that calls the
  agent. A failing retry must not stop the refresh.
- **`iwwfea` always exits 0**, which makes the `&&` after it safe. It sits in
  the morning line so the first post of the day already carries the start list.

## Why nothing needs a flag file

Each job reads the state it would otherwise duplicate, so a double fire, a
restart or a manual re-run costs nothing.

| Job | What makes a second run a no-op |
| --- | --- |
| `research` | Advisory lock; the loser records `locked_out`. |
| `post-month`, `post-week` | Keyed on the week's Monday. |
| `live` | Exits 0 if today already has a finished sweep. Watches are unique on (event, day). A targeted run skips the check on purpose. |
| `live-due` | Acts only on watches that are due, checked before taking the lock. |
| `iwwfea` | `iwwf_ea_code` and `iwwf_ea_results_at` are write-once; an event with no code is asked once a day; results only on the last day from `IWWF_RESULTS_HOUR` (14:00) to midnight at the venue; a settled event is not asked again. |
| `post-today` | Keyed on the event: one post for the whole run, moved rather than re-added. |
| `record-results` | Only events with `athletes_recorded_at` null; a CWSA page with no results yet writes nothing. |
| `results` | Only events with `results_source` null; a recorded event is not looked up again. A rerun of `--yesterday` sends its alert again. |
| `dedupe` | A merged row is gone and a "different" verdict is in `not_duplicates`, so neither is a candidate again. |
| `review-feed` | A rerun only adds a `review` row and an alert; what the first merged is gone. |

## The retry ladder

Most events have no stream link at 07:02. The sweep opens a watch
(`stream_watches`, unique on `(event_id, watch_day)`) on every event it could
not resolve, and `live-due` re-asks:

| This day | Next attempt |
| --- | --- |
| has a stored start time still ahead | at that start |
| no start time, or it has passed | in `STREAM_RETRY_HOURS` (3) |

- Resolved means a broadcast's own link: `confirmed` or `scheduled` with an
  `event_stream` link (`livestream.resolves_watch`). `likely` is not - it names
  a channel and links nothing - so it opens a watch and a tick answering it
  re-arms. So does a `scheduled` with an hour and no link.
- The start time is this day's `event_streams.starts_at`. The sweep stores its
  answers before seeding watches, so an hour found this run is used at once.
- It gives up at `STREAM_DEADLINE_HOUR` (20:00) at the venue, except for an
  event starting at or after that hour. An event with no `timezone` uses UTC.
- A tick re-asks a lane only for an event whose export shows a video its last
  answer had not seen (`videos_seen`); the rest keep that answer. An
  `unreachable` answer is always re-asked.
- A failed run closes no watch but defers it one interval.
- The "anything due?" query runs **before** the lock. Otherwise an idle tick
  would hold the lock and make the 07:02 sweep stand down (`watches.work_waiting`).

## What the post says about a stream

Where to watch, never whether it is live: YouTube bot-walls the prod host
(`LOGIN_REQUIRED`), so no state or start time is printed. Each of today's
broadcasts is a line named by its title; layout in `docs/telegram.md`.

**How the post moves** (`publish.update_day`): every change is a silent
`editMessageText`, except a new day of the run, which deletes and re-sends
(chapter comments follow it, `docs/telegram.md`). `telegram_posts.post_day`
records the day shown, so that fires once.

**The end of the run.** Once the venue's date is past the last day, or on the
last day once iwwfed-ea.net has the results file (`render.run_is_over`), the
next refresh edits the post into its final version.
`post-today --refresh` keeps an event in view one day past its run for that.

## Changing it

Edit `docker/crontab` and restart. To shift everything, set `TZ` instead; the
spacing between jobs is deliberate.

```
docker compose --profile cron exec app cat /etc/wsnotifier/crontab   # what is scheduled
docker compose --profile cron logs app                               # what has run
```
