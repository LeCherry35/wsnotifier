# Deploying to a remote machine

From a fresh clone on a Linux host to the scheduled jobs running. Day-to-day
operation: `docker/README.md`.

## What you need

- **The host**: Docker Engine with Compose v2 (`docker compose version`),
  outbound HTTPS, about 2 GB of disk. amd64 or arm64. No Python, Node or
  Postgres on the host.
- **A machine with a browser**, once, to mint the agent token.
- **A Telegram bot and channel**, the bot a channel administrator
  (`docs/telegram.md` § *Setting it up, once*).

## 1. Check the clone

```bash
cd wsnotifier
ls compose.yaml docker/Dockerfile docker/Dockerfile.worker
```

The agents' briefs ship inside the package (`wsnotifier/agents/`), so nothing
else from the checkout is mounted. `.claude/` holds only the two parked skills,
which the server never runs.

## 2. Mint the agent token

On the machine with a browser, in a real interactive terminal:

```
claude setup-token
```

Approve in the browser; it prints a token starting `sk-ant-oat01-`. It is
inference-only and long-lived but not permanent: when it lapses, agent runs fail
with an auth error, and the fix is to run this again, replace the line and
recreate the workers. It goes to the two agent workers and the chat bot, never
to `app`.

## 3. Write `.env`

```bash
cp .env.example .env
chmod 600 .env
```

`.env.example` documents every setting. The ones to set:

```sh
LOOKAHEAD_DAYS=28                        # already set; required
CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-... # step 2
WSN_WORKER_NO_WEB_TOKEN=...              # the workers' tokens and their
WSN_WORKER_TOKEN_SHA256=...              #   hashes (docs/workers.md,
WSN_WORKER_WEB_TOKEN=...                 #   Environment)
WSN_WORKER_WEB_TOKEN_SHA256=...
TELEGRAM_BOT_TOKEN=8123456789:AAH...
TELEGRAM_CHAT_ID=@yourchannel            # or the numeric -100... id
WSN_BOT_TOKEN=...                        # the chat bot (docs/bot.md), which
WSN_BOT_ALLOWED_USER_IDS=...             #   also receives agent-failure alerts
YOUTUBE_API_KEY=AIza...                  # optional; see The YouTube key below
WWA_RIDELINE_LOGIN=you@example.org       # optional; a Rideline account for WWA
WWA_RIDELINE_PASSWORD=...                #   results (docs/results.md, Rideline)
TZ=Europe/Warsaw                         # optional; the crontab's hours, UTC if unset
```

Leave `DATABASE_URL` as it is: `compose.yaml` sets the container's own
(`db:5432`), which overrides `.env`.

## 4. Build and start

```bash
docker compose --profile cron up -d --build
docker compose --profile cron logs -f app
```

This also starts the two agent workers and their egress proxies; `app` waits
until both workers are healthy. The log should show `alembic upgrade head`, then
supercronic starting. Migrations run on every start.

A bare `docker compose up -d` starts only the database.

## 5. Verify

```bash
docker compose --profile cron exec app wsnotifier telegram-check       # bot and rights
docker compose --profile cron exec app wsnotifier alert-test           # an alert arrives in the chat bot
docker compose --profile cron exec app wsnotifier agent-ping           # both workers and the token
docker compose --profile cron exec app wsnotifier export               # database and schema
docker compose --profile cron exec app wsnotifier post-week --dry-run  # rendering
docker compose --profile cron exec app wsnotifier review-feed --dry-run --force  # reads the channel into /work/feed.json
docker compose --profile cron exec app wsnotifier wsdb-audit --dry-run  # picks a rider; the real run needs step 8
```

`can pin no` from `telegram-check` means the bot lacks **Edit Messages**; the
roundup still posts but is not pinned.

## 6. Seed the database

A fresh database is empty. Either start from scratch: survey each platform once
so `research` has lanes (`docs/resources.md` § *Seeding*), then run it:

```bash
docker compose --profile cron exec app wsnotifier source https://ems.iwwf.sport/
docker compose --profile cron exec app wsnotifier research
```

or copy an existing database whole, `telegram_posts` included (it is what stops
the channel being re-posted from scratch):

```bash
pg_dump "postgresql://wsn:wsn@127.0.0.1:5433/wsnotifier" > wsnotifier.sql   # on the old machine
scp wsnotifier.sql user@remote:/tmp/
docker compose exec -T db psql -U wsn -d wsnotifier < /tmp/wsnotifier.sql   # on the host
```

Optionally post the current roundups now; the Monday cron will not repeat them:

```bash
docker compose --profile cron exec app wsnotifier post-month
docker compose --profile cron exec app wsnotifier post-week
```

## 7. Confirm the schedule

```bash
docker compose --profile cron exec app cat /tmp/wsnotifier-crontab
```

The jobs, their default hours and the `CRON_*` variables that move them: `docs/schedule.md`. `restart: unless-stopped` brings
the stack back after a reboot if Docker starts at boot (`systemctl enable docker`).

## 8. Optional: the read-only MCP server

To query the database from an agent (`docs/mcp.md`). The scheduled
`wsdb-audit` needs it: its agent reads wsdb through this server, so without it
every Monday and Friday run fails and alerts.

