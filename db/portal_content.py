"""Portal content (System > Configs > Splash Page): the Lipa10WIFI login page's
phone number, announcement bar and FAQ (migration 0053).

The page gets them from one file on the CCR2004, hotspot-new/content.json.
Two ways it's kept up to date, both writing the same bytes:
  pull  the router's content-sync script fetches GET /portal/content.json
        (routers/portal.py) every 10 minutes and rewrites the file only if
        it differs;
  push  each save here also writes the file straight to the router through
        the PPPoE REST connection (ppp_router.write_portal_file). A failed
        push never undoes the save: the next pull delivers it.

render() is the one place the file's bytes come from. They must be the same
for the same content (fixed key order, no timestamps), or the router
rewrites its storage every 10 minutes for nothing. They are plain ASCII
(an emoji goes as \\ud83d\\udce2, which every JSON reader turns back into the
emoji), so nothing on the router has to handle UTF-8.
"""
import json
import logging
import re

from db import ppp_router
from db.connection import db_cursor, utc_iso

log = logging.getLogger(__name__)

# The login page's own limits (the spec agreed with the page's author).
MAX_ANNOUNCEMENT = 300        # counted as the page counts: JavaScript string length
MAX_PHONE = 20
MAX_FAQ = 30
# The router compares the fetched file with the saved one; RouterOS reads a
# file's contents only up to 4 KB. A little room is left under that.
MAX_BYTES = 4000

# The login page's own phone rule (plans_sync.js applyPhone, mirrored in
# static/js/portal-preview.js): keep only digits and "+", then this.
PHONE_RE = re.compile(r"^(\+?254|0)\d{9}$")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


class ContentError(Exception):
    """Content the page couldn't show. str() is a plain sentence."""


def js_length(text):
    """Length the way the page's JavaScript counts it (an emoji is 2)."""
    return len(text.encode("utf-16-le")) // 2


def _one_line(value):
    return re.sub(r"\s+", " ", _CONTROL.sub("", value or "")).strip()


def _lines(value):
    text = _CONTROL.sub("", (value or "").replace("\r\n", "\n").replace("\r", "\n"))
    return "\n".join(line.rstrip() for line in text.strip().split("\n"))


def clean(phone, announcement, faq):
    """What was typed, tidied and checked against the page's rules.
    Returns {"phone", "announcement", "faq"} or raises ContentError."""
    phone = _one_line(phone) or None
    if phone is not None:
        if len(phone) > MAX_PHONE:
            raise ContentError(f"The phone number is at most {MAX_PHONE} characters.")
        if not PHONE_RE.match(re.sub(r"[^\d+]", "", phone)):
            raise ContentError("The phone number must be a Kenyan number like 0769 606 070, 0110 123 456 or "
                               "+254 769 606 070.")

    announcement = _one_line(announcement)
    if js_length(announcement) > MAX_ANNOUNCEMENT:
        raise ContentError(f"The announcement is {js_length(announcement)} characters; the bar shows at most "
                           f"{MAX_ANNOUNCEMENT}.")

    items = []
    for number, item in enumerate(faq or [], start=1):
        question = _one_line((item or {}).get("q"))
        answer = _lines((item or {}).get("a"))
        if not question and not answer:
            continue
        if not question:
            raise ContentError(f"FAQ {number} has an answer but no question.")
        if not answer:
            raise ContentError(f"FAQ {number} (“{question[:40]}”) has no answer.")
        items.append({"q": question, "a": answer})
    if len(items) > MAX_FAQ:
        raise ContentError(f"The page shows at most {MAX_FAQ} questions; there are {len(items)}.")

    content = {"phone": phone, "announcement": announcement, "faq": items}
    size = len(render(content))
    if size > MAX_BYTES:
        raise ContentError(f"That's {size:,} bytes; the router's file holds at most {MAX_BYTES:,}. "
                           "Shorten some answers or remove a question.")
    return content


def render(content):
    """The file's exact bytes. Keys the page should leave as built in are left
    out: no phone, or an empty FAQ. The announcement is always there ("" = no
    bar)."""
    out = {}
    if content.get("phone"):
        out["phone"] = content["phone"]
    out["announcement"] = content.get("announcement") or ""
    if content.get("faq"):
        out["faq"] = [{"q": item["q"], "a": item["a"]} for item in content["faq"]]
    return json.dumps(out, ensure_ascii=True, separators=(",", ":")).encode("ascii")


