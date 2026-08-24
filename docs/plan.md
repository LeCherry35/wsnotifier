# wsnotifier — remaining build: containers and the daily cron

## Where the build stands

The deterministic core is done and committed: models and the first Alembic
revision, and the six steps `export → prefetch → agent → validate → ingest →
report row`, wired together by `wsnotifier run` and each available as its own
subcommand. `docs/pipeline.md` describes what runs; `docs/iwwf.md` covers the
prefetch. The tests pass against the configured Postgres, `compare_metadata`
against the live database returns an empty diff, and the real 2026-08-20 agent
output ingests to 10 rows with a matching report row.

The read-only livestream check is built too — `wsnotifier live`, the
`wakesurf-livestream-check` skill, `docs/livestream.md`. It needs no schema
change and no migration, because it writes nothing.

What is left is the thing that makes these *daily* pipelines rather than commands
someone types: the app container, and cron inside it.

The Telegram sender is built too — the three channel posts (`post-digest`,
`post-week`, `post-today`), the `telegram_posts` table, `docs/telegram.md` — but
nothing calls it automatically yet, so it adds no container requirement beyond
two environment variables and three optional ones. Scheduling those three posts
is the cron's job, and the reason this document matters. 205 tests now.

Deferred features — wiring Telegram into the two pipelines, re-sighting,
staleness, the verify skill, a deterministic dedup guard, storing the livestream
check's answers — are `docs/todo.md`, not this document.

## Container decisions

- **`app` sits behind a compose profile** (`profiles: [cron]`), so a bare
  `docker compose up -d` in development starts the database *only* and the daily
  agent run never fires by surprise while you are working on the code. The full
  path is `docker compose --profile cron up`.
- **supercronic, not system cron.** It runs as PID 1 cleanly, logs to stdout
  where `docker logs` finds it, and inherits the container environment. Plain
  cron does not pass env vars to jobs, which is the usual way a containerized
  pipeline fails at 3am with an unset `DATABASE_URL`.
- **Two jobs in the crontab, not one.** `wsnotifier run` finds events;
  `wsnotifier live` checks today's streams. They take different advisory locks
  and can overlap safely, but the check should be scheduled *after* the research
  run so an event added this morning is checked the same day. The check
  short-circuits without an agent call when nothing is running, so a daily tick
  is cheap.
- **`--permission-mode bypassPermissions`** (already in `agent.py`) matters most
  here. `settings.local.json` allowlists WebFetch on three domains only, SKILL.md
  section 3 reaches arbitrary domains, and headless `-p` cannot prompt — without
  it the open search is silently denied and the run under-reports. Safe in a
  container whose only writes are its own handoff files.
- **The db service stays as it is**: loopback-only publishing so the database is
  not exposed to the LAN, on host port 5433 so it cannot collide with a native
  Postgres already holding 5432.

## Files to add

```
docker/
  Dockerfile
  crontab
compose.yaml                      # add the `app` service (db already exists)
```

**`Dockerfile`** — `python:3.12-slim`, Node plus
`npm i -g @anthropic-ai/claude-code`, supercronic, the project installed.

**`app` service** — built from `docker/Dockerfile`,
`depends_on: {db: {condition: service_healthy}}`, `profiles: [cron]`,
bind-mounting `sources.yaml` and `.claude/` read-only plus a writable dir for the
JSON handoffs (`WORK_DIR`). Entrypoint runs `alembic upgrade head`, then starts
supercronic.

The container needs the subscription credentials `claude login` wrote, not an API
key — mounting them is the one genuinely fiddly part of this phase, and worth
settling before the Dockerfile is written.

## Environment

`DATABASE_URL` is the only thing that differs between environments — nothing in
the code branches on dev vs prod, and there is no second config path. All three
lines are already in `.env.example`; the container one is
`postgresql+psycopg://wsn:...@db:5432/wsnotifier`.

From Windows, use `127.0.0.1`, never `localhost`: the published port is IPv4-only
and `localhost` resolves to `::1` first, which stalls every connection for
minutes before it falls back.

## Verification still outstanding

1. **A live end-to-end `wsnotifier run`.** Never yet completed — no report row
   carries an `agent_exit_code`. With 10 events already stored, the agent should
   return most of them as `verified_unchanged` ids rather than as `new_events`,
   and `events` should stay at 10 plus whatever is genuinely new. **That row
   count is the real test of this build** — it is the only evidence the
   export → match → ignore loop actually prevents duplicates.
2. **`docker compose --profile cron up`,** then wait out one tick: confirm the
   job fires with a populated environment, that `alembic upgrade head` ran, and
   that output reaches `docker logs`.
3. **`select * from reports order by id desc limit 5`** afterwards — statuses,
   counts, cost.
4. **A live `wsnotifier live` on a day with events running.** Attempted once,
   2026-08-21 22:00 UTC: the agent read a test fixture instead of its input and
   the run failed validation, which is written up in `docs/livestream.md`. The
   deterministic halves are verified against the dev database — four events
   exported for that day, and both EMS detail pages fetched clean through
   `attach_source_text` — but no agent has yet answered the livestream question
   about a real event.

   What to watch for on the retry: the id cross-check passing, one entry per
   exported event; the events actually being the ones in the export, not
   fixtures; and `stream_status` used honestly, in particular `unreachable`
   showing up for sources that failed rather than everything collapsing into
   `none_found`.
