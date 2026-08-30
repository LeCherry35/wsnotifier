"""split roundups

Lets a roundup that does not fit in one message be stored as the several rows it
is actually sent as.

`uq_telegram_posts_period` (revision d15c8ba3f072) keys an event-less post on
(chat_id, kind, post_day). That is the right key for "one roundup per period" and
the wrong one for how a roundup is sent: `render._pack` splits a window too big
for Telegram's 4096 units into as many messages as it takes, titled `(2/3)`, and
`publish` writes a row per message. The second row collided with the first and
came back as "another post ... was created concurrently", so a roundup big enough
to split could not be published at all.

Nothing had noticed because the two keyed roundups were a week and a calendar
month, and the split path was only ever exercised in the renderer's own tests,
which touch no database. Making the pinned post a rolling thirty days issued
every Monday is what brings a splitting roundup into the normal case.

So the key gains the part number. `part` is 1 for every row that exists today -
including the several-row roundups that were never storable - which is what the
server default backfills, and the unique index is rebuilt to include it. "One
roundup per period" is unchanged as a guarantee; it is now "one part n of one
roundup per period", which is what it always meant.

Revision ID: f8b2d3061a47
Revises: c5a8e2049b71
Create Date: 2026-08-31 00:20:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'f8b2d3061a47'
down_revision: Union[str, Sequence[str], None] = 'c5a8e2049b71'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

WHERE = (
    "event_id IS NULL AND post_day IS NOT NULL "
    "AND status NOT IN ('failed', 'superseded')"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'telegram_posts',
        sa.Column(
            'part',
            sa.SmallInteger(),
            nullable=False,
            server_default=sa.text('1'),
        ),
    )
    op.drop_index('uq_telegram_posts_period', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_period',
        'telegram_posts',
        ['chat_id', 'kind', 'post_day', 'part'],
        unique=True,
        postgresql_where=sa.text(WHERE),
    )


def downgrade() -> None:
    """Downgrade schema.

    The narrower index is rebuilt first, which fails while any roundup is
    actually stored in more than one part - the honest outcome. Those rows are
    evidence of messages that are live in the channel, and dropping the ones past
    part 1 to get the index back on would misreport what was sent.
    """
    op.drop_index('uq_telegram_posts_period', table_name='telegram_posts')
    op.create_index(
        'uq_telegram_posts_period',
        'telegram_posts',
        ['chat_id', 'kind', 'post_day'],
        unique=True,
        postgresql_where=sa.text(WHERE),
    )
    op.drop_column('telegram_posts', 'part')
