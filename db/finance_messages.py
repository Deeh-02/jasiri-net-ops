"""Reads pasted M-Pesa and bank SMS (and one-line cash notes) into expense
drafts. Pure: no database, no clock (today is passed in), no AI. Amounts,
codes and dates come only from these patterns; anything that doesn't match
one exactly is returned as "unrecognised" with its text, never guessed at.

Formats handled (seen in real messages, 2026-11-15):
  paybill           QA1BC2DE3F Confirmed. Ksh1,946.00 sent to SUPPLIER for account 123 on 13/10/26 at 7:24 AM
  till              QA1BC2DE4G Confirmed. Ksh500.00 paid to Sample Petroleum Limited.. on 14/10/26 at 1:40 PM.
  send_money        QA1BC2DE5H Confirmed. Ksh5,000.00 sent to JANE  DOE 0700000002 on 17/10/26 at 1:56 PM.
  merchant_receipt  KES 16,640.00 paid to SUPPLIER LIMITED (Acc 400001) on 19/10/26 at 01:33 PM Ref: QA1BC2DE7K.
  bank_transfer     Dear NAME, Transaction Ref: 20090000001 of KES 1,500.00 from A/c 1*****0001 to A/c 0*****9001
                    on 07/10/2026 is Completed Bank Ref: BXXXXXXXXXX01.
  airtime           QA1BC2DE9M confirmed.You bought Ksh100.00 of airtime on 5/11/26 at 10:15 AM.
(Codes, names and numbers above are made up.) A full M-Pesa message may
also carry "Transaction cost, Ksh23.00", read as the fee. Messages forwarded
through WhatsApp keep their "[10/13, 7:15 AM] Name: " prefix, which is
removed first.
"""
import re
from datetime import date
from decimal import Decimal, InvalidOperation

# ---- Splitting a paste into single messages ----

# "[10/13, 7:15 AM] Bro: " (copied from WhatsApp) or "13/10/2026, 07:15 - Bro: "
# (WhatsApp's chat export). The name part is kept short so a colon inside a
# real message can't be mistaken for one.
_WHATSAPP_PREFIX = re.compile(
    r"^\s*(?:\[\d{1,2}/\d{1,2}(?:/\d{2,4})?,\s*\d{1,2}:\d{2}(?:\s?[AaPp][Mm])?\]"
    r"|\d{1,2}/\d{1,2}/\d{2,4},?\s+\d{1,2}:\d{2}(?:\s?[AaPp][Mm])?\s+-)\s*[^:\n]{1,40}:\s*"
)

# Where a new message begins when several are pasted without blank lines
# between them.
_MESSAGE_START = re.compile(
    r"(?=\b[A-Z0-9]{10}\s+[Cc]onfirmed)|(?=\bDear\s)|(?=\bKES\s?[\d,]+(?:\.\d{2})?\s+paid to\b)"
    r"|(?=\b(?:Ksh|KES)\s?[\d,]+(?:\.\d{2})?\s+received in a/c\b)"
)


# A line that carries on the message above it rather than starting a new one:
# the tail of a full M-Pesa SMS, or a line that starts mid-sentence.
_CONTINUATION = re.compile(
    r"^(?:New M-?PESA balance|M-?PESA balance|Transaction cost|Amount you can transact|Pay with M-?PESA|"
    r"Download (?:the )?M-?PESA|Enquiries|Ref:|on \d|at \d|[a-z(,.])"
)
# The same, without "starts with a small letter": when the AI reads the paste,
# a typed line like "gave Derrick 1,500 for fuel" is its own piece, not glued
# to the line above. Only the known tails of an M-Pesa message still join.
_MESSAGE_TAIL = re.compile(
    r"^(?:New M-?PESA balance|M-?PESA balance|Transaction cost|Amount you can transact|Pay with M-?PESA|"
    r"Download (?:the )?M-?PESA|Enquiries|Ref:|on \d|at \d)"
)


