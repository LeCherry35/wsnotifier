# The scheduled container

`docker compose --profile cron up -d --build` starts the database, `app`
(supercronic running `docker/crontab`, filled from `CRON_*` at start) and the two agent workers it sends every
agent job to, with their proxies (`docs/workers.md`). First deployment:
`docs/deploy.md`. What runs when, and why: `docs/schedule.md`.

## What it is

- `python:3.12-slim-bookworm` and supercronic pinned by sha256. No Node and no
  Claude Code CLI: the workers run the agents.
- Runs as the non-root user `wsn`.
- The entrypoint runs `alembic upgrade head`, then starts supercronic.
- Reads `.env` via `env_file`; `compose.yaml` overrides `DATABASE_URL`.

## Watching it

```bash
docker compose --profile cron logs -f app                        # job output
docker compose --profile cron exec app wsnotifier status         # runs in flight
docker compose --profile cron exec app wsnotifier telegram-check
docker compose --profile cron exec app wsnotifier post-week --dry-run
```

Any job can be run now with `exec app wsnotifier <command>`. The posting jobs
are keyed, so running one before its slot means the cron posts nothing.

## Agent authentication

`CLAUDE_CODE_OAUTH_TOKEN` in `.env`, from `claude setup-token`
(`docs/deploy.md` § 2). compose hands it to the workers and the bot, not to
`app`. Test it, and that both workers answer:

```bash
docker compose --profile cron exec app wsnotifier agent-ping
```

After replacing the token, recreate the workers:
`docker compose --profile cron up -d agent-no-web agent-web`.

## Other profiles

| Profile | Service | Guide |
| --- | --- | --- |
| `mcp` | the read-only MCP server (`docker/Dockerfile.mcp`) | `docs/mcp.md` |
| `mcp-tls` | Caddy, TLS for the MCP server; takes ports 80/443 | `docs/mcp.md` |
| `bot` | the Telegram chat bot (`docker/Dockerfile.bot`, with the CLI) | `docs/bot.md` |
| `agents` | the two agent workers without `app`, to test them | `docs/workers.md` |

None starts without its profile being named, and none is rebuilt unless named on
update (`docs/deploy.md` § *Updating*).

```bash
docker compose --profile mcp logs -f mcp        # one line per tool call
docker compose --profile mcp-tls logs -f caddy  # certificates
docker compose logs -f bot                      # one line per answer
```
