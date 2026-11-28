"""AI help on the Expenses review screen (Phase 7B). It SUGGESTS, never
decides: every suggestion is shown with a ✨ and saved only when the user
saves, and nothing it says can set an amount, a code or a date by itself.

Who answers: Claude (Sonnet 5.5, high effort, db/claude.py) first. When
Claude fails, refuses or replies with something unusable, DeepSeek
(db/deepseek.py) is asked the same question instead. The page says which one
answered.

What it is asked, in ONE call per paste:
  - a category (from the allowed list only) and type for every payment the
    app has no rule for: businesses, people, bank transfers and cash lines;
  - to point at the amount, date and code in messages the code couldn't read.
    It must quote them exactly as written; verify_reading() then checks each
    quote is really in the message and reads the date itself. A reading that
    doesn't check out is dropped, and the same check runs again on save;
  - the user's optional note, as context for both.

What it learns from: the owner's own past choices, sent with each question
(finance_expenses.ai_context): how each payee in the paste was categorised
before, and the latest expenses as examples. So a category the owner
corrects and saves shapes the next suggestion, with no rule needed. That
matters for people, who are paid for all sorts of work: a rule would always
give them the same category.

What it is never sent: phone numbers and balances (scrub()), accounts that
look like a phone number or a name. People's names do go, by the owner's
choice on 2026-11-28, to both Claude and DeepSeek.

Off unless FINANCE_AI_ENABLED is true AND a key for Claude or DeepSeek is
set. With it off, or when both fail, the review works exactly as before from
rules and the user.
"""
import json
import logging
import os
import re
from datetime import date
from decimal import Decimal, InvalidOperation

from db import claude, deepseek
from db.finance_messages import account_history_key, attach_detail, payee_key

log = logging.getLogger(__name__)

MAX_NOTE_LENGTH = 500
MAX_PAYEES_PER_CALL = 60
MAX_MESSAGES_PER_CALL = 15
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

PROMPT = """You help a small Kenyan internet service provider (fibre PPPoE customers and \
WiFi hotspots) sort its business expenses. Reply with one JSON object only, no other text.

You get:
- "categories": the only allowed category names.
- "examples": the owner's own recent expenses, newest first, as they categorised them. \
They show this business's habits (what counts as "Network equipment" rather than "Spares \
& repairs", who is paid a salary, and so on). Follow those habits over general rules.
- "payees": payments to categorise. Each has who was paid ("payee", null when the message \
gives no name), the message "type" (paybill, till, merchant_receipt, send_money, \
bank_transfer, airtime or cash), "is_person" (a private person, not a business), the \
"payments" (amount in KSh and date), "what_for" (the owner's own words about this payment, \
when given: it outranks everything else), "details" (invoice lines or a note pasted under \
the payment message: the next best clue) and "history": how earlier payments to this same \
payee (or, for a bank transfer, to the same masked number) were categorised, most used \
first, with some of their descriptions and who the owner said was paid ("known_as"). \
For each, give:
  "category": the best name EXACTLY as written in "categories" ("Other" only if nothing fits);
  "kind": "capital" only for equipment bought to keep for years (routers, OLTs, solar \
panels, vehicles, tools), otherwise "operating";
  "description": the expense's title, 2 to 6 words saying what was bought or paid for \
(e.g. "SMS top-up", "Motorbike fuel", "5 Nokia routers", "E-Citizen fee"). Use what_for \
when given, otherwise the note, the name and the history's descriptions; null only if \
nothing hints at it;
  "why": at most 12 words on what the choice rests on, e.g. "18 of 19 past payments were fuel";
  "confident": true only when the note, the history or the name makes the category clear. \
A person paid for many kinds of work (history spread over several categories) with \
nothing in the note about this payment: pick the likeliest from the history and the \
amount, and give false.
- "messages": pieces of the paste the app couldn't read, each with "comes_after": the id \
of the payment just above it in the paste (a payee "p…" or title "t…" id), or null. A \
piece is one of three things. (1) Extra detail about one of the payments (an invoice \
line, a subtotal, a tax line, a note): give "belongs_to": that payment's id (usually \
comes_after, but a note may sit above its payment) and null for everything else. \
(2) A payment message of its own: "belongs_to": null, and for one that is clearly money \
PAID OUT, copy from it exactly as written: "amount_text" (the amount paid, \
without the currency word), "date_text" (the date), "code" (the transaction code or \
reference), and "payee" (the business name, or null). Copy characters exactly; never \
work anything out. If it is not money paid out, or any of those is missing, give null \
for those fields. Also give "category", "kind" and "description" (its title) for it, \
chosen as for payees (null if it is not money paid out). (3) Neither (a greeting, money \
received, noise): null for everything.
- "titles": payments whose category is already known (from a saved rule), shown with the \
same fields as payees plus "category". For each, give only "title", worded as for a \
payee's "description" above.
- "note": what the owner says about this batch. It outranks the history.

Reply shape:
{"payees": [{"id": "p1", "category": "...", "kind": "operating", "description": null, \
"why": "...", "confident": true}],
 "messages": [{"id": "m1", "belongs_to": null, "amount_text": "1,500.00", "date_text": "5/11/26", "code": "...", \
"payee": "...", "category": "...", "kind": "operating", "description": "..."}],
 "titles": [{"id": "t1", "title": "..."}]}"""


