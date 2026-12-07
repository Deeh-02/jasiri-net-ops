"""The AI on the Expenses screen (Phase 7B): it reads whatever the owner
pastes or types and works out the expenses, like an assistant would. It
SUGGESTS, never decides: everything is shown with a ✨ and saved only when
the user saves, and nothing it says can set an amount, a code or a date by
itself.

Who answers: Claude (Sonnet 5.5, high effort, db/claude.py) first. When
Claude fails, refuses or replies with something unusable, DeepSeek
(db/deepseek.py) is asked the same question instead. When neither can
answer, the page reads the paste again with the app's own rules ("manual",
finance_messages.read_paste) and the owner picks categories by hand.

What it is asked, in ONE call per paste:
  - a category, type and title for every payment the app read itself
    (M-Pesa and bank messages) and has no rule for; a title alone for those a
    saved rule already filled;
  - what every other piece of the paste is (pieces, in order): an expense
    told in words ("gave Derrick 1,500 cash for fuel yesterday"), detail
    about one of the payments (an invoice line, a note), or neither. An
    expense with no amount comes back with a question for the owner.

The safety rails (verify_found, run when the answer arrives AND again on
save): every amount, code and date must be quoted word for word from the
pasted text, and the app reads them itself: "2k" is 2,000 because the app
says so; "yesterday" or "Monday" is turned into a day by the app, never the
AI. A quote that isn't in the text drops that expense. An amount the owner
types in answer to a question counts as their own text.

What it learns from: the owner's own past choices, sent with each question
(finance_expenses.ai_context): how each payee in the paste was categorised
before, and the latest expenses as examples. So a category the owner
corrects and saves shapes the next suggestion, with no rule needed.

What it is never sent: phone numbers and balances (scrub()), accounts that
look like a phone number or a name. People's names do go, by the owner's
choice on 2026-11-28, to both Claude and DeepSeek.

Off unless FINANCE_AI_ENABLED is true AND a key for Claude or DeepSeek is
set; then the screen works in manual mode from the start.
"""
import json
import logging
import os
import re
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from db import claude, deepseek
from db.finance_messages import account_history_key, attach_detail, payee_key

log = logging.getLogger(__name__)

MAX_NOTE_LENGTH = 500
MAX_PAYEES_PER_CALL = 60
MAX_PIECES_PER_CALL = 40
MAX_PAYMENTS_SHOWN = 5
FALLBACK_CATEGORY = "Other"


def is_enabled():
    flag = os.environ.get("FINANCE_AI_ENABLED", "").strip().lower()
    return flag in ("1", "true", "yes", "on") and (claude.is_configured() or deepseek.is_configured())


# ---- Keeping private details out of what is sent ----

# Kenyan mobiles in every form seen (0712..., 254712..., +254 712...) and the
# masked forms banks use (+254*****7196, 0*****9077).
_PHONE = re.compile(r"(?:\+?254|\b0)\s?[17]\d{2}\s?\d{3}\s?\d{3}\b|\+?254\*+\d+|\b0\*+\d+|\b\d\*+\d+")
# Balance clauses: everything from the phrase to the end of its sentence.
_BALANCE = re.compile(
    r"(?:New M-?PESA balance is|M-?PESA balance is|balance is now|Your account balance is|"
    r"Amount you can transact within the day is|Fuliza M-?PESA outstanding amount is|available balance)"
    r"[^.]*(?:\.\d{2})?\.?", re.IGNORECASE)


def scrub(text):
    """Phone numbers and balances out; everything else as it was."""
    text = _BALANCE.sub("[balance removed]", text or "")
    return _PHONE.sub("[number removed]", text)


def ai_safe_account(account):
    """An account number goes only if it looks like a code: one word, no
    spaces (a name), not a phone number. 'smstopup' yes, '254700000001' no,
    'Jane Doe' no."""
    if not account or not re.fullmatch(r"[A-Za-z0-9_\-]{1,24}", account):
        return None
    if _PHONE.search(account) or re.fullmatch(r"\d{9,}", account):
        return None
    return account


# ---- Building the request ----

