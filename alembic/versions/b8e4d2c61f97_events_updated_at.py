"""record when a research pass last corrected an event

Until `changed_events` became a diff the pipeline applies, `ingest` only ever
INSERTed, so `events.first_seen_at` was the whole story of a row's life. It is
not any more: a stored event can now be edited by a research pass months after
it was found, and nothing recorded that it had been.

Nullable, with no default and no backfill. Null means "nothing has changed
since this row was found", which is true of every row that exists today and
will stay true of most of them. Defaulting it to `first_seen_at` would merge
"never edited" with "edited the moment it arrived", and those are different
facts.

Only a correction that actually writes a field moves it - see
`ingest._apply_changes`. A run that re-checked an event and found it already
correct leaves the column alone, so it means "this row differs from what was
first found" rather than "a run mentioned it".

Revision ID: b8e4d2c61f97
Revises: f2c17a94b8d3
Create Date: 2026-08-27 15:41:06.773204

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'b8e4d2c61f97'
down_revision: Union[str, Sequence[str], None] = 'f2c17a94b8d3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'events', sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('events', 'updated_at')
