"""Network Health follows the uplink by itself (2026-12-03, after the Airtel ->
MPAPS switch took eight manual fixes), and a silent customer probe closes its
own alerts. Run:
  venv/bin/python -m unittest tests.test_network_health_uplink -v
"""
import os
import unittest
from datetime import timedelta
from unittest import mock

from network_health import config, messages, rules, service, uplink
from tests.test_network_health_box import box_row
from tests.test_network_health_service import NOW, FakeStore

AIRTEL = {"interface": "sfp-sfpplus1", "gateway": "102.0.27.189", "label": "airtel Primary",
          "capacity_mbps": 350.0, "capacity_source": "admin"}
MPAPS = {"interface": "sfp-sfpplus3", "gateway": "102.204.196.153", "label": "MPAPS",
         "capacity_mbps": 550.0, "capacity_source": "admin"}


def known(link):
    return uplink.identity(link)


class ProviderName(unittest.TestCase):
    def test_route_comment_noise_is_dropped(self):
        self.assertEqual(uplink.provider_name("airtel Primary"), "airtel")
        self.assertEqual(uplink.provider_name("MPAPS ROUTE"), "MPAPS")
        self.assertEqual(uplink.provider_name("veenet PRIMARY"), "veenet")
        self.assertEqual(uplink.provider_name("MPAPS"), "MPAPS")
        self.assertEqual(uplink.provider_name("Primary"), "Primary")          # nothing else to go on
        self.assertEqual(uplink.provider_name(None, "sfp-sfpplus3"), "sfp-sfpplus3")


class Follow(unittest.TestCase):
    def test_first_sight_learns_the_link_and_skips_nothing(self):
        writes = uplink.follow(None, None, None, MPAPS, NOW)
        self.assertEqual(writes["uplink_link"], known(MPAPS))
        self.assertEqual(writes["uplink_port"], {"interface": "sfp-sfpplus3", "since": None})
        self.assertNotIn("provider_switched_at", writes)

    def test_the_same_link_writes_nothing(self):
        port = {"interface": "sfp-sfpplus3", "since": None}
        self.assertEqual(uplink.follow(known(MPAPS), None, port, MPAPS, NOW), {})

    def test_a_renamed_route_is_the_same_link(self):
        port = {"interface": "sfp-sfpplus3", "since": None}
        writes = uplink.follow(known(MPAPS), None, port, {**MPAPS, "label": "MPAPS Primary"}, NOW)
        self.assertEqual(writes, {"uplink_link": {**known(MPAPS), "label": "MPAPS Primary"}})

    def test_a_new_link_is_a_switch_only_once_it_has_held_for_an_hour(self):
        port = {"interface": "sfp-sfpplus1", "since": None}
        writes = uplink.follow(known(AIRTEL), None, port, MPAPS, NOW)
        self.assertEqual(writes["uplink_port"], {"interface": "sfp-sfpplus3", "since": NOW.isoformat()})
        candidate = writes["uplink_candidate"]
        self.assertEqual(candidate["since"], NOW.isoformat())
        self.assertNotIn("provider_switched_at", writes)
        port = writes["uplink_port"]
        later = NOW + timedelta(minutes=config.PROVIDER_SWITCH_SETTLE_MINUTES - 1)
        self.assertEqual(uplink.follow(known(AIRTEL), candidate, port, MPAPS, later), {})
        settled = NOW + timedelta(minutes=config.PROVIDER_SWITCH_SETTLE_MINUTES)
        writes = uplink.follow(known(AIRTEL), candidate, port, MPAPS, settled)
        self.assertEqual(writes["provider_switched_at"], NOW.isoformat())      # when it took over
        self.assertEqual(writes["uplink_link"], known(MPAPS))
        self.assertIsNone(writes["uplink_candidate"])
        self.assertEqual(writes["uplink_capacity_mbps"], "550.0")              # the Network page's admin figure

    def test_an_estimated_capacity_is_not_copied(self):
        candidate = {**known(MPAPS), "since": NOW.isoformat()}
        port = {"interface": "sfp-sfpplus3", "since": NOW.isoformat()}
        writes = uplink.follow(known(AIRTEL), candidate, port, {**MPAPS, "capacity_source": "auto"},
                               NOW + timedelta(hours=2))
        self.assertIn("provider_switched_at", writes)
        self.assertNotIn("uplink_capacity_mbps", writes)

    def test_a_short_failover_and_back_is_forgotten(self):
        candidate = {**known(MPAPS), "since": NOW.isoformat()}
        port = {"interface": "sfp-sfpplus3", "since": NOW.isoformat()}
        writes = uplink.follow(known(AIRTEL), candidate, port, AIRTEL, NOW + timedelta(minutes=20))
        self.assertIsNone(writes["uplink_candidate"])
        self.assertEqual(writes["uplink_port"]["interface"], "sfp-sfpplus1")
        self.assertNotIn("provider_switched_at", writes)

    def test_a_new_gateway_on_the_same_port_is_a_new_link(self):
        port = {"interface": "sfp-sfpplus3", "since": None}
        writes = uplink.follow(known(MPAPS), None, port, {**MPAPS, "gateway": "102.204.196.1"}, NOW)
        self.assertIn("uplink_candidate", writes)
        self.assertNotIn("uplink_port", writes)

    def test_port_changed_between_two_readings(self):
        port = {"interface": "sfp-sfpplus3", "since": NOW.isoformat()}
        before, after = NOW - timedelta(minutes=4), NOW + timedelta(minutes=1)
        self.assertTrue(uplink.port_changed_between(port, before, after))
        # Seen a heartbeat after the reading that already measured the new port.
        self.assertTrue(uplink.port_changed_between(port, before - timedelta(minutes=5), NOW - timedelta(minutes=1)))
        self.assertFalse(uplink.port_changed_between(port, after, after + timedelta(minutes=5)))
        self.assertFalse(uplink.port_changed_between({"interface": "x", "since": None}, before, after))
        self.assertFalse(uplink.port_changed_between(None, before, after))


