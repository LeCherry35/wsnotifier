"""Store and read one broadcast's chapters.

The small half of the feature. `transcript.py` fetches the commentary and the
`wakesurf-timecodes` skill decides where the divisions change; this writes what
comes back and hands it to a reader.

**A run replaces the broadcast's set rather than adding to it.** That is the
opposite of `streams.record_check`, which is additive because a part it did not
see today may still have gone out - history it must not delete. Nothing of the
kind applies here: the input is one transcript of one finished video, so a
second run is the same question asked again, and a segment the new answer omits
is one the old answer got wrong. Keeping it would leave a chapter list nobody
can correct downwards.
"""

from __future__ import annotations

from typing import Any, Iterable, NamedTuple

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from wsnotifier.models import TIMECODE_KINDS, EventStream, StreamTimecode


class Segment(NamedTuple):
    """One chapter, as the skill emits it and before it is a row."""

    offset_seconds: int
    label: str
    kind: str
    rider: str | None = None


def parse(payload: Iterable[Any]) -> list[Segment]:
    """Segments out of the skill's `segments` array, dropping what will not do.

    The JSON schema has already been applied by `validate.load_and_validate`, so
    this is not re-checking types - it is the cross-check the schema cannot
    express, in the same place the other three pipelines put theirs
    (`docs/commands.md`): a duplicated offset, which the unique index would
    reject mid-write, and a kind outside the enum, which the CHECK would.

    Sorted by offset, because a chapter list is read in order and the agent is
    asked for one but not trusted to have produced it.
    """
    seen: set[int] = set()
    found: list[Segment] = []
    for entry in payload:
        if not isinstance(entry, dict):
            continue
        try:
            offset = int(entry["offset_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        label = str(entry.get("label") or "").strip()
        kind = str(entry.get("kind") or "").strip()
        if offset < 0 or not label or kind not in TIMECODE_KINDS:
            continue
        if offset in seen:
            continue
        seen.add(offset)
        rider = str(entry.get("rider") or "").strip() or None
        found.append(Segment(offset, label, kind, rider))
    return sorted(found, key=lambda segment: segment.offset_seconds)


def replace(
    session: Session, stream: EventStream, segments: Iterable[Segment]
) -> int:
    """Make this broadcast's chapters exactly `segments`. Returns how many.

    An empty `segments` clears the set, which is a real answer: a transcript
    that turned out to be a DJ set and no commentary has no chapters in it, and
    saying so must be possible.
    """
    session.execute(
        delete(StreamTimecode).where(StreamTimecode.stream_id == stream.id)
    )
    rows = [
        StreamTimecode(
            stream_id=stream.id,
            offset_seconds=segment.offset_seconds,
            label=segment.label,
            kind=segment.kind,
            rider=segment.rider,
        )
        for segment in segments
    ]
    session.add_all(rows)
    return len(rows)


def select_for_stream(session: Session, stream_id: Any) -> list[StreamTimecode]:
    """One broadcast's chapters, in the order a reader wants them."""
    return list(
        session.scalars(
            select(StreamTimecode)
            .where(StreamTimecode.stream_id == stream_id)
            .order_by(StreamTimecode.offset_seconds)
        )
    )


#: What a comment prints. `round` is the omission: a segment per rider's run is
#: a hundred lines under a post nobody scrolls, and the question a reader opens
#: the comments with is which category is on, not who is on the water. The rows
#: stay in the table - the comment is a summary of the broadcast, not its index.
COMMENT_KINDS = ("division", "other", "ceremony")


def for_comment(timecodes: Iterable[Any]) -> list[Any]:
    """The chapters worth a line in the channel, in the order given."""
    return [row for row in timecodes if row.kind in COMMENT_KINDS]
