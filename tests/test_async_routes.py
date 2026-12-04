"""The async routes that write to the database (Hotspot heartbeat, CCR2116
heartbeat, customer import) do that work in a worker thread, so a slow
database can't stop the rest of the app (the 2026-12-04 outage: one 90 s
query in the heartbeat froze every page). Plus the locks that keep heartbeats
from overlapping now that they can. No database: the data layer is faked,
with time.sleep standing in for a slow query. Run from the repo root:
  venv/bin/python -m unittest tests.test_async_routes -v
"""
import asyncio
import io
import json
import threading
import time
import unittest
from unittest import mock

from fastapi import BackgroundTasks, HTTPException, UploadFile
from starlette.datastructures import Headers
from starlette.requests import Request

from routers import customers as customers_api
from routers import monitoring as monitoring_api
from routers import network as network_api
from tests.test_network import ROUTER, TOKEN, live, request as network_request

SLOW = 0.4          # seconds a faked query takes
TICK = 0.05         # how soon the event loop must be free again

SNAPSHOT = {"seq": 1, "router_ts": "2026-12-04 12:00:00", "gmt_offset": "10800",
            "sites": [{"vlan_id": 10, "sessions": 3}], "pppoe": []}


def slow(result):
    def call(*args, **kwargs):
        time.sleep(SLOW)
        return result
    return call


def loop_stays_free(coroutine):
    """Runs `coroutine` and, alongside it, a short sleep. Returns (result,
    seconds the short sleep took). If the coroutine blocks the event loop,
    the short sleep can't finish until the slow call does."""
    async def scenario():
        task = asyncio.create_task(coroutine)
        started = time.monotonic()
        await asyncio.sleep(TICK)
        waited = time.monotonic() - started
        return await task, waited
    return asyncio.run(scenario())


def monitoring_request(body):
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    scope = {"type": "http", "method": "POST", "path": "/monitoring/ingest", "query_string": b"",
             "headers": [(b"content-type", b"application/json")]}

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}
    return Request(scope, receive)


class HotspotHeartbeat(unittest.TestCase):
    def setUp(self):
        self.ingest = mock.patch.object(monitoring_api.db, "ingest_snapshot", side_effect=slow("stored")).start()
        self.quarantine = mock.patch.object(monitoring_api.db, "quarantine").start()

    def tearDown(self):
        mock.patch.stopall()

    def post(self, body):
        return monitoring_api.ingest(monitoring_request(body), BackgroundTasks())

    def test_a_slow_database_does_not_stop_the_app(self):
        counts, waited = loop_stays_free(self.post(SNAPSHOT))
        self.assertEqual(counts, {"stored": 1, "duplicates": 0, "quarantined": 0})
        self.assertLess(waited, SLOW / 2)

    def test_bad_json_is_still_quarantined_and_answered_200(self):
        counts = asyncio.run(self.post(b"{not json"))
        self.assertEqual(counts["quarantined"], 1)
        self.quarantine.assert_called_once()

    def test_two_snapshots_are_stored_one_at_a_time(self):
        running, most = [0], [0]
        guard = threading.Lock()

        def store(*args):
            with guard:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.1)
            with guard:
                running[0] -= 1
            return "stored"
        self.ingest.side_effect = store

        async def both():
            return await asyncio.gather(self.post(SNAPSHOT), self.post({**SNAPSHOT, "seq": 2}))
        results = asyncio.run(both())
        self.assertEqual([r["stored"] for r in results], [1, 1])
        self.assertEqual(most[0], 1)

    def test_a_snapshot_behind_a_stuck_one_gives_up_with_503(self):
        monitoring_api._ingest_lock.acquire()
        try:
            with mock.patch.object(monitoring_api, "INGEST_WAIT_SECONDS", 0.1), \
                    self.assertRaises(HTTPException) as caught:
                asyncio.run(self.post(SNAPSHOT))
        finally:
            monitoring_api._ingest_lock.release()
        self.assertEqual(caught.exception.status_code, 503)
        self.ingest.assert_not_called()


