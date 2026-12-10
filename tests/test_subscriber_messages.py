"""Hotspot subscriber messages (db/subscriber_messages.py, the routes in
routers/monitoring.py). No database and no SMS provider: the helpers are
pure, and the minute run is driven with its queries and the sender mocked.
Run from the repo root:
  venv/bin/python -m unittest tests.test_subscriber_messages -v
"""
import unittest
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import mock

from fastapi import HTTPException

from db import subscriber_messages as sm
from routers import monitoring as api

NOW = datetime(2026, 12, 7, 12, 0)          # UTC: 3:00 PM in Nairobi
USER = {"id": 1, "role": "admin", "name": "Test Admin"}


def purchase(**over):
    p = {"id": 7, "username": "254716855331-1:FA", "profile_name": "Full day pass30", "price_kes": Decimal("30"),
         "first_seen_at": NOW - timedelta(minutes=3), "expiry_seen": NOW + timedelta(hours=12, minutes=-3) + sm.EXPIRY_TO_UTC,
         "event_type": "sale", "site_id": 4, "site": "Kwa Mlima"}
    p.update(over)
    return p


class Helpers(unittest.TestCase):
    def test_phone_comes_from_the_front_of_the_username(self):
        self.assertEqual(sm.phone_of("254716855331-1:FA"), "254716855331")
        self.assertEqual(sm.phone_of("254112345678-2:0B"), "254112345678")
        self.assertEqual(sm.phone_of("254716855331"), "254716855331")
        self.assertIsNone(sm.phone_of("VOUCHER123"))
        self.assertIsNone(sm.phone_of("2547168553311-1:FA"))        # 13 digits is not a number
        self.assertIsNone(sm.phone_of(None))

    def test_package_name_drops_the_price(self):
        self.assertEqual(sm.package_name("Full day pass30"), "Full day pass")
        self.assertEqual(sm.package_name("Quick Surf10"), "Quick Surf")
        self.assertEqual(sm.package_name("24hr pass40"), "24hr pass")
        self.assertEqual(sm.package_name("hp support users"), "hp support users")

    def test_expiry_is_read_as_nairobi_time(self):
        # Exp: "2026-12-07 18:30" is 6:30 PM in Nairobi, 15:30 UTC.
        self.assertEqual(sm.ends_utc(datetime(2026, 12, 7, 18, 30)), datetime(2026, 12, 7, 15, 30))

    def test_expires_reads_like_a_person_would_say_it(self):
        self.assertEqual(sm.format_expires(datetime(2026, 12, 7, 15, 30), NOW), "6:30 PM today")
        self.assertEqual(sm.format_expires(datetime(2026, 12, 8, 6, 5), NOW), "9:05 AM tomorrow")
        self.assertEqual(sm.format_expires(datetime(2026, 12, 9, 15, 30), NOW), "Wed 9 Dec, 6:30 PM")
        # 10 PM UTC is already tomorrow in Nairobi.
        self.assertEqual(sm.format_expires(datetime(2026, 12, 7, 22, 0), NOW), "1:00 AM tomorrow")

    def test_time_left(self):
        self.assertEqual(sm.format_left(timedelta(minutes=12)), "12 min")
        self.assertEqual(sm.format_left(timedelta(seconds=20)), "1 min")
        self.assertEqual(sm.format_left(timedelta(hours=1, minutes=12)), "1 h 12 min")
        self.assertEqual(sm.format_left(timedelta(hours=2)), "2 h")
        self.assertEqual(sm.format_left(timedelta(days=1)), "1 day")
        self.assertEqual(sm.format_left(timedelta(days=3, hours=4)), "3 days 4 h")

    def test_remind_at_is_the_share_of_the_pass(self):
        bought = datetime(2026, 12, 7, 10, 0)
        self.assertEqual(sm.remind_at(bought, bought + timedelta(hours=2), 90), bought + timedelta(minutes=108))

    def test_quiet_hours_cross_midnight(self):
        start, end = time(21, 0), time(7, 0)
        at = lambda h, m=0: datetime(2026, 12, 7, h, m) - sm.EXPIRY_TO_UTC      # Nairobi clock -> UTC
        self.assertTrue(sm.in_quiet_hours(at(23), start, end))
        self.assertTrue(sm.in_quiet_hours(at(3), start, end))
        self.assertTrue(sm.in_quiet_hours(at(21), start, end))
        self.assertFalse(sm.in_quiet_hours(at(7), start, end))
        self.assertFalse(sm.in_quiet_hours(at(15), start, end))
        self.assertTrue(sm.in_quiet_hours(at(13), time(12, 0), time(14, 0)))
        self.assertFalse(sm.in_quiet_hours(at(13), time(9, 0), time(9, 0)))

    def test_body_takes_only_its_own_placeholders(self):
        self.assertIsNone(sm.validate_body("activated", "Your {{PACKAGE}} is on until {{EXPIRES}}"))
        self.assertIn("{{TIME_LEFT}}", sm.validate_body("activated", "Ends in {{TIME_LEFT}}"))
        self.assertIsNone(sm.validate_body("ending", "Ends in {{time_left}}"))
        self.assertIsNotNone(sm.validate_body("ended", "   "))
        self.assertIsNotNone(sm.validate_body("ended", "x" * (sm.MAX_LENGTH + 1)))

    def test_options_are_checked(self):
        self.assertEqual(sm.clean_options("activated", {"frequency": "first"}), ({"frequency": "first"}, None))
        self.assertIsNotNone(sm.clean_options("activated", {"frequency": "weekly"})[1])
        self.assertEqual(sm.clean_options("ending", {"percent": 90, "stray": 1}), ({"percent": 90}, None))
        self.assertIsNotNone(sm.clean_options("ending", {"percent": 100})[1])
        self.assertIsNotNone(sm.clean_options("ending", {"percent": True})[1])
        self.assertEqual(sm.clean_options("ended", {}), ({"after_minutes": 30}, None))
        self.assertIsNotNone(sm.clean_options("ended", {"after_minutes": -5})[1])

    def test_values_for_a_purchase(self):
        p = purchase(expiry_seen=datetime(2026, 12, 7, 18, 30))
        v = sm.values_for("activated", p, NOW)
        self.assertEqual(v, {"PACKAGE": "Full day pass", "SITE": "Kwa Mlima", "EXPIRES": "6:30 PM today", "AMOUNT": "KES 30"})
        self.assertEqual(sm.values_for("ending", p, NOW)["TIME_LEFT"], "3 h 30 min")     # 3:00 PM to 6:30 PM
        self.assertEqual(sm.values_for("ended", p, NOW), {"PACKAGE": "Full day pass", "SITE": "Kwa Mlima"})

    def test_every_default_renders_within_one_plain_sms(self):
        for kind, k in sm.KINDS.items():
            self.assertIsNone(sm.validate_body(kind, k["default"]), kind)
            text = sm.render(k["default"], k["sample"])
            self.assertTrue(text.isascii(), kind)
            self.assertLessEqual(len(text), 160, kind)


