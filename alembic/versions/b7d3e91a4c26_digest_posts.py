"""digest posts

Adds the `digest` post kind: one message carrying many events, sent by
`wsnotifier post-digest`.

Only the CHECK changes. `kind` is already VARCHAR(10) - revision 60b52dcc26cd
widened it for 'livestream' - and 'digest' is six characters, so the column
needs no alteration. `uq_telegram_posts_event` is untouched as well: a digest
covers a window rather than one event, so its rows carry event_id NULL, which
the index's `event_id IS NOT NULL` clause already exempts. Digests are
deliberately not deduplicated - a roundup is legitimately repeatable, the same
way an ad-hoc `post --text` is.

The CHECK is declared by hand in models.py (see `_enum`), so it is maintained by
hand here too. Without it every `kind='digest'` insert fails the check.

Revision ID: b7d3e91a4c26
Revises: 8c41f2b7d0e5
Create Date: 2026-08-24 10:20:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'b7d3e91a4c26'
down_revision: Union[str, Sequence[str], None] = '8c41f2b7d0e5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind',
        'telegram_posts',
        "kind IN ('text', 'event', 'livestream', 'digest')",
    )


def downgrade() -> None:
    """Downgrade schema.

    Postgres validates the narrower CHECK against the existing rows, so this
    fails while any digest row is present - which is the honest outcome. Rows
    are evidence of messages that are live in the channel; rewriting their kind
    to get the constraint on would misreport what was sent.
    """
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind',
        'telegram_posts',
        "kind IN ('text', 'event', 'livestream')",
    )