class RouterHeartbeat(unittest.TestCase):
    def setUp(self):
        mock.patch.dict("os.environ", {"NETWORK_INGEST_TOKEN_CCR2116": TOKEN}).start()
        mock.patch.object(network_api.db, "get_router", return_value=dict(ROUTER)).start()
        self.record_live = mock.patch.object(network_api.db, "record_live",
                                             side_effect=slow({"gateway": "alive"})).start()
        self.record_part = mock.patch.object(network_api.db, "record_session_part",
                                             return_value={"complete": False}).start()
        mock.patch.object(network_api, "network_health_tick").start()
        mock.patch.object(network_api.smartolt, "poll_if_due").start()
        mock.patch.object(network_api.onu_alerts, "tick").start()
        network_api._recent_posts.clear()

    def tearDown(self):
        mock.patch.stopall()

    def test_a_slow_database_does_not_stop_the_app(self):
        result, waited = loop_stays_free(network_api.ingest(network_request(live())))
        self.assertEqual(result, {"ok": True, "gateway": "alive"})
        self.assertLess(waited, SLOW / 2)

    def test_a_reading_behind_a_stuck_one_is_skipped(self):
        lock = network_api._live_lock("ccr2116")
        lock.acquire()
        try:
            result = asyncio.run(network_api.ingest(network_request(live())))
        finally:
            lock.release()
        self.assertEqual(result["ok"], True)
        self.assertIn("skipped", result)
        self.record_live.assert_not_called()

    def test_session_parts_are_never_skipped(self):
        part = {"router": "ccr2116", "batch_id": "b1", "part": 1, "parts": 1, "rows": []}
        lock = network_api._live_lock("ccr2116")
        lock.acquire()
        try:
            result = asyncio.run(network_api.ingest(network_request(part)))
        finally:
            lock.release()
        self.assertEqual(result, {"ok": True, "complete": False})
        self.record_part.assert_called_once()

    def test_the_lock_is_free_again_after_a_failed_reading(self):
        self.record_live.side_effect = RuntimeError("database gone")
        with self.assertRaises(RuntimeError):
            asyncio.run(network_api.ingest(network_request(live())))
        self.assertFalse(network_api._live_lock("ccr2116").locked())

    def test_a_bad_token_is_refused_before_any_thread_or_database(self):
        with mock.patch.object(network_api, "run_in_threadpool") as threadpool, \
                self.assertRaises(HTTPException) as caught:
            asyncio.run(network_api.ingest(network_request(live(), token="wrong")))
        self.assertEqual(caught.exception.status_code, 401)
        threadpool.assert_not_called()


class CustomerImport(unittest.TestCase):
    def setUp(self):
        mock.patch.object(customers_api.db, "router_exists", return_value=True).start()
        self.import_customers = mock.patch.object(
            customers_api.db, "import_customers", side_effect=slow({"added": 1, "updated": 0})).start()

    def tearDown(self):
        mock.patch.stopall()

    def upload(self, content):
        return UploadFile(file=io.BytesIO(content), filename="customers.csv",
                          headers=Headers({"content-type": "text/csv"}))

    def test_a_slow_import_does_not_stop_the_app(self):
        parsed = {"customers": [{"name": "A"}], "bad_phone": [], "duplicates": []}
        with mock.patch.object(customers_api, "parse_customer_file", return_value=parsed):
            result, waited = loop_stays_free(
                customers_api.import_file(router_id=1, commit=False, file=self.upload(b"x"), current_user={}))
        self.assertEqual((result["added"], result["total"], result["committed"]), (1, 1, False))
        self.assertLess(waited, SLOW / 2)

    def test_an_oversized_file_is_refused(self):
        big = b"x" * (customers_api.MAX_UPLOAD_BYTES + 1)
        with self.assertRaises(HTTPException) as caught:
            asyncio.run(customers_api.import_file(router_id=1, commit=False, file=self.upload(big), current_user={}))
        self.assertEqual(caught.exception.status_code, 400)
        self.import_customers.assert_not_called()


if __name__ == "__main__":
    unittest.main()
