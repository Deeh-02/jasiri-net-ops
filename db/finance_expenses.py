"""Finance: expenses and the expense category list (Phase 7). Tables come from
migration 0037. The Finance domain is one router (routers/finance.py) over
several db/finance_*.py files split by concern, the same shape as Inventory.

Nothing here is ever deleted: a wrong expense is voided with a reason, and
every change is written to finance_audit_log.
"""
import re

from psycopg2 import errors
from psycopg2.extras import Json

from db.connection import db_cursor, utc_iso
from db.finance_messages import account_history_key


class FinanceNotSetUp(Exception):
    """The finance tables don't exist yet: migration 0037 hasn't been run on
    this database."""


def list_categories(include_retired=False):
    """The expense categories in the order the Performance statement shows
    them, each with the group it rolls up into."""
    try:
        with db_cursor() as (conn, cur):
            cur.execute(
                """
                SELECT id, name, grp, is_active FROM expense_categories
                WHERE is_active OR %s
                ORDER BY sort_order, name
                """,
                (include_retired,),
            )
            rows = cur.fetchall()
    except errors.UndefinedTable:
        raise FinanceNotSetUp()
    return [{"id": r[0], "name": r[1], "group": r[2], "is_active": r[3]} for r in rows]


# ---- Reading what the review screen needs ----

def existing_references(references):
    """Which of these codes are already saved (voided ones included: a voided
    expense is un-voided, not pasted again), as {code: how it was saved}:
    {"title", "category", "voided"}. The AI is shown how, so a line in the
    paste that covers a saved payment and a new one ("14 Nokia routers"
    over two receipts, one saved as "6 Nokia routers") is read right."""
    wanted = [r for r in references if r]
    if not wanted:
        return {}
    with db_cursor() as (conn, cur):
        cur.execute("""SELECT e.reference, e.description, c.name, e.voided_at IS NOT NULL
                       FROM expenses e LEFT JOIN expense_categories c ON c.id = e.category_id
                       WHERE e.reference = ANY(%s)""", (wanted,))
        return {r[0]: {"title": r[1], "category": r[2], "voided": r[3]} for r in cur.fetchall()}


def load_rules():
    """Every supplier rule, keyed by payee_key."""
    with db_cursor() as (conn, cur):
        cur.execute("SELECT payee_key, category_id, kind FROM supplier_rules")
        return {r[0]: {"category_id": r[1], "kind": r[2]} for r in cur.fetchall()}


# ---- Writing: every change also goes to finance_audit_log ----

def _jsonable(row):
    """A row as plain JSON for the audit log (dates and money as text)."""
    return {k: (str(v) if v is not None and not isinstance(v, (str, int, bool, list, dict)) else v) for k, v in row.items()}


def _audit(cur, user_id, entity, entity_id, action, before=None, after=None, reason=None):
    cur.execute(
        """
        INSERT INTO finance_audit_log (user_id, entity, entity_id, action, before, after, reason)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        """,
        (user_id, entity, str(entity_id), action,
         Json(_jsonable(before)) if before else None, Json(_jsonable(after)) if after else None, reason),
    )


_INSERT_COLUMNS = ("reference", "spent_on", "amount", "payee", "category_id", "kind", "segment",
                   "description", "method", "source_message", "ai_suggested", "tax", "items")


def save_expenses(rows, rules, user_id):
    """Inserts the rows and writes the rules, all in one transaction. A code
    that was saved by someone else since the review was read is skipped, not
    an error (the unique index decides). Returns how many were saved and
    which codes were skipped."""
    saved, skipped = 0, []
    with db_cursor() as (conn, cur):
        for row in rows:
            cur.execute(
                f"""
                INSERT INTO expenses ({", ".join(_INSERT_COLUMNS)}, created_by)
                VALUES ({", ".join(["%s"] * len(_INSERT_COLUMNS))}, %s)
                ON CONFLICT (reference) DO NOTHING
                RETURNING id
                """,
                tuple(Json(row[c]) if c == "items" and row[c] else row[c] for c in _INSERT_COLUMNS) + (user_id,),
            )
            inserted = cur.fetchone()
            if inserted is None:
                skipped.append(row["reference"])
                continue
            saved += 1
            _audit(cur, user_id, "expense", inserted[0], "create", after=row)
        for payee_key, rule in rules.items():
            cur.execute("SELECT category_id, kind FROM supplier_rules WHERE payee_key = %s", (payee_key,))
            previous = cur.fetchone()
            cur.execute(
                """
                INSERT INTO supplier_rules (payee_key, category_id, kind, created_by, updated_at)
                VALUES (%s, %s, %s, %s, now())
                ON CONFLICT (payee_key) DO UPDATE
                    SET category_id = EXCLUDED.category_id, kind = EXCLUDED.kind, updated_at = now()
                """,
                (payee_key, rule["category_id"], rule["kind"], user_id),
            )
            before = {"category_id": previous[0], "kind": previous[1]} if previous else None
            if before != rule:
                _audit(cur, user_id, "supplier_rule", payee_key, "update" if previous else "create",
                       before=before, after=rule)
        conn.commit()
    return {"saved": saved, "skipped_references": skipped}


