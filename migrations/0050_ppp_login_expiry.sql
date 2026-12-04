-- Hotspot Logins: an expiry date on a CCR2004 PPPoE login (owner's call
-- 2026-12-04). RouterOS's /ppp secret has no expiry of its own, so Ops keeps
-- it here and, once the date passes, switches the login off on the router and
-- disconnects it (db/ppp_logins.expire_due, on the Hotspot heartbeat's
-- minute clock). Setting a later date renews it: Ops switches it back on.
--
--   expires_at   UTC, like every timestamp here
--   expired_at   when Ops switched it off for expiring; NULL until then
--
-- One row per login that has an expiry; no row = never expires. The row
-- follows a rename and goes with a delete. Holds no password.
--
-- Run this once against the target database, BEFORE deploying the code that
-- reads it:
--   psql "$DATABASE_URL" -f migrations/0050_ppp_login_expiry.sql
-- Idempotent: re-running is safe.

BEGIN;

CREATE TABLE IF NOT EXISTS ppp_login_expiry (
    router text NOT NULL,
    login text NOT NULL,
    expires_at timestamp without time zone NOT NULL,
    expired_at timestamp without time zone,
    set_by integer REFERENCES users(id) ON DELETE SET NULL,
    set_at timestamp without time zone NOT NULL DEFAULT now(),
    PRIMARY KEY (router, login)
);

COMMIT;
