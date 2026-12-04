"""The database limits added after the 2026-12-04 outage (db/connection.py):
at most MAX_CONNECTIONS connections at once, a 15 s limit on every query
unless a known long job raises it, and a plain 503 when either is hit. No
database: psycopg2.connect is faked. Run from the repo root:
  venv/bin/python -m unittest tests.test_db_limits -v
"""
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import psycopg2
import psycopg2.errors

import main
from db import connection, monitoring_retention, smartolt
from network_health import store


def fake_connect():
    """A psycopg2.connect stand-in that records each SQL statement and
    whether it ran with autocommit on."""
    statements = []

    def connect(*args, **kwargs):
        conn = mock.MagicMock()
        conn.autocommit = False

        def execute(sql, params=None):
            statements.append((sql, conn.autocommit))
        conn.cursor.return_value.execute.side_effect = execute
        connect.kwargs = kwargs
        return conn
    return connect, statements


class TimeLimit(unittest.TestCase):
    def setUp(self):
        self.connect, self.statements = fake_connect()
        mock.patch.object(connection.psycopg2, "connect", side_effect=self.connect).start()

    def tearDown(self):
        mock.patch.stopall()

    def test_every_connection_gets_the_15_second_limit_outside_a_transaction(self):
        connection.get_connection()
        sql, autocommit = self.statements[0]
        self.assertIn("SET statement_timeout = 15000", sql)
        self.assertIn("SET TIME ZONE 'UTC'", sql)
        # In autocommit, so a later rollback can't undo it.
        self.assertTrue(autocommit)

    def test_a_long_job_raises_it_and_nested_blocks_keep_the_larger(self):
        with connection.time_limit(300):
            with connection.time_limit(60):
                self.assertEqual(connection.current_time_limit(), 300)
                connection.get_connection()
        self.assertIn("SET statement_timeout = 300000", self.statements[0][0])
        self.assertEqual(connection.current_time_limit(), 15)

    def test_the_limit_belongs_to_the_thread_that_set_it(self):
        seen = []
        with connection.time_limit(300):
            other = threading.Thread(target=lambda: seen.append(connection.current_time_limit()))
            other.start()
            other.join()
        self.assertEqual(seen, [15])

    def test_connecting_gives_up_after_10_seconds(self):
        with mock.patch.object(connection, "DATABASE_URL", "postgresql://example.invalid/db"):
            connection.get_connection()
        self.assertEqual(self.connect.kwargs["connect_timeout"], 10)


class ConnectionCap(unittest.TestCase):
    def setUp(self):
        mock.patch.object(connection, "_slots", threading.BoundedSemaphore(2)).start()
        mock.patch.object(connection, "SLOT_WAIT_SECONDS", 0.1).start()
        mock.patch.object(connection, "get_connection", side_effect=lambda: mock.MagicMock()).start()

    def tearDown(self):
        mock.patch.stopall()

    def hold(self, release):
        """Opens a db_cursor on another thread and keeps it until `release`."""
        opened = threading.Event()

        def run():
            with connection.db_cursor():
                opened.set()
                release.wait(5)
        thread = threading.Thread(target=run)
        thread.start()
        opened.wait(5)
        return thread

    def test_past_the_cap_a_request_gets_database_busy_instead_of_hanging(self):
        release = threading.Event()
        holders = [self.hold(release), self.hold(release)]
        started = time.monotonic()
        with self.assertRaises(connection.DatabaseBusy), connection.db_cursor():
            pass
        self.assertLess(time.monotonic() - started, 1)
        release.set()
        for thread in holders:
            thread.join()
        with connection.db_cursor():         # free again once they're done
            pass

    def test_a_cursor_opened_inside_another_uses_the_same_slot(self):
        with mock.patch.object(connection, "_slots", threading.BoundedSemaphore(1)):
            with connection.db_cursor(), connection.db_cursor():
                pass

    def test_the_slot_is_given_back_when_the_query_fails(self):
        for _ in range(3):
            with self.assertRaises(RuntimeError), connection.db_cursor():
                raise RuntimeError("query failed")
        with connection.db_cursor(), connection.db_cursor():
            pass


class Answers(unittest.TestCase):
    REQUEST = SimpleNamespace(method="GET", url=SimpleNamespace(path="/monitoring/billing-history"))

    def test_busy_is_a_503_with_a_sentence(self):
        response = main.database_busy(self.REQUEST, connection.DatabaseBusy())
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"busy", response.body)

    def test_a_query_stopped_by_the_limit_is_a_503(self):
        response = main.database_unavailable(self.REQUEST, psycopg2.errors.QueryCanceled())
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"took too long", response.body)

    def test_an_unreachable_database_is_a_503(self):
        response = main.database_unavailable(self.REQUEST, psycopg2.OperationalError("timeout expired"))
        self.assertEqual(response.status_code, 503)
        self.assertIn(b"can't be reached", response.body)


class LongJobs(unittest.TestCase):
    def tearDown(self):
        mock.patch.stopall()

    def test_retention_runs_with_300_seconds(self):
        seen = []
        mock.patch.object(monitoring_retention, "roll_up_and_trim",
                          side_effect=lambda: seen.append(connection.current_time_limit()) or {}).start()
        mock.patch.object(monitoring_retention, "_last_run", 0).start()
        monitoring_retention.run_if_due()
        self.assertEqual(seen, [300])

    def test_the_smartolt_save_runs_with_120_seconds(self):
        seen = []
        mock.patch.object(smartolt, "poll_once",
                          side_effect=lambda kind: seen.append(connection.current_time_limit()) or 60).start()
        smartolt._run("status")
        self.assertEqual(seen, [120])

    def test_network_health_sets_its_own_limit_per_transaction(self):
        cur = mock.MagicMock()
        conn = mock.MagicMock()

        class Cursor:
            def __enter__(self):
                return conn, cur

            def __exit__(self, *exc):
                return False
        with mock.patch.object(store, "db_cursor", Cursor):
            with store.transaction(time_limit_seconds=60):
                pass
            cur.execute.assert_called_once_with("SET LOCAL statement_timeout = %s", (60000,))
            cur.execute.reset_mock()
            with store.transaction():
                pass
            cur.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
