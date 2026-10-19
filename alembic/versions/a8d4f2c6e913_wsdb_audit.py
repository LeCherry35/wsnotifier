"""reports gains kind `audit` and an `audit` column

`wsnotifier wsdb-audit` keeps one row per run: the rider it picked, the bio
and most similar rider the agent wrote, and the problems it found in wsdb.
Five characters, so VARCHAR(8) holds.

Revision ID: a8d4f2c6e913
Revises: c3f8a2d6e591
Create Date: 2026-10-19 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'a8d4f2c6e913'
down_revision: Union[str, Sequence[str], None] = 'c3f8a2d6e591'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_RUN_KINDS = ('research', 'resource', 'live', 'live_due', 'iwwf', 'review', 'dedupe', 'cwsa')
NEW_RUN_KINDS = OLD_RUN_KINDS + ('audit',)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', NEW_RUN_KINDS))
    op.add_column('reports', sa.Column('audit', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    """Downgrade schema.

    Fails while `audit` reports exist rather than deleting them.
    """
    op.drop_column('reports', 'audit')
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', OLD_RUN_KINDS))
