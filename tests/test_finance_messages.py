"""Reading pasted M-Pesa / bank messages and cash lines (db/finance_messages.py).
Every message below copies the exact wording of a real one (2026-11-15) with
the names, numbers and codes made up."""
import unittest
from datetime import date
from decimal import Decimal

from db.finance_messages import read_cash_line, read_message, read_messages, read_paste, split_messages, payee_key

TODAY = date(2026, 11, 15)

PAYBILL = "QA1BC2DE3F Confirmed. Ksh1,946.00 sent to ACME SUPPLIES LIMITED for account 254700000001 on 13/10/26 at 7:24 AM"
TILL = "QA1BC2DE4G Confirmed. Ksh500.00 paid to Sample Petroleum Limited.. on 14/10/26 at 1:40 PM."
SEND = "QA1BC2DE5H Confirmed. Ksh5,000.00 sent to JANE  DOE 0700000002 on 17/10/26 at 1:56 PM."
SEND_SPACED = "QA1BC2DE6J Confirmed. Ksh 2,000.00 sent to JOHN  ROE 0700000003 on 30/10/26 at 12:13 PM."
RECEIPT = ("KES 16,640.00 paid to EXAMPLE PLASTICS LIMITED (Acc 400001) on 19/10/26 at 01:33 PM "
           "Ref: QA1BC2DE7K. Enquiries, call 0700000004.")
BANK_ACCOUNT = ("Dear SAMPLE OWNER, Transaction Ref: 20090000001 of KES 30,000.00 from A/c 1*****0001 "
                "to A/c 0*****9001 on 10/10/2026 is Completed Bank Ref: BXXXXXXXXXX01.")
BANK_PHONE = ("Dear SAMPLE OWNER, Transaction Ref: 20090000002 of KES 1,500.00 from A/c 1*****0001 "
              "to A/c +254*****0002 on 07/10/2026 is Completed Bank Ref: BXXXXXXXXXX02.")
FULL_WITH_FEE = ("QA1BC2DE8L Confirmed. Ksh1,000.00 sent to SAMPLE POWER PREPAID for account 37000000001 on 5/11/26 "
                 "at 10:15 AM New M-PESA balance is Ksh2,345.67. Transaction cost, Ksh23.00.Amount you can transact "
                 "within the day is 498,000.00.")


