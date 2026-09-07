"""what iwwfed-ea.net knows about an event: its code, its start list, its results

The day-of post has carried a `Start list` line since c47e9b1d5a83 and has
almost never printed one, because `events.participants_url` is filled by a
research pass that runs months before an entry list exists. And a competition
that finished had nothing in its post pointing at what happened.

iwwfed-ea.net is the software the jury actually scores on, and it answers both.
Every address on it is a pure function of the IWWF competition code -
`/wakesurf/26UKR003/`, `?cc=S-26UKR003&page=all_skiers_list`,
`/wakesurf/26/26UKR003/26UKR003.pdf` - so the only thing worth storing is the
code, and the rest is computed in `wsnotifier/iwwfea.py`.

Five columns, all below the pipeline-owned divider and none of them in
`Event.SCHEMA_FIELDS`. That placement is the argument: nothing here is an
agent's answer. The code is read off the EMS detail page the event was already
found on, the counts are flags counted on a table, and "are the results out" is
a 404 versus a 200 on a file that does not exist until the last division is
scored. Adding any of it to the research skill's schema would have bought
nothing and given a later pass the power to clear a column it never wrote.

`iwwf_ea_code` is write-once, and `iwwf_ea_checked_at` is what makes the
looking affordable: most competitions in the catalogue run on other software and
will never have a code, so without a stamp saying "already asked today" the
probe would put the same hopeless request through every quarter hour of every
day of every run.

`iwwf_ea_riders` and `iwwf_ea_countries` move both ways - riders withdraw and
the published list shrinks - so they are re-read rather than written once.
`iwwf_ea_results_at` does not: it is stamped the first time the file is seen and
never cleared, the same discipline as `event_streams.live_at`, so a timed-out
request can never unsay a publication.

No data migration and no backfill. Every existing row keeps five nulls and
renders exactly as it does today; the first `live-state` tick inside an event's
own run fills what it can.

Revision ID: a90c6f2b73de
Revises: e7b1c4d9f206
Create Date: 2026-09-07 11:42:18.204517

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a90c6f2b73de'
down_revision: Union[str, Sequence[str], None] = 'e7b1c4d9f206'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    # The one fact worth storing. Text, not a CHECK on the `26UKR003` shape:
    # the pattern that finds it already lives in `iwwfea.CODE`, and a constraint
    # here would only turn a site that renumbered into a failed transaction on a
    # probe that is supposed to cost the tick nothing.
    op.add_column('events', sa.Column('iwwf_ea_code', sa.Text(), nullable=True))

    # The negative cache. Stamped whatever the answer was, including "not on
    # this platform", which is the answer for most rows.
    op.add_column(
        'events',
        sa.Column('iwwf_ea_checked_at', sa.DateTime(timezone=True), nullable=True),
    )

    # The start list, as the two numbers a reader wants before opening it. Null
    # together or set together - `iwwfea.roster` refuses to answer partially, so
    # a post carries both counts or the bare link, never half a claim.
    op.add_column('events', sa.Column('iwwf_ea_riders', sa.Integer(), nullable=True))
    op.add_column('events', sa.Column('iwwf_ea_countries', sa.Integer(), nullable=True))

    # Set once, never cleared.
    op.add_column(
        'events',
        sa.Column('iwwf_ea_results_at', sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('events', 'iwwf_ea_results_at')
    op.drop_column('events', 'iwwf_ea_countries')
    op.drop_column('events', 'iwwf_ea_riders')
    op.drop_column('events', 'iwwf_ea_checked_at')
    op.drop_column('events', 'iwwf_ea_code')
