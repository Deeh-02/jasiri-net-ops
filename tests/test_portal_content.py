"""Portal content (db/portal_content.py, routers/portal.py, and
ppp_router.write_portal_file). No database and no router: both are mocked.
Run from the repo root:
  venv/bin/python -m unittest tests.test_portal_content -v
"""
import json
import unittest
from contextlib import contextmanager
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

from db import portal_content as portal
from db import ppp_router as router
from routers import portal as api

ANNOUNCEMENT = "📢 Lipa10WIFI is getting a new look! Your package & expiry date will not be affected."


class Clean(unittest.TestCase):
    def test_tidies_what_was_typed(self):
        content = portal.clean("  0769  606 070 ", " Hello\n  there ", [
            {"q": " Why slow? ", "a": "Line one  \r\nLine two\n"}, {"q": "", "a": "  "}])
        self.assertEqual(content, {"phone": "0769 606 070", "announcement": "Hello there",
                                   "faq": [{"q": "Why slow?", "a": "Line one\nLine two"}]})

    def test_empty_phone_and_faq_keep_the_built_in_ones(self):
        self.assertEqual(portal.clean("  ", "", []), {"phone": None, "announcement": "", "faq": []})

    def test_phone_numbers(self):
        # The page's rule: keep digits and "+", then ^(\+?254|0)\d{9}$, at most 20 characters.
        for good in ("0769 606 070", "0716419020", "0110 123 456", "+254 769 606 070", "+254769606070",
                     "254769606070", "0769-606-070"):
            self.assertEqual(portal.clean(good, "", [])["phone"], good)
        for bad in ("0769 606", "12345", "0769 606 07", "call me", "+255 769 606 070", "0769 606 070 ext 2",
                    "+254 (0) 769 606 070", "0769  606  070  call  now"):
            with self.assertRaises(portal.ContentError, msg=bad):
                portal.clean(bad, "", [])

    def test_announcement_limit_counts_like_the_page(self):
        portal.clean(None, "a" * 300, [])
        with self.assertRaises(portal.ContentError):
            portal.clean(None, "a" * 301, [])
        # An emoji is 2 in JavaScript, so 299 letters + one emoji is 301.
        self.assertEqual(portal.js_length("📢"), 2)
        with self.assertRaises(portal.ContentError):
            portal.clean(None, "a" * 299 + "📢", [])

    def test_a_question_needs_an_answer_and_the_other_way_round(self):
        with self.assertRaisesRegex(portal.ContentError, "no answer"):
            portal.clean(None, "", [{"q": "Why?", "a": ""}])
        with self.assertRaisesRegex(portal.ContentError, "no question"):
            portal.clean(None, "", [{"q": "", "a": "Because"}])

    def test_at_most_30_questions(self):
        portal.clean(None, "", [{"q": f"Q{i}", "a": "A"} for i in range(30)])
        with self.assertRaisesRegex(portal.ContentError, "at most 30"):
            portal.clean(None, "", [{"q": f"Q{i}", "a": "A"} for i in range(31)])

    def test_the_file_must_fit_the_router(self):
        with self.assertRaisesRegex(portal.ContentError, "bytes"):
            portal.clean(None, "", [{"q": f"Question {i}", "a": "x" * 200} for i in range(25)])

    def test_html_is_kept_as_text(self):
        content = portal.clean(None, "<b>Hi</b>", [{"q": "<script>x</script>", "a": "ok"}])
        self.assertEqual(content["announcement"], "<b>Hi</b>")


