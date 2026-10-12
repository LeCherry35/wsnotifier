"""kept posts

A day-of post is deleted and sent again when its run reaches a new day, and
deleting a channel post deletes its comment thread. `reader_comments` counts
the comments the bot has seen under a post, read off the update queue, so a
post readers answered can be left in the channel when it is replaced;
`kept_at` records that it was.

A kept row is still `superseded` - it no longer holds the event's slot in
`uq_telegram_posts_event_daily` - so no index changes.

Nothing is backfilled: the comments under posts already sent have left the
update queue. Every existing row starts at 0.

Revision ID: d6a2f9c4e715
Revises: c1f8a3d6e492
Create Date: 2026-10-12 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd6a2f9c4e715'
down_revision: Union[str, Sequence[str], None] = 'c1f8a3d6e492'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'telegram_posts',
        sa.Column(
            'reader_comments', sa.Integer(), nullable=False, server_default=sa.text('0')
        ),
    )
    op.add_column(
        'telegram_posts',
        sa.Column('kept_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('telegram_posts', 'kept_at')
    op.drop_column('telegram_posts', 'reader_comments')
