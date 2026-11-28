"""AI help on the Expenses review (db/finance_ai.py, routers/finance.py's
/suggest). Claude and DeepSeek are faked: these check what is sent, what is
accepted back, that DeepSeek answers when Claude can't, and that nothing
either says can set an amount, code or date unchecked.
Names, numbers and codes are made up."""
import json
import os
import unittest
from datetime import date
from decimal import Decimal
from unittest import mock

from db import claude, deepseek, finance_ai, finance_logic
from db.finance_messages import read_cash_lines, read_messages
from routers import finance as api

TODAY = date(2026, 11, 15)
CATEGORIES = [
    {"id": 1, "name": "Transport & fuel", "group": "operating", "is_active": True},
    {"id": 2, "name": "Airtime & SMS", "group": "operating", "is_active": True},
    {"id": 3, "name": "M-Pesa & bank charges", "group": "finance_tax", "is_active": True},
    {"id": 4, "name": "Network equipment", "group": "operating", "is_active": True},
    {"id": 9, "name": "Other", "group": "other", "is_active": True},
]
TILL = "QA1BC2DE4G Confirmed. Ksh500.00 paid to Sample Petroleum Limited.. on 14/10/26 at 1:40 PM."
PAYBILL_PHONE_ACCOUNT = ("QA1BC2DE3F Confirmed. Ksh1,946.00 sent to ACME SUPPLIES LIMITED for account 254700000001 "
                         "on 13/10/26 at 7:24 AM")
PAYBILL_CODE_ACCOUNT = "QA1BC2DE5H Confirmed. Ksh500.00 sent to SAMPLE BILLING for account smstopup on 2/11/26 at 6:14 PM"
SEND = "QA1BC2DE6J Confirmed. Ksh5,000.00 sent to JANE  DOE 0700000002 on 17/10/26 at 1:56 PM."
BANK = ("Dear SAMPLE OWNER, Transaction Ref: 20090000001 of KES 30,000.00 from A/c 1*****0001 "
        "to A/c 0*****9001 on 10/10/2026 is Completed Bank Ref: BXXXXXXXXXX01.")
ODD = ("Payment of KES 2,350.00 to SAMPLE HARDWARE LTD ref QZ9XY8WV7U on 03-11-2026 successful. "
       "Call 0700000005. Available balance KES 12,000.00.")


def review(messages, cash=""):
    return finance_logic.build_review(read_messages(messages, TODAY), read_cash_lines(cash), {}, set(), CATEGORIES)


