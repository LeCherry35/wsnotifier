# The scheduled half of wsnotifier: supercronic and the CLI. docs/schedule.md
# has the reasoning; the short version is that this container exists so
# `research`, the two roundups and the day-of pipeline happen without anyone
# typing them.
#
# No Node and no Claude Code CLI. Every agent runs on a worker
# (docs/workers.md): this container holds the database credentials, the
# Telegram token and /work, and none of that ever sits beside an agent that
# reads the web. The chat bot, which does run the CLI, has its own image
# (docker/Dockerfile.bot).

FROM python:3.12-slim-bookworm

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

# --- a non-root user ------------------------------------------------------
# Nothing here needs root once the image is built, so nothing runs as root.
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

# The writable directory, created here rather than by the mount so it arrives
# owned by `wsn`. A fresh named volume inherits the ownership of the image
# directory it covers; a volume mounted over a root-owned path would be
# unwritable to a container that deliberately does not run as root.
RUN mkdir -p /work \
    && chown -R wsn:wsn /work /home/wsn

COPY docker/crontab /etc/wsnotifier/crontab.template
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod +x /usr/local/bin/entrypoint.sh

USER wsn

ENV HOME=/home/wsn

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