def link_reading(minutes_ago, downs):
    return {"ts": NOW - timedelta(minutes=minutes_ago), "kind": "link",
            "link": {"rx_dbm": -10.3, "tx_dbm": 3.3, "temp_c": 34, "link_downs": downs, "rx_fcs": 0,
                     "rx_err_events": 0, "rx_overflow": 0, "tx_drop": 0}}


class LinkStore(FakeStore):
    def __init__(self, previous, **kwargs):
        super().__init__(**kwargs)
        self.previous = previous

    def previous_reading(self, cur, kind, before):
        return self.previous if kind == "link" else None


@mock.patch.dict(os.environ, {"NH_SMS_MODE": "live", "NH_ALERT_PHONES": "0712000000"})
class FlowFollows(unittest.TestCase):
    def evaluate(self, fake, new):
        with mock.patch.object(service, "store", fake), mock.patch.object(service, "send_in_background") as send:
            service.evaluate(new)
        return send.call_args.args[0] if send.called else []

    def heartbeat(self, fake, link, seconds_ago=15):
        fake.uplink_now = {**link, "received_at": fake.now - timedelta(seconds=seconds_ago)}

    def test_the_heartbeat_teaches_nh_the_link_and_a_switch_sets_its_own_settings(self):
        fake = FakeStore()
        self.heartbeat(fake, AIRTEL)
        self.evaluate(fake, [])
        self.assertEqual(fake.saved_settings["uplink_link"], known(AIRTEL))
        self.heartbeat(fake, MPAPS)
        self.evaluate(fake, [])
        self.assertNotIn("provider_switched_at", fake.saved_settings)
        fake.now = NOW + timedelta(minutes=config.PROVIDER_SWITCH_SETTLE_MINUTES)
        fake.last_post_at, fake.last_received = fake.now, {"probe": fake.now}
        self.heartbeat(fake, MPAPS)
        self.evaluate(fake, [])
        self.assertEqual(fake.saved_settings["provider_switched_at"], NOW.isoformat())
        self.assertEqual(fake.saved_settings["uplink_capacity_mbps"], "550.0")

    def test_a_stale_heartbeat_changes_nothing(self):
        fake = FakeStore()
        self.heartbeat(fake, MPAPS, seconds_ago=config.UPLINK_FRESH_MINUTES * 60 + 1)
        self.evaluate(fake, [])
        self.assertFalse(getattr(fake, "saved_settings", {}))

    def test_the_new_ports_counter_is_not_a_burst_of_drops(self):
        # 2 Dec 17:56: Airtel's port had 2 link-downs, MPAPS's 3300.
        fake = LinkStore(link_reading(5, downs=2))
        fake.saved_settings = {"uplink_link": known(MPAPS),
                               "uplink_port": {"interface": "sfp-sfpplus3", "since": (NOW - timedelta(minutes=2)).isoformat()}}
        sent = self.evaluate(fake, [link_reading(0, downs=3300)])
        self.assertEqual(sent, [])
        self.assertFalse(any(i["key"][1] == "LINK_DOWN" for i in fake.incidents.values()))

    def test_a_real_drop_on_the_same_port_still_fires(self):
        fake = LinkStore(link_reading(5, downs=3300))
        fake.saved_settings = {"uplink_link": known(MPAPS),
                               "uplink_port": {"interface": "sfp-sfpplus3", "since": (NOW - timedelta(days=1)).isoformat()}}
        self.evaluate(fake, [link_reading(0, downs=3301)])
        self.assertTrue(any(i["key"][1] == "LINK_DOWN" for i in fake.incidents.values()))


