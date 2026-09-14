"""event cancelled

Adds `events.cancelled`. IWWF research reads EMS's own `IsCancelled` for stored
competitions that drop out of the calendar window, and needs somewhere to put
it: without it a cancelled event kept its dates and kept being posted.

Revision ID: c7e3a95d1f42
Revises: b4d8e2a61c95
Create Date: 2026-09-14 20:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c7e3a95d1f42'
down_revision: Union[str, Sequence[str], None] = 'b4d8e2a61c95'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'events',
        sa.Column('cancelled', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('events', 'cancelled')
