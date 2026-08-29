"""per-day stream URLs and broadcast start times

`events.livestream_url` was one text column, and `events.start_time` one `Time`.
A competition that runs three days is three broadcasts - a different video, on a
different day, starting at a different hour - so the single column could hold at
most the first of them. In practice a multi-day championship either carried day
1's link on all three days or carried nothing.

`event_streams` is one row per event per day, holding that day's URL and that
day's start. Written by the day-of livestream check, which is the only pass that
opens a live event page on the day it runs; the weekly research pass looks
months ahead, when no broadcast exists to find, and stops carrying either field.

Both old columns are dropped, and their values are migrated into day-1 rows
first. `start_time` was the venue's wall clock beside `events.timezone`;
`starts_at` is an instant, so the conversion happens here, once, in the same
direction `watches.deadline_for` does it at runtime. The `pg_timezone_names`
lookup is not decoration: `ingest` screens zone names against Python's
`zoneinfo`, whose set is not identical to Postgres's, and an unrecognised name
would otherwise abort the whole migration on one bad row.

`events.timezone` stays. It answers a question this table does not: what hour is
it at the venue, so the retry ladder knows when to give up.

Revision ID: d9e3b5a71c04
Revises: c47e9b1d5a83
Create Date: 2026-08-29 12:10:44.918203

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd9e3b5a71c04'
down_revision: Union[str, Sequence[str], None] = 'c47e9b1d5a83'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'event_streams',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('event_id', sa.Uuid(), nullable=False),
        sa.Column('day_number', sa.Integer(), nullable=False),
        sa.Column('stream_day', sa.Date(), nullable=False),
        sa.Column('url', sa.Text(), nullable=True),
        # Already UTC when written: the check emits an offset or nothing at all.
        sa.Column('starts_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint('day_number >= 1', name='ck_event_streams_day_number'),
        # A row says something or it does not exist. Otherwise an empty row and
        # a stream that was taken down look the same.
        sa.CheckConstraint(
            'url IS NOT NULL OR starts_at IS NOT NULL',
            name='ck_event_streams_says_something',
        ),
        sa.ForeignKeyConstraint(['event_id'], ['events.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    # One row per event per day: the morning sweep and every `live-due` tick
    # after it correct the day's row rather than adding another.
    op.create_index(
        'uq_event_streams_event_day',
        'event_streams',
        ['event_id', 'day_number'],
        unique=True,
    )
    # How the export and the day-of post reach a row - by date, which is what
    # everything upstream of this table is holding.
    op.create_index(
        'ix_event_streams_event_day_date', 'event_streams', ['event_id', 'stream_day']
    )

    # Carry the old columns across before dropping them. Day 1 by definition:
    # that is the only day either column was ever about.
    op.execute(
        """
        INSERT INTO event_streams (event_id, day_number, stream_day, url, starts_at)
        SELECT e.id, 1, e.start_date, e.livestream_url,
               CASE WHEN e.start_time IS NULL THEN NULL
                    ELSE (e.start_date + e.start_time) AT TIME ZONE
                         COALESCE((SELECT n.name FROM pg_timezone_names n
                                   WHERE n.name = e.timezone), 'UTC')
               END
        FROM events e
        WHERE e.livestream_url IS NOT NULL OR e.start_time IS NOT NULL
        """
    )

    op.drop_column('events', 'livestream_url')
    op.drop_column('events', 'start_time')


def downgrade() -> None:
    """Downgrade schema."""
    op.add_column('events', sa.Column('start_time', sa.Time(), nullable=True))
    op.add_column('events', sa.Column('livestream_url', sa.Text(), nullable=True))

    # Day 1 only, which is all the columns can hold. Every other day's row is
    # dropped with the table - downgrading this revision is losing the feature,
    # not just the schema.
    op.execute(
        """
        UPDATE events e
        SET livestream_url = s.url,
            start_time = (s.starts_at AT TIME ZONE
                          COALESCE((SELECT n.name FROM pg_timezone_names n
                                    WHERE n.name = e.timezone), 'UTC'))::time
        FROM event_streams s
        WHERE s.event_id = e.id AND s.day_number = 1
        """
    )

    op.drop_index('ix_event_streams_event_day_date', table_name='event_streams')
    op.drop_index('uq_event_streams_event_day', table_name='event_streams')
    op.drop_table('event_streams')