PROMPT = """You are the bookkeeping assistant of a small Kenyan internet service provider \
(fibre PPPoE customers and WiFi hotspots). The owner pastes or types whatever they have about \
money paid out: M-Pesa and bank messages, invoice lines, WhatsApp notes, plain words like \
"gave Derrick 1,500 cash for fuel yesterday, paid KPLC 2k token". Work out what they mean, \
the way a sharp assistant would. Reply with one JSON object only, no other text.

You get:
- "paste": everything the owner pasted or typed, exactly as they wrote it (phone numbers and \
balances removed). Read it first, the way a sharp assistant reads a message from their \
boss: what was paid, to whom, for what, and what the owner is telling you. Lines may be \
messages, invoice lines, notes, answers, slang, Swahili or Sheng, in any order and any \
format. The rest of the input is the same paste cut into parts the app can check (the \
payments it read, and every other piece with an id); answer about those parts, but \
understand them from the paste as a whole.
- "categories": the only allowed category names.
- "examples": the owner's own recent expenses, newest first, as they categorised them. \
They show this business's habits (what counts as "Network equipment" rather than "Spares \
& repairs", who is paid a salary, and so on). Follow those habits over general rules.
- "payees": payments the app already read from M-Pesa or bank messages, needing a \
category. Each has who was paid ("payee", null when the message gives no name), the \
message "type", "is_person" (a private person, not a business), the "payments" (amount in \
KSh and date), "what_for" (the owner's own words about this payment, when given: it \
outranks everything else) and "history": how earlier payments to this same payee (or, for \
a bank transfer, to the same masked number) were categorised, most used first, with some \
of their descriptions and who the owner said was paid ("known_as"), and "lines_below": the \
pieces of the paste right under this payment (also listed in "pieces"), usually the owner \
saying what it was for. For each, give:
  "category": the best name EXACTLY as written in "categories" ("Other" only if nothing fits);
  "kind": "capital" only for equipment bought to keep for years (routers, OLTs, solar \
panels, vehicles, tools), otherwise "operating";
  "description": the expense's title, 2 to 6 words saying what was bought or paid for \
(e.g. "SMS top-up", "Motorbike fuel", "5 Nokia routers", "E-Citizen fee"). Use what_for, \
then lines_below and any other pieces that describe the payment, then the name and the \
history; null only if nothing hints at it;
  "items": what the payment bought, when its lines or pieces list items with prices \
("Adapter boxes 2 boxes@350x2=700 ... Cat6 6 rolls@5300x6=31,800"): one entry per item, \
"name" short and plain ("Cat6 cable"), "quantity_text" exactly as written ("6 rolls") or \
null, "unit_price_text" (the price of one) and "total_text" (that item's total) exactly as \
written ("5300", "31,800") or null. Never a tax, subtotal, total or discount line, and no \
working out: the app reads the figures. [] when no items are listed;
  "payee": who was actually paid, only when "payee" is null (a bank transfer to a masked \
number): a name the pieces say ("paid Gibson Ndunge") or, failing that, the history's \
"known_as"; otherwise null;
  "why": at most 12 words on what the choice rests on, e.g. "18 of 19 past payments were fuel";
  "confident": true only when the owner's words, the history or the name make the category \
clear. A person paid for many kinds of work (history spread over several categories) with \
nothing said about this payment: pick the likeliest and give false.
- "titles": payments the app read whose category a saved rule already gives (shown with \
"category"). For each, give "title", worded as a "description" above, and "items" and \
"payee" as for payees.
- "already_saved": payment messages in the paste that are already in the books (saved \
before), with the title they were saved under ("saved_as"). Never add one again (not in \
found, not asked about), but they are part of what the owner pasted.
- One line can be about several payments at once: "14 Nokia routers" above or below two \
receipts means the two together bought 14 routers. Then each payment's title says its own \
share, never the whole: from what the paste says, from an already-saved title ("6 Nokia \
routers" saved, so the other receipt is "8 Nokia routers"), or from the price per item \
the history shows when it fits every payment exactly (1,000 a router: 6,000 is 6 routers). \
When the shares aren't clear, leave the count out ("Nokia routers"). The same goes for \
items: each payment lists only what it paid for.
- "pieces": everything else in the paste, in order, each with "comes_after": the id of the \
payment just above it ("p…" or "t…"), or null. Pieces include payment messages in formats \
the app doesn't know, from any bank or M-Pesa: read each from its whole text and work out \
who paid whom. The owner paid when the money went from them to someone else: "sent to", \
"paid to", "debited", "received in a/c SOME ADVOCATES 110***7058" (a bank's receipt to \
the payer), or a shop's or supplier's receipt to its customer, the owner ("Payment \
received ... from you", "Thank you for shopping with us"): a message sent TO the owner \
saying someone else received money FROM them is the owner paying. It is money in only when the owner (or their account) received it: \
"You have received", "credited to your account", "received from <a customer>". It is a \
reversal only when it says a transaction was reversed; a footer such as "To reverse, \
forward this SMS to 16120" is not one. Sort every piece into one of these:
  (a) Detail about one of the payments (an invoice line, a subtotal, a tax line, a note \
about it, even one written above it): list it in "attach" with "to": that payment's id. A \
short line right under a payment that names an item, service or purpose ("6 Nokia \
Routers", "LIPA10WIFI KCB ACCOUNT Name Search", "for the Mwiki site") is the owner saying \
what that payment was for: attach it and build that payment's title from it. Leave such a \
line out only when it plainly isn't about the payment.
  (b) Money paid out that the app didn't read (a cash payment told in words, a payment \
message in a format the app doesn't know, one line naming several payments): add one entry \
to "found" per expense, with "pieces": the ids of every piece it comes from. Copy \
"amount_text" EXACTLY as written in the pieces, the money only (e.g. "1,500", "2k", \
"KSh 400", "1500/=", "500 bob", "ngiri mbili", "two thousand"), without working anything \
out: the app reads it. Where a total is written, use the total. Where only a price for \
one and a count are written ("3 fundis 500 each"), give the price for one as \
"amount_text" ("500") and the count exactly as written as "count_text" ("3"); otherwise \
"count_text": null. "date_text": the day exactly as written ("19/11/26", "yesterday", \
"Monday", "jana", "the 20th", "Nov 21", "last week Tuesday") or null if no day is \
said; "code" (a transaction code) exactly as written or null; "method": "cash", "mpesa" or "bank" if the words say, else null; \
"payee" (who was paid) or null; "description" (its title), "category", "kind" and \
"items" as for payees. If the amount isn't given anywhere, give "amount_text": null and "question": a \
short question for the owner, e.g. "How much did you pay Derrick for transport?"; \
otherwise "question": null. Ask the same way, offering your working, when the amount \
spent needs sums beyond a count (change given back, "5,000 less 500": "Was it KSh 4,500, \
5,000 less the 500 change?") or is in another currency ("How much in KSh was the $20?").
  (c) Neither (a greeting, money received, a refund, a failed or cancelled payment, a \
payment still to be made, a note about the whole batch, noise): list it in "ignore" with a \
short "why". A note about the whole batch still guides your choices.
  (d) Something only the owner can settle: list it in "ask" with a short, friendly \
"question" and, to pre-fill their answer, "amount_text" and "date_text" quoted as for \
found (or null). This screen is for money going out, so money coming in that the owner \
pasted here (a transfer from their bank, a withdrawal, cash from someone) usually means \
they spent it: ask what they paid with it ("You received KSh 5,000 from KCB on 27 Nov: \
what did you pay with it?"), unless it is plainly a customer paying them (ignore that). \
Ask too when a line clearly matters but you can't tell what it is. Ask only what you \
can't work out: if another piece of the paste already says what the money was ("This was \
Petty cash", "used it for fuel" next to "You have received Ksh5,000.00 from KCB"), that \
is the owner's answer. Put both pieces in one found expense (the amount and day from the \
message, the title and category from the words, following how the examples file such \
things) and don't ask. A note can only be "about the whole batch" when the batch has \
more than one payment; next to a single message, it is about that message.
A piece may carry "owner_said": the owner's own answer about it. It outranks everything \
else: use it to put the piece in found (its amount and day may be in the answer) or \
ignore, and don't ask about it again.
A payment message the app couldn't read that shows a transaction cost: the cost is its \
own expense (category for M-Pesa or bank charges), as the app does for messages it reads. \
Cash withdrawn at an agent or ATM is not an expense itself (the money just became cash), \
only its cost is, unless the words say what the cash paid for. A Fuliza message ("Fuliza \
M-PESA amount is Ksh 450.00. Interest charged Ksh 4.50") is an overdraft that topped up a \
payment shown in its own message: only the interest or access fee is an expense, never \
the Fuliza amount or the outstanding total, and there is nothing to ask. Words that repeat a payment \
the app already read ("paid John 6k for the routers" under John's message) are detail \
for it (attach), not a second expense. Something clearly personal (school fees, \
groceries for home) is not a business expense: ignore it and say so.
Every piece goes in exactly one of attach, found (via its pieces), ignore or ask.

Reply shape:
{"payees": [{"id": "p1", "category": "...", "kind": "operating", "description": "...", \
"items": [{"name": "Cat6 cable", "quantity_text": "6 rolls", "unit_price_text": "5300", \
"total_text": "31,800"}], "payee": null, "why": "...", "confident": true}],
 "titles": [{"id": "t1", "title": "...", "items": [], "payee": null}],
 "found": [{"pieces": ["f1"], "amount_text": "1,500", "count_text": null, "date_text": "yesterday", "code": null, \
"method": "cash", "payee": "Derrick", "description": "Motorbike fuel", "category": "...", \
"kind": "operating", "items": [], "question": null}],
 "attach": [{"piece": "f2", "to": "p1"}],
 "ask": [{"piece": "f4", "question": "...", "amount_text": "Ksh5,000.00", "date_text": "27/11/26"}],
 "ignore": [{"piece": "f3", "why": "..."}]}"""


def reply_schema(category_names):
    """The reply shape as a JSON schema, for Claude, whose API holds the
    reply to it. (DeepSeek only has the shape in PROMPT, so parse_reply
    checks every field either way.)"""
    text_or_null = {"anyOf": [{"type": "string"}, {"type": "null"}]}

    def one_of_or_null(values):
        return {"anyOf": [{"type": "string", "enum": list(values)}, {"type": "null"}]}

    def shape(properties):
        return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}

    item = shape({"name": {"type": "string"}, "quantity_text": text_or_null, "unit_price_text": text_or_null,
                  "total_text": text_or_null})
    items = {"type": "array", "items": item}
    payee = shape({"id": {"type": "string"}, "category": {"type": "string", "enum": list(category_names)},
                   "kind": {"type": "string", "enum": ["operating", "capital"]}, "description": text_or_null,
                   "items": items, "payee": text_or_null, "why": {"type": "string"}, "confident": {"type": "boolean"}})
    title = shape({"id": {"type": "string"}, "title": text_or_null, "items": items, "payee": text_or_null})
    found = shape({"pieces": {"type": "array", "items": {"type": "string"}}, "amount_text": text_or_null,
                   "count_text": text_or_null,
                   "date_text": text_or_null, "code": text_or_null, "method": one_of_or_null(("cash", "mpesa", "bank")),
                   "payee": text_or_null, "description": text_or_null, "category": one_of_or_null(category_names),
                   "kind": one_of_or_null(("operating", "capital")), "items": items, "question": text_or_null})
    attach = shape({"piece": {"type": "string"}, "to": {"type": "string"}})
    ignore = shape({"piece": {"type": "string"}, "why": {"type": "string"}})
    ask = shape({"piece": {"type": "string"}, "question": {"type": "string"}, "amount_text": text_or_null,
                 "date_text": text_or_null})
    return shape({"payees": {"type": "array", "items": payee}, "titles": {"type": "array", "items": title},
                  "found": {"type": "array", "items": found}, "attach": {"type": "array", "items": attach},
                  "ignore": {"type": "array", "items": ignore}, "ask": {"type": "array", "items": ask}})


