"""Hotspot Sites > PPPoE logins (db/ppp_router.py, db/ppp_logins.py,
routers/ppp_logins.py). The router client may only touch /ppp, only over
HTTPS to the pinned certificate; the change log never holds a password; a
rename carries the site's monitoring with it. No database and no router: a
local HTTPS server stands in for the CCR2004. Run from the repo root:
  venv/bin/python -m unittest tests.test_ppp_logins -v
"""
import datetime
from datetime import datetime as dt
import hashlib
import ipaddress
import json
import os
import ssl
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from fastapi import HTTPException

from db import ppp_logins as logins
from db import ppp_router as router
from routers import ppp_logins as api

SECRETS = [
    {".id": "*1", "name": "Kwamlima", "profile": "Jasiri 10mbps", "service": "pppoe", "disabled": "false"},
    {".id": "*2", "name": "ACK", "profile": "php", "service": "pppoe", "disabled": "true", "comment": "school"},
    {".id": "*3", "name": "Maji_Hotspot", "profile": "Jasiri 5mbps", "service": "pppoe", "disabled": "false",
     "last-logged-out": "2026-12-03 10:00:00"},
]
ACTIVE = [
    {".id": "*A", "name": "Kwamlima", "address": "192.168.185.21", "uptime": "1d2h", "radius": "false"},
    {".id": "*B", "name": "Stima_Hotspot", "address": "192.168.185.84", "uptime": "3h", "radius": "true"},
]
SITES = {"Kwamlima": {"id": 4, "name": "Kwa Mlima"}, "Stima_Hotspot": {"id": 9, "name": "Stima"}}


class AllowList(unittest.TestCase):
    def test_only_ppp_paths_and_methods(self):
        for method, path in (("GET", "ppp/secret"), ("GET", "ppp/active"), ("GET", "ppp/profile"),
                             ("PUT", "ppp/secret"), ("PATCH", "ppp/secret/*1A"), ("DELETE", "ppp/active/*2F"),
                             ("DELETE", "ppp/secret/*1A")):
            self.assertTrue(router.allowed(method, path), (method, path))
        for method, path in (("GET", "ip/firewall/filter"), ("POST", "system/script/run"),
                             ("DELETE", "ppp/profile/*1"), ("PATCH", "ppp/profile/*1"),
                             ("PUT", "ppp/active"), ("GET", "ppp/secret/../../system/reboot"),
                             ("PATCH", "ppp/secret/*1A/extra"), ("GET", "user")):
            self.assertFalse(router.allowed(method, path), (method, path))

    def test_a_call_outside_it_is_refused_before_anything_is_sent(self):
        with mock.patch.object(router, "_settings") as settings, mock.patch.object(router.requests, "Session") as session:
            with self.assertRaises(router.NotAllowed):
                router._call("POST", "system/reboot")
        settings.assert_not_called()
        session.assert_not_called()

    def test_only_the_login_fields_can_be_set(self):
        with self.assertRaises(router.NotAllowed):
            router.update_secret("*1", {"password": "x", "local-address": "10.0.0.1"})


class Settings(unittest.TestCase):
    GOOD = {"PPP_ROUTER_URL": "https://203.0.113.5:8443", "PPP_ROUTER_USER": "ops",
            "PPP_ROUTER_PASSWORD": "secret", "PPP_ROUTER_CERT_SHA256": "AB:" * 31 + "AB"}

    def test_every_setting_is_required(self):
        for missing in self.GOOD:
            env = {k: v for k, v in self.GOOD.items() if k != missing}
            with mock.patch.dict(os.environ, env, clear=True), self.assertRaises(router.PppRouterNotSetUp) as caught:
                router._settings()
            self.assertIn(missing, str(caught.exception))

    def test_the_pin_must_be_a_sha256(self):
        with mock.patch.dict(os.environ, {**self.GOOD, "PPP_ROUTER_CERT_SHA256": "abcd"}, clear=True), \
                self.assertRaises(router.PppRouterNotSetUp):
            router._settings()

    def test_plain_http_is_refused(self):
        with mock.patch.dict(os.environ, {**self.GOOD, "PPP_ROUTER_URL": "http://203.0.113.5"}, clear=True), \
                self.assertRaises(router.PppRouterNotSetUp):
            router.secrets()


def self_signed_certificate(directory):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ccr2004-test")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    cert_path, key_path = os.path.join(directory, "cert.pem"), os.path.join(directory, "key.pem")
    with open(cert_path, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption()))
    return cert_path, key_path, hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()


