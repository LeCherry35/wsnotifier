"""participants and judges links, and the platform directions for finding them

An event row said when a competition is, where it is, how to enter it and
whether it is streamed. It said nothing about who is riding in it or who is
judging it - the two things a rider looks up once entries close and the heat
draw goes out.

Four columns, in two pairs, because neither pair is much use without the other.

`events.participants_url` and `events.judges_url` are the answers for one
competition: the entry list, start list or heat draw, and the panel of officials.
Both nullable and both expected to stay null on most rows for most of their life
- an entry list is published weeks after the calendar row it belongs to, so null
means "not out yet", which is the normal state of a future event rather than a
gap in the research. Neither is ever inferred: a link here is a page a research
pass loaded for this event, not a platform's standing /athletes index.

`resources.participants_url_notes` and `resources.judges_url_notes` are how a
later pass finds them, per platform, once. Directions rather than URLs, in the
same register as `stream_link_location` beside them: which page, which tab, what
the link is called in the platform's own language, what the page looks like
before entries close. Every platform buries this somewhere different - a tab on
the event page here, a timing provider's start list there, a PDF hung off a
federation's officials section somewhere else - and re-deriving that per event is
the work these two columns exist to stop.

Deliberately no CHECK. `stream_link_location` has one because `stream_role`
records whether there is anything to describe; there is no equivalent role
column here, so null carries both "nobody has looked" and "this platform
publishes no lists" and the database cannot tell them apart. The survey skill is
asked to say which in prose instead.

No data migration. Every existing row keeps four nulls, and they fill in the
order the pipeline actually learns things: a `wsnotifier source` run writes the
platform directions, the next research pass follows them onto the event rows.

Revision ID: c47e9b1d5a83
Revises: b8e4d2c61f97
Create Date: 2026-08-28 18:12:04.551903

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c47e9b1d5a83'
down_revision: Union[str, Sequence[str], None] = 'b8e4d2c61f97'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # One event's own lists. Text rather than a constrained URL type for the
    # same reason every other *_url column here is: the schema the agent writes
    # against enforces the URI format, and a CHECK would only fail the ingest
    # later and less legibly.
    op.add_column('events', sa.Column('participants_url', sa.Text(), nullable=True))
    op.add_column('events', sa.Column('judges_url', sa.Text(), nullable=True))

    # Where to find them on a given platform. Prose, not URLs - the URLs those
    # directions lead to belong on the event rows above.
    op.add_column(
        'resources', sa.Column('participants_url_notes', sa.Text(), nullable=True)
    )
    op.add_column('resources', sa.Column('judges_url_notes', sa.Text(), nullable=True))


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('resources', 'judges_url_notes')
    op.drop_column('resources', 'participants_url_notes')
    op.drop_column('events', 'judges_url')
    op.drop_column('events', 'participants_url')
