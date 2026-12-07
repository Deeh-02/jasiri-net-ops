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
from db.finance_messages import read_cash_lines, read_messages, read_paste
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


def review(messages, cash="", mode="ai"):
    """The review of a paste as the page gets it, in "ai" mode unless said:
    everything the app can't read is left for the AI."""
    message_items, cash_items = read_paste(messages, TODAY, mode)
    return finance_logic.build_review(message_items, cash_items + read_cash_lines(cash), {}, set(), CATEGORIES)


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
        self.assertEqual(payload["pieces"], [])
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
        payload, _ = finance_ai.build_request(review(paste, mode="manual"), "", CATEGORIES)
        self.assertEqual(payload["payees"][0]["details"][0], "Bulk SMS units KSh400.00 call [number removed]")

    def test_the_first_invoice_line_is_the_title_when_nothing_else_is(self):
        items = review(f"{SEND}\nBike chain and sprocket", mode="manual")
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

    def test_unread_pieces_go_without_phones_or_balances(self):
        payload, ids = self.payload(ODD)
        text = payload["pieces"][0]["text"]
        self.assertNotIn("0700000005", text)
        self.assertNotIn("12,000", text)
        self.assertIn("2,350.00", text)
        self.assertEqual(ids["f1"], "message-0")

    def test_the_note_is_sent_without_phone_numbers(self):
        payload, _ = self.payload(TILL, note="Servco is fuel, call 0712345678 if unsure")
        self.assertNotIn("0712345678", payload["note"])
        self.assertIn("fuel", payload["note"])

    def test_payments_already_saved_are_shown_with_how_they_were_saved(self):
        # "14 Nokia routers" over two receipts, one saved before as "6 Nokia
        # routers": the AI must see that to title the new one "8 ...".
        saved = {"QA1BC2DE4G": {"title": "6 Nokia routers", "category": "Network equipment", "voided": False}}
        items = finance_logic.build_review(read_messages(f"{TILL}\n{SEND}", TODAY), [], {}, saved, CATEGORIES)
        payload, ids = finance_ai.build_request(items, "", CATEGORIES)
        self.assertEqual([(s["amount"], s["saved_as"], s["category"]) for s in payload["already_saved"]],
                         [("500.00", "6 Nokia routers", "Network equipment")])
        self.assertEqual(len(payload["payees"]), 1)
        self.assertNotIn("QA1BC2DE4G", ids.values())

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

    def test_a_found_expense_keeps_its_quotes_and_a_listed_category_only(self):
        ids = {"f1": "message-0", "f2": "message-1"}
        reply = {"found": [{"pieces": ["f1", "f2", "f9"], "amount_text": "1,500", "date_text": "yesterday",
                            "code": None, "method": "cash", "payee": "Derrick", "description": "Motorbike fuel",
                            "category": "Transport & fuel", "kind": "operating", "question": None},
                           {"pieces": ["f2"], "amount_text": None, "category": "Made up", "question": "How much?"},
                           {"pieces": ["f7"], "amount_text": "100"}]}
        found = finance_ai.parse_reply(json.dumps(reply), ids, CATEGORIES)["found"]
        self.assertEqual(len(found), 2)
        self.assertEqual((found[0]["pieces"], found[0]["amount_text"], found[0]["category_id"], found[0]["title"]),
                         (["message-0", "message-1"], "1,500", 1, "Motorbike fuel"))
        self.assertEqual((found[1]["category_id"], found[1]["question"]), (None, "How much?"))

    def test_attach_and_ignore_point_at_known_pieces_and_payments_only(self):
        ids = {"p1": "SAMPLE BILLING|SMSTOPUP", "t1": "QA1BC2DE4G", "f1": "message-0", "f2": "message-2", "f3": "message-3"}
        reply = {"attach": [{"piece": "f1", "to": "p1"}, {"piece": "f2", "to": "t1"}, {"piece": "f3", "to": "p9"},
                            {"piece": "f9", "to": "p1"}],
                 "ignore": [{"piece": "f3", "why": "A greeting"}]}
        result = finance_ai.parse_reply(json.dumps(reply), ids, CATEGORIES)
        self.assertEqual(result["attachments"], {"message-0": "SAMPLE BILLING|SMSTOPUP", "message-2": "QA1BC2DE4G"})
        self.assertEqual(result["ignored"], {"message-3": "A greeting"})

    def test_text_that_is_not_json_is_a_bad_reply(self):
        with self.assertRaises(finance_ai.BadReply):
            finance_ai.parse_reply("Sure! Here are my suggestions", self.IDS, CATEGORIES)

    def test_a_json_fence_is_tolerated(self):
        result = finance_ai.parse_reply('```json\n{"payees": []}\n```', self.IDS, CATEGORIES)
        self.assertEqual(result["payees"], {})


