# Agent workers

Some agent runs leave the `app` container. `app` holds the database credentials, the Telegram token and `/work`. A worker holds none of them: it runs one `claude -p` per job, sent over HTTP on an internal network, and returns the answer for `app` to check and apply.

The move is in progress, one pipeline at a time: [isolation-migration-temp.md](isolation-migration-temp.md) says which have moved and what's left.

| Pipeline | Flag | Worker | Kinds |
|---|---|---|---|
| `dedupe` and the event pairs `review-feed` hands it | `WSN_DEDUPE_VIA_WORKER` | `agent-no-web` | `dedupe` |
| `research`'s agent step (and `wsnotifier agent`) | `WSN_RESEARCH_VIA_WORKER` | `agent-web` for the lanes, `agent-no-web` for the merge | `event_lane`, `event_merge` |
| `results` | `WSN_RESULTS_VIA_WORKER` | `agent-web` | `results_lane` |
| The IWWF/CWSA enrichment inside `research` (`prefetch_enrich.enrich`) | `WSN_PREFETCH_ENRICH_VIA_WORKER` | `agent-no-web` | `prefetch_enrich` |
| The livestream check (`live`, `live-due`, `live-agent`) | `WSN_LIVE_VIA_WORKER` | `agent-no-web` | `live_lane` |
| The feed review (`review-feed`) | `WSN_REVIEW_VIA_WORKER` | `agent-no-web` | `feed_review` |
| The daily credentials check (`agent-ping`) | `WSN_PING_VIA_WORKER` | both, one job each | `ping` |

Unset flags mean the legacy in-container agent, and unsetting a flag is the rollback.

## Containers

All of them are under the compose profile `agents`, so neither `docker compose up -d` nor `--profile cron` starts them. The full path is `docker compose --profile cron --profile agents up -d`.

- **`agent-no-web`** (`docker/Dockerfile.worker`, `wsnotifier-worker`): no tools (`--restricted --tools ""`), no MCP, and one job at a time. Kinds `ping,dedupe,event_merge,prefetch_enrich,live_lane,feed_review`.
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

The worker's CLI version is pinned in `docker/Dockerfile.worker`, apart from `app`'s. After every bump, rerun the tool-surface check below.

| Network | Internal | Members |
|---|---|---|
| `default` | no | `app`, `db`, `mcp`, `caddy`, `bot` |
| `agents` | yes | `app`, `agent-no-web`, `anthropic-egress` |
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

- **Kinds per container.** `WSN_WORKER_KINDS` (comma-separated) is what a container accepts; unset means `dedupe,ping`. Any other kind is refused with `400 unknown kind`. A container that lists a web kind may list only web kinds and `ping`, otherwise it refuses to start. So the kinds that are handed stored data (`dedupe`, `event_merge`) never share a container with a lane that reads untrusted pages.
- **Slots.** `WSN_WORKER_SLOTS`, default 1, is how many jobs run at once. Each slot is one `claude` process of roughly 300–400 MB. A full worker answers `429`.
- **The repair turn** always runs with no tools, so it can only fix its answer, never fetch again.

## Research on the workers

With `WSN_RESEARCH_VIA_WORKER` set, `research` step 4 (and `wsnotifier agent`) runs in `cli._research_on_workers` instead of the legacy skill. Nothing before it changes (IWWF, CWSA, export, covered list, registry), and nothing after (assemble, validate, `research_checks`, ingest).

1. **Plan.** `research_lanes.plan(registry.json)` gives one lane per `web`/`rss`/`ics` entry, highest trust first, keyed by the entry's `lane`, then one `search` lane over the registry's countries and scopes (`worldwide` when the registry is empty). The search lane also gets `seeds.json` as `assignment.seeds`: pages it opens before it searches. These are stored events' pages and recent runs' `suggested_sources`, at most `WSN_SEED_LIMIT`. What they are and why: `research_seeds.py`.
2. **Lanes.** Every lane goes to `agent-web` at once as `event_lane`, with input `{assignment, window, covered}`. Lanes beyond the three slots get `429` and are resubmitted as slots free. A failed lane is retried once, except after `auth` or `limit`.
3. **Findings.** `app` writes each answer to `findings/<lane>.json` and each log to `agent-<report>-<lane>.log`. If every lane failed, the run fails on the first lane's failure, with no merge paid for.
4. **Merge.** One `event_merge` job goes to `agent-no-web`, with input `{lanes, known, window}`. Each lane is `ok` with its findings, or `failed` with its reason. `known` is every stored event minus those in this run's covered list. Over 1 MB, the run fails `invalid_output` before anything is sent. A dedupe holding the slot only delays the merge.
5. **Judgement.** `app` writes it to `merge.json`; from here both paths are the same.

The report row stays one per run:
- **cost:** every lane, retry and the merge, summed;
- **duration:** wall time;
- **exit and failure fields:** the merge's, or the first lane's when no merge ran;
- **result text:** one line per lane, then the merge's text.

No agent process ever sees `/work`; `app` writes every file there.

## Results on the workers

