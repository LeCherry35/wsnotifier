# The scheduled container

`docker compose --profile cron up -d --build` starts the database and `app`:
supercronic running `docker/crontab`. First deployment: `docs/deploy.md`. What
runs when, and why: `docs/schedule.md`.

## What it is

- `python:3.12-slim-bookworm`, Node from `node:22-bookworm-slim` for the Claude
  Code CLI (`CLAUDE_CODE_VERSION`, pinned), and supercronic pinned by sha256.
- Runs as the non-root user `wsn`. This is required: the CLI refuses
  `--permission-mode bypassPermissions` as root.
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
(`docs/deploy.md` § 2). Test it:

```bash
docker compose --profile cron exec app claude -p 'reply with the single word ok'
```

**Fallback: copy an interactive login** if `setup-token` is unavailable. The
entrypoint reports which credential it found.

```powershell
docker compose --profile cron cp `
  $env:USERPROFILE\.claude\.credentials.json app:/home/wsn/.claude/.credentials.json
docker compose --profile cron restart app
```

It lives in the writable `claude_home` volume, because the CLI refreshes it every
few hours. The copy and your own login then refresh separately and eventually one
stops working, so prefer the token.

## Other profiles

| Profile | Service | Guide |
| --- | --- | --- |
| `mcp` | the read-only MCP server (`docker/Dockerfile.mcp`) | `docs/mcp.md` |
| `mcp-tls` | Caddy, TLS for the MCP server; takes ports 80/443 | `docs/mcp.md` |
| `bot` | the Telegram chat bot (same image, own entry point) | `docs/bot.md` |

None starts without its profile being named, and none is rebuilt unless named on
update (`docs/deploy.md` § *Updating*).

```bash
docker compose --profile mcp logs -f mcp        # one line per tool call
docker compose --profile mcp-tls logs -f caddy  # certificates
docker compose logs -f bot                      # one line per answer
```
