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
3. **IWWF prefetch.** `POST ems.iwwf.sport/Calendar/LoadCalendar` filtered to
   the Wakesurf discipline and the window, plus one detail page per hit, into
   `iwwf-prefetch.json`. The agent cannot reach this source: Cloudflare 403s
   WebFetch on every path, and the calendar HTML holds no event rows regardless
   (see `wsnotifier/iwwf.py`). **Best-effort** — unlike the export, a failure
   here is logged and the run continues, costing it only the IWWF leads.
4. **Agent run.** Headless `claude -p` invoking the `wakesurf-event-research`
   skill with five arguments: registry path, known-events path, output path,
   lookahead days, prefetch path (see `COMMAND.md`).
5. **Validate.** Parse `research-output.json`, validate against
   `.claude/skills/wakesurf-event-research/reference/schema.json` with format
   assertions enabled (`jsonschema.FormatChecker`). Invalid output aborts the
   ingest; nothing partial reaches the DB.
6. **Ingest.**
   - `new_events` → insert.
   - `changed_events` + `verified_unchanged` → stamp `last_seen_at = now()` on
     those rows. `changed_events` ids are also marked for re-verification (see
     TODO).
   - Events absent from all three arrays for N consecutive runs → flagged in
     the run summary as possibly stale/cancelled.
7. **Run summary.** Forward `report.comment` and `report.suggested_sources` to
   the operator's private Telegram chat. Log timestamp, per-array counts, and
   agent exit code to a `run_log` table.

## TODO

Tracked in `docs/todo.md`.

## Determinism boundary

The prefetch sits on the Python side of the line and stays there: it does
transport only — the HTTP call, the discipline filter, the window, and turning
.NET epochs into calendar dates. Deciding what in a page is a city, a venue or a
division is still the agent's, which is why the prefetch hands over page *text*
rather than parsed fields.

The agent's only outputs are the four-key JSON object
(`new_events`, `changed_events`, `verified_unchanged`, `report`) and a
human-only stdout summary. Deduplication beyond the run, timestamps
(`last_seen_at`, ingest stamps), validation, DB writes, draft rendering, and
Telegram are all plain Python. The skill never receives a clock — no
`source_checked_at` in its contract.
