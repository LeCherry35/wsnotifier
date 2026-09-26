"""generic results on events: podiums, results_source, results_url

Riders and medals came only from IWWF (`iwwf_ea_podiums`). CWSA's scraper and
the results agent need the same slot: `podiums` (same shape), who recorded them
(`results_source`: iwwf, cwsa, agent) and the page they came from.

Backfill: events already recorded from IWWF get `results_source = 'iwwf'`.

Revision ID: c9e4a7b2d310
Revises: b5d8e1f94c20
Create Date: 2026-09-26 13:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'c9e4a7b2d310'
down_revision: Union[str, Sequence[str], None] = 'b5d8e1f94c20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('events', sa.Column('podiums', postgresql.JSONB(), nullable=True))
    op.add_column('events', sa.Column('results_source', sa.Text(), nullable=True))
    op.add_column('events', sa.Column('results_url', sa.Text(), nullable=True))
    op.execute(
        "UPDATE events SET results_source = 'iwwf' "
        "WHERE athletes_recorded_at IS NOT NULL AND iwwf_ea_code IS NOT NULL"
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('events', 'results_url')
    op.drop_column('events', 'results_source')
    op.drop_column('events', 'podiums')
