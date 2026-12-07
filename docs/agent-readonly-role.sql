-- Agent mode (db/agent.py): the read-only Postgres role behind query_data.
--
-- RUN BY HAND, by the owner, in the Supabase SQL editor (and once on the local
-- dev Postgres if you want the SQL tools locally). This is an infra change, so
-- per claude.md it needs the owner's go-ahead before it is run.
--
-- What it does: creates a login that can only SELECT, column by column, from
-- the app's tables in `public`. Columns that look personal or secret (phone
-- numbers, SMS recipients, addresses, IPs, emails, passwords, hashes, tokens,
-- raw provider replies) are never granted. The same pattern is in
-- db/agent.py (SENSITIVE_COLUMN): keep the two in step.
--
-- What could go wrong:
--   * Supabase auth.* / storage.* are untouched; only `public` is granted.
--   * Many app tables have Row Level Security on (the migrations enable it so
--     Supabase's public API can't read them). Without a policy the agent sees
--     those tables as EMPTY and answers "0". Step 2b adds a read-only policy for
--     this role only; anon/authenticated and the app itself are unaffected.
--   * New tables are NOT readable until you re-run step 2. That is on purpose:
--     a new table's columns get checked by the pattern before the agent sees them.
--   * Every agent query also takes one of the app's DB_MAX_CONNECTIONS slots
--     (db/connection.py), so it can't push the Supabase pool past its limit.
--
-- Then set, on Render and in your local .env (never in a committed file):
--   AGENT_DATABASE_URL=postgresql://jasiri_agent_ro.<project-ref>:<password>@<pooler-host>:5432/postgres?sslmode=require
-- Copy <project-ref> and <pooler-host> from your existing DATABASE_URL; the
-- only change is the user name and the password. (Supabase's pooler expects
-- the user as role.project-ref; check this against your current DATABASE_URL.)
-- Local dev: postgresql://jasiri_agent_ro:<password>@localhost:5432/battery_tracker

-- 1. The role. Replace the password with a long random one (e.g. `openssl rand -base64 32`).
CREATE ROLE jasiri_agent_ro LOGIN PASSWORD 'REPLACE_WITH_A_LONG_RANDOM_PASSWORD' NOINHERIT;
ALTER ROLE jasiri_agent_ro SET default_transaction_read_only = on;
ALTER ROLE jasiri_agent_ro SET statement_timeout = '8s';
ALTER ROLE jasiri_agent_ro CONNECTION LIMIT 3;
GRANT USAGE ON SCHEMA public TO jasiri_agent_ro;

-- 2. Column-level SELECT on every public table, minus personal/secret columns
--    and two tables that hold settings or raw router payloads. Safe to re-run.
DO $grant$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT c.table_name, string_agg(quote_ident(c.column_name), ', ') AS cols
        FROM information_schema.columns c
        JOIN information_schema.tables t
          ON t.table_schema = c.table_schema AND t.table_name = c.table_name
        WHERE c.table_schema = 'public'
          AND t.table_type IN ('BASE TABLE', 'VIEW')
          AND c.table_name NOT IN ('nh_settings', 'ingest_quarantine')
          AND c.table_name !~* '(secret|token|credential|password|api_?key)'
          AND c.column_name !~* '(^|_)(phone|msisdn|recipient|email|address|password|passwd|secret|token|hash|salt|credential|otp|pin|apikey|api_key)($|_)|(^|_)ip($|_)|ip_address|provider_response|contact_name|national_id|id_number|user_agent'
        GROUP BY c.table_name
    LOOP
        EXECUTE format('GRANT SELECT (%s) ON public.%I TO jasiri_agent_ro', r.cols, r.table_name);
    END LOOP;
END
$grant$;

-- 2b. Let the role see the rows of tables with Row Level Security on.
--     SELECT only, for jasiri_agent_ro only. Column limits from step 2 still
--     apply. Safe to re-run; re-run after migrations that add RLS tables.
DO $policy$
DECLARE
    r record;
BEGIN
    FOR r IN SELECT relname FROM pg_class
             WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND relrowsecurity
               AND relname NOT IN ('nh_settings', 'ingest_quarantine')
    LOOP
        EXECUTE format('DROP POLICY IF EXISTS agent_ro_read ON public.%I', r.relname);
        EXECUTE format('CREATE POLICY agent_ro_read ON public.%I FOR SELECT TO jasiri_agent_ro USING (true)', r.relname);
    END LOOP;
END
$policy$;

-- 3. Check what it can read. Nothing personal should be in this list.
SELECT table_name, string_agg(column_name, ', ' ORDER BY column_name) AS readable_columns
FROM information_schema.column_privileges
WHERE grantee = 'jasiri_agent_ro' AND privilege_type = 'SELECT'
GROUP BY table_name ORDER BY table_name;

-- 4. Tables with Row Level Security on and NO read policy for the agent
--    (it would see these as empty). Should return no rows after step 2b.
SELECT c.relname FROM pg_class c
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind = 'r' AND c.relrowsecurity
  AND NOT EXISTS (SELECT 1 FROM pg_policies p
                  WHERE p.schemaname = 'public' AND p.tablename = c.relname
                    AND p.policyname = 'agent_ro_read');

-- To undo everything:
--   (drop the policies first: for each table, DROP POLICY agent_ro_read ON public.<table>;)
--   REVOKE ALL ON ALL TABLES IN SCHEMA public FROM jasiri_agent_ro;
--   REVOKE USAGE ON SCHEMA public FROM jasiri_agent_ro;
--   DROP ROLE jasiri_agent_ro;
-- and remove AGENT_DATABASE_URL: the SQL tools disappear from Ask at once.
