# Agent isolation migration (temporary status)

Agent runs are moving out of `app` one pipeline at a time.

**End state:** every agent runs on a worker, and the `app`/cron image has no Claude Code CLI at all. The `WSN_*_VIA_WORKER` flags exist only during the transition. At cutover they are deleted together with the legacy in-`app` paths, so the worker becomes the only path. The end state then moves into [workers.md](workers.md), and this file is deleted.

## Why

`app` holds the database credentials, the Telegram token and `/work`, and its agents read untrusted web pages. A worker container (`agent-no-web` or `agent-web`) holds none of those. It runs one `claude -p` per job and returns an answer that `app` checks and applies. Until cutover, each pipeline moves behind its own flag. While a flag is unset, that pipeline uses the legacy in-container agent, and unsetting the flag is the rollback.

The mechanics (containers, networks, HTTP API, kinds, checks, deploy) are in [workers.md](workers.md). This file only tracks progress.

## Status

| Pipeline | Agent call (`wsnotifier/`) | Flag | Worker | State |
|---|---|---|---|---|
| `dedupe`, plus the event pairs `review-feed` hands it | `cli._dedupe_agent` | `WSN_DEDUPE_VIA_WORKER` | `agent-no-web` | Migrated (the pilot). Check prod's `.env` to see whether the flag is on |
| `research` agent step, `wsnotifier agent` | `cli._research_on_workers` | `WSN_RESEARCH_VIA_WORKER` | lanes on `agent-web`, merge on `agent-no-web` | Workers deployed in prod 2026-10-06. Two trial runs with `-e WSN_RESEARCH_VIA_WORKER=1`. The flag is not in `.env`, so scheduled runs still use legacy |
| Results (`results`) | `cli._results_on_workers` | `WSN_RESULTS_VIA_WORKER` | `agent-web` | Deployed in prod 2026-10-08. Shadow compare matched: `results <id> --force` re-recorded the same 12 medals and riders. Next: the flag in `.env` |
| Livestream check (`live`, `live-due`, `live-agent`) | `cli._live_lanes` | `WSN_LIVE_VIA_WORKER` | `agent-no-web`, kind `live_lane` (no tools) | Built; not yet deployed. Needs `alembic upgrade head` (`youtube_channels_url`) and `stream-channels --backfill` |
| Feed review's own agent (`review-feed`) | `cli._review_agent` | `WSN_REVIEW_VIA_WORKER` | `agent-no-web`, kind `feed_review` (no tools) | Built; not yet deployed. Needs `alembic upgrade head` (`review_cause` gains `drift`), then rebuild `app`, `agent-no-web` and `mcp` |
| IWWF/CWSA enrichment (inside `research`) | `prefetch_enrich.enrich` | `WSN_PREFETCH_ENRICH_VIA_WORKER` | `agent-no-web`, kind `prefetch_enrich` (no tools) | Deployed in prod 2026-10-08. Shadow compare matched: identical `iwwf-research --dry-run` output, with the model asked. Next: the flag in `.env` |
| Credentials check (`agent-ping`) | `cli._ping_on_workers` | `WSN_PING_VIA_WORKER` | both workers, kind `ping` (no tools) | Built; not yet deployed. Needs a rebuild of `app` only; check with `-e WSN_PING_VIA_WORKER=1 app wsnotifier agent-ping` |
| Timecodes (`timecodes`) | `agent.run_timecodes_agent` | — | — | [Parked](#parked-timecodes-and-resource-research) |
| Resource survey (`source`, `source-agent`) | `agent.run_resource_agent` | — | — | [Parked](#parked-timecodes-and-resource-research) |

The two rows that are easy to miss:
- **Enrichment.** The IWWF and CWSA parsers read the calendar in Python, but four fields carry no label on the page: `name_en`, `city`, `timezone` and `towboats`. A haiku `claude -p` fills them, called from `iwwf_research` and `cwsa_research` on every scheduled `research`. It takes JSON in, returns JSON and needs no web. Both paths share one brief, `wsnotifier/agents/prefetch_enrich/prompt.md`.
- **`agent-ping`.** This is the daily cron check that the token still works. On the workers it becomes one `ping` job per worker through `workers.run_job`, so it also proves both workers answer.

## The bot

The `bot` container stays outside this migration. It is the chat bot, it runs in its own container, and `bot.py` calls `claude` itself. However, `compose.yaml` builds it from the same `docker/Dockerfile` as `app`, so removing Node and the CLI from that file would break the bot. At cutover the bot gets its own build target (or Dockerfile) that keeps the CLI, and `app`'s image is built without it. The bot's behaviour does not change.

## Parked: timecodes and resource research

These two pipelines are not needed now and are not being migrated, but they are kept so they can come back later.
- **Kept:**
  - `agent.run_timecodes_agent` and `agent.run_resource_agent`, with their `build_*_command`;
  - the shared `agent._run`/`invoke`;
  - the skills `.claude/skills/wakesurf-timecodes` and `.claude/skills/wakesurf-resource-research`;
  - their schemas and tests.
- **Not run in production.** Neither is in `docker/crontab`. After cutover `app` has no CLI, so `timecodes`, `source` and `source-agent` must fail fast with a clear "parked" message pointing here, instead of the generic "claude executable not found".
- **To bring one back**, migrate it like the others. Timecodes uses no web tools, so it goes on `agent-no-web`. The resource survey reads the web, so it goes on `agent-web`.

## Cutover

Do this once feed review and `agent-ping` are migrated, and every flag has run in production long enough to trust it:
- Delete the flags: the `config.py` fields and their checks, the `.env.example` entries, and the flag column in `workers.md`.
- Delete the legacy branches at each call site (dedupe, research, results, live, review, enrichment, ping) and the migrated `agent.run_*` functions. `agent._run`/`invoke` stay, because the parked pipelines need them.
- Delete the migrated pipelines' legacy skills (`wakesurf-dedupe`, `-event-research`, `-results-research`, `-livestream-check`, `-feed-review`), but keep the parked two.
- Remove Node, the Claude Code CLI, the `./.claude` mount and the `claude_home` volume from `app`. Give `bot` its own build target.
- Make the `agents` profile a requirement of `app` rather than an option.
- Add the parked-command guard.
- Move the end state into `workers.md` and delete this file.

## Research: what's left before the flag goes on

**Done:** the workers and egress proxies are built and running in prod. Two trial runs went through them:
- **Report 78:** the merge failed with an API 400 over the schema. Fixed in `221664a`.
- **Report 79:** it completed, but the search lane returned 0 candidates and missed the WWA Japan Series Final. The lane was searching blind, and the fix is seed pages (`1285911`).

**Next:**
1. On prod, run `docker compose exec -e WSN_RESEARCH_VIA_WORKER=1 app wsnotifier research` with the seeds deployed, and compare it with legacy run 69.
2. Once it matches, put the flag in `.env`, watch two scheduled runs (including the `web-egress` log check in [workers.md](workers.md#deploy-and-roll-back)), and roll back once on purpose.

**Open alongside it:**
- **The legacy skill doesn't use `seeds.json`.** This is worth fixing only while legacy is research's rollback, because the legacy path is deleted at cutover.
- **CWSA prefetch** (CWSA read by Python in `cwsa_research` instead of by an agent lane): confirm the CWSA `resources` row's `fetch_method` is `prefetch`, after `cwsa-research --dry-run` matched the stored World Championship row.
- **Merge replays** with `scripts/replay_merge.py`: the fixtures under `tests/fixtures/research/<date>/` need prod's `/work`, so they don't exist yet.

Things to know:
- **The CLI and the API disagree on JSON Schema drafts.** The CLI refuses `prefixItems`/`unevaluatedProperties`, and the API checks the tool schema as draft 2020-12. `worker.cli_schema` hands the CLI a copy that both accept (one worker run's merge had failed with an API 400 over this).
- **The worker's CLI is pinned** at 2.1.289 in `docker/Dockerfile.worker`. Rerun the tools check after every bump.
- **The search lane gets seed pages** (`research_seeds`, capped by `WSN_SEED_LIMIT`). Without them, bench runs missed events that only small federation sites carry.

## Moving the next pipeline

Follow the research migration:
- add a kind to `worker.KIND_SPECS`, with its brief and schema in `wsnotifier/agents/<kind>/`;
- add a flag in `config.py`, plus its required-variable check. The flag is transitional and is deleted at cutover;
- branch at the call site to the worker client (`workers.run_job` for one job as in `cli._dedupe_agent`; `submit`/`wait` for several as in `cli._research_on_workers`), so a worker failure arrives as an ordinary `AgentResult`;
- give a web kind only to `agent-web`, which may host only web kinds and `ping`;
- add a row to the pipeline table in [workers.md](workers.md) and update the table above.

Plan documents for this work are kept out of git (`docs/agent-isolation*/` is gitignored).