@contextmanager
def fake_cursor():
    yield mock.MagicMock(), mock.MagicMock()


def settings(**on):
    """All three off except those given, each as {"options": ..., ...}."""
    out = {}
    for kind, k in sm.KINDS.items():
        given = on.get(kind)
        out[kind] = {"enabled": given is not None, "enabled_at": NOW - timedelta(days=1), "body": k["default"],
                     "is_custom": False, "options": {**k["options"], **(given or {})}, "packages": None,
                     "updated_at": None, "updated_by": None}
    return out


class MinuteRun(unittest.TestCase):
    def run_with(self, sets, due, quiet=False, bought_again=False, texted_before=False, send_ok=True, sender=None):
        general = {"quiet_enabled": quiet, "quiet_start": time(0, 0), "quiet_end": time(23, 59),
                   "updated_at": None, "updated_by": None, "sender_id": sender}
        claims = []

        def claim(cur, kind, p, phone, body, status):
            claims.append((kind, p["id"], phone, body, status))
            return len(claims)

        finders = {f"_due_{k}": mock.MagicMock(return_value=due.get(k, [])) for k in sm.KINDS}
        with mock.patch.object(sm, "db_cursor", fake_cursor), \
             mock.patch.object(sm, "_settings", return_value=sets), \
             mock.patch.object(sm, "_general", return_value=general), \
             mock.patch.object(sm, "_claim", side_effect=claim), \
             mock.patch.object(sm, "_bought_again", return_value=bought_again), \
             mock.patch.object(sm, "_texted_before", return_value=texted_before), \
             mock.patch.multiple(sm, **finders), \
             mock.patch.object(sm.alert_channels, "send_sms", return_value=(send_ok, {"ok": send_ok})) as send:
            sent = sm.run_once(NOW)
        return sent, claims, send

    def test_nothing_runs_while_everything_is_off(self):
        sent, claims, send = self.run_with(settings(), {"activated": [purchase()]})
        self.assertEqual((sent, claims), (0, []))
        send.assert_not_called()

    def test_a_purchase_gets_its_activated_message(self):
        sent, claims, send = self.run_with(settings(activated={}), {"activated": [purchase()]})
        self.assertEqual(sent, 1)
        self.assertEqual(claims[0][:3], ("activated", 7, "254716855331"))
        self.assertIn("Full day pass", claims[0][3])
        send.assert_called_once()
        self.assertEqual(send.call_args[0][0], "254716855331")

    def test_customer_texts_go_out_under_their_own_sender_name(self):
        send = self.run_with(settings(activated={}), {"activated": [purchase()]}, sender="LIPATENWIFI")[2]
        self.assertEqual(send.call_args.kwargs["sender_id"], "LIPATENWIFI")
        send = self.run_with(settings(activated={}), {"activated": [purchase()]})[2]
        self.assertIsNone(send.call_args.kwargs["sender_id"])   # the usual one

    def test_first_purchase_only_skips_renewals_and_known_numbers(self):
        sets = settings(activated={"frequency": "first"})
        self.assertEqual(self.run_with(sets, {"activated": [purchase(event_type="renewal")]})[1], [])
        self.assertEqual(self.run_with(sets, {"activated": [purchase()]}, texted_before=True)[1], [])
        self.assertEqual(len(self.run_with(sets, {"activated": [purchase()]})[1]), 1)

    def test_a_username_without_a_number_is_logged_not_sent(self):
        sent, claims, send = self.run_with(settings(activated={}), {"activated": [purchase(username="VOUCHER9")]})
        self.assertEqual(claims[0][4], "skipped_no_phone")
        send.assert_not_called()

    def test_reminders_hold_off_overnight_but_activated_still_goes(self):
        sets = settings(activated={}, ending={})
        sent, claims, send = self.run_with(sets, {"activated": [purchase()], "ending": [purchase(id=8)]}, quiet=True)
        self.assertEqual({c[0]: c[4] for c in claims}, {"activated": "sending", "ending": "skipped_quiet_hours"})
        self.assertEqual(send.call_count, 1)

    def test_no_reminder_once_they_bought_again(self):
        sent, claims, send = self.run_with(settings(ending={}, ended={}),
                                           {"ending": [purchase()], "ended": [purchase(id=9)]}, bought_again=True)
        self.assertEqual(claims, [])
        send.assert_not_called()

    def test_a_failed_send_is_not_counted(self):
        sent, claims, send = self.run_with(settings(ended={}), {"ended": [purchase()]}, send_ok=False)
        self.assertEqual((sent, len(claims)), (0, 1))

    def test_run_if_due_never_raises(self):
        sm._last_run = 0.0
        with mock.patch.object(sm, "run_once", side_effect=RuntimeError("db down")), \
             self.assertLogs(sm.log.name, "ERROR"):
            sm.run_if_due()        # logged, not raised


