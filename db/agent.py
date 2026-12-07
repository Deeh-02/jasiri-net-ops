"""Agent mode for the Ask assistant: three general tools, so it can work out
what's going on without a new tool for every question.

  get_situation  "What's going on?" in one call. Runs the existing lookups
                 this person may use (network, sites, fibre, expired-but-
                 connected, outages, alerts, stock, revenue for admins) and
                 returns what needs attention. Uses run_tool(), so every
                 permission, trim and audit line of db/assistant_tools.py
                 still applies.
  describe_data  Admin only. The tables and columns the agent may read.
  query_data     Admin only. ONE read-only SELECT the model writes itself, for
                 questions no dedicated tool covers.

The dedicated tools stay first choice: they carry the business meaning (hotspot
revenue only, records start date, Nairobi time). query_data is the fallback,
and the prompt tells the model so.

SAFETY OF query_data. Four layers, the first one being what actually protects
the data; the rest catch mistakes:
  1. It connects as its own Postgres role (AGENT_DATABASE_URL), created by
     docs/agent-readonly-role.sql: SELECT only, column by column, with phone
     numbers, recipients, addresses, IPs, passwords, tokens and raw provider
     replies never granted. Not set = describe_data and query_data are not
     offered at all.
  2. Before the first query it checks that role: a superuser, a table owner
     or a role that can read ppp_customers.phone is refused, so pointing
     AGENT_DATABASE_URL at the app's own login fails safe.
  3. Every query runs in a READ ONLY transaction with a short statement
     timeout and is rolled back, inside one of the app's connection slots
     (db/connection.py), so it can't take the Supabase pool down.
  4. The text is checked first (one SELECT/WITH statement, no comments, no
     writing keywords, no pg_* functions) and wrapped in a LIMIT. Result
     columns whose names look personal are dropped again on the way out.

Settings (environment):
  AGENT_DATABASE_URL           the read-only role's connection string; unset = no SQL tools
  AGENT_SQL_TIMEOUT_SECONDS    per query, default 8
  AGENT_SQL_MAX_ROWS           rows returned to the model, default 50
"""
import json
import logging
import os
import re
import threading
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal

import psycopg2
from psycopg2 import errors as pg_errors

from contextlib import nullcontext

from db import connection as _connection

# Taken from db/connection.py when it has them. Older branches (main before the
# network-health work) don't, and this module must still import there.
EAT = getattr(_connection, "EAT", timezone(timedelta(hours=3), "EAT"))
CONNECT_TIMEOUT_SECONDS = getattr(_connection, "CONNECT_TIMEOUT_SECONDS", 10)
_connection_slot = getattr(_connection, "_connection_slot", nullcontext)
now_eat = getattr(_connection, "now_eat", lambda: datetime.now(EAT))

log = logging.getLogger(__name__)

MAX_RESULT_CHARS = 19000          # assistant_tools refuses anything over 20000
MAX_SQL_CHARS = 4000
SQL_TOOLS = ("describe_data", "query_data")

# Column names that are never sent to the model, whatever the role allows.
# The same pattern is used by docs/agent-readonly-role.sql to decide what to
# grant, so the two agree.
SENSITIVE_COLUMN = re.compile(
    r"(^|_)(phone|msisdn|recipient|email|address|password|passwd|secret|token|hash|salt|"
    r"credential|otp|pin|apikey|api_key)($|_)|(^|_)ip($|_)|ip_address|provider_response|"
    r"contact_name|national_id|id_number|user_agent", re.I)


class SqlRejected(ValueError):
    """The query text was refused before reaching the database. The message
    goes back to the model so it can fix the query."""


def sql_configured():
    return bool(os.environ.get("AGENT_DATABASE_URL"))


def available(name):
    """Tools that need setup are only offered once it's done."""
    return sql_configured() if name in SQL_TOOLS else True


def _setting(name, default, low, high):
    try:
        return min(high, max(low, int(os.environ.get(name, default))))
    except ValueError:
        return default


# ---- Checking the query text ----

_STRING = re.compile(r"'(?:[^']|'')*'")
_QUOTED_NAME = re.compile(r'"(?:[^"]|"")*"')
_FORBIDDEN = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|grant|revoke|truncate|copy|call|do|execute|"
    r"prepare|listen|notify|lock|vacuum|refresh|into|set|reset|begin|commit|rollback|savepoint)\b|"
    r"\bpg_\w+|\bdblink\w*|\blo_\w+|\bset_config\b|\bcurrent_setting\b", re.I)


