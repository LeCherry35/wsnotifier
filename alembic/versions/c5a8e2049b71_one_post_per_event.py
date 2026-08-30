"""one day-of post per event, for the whole run

`uq_telegram_posts_event_day` keyed the day-of post on `(chat, event, kind,
post_day)`, so a three-day championship put three messages in the channel. Each
showed one day, each forgot the days before it, and a reader following the
competition scrolled past all three to find out what was on today.

One message now, edited as the run goes on. `post_day` stops being part of the
key and becomes a record of which day that message is currently showing;
`publish.update_day` moves it, re-sending when the day advances or a broadcast
goes live - the two moments worth a notification - and editing silently for
everything else, which keeps the message id and every link anyone shared to it.

The backfill supersedes the older day-posts of any event that already has more
than one, keeping the most recent. Without it the new index cannot be created,
and it is the honest outcome regardless: those messages describe days that are
over. `superseded` is the existing status for exactly this - a row whose message
is no longer the live one - and it is what `publish.supersede` writes.

Note the backfill only changes rows in the database. It does not delete the
Telegram messages: an operator who wants the channel tidied does that by hand,
and this migration must not reach out to an API to run.

Revision ID: c5a8e2049b71
Revises: b3c9d7e15f20
Create Date: 2026-08-30 10:19:03.775410

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c5a8e2049b71'
down_revision: Union[str, Sequence[str], None] = 'b3c9d7e15f20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        """
        UPDATE telegram_posts SET status = 'superseded'
        WHERE id IN (
            SELECT id FROM (
                SELECT id, row_number() OVER (
                    PARTITION BY chat_id, event_id, kind
                    ORDER BY post_day DESC, created_at DESC, id DESC
                ) AS rank
                FROM telegram_posts
                WHERE event_id IS NOT NULL AND post_day IS NOT NULL
                  AND status NOT IN ('failed', 'superseded')
            ) ranked
            WHERE rank > 1
        )
        """
    )

    op.drop_index('uq_telegram_posts_event_day', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event_daily',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text(
            "event_id IS NOT NULL AND post_day IS NOT NULL "
            "AND status NOT IN ('failed', 'superseded')"
        ),
    )


def downgrade() -> None:
    """Downgrade schema.

    The superseded rows stay superseded: the messages they describe were the
    channel's day-of posts for days that have since ended, and re-activating
    them would claim a message is live that the next `--refresh` would then try
    to edit.
    """
    op.drop_index('uq_telegram_posts_event_daily', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event_day',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind', 'post_day'],
        unique=True,
        postgresql_where=sa.text(
            "event_id IS NOT NULL AND post_day IS NOT NULL "
            "AND status NOT IN ('failed', 'superseded')"
        ),
    )
