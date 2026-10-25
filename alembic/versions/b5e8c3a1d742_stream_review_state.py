"""stream review state

Every stored broadcast link now waits for a person: `review_state` is
`pending` until someone presses Verify or Decline under the chat bot's notice,
and `reviewed_at` is when they last did. A declined row is kept, so the lane
re-reporting it cannot add it again.

The rows already stored were read by people for weeks in the posts; they start
`verified`, so the first notice is not a backlog of every old stream.

Revision ID: b5e8c3a1d742
Revises: d9e4a7c2f610
Create Date: 2026-10-25 18:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b5e8c3a1d742'
down_revision: Union[str, Sequence[str], None] = 'd9e4a7c2f610'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'event_streams',
        sa.Column('review_state', sa.Text(), server_default=sa.text("'pending'"), nullable=False),
    )
    op.add_column(
        'event_streams', sa.Column('reviewed_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.execute("UPDATE event_streams SET review_state = 'verified'")
    op.create_check_constraint(
        'ck_event_streams_review_state',
        'event_streams',
        "review_state IN ('pending', 'declined', 'verified')",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_event_streams_review_state', 'event_streams', type_='check')
    op.drop_column('event_streams', 'reviewed_at')
    op.drop_column('event_streams', 'review_state')
