"""weekly and daily posts

Adds the `weekly` and `daily` post kinds and `telegram_posts.post_day`, the day
a post is *about*: today for a day-of post, the week's Monday for the Monday
roundup, null for everything else.

The channel now carries three scheduled shapes of post, and they are
deduplicated differently, so the one no-double-publish index becomes three:

- `uq_telegram_posts_event` keeps its old job - one announcement per event per
  channel, for good - and gains `post_day IS NULL` so the day-of posts stay out
  of it. Without that clause a three-day championship would be refused its
  second day.
- `uq_telegram_posts_event_day` is the same guarantee per day: a second pass on
  the same day sends nothing, while tomorrow is free.
- `uq_telegram_posts_period` keys the Monday roundup on the week it covers,
  since it belongs to no single event. A cron that fires twice, or a retry after
  a failure, sends once.

Every predicate is written out rather than sharing a NULLS NOT DISTINCT index:
that needs Postgres 15, and `event_id IS NOT NULL` in the first two is what has
always kept ad-hoc text posts unconstrained.

The CHECK is declared by hand in models.py (see `_enum`), so it is maintained by
hand here too. Without it every `kind='daily'` insert fails the check.

Revision ID: d15c8ba3f072
Revises: c92f5a17be40
Create Date: 2026-08-24 12:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'd15c8ba3f072'
down_revision: Union[str, Sequence[str], None] = 'c92f5a17be40'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

LIVE = "status NOT IN ('failed', 'superseded')"

OLD_KINDS = ('text', 'event', 'livestream', 'digest')
NEW_KINDS = OLD_KINDS + ('weekly', 'daily')


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "kind IN (" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('telegram_posts', sa.Column('post_day', sa.Date(), nullable=True))

    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind', 'telegram_posts', _kind_check(NEW_KINDS)
    )

    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text(
            f"event_id IS NOT NULL AND post_day IS NULL AND {LIVE}"
        ),
    )
    op.create_index(
        'uq_telegram_posts_event_day',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind', 'post_day'],
        unique=True,
        postgresql_where=sa.text(
            f"event_id IS NOT NULL AND post_day IS NOT NULL AND {LIVE}"
        ),
    )
    op.create_index(
        'uq_telegram_posts_period',
        'telegram_posts',
        ['chat_id', 'kind', 'post_day'],
        unique=True,
        postgresql_where=sa.text(
            f"event_id IS NULL AND post_day IS NOT NULL AND {LIVE}"
        ),
    )


def downgrade() -> None:
    """Downgrade schema.

    Postgres validates the narrower CHECK against the existing rows, so this
    fails while any weekly or daily row is present - which is the honest
    outcome. Rows are evidence of messages that are live in the channel;
    rewriting their kind to get the constraint on would misreport what was sent.
    """
    op.drop_index('uq_telegram_posts_period', table_name='telegram_posts')
    op.drop_index('uq_telegram_posts_event_day', table_name='telegram_posts')
    op.drop_index('uq_telegram_posts_event', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_event',
        'telegram_posts',
        ['chat_id', 'event_id', 'kind'],
        unique=True,
        postgresql_where=sa.text(f"event_id IS NOT NULL AND {LIVE}"),
    )

    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind', 'telegram_posts', _kind_check(OLD_KINDS)
    )

    op.drop_column('telegram_posts', 'post_day')
