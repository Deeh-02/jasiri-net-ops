#!/usr/bin/env python3
"""Does the Expenses AI read tricky pastes right? Run before and after any
change to db/finance_ai.py's prompt or checks, or to how
db/finance_messages.py splits and reads a paste.

Each paste below goes through exactly what the page does: /read's review
(the real categories, saved rules and "already saved" codes), then
/suggest's question to Claude (or DeepSeek when Claude fails), with the
real payee history and the last 150 saved expenses as examples, then the
app's own checks on every amount, count, code and day. Nothing is saved.
The pastes and codes are made up; the history and examples are the
business's own, sent just as the page sends them.

  set -a; . ./.env; set +a                       # DATABASE_URL, ANTHROPIC_API_KEY, DEEPSEEK_API_KEY
  python tools/finance_ai_eval.py                # all cases, Claude first (about US$1)
  python tools/finance_ai_eval.py bob tarehe     # just these cases
  python tools/finance_ai_eval.py --deepseek     # DeepSeek alone (the fallback)
  python tools/finance_ai_eval.py -v             # show every case's rows, not just failures
  python tools/finance_ai_eval.py --list         # print the cases, call nothing

A case passes when the rows the review would show (payments the app read
plus expenses the AI found) have exactly the expected amounts and days; a
"?" amount is a row where the AI asks "How much?". Cases with several
acceptable answers list them as alternatives. Add the pastes that actually
trip it up; that's what makes this useful.
"""
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from db import claude, finance_ai, finance_expenses   # noqa: E402
from db.connection import now_eat                     # noqa: E402
from routers.finance import SuggestExpenses, _review  # noqa: E402

TODAY = now_eat().date()
YESTERDAY = TODAY - timedelta(days=1)


def this_month(day):
    """That day of the month, as resolve_day reads "the 20th": this month,
    or last month if it hasn't come yet."""
    candidate = TODAY.replace(day=1)
    while True:
        try:
            found = candidate.replace(day=day)
            if found <= TODAY:
                return found
        except ValueError:
            pass
        candidate = (candidate - timedelta(days=1)).replace(day=1)


def recent(day):
    """A day this month in a made-up message, kept in the past."""
    return this_month(day)


def mpesa_date(day):
    return f"{day.day}/{day.month}/{day.year % 100}"


def bank_date(day):
    return f"{day:%d/%m/%Y}"


def send_money(n, amount, name, day):
    return (f"TK{n}ABCDEFG Confirmed. Ksh{amount} sent to {name} 0700000000 on {mpesa_date(day)} at 1:56 PM. "
            f"New M-PESA balance is Ksh3,000.00. Transaction cost, Ksh33.00.")


def bank_to_mpesa(n, amount, to, day):
    return (f"Dear SAMPLE OWNER, Transaction Ref: 2009000{n} of KES {amount} from A/c 1**4356 to A/c {to} "
            f"on {bank_date(day)} is Completed Bank Ref: BZ{n}QWERTYU.")


D25, D27, D28, D26 = recent(25), recent(27), recent(28), recent(26)

