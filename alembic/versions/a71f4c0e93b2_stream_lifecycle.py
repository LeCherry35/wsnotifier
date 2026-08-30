"""broadcast lifecycle: live_at, ended_at and the post's phase

The day-of post is written once in the morning and says the same thing until
midnight. `render.STATUS_HEADLINES` documents why it cannot say more: the check
loads a URL and sees a player, and a waiting room three hours before the first
heat is indistinguishable from a stream in progress.

`wsnotifier/youtube.py` can tell them apart - one GET of the watch page - and
these two columns are where that answer is kept. Kept rather than re-derived on
every render, for one reason: a probe answers None for a timeout, a 404 and a
page whose shape moved on alike, and a post that recomputed its phase from a
fresh probe would fall back from "LIVE NOW" to "Scheduled" the first time a
request failed. Written once, the lifecycle only ever moves forwards.

`telegram_posts.stream_phase` records which of the four phases the live message
is currently showing. That is what makes the re-send rule a comparison rather
than a guess: every phase change is a silent edit except the one INTO `live`,
which deletes and re-sends so the channel is actually notified that a
competition has started. Without the column the only way to ask "was this post
already live?" would be to sniff the stored body for an emoji.

All three are nullable with no backfill. A null `stream_phase` is a post sent
before this revision, and it reads as "not live", which is correct for every one
of them.

Revision ID: a71f4c0e93b2
Revises: d9e3b5a71c04
Create Date: 2026-08-30 14:22:07.441290

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a71f4c0e93b2'
down_revision: Union[str, Sequence[str], None] = 'd9e3b5a71c04'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # When the probe FIRST saw it live, not the last time it looked. The
    # difference matters on the post: "started 17:04" is a fact, and a column
    # rewritten every tick would say the stream started whenever we last asked.
    op.add_column(
        'event_streams', sa.Column('live_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        'event_streams', sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True)
    )

    # Deliberately Text and not an enum. The four phases are render copy, and
    # adding a fifth should be an edit to render.py, not a migration - unlike
    # `post_status`, which is a state machine the unique indexes depend on.
    op.add_column('telegram_posts', sa.Column('stream_phase', sa.Text(), nullable=True))

    # The probe's working set: today's rows that have a URL and have not ended.
    # Most rows in this table are historic and must not be fetched again, so the
    # partial index is what keeps the quarter-hourly tick a cheap query.
    op.create_index(
        'ix_event_streams_probeable',
        'event_streams',
        ['stream_day'],
        postgresql_where=sa.text('url IS NOT NULL AND ended_at IS NULL'),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_event_streams_probeable', table_name='event_streams')
    op.drop_column('telegram_posts', 'stream_phase')
    op.drop_column('event_streams', 'ended_at')
    op.drop_column('event_streams', 'live_at')
