"""event dedupe and feed review

On 2026-10-03 EMS re-listed one championship under a second id and the
channel carried two day-of posts for it.

- `events.merged_source_urls`: source URLs of rows `dedupe --events` merged in.
- `not_duplicates.kind` gains `event`.
- `reports.kind` gains `review` (six characters, so VARCHAR(8) holds), with
  `review_passed`, `review_cause`, `review_issues`.

Revision ID: c5e2a9f4d713
Revises: e7a1c4f90b25
Create Date: 2026-10-05 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'c5e2a9f4d713'
down_revision: Union[str, Sequence[str], None] = 'e7a1c4f90b25'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_RUN_KINDS = ('research', 'resource', 'live', 'live_due', 'iwwf')
NEW_RUN_KINDS = OLD_RUN_KINDS + ('review',)
OLD_PAIR_KINDS = ('sportsman', 'location')
NEW_PAIR_KINDS = OLD_PAIR_KINDS + ('event',)
REVIEW_CAUSES = ('duplicate', 'other')


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column(
        'events',
        sa.Column(
            'merged_source_urls',
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
    )
    op.drop_constraint('ck_not_duplicates_kind', 'not_duplicates', type_='check')
    op.create_check_constraint(
        'ck_not_duplicates_kind', 'not_duplicates', _in('kind', NEW_PAIR_KINDS)
    )
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', NEW_RUN_KINDS))
    op.add_column('reports', sa.Column('review_passed', sa.Boolean(), nullable=True))
    op.add_column('reports', sa.Column('review_cause', sa.Text(), nullable=True))
    op.add_column(
        'reports',
        sa.Column('review_issues', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.create_check_constraint(
        'ck_reports_review_cause', 'reports', _in('review_cause', REVIEW_CAUSES)
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails while `review` reports or `event` pairs exist rather than deleting
    them: they are the record of what was judged.
    """
    op.drop_constraint('ck_reports_review_cause', 'reports', type_='check')
    op.drop_column('reports', 'review_issues')
    op.drop_column('reports', 'review_cause')
    op.drop_column('reports', 'review_passed')
    op.drop_constraint('ck_reports_kind', 'reports', type_='check')
    op.create_check_constraint('ck_reports_kind', 'reports', _in('kind', OLD_RUN_KINDS))
    op.drop_constraint('ck_not_duplicates_kind', 'not_duplicates', type_='check')
    op.create_check_constraint(
        'ck_not_duplicates_kind', 'not_duplicates', _in('kind', OLD_PAIR_KINDS)
    )
    op.drop_column('events', 'merged_source_urls')
