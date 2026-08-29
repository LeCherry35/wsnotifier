# The schedule

Everything the container runs on a clock. One file: `docker/crontab`, read by
supercronic, started by `docker/entrypoint.sh`.

Hours are the container's local time — `TZ` from the environment, UTC unless
`.env` sets one. Two things do **not** move with `TZ`: which events count as
"today" is always UTC, and `STREAM_DEADLINE_HOUR` is always read at the venue.

| When | Job | What it does |
| --- | --- | --- |
| Fri 06:00 | `research` | Finds events. The only job that calls the agent on a fixed schedule, and the only one that costs money. |
| Mon 08:00 | `post-week` | Posts everything on the water Mon–Sun, carry-overs marked. |
| 1st 09:00 | `post-digest --month` | Posts and pins the calendar month. Unpins the roundup it replaces. |
| Daily 07:00 | `live && post-today` | Checks today's events for a stream, then posts one message per event running. |
| Every 15 min | `live-due && post-today --refresh` | Re-checks the events that had no stream link yet, and re-sends only the posts whose text changed. |

`source` — the platform survey — is not scheduled. Platforms enter the
`resources` table when an operator decides they should (`docs/resources.md`).

## Why these hours

- **Friday, not the weekend**, so a failed research run has working days either
  side of it, and Monday's roundup is three days downstream of fresh data.
- **08:00 for the week**, so it never races a research run retried by hand over
  the weekend.
- **09:00 for the month**, an hour after the week. Twelve times a year the 1st
  *is* a Monday; an hour apart keeps both legible in the channel and well inside
  Telegram's rate limit.
- **07:00 for the day-of pair**, not 06:00, so the daily check never starts in
  the same minute as Friday's research. They hold different locks and would not
  block each other — they would just call the agent at once for no reason.

## `&&`, not `;`

The two day-of lines are one job or neither. `post-today` reads the JSON file
`live` has just written, so a `post-today` that ran after a failed check would
publish yesterday's stream links.

## Why nothing needs a "already ran today" flag

Every job is idempotent on its own terms, so a tick that fires twice, a
container restarted mid-morning, and a manual re-run all cost nothing.

| Job | What makes a second run a no-op |
| --- | --- |
| `research` | Takes an advisory lock; a second run records a `locked_out` report rather than double-inserting. |
| `post-week` | Keyed on the week's Monday. |
| `post-digest --month` | Keyed on the month's 1st. |
| `live` | Takes its own lock; a watch is keyed on (event, day), so a second sweep re-opens nothing. |
| `live-due` | Shares that lock, and acts only on watches whose own clock says they are due. |
| `post-today` | Keyed on the event and the day. `--refresh` re-sends only a post whose text has actually changed. |

## The retry ladder

A stream link is the one fact about a competition that reliably does *not* exist
in the morning. So the 07:00 sweep opens a **watch** on every event it could not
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
an instant already, because the check emits an offset or emits nothing.

A failed run closes no watch — the question is still open — but does defer it by
one interval, so a broken agent costs one ladder's worth of calls instead of one
every fifteen minutes until the deadline.

Almost every tick does nothing, and that is what makes a quarter-hourly schedule
affordable: with no watch due, `live-due` is one indexed query and no agent call
at all.

## Changing it

Edit `docker/crontab` and restart. The spacing between jobs is deliberate —
moving one hour at a time breaks it. To shift everything, set `TZ` in `.env`
instead.

```
docker compose --profile cron exec app cat /etc/wsnotifier/crontab   # what is running
docker compose --profile cron logs app                               # what has run
```
