-- The role the MCP server connects as. SELECT on the six tables, and nothing
-- else anywhere.
--
-- This is the layer that still holds if the MCP container is compromised
-- outright. The other two - only read tools are registered, and the connection
-- carries default_transaction_read_only=on - are application code, and this
-- endpoint faces the internet. A GRANT is enforced by Postgres whatever the
-- process does.
--
-- Deliberately NOT an Alembic migration. Roles are cluster state, not schema
-- state: docker/entrypoint.sh runs `alembic upgrade head` on every container
-- start and tests/conftest.py builds a database of its own, and neither should
-- be creating cluster roles. A downgrade that dropped the role the running
-- service authenticates as would be worse still.
--
-- Idempotent, so re-running it after a schema change is the correct way to
-- repair privileges. Run it as the owning role (`wsn`):
--
--   docker compose exec -T db psql -U wsn -d wsnotifier \
--     -v pw="$WSN_MCP_DB_PASSWORD" -f - < docker/readonly-role.sql

\set ON_ERROR_STOP on

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'wsn_ro') THEN
    CREATE ROLE wsn_ro LOGIN;
  END IF;
END
$$;

-- Separate from the CREATE so that re-running this rotates the password rather
-- than silently keeping the old one.
ALTER ROLE wsn_ro WITH PASSWORD :'pw';

-- No inherited rights, no temp tables, no function creation. Postgres grants
-- CREATE and USAGE on `public` to PUBLIC on older clusters, so this revoke is
-- doing real work, not just being tidy.
REVOKE ALL ON SCHEMA public FROM PUBLIC;
REVOKE ALL ON SCHEMA public FROM wsn_ro;
REVOKE ALL ON DATABASE wsnotifier FROM PUBLIC;

GRANT CONNECT ON DATABASE wsnotifier TO wsn_ro;
GRANT USAGE ON SCHEMA public TO wsn_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO wsn_ro;

-- The line that is easiest to forget and slowest to notice missing: without it
-- the next migration adds a table wsn_ro cannot read, and the first sign is a
-- tool call failing in production months from now.
ALTER DEFAULT PRIVILEGES FOR ROLE wsn IN SCHEMA public
  GRANT SELECT ON TABLES TO wsn_ro;

-- Sequences are not granted at all. The server never inserts, so it never needs
-- nextval, and currval on a sequence it cannot advance tells it nothing.

\echo 'wsn_ro provisioned: SELECT on public, no write anywhere.'