class WhatIsSent(unittest.TestCase):
    def payload(self, messages, cash="", note=""):
        return finance_ai.build_request(review(messages, cash), note, CATEGORIES)

    def test_business_payees_are_sent(self):
        payload, ids = self.payload(f"{TILL}\n{PAYBILL_CODE_ACCOUNT}")
        self.assertEqual([p["payee"] for p in payload["payees"]], ["Sample Petroleum Limited", "SAMPLE BILLING"])
        self.assertEqual(payload["payees"][1]["account"], "smstopup")
        self.assertEqual(ids["p1"], "SAMPLE PETROLEUM LIMITED")

    def test_people_bank_transfers_and_cash_lines_are_sent_without_numbers(self):
        payload, _ = self.payload(f"{SEND}\n{BANK}", cash="lunch 300")
        self.assertEqual([(p["payee"], p["type"], p["is_person"]) for p in payload["payees"]],
                         [("JANE DOE", "send_money", True), (None, "bank_transfer", False), (None, "cash", False)])
        self.assertEqual(payload["payees"][2]["what_for"], "lunch")
        sent = json.dumps(payload)
        for private in ("0700000002", "9001"):
            self.assertNotIn(private, sent)

    def test_each_payment_to_a_person_is_asked_about_on_its_own(self):
        second_send = SEND.replace("QA1BC2DE6J", "QA1BC2DE6K").replace("5,000.00", "700.00")
        second_till = TILL.replace("QA1BC2DE4G", "QA1BC2DE4H")
        payload, ids = self.payload(f"{SEND}\n{second_send}\n{TILL}\n{second_till}")
        self.assertEqual([(p["payee"], len(p["payments"])) for p in payload["payees"]],
                         [("JANE DOE", 1), ("JANE DOE", 1), ("Sample Petroleum Limited", 2)])
        self.assertEqual(ids["p1"], "QA1BC2DE6J")
        self.assertEqual(ids["p3"], "SAMPLE PETROLEUM LIMITED")

    def test_past_choices_go_with_the_payee_and_as_examples_without_numbers(self):
        history = {"JANE DOE": [{"category": "Salaries", "kind": "operating", "payments": 3, "total": Decimal("9000"),
                                 "descriptions": ["Site visit, call 0712345678"]}]}
        examples = [{"payee": "JANE DOE", "category": "Salaries", "kind": "operating",
                     "description": "Labour 0712345678", "amount": Decimal("3000.00")}]
        payload, _ = finance_ai.build_request(review(SEND), "", CATEGORIES, history, examples)
        self.assertEqual(payload["payees"][0]["history"][0]["category"], "Salaries")
        self.assertEqual(payload["examples"][0]["amount"], "3000.00")
        self.assertNotIn("0712345678", json.dumps(payload))

    def test_a_nameless_bank_transfer_is_looked_up_by_its_masked_number(self):
        bank_phone = BANK.replace("0*****9001", "+254**8687")
        items = review(bank_phone)
        self.assertEqual(finance_ai.masked_accounts(items), ["+254**8687"])
        history = {"ACCOUNT +254**8687": [{"category": "Network equipment", "kind": "operating", "payments": 2,
                                           "total": Decimal("7000"), "descriptions": ["3 Nokia routers"],
                                           "known_as": ["A/c +254**8687", "Gibson Ndunge"]}]}
        payload, _ = finance_ai.build_request(items, "", CATEGORIES, history, [])
        sent = payload["payees"][0]["history"][0]
        self.assertEqual((sent["descriptions"], sent["known_as"]), (["3 Nokia routers"], ["Gibson Ndunge"]))
        self.assertNotIn("8687", json.dumps(payload))
        self.assertEqual(finance_ai.known_payees(items, history), {items[0]["group_key"]: "Gibson Ndunge"})

    def test_what_the_owner_typed_on_a_card_is_sent_and_only_narrows_the_question(self):
        items = review(f"{SEND}\n{TILL}\n{ODD}")
        payload, ids = finance_ai.build_request(items, "", CATEGORIES, what_for={"QA1BC2DE6J": "5 Nokia routers"},
                                                only="QA1BC2DE6J")
        self.assertEqual([p["what_for"] for p in payload["payees"]], ["5 Nokia routers"])
        self.assertEqual(payload["messages"], [])
        self.assertEqual(ids, {"p1": "QA1BC2DE6J"})

    def test_rule_filled_payments_are_sent_for_a_title_with_their_category(self):
        rules = {"SAMPLE PETROLEUM LIMITED": {"category_id": 1, "kind": "operating"}}
        items = finance_logic.build_review(read_messages(f"{TILL}\n{SEND}", TODAY), [], rules, set(), CATEGORIES)
        payload, ids = finance_ai.build_request(items, "", CATEGORIES)
        self.assertEqual([(t["payee"], t["category"]) for t in payload["titles"]],
                         [("Sample Petroleum Limited", "Transport & fuel")])
        self.assertEqual(ids["t1"], "QA1BC2DE4G")
        self.assertEqual(finance_ai.history_keys(items), ["JANE DOE", "SAMPLE PETROLEUM LIMITED"])
        # Asking again about one card leaves the titles alone.
        payload, _ = finance_ai.build_request(items, "", CATEGORIES, only="QA1BC2DE6J")
        self.assertEqual(payload["titles"], [])

    def test_invoice_lines_go_with_the_payment_without_numbers(self):
        paste = f"{PAYBILL_CODE_ACCOUNT}\nBulk SMS units KSh400.00 call 0712345678\n16% VAT KSh 64.00"
        payload, _ = self.payload(paste)
        self.assertEqual(payload["payees"][0]["details"][0], "Bulk SMS units KSh400.00 call [number removed]")

    def test_the_first_invoice_line_is_the_title_when_nothing_else_is(self):
        items = review(f"{SEND}\nBike chain and sprocket")
        rows, _ = finance_logic.build_rows_to_save(items, {"QA1BC2DE6J": {"category_id": 4}}, CATEGORIES, TODAY)
        self.assertEqual(rows[0]["description"], "Bike chain and sprocket")
        self.assertIsNone(rows[0]["tax"])

    def test_history_is_looked_up_for_named_payees_only(self):
        self.assertEqual(finance_ai.history_keys(review(f"{SEND}\n{BANK}\n{TILL}", cash="lunch 300")),
                         ["JANE DOE", "SAMPLE PETROLEUM LIMITED"])

    def test_an_account_that_is_a_phone_number_is_left_out(self):
        payload, _ = self.payload(PAYBILL_PHONE_ACCOUNT)
        self.assertIsNone(payload["payees"][0]["account"])
        self.assertNotIn("254700000001", json.dumps(payload))

    def test_unread_messages_go_without_phones_or_balances(self):
        payload, ids = self.payload(ODD)
        text = payload["messages"][0]["text"]
        self.assertNotIn("0700000005", text)
        self.assertNotIn("12,000", text)
        self.assertIn("2,350.00", text)
        self.assertEqual(ids["m1"], "message-0")

    def test_the_note_is_sent_without_phone_numbers(self):
        payload, _ = self.payload(TILL, note="Servco is fuel, call 0712345678 if unsure")
        self.assertNotIn("0712345678", payload["note"])
        self.assertIn("fuel", payload["note"])

    def test_names_of_accounts_are_not_sent(self):
        self.assertIsNone(finance_ai.ai_safe_account("Jane Doe"))
        self.assertEqual(finance_ai.ai_safe_account("550770"), "550770")


