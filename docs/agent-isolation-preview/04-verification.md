# Step 4 — Verification and rollout

## Unit tests

Worker (`tests/test_worker.py`, Starlette's test client, with `agent.invoke` faked):

- a `POST` with a wrong or missing token gets `401`; the right one gets `202`;
- the same `job_id` twice runs `invoke` once and gets `200` the second time;
- a second job while one is running gets `429`;
- `DELETE` cancels a running job and leaves a finished one alone;
- an unknown kind and an oversized input get `400`;
- the built command line is exactly the one in [the worker step](01-worker-service.md#running-claude);
- the child environment contains `CLAUDE_CODE_OAUTH_TOKEN` and no `WSN_` variable;
- an invalid answer triggers one repair turn with `--tools ""`, and a second invalid answer fails the job with `invalid_output`.

Client (`tests/test_workers.py`, a fake HTTP server or a patched `urlopen`):

- `done`, `failed`, `429`, `404` while polling, connection refused, and the deadline each map to the right `AgentResult` and `classify()` kind;
- the log is written to `log_path`, and a failing log fetch does not fail the run.

Dedupe (`tests/test_dedupe.py`):

- a second fixture next to `_agent` fakes `workers.run_job`;
- the dry-run / review / from-output test is parametrized over both paths;
- with the flag on, `run_dedupe_agent` is never called, and with it off, `run_job` is never called;
- a worker failure goes through `_agent_failed` and applies nothing.

Schema: the package and skill copies of the dedupe schema are byte-identical (`tests/test_package_data.py`, which needs the `dev` extra's setuptools).

`agent.invoke`: with `stdin` and `base_env` unset, behaviour is unchanged (the existing agent tests cover this); with them set, the subprocess receives that input and exactly that environment.

Checks (`tests/test_worker_checks.py`): how the tool surface and the network probes are judged, against canned init events and a fake CONNECT proxy.

## Tool-surface test

Proves what the model is given, from the CLI's own report rather than from its documentation. It is part of the worker package:

```
docker compose exec agent-no-web python -m wsnotifier.worker_checks tools
```

- It starts the worker's exact dedupe command, with the job's allowlisted environment and a fresh directory, switched to `--output-format stream-json --verbose`.
- It reads the first `system/init` event, then kills the CLI. That event arrives before any model call, so the check costs nothing and needs no network.
- **Pass:** `mcp_servers` is empty, and `tools` holds nothing but `StructuredOutput`. That is the one tool `--json-schema` adds; the model answers through it.

Run it after every CLI version bump in `docker/Dockerfile.worker`.

Calibrated on 2.1.289 (local, 2026-10-05): `tools=['StructuredOutput'] mcp_servers=[]`.

That calibration also found that the CLI refuses a schema naming the 2020-12 meta-schema (`--json-schema is not a valid JSON Schema: no schema with key or ref ...`). The worker drops `$schema` from the copy it passes (`worker.cli_schema`), and still validates against the full schema itself.

## Network probes

```
docker compose exec agent-no-web python -m wsnotifier.worker_checks network
```

| Check | Pass when |
|---|---|
| `CONNECT api.anthropic.com:443` through the proxy | tunnel opened (200) |
| `CONNECT platform.claude.com:443` through the proxy | tunnel opened (200) |
| `CONNECT example.com:443` through the proxy | refused (403) |
| `example.com:443` direct | no connection within 5 s |
| `db` | does not resolve |
| `169.254.169.254:80` direct | no connection within 5 s |

The tunnels are only opened; nothing is sent through them. Outside compose the proxy rows fail for want of `HTTPS_PROXY`, which is expected.

The proxy log (`docker compose logs anthropic-egress`) shows every host the CLI asked for. Widen `docker/egress-allowlist` only for what it shows a real run needed, and record it in the findings log.

## Local run on Windows

The worker needs `CLAUDE_CODE_OAUTH_TOKEN` even locally. Each job gets an empty config directory, so the interactive `claude login` is not visible to it.

1. `pip install -e ".[dev,worker]"`, then set `WSN_WORKER_TOKEN_SHA256` and `CLAUDE_CODE_OAUTH_TOKEN` in the shell.
2. `wsnotifier-worker --host 127.0.0.1 --port 8080`. There is no proxy locally; that is tested in compose only.
3. In another shell, set `WSN_DEDUPE_VIA_WORKER=1`, `WSN_WORKER_NO_WEB_URL=http://127.0.0.1:8080` and the token, then run `wsnotifier dedupe --review` against the dev database.
4. Compare with a legacy `wsnotifier dedupe --review` on the same candidates.

`python -m wsnotifier.worker_checks tools` also runs locally, with no token.

## Production runbook

All commands run on the host, in the checkout.

1. **Deploy.**
   - Generate the token and its hash (see [infrastructure](02-infrastructure.md#environment)) and add `WSN_WORKER_NO_WEB_TOKEN` and `WSN_WORKER_TOKEN_SHA256` to `.env`. Leave `WSN_DEDUPE_VIA_WORKER` unset.
   - Run `git pull`, then `docker compose --profile cron --profile agents up -d --build`.
   - `app`'s entrypoint runs `alembic upgrade head`, which applies `a9c3e5f17b42` (the three new failure kinds).
   - `docker compose ps` should show `agent-no-web` healthy.
2. **Checks.** Both must pass:
   ```
   docker compose exec agent-no-web python -m wsnotifier.worker_checks tools
   docker compose exec agent-no-web python -m wsnotifier.worker_checks network
   ```
3. **A real ping through the worker.** This is the first paid call, on haiku:
   ```
   docker compose exec app python -c "from wsnotifier import workers; from wsnotifier.config import load_config; p, r = workers.run_job(load_config(), 'ping', None, model=None, timeout=180, log_path=None, log=print); print(p, r.ok, r.failure and r.failure.summary)"
   ```
   Expect `{'ok': True} True None`. Then read `docker compose logs anthropic-egress` for any host it refused.
4. **Shadow review.** The legacy agent first, then the worker, on the same candidates:
   ```
   docker compose exec app wsnotifier dedupe --review
   docker compose exec app sh -c 'cp /work/dedupe-candidates.json /work/dedupe-candidates.legacy.json; cp /work/dedupe-output.json /work/dedupe-output.legacy.json'
   docker compose exec -e WSN_DEDUPE_VIA_WORKER=1 app wsnotifier dedupe --review
   docker compose exec app cmp /work/dedupe-candidates.json /work/dedupe-candidates.legacy.json
   docker compose exec app python -c "import json; v = lambda p: {x['id']: x['same'] for x in json.load(open(p))['verdicts']}; a, b = v('/work/dedupe-output.legacy.json'), v('/work/dedupe-output.json'); [print(i, 'legacy', a.get(i), 'worker', b.get(i)) for i in sorted(set(a) | set(b), key=lambda s: int(s[1:])) if a.get(i) != b.get(i)]"
   ```
   - `cmp` must print nothing; otherwise the two runs judged different candidate lists and the ids do not line up.
   - The last command prints only disagreements, with `None` for a candidate one side left out.
   - Apply nothing, or apply the worker's verdicts with `docker compose exec app wsnotifier dedupe --from-output` after reading them.
5. **Enable.** Set `WSN_DEDUPE_VIA_WORKER=1` in `.env` and `docker compose --profile cron --profile agents up -d` (this recreates `app`).
6. **Watch.** Watch the Monday 05:30 `dedupe` and the next `review-feed` that hands over event pairs: the cron log (`docker compose logs app`), the worker log, the proxy log, and the alerts. Record cost and duration against earlier legacy runs.
7. **Roll back once on purpose.** Unset the flag, recreate `app`, confirm the next run uses the legacy agent, then set it again.

## Acceptance

All tests pass. The tool-surface test and the network probes pass inside the production containers. One shadow comparison, one scheduled run and one `review-feed`-triggered run through the worker are recorded in the [findings log](README.md#findings-log).