class SenderName(unittest.TestCase):
    def test_clean_sender(self):
        self.assertEqual(sm.clean_sender("  LIPATENWIFI "), ("LIPATENWIFI", None))
        self.assertEqual(sm.clean_sender(""), (None, None))
        self.assertEqual(sm.clean_sender(None), (None, None))
        self.assertEqual(sm.clean_sender("Jasiri Net"), ("Jasiri Net", None))
        self.assertIn("11", sm.clean_sender("LIPATENWIFI2")[1])
        self.assertIsNotNone(sm.clean_sender("LIPA@WIFI")[1])
        self.assertIsNotNone(sm.clean_sender("-LIPA")[1])

    def test_send_sms_uses_the_given_sender_else_the_usual(self):
        env = {"HOSTPINNACLE_SENDER_ID": "USUAL", "HOSTPINNACLE_USER_ID": "u", "HOSTPINNACLE_API_KEY": "k"}
        reply = mock.MagicMock(ok=True, headers={"content-type": "application/json"})
        reply.json.return_value = {"status": "success"}
        with mock.patch.dict("os.environ", env), \
             mock.patch.object(sm.alert_channels.requests, "post", return_value=reply) as post:
            sm.alert_channels.send_sms("0712345678", "Hi", sender_id="LIPATENWIFI")
            sm.alert_channels.send_sms("0712345678", "Hi")
        self.assertEqual([c.kwargs["data"]["senderid"] for c in post.call_args_list], ["LIPATENWIFI", "USUAL"])

    def test_route_saves_a_clean_name_and_refuses_a_bad_one(self):
        with mock.patch.object(sm, "save_sender") as save:
            self.assertEqual(api.put_subscriber_sender(api.SubscriberSenderUpdate(sender_id=" LIPATENWIFI "), USER)["sender_id"],
                             "LIPATENWIFI")
            api.put_subscriber_sender(api.SubscriberSenderUpdate(sender_id=""), USER)
            with self.assertRaises(HTTPException):
                api.put_subscriber_sender(api.SubscriberSenderUpdate(sender_id="TOO-LONG-NAME"), USER)
        self.assertEqual([c.args for c in save.call_args_list], [("LIPATENWIFI", 1), (None, 1)])


