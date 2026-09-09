"""stream probe evidence

On 2026-09-09 the day-of post for the Nautique Masters Wakesurf Championships
went out with no livestream link, and stayed that way while the broadcast ran.
Nothing about the row was wrong: it held the right URL, and this project's own
parser read that page as live. What was wrong was the reasoning above it.

`render.phase_of` called the broadcast a no-show because `live_at` was null more
than STREAM_MISSED_AFTER_HOURS past its start, and `render.is_missed` took the
link out. But `live_at IS NULL` has always answered two different questions the
same way: a stream the probe watched and that stayed dark, and a stream the
probe never managed to look at. `live-state` could already tell them apart - it
counts `unreadable` and logs `could not read <event>: <url>` - and threw the
distinction away in a log nobody reads. The renderer, given an absence, took the
destructive reading and deleted a working link.

`updated_at` could not be pressed into service. It moves only when a value
moves, and a broadcast that is dark on every tick of its morning moves nothing;
it stays null through a whole day of successful watching. So the evidence needed
a column of its own.

`last_probed_at` is that column: when a probe last READ the page, whatever the
page said. `render.phase_of` now refuses to conclude `missed` without an
observation from at or after the deadline it is judging. `probe_failures` is the
diagnostic beside it, and deliberately decides nothing - a run of failed
requests is not an observation, and convicting a row for failing to load would
be the same mistake in a new coat.

**No backfill, and that is the load-bearing choice here.** Stamping
`last_probed_at = created_at` on existing rows would manufacture the very
evidence that does not exist, and re-convict every historical row of `missed` -
including the four Chinese Taipei rows from 2026-09-04 that were never closed.
Leaving it null makes every pre-migration row read as "nothing was ever
watching", which returns their links to the post. The blast radius is small and
knowable: `post-today --refresh` only rewrites events still inside
`select_events_on`, so at most the last day or two of rows are re-rendered, and
a row with `ended_at` set is untouched because `phase_of` answers `finished`
before it ever reaches the clock. It is also the direction
`config.stream_missed_after_hours` already argues for in prose: pulling a link
out from under a stream that was about to begin is the worse of the two errors.

No index. `last_probed_at` is read per-row by the renderer and written by a query
that already holds the row; `ix_event_streams_probeable` is still the selector.

Revision ID: b7c4e1f9a30d
Revises: e1d7a4c92f58
Create Date: 2026-09-09 20:15:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b7c4e1f9a30d'
down_revision: Union[str, Sequence[str], None] = 'e1d7a4c92f58'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "event_streams",
        sa.Column("last_probed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "event_streams",
        sa.Column(
            "probe_failures",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )


def downgrade() -> None:
    op.drop_column("event_streams", "probe_failures")
    op.drop_column("event_streams", "last_probed_at")
