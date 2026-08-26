"""link an event to the platform it was found on

The join that was blocking the livestream check. `resources`
holds nine `stream_*` columns describing where each platform announces its
competition streams, and nothing could read them for an event because nothing
knew which platform an event came from.

Nullable, and expected to stay null on plenty of rows: an event whose platform
nobody has surveyed has nothing to point at. That is a count to report, not a
failure, which is why there is no data migration here -
`resources.link_events()` is re-runnable and fills the column on the next
research run, resource survey or livestream export.

Indexed because the livestream export's whole job is to walk today's events to
their platforms.

Revision ID: a3f4c81d92e7
Revises: 6b990c45db10
Create Date: 2026-08-25 10:12:44.081233

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a3f4c81d92e7'
down_revision: Union[str, Sequence[str], None] = '6b990c45db10'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('events', sa.Column('resource_id', sa.Uuid(), nullable=True))
    op.create_index(op.f('ix_events_resource_id'), 'events', ['resource_id'])
    op.create_foreign_key(
        'fk_events_resource_id_resources', 'events', 'resources', ['resource_id'], ['id']
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('fk_events_resource_id_resources', 'events', type_='foreignkey')
    op.drop_index(op.f('ix_events_resource_id'), table_name='events')
    op.drop_column('events', 'resource_id')
