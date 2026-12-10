-- Hotspot subscriber messages: their own SMS sender name (owner, 2026-12-10).
-- Customer texts go out as LIPATENWIFI (or whatever is set under SMS
-- Templates > Hotspot subscribers > Sender name); site alerts keep the
-- usual HOSTPINNACLE_SENDER_ID. NULL = the usual one.
--
--   subscriber_message_general.sender_id   the sender name to use
--   subscriber_messages.sender_id          what each message was sent as
--
-- Run this once against the target database, BEFORE deploying the code that
-- reads it:
--   psql "$DATABASE_URL" -f migrations/0052_subscriber_sender_id.sql
-- Idempotent: re-running is safe.

BEGIN;

ALTER TABLE subscriber_message_general ADD COLUMN IF NOT EXISTS sender_id text;
ALTER TABLE subscriber_messages ADD COLUMN IF NOT EXISTS sender_id text;

COMMIT;

-- ROLLBACK:
--   ALTER TABLE subscriber_messages DROP COLUMN sender_id;
--   ALTER TABLE subscriber_message_general DROP COLUMN sender_id;