def check_sql(sql):
    """Returns the query, trimmed, or raises SqlRejected with a reason the
    model can act on."""
    if not isinstance(sql, str) or not sql.strip():
        raise SqlRejected("sql must be one SELECT statement")
    sql = sql.strip().rstrip(";").strip()
    if len(sql) > MAX_SQL_CHARS:
        raise SqlRejected(f"the query is longer than {MAX_SQL_CHARS} characters; make it simpler")
    if "--" in sql or "/*" in sql:
        raise SqlRejected("remove comments from the query")
    if "$" in sql:
        raise SqlRejected("dollar quoting and $ parameters aren't allowed; write values inline")
    bare = _QUOTED_NAME.sub('""', _STRING.sub("''", sql))
    if ";" in bare:
        raise SqlRejected("send one statement only")
    if not re.match(r"(select|with)\b", bare, re.I):
        raise SqlRejected("only SELECT (or WITH ... SELECT) queries are allowed")
    found = _FORBIDDEN.search(bare)
    if found:
        raise SqlRejected(f"'{found.group(0)}' isn't allowed: this tool only reads; "
                          "use describe_data to see the tables")
    return sql


# ---- The agent's own connection ----

_role_checked = threading.Event()

ROLE_CHECK = """
SELECT r.rolsuper
    OR EXISTS (SELECT 1 FROM pg_tables WHERE schemaname = 'public' AND tableowner = current_user)
    OR CASE WHEN NOT EXISTS (SELECT 1 FROM pg_attribute
                             WHERE attrelid = to_regclass('public.ppp_customers')
                               AND attname = 'phone' AND NOT attisdropped) THEN false
            ELSE has_column_privilege('public.ppp_customers', 'phone', 'SELECT') END
FROM pg_roles r WHERE r.rolname = current_user
"""


class AgentRoleUnsafe(Exception):
    """AGENT_DATABASE_URL logs in as a role that can see too much."""


def _connect():
    conn = psycopg2.connect(os.environ["AGENT_DATABASE_URL"], connect_timeout=CONNECT_TIMEOUT_SECONDS)
    conn.set_session(readonly=True, autocommit=False)
    return conn


def _read(query, params=None):
    """Runs one read on the agent role; returns (column names, rows). Always
    rolled back. Holds one of the app's connection slots while it runs."""
    timeout_ms = _setting("AGENT_SQL_TIMEOUT_SECONDS", 8, 1, 30) * 1000
    with _connection_slot():
        conn = _connect()
        try:
            cur = conn.cursor()
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (timeout_ms,))
            cur.execute("SET LOCAL TIME ZONE 'UTC'")
            if not _role_checked.is_set():
                cur.execute(ROLE_CHECK)
                row = cur.fetchone()
                if row is None or row[0]:
                    log.error("agent: AGENT_DATABASE_URL is not the restricted read-only role; SQL tools refused")
                    raise AgentRoleUnsafe()
                _role_checked.set()
            cur.execute(query, params)
            names = [d[0] for d in cur.description or []]
            return names, cur.fetchall()
        finally:
            conn.rollback()
            conn.close()


def _plain(value):
    """A database value as something JSON-safe and readable. Times become
    Nairobi time, because the model was seen quoting raw UTC before."""
    if isinstance(value, datetime):
        aware = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return aware.astimezone(EAT).strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, (time, timedelta)):
        return str(value)
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (bytes, memoryview)):
        return "(binary)"
    if isinstance(value, (dict, list)):
        return json.loads(json.dumps(value, default=str))
    return value


def _sql_failure(error):
    """A database error the model can learn from, without leaking more than
    the first line of Postgres's message."""
    if isinstance(error, pg_errors.QueryCanceled):
        return SqlRejected("the query took too long; filter by date or add a LIMIT")
    if isinstance(error, pg_errors.InsufficientPrivilege):
        return SqlRejected("that table or column isn't available to the assistant (it may hold personal "
                           "details). Name the columns you need instead of SELECT *; describe_data lists them")
    first = (getattr(error, "pgerror", None) or str(error) or "query failed").strip().splitlines()[0]
    return SqlRejected(re.sub(r"^ERROR:\s*", "", first)[:300])


def _run_sql(query, params=None):
    if not sql_configured():
        raise SqlRejected("the database tool isn't set up")
    try:
        return _read(query, params)
    except AgentRoleUnsafe:
        raise SqlRejected("the database tool isn't set up safely, so it is switched off; tell the owner")
    except psycopg2.Error as e:
        raise _sql_failure(e)


# ---- The tools ----

