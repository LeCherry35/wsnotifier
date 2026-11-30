# The schedule

Everything the container runs on a clock: `docker/crontab`, a template filled
from `CRON_*` variables at container start (§ *Changing it*), read by supercronic.
The table shows the defaults. Hours are the container's `TZ` (UTC unless `.env` sets one; leave it unset, the
roundups are meant for UTC's Monday midnight). Three things ignore `TZ`: which
events `live` checks is UTC's "today"; which day an event's post is about is the
date at its venue; and `STREAM_DEADLINE_HOUR` and `IWWF_RESULTS_HOUR` are read
at the venue.

| When | Job | What it does |
| --- | --- | --- |
| Thu + Sun 06:00 | `research` | Finds events. Always calls the agent; the day-of jobs call it only when there is something to check. |
| Mon + Fri 06:00 | `wsdb-audit` | One random rider's bio and the rider most like them, read by the agent through the wsdb MCP server; whatever read wrong on the way. Always one message to the notifications chat. |
| Daily 04:40 | `record-results --all` | Riders and podiums of CWSA and Rideline (WWA) events that ended in the last 30 days, once posted; a Rideline table replaces an agent's podium; edits their final posts. No agent. |
| Sun 21:00 | `results --all` | Retries finished events no scraper covers (not IWWF-coded ones) by the agent; edits their final posts. |
| Daily 12:00 | `results --yesterday` | Every event that ended yesterday without results: IWWF read once more, CWSA's page, Rideline, the agent for the rest; one alert lists what is still missing. |
| Sun 22:00 | `dedupe` | Merges duplicate riders, places and events, adds aliases. Calls the agent only for pairs not judged before. |
| Daily 05:50 | `agent-ping` | One trivial agent call on each worker; alerts if the token expired, the subscription is spent or a worker is down. |
| Mon 00:01 | `post-month ; post-week` | Edits the pinned next-30-days roundup if it is still the last post, else posts and pins a new one and unpins the old; then posts everything on the water Mon–Sun. |
| Daily 07:02 | `live && iwwfea && post-today` | Checks today's events for streams, reads iwwfed-ea.net, sends any post still missing. |
| Every 15 min | `live-due ; iwwfea && post-today --refresh` | Searches for a stream when a day begins at its venue with none, re-checks events with no stream yet, re-reads iwwfed-ea.net; sends each event's post at midnight at its venue, sends it again on each new day there, edits it in between. |
| :13 and :43 | `stream-times` | Asks the YouTube Data API when each stored broadcast began and ended, files it under the day it aired, and marks the ones on air. No agent; asks nothing without `YOUTUBE_API_KEY`. |
| Daily 08:30 | `review-feed` | Reads the channel's last 7 days (newest 30 posts at most) for duplicates, drift from `telegram_posts` and mistakes; alerts if the review fails and merges duplicate events. No agent if nothing was posted in 24 hours and the channel matches the database. |

`source` is never scheduled (`docs/resources.md`).

## Why these hours

The reasoning behind the defaults; a changed schedule gives these up.

- **Research Thu + Sun**: nothing waits more than four days to be found, and
  Monday's roundups use data from the day before.
- **Roundups Monday 00:01, one line**: the week begins in UTC. Month first,
  then week, in one line so the order does not depend on two clocks: Telegram
  appends, so the week lands below the month; the month is the long view and
  the one pinned. `;` between them: a failed month does not skip the week.
  The 00:15 tick then moves every running event's post below both.
- **`results --all` and `dedupe` Sunday evening**: before the roundups, so a
  duplicate event is one row by the time they list it.
- **`record-results` daily at 04:40**: CWSA posts results, and Rideline
  finalizes scores, days to weeks after an event, after `post-today --refresh`
  has stopped looking; before Sunday's `results`, so a CWSA event is never
  handed to the agent.
- **`results --yesterday` at 12:00**: the IWWF file and the CWSA table have had
  the night and the morning to appear, so what is missing by then is worth an
  alert. The Sunday run retries the agent's misses up to 30 days.
- **`review-feed` at 08:30**: after Monday's roundups and the 07:02 stream
  check.
- **`wsdb-audit` Mon + Fri 06:00**: research's hour on the two days it does not
  run, so the two never compete for agent-no-web's one slot; three and four
  days apart, like research.
- **07:02, not 06:00 or :00**: the sweep never starts in the same minute as
  research, nor as a quarter-hourly tick it shares a lock with.
- **`stream-times` at :13 and :43**: two minutes before a refresh tick, so that
  tick posts what it learned. Half-hourly is the whole cost of LIVE NOW being
  right to within half an hour: 48 quota units a day of 10,000, plus two per
  run that rechecks a live broadcast with no viewers. Such a run takes about 10
  minutes, so the :30 or :00 tick posts its result instead. On its own line,
  not in the tick's chain: it shares no lock with the check and must not delay
  a post.