# Review statuses the AI is asked about: a category and title for payments
# with no rule yet, a title alone for those a rule filled.
_ASKED_ABOUT = ("needs_category", "ready")

# Pieces of the paste the AI reads: what the app couldn't read, and what its
# simple rules took for a reversal or money received, which the AI may
# overrule (a bank's "To reverse, forward this SMS" footer on a payment, a
# receipt to the payer saying "received in a/c ..."). The rule's guess is not
# sent: it swayed the AI more than the text did.
_PIECE_STATUSES = ("unrecognised", "reversal", "money_in")


def is_piece(item):
    return item["status"] in _PIECE_STATUSES and item["key"].startswith("message-")


def history_keys(review):
    """The payee names whose past expenses the AI should see: every named
    payee in the paste that will be saved."""
    return sorted({payee_key(i["payee"]) for i in review if i["status"] in _ASKED_ABOUT and i.get("payee")})


def masked_accounts(review):
    """The masked numbers of nameless bank transfers in the paste: their
    history is found by number instead."""
    return sorted({i["to_account"] for i in review
                   if i["status"] in _ASKED_ABOUT and not i.get("payee") and i.get("to_account")})


def _history_for(item, history):
    if item.get("payee"):
        return history.get(payee_key(item["payee"]), [])
    if item.get("to_account"):
        return history.get(account_history_key(item["to_account"]), [])
    return []


def _real_names(names):
    """Names the owner typed for a payee, without ones that are just a
    masked number ('A/c +254**8687')."""
    return [n for n in names if n and "*" not in n]


def _past_choices(entries):
    """A payee's history, as sent: no phone numbers anywhere."""
    return [{"category": e["category"], "kind": e["kind"], "payments": e["payments"], "total": str(e["total"]),
             "descriptions": [scrub(d)[:120] for d in e["descriptions"]],
             "known_as": [scrub(n)[:80] for n in _real_names(e.get("known_as") or [])]} for e in entries]


def row_key(item):
    """How the page finds a payment's row: its review group for one still
    needing a category, its own key for one a rule filled."""
    return item["group_key"] if item["status"] == "needs_category" else item["key"]


def nameless_rows(review):
    """Row keys of the payments asked about whose message names no one (a
    bank transfer to a masked number): the only ones given a payee."""
    return {row_key(i) for i in review if i["status"] in _ASKED_ABOUT and not i.get("payee")}


def known_payees(review, history):
    """{row key: name} for nameless bank transfers whose number the owner
    has named before ('+254**8687' was Gibson Ndunge), so the page can fill
    the "Paid to" box. Worked out from saved expenses, not by the AI."""
    known = {}
    for item in review:
        if item["status"] not in _ASKED_ABOUT or item.get("payee") or not item.get("to_account"):
            continue
        for entry in _history_for(item, history):
            names = _real_names(entry.get("known_as") or [])
            if names:
                known[row_key(item)] = names[0]
                break
    return known


def _example(row):
    return {"payee": scrub(row["payee"]) or None, "category": row["category"], "kind": row["kind"],
            "description": scrub(row["description"])[:120] or None, "amount": str(row["amount"])}


def _about_payee(item, history, typed):
    """What is sent about who one payment went to (its payments are added by
    the caller). typed is what the owner wrote as its title, if anything."""
    is_cash = item["method"] == "cash"
    return {
        "payee": scrub(item.get("payee")) or None,
        "type": item.get("message_type") or ("cash" if is_cash else None),
        "is_person": bool(item.get("is_person")),
        "account": ai_safe_account(item.get("account")),
        "what_for": scrub(typed or (item.get("description") if is_cash else ""))[:200] or None,
        "details": [scrub(line)[:200] for line in (item.get("details") or [])[:6]],
        "payments": [],
        "total": Decimal("0"),
        "history": _past_choices(_history_for(item, history)),
    }


def _add_payment(entry, item):
    if len(entry["payments"]) < MAX_PAYMENTS_SHOWN:
        spent_on = item.get("spent_on")
        entry["payments"].append({"amount": str(item["amount"]), "date": spent_on.isoformat() if spent_on else None})
    entry["total"] += item["amount"]


def _payee_groups(review, history, what_for):
    """The payments still needing a category, one entry per review group
    (finance_logic.review_group_key): {group_key: what is sent about it}.
    what_for is the owner's own words per group, typed on the review card."""
    groups = {}
    for item in review:
        if item["status"] != "needs_category":
            continue
        typed = (what_for.get(item["group_key"]) or "").strip()
        _add_payment(groups.setdefault(item["group_key"], _about_payee(item, history, typed)), item)
    return groups


def _title_requests(review, history, categories):
    """Rule-filled payments, one entry each (the page shows them one per
    row): {item key: what is sent about it}, for a title only."""
    names = {c["id"]: c["name"] for c in categories}
    requests = {}
    for item in [i for i in review if i["status"] == "ready"][:MAX_PAYEES_PER_CALL]:
        entry = dict(_about_payee(item, history, ""), category=names.get(item["suggestion"]["category_id"]))
        _add_payment(entry, item)
        requests[item["key"]] = entry
    return requests


MAX_PASTE_SENT = 8000


