"""reports.kind gains `cwsa`

`wsnotifier cwsa-research` run on its own keeps a row, as `iwwf-research`
does; inside `research` the CWSA step writes onto the research row. Four
characters, so VARCHAR(8) holds.

Revision ID: e6b2c8d41f97
Revises: d3a7f1c58e20
Create Date: 2026-10-06 00:30:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e6b2c8d41f97'
down_revision: Union[str, Sequence[str], None] = 'd3a7f1c58e20'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_RUN_KINDS = ('research', 'resource', 'live', 'live_due', 'iwwf', 'review', 'dedupe')
NEW_RUN_KINDS = OLD_RUN_KINDS + ('cwsa',)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', NEW_RUN_KINDS))


def downgrade() -> None:
    """Downgrade schema.

    Fails while `cwsa` reports exist rather than deleting them.
    """
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', OLD_RUN_KINDS))
