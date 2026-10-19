# Agent workers

Every agent run leaves the `app` container. `app` holds the database credentials, the Telegram token and `/work`. A worker holds none of them: it runs one `claude -p` per job, sent over HTTP on an internal network, and returns the answer for `app` to check and apply. `app`'s image has no Node and no Claude Code CLI at all.

| Pipeline | Worker | Kinds |
|---|---|---|
| `dedupe` and the event pairs `review-feed` hands it | `agent-no-web` | `dedupe` |
| `research`'s agent step (and `wsnotifier agent`) | `agent-web` for the lanes, `agent-no-web` for the merge | `event_lane`, `event_merge` |
| `results` | `agent-web` | `results_lane` |
| The IWWF/CWSA enrichment inside `research` (`prefetch_enrich.enrich`) | `agent-no-web` | `prefetch_enrich` |
| The livestream check (`live`, `live-due`, `live-agent`) | `agent-no-web` | `live_lane` |
| The feed review (`review-feed`) | `agent-no-web` | `feed_review` |
| The wsdb audit (`wsdb-audit`) | `agent-no-web` | `wsdb_audit` |
| The daily credentials check (`agent-ping`) | both, one job each | `ping` |

Two pipelines are [parked](#parked-timecodes-and-the-resource-survey), and the chat bot [keeps its own CLI](#the-bot).

## Containers

All of them are under the compose profiles `cron` and `agents`. `docker compose --profile cron up -d` starts them with `app`, which waits for both workers to be healthy; `--profile agents` alone starts the workers without the schedule, to test them.

- **`agent-no-web`** (`docker/Dockerfile.worker`, `wsnotifier-worker`): no tools (`--restricted --tools ""`), no MCP except for `wsdb_audit` ([below](#the-one-mcp-kind-wsdb_audit)), and one job at a time. Kinds `ping,dedupe,event_merge,prefetch_enrich,live_lane,feed_review,wsdb_audit`.
  - It is on the internal `agents` network only, so `db` does not resolve from it. It reaches the internet only through `anthropic-egress`.
  - It runs read-only, with `cap_drop: [ALL]`. `/jobs` and `/tmp` are tmpfs, so job state is lost on restart, which is what its in-memory job table assumes anyway.
- **`anthropic-egress`** (`docker/Dockerfile.egress`): tinyproxy with a default-deny allowlist, `docker/egress-allowlist`, of Anthropic hosts.
  - Its log records every CONNECT, with the host and whether it was refused. It cannot see inside TLS.
  - Widen the allowlist only for a host its log shows the pinned CLI needed.
- **`agent-web`**: the same image, with kinds `ping,event_lane,results_lane` and 3 slots (`mem_limit: 2g`). Its token is its own (`WSN_WORKER_WEB_TOKEN_SHA256`), so a leaked web token cannot submit merge or dedupe jobs.
  - It is on `agents-web` only. It cannot resolve `db`, `agent-no-web` or anything on `default`, and it is never handed the known events: a lane gets its assignment, or the one finished event it looks up.
  - Same hardening as `agent-no-web`.
- **`web-egress`** (`docker/Dockerfile.smokescreen`): Stripe's smokescreen, pinned by commit. It allows CONNECT to public addresses, the Anthropic API included. It refuses loopback, RFC 1918, link-local and metadata, CGNAT, multicast and their IPv6 equivalents, judged on the address the name **resolves** to, so DNS rebinding gains nothing.
  - Its log is one JSON line per CONNECT.
  - It has no port rule without an ACL, so any port on a public address is let through. The address rule is the requirement.

The worker's CLI version is pinned in `docker/Dockerfile.worker`, apart from the bot's. After every bump, rerun the tool-surface check below.

| Network | Internal | Members |
|---|---|---|
| `default` | no | `app`, `db`, `mcp`, `caddy`, `bot` |
| `agents` | yes | `app`, `agent-no-web`, `anthropic-egress`, `mcp` |
| `agents-web` | yes | `app`, `agent-web`, `web-egress` |
| `egress` | no | `anthropic-egress`, `web-egress` |

## The HTTP API (`wsnotifier/worker.py`)

| Route | |
|---|---|
| `POST /jobs` | `{job_id, kind, model?, timeout_seconds, input}`. Returns `202`, or `200` for a known `job_id`. `429` means every slot is busy; `400` means a bad kind or an input that is too large |
| `GET /jobs/{id}` | `{state, result?, agent, failure?}`; `404` means `job_lost` |
| `GET /jobs/{id}/log` | the run's log |
| `DELETE /jobs/{id}` | cancel |
| `GET /healthz` | unauthenticated, touches nothing |

`/healthz` answers `{"ok", "active", "slots", "kinds"}`. Every other route takes `Authorization: Bearer <token>`. The worker holds only the token's SHA-256. An answer that fails the kind's schema gets one repair turn with no tools, and then fails as `invalid_output`.

`app`'s client is `wsnotifier/workers.py`. A worker failure arrives as an ordinary `AgentResult`: `worker_unreachable`, `worker_busy` and `job_lost` are failure kinds of their own. So `_agent_failed`, the alerts and the report rows treat a worker run like a local one.

## Kinds and slots

One image, one table of kinds (`worker.KIND_SPECS`). Each kind has its own tools, default model, brief and schema (`wsnotifier/agents/<kind>/`), and input limit:

| Kind | Tools | Model when none is sent | Input |
|---|---|---|---|
| `ping` | none | `haiku` | `null` |
| `dedupe` | none | `sonnet` | a list, ≤ 750 KB |
| `event_lane` | `WebFetch`, `WebSearch` | account default | `{assignment, window, covered}`, ≤ 256 KB |
| `event_merge` | none | account default | `{lanes, known, window}`, ≤ 1 MB |
| `results_lane` | `WebFetch`, `WebSearch` | account default | `{event}`, ≤ 256 KB |
| `wsdb_audit` | the wsdb MCP server's read tools | `sonnet` | `{sportsman_id, today}`, ≤ 4 KB |

- **Kinds per container.** `WSN_WORKER_KINDS` (comma-separated) is what a container accepts; unset means `dedupe,ping`. Any other kind is refused with `400 unknown kind`. A container that lists a web kind may list only web kinds and `ping`, otherwise it refuses to start. So the kinds that are handed stored data (`dedupe`, `event_merge`) never share a container with a lane that reads untrusted pages.
- **Slots.** `WSN_WORKER_SLOTS`, default 1, is how many jobs run at once. Each slot is one `claude` process of roughly 300–400 MB. A full worker answers `429`.
- **The repair turn** always runs with no tools, so it can only fix its answer, never fetch again.

## The one MCP kind (`wsdb_audit`)

`wsdb-audit` checks wsdb as a reader of it sees it, so its agent reads through the same read-only MCP server everyone else uses, instead of being handed rows by `app`. It is the only kind with `KindSpec.mcp` set; every other kind still gets `--mcp-config '{"mcpServers":{}}'`.

- **Reach.** `mcp` joins the internal `agents` network, and the worker reaches it at `WSN_WORKER_MCP_URL` (`http://mcp:8000/mcp`). The worker sets `NO_PROXY` to that host for this kind alone, so the MCP traffic goes direct while the model calls still go through `anthropic-egress`, whose allowlist is unchanged. `mcp` answers the Host `mcp:8000` (`WSN_MCP_ALLOWED_HOSTS`).
- **What it can do.** The server's 20 tools, all reads, as the `wsn_ro` role that holds only SELECT. `--tools ""` still gives no built-ins, and `--allowedTools mcp__wsdb` lets the non-interactive run call the server's tools.
- **The token.** `WSN_WORKER_MCP_TOKEN` is the server's own `WSN_MCP_TOKEN`. It is written to a 0600 `mcp.json` in the job's directory and passed as `--mcp-config <file>`, never in argv. A container listing `wsdb_audit` without the URL or the token refuses to start.
- **`mcp` must be running.** It is under its own profile, so start `--profile mcp` with `--profile cron`; without it the job fails and `wsdb-audit` alerts.

## Research on the workers

`research` step 4 (and `wsnotifier agent`) runs in `cli._research_on_workers`. Before it come IWWF, CWSA, the export, the covered list and the registry; after it, assemble, validate, `research_checks` and ingest.

1. **Plan.** `research_lanes.plan(registry.json)` gives one lane per `web`/`rss`/`ics` entry, highest trust first, keyed by the entry's `lane`, then one `search` lane over the registry's countries and scopes (`worldwide` when the registry is empty). The search lane also gets `seeds.json` as `assignment.seeds`: pages it opens before it searches. These are stored events' pages and recent runs' `suggested_sources`, at most `WSN_SEED_LIMIT`. What they are and why: `research_seeds.py`.
2. **Lanes.** Every lane goes to `agent-web` at once as `event_lane`, with input `{assignment, window, covered}`. Lanes beyond the three slots get `429` and are resubmitted as slots free. A failed lane is retried once, except after `auth` or `limit`.
3. **Findings.** `app` writes each answer to `findings/<lane>.json` and each log to `agent-<report>-<lane>.log`. If every lane failed, the run fails on the first lane's failure, with no merge paid for.
4. **Merge.** One `event_merge` job goes to `agent-no-web`, with input `{lanes, known, window}`. Each lane is `ok` with its findings, or `failed` with its reason. `known` is every stored event minus those in this run's covered list. Over 1 MB, the run fails `invalid_output` before anything is sent. A dedupe holding the slot only delays the merge.
5. **Judgement.** `app` writes it to `merge.json`, which `research_merge.assemble` turns into `research-output.json`.

The report row stays one per run:
- **cost:** every lane, retry and the merge, summed;
- **duration:** wall time;
- **exit and failure fields:** the merge's, or the first lane's when no merge ran;
- **result text:** one line per lane, then the merge's text.

No agent process ever sees `/work`; `app` writes every file there.

## Results on the workers

`results` sends one `results_lane` job per exported event to `agent-web` at once (`cli._results_on_workers`), with input `{event}`: one entry of `results-events.json`. Slots, the `429` queue and the one retry work as for research lanes. `app` writes each answer to `results-findings/event-NN.json` and each log to `agent-results-event-NN.log`.

From there `results.assemble` turns the findings into `results-output.json`, and a failed lane's event goes to `not_found` with its reason. The run fails only when every lane failed. `results` keeps no report row; cost and lines go to its log.

## Environment

| Variable | Used by | Meaning |
|---|---|---|
| `WSN_WORKER_NO_WEB_URL` | `app` | set by compose to `http://agent-no-web:8080`; `http://127.0.0.1:8080` locally. Unset, every job for it fails `worker_unreachable` |
| `WSN_WORKER_NO_WEB_TOKEN` | `app` | the raw bearer token |
| `WSN_WORKER_TOKEN_SHA256` | `agent-no-web` | its hex SHA-256 |
| `WSN_WORKER_WEB_URL` | `app` | set by compose to `http://agent-web:8080` |
| `WSN_WORKER_WEB_TOKEN` | `app` | `agent-web`'s raw bearer token |
| `WSN_WORKER_WEB_TOKEN_SHA256` | `agent-web` (as its `WSN_WORKER_TOKEN_SHA256`) | its hex SHA-256 |
| `WSN_LANE_TIMEOUT_SECONDS`, `WSN_MERGE_TIMEOUT_SECONDS` | `app` | per-job timeouts, 900 (research, results and livestream lanes) and 600 |
| `WSN_SEED_LIMIT` | `app` | at most this many seeds for the search lane (20); `0` sends none |
| `WSN_WORKER_KINDS`, `WSN_WORKER_SLOTS` | worker | the kinds it accepts (`dedupe,ping`) and how many jobs it runs at once (1) |
| `WSN_WORKER_JOBS_DIR`, `WSN_WORKER_TTL_SECONDS` | worker | job directories (compose: `/jobs`), and how long a finished job is kept (86400 s) |
| `WSN_WORKER_MCP_URL`, `WSN_WORKER_MCP_TOKEN` | `agent-no-web` | where `wsdb_audit` reads wsdb (compose: `http://mcp:8000/mcp`) and the MCP server's token (compose passes `WSN_MCP_TOKEN`) |

Generate a token and its hash once:

```sh
token=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
printf %s "$token" | sha256sum
```

## Checks (`wsnotifier/worker_checks.py`)

```sh
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools --kind event_merge
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools --kind prefetch_enrich
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools --kind live_lane
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools --kind feed_review
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools --kind wsdb_audit
docker compose exec agent-no-web python -m wsnotifier.worker_checks network
docker compose exec agent-web    python -m wsnotifier.worker_checks tools --kind event_lane
docker compose exec agent-web    python -m wsnotifier.worker_checks tools --kind results_lane
docker compose exec agent-web    python -m wsnotifier.worker_checks network --web
```

- **`tools [--kind K]`** starts the worker's exact command for that kind (default `dedupe`) with the job's environment, and reads the CLI's `system/init` event. It then kills the CLI before any model call, so it is free and needs no network (`wsdb_audit` needs `mcp` up: the CLI connects to it first).
  - It passes when `mcp_servers` is empty and the tools are exactly the kind's: `StructuredOutput` (the one tool `--json-schema` adds) for `dedupe`, `event_merge`, `prefetch_enrich`, `live_lane` and `feed_review`, plus `WebFetch` and `WebSearch` for `event_lane` and `results_lane`.
  - For `wsdb_audit` it passes when `mcp_servers` is `wsdb` alone, `connected`, and the tools are `StructuredOutput` plus the 20 `mcp__wsdb__<table>_list`/`_get` (`worker_checks.WSDB_TOOLS`, from `worker.WSDB_TABLES`). The CLI connects before its init event, so this also proves the route and the token; still no model call.
  - On 2.1.289 dedupe gave `tools=['StructuredOutput'] mcp_servers=[]`. On 2.1.291 the lane gave `['StructuredOutput', 'WebFetch', 'WebSearch']`, so `--restricted` keeps the tools `--tools` names.
  - The same check found that the CLI's validator refuses the draft 2020-12 keywords `prefixItems` and `unevaluatedProperties`, failing the run before the model is called. `worker.cli_schema` hands the CLI a copy valid as both draft-07 (the CLI checks it so) and draft 2020-12 (the API checks the tool's schema so, and answered 400 to a draft-07 tuple in run 78). The worker validates every answer against the full schema itself.
- **`network`** checks the following:
  - Anthropic opens through the proxy and `example.com` is refused;
  - nothing opens directly;
  - `db` does not resolve;
  - the metadata address `169.254.169.254` is unreachable;
  - with `WSN_WORKER_MCP_URL` set, that host and port open directly (the one direct route meant to exist).
- **`network --web`** checks `agent-web`'s way out:
  - `api.anthropic.com` and `example.com` open through `web-egress`;
  - these are refused through it:
    - `10.0.0.1`, `172.16.0.1`, `192.168.0.1`;
    - `169.254.169.254:80`;
    - `127.0.0.1.nip.io`, a public name for loopback;
    - `db` and `agent-no-web`;
  - nothing opens directly;
  - `db` and `agent-no-web` do not resolve.

  The probes prove the proxy. To prove the CLI uses it, run one real lane and read `docker compose logs web-egress`: it must show the Anthropic API and every fetched host. A fetched page with no CONNECT line means WebFetch went around the proxy. It would also have failed, since `agent-web` has no other route, so the lane comes back `unreachable`.

## Running a worker locally

The worker needs `CLAUDE_CODE_OAUTH_TOKEN` even locally: each job gets an empty config directory, so an interactive `claude login` is invisible to it.

1. `pip install -e ".[dev,worker]"`, then set `WSN_WORKER_TOKEN_SHA256` and `CLAUDE_CODE_OAUTH_TOKEN`.
2. `wsnotifier-worker --host 127.0.0.1 --port 8080`. There is no proxy locally.
3. In another shell, set `WSN_WORKER_NO_WEB_URL=http://127.0.0.1:8080` and the token, then run the pipeline.

## Deploy

1. Put both workers' tokens in `.env` (`WSN_WORKER_NO_WEB_TOKEN`, `WSN_WORKER_WEB_TOKEN`) and their hashes (`WSN_WORKER_TOKEN_SHA256`, `WSN_WORKER_WEB_TOKEN_SHA256`). `CLAUDE_CODE_OAUTH_TOKEN` stays in `.env`: compose hands it to the workers and the bot, never to `app`.
2. `git pull`, then `docker compose --profile cron up -d --build`. This starts the workers and proxies with `app`, and `app`'s entrypoint migrates.
3. Run both checks above inside the workers.
4. `docker compose exec app wsnotifier agent-ping`. Expect `agent ok on both workers`, then read `docker compose logs anthropic-egress web-egress`.
5. Watch the next scheduled runs: the cron log, the worker and proxy logs (`docker compose logs web-egress` for refused CONNECTs and unexpected hosts), and the alerts.

## Rolling back

There is no flag to unset any more: the worker is the only path, so the rollback is the code. The cutover lands on `master` as one merge commit, and reverting it brings back the in-`app` agent for every pipeline:

```sh
git revert -m 1 <cutover merge>
docker compose --profile cron build app
docker compose --profile cron up -d
```

The reverted code reads the `WSN_*_VIA_WORKER` flags again, and with none in `.env` every pipeline runs its legacy skill in `app`. That needs `CLAUDE_CODE_OAUTH_TOKEN` in `.env` and the `claude_home` volume the old compose file mounts. The cutover leaves that volume on disk, so do not prune it.

## The bot

The `bot` container is outside all this. It is the chat bot, `bot.py` calls `claude` itself, and it runs on its own image (`docker/Dockerfile.bot`) with Node and the CLI pinned as before. `app`'s image is built without either.

## Parked: timecodes and the resource survey

These two pipelines are not needed now and were not moved, but they are kept so they can come back:
- **Kept:**
  - `agent.run_timecodes_agent` and `agent.run_resource_agent`, with their `build_*_command`;
  - the shared `agent._run`/`invoke`;
  - the skills `.claude/skills/wakesurf-timecodes` and `.claude/skills/wakesurf-resource-research`;
  - their schemas and tests.
- **Not run in production.** Neither is in `docker/crontab`. `app` has no CLI, so `timecodes`, `source` and `source-agent` fail at once with "... is parked" rather than "claude executable not found" (`cli._parked`). `timecodes --dry-run` still writes its handoff files. On a machine with the CLI they run as before.
- **To bring one back**, move it to a worker like the others: add a kind to `worker.KIND_SPECS` with its brief and schema in `wsnotifier/agents/<kind>/`, and call `workers.run_job` (one job, as `cli._dedupe_agent`) or `submit`/`wait` (several, as `cli._research_on_workers`) at the call site, so a worker failure arrives as an ordinary `AgentResult`. Timecodes uses no web tools, so it goes on `agent-no-web`. The resource survey reads the web, so it goes on `agent-web`, which may host only web kinds and `ping`.