class Render(unittest.TestCase):
    def test_ascii_bytes_that_decode_back_to_the_text(self):
        data = portal.render({"phone": "0769 606 070", "announcement": ANNOUNCEMENT,
                              "faq": [{"q": "Contact?", "a": "Call\nWe're 24/7."}]})
        data.decode("ascii")
        self.assertEqual(json.loads(data), {"phone": "0769 606 070", "announcement": ANNOUNCEMENT,
                                            "faq": [{"q": "Contact?", "a": "Call\nWe're 24/7."}]})
        self.assertTrue(data.startswith(b'{"phone":'))

    def test_same_content_same_bytes(self):
        a = portal.render({"faq": [{"a": "B", "q": "A"}], "announcement": "x", "phone": "0700 111 222"})
        b = portal.render({"phone": "0700 111 222", "announcement": "x", "faq": [{"q": "A", "a": "B"}]})
        self.assertEqual(a, b)

    def test_left_out_keys(self):
        self.assertEqual(portal.render({"phone": None, "announcement": "", "faq": []}), b'{"announcement":""}')

    def test_the_seeded_announcement_matches_the_routers_file(self):
        with open("migrations/0053_portal_content.sql", encoding="utf-8") as f:
            self.assertIn(ANNOUNCEMENT, f.read())

    def test_the_starting_values_pass_the_pages_rules_and_fit_the_router(self):
        with open("migrations/0054_portal_content_starting_values.sql", encoding="utf-8") as f:
            sql = f.read()
        faq = json.loads(sql.split("$faq$")[1])
        announcement = sql.split("$ann$")[1]
        self.assertEqual([item["q"] for item in faq], [
            "What is your contact number and how can I reach you?", "Why is the WiFi on my side slow?",
            "My internet stopped working. What should I do?"])
        self.assertEqual(announcement, ANNOUNCEMENT)
        content = portal.clean("0769 606 070", announcement, faq)
        self.assertEqual(content["faq"], faq)          # nothing is changed by the tidying
        self.assertLess(len(portal.render(content)), portal.MAX_BYTES)
        # Never overwrites a save from Ops.
        for guard in ("updated_by IS NULL", "phone IS NULL", "faq = '[]'::jsonb"):
            self.assertIn(guard, sql)


# What the CCR2004 (RouterOS 7.24.2) printed for hotspot-new/content.json.
REAL_ID = "**3LEEUibAIhStcBK867ECFAjSte5a49JmyBhccRi"