**DNS first.** Point an `A` record at the host, with ports 80 and 443 open;
certificate issuance fails against a name that does not resolve yet.

**Add to `.env`** (`ACME_EMAIL` optional):

```bash
openssl rand -hex 32   # the token
openssl rand -hex 16   # the db password (hex: it goes into a URL)
```

```
MCP_DOMAIN=wsdb.example.com
ACME_EMAIL=you@example.com
WSN_MCP_TOKEN=<the first>
WSN_MCP_DB_PASSWORD=<the second>
WSN_MCP_DATABASE_URL=postgresql+psycopg://wsn_ro:<the second>@db:5432/wsnotifier
```

**Create the `wsn_ro` role**, with the database up. The first line exports
`.env` into the shell; without it the role gets an empty password:

```bash
set -a; . ./.env; set +a
docker compose exec -T db psql -U wsn -d wsnotifier \
  -v pw="$WSN_MCP_DB_PASSWORD" -f - < docker/readonly-role.sql
```

**Start it:**

```bash
docker network create edge
docker compose --profile mcp --profile mcp-tls up -d --build
docker compose --profile mcp-tls logs -f caddy   # the certificate being issued
```

If another proxy already holds ports 80/443, drop `--profile mcp-tls` and use
that proxy (`docs/mcp.md` § *Behind a proxy you already run*).

**Check from another machine:**

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://wsdb.example.com/mcp   # 401
curl -sX POST https://wsdb.example.com/mcp \
  -H "Authorization: Bearer $WSN_MCP_TOKEN" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'                  # twenty tools
docker compose exec -T db psql \
  "postgresql://wsn_ro:$WSN_MCP_DB_PASSWORD@localhost/wsnotifier" \
  -c "INSERT INTO reports (kind, status) VALUES ('research','ok');"   # permission denied
```

**Connect a client:**

```bash
claude mcp add --transport http wsdb https://wsdb.example.com/mcp \
  --header "Authorization: Bearer $WSN_MCP_TOKEN"