def build_request(review, note, categories, history=None, examples=None, what_for=None, only=None, answers=None,
                  paste=None):
    """(payload sent to the AI, id -> group key / item key). Payees are the
    'needs_category' review groups; pieces are everything the app couldn't
    read (finance_messages.read_paste in "ai" mode leaves them all to it).
    history and examples come from finance_expenses.ai_context. With `only`
    (a group key), just that one group is asked about again, after the owner
    typed what it was for on its card. With `answers` ({piece key: what the
    owner said}), just those pieces are asked about again, each with the
    owner's answer ("owner_said"). `paste` is the whole text as the owner
    wrote it, sent too (scrubbed) so the AI reads it as a whole."""
    payees, ids = [], {}
    groups = _payee_groups(review, history or {}, what_for or {})
    if only is not None or answers:
        groups = {key: group for key, group in groups.items() if key == only}
    for n, (group_key, group) in enumerate(list(groups.items())[:MAX_PAYEES_PER_CALL], start=1):
        ids[f"p{n}"] = group_key
        payees.append(dict(group, id=f"p{n}", total=str(group["total"])))

    titles = []
    if only is None and not answers:
        for n, (item_key, entry) in enumerate(_title_requests(review, history or {}, categories).items(), start=1):
            ids[f"t{n}"] = item_key
            titles.append(dict(entry, id=f"t{n}", total=str(entry["total"])))

    pieces = []
    id_of = {key: short_id for short_id, key in ids.items()}
    above, unread = {}, []
    last_payment = None
    for item in review:
        if item["status"] in _ASKED_ABOUT:
            last_payment = id_of.get(item.get("group_key") if item["status"] == "needs_category" else item["key"])
        elif is_piece(item) and only is None and (not answers or item["key"] in answers):
            unread.append(item)
            above[item["key"]] = last_payment
    for n, item in enumerate(unread[:MAX_PIECES_PER_CALL], start=1):
        ids[f"f{n}"] = item["key"]
        pieces.append({"id": f"f{n}", "text": scrub(item["source_message"])[:600], "comes_after": above[item["key"]]})
        if answers and answers.get(item["key"]):
            pieces[-1]["owner_said"] = scrub(answers[item["key"]])[:300]
    # The lines right under a payment, on the payment itself too: they are
    # usually what it was for, and the title is written from them.
    by_id = {entry["id"]: entry for entry in payees + titles}
    for piece in pieces:
        entry = by_id.get(piece["comes_after"])
        if entry is not None and len(entry.setdefault("lines_below", [])) < 6:
            entry["lines_below"].append(piece["text"][:200])

    # Payments in the paste already in the books: never asked about or added
    # again, but a line may cover them together with a new one.
    already_saved = []
    if only is None and not answers:
        for item in review:
            if item["status"] == "duplicate" and len(already_saved) < MAX_PAYEES_PER_CALL:
                saved = item.get("saved_as") or {}
                spent_on = item.get("spent_on")
                already_saved.append({"amount": str(item["amount"]), "date": spent_on.isoformat() if spent_on else None,
                                      "payee": scrub(item.get("payee")) or None,
                                      "saved_as": scrub(saved.get("title"))[:120] or None,
                                      "category": saved.get("category")})

    payload = {
        "paste": scrub(paste or "")[:MAX_PASTE_SENT] or None,
        "categories": [c["name"] for c in categories if c.get("is_active", True)],
        "examples": [_example(row) for row in (examples or [])],
        "payees": payees,
        "titles": titles,
        "already_saved": already_saved,
        "pieces": pieces,
        "note": scrub((note or "").strip())[:MAX_NOTE_LENGTH] or None,
    }
    return payload, ids


def has_work(payload):
    return bool(payload["payees"] or payload["pieces"] or payload["titles"])


# ---- Reading the reply ----

class BadReply(Exception):
    """DeepSeek answered, but not with the JSON asked for."""


def _json_object(content):
    text = (content or "").strip()
    # Tolerate a ```json fence even though JSON output was requested.
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        value = json.loads(text)
    except ValueError:
        raise BadReply()
    if not isinstance(value, dict):
        raise BadReply()
    return value


def _short_text(value, limit):
    if not isinstance(value, str):
        return None
    value = re.sub(r"\s+", " ", value).strip()
    return value[:limit] or None


MAX_ITEMS = 30


def _raw_items(values):
    """The AI's items as quotes, not yet checked (check_items does that)."""
    items = []
    for value in values if isinstance(values, list) else []:
        if not isinstance(value, dict) or not _short_text(value.get("name"), 80):
            continue
        items.append({"name": _short_text(value.get("name"), 80),
                      "quantity_text": _short_text(value.get("quantity_text"), 40),
                      "unit_price_text": _short_text(value.get("unit_price_text"), 40),
                      "total_text": _short_text(value.get("total_text"), 40)})
    return items[:MAX_ITEMS]


def parse_reply(content, ids, categories):
    """{'payees': {group_key: {category_id, kind, description, why, confident}},
        'titles': {item_key: title},   (titles for rule-filled payments)
        'title_payees': {item_key: payee},   (who a rule-filled one paid)
        'found': [{pieces: [piece keys], amount_text, date_text, code, method,
                   payee, title, category_id, kind, question}],  (not yet checked)
        'attachments': {piece key: group key or item key it describes},
        'ignored': {piece key: why}}.
    A category not in the list becomes Other (and not confident); anything
    unexpected is dropped."""
    reply = _json_object(content)
    ids_by_name = {c["name"].lower(): c["id"] for c in categories if c.get("is_active", True)}
    fallback_id = ids_by_name.get(FALLBACK_CATEGORY.lower())

    payees = {}
    for entry in reply.get("payees") or []:
        if not isinstance(entry, dict) or not str(entry.get("id", "")).startswith("p"):
            continue
        group_key = ids.get(entry["id"])
        if group_key is None:
            continue
        name = entry.get("category") if isinstance(entry.get("category"), str) else ""
        listed_id = ids_by_name.get(name.strip().lower())
        category_id = listed_id or fallback_id
        if category_id is None:
            continue
        payees[group_key] = {
            "category_id": category_id,
            "kind": entry.get("kind") if entry.get("kind") in ("operating", "capital") else "operating",
            "description": _short_text(entry.get("description"), 120),
            "payee": _short_text(entry.get("payee"), 120),
            "items": _raw_items(entry.get("items")),
            "why": _short_text(entry.get("why"), 160),
            "confident": entry.get("confident") is True and listed_id is not None,
        }

    def piece_keys(values):
        keys = [ids.get(v) for v in (values if isinstance(values, list) else []) if isinstance(v, str) and v[:1] == "f"]
        return [k for k in keys if k]

    found = []
    for entry in reply.get("found") or []:
        if not isinstance(entry, dict):
            continue
        pieces = piece_keys(entry.get("pieces"))
        if not pieces:
            continue
        name = entry.get("category") if isinstance(entry.get("category"), str) else ""
        found.append({
            "pieces": pieces,
            "amount_text": _short_text(entry.get("amount_text"), 40),
            "count_text": _short_text(entry.get("count_text"), 20),
            "date_text": _short_text(entry.get("date_text"), 60),
            "code": _short_text(entry.get("code"), 40),
            "method": entry.get("method") if entry.get("method") in ("cash", "mpesa", "bank") else None,
            "payee": _short_text(entry.get("payee"), 120),
            "title": _short_text(entry.get("description"), 120),
            # Only a listed category is offered; none leaves it to the user.
            "category_id": ids_by_name.get(name.strip().lower()),
            "kind": entry.get("kind") if entry.get("kind") in ("operating", "capital") else "operating",
            "question": _short_text(entry.get("question"), 160),
            "items": _raw_items(entry.get("items")),
        })

    attachments, ignored = {}, {}
    for entry in reply.get("attach") or []:
        if not isinstance(entry, dict):
            continue
        piece, target = piece_keys([entry.get("piece")]), entry.get("to")
        # Detail goes on a payment the app read: a payee group or a titled row.
        if piece and isinstance(target, str) and target[:1] in ("p", "t") and target in ids:
            attachments[piece[0]] = ids[target]
    for entry in reply.get("ignore") or []:
        if isinstance(entry, dict) and piece_keys([entry.get("piece")]):
            ignored[piece_keys([entry.get("piece")])[0]] = _short_text(entry.get("why"), 160)
    asks = {}
    for entry in reply.get("ask") or []:
        piece = piece_keys([entry.get("piece")]) if isinstance(entry, dict) else []
        question = _short_text(entry.get("question"), 200) if piece else None
        if question and piece[0] not in attachments and piece[0] not in ignored:
            asks[piece[0]] = {"question": question, "amount_text": _short_text(entry.get("amount_text"), 40),
                              "date_text": _short_text(entry.get("date_text"), 60)}

    titles, title_payees, title_items = {}, {}, {}
    for entry in reply.get("titles") or []:
        if not isinstance(entry, dict) or not str(entry.get("id", "")).startswith("t"):
            continue
        item_key = ids.get(entry["id"])
        if item_key is None:
            continue
        title, payee = _short_text(entry.get("title"), 120), _short_text(entry.get("payee"), 120)
        if title:
            titles[item_key] = title
        if payee:
            title_payees[item_key] = payee
        if _raw_items(entry.get("items")):
            title_items[item_key] = _raw_items(entry.get("items"))
    return {"payees": payees, "titles": titles, "title_payees": title_payees, "title_items": title_items,
            "found": found, "attachments": attachments, "ignored": ignored, "asks": asks}