def reply_schema(category_names):
    """The reply shape as a JSON schema, for Claude, whose API holds the
    reply to it. (DeepSeek only has the shape in PROMPT, so parse_reply
    checks every field either way.)"""
    text_or_null = {"anyOf": [{"type": "string"}, {"type": "null"}]}
    payee = {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "category": {"type": "string", "enum": list(category_names)},
            "kind": {"type": "string", "enum": ["operating", "capital"]},
            "description": text_or_null,
            "why": {"type": "string"},
            "confident": {"type": "boolean"},
        },
        "required": ["id", "category", "kind", "description", "why", "confident"],
        "additionalProperties": False,
    }
    message = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "belongs_to": text_or_null,
                       "amount_text": text_or_null, "date_text": text_or_null,
                       "code": text_or_null, "payee": text_or_null,
                       "category": {"anyOf": [{"type": "string", "enum": list(category_names)}, {"type": "null"}]},
                       "kind": {"anyOf": [{"type": "string", "enum": ["operating", "capital"]}, {"type": "null"}]},
                       "description": text_or_null},
        "required": ["id", "belongs_to", "amount_text", "date_text", "code", "payee", "category", "kind", "description"],
        "additionalProperties": False,
    }
    title = {
        "type": "object",
        "properties": {"id": {"type": "string"}, "title": text_or_null},
        "required": ["id", "title"],
        "additionalProperties": False,
    }
    return {
        "type": "object",
        "properties": {"payees": {"type": "array", "items": payee}, "messages": {"type": "array", "items": message},
                       "titles": {"type": "array", "items": title}},
        "required": ["payees", "messages", "titles"],
        "additionalProperties": False,
    }


# Review statuses the AI is asked about: a category and title for payments
# with no rule yet, a title alone for those a rule filled.
_ASKED_ABOUT = ("needs_category", "ready")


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


def known_payees(review, history):
    """{group key: name} for nameless bank transfers whose number the owner
    has named before ('+254**8687' was Gibson Ndunge), so the page can fill
    the "Who was paid" box. Worked out from saved expenses, not by the AI."""
    known = {}
    for item in review:
        if item["status"] != "needs_category" or item.get("payee") or not item.get("to_account"):
            continue
        for entry in _history_for(item, history):
            names = _real_names(entry.get("known_as") or [])
            if names:
                known[item["group_key"]] = names[0]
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


