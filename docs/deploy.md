# Deploying to a remote machine

Start to finish for a Linux host you have already cloned onto. It assumes
nothing is set up there yet and ends with the three jobs running on schedule.

`docker/README.md` is the day-to-day operating guide for the container once it
is up; this file is the one-time path to getting there.

## What you need

**On the remote host:** Docker Engine with the Compose v2 plugin (`docker
compose version` must work — the `app` service uses profiles, which Compose v1
does not have), outbound HTTPS, and the clone you already made. About 2 GB of
disk for the image and Postgres. No Python, no Node, no Postgres on the host —
the container carries all three.

**Somewhere with a browser**, once: your laptop, to mint the agent token in step
2. It does not have to be the remote host and does not have to be the same OS.

**A Telegram bot and channel.** If you have not done that yet, `docs/telegram.md`
§ *Setting it up, once* is the walkthrough. You need two values from it: the bot
token from @BotFather, and the channel id. The bot must be an administrator of
the channel with **Post Messages**, and with **Edit Messages** too if you want
the monthly roundup pinned.

Nothing in the image is host-specific, so the same steps work on a VPS, a home
server or a cloud VM. Both amd64 and arm64 are supported.

## 1. Check the clone is complete

```bash
cd wsnotifier
ls compose.yaml docker/Dockerfile .claude/skills
```

`.claude/skills/` matters and is easy to miss: the skills are the agent's
actual instructions, they are tracked in git, and `compose.yaml` mounts the
directory read-only into the container. A clone that somehow lacks it will build
fine and fail on every research run.

`.claude/settings.local.json` is *not* tracked and is not needed — it allowlists
three domains for interactive use, while the agent runs under
`--permission-mode bypassPermissions` (`docs/commands.md` says why it has to).

## 2. Mint the agent token

**On the machine with a browser**, not the remote host:

```
claude setup-token
```

It prints a URL, you approve in the browser, and it prints a token beginning
`sk-ant-oat01-`. Copy that string.

It must be run in a **real interactive terminal**. It is a full-screen terminal
UI, so a backgrounded or output-redirected run renders nothing and then hangs
waiting for a keypress it cannot receive.

Two things about this token. It is **inference-only** — a narrower scope than
your interactive login, which is exactly what the research agent needs and is
why it is safer to put on a server than a copy of that login. And it is
**long-lived but not eternal**: when it lapses the research job fails with an auth
error, and the fix is to run `claude setup-token` again and replace the line.

There is no API key anywhere in this project. `wsnotifier/agent.py` strips
`ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN` from the agent's environment so
neither can silently take precedence and bill the API account instead.

## 3. Write `.env` on the remote host

```bash
cp .env.example .env
chmod 600 .env
```

Then edit it. Four lines matter, and `.env.example` documents every setting in
place:

```sh
LOOKAHEAD_DAYS=28                        # already set; required, no default
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-... # from step 2
TELEGRAM_BOT_TOKEN=8123456789:AAH...     # from @BotFather
TELEGRAM_CHAT_ID=@yourchannel            # or the numeric -100... id
```

Optionally `TZ=Europe/Warsaw`, which is what the hours in `docker/crontab` mean.
Unset, they are UTC.

**Leave `DATABASE_URL` alone.** The value in `.env.example` points at a local
Postgres on `127.0.0.1:5433`, which is right when you run the CLI on the host
and wrong inside the container — so `compose.yaml` sets the container's value
(`db:5432`) in its `environment:` block, which overrides `env_file`. It is the
one setting that differs between environments, and the only one.

The file must exist before Compose will start anything, because the `app`
service reads it with `env_file`.

## 4. Build and start

```bash
docker compose --profile cron up -d --build
docker compose --profile cron logs -f app
```

The profile is deliberate: a bare `docker compose up -d` starts the database
*only*, so working on the code never fires an agent run by surprise.

