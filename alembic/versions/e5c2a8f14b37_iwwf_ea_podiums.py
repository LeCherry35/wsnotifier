"""the podiums of an event's finals, from iwwfed-ea.net

For the final post's podiums. Pipeline-owned and not in `Event.SCHEMA_FIELDS`,
like the other `iwwf_ea_*` columns (a90c6f2b73de). JSONB, not a table: nothing
queries a podium and it is rewritten whole. No backfill.

Revision ID: e5c2a8f14b37
Revises: c7e3a95d1f42
Create Date: 2026-09-25 18:20:41.310774

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'e5c2a8f14b37'
down_revision: Union[str, Sequence[str], None] = 'c7e3a95d1f42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'events',
        sa.Column('iwwf_ea_podiums', postgresql.JSONB(), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('events', 'iwwf_ea_podiums')
