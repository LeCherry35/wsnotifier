# TODO

Features deliberately left out of the three pipelines that run today
(`docs/pipeline.md`, `docs/livestream.md`, `docs/resources.md`) and the sender
that now exists (`docs/telegram.md`). Roughly in dependency order — each of the first few
unblocks the ones under it.

The app container and its cron are **built** — `docker/README.md`,
`docs/plan.md`. What is left there is verification, not construction.

## Schedule the day-of pair

`wsnotifier live` and `post-today` are built, idempotent, and the only part of
the channel that is still hand-run. They are one cron job or neither:
`post-today` reads the `livestream-output.json` that `live` has just written, and
the next check overwrites it.

```
0 7 * * *  wsnotifier live && wsnotifier post-today
```

is most of it. Two things to settle before adding that line.

**Daily, against weekly research.** The check is cheap on days with no events -
it short-circuits without an agent call - but it *is* an agent call on days with
them, and research now runs weekly rather than daily. A daily check against a
weekly refresh is a defensible split, since a stream link appears days after the
event does, but it is a decision rather than an oversight.

**It runs before Friday's research on Fridays.** At 07:00 it would check events
the 06:00 run may have just discovered, which is the right order, but only if the
research job has finished - and it holds a different advisory lock, so nothing
enforces the ordering. Either space them further apart or accept that a
Friday-discovered event running that same day is missed until Saturday.

Storing the check's answers (below) removes the ordering constraint between the
two commands entirely, which is the better fix and the reason this is not just
one crontab line.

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

## Wire the resource survey into the livestream check

**The survey is built** (`docs/resources.md`) and **the research pipeline already
reads it**: `wsnotifier/registry.py` joins `sources.yaml` against the table and
hands the research agent the result, so a collector gets the verified feed URL
and the known 403 instead of re-deriving both from prose. That half is done.

The other consumer is the one the table was designed for, and it is blocked.
`wsnotifier live` works out where a platform keeps its stream links from scratch,
for every event, on every run. `stream_link_location`, `stream_platforms`,
`stream_channel_url` and `stream_lead_time` are exactly that knowledge, already
written down — and `stream_lead_time` is what turns "found nothing" into "found
nothing, and it is three days early here, so that means nothing".

**What blocks it is that the two tables are not joined.** `events` has no
`resource_id`, and nothing at ingest works out which platform an event came from.
Two options:

- Match `events.source_url`'s host against `resources.source_url`'s host at query
  time. No schema change, wrong whenever one organisation runs two platforms on
  one domain or one platform on two.
- An FK on `events`, filled at ingest by the same URL matching
  `registry.py:match_key` already does, with the research skill left out of it
  entirely. Precise and queryable; needs a migration and a rule for events whose
  platform is not in the table (null, and a count on the report row).

The second is better. Neither is worth building until the table has rows to join
against.

Note that the research pipeline's projection deliberately **withholds** the
`stream_*` columns (`registry.py:PROJECTED_FIELDS`): an event collector handed a
platform's standing channel puts it in the event's `livestream_url`. The
livestream check is the consumer that should see them.

## Feed `suggested_sources` into the resource survey

The research skill emits `report.suggested_sources` — name, URL and a one-line
note per platform it thinks is worth adding. Ingest drops it into a JSONB column
that nothing reads, which the operator is supposed to check by hand.

That is now a dead end with an obvious next hop: a suggested source is a platform
to survey. The resource run should read the recent research runs'
`suggested_sources` as extra lanes, so a platform discovered by the event
pipeline gets described by the resource pipeline without an operator retyping it
into `sources.yaml`.

It stays a survey input, not a registry entry — the registry is the human floor
and nothing automatic should write it (`docs/resources.md`).

## Extra research lanes from the table

Once the table has real rows: `active = true AND trust = 'high'` and not in the
registry, capped at N, appended to the research run as **lower-priority** lanes
after the registry ones.

The rule that must hold is the one `registry.py` enforces today — the registry
decides the floor and the table can only add. A cap and a trust filter are what
keep "the table can only add" from meaning "the table can add forty lanes to the
one expensive job".

Depends on nothing but rows. It is deferred because a table with two rows in it
has nothing to add.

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

Mostly built (`docs/telegram.md`). The channel posts — the monthly roundup, the
Monday roundup and the day-of post — the `telegram_posts` table and the partial
unique indexes that make double-publishing impossible are all in place, two of
the three are on cron (`docker/crontab`), and `wsnotifier post-event <uuid>`
still publishes one event by hand.

What is left:

- **Call it from the pipeline**, rather than from cron. The container now fires
  `post-week` and `post-digest --month` as commands on their own schedule, which
  is the cheap version and works. The in-process version is different: after a
  successful ingest, post the week's roundup on a Monday; after a livestream
  check, post the day's events. All of `publish_day`, `publish_week` and
  `publish_event` are idempotent and return `(row, was_new)`, so either loop can
  be unconditional.

  What that buys over the crontab is ordering — a roundup that cannot go out
  before the ingest that fills it — and it is the only way `post-today` gets
  scheduled without the `live && post-today` coupling, since `post-today` reads
  the check's JSON output directly and the file is overwritten by the next
  check. Storing the answers (above) would remove that constraint too.
- **Pace the batch.** Telegram allows roughly twenty messages a minute to one
  channel; a run that discovers ten events would fire ten sends back to back. A
  sleep between them, or a queue drained a few per tick.
- **~~Schedule the three posts.~~** Done for two of them: `docker/crontab` fires
  `post-week` on Mondays and `post-digest --month` on the 1st. `post-digest`
  gained the `--month` mode precisely because the rolling `--days` window is not
  keyed on anything and sends every time it runs - right for an ad-hoc roundup,
  wrong for a cron. The calendar-month form is keyed on the month's 1st and so
  is safe to fire twice.

  `post-today` is still unscheduled, and is the item below.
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
