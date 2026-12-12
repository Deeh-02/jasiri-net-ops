import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone, timedelta
import psycopg2

DATABASE_URL = os.environ.get("DATABASE_URL")
log = logging.getLogger(__name__)

# ---- Limits (2026-12-04 outage) ----
# Supabase's session pool holds 15 connections. The app may use at most
# MAX_CONNECTIONS of them at once, which leaves room for the dashboard, the
# SQL editor and scripts, and means at most that many of the 40 worker
# threads can be stuck on the database: the rest keep serving pages and files.
MAX_CONNECTIONS = int(os.environ.get("DB_MAX_CONNECTIONS") or 10)
# A request that can't get a connection this soon gets DatabaseBusy (a 503,
# see main.py) instead of hanging.
SLOT_WAIT_SECONDS = 10
SLOW_SLOT_WAIT_SECONDS = 2           # waits longer than this are logged
CONNECT_TIMEOUT_SECONDS = 10
# Postgres cancels any query running longer than this (QueryCanceled, also a
# 503), so one slow query frees its connection instead of holding it for
# minutes. Jobs known to take longer raise their own limit with time_limit().
# A long script run by hand can set DB_STATEMENT_TIMEOUT_SECONDS=1800.
STATEMENT_TIMEOUT_SECONDS = int(os.environ.get("DB_STATEMENT_TIMEOUT_SECONDS") or 15)

_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
_local = threading.local()           # per thread: .held (slots in use), .limit (seconds)

# ---- Reusing connections (2026-12-12) ----
# Opening a connection to Supabase costs several round trips (TCP, TLS, login)
# before the first query runs: from Nairobi that is most of a second, and a
# page that runs ten queries paid it ten times. db_cursor() now hands a
# finished connection back to a small shelf instead of closing it, and the
# next db_cursor() on any thread takes it from there.
#   DB_POOL_IDLE      how many idle connections to keep (default 3). They
#                     count against Supabase's 15 like any other connection,
#                     so this stays well under MAX_CONNECTIONS. 0 turns reuse
#                     off: every db_cursor() connects and closes as before.
#   DB_POOL_MAX_IDLE_SECONDS  an idle connection older than this is closed
#                     instead of reused (default 120).
# A connection is only put back after a clean exit with no transaction left
# open; after any error it is closed, exactly as before.
# What reuse can't fix: if the database drops a connection in the seconds
# between two uses (a Supabase restart, say), the next query on it fails
# once, like any database hiccup today; that connection is then closed and
# the following request gets a fresh one.
POOL_IDLE = max(0, int(os.environ.get("DB_POOL_IDLE") or 3))
POOL_MAX_IDLE_SECONDS = int(os.environ.get("DB_POOL_MAX_IDLE_SECONDS") or 120)
# One that has sat longer than this gets a quick SELECT 1 before it's handed
# out. Not on every reuse: queries for one page arrive within moments of each
# other, and checking each would cost a round trip of its own.
POOL_CHECK_AFTER_SECONDS = 10
_idle = []                           # (connection, time it was put back), newest last
_limit_set = {}                      # id(connection) -> the statement_timeout (ms) it has now
_idle_lock = threading.Lock()


class DatabaseBusy(Exception):
    """Every connection the app may use is taken, and none came free in time."""


@contextmanager
def time_limit(seconds):
    """Connections opened in this block, on this thread, let a query run up
    to `seconds` instead of STATEMENT_TIMEOUT_SECONDS. For background jobs
    and imports measured to need it (retention deletes, the Network Health
    batch insert, the SmartOLT save). Nested blocks keep the larger limit."""
    previous = getattr(_local, "limit", None)
    _local.limit = max(seconds, previous or 0)
    try:
        yield
    finally:
        _local.limit = previous


def current_time_limit():
    return getattr(_local, "limit", None) or STATEMENT_TIMEOUT_SECONDS


@contextmanager
def _connection_slot():
    """One of the MAX_CONNECTIONS slots for this thread. A db_cursor opened
    inside another on the same thread reuses the outer one's slot: waiting
    for a second slot while holding the first could wait on itself."""
    held = getattr(_local, "held", 0)
    if held:
        _local.held = held + 1
        try:
            yield
        finally:
            _local.held -= 1
        return
    started = time.monotonic()
    if not _slots.acquire(timeout=SLOT_WAIT_SECONDS):
        log.warning("database busy: all %s connections in use for %ss; request refused",
                    MAX_CONNECTIONS, SLOT_WAIT_SECONDS)
        raise DatabaseBusy()
    waited = time.monotonic() - started
    if waited > SLOW_SLOT_WAIT_SECONDS:
        log.warning("database slow: waited %.1fs for a free connection", waited)
    _local.held = 1
    try:
        yield
    finally:
        _local.held = 0
        _slots.release()

# East Africa Time has no DST, so a fixed UTC+3 offset is exact and doesn't
# depend on the IANA tz database being installed on whatever OS this runs
# on (a minimal container image may not have one) — unlike
# zoneinfo.ZoneInfo("Africa/Nairobi"), this always works.
EAT = timezone(timedelta(hours=3))

