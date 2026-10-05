# Target architecture

Trusted pipeline code, restricted model execution, public-web research and interactive database access run in separate containers. Agents receive a prompt and return an answer; they hold no data, credentials or files beyond that.

```mermaid
flowchart TB
    internet((Internet))
    telegram[Telegram API]
    anthropic[Anthropic API/auth]

    db[(db)]
    app[app]
    no_web[agent-no-web]
    anthropic_egress[anthropic-egress]
    web[agent-web]
    web_egress[web-egress]
    wsdb[wsdb-mcp]
    caddy[caddy]
    bot[bot]

    app <-->|domain read/write, agent_jobs| db
    app -->|HTTP jobs| no_web
    app -->|HTTP jobs| web

    no_web --> anthropic_egress --> anthropic
    web --> web_egress --> internet

    app --> telegram
    app --> internet

    wsdb -->|SELECT-only role| db
    caddy --> wsdb
    internet --> caddy
    bot -->|read-only MCP| wsdb
    bot --> telegram
    bot --> anthropic
```

## Core pipeline containers

### `db`

PostgreSQL, unchanged, plus one app-owned table, `agent_jobs`: one row per worker job, written before the job is sent. Only `app` reads or writes it.

### `app`

The trusted deterministic application and scheduler. Responsibilities:

- migrations, cron schedule and deterministic source fetching;
- selecting work and preparing compact agent inputs;
- splitting work into lanes, recording every job in `agent_jobs`, then calling the workers with bounded concurrency;
- merging lanes (deterministic Python, or a no-web merge job for event research);
- authoritative schema and cross-input validation against package-owned schemas, domain transactions, reports, alerts;
- Telegram publishing.

After cutover it contains no Claude Code, Claude credentials or skills. Commands stay synchronous: `wsnotifier live` returns only when its jobs are finished or past their deadline, so cron chains such as `live && post-today` keep working.

## Agent execution containers

Both workers run the same image and supervisor (`wsnotifier-worker`) under one non-root UID. Configuration decides which job kinds a worker accepts, and a worker refuses any other kind.

Each worker has its own bearer token. `app` holds the raw tokens; a worker holds only the SHA-256 of its own and compares in constant time, so nothing a job can read authenticates to a worker. Each job runs with its own `HOME`, `CLAUDE_CONFIG_DIR`, working directory and session directory.

### `agent-no-web`

Kinds: `ping`, `iwwf_enrich`, `dedupe`, `feed_review`, `event_merge`.

Claude runs with `--restricted --tools ""`: no tools. Everything it needs is in the prompt. It can reach only `anthropic-egress`.

### `agent-web`

Kinds: `ping`, `web_ping`, `event_lane`, `livestream_lane`, `resource_lane`, `results_lane`.

Claude runs with `--restricted --tools "WebFetch,WebSearch"`, one lane per job. It can reach only `web-egress`.

### Egress proxies

Both use an existing CONNECT proxy (smokescreen recommended), configured differently. Neither intercepts TLS, so they control destinations, not content.

- `anthropic-egress` allows the Anthropic API and OAuth hosts only.
- `web-egress` allows public destinations on ports 80 and 443, and refuses any connection whose resolved address is loopback, private, link-local, metadata, host or Compose.

## Interactive read-only containers

`wsdb-mcp`, `caddy` and `bot` are unchanged and never used by pipeline agents. `bot` gets its own image when Claude Code leaves the `app` image.

## Network boundaries

- `backend`: `db`, `app`, `wsdb-mcp`.
- `agents-no-web` (internal): `app`, `agent-no-web`, `anthropic-egress`.
- `agents-web` (internal): `app`, `agent-web`, `web-egress`.
- `egress`: the two proxies, with outbound internet routing.
- `edge`: `caddy` and `wsdb-mcp`, only when public MCP access is enabled.

`app` joins both agent networks to call the workers and exposes no listening port there. No worker shares a network with `db`, the other worker, `wsdb-mcp`, Caddy, the Docker API or host services.

## Trust rule

Agents propose data; they cannot change anything. A result becomes authoritative only after `app` validates it against the package-owned schema and the input it sent, and commits it through the normal deterministic transaction.
