"""livestream posts

Adds the `livestream` post kind and puts `kind` into the no-double-publish
index.

One event earns two different posts over its life: the announcement when the
research pass finds it, and the livestream notice on the day it runs. The
original index keyed only (chat_id, event_id), so the announcement would have
blocked the livestream post for the same event in the same channel.

Autogenerate produced the column type and the index but not the CHECK - the
constraint is declared by hand in models.py (see `_enum`), so it is maintained
by hand here too. Without it every `kind='livestream'` insert fails the check.

Revision ID: 60b52dcc26cd
Revises: de32d4419a59
Create Date: 2026-08-23 00:30:55.495582

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '60b52dcc26cd'
down_revision: Union[str, Sequence[str], None] = 'de32d4419a59'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_WHERE = sa.text("event_id IS NOT NULL AND status <> 'failed'")


def upgrade() -> None:
    """Upgrade schema."""
    # 'livestream' is 10 characters; the column was VARCHAR(5), sized for the
    # longest of ('text', 'event').
    op.alter_column(
        'telegram_posts',
        'kind',
        existing_type=sa.VARCHAR(length=5),
        type_=sa.Enum('text', 'event', 'livestream', name='post_kind', native_enum=False),
        existing_nullable=False,
    )
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind',
        'telegram_posts',
        "kind IN ('text', 'event', 'livestream')",
    )
    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=INDEX_WHERE,
    )


def downgrade() -> None:
    """Downgrade schema.

    Deliberately fails if any `livestream` rows exist rather than deleting them:
    each one is the record of a message that is live in a channel, and dropping
    that record is how the same event gets published twice.
    """
    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id'],
        unique=True,
        postgresql_where=INDEX_WHERE,
    )
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind',
        'telegram_posts',
        "kind IN ('text', 'event')",
    )
    op.alter_column(
        'telegram_posts',
        'kind',
        existing_type=sa.Enum('text', 'event', 'livestream', name='post_kind', native_enum=False),
        type_=sa.VARCHAR(length=5),
        existing_nullable=False,
    )