class WhatIsAcceptedBack(unittest.TestCase):
    IDS = {"p1": "SAMPLE PETROLEUM LIMITED", "p2": "SAMPLE BILLING|SMSTOPUP", "m1": "message-0"}

    def parse(self, reply):
        return finance_ai.parse_reply(json.dumps(reply), self.IDS, CATEGORIES)

    def test_a_listed_category_is_used(self):
        result = self.parse({"payees": [{"id": "p1", "category": "transport & fuel", "kind": "operating"}]})
        self.assertEqual(result["payees"]["SAMPLE PETROLEUM LIMITED"]["category_id"], 1)

    def test_an_invented_category_becomes_other_and_not_confident(self):
        result = self.parse({"payees": [{"id": "p1", "category": "Vehicle running costs", "confident": True}]})
        self.assertEqual(result["payees"]["SAMPLE PETROLEUM LIMITED"]["category_id"], 9)
        self.assertFalse(result["payees"]["SAMPLE PETROLEUM LIMITED"]["confident"])

    def test_why_and_confident_are_kept(self):
        result = self.parse({"payees": [{"id": "p1", "category": "Transport & fuel", "why": "19 past payments were fuel",
                                         "confident": True}]})
        self.assertEqual(result["payees"]["SAMPLE PETROLEUM LIMITED"]["why"], "19 past payments were fuel")
        self.assertTrue(result["payees"]["SAMPLE PETROLEUM LIMITED"]["confident"])

    def test_confident_must_be_a_real_true(self):
        result = self.parse({"payees": [{"id": "p1", "category": "Transport & fuel", "confident": "yes"}]})
        self.assertFalse(result["payees"]["SAMPLE PETROLEUM LIMITED"]["confident"])

    def test_the_schema_offers_only_the_listed_categories(self):
        schema = finance_ai.reply_schema(["Transport & fuel", "Other"])
        self.assertEqual(schema["properties"]["payees"]["items"]["properties"]["category"]["enum"],
                         ["Transport & fuel", "Other"])

    def test_a_strange_kind_becomes_operating(self):
        result = self.parse({"payees": [{"id": "p2", "category": "Airtime & SMS", "kind": "monthly"}]})
        self.assertEqual(result["payees"]["SAMPLE BILLING|SMSTOPUP"]["kind"], "operating")

    def test_a_title_for_an_unknown_id_or_empty_is_ignored(self):
        result = finance_ai.parse_reply(json.dumps({"titles": [{"id": "t1", "title": "SMS top-up"}, {"id": "t9", "title": "x"},
                                                               {"id": "t2", "title": "  "}]}),
                                        {"t1": "KEY1", "t2": "KEY2"}, CATEGORIES)
        self.assertEqual(result["titles"], {"KEY1": "SMS top-up"})

    def test_unknown_ids_are_ignored(self):
        self.assertEqual(self.parse({"payees": [{"id": "p7", "category": "Other"}]})["payees"], {})

    def test_a_reading_carries_a_listed_category_only(self):
        result = self.parse({"messages": [{"id": "m1", "amount_text": "2,350.00", "date_text": "03-11-2026",
                                           "code": "QZ9XY8WV7U", "category": "Network equipment", "kind": "capital",
                                           "description": "Hardware supplies"}]})
        self.assertEqual((result["readings"]["message-0"]["category_id"], result["readings"]["message-0"]["kind"]), (4, "capital"))
        self.assertEqual(result["readings"]["message-0"]["title"], "Hardware supplies")
        result = self.parse({"messages": [{"id": "m1", "amount_text": "2,350.00", "date_text": "03-11-2026",
                                           "code": "QZ9XY8WV7U", "category": "Hardware stuff"}]})
        self.assertIsNone(result["readings"]["message-0"]["category_id"])

    def test_a_reading_missing_a_part_is_dropped(self):
        result = self.parse({"messages": [{"id": "m1", "amount_text": "2,350.00", "date_text": None, "code": "QZ9XY8WV7U"}]})
        self.assertEqual(result["readings"], {})

    def test_text_that_is_not_json_is_a_bad_reply(self):
        with self.assertRaises(finance_ai.BadReply):
            finance_ai.parse_reply("Sure! Here are my suggestions", self.IDS, CATEGORIES)

    def test_a_json_fence_is_tolerated(self):
        result = finance_ai.parse_reply('```json\n{"payees": []}\n```', self.IDS, CATEGORIES)
        self.assertEqual(result["payees"], {})


