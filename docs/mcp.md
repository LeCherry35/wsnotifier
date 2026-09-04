# The MCP server

Twelve read tools over the six tables — `events`, `resources`, `event_streams`,
`stream_watches`, `reports`, `telegram_posts` — served over HTTP for any agent that
speaks MCP. It exists because the CLI has a subcommand per pipeline stage and no
general query surface: `wsnotifier status --limit N` is the only ad-hoc read there is,
and the fallback was hand-written SQL against the enum CHECKs and the partial unique
indexes, which is easy to get subtly wrong.

Two files. `wsnotifier/mcp_tools.py` is the database half and knows nothing about MCP;
`wsnotifier/mcp_server.py` is the protocol, transport and authentication half.

## HTTP, not stdio

A stdio server is a child process on a local path, so it only ever serves a client that
already has this checkout and its virtualenv. The requirement was that **any** MCP-capable
agent can connect, which makes it a network service: streamable HTTP on `/mcp`, behind a
TLS proxy, authenticated with a bearer token.

Any client needs three facts and nothing else — the URL, an `Authorization` header, and
the twelve tool names. Nothing in this repo configures one: there is no committed
`.mcp.json`, because a checkout with no server running would only report
`ConnectionRefused` on every session. Wire up a client when you want one:

```bash
claude mcp add --transport http wsdb https://wsdb.example.com/mcp \
  --header "Authorization: Bearer $WSN_MCP_TOKEN"
```

This project ships one client of its own: `--profile bot`, a Telegram bot that puts a
Claude Code conversation over these twelve tools and nothing else (`docs/bot.md`). It is a
client like any other - it holds a `.mcp.json`, connects over the public URL, and has no
privilege here that a `curl` with the same token would not.

## It can only read

There is no write mode to switch off. Enforced three times over, and each layer catches
what the one above it would miss.

**1. No write tool exists.** `mcp_tools.py` has no `create_row` to register. `events_create`
is not refused — it is absent from the tool list, so a caller gets `Unknown tool`.

**2. The connection is held read-only.** `default_transaction_read_only=on` and
`statement_timeout=15000` as libpq options, set at connection startup, plus
`autoflush=False`. This catches the case the first layer misses: a read path that writes
by accident, which SQLAlchemy autoflush will happily do if an ORM object is loaded, an
attribute touched, and another query issued.

**3. The role cannot write.** In deployment the server connects as `wsn_ro`, which holds
`SELECT` on `public` and nothing else — see `docker/readonly-role.sql`. The other two
layers are application code, and this endpoint faces the internet; a `GRANT` is enforced
by Postgres whatever the process does. **This is the layer that still holds if the MCP
container is compromised outright**, and it is the reason the endpoint can be public at
all.

`tests/test_mcp.py` has a test per layer: the registered tool list is exactly twelve names
with no `create`/`update`/`delete`/`sql` among them, and the connection refuses an
`INSERT` with `psycopg.errors.ReadOnlySqlTransaction`.

## Not for the pipeline

The three skills never touch the database. They read and write JSON handoff files, and the
Python side is the only thing that runs a statement — see `docs/commands.md`. Every row
the pipeline writes has been through `wsnotifier/validate.py` first, which is what makes a
headless run deterministic.

**This server is not in the `--allowedTools` lists in `wsnotifier/agent.py`, and should not
be added without deciding to.** The reason is no longer "it could write outside the
validated path" — it cannot write at all. The reason is that an agent which queries the
catalogue directly is a different pipeline than the one the tests cover: the skills are
handed `registry.json`, `known-events.json` and `platforms.json`, projections written per
run, and what they can see is part of their contract.

## Configuration

Everything is environment, and `.env.example` documents each one. The three the container
requires:

| | |
|---|---|
| `WSN_MCP_TOKEN` | the bearer token. Required, ≥32 characters, no unauthenticated mode |
| `WSN_MCP_DATABASE_URL` | the `wsn_ro` URL; falls back to `DATABASE_URL` for a local run |
| `MCP_DOMAIN` | the public hostname — the allowed `Host`, and Caddy's certificate under `mcp-tls` |