class PortalFile(unittest.TestCase):
    def test_only_the_file_paths_needed(self):
        self.assertTrue(router.allowed("GET", "file"))
        self.assertTrue(router.allowed("PUT", "file"))
        self.assertTrue(router.allowed("PATCH", "file/*1F"))
        for method, path in (("DELETE", "file/*1F"), ("POST", "file/add"), ("PATCH", "file"),
                             ("GET", "file/../system"), ("POST", "tool/fetch"),
                             ("DELETE", f"file/{REAL_ID}"), ("PATCH", "file/**3LEE/../x"),
                             ("PATCH", "file/**3LEE?name=x"), ("PATCH", "file/***3LEE"),
                             ("PATCH", "file/3LEE"), ("PATCH", "file/**3LEE.json")):
            self.assertFalse(router.allowed(method, path), (method, path))

    def test_the_real_routeros_7_24_file_id_is_allowed(self):
        self.assertTrue(router.allowed("PATCH", f"file/{REAL_ID}"))
        self.assertTrue(router.allowed("PATCH", f"file/{REAL_ID[1:]}"))      # single star too
        # The PPPoE paths keep their hex-only rule.
        self.assertFalse(router.allowed("PATCH", f"ppp/secret/{REAL_ID}"))
        self.assertFalse(router.allowed("DELETE", f"ppp/active/{REAL_ID}"))

    def test_updates_the_file_by_its_real_id(self):
        calls = []

        def call(method, path, body=None, params=None):
            calls.append((method, path, body))
            if method == "GET":
                return [{".id": REAL_ID, "name": "hotspot-new/content.json"}]
        with mock.patch.object(router, "_call", side_effect=call):
            self.assertEqual(router.write_portal_file('{"announcement":""}'), "updated")
        self.assertEqual(calls[1], ("PATCH", f"file/{REAL_ID}", {"contents": '{"announcement":""}'}))

    def test_file_writes_touch_only_the_portal_file(self):
        # Checked before anything is sent, so no router settings are needed.
        for method, path, body in (("PATCH", f"file/{REAL_ID}", {"contents": "x", "name": "flash/x"}),
                                   ("PATCH", f"file/{REAL_ID}", {}),
                                   ("PUT", "file", {"name": "flash/autorun.rsc", "contents": "x"}),
                                   ("PUT", "file", {"name": "hotspot-new/content.json"})):
            with self.assertRaises(router.NotAllowed, msg=(method, body)):
                router._call(method, path, body=body)

    def test_two_files_with_the_name_is_not_guessed(self):
        calls = []

        def call(method, path, body=None, params=None):
            calls.append(method)
            if method == "GET":
                return [{".id": REAL_ID, "name": "hotspot-new/content.json"},
                        {".id": "*7", "name": "hotspot-new/content.json"}]
        with mock.patch.object(router, "_call", side_effect=call):
            with self.assertRaises(router.PppRouterError):
                router.write_portal_file("{}")
        self.assertEqual(calls, ["GET"])

    def test_updates_the_file_when_it_is_there(self):
        calls = []

        def call(method, path, body=None, params=None):
            calls.append((method, path, body, params))
            if method == "GET":
                return [{".id": "*9", "name": "hotspot-new/content.json.bak"},
                        {".id": "*7", "name": "hotspot-new/content.json"}]
        with mock.patch.object(router, "_call", side_effect=call):
            self.assertEqual(router.write_portal_file('{"announcement":""}'), "updated")
        self.assertEqual(calls[0][3]["name"], "hotspot-new/content.json")
        self.assertEqual(calls[1][:3], ("PATCH", "file/*7", {"contents": '{"announcement":""}'}))

    def test_creates_it_when_it_is_not(self):
        calls = []

        def call(method, path, body=None, params=None):
            calls.append((method, path, body))
            return [] if method == "GET" else {"ret": "*8"}
        with mock.patch.object(router, "_call", side_effect=call):
            self.assertEqual(router.write_portal_file("{}"), "created")
        self.assertEqual(calls[1], ("PUT", "file", {"name": "hotspot-new/content.json", "contents": "{}"}))


class FakeCursor:
    def __init__(self, row=None, fail=False):
        self.row, self.fail, self.executed = row, fail, []

    def execute(self, sql, args=None):
        if self.fail:
            raise RuntimeError("relation portal_content does not exist")
        self.executed.append((sql, args))

    def fetchone(self):
        return self.row


def fake_db(cursor):
    @contextmanager
    def db_cursor():
        yield mock.MagicMock(), cursor
    return db_cursor


class Push(unittest.TestCase):
    def run_push(self, side_effect):
        cursor = FakeCursor()
        with mock.patch.object(portal, "db_cursor", fake_db(cursor)), \
                mock.patch.object(router, "write_portal_file", side_effect=side_effect):
            result = portal.push(b'{"announcement":""}')
        return result, cursor.executed[-1][1]

    def test_ok(self):
        result, recorded = self.run_push(lambda contents: "updated")
        self.assertTrue(result["ok"])
        self.assertEqual(recorded, (True, "File updated on the router."))

    def test_a_refusal_is_recorded_not_raised(self):
        result, recorded = self.run_push(router.PppRouterError("The CCR2004 said: not enough permissions (9)", 403))
        self.assertFalse(result["ok"])
        self.assertIn("ftp", result["detail"])
        self.assertIn("10-minute", result["detail"])
        self.assertFalse(recorded[0])

    def test_not_set_up(self):
        result, _ = self.run_push(router.PppRouterNotSetUp("PPP_ROUTER_URL"))
        self.assertFalse(result["ok"])
        self.assertIn("PPP_ROUTER_URL", result["detail"])

    def test_our_own_refusal_names_the_method_and_path(self):
        result, recorded = self.run_push(router.NotAllowed("PATCH file/odd-id"))
        self.assertFalse(result["ok"])
        self.assertIn("PATCH file/odd-id", result["detail"])
        self.assertIn("Ops", result["detail"])
        self.assertNotIn("ftp", result["detail"])
        self.assertIn("10-minute", result["detail"])
        self.assertFalse(recorded[0])

    def test_a_bug_still_does_not_raise(self):
        result, _ = self.run_push(KeyError("x"))
        self.assertFalse(result["ok"])