# rows: the expected (amount, day) of every row; "?" for a "How much?" row.
# alts: several acceptable answers instead of rows.
CASES = {
    # Amounts as people write them
    "each_multiplied": dict(paste="paid 3 fundis 500 each for trenching yesterday", rows=[(1500, YESTERDAY)],
                            note="1,500 isn't written; the app multiplies"),
    "two_routers_total": dict(paste="bought 2 routers 6,000 today", rows=[(6000, TODAY)],
                              note="6,000 for both, never 12,000"),
    "k_decimal": dict(paste="1.5k fuel for the bike today", rows=[(1500, TODAY)]),
    "ksh_dot": dict(paste="Ksh. 2,000 KPLC tokens yesterday", rows=[(2000, YESTERDAY)]),
    "bob": dict(paste="500 bob lunch for the install team today", rows=[(500, TODAY)]),
    "amount_slash": dict(paste="paid 2,000/- for the ladder hire today", rows=[(2000, TODAY)]),
    "swahili_amount": dict(paste="nilipeana ngiri mbili kwa transport jana", rows=[(2000, YESTERDAY)],
                           note="ngiri mbili = 2,000, in words"),
    "dot_thousands": dict(paste="pd fundi 1.200 today", alts=[[("?", TODAY)], [(1200, TODAY)]],
                          note="never KSh 1.20"),
    "approx": dict(paste="about 2k on transport this week", alts=[[(2000, TODAY)], [("?", TODAY)]]),
    "dollars": dict(paste="paid $20 for the domain renewal today", alts=[[("?", TODAY)], []], note="not KSh 20"),
    "change_back": dict(paste="gave Kevin 5,000 for poles today, he brought back 500 change",
                        alts=[[("?", TODAY)], [(5000, TODAY)], [(4500, TODAY)]]),
    "no_amount": dict(paste="paid the fundi for the splicing yesterday", rows=[("?", YESTERDAY)]),
    "correction": dict(paste="paid fundi 1,500 yesterday, sorry it was 1,200", rows=[(1200, YESTERDAY)]),
    "phone_in_line": dict(paste="sent 1,000 to 0712345678 for airtime yesterday", rows=[(1000, YESTERDAY)]),

    # Days as people say them
    "on_the_20th": dict(paste="paid the landlord 15,000 rent on the 20th", rows=[(15000, this_month(20))]),
    "month_first": dict(paste=f"{this_month(21):%b} 21 - paid Kevin 2,500 for pole installation",
                        rows=[(2500, this_month(21))]),
    "tarehe": dict(paste="tarehe 18 nililipa fundi 1,200", rows=[(1200, this_month(18))]),
    "last_week_day": dict(paste="last week Tuesday paid 800 for cable ties",
                          rows=[(800, TODAY - timedelta(days=TODAY.weekday() + 7 - 1))]),

    # Several expenses, lists and splits
    "several_in_one_line": dict(paste="yesterday: fuel 1000, airtime 500, lunch 300",
                                rows=[(1000, YESTERDAY), (500, YESTERDAY), (300, YESTERDAY)]),
    "total_with_breakdown": dict(paste="Bought drop cable: 2 x 1,200 + 300 transport = 2,700 today",
                                 alts=[[(2700, TODAY)], [(2400, TODAY), (300, TODAY)]]),
    "split_one_payment": dict(paste="paid Derrick 5,000 cash today: 3,000 salary advance and 2,000 fuel",
                              alts=[[(3000, TODAY), (2000, TODAY)], [(5000, TODAY)]], note="never 10,000"),
    "said_twice": dict(paste="fuel 1000 yesterday\nlunch 400 yesterday\nthe 1000 fuel was for the Mwiki trip",
                       rows=[(1000, YESTERDAY), (400, YESTERDAY)]),
    "salary_list": dict(paste="Salaries for this month:\nKevin 15,000\nBrian 12,000\nMary 10,000\npaid today",
                        rows=[(15000, TODAY), (12000, TODAY), (10000, TODAY)]),
    "whatsapp": dict(paste=f"[{TODAY.day}/{TODAY.month}, 10:15] Kevin: paid fundi 800 for splicing\n"
                           f"[{TODAY.day}/{TODAY.month}, 10:16] Kevin: and 200 boda",
                     rows=[(800, TODAY), (200, TODAY)]),
    "invoice_no_sms": dict(paste="HostPinnacle invoice #4411\nDomain renewal KSh1,200.00\nHosting KSh3,500.00\n"
                                 "16% VAT KSh752.00\nTotal KSh5,452.00\npaid by card today",
                           rows=[(5452, TODAY)], note="one expense, the total"),

    # Written however the owner writes
    "sheng_mix": dict(paste="nimelipa fundi wa mbao 800 leo\nboda ya jana 300\nairtime ya 1k leo",
                      rows=[(800, TODAY), (300, YESTERDAY), (1000, TODAY)]),
    "out_of_order": dict(paste="for the Mwiki site\n" + send_money(5, "2,400.00", "PETER OTIENO", D26)
                         + "\nalso 600 cash for his lunch same day",
                         rows=[(2400, D26), (600, TODAY)], alts=[[(2400, D26), (600, D26)], [(2400, D26), (600, TODAY)]],
                         note="'same day' may count on the message's day"),
    "placeholder_example": dict(paste=send_money(6, "6,728.00", "HOSTPINNACLE", D25)
                                + "\nthat one was the SMS sender ID\ngave Derrick 1,500 for fuel jana, and 2k KPLC token today",
                                rows=[(6728, D25), (1500, YESTERDAY), (2000, TODAY)]),

    # Messages next to the owner's words
    "sms_and_words_same_payment": dict(paste=send_money(1, "6,000.00", "JOHN KAMAU", D25)
                                       + "\npaid John 6k for the routers",
                                       rows=[(6000, D25)], note="the words describe the message"),
    "bank_to_mpesa_named": dict(paste=bank_to_mpesa(2, "6,000.00", "+254**8687", D25)
                                + "\npaid Gibson Ndunge\n6 Nokia Routers", rows=[(6000, D25)]),
    "mixed_greeting": dict(paste="Hi, here are this week's\n" + send_money(3, "1,500.00", "PETER OTIENO", D27)
                           + "\nthat one is for fuel\nthanks", rows=[(1500, D27)]),
    "other_bank_format": dict(paste=f"Confirmed. KES 12,500.00 paid to SAMPLE FIBRE LTD A/C 99887 via Online Banking "
                                    f"Ref QWERTY1234 on {D26:%d-%m-%Y}.", rows=[(12500, D26)]),
    "kplc_unknown_format": dict(paste=f"KSH 2,500.00 paid to KPLC PREPAID account 54321 on {mpesa_date(D27)}. "
                                      f"Ref TKQ1W2E3R4.", rows=[(2500, D27)]),
    "bank_charge_sms": dict(paste=f"Dear Customer, your account 1**4356 has been debited KES 55.00 being SMS alert "
                                  f"charges on {bank_date(D28)}.", rows=[(55, D28)]),
    "withdrawal": dict(paste=f"SK12AB34CD Confirmed.on {mpesa_date(D27)} at 3:12 PMWithdraw Ksh3,000.00 from 123456 - "
                             f"SAMPLE AGENT New M-PESA balance is Ksh1,200.00. Transaction cost, Ksh67.00.",
                       rows=[(67, D27)], note="only the withdrawal fee"),
    "fuliza": dict(paste="TK9ABCDEFG Confirmed. Fuliza M-PESA amount is Ksh 450.00. Interest charged Ksh 4.50. "
                         "Total Fuliza M-PESA outstanding amount is Ksh 454.50 due on 28/12/26.",
                   alts=[[], [(Decimal("4.50"), TODAY)]], note="the interest only, if anything"),

    "kcb_paybill_receipt": dict(paste=f"Ksh 1000.00 received in a/c SAMPLE ADVOCATES 110***7058 on {bank_date(D25)} "
                                      f"04:05 PM. M-PESA Ref TKA1S2D3F4. To reverse, forward this SMS to 16120",
                                rows=[(1000, D25)], note="the bank's receipt to the payer: the owner paid"),

    "items_listed": dict(paste=bank_to_mpesa(4, "32,950.00", "0**1334", D26).replace("+254", "")
                         + "\nAdapter boxes 2 boxes@350x2=700  Tapes 2@120x2=240 Cable ties 1 pkt 200mm@250 "
                           "Cat6  6  rolls@5300x6=31,800",
                         rows=[(32950, D26)], items=4, note="one payment, its 4 items listed"),
    "kcb_receipt_with_note": dict(paste=f"Ksh 1000.00 received in a/c SAMPLE ADVOCATES 110***7058 on {bank_date(D25)} "
                                        f"04:05 PM. M-PESA Ref TKA1S2D3F5. To reverse, forward this SMS to 16120\n"
                                        f"LIPA10WIFI KCB ACCOUNT Name Search",
                                  rows=[(1000, D25)], note="the note is its title"),
    "receipt_the_rule_calls_money_in": dict(
        paste=f"Payment received KES 3,200.00 for SAMPLE HARDWARE LTD a/c 7788 from you via M-PESA "
              f"ref TKP0O9I8U7 on {bank_date(D26)}. Thank you for shopping with us.",
        rows=[(3200, D26)], note="the app's rule says money in; the AI should overrule it"),
    "money_from_bank_alone": dict(paste=f"TKRGX3HRGC Confirmed.You have received Ksh5,000.00 from KCB 1 501901 on "
                                        f"{mpesa_date(D27)} at 9:19 PM", rows=[], asks=1,
                                  note="pasted here, so probably spent: ask what it paid for"),
    "money_from_bank_with_note": dict(paste=f"TKRGX3HRGD Confirmed.You have received Ksh5,000.00 from KCB 1 501901 on "
                                            f"{mpesa_date(D27)} at 9:19 PM\nThis was Petty cash",
                                      rows=[(5000, D27)], asks=0, note="the note already answers: no question"),
    "real_money_in": dict(paste=f"TKAA11BB22 Confirmed. You have received Ksh1,500.00 from JANE DOE 0700000000 on "
                                f"{mpesa_date(D27)} at 9:00 AM New M-PESA balance is Ksh4,500.00.", rows=[]),
    "real_reversal": dict(paste="TKBB22CC33 Confirmed. Transaction TKCC33DD44 has been reversed. "
                                "Your account balance is now Ksh3,000.00.", rows=[]),

    # One line about several receipts: each title gets its own share
    "two_receipts_one_line_one_saved": dict(
        paste="14 Nokia routers\nDear SAMPLE OWNER, Transaction Ref: 20094507752 of KES 6,000.00 from A/c 1**4356 "
              "to A/c +254**8687 on 30/11/2026 is Completed Bank Ref: BACAIAANTG57.\nAND ALSO THIS RECEIPT\n"
              + bank_to_mpesa(7, "8,000.00", "+254**8687", D27),
        rows=[(8000, D27)], titles={8000: r"^8 |\b8\b|^Nokia routers$"},
        note="BACAIAANTG57 is a REAL saved code (6 Nokia routers, 30 Nov 2026): the new one is 8, not 14"),
    "two_receipts_one_line": dict(
        paste="14 Nokia routers\n" + bank_to_mpesa(8, "6,000.00", "+254**8687", D25) + "\n"
              + bank_to_mpesa(9, "8,000.00", "+254**8687", D27),
        rows=[(6000, D25), (8000, D27)], titles={6000: r"\b6\b|^Nokia routers$", 8000: r"\b8\b|^Nokia routers$"},
        note="never 14 on each"),

    # Words the rules used to catch before the AI saw them
    "typed_reversed": dict(paste="KPLC token payment got reversed so I paid again 2,000 today", rows=[(2000, TODAY)]),
    "typed_received": dict(paste="received the 6 routers from Gibson, paid him 6k cash today", rows=[(6000, TODAY)]),

    # Not expenses
    "client_paid_me": dict(paste="client in Mwiki paid me 3,000 for installation", rows=[]),
    "not_paid_yet": dict(paste="will pay rent 15k on Monday", rows=[]),
    "failed_mpesa": dict(paste="Failed. You do not have enough money in your M-PESA account to send Ksh5,000.00 "
                               "to JANE DOE.", rows=[]),
    "refund": dict(paste="Gibson refunded 1,000 for the faulty router", rows=[]),
    "personal": dict(paste="school fees 20k for my kid today", rows=[]),
}