class CheckingAReading(unittest.TestCase):
    GOOD = {"amount_text": "2,350.00", "date_text": "03-11-2026", "code": "QZ9XY8WV7U", "payee": "SAMPLE HARDWARE LTD"}

    def check(self, **changes):
        return finance_ai.verify_reading(ODD, dict(self.GOOD, **changes), TODAY)

    def test_a_reading_that_is_all_in_the_message_is_accepted(self):
        draft, why = self.check()
        self.assertIsNone(why)
        self.assertEqual((draft["amount"], draft["spent_on"], draft["reference"]),
                         (Decimal("2350.00"), date(2026, 11, 3), "QZ9XY8WV7U"))
        self.assertTrue(draft["ai_read"])

    def test_an_amount_not_in_the_message_is_refused(self):
        self.assertIsNone(self.check(amount_text="2,530.00")[0])

    def test_the_balance_is_in_the_message_but_part_of_a_number_is_not(self):
        # "350.00" is inside "2,350.00": not a number on its own.
        self.assertIsNone(self.check(amount_text="350.00")[0])

    def test_a_worked_out_amount_is_refused(self):
        self.assertIsNone(self.check(amount_text="2350")[0])

    def test_a_code_not_in_the_message_is_refused(self):
        self.assertIsNone(self.check(code="QZ9XY8WV7X")[0])

    def test_a_date_not_in_the_message_is_refused(self):
        self.assertIsNone(self.check(date_text="2026-11-03")[0])

    def test_a_future_date_is_refused(self):
        draft, _ = finance_ai.verify_reading(ODD.replace("03-11-2026", "03-12-2026"),
                                             dict(self.GOOD, date_text="03-12-2026"), TODAY)
        self.assertIsNone(draft)

    def test_date_forms_the_code_reads(self):
        for text, expected in (("5/11/26", date(2026, 11, 5)), ("05/11/2026", date(2026, 11, 5)),
                               ("5.11.2026", date(2026, 11, 5)), ("2026-11-05", date(2026, 11, 5)),
                               ("5 Nov 2026", date(2026, 11, 5)), ("5-Nov-26", date(2026, 11, 5))):
            self.assertEqual(finance_ai.read_date_text(text), expected, text)
        self.assertIsNone(finance_ai.read_date_text("31/02/2026"))

    def test_a_phone_number_is_taken_out_of_the_payee(self):
        draft, _ = self.check(payee="JANE DOE 0700000002")
        self.assertEqual(draft["payee"], "JANE DOE")


