-- Portal content (2026-12-10): the Lipa10WIFI login page's phone number,
-- announcement bar and FAQ, edited under Hotspot > Portal Content and served
-- publicly as GET /portal/content.json (db/portal_content.py). The router's
-- content-sync script fetches that every 10 minutes into
-- hotspot-new/content.json; Ops also writes the file straight to the router
-- on every save.
--
-- One row (id = true).
--   phone         NULL = the page's built-in number stays
--   announcement  '' = no bar
--   faq           [{"q": ..., "a": ...}, ...]; [] = the page's built-in FAQ
--   push_*        the last write of the file to the router: when, ok or
--                 not, and the router's answer
--
-- Seeded with the announcement the router's content.json shows today, so
-- the first 10-minute pull after deploying changes nothing on the page.
--
-- Run this once against the target database, BEFORE deploying the code that
-- reads it (until then GET /portal/content.json answers 503 and the router
-- keeps its file). Idempotent: re-running is safe and never overwrites a
-- saved row.

BEGIN;

CREATE TABLE IF NOT EXISTS portal_content (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    phone text,
    announcement text NOT NULL DEFAULT '',
    faq jsonb NOT NULL DEFAULT '[]'::jsonb,
    updated_by integer REFERENCES users(id) ON DELETE SET NULL,
    updated_at timestamp without time zone NOT NULL DEFAULT now(),
    push_at timestamp without time zone,
    push_ok boolean,
    push_detail text
);

INSERT INTO portal_content (id, announcement)
VALUES (true, '📢 Lipa10WIFI is getting a new look! Your package & expiry date will not be affected.')
ON CONFLICT (id) DO NOTHING;

COMMIT;