def describe_data(args):
    """Tables and columns the agent role can read. With `table`: that table's
    columns and types."""
    from db.assistant_tools import ToolArgumentError, _no_extra_keys, _optional_text
    _no_extra_keys(args, {"table"})
    table = _optional_text(args, "table", 63)
    try:
        if table:
            names, rows = _run_sql(
                """SELECT c.column_name, c.data_type, col_description(format('public.%%I', c.table_name)::regclass,
                          c.ordinal_position)
                   FROM information_schema.columns c
                   WHERE c.table_schema = 'public' AND c.table_name = %s ORDER BY c.ordinal_position""", (table,))
            cols = [{"column": n, "type": t, **({"note": d} if d else {})}
                    for n, t, d in rows if not SENSITIVE_COLUMN.search(n)]
            if not cols:
                return {"error": f"no readable table called {table}; call describe_data with no table to list them"}
            return {"table": table, "columns": cols,
                    "note": "timestamps are stored in UTC; query_data shows them in Nairobi time"}
        names, rows = _run_sql(
            """SELECT c.table_name, string_agg(c.column_name, ', ' ORDER BY c.ordinal_position),
                      max(GREATEST(pc.reltuples, 0))::bigint,
                      obj_description(format('public.%I', c.table_name)::regclass, 'pg_class'),
                      bool_or(pc.relrowsecurity AND NOT EXISTS (
                          SELECT 1 FROM pg_policies p
                          WHERE p.schemaname = 'public' AND p.tablename = c.table_name
                            AND p.cmd IN ('SELECT', 'ALL')
                            AND (current_user = ANY (p.roles) OR 'public' = ANY (p.roles))))
               FROM information_schema.columns c
               LEFT JOIN pg_class pc ON pc.relname = c.table_name
                    AND pc.relnamespace = 'public'::regnamespace
               WHERE c.table_schema = 'public'
               GROUP BY c.table_name ORDER BY c.table_name""")
    except SqlRejected as e:
        raise ToolArgumentError(str(e))
    tables = [{"table": t, "columns": ", ".join(c for c in (cols or "").split(", ") if not SENSITIVE_COLUMN.search(c)),
               "approx_rows": n, **({"note": d} if d else {}), **({"rows_hidden": True} if hidden else {})}
              for t, cols, n, d, hidden in rows]
    result = {"tables": tables, "note": "approx_rows is Postgres's estimate. Pass a table name for column types."}
    if any(t.get("rows_hidden") for t in tables):
        result["note"] += (" rows_hidden: row security hides that table's rows from the assistant, so a query "
                           "on it returns nothing. Say you can't see that data; never report it as 0.")
    if len(json.dumps(result)) > MAX_RESULT_CHARS:
        result = {"tables": [t["table"] + (" (rows hidden)" if t.get("rows_hidden") else "") for t in tables],
                  "note": "too many to show columns; call describe_data with a table name for its columns"}
    return result


