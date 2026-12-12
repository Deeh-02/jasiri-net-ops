"""Reusing database connections (db/connection.py, 2026-12-12): db_cursor()
hands a finished connection to the next caller instead of closing it. No
database: psycopg2.connect is replaced with a small fake. Run from the repo root:
  venv/bin/python -m unittest tests.test_db_pool -v
"""
import unittest
from types import SimpleNamespace
from unittest import mock

import psycopg2
import psycopg2.extensions

from db import connection

IDLE = psycopg2.extensions.TRANSACTION_STATUS_IDLE
IN_TRANSACTION = psycopg2.extensions.TRANSACTION_STATUS_INTRANS


class FakeConnection:
    """Just enough of a psycopg2 connection for db_cursor()."""

    def __init__(self, log):
        self.closed = 0
        self.autocommit = False
        self.info = SimpleNamespace(transaction_status=IDLE)
        self.rolled_back = 0
        self.log = log

    def cursor(self):
        conn = self

        class Cursor:
            def execute(self, sql, params=None):
                if getattr(conn, "dead", False):
                    raise psycopg2.OperationalError("server closed the connection unexpectedly")
                conn.log.append(sql)
                if not conn.autocommit:
                    conn.info.transaction_status = IN_TRANSACTION

            def close(self):
                pass
        return Cursor()

    def commit(self):
        self.info.transaction_status = IDLE

    def rollback(self):
        self.rolled_back += 1
        self.info.transaction_status = IDLE

    def close(self):
        self.closed = 1


class Reuse(unittest.TestCase):
    def setUp(self):
        connection.close_idle_connections()
        self.statements = []
        self.opened = []

        def connect(*args, **kwargs):
            conn = FakeConnection(self.statements)
            self.opened.append(conn)
            return conn
        mock.patch.object(connection.psycopg2, "connect", side_effect=connect).start()
        mock.patch.object(connection, "POOL_IDLE", 3).start()

    def tearDown(self):
        connection.close_idle_connections()
        mock.patch.stopall()

    def query(self, commit=True):
        with connection.db_cursor() as (conn, cur):
            cur.execute("SELECT 1")
            if commit:
                conn.commit()
            return conn

    def test_the_next_caller_gets_the_same_connection_without_reconnecting(self):
        first = self.query()
        second = self.query()
        self.assertIs(first, second)
        self.assertEqual(len(self.opened), 1)
        self.assertFalse(first.closed)

    def test_after_an_error_the_connection_is_closed_not_reused(self):
        with self.assertRaises(RuntimeError):
            with connection.db_cursor() as (conn, cur):
                broken = conn
                raise RuntimeError("query failed")
        self.assertTrue(broken.closed)
        self.assertIsNot(self.query(), broken)

    def test_work_left_uncommitted_is_rolled_back_before_anyone_reuses_it(self):
        conn = self.query(commit=False)
        self.assertEqual(conn.rolled_back, 1)
        self.assertEqual(conn.info.transaction_status, IDLE)
        self.assertIs(self.query(), conn)

    def test_a_connection_idle_too_long_is_closed_and_a_new_one_opened(self):
        old = self.query()
        with mock.patch.object(connection.time, "monotonic", return_value=connection.time.monotonic() + 10_000):
            fresh = self.query()
        self.assertTrue(old.closed)
        self.assertIsNot(fresh, old)

    def test_a_reused_connection_gets_this_threads_time_limit(self):
        self.query()                                    # opened with the 15 s limit
        with connection.time_limit(300):
            self.query()                                # reused: raised to 300 s
        self.query()                                    # reused: back to 15 s
        limits = [s for s in self.statements if s.startswith("SET statement_timeout")]
        self.assertEqual(limits, ["SET statement_timeout = 300000", "SET statement_timeout = 15000"])
        self.assertEqual(len(self.opened), 1)

    def test_an_unchanged_time_limit_is_not_set_again(self):
        self.query()
        self.query()
        self.assertFalse([s for s in self.statements if s.startswith("SET statement_timeout")])

    def test_no_more_than_the_idle_limit_are_kept(self):
        holders = []
        for _ in range(5):                              # five open at once, all returned
            ctx = connection.db_cursor()
            holders.append((ctx, ctx.__enter__()))
        for ctx, _ in reversed(holders):               # nested blocks close innermost first
            ctx.__exit__(None, None, None)
        self.assertEqual(len(connection._idle), 3)
        self.assertEqual(sum(1 for c in self.opened if c.closed), 2)

    def test_one_dropped_while_idle_is_found_and_replaced_before_use(self):
        old = self.query()
        old.dead = True                                 # the server hung up on it
        later = connection.time.monotonic() + connection.POOL_CHECK_AFTER_SECONDS + 1
        with mock.patch.object(connection.time, "monotonic", return_value=later):
            fresh = self.query()
        self.assertTrue(old.closed)
        self.assertIsNot(fresh, old)

    def test_zero_turns_reuse_off(self):
        with mock.patch.object(connection, "POOL_IDLE", 0):
            first = self.query()
            second = self.query()
        self.assertIsNot(first, second)
        self.assertTrue(first.closed and second.closed)


if __name__ == "__main__":
    unittest.main()
