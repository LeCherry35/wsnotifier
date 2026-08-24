# Pipeline

One run = export + prefetch + research + validate + ingest. Everything the LLM
touches ends at a single JSON file; everything before and after it is
deterministic Python.

This describes what the code does today. What is planned but not built is called
out inline and tracked in `docs/plan.md` (the remaining build) and
`docs/todo.md` (deferred features).

This file covers the research pipeline — the one that finds events and stores
them. There is a second, read-only one that asks where today's
competitions are being streamed: `wsnotifier live`, `docs/livestream.md`. It is
not scheduled yet (`docs/todo.md`). It shares this pipeline's database, config and agent
plumbing, and writes nothing.

## Topology

- **Postgres** — `compose.yaml` service `db`, named volume, published on
  `127.0.0.1:5433`. The only state store. Three tables: `events`, `reports`
  and `telegram_posts`.
- **The pipeline** — the `wsnotifier` package plus the `claude` CLI, the two
  skills, and `sources.yaml`.

A run is launched two ways. By hand it is Python on Windows against the compose
database, `wsnotifier research`. On a schedule it is the `app` container —
supercronic running `docker/crontab`, which fires `research` every **Friday at
06:00** and nothing else that costs money. `docs/deploy.md` puts it on a remote
host; `docker/README.md` is the operating guide.

The other three commands the container runs are Telegram's, not this pipeline's:
`post-week` on Mondays and `post-digest --month` on the 1st (`docs/telegram.md`).
`wsnotifier live` is still hand-run — `docs/todo.md`.

## Run sequence

`wsnotifier research` (`cli.py`). Each step is also its own subcommand, so any of
them can be run and inspected alone.

The name is the pipeline, not the schedule: `wsnotifier agent` is still step 5
on its own, for watching the one non-deterministic stage work.

1. **Config.** `config.py` turns the environment into a frozen dataclass and
   raises before anything else runs: `DATABASE_URL`, `LOOKAHEAD_DAYS` (required,
   no default — SKILL.md section 1.3 says never assume a value),
   `RUN_TIMEOUT_SECONDS`, `CLAUDE_BIN`, `PROJECT_DIR`, `WORK_DIR`.

   The agent authenticates with the subscription login stored by `claude login`.
   There is no API key anywhere, and `agent.py` strips `ANTHROPIC_API_KEY` and
   `ANTHROPIC_AUTH_TOKEN` out of the subprocess environment so neither can
   silently take precedence and bill the API account instead.

2. **Lock and open the report row.** A Postgres advisory lock wraps the whole
   run; a slow run overlapping the next tick exits immediately with a
   `locked_out` report row rather than double-inserting. Then one `reports` row
   is inserted and committed with `status='running'`. It has to exist before
   ingest — `events.first_seen_report_id` points at it — and committing up front
   means a crash mid-run still leaves the row behind.

3. **Export known events.** All rows with `start_date >= today` (UTC) —
   *not* filtered by the lookahead window. The window scopes discovery only;
   known events are always re-verified, otherwise date shifts beyond the window
   are permanently missed. Written atomically to `known-events.json`.

   **Fatal on failure.** With no deterministic dedup guard, this file is the only
   thing preventing the agent from re-emitting every stored event as new.

4. **IWWF prefetch.** `POST ems.iwwf.sport/Calendar/LoadCalendar` filtered to the
   Wakesurf discipline and the window, plus one detail page per hit, into
   `iwwf-prefetch.json`. The agent cannot reach this source. See `docs/iwwf.md`.

   **Best-effort** — unlike the export, a failure here is logged and the run
   continues, costing it only the IWWF leads.

5. **Agent run.** Headless `claude -p` invoking the `wakesurf-event-research`
   skill with six arguments: registry path, known-events path, output path,
   lookahead days, prefetch path, findings directory (see `docs/command.md`).
   The skill orchestrates — it spawns one collector subagent per registry
   source, one per ten IWWF leads and one for open search, each writing its own
   file into the findings directory, then merges them itself. The pipeline
   creates that directory and clears any stale `*.json` from it first, and
   otherwise ignores it: the contract is still the single output file. Bounded by
   `RUN_TIMEOUT_SECONDS`, which is the only bound available — this CLI build has
   no `--max-turns`. Non-zero exit or timeout ends the run as `failed_agent`,
   with nothing ingested. Exit code, duration and `total_cost_usd` land on the
   report row.

6. **Validate.** Parse `research-output.json` and validate it against
   `.claude/skills/wakesurf-event-research/reference/schema.json` with format
   assertions enabled (`jsonschema.FormatChecker`, which needs the
   `jsonschema[format]` extra to actually assert). Every error is collected and
   logged, not just the first. Invalid output aborts the ingest; nothing partial
   reaches the DB.

7. **Ingest.** One transaction.
   - `new_events` → insert, as given. There is no deterministic dedup guard, so
     a match the agent misses becomes a duplicate row (`docs/todo.md`).
   - `changed_events` + `verified_unchanged` → **counted onto the report row and
     otherwise ignored.** No rows are updated, no timestamps stamped. Those two
     counts are the only trace that the compare-against-known pass ran at all.
     Acting on them — `last_seen_at`, re-verification, staleness detection — is
     the first item in `docs/todo.md`. Until it lands, an existing row is never
     touched again after the run that created it.
   - `report.comment` and `report.suggested_sources` → onto the report row.

8. **Close out the run.** The report row is stamped with `finished_at` and a
   final status (`ok`, `failed_agent`, `failed_validation`, `failed_ingest`),
   in a fresh session so it survives a rolled-back ingest, and the summary is
   printed to stdout.

   Storing `comment` and `suggested_sources` still stands in for the operator
   DM: the operator reads them with a query. **This run posts nothing.** The
   Telegram sender exists and is usable by hand (`docs/telegram.md`), but
   calling it from here — the operator summary, and publishing the events a run
   found — is `docs/todo.md`.

## Determinism boundary

The prefetch sits on the Python side of the line and stays there: it does
transport only — the HTTP call, the discipline filter, the window, and turning
.NET epochs into calendar dates. Deciding what in a page is a city, a venue or a
division is still the agent's, which is why the prefetch hands over page *text*
rather than parsed fields.

The agent's only outputs are the four-key JSON object
(`new_events`, `changed_events`, `verified_unchanged`, `report`) and a
human-only stdout summary. Deduplication beyond the run, timestamps, validation,
DB writes, and everything the notifier half will eventually do are plain Python.
The skill never receives a clock — no `source_checked_at` in its contract.