In the log you should see the entrypoint run `alembic upgrade head`, report
`agent auth via CLAUDE_CODE_OAUTH_TOKEN`, and then start supercronic. If it says
`WARNING - no agent credentials` instead, step 3 did not take.

The schema is migrated by the entrypoint on every start, so there is no separate
migration step and no ordering to get right.

## 5. Verify before waiting for Thursday

Four checks, cheapest first. Run all of them — each fails differently.

```bash
# Telegram: the bot exists, the channel is reachable, the rights are there.
docker compose --profile cron exec app wsnotifier telegram-check

# The agent authenticates. A real but tiny agent call.
docker compose --profile cron exec app claude -p 'reply with the single word ok'

# The database is reachable and the schema is current.
docker compose --profile cron exec app wsnotifier export

# Rendering works end to end, sending nothing.
docker compose --profile cron exec app wsnotifier post-week --dry-run
```

`telegram-check` prints `can post` and `can pin` separately. `can pin no` is
survivable — the monthly roundup still posts, only the pin fails — but fixing it
now is easier than noticing on the 1st. It needs the **Edit Messages**
administrator right, which is the channel equivalent of pinning.

## 6. Seed the database

A fresh deployment has an empty `events` table, so both of Monday's roundups
would post nothing. Two ways to fix that.

**Run the research pipeline once by hand.** A real agent run, costing what a
scheduled one costs:

```bash
docker compose --profile cron exec app wsnotifier research
```

**Or bring across the events you already have.** If you have been running
locally there is real data worth keeping. From the machine holding it:

```bash
pg_dump "postgresql://wsn:wsn@127.0.0.1:5433/wsnotifier" > wsnotifier.sql
scp wsnotifier.sql user@remote:/tmp/
```

then on the remote host:

```bash
docker compose exec -T db psql -U wsn -d wsnotifier < /tmp/wsnotifier.sql
```

Take the `telegram_posts` rows across too, not just `events`. They are what
stops the channel being republished from scratch: every post is keyed on the
event or the period it covers, and those keys live in that table.

Then post the current roundups so the channel is not empty until Monday:

```bash
docker compose --profile cron exec app wsnotifier post-week
docker compose --profile cron exec app wsnotifier post-month
```

Both are keyed, so the cron will not repeat them.

## 7. Confirm the schedule

```bash
docker compose --profile cron exec app cat /etc/wsnotifier/crontab
docker compose --profile cron logs app | head -20
```

| | When | What |
| --- | --- | --- |
| `wsnotifier research` | Thu + Sun 06:00 | finds new events; the only scheduled agent run |
| `wsnotifier live && live-state && post-today` | daily 07:02 | today's stream check, what those broadcasts are doing, and one post per event |
| `wsnotifier post-month` | Mondays 08:00 | the next 30 days, pinned; deletes the one it replaces |
| `wsnotifier post-week` | Mondays 08:10 | the week's roundup |
| `wsnotifier live-due ; live-state && post-today --refresh` | every 15 min | re-asks about events with no stream link yet, then tracks the streams it has |

`docs/schedule.md` is the same table with the reasoning: why these hours, why
nothing needs a "has this run today" flag, and what to change to move them.

The quarter-hourly one looks alarming and is not: with no watch due it is a
single indexed query, no lock and no agent call, which is what it does on almost every
tick. Only the three daily-or-rarer jobs and a tick that actually has an event
to re-check ever reach the agent.

If you would rather watch a tick fire than trust it, add a temporary
`* * * * * wsnotifier telegram-check` line to `docker/crontab`, restart, watch
one minute of logs, then take it out. That exercises the schedule, the
environment and the network without spending an agent run.

`restart: unless-stopped` brings the stack back after a reboot, as long as the
Docker daemon is enabled at boot (`systemctl enable docker`).

## 8. Optional: the read-only MCP server

Skip this unless you want to query the database from an agent. Nothing above
depends on it, and `--profile cron` never starts it.