- **No hour for the day-of posts**: an event's day is the date at its venue
  (`publish.local_day`; UTC when no `timezone` is stored), so the quarter-hourly
  tick sends and moves each post at that venue's midnight.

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
| `post-month`, `post-week` | Keyed on the week's Monday; a roundup edited or left in place is re-keyed to it. |
| `live` | Exits 0 if today already has a finished sweep. Watches are unique on (event, day). A targeted run skips the check on purpose. |
| `live-due` | Acts only on watches that are due, checked before taking the lock. Opens a day's watch once: it is unique on (event, day). |
| `iwwfea` | `iwwf_ea_code` and `iwwf_ea_results_at` are write-once; an event with no code is asked once a day; results only on the last day from `IWWF_RESULTS_HOUR` (14:00) to midnight at the venue; a settled event is not asked again. |
| `stream-times` | Asks only about broadcasts with no `ended_at`; a row already on the day it began is left alone. |
| `post-today` | Keyed on the event: one live post for the whole run, moved rather than re-added. Sent again only for a new day or a roundup below it, each of which is true once. |
| `record-results` | Only events with `athletes_recorded_at` null, or the agent's podium when Rideline has the event; a CWSA page with no results, or Rideline scores not final, write nothing. Medals are replaced whole. |
| `results` | Only events with `results_source` null; a recorded event is not looked up again. A rerun of `--yesterday` sends its alert again. |
| `dedupe` | A merged row is gone and a "different" verdict is in `not_duplicates`, so neither is a candidate again. |
| `review-feed` | A rerun only adds a `review` row and an alert; what the first merged is gone. |
| `wsdb-audit` | Changes nothing. A rerun adds an `audit` row and a message about another rider: riders already audited are not picked again until all have been. |

## The retry ladder

A watch (`stream_watches`, unique on `(event_id, watch_day)`) is one event's
open stream question for one day. Two things open one:

- **The tick, when the day's post is made.** `live-due` starts by opening a
  watch, due at once, on every event running today at its venue whose day has
  no stream link and no watch (`watches.open_today`). So the tick at the
  venue's midnight searches first, and the `post-today --refresh` after it
  sends the post with what was found. A day already past the deadline hour is
  stored `expired` and not searched.
- **The 07:02 sweep**, on every event it could not resolve; a day the tick
  already watches is left alone.

`live-due` then re-asks:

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
- It gives up at `STREAM_DEADLINE_HOUR` (18:00) at the venue, except for a
  sweep's watch on an event starting at or after that hour. An event with no `timezone` uses UTC.
- A tick re-asks a lane only for an event whose export shows a video its last
  answer had not seen (`videos_seen`); the rest keep that answer. An
  `unreachable` answer is always re-asked.
- A failed run closes no watch but defers it one interval.
- The "anything due?" query runs **before** the lock. Otherwise an idle tick
  would hold the lock and make the 07:02 sweep stand down (`watches.work_waiting`).
  Opening the day's watches comes before it too.

## What the post says about a stream

Where to watch, never whether it is live: YouTube bot-walls the prod host
(`LOGIN_REQUIRED`), so no state or start time is printed. Each of today's
broadcasts is a line named by its title; layout in `render.py`.

**How the post moves** (`publish.update_day`): every change is an
`editMessageText` in place, except two that send the post again as a new
message, because a message cannot be moved and a running event belongs at the
foot of the channel:

- a new day of the run, at the venue's midnight (`telegram_posts.post_day`
  records the day shown, so that fires once);
- a roundup landing below the post (`publish.newest_roundup`). Monday's
  roundups go out at 00:01 UTC, hours after an Asian venue's midnight.

The message replaced is deleted, unless readers commented under it: then it is
left where it is, as it read (`docs/telegram.md` § *Chapter comments*). Chapter
comments follow the new post. Every send is without a notification.

**The end of the run.** Once the venue's date is past the last day, or on the
last day once iwwfed-ea.net has the results file (`render.run_is_over`), the
next refresh edits the post into its final version.
`post-today --refresh` keeps an event in view one day past its run for that.

## Changing it

Set the variables in `.env`, then `docker compose --profile cron up -d app` (no
rebuild). `docker/entrypoint.sh` fills `docker/crontab` with
`wsnotifier/schedule.py` into `/tmp/wsnotifier-crontab`. An unset or empty
variable is the default; a bad value stops the container at start, naming the
variable. To shift everything, set `TZ` instead.

| Line | Days (`CRON_<X>_DAYS`) | Time (`CRON_<X>_TIME`) |
| --- | --- | --- |
| `research` | `RESEARCH`: `THU,SUN` | `06:00` |
| `wsdb-audit` | `WSDB_AUDIT`: `MON,FRI` | `06:00` |
| `record-results --all` | `RECORD_RESULTS`: `DAILY` | `04:40` |
| `results --all` | `RESULTS_ALL`: `SUN` | `21:00` |
| `results --yesterday` | `RESULTS_YESTERDAY`: `DAILY` | `12:00` |
| `dedupe` | `DEDUPE`: `SUN` | `22:00` |
| `agent-ping` | `AGENT_PING`: `DAILY` | `05:50` |
| `post-month ; post-week` | `ROUNDUPS`: `MON` | `00:01` |
| `live && iwwfea && post-today` | `MORNING`: `DAILY` | `07:02` |
| `review-feed` | `REVIEW_FEED`: `DAILY` | `08:30` |

Days are `DAILY` or a comma list of `MON`…`SUN`; time is `HH:MM`, 24-hour, in
`TZ`. The two repeating lines: `CRON_TICK_EVERY_MINUTES` (15; must divide 60)
and `CRON_STREAM_TIMES_MINUTES` (`13,43`; minutes past each hour). A finished
file given as `CRONTAB` is used as is, with none of this.

Startup warns, without stopping, when:

- `research` and `wsdb-audit` start in the same minute on a shared day: both
  need agent-no-web's one slot, so one is `locked_out`;
- the roundups leave Monday: `post-week` always shows the Mon–Sun week it is
  posted in (`publish.week_bounds`), so a Friday roundup lists a week mostly
  over. An event found after the roundups is in no roundup until the next one;
  its day-of post still goes out at the venue's midnight.

```
docker compose --profile cron exec app cat /tmp/wsnotifier-crontab   # what is scheduled
docker compose --profile cron logs app                               # warnings, what has run
```
