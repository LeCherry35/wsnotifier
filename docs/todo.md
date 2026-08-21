# TODO

Features deliberately left out of the pipeline that runs today (`docs/pipeline.md`).
Roughly in dependency order — each of the first three unblocks the ones under it.
The remaining *build* work, the app container and its cron, is `docs/plan.md`.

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

## Telegram — operator summary

Forward `report.comment` and `report.suggested_sources` from the `reports` row
to the operator's private chat, with the run's counts and exit code. Straightforward once `reports` exists — it is a formatter plus one HTTP
call, and the data is already being stored.

## Telegram — channel publishing

The actual notifier, and the largest remaining piece. Render events into channel
posts in `CHANNEL_LANGUAGE` and post them, with per-event post tracking so
nothing is ever published twice, plus a decision on what triggers a post: new
events only, or also events whose dates changed (which depends on the verify
skill above). Needs its own table for sent posts (event id, message id, posted
at, content hash).

## Deterministic duplicate guard

The current design trusts the agent's name/country/date matching completely, so
a single missed match inserts a duplicate row silently, and the daily export is
the only thing standing between the DB and re-inserting everything. A natural-key
check on insert — normalized `name` + `country` + `start_date` within a few days
— would either quarantine suspected duplicates for review or reject them
outright. Worth adding once there is enough run history to see how often the
agent actually misses.
