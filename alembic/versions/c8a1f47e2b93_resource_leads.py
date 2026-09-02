"""resource leads

The day-of check is the only thing in this project that watches a live event
page, and it finds channels nobody surveyed - a national federation streaming
its own championship on a handle the registry has never heard of. Until now that
discovery lasted exactly as long as the run: `streams.record_check` stores a URL
and a start time and drops the link's `kind`, `platform` and `evidence`, so
`event_streams` cannot say where a broadcast was found, and `ytchannel` cannot
turn a `watch?v=` URL back into its channel. The same channel was rediscovered
and forgotten every morning.

A lead is that discovery kept. One row per channel, `url` canonical
(`ytchannel.channel_url`), so `/@x`, `/@x/live` and `/@x/streams` are one lead
and a second sighting bumps `times_seen` rather than queueing the same survey
twice. That counter is the column worth having beyond the queue itself: a
channel seen six times in a month is a platform the registry is actively
missing, which is a different claim on an operator's attention than one seen
once.

Three states rather than a boolean, because the queue has to be able to shrink
in two ways. `surveyed` is stamped by `resources.ingest_resources` when a row
for that URL lands - there rather than in the CLI, so a lead is closed however
the survey was aimed. `dismissed` is an operator saying this one is not worth
describing. Without the second, a channel nobody wants would be re-proposed
every day for ever, and a queue that cannot be emptied is a queue nobody reads.

What this table deliberately is not is a way into `resources`. Nothing here
writes a row there; `wsnotifier source` still does, and still has to be aimed by
a person. That is the human floor `docs/resources.md` describes - the registry
decides what the weekly research run looks at, so an automatic writer would be
how "we quietly stopped looking at Japan" happens. A lead is a proposal.

`event_id` is `ON DELETE SET NULL`, not cascade: the lead outlives the
competition that led to it, because the channel is the durable thing and next
season's event will be on the same one.

Revision ID: c8a1f47e2b93
Revises: a2f7c94e51d8
Create Date: 2026-09-02 12:00:00.000000

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c8a1f47e2b93'
down_revision: Union[str, Sequence[str], None] = 'a2f7c94e51d8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "resource_leads",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column(
            "state",
            sa.Enum(
                "pending",
                "surveyed",
                "dismissed",
                name="lead_state",
                native_enum=False,
                create_constraint=False,
            ),
            server_default=sa.text("'pending'"),
            nullable=False,
        ),
        sa.Column("event_id", sa.Uuid(), nullable=True),
        sa.Column("first_seen_report_id", sa.BigInteger(), nullable=True),
        sa.Column("times_seen", sa.Integer(), server_default=sa.text("1"), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("note", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "state IN ('pending', 'surveyed', 'dismissed')",
            name="ck_resource_leads_state",
        ),
        sa.ForeignKeyConstraint(["event_id"], ["events.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["first_seen_report_id"], ["reports.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("uq_resource_leads_url", "resource_leads", ["url"], unique=True)
    op.create_index(
        "ix_resource_leads_state", "resource_leads", ["state", "last_seen_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_resource_leads_state", table_name="resource_leads")
    op.drop_index("uq_resource_leads_url", table_name="resource_leads")
    op.drop_table("resource_leads")
