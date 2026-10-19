"""rider namesakes

Two riders of one name and country, born in different years, are two people:
Solovev Andrei (IWF) entered the 2026 Worlds twice, born 1985 and 2014. The
identity index now includes `birth_year`, so both can be stored.

The downgrade restores the (name, country) index and fails if namesakes have
been stored since; fold or rename them first.

Revision ID: c3f8a2d6e591
Revises: b7e3c1a9d452
Create Date: 2026-10-19 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c3f8a2d6e591'
down_revision: Union[str, Sequence[str], None] = 'b7e3c1a9d452'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("DROP INDEX uq_sportsmen_identity")
    op.execute(
        "CREATE UNIQUE INDEX uq_sportsmen_identity ON sportsmen "
        "(lower(btrim(name)), country, birth_year) NULLS NOT DISTINCT"
    )


def downgrade() -> None:
    """Downgrade schema. Fails while namesakes are stored."""
    op.execute("DROP INDEX uq_sportsmen_identity")
    op.execute(
        "CREATE UNIQUE INDEX uq_sportsmen_identity ON sportsmen "
        "(lower(btrim(name)), country) NULLS NOT DISTINCT"
    )
