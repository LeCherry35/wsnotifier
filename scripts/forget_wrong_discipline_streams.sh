#!/usr/bin/env bash
# Prod cleanup for stored broadcasts of another discipline: a stream whose title
# names wakeboard, waterski or wakeskate and not wakesurf. Before the live_lane
# prompt said so, a title naming the event was enough - the 2026 Hong Kong
# Wakefest (event fec0862b, post 126) got three `WakeBoard, Area A` streams on
# 24-25 Oct (rows 53, 54, 55).
#
#   scripts/forget_wrong_discipline_streams.sh           # list them, change nothing
#   scripts/forget_wrong_discipline_streams.sh --apply   # forget them, refresh the posts
#
# Run from the repo root on the prod host. Uses only `wsnotifier stream-forget`
# and `wsnotifier post-today --refresh`, which edits a post in place when its
# text changed. A title naming both disciplines ("Wakeboard & Wakesurf") is
# listed and left alone.
set -euo pipefail

APPLY=0
for arg in "$@"; do
  case "$arg" in
    --apply) APPLY=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

EXEC=(docker compose --profile cron exec -T app)

echo "== 1. stored streams titled for another discipline"
# One line per wrong stream: event_id|url|day to refresh ("" = today at the venue).
FOUND=$("${EXEC[@]}" python - <<'PY'
import re
import sys

from sqlalchemy import select

from wsnotifier import publish
from wsnotifier.config import load_config
from wsnotifier.db import make_engine, make_session_factory
from wsnotifier.models import Event, EventStream

OTHER = re.compile(r"wake\s*-?\s*board|water\s*-?\s*ski|wake\s*-?\s*skat", re.I)
OURS = re.compile(r"surf|skim", re.I)

with make_session_factory(make_engine(load_config()))() as session:
    rows = session.execute(
        select(EventStream, Event).join(Event, Event.id == EventStream.event_id)
        .order_by(EventStream.event_id, EventStream.stream_day)
    ).all()
    for stream, event in rows:
        title = " / ".join(t for t in (stream.title, stream.title_en) if t)
        if not OTHER.search(title):
            continue
        if OURS.search(title):
            print(f"  left (names both): #{stream.id} {event.name} {stream.stream_day}: {title}",
                  file=sys.stderr)
            continue
        print(f"  #{stream.id} {event.name} day {stream.day_number} ({stream.stream_day}): "
              f"{title}  {stream.url}", file=sys.stderr)
        # A finished run's post shows its last day; a running one, today.
        last = publish.last_day_of(event)
        today = publish.local_day(event)
        day = last.isoformat() if last is not None and last < today else ""
        print(f"{event.id}|{stream.url}|{day}")
PY
)

if [ -z "$FOUND" ]; then
  echo "== nothing to forget"
  exit 0
fi
echo "  $(printf '%s\n' "$FOUND" | wc -l) stream(s)"

if [ "$APPLY" -eq 0 ]; then
  echo "== dry run: nothing changed (--apply to forget them and refresh the posts)"
  exit 0
fi

echo "== 2. forgetting them"
printf '%s\n' "$FOUND" | while IFS='|' read -r event url _; do
  echo "  + wsnotifier stream-forget $event $url"
  "${EXEC[@]}" wsnotifier stream-forget "$event" "$url" </dev/null
done

echo "== 3. refreshing the posts they were in"
printf '%s\n' "$FOUND" | cut -d'|' -f3 | sort -u | while read -r day; do
  if [ -n "$day" ]; then
    echo "  + wsnotifier post-today --day $day --refresh"
    "${EXEC[@]}" wsnotifier post-today --day "$day" --refresh </dev/null
  else
    echo "  + wsnotifier post-today --refresh"
    "${EXEC[@]}" wsnotifier post-today --refresh </dev/null
  fi
done

echo "== done. Check through wsdb: no WakeBoard titles in event_streams, and the post reads"
echo "   'no stream found' for those days (post 126: 24.10 and 25.10)."