class Sources(unittest.TestCase):
    def test_frankfurt_gets_each_routers_public_ip_and_whether_it_is_current(self):
        fake = FakeStore()
        fake.router_public_ips = lambda cur: [
            {"router": "ccr2116", "public_ip": "102.204.196.154", "seen_at": NOW - timedelta(seconds=20)},
            {"router": "old", "public_ip": "102.0.27.188", "seen_at": NOW - timedelta(hours=2)}]
        with mock.patch.object(service, "store", fake):
            found = service.sources()["routers"]
        self.assertEqual([(r["public_ip"], r["current"]) for r in found],
                         [("102.204.196.154", True), ("102.0.27.188", False)])


DEV = "home-kwamlima"


@mock.patch.dict(os.environ, {"NH_SMS_MODE": "live", "NH_ALERT_PHONES": "0712000000"})
class BoxSilence(unittest.TestCase):
    def evaluate(self, fake, new):
        with mock.patch.object(service, "store", fake), mock.patch.object(service, "send_in_background") as send:
            service.evaluate(new)
        return send.call_args.args[0] if send.called else []

    def open_loss(self, fake):
        """An open "losing big packets" alert, as on 23 Nov."""
        incident_id = fake.open_incident(None, rules.make_check("box", "BOX_BIG_LOSS", True, subject=DEV,
                                                                facts={"dev": DEV, "loss": 8.5}), NOW, False)
        fake.states[("box", "BOX_BIG_LOSS", DEV)] = {**rules.new_state(), "is_active": True, "severity": rules.AMBER,
                                                     "bad_count": 1, "incident_id": incident_id,
                                                     "last_checked_at": NOW - timedelta(days=10)}
        return incident_id

    def test_a_quiet_probe_goes_offline_and_its_old_alert_closes_without_a_text(self):
        fake = FakeStore()
        fake.box_seen = {DEV: NOW - timedelta(days=6)}
        incident_id = self.open_loss(fake)
        sent = self.evaluate(fake, [])
        self.assertTrue(fake.states[("box", "BOX_SILENT", DEV)]["is_active"])
        self.assertFalse(fake.states[("box", "BOX_BIG_LOSS", DEV)]["is_active"])
        self.assertIsNotNone(fake.incidents[incident_id]["ended_at"])
        self.assertEqual(sent, [])                       # no "OK, back to normal": nothing got better

    def test_a_probe_with_no_readings_left_but_an_open_alert_is_offline(self):
        fake = FakeStore()
        fake.box_seen = {}
        self.open_loss(fake)
        self.evaluate(fake, [])
        self.assertTrue(fake.states[("box", "BOX_SILENT", DEV)]["is_active"])

    def test_a_recent_probe_is_fine(self):
        fake = FakeStore()
        fake.box_seen = {DEV: NOW - timedelta(minutes=config.BOX_SILENT_MINUTES - 1)}
        self.evaluate(fake, [])
        self.assertFalse(fake.states.get(("box", "BOX_SILENT", DEV), {}).get("is_active"))

    def test_not_judged_while_the_ccr2116_itself_is_silent(self):
        fake = FakeStore(last_received={"probe": NOW - timedelta(minutes=config.ROUTER_SILENT_MINUTES + 1)})
        fake.box_seen = {DEV: NOW - timedelta(days=6)}
        self.evaluate(fake, [])
        self.assertFalse(fake.states.get(("box", "BOX_SILENT", DEV), {}).get("is_active"))

    def test_a_new_reading_brings_it_back(self):
        fake = FakeStore()
        fake.box_seen = {DEV: NOW - timedelta(days=6)}
        self.evaluate(fake, [])
        self.assertTrue(fake.states[("box", "BOX_SILENT", DEV)]["is_active"])
        fake.now = NOW + timedelta(minutes=5)
        fake.last_post_at, fake.last_received = fake.now, {"probe": fake.now}
        row = {**box_row(-5), "ts": fake.now}
        fake.rows.append(row)
        fake.box_seen = {DEV: fake.now}
        self.evaluate(fake, [row])
        self.assertFalse(fake.states[("box", "BOX_SILENT", DEV)]["is_active"])

    def test_the_offline_text_fits_and_names_the_probe(self):
        check = rules.check_box_silent(DEV, NOW - timedelta(hours=2), True, NOW)
        self.assertEqual(messages.problem_text("BOX_SILENT", check["facts"]),
                         "Customer probe at Kwa Mlima offline, no readings for 2h00min")
        self.assertIn("BOX_SILENT", rules.INSIDE_RULES)
        self.assertNotIn("BOX_SILENT", config.SMS_RULES)           # page only


if __name__ == "__main__":
    unittest.main()