def split_messages(text, typed_lines_apart=False):
    """One string per message. Each line starts a new message unless it
    clearly continues the one above (see _CONTINUATION). This errs towards
    splitting on purpose: a wrongly split tail shows up as "Couldn't read",
    while a wrongly joined message would vanish inside the one above it.
    A WhatsApp prefix always starts a new message, and so does the start of
    another M-Pesa or bank message inside one line. With typed_lines_apart
    (the AI reads the rest), only an M-Pesa message's own tail joins the line
    above (_MESSAGE_TAIL)."""
    continues = _MESSAGE_TAIL if typed_lines_apart else _CONTINUATION
    blocks, current = [], []
    for line in (text or "").splitlines():
        without_prefix = _WHATSAPP_PREFIX.sub("", line, count=1).strip()
        is_new = without_prefix != line.strip() or not current or not continues.match(without_prefix)
        if not without_prefix or is_new:
            if current:
                blocks.append(" ".join(current))
            current = [without_prefix] if without_prefix else []
            continue
        current.append(without_prefix)
    if current:
        blocks.append(" ".join(current))

    messages = []
    for block in blocks:
        for piece in _MESSAGE_START.split(block):
            if piece.strip():
                messages.append(piece.strip())
    return messages


# ---- Reading one message ----

_CODE = r"(?P<code>[A-Z0-9]{10})"
_AMOUNT = r"(?:Ksh|KES)\s?(?P<amount>\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+(?:\.\d{2})?)"
_MPESA_WHEN = r"on (?P<day>\d{1,2})/(?P<month>\d{1,2})/(?P<year>\d{2}) at (?P<time>\d{1,2}:\d{2}\s?[AaPp][Mm])"
_CONFIRMED = rf"^{_CODE}\s+(?i:confirmed)\.?\s*"

_PATTERNS = [
    # Order matters: a paybill also looks like send money, so it is tried first.
    ("paybill", re.compile(rf"{_CONFIRMED}{_AMOUNT} sent to (?P<payee>.+?) for account (?P<account>.+?) {_MPESA_WHEN}")),
    ("send_money", re.compile(rf"{_CONFIRMED}{_AMOUNT} sent to (?P<payee>.+?)(?: (?P<phone>(?:\+?254|0)\d{{9}}))? {_MPESA_WHEN}")),
    ("till", re.compile(rf"{_CONFIRMED}{_AMOUNT} paid to (?P<payee>.+?)\.* {_MPESA_WHEN}")),
    ("merchant_receipt", re.compile(
        rf"^{_AMOUNT} paid to (?P<payee>.+?)(?: \(Acc (?P<account>[^)]+)\))? {_MPESA_WHEN} Ref: {_CODE}")),
    ("bank_transfer", re.compile(
        rf"Transaction Ref: (?P<bank_txn>\d+) of {_AMOUNT} from A/c (?P<from_account>\S+) to A/c (?P<to_account>\S+) "
        r"on (?P<day>\d{2})/(?P<month>\d{2})/(?P<year>\d{4}) is Completed\.? Bank Ref: (?P<code>[A-Z0-9]+)")),
    # The bank's receipt to the payer for an M-Pesa paybill payment into a
    # bank account (KCB: "Ksh 1000.00 received in a/c R M MUGO CO ADVOCATES
    # 110***7058 on 25/11/2026 04:05 PM. M-PESA Ref UKPGX36G2J. To reverse,
    # forward this SMS to 16120"): the owner paid that account holder.
    ("bank_paybill_receipt", re.compile(
        rf"^{_AMOUNT} received in a/c (?P<payee>.+?) (?P<account>\d+\*+\d+) on (?P<day>\d{{1,2}})/(?P<month>\d{{1,2}})/"
        rf"(?P<year>\d{{4}}) (?P<time>\d{{1,2}}:\d{{2}}\s?[AaPp][Mm])\.? M-?PESA Ref:? {_CODE}")),
    ("airtime", re.compile(rf"{_CONFIRMED}You bought {_AMOUNT} of airtime(?: for (?P<phone>\d+))? {_MPESA_WHEN}")),
]

_FEE = re.compile(r"Transaction cost,?\s*(?:Ksh|KES)\s?(?P<fee>[\d,]+(?:\.\d{2})?)")
# "has been reversed", "Reversal of ...": not a bank's "To reverse, forward
# this SMS to 16120" footer on an ordinary payment.
_REVERSAL = re.compile(r"\brevers(?:ed|al)\b", re.IGNORECASE)
_MONEY_IN = re.compile(r"You have received|received (?:Ksh|KES)", re.IGNORECASE)