# ---- Checking what the AI found against the owner's own words ----

_MONTHS = {m: n for n, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}


def read_date_text(text):
    """A date the code itself can read: 5/11/26, 05/11/2026, 5-11-2026,
    5.11.2026, 2026-11-05, 5 Nov 2026, 5-Nov-26. Day first, as in Kenya.
    None if it isn't one of those or isn't a real day."""
    text = (text or "").strip()
    try:
        found = re.fullmatch(r"(\d{4})-(\d{1,2})-(\d{1,2})", text)
        if found:
            return date(int(found[1]), int(found[2]), int(found[3]))
        found = re.fullmatch(r"(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{2}|\d{4})", text)
        if found:
            year = int(found[3]) + (2000 if len(found[3]) == 2 else 0)
            return date(year, int(found[2]), int(found[1]))
        found = re.fullmatch(r"(\d{1,2})[ \-]([A-Za-z]{3})[A-Za-z]*[ \-,]+(\d{2}|\d{4})", text)
        if found and found[2].lower() in _MONTHS:
            year = int(found[3]) + (2000 if len(found[3]) == 2 else 0)
            return date(year, _MONTHS[found[2].lower()], int(found[1]))
    except ValueError:
        return None
    return None


# Words for a day, turned into a date by the app, never by the AI.
_DAYS_BACK = {"today": 0, "leo": 0, "yesterday": 1, "jana": 1, "day before yesterday": 2, "juzi": 2}
_WEEKDAYS = {name: n for n, names in enumerate((
    ("monday", "mon", "jumatatu"), ("tuesday", "tue", "jumanne"), ("wednesday", "wed", "jumatano"),
    ("thursday", "thu", "alhamisi"), ("friday", "fri", "ijumaa"), ("saturday", "sat", "jumamosi"),
    ("sunday", "sun", "jumapili"))) for name in names}


_TIME_OF_DAY = r"(?:morning|afternoon|evening|night|asubuhi|mchana|jioni|usiku)"
_DAYS_BACK_SAID = {**_DAYS_BACK, "this morning": 0, "this afternoon": 0, "this evening": 0, "tonight": 0,
                   "last night": 1}


def _day_of_month(day, today):
    """The latest past (or today's) date on that day of the month."""
    year, month = today.year, today.month
    for _ in range(3):
        try:
            candidate = date(year, month, day)
        except ValueError:
            candidate = None
        if candidate and candidate <= today:
            return candidate
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return None


def resolve_day(text, today):
    """A day the app reads from the owner's words: any form read_date_text
    knows; "today", "yesterday", "day before yesterday" (and leo, jana,
    juzi), with a time of day or not ("yesterday morning", "jana jioni",
    "last night"); a weekday ("Monday", "last Friday", "jumamosi": the
    latest one, today included; "last week Tuesday": that day of the week
    before this one, weeks starting Monday); a day and month with no year
    ("5 Nov", "Nov 5th", "5/11": this year, or last year if that would be
    in the future); a day of the month alone ("the 20th", "tarehe 18": the
    latest one). None otherwise."""
    exact = read_date_text(text)
    if exact:
        return exact
    words = re.sub(r"\s+", " ", (text or "").strip().lower()).strip(" .,;:")
    words = re.sub(r"^(?:on|tarehe|siku ya)\s+", "", words)
    words = re.sub(r"^(?:on\s+)?the\s+", "", words)
    if words in _DAYS_BACK_SAID:
        return today - timedelta(days=_DAYS_BACK_SAID[words])
    with_time = re.fullmatch(rf"(.+?) {_TIME_OF_DAY}|{_TIME_OF_DAY} (?:ya |of )?(.+)", words)
    if with_time and (with_time[1] or with_time[2]) in _DAYS_BACK:
        return today - timedelta(days=_DAYS_BACK[with_time[1] or with_time[2]])
    last_week = re.fullmatch(r"last week (\w+)|(\w+) last week|(\w+) of last week", words)
    if last_week:
        weekday = _WEEKDAYS.get(last_week[1] or last_week[2] or last_week[3])
        if weekday is None:
            return None
        this_monday = today - timedelta(days=today.weekday())
        return this_monday - timedelta(days=7) + timedelta(days=weekday)
    weekday = re.sub(r"^(?:last|on|this past|this) ", "", words)
    if weekday in _WEEKDAYS:
        return today - timedelta(days=(today.weekday() - _WEEKDAYS[weekday]) % 7)
    ordinal = r"(\d{1,2})(?:st|nd|rd|th)?"
    day_alone = re.fullmatch(ordinal, words)
    if day_alone:
        return _day_of_month(int(day_alone[1]), today)
    try:
        found = re.fullmatch(rf"{ordinal}(?: of)?[ \-]([a-z]{{3}})[a-z]*", words)
        month_first = re.fullmatch(rf"([a-z]{{3}})[a-z]*\.? {ordinal}(?:,? (\d{{4}}))?", words)
        if found and found[2] in _MONTHS:
            day = date(today.year, _MONTHS[found[2]], int(found[1]))
        elif month_first and month_first[1] in _MONTHS:
            year = int(month_first[3]) if month_first[3] else today.year
            day = date(year, _MONTHS[month_first[1]], int(month_first[2]))
            if month_first[3]:
                return day
        else:
            found = re.fullmatch(r"(\d{1,2})/(\d{1,2})", words)
            day = date(today.year, int(found[2]), int(found[1])) if found else None
    except ValueError:
        return None
    if day and day > today:
        day = day.replace(year=today.year - 1)
    return day


# How an amount may be written: "1,500", "1500.50", "KSh 1,500", "ksh400",
# "Sh. 300", "1500/=", "2,000/-", "500 bob", "2k", "2.5k", "2 thao", "15 thousand".
_AMOUNT_WRITTEN = re.compile(
    r"(?:(?:kshs?|kes|shs?)\.?\s?)?(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"
    r"(?:(?P<k>\s?k)|\s(?P<thousand>thousand|thao|elfu|ngiri))?"
    r"(?:\s?/[=-]|\s?(?:kshs?|kes|shs?|bob|shillings?)\.?)?",
    re.IGNORECASE)

# Money in words, read by the app (never worked out by the AI). English as
# usual ("two thousand five hundred"); Swahili with the count after its
# word ("elfu mbili" 2,000, "elfu mbili mia tano" 2,500, "mia tano na hamsini"
# 550), the thousands count one word only, so "elfu kumi na tano" (15,000
# or 10,005?) is not guessed at: the owner is asked instead.
_EN_NUMBERS = {w: n for n, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen "
    "sixteen seventeen eighteen nineteen".split())}
_EN_NUMBERS.update({w: 10 * n for n, w in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), start=2)})
_SW_UNITS = {w: n for n, w in enumerate("moja mbili tatu nne tano sita saba nane tisa".split(), start=1)}
_SW_TENS = {w: 10 * n for n, w in enumerate(
    "kumi ishirini thelathini arobaini hamsini sitini sabini themanini tisini".split(), start=1)}
_SW_THOUSAND = ("elfu", "ngiri", "thao")
_MONEY_WORDS = re.compile(r"(?:(?:kshs?|kes|shs?)\.?\s)?(?P<words>[a-z][a-z\d\s-]*?)(?:\s(?:kshs?|kes|shs?|bob|shillings?))?",
                          re.IGNORECASE)


