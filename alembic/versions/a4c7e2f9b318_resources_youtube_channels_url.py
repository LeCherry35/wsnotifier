"""resources gains `youtube_channels_url`

Every YouTube channel a stream of this platform's events was found on, appended
by the livestream check (`streams.record_channels`) and read back by its export
(`livestream.channel_urls_for`).

Revision ID: a4c7e2f9b318
Revises: e6b2c8d41f97
Create Date: 2026-10-08 18:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'a4c7e2f9b318'
down_revision: Union[str, Sequence[str], None] = 'e6b2c8d41f97'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'resources',
        sa.Column(
            'youtube_channels_url',
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('resources', 'youtube_channels_url')
