"""reports.kind gains `dedupe`

Every `wsnotifier dedupe` run that calls an agent - the skill or the agent
worker, direct or handed pairs by `review-feed` - now keeps a row like the
other pipelines. Six characters, so VARCHAR(8) holds.

Revision ID: d3a7f1c58e20
Revises: a9c3e5f17b42
Create Date: 2026-10-05 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd3a7f1c58e20'
down_revision: Union[str, Sequence[str], None] = 'a9c3e5f17b42'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_RUN_KINDS = ('research', 'resource', 'live', 'live_due', 'iwwf', 'review')
NEW_RUN_KINDS = OLD_RUN_KINDS + ('dedupe',)


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', NEW_RUN_KINDS))


def downgrade() -> None:
    """Downgrade schema.

    Fails while `dedupe` reports exist rather than deleting them.
    """
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', OLD_RUN_KINDS))
