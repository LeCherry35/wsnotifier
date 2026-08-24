# TODO

Features deliberately left out of the two pipelines that run today
(`docs/pipeline.md`, `docs/livestream.md`) and the sender that now exists
(`docs/telegram.md`). Roughly in dependency order — each of
the first three unblocks the ones under it. The remaining *build* work, the app
container and its cron, is `docs/plan.md`.

## Re-sighting: act on `changed_events` and `verified_unchanged`

The research skill already returns both arrays; the ingest counts them and drops
them. Needs an Alembic revision adding `last_seen_at` (and whatever the staleness
work below settles on) to `events`, plus the `UPDATE ... SET last_seen_at = now()
WHERE id = ANY(...)` for the union of both arrays.

Two semantic errors become possible here that JSON Schema cannot catch, so the
ingest has to handle them: an id the agent returns that is **not** in the
exported known set (hallucinated or stale — drop it and count it on the report
row, do not abort the run), and an id appearing in **both** arrays, which
SKILL.md forbids (count it as changed).

Until this lands, an existing row is never touched again after the run that
created it.

## Staleness detection

Events absent from all three arrays for N consecutive runs should be flagged in
the run summary as possibly stale or cancelled. Needs a `missed_runs` column,
incremented for every exported id not sighted this run and reset to 0 on
sighting. Depends on the re-sighting work above.

**This needs a guard before it is safe to act on.** If the WWA ICS feed 500s for
a day, every WWA event looks absent and the whole set gets marked stale. Two
options, and the second is better:

- Ratio guard, pure Python: if fewer than half the exported events were sighted
  this run, skip the increment entirely and record `staleness_skipped` on the
  report row. Cheap, no contract change, but blunt.
- Add a structured `failed_sources` array to the skill's output schema (see
  below) and skip the increment only for events whose `source_url` host is in
  it. Precise, but it changes the agent contract.

Right now the failed-source information exists **only** as prose inside
`report.comment`, which is not machine-readable — which is why this is deferred
rather than approximated.

## `failed_sources` in the skill output schema

Add a third key to `report` in
`.claude/skills/wakesurf-event-research/reference/schema.json`: an array of
`{name, url, reason}` for every registry entry the run could not read. SKILL.md
§2 already tells the agent to note unreachable and stale sources; today that
observation only survives as prose. Makes staleness detection precise, and makes
"the WWA feed has been down for a week" a query instead of a reading exercise.

## `wakesurf-event-verify` skill

The research skill deliberately emits only *ids* in `changed_events` — no diff —
to keep the daily pass cheap. The planned second skill runs as a separate agent
call after ingest: it receives the changed rows from the DB, re-fetches each
event's `source_url`, and returns full updated records that the pipeline writes
back by id. Event-at-a-time re-extraction, focused, and only for events that
actually moved.

Depends on re-sighting above (nothing marks rows as changed until then).

## Store the livestream check's answers

`wsnotifier live` prints its result and forgets it (`docs/livestream.md`). The
answers are worth keeping, and there are two separate things to keep:

- **A `stream_checks` table**, one row per event per check: `stream_status`,
  `stored_url_status`, the links as JSONB, the run's timestamp. Makes "which
  events have never had a stream found" and "how often does the Dubai organiser's
  site fail" queries instead of a reading exercise, and gives the notifier
  something to post from.
- **Refreshing `events.livestream_url`** when a check comes back `confirmed`
  with a stream link, or clears it when `stored_url_status` is `dead`. This is
  the same write-back problem as the re-sighting work above and shares its
  hazard: an agent that misreads one page should not be able to wipe a good
  stored link. Safest shape is probably to write only on `confirmed`, never to
  null a link on a single `dead`, and to require two consecutive `dead` readings
  before clearing.

Neither is worth building until a few real runs show how the statuses actually
come back — in particular how often `likely` is right.

## Telegram — operator summary

**The sender exists** (`docs/telegram.md`): `publish.send_text(session, cfg, body)`
posts and records. What is left is the formatter and the call site — render
`report.comment`, `report.suggested_sources`, the counts and the exit code into a
message, and send it from `cli.py:_run_locked` after `_close_report()`.

Two decisions it needs. It should go to the **operator's private chat, not the
channel**, which means a third setting (`TELEGRAM_OPERATOR_CHAT_ID`) — a numeric
id the operator gets by messaging the bot once. And it must be **non-fatal**: a
Telegram outage cannot be allowed to turn an `ok` run into a failure, so it wants
the same log-and-continue treatment as `_prefetch_iwwf`.

## Telegram — channel publishing

Mostly built (`docs/telegram.md`). The three channel posts — the period digest,
the Monday roundup and the day-of post — the `telegram_posts` table and the
three partial unique indexes that make double-publishing impossible are all in
place, and `wsnotifier post-event <uuid>` still publishes one event by hand.

What is left is the automatic half:

- **Call it from the pipeline.** After a successful ingest, post the week's
  roundup on a Monday; after a livestream check, post the day's events. All of
  `publish_day`, `publish_week` and `publish_event` are idempotent and return
  `(row, was_new)`, so either loop can be unconditional. Today all of them are
  hand-run commands.

  `post-today` reads the check's JSON output directly, which is why it must run
  right after `live`: the file is overwritten by the next check. Storing the
  answers (above) would remove that ordering constraint.
- **Pace the batch.** Telegram allows roughly twenty messages a minute to one
  channel; a run that discovers ten events would fire ten sends back to back. A
  sleep between them, or a queue drained a few per tick.
- **Schedule the three posts.** `post-digest`, `post-week` and `post-today` are
  built; the cron that fires them is not, and belongs with the app container in
  `docs/plan.md`. `post-week` and `post-today` are keyed on the week and the day,
  so a tick that fires twice is harmless. `post-digest` is not keyed on anything
  and sends every time it runs, which is right for a roundup and wrong for an
  hourly cron - it wants a deliberate cadence.
- **Posting when dates change** needs the re-sighting work and the verify skill
  above, since `changed_events` carries ids and no diff. A day-of post already
  reflects whatever the row says on the day, so this matters most for the
  roundups.
- **Editing a published post** — `editMessageText` against the stored
  `message_id`, when an event moves after a roundup went out. `content_hash` is
  on the row so a later pass can tell whether the rendered post has actually
  changed.

`CHANNEL_LANGUAGE` is still deferred, and deliberately: every source publishes in
English and `name_en` is null on every stored event.

## Deterministic duplicate guard

The current design trusts the agent's name/country/date matching completely, so
a single missed match inserts a duplicate row silently, and the daily export is
the only thing standing between the DB and re-inserting everything. A natural-key
check on insert — normalized `name` + `country` + `start_date` within a few days
— would either quarantine suspected duplicates for review or reject them
outright. Worth adding once there is enough run history to see how often the
agent actually misses.
