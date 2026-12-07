-- Local-only provisioning. On the hosted project these grants were applied out
-- of band, so the committed migrations assume `blindspot_be` already exists and
-- already holds table privileges. A fresh local cluster has neither, and the
-- migrations alone leave the role with policies but no privileges — policies
-- filter rows, they do not grant access.
--
-- The role itself is cluster-level and is created once outside this file
-- (`CREATE ROLE blindspot_be LOGIN PASSWORD 'blindspot_be_local'`); `db reset`
-- recreates the database, so only the grants belong here.

GRANT USAGE ON SCHEMA public TO blindspot_be;
-- REFERENCES is required, not optional: blindspot tables carry composite
-- foreign keys to public.projects, and creating those FKs fails with
-- `permission denied for table projects` without it.
GRANT SELECT, INSERT, UPDATE, DELETE, REFERENCES ON ALL TABLES IN SCHEMA public TO blindspot_be;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO blindspot_be;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE, REFERENCES ON TABLES TO blindspot_be;

-- Alembic owns everything INSIDE `blindspot` but does not create the schema
-- itself — on hosted that was Supabase-level provisioning, so `alembic upgrade
-- head` on a fresh database fails with `schema "blindspot" does not exist`.
-- Created unowned rather than `AUTHORIZATION blindspot_be`: the local stack's
-- `postgres` role is not a superuser and is not a member of blindspot_be, so
-- assigning ownership fails with `must be able to SET ROLE "blindspot_be"`.
-- Granting ALL on the schema is equivalent for our purposes — Alembic still
-- creates and owns every table inside it.
CREATE SCHEMA IF NOT EXISTS blindspot;
GRANT ALL ON SCHEMA blindspot TO blindspot_be;
GRANT CREATE ON DATABASE postgres TO blindspot_be;

-- public.scans defaults requested_by to auth.uid(); audit_logs references
-- auth.users. Reading those needs USAGE on the auth schema.
GRANT USAGE ON SCHEMA auth TO blindspot_be;
GRANT SELECT ON auth.users TO blindspot_be;

-- The terminal execution callback inserts a completion notification as
-- blindspot_be (app/services/callbacks.py:109). `public.notifications` carries
-- no INSERT policy for ANY role in the committed migrations, so on a fresh
-- local cluster that insert fails with `new row violates row-level security
-- policy for table "notifications"` — a 500 on the LAST callback of every run.
-- The run therefore stays `running` forever in the UI even though the engine
-- finished, and because the outbox delivers strictly in sequence, the stuck
-- event also blocks cost_finalization, requirement_outcome and every evidence
-- callback queued behind it.
CREATE POLICY blindspot_be_notification_insert
    ON public.notifications FOR INSERT TO blindspot_be
    WITH CHECK (true);

-- Deliberately NOT granted: BYPASSRLS. The migrations' policies are what should
-- govern row visibility for this role, exactly as on hosted. `blindspot_be` does
-- not own the public tables, so RLS still applies to it here — that parity is
-- the whole point of running locally.