def build_request(review, note, categories, history=None, examples=None, what_for=None, only=None):
    """(payload sent to the AI, id -> group key / item key). Payees are the
    'needs_category' review groups; messages are the unrecognised ones.
    history and examples come from finance_expenses.ai_context. With `only`
    (a group key), just that one group is asked about again, after the owner
    typed what it was for on its card."""
    payees, ids = [], {}
    groups = _payee_groups(review, history or {}, what_for or {})
    if only is not None:
        groups = {key: group for key, group in groups.items() if key == only}
    for n, (group_key, group) in enumerate(list(groups.items())[:MAX_PAYEES_PER_CALL], start=1):
        ids[f"p{n}"] = group_key
        payees.append(dict(group, id=f"p{n}", total=str(group["total"])))

    titles = []
    if only is None:
        for n, (item_key, entry) in enumerate(_title_requests(review, history or {}, categories).items(), start=1):
            ids[f"t{n}"] = item_key
            titles.append(dict(entry, id=f"t{n}", total=str(entry["total"])))

    messages = []
    id_of = {key: short_id for short_id, key in ids.items()}
    above, unread = {}, []
    last_payment = None
    for item in review:
        if item["status"] in _ASKED_ABOUT:
            last_payment = id_of.get(item.get("group_key") if item["status"] == "needs_category" else item["key"])
        elif item["status"] == "unrecognised" and item["key"].startswith("message-") and only is None:
            unread.append(item)
            above[item["key"]] = last_payment
    for n, item in enumerate(unread[:MAX_MESSAGES_PER_CALL], start=1):
        ids[f"m{n}"] = item["key"]
        messages.append({"id": f"m{n}", "text": scrub(item["source_message"])[:600], "comes_after": above[item["key"]]})

    payload = {
        "categories": [c["name"] for c in categories if c.get("is_active", True)],
        "examples": [_example(row) for row in (examples or [])],
        "payees": payees,
        "messages": messages,
        "titles": titles,
        "note": scrub((note or "").strip())[:MAX_NOTE_LENGTH] or None,
    }
    return payload, ids


def has_work(payload):
    return bool(payload["payees"] or payload["messages"] or payload["titles"])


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