class ReadingOneMessage(unittest.TestCase):
    def test_paybill(self):
        r = read_message(PAYBILL, TODAY)
        self.assertEqual((r["status"], r["message_type"], r["reference"]), ("expense", "paybill", "QA1BC2DE3F"))
        self.assertEqual(r["amount"], Decimal("1946.00"))
        self.assertEqual(r["spent_on"], date(2026, 10, 13))
        self.assertEqual((r["payee"], r["account"]), ("ACME SUPPLIES LIMITED", "254700000001"))
        self.assertEqual(r["rule_keys"], ["ACME SUPPLIES LIMITED|254700000001", "ACME SUPPLIES LIMITED"])

    def test_till_drops_the_trailing_dots(self):
        r = read_message(TILL, TODAY)
        self.assertEqual((r["message_type"], r["payee"], r["amount"]), ("till", "Sample Petroleum Limited", Decimal("500.00")))
        self.assertIsNone(read_cash_line("fuel 2000")["payee"])

    def test_send_money_is_a_person_and_keeps_the_phone_out_of_the_payee(self):
        r = read_message(SEND, TODAY)
        self.assertEqual((r["message_type"], r["payee"]), ("send_money", "JANE DOE"))
        self.assertTrue(r["is_person"])
        self.assertNotIn("0700000002", r["payee"])

    def test_a_name_in_the_message_is_the_payee(self):
        for text, name in ((PAYBILL, "ACME SUPPLIES LIMITED"), (TILL, "Sample Petroleum Limited"),
                           (SEND, "JANE DOE"), (RECEIPT, "EXAMPLE PLASTICS LIMITED")):
            r = read_message(text, TODAY)
            self.assertEqual((r["payee"], r["label"]), (name, name))

    def test_airtime_names_nobody(self):
        text = "QA1BC2DE9M confirmed.You bought Ksh100.00 of airtime on 5/11/26 at 10:15 AM."
        r = read_message(text, TODAY)
        self.assertEqual((r["message_type"], r["payee"]), ("airtime", None))

    def test_a_space_after_ksh_is_fine(self):
        self.assertEqual(read_message(SEND_SPACED, TODAY)["amount"], Decimal("2000.00"))

    def test_payee_side_receipt_has_its_code_at_the_end(self):
        r = read_message(RECEIPT, TODAY)
        self.assertEqual((r["message_type"], r["reference"], r["account"]), ("merchant_receipt", "QA1BC2DE7K", "400001"))
        self.assertEqual(r["amount"], Decimal("16640.00"))

    def test_bank_transfer_to_an_account(self):
        r = read_message(BANK_ACCOUNT, TODAY)
        self.assertEqual((r["method"], r["reference"]), ("bank", "BXXXXXXXXXX01"))
        # The message names nobody, so no payee: the account is only a label.
        self.assertIsNone(r["payee"])
        self.assertEqual(r["label"], "Bank A/c 0*****9001")
        self.assertEqual(r["rule_keys"], ["BANK A/C 0*****9001"])
        self.assertEqual(r["spent_on"], date(2026, 10, 10))

    def test_bank_transfer_to_a_phone_is_a_person(self):
        r = read_message(BANK_PHONE, TODAY)
        self.assertIsNone(r["payee"])
        self.assertEqual(r["label"], "Bank to M-Pesa +254*****0002")
        self.assertTrue(r["is_person"])

    def test_transaction_cost_becomes_the_fee(self):
        r = read_message(FULL_WITH_FEE, TODAY)
        self.assertEqual((r["amount"], r["fee"]), (Decimal("1000.00"), Decimal("23.00")))

    def test_a_reversal_is_never_an_expense(self):
        text = "QA1BC2DE9M Confirmed. Transaction QA1BC2DE3F has been reversed. Your account balance is now Ksh3,000.00."
        self.assertEqual(read_message(text, TODAY)["status"], "reversal")

    def test_a_banks_receipt_for_a_paybill_payment_is_the_owners_payment(self):
        # "To reverse, forward this SMS" is the bank's footer, not a reversal.
        text = ("Ksh 1000.00 received in a/c SAMPLE ADVOCATES 110***7058 on 25/11/2026 04:05 PM. "
                "M-PESA Ref QA1BC2DEXY. To reverse, forward this SMS to 16120")
        result = read_message(text, TODAY)
        self.assertEqual((result["status"], result["message_type"], result["amount"], result["spent_on"],
                          result["payee"], result["account"], result["reference"], result["is_person"]),
                         ("expense", "bank_paybill_receipt", Decimal("1000.00"), date(2026, 11, 25),
                          "SAMPLE ADVOCATES", "110***7058", "QA1BC2DEXY", False))

    def test_money_received_is_not_an_expense(self):
        text = "QA1BC2DEAN Confirmed.You have received Ksh1,500.00 from JANE DOE 0700000002 on 5/11/26 at 9:00 AM"
        self.assertEqual(read_message(text, TODAY)["status"], "money_in")

    def test_unknown_wording_is_shown_not_guessed(self):
        r = read_message("Fuliza M-Pesa amount is Ksh 50.00. Interest charged Ksh 0.50.", TODAY)
        self.assertEqual(r["status"], "unrecognised")
        self.assertIn("reason", r)

    def test_a_future_date_is_flagged(self):
        r = read_message(TILL.replace("14/10/26", "14/12/26"), TODAY)
        self.assertEqual(r["status"], "expense")
        self.assertTrue(r["warnings"])

    def test_an_impossible_date_is_unrecognised(self):
        self.assertEqual(read_message(TILL.replace("14/10/26", "31/02/26"), TODAY)["status"], "unrecognised")