It is a public HTTPS endpoint, so it takes three things the rest of the stack
does not: a DNS record, a token, and a Postgres role of its own. `docs/mcp.md`
is the full argument; this is the path.

**Point a name at the host.** An `A` record for the hostname you will use, and
ports 80 and 443 reachable — Caddy needs both to obtain and renew the
certificate. Do this first: certificate issuance fails against a name that does
not yet resolve, and Let's Encrypt rate-limits the retries.

**Add five lines to `.env`** (`ACME_EMAIL` is optional):

```bash
openssl rand -hex 32   # the token
openssl rand -hex 16   # the db password
```

`openssl`, not `python`: the host needs no Python for any of this (*What you need*),
and the containers are what carry it. Hex rather than base64 because the password is
interpolated into a URL below, where a `+` or `/` would break it.

```
MCP_DOMAIN=wsdb.example.com
ACME_EMAIL=you@example.com
WSN_MCP_TOKEN=<the first>
WSN_MCP_DB_PASSWORD=<the second>
WSN_MCP_DATABASE_URL=postgresql+psycopg://wsn_ro:<the second>@db:5432/wsnotifier
```

The server refuses to start without `WSN_MCP_TOKEN`, and refuses one shorter
than 32 characters. There is no unauthenticated mode.

**Create the role.** Once, with the database already up. The first line matters:
`-v pw=` reads the *shell*, and `.env` is not exported into it — without it the role
is created with an empty password and every later tool call fails to authenticate.

```bash
set -a; . ./.env; set +a
docker compose exec -T db psql -U wsn -d wsnotifier \
  -v pw="$WSN_MCP_DB_PASSWORD" -f - < docker/readonly-role.sql
```

`wsn_ro` gets `SELECT` on `public` and nothing else. That is the layer that
still holds if this container is compromised outright, which is what makes a
public endpoint defensible. The script is idempotent — re-run it after a schema
change if privileges ever look wrong.

**Start it.** The `mcp` service joins the external `edge` network, which Compose will not
create for you:

```bash
docker network create edge
docker compose --profile mcp --profile mcp-tls up -d --build
docker compose --profile mcp-tls logs -f caddy   # watch the certificate being issued
```

`mcp-tls` is what adds Caddy, and it needs host ports 80 and 443. If something already
serves those — another stack's nginx, say — drop that profile and point the proxy you
already run at the server over `edge`: `docs/mcp.md`, *Behind a proxy you already run*.
Clients then use `https://<domain>/mcp` either way; the server serves the protocol on
`/mcp` and answers `/healthz` without a token, which is the quickest way to tell a bad
route from a bad token.

**Check it from somewhere else** — not the host, so the DNS and the certificate
are both exercised:

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://wsdb.example.com/mcp
# 401, with no token

curl -sX POST https://wsdb.example.com/mcp \
  -H "Authorization: Bearer $WSN_MCP_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
# twelve tools
```

Then confirm it cannot write, which is the claim worth testing rather than
trusting:

```bash
docker compose exec -T db psql \
  "postgresql://wsn_ro:$WSN_MCP_DB_PASSWORD@localhost/wsnotifier" \
  -c "INSERT INTO reports (kind, status) VALUES ('research','ok');"
# ERROR: permission denied for table reports
```

**Point a client at it.** Any MCP client needs the URL and the header, and nothing
else — this repo commits no `.mcp.json`, so nothing is wired up until you ask for it:

```bash
claude mcp add --transport http wsdb https://wsdb.example.com/mcp \
  --header "Authorization: Bearer $WSN_MCP_TOKEN"
