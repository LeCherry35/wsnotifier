"""rider country optional

A results page that prints no flags - WWA Japan's, in kanji - left the agent
two choices for a rider whose country the event did not imply: guess one or
leave the rider out. It left out the silver medallist. A rider's and a
medal's country may now be unknown (NULL).

`uq_sportsmen_identity` becomes NULLS NOT DISTINCT, so two no-country rows
with one name still collide the way two flagged ones do.

Revision ID: b7e3c1a9d452
Revises: a4c9e2f7b318
Create Date: 2026-10-19 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b7e3c1a9d452'
down_revision: Union[str, Sequence[str], None] = 'a4c9e2f7b318'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column('sportsmen', 'country', existing_type=sa.Text(), nullable=True)
    op.alter_column('medals', 'country', existing_type=sa.Text(), nullable=True)
    op.execute("DROP INDEX uq_sportsmen_identity")
    op.execute(
        "CREATE UNIQUE INDEX uq_sportsmen_identity ON sportsmen "
        "(lower(btrim(name)), country) NULLS NOT DISTINCT"
    )


def downgrade() -> None:
    """Downgrade schema. An unknown country comes back as ''."""
    op.execute("DROP INDEX uq_sportsmen_identity")
    op.execute("UPDATE sportsmen SET country = '' WHERE country IS NULL")
    op.execute("UPDATE medals SET country = '' WHERE country IS NULL")
    op.alter_column('medals', 'country', existing_type=sa.Text(), nullable=False)
    op.alter_column('sportsmen', 'country', existing_type=sa.Text(), nullable=False)
    op.execute(
        "CREATE UNIQUE INDEX uq_sportsmen_identity ON sportsmen (lower(btrim(name)), country)"
    )
