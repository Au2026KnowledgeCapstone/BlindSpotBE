-- Cluster-level roles, applied by `supabase db reset` BEFORE migrations.
--
-- `blindspot_be` is the server-side role BE connects as. On the hosted project
-- it was provisioned out of band, so the committed migrations assume it exists
-- and fail on a fresh cluster with `role "blindspot_be" does not exist`.
-- Creating it here is what makes the migration set self-contained locally.
--
-- Local-only credential. The hosted role's password lives in the secret
-- manager and must never appear in this file.
CREATE ROLE blindspot_be LOGIN PASSWORD 'blindspot_be_local';

-- aiservice connects to its OWN database (`aiservice`) on this same cluster,
-- deliberately isolated from the product data rather than sharing a schema the
-- way the hosted project does. Roles are cluster-level, so `db reset` wipes
-- this one too and it has to be recreated here; the separate database itself
-- survives a reset, because reset only recreates `postgres`.
-- Password must match aiservice/.env.
CREATE ROLE aiservice LOGIN PASSWORD 'aiservice';
