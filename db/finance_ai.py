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
of their descriptions and who the owner said was paid ("known_as"). For each, give:
  "category": the best name EXACTLY as written in "categories" ("Other" only if nothing fits);
  "kind": "capital" only for equipment bought to keep for years (routers, OLTs, solar \
panels, vehicles, tools), otherwise "operating";
  "description": the expense's title, 2 to 6 words saying what was bought or paid for \
(e.g. "SMS top-up", "Motorbike fuel", "5 Nokia routers", "E-Citizen fee"). Use what_for, \
then any pieces that describe the payment, then the name and the history; null only if \
nothing hints at it;
  "why": at most 12 words on what the choice rests on, e.g. "18 of 19 past payments were fuel";
  "confident": true only when the owner's words, the history or the name make the category \
clear. A person paid for many kinds of work (history spread over several categories) with \
nothing said about this payment: pick the likeliest and give false.
- "titles": payments the app read whose category a saved rule already gives (shown with \
"category"). For each, give only "title", worded as a "description" above.
- "pieces": everything else in the paste, in order, each with "comes_after": the id of the \
payment just above it ("p…" or "t…"), or null. Sort every piece into one of these:
  (a) Detail about one of the payments (an invoice line, a subtotal, a tax line, a note \
about it, even one written above it): list it in "attach" with "to": that payment's id.
  (b) Money paid out that the app didn't read (a cash payment told in words, a payment \
message in a format the app doesn't know, one line naming several payments): add one entry \
to "found" per expense, with "pieces": the ids of every piece it comes from. Copy \
"amount_text" EXACTLY as written in the pieces (e.g. "1,500", "2k", "KSh 400", "1500/=") \
without working anything out; "date_text" exactly as written ("19/11/26", "yesterday", \
"Monday", "jana") or null if no day is said; "code" (a transaction code) exactly as \
written or null; "method": "cash", "mpesa" or "bank" if the words say, else null; \
"payee" (who was paid) or null; "description" (its title), "category" and "kind" as for \
payees. If the amount isn't given anywhere, give "amount_text": null and "question": a \
short question for the owner, e.g. "How much did you pay Derrick for transport?"; \
otherwise "question": null.
  (c) Neither (a greeting, money received, a note about the whole batch, noise): list it in \
"ignore" with a short "why". A note about the whole batch still guides your choices.
Every piece goes in exactly one of attach, found (via its pieces) or ignore.

