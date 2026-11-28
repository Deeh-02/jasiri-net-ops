-- Phase 7 (Finance > Expenses): the tax inside an expense.
-- Approved by the owner on 2026-11-28. One new column; nothing else altered.
--
--   - expenses.tax: how much of `amount` was VAT or other tax, as the owner's
--     old system's TAX column recorded. `amount` stays the full sum that left
--     the account (6,728 for a 5,800 invoice + 928 VAT); tax is part of it,
--     never added to it. NULL means none recorded. Read from invoice lines
--     pasted under a payment message ("16.00% Tax KSh928.00"), or typed in
--     the edit box.
--
-- Not backfilled: of the 425 rows imported from the old system's CSV only
-- one carried a tax (5 Aug, "Circuit Breaker 32amps for A.C"), equal to its
-- whole amount, so most likely a typing slip. It stays empty.
--
-- Run this once against the target database, BEFORE deploying the code that
-- reads it (the code running before it ignores the column):
--   psql "$DATABASE_URL" -f migrations/0047_finance_expense_tax.sql
-- Idempotent: re-running is safe.

BEGIN;

ALTER TABLE expenses ADD COLUMN IF NOT EXISTS tax numeric(12,2);

-- Tax is part of the amount paid: never negative, never more than the amount.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'expenses_tax_within_amount') THEN
        ALTER TABLE expenses ADD CONSTRAINT expenses_tax_within_amount
            CHECK (tax IS NULL OR (tax >= 0 AND tax <= amount));
    END IF;
END $$;

COMMIT;

-- ROLLBACK (every tax figure is lost):
--   ALTER TABLE expenses DROP COLUMN IF EXISTS tax;
