-- Hotspot Sites > PPPoE logins: who changed which /ppp secret on the CCR2004,
-- when and how. Approved by the owner on 2026-12-04 (leaving FreeISPRadius;
-- Ops manages the router's local PPPoE logins through its REST API).
--
-- The logins themselves, passwords included, live only on the router: Ops
-- reads them live and never stores them. This table holds no password,
-- ever: `details` has things like the old and new profile or name.
--
--   action: created / password / profile / renamed / enabled / disabled /
--           disconnected / viewed_password
--
-- Run this once against the target database, BEFORE deploying the code that
-- writes it:
--   psql "$DATABASE_URL" -f migrations/0049_ppp_login_changes.sql
-- Idempotent: re-running is safe.

BEGIN;

CREATE TABLE IF NOT EXISTS ppp_login_changes (
    id serial PRIMARY KEY,
    at timestamp without time zone NOT NULL DEFAULT now(),
    user_id integer REFERENCES users(id) ON DELETE SET NULL,
    router text NOT NULL,
    login text NOT NULL,
    action text NOT NULL,
    details jsonb NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_ppp_login_changes_login ON ppp_login_changes (router, login, at DESC);

COMMIT;