class FakeRouter(BaseHTTPRequestHandler):
    seen = []

    def do_GET(self):
        FakeRouter.seen.append((self.path, self.headers.get("authorization")))
        body = json.dumps(SECRETS).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class CertificatePin(unittest.TestCase):
    """Against a real local HTTPS server with a self-signed certificate."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cert, key, cls.fingerprint = self_signed_certificate(cls.tmp.name)
        cls.server = HTTPServer(("127.0.0.1", 0), FakeRouter)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        cls.server.socket = context.wrap_socket(cls.server.socket, server_side=True)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def env(self, fingerprint):
        return {"PPP_ROUTER_URL": f"https://127.0.0.1:{self.server.server_port}", "PPP_ROUTER_USER": "ops",
                "PPP_ROUTER_PASSWORD": "pw", "PPP_ROUTER_CERT_SHA256": fingerprint}

    def test_the_pinned_certificate_is_accepted(self):
        FakeRouter.seen.clear()
        with mock.patch.dict(os.environ, self.env(self.fingerprint), clear=True):
            self.assertEqual([s["name"] for s in router.secrets()], ["Kwamlima", "ACK", "Maji_Hotspot"])
        path, auth = FakeRouter.seen[0]
        self.assertTrue(path.startswith("/rest/ppp/secret?"))
        self.assertNotIn("password", path)               # the list never asks for passwords
        self.assertTrue(auth.startswith("Basic "))

    def test_any_other_certificate_gets_nothing(self):
        FakeRouter.seen.clear()
        wrong = "00" * 32
        with mock.patch.dict(os.environ, self.env(wrong), clear=True), self.assertRaises(router.PppRouterError) as caught:
            router.secrets()
        self.assertIn("00" * 32, str(caught.exception))
        self.assertIn(self.fingerprint, str(caught.exception))
        self.assertEqual(FakeRouter.seen, [])            # no request, so no password, reached the server


class TlsProblems(unittest.TestCase):
    PIN = "11" * 32

    def test_a_mismatch_names_the_fingerprint_the_router_presented(self):
        error = Exception('Fingerprints did not match. Expected "%s", got "%s"' % (self.PIN, "ab" * 32))
        message = router.tls_problem(error, self.PIN)
        self.assertIn("ab" * 32, message)
        self.assertIn(self.PIN, message)
        self.assertIn("nothing was sent", message)

    def test_any_other_tls_failure_says_so(self):
        message = router.tls_problem(Exception("[SSL: TLSV1_ALERT_PROTOCOL_VERSION] tlsv1 alert protocol version"), self.PIN)
        self.assertIn("Couldn't make a secure connection", message)
        self.assertIn("protocol version", message)
        self.assertNotIn("isn't the pinned one", message)


class Merge(unittest.TestCase):
    def test_rows_status_and_sites(self):
        rows, on_radius = logins.merge(SECRETS, ACTIVE, SITES)
        by = {r["name"]: r for r in rows}
        self.assertEqual([r["name"] for r in rows], ["ACK", "Kwamlima", "Maji_Hotspot"])
        self.assertTrue(by["Kwamlima"]["online"])
        self.assertEqual((by["Kwamlima"]["address"], by["Kwamlima"]["site"]["name"]), ("192.168.185.21", "Kwa Mlima"))
        self.assertTrue(by["ACK"]["disabled"])
        self.assertFalse(by["Maji_Hotspot"]["online"])
        self.assertIsNone(by["Maji_Hotspot"]["site"])
        self.assertNotIn("password", by["Kwamlima"])

    def test_sessions_with_no_local_login_are_on_radius(self):
        _, on_radius = logins.merge(SECRETS, ACTIVE, SITES)
        self.assertEqual([(r["name"], r["site"]["name"]) for r in on_radius], [("Stima_Hotspot", "Stima")])

    def test_a_radius_session_counts_even_with_a_local_login(self):
        _, on_radius = logins.merge(SECRETS, [{**ACTIVE[0], "radius": "true"}], SITES)
        self.assertEqual([r["name"] for r in on_radius], ["Kwamlima"])


class Changes(unittest.TestCase):
    def setUp(self):
        self.router = mock.patch.multiple(
            logins.router, secrets=mock.DEFAULT, active=mock.DEFAULT, update_secret=mock.DEFAULT,
            create_secret=mock.DEFAULT, disconnect=mock.DEFAULT, delete_secret=mock.DEFAULT).start()
        self.router["secrets"].return_value = SECRETS
        self.router["active"].return_value = ACTIVE
        self.log = mock.patch.object(logins, "_log").start()
        self.rename_site = mock.patch.object(logins, "_rename_site", return_value=True).start()
        self.expiry = {}
        mock.patch.object(logins, "expiries", side_effect=lambda: dict(self.expiry)).start()
        self.save_expiry = mock.patch.object(logins, "_save_expiry").start()
        self.drop_expiry = mock.patch.object(logins, "_drop_expiry").start()
        self.rename_expiry = mock.patch.object(logins, "_rename_expiry").start()

    def tearDown(self):
        mock.patch.stopall()

    def logged(self):
        return [(c.args[1], c.args[2], *(c.args[3:] or [None])) for c in self.log.call_args_list]

    def test_a_rename_moves_the_sites_monitoring_with_it(self):
        result = logins.update(7, "*1", name="KwaMlima_Hotspot")
        self.router["update_secret"].assert_called_once_with("*1", {"name": "KwaMlima_Hotspot"})
        self.rename_site.assert_called_once_with("Kwamlima", "KwaMlima_Hotspot")
        self.assertEqual(self.logged(), [("KwaMlima_Hotspot", "renamed",
                                          {"from": "Kwamlima", "to": "KwaMlima_Hotspot", "site_followed": True})])
        self.assertEqual(result["changed"], ["renamed"])

    def test_only_what_changed_is_sent_and_no_password_is_logged(self):
        logins.update(7, "*1", password="n3wPass99", profile="Jasiri 10mbps", disabled=False)
        self.router["update_secret"].assert_called_once_with("*1", {"password": "n3wPass99"})
        self.assertEqual(self.logged(), [("Kwamlima", "password", {})])
        self.assertNotIn("n3wPass99", repr(self.log.call_args_list))

    def test_switch_off_and_disconnect_now(self):
        result = logins.update(7, "*1", disabled=True, disconnect_now=True)
        self.router["update_secret"].assert_called_once_with("*1", {"disabled": "true"})
        self.router["disconnect"].assert_called_once_with("*A")
        self.assertEqual(result["changed"], ["disabled", "disconnected"])

    def test_nothing_changed_sends_nothing(self):
        self.assertEqual(logins.update(7, "*1", profile="Jasiri 10mbps")["changed"], [])
        self.router["update_secret"].assert_not_called()

    def test_a_login_gone_from_the_router(self):
        with self.assertRaises(logins.LoginError):
            logins.update(7, "*99", password="abcd1234")

    def test_create_checks_name_password_and_duplicates(self):
        logins.create(7, "Garage2_Hotspot", "Xy7kPq2mR4tw", "Jasiri 5mbps")
        self.router["create_secret"].assert_called_once_with(
            {"name": "Garage2_Hotspot", "password": "Xy7kPq2mR4tw", "profile": "Jasiri 5mbps",
             "service": "pppoe", "disabled": "false"})
        self.assertEqual(self.logged(), [("Garage2_Hotspot", "created", {"profile": "Jasiri 5mbps", "disabled": False})])
        for name, password, profile in (("ACK", "abcd1234", "php"), ("has space", "abcd1234", "php"),
                                        ("Ok_Name", "a b", "php"), ("Ok_Name", "abcd1234", "")):
            with self.assertRaises(logins.LoginError):
                logins.create(7, name, password, profile)

    def test_delete_drops_the_session_then_the_login_and_its_expiry(self):
        logins.delete(7, "*1")
        self.router["disconnect"].assert_called_once_with("*A")
        self.router["delete_secret"].assert_called_once_with("*1")
        self.drop_expiry.assert_called_once_with("Kwamlima")
        self.assertEqual(self.logged()[-1][:2], ("Kwamlima", "deleted"))
        with self.assertRaises(logins.LoginError):
            logins.delete(7, "*99")

    def test_an_expiry_is_saved_with_a_new_login(self):
        when = dt(2027, 1, 31, 20, 59)
        logins.create(7, "New_Hotspot", "Xy7kPq2mR4tw", "php", expires_at=when)
        self.save_expiry.assert_called_once_with("New_Hotspot", when, 7)
        self.assertEqual(self.logged()[0][2]["expires_at"], "2027-01-31T20:59:00Z")

    def test_setting_changing_and_clearing_an_expiry(self):
        now = dt(2026, 12, 4, 12, 0)
        logins.update(7, "*1", expires_at=dt(2027, 1, 1), now=now)
        self.save_expiry.assert_called_once_with("Kwamlima", dt(2027, 1, 1), 7)
        self.router["update_secret"].assert_not_called()          # nothing on the router changes
        self.assertEqual(self.logged(), [("Kwamlima", "expiry", {"to": "2027-01-01T00:00:00Z"})])
        self.expiry = {"Kwamlima": {"expires_at": dt(2027, 1, 1), "expired_at": None}}
        logins.update(7, "*1", expires_at=None, now=now)
        self.drop_expiry.assert_called_once_with("Kwamlima")
        self.log.reset_mock()
        logins.update(7, "*1", password="abcd1234", now=now)       # KEEP: expiry untouched
        self.assertEqual(self.save_expiry.call_count, 1)
        self.assertEqual(self.drop_expiry.call_count, 1)

    def test_a_later_date_renews_an_expired_login(self):
        now = dt(2026, 12, 4, 12, 0)
        self.expiry = {"ACK": {"expires_at": dt(2026, 12, 1), "expired_at": dt(2026, 12, 1, 0, 1)}}
        result = logins.update(7, "*2", expires_at=dt(2027, 1, 1), now=now)     # ACK is switched off
        self.router["update_secret"].assert_called_once_with("*2", {"disabled": "false"})
        self.assertEqual(result["changed"], ["renewed", "enabled"])

    def test_a_rename_carries_the_expiry(self):
        logins.update(7, "*1", name="KwaMlima_Hotspot")
        self.rename_expiry.assert_called_once_with("Kwamlima", "KwaMlima_Hotspot")


class Expiring(unittest.TestCase):
    NOW = dt(2026, 12, 4, 12, 0)

    def setUp(self):
        self.router = mock.patch.multiple(logins.router, secrets=mock.DEFAULT, active=mock.DEFAULT,
                                          update_secret=mock.DEFAULT, disconnect=mock.DEFAULT).start()
        self.router["secrets"].return_value = SECRETS
        self.router["active"].return_value = ACTIVE
        self.log = mock.patch.object(logins, "_log").start()
        self.mark = mock.patch.object(logins, "_mark_expired").start()

    def tearDown(self):
        mock.patch.stopall()

    def test_a_passed_expiry_switches_off_and_disconnects(self):
        with mock.patch.object(logins, "due", return_value=[("Kwamlima", dt(2026, 12, 4, 11, 0))]):
            self.assertEqual(logins.expire_due(self.NOW), ["Kwamlima"])
        self.router["update_secret"].assert_called_once_with("*1", {"disabled": "true"})
        self.router["disconnect"].assert_called_once_with("*A")
        self.mark.assert_called_once_with("Kwamlima", self.NOW)
        self.assertEqual([c.args[2] for c in self.log.call_args_list], ["disconnected", "expired"])

    def test_one_already_off_or_gone_is_only_marked(self):
        with mock.patch.object(logins, "due", return_value=[("ACK", dt(2026, 12, 1)), ("Gone", dt(2026, 12, 1))]):
            self.assertEqual(logins.expire_due(self.NOW), ["ACK", "Gone"])
        self.router["update_secret"].assert_not_called()
        self.assertEqual(self.mark.call_count, 2)

    def test_nothing_due_asks_the_router_nothing(self):
        with mock.patch.object(logins, "due", return_value=[]):
            self.assertEqual(logins.expire_due(self.NOW), [])
        self.router["secrets"].assert_not_called()

    def test_the_clock_never_raises_and_waits_for_setup(self):
        with mock.patch.object(logins.router, "configured", return_value=False), \
                mock.patch.object(logins, "expire_due") as run:
            logins.expire_if_due()
        run.assert_not_called()
        with mock.patch.object(logins.router, "configured", return_value=True), \
                mock.patch.object(logins, "_last_expire_run", 0.0), \
                mock.patch.object(logins, "expire_due", side_effect=router.PppRouterError("down")):
            logins.expire_if_due()                                  # logged, not raised

    def test_rows_show_expiry_and_expired(self):
        rows, _ = logins.merge(SECRETS, ACTIVE, SITES,
                               {"ACK": {"expires_at": dt(2026, 12, 1), "expired_at": dt(2026, 12, 1)},
                                "Kwamlima": {"expires_at": dt(2027, 1, 1), "expired_at": None}}, now=self.NOW)
        by = {r["name"]: r for r in rows}
        self.assertEqual((by["ACK"]["expired"], by["ACK"]["expires_at"]), (True, "2026-12-01T00:00:00Z"))
        self.assertEqual((by["Kwamlima"]["expired"], by["Maji_Hotspot"]["expires_at"]), (False, None))

    def test_the_page_time_is_nairobi(self):
        self.assertEqual(api.parse_expiry("2027-01-31T23:59"), dt(2027, 1, 31, 20, 59))
        self.assertIsNone(api.parse_expiry(""))
        for bad in ("tomorrow", "2027-01-31T23:59+03:00", "1999-01-01T00:00"):
            with self.assertRaises(HTTPException):
                api.parse_expiry(bad)

    def test_disconnect_needs_the_login_online(self):
        logins.disconnect(7, "Kwamlima")
        self.router["disconnect"].assert_called_once_with("*A")
        with self.assertRaises(logins.LoginError):
            logins.disconnect(7, "Maji_Hotspot")


class Notes(unittest.TestCase):
    """The router's note: FreeISPRadius wrote "Name | Phone | Exp: ..."; Ops
    reads name and phone, ignores Exp, and writes "Name | Phone"."""

    def test_freeispradius_notes(self):
        self.assertEqual(logins.parse_note("Benbro | 254722443237 | Exp: 2027-02-12 23:59:00"),
                         {"assigned_to": "Benbro", "phone": "254722443237", "other": None})
        self.assertEqual(logins.parse_note("Kennedy Munyua | 254701193076 | Exp:")["assigned_to"], "Kennedy Munyua")
        self.assertEqual(logins.parse_note("school"), {"assigned_to": None, "phone": None, "other": "school"})
        self.assertEqual(logins.parse_note(None), {"assigned_to": None, "phone": None, "other": None})

    def test_rows_carry_name_and_phone_not_the_old_expiry(self):
        rows, _ = logins.merge([{**SECRETS[0], "comment": "Benbro | 254722443237 | Exp: 2027-02-12 23:59:00"}], [], {})
        self.assertEqual((rows[0]["assigned_to"], rows[0]["phone"], rows[0]["expires_at"]), ("Benbro", "254722443237", None))

    def test_written_back_as_name_and_phone(self):
        self.assertEqual(logins.note_text("Benbro", "254722443237"), "Benbro | 254722443237")
        self.assertEqual(logins.note_text("", ""), "")
        for name, phone in (("A | B", ""), ("Benbro", "call me")):
            with self.assertRaises(logins.LoginError):
                logins.note_text(name, phone)

    def test_changing_the_phone_drops_the_old_exp_and_keeps_the_name(self):
        secrets = [{**SECRETS[0], "comment": "Benbro | 254722443237 | Exp: 2027-02-12 23:59:00"}]
        with mock.patch.multiple(logins.router, secrets=mock.DEFAULT, update_secret=mock.DEFAULT) as r, \
                mock.patch.object(logins, "_log") as log:
            r["secrets"].return_value = secrets
            logins.update(7, "*1", phone="254700000001")
        r["update_secret"].assert_called_once_with("*1", {"comment": "Benbro | 254700000001"})
        self.assertEqual(log.call_args.args[2:], ("assigned", {"to": "Benbro | 254700000001"}))

    def test_a_password_change_leaves_the_note_alone(self):
        secrets = [{**SECRETS[0], "comment": "Benbro | 254722443237 | Exp: 2027-02-12 23:59:00"}]
        with mock.patch.multiple(logins.router, secrets=mock.DEFAULT, update_secret=mock.DEFAULT) as r, \
                mock.patch.object(logins, "_log"):
            r["secrets"].return_value = secrets
            logins.update(7, "*1", password="abcd1234")
        r["update_secret"].assert_called_once_with("*1", {"password": "abcd1234"})


class ChangeLog(unittest.TestCase):
    def test_a_password_can_never_be_written_to_it(self):
        with self.assertRaises(AssertionError):
            logins._log(7, "ACK", "password", {"password": "oops"})


class Routes(unittest.TestCase):
    def test_everything_needs_manage_pppoe(self):
        with mock.patch("routers.ppp_logins.user_has_permission", return_value=False) as check, \
                self.assertRaises(HTTPException) as caught:
            api.require_ppp_manager({"id": 2, "role": "technician", "role_id": 1})
        self.assertEqual(caught.exception.status_code, 403)
        check.assert_called_once_with(mock.ANY, "sites", "manage_pppoe")

    def test_router_and_input_problems_are_plain_answers(self):
        for error, status in ((router.PppRouterNotSetUp("PPP_ROUTER_URL"), 503),
                              (router.PppRouterError("Can't reach the CCR2004."), 502),
                              (logins.LoginError("Pick a profile."), 400)):
            def fail():
                raise error
            with self.assertRaises(HTTPException) as caught:
                api._run(fail)
            self.assertEqual(caught.exception.status_code, status)

    def test_secret_ids(self):
        self.assertEqual(api._secret_id("1A"), "*1A")
        self.assertEqual(api._secret_id("*2f"), "*2f")
        for bad in ("", "zz", "1A/../x", "123456789"):
            with self.assertRaises(HTTPException):
                api._secret_id(bad)


if __name__ == "__main__":
    unittest.main()