_EXPENSE_SELECT = """
    SELECT e.id, e.reference, e.spent_on, e.amount, e.payee, e.category_id, c.name, c.grp,
           e.kind, e.segment, e.description, e.method, e.source_message, e.ai_suggested,
           e.created_at, u.name, e.voided_at, e.void_reason, e.tax, e.items
    FROM expenses e
    JOIN expense_categories c ON c.id = e.category_id
    LEFT JOIN users u ON u.id = e.created_by
"""


def _expense_dict(r):
    return {
        "id": r[0], "reference": r[1], "spent_on": r[2].isoformat(), "amount": str(r[3]),
        "payee": r[4], "category_id": r[5], "category": r[6], "group": r[7],
        "kind": r[8], "segment": r[9], "description": r[10], "method": r[11],
        "source_message": r[12], "ai_suggested": r[13], "created_at": utc_iso(r[14]),
        "created_by": r[15], "voided_at": utc_iso(r[16]), "void_reason": r[17],
        "tax": str(r[18]) if r[18] is not None else None,
        "items": r[19] or [],
    }


def list_expenses(first_day, last_day, include_voided=False):
    """Expenses spent between the two dates (both included), newest first."""
    try:
        with db_cursor() as (conn, cur):
            cur.execute(
                _EXPENSE_SELECT + """
                WHERE e.spent_on BETWEEN %s AND %s AND (e.voided_at IS NULL OR %s)
                ORDER BY e.spent_on DESC, e.id DESC
                """,
                (first_day, last_day, include_voided),
            )
            return [_expense_dict(r) for r in cur.fetchall()]
    except errors.UndefinedTable:
        raise FinanceNotSetUp()


def get_expense(expense_id):
    with db_cursor() as (conn, cur):
        cur.execute(_EXPENSE_SELECT + " WHERE e.id = %s", (expense_id,))
        row = cur.fetchone()
    return _expense_dict(row) if row else None


# What an edit may change. Amount and code never change: they were read from
# the message, and a wrong one is voided and entered again. The payee can be
# written or corrected because many messages carry no name (bank transfers).
# The day it counts on can be moved (the owner asked, 2026-11-28: a payment
# made in one month for another's work); the message keeps the real date and
# the audit log the old one. The tax inside the amount can be typed or
# corrected (migration 0047).
EDITABLE_FIELDS = ("payee", "category_id", "kind", "segment", "description", "spent_on", "tax")


def update_expense(expense_id, changes, user_id):
    """Changes the classification of one expense and logs before/after.
    Returns False if it doesn't exist or is voided."""
    fields = {k: v for k, v in changes.items() if k in EDITABLE_FIELDS}
    with db_cursor() as (conn, cur):
        cur.execute(
            f"SELECT {', '.join(EDITABLE_FIELDS)} FROM expenses WHERE id = %s AND voided_at IS NULL FOR UPDATE",
            (expense_id,),
        )
        current = cur.fetchone()
        if current is None:
            return False
        before = dict(zip(EDITABLE_FIELDS, current))
        if all(before[k] == v for k, v in fields.items()):
            return True
        assignments = ", ".join(f"{k} = %s" for k in fields)
        cur.execute(f"UPDATE expenses SET {assignments}, updated_at = now() WHERE id = %s",
                    tuple(fields.values()) + (expense_id,))
        _audit(cur, user_id, "expense", expense_id, "update",
               before={k: before[k] for k in fields}, after=fields)
        conn.commit()
    return True