```

## 9. Optional: the Telegram chat bot

Skip this unless you want to ask the database questions from a phone. It needs step 8
finished — it is a client of that server and reaches it over the public URL — and nothing
else here depends on it.

Two things it takes: a **second** @BotFather bot, and your numeric Telegram user id.
`docs/bot.md` is the full argument and the walkthrough; the path is

```bash
# WSN_BOT_TOKEN and WSN_BOT_ALLOWED_USER_IDS in .env, then:
docker compose run --rm bot --check          # validates config and the token, exits
docker compose --profile bot up -d
docker compose logs -f bot
```

The bot is a second process with a second credential. It never touches the database — it
reads through the MCP server as `wsn_ro`, like any other client — and its compose service
is given its variables by name rather than the whole `.env`, so `DATABASE_URL` and the
channel publisher's `TELEGRAM_BOT_TOKEN` are absent from it. Worth confirming once:

```bash
docker compose exec bot env | grep -E 'DATABASE_URL|TELEGRAM_BOT_TOKEN' || echo absent
```

Everyone not named in `WSN_BOT_ALLOWED_USER_IDS` is met with silence. `docs/bot.md`
§ *Find your Telegram user id* is how you get your own out of the log.

## Operating it

Day to day is `docker/README.md`. Three things are specific to a remote host.

**Updating.** Name every profile you run, not just `cron`:

```bash
git pull

# the cron stack
docker compose --profile cron up -d --build

# the cron stack and step 8's server
docker compose --profile cron --profile mcp --profile mcp-tls up -d --build

# everything, step 9's chat bot included
docker compose --profile cron --profile mcp --profile mcp-tls --profile bot up -d --build
```

Migrations run from the entrypoint on start, so a schema change needs nothing
extra.

Profiles are opt-in per command. That is what stops a bare `up -d` from exposing
the MCP server (`docs/mcp.md`), and equally what leaves a service you did not
name running its old image. `mcp` builds from this repo just as `app` does, from
`docker/Dockerfile.mcp`, so a pull goes stale for both. Caddy runs a published
image and needs no rebuild, but it reads `docker/Caddyfile` as a bind mount at
start, so it is in the line to pick up a pull that changed it.

**Captions come from a laptop.** `wsnotifier timecodes` chapters a broadcast out
of its auto-captions, and **this host cannot fetch them**. YouTube serves a
datacenter IP `LOGIN_REQUIRED` — "Sign in to confirm you're not a bot" — so the
caption request comes back empty here while the same video reads 3457 cues on a
machine at a desk. There is no proxy, cookie or API key that changes it: the
official `captions.download` needs OAuth as the *channel owner*, which is IWWF
and CWSA, not us.

So the fetch runs where you are and the files are carried over. On your machine,
against your own database:

```bash
wsnotifier transcripts                     # every stored broadcast with a URL
wsnotifier transcripts https://www.youtube.com/watch?v=VIDEOID   # or just these
```

That writes `transcripts/<video id>.txt` — one file per broadcast, keyed by video
id because your database and the server's do not share row ids. Most report `no
captions`, which is normal: YouTube declines ASR on roughly two long live
archives in three and never revisits it. Then:

```bash
# once, before the first copy and before `up -d` — otherwise Docker creates
# the mount point itself, owned by root, and scp cannot write into it
ssh user@remote 'mkdir -p wsnotifier/transcripts'

