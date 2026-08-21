# Pipeline

Daily cron in Docker. One run = research + extract + ingest. Everything the LLM
touches ends at a single JSON file; everything before and after is deterministic
Python.

## Topology

- **Postgres** — `docker-compose` service, named volume. The only state store.
- **App container** — Python pipeline, `claude` CLI, the skill, `sources.yaml`
  (bind-mounted, hand-editable), cron.

## Run sequence

1. **Config.** Read `LOOKAHEAD_DAYS` (and the rest of `.env`: `DATABASE_URL`,
   Telegram credentials, `CHANNEL_LANGUAGE`). The agent authenticates with the
   subscription login stored by `claude login` — no API key anywhere.
2. **Export known events.** All rows with `start_date >= today` —
   *not* filtered by the lookahead window. The window scopes discovery only;
   known events are always re-verified, otherwise date shifts beyond the window
   are permanently missed. Written to `known-events.json`.
3. **Agent run.** Headless `claude -p` invoking the `wakesurf-event-research`
   skill with four arguments: registry path, known-events path, output path,
   lookahead days (see `COMMAND.md`).
4. **Validate.** Parse `research-output.json`, validate against
   `.claude/skills/wakesurf-event-research/reference/schema.json` with format
   assertions enabled (`jsonschema.FormatChecker`). Invalid output aborts the
   ingest; nothing partial reaches the DB.
5. **Ingest.**
   - `new_events` → insert.
   - `changed_events` + `verified_unchanged` → stamp `last_seen_at = now()` on
     those rows. `changed_events` ids are also marked for re-verification (see
     TODO).
   - Events absent from all three arrays for N consecutive runs → flagged in
     the run summary as possibly stale/cancelled.
6. **Run summary.** Forward `report.comment` and `report.suggested_sources` to
   the operator's private Telegram chat. Log timestamp, per-array counts, and
   agent exit code to a `run_log` table.

## TODO

Tracked in `docs/todo.md`.

## Determinism boundary

The agent's only outputs are the four-key JSON object
(`new_events`, `changed_events`, `verified_unchanged`, `report`) and a
human-only stdout summary. Deduplication beyond the run, timestamps
(`last_seen_at`, ingest stamps), validation, DB writes, draft rendering, and
Telegram are all plain Python. The skill never receives a clock — no
`source_checked_at` in its contract.