With `WSN_RESULTS_VIA_WORKER` set, `results` sends one `results_lane` job per exported event to `agent-web` at once (`cli._results_on_workers`), with input `{event}`: one entry of `results-events.json`. Slots, the `429` queue and the one retry work as for research lanes. `app` writes each answer to `results-findings/event-NN.json` and each log to `agent-results-event-NN.log`.

From there both paths are the same: `results.assemble` turns the findings into `results-output.json`, and a failed lane's event goes to `not_found` with its reason. The run fails only when every lane failed. `results` keeps no report row; cost and lines go to its log.

## Environment

| Variable | Used by | Meaning |
|---|---|---|
| `WSN_DEDUPE_VIA_WORKER` | `app` | `1` sends dedupe to `agent-no-web` |
| `WSN_WORKER_NO_WEB_URL` | `app` | set by compose to `http://agent-no-web:8080`; `http://127.0.0.1:8080` locally |
| `WSN_WORKER_NO_WEB_TOKEN` | `app` | the raw bearer token |
| `WSN_WORKER_TOKEN_SHA256` | `agent-no-web` | its hex SHA-256 |
| `WSN_RESEARCH_VIA_WORKER` | `app` | `1` sends the research agent step to the workers |
| `WSN_WORKER_WEB_URL` | `app` | set by compose to `http://agent-web:8080` |
| `WSN_WORKER_WEB_TOKEN` | `app` | `agent-web`'s raw bearer token |
| `WSN_WORKER_WEB_TOKEN_SHA256` | `agent-web` (as its `WSN_WORKER_TOKEN_SHA256`) | its hex SHA-256 |
| `WSN_RESULTS_VIA_WORKER` | `app` | `1` sends the results lanes to `agent-web` (its URL and token above) |
| `WSN_PREFETCH_ENRICH_VIA_WORKER` | `app` | `1` sends the enrichment to `agent-no-web` |
| `WSN_LIVE_VIA_WORKER` | `app` | `1` sends the livestream lanes to `agent-no-web` (haiku unless `LIVE_MODEL`/`AGENT_MODEL` is set) |
| `WSN_REVIEW_VIA_WORKER` | `app` | `1` sends the feed review to `agent-no-web` (sonnet unless `REVIEW_MODEL` is set) |
| `WSN_PING_VIA_WORKER` | `app` | `1` sends `agent-ping` to both workers, one `ping` each (needs both URLs and tokens) |
| `WSN_LANE_TIMEOUT_SECONDS`, `WSN_MERGE_TIMEOUT_SECONDS` | `app` | per-job timeouts, 900 (research, results and livestream lanes) and 600 |
| `WSN_SEED_LIMIT` | `app` | at most this many seeds for the search lane (20); `0` sends none |
| `WSN_WORKER_KINDS`, `WSN_WORKER_SLOTS` | worker | the kinds it accepts (`dedupe,ping`) and how many jobs it runs at once (1) |
| `WSN_WORKER_JOBS_DIR`, `WSN_WORKER_TTL_SECONDS` | worker | job directories (compose: `/jobs`), and how long a finished job is kept (86400 s) |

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
docker compose exec agent-no-web python -m wsnotifier.worker_checks network
docker compose exec agent-web    python -m wsnotifier.worker_checks tools --kind event_lane
docker compose exec agent-web    python -m wsnotifier.worker_checks tools --kind results_lane
docker compose exec agent-web    python -m wsnotifier.worker_checks network --web
```

- **`tools [--kind K]`** starts the worker's exact command for that kind (default `dedupe`) with the job's environment, and reads the CLI's `system/init` event. It then kills the CLI before any model call, so it is free and needs no network.
  - It passes when `mcp_servers` is empty and the tools are exactly the kind's: `StructuredOutput` (the one tool `--json-schema` adds) for `dedupe`, `event_merge`, `prefetch_enrich`, `live_lane` and `feed_review`, plus `WebFetch` and `WebSearch` for `event_lane` and `results_lane`.
  - On 2.1.289 dedupe gave `tools=['StructuredOutput'] mcp_servers=[]`. On 2.1.291 the lane gave `['StructuredOutput', 'WebFetch', 'WebSearch']`, so `--restricted` keeps the tools `--tools` names.
  - The same check found that the CLI's validator refuses the draft 2020-12 keywords `prefixItems` and `unevaluatedProperties`, failing the run before the model is called. `worker.cli_schema` hands the CLI a copy valid as both draft-07 (the CLI checks it so) and draft 2020-12 (the API checks the tool's schema so, and answered 400 to a draft-07 tuple in run 78). The worker validates every answer against the full schema itself.
- **`network`** checks the following:
  - Anthropic opens through the proxy and `example.com` is refused;
  - nothing opens directly;
  - `db` does not resolve;
  - the metadata address `169.254.169.254` is unreachable.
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
3. In another shell, set the flag, `WSN_WORKER_NO_WEB_URL=http://127.0.0.1:8080` and the token, then run the pipeline.

## Deploy and roll back

