-- =====================================================================
-- R10: least-privilege application role "osteoai_app".
--
-- Run as the database owner / superuser, connected to the OsteoAI
-- database. Repeat-safe. Creates no tables and changes no data.
-- The password is set separately (psql \password), never in this file.
--
-- Grants match exactly the SQL the backend issues (app/db/*.py):
--   assessments       SELECT, INSERT             (save + count)
--   users             SELECT, INSERT, UPDATE(password_hash)
--   user_assessments  SELECT, INSERT, DELETE     (own history)
--   lookup_cache      SELECT, INSERT, UPDATE, DELETE (upsert + purge)
--   schema_migrations none (migrations keep running as the owner)
-- No DDL, no TRUNCATE, no superuser/createdb/createrole/replication.
-- =====================================================================

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'osteoai_app') THEN
        CREATE ROLE osteoai_app LOGIN;
    END IF;
END
$$;

ALTER ROLE osteoai_app
    LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS NOINHERIT
    CONNECTION LIMIT 20;

DO $$
BEGIN
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO osteoai_app', current_database());
END
$$;

GRANT USAGE ON SCHEMA public TO osteoai_app;
REVOKE CREATE ON SCHEMA public FROM osteoai_app;

-- Start from nothing, then grant only what the code uses.
REVOKE ALL ON ALL TABLES IN SCHEMA public FROM osteoai_app;
REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM osteoai_app;

GRANT SELECT, INSERT                  ON assessments      TO osteoai_app;
GRANT SELECT, INSERT                  ON users            TO osteoai_app;
GRANT UPDATE (password_hash)          ON users            TO osteoai_app;
GRANT SELECT, INSERT, DELETE          ON user_assessments TO osteoai_app;
GRANT SELECT, INSERT, UPDATE, DELETE  ON lookup_cache     TO osteoai_app;
