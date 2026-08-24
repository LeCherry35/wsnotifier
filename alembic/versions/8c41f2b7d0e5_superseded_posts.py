"""superseded posts

Adds the `superseded` post status and takes it out of the no-double-publish
index, so a forced repost can replace a live message.

A forced repost deletes the message in the channel and retires its row. The row
is kept as history rather than deleted - it is the record of a message that was
live - but it no longer describes anything in Telegram, so it must not hold the
(chat_id, event_id, kind) slot the way a `sent` row does.

The CHECK is declared by hand in models.py (see `_enum`), so it is maintained by
hand here too.

Revision ID: 8c41f2b7d0e5
Revises: 60b52dcc26cd
Create Date: 2026-08-23 20:55:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8c41f2b7d0e5'
down_revision: Union[str, Sequence[str], None] = '60b52dcc26cd'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

NEW_STATUS = sa.Enum(
    'sending', 'sent', 'failed', 'superseded', name='post_status', native_enum=False
)
OLD_STATUS = sa.Enum('sending', 'sent', 'failed', name='post_status', native_enum=False)


def upgrade() -> None:
    """Upgrade schema."""
    # 'superseded' is 10 characters; the column was sized for 'sending'.
    op.alter_column(
        'telegram_posts',
        'status',
        existing_type=sa.VARCHAR(length=7),
        type_=NEW_STATUS,
        existing_nullable=False,
    )
    op.drop_constraint('ck_telegram_posts_status', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_status',
        'telegram_posts',
        "status IN ('sending', 'sent', 'failed', 'superseded')",
    )
    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text(
            "event_id IS NOT NULL AND status NOT IN ('failed', 'superseded')"
        ),
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails if any `superseded` rows exist rather than rewriting them: turning one
    back into `sent` would claim a slot for a message that has been deleted, and
    turning it into `failed` would misreport a send that succeeded.
    """
    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text("event_id IS NOT NULL AND status <> 'failed'"),
    )
    op.drop_constraint('ck_telegram_posts_status', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_status',
        'telegram_posts',
        "status IN ('sending', 'sent', 'failed')",
    )
    op.alter_column(
        'telegram_posts',
        'status',
        existing_type=NEW_STATUS,
        type_=sa.VARCHAR(length=7),
        existing_nullable=False,
    )