class SplittingAPaste(unittest.TestCase):
    def test_whatsapp_forwards_lose_their_prefix(self):
        paste = f"[10/13, 7:31 AM] Bro: {PAYBILL}\n[10/15, 9:55 AM] Bro: {TILL}"
        self.assertEqual(split_messages(paste), [PAYBILL, TILL])

    def test_whatsapp_export_lines_too(self):
        self.assertEqual(split_messages(f"13/10/2026, 07:31 - Bro: {PAYBILL}"), [PAYBILL])

    def test_messages_run_together_are_split(self):
        self.assertEqual(split_messages(f"{PAYBILL} {TILL}\n{BANK_ACCOUNT}"), [PAYBILL, TILL, BANK_ACCOUNT])

    def test_a_message_wrapped_over_lines_stays_whole(self):
        wrapped = FULL_WITH_FEE.replace(" New M-PESA", "\nNew M-PESA")
        self.assertEqual(len(split_messages(wrapped)), 1)

    def test_an_unknown_message_on_the_next_line_is_not_swallowed(self):
        odd = "Payment of KES 2,350.00 to SAMPLE HARDWARE LTD ref QZ9XY8WV7U on 03-11-2026 successful."
        self.assertEqual(split_messages(f"{TILL}\n{odd}"), [TILL, odd])

    def test_a_tail_starting_mid_sentence_stays_attached(self):
        self.assertEqual(len(split_messages(PAYBILL.replace(" on 13/10/26", "\non 13/10/26"))), 1)

    def test_the_same_code_twice_in_one_paste_is_read_once(self):
        results = read_messages(f"{TILL}\n\n{TILL}", TODAY)
        self.assertEqual([r["status"] for r in results], ["expense", "repeated"])


