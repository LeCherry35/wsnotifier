"""iwwf report kind

Adds `iwwf` to the report kinds: `wsnotifier iwwf-research` run on its own.
IWWF's calendar used to be read by the research agent from a prefetched file;
it is now read, diffed and ingested by Python (wsnotifier/iwwf_research.py),
and running that step alone is a run worth its own row. Inside `research` the
step writes onto the research row, so this kind only marks standalone runs.

Four characters, so `run_kind` stays the VARCHAR(8) it is and no column
widens. The CHECK is declared by hand in models.py (see `_enum`), so it is
maintained by hand here too.

Revision ID: b4d8e2a61c95
Revises: f3a9d2c61e84
Create Date: 2026-09-14 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b4d8e2a61c95'
down_revision: Union[str, Sequence[str], None] = 'f3a9d2c61e84'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KINDS = ('research', 'resource', 'live', 'live_due')
NEW_KINDS = OLD_KINDS + ('iwwf',)


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "kind IN (" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _kind_check(NEW_KINDS))


def downgrade() -> None:
    """Downgrade schema.

    Fails while any `iwwf` row exists rather than relabelling it: those rows
    are the record of runs that wrote events.
    """
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _kind_check(OLD_KINDS))
