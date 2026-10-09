"""`reports.review_cause` gains `drift`

The feed review now compares the channel with `telegram_posts`: a post
deleted from the channel by hand, one added outside the pipeline, one that
should have been retired, or one whose text no longer matches its row.

Revision ID: b7d4e1a2c905
Revises: a4c7e2f9b318
Create Date: 2026-10-08 22:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b7d4e1a2c905'
down_revision: Union[str, Sequence[str], None] = 'a4c7e2f9b318'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_REVIEW_CAUSES = ('duplicate', 'other')
NEW_REVIEW_CAUSES = ('duplicate', 'drift', 'other')


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN (" + ", ".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_reports_review_cause', 'reports', type_='check')
    op.create_check_constraint(
        'ck_reports_review_cause', 'reports', _in('review_cause', NEW_REVIEW_CAUSES)
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails while a `drift` review exists rather than rewriting it.
    """
    op.drop_constraint('ck_reports_review_cause', 'reports', type_='check')
    op.create_check_constraint(
        'ck_reports_review_cause', 'reports', _in('review_cause', OLD_REVIEW_CAUSES)
    )
