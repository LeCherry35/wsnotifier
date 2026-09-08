"""discussion comments

Where a post's comments live. A Telegram comment is not a reply in the channel:
it is a message in the channel's linked discussion group, replying to the copy
Telegram auto-forwards there. `sendMessage` never returns that copy's id - it
arrives once, as an update carrying `is_automatic_forward`, and leaves the
update queue after 24 hours - so it is captured when the post is sent and stored
on the row. `post-timecodes`, run by hand days later, has no other way to find
what to hang the chapter list under.

Both nullable, and null is the ordinary state: a roundup nobody comments on, a
channel with no linked group, a post sent before this revision. Nothing is
backfilled - the forwards those posts produced are long gone from the queue -
so `wsnotifier link-discussion` sets them by hand.

Revision ID: e1d7a4c92f58
Revises: c3f6b18d24ae
Create Date: 2026-09-08 19:20:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e1d7a4c92f58'
down_revision: Union[str, Sequence[str], None] = 'c3f6b18d24ae'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'telegram_posts', sa.Column('discussion_chat_id', sa.Text(), nullable=True)
    )
    op.add_column(
        'telegram_posts',
        sa.Column('discussion_message_id', sa.BigInteger(), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('telegram_posts', 'discussion_message_id')
    op.drop_column('telegram_posts', 'discussion_chat_id')
