#!/usr/bin/env bash
# Migrate, then hand PID 1 to supercronic.
#
# The migration runs once at startup rather than inside each job on purpose: a
# container that cannot possibly work should say so when it is started, not
# silently at 06:00 on the next research day. There is no agent credential to
# check here: every agent runs on a worker (docs/workers.md), and the daily
# `agent-ping` is what proves the token still works.
set -euo pipefail

# CRONTAB, when set, is a finished file used as is; otherwise the template is
# filled from the CRON_* variables (wsnotifier/schedule.py, docs/schedule.md).
if [[ -z "${CRONTAB:-}" ]]; then
    CRONTAB=/tmp/wsnotifier-crontab
    python -m wsnotifier.schedule /etc/wsnotifier/crontab.template "$CRONTAB"
fi

# --- 1. The database ------------------------------------------------------
# Every job needs it, and compose only waits for the db to be healthy, not for
# the schema to be current.
echo "entrypoint: alembic upgrade head"
alembic -c /app/alembic.ini upgrade head

# --- 2. The schedule ------------------------------------------------------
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
