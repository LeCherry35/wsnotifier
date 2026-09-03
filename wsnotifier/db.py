"""Engine, session factory, and the run-wide advisory lock."""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from wsnotifier.config import Config

#: Arbitrary constant, stable forever. Any two runs against the same database
#: contend on this one key.
LOCK_KEY = 0x77534E4F  # 'wsNO'

#: The livestream check gets its own key. It must not overlap itself - the two
#: runs would fight over the same handoff files - but it reads only, so making
#: it contend with the research run would block it for no gain.
LIVE_LOCK_KEY = 0x77534C56  # 'wsLV'

#: And the resource pipeline gets a third. It writes, so two of them must not
#: overlap - but it writes to a different table than the research run does, and
#: queueing an hour-long platform survey behind the Friday agent (or the other
#: way round) buys nothing.
RESOURCE_LOCK_KEY = 0x77535243  # 'wsRC'


def make_engine(cfg: Config) -> Engine:
    return create_engine(cfg.database_url, pool_pre_ping=True, future=True)


def make_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(bind=engine, expire_on_commit=False, future=True)


#: How often a waiting caller re-offers for the lock. Short enough that a holder
#: releasing it is noticed promptly, long enough that a five-minute wait is sixty
#: queries and not sixty thousand.
LOCK_POLL_SECONDS = 5.0


@contextmanager
def advisory_lock(
    engine: Engine, key: int = LOCK_KEY, *, wait: float = 0.0
) -> Iterator[bool]:
    """Hold a session-level advisory lock for the duration of the block.

    Yields False without blocking when another run already holds it, so a slow
    run overlapping the next cron tick exits instead of double-inserting. The
    lock lives on its own AUTOCOMMIT connection, independent of the ingest
    transaction.

    `wait` seconds keeps re-offering before giving up, and exists for the one
    caller that cannot simply skip its turn: the daily sweep runs once, and a
    sweep that stands down for a ladder tick loses the whole day (`cmd_live`).
    Waiting is not the same as queueing behind an equal - what the caller does
    once it holds the lock is the caller's decision, and the sweep checks
    whether the day has already been swept rather than assuming it has not.

    Polled with `pg_try_advisory_lock` rather than blocking in
    `pg_advisory_lock`, so the wait is bounded by this process and not by a
    server-side timeout that would also have to be configured.
    """
    conn = engine.connect().execution_options(isolation_level="AUTOCOMMIT")
    acquired = False
    try:
        deadline = time.monotonic() + max(wait, 0.0)
        while True:
            acquired = bool(
                conn.execute(
                    text("SELECT pg_try_advisory_lock(:key)"), {"key": key}
                ).scalar()
            )
            if acquired or time.monotonic() >= deadline:
                break
            time.sleep(min(LOCK_POLL_SECONDS, max(deadline - time.monotonic(), 0.0)))
        yield acquired
    finally:
        if acquired:
            conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": key})
        conn.close()