def parse_reply(content, ids, categories):
    """{'payees': {group_key: {category_id, kind, description, why, confident}},
        'readings': {item_key: {amount_text, date_text, code, payee, category_id, kind, title}},
        'titles': {item_key: title},   (titles for rule-filled payments)
        'attachments': {unread item key: group key or item key it describes}}.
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
            "why": _short_text(entry.get("why"), 160),
            "confident": entry.get("confident") is True and listed_id is not None,
        }

    readings, attachments = {}, {}
    for entry in reply.get("messages") or []:
        if not isinstance(entry, dict) or not str(entry.get("id", "")).startswith("m"):
            continue
        item_key = ids.get(entry["id"])
        if item_key is None:
            continue
        # Detail about a payment: which one (a payee group or a titled row).
        belongs_to = entry.get("belongs_to") if isinstance(entry.get("belongs_to"), str) else ""
        if belongs_to[:1] in ("p", "t") and belongs_to in ids:
            attachments[item_key] = ids[belongs_to]
            continue
        reading = {k: _short_text(entry.get(k), 120) for k in ("amount_text", "date_text", "code", "payee")}
        if reading["amount_text"] and reading["date_text"] and reading["code"]:
            # Only a listed category is offered; none at all leaves it to the user.
            name = entry.get("category") if isinstance(entry.get("category"), str) else ""
            reading["category_id"] = ids_by_name.get(name.strip().lower())
            reading["kind"] = entry.get("kind") if entry.get("kind") in ("operating", "capital") else "operating"
            reading["title"] = _short_text(entry.get("description"), 120)
            readings[item_key] = reading
    titles = {}
    for entry in reply.get("titles") or []:
        if not isinstance(entry, dict) or not str(entry.get("id", "")).startswith("t"):
            continue
        item_key = ids.get(entry["id"])
        title = _short_text(entry.get("title"), 120)
        if item_key is not None and title:
            titles[item_key] = title
    return {"payees": payees, "readings": readings, "titles": titles, "attachments": attachments}


# ---- Checking a reading against the message ----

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


def verify_reading(source_message, reading, today):
    """The reading as an expense draft if every part of it is really in the
    message, else (None, why). The amount must appear exactly as quoted, as a
    number on its own (not the tail of a longer one); so must the code and the
    date, which the code then reads itself."""
    if not isinstance(reading, dict):
        return None, "No reading."
    flat = re.sub(r"\s+", " ", source_message or "")
    amount_text = (reading.get("amount_text") or "").strip()
    date_text = (reading.get("date_text") or "").strip()
    code = (reading.get("code") or "").strip()

    if not re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?", amount_text):
        return None, "The amount isn't a plain number."
    if not re.search(rf"(?<![\d,.]){re.escape(amount_text)}(?![\d,]|\.\d)", flat):
        return None, "That amount isn't in the message."
    try:
        amount = Decimal(amount_text.replace(",", ""))
    except InvalidOperation:
        return None, "The amount isn't a plain number."
    if amount <= 0:
        return None, "The amount must be more than zero."

    if not re.fullmatch(r"[A-Za-z0-9]{6,24}", code) or not re.search(rf"\b{re.escape(code)}\b", flat):
        return None, "That code isn't in the message."

    if date_text not in flat:
        return None, "That date isn't in the message."
    spent_on = read_date_text(date_text)
    if spent_on is None:
        return None, "The date couldn't be read."
    if spent_on > today or spent_on.year < 2020:
        return None, "The date is in the future or too far back."

    payee = _short_text(reading.get("payee"), 120)
    if payee:
        payee = _PHONE.sub("", payee).strip(" -,") or None
    return {
        "status": "expense", "message_type": "ai_read", "reference": code.upper(), "spent_on": spent_on,
        "amount": amount, "fee": None, "payee": payee, "label": payee or "Read by AI", "account": None,
        "bank_txn": None, "is_person": False, "details": [], "tax": None,
        "method": "mpesa" if re.fullmatch(r"[A-Z0-9]{10}", code.upper()) else None,
        "rule_keys": [], "source_message": source_message, "warnings": [], "ai_read": True,
    }, None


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


def apply_readings(review, choices, today):
    """On save: each unrecognised message whose choice carries an AI reading
    becomes an expense draft again, if the reading still checks out against
    the message. Returns the new review list and any problems by key."""
    updated, problems = [], {}
    for item in review:
        reading = (choices.get(item["key"]) or {}).get("ai_reading")
        if item["status"] != "unrecognised" or not reading:
            updated.append(item)
            continue
        draft, why = verify_reading(item["source_message"], reading, today)
        if draft is None:
            problems[item["key"]] = why
            updated.append(item)
            continue
        updated.append(dict(draft, key=item["key"], group_key=item["key"], status="needs_category",
                            suggestion=None, description=None))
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


def suggest(review, note, categories, today, history=None, examples=None, what_for=None, only=None):
    """One question for the whole paste (to Claude, or DeepSeek if Claude
    fails). Returns {'payees': ..., 'readings': {key: {..., 'amount',
    'spent_on', ...}}, 'source': 'Claude' or 'DeepSeek', 'claude_failure':
    why Claude didn't answer, or None}; readings that don't check out
    against their message are left out. Raises Unavailable."""
    payload, ids = build_request(review, note, categories, history, examples, what_for, only)
    if not has_work(payload):
        return {"payees": {}, "readings": {}, "titles": {}, "attachments": {}, "source": None, "claude_failure": None}
    parsed, source, claude_failure = _ask(payload, ids, categories)
    sources = {item["key"]: item["source_message"] for item in review}
    readings = {}
    for key, reading in parsed["readings"].items():
        draft, _ = verify_reading(sources.get(key, ""), reading, today)
        if draft:
            readings[key] = dict(reading, amount=draft["amount"], spent_on=draft["spent_on"],
                                 reference=draft["reference"], payee=draft["payee"])
    for group_key, name in known_payees(review, history or {}).items():
        if group_key in parsed["payees"]:
            parsed["payees"][group_key]["known_payee"] = name
    return {"payees": parsed["payees"], "readings": readings, "titles": parsed["titles"],
            "attachments": parsed["attachments"], "source": source, "claude_failure": claude_failure}

