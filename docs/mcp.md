# The MCP server

Twenty read tools (`<table>_list`, `<table>_get`) over ten tables: `events`,
`resources`, `event_streams`, `stream_watches`, `reports`, `telegram_posts`,
`locations`, `sportsmen`, `medals`, `not_duplicates`. `q` also matches the
`aliases` of riders and places.
Streamable HTTP on `/mcp`, bearer-token auth, for any MCP client.
`wsnotifier/mcp_tools.py` is the database half; `wsnotifier/mcp_server.py` the
protocol, transport and auth.

```bash
claude mcp add --transport http wsdb https://wsdb.example.com/mcp \
  --header "Authorization: Bearer $WSN_MCP_TOKEN"
```

No `.mcp.json` is committed. The chat bot (`docs/bot.md`) is one client.

## It can only read

Three layers:

1. **No write tool exists.** The tool list is exactly twenty names.
2. **The connection is read-only**: `default_transaction_read_only=on`,
   `statement_timeout=15000`, `autoflush=False`.
3. **The role cannot write.** In deployment it connects as `wsn_ro`, which has
   `SELECT` on `public` only (`docker/readonly-role.sql`). This holds even if the
   container is compromised.

`tests/test_mcp.py` tests each layer.

It is **not** in the pipeline's `--allowedTools`: the skills see only the
projections they are handed, and that is part of their contract.

## The tools

- `<table>_list(...)`: optional filters combined with AND; `q`, a
  case-insensitive substring search over the table's text columns (`%` and `_`
  escaped); ranges `start_from`/`start_to` (events), `started_from` (reports),
  `created_from` (posts), `due_before` (watches), `day_from`/`day_to` (streams).
  Returns rows and the total. `limit` over 500 is an error.
- `<table>_get(id)`: one row, every column; a missing row is an error.

Schemas are generated from `wsnotifier/models.py`, so enums and new columns
arrive automatically **once the image is rebuilt**. A tool missing an enum value
or a column that `models.py` has means a stale `mcp` image.

## Configuration

| | |
| --- | --- |
| `WSN_MCP_TOKEN` | required, ≥32 characters |
| `WSN_MCP_DATABASE_URL` | the `wsn_ro` URL; falls back to `DATABASE_URL` locally |
| `MCP_DOMAIN` | public hostname: the allowed `Host`, and Caddy's certificate |
| `WSN_MCP_HOST`, `WSN_MCP_PORT`, `WSN_MCP_ALLOWED_HOSTS`, `ACME_EMAIL` | optional |

Allowed `Origin`s are derived from `WSN_MCP_ALLOWED_HOSTS` (with a scheme).
Binding a non-loopback interface without it is refused. It reads only
`config.database_url()`, so it needs no `LOOKAHEAD_DAYS` or `WORK_DIR`.

Install with `pip install -e ".[mcp]"`.

## Running it

```bash
docker network create edge                              # once per host
docker compose --profile mcp up -d --build              # the server
docker compose --profile mcp --profile mcp-tls up -d    # plus Caddy for TLS
```

- `mcp` is the server; `mcp-tls` is Caddy, which gets a Let's Encrypt
  certificate and needs host ports 80 and 443. Both are opt-in profiles, so
  nothing internet-facing starts by accident.
- On every update, name every profile you run, or the ones left out keep their
  old image (`docs/deploy.md` § *Updating*).
- Its own image (`docker/Dockerfile.mcp`): no Node, no Claude CLI, no alembic.
  It runs `read_only`, `cap_drop: [ALL]`, `no-new-privileges`, and gets three
  environment variables by name, none of them a Telegram or Claude token.

Locally, without a role or certificate:

```bash
WSN_MCP_TOKEN=$(python -c "import secrets; print(secrets.token_urlsafe(32))") \
  .venv/Scripts/wsnotifier-mcp --host 127.0.0.1 --port 8000
```

### Behind a proxy you already run

Leave out `mcp-tls` and point your proxy at `mcp:8000` over the shared external
`edge` network (add `edge` to the proxy's service too; `db` is not on it).

`mcp` is also on the internal `agents` network, where agent-no-web's
`wsdb_audit` job reaches it as `http://mcp:8000/mcp` (docs/workers.md, *The one
MCP kind*); `mcp:8000` is in `WSN_MCP_ALLOWED_HOSTS` for that.

- **Keep the `/mcp` path**: forward the request URI unchanged.
- **Preserve `Host`** (nginx rewrites it by default): the server answers only
  `WSN_MCP_ALLOWED_HOSTS`.
- No SSE settings needed: replies are plain JSON (`json_response=True`).

```nginx
server {
    listen 443 ssl;
    server_name wsdb.example.com;
    ssl_certificate     /etc/nginx/certs/origin.pem;
    ssl_certificate_key /etc/nginx/certs/origin.key;

    location / {
        # resolve per request, so nginx still boots while this container is down
        resolver 127.0.0.11 valid=10s ipv6=off;
        set $upstream http://mcp:8000;
        proxy_pass $upstream$request_uri;
        proxy_set_header Host $host;   # without this: 421
        proxy_http_version 1.1;
    }
}
```

```bash
curl -sI https://wsdb.example.com/healthz          # 200, no token needed
curl -s https://wsdb.example.com/mcp -H "Authorization: Bearer $WSN_MCP_TOKEN" \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

401 = token, 404 = path lost `/mcp`, 421 = `Host` header.

### The `wsn_ro` role

Created once per deployment, not by Alembic (roles are cluster state):
`docs/deploy.md` § 8 has the command. The script is idempotent; its `ALTER
DEFAULT PRIVILEGES` line makes future tables readable too.

## Watching it

One log line per `tools/call`, including calls refused before reaching a tool
(bad arguments, unknown tool): tool, arguments, row count, duration, outcome,
caller IP. Auth failures log IP and path at `WARNING`. This is how a leaked token
would be noticed; it can read every post body and every report's agent prose.
There is no rate limiting; if logs show token guessing, rotate the token or add
`fail2ban`.

It takes no advisory lock, since it writes nothing. `wsnotifier status` shows
whether a run is in flight.
