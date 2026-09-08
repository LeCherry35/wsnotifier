"""stream timecodes

Chapters for a broadcast, so a reader can reach the final without scrubbing
through nine hours.

The commentary on these streams says where the divisions change, and until now
nothing read it. `wsnotifier/transcript.py` fetches the auto-captions and the
`wakesurf-timecodes` skill turns them into segments; this is where those land.

One row per segment, hanging off `event_streams` rather than `events` for the
reason that table exists at all: an offset is a fact about one video. The same
division starts at a different point in each day's broadcast, and a day that
went out as four parts as the feed dropped has four different zeroes.

`offset_seconds` and not a wall-clock time, because the question a reader asks
is where to drag the bar to, and a broadcast that began late would answer it
wrong. `rider` is nullable and stays null unless the name was confirmed against
`iwwfea.entrants` - auto-captions mangle proper nouns.

Most broadcasts will never have a row here. Two of the three streams this was
built against carry no caption track at all.

Revision ID: d4e8a1c7b026
Revises: a90c6f2b73de
Create Date: 2026-09-08 16:10:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd4e8a1c7b026'
down_revision: Union[str, Sequence[str], None] = 'a90c6f2b73de'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

KINDS = ("division", "round", "ceremony", "other")


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "stream_timecodes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("stream_id", sa.BigInteger(), nullable=False),
        sa.Column("offset_seconds", sa.Integer(), nullable=False),
        sa.Column("label", sa.Text(), nullable=False),
        sa.Column(
            "kind",
            sa.Enum(*KINDS, name="timecode_kind", native_enum=False),
            nullable=False,
        ),
        sa.Column("rider", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["stream_id"], ["event_streams.id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "kind IN ('division', 'round', 'ceremony', 'other')",
            name="ck_stream_timecodes_kind",
        ),
        sa.CheckConstraint("offset_seconds >= 0", name="ck_stream_timecodes_offset"),
    )
    # Re-running the skill on the same transcript must correct the set rather
    # than double it, and the offset is what identifies a segment: the label is
    # the part being revised.
    op.create_index(
        "uq_stream_timecodes_stream_offset",
        "stream_timecodes",
        ["stream_id", "offset_seconds"],
        unique=True,
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("uq_stream_timecodes_stream_offset", table_name="stream_timecodes")
    op.drop_table("stream_timecodes")
