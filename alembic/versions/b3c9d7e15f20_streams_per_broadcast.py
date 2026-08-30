"""one event_streams row per broadcast, not per day

A day is not one video. The CWSA North American final of 2026-08-29 went out as
four broadcasts as the feed dropped and restarted - 14:43, 15:43, 16:23 and
20:00 UTC - and `uq_event_streams_event_day` let the day hold exactly one of
them. The check found all four and reported all four; three were thrown away on
the way to the table, and the day's coverage looked as though it ended at 15:37.

So the row is keyed on the broadcast now. `uq_event_streams_event_url` is the
replacement, partial because the URL is nullable: a `scheduled` check knows the
hour before it knows the link, and that placeholder is still one per day, which
`uq_event_streams_event_day_pending` keeps true. `streams.upsert` fills the
placeholder in when the link arrives rather than adding a row beside it.

No data change. Every existing row is already one broadcast with a distinct URL,
or a placeholder with none, so both new indexes build over the table as it
stands.

The downgrade cannot be lossless and says so: several parts of one day collapse
back into one row, and there is no honest way to choose which. It keeps the
earliest, which is the part `render.stream_link_order` would have picked anyway.

Revision ID: b3c9d7e15f20
Revises: a71f4c0e93b2
Create Date: 2026-08-30 10:12:44.108233

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b3c9d7e15f20'
down_revision: Union[str, Sequence[str], None] = 'a71f4c0e93b2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index('uq_event_streams_event_day', table_name='event_streams')

    op.create_index(
        'uq_event_streams_event_url',
        'event_streams',
        ['event_id', 'url'],
        unique=True,
        postgresql_where=sa.text('url IS NOT NULL'),
    )
    op.create_index(
        'uq_event_streams_event_day_pending',
        'event_streams',
        ['event_id', 'day_number'],
        unique=True,
        postgresql_where=sa.text('url IS NULL'),
    )


def downgrade() -> None:
    """Downgrade schema.

    Lossy on purpose, and only where a day actually went out in parts. The
    earliest part of each day is kept - the one the post linked before this
    revision - and the rest are deleted so the day-keyed unique index can be
    rebuilt.
    """
    op.execute(
        """
        DELETE FROM event_streams
        WHERE id NOT IN (
            SELECT DISTINCT ON (event_id, day_number) id
            FROM event_streams
            ORDER BY event_id, day_number, starts_at NULLS LAST, id
        )
        """
    )

    op.drop_index('uq_event_streams_event_day_pending', table_name='event_streams')
    op.drop_index('uq_event_streams_event_url', table_name='event_streams')
    op.create_index(
        'uq_event_streams_event_day',
        'event_streams',
        ['event_id', 'day_number'],
        unique=True,
    )