# ---- Database ----

_COLUMNS = "phone, announcement, faq, updated_at, updated_by, push_at, push_ok, push_detail"


def _row(cur):
    cur.execute(f"SELECT {_COLUMNS} FROM portal_content WHERE id")
    row = cur.fetchone()
    if row is None:
        return {"phone": None, "announcement": "", "faq": [], "updated_at": None, "updated_by": None,
                "push_at": None, "push_ok": None, "push_detail": None}
    return dict(zip([c.strip() for c in _COLUMNS.split(",")], row))


def file_bytes():
    """What GET /portal/content.json serves. Raises if the database can't be
    read, so the router keeps the file it has rather than get a blank one."""
    with db_cursor() as (conn, cur):
        return render(_row(cur))


def for_editor():
    with db_cursor() as (conn, cur):
        row = _row(cur)
        name = None
        if row["updated_by"] is not None:
            cur.execute("SELECT name FROM users WHERE id = %s", (row["updated_by"],))
            found = cur.fetchone()
            name = found[0] if found else None
    return {
        "phone": row["phone"] or "",
        "announcement": row["announcement"] or "",
        # jsonb stores each item as {"a", "q"} (it sorts keys); send them back
        # question first, the order the editor builds them in.
        "faq": [{"q": item["q"], "a": item["a"]} for item in row["faq"] or []],
        "updated_at": utc_iso(row["updated_at"]) if row["updated_by"] is not None else None,
        "updated_by": name,
        "bytes": len(render(row)),
        "push": _push(row),
        "limits": {"announcement": MAX_ANNOUNCEMENT, "phone": MAX_PHONE, "faq": MAX_FAQ, "bytes": MAX_BYTES},
        "router_connected": ppp_router.configured(),
    }


def _push(row):
    if row["push_at"] is None:
        return None
    return {"at": utc_iso(row["push_at"]), "ok": row["push_ok"], "detail": row["push_detail"]}


def save(phone, announcement, faq, user_id):
    """Checks and saves. Returns the file's new bytes."""
    content = clean(phone, announcement, faq)
    with db_cursor() as (conn, cur):
        cur.execute(
            """
            INSERT INTO portal_content (id, phone, announcement, faq, updated_by, updated_at)
            VALUES (true, %s, %s, %s::jsonb, %s, now())
            ON CONFLICT (id) DO UPDATE SET phone = EXCLUDED.phone, announcement = EXCLUDED.announcement,
                faq = EXCLUDED.faq, updated_by = EXCLUDED.updated_by, updated_at = now()
            """,
            (content["phone"], content["announcement"], json.dumps(content["faq"]), user_id),
        )
        conn.commit()
    return render(content)


def push(data):
    """Writes the file to the router and records how it went. Never raises:
    a failed push mustn't fail the save."""
    try:
        how = ppp_router.write_portal_file(data.decode("ascii"))
        ok, detail = True, "File created on the router." if how == "created" else "File updated on the router."
    except ppp_router.NotAllowed as e:            # Ops's own allow-list, not the router
        ok, detail = False, f"Ops refused to send it: {e} isn't on Ops's allowed list (db/ppp_router.py)."
    except ppp_router.PppRouterNotSetUp as e:
        ok, detail = False, f"Ops isn't connected to the CCR2004 ({e} not set in Render)."
    except ppp_router.PppRouterError as e:
        ok, detail = False, str(e)
        if e.status in (400, 403):
            detail += (" The router may not let Ops's login write files (the ops-ppp group may need the "
                       "ftp permission; that's for the NOC to decide).")
    except Exception as e:                       # a bug must not lose the save either
        log.exception("portal push failed")
        ok, detail = False, f"Couldn't send it ({type(e).__name__})."
    if not ok:
        detail += " The router's 10-minute check will still pick it up."
    try:
        with db_cursor() as (conn, cur):
            cur.execute("UPDATE portal_content SET push_at = now(), push_ok = %s, push_detail = %s WHERE id",
                        (ok, detail))
            conn.commit()
    except Exception:
        log.exception("couldn't record the portal push")
    return {"ok": ok, "detail": detail}
