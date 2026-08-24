"""monthly posts

Adds the `monthly` post kind: the calendar-month roundup `wsnotifier
post-digest --month` sends and pins on the 1st.

Only the CHECK changes, for two reasons.

`kind` is already VARCHAR(10) - revision 60b52dcc26cd widened it for
'livestream' - and 'monthly' is seven characters, so the column is untouched.

And `uq_telegram_posts_period` from revision d15c8ba3f072 already keys any
event-less post carrying a `post_day` on (chat_id, kind, post_day). A monthly
roundup is exactly that shape, with the 1st as its day, so it inherits
once-per-month idempotency without a new index: the cron may fire twice on the
1st, and the second pass sends nothing.

That is the deliberate difference from the rolling `digest` kind, which leaves
`post_day` null and stays outside the index because "the next 30 days" is a
different post every day it is asked for.

The CHECK is declared by hand in models.py (see `_enum`), so it is maintained by
hand here too. Without it every `kind='monthly'` insert fails the check.

Revision ID: e4a1c7b8f309
Revises: d15c8ba3f072
Create Date: 2026-08-24 15:05:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'e4a1c7b8f309'
down_revision: Union[str, Sequence[str], None] = 'd15c8ba3f072'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

OLD_KINDS = ('text', 'event', 'livestream', 'digest', 'weekly', 'daily')
NEW_KINDS = OLD_KINDS + ('monthly',)


def _kind_check(kinds: tuple[str, ...]) -> str:
    return "kind IN (" + ", ".join(f"'{kind}'" for kind in kinds) + ")"


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind', 'telegram_posts', _kind_check(NEW_KINDS)
    )


def downgrade() -> None:
    """Downgrade schema.

    Postgres validates the narrower CHECK against the existing rows, so this
    fails while any monthly row is present - which is the honest outcome. Rows
    are evidence of messages that are live in the channel; rewriting their kind
    to get the constraint on would misreport what was sent.
    """
    op.drop_constraint('ck_telegram_posts_kind', 'telegram_posts', type_='check')
    op.create_check_constraint(
        'ck_telegram_posts_kind', 'telegram_posts', _kind_check(OLD_KINDS)
    )