class SavingAReading(unittest.TestCase):
    def test_a_checked_reading_is_saved_with_its_own_amount_and_the_sparkle(self):
        items = review(ODD)
        key = items[0]["key"]
        reading = {"amount_text": "2,350.00", "date_text": "03-11-2026", "code": "QZ9XY8WV7U", "payee": None}
        choices = {key: {"category_id": 4, "ai_reading": reading}}
        updated, problems = finance_ai.apply_readings(items, choices, TODAY)
        self.assertEqual(problems, {})
        rows, rules = finance_logic.build_rows_to_save(updated, choices, CATEGORIES, TODAY)
        self.assertEqual((rows[0]["amount"], rows[0]["reference"], rows[0]["ai_suggested"]), (Decimal("2350.00"), "QZ9XY8WV7U", True))
        self.assertEqual(rules, {})

    def test_a_forged_reading_is_refused_on_save(self):
        items = review(ODD)
        choices = {items[0]["key"]: {"category_id": 4, "ai_reading": {
            "amount_text": "9,999.00", "date_text": "03-11-2026", "code": "QZ9XY8WV7U"}}}
        _, problems = finance_ai.apply_readings(items, choices, TODAY)
        self.assertIn(items[0]["key"], problems)

    def test_a_kept_ai_category_is_marked(self):
        items = review(TILL)
        rows, _ = finance_logic.build_rows_to_save(items, {"QA1BC2DE4G": {"category_id": 1, "ai_suggested": True}}, CATEGORIES, TODAY)
        self.assertTrue(rows[0]["ai_suggested"])