def void_expense(expense_id, reason, user_id):
    """Voids one expense (it stays in the table, out of every total).
    Returns False if it doesn't exist or is already voided."""
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            UPDATE expenses SET voided_at = now(), voided_by = %s, void_reason = %s, updated_at = now()
            WHERE id = %s AND voided_at IS NULL
            RETURNING amount, reference
            """,
            (user_id, reason, expense_id),
        )
        row = cur.fetchone()
        if row is None:
            return False
        _audit(cur, user_id, "expense", expense_id, "void",
               before={"amount": row[0], "reference": row[1]}, reason=reason)
        conn.commit()
    return True


def performance_expenses(trend_from, first_day, last_day):
    """Finance > Performance, over one connection: every live (not voided)
    expense from first_day to last_day (the chosen month and the one before
    it, for the statement and its drill-down), monthly totals by kind from
    trend_from (the 12-month trend), and every category (retired included,
    so old expenses keep their line)."""
    try:
        with db_cursor() as (conn, cur):
            cur.execute(
                _EXPENSE_SELECT + """
                WHERE e.spent_on BETWEEN %s AND %s AND e.voided_at IS NULL
                ORDER BY e.spent_on, e.id
                """,
                (first_day, last_day),
            )
            rows = [_expense_dict(r) for r in cur.fetchall()]
            cur.execute(
                """
                SELECT date_trunc('month', spent_on)::date, kind, sum(amount), count(*)
                FROM expenses
                WHERE spent_on >= %s AND spent_on <= %s AND voided_at IS NULL
                GROUP BY 1, 2
                """,
                (trend_from, last_day),
            )
            monthly = cur.fetchall()
            cur.execute("SELECT id, name, grp, is_active FROM expense_categories ORDER BY sort_order, name")
            categories = [{"id": r[0], "name": r[1], "group": r[2], "is_active": r[3]} for r in cur.fetchall()]
    except errors.UndefinedTable:
        raise FinanceNotSetUp()
    return rows, monthly, categories


def recent_monthly_expenses(before_month, months=3):
    """[(month, operating total)] for up to `months` whole months before
    before_month that have any expense recorded (a month with none is "not
    entered", not "free", so it is left out rather than averaged in as 0)."""
    try:
        with db_cursor() as (conn, cur):
            cur.execute(
                """
                SELECT date_trunc('month', spent_on)::date, sum(amount)
                FROM expenses
                WHERE voided_at IS NULL AND kind = 'operating'
                  AND spent_on < %s AND spent_on >= (%s::date - make_interval(months => %s))
                GROUP BY 1 ORDER BY 1
                """,
                (before_month, before_month, months),
            )
            return cur.fetchall()
    except errors.UndefinedTable:
        raise FinanceNotSetUp()


# The payee as a supplier rule key (db/finance_messages.py, payee_key), in SQL:
# upper case, single spaces, no trailing dots.
_PAYEE_KEY_SQL = "upper(btrim(rtrim(regexp_replace(btrim(e.payee), '\\s+', ' ', 'g'), '.')))"


def masked_account_pattern(masked):
    """A PostgreSQL regex finding a masked number in saved messages, however
    many stars the bank used: '+254**8687' -> matches '+254*****8687' too.
    None if it isn't a masked number."""
    found = re.fullmatch(r"(.*?)\*+(\d{3,})", masked or "")
    if not found or not found[1]:
        return None
    return f"(^|[^0-9]){re.escape(found[1])}\\*+{found[2]}([^0-9]|$)"


def ai_context(payee_keys, masked_accounts=(), example_count=150):
    """What the AI suggestions learn from, over one connection: the owner's
    own past choices.
      history   {payee_key: [{category, kind, payments, total, descriptions, known_as}]}
                how each payee in this paste was categorised before, the
                category used most first. A bank transfer has no name, so it
                is found by the masked number it went to, in the saved
                messages, under account_history_key(number); known_as is
                who the owner said those payments went to;
      examples  the latest live expenses (payee, category, kind, description,
                amount), newest first, so the AI follows the owner's habits.
    Voided expenses are left out of both."""
    history, examples = {}, []
    with db_cursor() as (conn, cur):
        wanted = [k for k in payee_keys if k]
        if wanted:
            cur.execute(
                f"""
                SELECT {_PAYEE_KEY_SQL}, c.name, e.kind, count(*), sum(e.amount),
                       (array_agg(e.description ORDER BY e.spent_on DESC)
                            FILTER (WHERE e.description IS NOT NULL))[1:3]
                FROM expenses e JOIN expense_categories c ON c.id = e.category_id
                WHERE e.voided_at IS NULL AND {_PAYEE_KEY_SQL} = ANY(%s)
                GROUP BY 1, 2, 3
                ORDER BY 1, 4 DESC
                """,
                (wanted,),
            )
            for key, category, kind, payments, total, descriptions in cur.fetchall():
                history.setdefault(key, []).append({"category": category, "kind": kind, "payments": payments,
                                                    "total": total, "descriptions": descriptions or [], "known_as": []})
        for masked in masked_accounts:
            pattern = masked_account_pattern(masked)
            if pattern is None:
                continue
            cur.execute(
                """
                SELECT c.name, e.kind, count(*), sum(e.amount),
                       (array_agg(e.description ORDER BY e.spent_on DESC)
                            FILTER (WHERE e.description IS NOT NULL))[1:3],
                       array_remove(array_agg(DISTINCT e.payee), NULL)
                FROM expenses e JOIN expense_categories c ON c.id = e.category_id
                WHERE e.voided_at IS NULL AND e.source_message ~ %s
                GROUP BY 1, 2
                ORDER BY 3 DESC
                """,
                (pattern,),
            )
            for category, kind, payments, total, descriptions, known_as in cur.fetchall():
                history.setdefault(account_history_key(masked), []).append(
                    {"category": category, "kind": kind, "payments": payments, "total": total,
                     "descriptions": descriptions or [], "known_as": known_as or []})
        cur.execute(
            """
            SELECT e.payee, c.name, e.kind, e.description, e.amount
            FROM expenses e JOIN expense_categories c ON c.id = e.category_id
            WHERE e.voided_at IS NULL
            ORDER BY e.spent_on DESC, e.id DESC
            LIMIT %s
            """,
            (example_count,),
        )
        examples = [{"payee": r[0], "category": r[1], "kind": r[2], "description": r[3], "amount": r[4]}
                    for r in cur.fetchall()]
    return history, examples
