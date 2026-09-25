"""locations, sportsmen and medals

Every event now points at a `locations` row (NOT NULL), backfilled here in SQL
on `uq_locations_place`'s expressions. `country_code` is left null for
`locations.fill_country_codes` (it needs pycountry). Riders and medals are
backfilled by `wsnotifier record-results --all`, which reads over HTTP.

Revision ID: f6d1b3a8c5e2
Revises: e5c2a8f14b37
Create Date: 2026-09-25 21:10:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


# revision identifiers, used by Alembic.
revision: str = 'f6d1b3a8c5e2'
down_revision: Union[str, Sequence[str], None] = 'e5c2a8f14b37'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


PLACE = (
    "lower(btrim(country)), "
    "lower(coalesce(btrim(city), '')), "
    "lower(coalesce(btrim(venue), '')), "
    "lower(coalesce(btrim(name), ''))"
)


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        'locations',
        sa.Column(
            'id', sa.Uuid(), server_default=sa.text('gen_random_uuid()'), nullable=False
        ),
        sa.Column('name', sa.Text(), nullable=True),
        sa.Column('venue', sa.Text(), nullable=True),
        sa.Column('city', sa.Text(), nullable=True),
        sa.Column('country', sa.Text(), nullable=False),
        sa.Column('country_code', sa.Text(), nullable=True),
        sa.Column(
            'first_seen_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('first_seen_report_id', sa.BigInteger(), nullable=True),
        sa.Column(
            'last_seen_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(['first_seen_report_id'], ['reports.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.execute(f"CREATE UNIQUE INDEX uq_locations_place ON locations ({PLACE})")

    op.create_table(
        'sportsmen',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('name', sa.Text(), nullable=False),
        sa.Column('country', sa.Text(), nullable=False),
        sa.Column('birth_year', sa.SmallInteger(), nullable=True),
        sa.Column('gender', sa.Text(), nullable=True),
        sa.Column('club_id', sa.Uuid(), nullable=True),
        sa.Column(
            'teams',
            postgresql.ARRAY(sa.Text()),
            server_default=sa.text("'{}'::text[]"),
            nullable=False,
        ),
        sa.Column('first_seen_event_id', sa.Uuid(), nullable=True),
        sa.Column('last_seen_event_id', sa.Uuid(), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            'last_seen_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(['club_id'], ['locations.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(
            ['first_seen_event_id'], ['events.id'], ondelete='SET NULL'
        ),
        sa.ForeignKeyConstraint(
            ['last_seen_event_id'], ['events.id'], ondelete='SET NULL'
        ),
        sa.PrimaryKeyConstraint('id'),
    )
    op.execute(
        "CREATE UNIQUE INDEX uq_sportsmen_identity ON sportsmen (lower(btrim(name)), country)"
    )
    op.create_index('ix_sportsmen_club_id', 'sportsmen', ['club_id'])

    op.create_table(
        'medals',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('event_id', sa.Uuid(), nullable=False),
        sa.Column('sportsman_id', sa.BigInteger(), nullable=False),
        sa.Column('division', sa.Text(), nullable=False),
        sa.Column('rank', sa.SmallInteger(), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.CheckConstraint('rank BETWEEN 1 AND 3', name='ck_medals_rank'),
        sa.ForeignKeyConstraint(['event_id'], ['events.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['sportsman_id'], ['sportsmen.id']),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(
        'uq_medals_event_division_sportsman',
        'medals',
        ['event_id', 'division', 'sportsman_id'],
        unique=True,
    )
    op.create_index('ix_medals_sportsman', 'medals', ['sportsman_id'])

    op.add_column(
        'events', sa.Column('athletes_recorded_at', sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column('events', sa.Column('location_id', sa.Uuid(), nullable=True))
    op.create_foreign_key(
        'events_location_id_fkey', 'events', 'locations', ['location_id'], ['id']
    )
    op.create_index('ix_events_location_id', 'events', ['location_id'])

    # One row per distinct place, then every event pointed at its own.
    op.execute(
        f"""
        INSERT INTO locations (country, city, venue)
        SELECT DISTINCT ON (
                   lower(btrim(country)),
                   lower(coalesce(btrim(city), '')),
                   lower(coalesce(btrim(venue), ''))
               )
               btrim(country), nullif(btrim(city), ''), nullif(btrim(venue), '')
          FROM events
        ON CONFLICT DO NOTHING
        """
    )
    op.execute(
        """
        UPDATE events e
           SET location_id = l.id
          FROM locations l
         WHERE lower(btrim(l.country)) = lower(btrim(e.country))
           AND lower(coalesce(btrim(l.city), '')) = lower(coalesce(btrim(e.city), ''))
           AND lower(coalesce(btrim(l.venue), '')) = lower(coalesce(btrim(e.venue), ''))
           AND l.name IS NULL
        """
    )
    op.alter_column('events', 'location_id', nullable=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index('ix_events_location_id', table_name='events')
    op.drop_constraint('events_location_id_fkey', 'events', type_='foreignkey')
    op.drop_column('events', 'location_id')
    op.drop_column('events', 'athletes_recorded_at')
    op.drop_table('medals')
    op.drop_table('sportsmen')
    op.drop_table('locations')
