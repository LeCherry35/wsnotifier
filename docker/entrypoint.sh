#!/usr/bin/env bash
# Migrate, check the agent can authenticate, then hand PID 1 to supercronic.
#
# The two checks below run once at startup rather than inside each job on
# purpose: a container that cannot possibly work should say so when it is
# started, not silently at 06:00 on the next research day.
set -euo pipefail

CRONTAB=${CRONTAB:-/etc/wsnotifier/crontab}
CREDENTIALS="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/.credentials.json"

# --- 1. The database ------------------------------------------------------
# Every job needs it, and compose only waits for the db to be healthy, not for
# the schema to be current.
echo "entrypoint: alembic upgrade head"
alembic -c /app/alembic.ini upgrade head

# --- 2. The agent's credentials -------------------------------------------
# There is no API key: the agent authenticates with a Claude subscription, and
# ANTHROPIC_API_KEY is stripped from its environment (wsnotifier/agent.py) so it
# can never quietly bill the API account instead.
#
# Two ways in, checked in the order the CLI resolves them:
#
#   CLAUDE_CODE_OAUTH_TOKEN  a long-lived token from `claude setup-token`. The
#                            one that works on a headless host, because nothing
#                            here needs a browser.
#   .credentials.json        a copy of an interactive `claude login`. The
#                            fallback; see docker/README.md.
#
# Only the research job needs either. The posting jobs talk to Telegram
# and run fine without them, which is why this warns rather than exits: a
# channel that keeps getting its roundups beats a container that will not start.
if [ -n "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
  echo "entrypoint: agent auth via CLAUDE_CODE_OAUTH_TOKEN"
elif [ -s "$CREDENTIALS" ]; then
  echo "entrypoint: agent auth via $CREDENTIALS"
  if [ ! -w "$CREDENTIALS" ]; then
    # The access token in that file lasts hours and the CLI refreshes it in
    # place, so a read-only mount works until the first expiry and then fails
    # every week after - the sort of thing that looks like a flaky agent.
    echo "entrypoint: WARNING - $CREDENTIALS is not writable; the CLI" >&2
    echo "entrypoint: refreshes its access token in place, so the agent will" >&2
    echo "entrypoint: stop working once the current token expires." >&2
  fi
else
  echo "entrypoint: WARNING - no agent credentials" >&2
  echo "entrypoint: set CLAUDE_CODE_OAUTH_TOKEN in .env (see docker/README.md)." >&2
  echo "entrypoint: the 'research' job will fail; posting jobs are fine." >&2
fi

# --- 3. The schedule ------------------------------------------------------
# `exec`, so supercronic replaces this shell and becomes PID 1. That matters
# twice over. Docker sends SIGTERM to PID 1, so supercronic handles its own
# shutdown and `docker compose down` stops a running job cleanly instead of
# waiting out the ten-second kill timer - no trap and no forwarding needed.
# And only PID 1 can reap orphaned processes: backgrounding this instead left
# supercronic logging "process reaping disabled, not pid 1", with a shell as
# PID 1 that reaps nothing it did not wait on. Over months of weekly agent
# runs that is how zombies accumulate.
echo "entrypoint: starting supercronic on $CRONTAB (TZ=${TZ:-UTC})"
#
# The absolute path is load-bearing, not tidiness. Reaping is done by a child
# supercronic forks with `syscall.ForkExec(os.Args[0], ...)`, which takes argv[0]
# as a literal path and does no PATH lookup (aptible/supercronic#177, open
# against the pinned v0.2.33). Called as `exec supercronic`, argv[0] is the bare
# name, that fork fails ENOENT, and supercronic exits fatal *at startup* with
# "Failed to fork exec: no such file or directory" - so the container restart
# loops and not one job ever runs. Spelling the path out is what makes argv[0]
# absolute; `command -v` would work too, but the binary's location is fixed by
# the Dockerfile and a lookup here would only hide the reason.
exec /usr/local/bin/supercronic -passthrough-logs "$CRONTAB"