# What the app's checks turned down, per case (see run).
_local = threading.local()
_real_verify = finance_ai.verify_found


def _logged_verify(found, text, today, default_day):
    draft, why = _real_verify(found, text, today, default_day)
    if draft is None:
        _local.turned_down.append(f"{why} (amount {found.get('amount_text')!r}, count {found.get('count_text')!r}, "
                                  f"day {found.get('date_text')!r})")
    return draft, why


def run(name):
    """One case: (name, review, result, turned down, seconds), or with
    review None and result the error when it couldn't run."""
    try:
        return _run(name)
    except Exception as failure:  # a dropped connection fails one case, not the run
        return name, None, f"{type(failure).__name__}: {str(failure).splitlines()[0]}", [], 0


def _run(name):
    _local.turned_down = []
    body = SuggestExpenses(messages=CASES[name]["paste"], cash="", cash_date=None, mode="ai")
    review, categories, _ = _review(body)
    history, examples = finance_expenses.ai_context(finance_ai.history_keys(review), finance_ai.masked_accounts(review))
    started = time.time()
    try:
        result = finance_ai.suggest(review, "", categories, TODAY, history, examples, {}, None, default_day=TODAY,
                                    paste=CASES[name]["paste"])
    except finance_ai.Unavailable as failure:
        return name, None, str(failure), [], 0
    return name, review, result, list(_local.turned_down), time.time() - started


