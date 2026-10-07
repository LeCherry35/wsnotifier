# Agent isolation migration (temporary status)

Agent runs are moving out of `app` one pipeline at a time. Delete this file once every pipeline below has either moved or been ruled out.

## Why

`app` holds the database credentials, the Telegram token and `/work`, and its agents read untrusted web pages. A worker container (`agent-no-web` or `agent-web`) holds none of those. It runs one `claude -p` per job and returns an answer that `app` checks and applies. Each pipeline moves behind its own `WSN_*_VIA_WORKER` flag. While a flag is unset, that pipeline uses the legacy in-container agent, and unsetting the flag is the rollback.

The mechanics (containers, networks, HTTP API, kinds, checks, deploy) are in [workers.md](workers.md). This file only tracks progress.

## Status

| Pipeline | Agent call (`wsnotifier/`) | Flag | Worker | State |
|---|---|---|---|---|
| `dedupe`, plus the event pairs `review-feed` hands it | `cli._dedupe_agent` | `WSN_DEDUPE_VIA_WORKER` | `agent-no-web` | Migrated (the pilot). Check prod's `.env` to see whether the flag is on |
| `research` agent step, `wsnotifier agent` | `cli._research_on_workers` | `WSN_RESEARCH_VIA_WORKER` | lanes on `agent-web`, merge on `agent-no-web` | Merged, not deployed, flag off |
| Livestream check (`live`, `live-due`, `live-agent`) | `agent.run_live_agent` | — | planned: `agent-web` | Not migrated |
| Resource survey (`source`, `source-agent`) | `agent.run_resource_agent` | — | planned: `agent-web` | Not migrated |
| Results (`results`) | `agent.run_results_agent` | — | planned: `agent-web` | Not migrated |
| Timecodes (`timecodes`) | `agent.run_timecodes_agent` | — | `agent-no-web` would fit (no web tools) | Not migrated |
| Feed review's own agent (`review-feed`) | `agent.run_review_agent` | — | `agent-no-web` would fit (no web tools) | Not migrated |

Out of scope for now, and staying in `app`:
- **`iwwf_enrich`**: the small-model call that fills names, cities, timezones and boats for IWWF and CWSA.
- **`agent.run_ping`**: the daily credentials check. It has no tools and no data.
- **`bot.py`**: the chat bot, which runs in its own `bot` container.

## Research: what's left before the flag goes on

In this order:

1. **CWSA prefetch rollout.** CWSA's calendar is now read by Python (`cwsa_research`), not by an agent lane.
   - Run `wsnotifier migrate` (revision `e6b2c8d41f97`), then rebuild the `mcp` image.
   - Run `wsnotifier cwsa-research --dry-run` against prod and compare it with the stored World Championship row.
   - Set the CWSA `resources` row's `fetch_method` to `prefetch`.
   - Watch two weekly runs: no CWSA lane, a `cwsa:` line in the report comment, no organizer/notes churn.
2. **The shortened skill, on the legacy path.** The skill went from 933 lines to a lane brief plus a merge brief, and `research_merge.assemble` now writes `research-output.json`.
   - Replay two production runs with `scripts/replay_merge.py`. The fixtures under `tests/fixtures/research/<date>/` need prod's `/work`, so they don't exist yet.
   - Watch two weekly legacy runs and compare them against reports 49–69: counts, churn, cost, duration.
3. **The runbook in [workers.md](workers.md#deploy-and-roll-back):**
   - add the web token;
   - `--profile agents` build (the first real build of smokescreen's Go 1.26 stage);
   - `worker_checks tools --kind …` and `network --web`;
   - one ping through each worker;
   - a research shadow comparison;
   - turn the flag on and watch two runs, including `docs/workers.md`'s `web-egress` log check;
   - roll back once on purpose.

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
