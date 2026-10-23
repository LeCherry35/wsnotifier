"""neutral rider country

IWF (and AIN) mark a neutral athlete, not a nationality: the 2026 Worlds
entered its Russian riders as IWF. The code is right on a medal and wrong on
a rider, where it kept those riders from matching their RUS rows. A rider
stored as IWF takes the one other country their medals carry (Solovev Andrei
#690, RUS at the CWSA Worlds), else none.

A rider whose repaired identity is already stored is left alone (the index is
NULLS NOT DISTINCT); dedupe folds the pair.

The downgrade does nothing: which riders were IWF is not kept, and their
medals still say so.

Revision ID: d9e4a7c2f610
Revises: a8d4f2c6e913
Create Date: 2026-10-23 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = 'd9e4a7c2f610'
down_revision: Union[str, Sequence[str], None] = 'a8d4f2c6e913'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_NEUTRAL = "('IWF', 'AIN')"


def upgrade() -> None:
    """Upgrade schema."""
    op.execute(
        f"""
        WITH target AS (
            SELECT s.id,
                   (SELECT CASE WHEN count(DISTINCT m.country) = 1
                                THEN min(m.country) END
                      FROM medals m
                     WHERE m.sportsman_id = s.id
                       AND m.country IS NOT NULL
                       AND upper(btrim(m.country)) NOT IN {_NEUTRAL}) AS country
              FROM sportsmen s
             WHERE upper(btrim(s.country)) IN {_NEUTRAL}
        )
        UPDATE sportsmen s
           SET country = t.country, updated_at = now()
          FROM target t
         WHERE s.id = t.id
           AND NOT EXISTS (
               SELECT 1 FROM sportsmen o
                WHERE o.id <> s.id
                  AND lower(btrim(o.name)) = lower(btrim(s.name))
                  AND o.country IS NOT DISTINCT FROM t.country
                  AND o.birth_year IS NOT DISTINCT FROM s.birth_year
           )
        """
    )


def downgrade() -> None:
    """Downgrade schema. Nothing to undo."""
