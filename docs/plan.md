# wsnotifier — the schedule

## Where the build stands

The deterministic core is done and committed: models and the Alembic revisions,
and the six steps `export → prefetch → agent → validate → ingest → report row`,
wired together by `wsnotifier research` and each available as its own
subcommand. `docs/pipeline.md` describes what runs; `docs/iwwf.md` covers the
prefetch.

The read-only livestream check is built too — `wsnotifier live`, the
`wakesurf-livestream-check` skill, `docs/livestream.md`. It needs no schema
change and no migration, because it writes nothing.

The Telegram sender is built — the channel posts, the `telegram_posts` table,
`docs/telegram.md`.

**The container and its cron are now built as well**, which is what this
document used to be a plan for. `docker/Dockerfile`, `docker/crontab`, the `app`
service in `compose.yaml`, `docs/deploy.md` for a first deployment and
`docker/README.md` as the operating guide afterwards.

## The schedule

| | When | What |
| --- | --- | --- |
| `wsnotifier research` | Fridays 06:00 | the research pipeline; the only job that calls the agent |
| `wsnotifier post-week` | Mondays 08:00 | the week's roundup |
| `wsnotifier post-digest --month` | the 1st, 09:00 | the calendar month's roundup, pinned |

Weekly rather than daily research, which is the decision this schedule turns on.
The agent is the only expensive step and event calendars move on the order of
weeks, not hours; a Friday run leaves working days either side of it if one
fails, and puts Monday's roundup three days downstream of fresh data.

`wsnotifier live` and `post-today` are deliberately **not** scheduled. They are
one job or neither — `post-today` reads the JSON `live` has just written — and
that pair is `docs/todo.md`.

## Container decisions

- **`app` sits behind a compose profile** (`profiles: [cron]`), so a bare
  `docker compose up -d` in development starts the database *only* and the
  Friday agent run never fires by surprise while you are working on the code.
  The full path is `docker compose --profile cron up -d --build`.
- **supercronic, not system cron.** It runs as PID 1 cleanly, logs to stdout
  where `docker logs` finds it, and inherits the container environment. Plain
  cron does not pass env vars to jobs, which is the usual way a containerized
  pipeline fails at 3am with an unset `DATABASE_URL`. Pinned by sha256.
- **A non-root user, and that is load-bearing.** The CLI refuses
  `--permission-mode bypassPermissions` as root and `agent.py` passes it on
  every call (`docs/command.md` says why it has to), so as root the Friday job
  would fail every week.
- **The cron calls the commands; nothing calls the sender in-process.** Wiring
  `publish` into `_run_locked` is still `docs/todo.md`. Scheduling the built
  commands was the smaller change and needed the same idempotency guarantees,
  which the period indexes already gave.
- **Every job is idempotent**, so a tick that fires twice costs nothing:
  `research` takes the advisory lock and records a `locked_out` report rather
  than double-inserting, `post-week` is keyed on the week's Monday, and
  `post-digest --month` on the month's 1st. That last one is why `--month`
  exists as a mode rather than the cron passing `--days 31`: a rolling window
  is not keyed, and a monthly cron that fires twice would post twice.
- **The db service stays as it is**: loopback-only publishing so the database is
  not exposed to the LAN, on host port 5433 so it cannot collide with a native
  Postgres already holding 5432.

## Credentials

The one manual step, and the part this document flagged as unsettled before the
container existed. It is settled by `claude setup-token`, which mints a
long-lived subscription token; that goes in the remote host's `.env` as
`CLAUDE_CODE_OAUTH_TOKEN` and reaches the agent through `env_file` — `agent.py`
strips `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` and leaves this one alone,
so no code changed.

**The decision this turns on is browsers.** `claude login` completes an OAuth
flow, and a remote host has nowhere to complete one. `setup-token` moves that
requirement to a machine that has a browser, once, and reduces what the server
needs to a single string in an environment file. Copying `~/.claude/.credentials.json`
also works and the entrypoint still accepts it, but it is the fallback: the copy
and the original refresh independently from a shared starting point and
eventually diverge, and re-seeding after that needs a logged-in machine again.

`/home/wsn/.claude` is a named volume now rather than a bind mount — it holds
the CLI's own session state, not credentials, and nothing on the host reads it.

## Environment

`DATABASE_URL` is the only thing that differs between environments — nothing in
the code branches on dev vs prod, and there is no second config path. The `app`
service sets the container's value in `compose.yaml`, overriding whatever `.env`
carries for the host.

From Windows, use `127.0.0.1`, never `localhost`: the published port is IPv4-only
and `localhost` resolves to `::1` first, which stalls every connection for
minutes before it falls back.

## Verification still outstanding

1. **A live end-to-end `wsnotifier research`.** Never yet completed — no report row
   carries an `agent_exit_code`. With 10 events already stored, the agent should
   return most of them as `verified_unchanged` ids rather than as `new_events`,
   and `events` should stay at 10 plus whatever is genuinely new. **That row
   count is the real test of this build** — it is the only evidence the
   export → match → ignore loop actually prevents duplicates.
2. **The image has never been built.** The Docker daemon was down when the
   container was written, so `docker compose --profile cron build` has not run
   once. Everything in `docker/` is unexercised: the Node copy, the supercronic
   checksum, the `pip install`, the entrypoint.

3. **`docker compose --profile cron up -d --build`,** then wait out one tick:
   confirm the job fires with a populated environment, that `alembic upgrade
   head` ran, and that output reaches `docker logs`. The cheapest first tick is
   a temporary `* * * * * wsnotifier telegram-check` line in the crontab —
   it exercises the environment and the network without spending an agent run.

4. **The token actually authenticating the agent.** Set
   `CLAUDE_CODE_OAUTH_TOKEN` in the host's `.env`, then
   `docker compose --profile cron exec app claude -p 'reply with the single word ok'`.
   A real but tiny agent call; if it answers, Friday will authenticate.
5. **`select * from reports order by id desc limit 5`** afterwards — statuses,
   counts, cost.
6. **A live `wsnotifier live` on a day with events running.** Attempted once,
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
