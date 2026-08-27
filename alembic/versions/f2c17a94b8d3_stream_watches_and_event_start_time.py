"""stream watches, and the start time and timezone they need

The day-of livestream check asked its question once, in the morning, and threw
the answer away. For most events the honest answer at 07:00 is "not yet" - a
platform whose `stream_lead_time` reads *only once the stream is live* has said
as much. This revision is what lets the pipeline ask again.

Three things arrive together because none of them is useful alone:

`events.start_time` and `events.timezone` are what a retry is scheduled
against. Both nullable, and expected to stay null on every row that predates
them: `ingest` never updated a stored event until now, so the only way an
existing row gains a start time is a later research pass returning it in
`changed_events`. A null start time is not a gap to fill - it is the other
branch of the flow, the one that retries on a fixed interval instead.

`timezone` is the only per-event timezone in a project that is otherwise UTC
throughout, and it exists for exactly one question: what hour is it at the
venue, so the check knows when to stop looking. Null means UTC, which is what
the rest of the pipeline already means by "today".

`stream_watches` is the retry state itself - one row per event per day, holding
when to look again and when to give up. Deliberately its own table rather than
columns on `events`: this is scheduling state about one day, not a fact about
the competition, and a three-day championship earns three watches while keeping
one event row.

No data migration. Every existing event keeps a null start time and zone, and
the first `wsnotifier live` after this seeds watches for whatever is running
that day.

Revision ID: f2c17a94b8d3
Revises: a3f4c81d92e7
Create Date: 2026-08-27 11:04:18.229517

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f2c17a94b8d3'
down_revision: Union[str, Sequence[str], None] = 'a3f4c81d92e7'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # Time without a zone: it is the venue's wall clock, and the zone lives in
    # the column beside it. Storing the pair separately is what keeps "09:00
    # local" readable in the row.
    op.add_column('events', sa.Column('start_time', sa.Time(), nullable=True))
    op.add_column('events', sa.Column('timezone', sa.Text(), nullable=True))

    op.create_table(
        'stream_watches',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('event_id', sa.Uuid(), nullable=False),
        sa.Column('watch_day', sa.Date(), nullable=False),
        sa.Column('state', sa.String(), nullable=False),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False),
        # Already in UTC when it is written. The conversion from 20:00 at the
        # venue happens once, in wsnotifier/watches.py, so the ticker's query
        # never looks a zone up again.
        sa.Column('deadline_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
        sa.Column('last_status', sa.Text(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "state IN ('pending', 'resolved', 'expired')",
            name='ck_stream_watches_state',
        ),
        sa.ForeignKeyConstraint(['event_id'], ['events.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    # One watch per event per day. Unconditional, unlike the partial indexes on
    # telegram_posts: a closed watch still occupies its day, and reopening one
    # would re-ask a question the deadline has already answered.
    op.create_index(
        'uq_stream_watches_event_day',
        'stream_watches',
        ['event_id', 'watch_day'],
        unique=True,
    )
    # The ticker's query, which runs every few minutes and matches nothing most
    # of the time. That is the case worth making cheap.
    op.create_index(
        'ix_stream_watches_due', 'stream_watches', ['state', 'next_attempt_at']
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_stream_watches_due', table_name='stream_watches')
    op.drop_index('uq_stream_watches_event_day', table_name='stream_watches')
    op.drop_table('stream_watches')
    op.drop_column('events', 'timezone')
    op.drop_column('events', 'start_time')
