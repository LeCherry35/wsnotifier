"""timecode posts

The chapter list `wsnotifier post-timecodes` sends: one message per broadcast,
replying to that event's post.

`stream_id` is what makes it one *per broadcast*. `event_id` cannot key it - a
three-day run is three videos of one event - so indexes 1 and 2 are narrowed to
exclude these rows, both being about a post that belongs to an event as a
whole. The column is kept alongside, so `retire-banned` still reaches them.

SET NULL rather than CASCADE: the row records a message that was sent, so
`stream-forget` orphans it instead of erasing it, and the partial index leaves
the freed slot free.

`kind` is VARCHAR(10) and 'timecodes' is nine, so only the CHECK changes.

Revision ID: c3f6b18d24ae
Revises: d4e8a1c7b026
Create Date: 2026-09-08 18:40:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c3f6b18d24ae'
down_revision: Union[str, Sequence[str], None] = 'd4e8a1c7b026'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KINDS = ('text', 'event', 'livestream', 'digest', 'weekly', 'daily', 'monthly')
NEW_KINDS = OLD_KINDS + ('timecodes',)

LIVE = "status NOT IN ('failed', 'superseded')"


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "kind IN (" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def _event_indexes(*, scoped: bool) -> None:
    """Recreate indexes 1 and 2, with or without the `stream_id IS NULL` guard."""
    guard = " AND stream_id IS NULL" if scoped else ""
    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.drop_index('uq_telegram_posts_event_daily', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text(
            f"event_id IS NOT NULL AND post_day IS NULL{guard} AND {LIVE}"
        ),
    )
    op.create_index(
        'uq_telegram_posts_event_daily',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text(
            f"event_id IS NOT NULL AND post_day IS NOT NULL{guard} AND {LIVE}"
        ),
    )


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'telegram_posts', sa.Column('stream_id', sa.BigInteger(), nullable=True)
    )
    op.create_foreign_key(
        'fk_telegram_posts_stream_id',
        'telegram_posts',
        'event_streams',
        ['stream_id'],
        ['id'],
        ondelete='SET NULL',
    )
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind', 'telegram_posts', _kind_check(NEW_KINDS)
    )
    _event_indexes(scoped=True)
    op.create_index(
        'uq_telegram_posts_stream',
        'telegram_posts',
        ['chat_id', 'stream_id', 'kind', 'part'],
        unique=True,
        postgresql_where=sa.text(f"stream_id IS NOT NULL AND {LIVE}"),
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails while any timecodes row is present, as e4a1c7b8f309's does for the
    same reason: a row is evidence of a message in the channel, and rewriting
    its kind to satisfy the narrower CHECK would misreport what was sent.
    """
    op.drop_index('uq_telegram_posts_stream', table_name='telegram_posts')
    _event_indexes(scoped=False)
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind', 'telegram_posts', _kind_check(OLD_KINDS)
    )
    op.drop_constraint(
        'fk_telegram_posts_stream_id', 'telegram_posts', type_='foreignkey'
    )
    op.drop_column('telegram_posts', 'stream_id')