Reply shape:
{"payees": [{"id": "p1", "category": "...", "kind": "operating", "description": "...", \
"why": "...", "confident": true}],
 "titles": [{"id": "t1", "title": "..."}],
 "found": [{"pieces": ["f1"], "amount_text": "1,500", "date_text": "yesterday", "code": null, \
"method": "cash", "payee": "Derrick", "description": "Motorbike fuel", "category": "...", \
"kind": "operating", "question": null}],
 "attach": [{"piece": "f2", "to": "p1"}],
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

    payee = shape({"id": {"type": "string"}, "category": {"type": "string", "enum": list(category_names)},
                   "kind": {"type": "string", "enum": ["operating", "capital"]}, "description": text_or_null,
                   "why": {"type": "string"}, "confident": {"type": "boolean"}})
    title = shape({"id": {"type": "string"}, "title": text_or_null})
    found = shape({"pieces": {"type": "array", "items": {"type": "string"}}, "amount_text": text_or_null,
                   "date_text": text_or_null, "code": text_or_null, "method": one_of_or_null(("cash", "mpesa", "bank")),
                   "payee": text_or_null, "description": text_or_null, "category": one_of_or_null(category_names),
                   "kind": one_of_or_null(("operating", "capital")), "question": text_or_null})
    attach = shape({"piece": {"type": "string"}, "to": {"type": "string"}})
    ignore = shape({"piece": {"type": "string"}, "why": {"type": "string"}})
    return shape({"payees": {"type": "array", "items": payee}, "titles": {"type": "array", "items": title},
                  "found": {"type": "array", "items": found}, "attach": {"type": "array", "items": attach},
                  "ignore": {"type": "array", "items": ignore}})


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
    'needs_category' review groups; pieces are everything the app couldn't
    read (finance_messages.read_paste in "ai" mode leaves them all to it).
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

    pieces = []
    id_of = {key: short_id for short_id, key in ids.items()}
    above, unread = {}, []
    last_payment = None
    for item in review:
        if item["status"] in _ASKED_ABOUT:
            last_payment = id_of.get(item.get("group_key") if item["status"] == "needs_category" else item["key"])
        elif item["status"] == "unrecognised" and item["key"].startswith("message-") and only is None:
            unread.append(item)
            above[item["key"]] = last_payment
    for n, item in enumerate(unread[:MAX_PIECES_PER_CALL], start=1):
        ids[f"f{n}"] = item["key"]
        pieces.append({"id": f"f{n}", "text": scrub(item["source_message"])[:600], "comes_after": above[item["key"]]})

    payload = {
        "categories": [c["name"] for c in categories if c.get("is_active", True)],
        "examples": [_example(row) for row in (examples or [])],
        "payees": payees,
        "titles": titles,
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


def parse_reply(content, ids, categories):
    """{'payees': {group_key: {category_id, kind, description, why, confident}},
        'titles': {item_key: title},   (titles for rule-filled payments)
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
            "date_text": _short_text(entry.get("date_text"), 60),
            "code": _short_text(entry.get("code"), 40),
            "method": entry.get("method") if entry.get("method") in ("cash", "mpesa", "bank") else None,
            "payee": _short_text(entry.get("payee"), 120),
            "title": _short_text(entry.get("description"), 120),
            # Only a listed category is offered; none leaves it to the user.
            "category_id": ids_by_name.get(name.strip().lower()),
            "kind": entry.get("kind") if entry.get("kind") in ("operating", "capital") else "operating",
            "question": _short_text(entry.get("question"), 160),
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

    titles = {}
    for entry in reply.get("titles") or []:
        if not isinstance(entry, dict) or not str(entry.get("id", "")).startswith("t"):
            continue
        item_key = ids.get(entry["id"])
        title = _short_text(entry.get("title"), 120)
        if item_key is not None and title:
            titles[item_key] = title
    return {"payees": payees, "titles": titles, "found": found, "attachments": attachments, "ignored": ignored}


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


def resolve_day(text, today):
    """A day the app reads from the owner's words: any form read_date_text
    knows; "today", "yesterday", "day before yesterday" (and leo, jana,
    juzi); a weekday ("Monday", "last Friday", "jumamosi": the latest one,
    today included); a day and month with no year ("5 Nov", "5/11": this
    year, or last year if that would be in the future). None otherwise."""
    words = re.sub(r"\s+", " ", (text or "").strip().lower())
    exact = read_date_text(text)
    if exact:
        return exact
    if words in _DAYS_BACK:
        return today - timedelta(days=_DAYS_BACK[words])
    weekday = re.sub(r"^(?:last|on|this past) ", "", words)
    if weekday in _WEEKDAYS:
        return today - timedelta(days=(today.weekday() - _WEEKDAYS[weekday]) % 7)
    try:
        found = re.fullmatch(r"(\d{1,2})(?:st|nd|rd|th)?[ \-]([a-z]{3})[a-z]*", words)
        if found and found[2] in _MONTHS:
            day = date(today.year, _MONTHS[found[2]], int(found[1]))
        else:
            found = re.fullmatch(r"(\d{1,2})/(\d{1,2})", words)
            day = date(today.year, int(found[2]), int(found[1])) if found else None
    except ValueError:
        return None
    if day and day > today:
        day = day.replace(year=today.year - 1)
    return day


# How an amount may be written: "1,500", "1500.50", "KSh 1,500", "ksh400",
# "1500/=", "2k", "2.5k".
_AMOUNT_WRITTEN = re.compile(
    r"(?:(?:ksh|kes)\.?\s?)?(?P<number>\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)(?P<thousands>\s?k)?(?:\s?/=)?",
    re.IGNORECASE)


def read_amount(text):
    """The money in one written amount, read by the app: '2k' -> 2000."""
    found = _AMOUNT_WRITTEN.fullmatch((text or "").strip())
    if not found:
        return None
    try:
        value = Decimal(found["number"].replace(",", ""))
    except InvalidOperation:
        return None
    return value * 1000 if found["thousands"] else value


def _quoted(quote, text):
    """Whether `quote` is in `text` as written, on its own (not the tail or
    head of a longer number or word), ignoring case."""
    # A plain number must not be the start of "2k" or "2.5k" either.
    end = r"(?![A-Za-z0-9])" if quote[-1:].isalpha() else r"(?![\d,]|\.\d|\s?[kK](?![A-Za-z]))"
    return re.search(rf"(?<![\d,.]){re.escape(quote)}{end}", text, re.IGNORECASE) is not None


def verify_found(found, text, today, default_day):
    """What the AI found, as an expense draft, if every figure in it is the
    owner's own: (draft, None), else (None, why). `text` is the pieces it
    came from (plus the owner's answer to its question, if any). The amount
    must be written in the text and readable by read_amount; a code, if
    given, must be in the text; a day must be written in the text and
    readable by resolve_day, or the expense counts on default_day (the "date
    for lines that don't say" box)."""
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
    if amount < 100 and not re.search(r"ksh|kes|/=", amount_text, re.IGNORECASE):
        warnings.append(f"Is {amount_text} the money or a count? Check it before saving.")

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
    couldn't read) and the owner's answer to the AI's question. None if a
    piece isn't one of those."""
    by_key = {item["key"]: item for item in review}
    lines = []
    for key in piece_keys:
        piece = by_key.get(key)
        if piece is None or piece["status"] != "unrecognised":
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


def apply_found(review, choices, today, default_day):
    """On save: each expense the AI found, and the user kept (choice key
    'found-…' carrying 'found': its pieces and quotes), is checked again
    against the pasted text and added to the review as a payment to save.
    Returns the new review list and any problems by key."""
    updated, problems = list(review), {}
    for key, choice in choices.items():
        found = choice.get("found")
        if not key.startswith("found-") or not found:
            continue
        text = pieces_text(review, found.get("pieces") or [], found.get("answer"))
        draft, why = (None, "Those lines aren't in the paste.") if text is None else \
            verify_found(found, text, today, default_day)
        if draft is None:
            problems[key] = why
            continue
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


def suggest(review, note, categories, today, history=None, examples=None, what_for=None, only=None,
            default_day=None):
    """One question for the whole paste (to Claude, or DeepSeek if Claude
    fails). Returns
      {'payees': ..., 'titles': ..., 'attachments': ..., 'ignored': ...,
       'found': [{key 'found-n', pieces, amount_text, date_text, code, method,
                  payee, title, category_id, kind, question,
                  amount, spent_on, reference}],
       'source': 'Claude' or 'DeepSeek', 'claude_failure': why Claude
       didn't answer, or None}.
    A found expense whose quotes don't check out against the paste is left
    out (its pieces stay unsaved); one with no amount yet comes back with its
    question and no amount. Raises Unavailable."""
    default_day = default_day or today
    payload, ids = build_request(review, note, categories, history, examples, what_for, only)
    if not has_work(payload):
        return {"payees": {}, "titles": {}, "found": [], "attachments": {}, "ignored": {},
                "source": None, "claude_failure": None}
    parsed, source, claude_failure = _ask(payload, ids, categories)
    found = []
    for entry in parsed["found"]:
        checked = {"amount": None, "spent_on": None, "reference": None}
        if entry["amount_text"]:
            text = pieces_text(review, entry["pieces"])
            draft, _ = verify_found(entry, text, today, default_day) if text is not None else (None, None)
            if draft is None:
                continue
            checked = {"amount": draft["amount"], "spent_on": draft["spent_on"], "reference": draft["reference"],
                       "method": draft["method"], "payee": draft["payee"], "warnings": draft["warnings"]}
        elif not entry["question"]:
            continue
        found.append(dict(entry, **checked, key=f"found-{len(found) + 1}"))
    for group_key, name in known_payees(review, history or {}).items():
        if group_key in parsed["payees"]:
            parsed["payees"][group_key]["known_payee"] = name
    return {"payees": parsed["payees"], "titles": parsed["titles"], "found": found,
            "attachments": parsed["attachments"], "ignored": parsed["ignored"],
            "source": source, "claude_failure": claude_failure}