def _english_words(words):
    total = current = 0
    seen_number = False
    for word in words:
        if word in _EN_NUMBERS:
            current += _EN_NUMBERS[word]
        elif word == "a":
            current += 1
        elif word == "hundred":
            current = (current or 1) * 100
        elif word == "thousand":
            total, current = total + (current or 1) * 1000, 0
        elif word == "and" and seen_number:
            continue
        else:
            return None
        seen_number = True
    return total + current if seen_number else None


def _swahili_count(words, at, allowed):
    """(value, next position) for one count word at words[at], or None."""
    if at < len(words) and words[at] in allowed:
        return allowed[words[at]], at + 1
    if at < len(words) and words[at].isdigit() and 0 < int(words[at]) < 1000:
        return int(words[at]), at + 1
    return None


def _swahili_words(words):
    at, total = 0, 0
    if at < len(words) and words[at] in _SW_THOUSAND:
        count = _swahili_count(words, at + 1, {**_SW_UNITS, **_SW_TENS})
        if count is None:
            return None
        total, at = count[0] * 1000, count[1]
    if at < len(words) and words[at] == "mia":
        count = _swahili_count(words, at + 1, _SW_UNITS)
        if count is None or count[0] > 9:
            return None
        total, at = total + count[0] * 100, count[1]
        if at < len(words) and words[at] == "na":
            at += 1
        rest = _swahili_count(words, at, _SW_TENS)
        if rest:
            total, at = total + rest[0], rest[1]
            if at < len(words) and words[at] == "na":
                at += 1
            unit = _swahili_count(words, at, _SW_UNITS)
            if unit and unit[0] <= 9:
                total, at = total + unit[0], unit[1]
    return total if total and at == len(words) else None


def read_money_words(text):
    """Money written in words ("ngiri mbili", "two thousand", "mia tano"):
    its value, or None when the words aren't plainly one amount."""
    found = _MONEY_WORDS.fullmatch(re.sub(r"\s+", " ", (text or "").strip().lower()))
    if not found:
        return None
    words = found["words"].replace("-", " ").split()
    # "2 thao" / "elfu 2" mix a figure in.
    value = _english_words(words)
    if value is None:
        value = _swahili_words(words)
    return Decimal(value) if value else None


def read_amount(text):
    """The money in one written amount, read by the app: '2k' -> 2000,
    'ngiri mbili' -> 2000."""
    text = (text or "").strip()
    found = _AMOUNT_WRITTEN.fullmatch(text)
    if not found:
        return read_money_words(text)
    try:
        value = Decimal(found["number"].replace(",", ""))
    except InvalidOperation:
        return None
    return value * 1000 if found["k"] or found["thousand"] else value


def read_count(text):
    """How many, as written ("3", "three", "tatu"), for "3 fundis 500 each":
    a whole number from 2 to 500, or None."""
    words = (text or "").strip().lower()
    if re.fullmatch(r"\d{1,3}", words):
        count = int(words)
    else:
        count = _EN_NUMBERS.get(words) or _SW_UNITS.get(words) or _SW_TENS.get(words)
    return count if count and 2 <= count <= 500 else None


def _quoted(quote, text):
    """Whether `quote` is in `text` as written, on its own (not the tail or
    head of a longer number or word), ignoring case."""
    # A plain number must not be the head of "1,500", "2.5" or "2k"; a
    # comma or full stop after it ("fuel 1000, airtime 500") is punctuation.
    end = r"(?![A-Za-z0-9])" if quote[-1:].isalpha() else r"(?!\d|[,.]\d|\s?[kK](?![A-Za-z]))"
    start = r"(?<![A-Za-z0-9])" if quote[:1].isalpha() else r"(?<!\d)(?<!\d[,.])"
    pattern = re.escape(re.sub(r"\s+", " ", quote.strip())).replace(r"\ ", r"\s+")
    return re.search(rf"{start}{pattern}{end}", text, re.IGNORECASE) is not None


def check_items(raw_items, text):
    """The items the AI listed for a payment, held to its text: a quantity,
    price or total is kept only if it is written there (prices read by
    read_amount, as amounts are); one that isn't is left blank. An item's
    total missing but its quantity and price written is worked out by the
    app ("worked_out"); one that doesn't match quantity × price is flagged
    ("adds_up" False). Returns [{name, quantity, unit_price, total,
    worked_out, adds_up}] with money as text, ready to save. An item none
    of whose figures is written there is kept only if its name is (the AI
    may tidy "Cat6" into "Cat6 cable", but can't add an item)."""
    flat = re.sub(r"\s+", " ", text or "")
    checked = []
    for raw in raw_items or []:
        name = _short_text(raw.get("name"), 80)
        if not name:
            continue

        def money_quoted(field):
            quote = (raw.get(field) or "").strip()
            value = read_amount(quote) if quote else None
            return value if value is not None and value > 0 and _quoted(quote, flat) else None

        quantity_text = (raw.get("quantity_text") or "").strip()
        quantity = quantity_text if quantity_text and _quoted(quantity_text, flat) else None
        count = re.match(r"\d+(?:\.\d+)?", quantity or "")
        count = Decimal(count[0]) if count else None
        unit_price, total = money_quoted("unit_price_text"), money_quoted("total_text")
        worked_out = False
        if total is None and unit_price is not None and count is not None:
            total, worked_out = unit_price * count, True
        if quantity is None and unit_price is None and total is None and name.lower() not in flat.lower():
            continue
        adds_up = None
        if total is not None and unit_price is not None and count is not None:
            adds_up = unit_price * count == total
        checked.append({"name": name, "quantity": quantity,
                        "unit_price": f"{unit_price:.2f}" if unit_price is not None else None,
                        "total": f"{total:.2f}" if total is not None else None,
                        "worked_out": worked_out, "adds_up": adds_up})
    return checked[:MAX_ITEMS] or None


_EACH_WORDS = re.compile(r"\b(?:each|per|apiece|kila)\b|@|\d\s?[x×]\s?\d|\b[x×]\s?\d", re.IGNORECASE)


