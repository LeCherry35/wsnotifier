"""reports.failure_kind: why the agent step failed

A failed agent run used to be recorded as `failed_agent` with the error
"agent exit 1", whatever the cause - an expired CLAUDE_CODE_OAUTH_TOKEN looked
the same as a timeout or an outage. This adds the classified kind
(wsnotifier/agent.py FAILURE_KINDS); `error` now carries the readable detail.

Revision ID: e7a1c4f90b25
Revises: d2b6f8a41c73
Create Date: 2026-10-02 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'e7a1c4f90b25'
down_revision: Union[str, Sequence[str], None] = 'd2b6f8a41c73'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Spelled out rather than imported: a migration must keep meaning what it meant
# when it was written, whatever agent.FAILURE_KINDS becomes.
FAILURE_KINDS = (
    'not_installed',
    'timeout',
    'auth',
    'limit',
    'api_error',
    'max_turns',
    'exec_error',
    'bad_envelope',
    'unknown',
    'no_output',
    'invalid_output',
)


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('reports', sa.Column('failure_kind', sa.Text(), nullable=True))
    allowed = ', '.join(f"'{kind}'" for kind in FAILURE_KINDS)
    op.create_check_constraint(
        'ck_reports_failure_kind', 'reports', f'failure_kind IN ({allowed})'
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_constraint('ck_reports_failure_kind', 'reports', type_='check')
    op.drop_column('reports', 'failure_kind')