`WSN_MCP_HOST`, `WSN_MCP_PORT`, `WSN_MCP_ALLOWED_HOSTS` and `ACME_EMAIL` are optional and
defaulted.

`WSN_MCP_ALLOWED_HOSTS` holds `Host` values; the `Origin` list is *derived* from it, not
the same list, because an `Origin` carries a scheme and a `Host` does not. Passing hosts as
origins hides well — a CLI client sends no `Origin` and works, a browser client sends one
and gets a 403 naming the host being served. Binding a non-loopback interface without the
variable is refused at startup.

It reads `config.database_url()` rather than `load_config()` on purpose: answering a
`SELECT` has no business demanding `LOOKAHEAD_DAYS` or a writable `WORK_DIR`.

Install the dependency with `pip install -e ".[mcp]"` (or `".[dev]"`). It is an optional
extra so the pipeline install stays lean — `docker/Dockerfile` does not ask for it.

## Running it

```bash
docker network create edge                              # once per host
docker compose --profile mcp up -d --build              # the server
docker compose --profile mcp --profile mcp-tls up -d    # and Caddy in front of it
```

Its own profile, so neither a bare `docker compose up -d` nor `--profile cron` starts an
internet-facing service by accident. The same cuts the other way on an update: name every
profile you run in one `up`, or the ones you leave out keep their old image
(`docs/deploy.md`, *Updating*). Caddy is a second profile again, because it needs
host ports 80 and 443 — see *Behind a proxy you already run* below. `edge` is external and
Compose will not create it, so `--profile mcp` refuses to start until it exists.

For development, against the compose database and with no role or certificate:

```bash
WSN_MCP_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(32))") \
  .venv/Scripts/wsnotifier-mcp --host 127.0.0.1 --port 8000
```

### Two containers, not one

`docker/Dockerfile.mcp` is a separate image, and the separation is the point.
`docker/Dockerfile` carries Node 22, npm, the pinned Claude Code CLI and supercronic,
because the scheduled pipeline shells out to an agent. Sharing it would put a binary that
authenticates with a Claude subscription inside the one container reachable from the
internet. The MCP image is `python:3.12-slim` plus the package: no Node, no CLI, no
supercronic, and no alembic either — so this service cannot migrate anything, and cannot
race `app` doing it on startup.

The service also runs `read_only`, with `cap_drop: [ALL]` and `no-new-privileges`. It
answers `SELECT`s; it needs nothing else.

### Behind a proxy you already run

`--profile mcp-tls` takes host ports 80 and 443. A host already serving something else has
neither to give, and the bind failure aborts the whole `up` — so leave that profile out and
let the proxy that is already there serve this name too. Authentication is the server's own,
not the proxy's, so nothing is lost by fronting it differently. What is lost is automatic
certificates: issuing and renewing them was the only thing the bundled Caddy did.

Two compose projects get one network each and cannot resolve each other, so they need a
shared one — `edge`, created above.

Only `mcp` joins it — `db` stays on the project's own network, so the proxy's stack can
reach the server and not the database. Add the same two lines to the proxy's service in
its own compose file, and it reaches this one as `mcp:8000`.

**The path is `/mcp`, not `/`.** A proxy that forwards to the container root gets a 404
from a server that is working perfectly. Preserve the request URI and point clients at
`https://<domain>/mcp`.

```nginx
server {
    listen 443 ssl;
    server_name wsdb.example.com;
    ssl_certificate     /etc/nginx/certs/origin.pem;
    ssl_certificate_key /etc/nginx/certs/origin.key;

    location / {
        # A variable + resolver, so nginx resolves per request rather than at
        # startup: with a literal upstream it refuses to boot while this
        # container is down, taking every other site on the proxy with it.
        resolver 127.0.0.11 valid=10s ipv6=off;
        set $upstream http://mcp:8000;
        proxy_pass $upstream$request_uri;

        proxy_set_header Host $host;   # without this: 421 Invalid Host header
        proxy_http_version 1.1;
    }
}
```

