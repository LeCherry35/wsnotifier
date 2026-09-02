"""live report rows

The livestream check was the one pipeline that opened no report row. Its agent
comment, its per-platform notes and every count it computed lived only in
`WORK_DIR/livestream-output.json`, which the next run overwrites, and in an
agent log inside a container volume. So "why was there no link for this event
today" was a question the database could not answer at all, and the read-only
MCP server - which exists so that question can be asked - had nothing to serve.

Two kinds, not one. The 07:00 sweep and one tick of the retry ladder are
separate agent runs, minutes or hours apart, and a day where the sweep found
nothing and the 11:15 tick found the stream is a day whose two runs must be
told apart. `live` also covers a targeted `wsnotifier live <id>`, which spends
a full agent run and stores real broadcasts; it is the `live` row with
`unmatched_count` null, because it deliberately never touches the ladder.

No `alter_column` here, and that is why these names. `run_kind` is the
VARCHAR(8) revision 6b990c45db10 created, sized for the longest of ('research',
'resource'); `live` is four characters and `live_due` is exactly eight, so the
column still fits. 'livestream_due' would have been fourteen and would have
meant widening a column on the table every `events.first_seen_report_id` points
at - revision 60b52dcc26cd is what that costs - to say a word the CLI, the lock
key and `status.PIPELINES` do not use.

The counts are the ones already here, reused. `known_exported` is the events
handed to the agent, `new_count` the broadcasts stored, `changed_count` the
stored rows an answer corrected, `verified_count` the events resolved, and
`unmatched_count` the watches left open. That last reuse is the one worth
justifying: on a research or resource run `unmatched_count` is the
hallucination detector, keys the agent returned that match nothing it was sent.
A livestream run cannot carry that meaning, because `livestream.load_and_verify`
*raises* on an id the export did not contain - an invented id is a
`failed_validation`, not a counted drop - so the column is free.

`platform_notes` is the new one, and the field this whole change is for. It is
the check's feedback on the platform registry: one entry per platform whose
stored stream directions the run actually exercised, saying whether they held,
went stale, were too vague or could not be read. Research's `suggested_sources`
says where to look next; this says which of the directions already stored are
worth trusting. Nothing wrote it back before - the summary printed it once and
an operator was expected to notice.

Revision ID: a2f7c94e51d8
Revises: f8b2d3061a47
Create Date: 2026-09-02 08:30:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'a2f7c94e51d8'
down_revision: Union[str, Sequence[str], None] = 'f8b2d3061a47'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KINDS = ('research', 'resource')
NEW_KINDS = OLD_KINDS + ('live', 'live_due')


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "kind IN (" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'reports',
        sa.Column(
            'platform_notes', postgresql.JSONB(astext_type=sa.Text()), nullable=True
        ),
    )
    # The CHECK is declared by hand in models.py (see `_enum`), so it is
    # maintained by hand here too. Without it every kind='live' insert fails.
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _kind_check(NEW_KINDS))


def downgrade() -> None:
    """Downgrade schema.

    The CHECK narrows before the column goes, so Postgres validates it against
    the existing rows and this fails while any live or live_due row is present.
    That is the honest outcome: those rows are the record of agent runs that
    were paid for, and rewriting their kind to get the constraint on would
    report a livestream check as a research run.
    """
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _kind_check(OLD_KINDS))
    op.drop_column('reports', 'platform_notes')
