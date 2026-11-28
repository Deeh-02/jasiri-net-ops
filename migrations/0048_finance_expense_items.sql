-- Phase 7 (Finance > Expenses): what an expense bought, item by item.
-- Approved by the owner on 2026-11-29. One new column; nothing else altered.
--
--   - expenses.items: the items listed in the paste with a payment, e.g.
--     "Adapter boxes 2 boxes@350x2=700 ... Cat6 6 rolls@5300x6=31,800", as
--     a JSON array of {"name", "quantity", "unit_price", "total"}: name and
--     quantity as written, money as text ("350.00"), any of them null when
--     the paste doesn't say. The AI reads the items; every quantity and price
--     must be written in the payment's text and is read by the app
--     (finance_ai.check_items), as amounts are. NULL for an expense with no
--     items listed (most of them). `amount` is still what left the account;
--     the items may not add up to it (a discount, delivery) and the edit box
--     says by how much.
--
-- Backfilled by hand after running it: expense 443 (BYCACJBCWBU57, the Cat6
-- order), from the lines saved in its source_message; audited.
--
-- Run this once against the target database, BEFORE deploying the code that
-- reads it (the code running before it ignores the column):
--   psql "$DATABASE_URL" -f migrations/0048_finance_expense_items.sql
-- Idempotent: re-running is safe.

BEGIN;

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS items jsonb;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'expenses_items_is_a_list') THEN
        ALTER TABLE expenses ADD CONSTRAINT expenses_items_is_a_list
            CHECK (items IS NULL OR jsonb_typeof(items) = 'array');
    END IF;
END $$;

COMMIT;

-- ROLLBACK (every item list is lost; source_message still has the lines):
--   ALTER TABLE expenses DROP COLUMN IF EXISTS items;
