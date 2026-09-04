# The scheduled container

`docker compose --profile cron up -d --build` starts the database and the `app`
service: supercronic running `docker/crontab`, which is the whole schedule.

This file is the operating guide. For a first deployment onto a machine that has
nothing set up yet, follow `docs/deploy.md` instead and come back here.

| | When | What |
| --- | --- | --- |
| `wsnotifier research` | Thu + Sun 06:00 | export → prefetch → agent → validate → ingest → report row |
| `wsnotifier live && live-state && post-today` | daily 07:02 | today's livestream check, what those broadcasts are doing, then one post per event running |
| `wsnotifier post-month` | Mondays 08:00 | the next 30 days, pinned; deletes the one it replaces |
| `wsnotifier post-week` | Mondays 08:10 | the week's roundup, Monday to Sunday |
| `wsnotifier live-due ; live-state && post-today --refresh` | every 15 min | re-checks events with no stream link yet, asks known streams whether they have started or ended, and moves their posts |

Times are the container's, which is `TZ` from `.env` and UTC if you do not set
one — with two exceptions the day-of jobs own: which events count as "today" is
UTC regardless, and `STREAM_DEADLINE_HOUR` is read at the venue.

The two day-of lines are chained with `&&` rather than split: `post-today` reads
the output `live` has just written, so they are one job or neither.

The quarter-hourly line is the retry ladder (`docs/schedule.md`) followed by the
broadcast lifecycle. It is cheap on almost every tick — with nothing due it is
one indexed query, no lock and no agent call — because most of what it would ask
was already answered at 07:02. `live-state` never calls the agent at all: it is
one HTTP GET per event that has a stream today.

Every job is idempotent, so a tick that fires twice costs nothing: `research`
takes an advisory lock and records a `locked_out` report rather than
double-inserting, and both roundups are keyed on the period they cover.

## Authenticating the agent

This is the one manual step, and it has to happen before the first research run.

There is no API key. The agent authenticates with a Claude subscription, and
`wsnotifier/agent.py` strips `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` from
its environment so neither can quietly bill the API account instead.

**Run this once, on any machine where a browser can open** — your laptop is
fine, it does not have to be the host that will run the container:

```powershell
claude setup-token
```

It prints a long-lived token. Put it in the **remote host's** `.env`:

```
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-...
```

`compose.yaml` passes `.env` to the container through `env_file`, and
`agent.py` leaves this variable alone, so the `claude -p` subprocess picks it up
with no further wiring. Verify before waiting for Thursday:

```powershell
docker compose --profile cron exec app claude -p 'reply with the single word ok'
```

That is a real but tiny agent call. If it answers, the research job will
authenticate.

Three things worth knowing.

**It needs a browser exactly once, and not on the remote host.** That is the
whole reason to prefer it over copying a login: `claude setup-token` completes
an OAuth flow, and a headless server has nowhere to complete one. The token it
produces is the only secret the remote machine ever sees.

**It is a live credential.** Anyone holding it can spend your subscription.
Treat `.env` on the remote host the way you treat `TELEGRAM_BOT_TOKEN` — it is
gitignored here, and it should be `chmod 600` there.

**It is long-lived, not eternal.** When it lapses the research job starts failing
with an auth error; `claude setup-token` again and replace the line. Nothing
else changes.

### The fallback: copying an interactive login

If `setup-token` is unavailable to you, the container also accepts a copy of the
credentials an interactive `claude login` writes. The entrypoint reports which
of the two it found at startup.

```powershell
docker compose --profile cron cp `
  $env:USERPROFILE\.claude\.credentials.json app:/home/wsn/.claude/.credentials.json