def get_connection():
    if DATABASE_URL:
        # Production (Render) — connects to Supabase using the env variable
        conn = psycopg2.connect(DATABASE_URL, sslmode="require", connect_timeout=CONNECT_TIMEOUT_SECONDS)
    else:
        # Local dev fallback — your existing local Postgres setup
        conn = psycopg2.connect(
            dbname="battery_tracker",
            user="postgres",
            password="battery123",
            host="localhost",
            port="5432",
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
        )
    # All `timestamp without time zone` columns are written/read as UTC wall-clock,
    # regardless of the underlying server's own OS/default timezone — otherwise a
    # naive datetime coming back from a local dev Postgres (which may default to
    # system local time) means something different than the same column in
    # production. Pinning the session here makes every `now()` and every value
    # read back an unambiguous UTC instant, which utc_iso() below then labels
    # explicitly when it goes out over JSON.
    #
    # Outside a transaction (autocommit for these two lines), so they hold
    # for the whole connection: SET inside a transaction is undone by a
    # rollback, and the next query would run without the time limit.
    limit_ms = int(current_time_limit() * 1000)
    conn.autocommit = True
    cur = conn.cursor()
    cur.execute(f"SET TIME ZONE 'UTC'; SET statement_timeout = {limit_ms}")
    cur.close()
    conn.autocommit = False
    _limit_set[id(conn)] = limit_ms   # so a reused connection only re-sets it when it differs
    return conn

@contextmanager
def db_cursor():
    """Yields (conn, cur) and guarantees both are closed on the way out —
    including when the query raises. The old pattern (get_connection() +
    manual cur.close()/conn.close() at the end of each function) skipped
    cleanup on any exception, leaking the connection until the process
    happened to exit. Under real concurrent load against Supabase's
    session-mode pooler (hard-capped at 15 connections), that leak was
    enough to exhaust the pool and take down every DB-touching endpoint,
    including login, with psycopg2.OperationalError: EMAXCONNSESSION.

    Holds one of the app's MAX_CONNECTIONS slots while open (DatabaseBusy if
    none comes free within SLOT_WAIT_SECONDS)."""
    with _connection_slot():
        conn = _take_connection()
        cur = conn.cursor()
        clean_exit = False
        try:
            yield conn, cur
            clean_exit = True
        finally:
            cur.close()
            if clean_exit:
                _give_back(conn)
            else:
                _close_quietly(conn)


def _close_quietly(conn):
    _limit_set.pop(id(conn), None)
    try:
        conn.close()
    except Exception:
        pass


def _take_connection():
    """A connection for db_cursor(): a recent idle one if there is one, with
    its time limit set to what this thread needs now, else a new one."""
    now = time.monotonic()
    while True:
        with _idle_lock:
            if not _idle:
                break
            conn, put_back_at = _idle.pop()
        idle_for = now - put_back_at
        if conn.closed or idle_for > POOL_MAX_IDLE_SECONDS:
            _close_quietly(conn)
            continue
        try:
            if idle_for > POOL_CHECK_AFTER_SECONDS:
                _check_alive(conn)
            _set_time_limit(conn)
            return conn
        except psycopg2.Error:
            # Dropped while it sat idle: throw it away and try the next one.
            log.info("database: an idle connection had gone away; opening another")
            _close_quietly(conn)
    return get_connection()


def _check_alive(conn):
    """One tiny query, so a connection the server dropped while it sat idle
    is found here (and replaced) instead of failing the caller's first query."""
    conn.autocommit = True
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1")
    finally:
        cur.close()
        conn.autocommit = False


def _set_time_limit(conn):
    """Make a reused connection's statement_timeout match this thread's limit
    (a long job may have raised it on the connection's last use)."""
    limit_ms = int(current_time_limit() * 1000)
    if _limit_set.get(id(conn)) == limit_ms:
        return
    conn.autocommit = True
    cur = conn.cursor()
    try:
        cur.execute(f"SET statement_timeout = {limit_ms}")
    finally:
        cur.close()
        conn.autocommit = False
    _limit_set[id(conn)] = limit_ms


def _give_back(conn):
    """Keep a finished connection for the next db_cursor(), or close it.
    Anything the caller left uncommitted is rolled back, which is what
    closing it used to do."""
    if POOL_IDLE == 0 or conn.closed:
        _close_quietly(conn)
        return
    try:
        if conn.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
            conn.rollback()
    except Exception:
        _close_quietly(conn)
        return
    with _idle_lock:
        if len(_idle) < POOL_IDLE:
            _idle.append((conn, time.monotonic()))
            return
    _close_quietly(conn)


def close_idle_connections():
    """Close every idle connection (for tests, and safe to call any time)."""
    with _idle_lock:
        idle = [conn for conn, _ in _idle]
        _idle.clear()
    for conn in idle:
        _close_quietly(conn)

def utc_iso(dt):
    """Serializes a naive (UTC, per the session TIME ZONE set above) datetime
    to an explicit UTC ISO 8601 string. Plain `.isoformat()` on a naive
    datetime omits the offset entirely, which makes browsers parse it as
    local time instead of UTC — the "Z" suffix here is what lets the
    frontend convert it to EAT (or anything else) correctly."""
    return dt.isoformat() + "Z" if dt else None

def now_eat():
    """Current time as an EAT-aware datetime — for any business logic (like
    Check Sites' 8am-8pm active window) that needs to reason about the
    actual wall-clock hour in Nairobi, not whatever timezone the server
    process happens to be running in."""
    return datetime.now(timezone.utc).astimezone(EAT)

def to_eat(dt):
    """Converts one of this app's naive UTC datetimes (see get_connection's
    SET TIME ZONE above) to an EAT-aware one."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc).astimezone(EAT)