class Editor(unittest.TestCase):
    def test_faq_comes_back_question_first(self):
        # Postgres jsonb stores {"q", "a"} as {"a", "q"}; the editor compares
        # what's typed with what's saved, so the order must not flip.
        row = ("0769 606 070", ANNOUNCEMENT, [{"a": "Call us.", "q": "How do I reach you?"}],
               None, None, None, None, None)
        with mock.patch.object(portal, "db_cursor", fake_db(FakeCursor(row))), \
                mock.patch.object(router, "configured", return_value=True):
            data = portal.for_editor()
        self.assertEqual(data["faq"], [{"q": "How do I reach you?", "a": "Call us."}])
        self.assertEqual([list(item) for item in data["faq"]], [["q", "a"]])


class Routes(unittest.TestCase):
    def setUp(self):
        import main
        self.client = TestClient(main.app)

    def test_public_file_needs_no_login(self):
        with mock.patch.object(portal, "file_bytes", return_value=b'{"announcement":"Hi"}'):
            response = self.client.get("/portal/content.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b'{"announcement":"Hi"}')
        self.assertTrue(response.headers["content-type"].startswith("application/json"))

    def test_the_file_reads_the_saved_row(self):
        row = (None, ANNOUNCEMENT, [], None, None, None, None, None)
        with mock.patch.object(portal, "db_cursor", fake_db(FakeCursor(row))):
            response = self.client.get("/portal/content.json")
        self.assertEqual(json.loads(response.content), {"announcement": ANNOUNCEMENT})

    def test_a_database_problem_is_503_never_a_blank_file(self):
        with mock.patch.object(portal, "db_cursor", fake_db(FakeCursor(fail=True))):
            response = self.client.get("/portal/content.json")
        self.assertEqual(response.status_code, 503)

    def test_editing_needs_the_permission(self):
        with mock.patch.object(api, "user_has_permission", return_value=False):
            with self.assertRaises(HTTPException) as e:
                api.require_portal_editor({"id": 5, "role": "technician"})
        self.assertEqual(e.exception.status_code, 403)
        # No login at all: refused before anything is read.
        self.assertIn(self.client.put("/portal/content", json={}).status_code, (401, 403))
        self.assertIn(self.client.get("/portal/content").status_code, (401, 403))

    def test_save_then_push_and_a_failed_push_keeps_the_save(self):
        body = api.PortalContent(phone="0769 606 070", announcement="Hi", faq=[api.FaqItem(q="Q", a="A")])
        with mock.patch.object(portal, "save", return_value=b"{}") as save, \
                mock.patch.object(portal, "push", return_value={"ok": False, "detail": "nope"}) as push, \
                mock.patch.object(portal, "for_editor", return_value={"announcement": "Hi"}):
            result = api.save_content(body, {"id": 3, "role": "admin"})
        save.assert_called_once_with("0769 606 070", "Hi", [{"q": "Q", "a": "A"}], 3)
        push.assert_called_once_with(b"{}")
        self.assertEqual(result["pushed"], {"ok": False, "detail": "nope"})

    def test_invalid_content_is_400_and_nothing_is_pushed(self):
        body = api.PortalContent(phone="12345")
        with mock.patch.object(portal, "push") as push, mock.patch.object(portal, "db_cursor") as db:
            with self.assertRaises(HTTPException) as e:
                api.save_content(body, {"id": 3, "role": "admin"})
        self.assertEqual(e.exception.status_code, 400)
        push.assert_not_called()
        db.assert_not_called()


if __name__ == "__main__":
    unittest.main()