class CheckingWhatTheAIFound(unittest.TestCase):
    """Every figure the AI found must be the owner's own words, read by the app."""
    TODAY = date(2026, 11, 28)   # a Saturday
    TEXT = "gave Derrick 1,500 cash for fuel yesterday, paid KPLC 2k token on Monday"

    def check(self, **found):
        return finance_ai.verify_found(dict({"amount_text": "1,500"}, **found), self.TEXT, self.TODAY, date(2026, 11, 20))

    def test_an_amount_written_in_the_text_is_read_by_the_app(self):
        self.assertEqual(self.check()[0]["amount"], Decimal("1500"))
        self.assertEqual(self.check(amount_text="2k")[0]["amount"], Decimal("2000"))

    def test_an_amount_not_written_is_refused(self):
        # "2" is only there as part of "2k": never KSh 2.
        for quote in ("1,600", "1500", "2000", "500", "2"):
            self.assertIsNone(self.check(amount_text=quote)[0], quote)

    def test_a_small_bare_number_is_kept_with_a_warning(self):
        draft, _ = finance_ai.verify_found({"amount_text": "5"}, "5 Nokia routers", self.TODAY, self.TODAY)
        self.assertEqual(draft["amount"], Decimal("5"))
        self.assertIn("count", draft["warnings"][0])

    def test_days_in_words_are_turned_into_dates_by_the_app(self):
        self.assertEqual(self.check(date_text="yesterday")[0]["spent_on"], date(2026, 11, 27))
        self.assertEqual(self.check(date_text="Monday")[0]["spent_on"], date(2026, 11, 23))
        self.assertIsNone(self.check(date_text="Tuesday")[0])            # not in the text
        self.assertEqual(self.check()[0]["spent_on"], date(2026, 11, 20))  # none said: the box's day

    def test_day_words_the_app_reads(self):
        today = self.TODAY
        for words, expected in (("today", today), ("leo", today), ("jana", date(2026, 11, 27)),
                                ("juzi", date(2026, 11, 26)), ("last friday", date(2026, 11, 27)),
                                ("Saturday", today), ("jumatatu", date(2026, 11, 23)), ("5 Nov", date(2026, 11, 5)),
                                ("5/12", date(2025, 12, 5)), ("19/11/26", date(2026, 11, 19))):
            self.assertEqual(finance_ai.resolve_day(words, today), expected, words)
        self.assertIsNone(finance_ai.resolve_day("sometime", today))

    def test_amount_forms_the_app_reads(self):
        for text, expected in (("1,500", 1500), ("KSh 400", 400), ("ksh400", 400), ("1500/=", 1500), ("2.5k", 2500)):
            self.assertEqual(finance_ai.read_amount(text), Decimal(expected), text)
        self.assertIsNone(finance_ai.read_amount("about 2 thousand"))

    def test_a_code_must_be_in_the_text(self):
        draft, _ = finance_ai.verify_found({"amount_text": "2,350.00", "code": "QZ9XY8WV7U"}, ODD, TODAY, TODAY)
        self.assertEqual((draft["reference"], draft["method"]), ("QZ9XY8WV7U", "mpesa"))
        self.assertIsNone(finance_ai.verify_found({"amount_text": "2,350.00", "code": "QZ9XY8WV7X"}, ODD, TODAY, TODAY)[0])

    def test_a_future_day_is_refused(self):
        self.assertIsNone(finance_ai.verify_found({"amount_text": "100", "date_text": "30/11/2026"},
                                                  "paid 100 on 30/11/2026", self.TODAY, self.TODAY)[0])

    def test_a_phone_number_is_taken_out_of_the_payee(self):
        self.assertEqual(self.check(payee="Derrick 0700000002")[0]["payee"], "Derrick")


