"""drop the broadcast lifecycle; store each broadcast's title

`wsnotifier live-state` probed YouTube watch pages to stamp when a broadcast
went live and when it ended, and the day-of post said LIVE NOW off those stamps.
YouTube bot-walls the prod host, so the probe was blind: the 2026-09-27
European Wakesurf Cup said LIVE NOW nine hours late and kept saying it after
the stream ended. The lifecycle is gone. What the post prints instead is each
broadcast's own title, with an English rendering in brackets.

Drops: event_streams.live_at, ended_at, last_probed_at, probe_failures, the
partial index ix_event_streams_probeable, and telegram_posts.stream_phase.
Adds: event_streams.title, title_en.

Revision ID: d2b6f8a41c73
Revises: c9e4a7b2d310
Create Date: 2026-09-27 21:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd2b6f8a41c73'
down_revision: Union[str, Sequence[str], None] = 'c9e4a7b2d310'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_index('ix_event_streams_probeable', table_name='event_streams')
    op.drop_column('event_streams', 'probe_failures')
    op.drop_column('event_streams', 'last_probed_at')
    op.drop_column('event_streams', 'ended_at')
    op.drop_column('event_streams', 'live_at')
    op.drop_column('telegram_posts', 'stream_phase')
    op.add_column('event_streams', sa.Column('title', sa.Text(), nullable=True))
    op.add_column('event_streams', sa.Column('title_en', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('event_streams', 'title_en')
    op.drop_column('event_streams', 'title')
    op.add_column('telegram_posts', sa.Column('stream_phase', sa.Text(), nullable=True))
    op.add_column(
        'event_streams', sa.Column('live_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        'event_streams', sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        'event_streams',
        sa.Column('last_probed_at', sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        'event_streams',
        sa.Column(
            'probe_failures', sa.Integer(), nullable=False, server_default=sa.text('0')
        ),
    )
    op.create_index(
        'ix_event_streams_probeable',
        'event_streams',
        ['stream_day'],
        postgresql_where=sa.text('url IS NOT NULL AND ended_at IS NULL'),
    )