1. Add the token variables to `.env` and leave the flag unset.
2. `git pull`, then `docker compose --profile cron --profile agents up -d --build`. This recreates `app` on the new networks, and `app`'s entrypoint migrates.
3. Run both checks above inside the container.
4. Send one ping, the first paid call, on haiku:
   ```sh
   docker compose exec app python -c "from wsnotifier import workers; from wsnotifier.config import load_config; p, r = workers.run_job(load_config(), 'ping', None, model=None, timeout=180, log_path=None, log=print); print(p, r.ok, r.failure and r.failure.summary)"
   ```
   Expect `{'ok': True} True None`. Then read `docker compose logs anthropic-egress`.
5. Shadow-compare one run per pipeline: the legacy run first, then the same command with `-e <FLAG>=1`, on the same inputs.
6. Set the flag in `.env` and recreate `app`. Watch the next scheduled runs: the cron log, the worker and proxy logs, and the alerts.
7. To roll back, unset the flag and recreate `app`.

For dedupe, the shadow comparison is:

```sh
docker compose exec app wsnotifier dedupe --review
docker compose exec app sh -c 'cp /work/dedupe-candidates.json /work/dedupe-candidates.legacy.json; cp /work/dedupe-output.json /work/dedupe-output.legacy.json'
docker compose exec -e WSN_DEDUPE_VIA_WORKER=1 app wsnotifier dedupe --review
docker compose exec app cmp /work/dedupe-candidates.json /work/dedupe-candidates.legacy.json
```

For research, after both checks and a ping through each worker, run the shadow comparison on a day with no scheduled run. Use the same exported inputs for both paths; `wsnotifier agent` ingests nothing:

```sh
docker compose exec app wsnotifier export
docker compose exec app wsnotifier registry
docker compose exec app wsnotifier agent
docker compose exec app sh -c 'cp /work/research-output.json /work/research-output.legacy.json && cp /work/merge.json /work/merge.legacy.json && rm -rf /work/findings.legacy && cp -r /work/findings /work/findings.legacy'
docker compose exec -e WSN_RESEARCH_VIA_WORKER=1 app wsnotifier agent
docker compose exec app python - <<'EOF'
import json, pathlib
w = pathlib.Path("/work")
a = json.loads((w / "research-output.legacy.json").read_text())
b = json.loads((w / "research-output.json").read_text())
def ids(p):
    return {
        "new": sorted((e["name"], e["start_date"]) for e in p["new_events"]),
        "changed": {c["id"]: sorted(set(c) - {"id"}) for c in p["changed_events"]},
        "verified": sorted(p["verified_unchanged"]),
    }
for key in ("new", "changed", "verified"):
    x, y = ids(a)[key], ids(b)[key]
    print(key, "same" if x == y else f"
  legacy: {x}
  worker: {y}")
for d in ("findings.legacy", "findings"):
    for f in sorted((w / d).glob("*.json")):
        j = json.loads(f.read_text())
        print(d, f.name, j["source"]["status"], len(j["candidates"]))
EOF
```

For results there is no agent-only command. Redo one event the legacy skill already recorded and compare its riders and medals; this re-records it and edits its final post again:

```sh
docker compose exec app sh -c 'cp /work/results-output.json /work/results-output.legacy.json'
docker compose exec -e WSN_RESULTS_VIA_WORKER=1 app wsnotifier results <event_id> --force
```

For the enrichment, compare the payloads the two dry runs print. Each asks only for events whose inputs changed since they were stored, so most weeks it asks nothing (`cwsa-research --dry-run` works the same):

```sh
docker compose exec app wsnotifier iwwf-research --dry-run
docker compose exec -e WSN_PREFETCH_ENRICH_VIA_WORKER=1 app wsnotifier iwwf-research --dry-run
```

For the livestream check, a targeted run answers one event into `livestream-target-output.json` and leaves the day's file alone; compare it with that event's entry in `livestream-output.json`:

```sh
docker compose exec -e WSN_LIVE_VIA_WORKER=1 app wsnotifier live <event_id>
```

For the feed review, run both on the same morning and compare the two `reports` rows (`review_passed`, `review_cause`, `review_issues`). Each run adds a row and, if it fails, an alert; `--no-dedupe` keeps a found duplicate from being handed to the dedupe twice:

```sh
docker compose exec app wsnotifier review-feed --force --no-dedupe
docker compose exec -e WSN_REVIEW_VIA_WORKER=1 app wsnotifier review-feed --force --no-dedupe
```

To ping `agent-web`, pass its target: `workers.run_job(cfg, 'ping', None, ..., target=cfg.worker_web_target)`.

For `agent-ping`, there is nothing to compare: the worker run must log `agent ok on both workers`, and a failure alerts under `agent-ping` with the worker's name first:

```sh
docker compose exec -e WSN_PING_VIA_WORKER=1 app wsnotifier agent-ping
```

Judge each disagreement against the lane files. The evidence may differ; these must not:
- every event traces to a candidate;
- no IWWF or CWSA competition while it is covered;
- no field that was not read is nulled.

Repeat until one comparison is clean, ideally including a week where a known event's date moved. Then enable the flag, watch two scheduled runs (including `docker compose logs web-egress` for refused CONNECTs and unexpected hosts), and roll back once on purpose.
