-- The role the ops service connects as (wsnotifier/ops.py, docs/ops.md).
--
-- ops is the one service that takes a request and changes the database: the
-- chat bot's stream review buttons. This file is the boundary that holds if
-- that process is compromised outright: Postgres enforces a GRANT whatever the
-- process does. So it gets exactly what its operations need and nothing else -
-- and NO default privileges, unlike wsn_ro: a table added by a later migration
-- stays out of reach until an operation that needs it adds its own GRANT here.
--
-- Not an Alembic migration, for the reasons readonly-role.sql gives: roles are
-- cluster state. Idempotent; re-run it after adding an operation. As `wsn`:
--
--   docker compose exec -T db psql -U wsn -d wsnotifier \
--     -v pw="$WSN_OPS_DB_PASSWORD" -f - < docker/ops-role.sql

\set ON_ERROR_STOP on

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'wsn_ops') THEN
    CREATE ROLE wsn_ops LOGIN;
  END IF;
END
$$;

-- Separate from the CREATE so that re-running this rotates the password.
ALTER ROLE wsn_ops WITH PASSWORD :'pw';

-- Start from nothing on every run, so a GRANT removed below is really gone.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM wsn_ops;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM wsn_ops;
REVOKE ALL ON SCHEMA public FROM wsn_ops;

GRANT CONNECT ON DATABASE wsnotifier TO wsn_ops;
GRANT USAGE ON SCHEMA public TO wsn_ops;

-- Stream review (stream_review.py): read the pending links with their event,
-- and set the two review columns. Not url, not title, not a delete.
GRANT SELECT ON events, event_streams TO wsn_ops;
GRANT UPDATE (review_state, reviewed_at) ON event_streams TO wsn_ops;

\echo 'wsn_ops provisioned: SELECT events, event_streams; UPDATE event_streams(review_state, reviewed_at).'