def verify_found(found, text, today, default_day):
    """What the AI found, as an expense draft, if every figure in it is the
    owner's own: (draft, None), else (None, why). `text` is the pieces it
    came from (plus the owner's answer to its question, if any). The amount
    must be written in the text and readable by read_amount; a code, if
    given, must be in the text; a day must be written in the text and
    readable by resolve_day, or the expense counts on default_day (the "date
    for lines that don't say" box). With count_text ("3 fundis 500 each"),
    the amount is the price of one and the count must be written too: the
    app multiplies them."""
    flat = re.sub(r"\s+", " ", text or "")
    amount_text = (found.get("amount_text") or "").strip()
    if not amount_text:
        return None, "No amount yet."
    amount = read_amount(amount_text)
    if amount is None:
        return None, "The amount isn't written like money."
    if not _quoted(amount_text, flat):
        return None, "That amount isn't in what was pasted."
    if amount <= 0:
        return None, "The amount must be more than zero."
    warnings = []
    # "5 Nokia routers": a small bare number may be a count, not money.
    if amount < 100 and not re.search(r"ksh|kes|/=|/-|bob|sh", amount_text, re.IGNORECASE):
        warnings.append(f"Is {amount_text} the money or a count? Check it before saving.")
    count_text = (found.get("count_text") or "").strip()
    if count_text:
        count = read_count(count_text)
        if count is None or not _quoted(count_text, flat):
            return None, "That count isn't in what was pasted."
        # "2 routers 6,000" is 6,000 for both: only words that say so make
        # the amount a price for one.
        if not _EACH_WORDS.search(flat):
            return None, "Nothing says the amount is for each one."
        amount *= count
        warnings.append(f"{count} × {amount_text} = KSh {amount:,.2f}, worked out by the app. Check it.")

    code = (found.get("code") or "").strip()
    if code and (not re.fullmatch(r"[A-Za-z0-9]{6,24}", code) or not re.search(rf"\b{re.escape(code)}\b", flat)):
        return None, "That code isn't in what was pasted."

    date_text = (found.get("date_text") or "").strip()
    if date_text:
        if date_text.lower() not in flat.lower():
            return None, "That day isn't in what was pasted."
        spent_on = resolve_day(date_text, today)
        if spent_on is None:
            return None, "The day couldn't be read."
    else:
        spent_on = default_day
    if spent_on > today or spent_on.year < 2020:
        return None, "The day is in the future or too far back."

    method = found.get("method")
    if method not in ("cash", "mpesa", "bank"):
        method = "mpesa" if re.fullmatch(r"[A-Z0-9]{10}", code.upper()) else "cash"
    payee = _short_text(found.get("payee"), 120)
    if payee:
        payee = _PHONE.sub("", payee).strip(" -,") or None
    return {
        "status": "needs_category", "message_type": "ai_found", "reference": code.upper() or None,
        "spent_on": spent_on, "amount": amount, "fee": None, "payee": payee,
        "label": payee or "Found by AI", "account": None, "bank_txn": None, "is_person": False,
        "details": [], "tax": None, "method": method, "rule_keys": [], "source_message": text,
        "warnings": warnings, "ai_read": True, "suggestion": None, "description": None,
    }, None


def pieces_text(review, piece_keys, answer=None):
    """The text an expense was found in: its pieces (only ones the app
    couldn't read, or its rules held as a reversal or money in) and the
    owner's answer to the AI's question. None if a piece isn't one of those."""
    by_key = {item["key"]: item for item in review}
    lines = []
    for key in piece_keys:
        piece = by_key.get(key)
        if piece is None or not is_piece(piece):
            return None
        lines.append(piece["source_message"].strip())
    if answer and answer.strip():
        lines.append(answer.strip())
    return "\n".join(lines)


def apply_attachments(review, choices):
    """On save: pieces the AI said describe a payment, and the user kept
    attached (choice 'attached': their keys), are added to that payment as
    details, through the same code a line pasted under it goes through: the
    text is kept with its message and any tax is read by the app's own
    pattern, never taken from the AI. Only pieces the app couldn't read can
    be attached. Returns the keys attached."""
    by_key = {item["key"]: item for item in review}
    attached = set()
    for key, choice in choices.items():
        target = by_key.get(key)
        if target is None or target["status"] not in _ASKED_ABOUT:
            continue
        for piece_key in choice.get("attached") or []:
            piece = by_key.get(piece_key)
            if piece is None or piece["status"] != "unrecognised" or piece_key in attached:
                continue
            attach_detail(target, piece["source_message"].strip())
            attached.add(piece_key)
    return attached


def apply_items(review, choices):
    """On save: the items the AI listed for each payment the user kept,
    checked against that payment's own text as saved (its message, the lines
    under it and the pieces attached to it), so a figure that isn't written
    there is left blank."""
    for item in review:
        choice = choices.get(item["key"])
        if item["status"] in _ASKED_ABOUT and choice and choice.get("items"):
            item["items"] = check_items(choice["items"], item["source_message"])


def apply_found(review, choices, today, default_day):
    """On save: each expense the AI found, and the user kept (choice key
    'found-…' carrying 'found': its pieces and quotes), is checked again
    against the pasted text and added to the review as a payment to save.
    A code is saved once (expenses.reference is unique): when one message
    paid for several expenses ("3,000 salary and 2,000 fuel", money from
    the bank spent two ways), or carries a code a payment the app read
    already has, the later ones are saved as CODE-2, CODE-3 (as a fee is
    CODE-FEE), so none is lost and pasting the message again still finds
    them all saved. Returns the new review list and any problems by key."""
    updated, problems = list(review), {}
    taken = {i["reference"] for i in review if i.get("reference")}
    for key, choice in choices.items():
        found = choice.get("found")
        if not key.startswith("found-") or not found:
            continue
        # The owner's words: their answer to the AI's question ("said") and
        # an amount typed in answer to "How much?" ("answer").
        said = "\n".join(t for t in (found.get("said"), found.get("answer")) if t and t.strip())
        text = pieces_text(review, found.get("pieces") or [], said)
        draft, why = (None, "Those lines aren't in the paste.") if text is None else \
            verify_found(found, text, today, default_day)
        if draft is None:
            problems[key] = why
            continue
        code = draft["reference"]
        if code:
            n = 2 if code in taken else None
            while n and f"{code}-{n}" in taken:
                n += 1
            draft["reference"] = f"{code}-{n}" if n else code
            taken.add(draft["reference"])
        updated.append(dict(draft, key=key, group_key=key))
    return updated, problems


# ---- The call ----

class Unavailable(Exception):
    """Neither Claude nor DeepSeek gave a usable answer. The text is for the
    page: it says what happened and that the review still works by hand."""


# What the page says about each kind of failure (db/claude.py and
# db/deepseek.py name the kinds).
_FAILURE_TEXT = {
    "not_configured": "no key is set",
    "auth": "the key or the account's credit needs checking",
    "no_credit": "its account has run out of credit",
    "rate_limited": "it is busy",
    "timeout": "it took too long",
    "network": "it couldn't be reached",
    "upstream": "it had an error",
    "refused": "it declined",
    "bad_response": "its reply was garbled",
}


def _ask_claude(payload):
    return claude.ask_json(PROMPT, json.dumps(payload, ensure_ascii=False),
                           reply_schema(payload["categories"]))


def _ask_deepseek(payload):
    reply = deepseek.chat(
        [{"role": "system", "content": PROMPT},
         {"role": "user", "content": json.dumps(payload, ensure_ascii=False)}],
        timeout_seconds=40, max_tokens=4000, json_output=True,
    )
    return reply.get("content")


def _ask(payload, ids, categories):
    """Claude first, DeepSeek when Claude fails. Returns (parsed reply, who
    answered, why Claude didn't or None). Raises Unavailable."""
    claude_failure = "no key is set"
    if claude.is_configured():
        try:
            return parse_reply(_ask_claude(payload), ids, categories), "Claude", None
        except claude.ClaudeError as failure:
            claude_failure = _FAILURE_TEXT.get(failure.kind, "it had an error")
            log.warning("Finance AI: Claude failed (%s), asking DeepSeek", failure.kind)
        except BadReply:
            claude_failure = _FAILURE_TEXT["bad_response"]
            log.warning("Finance AI: Claude's reply wasn't the JSON asked for, asking DeepSeek")
    if not deepseek.is_configured():
        raise Unavailable(f"AI suggestions aren't available: Claude failed ({claude_failure}) and no DeepSeek key is set.")
    try:
        return parse_reply(_ask_deepseek(payload), ids, categories), "DeepSeek", claude_failure
    except deepseek.DeepSeekError as failure:
        log.warning("Finance AI: DeepSeek failed too (%s)", failure.kind)
        deepseek_failure = _FAILURE_TEXT.get(failure.kind, "it had an error")
    except BadReply:
        log.warning("Finance AI: DeepSeek's reply wasn't the JSON asked for")
        deepseek_failure = _FAILURE_TEXT["bad_response"]
    raise Unavailable(f"AI suggestions aren't available this time: Claude failed ({claude_failure}), "
                      f"then DeepSeek failed ({deepseek_failure}).")