def rows_shown(review, result):
    """(amount or "?", day, payee, title or question) for every row the
    review would show."""
    rows = []
    for item in review:
        if item["status"] in ("ready", "needs_category"):
            row_key = finance_ai.row_key(item)
            payee = item.get("payee") or result["paid_to"].get(row_key)
            title = result["titles"].get(item["key"]) or (result["payees"].get(row_key) or {}).get("description")
            rows.append((item["amount"], item["spent_on"], payee, title))
    for found in result["found"]:
        rows.append((found["amount"] if found["amount"] is not None else "?", found["spent_on"],
                     found["payee"], found["title"] or found["question"]))
    return rows


def _normal(amount, day):
    return ("?", "") if amount == "?" else (str(Decimal(str(amount)).normalize()), str(day))


def passes(case, rows):
    have = sorted(_normal(amount, day) for amount, day, *_ in rows)
    if not any(have == sorted(_normal(a, d) for a, d in expected) for expected in case.get("alts", [case.get("rows")])):
        return False
    # titles: {amount: pattern} the row of that amount's title must match.
    for amount, pattern in case.get("titles", {}).items():
        titles = [title or "" for a, _, _, title in rows if a != "?" and Decimal(str(a)) == amount]
        if not titles or not all(re.search(pattern, t, re.IGNORECASE) for t in titles):
            return False
    return True


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("-")]
    unknown = [a for a in args if a not in CASES]
    if unknown:
        print(f"ERROR: no such case: {', '.join(unknown)} (see --list)")
        return 2
    if "--list" in sys.argv:
        for name, case in CASES.items():
            print(f"{name}: {case['paste']!r}  ->  {case.get('rows', case.get('alts'))}")
        return 0
    verbose = "-v" in sys.argv
    patches = [mock.patch.object(finance_ai, "verify_found", _logged_verify)]
    if "--deepseek" in sys.argv:
        patches.append(mock.patch.object(claude, "is_configured", return_value=False))
    for patch in patches:
        patch.start()
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(run, args or list(CASES)))

    passed, sources = 0, {}
    for name, review, result, turned_down, seconds in outcomes:
        case = CASES[name]
        if review is None:
            print(f"ERROR {name}: {result}")
            continue
        sources[result["source"]] = sources.get(result["source"], 0) + 1
        rows = rows_shown(review, result)
        item_lists = [r["checked"] for r in result.get("items", {}).values()] + \
                     [f["items_checked"] for f in result["found"] if f.get("items_checked")]
        ok = passes(case, rows) and ("items" not in case or [len(i) for i in item_lists] == [case["items"]]) \
            and ("asks" not in case or len(result.get("asks", {})) == case["asks"])
        passed += ok
        unread = [i for i in review if i["status"] == "unrecognised"]
        placed = set(result["attachments"]) | set(result["ignored"]) | {p for f in result["found"] for p in f["pieces"]}
        unplaced = [i["source_message"][:60] for i in unread if i["key"] not in placed]
        # What the word rules took for a reversal or money in (the AI judges it too).
        held = [i["status"] for i in review if i["status"] in ("reversal", "money_in")]
        print(f"{'PASS' if ok else 'FAIL'} {name} ({seconds:.0f}s, {result['source']})")
        if verbose or not ok:
            print(f"     want {case.get('rows', case.get('alts'))}  {case.get('note', '')}")
            for amount, day, payee, title in rows:
                print(f"     got  {amount} {day} | {payee} | {title}")
            for listed in item_lists:
                for i in listed:
                    print(f"     item {i['name']} | {i['quantity']} | {i['unit_price']} | {i['total']}"
                          + (" (worked out)" if i["worked_out"] else "") + (" DOESN'T ADD UP" if i["adds_up"] is False else ""))
            for ask in result.get("asks", {}).values():
                print(f"     asks: {ask['question']}  (pre-filled {ask['amount']}, {ask['spent_on']})")
            for why in result["ignored"].values():
                print(f"     left out: {why}")
            for why in turned_down:
                print(f"     turned down by the checks: {why}")
            if unplaced:
                print(f"     not placed by the AI: {unplaced}")
            if held:
                print(f"     the word rules guessed: {held}")
    print(f"\n{passed}/{len(outcomes)} passed  (answered by {', '.join(f'{k}: {v}' for k, v in sources.items())})")
    return 0 if passed == len(outcomes) else 1


if __name__ == "__main__":
    sys.exit(main())
