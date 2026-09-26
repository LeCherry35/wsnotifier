"""results and athletes notes on resources

Where a platform publishes an event's results, and what rider data it has and
how to reach it. Directions, not URLs, like `participants_url_notes`: what a
per-platform results pipeline (like `iwwfea` + `athletes`) is built from.

No CHECK and no data migration: existing rows keep nulls until the next
`wsnotifier source` run fills them.

Revision ID: b5d8e1f94c20
Revises: a7e3c9d2f1b4
Create Date: 2026-09-26 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b5d8e1f94c20'
down_revision: Union[str, Sequence[str], None] = 'a7e3c9d2f1b4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('resources', sa.Column('results_url_notes', sa.Text(), nullable=True))
    op.add_column('resources', sa.Column('athletes_url_notes', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('resources', 'athletes_url_notes')
    op.drop_column('resources', 'results_url_notes')