```

## 9. Optional: the Telegram chat bot

Needs step 8. Walkthrough: `docs/bot.md` § *Setting it up, once*.

```bash
docker compose run --rm bot --check
docker compose --profile bot up -d
docker compose exec bot env | grep -E 'DATABASE_URL|TELEGRAM_BOT_TOKEN' || echo absent
```

Then the ops service for the stream review buttons: the role, four `.env`
values and the checks are in `docs/ops.md` § *Setting it up*.

## 10. The agent workers

Every agent runs in one of two isolated containers, started with `app` in step 4. Their checks, deploy and rollback are in `docs/workers.md`.

## Updating

Name **every** profile you run. A profile left out keeps its old image, and
the `mcp` image goes stale just as `app` does. `cron` covers `app` and both
agent workers.

After the pull and before `up`, read the **Deploy** section in
`docs/changelog.md` of every version newer than the one you had:

```bash
git describe --tags      # the version you have
git pull --tags
docker compose --profile cron up -d --build                                          # cron only
docker compose --profile cron --profile mcp --profile mcp-tls up -d --build          # + MCP server
docker compose --profile cron --profile mcp --profile mcp-tls --profile bot up -d --build   # everything
```

Drop `mcp-tls` from those lines if Caddy is not running there (`docker compose
ps`). Caddy's image needs no rebuild, but it rereads `docker/Caddyfile` on start.

## The YouTube key

Optional. With `YOUTUBE_API_KEY` set, a broadcast is filed under the day it
actually went on air and a post says LIVE NOW while one is; without it,
broadcasts are dated by their schedule and their title, and no post says so.

1. In the [Google Cloud console](https://console.cloud.google.com/), create a
   project (or pick one) and enable **YouTube Data API v3** under *APIs &
   Services → Library*.
2. *APIs & Services → Credentials → Create credentials → API key*. Restrict it
   to the YouTube Data API v3 (*API restrictions*), and to the server's address
   (*Application restrictions → IP addresses*) if that address is fixed.
3. Put it in `.env` as `YOUTUBE_API_KEY=` and recreate the containers
   (*Updating*, below).

No login, no OAuth, no billing account: the key reads public data only, and a
day costs well under 200 of the free 10,000 quota units. Check it, and file the
broadcasts stored before there was a key, with:

```bash
docker compose --profile cron exec app wsnotifier stream-times --since 2026-10-06 --dry-run
docker compose --profile cron exec app wsnotifier stream-times --since 2026-10-06
```

The dry run prints each row it would move, as `<title> day 1→4`.

## Captions come from a laptop

The server cannot fetch YouTube captions: YouTube answers datacenter IPs with
`LOGIN_REQUIRED` ("Sign in to confirm you're not a bot"), and the official API
needs the channel owner's OAuth. So fetch them on your own machine, against your
own database, and copy the files over:

```bash
wsnotifier transcripts --upload                                 # the last 30 days, copied over
wsnotifier transcripts --days 0                                 # every stored broadcast
wsnotifier transcripts https://www.youtube.com/watch?v=VIDEOID  # or just these
```

Each run writes `transcripts/<video id>.txt`. Most report `no captions`, which is
normal. `--upload` needs `WSN_CAPTIONS_SSH` (the account below), copies exactly
the files that run wrote, and prints the `timecodes … --post` command for each.

Without it, copy them by hand to whatever `compose.yaml` mounts read-only at
`/work/transcripts` - the upload-only account below, or the clone's own
`transcripts/` when `WSN_TRANSCRIPTS_DIR` is unset:

```bash
scp ./transcripts/*.txt wsn-captions:/transcripts/                    # the account below
scp ./transcripts/*.txt user@remote:/path/to/wsnotifier/transcripts/  # your own login
```

Create the clone's own directory before its first `up -d`, or Docker creates it
as root. `timecodes` then logs `read /work/transcripts/<id>.txt`. No restart
needed after a copy. The files are gitignored.

If a broadcast still has no chapters, run `wsnotifier transcript-check URL` on
the server (`docs/commands.md`).

### The upload-only account

An SSH login that can write into one directory and do nothing else: no shell,
no forwarding, chrooted. Give it to anything automated (`transcripts --upload`)
instead of your own login.

On the server, as root:

```bash
useradd --create-home --shell /usr/sbin/nologin wsncaptions
install -d -o root -g root -m 755 /srv/wsn-captions
install -d -o wsncaptions -g wsncaptions -m 755 /srv/wsn-captions/transcripts
install -d -o wsncaptions -g wsncaptions -m 700 /home/wsncaptions/.ssh
# paste the laptop's ~/.ssh/wsn_captions.pub into /home/wsncaptions/.ssh/authorized_keys
cat >> /etc/ssh/sshd_config <<'EOF'

Match User wsncaptions
    ChrootDirectory /srv/wsn-captions
    ForceCommand internal-sftp -d /transcripts -u 022
    AllowTcpForwarding no
    AllowAgentForwarding no
    X11Forwarding no
    PermitTTY no
EOF
sshd -t && systemctl reload ssh      # `sshd` on some distros
```

Then add `WSN_TRANSCRIPTS_DIR=/srv/wsn-captions/transcripts` to the clone's
`.env` and run `up -d` again so the container mounts it.

On the laptop:

```bash
ssh-keygen -t ed25519 -f ~/.ssh/wsn_captions -N ""
```

```
# ~/.ssh/config
Host wsn-captions
    HostName your.server
    User wsncaptions
    IdentityFile ~/.ssh/wsn_captions
    IdentitiesOnly yes
```

Add `WSN_CAPTIONS_SSH=wsn-captions` to the laptop's `.env` - that is what
`transcripts --upload` reads. Check it: the copy above works, and `ssh
wsn-captions` answers `This service allows sftp connections only.`

## Backups

All state is the `pgdata` volume:

```bash
docker compose exec -T db pg_dump -U wsn wsnotifier | gzip > wsnotifier-$(date +%F).sql.gz
```

## Security

`.env` holds live credentials: `TELEGRAM_BOT_TOKEN` can post to and delete from
the channel, and the OAuth token spends your Claude subscription. Keep it
`chmod 600`. Postgres listens on `127.0.0.1:5433` only; remove the `db` service's
`ports:` block if you never need it from the host.

## When something breaks

| Symptom | Cause |
| --- | --- |
| `env file .env not found` | step 3 |
| `no agent credentials` at startup | `CLAUDE_CODE_OAUTH_TOKEN` missing or misspelled |
| alert `auth`, or `failure_kind = 'auth'` | the token lapsed or was revoked; step 2 again, then `agent-ping` to clear it |
| alert `limit` | the subscription's usage limit; clears by itself at the reset time |
| alert `no_output` / `invalid_output` | the agent ran but its file is missing or fails the schema; read the log the alert names |
| no alerts at all | `alert-test` says why: chat bot variables missing from `.env`, `ALERTS=false`, or a user who never started the bot |
| supercronic `Failed to fork exec`, restart loop | supercronic must be started by absolute path ([supercronic#177](https://github.com/aptible/supercronic/issues/177)) |
| `no supercronic checksum pinned for arch` | not amd64/arm64; add that checksum to `docker/Dockerfile` |
| posts render but never send | `telegram-check`: usually admin rights or `TELEGRAM_CHAT_ID` |
| roundup posts but is not pinned | the bot lacks **Edit Messages** |
| a job posted nothing | often correct: posts are keyed on what they cover |
| `locked_out` | a previous run still holds the lock |
| an MCP tool errors on a value `models.py` has | stale `mcp` image; see *Updating* |

### Reading a run

```bash
docker compose --profile cron exec app wsnotifier status
docker compose --profile cron exec app cat /work/agent-421.log        # by report id
docker compose --profile cron exec app cat /work/livestream-output.json
docker compose --profile cron exec app ls /work/live-findings
```

Over MCP: `reports_list(kind="live")` (or `live_due`), then `reports_get(id)`;
its `comment` (one line per lane) often suffices. For why a day-of check found
nothing, the event's `live-events/` file is exactly what its lane was given, and
`todays-events.json` holds what YouTube returned.