`proxy_set_header Host` is the line to get right: nginx rewrites `Host` to the upstream's
name by default, and the server answers only to `WSN_MCP_ALLOWED_HOSTS`. Caddy preserves
it, so this is easy not to know you need. No `Upgrade`/`Connection` headers and no
unbuffered-SSE handling: the transport is streamable HTTP configured with
`json_response=True`, so every reply is a complete `application/json` body.

Smoke-test the proxy with `/healthz`, which needs no token — it separates "the route is
wrong" from "the token is wrong" in one request:

```bash
curl -sI https://wsdb.example.com/healthz          # 200, no Authorization header
curl -s https://wsdb.example.com/mcp -H "Authorization: Bearer $WSN_MCP_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

A 401 means the token; a 404 means the path lost its `/mcp`; a 421 means the `Host` header.

### The `wsn_ro` role

Provisioned once per deployment, and **not** by Alembic — roles are cluster state, not
schema state, and `entrypoint.sh` runs `alembic upgrade head` on every container start:

```bash
docker compose exec -T db psql -U wsn -d wsnotifier \
  -v pw="$WSN_MCP_DB_PASSWORD" -f - < docker/readonly-role.sql
```

Idempotent, so re-running it is the right way to repair privileges. It ends with `ALTER
DEFAULT PRIVILEGES`, which is the line that is easiest to forget and slowest to notice
missing: without it the next migration adds a table `wsn_ro` cannot read, and the first
sign is a tool call failing months later.

## The tools

- `<table>_list(...)` — every filter optional and combined with AND, plus `q` for a
  case-insensitive substring search across that table's text columns, plus range bounds
  where they make sense (`start_from`/`start_to` on events, `due_before` on watches,
  `day_from`/`day_to` on streams). Returns the rows *and* the total, which may exceed
  `limit`, so a caller knows when it is seeing a page. `limit` is capped at 500 — over the
  cap is an error, not a silent clamp.
- `<table>_get(id)` — one row, every column. A missing row is an error, not an empty result.

Tool schemas are generated from `wsnotifier/models.py`, so the enum tuples arrive as JSON
Schema enums and a column added to a model reaches the tools with no second list to update.
`q` escapes its own `%` and `_`, so a caller searching for a literal percent sign does not
match every row.

## Watching it

Every call logs one line to stdout, where `docker compose logs mcp` finds it: tool name,
arguments, row count, duration, outcome, and the caller's IP. A request refused at the
door logs the IP and the path at `WARNING`.

"Every call" includes the ones no tool runs. The SDK validates arguments before invoking
anything, so a bad enum or an unknown tool name — what a probe sends — is refused above the
tool; the line comes from `CallLog`, a middleware wrapping `tools/call`, so those are
logged too. Both fields quoting the caller are flattened to one line and truncated.

This is the only way a leaked token would ever be noticed being used, which matters because
of what such a token reaches: a full read of `telegram_posts.body` and `chat_id` — the
channel's identity and every message sent to it — plus `reports.error`, `comment` and
`platform_notes`, which carry arbitrary agent prose and failure text. The rest is public competition data. No
credentials are in the database at all; they are in `.env`, and the `mcp` service is
deliberately given only three variables so that the Telegram and Claude tokens are not in
its environment.

There is no rate limiting. Caddy's `rate_limit` is a third-party module needing a custom
`xcaddy` build, which is more machinery than this warrants today. If the logs ever show
token-guessing, the cheap answers are a `fail2ban` filter over those logs, or rotating
the token.

## No advisory lock

The three keys in `wsnotifier/db.py` stop whole *pipelines* overlapping and
double-inserting. Nothing here writes, so there is nothing to serialise, and taking a
pipeline key would block a query behind an hour-long agent run for nothing. If you want to
know whether a run is live before trusting what you read, `wsnotifier status` shows which
locks are held.
