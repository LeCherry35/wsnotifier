"""the boat pulling the event

An event row said when a competition is, where it is, how to enter it, who is
riding in it and who is judging it. It said nothing about what is pulling - and
the towboat is what decides the shape of the wave, which is among the first
things a rider asks about a stop they are weighing up.

The pipeline has in fact been finding this all along and had nowhere to put it.
IWWF's EMS detail pages print it under a literal `Towboat` heading, and the
prefetch file carries the values verbatim - `AXIS T220`, `TIGE`, `G-23 Super Air
Nautique 2018`. With no column, collectors wrote it into `notes` as prose, so it
arrived as a sentence nothing could query and the day-of post would eventually
have printed twice. This column is where that answer lands instead.

An ARRAY rather than a Text, because a stop can genuinely run more than one boat:
a manufacturer-backed event naming its demo fleet, an open running two boats
across the divisions. Most rows will hold one.

NOT NULL with a `'{}'` default, the bargain `events.categories` already struck
two columns up. Null and an empty array would both mean "the source names no
boat", and carrying two spellings of one claim buys nothing - every reader would
have to handle both. It is also what makes this add safe on a populated table:
existing rows take the default rather than failing the NOT NULL.

Note what the empty array has to cover. `To Be Advised` is a real and recurring
value on EMS pages months out from an event, and the heading also appears with
nothing under it at all. Neither is a boat, so both are `{}` - the schema the
agent writes against says so in as many words.

No data migration, and deliberately none. Six stored rows already carry a
towboat sentence inside `notes`; parsing prose back out of a free-text column is
a guess wearing a migration's clothes, and this pipeline would rather hold an
empty array it can trust. They fill in the ordinary way: the next research pass
that reads the event's page writes the column.

Revision ID: e7b1c4d9f206
Revises: c8a1f47e2b93
Create Date: 2026-09-03 13:04:22.118764

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'e7b1c4d9f206'
down_revision: Union[str, Sequence[str], None] = 'c8a1f47e2b93'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'events',
        sa.Column(
            'towboats',
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('events', 'towboats')
