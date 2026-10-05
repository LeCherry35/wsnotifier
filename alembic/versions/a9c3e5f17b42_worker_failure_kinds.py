"""reports.failure_kind: the agent worker's three kinds

The dedupe pilot (docs/agent-isolation-preview/) runs an agent over HTTP, and
that can fail in three ways a local `claude -p` cannot: the worker unreachable,
busy, or restarted mid-job (wsnotifier/workers.py). Dedupe keeps no report row,
so nothing writes these yet; the CHECK widens now so a create_all-built
database and a migrated one agree on wsnotifier/agent.py FAILURE_KINDS.

Revision ID: a9c3e5f17b42
Revises: c5e2a9f4d713
Create Date: 2026-10-05 20:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'a9c3e5f17b42'
down_revision: Union[str, Sequence[str], None] = 'c5e2a9f4d713'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# Spelled out rather than imported, as in e7a1c4f90b25: a migration must keep
# meaning what it meant when it was written.
OLD_KINDS = (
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
NEW_KINDS = OLD_KINDS + ('worker_unreachable', 'worker_busy', 'job_lost')


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "failure_kind IN (" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_reports_failure_kind', 'reports', type_='check')
    op.create_check_constraint(
        'ck_reports_failure_kind', 'reports', _kind_check(NEW_KINDS)
    )


def downgrade() -> None:
    """Downgrade schema.

    Fails while any row holds one of the new kinds rather than relabelling it.
    """
    op.drop_constraint('ck_reports_failure_kind', 'reports', type_='check')
    op.create_check_constraint(
        'ck_reports_failure_kind', 'reports', _kind_check(OLD_KINDS)
    )
