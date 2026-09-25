"""aliases on sportsmen and locations, not_duplicates

Revision ID: a7e3c9d2f1b4
Revises: f6d1b3a8c5e2
Create Date: 2026-09-26 10:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'a7e3c9d2f1b4'
down_revision: Union[str, Sequence[str], None] = 'f6d1b3a8c5e2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    for table in ('sportsmen', 'locations'):
        op.add_column(
            table,
            sa.Column(
                'aliases',
                postgresql.ARRAY(sa.Text()),
                server_default=sa.text("'{}'::text[]"),
                nullable=False,
            ),
        )

    op.create_table(
        'not_duplicates',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('left_id', sa.Text(), nullable=False),
        sa.Column('right_id', sa.Text(), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.CheckConstraint(
            "kind IN ('sportsman', 'location')", name='ck_not_duplicates_kind'
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'uq_not_duplicates_pair',
        'not_duplicates',
        ['kind', 'left_id', 'right_id'],
        unique=True,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('not_duplicates')
    op.drop_column('locations', 'aliases')
    op.drop_column('sportsmen', 'aliases')