scp ./transcripts/*.txt user@remote:wsnotifier/transcripts/
```

`rsync -av ./transcripts/ user@remote:wsnotifier/transcripts/` does the same and
skips files that have not changed, on a machine that has it — Git Bash on Windows
does not, `scp` is there either way.

`compose.yaml` mounts that directory read-only at `/work/transcripts`, so a
`timecodes` run here reads the file instead of the network and says `read
/work/transcripts/<id>.txt` when it does. Nothing else about `/work` changes.

**No restart after a copy.** A bind mount shows the host's current files, so a
transcript copied in is readable by the next `timecodes` run immediately. Only
adding the mount in the first place needs `docker compose --profile cron up -d`.

**Not `git pull`.** The files are gitignored: a broadcast's captions are ~190 KB
of text that would sit in every clone for good, and they are reproducible from
YouTube by anyone at a desk. The copy is the transport.

When a broadcast still chapters nothing, `wsnotifier transcript-check URL` on
*this* host says which case it is: `playable` anything but `OK`, or `tracks none
offered` for a video that has them elsewhere, is this host being refused. That is
the wall, and the answer is to fetch that one locally.

**Backups.** All the state is the `pgdata` volume — the image, `/work` and the
CLI's config volume are reproducible.

```bash
docker compose exec -T db pg_dump -U wsn wsnotifier | gzip > wsnotifier-$(date +%F).sql.gz
```

**Security.** `.env` holds live credentials: anyone with either bot token
controls that bot — `TELEGRAM_BOT_TOKEN` can post to and delete from the
channel — and anyone with the OAuth token can spend your Claude subscription. `chmod 600`, and it is gitignored. Postgres publishes on
`127.0.0.1:5433` only, so the database is not exposed to the network — drop the
`ports:` block from the `db` service entirely if you never need to reach it from
the host shell.

## When something breaks

| Symptom | Cause |
| --- | --- |
| `env file .env not found` | Step 3. Compose needs it before it starts anything. |
| Entrypoint says `no agent credentials` | `CLAUDE_CODE_OAUTH_TOKEN` missing or misspelled in `.env`. |
| The research job fails with an auth error | The token lapsed or was revoked. Run `claude setup-token` again and replace the line. |
| supercronic logs `Failed to fork exec` and the container restart loops | supercronic must be started by absolute path. As PID 1 it forks its reaper with `os.Args[0]` and no PATH lookup ([supercronic#177](https://github.com/aptible/supercronic/issues/177)), so a bare `exec supercronic` dies before the first job. |
| `no supercronic checksum pinned for arch` | Not amd64 or arm64. Add that release's checksum for your architecture to `docker/Dockerfile`. |
| Posts render but never send | Run `telegram-check`. Usually the bot is not an administrator, or `TELEGRAM_CHAT_ID` is wrong. |
| A roundup posts but is not pinned | The bot lacks **Edit Messages**. Non-fatal by design — the post is already live by the time the pin runs. |
| A job posted nothing | Often correct: both roundups are keyed on the period they cover, so a second run inside it is a reported no-op. |
| `locked_out` in the run summary | A previous `research` still holds the advisory lock. It exits rather than double-inserting. |

### Reading a run

Every agent invocation writes its whole transcript to the work volume, tagged
with its report id so one run never overwrites another: `agent-<report-id>.log`
for every pipeline run, and `agent-manual.log` for the bare stage commands run
by hand. Beside them sit the handoff files the run actually read and wrote.

So reading a run starts in the database, not the volume. Ask which run you mean,
then open its log:

```bash
docker compose --profile cron exec app wsnotifier status
docker compose --profile cron exec app ls -la /work
docker compose --profile cron exec app cat /work/agent-421.log
docker compose --profile cron exec app cat /work/livestream-output.json
```

Over the MCP server the same lookup is `reports_list(kind="live")` — or
`kind="live_due"` for one tick of the retry ladder — newest first, then
`reports_get(<id>)`. That row carries the agent's own comment and its
`platform_notes`, which is usually enough without opening the log at all.

The log holds the command line — every path the agent was handed, which is the
first thing to check when a run reads the wrong file — and the agent's closing
summary. For *why* a day-of check found nothing, the output file is usually
better: each entry's `note` and `pages_checked` say what was opened and what it
showed, and `report.platform_notes` says which stored directions have gone stale.
`todays-events.json` from the same run shows what the check was working from —
`channel_streams` and `youtube_search`, the two rungs the pipeline paid for.

The agent's own failures are best read through the collectors' findings — one
file per lane, showing which lane contributed what: one per event for a day-of
check, one per source for research. `docs/commands.md` § *The fan-out* explains
the layout.

```bash
docker compose --profile cron exec app ls /work/live-findings
```
