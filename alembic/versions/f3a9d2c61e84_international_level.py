"""international level

Adds the `international` event level: an open, cross-border competition that is
no championship - IWWF's "International competition". Before this it fell
through to `local`, so a 4-star event titled "European Wakesurf Cup" was billed
beside club contests, while `continental` would claim a Confederation title it
does not carry.

'international' is 13 characters and `level` was VARCHAR(11), sized for
'continental', so the column widens as well as the CHECK. The CHECK is declared
by hand in models.py (see `_enum`), so it is maintained by hand here too.

Existing rows are not reclassified: which `local` events are really
international is research's call, made from the source, not a migration's.

Revision ID: f3a9d2c61e84
Revises: b7c4e1f9a30d
Create Date: 2026-09-14 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f3a9d2c61e84'
down_revision: Union[str, Sequence[str], None] = 'b7c4e1f9a30d'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_LEVELS = ('local', 'national', 'continental', 'world', 'pro_tour')
NEW_LEVELS = ('local', 'national', 'international', 'continental', 'world', 'pro_tour')


def _level_check(levels: tuple[str, ...]) -> str:
    return "level IN (" + ", ".join(f"'{level}'" for level in levels) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.alter_column(
        'events',
        'level',
        existing_type=sa.VARCHAR(length=11),
        type_=sa.VARCHAR(length=13),
        existing_nullable=False,
    )
    op.drop_constraint('ck_events_level', 'events', type_='check')
    op.create_check_constraint('ck_events_level', 'events', _level_check(NEW_LEVELS))


def downgrade() -> None:
    """Downgrade schema.

    Fails while any `international` row exists rather than demoting it: which
    level to fall back to is a judgement about the event, not the schema.
    """
    op.drop_constraint('ck_events_level', 'events', type_='check')
    op.create_check_constraint('ck_events_level', 'events', _level_check(OLD_LEVELS))
    op.alter_column(
        'events',
        'level',
        existing_type=sa.VARCHAR(length=13),
        type_=sa.VARCHAR(length=11),
        existing_nullable=False,
    )
