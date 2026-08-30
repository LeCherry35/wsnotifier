# The scheduled half of wsnotifier: supercronic, the CLI, and the Claude Code
# agent it shells out to. docs/schedule.md has the reasoning; the short version
# is that this container exists so `research`, the two roundups and the day-of
# pipeline happen without anyone typing them.

# Node comes from the official image rather than from Debian's repo or a
# NodeSource script: same bookworm base as the Python image below, so the glibc
# matches and the copy is three paths instead of an apt source and a key.
FROM node:22-bookworm-slim AS node

FROM python:3.12-slim-bookworm

# --- Node, for the Claude Code CLI ----------------------------------------
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

# --- supercronic ----------------------------------------------------------
# Not system cron. It runs as PID 1 cleanly, logs every job to stdout where
# `docker logs` finds it, and inherits the container environment - plain cron
# passes none of it to jobs, which is the usual way a containerized pipeline
# fails at 3am with an unset DATABASE_URL.
#
# Pinned by checksum: an unpinned binary downloaded at build time is the
# supply-chain hole this line exists to close.
#
# TARGETARCH is supplied by BuildKit and is `amd64` or `arm64` - a cheap ARM
# VPS is a perfectly ordinary place to run this, so the arch is not assumed.
# Both checksums are the release's own; bump the pair together with the version.
ARG TARGETARCH
ARG SUPERCRONIC_VERSION=v0.2.33
ARG SUPERCRONIC_SHA256_amd64=feefa310da569c81b99e1027b86b27b51e6ee9ab647747b49099645120cfc671
ARG SUPERCRONIC_SHA256_arm64=f1f8585c66de020fef494dd636058f99949d108f569fef00016a1c8b9eb145b3

RUN set -eux; \
    case "${TARGETARCH}" in \
      amd64) sha="${SUPERCRONIC_SHA256_amd64}" ;; \
      arm64) sha="${SUPERCRONIC_SHA256_arm64}" ;; \
      *) echo "no supercronic checksum pinned for arch '${TARGETARCH}'" >&2; exit 1 ;; \
    esac; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates curl tzdata; \
    curl -fsSLo /usr/local/bin/supercronic \
      "https://github.com/aptible/supercronic/releases/download/${SUPERCRONIC_VERSION}/supercronic-linux-${TARGETARCH}"; \
    echo "${sha}  /usr/local/bin/supercronic" | sha256sum -c -; \
    chmod +x /usr/local/bin/supercronic; \
    apt-get purge -y --auto-remove curl; \
    rm -rf /var/lib/apt/lists/*

# --- the Claude Code CLI --------------------------------------------------
# Pinned, for the same reason supercronic is: this is the one dependency whose
# *interface* the project reads, and it moves. `.env.example` records that this
# build has no --max-turns, so RUN_TIMEOUT_SECONDS is the only bound on a
# runaway run; agent.py passes both `Task` and `Agent` in --allowedTools because
# the subagent tool is spelled differently across builds. An unpinned install
# would let a rebuild months from now change agent behaviour between one research
# and the next, and that reads as "the agent got worse", not as a version bump.
#
# Upgrading is deliberate: bump this, rebuild, and watch one run.
ARG CLAUDE_CODE_VERSION=2.1.241
RUN npm install -g "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
    && npm cache clean --force

# --- a non-root user ------------------------------------------------------
# Not a hardening flourish: the CLI refuses `--permission-mode
# bypassPermissions` when it is running as root, and agent.py passes that flag
# on every call (docs/commands.md says why it has to). As root the agent would
# fail on every tick.
RUN useradd --create-home --shell /bin/bash --uid 10001 wsn

# --- the project ----------------------------------------------------------
WORKDIR /app
# Only what the package needs to build and what the jobs need to run. No
# `COPY . /app`: the build context holds .env, the dev virtualenv and the JSON
# handoff files, and none of them belong in an image.
COPY pyproject.toml alembic.ini /app/
COPY wsnotifier /app/wsnotifier
COPY alembic /app/alembic
RUN pip install --no-cache-dir /app

# The two writable directories, created here rather than by the mount so they
# arrive owned by `wsn`. A fresh named volume inherits the ownership of the
# image directory it covers; a volume mounted over a root-owned path would be
# unwritable to a container that deliberately does not run as root.
RUN mkdir -p /work /home/wsn/.claude \
    && chown -R wsn:wsn /work /home/wsn

COPY docker/crontab /etc/wsnotifier/crontab
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

USER wsn

# Where `claude login`'s credentials are mounted. See docker/README.md - the
# container refreshes the access token itself, so this has to be writable.
ENV HOME=/home/wsn \
    CLAUDE_CONFIG_DIR=/home/wsn/.claude

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
