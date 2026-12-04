"""Network Health's page reads in store.py, run for real against a fake
cursor (the service tests replace the whole store, so a mistake inside one
of these only showed up in production: on 2026-12-04 page_basics failed
with a 500 because store.feed, a function, hid the feed module). Run:
  venv/bin/python -m unittest tests.test_network_health_store_reads -v
"""
import unittest
from datetime import datetime, timezone
from unittest import mock

from network_health import feed, store

NOW = datetime(2026, 12, 4, 16, 0, tzinfo=timezone.utc)




def fake_db_cursor(cur):
    class Cursor:
        def __enter__(self):
            return mock.MagicMock(), cur

        def __exit__(self, *exc):
            return False
    return Cursor


class PageBasics(unittest.TestCase):
    def test_it_asks_for_the_newest_reading_of_every_known_kind(self):
        cur = mock.MagicMock()
        cur.fetchall.return_value = [("probe", NOW), ("box", None)]
        with mock.patch.object(store, "db_cursor", fake_db_cursor(cur)), \
                mock.patch.object(store, "feed", return_value={"last_post_at": NOW}) as feed_row, \
                mock.patch.object(store, "settings", return_value={}):
            row, settings, latest = store.page_basics()
        sql, params = cur.execute.call_args.args
        self.assertIn("unnest(%s::text[])", sql)
        self.assertEqual(params, (list(feed.KNOWN_KINDS),))
        self.assertEqual(latest, {"probe": NOW})          # a kind with no readings is left out
        self.assertEqual(row, {"last_post_at": NOW})
        feed_row.assert_called_once_with(cur)


if __name__ == "__main__":
    unittest.main()