class SavingWhatTheAIFound(unittest.TestCase):
    PASTE = "gave Derrick 1,500 cash for fuel yesterday\nFare to Mwiki"

    def test_a_found_expense_is_checked_again_and_saved_on_its_day(self):
        items = review(self.PASTE)
        choices = {"found-1": {"category_id": 1, "found": {"pieces": ["message-0"], "amount_text": "1,500",
                                                            "date_text": "yesterday", "method": "cash"}}}
        updated, problems = finance_ai.apply_found(items, choices, TODAY, TODAY)
        self.assertEqual(problems, {})
        rows, rules = finance_logic.build_rows_to_save(updated, choices, CATEGORIES, TODAY)
        self.assertEqual((rows[0]["amount"], rows[0]["spent_on"], rows[0]["method"], rows[0]["ai_suggested"]),
                         (Decimal("1500"), date(2026, 11, 14), "cash", True))
        self.assertEqual(rules, {})

    def test_the_owners_answer_counts_as_their_own_words(self):
        items = review(self.PASTE)
        found = {"pieces": ["message-1"], "amount_text": "300", "answer": "300"}
        updated, problems = finance_ai.apply_found(items, {"found-1": {"category_id": 1, "found": found}}, TODAY, TODAY)
        self.assertEqual(problems, {})
        self.assertEqual(updated[-1]["amount"], Decimal("300"))

    def test_a_forged_amount_or_piece_is_refused_on_save(self):
        items = review(self.PASTE)
        for found in ({"pieces": ["message-0"], "amount_text": "9,999"},
                      {"pieces": ["message-7"], "amount_text": "1,500"}):
            _, problems = finance_ai.apply_found(items, {"found-1": {"category_id": 1, "found": found}}, TODAY, TODAY)
            self.assertIn("found-1", problems)

    def test_a_kept_ai_category_is_marked(self):
        items = review(TILL)
        rows, _ = finance_logic.build_rows_to_save(items, {"QA1BC2DE4G": {"category_id": 1, "ai_suggested": True}}, CATEGORIES, TODAY)
        self.assertTrue(rows[0]["ai_suggested"])


