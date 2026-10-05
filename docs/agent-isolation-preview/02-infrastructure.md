# Step 2 — Infrastructure

## Goal

The smallest infrastructure that runs the worker isolated from the database and the open internet: one image, two services, two networks and four environment variables.

## Image: `docker/Dockerfile.worker`

Built like `docker/Dockerfile`, minus what the worker does not need:

- Node copied from `node:22-bookworm-slim`, as in `Dockerfile`;
- **its own Claude Code pin**, `2.1.289`, new enough for `--restricted`, `--tools`, `--json-schema` and `--append-system-prompt-file`. `app` stays on `2.1.241` until the pilot is over;
- user `wsn` with uid 10001, as in the other images;
- `COPY pyproject.toml` and `wsnotifier/`, then `pip install "/app[worker]"`. An extra always comes with the base dependencies, so SQLAlchemy and the rest are in the image too; they are installed, not configured;
- no supercronic, no alembic, no `docker/crontab`, no `.claude`;
- `ENTRYPOINT ["wsnotifier-worker", "--host", "0.0.0.0", "--port", "8080"]`.

## Compose services

Both services go under a new profile `agents`, so neither `docker compose up -d` nor `--profile cron` starts them by surprise. The full path is `docker compose --profile cron --profile agents up -d`.

### `agent-no-web`

- `build: docker/Dockerfile.worker`.
- **No `env_file`.** It names its variables, the same rule `mcp` and `bot` already follow:
  - `CLAUDE_CODE_OAUTH_TOKEN`;
  - `WSN_WORKER_TOKEN_SHA256`;
  - `HTTPS_PROXY` and `HTTP_PROXY` set to `http://anthropic-egress:4750`;
  - `WSN_WORKER_JOBS_DIR=/jobs`.
  The telemetry and auto-update switches are set by the worker on each child, not here.
- `networks: [agents]` only — not `default`, so `db` does not resolve and cannot be reached.
- Hardening: `read_only: true`; tmpfs `/jobs` (64 MB, owned by uid 10001, mode 0700) and `/tmp` (64 MB); `cap_drop: [ALL]`; `no-new-privileges`; `mem_limit: 1g`; `pids_limit: 256`.
- A healthcheck on `/healthz`, as on `mcp`. No published port, no volumes, and `app` does not wait on it.

### `anthropic-egress`

- tinyproxy from Alpine 3.20 (`docker/Dockerfile.egress`), running as the package's unprivileged `tinyproxy` user.
- `docker/tinyproxy.conf` and `docker/egress-allowlist` are mounted read-only, like the Caddyfile, so changing the allowlist is a restart.
- `FilterDefaultDeny Yes` with the allowlist `^api\.anthropic\.com$`, and `ConnectPort 443`. Anything else gets `403`. Add a host only when the log shows the pinned CLI needs it, and record it in the findings log.
- `networks: [agents, egress]`. Same hardening as the worker, minus the limits.
- `LogLevel Connect` logs each request with its host and whether the filter refused it. It cannot see inside TLS.

## Networks

```yaml
networks:
  agents:
    internal: true   # no route out; app, agent-no-web, anthropic-egress
  egress: {}         # outbound; anthropic-egress only
```

- `app` joins `agents` **in addition to** `default`. Naming networks on a service drops the implicit default, so `app` must list both.
- `app`'s `environment` sets `WSN_WORKER_NO_WEB_URL: http://agent-no-web:8080`, next to the `DATABASE_URL` override, so `.env` can keep the local value.
- The worker is on `agents` only: it can reach `app` (which listens on nothing) and the proxy, and nothing else.
- `db`, `mcp`, `caddy` and `bot` are unchanged.

## Environment

In `.env.example`, section *The agent worker (dedupe pilot)*, all commented out. It also lists the optional `WSN_WORKER_JOBS_DIR` and `WSN_WORKER_TTL_SECONDS`.

| Variable | Used by | Meaning |
|---|---|---|
| `WSN_DEDUPE_VIA_WORKER` | `app` | `1` sends dedupe to the worker; unset is the legacy agent |
| `WSN_WORKER_NO_WEB_URL` | `app` | `http://agent-no-web:8080` in compose; `http://127.0.0.1:8080` locally |
| `WSN_WORKER_NO_WEB_TOKEN` | `app` | the raw bearer token |
| `WSN_WORKER_TOKEN_SHA256` | worker | hex SHA-256 of that token |

Generate both values once:

```sh
token=$(python -c "import secrets; print(secrets.token_urlsafe(32))")
printf %s "$token" | sha256sum
```

## Deploy on the production host

1. `git pull`, then build: `docker compose --profile cron --profile agents build`.
2. Add the four variables to `.env`.
3. `docker compose --profile cron --profile agents up -d` (recreates `app` with the new network).
4. Run the network probes from [verification](04-verification.md#network-probes).
5. Run `wsnotifier dedupe --review` through the worker (the flag can be set for one command with `-e`).

Leave `WSN_DEDUPE_VIA_WORKER` unset until the rollout step in [verification](04-verification.md#production-rollout). `docs/deploy.md` gets this section only after the pilot succeeds.

## Acceptance

`docker compose config` is valid with and without the `agents` profile. The worker container resolves `anthropic-egress` but not `db`, and `app` reaches `http://agent-no-web:8080/healthz`.