def query_data(args):
    """One read-only SELECT, at most AGENT_SQL_MAX_ROWS rows back."""
    from db.assistant_tools import ToolArgumentError, _no_extra_keys
    _no_extra_keys(args, {"sql", "purpose"})
    max_rows = _setting("AGENT_SQL_MAX_ROWS", 50, 1, 200)
    try:
        sql = check_sql(args.get("sql"))
        names, rows = _run_sql(f"SELECT * FROM ({sql}) AS agent_q LIMIT {max_rows + 1}")
    except SqlRejected as e:
        raise ToolArgumentError(str(e))
    keep = [i for i, n in enumerate(names) if not SENSITIVE_COLUMN.search(n or "")]
    hidden = [names[i] for i in range(len(names)) if i not in keep]
    truncated = len(rows) > max_rows
    out = [[_plain(r[i]) for i in keep] for r in rows[:max_rows]]
    result = {"columns": [names[i] for i in keep], "rows": out, "row_count": len(out), "more_rows": truncated}
    if hidden:
        result["hidden_columns"] = hidden
    result["note"] = ("raw database values: times in Nairobi time, money as stored (KES). Check what a "
                      "column means before treating it as revenue or a total.")
    while len(json.dumps(result, default=str)) > MAX_RESULT_CHARS and result["rows"]:
        result["rows"] = result["rows"][: len(result["rows"]) // 2]
        result["row_count"], result["more_rows"] = len(result["rows"]), True
    if truncated or result["more_rows"]:
        result["note"] += " Not every row is shown: aggregate (COUNT/SUM/GROUP BY) instead of listing."
    return result


# What get_situation looks at, in order: (section, tool, arguments, how to cut it down).
SITUATION = (
    ("network", "get_network_status", {}, None),
    ("sites_not_online", "get_site_status", {}, "sites_not_online"),
    ("fibre_los", "get_onus", {"status": "LOS"}, None),
    ("fibre_power_fail", "get_onus", {"status": "Power fail"}, None),
    ("expired_but_connected", "get_pppoe_clients", {"status": "expired"}, None),
    ("recent_network_outages", "get_network_events", {"limit": 5}, None),
    ("alerts_last_24h", "get_alert_log", {"days": 1}, None),
    ("stock_below_reorder", "get_stock", {"below_reorder_only": True}, None),
    ("revenue", "get_revenue_summary", {}, None),
)


def _sites_not_online(data):
    if isinstance(data, dict) and isinstance(data.get("sites"), list):
        data = dict(data, sites=[s for s in data["sites"] if str(s.get("state", "")).lower() != "online"])
    return data


def _shrink(data, limit):
    """Cuts the longest list in a result until it fits `limit` characters,
    saying how many were left out."""
    while isinstance(data, dict) and len(json.dumps(data, default=str)) > limit:
        lists = [(k, v) for k, v in data.items() if isinstance(v, list) and v]
        if not lists:
            return {"error": "too much to show here; ask about this on its own"}
        key, longest = max(lists, key=lambda kv: len(json.dumps(kv[1], default=str)))
        keep = len(longest) // 2
        data = dict(data, **{key: longest[:keep]})
        data[f"{key}_not_shown"] = data.get(f"{key}_not_shown", 0) + len(longest) - keep
    return data


def get_situation(args):
    """Everything this person may see that needs attention right now."""
    from db import assistant_tools
    assistant_tools._no_extra_keys(args, ())
    user = assistant_tools._viewer.get()
    parts = [p for p in SITUATION if assistant_tools.allowed(user, p[1])]
    if not parts:
        return {"error": "nothing to show for this account"}
    budget = (MAX_RESULT_CHARS - 600) // len(parts)
    sections, failed = {}, []
    for section, tool, tool_args, cut in parts:
        raw = assistant_tools.run_tool(tool, json.dumps(tool_args), user)
        try:
            data = json.loads(raw)
        except ValueError:
            data = {"error": "lookup failed"}
        if isinstance(data, dict) and "error" in data:
            failed.append(section)
            continue
        if cut == "sites_not_online":
            data = _sites_not_online(data)
        sections[section] = _shrink(data, budget)
    return {"as_of": now_eat().strftime("%a %d %b %Y %H:%M") + " Nairobi time", "sections": sections,
            **({"could_not_check": failed} if failed else {}),
            "note": "Lead with what needs action (anything down, on LOS, expired but connected, failed alerts, "
                    "stock below reorder), then say briefly what is fine. Revenue, if present, is hotspot "
                    "sales only."}


def _schema(name, description, properties=None, required=()):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties or {}, "required": list(required),
                       "additionalProperties": False}}}


SCHEMAS = {
    "get_situation": _schema(
        "get_situation",
        "One call for 'what's going on', 'anything I should know', 'any problems', 'give me a status update', "
        "'morning brief': the network and internet links, sites not online, fibre ONUs on LOS or power fail, "
        "PPPoE clients expired but still connected, recent outages, alerts sent in the last 24 hours, stock "
        "below reorder level and (admins) today's hotspot revenue. Use it first for broad questions, then a "
        "dedicated tool for detail."),
    "describe_data": _schema(
        "describe_data",
        "The database tables the assistant may read, with their columns and rough row counts; with `table`, "
        "that table's columns and types. Call it before query_data whenever you aren't sure of a table or "
        "column name.",
        {"table": {"type": "string", "description": "one table name, for its columns and types"}}),
    "query_data": _schema(
        "query_data",
        "Run ONE read-only SQL SELECT (PostgreSQL) on the business database, for questions no other tool "
        "answers: counts, lists, history, joins across areas. Prefer the dedicated tools when one fits, "
        "because they apply the business rules. Check names with describe_data first. Aggregate (COUNT, SUM, "
        "GROUP BY) rather than listing many rows. Name the columns: SELECT * fails on tables with hidden "
        "columns. Timestamps are stored in UTC: for Nairobi days use "
        "(col AT TIME ZONE 'UTC' AT TIME ZONE 'Africa/Nairobi')::date. Personal details such as phone "
        "numbers are not available.",
        {"sql": {"type": "string", "description": "one SELECT or WITH ... SELECT statement, no semicolons"},
         "purpose": {"type": "string", "description": "in a few words, what this query is meant to find"}},
        required=("sql",)),
}
