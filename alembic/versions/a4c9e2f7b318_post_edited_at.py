"""post edited at

A day's post reaches its final form by edits in place - the stream link, the
results - and the daily feed review skipped any day with no new send, so a post
edited yesterday was never read in the form it ended in. `edited_at` is when the
pipeline last edited the message, and the review counts it as a change.

Nothing is backfilled: an edit made before this column existed has no time.

Revision ID: a4c9e2f7b318
Revises: e8b3d5f72a16
Create Date: 2026-10-18 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a4c9e2f7b318'
down_revision: Union[str, Sequence[str], None] = 'e8b3d5f72a16'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'telegram_posts',
        sa.Column('edited_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('telegram_posts', 'edited_at')