class CashLines(unittest.TestCase):
    def test_words_then_amount(self):
        r = read_cash_line("fuel 2000")
        self.assertEqual((r["amount"], r["description"], r["keyword_category"]), (Decimal("2000"), "fuel", "Transport & fuel"))

    def test_amount_first_with_commas(self):
        r = read_cash_line("1,500 boda to Kinamba site")
        self.assertEqual((r["amount"], r["keyword_category"]), (Decimal("1500"), "Transport & fuel"))

    def test_two_numbers_need_the_amount_marked(self):
        self.assertEqual(read_cash_line("2 litres oil 500")["status"], "unrecognised")
        self.assertEqual(read_cash_line("2 litres oil ksh 500")["amount"], Decimal("500"))
        self.assertEqual(read_cash_line("2 connectors 300/=")["amount"], Decimal("300"))

    def test_no_amount_or_no_words(self):
        self.assertEqual(read_cash_line("fuel")["status"], "unrecognised")
        self.assertEqual(read_cash_line("2000")["status"], "unrecognised")

    def test_invoice_lines_under_a_payment_are_its_details_and_give_its_tax(self):
        paste = ("QA1BC2DE3F Confirmed. Ksh6,728.00 sent to SAMPLE SMS for account 25000001 on 19/11/26 at 2:40 PM\n"
                 "Bulk SMS Sender ID(Safaricom) KSh5,800.00 - SAMPLEWIFI\n"
                 "Sub Total KSh5,800.00\n"
                 "16.00% Tax KSh928.00")
        results = read_messages(paste, TODAY)
        self.assertEqual(len(results), 1)
        r = results[0]
        self.assertEqual((r["amount"], r["tax"]), (Decimal("6728.00"), Decimal("928.00")))
        self.assertEqual(len(r["details"]), 3)
        self.assertIn("16.00% Tax KSh928.00", r["source_message"])

    def test_a_payment_message_under_a_payment_is_not_swallowed(self):
        odd = "Payment of KES 2,350.00 to SAMPLE HARDWARE LTD ref QZ9XY8WV7U on 03-11-2026 successful."
        results = read_messages(f"{TILL}\n{odd}", TODAY)
        self.assertEqual([r["status"] for r in results], ["expense", "unrecognised"])
        self.assertEqual(results[0]["details"], [])

    def test_a_line_under_something_unreadable_stays_unreadable(self):
        results = read_messages("Hello there\nSub Total KSh5,800.00", TODAY)
        self.assertEqual([r["status"] for r in results], ["unrecognised", "unrecognised"])

    def test_an_unusable_tax_line_warns_and_sets_no_tax(self):
        two = read_messages(f"{TILL}\nVAT KES 50\nTax KES 60", TODAY)[0]
        self.assertIsNone(two["tax"])
        self.assertTrue(any(w.startswith("Tax:") for w in two["warnings"]))
        too_big = read_messages(f"{TILL}\nVAT KES 900", TODAY)[0]
        self.assertIsNone(too_big["tax"])
        self.assertIn("more than the amount", too_big["warnings"][0])

    def test_one_box_in_ai_mode_leaves_everything_else_to_the_ai(self):
        messages, cash = read_paste(f"{TILL}\nSub Total KSh500.00\nFuel 2000", TODAY, "ai")
        self.assertEqual([m["status"] for m in messages], ["expense", "unrecognised", "unrecognised"])
        self.assertEqual((messages[0]["details"], cash), ([], []))

    def test_in_ai_mode_a_typed_line_is_not_glued_to_the_line_above(self):
        messages, _ = read_paste("Sub Total KSh500.00\ngave Derrick 1,500 for fuel", TODAY, "ai")
        self.assertEqual([m["source_message"] for m in messages], ["Sub Total KSh500.00", "gave Derrick 1,500 for fuel"])
        # An M-Pesa message's own tail still joins it.
        messages, _ = read_paste(f"{TILL}\nNew M-PESA balance is Ksh1,000.00.", TODAY, "ai")
        self.assertEqual([m["status"] for m in messages], ["expense"])

    def test_one_box_in_manual_mode_uses_the_rules(self):
        paste = f"Hello there\n{TILL}\nSub Total KSh500.00\nFuel 2000"
        messages, cash = read_paste(paste, TODAY, "manual")
        # Lines under the till are its details (manual mode can't tell a cash
        # line there from an invoice line); a loose line with no amount says
        # how to write one.
        self.assertEqual([m["status"] for m in messages], ["unrecognised", "expense"])
        self.assertIn("fuel 2000", messages[0]["reason"])
        self.assertEqual(messages[1]["details"], ["Sub Total KSh500.00", "Fuel 2000"])
        messages, cash = read_paste("Fuel 2000\nParking ksh 50", TODAY, "manual")
        self.assertEqual(([c["amount"] for c in cash], messages), ([Decimal("2000"), Decimal("50")], []))

    def test_a_small_lone_number_is_a_count_not_money(self):
        r = read_cash_line("5 Nokia routers")
        self.assertEqual(r["status"], "unrecognised")
        self.assertIn("count or the money", r["reason"])
        self.assertEqual(read_cash_line("parking 50")["status"], "unrecognised")
        self.assertEqual(read_cash_line("parking ksh 50")["amount"], Decimal("50"))
        self.assertEqual(read_cash_line("tea 50/=")["amount"], Decimal("50"))
        self.assertEqual(read_cash_line("fuel 100")["amount"], Decimal("100"))

    def test_a_bank_transfer_keeps_the_masked_number_it_went_to(self):
        self.assertEqual(read_message(BANK_PHONE, TODAY)["to_account"], "+254*****0002")
        self.assertIsNone(read_message(SEND, TODAY)["to_account"])

    def test_unknown_words_have_no_category(self):
        self.assertIsNone(read_cash_line("lunch 300")["keyword_category"])


class PayeeKey(unittest.TestCase):
    def test_case_spaces_and_dots_do_not_matter(self):
        self.assertEqual(payee_key("Sample  Petroleum Limited.."), payee_key("SAMPLE PETROLEUM LIMITED"))


if __name__ == "__main__":
    unittest.main()