class TheCall(unittest.TestCase):
    TILL_REPLY = {"payees": [{"id": "p1", "category": "Transport & fuel", "kind": "operating", "description": "Generator fuel",
                              "why": "fuel station", "confident": True}],
                  "found": [{"pieces": ["f1"], "amount_text": "2,350.00", "date_text": "03-11-2026", "code": "QZ9XY8WV7U",
                             "method": None, "payee": None, "description": "Hardware", "category": "Network equipment",
                             "kind": "operating", "question": None}]}

    def setUp(self):
        keys = mock.patch.object(finance_ai.claude, "is_configured", return_value=True)
        deepseek_key = mock.patch.object(finance_ai.deepseek, "is_configured", return_value=True)
        keys.start(), deepseek_key.start()
        self.addCleanup(keys.stop)
        self.addCleanup(deepseek_key.stop)

    def test_claude_answers_and_only_checked_finds_come_back(self):
        items = review(f"{TILL}\n{ODD}")
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(self.TILL_REPLY)) as ask, \
             mock.patch.object(finance_ai.deepseek, "chat") as chat:
            result = finance_ai.suggest(items, "", CATEGORIES, TODAY)
        self.assertEqual(ask.call_count, 1)
        chat.assert_not_called()
        self.assertEqual(result["source"], "Claude")
        self.assertIsNone(result["claude_failure"])
        self.assertEqual(result["payees"]["SAMPLE PETROLEUM LIMITED"]["description"], "Generator fuel")
        self.assertEqual((result["found"][0]["key"], result["found"][0]["amount"], result["found"][0]["reference"]),
                         ("found-1", Decimal("2350.00"), "QZ9XY8WV7U"))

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

    def test_a_find_whose_amount_fails_the_check_becomes_a_question(self):
        reply = {"found": [{"pieces": ["f1"], "amount_text": "2,400.00", "date_text": "03-11-2026"},
                           {"pieces": ["f1"], "amount_text": None, "question": "How much was it?"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            found = finance_ai.suggest(review(ODD), "", CATEGORIES, TODAY)["found"]
        self.assertEqual([(f["key"], f["amount"], f["question"], f["spent_on"]) for f in found],
                         [("found-1", None, "How much was it? (The AI read \u201c2,400.00\u201d.)", date(2026, 11, 3)),
                          ("found-2", None, "How much was it?", None)])

    def test_a_day_the_app_cant_read_counts_on_the_default_day_with_a_warning(self):
        items = review("paid fundi 1,200 sometime around mid-month")
        reply = {"found": [{"pieces": ["f1"], "amount_text": "1,200", "date_text": "around mid-month", "code": "QQQ1234567"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            found = finance_ai.suggest(items, "", CATEGORIES, TODAY, default_day=date(2026, 11, 14))["found"]
        self.assertEqual((found[0]["amount"], found[0]["spent_on"], found[0]["date_text"], found[0]["code"]),
                         (Decimal("1200"), date(2026, 11, 14), None, None))
        self.assertEqual(len(found[0]["warnings"]), 2)

    def test_so_much_each_is_multiplied_by_the_app(self):
        items = review("paid 3 fundis 500 each for trenching yesterday")
        reply = {"found": [{"pieces": ["f1"], "amount_text": "500", "count_text": "3", "date_text": "yesterday"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            found = finance_ai.suggest(items, "", CATEGORIES, TODAY)["found"]
        self.assertEqual((found[0]["amount"], found[0]["spent_on"]), (Decimal("1500"), date(2026, 11, 14)))
        # A count that isn't written is not taken.
        draft, why = finance_ai.verify_found({"amount_text": "500", "count_text": "4"}, "3 fundis 500 each", TODAY, TODAY)
        self.assertEqual((draft, why), (None, "That count isn't in what was pasted."))

    def test_a_count_with_nothing_saying_each_leaves_the_amount_as_the_total(self):
        items = review("bought 2 routers 6,000 today")
        reply = {"found": [{"pieces": ["f1"], "amount_text": "6,000", "count_text": "2", "date_text": "today"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            found = finance_ai.suggest(items, "", CATEGORIES, TODAY)["found"]
        self.assertEqual((found[0]["amount"], found[0]["count_text"]), (Decimal("6000"), None))
        self.assertIn("taken as the total", found[0]["warnings"][0])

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

    def test_a_nameless_transfer_gets_who_was_paid_from_the_paste_then_history(self):
        # A rule already gives this number's category; the owner wrote who it was.
        bank_phone = BANK.replace("0*****9001", "+254**8687")
        rules = {"BANK TO M-PESA +254**8687": {"category_id": 4, "kind": "operating"}}
        items = finance_logic.build_review(read_paste(f"{bank_phone}\npaid Gibson Ndunge\n6 Nokia Routers", TODAY, "ai")[0],
                                           [], rules, set(), CATEGORIES)
        payment = next(i for i in items if i["status"] in ("ready", "needs_category"))
        history = {"ACCOUNT +254**8687": [{"category": "Network equipment", "kind": "operating", "payments": 1,
                                           "total": Decimal("5000"), "descriptions": [], "known_as": ["Gibson"]}]}
        key = finance_ai.row_key(payment)
        short_id = "t1" if payment["status"] == "ready" else "p1"
        def ask(payee):
            entry = ({"id": "t1", "title": "6 Nokia routers", "payee": payee} if short_id == "t1" else
                     {"id": "p1", "category": "Network equipment", "kind": "capital", "description": "6 Nokia routers",
                      "payee": payee, "why": "x", "confident": True})
            reply = {"payees": [entry] if short_id == "p1" else [], "titles": [entry] if short_id == "t1" else [],
                     "found": [], "attach": [{"piece": "f1", "to": short_id}, {"piece": "f2", "to": short_id}], "ignore": []}
            with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
                return finance_ai.suggest(items, "", CATEGORIES, TODAY, history)
        self.assertEqual(ask("Gibson Ndunge")["paid_to"], {key: "Gibson Ndunge"})
        self.assertEqual(ask(None)["paid_to"], {key: "Gibson"})

    def test_a_name_the_message_gives_is_never_replaced(self):
        reply = {"payees": [{"id": "p1", "category": "Other", "kind": "operating", "description": None,
                             "payee": "Someone Else", "why": "x", "confident": False}],
                 "titles": [], "found": [], "attach": [], "ignore": []}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            self.assertEqual(finance_ai.suggest(review(SEND), "", CATEGORIES, TODAY)["paid_to"], {})


class PiecesThatBelongToAPayment(unittest.TestCase):
    """The AI may say an unread piece of the paste describes a payment; the
    app then attaches it and reads any tax itself."""
    NOTE_ABOVE = "Routers for the Mwiki site"
    DATED_LINE = "Invoice 19/11/2026 total KSh400 VAT KSh 64.00"

    def items(self):
        return review(f"{self.NOTE_ABOVE}\n{PAYBILL_CODE_ACCOUNT}\n{self.DATED_LINE}")

    def test_each_piece_says_which_payment_is_above_it(self):
        payload, ids = finance_ai.build_request(self.items(), "", CATEGORIES)
        self.assertEqual([(m["text"], m["comes_after"]) for m in payload["pieces"]],
                         [(self.NOTE_ABOVE, None), (self.DATED_LINE, "p1")])

    def test_the_lines_under_a_payment_are_on_the_payment_too(self):
        payload, _ = finance_ai.build_request(self.items(), "", CATEGORIES)
        self.assertEqual(payload["payees"][0]["lines_below"], [self.DATED_LINE])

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


class ReadingAmountsAndDays(unittest.TestCase):
    """The app's own reading of what the AI quotes."""

    def test_amounts_however_written(self):
        for text, value in (("500 bob", 500), ("2,000/-", 2000), ("Sh. 300", 300), ("Ksh.500", 500), ("1.5k", 1500),
                            ("2 thao", 2000), ("15 thousand", 15000), ("ngiri mbili", 2000), ("thao mbili", 2000),
                            ("elfu mbili mia tano", 2500), ("mia tano na hamsini", 550), ("elfu 2", 2000),
                            ("two thousand five hundred", 2500), ("a thousand", 1000)):
            self.assertEqual(finance_ai.read_amount(text), Decimal(value), text)

    def test_unclear_words_are_not_guessed(self):
        # 15,000 or 10,005: the owner is asked instead.
        for text in ("elfu kumi na tano", "some money", "300 only"):
            self.assertIsNone(finance_ai.read_amount(text), text)

    def test_a_comma_after_a_number_is_punctuation(self):
        self.assertTrue(finance_ai._quoted("1000", "fuel 1000, airtime 500"))
        self.assertFalse(finance_ai._quoted("1", "fuel 1,500"))
        self.assertFalse(finance_ai._quoted("2", "fuel 2k"))
        self.assertTrue(finance_ai._quoted("ngiri mbili", "nilipeana ngiri  mbili kwa transport"))

    def test_days_however_said(self):
        today = date(2026, 11, 29)  # a Sunday
        for text, day in (("the 20th", date(2026, 11, 20)), ("tarehe 18", date(2026, 11, 18)),
                          ("the 30th", date(2026, 10, 30)), ("Nov 21", date(2026, 11, 21)),
                          ("November 21st", date(2026, 11, 21)), ("last week Tuesday", date(2026, 11, 17)),
                          ("Tuesday last week", date(2026, 11, 17)), ("yesterday morning", date(2026, 11, 28)),
                          ("jana jioni", date(2026, 11, 28)), ("last night", date(2026, 11, 28)),
                          ("dec 5", date(2025, 12, 5))):
            self.assertEqual(finance_ai.resolve_day(text, today), day, text)
        self.assertIsNone(finance_ai.resolve_day("500", today))

    def test_a_typed_reversed_or_received_goes_to_the_ai(self):
        items = review("KPLC token payment got reversed so I paid again 2,000 today\nclient paid me, received Ksh 3,000")
        self.assertEqual([i["status"] for i in items], ["unrecognised", "unrecognised"])


class ClaudeOutOfCredit(unittest.TestCase):
    def test_an_empty_balance_is_named_not_called_an_error(self):
        import anthropic
        response = mock.Mock(status_code=400, headers={})
        error = anthropic.BadRequestError("Your credit balance is too low to access the Anthropic API.",
                                          response=response, body=None)
        client = mock.Mock()
        client.messages.create.side_effect = error
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "x"}), \
             mock.patch.object(claude, "_client", return_value=client):
            with self.assertRaises(claude.ClaudeError) as caught:
                claude.ask_json("s", "u", {})
        self.assertEqual(caught.exception.kind, "no_credit")
        self.assertEqual(finance_ai._FAILURE_TEXT["no_credit"], "its account has run out of credit")


class WhatTheRulesHeld(unittest.TestCase):
    """A message the word rules took for a reversal or money received goes to
    the AI with that guess; the AI may find an expense in it, checked as usual."""
    RECEIPT = "Payment received KES 3,200.00 for SAMPLE HARDWARE LTD a/c 7788 from you via M-PESA ref QA1BC2DEZZ on 06/11/2026."

    def test_the_held_message_is_sent_to_the_ai_as_a_piece(self):
        items = review(self.RECEIPT)
        self.assertEqual(items[0]["status"], "money_in")
        payload, ids = finance_ai.build_request(items, "", CATEGORIES)
        self.assertEqual([(p["id"], p["text"]) for p in payload["pieces"]], [("f1", self.RECEIPT)])
        self.assertEqual(ids["f1"], "message-0")

    def test_the_ai_may_overrule_it_and_the_save_checks_the_same_text(self):
        items = review(self.RECEIPT)
        reply = {"found": [{"pieces": ["f1"], "amount_text": "KES 3,200.00", "date_text": "06/11/2026",
                            "code": "QA1BC2DEZZ", "method": "mpesa", "payee": "SAMPLE HARDWARE LTD"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            found = finance_ai.suggest(items, "", CATEGORIES, TODAY)["found"]
        self.assertEqual((found[0]["amount"], found[0]["spent_on"], found[0]["reference"]),
                         (Decimal("3200.00"), date(2026, 11, 6), "QA1BC2DEZZ"))
        updated, problems = finance_ai.apply_found(items, {"found-1": {"found": found[0]}}, TODAY, TODAY)
        self.assertEqual((problems, updated[-1]["amount"]), ({}, Decimal("3200.00")))

    def test_a_held_message_is_never_attached_as_detail(self):
        items = review(f"{PAYBILL_CODE_ACCOUNT}\n{self.RECEIPT}")
        payment = next(i for i in items if i["status"] == "needs_category")
        attached = finance_ai.apply_attachments(items, {payment["key"]: {"attached": ["message-1"]}})
        self.assertEqual(attached, set())


class ItemsBought(unittest.TestCase):
    """The AI lists what a payment bought; every quantity and price must be
    written in the payment's text, and the app reads the figures."""
    BANK_ORDER = BANK.replace("30,000.00", "32,950.00")
    LINES = "Adapter boxes 2 boxes@350x2=700  Tapes 2@120x2=240 Cable ties 1 pkt 200mm@250 Cat6  6  rolls@5300x6=31,800"
    QUOTES = [{"name": "Adapter boxes", "quantity_text": "2 boxes", "unit_price_text": "350", "total_text": "700"},
              {"name": "Tapes", "quantity_text": "2", "unit_price_text": "120", "total_text": "240"},
              {"name": "Cable ties", "quantity_text": "1 pkt", "unit_price_text": "250", "total_text": None},
              {"name": "Cat6 cable", "quantity_text": "6 rolls", "unit_price_text": "5300", "total_text": "31,800"}]

    def test_figures_written_are_kept_and_one_missing_total_is_worked_out(self):
        items = finance_ai.check_items(self.QUOTES, f"{self.BANK_ORDER}\n{self.LINES}")
        self.assertEqual([(i["name"], i["quantity"], i["unit_price"], i["total"], i["worked_out"]) for i in items],
                         [("Adapter boxes", "2 boxes", "350.00", "700.00", False), ("Tapes", "2", "120.00", "240.00", False),
                          ("Cable ties", "1 pkt", "250.00", "250.00", True), ("Cat6 cable", "6 rolls", "5300.00", "31800.00", False)])
        self.assertTrue(all(i["adds_up"] for i in items))

    def test_a_figure_not_in_the_text_is_left_blank_and_a_mismatch_flagged(self):
        quotes = [{"name": "Cat6 cable", "quantity_text": "6 rolls", "unit_price_text": "5,400", "total_text": "31,800"},
                  {"name": "Tapes", "quantity_text": "3", "unit_price_text": "120", "total_text": "240"}]
        cat6, tapes = finance_ai.check_items(quotes, self.LINES)
        self.assertEqual((cat6["unit_price"], cat6["total"], cat6["adds_up"]), (None, "31800.00", None))
        self.assertEqual((tapes["quantity"], tapes["adds_up"]), (None, None))
        flagged = finance_ai.check_items([{"name": "Tapes", "quantity_text": "2", "unit_price_text": "120",
                                           "total_text": "250"}], self.LINES)
        self.assertFalse(flagged[0]["adds_up"])

    def test_suggest_checks_items_against_the_payment_and_its_pieces(self):
        items = review(f"{self.BANK_ORDER}\n{self.LINES}")
        reply = {"payees": [{"id": "p1", "category": "Network equipment", "kind": "operating",
                             "description": "Adapter boxes, tapes, cable ties, Cat6 cable", "items": self.QUOTES,
                             "payee": None, "why": "x", "confident": True}],
                 "titles": [], "found": [], "attach": [{"piece": "f1", "to": "p1"}], "ignore": []}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            result = finance_ai.suggest(items, "", CATEGORIES, TODAY)
        payment = next(i for i in items if i["status"] == "needs_category")
        row = result["items"][payment["group_key"]]
        self.assertEqual((row["quotes"], len(row["checked"])), (self.QUOTES, 4))

    def test_on_save_the_items_are_checked_again_and_saved_with_the_row(self):
        items = review(f"{self.BANK_ORDER}\n{self.LINES}")
        payment = next(i for i in items if i["status"] == "needs_category")
        choices = {payment["key"]: {"category_id": 4, "attached": ["message-1"], "items": self.QUOTES + [
            {"name": "Made up", "quantity_text": "9", "unit_price_text": "999", "total_text": "8,991"}]}}
        finance_ai.apply_attachments(items, choices)
        finance_ai.apply_items(items, choices)
        rows, _ = finance_logic.build_rows_to_save(items, choices, CATEGORIES, TODAY)
        saved = rows[0]["items"]
        # The made-up item has nothing in the text: it is not saved.
        self.assertEqual([i["name"] for i in saved], ["Adapter boxes", "Tapes", "Cable ties", "Cat6 cable"])
        self.assertEqual(saved[3]["total"], "31800.00")


class AskingTheOwner(unittest.TestCase):
    """What only the owner can settle: the AI asks, the owner answers in
    words (that piece is read again with the answer) or fills it in."""
    FROM_BANK = "QA1BC2DEKC Confirmed.You have received Ksh5,000.00 from KCB 1 501901 on 13/11/26 at 9:19 PM"

    def items(self):
        return review(self.FROM_BANK)

    def test_a_question_comes_back_with_what_it_quoted_checked(self):
        items = self.items()
        reply = {"ask": [{"piece": "f1", "question": "You received KSh 5,000 from KCB: what did you pay with it?",
                          "amount_text": "Ksh5,000.00", "date_text": "13/11/26"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            asks = finance_ai.suggest(items, "", CATEGORIES, TODAY)["asks"]
        self.assertEqual(asks["message-0"]["amount"], Decimal("5000.00"))
        self.assertEqual(asks["message-0"]["spent_on"], date(2026, 11, 13))
        # A quote that isn't in the message is not pre-filled.
        reply["ask"][0].update(amount_text="Ksh6,000.00", date_text="yesterday")
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            asks = finance_ai.suggest(items, "", CATEGORIES, TODAY)["asks"]
        self.assertEqual((asks["message-0"]["amount"], asks["message-0"]["spent_on"]), (None, None))

    def test_an_answer_sends_only_that_piece_with_what_the_owner_said(self):
        bank_and_till = f"{TILL}\n{self.FROM_BANK}"
        items = review(bank_and_till)
        payload, ids = finance_ai.build_request(items, "", CATEGORIES, answers={"message-1": "paid Gibson for 5 routers"})
        self.assertEqual((payload["payees"], payload["titles"]), ([], []))
        self.assertEqual([(p["text"], p["owner_said"]) for p in payload["pieces"]],
                         [(self.FROM_BANK, "paid Gibson for 5 routers")])

    def test_what_it_finds_from_the_answer_is_checked_with_the_answer_and_saved(self):
        items = self.items()
        said = "paid Gibson 4,500 for 5 routers, kept the rest"
        reply = {"found": [{"pieces": ["f1"], "amount_text": "4,500", "date_text": "13/11/26", "payee": "Gibson",
                            "description": "5 routers", "category": "Network equipment", "kind": "operating"}]}
        with mock.patch.object(finance_ai.claude, "ask_json", return_value=json.dumps(reply)):
            found = finance_ai.suggest(items, "", CATEGORIES, TODAY, answers={"message-0": said})["found"]
        self.assertEqual((found[0]["amount"], found[0]["spent_on"], found[0]["said"]),
                         (Decimal("4500"), date(2026, 11, 13), said))
        updated, problems = finance_ai.apply_found(items, {"found-1": {"found": found[0]}}, TODAY, TODAY)
        self.assertEqual((problems, updated[-1]["amount"]), ({}, Decimal("4500")))
        # Without the owner's words the 4,500 isn't in the text: not saved.
        _, problems = finance_ai.apply_found(items, {"found-1": {"found": dict(found[0], said=None)}}, TODAY, TODAY)
        self.assertEqual(problems, {"found-1": "That amount isn't in what was pasted."})

    def test_filled_in_by_the_owner_is_saved_from_their_own_figures(self):
        items = self.items()
        filled = {"pieces": ["message-0"], "amount_text": "5000", "date_text": "13/11/2026", "method": "mpesa",
                  "said": "5000 13/11/2026"}
        updated, problems = finance_ai.apply_found(items, {"found-1": {"found": filled}}, TODAY, TODAY)
        self.assertEqual(problems, {})
        self.assertEqual((updated[-1]["amount"], updated[-1]["spent_on"], updated[-1]["method"]),
                         (Decimal("5000"), date(2026, 11, 13), "mpesa"))


class OneCodeSeveralExpenses(unittest.TestCase):
    def test_later_expenses_from_one_message_get_their_own_code(self):
        items = review("QA1BC2DEKC Confirmed.You have received Ksh5,000.00 from KCB 1 501901 on 13/11/26 at 9:19 PM")
        said = "3,500 to the fundi for poles, 1,500 lunch"
        found = {key: {"found": {"pieces": ["message-0"], "amount_text": amount, "date_text": "13/11/26",
                                 "code": "QA1BC2DEKC", "said": said}}
                 for key, amount in (("found-1", "3,500"), ("found-2", "1,500"))}
        updated, problems = finance_ai.apply_found(items, found, TODAY, TODAY)
        self.assertEqual(problems, {})
        self.assertEqual([i["reference"] for i in updated if i.get("ai_read")], ["QA1BC2DEKC", "QA1BC2DEKC-2"])

    def test_a_code_the_app_read_isnt_reused(self):
        items = review(TILL)
        found = {"found-1": {"found": {"pieces": [], "amount_text": "500", "code": "QA1BC2DE4G", "said": "500 QA1BC2DE4G"}}}
        updated, problems = finance_ai.apply_found(items, found, TODAY, TODAY)
        self.assertEqual((problems, updated[-1]["reference"]), ({}, "QA1BC2DE4G-2"))


class TheWholePaste(unittest.TestCase):
    def test_the_paste_goes_as_written_without_numbers_or_balances(self):
        paste = f"{SEND}\nthat was for the routers, call me on 0712345678"
        payload, _ = finance_ai.build_request(review(paste), "", CATEGORIES, paste=paste)
        self.assertIn("that was for the routers", payload["paste"])
        self.assertNotIn("0712345678", payload["paste"])
        self.assertNotIn("0700000002", payload["paste"])