def paid_to(review, history, parsed):
    """{row key: who was paid} for payments whose message names no one: the
    name the owner wrote in the paste (as the AI read it), else the one they
    gave that number before. A name the message itself gives is never
    replaced."""
    from_ai = {key: s["payee"] for key, s in parsed["payees"].items() if s.get("payee")}
    from_ai.update(parsed.get("title_payees") or {})
    named = dict(known_payees(review, history))
    named.update(from_ai)
    nameless = nameless_rows(review)
    return {key: name for key, name in named.items() if key in nameless}


# Which part of a found expense each of verify_found's reasons is about.
def salvage_found(entry, text, today, default_day):
    """An expense the AI found, made as good as the checks allow, never
    dropped without a word: checked figures as they are; a code that isn't
    in the paste left off; a day the app can't read (or in the future)
    replaced by default_day, with a warning; an amount it can't check (or
    none) turned into the AI's question for the owner. Returns the entry
    with 'amount', 'spent_on', 'reference', 'method', 'payee' and
    'warnings' set (amount None while it is a question), or None if there
    is nothing to show."""
    entry = dict(entry)
    notes = []
    for _ in range(3):
        if not entry.get("amount_text"):
            break
        draft, why = verify_found(entry, text, today, default_day)
        if draft is not None:
            return dict(entry, amount=draft["amount"], spent_on=draft["spent_on"], reference=draft["reference"],
                        method=draft["method"], payee=draft["payee"], warnings=notes + draft["warnings"])
        if why in ("That count isn't in what was pasted.", "Nothing says the amount is for each one."):
            notes.append(f"The AI read {entry['amount_text']} as the price of one; nothing says so, "
                         "so it is taken as the total. Check it.")
            entry["count_text"] = None
        elif why == "That code isn't in what was pasted.":
            notes.append(f"The code {entry['code']} isn't in the paste, so it was left off.")
            entry["code"] = None
        elif why in ("That day isn't in what was pasted.", "The day couldn't be read.",
                     "The day is in the future or too far back."):
            notes.append(f"The day \u201c{entry['date_text']}\u201d couldn't be read, so it counts on "
                         f"{default_day:%d %b %Y}. Change it after saving if that's wrong."
                         if entry.get("date_text") else why)
            if not entry.get("date_text"):
                break
            entry["date_text"] = None
        else:
            # The amount: the owner says it instead.
            said = entry.get("amount_text")
            entry.update(amount_text=None, count_text=None,
                         question=entry.get("question") or (f"How much was it? (The AI read \u201c{said}\u201d.)"
                                                            if said else "How much was it?"))
            break
    if entry.get("amount_text") or not entry.get("question"):
        return None
    # The owner's answer is checked on save with the rest: a day or code
    # that can't pass then is left off now.
    flat = re.sub(r"\s+", " ", text)
    spent_on = None
    if entry.get("date_text"):
        spent_on = resolve_day(entry["date_text"], today) if entry["date_text"].lower() in flat.lower() else None
        if spent_on is None or spent_on > today or spent_on.year < 2020:
            notes.append(f"The day \u201c{entry['date_text']}\u201d couldn't be read, so it counts on "
                         f"{default_day:%d %b %Y}. Change it after saving if that's wrong.")
            entry["date_text"], spent_on = None, None
    if entry.get("code") and not re.search(rf"\b{re.escape(entry['code'])}\b", flat):
        entry["code"] = None
    return dict(entry, amount=None, spent_on=spent_on, reference=entry.get("code"), warnings=notes)


def checked_asks(review, asks, today):
    """{piece key: {question, amount, spent_on}}: the AI's questions, with
    the amount and day it quoted for pre-filling the owner's answer, each
    kept only if the app reads it in that piece."""
    by_key = {item["key"]: item for item in review}
    checked = {}
    for key, ask in asks.items():
        text = re.sub(r"\s+", " ", by_key[key]["source_message"]) if key in by_key else ""
        amount_text, date_text = ask.get("amount_text") or "", ask.get("date_text") or ""
        amount = read_amount(amount_text) if amount_text and _quoted(amount_text, text) else None
        day = resolve_day(date_text, today) if date_text and date_text.lower() in text.lower() else None
        checked[key] = {"question": ask["question"], "amount": amount if amount and amount > 0 else None,
                        "spent_on": day if day and day <= today else None}
    return checked


def row_items(review, parsed):
    """{row key: {'quotes', 'checked'}} for payments the AI listed items for,
    each checked against the payment's text and the pieces it put with it.
    Only a row of one payment gets items (a group of several payments to one
    supplier can't say which bought what)."""
    quotes = {key: s["items"] for key, s in parsed["payees"].items() if s.get("items")}
    quotes.update(parsed.get("title_items") or {})
    by_row = {}
    for item in review:
        if item["status"] in _ASKED_ABOUT:
            by_row.setdefault(row_key(item), []).append(item)
    by_key = {item["key"]: item for item in review}
    result = {}
    for key, raw in quotes.items():
        payments = by_row.get(key) or []
        if len(payments) != 1:
            continue
        payment = payments[0]
        pieces = [by_key[p]["source_message"] for p, target in parsed["attachments"].items()
                  if target == key and p in by_key]
        text = "\n".join([payment["source_message"], *(payment.get("details") or []), *pieces])
        checked = check_items(raw, text)
        if checked:
            result[key] = {"quotes": raw, "checked": checked}
    return result


def suggest(review, note, categories, today, history=None, examples=None, what_for=None, only=None,
            default_day=None, answers=None, paste=None):
    """One question for the whole paste (to Claude, or DeepSeek if Claude
    fails). Returns
      {'payees': ..., 'titles': ..., 'paid_to': {row key: name}, 'attachments': ..., 'ignored': ...,
       'items': {row key: {'quotes': the AI's items, 'checked': check_items}},
       'found': [{key 'found-n', pieces, amount_text, date_text, code, method,
                  payee, title, category_id, kind, question, items (quotes),
                  items_checked, amount, spent_on, reference}],
       'source': 'Claude' or 'DeepSeek', 'claude_failure': why Claude
       didn't answer, or None}.
    A found expense is made as good as its checks allow (salvage_found);
    one with no amount comes back with its question and no amount. Items
    are checked against the payment's own text and the pieces the AI put
    with it; the page sends the quotes back on save, where they are checked
    again. Raises Unavailable."""
    default_day = default_day or today
    payload, ids = build_request(review, note, categories, history, examples, what_for, only, answers, paste)
    if not has_work(payload):
        return {"payees": {}, "titles": {}, "paid_to": {}, "items": {}, "asks": {}, "found": [], "attachments": {}, "ignored": {},
                "source": None, "claude_failure": None}
    parsed, source, claude_failure = _ask(payload, ids, categories)
    found = []
    for entry in parsed["found"]:
        # What the owner said about these pieces is checked with them, and
        # sent back with the expense so the save checks the same text.
        said = "\n".join(answers[p] for p in entry["pieces"] if answers and answers.get(p)) or None
        text = pieces_text(review, entry["pieces"], said)
        if text is None:
            continue
        entry = salvage_found(dict(entry, said=said), text, today, default_day)
        if entry is not None:
            found.append(dict(entry, items_checked=check_items(entry.get("items"), text),
                              key=f"found-{len(found) + 1}"))
    return {"payees": parsed["payees"], "titles": parsed["titles"],
            "paid_to": paid_to(review, history or {}, parsed), "found": found,
            "items": row_items(review, parsed), "asks": checked_asks(review, parsed["asks"], today),
            "attachments": parsed["attachments"], "ignored": parsed["ignored"],
            "source": source, "claude_failure": claude_failure}