# Payees who are private people. A person may be paid for any kind of work,
# so each payment to one gets its own category choice on the review screen
# (db/finance_logic.py, review_group_key).
_PERSON_TYPES = {"send_money"}


def account_history_key(masked):
    """Where a bank transfer's history sits among the AI's past choices
    (finance_expenses.ai_context): by the masked number it went to, since it
    carries no name."""
    return f"ACCOUNT {masked}"


def _money(text):
    try:
        return Decimal(text.replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None


def clean_payee(name):
    """'Servco Petroleum Limited..' -> 'Servco Petroleum Limited'; double
    spaces collapsed. What the user sees."""
    return re.sub(r"\s+", " ", name or "").strip().rstrip(".").strip()


def payee_key(name):
    """The name a supplier rule is stored under: upper case, single spaces,
    no trailing dots. 'Servco Petroleum Limited..' -> 'SERVCO PETROLEUM LIMITED'."""
    return clean_payee(name).upper()


def _message_date(found, message_type):
    year = int(found["year"])
    if message_type != "bank_transfer":
        year += 2000 if year < 100 else 0
    try:
        return date(year, int(found["month"]), int(found["day"]))
    except ValueError:
        return None


def _payee_for(message_type, found):
    """(payee, label, is_person). The payee is who was paid, only when the
    message names them; otherwise None and the user may type one. The label
    is what the review screen shows for a payee-less message and what its
    supplier rule is keyed on (a masked bank account is stable, a name is not
    there to key on)."""
    if message_type == "bank_transfer":
        to_account = found["to_account"]
        if to_account.startswith("+254") or to_account.startswith("254"):
            return None, f"Bank to M-Pesa {to_account}", True
        return None, f"Bank A/c {to_account}", False
    if message_type == "airtime":
        return None, "Airtime", False
    name = clean_payee(found["payee"])
    return name, name, message_type in _PERSON_TYPES


def read_message(text, today):
    """One message in, one result out. result['status'] is one of:
      expense       read completely; amount, code and date are from the text
      reversal      mentions a reversal: shown for the user to act on, never saved
      money_in      money received, not an expense
      unrecognised  no pattern matched; the text is shown as it is
    """
    flat = re.sub(r"\s+", " ", text).strip()
    # Only a message with a transaction code is M-Pesa's or the bank's own
    # word on a reversal or money received; a typed line ("the token payment
    # got reversed so I paid again") is left for the AI or the cash reader.
    is_transaction_text = _CODE_LIKE.search(flat) is not None
    if is_transaction_text and _REVERSAL.search(flat):
        return {"status": "reversal", "source_message": text}
    if is_transaction_text and _MONEY_IN.search(flat):
        return {"status": "money_in", "source_message": text}

    for message_type, pattern in _PATTERNS:
        found = pattern.search(flat)
        if not found:
            continue
        amount = _money(found["amount"])
        spent_on = _message_date(found, message_type)
        if amount is None or amount <= 0 or spent_on is None:
            return {"status": "unrecognised", "source_message": text,
                    "reason": "The amount or date in this message couldn't be read."}
        payee, label, is_person = _payee_for(message_type, found)
        groups = found.groupdict()
        account = clean_payee(groups.get("account")) or None
        fee_found = _FEE.search(flat)
        fee = _money(fee_found["fee"]) if fee_found else None

        key = payee_key(label)
        rule_keys = [f"{key}|{account.upper()}", key] if account else [key]

        warnings = []
        if spent_on > today:
            warnings.append("The date in this message is in the future. Check it against the phone.")
        return {
            "status": "expense",
            "message_type": message_type,
            "reference": found["code"],
            "spent_on": spent_on,
            "time": groups.get("time"),
            "amount": amount,
            "fee": fee if fee and fee > 0 else None,
            "payee": payee,
            "label": label,
            "account": account,
            "bank_txn": groups.get("bank_txn"),
            # The masked number a bank transfer went to ("+254**8687"): the
            # only thing tying it to earlier payments, since it has no name.
            "to_account": groups.get("to_account"),
            "is_person": is_person,
            "method": "bank" if message_type == "bank_transfer" else "mpesa",
            "rule_keys": rule_keys,
            "source_message": text,
            "warnings": warnings,
            # Invoice lines or notes pasted under it (read_messages), and the
            # tax one of them states.
            "details": [],
            "tax": None,
        }

    return {"status": "unrecognised", "source_message": text,
            "reason": "This doesn't look like an M-Pesa or bank payment message the app knows."}


# A line pasted under a payment that isn't a payment itself: an invoice line
# or a note ("Bulk SMS Sender ID KSh5,800.00", "16.00% Tax KSh928.00"). A
# payment message always carries a transaction code (letters AND digits) or a
# date; a detail line has neither.
_CODE_LIKE = re.compile(r"\b(?=[A-Z0-9]*\d)(?=[A-Z0-9]*[A-Z])[A-Z0-9]{8,}\b")
_DATE_LIKE = re.compile(r"\b\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}\b|\b\d{4}-\d{2}-\d{2}\b")
# The tax on an invoice line: "16.00% Tax KSh928.00", "VAT KES 160".
_TAX_LINE = re.compile(
    r"\b(?:VAT|Tax)\b.*?(?:Ksh|KES)\s?(?P<tax>\d{1,3}(?:,\d{3})+(?:\.\d{2})?|\d+(?:\.\d{2})?)", re.IGNORECASE)


def is_detail_line(text):
    return not _CODE_LIKE.search(text) and not _DATE_LIKE.search(text)


def attach_detail(expense, line):
    """Adds an invoice line or note to the payment above it. It is kept with
    the original message (saved with the expense) and, when it says Tax or
    VAT, gives the expense its tax: only one such line, and never more than
    the amount, or the user is warned and no tax is set. Also used on save for
    a piece the AI said belongs to a payment (finance_ai.apply_attachments)."""
    expense["details"].append(line)
    expense["source_message"] = f"{expense['source_message']}\n{line}"
    found = [_money(m["tax"]) for d in expense["details"] for m in _TAX_LINE.finditer(d)]
    taxes = {t for t in found if t is not None and t > 0}
    expense["tax"] = None
    expense["warnings"] = [w for w in expense["warnings"] if not w.startswith("Tax:")]
    if len(taxes) > 1:
        expense["warnings"].append("Tax: more than one tax line under this message; type the tax in the edit box.")
    elif taxes and max(taxes) > expense["amount"]:
        expense["warnings"].append("Tax: the tax line is more than the amount paid, so it was left out.")
    elif taxes:
        expense["tax"] = taxes.pop()


def read_messages(text, today, attach_details=True):
    """Every message in a paste, in order. The same code pasted twice in one
    go is returned once, the second copy marked 'repeated'. With
    attach_details, lines right under a payment that aren't payments
    themselves (is_detail_line) become that payment's details instead of
    "couldn't read" entries; without it they are left for the AI to place."""
    results, seen = [], set()
    # Without the rules placing detail lines, the AI does: keep typed lines apart for it.
    for message in split_messages(text, typed_lines_apart=not attach_details):
        previous = results[-1] if results else None
        if attach_details and previous and previous["status"] == "expense" and is_detail_line(message):
            attach_detail(previous, message)
            continue
        result = read_message(message, today)
        reference = result.get("reference")
        if reference and reference in seen:
            result = {"status": "repeated", "reference": reference, "source_message": message}
        elif reference:
            seen.add(reference)
        results.append(result)
    return results


# ---- Cash: one line per expense, e.g. "fuel 2000" ----

# Which category a cash line's words point to. Checked in order; the first
# word found wins. Category names must match expense_categories exactly; a
# name that isn't there just leaves the line uncategorised.
CASH_KEYWORDS = [
    (("fuel", "petrol", "diesel", "fare", "transport", "boda", "matatu", "parking"), "Transport & fuel"),
    (("airtime", "sms", "bundle", "bundles", "data"), "Airtime & SMS"),
    (("salary", "salaries", "wage", "wages"), "Salaries"),
    (("commission", "commissions"), "Agent commissions"),
    (("rent",), "Office rent"),
    (("token", "tokens", "kplc", "power", "electricity", "solar", "battery", "batteries"), "Power & solar"),
    (("repair", "repairs", "spares", "connector", "connectors", "patchcord", "splice"), "Spares & repairs"),
    (("bandwidth", "upstream", "internet"), "Upstream bandwidth"),
    (("licence", "license", "permit", "tax", "kra", "ca"), "Licences & taxes"),
    (("advert", "adverts", "posters", "flyers", "marketing"), "Marketing"),
]

_CASH_NUMBER = re.compile(r"(?:(?:ksh|kes)\s?)?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d{2}))?(?:\s?/=)?", re.IGNORECASE)
_CASH_MARKED = re.compile(r"(?:ksh|kes)\s?(\d{1,3}(?:,\d{3})+|\d+(?:\.\d{2})?)|(\d{1,3}(?:,\d{3})+|\d+)\s?/=", re.IGNORECASE)


def cash_category(description):
    words = set(re.findall(r"[a-z]+", description.lower()))
    for keywords, category in CASH_KEYWORDS:
        if words & set(keywords):
            return category
    return None


# A lone, unmarked number below this is more likely a count than money:
# "5 Nokia routers" was read as KSh 5 (2026-11-28). Smaller amounts are fine
# when marked: "parking ksh 50".
SMALLEST_UNMARKED_CASH = Decimal("100")


def read_cash_line(line):
    """'fuel 2000' -> amount 2000, description 'fuel'. With more than one
    number the amount must be marked ('ksh 2000' or '2000/='): the app
    never guesses which number is the money. A lone number under KSh 100
    must be marked too (SMALLEST_UNMARKED_CASH)."""
    text = re.sub(r"\s+", " ", line).strip()
    numbers = _CASH_NUMBER.findall(text)
    if not numbers:
        return {"status": "unrecognised", "source_message": line,
                "reason": "No amount found. Write it like: fuel 2000"}
    if len(numbers) == 1:
        amount_text = numbers[0][0] + ("." + numbers[0][1] if numbers[0][1] else "")
        description = _CASH_NUMBER.sub("", text, count=1)
        small = _money(amount_text)
        if small is not None and small < SMALLEST_UNMARKED_CASH and not _CASH_MARKED.search(text):
            return {"status": "unrecognised", "source_message": line,
                    "reason": f"Is {amount_text} a count or the money? Cash amounts under KSh 100 need marking, "
                              f"like: parking ksh 50. (This box is only for money paid in cash; to say what an "
                              f"M-Pesa or bank payment was for, use its card's \"What was it for?\" box.)"}
    else:
        marked = _CASH_MARKED.findall(text)
        if len(marked) != 1:
            return {"status": "unrecognised", "source_message": line,
                    "reason": "More than one number: mark the amount, like: 2 litres oil ksh 500"}
        amount_text = marked[0][0] or marked[0][1]
        description = _CASH_MARKED.sub("", text, count=1)
    amount = _money(amount_text)
    description = re.sub(r"\s+", " ", description).strip(" -,:")
    if amount is None or amount <= 0:
        return {"status": "unrecognised", "source_message": line, "reason": "The amount must be more than zero."}
    if not description:
        return {"status": "unrecognised", "source_message": line,
                "reason": "Say what the money was for, like: fuel 2000"}
    return {"status": "expense", "message_type": "cash", "reference": None, "amount": amount,
            "fee": None, "payee": None, "label": description, "description": description, "method": "cash",
            "is_person": False, "rule_keys": [],
            "keyword_category": cash_category(description), "source_message": line, "warnings": []}


def read_cash_lines(text):
    return [read_cash_line(line) for line in (text or "").splitlines() if line.strip()]


def read_paste(text, today, mode):
    """The one "paste or type anything" box: (message items, cash items).
    M-Pesa and bank messages are always read here, exactly.
      "ai":     everything else is left as it is ('unrecognised') for the AI
                to sort out (db/finance_ai.py).
      "manual": no AI (switched off, out of credit, or both down). Lines
                under a payment become its details, and any other line with
                no code or date is read as a cash line ("fuel 2000"); what
                still can't be read shows why."""
    if mode == "ai":
        return read_messages(text, today, attach_details=False), []
    messages, cash = [], []
    for item in read_messages(text, today, attach_details=True):
        line = item["source_message"]
        if item["status"] == "unrecognised" and is_detail_line(line):
            as_cash = read_cash_line(line)
            if as_cash["status"] == "expense":
                cash.append(as_cash)
                continue
            item = dict(item, reason=as_cash["reason"])
        messages.append(item)
    return messages, cash