docker compose --profile cron restart app
```

It goes into the `claude_home` volume, which the container can write — and it
must be writable, because the access token inside lasts only a few hours and the
CLI refreshes it in place. This path is worse than the token on a remote host
for two reasons: the copy and the original refresh independently from the same
starting point and will eventually diverge, and re-seeding after that means
having a browser-logged-in machine to hand. Use the token unless you cannot.

## Watching it

```powershell
docker compose --profile cron logs -f app     # supercronic passes job output through
docker compose --profile cron exec app wsnotifier telegram-check
docker compose --profile cron exec app wsnotifier post-week --dry-run
```

`--dry-run` is on every posting command and sends nothing, which makes it the
safe way to see what a tick would have said.

To force a job now rather than waiting for its slot:

```powershell
docker compose --profile cron exec app wsnotifier post-month --dry-run
docker compose --profile cron exec app wsnotifier post-month
```

The second is safe to run twice — the roundup is keyed on the week's Monday, so
the cron will find it already sent and post nothing.

## What the container is

`python:3.12-slim-bookworm`, plus Node copied from `node:22-bookworm-slim` for
the Claude Code CLI, plus supercronic pinned by sha256.

Nothing in it is host-specific, which is what makes it deployable anywhere:
`docker compose --profile cron up -d --build` on the remote machine, with a
`.env` carrying `CLAUDE_CODE_OAUTH_TOKEN`, `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_CHAT_ID` and optionally `TZ`. `DATABASE_URL` is set by `compose.yaml`
for the container and does not need to be right in `.env`.

It runs as the non-root user `wsn`, and that is load-bearing rather than
hygiene: the CLI refuses `--permission-mode bypassPermissions` as root, and
`agent.py` passes that flag on every call — `docs/commands.md` explains why it
has to. As root the research job would fail every run.

The entrypoint runs `alembic upgrade head` before starting supercronic, because
compose waits for the database to be healthy and not for its schema to be
current.

## The other profiles: the MCP server and the chat bot

`--profile mcp` is the read-only MCP server, and `--profile mcp-tls` adds the
Caddy that terminates TLS for it. No profile starts another, and a bare `docker
compose up -d` starts none of them — deliberate, because one of these faces the
internet. `mcp-tls` is separate because it takes host ports 80 and 443; leave it
out when the host already runs a proxy that can serve the name (`docs/mcp.md`,
*Behind a proxy you already run*).

The `mcp` service joins the external `edge` network, so that network must exist
or the `up` fails with `network edge declared as external, but could not be
found`. Once per host:

```powershell
docker network create edge
docker compose --profile mcp up -d --build
docker compose --profile mcp logs -f mcp                  # one line per tool call
docker compose --profile mcp-tls logs -f caddy            # certificate issuance and renewal
```

`docs/mcp.md` is what it is and why; `docs/deploy.md` section 8 is the one-time
setup — a DNS record, a token, and the `wsn_ro` role. Nothing on this page
depends on it.

Two things to know while operating it:

- **Different image.** `docker/Dockerfile.mcp`: no Node, no Claude Code CLI, no
  supercronic, no alembic. Rebuilding one does not rebuild the other, and this
  one cannot migrate the schema — `app` does that on startup.
- **Almost no environment.** `app` gets the whole `.env`; this service is given
  three variables by name, so the Telegram and Claude tokens and the read-write
  `DATABASE_URL` are absent from the one process reachable from outside. Check
  that list first when a tool call fails on configuration.

Compose health-checks `/healthz`, which needs no token and touches no database:

```powershell
docker compose --profile mcp exec mcp python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:8000/healthz').read())"
```

### `--profile bot`: the Telegram chat bot

A second bot, in a second container, answering questions about the database in a private
chat. `docs/bot.md` is what it is and why; the operating surface is small:

```powershell
docker compose run --rm bot --check                       # config and token, then exit
docker compose --profile bot up -d
docker compose logs -f bot                                # one line per answer, with its cost
```

Same image as `app` — it needs Node and the Claude Code CLI — but it replaces the
entrypoint, so neither supercronic nor `alembic upgrade head` runs. It has no database, no
schedule and no published port, and its `/home/wsn/.claude` is a volume of its own rather
than the one `app` uses: two CLI processes writing one config directory is a race over
session state for no benefit.

Two things to know while operating it, the same two that matter for `mcp`:

- **Almost no environment.** Given its variables by name, so `DATABASE_URL` and
  `TELEGRAM_BOT_TOKEN` — the credential that posts to and deletes from the channel — are
  absent from the process that takes input from strangers.
- **The allowlist is the boundary.** `WSN_BOT_ALLOWED_USER_IDS`, numeric Telegram user
  ids. An empty value is a startup error, and everyone not on it is answered with silence
  and a log line. That log line is how you find your own id the first time.

The per-run transcripts are in the `botwork` volume, one file per answer:

```powershell
docker compose exec bot ls /work/runs
```

