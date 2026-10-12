"""stream actual times

A broadcast was filed under the day its title named - `Day 1` on the run's first
date - whenever no trusted clock came with it, and from a host YouTube bot-walls
none did once the broadcast had aired. The YouTube Data API states when a
broadcast actually began and ended, and those are stored here: `started_at`
files the row under the day it aired, `ended_at` stops it being asked about, and
`live_seen_at` is when the API last said it was on air, which is what LIVE NOW
rests on.

Nothing is backfilled: `wsnotifier stream-times --since` asks the API about the
rows already stored.

Revision ID: e8b3d5f72a16
Revises: d6a2f9c4e715
Create Date: 2026-10-12 18:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e8b3d5f72a16'
down_revision: Union[str, Sequence[str], None] = 'd6a2f9c4e715'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


COLUMNS = ('started_at', 'ended_at', 'live_seen_at')


def upgrade() -> None:
    """Upgrade schema."""
    for name in COLUMNS:
        op.add_column(
            'event_streams',
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    """Downgrade schema."""
    for name in reversed(COLUMNS):
        op.drop_column('event_streams', name)