class TheCall(unittest.TestCase):
    TILL_REPLY = {"payees": [{"id": "p1", "category": "Transport & fuel", "kind": "operating", "description": "Generator fuel",
                              "why": "fuel station", "confident": True}],
                  "messages": [{"id": "m1", "amount_text": "2,350.00", "date_text": "03-11-2026", "code": "QZ9XY8WV7U",
                                "payee": None}]}

    def setUp(self):
        keys = mock.patch.object(finance_ai.claude, "is_configured", return_value=True)
        deepseek_key = mock.patch.object(finance_ai.deepseek, "is_configured", return_value=True)
        keys.start(), deepseek_key.start()
        self.addCleanup(keys.stop)
        self.addCleanup(deepseek_key.stop)

    def test_claude_answers_and_only_checked_readings_come_back(self):
        items = review(f"{TILL}\n{ODD}")
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(self.TILL_REPLY)) as ask, \
             mock.patch.object(finance_ai.deepseek, "chat") as chat:
            result = finance_ai.suggest(items, "fuel is for the generator", CATEGORIES, TODAY)
        self.assertEqual(ask.call_count, 1)
        chat.assert_not_called()
        self.assertEqual(result["source"], "Claude")
        self.assertIsNone(result["claude_failure"])
        self.assertEqual(result["payees"]["SAMPLE PETROLEUM LIMITED"]["description"], "Generator fuel")
        self.assertEqual(result["readings"]["message-1"]["amount"], Decimal("2350.00"))

    def test_deepseek_answers_when_claude_fails(self):
        with mock.patch.object(finance_ai.claude, "ask_json", side_effect=claude.ClaudeError("timeout")), \
             mock.patch.object(finance_ai.deepseek, "chat", return_value={"content": json.dumps(self.TILL_REPLY)}) as chat:
            result = finance_ai.suggest(review(TILL), "", CATEGORIES, TODAY)
        self.assertTrue(chat.call_args.kwargs["json_output"])
        self.assertEqual((result["source"], result["claude_failure"]), ("DeepSeek", "it took too long"))
        self.assertEqual(result["payees"]["SAMPLE PETROLEUM LIMITED"]["category_id"], 1)

    def test_deepseek_answers_when_claude_replies_with_garble(self):
        with mock.patch.object(finance_ai.claude, "ask_json", return_value="not json"), \
             mock.patch.object(finance_ai.deepseek, "chat", return_value={"content": json.dumps(self.TILL_REPLY)}):
            self.assertEqual(finance_ai.suggest(review(TILL), "", CATEGORIES, TODAY)["source"], "DeepSeek")

    def test_with_no_claude_key_deepseek_is_asked_straight_away(self):
        with mock.patch.object(finance_ai.claude, "is_configured", return_value=False), \
             mock.patch.object(finance_ai.claude, "ask_json") as ask, \
             mock.patch.object(finance_ai.deepseek, "chat", return_value={"content": json.dumps(self.TILL_REPLY)}):
            result = finance_ai.suggest(review(TILL), "", CATEGORIES, TODAY)
        ask.assert_not_called()
        self.assertEqual(result["source"], "DeepSeek")

    def test_both_failing_is_a_plain_message(self):
        with mock.patch.object(finance_ai.claude, "ask_json", side_effect=claude.ClaudeError("refused")), \
             mock.patch.object(finance_ai.deepseek, "chat", side_effect=deepseek.DeepSeekError("auth")):
            with self.assertRaises(finance_ai.Unavailable) as raised:
                finance_ai.suggest(review(TILL), "", CATEGORIES, TODAY)
        self.assertIn("Claude failed (it declined)", str(raised.exception))
        self.assertIn("DeepSeek failed (the key or the account's credit needs checking)", str(raised.exception))

    def test_a_reading_that_fails_the_check_is_left_out(self):
        reply = {"payees": [], "messages": [{"id": "m1", "amount_text": "2,400.00", "date_text": "03-11-2026",
                                             "code": "QZ9XY8WV7U", "payee": None}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            self.assertEqual(finance_ai.suggest(review(ODD), "", CATEGORIES, TODAY)["readings"], {})

    def test_no_call_when_there_is_nothing_to_ask(self):
        # Already saved: nothing to categorise or title.
        items = finance_logic.build_review(read_messages(TILL, TODAY), [], {}, {"QA1BC2DE4G"}, CATEGORIES)
        with mock.patch.object(finance_ai.claude, "ask_json") as ask, mock.patch.object(finance_ai.deepseek, "chat") as chat:
            finance_ai.suggest(items, "", CATEGORIES, TODAY)
        ask.assert_not_called()
        chat.assert_not_called()

    def test_a_rule_filled_payment_comes_back_with_a_title(self):
        rules = {"SAMPLE PETROLEUM LIMITED": {"category_id": 1, "kind": "operating"}}
        items = finance_logic.build_review(read_messages(TILL, TODAY), [], rules, set(), CATEGORIES)
        reply = {"payees": [], "messages": [], "titles": [{"id": "t1", "title": "Motorbike fuel"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            result = finance_ai.suggest(items, "", CATEGORIES, TODAY)
        self.assertEqual(result["titles"], {"QA1BC2DE4G": "Motorbike fuel"})


class PiecesThatBelongToAPayment(unittest.TestCase):
    """The AI may say an unread piece of the paste describes a payment; the
    app then attaches it and reads any tax itself."""
    NOTE_ABOVE = "Routers for the Mwiki site"
    DATED_LINE = "Invoice 19/11/2026 total KSh400 VAT KSh 64.00"

    def items(self):
        return review(f"{self.NOTE_ABOVE}\n{PAYBILL_CODE_ACCOUNT}\n{self.DATED_LINE}")

    def test_each_piece_says_which_payment_is_above_it(self):
        payload, ids = finance_ai.build_request(self.items(), "", CATEGORIES)
        self.assertEqual([(m["text"], m["comes_after"]) for m in payload["messages"]],
                         [(self.NOTE_ABOVE, None), (self.DATED_LINE, "p1")])

    def test_belongs_to_becomes_an_attachment_not_a_reading(self):
        ids = {"p1": "SAMPLE BILLING|SMSTOPUP", "t1": "QA1BC2DE4G", "m1": "message-0", "m2": "message-2"}
        reply = {"messages": [{"id": "m1", "belongs_to": "p1"}, {"id": "m2", "belongs_to": "t1", "amount_text": "400",
                                                                 "date_text": "19/11/2026", "code": "QZ9XY8WV7U"},
                              {"id": "m1", "belongs_to": "p9"}]}
        result = finance_ai.parse_reply(json.dumps(reply), ids, CATEGORIES)
        self.assertEqual(result["attachments"], {"message-0": "SAMPLE BILLING|SMSTOPUP", "message-2": "QA1BC2DE4G"})
        self.assertEqual(result["readings"], {})

    def test_on_save_the_piece_is_kept_and_its_tax_read_by_the_app(self):
        items = self.items()
        payment = next(i for i in items if i["status"] == "needs_category")
        attached = finance_ai.apply_attachments(items, {payment["key"]: {"attached": ["message-0", "message-2"]}})
        self.assertEqual(attached, {"message-0", "message-2"})
        self.assertEqual(payment["tax"], Decimal("64.00"))
        self.assertIn(self.NOTE_ABOVE, payment["source_message"])
        rows, _ = finance_logic.build_rows_to_save(items, {payment["key"]: {"category_id": 2}}, CATEGORIES, TODAY)
        self.assertEqual((len(rows), rows[0]["tax"]), (1, Decimal("64.00")))

    def test_only_unread_pieces_can_be_attached(self):
        items = review(f"{TILL}\n{SEND}")
        till, send = items
        finance_ai.apply_attachments(items, {till["key"]: {"attached": [send["key"], "message-9"]}})
        self.assertEqual(till["details"], [])


class MaskedNumbers(unittest.TestCase):
    def test_a_masked_number_matches_however_many_stars(self):
        import re
        from db import finance_expenses
        pattern = finance_expenses.masked_account_pattern("+254**8687")
        # PostgreSQL's regex syntax here is plain enough for Python's to agree.
        for text, expected in (("to A/c +254*****8687 on", True), ('vendor "+254**8687 Gibson"', True),
                               ("+254**86871", False), ("+254**1234", False)):
            self.assertEqual(bool(re.search(pattern, text)), expected, text)
        self.assertIsNone(finance_expenses.masked_account_pattern("Gibson"))


class Switch(unittest.TestCase):
    def test_off_unless_switched_on_and_a_key_is_set(self):
        for flag, anthropic_key, deepseek_key, expected in (("", "x", "x", False), ("true", "", "", False),
                                                            ("true", "x", "", True), ("true", "", "x", True)):
            with mock.patch.dict(os.environ, {"FINANCE_AI_ENABLED": flag, "ANTHROPIC_API_KEY": anthropic_key,
                                              "DEEPSEEK_API_KEY": deepseek_key}):
                self.assertEqual(finance_ai.is_enabled(), expected, (flag, anthropic_key, deepseek_key))


class SuggestEndpoint(unittest.TestCase):
    ADMIN = {"id": 1, "role": "admin"}

    def call(self):
        body = api.SuggestExpenses(messages=TILL, note="")
        with mock.patch.object(api, "_review", return_value=(review(TILL), CATEGORIES, TODAY)), \
             mock.patch.object(api.finance_expenses, "ai_context", return_value=({}, [])):
            return api.suggest_expenses(body, current_user=self.ADMIN)

    def test_switched_off_says_so_and_calls_nothing(self):
        with mock.patch.object(api.finance_ai, "is_enabled", return_value=False), \
             mock.patch.object(api.finance_ai, "suggest") as suggest:
            self.assertEqual(self.call(), {"enabled": False})
        suggest.assert_not_called()

    def test_no_ai_answering_is_a_plain_message_not_an_error(self):
        with mock.patch.object(api.finance_ai, "is_enabled", return_value=True), \
             mock.patch.object(api.finance_ai, "suggest", side_effect=finance_ai.Unavailable("Neither answered.")):
            result = self.call()
        self.assertEqual(result, {"enabled": True, "error": "Neither answered."})

    def test_the_past_choices_are_passed_on(self):
        history = {"SAMPLE PETROLEUM LIMITED": []}
        body = api.SuggestExpenses(messages=TILL, note="")
        with mock.patch.object(api.finance_ai, "is_enabled", return_value=True), \
             mock.patch.object(api, "_review", return_value=(review(TILL), CATEGORIES, TODAY)), \
             mock.patch.object(api.finance_expenses, "ai_context", return_value=(history, ["example"])) as context, \
             mock.patch.object(api.finance_ai, "suggest", return_value={"payees": {}, "readings": {}}) as suggest:
            api.suggest_expenses(body, current_user=self.ADMIN)
        context.assert_called_once_with(["SAMPLE PETROLEUM LIMITED"], [])
        self.assertEqual(suggest.call_args.args[4:], (history, ["example"], {}, None))



class MovingTheDay(unittest.TestCase):
    """The edit box may move the day an expense counts on (routers/finance.py,
    edit_expense); the amount and code still never change."""
    ADMIN = {"id": 1, "role": "admin"}

    def edit(self, **fields):
        body = api.ExpenseEdit(category_id=1, kind="operating", **fields)
        with mock.patch.object(api, "_categories", return_value=CATEGORIES), \
             mock.patch.object(api, "now_eat", return_value=mock.Mock(date=lambda: TODAY)), \
             mock.patch.object(api.finance_expenses, "update_expense", return_value=True) as update, \
             mock.patch.object(api.finance_expenses, "get_expense", return_value={}):
            api.edit_expense(7, body, current_user=self.ADMIN)
        return update.call_args.args[1]

    def test_a_new_day_is_saved(self):
        self.assertEqual(self.edit(spent_on=date(2026, 11, 9))["spent_on"], date(2026, 11, 9))

    def test_no_day_sent_leaves_it_alone(self):
        self.assertNotIn("spent_on", self.edit())

    def test_a_future_day_is_refused(self):
        with self.assertRaises(api.HTTPException) as raised:
            self.edit(spent_on=date(2026, 12, 1))
        self.assertEqual(raised.exception.status_code, 400)

    def edit_tax(self, tax):
        body = api.ExpenseEdit(category_id=1, kind="operating", tax=tax)
        with mock.patch.object(api, "_categories", return_value=CATEGORIES), \
             mock.patch.object(api.finance_expenses, "update_expense", return_value=True) as update, \
             mock.patch.object(api.finance_expenses, "get_expense", return_value={"amount": "6728.00"}):
            api.edit_expense(7, body, current_user=self.ADMIN)
        return update.call_args.args[1]

    def test_a_tax_is_saved_cleared_or_left_alone(self):
        self.assertEqual(self.edit_tax("928.00")["tax"], Decimal("928.00"))
        self.assertIsNone(self.edit_tax(None)["tax"])
        self.assertNotIn("tax", self.edit())

    def test_a_tax_above_the_amount_is_refused(self):
        with self.assertRaises(api.HTTPException) as raised:
            self.edit_tax("7000")
        self.assertEqual(raised.exception.status_code, 400)

    def test_the_day_is_editable_but_amount_and_code_are_not(self):
        from db import finance_expenses
        self.assertIn("spent_on", finance_expenses.EDITABLE_FIELDS)
        self.assertNotIn("amount", finance_expenses.EDITABLE_FIELDS)
        self.assertNotIn("reference", finance_expenses.EDITABLE_FIELDS)

if __name__ == "__main__":
    unittest.main()