class Routes(unittest.TestCase):
    def body(self, **over):
        b = {"enabled": True, "body": sm.KINDS["ending"]["default"], "options": {"percent": 85}, "packages": None}
        b.update(over)
        return api.SubscriberMessageUpdate(**b)

    def test_save_checks_wording_options_and_packages(self):
        with mock.patch.object(sm, "save") as save:
            api.put_subscriber_message("ending", self.body(), USER)
            # The default wording is stored as "use the default".
            save.assert_called_once_with("ending", True, None, {"percent": 85}, None, 1)
            with self.assertRaises(HTTPException):
                api.put_subscriber_message("ending", self.body(body="{{AMOUNT}} left"), USER)
            with self.assertRaises(HTTPException):
                api.put_subscriber_message("ending", self.body(options={"percent": 20}), USER)
            with self.assertRaises(HTTPException):
                api.put_subscriber_message("ending", self.body(packages=[]), USER)
            with self.assertRaises(HTTPException) as e:
                api.put_subscriber_message("weekly", self.body(), USER)
            self.assertEqual(e.exception.status_code, 404)

    def test_custom_wording_and_packages_are_kept(self):
        with mock.patch.object(sm, "save") as save:
            api.put_subscriber_message("ending", self.body(body=" Hurry: {{TIME_LEFT}} left ", packages=["Quick Surf10", " 24hr pass40"]), USER)
        save.assert_called_once_with("ending", True, "Hurry: {{TIME_LEFT}} left", {"percent": 85}, ["24hr pass40", "Quick Surf10"], 1)

    def test_test_send_needs_a_kenyan_number(self):
        with mock.patch.object(sm, "send_test", return_value=(True, None)) as send:
            with self.assertRaises(HTTPException):
                api.test_subscriber_message("activated", api.SubscriberTest(phone="12345", body="Hi"), USER)
            api.test_subscriber_message("activated", api.SubscriberTest(phone="0712 345 678", body="Hi {{PACKAGE}}"), USER)
        send.assert_called_once_with("activated", "0712 345 678", "Hi {{PACKAGE}}", 1)

    def test_quiet_hours_need_two_different_times(self):
        with mock.patch.object(sm, "save_general") as save:
            with self.assertRaises(HTTPException):
                api.put_subscriber_general(api.SubscriberGeneralUpdate(quiet_enabled=True, quiet_start="21:00", quiet_end="21:00"), USER)
            api.put_subscriber_general(api.SubscriberGeneralUpdate(quiet_enabled=True, quiet_start="22:00", quiet_end="06:30"), USER)
        save.assert_called_once_with(True, time(22, 0), time(6, 30), 1)


if __name__ == "__main__":
    unittest.main()
