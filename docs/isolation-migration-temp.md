# Agent isolation migration (temporary status)

Agent runs are moving out of `app` one pipeline at a time. Delete this file once every pipeline below has either moved or been ruled out.

## Why

`app` holds the database credentials, the Telegram token and `/work`, and its agents read untrusted web pages. A worker container (`agent-no-web` or `agent-web`) holds none of those. It runs one `claude -p` per job and returns an answer that `app` checks and applies. Each pipeline moves behind its own `WSN_*_VIA_WORKER` flag. While a flag is unset, that pipeline uses the legacy in-container agent, and unsetting the flag is the rollback.

The mechanics (containers, networks, HTTP API, kinds, checks, deploy) are in [workers.md](workers.md). This file only tracks progress.

## Status

| Pipeline | Agent call (`wsnotifier/`) | Flag | Worker | State |
|---|---|---|---|---|
| `dedupe`, plus the event pairs `review-feed` hands it | `cli._dedupe_agent` | `WSN_DEDUPE_VIA_WORKER` | `agent-no-web` | Migrated (the pilot). Check prod's `.env` to see whether the flag is on |
| `research` agent step, `wsnotifier agent` | `cli._research_on_workers` | `WSN_RESEARCH_VIA_WORKER` | lanes on `agent-web`, merge on `agent-no-web` | Workers deployed in prod 2026-10-06. Two trial runs with `-e WSN_RESEARCH_VIA_WORKER=1`. The flag is not in `.env`, so scheduled runs still use legacy |
| Livestream check (`live`, `live-due`, `live-agent`) | `agent.run_live_agent` | — | planned: `agent-web` | Not migrated |
| Resource survey (`source`, `source-agent`) | `agent.run_resource_agent` | — | planned: `agent-web` | Not migrated |
| Results (`results`) | `cli._results_on_workers` | `WSN_RESULTS_VIA_WORKER` | `agent-web` | Built; not yet deployed or compared with legacy |
| Timecodes (`timecodes`) | `agent.run_timecodes_agent` | — | `agent-no-web` would fit (no web tools) | Not migrated |
| Feed review's own agent (`review-feed`) | `agent.run_review_agent` | — | `agent-no-web` would fit (no web tools) | Not migrated |

Out of scope for now, and staying in `app`:
- **`iwwf_enrich`**: the small-model call that fills names, cities, timezones and boats for IWWF and CWSA.
- **`agent.run_ping`**: the daily credentials check. It has no tools and no data.
- **`bot.py`**: the chat bot, which runs in its own `bot` container.

## Research: what's left before the flag goes on

**Done:** the workers and egress proxies are built and running in prod. Two trial runs went through them:
- **Report 78:** the merge failed with an API 400 over the schema. Fixed in `221664a`.
- **Report 79:** it completed, but the search lane returned 0 candidates and missed the WWA Japan Series Final. The lane was searching blind, and the fix is seed pages (`1285911`).

**Next:**
1. On prod, run `docker compose exec -e WSN_RESEARCH_VIA_WORKER=1 app wsnotifier research` with the seeds deployed, and compare it with legacy run 69.
2. Once it matches, put the flag in `.env`, watch two scheduled runs (including the `web-egress` log check in [workers.md](workers.md#deploy-and-roll-back)), and roll back once on purpose.

**Open alongside it:**
- **The legacy skill doesn't use `seeds.json` yet.** The plan is to pass the seeds to its search lane as well.
- **CWSA prefetch** (CWSA read by Python in `cwsa_research` instead of by an agent lane): confirm the CWSA `resources` row's `fetch_method` is `prefetch`, after `cwsa-research --dry-run` matched the stored World Championship row.
- **Merge replays** with `scripts/replay_merge.py`: the fixtures under `tests/fixtures/research/<date>/` need prod's `/work`, so they don't exist yet.

Things to know:
- **The CLI and the API disagree on JSON Schema drafts.** The CLI refuses `prefixItems`/`unevaluatedProperties`, and the API checks the tool schema as draft 2020-12. `worker.cli_schema` hands the CLI a copy that both accept (one worker run's merge had failed with an API 400 over this).
- **The worker's CLI is pinned** at 2.1.289 in `docker/Dockerfile.worker`. Rerun the tools check after every bump.
- **The search lane gets seed pages** (`research_seeds`, capped by `WSN_SEED_LIMIT`). Without them, bench runs missed events that only small federation sites carry.

## Moving the next pipeline

Follow the research migration:
- add a kind to `worker.KIND_SPECS`, with its brief and schema in `wsnotifier/agents/<kind>/`;
- add a flag in `config.py`, plus its required-variable check;
- branch at the call site to the worker client (`workers.run_job` for one job as in `cli._dedupe_agent`; `submit`/`wait` for several as in `cli._research_on_workers`), so a worker failure arrives as an ordinary `AgentResult`;
- give a web kind only to `agent-web`, which may host only web kinds and `ping`;
- add a row to the pipeline table in [workers.md](workers.md) and update the table above.

Plan documents for this work are kept out of git (`docs/agent-isolation*/` is gitignored).
