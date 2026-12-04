"""The PPPoE recharge upload reads its file and writes to the database in a
worker thread, so a slow import can't stop the rest of the app (see
tests/test_async_routes.py for the other async routes). No database. Run:
  venv/bin/python -m unittest tests.test_finance_async_import -v
"""
import asyncio
import io
import time
import unittest
from unittest import mock

from fastapi import HTTPException, UploadFile
from starlette.datastructures import Headers

from routers import finance as api

SLOW = 0.4


def upload(content):
    return UploadFile(file=io.BytesIO(content), filename="recharges.csv",
                      headers=Headers({"content-type": "text/csv"}))


class PppoeImport(unittest.TestCase):
    def setUp(self):
        mock.patch.object(api.pppoe_recharge_logic, "parse_recharge_file",
                          return_value={"rows": [{"amount": 1}], "unreadable": 0}).start()

        def slow_import(*args):
            time.sleep(SLOW)
            return {"added": 1}
        self.import_recharges = mock.patch.object(api.finance_pppoe, "import_recharges",
                                                  side_effect=slow_import).start()

    def tearDown(self):
        mock.patch.stopall()

    def test_a_slow_import_does_not_stop_the_app(self):
        async def scenario():
            task = asyncio.create_task(api.import_pppoe_recharges(commit=True, file=upload(b"x"),
                                                                  current_user={"id": 7}))
            started = time.monotonic()
            await asyncio.sleep(0.05)
            waited = time.monotonic() - started
            return await task, waited
        result, waited = asyncio.run(scenario())
        self.assertEqual(result, {"added": 1, "unreadable": 0})
        self.assertLess(waited, SLOW / 2)
        self.assertEqual(self.import_recharges.call_args.args[2:], (7, True))

    def test_an_oversized_file_is_refused(self):
        big = b"x" * (api.MAX_UPLOAD_BYTES + 1)
        with self.assertRaises(HTTPException) as caught:
            asyncio.run(api.import_pppoe_recharges(commit=False, file=upload(big), current_user={"id": 7}))
        self.assertEqual(caught.exception.status_code, 400)
        self.import_recharges.assert_not_called()


if __name__ == "__main__":
    unittest.main()
