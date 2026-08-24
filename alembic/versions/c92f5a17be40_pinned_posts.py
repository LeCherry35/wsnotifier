"""pinned posts

Adds `telegram_posts.pinned_at`: when the bot pinned this message, null once it
is not pinned any more.

The column is what lets `post-digest --pin` unpin the roundup it replaces
without ever touching a message somebody pinned by hand. Deriving "the previous
digest" from the newest sent digest row would be a guess - it assumes nothing
else has been pinned since, and assumes the last pin actually succeeded - and
guessing wrong means unpinning a channel's announcement.

Revision ID: c92f5a17be40
Revises: b7d3e91a4c26
Create Date: 2026-08-24 11:40:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c92f5a17be40'
down_revision: Union[str, Sequence[str], None] = 'b7d3e91a4c26'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'telegram_posts',
        sa.Column('pinned_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema.

    Drops the record of what is pinned; the messages stay pinned in Telegram.
    """
    op.drop_column('telegram_posts', 'pinned_at')
