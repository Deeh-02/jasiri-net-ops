-- Hotspot subscriber messages (owner's call 2026-12-07): automatic SMS to
-- hotspot customers, set up under Alerts > SMS Templates > Hotspot
-- subscribers and logged under Reports > SMS Status > Hotspot subscribers.
-- Sent by db/subscriber_messages.py on the Hotspot heartbeat's minute clock.
--
-- Three messages, each off until someone switches it on:
--   activated  a pass was bought: which pass and until when
--   ending     the pass is nearly used up (at a set % of its length)
--   ended      the pass ran out and was not renewed (some minutes after)
--
-- The phone number is the front of the hotspot username
-- (254716855331-1:FA): nothing new is collected.
--
-- subscriber_message_settings: one row per message, made on first save; no
-- row = off, with the default wording.
--   body       NULL = the default wording in code
--   options    {"frequency": "every"|"first"} for activated,
--              {"percent": 90} for ending, {"after_minutes": 30} for ended
--   packages   which hotspot profiles it goes to; NULL = every paid one
--   enabled_at when it was last switched on: purchases from before then never
--              get an "activated" message, so switching on sends no backlog
--
-- subscriber_message_general: the one shared setting, the overnight hours
-- when reminders (ending, ended) hold off. A purchase message still goes,
-- since the person just paid.
--
-- subscriber_messages: every message sent, failed or skipped, and tests.
-- The unique index is what makes a message go once per purchase: a run
-- claims the row before it sends, so two runs can't both send it.
--
-- idx_revenue_events_expiry / _first_seen: the minute check asks "which
-- passes end soon / were bought just now"; without these it would read the
-- whole revenue_events table every minute.
--
-- Run this once against the target database, BEFORE deploying the code that
-- reads it:
--   psql "$DATABASE_URL" -f migrations/0051_hotspot_subscriber_messages.sql
-- Idempotent: re-running is safe.

BEGIN;

CREATE TABLE IF NOT EXISTS subscriber_message_settings (
    kind text PRIMARY KEY CHECK (kind IN ('activated', 'ending', 'ended')),
    enabled boolean NOT NULL DEFAULT false,
    enabled_at timestamp without time zone,
    body text,
    options jsonb NOT NULL DEFAULT '{}'::jsonb,
    packages text[],
    updated_by integer REFERENCES users(id) ON DELETE SET NULL,
    updated_at timestamp without time zone NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS subscriber_message_general (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    quiet_enabled boolean NOT NULL DEFAULT true,
    quiet_start time NOT NULL DEFAULT '21:00',
    quiet_end time NOT NULL DEFAULT '07:00',
    updated_by integer REFERENCES users(id) ON DELETE SET NULL,
    updated_at timestamp without time zone NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS subscriber_messages (
    id bigserial PRIMARY KEY,
    kind text NOT NULL,
    revenue_event_id integer REFERENCES revenue_events(id) ON DELETE SET NULL,
    hotspot_username text,
    phone text,
    profile_name text,
    monitored_site_id integer REFERENCES monitored_sites(id) ON DELETE SET NULL,
    body text NOT NULL,
    -- sending / sent / failed / skipped_quiet_hours / skipped_no_phone / test_sent / test_failed
    status text NOT NULL,
    provider_response jsonb,
    sent_by integer REFERENCES users(id) ON DELETE SET NULL,   -- tests only
    created_at timestamp without time zone NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_subscriber_messages_once
    ON subscriber_messages(kind, revenue_event_id) WHERE revenue_event_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_subscriber_messages_time
    ON subscriber_messages(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_subscriber_messages_phone
    ON subscriber_messages(phone, kind);

CREATE INDEX IF NOT EXISTS idx_revenue_events_expiry
    ON revenue_events(expiry_seen);
CREATE INDEX IF NOT EXISTS idx_revenue_events_first_seen
    ON revenue_events(first_seen_at);

COMMIT;
