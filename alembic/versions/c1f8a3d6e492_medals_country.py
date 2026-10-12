"""medals gains `country`

The IOC code the rider competed under at that event, off the podium placing
(`athletes.record_results`). A rider has one `sportsmen.country`, and a merge
of one person under two flags keeps only one of them.

Existing rows are filled from the event's stored podiums: the placing of that
division and rank whose name has the rider's words, or the only one there is.
What the podiums cannot answer takes the rider's own code.

Revision ID: c1f8a3d6e492
Revises: b7d4e1a2c905
Create Date: 2026-10-12 10:00:00.000000

"""
import re
import unicodedata
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'c1f8a3d6e492'
down_revision: Union[str, Sequence[str], None] = 'b7d4e1a2c905'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _name_key(name: str) -> tuple[str, ...]:
    """`athletes.name_key`, copied so the migration stands alone."""
    ascii_ = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return tuple(sorted(re.findall(r"[a-z]+", ascii_.lower())))


def _placing_country(podiums, division: str, rank: int, names: list[str]) -> str | None:
    placings = [
        placing
        for entry in podiums or []
        if " ".join(str(entry.get("division") or "").split()) == division
        for placing in entry.get("placings") or []
        if placing.get("rank") == rank and str(placing.get("country") or "").strip()
    ]
    keys = {_name_key(name) for name in names}
    named = [p for p in placings if _name_key(str(p.get("name") or "")) in keys]
    found = named or placings
    if len(found) != 1:
        return None
    return str(found[0]["country"]).strip().upper()


def upgrade() -> None:
    """Upgrade schema."""
    op.add_column('medals', sa.Column('country', sa.Text(), nullable=True))

    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT m.id, m.division, m.rank, s.name, s.aliases,"
            " e.podiums, e.iwwf_ea_podiums"
            " FROM medals m"
            " JOIN sportsmen s ON s.id = m.sportsman_id"
            " JOIN events e ON e.id = m.event_id"
        )
    ).all()
    for row in rows:
        country = _placing_country(
            row.podiums or row.iwwf_ea_podiums,
            row.division,
            row.rank,
            [row.name, *(row.aliases or [])],
        )
        if country:
            bind.execute(
                sa.text("UPDATE medals SET country = :country WHERE id = :id"),
                {"country": country, "id": row.id},
            )
    op.execute(
        "UPDATE medals SET country = s.country FROM sportsmen s"
        " WHERE s.id = medals.sportsman_id AND medals.country IS NULL"
    )
    op.alter_column('medals', 'country', nullable=False)


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column('medals', 'country')
