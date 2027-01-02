"""Book campaign — WhatsApp conversational order flow (button-driven).

Cloud-only (runs in the Vercel webhook). Order data lives in the `book_orders`
table; the `bot_sessions.step` column drives state (book_* steps). Pure pricing
and parsing logic lives in book_catalog.py.

The customer taps WhatsApp buttons / list rows (typed fallbacks still accepted):

    enquiry → book_select (combo list: pick 1, 2 or all 3 in one tap)
            → book_qty   (per-book quantity, buttons, one book at a time)
            → book_address (typed)
            → book_phone (buttons)
            → book_summary (buttons: Confirm / Edit / Cancel)
                 └─ Edit → book_edit → edit books / address / phone → back to summary
            → book_pay → (screenshot) → payment_review → (owner) → confirmed

Entry points used by the webhook / admin:
    is_book_trigger(text)                 — cheap trigger check
    maybe_handle_book(phone, text, name)  — returns reply list ([] = already sent), or None
    handle_payment_proof(phone, bytes, mime) — screenshot during book_pay
    confirm_book_order(order_code)        — owner taps Confirm in admin
"""

from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager
from contextvars import ContextVar

import book_catalog as bc
import db_cloud as _dbc
import anu_parser
from customer_contact import CONTACT_LINE, HANDOFF_TEXT

logger = logging.getLogger(__name__)

DB = "supabase"  # db_path is ignored in cloud mode

# Single-word triggers — any one of these alone fires the books flow
_TRIGGER_WORDS = {
    # Generic
    "book", "books",
    # Campaign / brand names + book titles (specific enough to stand alone)
    "xtraa", "xtra", "adithara", "balappeduthu",
    "foundation", "aksharamrutham", "vidyamrut", "vidyamrutham",
    "aksharathelicham", "aksharatheliccham", "thelicham",
    # Malayalam script (brand / book titles)
    "അടിത്തറ", "അക്ഷരാമൃതം", "വിദ്യാമൃത്", "അക്ഷരത്തെളിച്ചം",
}
# NOTE: bare language/easy words ("hi", "en", "ml", "english", "malayalam",
# "hindi", "easy") are deliberately NOT standalone triggers — they collide with
# greetings and the print flow on this shared line. The language-qualified
# intents are caught by _TRIGGER_PHRASES below ("malayalam book", "easy
# english", "ml book", …) instead.

# Multi-word phrases that must be matched as a substring (after lowercasing)
_TRIGGER_PHRASES = [
    "easy english",
    "english book", "malayalam book", "hindi book",
    "ml book", "en book", "hi book",
    "english books", "malayalam books", "hindi books",
    "buy book", "buy books", "order book", "order books",
    "want book", "need book",
]

_AFFIRM = {
    "yes", "y", "ok", "okay", "confirm", "confirmed", "correct", "right",
    "sure", "ya", "yeah", "yep", "proceed", "done", "✓", "👍",
}
_THANKS = {"thanks", "thank you", "thankyou", "thx", "tnx", "🙏", "നന്ദി"}
# The unpaid-order reminder tells customers to reply PAY for a fresh QR.
_QR_WORDS = {"qr", "pay"}
_NEGATE = {"no", "cancel", "wrong", "restart", "redo", "start over"}

_QR_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        "brand-kit", "printosky-payment-qr-v3.png")

# Staff member who verifies UPI payments. Payment screenshots are forwarded here;
# she taps Confirm/Reject. International format, no '+'.
# Anu is ALSO the Divya order forwarder — she sends new orders here using
# the ORDER template below (see _handle_anu_order / book_catalog.parse_anu_order).
VERIFIER_PHONE = os.environ.get("PAYMENT_VERIFIER_PHONE", "919072034907")
# The shop's own number: it forwards order and payment screenshots too, and can
# say whether a payment arrived. It gets none of Anu's other powers.
SHOP_PHONE = os.environ.get("BOOK_ALERT_PHONE", "919446903907")

# The template Anu uses to forward a Divya order (echoed back to her on errors).
ANU_TEMPLATE = (
    "ORDER\n"
    "Name: <customer name>\n"
    "Phone: <10-digit number>\n"
    "Address: <full address + PIN>\n"
    "Aksharathelicham: <qty>\n"
    "Payment: pending / divya\n"
    "Delivery: courier / office"
)

_BOOK_STEPS = {"book_select", "book_qty", "book_confirm_parsed", "book_name", "book_address",
               "book_phone", "book_summary", "book_pay", "book_edit",
               "book_edit_name", "book_edit_address",
               "book_edit_phone", "post_order", "post_order_ask",
               # Retired with the DTDC centre question. Still listed because a
               # chat may be parked on one; see _after_dtdc_question.
               "book_dtdc", "book_edit_dtdc"}

# Selection list-row ids → the set of book keys they choose (one tap = multi-select).
# One title on sale since 2027-01-01. The old bk_ml / bk_hi / bk_en / pair /
# set ids are gone from the menu, but a customer can still be holding a list
# message sent before the change, so they are kept here and resolve to the new
# edition rather than dying on an unknown id.
_SELECT_IDS = {
    "bk_ak":     ["aksharathelicham"],
    "bk_ml":     ["aksharathelicham"],
    "bk_hi":     ["aksharathelicham"],
    "bk_en":     ["aksharathelicham"],
    "bk_ml_hi":  ["aksharathelicham"],
    "bk_ml_en":  ["aksharathelicham"],
    "bk_hi_en":  ["aksharathelicham"],
    "bk_all":    ["aksharathelicham"],
}
_QTY_IDS = {"qty_1": 1, "qty_2": 2, "qty_3": 3}


# ── helpers ───────────────────────────────────────────────────────────────────

def is_book_trigger(text: str) -> bool:
    """Return True if the customer's message should start the books flow.

    Matches:
    - Any single trigger word (book, books, malayalam, easy, ml, …)
    - Any trigger phrase as a substring ("easy english", "malayalam book", …)
    """
    if not text:
        return False
    t = text.strip().lower()
    # Single-word match
    words = set(re.split(r"[^\wഀ-ൿ]+", t))
    if words & _TRIGGER_WORDS:
        return True
    # Phrase match (substring)
    return any(phrase in t for phrase in _TRIGGER_PHRASES)


def _in_print_flow(session: dict) -> bool:
    if not session:
        return False
    step = session.get("step") or ""
    if step.startswith("book_"):
        return False
    return bool(step) or bool(session.get("job_id"))


def _new_order_code() -> str:
    from datetime import datetime
    return f"XTR-{datetime.now().strftime('%Y%m%d')}-{os.urandom(4).hex().upper()}"


def _send_text(phone: str, message: str) -> None:
    from whatsapp_notify import _send
    _send(phone, message)


def _send_buttons(phone: str, body: str, buttons: list, header: str | None = None) -> bool:
    try:
        from whatsapp_notify import send_buttons
        return send_buttons(phone, body, buttons, header=header)
    except Exception as exc:
        logger.error("book_bot send_buttons failed: %s", exc)
        _send_text(phone, body + "\n\n" + " / ".join(t for _, t in buttons))
        return False


def _send_list(phone: str, body: str, button_text: str, rows: list,
               header: str | None = None,
               section_title: str = "Choose books") -> bool:
    try:
        from whatsapp_notify import send_list
        return send_list(phone, body, button_text, rows, header=header,
                         section_title=section_title)
    except Exception as exc:
        logger.error("book_bot send_list failed: %s", exc)
        lines = "\n".join(f"• {r['title']} — {r.get('description', '')}" for r in rows)
        _send_text(phone, body + "\n\n" + lines + "\n\n_Reply with your choice._")
        return False


def _format_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    return f"+{digits}" if digits else phone


def _extract_phone(text: str) -> str | None:
    digits = re.sub(r"\D", "", text or "")
    if 10 <= len(digits) <= 13:
        return digits
    return None


_PINCODE_RE = re.compile(r"(?<!\d)[1-9]\d{5}(?!\d)")
# House/door/plot numbers are the other common 6-digit token in an address and
# sit right before a number like this; a real PIN never does. Matching this
# prefix lets us tell "Door No 204568, near temple, Thrissur" (no real PIN)
# apart from "Nedumkunnam PO, Kottayam 686542" (PIN) without rejecting any
# address that doesn't mention a house-number word near a 6-digit number.
_HOUSE_NUM_PREFIX_RE = re.compile(
    r"(?:door|flat|house|plot|survey|room|floor|building|blk|block|no\.?|#)\s*[:\-]?\s*$",
    re.IGNORECASE,
)


def _has_pincode(text: str) -> bool:
    """True if the text contains a plausible 6-digit Indian PIN code.

    Accepts any isolated 6-digit number EXCEPT one immediately preceded by a
    house/door/plot-number word — that pattern means the address gave a
    building number, not a PIN, and a customer relying on it alone would ship
    with no real PIN on file (see _has_pincode false-positive backlog note).
    """
    t = text or ""
    for m in _PINCODE_RE.finditer(t):
        if not _HOUSE_NUM_PREFIX_RE.search(t[:m.start()]):
            return True
    return False


def _parse_choice(text: str) -> list[str] | None:
    """A selection → ordered list of book keys, or None.

    Accepts a button/list id ("bk_all"), a numeric pick ("1", "1,3", "all"),
    or the visible option *title* sent as text — in English OR Malayalam. The
    bilingual list shows Malayalam titles (e.g. "മൂന്നും (Set)", "മലയാളം + ഹിന്ദി"),
    and a confused customer may type/echo those instead of tapping the row, so
    the Malayalam wording must parse too — not just the English keywords.
    """
    t = (text or "").strip().lower()
    if t in _SELECT_IDS:
        return list(_SELECT_IDS[t])
    keys = bc.parse_selection(text)   # handles "1", "all", "set"
    if keys:
        return keys
    # A withdrawn title must not resolve to the new edition: that would put a
    # different book at a different price into the cart on the customer's
    # behalf. Return nothing, and let the caller show the menu instead.
    if bc.names_a_withdrawn_title(t):
        return None
    # The title on sale, named in either script. "akshara" alone is enough:
    # the withdrawn "Aksharamrutham" is caught above, so it cannot land here.
    if "akshara" in t or "thelich" in t or "അക്ഷര" in t or "തെളി" in t:
        return ["aksharathelicham"]
    return None


def _parse_qty(text: str):
    t = (text or "").strip().lower()
    if t in _QTY_IDS:
        return _QTY_IDS[t]
    return bc.parse_qty(text)


# ── interactive senders ───────────────────────────────────────────────────────

def _send_select_list(phone: str, edit: bool = False) -> None:
    b = bc.BOOKS
    rows = [
        {"id": "bk_ak", "title": b["aksharathelicham"]["label"].split(" (")[0],
         "description": f"മലയാളം പുസ്തകം · ₹{b['aksharathelicham']['price']:.0f}"},
    ]
    if edit:
        body = ("എണ്ണം വീണ്ടും തിരഞ്ഞെടുക്കാൻ താഴെ ടാപ്പ് ചെയ്യൂ.\n"
                "Tap below to choose your copies again.")
    else:
        body = ("📚 *Books*\n"
                "*അക്ഷരത്തെളിച്ചം* — പുതിയ പതിപ്പ്.\n"
                "*Aksharathelicham* — the new edition.\n\n"
                "_+ ഭാരം അനുസരിച്ച് കൊറിയർ ചാർജ് (₹75 മുതൽ)._")
    _send_list(phone, body, "📚 തിരഞ്ഞെടുക്കൂ", rows, header="Books")


def _send_qty_buttons(phone: str, label: str) -> None:
    _send_buttons(
        phone,
        f"*{label}* എത്ര എണ്ണം വേണം?\n"
        f"How many copies of *{label}*?\n\n"
        "_നമ്പർ ടാപ്പ് ചെയ്യൂ, അല്ലെങ്കിൽ ടൈപ്പ് ചെയ്യൂ (ഉദാ: 5)._",
        [("qty_1", "1"), ("qty_2", "2"), ("qty_3", "3")],
    )


def _send_phone_buttons(phone: str) -> None:
    _send_buttons(
        phone,
        f"ഡെലിവറി അപ്ഡേറ്റുകൾക്ക് *{_format_phone(phone)}* ശരിയായ നമ്പറാണോ?\n"
        f"Is *{_format_phone(phone)}* the right number for delivery updates?",
        [("ph_yes", "✅ ശരി"), ("ph_edit", "✏️ വേറെ നമ്പർ")],
    )


def _order_totals(order: dict) -> dict:
    """Money terms for `order`, honouring the Divya self-order exemption.

    Single source of truth: book_catalog.divya_order_terms(). Every place that
    quotes a total, asks for payment, or decides whether an order is fully
    paid must derive it from here so the customer total, the payment ask and
    the settlement ledger can never drift apart (previously this exemption
    was only applied retroactively at confirm_book_order, after the customer
    may have already been asked to pay the wrong amount).
    """
    return bc.divya_order_terms(order.get("phone"), order.get("items") or {},
                                order.get("delivery_method") or "courier")


def _summary_text(order: dict) -> str:
    items = order.get("items") or {}
    totals = _order_totals(order)
    lines = "\n".join(
        f"• {ln['label'].split(' (')[0]} × {ln['qty']} = ₹{ln['line_total']:.0f}"
        for ln in bc.line_items(items)
    )
    name = order.get("name") or "—"
    dtdc = order.get("dtdc_center")
    dtdc_line = f"\n🏢 DTDC: {dtdc}" if dtdc else ""
    return (
        "🧾 *ഓർഡർ വിശദാംശം / Order summary*\n\n"
        f"{lines}\n\n"
        f"പുസ്തകങ്ങൾ / Books: ₹{totals['books_total']:.0f}\n"
        f"കൊറിയർ / Courier: ₹{totals['courier']:.0f}\n"
        f"*ആകെ / Total: ₹{totals['grand_total']:.0f}*\n\n"
        f"👤 {name}\n"
        f"📍 {order.get('address', '')}"
        f"{dtdc_line}\n"
        f"📞 {_format_phone(order.get('contact_phone', ''))}"
    )


def _send_summary(phone: str, order: dict) -> None:
    _send_buttons(phone, _summary_text(order),
                  [("ord_yes", "✅ തുടരൂ"), ("ord_edit", "✏️ മാറ്റം"), ("ord_no", "❌ റദ്ദാക്കൂ")])


def _send_edit_menu(phone: str) -> None:
    _send_list(
        phone, "എന്ത് മാറ്റണം? / What would you like to edit?", "✏️ മാറ്റം",
        [
            {"id": "ed_name",  "title": "👤 പേര് / Name"},
            {"id": "ed_books", "title": "📚 പുസ്തകം & എണ്ണം"},
            {"id": "ed_addr",  "title": "📍 വിലാസം / Address"},
            {"id": "ed_phone", "title": "📞 ഫോൺ നമ്പർ"},
        ],
        header="Edit order",
        section_title="എന്ത് മാറ്റണം",
    )


def _send_pay_buttons(phone: str) -> None:
    _send_buttons(
        phone,
        "പണമടച്ച ശേഷം *സ്ക്രീൻഷോട്ട്* ഇവിടെ അയക്കൂ.\n"
        "After paying, *send a screenshot* here.\n\n"
        "QR വീണ്ടും വേണമെങ്കിൽ *PAY* എന്ന് അയക്കൂ. / Reply *PAY* to get the QR again.\n\n"
        "പണമടയ്ക്കും മുമ്പ് എന്തെങ്കിലും മാറ്റണോ?",
        [("pay_edit", "✏️ മാറ്റം"), ("pay_cancel", "❌ റദ്ദാക്കൂ")],
    )


def _under_review_text(order: dict) -> str:
    """For a customer who has already sent proof: nothing more is needed."""
    code = order.get("order_code")
    return (
        f"✅ *{code}* ന്റെ പേയ്മെന്റ് വിവരം ഞങ്ങൾക്ക് ലഭിച്ചിട്ടുണ്ട്. വീണ്ടും അയക്കേണ്ടതില്ല. "
        "പരിശോധിച്ച ശേഷം ഇവിടെ അറിയിക്കും. 🙏\n"
        f"We have your payment details for *{code}*. You don't need to send them "
        "again. We'll message you here once it is checked.\n" + CONTACT_LINE
    )


def _amount_due(order: dict) -> float:
    return _order_totals(order)["grand_total"] - _dbc.book_amount_paid(order["order_code"])


def _resend_payment_qr(phone: str, order: dict) -> None:
    """The customer asked for the QR again: send it for what is still owed."""
    due = _amount_due(order)
    if due <= 0:
        _send_text(phone, _under_review_text(order))
        return
    if not _send_qr(phone, order, amount=due):
        _send_text(phone, HANDOFF_TEXT)
        return
    _send_pay_buttons(phone)


def _payment_caption(order: dict, amount: float | None = None) -> str:
    if amount is None:
        amount = _order_totals(order)["grand_total"]
    return (
        f"💳 *₹{amount:.0f} അടയ്ക്കൂ* — ഈ UPI QR സ്കാൻ ചെയ്യൂ.\n"
        f"Pay *₹{amount:.0f}* by scanning this UPI QR.\n\n"
        f"ഓർഡർ / Order: {order.get('order_code')}\n\n"
        "പണമടച്ച ശേഷം പേയ്മെന്റ് സ്ക്രീൻഷോട്ട് ഇവിടെ അയക്കൂ. ഞങ്ങൾ വെരിഫൈ ചെയ്ത് ഓർഡർ ഉറപ്പിക്കും. 🙏\n"
        "After paying, send a screenshot of the confirmation here.\n\n"
        "💳 QR സ്കാൻ ചെയ്യാൻ പറ്റുന്നില്ലേ? *9072034907* എന്ന നമ്പറിലേക്ക് UPI അയക്കൂ.\n"
        "Can't scan? Pay by UPI to *9072034907* (GPay / PhonePe)."
    )


def report(check: str, ok: bool, detail: str = "") -> None:
    """ops_watchdog.report, but it can never take a customer down with it.

    Imported lazily and swallowed on failure on purpose. Every caller here sits
    on the payment path; an alerting fault must not stop someone paying. The
    failure it would have reported is still in the log above this line.
    """
    try:
        from ops_watchdog import report as _report
        _report(check, ok, detail)
    except Exception as exc:                # pragma: no cover - alerting only
        logger.warning("ops_watchdog.report(%s, ok=%s) raised: %s", check, ok, exc)


def _order_qr(order: dict, amount: float) -> tuple[bytes, str]:
    """PNG for this order at this amount, and the filename to send it under.

    Falls back to the static shop QR if the intent cannot be built, because a
    customer waiting to pay is better served by a code that works than by
    silence — but that fallback asks for no particular amount and carries no
    order reference, which is the whole problem this replaced. So it alerts.
    """
    code = order.get("order_code") or ""
    try:
        import upi_intent
        png = upi_intent.build_qr_png(upi_intent.build_intent(code, amount))
        report("books.upi_qr", True, "per-order payment QRs are being generated")
        return png, f"printosky-{upi_intent.clean_reference(code)}.png"
    except Exception as exc:
        report("books.upi_qr", False,
               f"could not build the payment QR for {code} (₹{amount:.0f}): {exc}. "
               "Falling back to the static shop QR, which names no amount and no "
               "order — payments sent against it cannot be matched automatically.")
        with open(_QR_PATH, "rb") as f:
            return f.read(), "printosky-payment-qr-v3.png"


def _send_qr(phone: str, order: dict, caption: str | None = None,
             amount: float | None = None) -> bool:
    """Send the payment QR for `order`, locked to `amount`.

    `amount` defaults to the grand total: orders are paid in full.
    """
    if amount is None:
        amount = _order_totals(order)["grand_total"]
    try:
        data, filename = _order_qr(order, amount)
    except Exception as exc:
        logger.error("book_bot: cannot build or read any QR for %s: %s",
                     order.get("order_code"), exc)
        return False
    try:
        from whatsapp_notify import send_file
        ok = send_file(phone, data, "image/png", filename,
                       caption=caption or _payment_caption(order, amount))
        if ok:
            try:
                _dbc.log_message(phone, "outbound", "[UPI QR sent]", message_type="image")
            except Exception:
                pass
        return bool(ok)
    except Exception as exc:
        logger.error("book_bot: send_file QR failed: %s", exc)
        return False


def _request_payment(code: str, phone: str, order: dict, amount: float,
                     *, who: str = "an order") -> bool:
    """Ask a customer for `amount` against `code`. Alerts if the ask never lands.

    For orders the shop raises itself — a phone call, a teacher's forward — the
    customer has usually never messaged the Printosky number. Meta only delivers
    free-form messages inside 24h of the recipient's last message, and returns
    success while dropping anything outside it, so this ask can fail in a way
    that looks exactly like success. An unasked customer does not pay, and on
    the teacher stream the shortfall comes out of Divya's commission — so a
    dropped payment request costs somebody real money and must never be a log
    line nobody reads (docs/FAIL_LOUD.md).

    Returns True only if WhatsApp accepted the message.
    """
    check = "books.payment_request"
    try:
        # Already logs and returns None on its own failure; the except is only
        # for an import-time fault, and unknown is handled the same as shut.
        hours = _dbc.hours_since_last_inbound(phone)
    except Exception as exc:
        logger.warning("window check failed for %s, assuming shut: %s", phone, exc)
        hours = None
    # Never heard from them, or past the window: the QR will not be delivered.
    shut = hours is None or hours >= _dbc.WA_SERVICE_WINDOW_HOURS
    link = ""
    try:
        import upi_intent
        link = upi_intent.build_intent(code, amount)
    except Exception as exc:
        # Only the relay hint in the alert below is lost. The same failure stops
        # the QR being built too, and _order_qr alerts on that with the detail.
        logger.warning("no pay link for %s to put in the alert: %s", code, exc)
    relay = (f" Ask them for ₹{amount:.0f} against {code} by phone"
             + (f", or send this pay link: {link}" if link else "") + ".")

    ok = _send_qr(phone, order, amount=amount)
    if ok and not shut:
        report(check, True, "payment requests are reaching customers")
        return True
    if ok and shut:
        # Accepted by Meta, then discarded for being outside the window.
        why = ("they have never written to the Printosky number"
               if hours is None else
               f"they last wrote {hours:.0f}h ago, so the 24h window is shut")
        report(check, False,
               f"the payment request for {code} (₹{amount:.0f}, {who}) was sent to "
               f"+{phone}, but {why} — WhatsApp has most likely dropped it." + relay)
        return False
    report(check, False,
           f"could not send the payment request for {code} (₹{amount:.0f}, {who}) "
           f"to +{phone}. Nobody has asked this customer for the money." + relay)
    return False


def _cart_line(items: dict) -> str:
    parts = [f"{bc.BOOKS[k]['label'].split(' (')[0]} × {q}"
             for k, q in (items or {}).items() if q and k in bc.BOOKS]
    return ", ".join(parts) if parts else "—"


def _forward_to_verifier(order: dict, payment: dict, content: bytes, mime_type: str,
                         seen: str = "") -> None:
    """Forward ONE payment screenshot to Anu with Full / Part / Not-received.

    Buttons are keyed by the *payment row id* (not the order), so Anu can act on
    each screenshot independently and in any order — fixing the old behaviour
    where only the last screenshot was effectively confirmable.
    """
    code    = order.get("order_code")
    payid   = payment.get("id")
    totals  = _order_totals(order)
    grand   = totals["grand_total"]
    paid    = _dbc.book_amount_paid(code)          # verified so far (excludes this pending one)
    balance = grand - paid
    n       = len(_dbc.get_book_payments(code))     # which screenshot this is
    dtdc = order.get("dtdc_center")
    dtdc_line = f"\n🏢 DTDC: {dtdc}" if dtdc else ""
    caption = (
        "💳 *Payment to verify*\n"
        f"Order: {code}  (screenshot #{n})\n"
        f"Total ₹{grand:.0f} · Paid ₹{paid:.0f} · *Balance ₹{balance:.0f}*\n"
        f"Customer: {order.get('name') or '—'} "
        f"+{re.sub(r'[^0-9]', '', order.get('phone', ''))}\n"
        f"Items: {_cart_line(order.get('items') or {})}\n"
        f"📍 {order.get('address', '')}{dtdc_line}"
        + (f"\n\n{seen}" if seen else "")
    )
    try:
        from whatsapp_notify import send_file
        send_file(VERIFIER_PHONE, content, mime_type or "image/jpeg",
                  "payment.jpg", caption=caption)
    except Exception as exc:
        logger.error("verifier screenshot forward failed: %s", exc)
    _send_buttons(
        VERIFIER_PHONE, f"Full or part payment for *{code}*?",
        [(f"pf_{payid}", f"✅ Full ₹{balance:.0f}"),
         (f"pp_{payid}", "➗ Part payment"),
         (f"pr_{payid}", "❌ Not received")],
    )


def _forward_payment_text_to_verifier(order: dict, payment: dict,
                                      raw_text: str, parsed: dict,
                                      seen: str = "") -> None:
    """Forward a *pasted* payment confirmation (no screenshot) to Anu.

    Mirrors _forward_to_verifier but sends the customer's text instead of an
    image, reusing the same Full / Part / Not-received buttons so Anu's tap
    drives the existing verify -> confirm path.
    """
    code    = order.get("order_code")
    payid   = payment.get("id")
    grand   = _order_totals(order)["grand_total"]
    paid    = _dbc.book_amount_paid(code)
    balance = grand - paid
    ref     = (parsed or {}).get("ref")
    dtdc    = order.get("dtdc_center")
    dtdc_line = f"\n🏢 DTDC: {dtdc}" if dtdc else ""
    ref_line  = f"\n🔖 Ref: {ref}" if ref else ""
    caption = (
        "💳 *Payment to verify* — customer pasted details (no screenshot)\n"
        f"Order: {code}\n"
        f"Total ₹{grand:.0f} · Paid ₹{paid:.0f} · *Balance ₹{balance:.0f}*{ref_line}\n"
        f"Customer: {order.get('name') or '—'} "
        f"+{re.sub(r'[^0-9]', '', order.get('phone', ''))}\n"
        f"Items: {_cart_line(order.get('items') or {})}\n"
        f"📍 {order.get('address', '')}{dtdc_line}\n\n"
        + (f"{seen}\n\n" if seen else "") +
        f"— pasted message —\n{(raw_text or '').strip()[:600]}"
    )
    _send_text(VERIFIER_PHONE, caption)
    _send_buttons(
        VERIFIER_PHONE, f"Full or part payment for *{code}*?",
        [(f"pf_{payid}", f"✅ Full ₹{balance:.0f}"),
         (f"pp_{payid}", "➗ Part payment"),
         (f"pr_{payid}", "❌ Not received")],
    )


# ── flow ──────────────────────────────────────────────────────────────────────

def _address_prompt() -> str:
    return (
        "📍 *പൂർണ്ണ ഡെലിവറി വിലാസം* ടൈപ്പ് ചെയ്യൂ — വീട്/ഫ്ലാറ്റ് നമ്പർ, സ്ഥലം, "
        "ജില്ല, *PIN കോഡ്* സഹിതം (അവസാനം PIN).\n"
        "Type the *full delivery address* incl. *PIN code* — put the *PIN "
        "last*.\n"
        "_ഉദാ / e.g.: House name, Place, District - 680001_"
    )


def _name_prompt() -> str:
    return (
        "👤 പാർസൽ ലഭിക്കുന്ന ആളുടെ *പൂർണ്ണ പേര്* ടൈപ്പ് ചെയ്യൂ "
        "(ഉദാ: Priya Krishnan).\n"
        "Type the *full name* of the person receiving the parcel."
    )


def _is_valid_name(text: str) -> bool:
    """Return True if text looks like a real recipient name (not a placeholder)."""
    t = (text or "").strip()
    if len(t) < 3:
        return False
    if not re.search(r"[A-Za-zഀ-ൿ]", t):
        return False
    # Reject internal button IDs (e.g. qty_1, bk_ml, ph_yes, dtdc_skip)
    if re.fullmatch(r"[a-z][a-z0-9]*_[a-z0-9]+", t):
        return False
    # Reject address blocks: multiple newlines, PIN code, mobile number, or address keywords
    if t.count("\n") > 1:
        return False
    if re.search(r"\b\d{6}\b", t):
        return False
    if re.search(r"\b\d{10}\b", t):
        return False
    if re.search(r"\b(mob|p\.o|dist|district|pin)\b", t, re.IGNORECASE):
        return False
    return True


def _begin_counting(phone: str, order_code: str, keys: list, editing: bool) -> None:
    """Initialise the per-book quantity queue and ask for the first book."""
    items = {k: 0 for k in keys}
    _dbc.update_book_order(order_code, items=items,
                           flow_cursor={"queue": keys[1:], "current": keys[0],
                                        "editing": editing})
    _dbc.save_session(DB, phone, step="book_qty")
    _send_qty_buttons(phone, bc.BOOKS[keys[0]]["label"])


# ── Book sales pause ─────────────────────────────────────────────────────────
# Sales are stopped between editions while the updated version is prepared. The
# code stays in place; only the door closes.
BOOKS_PAUSED_REPLY = (
    "\U0001F4DA Book orders are paused just now — a new edition is on the way and "
    "we don't want to sell you the old one.\n\n"
    "We'll announce it here the day it's back.\n\n"
    "Printing is running as normal: send a file and we'll quote you straight away."
)


WITHDRAWN_TITLE_REPLY = (
    "ആ പുസ്തകം ഇപ്പോൾ ലഭ്യമല്ല. പകരം പുതിയ പതിപ്പ് *അക്ഷരത്തെളിച്ചം* ലഭ്യമാണ്.\n"
    "That title is no longer available. The new edition, *Aksharathelicham*, "
    "has taken its place."
)


def books_paused() -> bool:
    """True unless BOOKS_SALE_PAUSED is set to an off value (Vercel env).

    Paused 31 Dec 2026 while the catalogue still offered three withdrawn
    titles. Selling resumed 1 Jan 2027 with Aksharathelicham, the new edition,
    so the default is OPEN. Set BOOKS_SALE_PAUSED=1 to put WhatsApp book
    buying back on hold and send people to the web form.
    """
    return os.environ.get("BOOKS_SALE_PAUSED", "0").strip().lower() in (
        "1", "true", "yes", "on")


def _start(phone: str, name: str | None, force_new: bool = False) -> list[str]:
    active = {} if force_new else _dbc.get_active_book_order(phone)
    # Turn away a NEW order while sales are paused, but never someone who
    # already has one in flight: pausing must not strand a customer who has
    # confirmed, or paid. force_new blanks `active`, so "new" is turned away
    # too, which is right -- starting over is starting.
    if books_paused() and not active:
        return [BOOKS_PAUSED_REPLY]
    if active and active.get("status") == "collecting":
        code = active["order_code"]
        _dbc.update_book_order(code, items={}, flow_cursor={}, status="collecting",
                               books_total=0, courier=0, grand_total=0,
                               address=None, contact_phone=None, payment_proof_url=None)
    elif active and active.get("status") == "payment_review":
        return [_under_review_text(active) +
                "\n\nപുതിയ ഓർഡറിന് *NEW* എന്ന് അയക്കൂ. / Reply *NEW* for another order."]
    elif active and active.get("status") in ("awaiting_payment", "partially_paid"):
        # Do NOT wipe an order the customer already confirmed (and may have paid) —
        # re-typing "books" must not destroy items/address. Point them at payment
        # or an explicit fresh start.
        return [
            f"നിങ്ങളുടെ ഓർഡർ *{active['order_code']}* പേയ്മെന്റ് സ്ഥിരീകരണത്തിനായി "
            "കാത്തിരിക്കുന്നു. പേയ്മെന്റ് സ്ക്രീൻഷോട്ട് (അല്ലെങ്കിൽ പേയ്മെന്റ് വിവരം) "
            "ഇവിടെ അയക്കൂ, അല്ലെങ്കിൽ പുതിയ ഓർഡറിന് *NEW* എന്ന് റിപ്ലൈ ചെയ്യൂ. 🙏\n"
            f"Order *{active['order_code']}* is awaiting payment — send the screenshot, "
            "or reply *NEW* for a fresh order."
        ]
    else:
        code = _new_order_code()
        created = _dbc.create_book_order(code, phone, name)
        if not created:
            code = _new_order_code()
            _dbc.create_book_order(code, phone, name)

    _dbc.save_session(DB, phone, step="book_select", needs_human=False)
    _send_select_list(phone)
    return []


def start_catalog(phone: str, name: str | None = None) -> list[str]:
    """Open the books catalog unconditionally.

    Public seam for the router's books-only default: when an idle customer's
    message isn't claimed by a more specific handler (vendor, help, notes,
    credits, tracking, website order, or an active book step) it lands here and
    the catalog is opened instead of the old generic welcome/print menu. The
    select list is sent inside `_start`, so the return is the usual [] ("already
    sent").
    """
    return _start(phone, name)


def start_order(phone: str, name: str | None = None) -> list[str]:
    """Public entry to begin/reset the book order flow for `phone`.

    Used by the typed trigger path. Sends the opening book list as a side
    effect; returns any text the caller must relay to the customer (e.g. the
    awaiting-payment guard message). NOTE: on a `collecting` cart this RESETS
    progress — use `resume_order` for the admin take-over button so a dropped
    cart is continued, not wiped.
    """
    return _start(phone, name)


# Step → no-arg prompt sender, for re-issuing the question a dropped cart
# stalled on. Steps needing the order/cursor (book_qty, book_summary, book_pay)
# are handled inline in `_resume`.
_RESUME_SENDERS = {
    "book_name":    lambda phone: _send_text(phone, _name_prompt()),
    "book_address": lambda phone: _send_text(phone, _address_prompt()),
    "book_dtdc":    lambda phone: _ask_contact_phone(phone),
    "book_phone":   _send_phone_buttons,
}


def _llm_parse_books(text: str) -> dict | None:
    """Haiku fallback: extract {book_key: qty} from a book-ish message the
    deterministic parser missed. Reuses anu_parser (forced tool-use, never
    raises). Returns None on no book / any failure."""
    try:
        from anu_parser import parse_order_message
        parsed = parse_order_message(text) or {}
        items: dict[str, int] = {}
        for b in parsed.get("books") or []:
            k = b.get("title")
            q = int(b.get("qty") or 1)
            if k in bc.BOOK_KEYS and q > 0:      # never stage a withdrawn title
                items[k] = items.get(k, 0) + q
        return items or None
    except Exception as exc:
        logger.error("book_bot._llm_parse_books failed: %s", exc)
        return None


def _maybe_book_enquiry(phone: str, text: str, name: str | None) -> list[str] | None:
    """Triage a fresh (not mid-flow) book-ish message:
      1. a parseable typed order   -> stage + confirm
      2. a price/delivery question -> FAQ + open catalog
      3. otherwise                 -> None (caller falls through)
    """
    items, withdrawn = bc.split_on_sale(bc.parse_customer_order(text))
    if not items and not withdrawn and is_book_trigger(text):
        items = _llm_parse_books(text)

    if items or withdrawn:
        active = _dbc.get_active_book_order(phone)
        # Don't hijack a customer who already owes payment — let _start remind them.
        if active and active.get("status") in ("awaiting_payment", "payment_review", "partially_paid"):
            return None
    if withdrawn and not items:
        # Bare "english" or "hindi" is as likely to be about a print job on this
        # shared line; only a message that is about books gets the book answer.
        if not is_book_trigger(text):
            return None
        _send_text(phone, WITHDRAWN_TITLE_REPLY)
        return _start(phone, name)

    if items:
        if withdrawn:
            _send_text(phone, WITHDRAWN_TITLE_REPLY)
        code = active["order_code"] if active else _new_order_code()
        if not active:
            _dbc.create_book_order(code, phone, name)
        totals = bc.divya_order_terms(phone, items, "courier")
        _dbc.update_book_order(code, items=items, flow_cursor={},
                               books_total=totals["books_total"],
                               courier=totals["courier"],
                               grand_total=totals["grand_total"])
        _dbc.save_session(DB, phone, step="book_confirm_parsed")
        _send_parsed_confirm(phone, items, totals)
        return []

    if is_book_trigger(text) and bc.is_book_faq(text):
        _send_text(phone, bc.book_faq_text())
        _send_select_list(phone)
        return []

    return None


def _resume(phone: str) -> list[str]:
    """Re-issue the prompt for the step a dropped cart stalled at — WITHOUT
    wiping items/name/address. Lifts any `staff_hold`/SOS so the bot listens
    again. Falls back to a fresh start when there is nothing to resume.
    """
    order = _dbc.get_active_book_order(phone)
    if not order or order.get("status") != "collecting":
        # No cart in progress (or already past collecting) → start fresh.
        return _start(phone, None)

    session = _dbc.get_session(DB, phone) or {}
    step = session.get("step") or ""
    if step == "staff_hold":
        step = session.get("prev_step") or ""

    # Still on (or before) the catalog → (re)send the book list. Note book_qty
    # is NOT here: items can be empty mid-counting, but the flow_cursor holds
    # their place, so we re-ask the quantity rather than restart selection.
    if step in ("", "book_select"):
        _dbc.save_session(DB, phone, step="book_select", needs_human=False)
        _send_select_list(phone)
        return []

    _dbc.save_session(DB, phone, step=step, needs_human=False)
    if step == "book_qty":
        cur = (order.get("flow_cursor") or {}).get("current")
        if cur and cur in bc.BOOKS:
            _send_qty_buttons(phone, bc.BOOKS[cur]["label"])
        else:                                   # corrupt cursor → re-pick books
            _dbc.save_session(DB, phone, step="book_select", needs_human=False)
            _send_select_list(phone)
    elif step == "book_pay":
        refreshed = _dbc.get_book_order(order["order_code"])
        if not _send_qr(phone, refreshed):
            _send_pay_buttons(phone)
    elif step in _RESUME_SENDERS:
        _RESUME_SENDERS[step](phone)
    else:
        # book_summary / book_edit* / anything else with real progress → show
        # the order summary (Confirm / Edit / Cancel) rather than re-asking.
        _send_summary(phone, _dbc.get_book_order(order["order_code"]))
    return []


def resume_order(phone: str) -> list[str]:
    """Public entry for the admin take-over button — continue a customer's
    dropped cart in place (see `_resume`)."""
    return _resume(phone)


def _send_parsed_confirm(phone: str, items: dict, totals: dict) -> None:
    lines = ", ".join(
        f"{bc.BOOKS[k]['label'].split(' (')[0]} × {q}"
        for k, q in items.items() if q and k in bc.BOOKS
    )
    _send_buttons(
        phone,
        f"🛒 {lines}\n"
        f"പുസ്തകം/Books ₹{totals['books_total']:.0f} + കൊറിയർ/Courier ₹{totals['courier']:.0f} "
        f"= *₹{totals['grand_total']:.0f}*\n\n"
        "ഈ ഓർഡർ ഉറപ്പിക്കണോ? / Confirm this order?",
        [("ord_yes", "✅ Yes / ശരി"), ("bk_change", "✏️ Change / മാറ്റം")],
    )


def _handle_parsed_confirm(phone: str, text: str, order: dict) -> list[str]:
    t = (text or "").strip().lower()
    if t == "ord_yes" or t in _AFFIRM:
        items = order.get("items") or {}
        if not items:
            _dbc.save_session(DB, phone, step="book_select")
            _send_select_list(phone)
            return []
        totals = _order_totals(order)
        _dbc.save_session(DB, phone, step="book_name")
        _send_text(
            phone,
            f"നിങ്ങളുടെ ഓർഡർ ആകെ *₹{totals['grand_total']:.0f}* "
            f"(₹{totals['courier']:.0f} കൊറിയർ ഉൾപ്പെടെ).\n"
            f"Your order comes to *₹{totals['grand_total']:.0f}* (incl. ₹{totals['courier']:.0f} courier).\n\n"
            "👤 പാർസൽ ലഭിക്കുന്ന ആളുടെ *പൂർണ്ണ പേര്* ടൈപ്പ് ചെയ്യൂ.\n"
            "Type the *full name* of the person receiving the parcel.",
        )
        return []
    # Re-typed a book order at the confirm step — update items and re-confirm,
    # rather than dumping the customer into the catalog.
    reparsed, withdrawn = bc.split_on_sale(bc.parse_customer_order(text))
    if withdrawn:
        _send_text(phone, WITHDRAWN_TITLE_REPLY)
    if reparsed:
        code = order["order_code"]
        totals = bc.divya_order_terms(order.get("phone"), reparsed,
                                      order.get("delivery_method") or "courier")
        _dbc.update_book_order(code, items=reparsed, flow_cursor={},
                               books_total=totals["books_total"],
                               courier=totals["courier"],
                               grand_total=totals["grand_total"])
        _send_parsed_confirm(phone, reparsed, totals)
        return []
    # Explicit change / no / a tapped book id — reopen the catalog to pick manually.
    if (t == "bk_change" or t in _NEGATE or "change" in t or "മാറ്റ" in t
            or t.startswith("bk_") or t.startswith("qty_")):
        _dbc.save_session(DB, phone, step="book_select")
        _send_select_list(phone)
        return []
    # Anything else — re-ask Yes / Change without losing the staged order.
    _send_parsed_confirm(phone, order.get("items") or {}, _order_totals(order))
    return []


def _handle_select(phone: str, text: str, order: dict) -> list[str]:
    keys = _parse_choice(text)
    if not keys:
        # Say plainly that a withdrawn title is withdrawn. Re-sending the menu
        # on its own reads as the message not having been understood, and the
        # customer asks again for a book that will never come.
        if bc.names_a_withdrawn_title(text):
            _send_text(phone, WITHDRAWN_TITLE_REPLY)
        _send_select_list(phone)
        return []
    editing = bool((order.get("flow_cursor") or {}).get("editing"))
    _begin_counting(phone, order["order_code"], keys, editing)
    return []


def _handle_qty(phone: str, text: str, order: dict) -> list[str]:
    code = order["order_code"]
    cursor = order.get("flow_cursor") or {}
    current = cursor.get("current")
    queue = list(cursor.get("queue") or [])
    editing = bool(cursor.get("editing"))
    if not current:
        _dbc.save_session(DB, phone, step="book_select")
        _send_select_list(phone)
        return []

    qty = _parse_qty(text)
    if qty is None:
        _send_qty_buttons(phone, bc.BOOKS[current]["label"])
        return []

    items = dict(order.get("items") or {})
    items[current] = qty

    if queue:
        nxt = queue.pop(0)
        _dbc.update_book_order(code, items=items,
                               flow_cursor={"queue": queue, "current": nxt, "editing": editing})
        _dbc.save_session(DB, phone, step="book_qty")
        _send_qty_buttons(phone, bc.BOOKS[nxt]["label"])
        return []

    # All books counted.
    totals = bc.divya_order_terms(order.get("phone"), items,
                                  order.get("delivery_method") or "courier")
    _dbc.update_book_order(code, items=items, flow_cursor={},
                           books_total=totals["books_total"],
                           courier=totals["courier"],
                           grand_total=totals["grand_total"])
    if editing:
        _dbc.save_session(DB, phone, step="book_summary")
        _send_summary(phone, _dbc.get_book_order(code))
        return []
    _dbc.save_session(DB, phone, step="book_name")
    _send_text(
        phone,
        f"നിങ്ങളുടെ ഓർഡർ ആകെ *₹{totals['grand_total']:.0f}* "
        f"(₹{totals['courier']:.0f} കൊറിയർ ഉൾപ്പെടെ).\n"
        f"Your order comes to *₹{totals['grand_total']:.0f}* (incl. ₹{totals['courier']:.0f} courier).\n\n"
        "👤 പാർസൽ ലഭിക്കുന്ന ആളുടെ *പൂർണ്ണ പേര്* ടൈപ്പ് ചെയ്യൂ.\n"
        "Type the *full name* of the person receiving the parcel.",
    )
    return []


# Words that mark where a name ends and the address begins in a front-loaded
# blob ("Manoj Nadakkavu Cheramanglam pin 678703 palakkad"). Includes the same
# building/house-number terms as _HOUSE_NUM_PREFIX_RE (kept in sync) plus the
# place/postal markers, so "Manoj Flat 3B ..." stops the name at "Manoj".
_ADDR_KEYWORDS = {
    "pin", "pincode", "po", "p.o", "post", "dist", "distric", "district", "dt",
    "near", "road", "rd", "street", "st", "colony", "nagar", "junction", "villa",
    # building/house-number terms — mirror of _HOUSE_NUM_PREFIX_RE
    "door", "flat", "house", "plot", "survey", "room", "floor", "building",
    "blk", "block", "no", "no.",
}

# Minimum shape for a message to be treated as a front-loaded address rather than
# a plain name: enough tokens to be a real address, and an explicit address
# signal (a comma or an address keyword) — NOT merely a stray 6-digit number, so
# an amount/reference like "Cost 145000 is fine" falls back to the normal
# re-prompt instead of being silently committed as garbage.
_FRONTLOAD_MIN_LEN = 15
_FRONTLOAD_MIN_TOKENS = 4


def _worth_address_parse(t: str) -> bool:
    """Loose gate: is `t` worth attempting a front-loaded-address parse at all
    (including a Haiku call)? A PIN plus enough text — cheap enough that plain
    names and short chatter never trigger it, loose enough that the model can
    judge borderline phrasings that lack a comma/keyword separator."""
    return (_has_pincode(t) and len(t) >= _FRONTLOAD_MIN_LEN
            and len(t.split(" ")) >= _FRONTLOAD_MIN_TOKENS)


def _looks_like_frontloaded_address(t: str) -> bool:
    """Strict gate for the DETERMINISTIC split, which has no model to sanity-check
    its output: on top of `_worth_address_parse`, demand an explicit separator (a
    comma or an `_ADDR_KEYWORDS` term) so a bare 6-digit amount/reference like
    "Cost 145000 is fine" is never sliced into a garbage address."""
    if not _worth_address_parse(t):
        return False
    return "," in t or any(w.lower().strip(".,()[]") in _ADDR_KEYWORDS
                           for w in t.split(" "))


def _split_name_address(text: str) -> dict:
    """Split a front-loaded 'name + full address' blob the customer typed at the
    name prompt into a recipient name and a delivery address.

    The name is the leading run of letter words up to the first token that
    carries a digit, is an address keyword, or ends a comma-delimited segment;
    the address is the whole normalized blob (PIN retained). Returns {} unless
    the text has a clear address shape (`_looks_like_frontloaded_address`) and a
    usable (>=3 char) name — callers fall back to the normal field-by-field flow.

    NOTE: `_recover_order_from_raw` solves the same problem for the multi-line
    staff-intake path; keep the two heuristics in mind when changing either.
    """
    t = " ".join((text or "").split())
    if not _looks_like_frontloaded_address(t):
        return {}
    name_words: list[str] = []
    for w in t.split(" "):
        core = w.split(",")[0]                    # part before any comma
        if any(c.isdigit() for c in core) or core.lower().strip(".()[]") in _ADDR_KEYWORDS:
            break
        if core:
            name_words.append(core)
        if "," in w:                              # a comma ends the name segment
            break
    name = " ".join(name_words).strip(" ,.")
    if len(name) < 3 or not _LETTER_RE.search(name):
        return {}
    return {"name": name, "address": t}


def _llm_split_name_address(text: str) -> dict:
    """Precise name/address split via the Haiku order parser (same model used for
    Anu's intake). Returns {'name','address'} only when the model yields a name
    and an address that still carries a PIN; {} on a missing API key, model
    error, or unusable output — so the caller falls back to the deterministic
    word-boundary split. Never raises."""
    try:
        from anu_parser import parse_order_message
        r = parse_order_message(text) or {}
    except Exception as exc:                       # pragma: no cover - defensive
        logger.error("book_bot._llm_split_name_address failed: %s", exc)
        return {}
    name = (r.get("name") or "").strip(" ,.")
    if not name or not _LETTER_RE.search(name):
        return {}
    # The model returns the address WITHOUT the PIN — recombine into one line and
    # require the PIN to have survived (the whole point of the capture); else fall
    # back rather than store a PIN-less address.
    addr = (r.get("address") or "").strip(" ,.")
    pin = (r.get("pincode") or "").strip()
    full = ", ".join(p for p in (addr, pin) if p)
    if not _has_pincode(full):
        return {}
    return {"name": name, "address": full}


def _capture_frontloaded_order(text: str) -> dict:
    """Return {'name','address'} when `text` is a front-loaded 'name + full
    address' blob the customer typed at the name prompt, else {}.

    The loose guard (`_worth_address_parse`) decides WHETHER to attempt capture,
    so a plain name never spends a model request. When it's worth a look, the
    Haiku parser gives the precise split; a stub / missing key / API error falls
    back to the deterministic word split, which applies its own stricter
    comma/keyword guard so it never fabricates an address from stray digits.
    """
    t = " ".join((text or "").split())
    if not _worth_address_parse(t):
        return {}
    return _llm_split_name_address(t) or _split_name_address(t)


def _address_captured_ack(name: str, address: str) -> str:
    # Echo BOTH the parsed name and address so a mis-parse of either is visible
    # immediately, not only at the final summary.
    return (
        "👍 ലഭിച്ചു / Got it:\n"
        f"👤 {name}\n"
        f"📍 {address}\n"
        "_തെറ്റുണ്ടെങ്കിൽ അവസാനം തിരുത്താം / you can fix it at the final "
        "summary._"
    )


def _handle_name(phone: str, text: str, order: dict) -> list[str]:
    name = (text or "").strip()
    # Customers routinely type their whole address — house, PO, PIN, district —
    # in one line at the name prompt. Don't discard it and then interrogate them
    # field-by-field (the "we keep asking for the PIN they already gave" bug):
    # capture name + address in one shot, echo both back, and skip straight to
    # the phone step. The final summary is the confirm-back for any mis-parse.
    rec = _capture_frontloaded_order(name)
    if rec:
        _dbc.update_book_order(order["order_code"],
                               name=rec["name"], address=rec["address"])
        _send_text(phone, _address_captured_ack(rec["name"], rec["address"]))
        _ask_contact_phone(phone)
        return []
    if not _is_valid_name(name):
        _send_text(phone, _name_prompt())
        return []
    _dbc.update_book_order(order["order_code"], name=name)
    _dbc.save_session(DB, phone, step="book_address")
    _send_text(phone, _address_prompt())
    return []


def _handle_address(phone: str, text: str, order: dict) -> list[str]:
    address = (text or "").strip()
    if len(address) < 10:
        _send_text(phone, "വിലാസം വളരെ ചെറുതാണ്. സ്ഥലവും *PIN കോഡും* സഹിതം *പൂർണ്ണ വിലാസം* "
                          "ടൈപ്പ് ചെയ്യൂ. 📍\n"
                          "That address looks too short — include place and PIN code.")
        return []
    if not _has_pincode(address):
        _send_text(phone, "വിലാസത്തിൽ *6-അക്ക PIN കോഡ്* അവസാനം ഉൾപ്പെടുത്തൂ "
                          "(അതില്ലാതെ അയക്കാനാവില്ല). 📍\n"
                          "Please include your *6-digit PIN code*, *at the "
                          "end* of the address.\n"
                          "_ഉദാ / e.g.: House name, Place, District - 680001_")
        return []
    _dbc.update_book_order(order["order_code"], address=address)
    _ask_contact_phone(phone)
    return []


def _ask_contact_phone(phone: str) -> None:
    _dbc.save_session(DB, phone, step="book_phone")
    _send_phone_buttons(phone)


def _after_dtdc_question(phone: str, text: str, order: dict) -> list[str]:
    """A chat left on the retired DTDC question: take any reply and move on."""
    _ask_contact_phone(phone)
    return []


def _resolve_phone(phone: str, text: str) -> str | None:
    t = (text or "").strip().lower()
    if t == "ph_yes" or t in _AFFIRM or t == "✅ use this":
        return re.sub(r"\D", "", phone)
    return _extract_phone(text)


def _handle_phone(phone: str, text: str, order: dict) -> list[str]:
    t = (text or "").strip().lower()
    if t == "ph_edit" or t in {"other", "change", "edit", "✏️ other number"}:
        _send_text(phone, "*ശരിയായ ഫോൺ നമ്പർ* (10 അക്കം) ടൈപ്പ് ചെയ്യൂ. 📞\n"
                          "Please type the correct phone number (10 digits).")
        return []
    contact = _resolve_phone(phone, text)
    if not contact:
        _send_phone_buttons(phone)
        return []
    _dbc.update_book_order(order["order_code"], contact_phone=contact)
    _dbc.save_session(DB, phone, step="book_summary")
    _send_summary(phone, _dbc.get_book_order(order["order_code"]))
    return []


def _handle_summary(phone: str, text: str, order: dict) -> list[str]:
    code = order["order_code"]
    t = (text or "").strip().lower()
    if t == "ord_edit" or "edit" in t:
        _dbc.save_session(DB, phone, step="book_edit")
        _send_edit_menu(phone)
        return []
    if t == "ord_no" or t in _NEGATE:
        _dbc.update_book_order(code, items={}, flow_cursor={},
                               books_total=0, courier=0, grand_total=0,
                               address=None, contact_phone=None)
        _dbc.save_session(DB, phone, step="book_select")
        _send_text(phone, "കുഴപ്പമില്ല — വീണ്ടും തുടങ്ങാം.\nNo problem — let's start over.")
        _send_select_list(phone)
        return []
    if t == "ord_yes" or t in _AFFIRM:
        _dbc.update_book_order(code, status="awaiting_payment")
        _dbc.save_session(DB, phone, step="book_pay")
        refreshed = _dbc.get_book_order(code)
        if not _send_qr(phone, refreshed):
            totals = _order_totals(refreshed)
            _send_text(phone, f"*₹{totals['grand_total']:.0f}* ഞങ്ങളുടെ UPI യിലേക്ക് അടച്ച് "
                              "സ്ക്രീൻഷോട്ട് അയക്കൂ. (ഇമേജ് വീണ്ടും വേണമെങ്കിൽ *QR* റിപ്ലൈ ചെയ്യൂ.)\n"
                              "Pay to our UPI and send a screenshot. (Reply *QR* to retry the image.)")
        _send_pay_buttons(phone)
        return []
    _send_summary(phone, order)
    return []


def _handle_edit(phone: str, text: str, order: dict) -> list[str]:
    code = order["order_code"]
    t = (text or "").strip().lower()
    if t == "ed_name" or t in {"name", "recipient"}:
        _dbc.save_session(DB, phone, step="book_edit_name")
        _send_text(phone, "👤 *പുതിയ പേര്* ടൈപ്പ് ചെയ്യൂ.\nType the *new recipient name*.")
        return []
    if t == "ed_books" or "book" in t:
        _dbc.update_book_order(code, flow_cursor={"editing": True})
        _dbc.save_session(DB, phone, step="book_select")
        _send_select_list(phone, edit=True)
        return []
    if t == "ed_addr" or "address" in t:
        _dbc.save_session(DB, phone, step="book_edit_address")
        _send_text(phone, "📍 *പുതിയ വിലാസം* ടൈപ്പ് ചെയ്യൂ (PIN കോഡ് സഹിതം).\n"
                          "Type the new delivery address (incl. PIN).")
        return []
    if t == "ed_phone" or "phone" in t or "number" in t:
        _dbc.save_session(DB, phone, step="book_edit_phone")
        _send_phone_buttons(phone)
        return []
    _send_edit_menu(phone)
    return []


def _handle_edit_name(phone: str, text: str, order: dict) -> list[str]:
    name = (text or "").strip()
    if not _is_valid_name(name):
        _send_text(phone, "പാർസൽ ലഭിക്കുന്ന ആളുടെ *പൂർണ്ണ പേര്* ടൈപ്പ് ചെയ്യൂ. 👤\n"
                          "Please type the recipient's *full name*.")
        return []
    _dbc.update_book_order(order["order_code"], name=name)
    _dbc.save_session(DB, phone, step="book_summary")
    _send_summary(phone, _dbc.get_book_order(order["order_code"]))
    return []


def _handle_edit_address(phone: str, text: str, order: dict) -> list[str]:
    address = (text or "").strip()
    if len(address) < 10:
        _send_text(phone, "വിലാസം വളരെ ചെറുതാണ്. സ്ഥലവും *PIN കോഡും* സഹിതം *പൂർണ്ണ വിലാസം* "
                          "ടൈപ്പ് ചെയ്യൂ. 📍\n"
                          "That address looks too short — include place and PIN code.")
        return []
    if not _has_pincode(address):
        _send_text(phone, "വിലാസത്തിൽ *6-അക്ക PIN കോഡ്* അവസാനം ഉൾപ്പെടുത്തൂ "
                          "(അതില്ലാതെ അയക്കാനാവില്ല). 📍\n"
                          "Please include your *6-digit PIN code*, *at the "
                          "end* of the address.\n"
                          "_ഉദാ / e.g.: House name, Place, District - 680001_")
        return []
    _dbc.update_book_order(order["order_code"], address=address)
    _dbc.save_session(DB, phone, step="book_summary")
    _send_summary(phone, _dbc.get_book_order(order["order_code"]))
    return []


def _after_edit_dtdc_question(phone: str, text: str, order: dict) -> list[str]:
    """As _after_dtdc_question, for one opened from the edit menu."""
    _dbc.save_session(DB, phone, step="book_summary")
    _send_summary(phone, order)
    return []


def _handle_edit_phone(phone: str, text: str, order: dict) -> list[str]:
    t = (text or "").strip().lower()
    if t == "ph_edit" or t in {"other", "change", "edit", "✏️ other number"}:
        _send_text(phone, "*ശരിയായ ഫോൺ നമ്പർ* (10 അക്കം) ടൈപ്പ് ചെയ്യൂ. 📞\n"
                          "Please type the correct phone number (10 digits).")
        return []
    contact = _resolve_phone(phone, text)
    if not contact:
        _send_phone_buttons(phone)
        return []
    _dbc.update_book_order(order["order_code"], contact_phone=contact)
    _dbc.save_session(DB, phone, step="book_summary")
    _send_summary(phone, _dbc.get_book_order(order["order_code"]))
    return []


def _handle_post_order(phone: str, text: str) -> list[str]:
    """First message after a confirmed order → offer further help."""
    _dbc.save_session(DB, phone, step="post_order_ask")
    _send_buttons(phone, "മറ്റെന്തെങ്കിലും സഹായം വേണോ?\nAnything else we can help with?",
                  [("po_yes", "✅ വേണം"), ("po_no", "❌ വേണ്ട")])
    return []


def _handle_post_order_ask(phone: str, text: str, name: str | None) -> list[str]:
    t = (text or "").strip().lower()
    if t == "po_no" or t in _NEGATE:
        try:
            _dbc.clear_session(DB, phone)
        except Exception:
            pass
        _send_text(phone, "*Printosky* തിരഞ്ഞെടുത്തതിന് നന്ദി! 🙏 നല്ലൊരു ദിവസം. 📚\n"
                          "Thank you for shopping with Printosky!")
        return []
    if t == "po_yes" or t in _AFFIRM:
        # Start from the top: clear state and show the general help menu.
        try:
            _dbc.clear_session(DB, phone)
        except Exception:
            pass
        _send_text(phone, "👍 *എങ്ങനെ സഹായിക്കാം? / How can we help?*\n\n"
                          "📄 *പ്രിന്റൗട്ട് / Printouts* — PDF/ഡോക്യുമെന്റ് ഇവിടെ അയക്കൂ.\n"
                          "📚 *പുസ്തകങ്ങൾ / books* — *books* എന്ന് റിപ്ലൈ ചെയ്യൂ.\n"
                          "🧑‍💼 *സ്റ്റാഫുമായി സംസാരിക്കാൻ / staff* — *agent* എന്ന് റിപ്ലൈ ചെയ്യൂ.")
        return []
    _send_buttons(phone, "മറ്റെന്തെങ്കിലും? *വേണം* അല്ലെങ്കിൽ *വേണ്ട* ടാപ്പ് ചെയ്യൂ.\n"
                         "Anything else? Tap Yes or No.",
                  [("po_yes", "✅ വേണം"), ("po_no", "❌ വേണ്ട")])
    return []


# ── Mid-flow intent resolver ──────────────────────────────────────────────────
# When a customer in a stateful step (esp. book_pay) sends something the rigid
# handlers don't recognise, try to UNDERSTAND it before falling back to a canned
# reply: deterministic parse → Haiku → human. Only tag a human when both machine
# layers fail. Design:
# docs/specs/2026-07-13-mid-flow-intent-and-media-forwarding-design.md
# Word-boundary matched so "of course" doesn't match "rs", "address" doesn't
# match "add", "totally" doesn't match "total". Malayalam cues stay substring.
_PRICE_RE = re.compile(
    r"\b(amount|price|how much|cost|rate|total|balance|charge|rs|rupees)\b", re.I)
_PRICE_ML = ("എത്ര", "വില", "രൂപ", "₹")
_ADD_BOOK_RE = re.compile(r"\b(one more|more book|another|book|add)\b", re.I)
_ADD_BOOK_ML = ("പുസ്തകം", "കൂടി", "ഒന്ന് കൂടി")


def _is_price_question(text: str) -> bool:
    t = text or ""
    return bool(_PRICE_RE.search(t)) or any(w in t for w in _PRICE_ML)


def _wants_more_books(text: str) -> bool:
    t = text or ""
    return bool(_ADD_BOOK_RE.search(t)) or any(h in t for h in _ADD_BOOK_ML)


def _balance_reply(order: dict) -> str:
    code = order.get("order_code") or "—"
    grand = float(order.get("grand_total") or 0)
    paid = float(order.get("amount_paid") or 0)
    bal = grand - paid
    if order.get("status") == "payment_review":
        # "Balance ₹325" alone would read as a demand to someone who has paid.
        return (f"🧾 *{code}* — ആകെ / Total ₹{grand:.0f}.\n" + _under_review_text(order))
    return (f"🧾 *{code}* — ആകെ ₹{grand:.0f} · അടച്ചത് ₹{paid:.0f} · ബാക്കി ₹{bal:.0f}.\n"
            f"Total ₹{grand:.0f} · paid ₹{paid:.0f} · balance ₹{bal:.0f}. 🙏")


def _escalate_to_human(phone: str, order: dict, customer_msg: str) -> list[str]:
    """Both machine layers failed — ping Anu, and give the customer the
    Printosky number (the send layer makes sure they get it only once)."""
    code = order.get("order_code") or "—"
    _dbc.save_session(DB, phone, step="book_pay", needs_human=True)
    try:
        from routing.intent import decide_intent
        guess = decide_intent(customer_msg or "")
    except Exception:
        guess = "unknown"
    try:
        _send_text(
            VERIFIER_PHONE,
            "🙋 *Needs a human*\n"
            f"{order.get('name') or phone} +{re.sub(r'[^0-9]', '', phone or '')}\n"
            f"Order {code}\n"
            f"They said: \"{(customer_msg or '').strip()[:300]}\"\n"
            f"(bot guess: {guess}) — please reply to them directly.")
    except Exception as exc:
        logger.error("escalation notify failed for %s: %s", code, exc)
    return [HANDOFF_TEXT]


def _add_books_to_order(phone: str, order: dict, add_items: dict[str, int]) -> list[str]:
    """Add book(s) to an in-progress order, recompute totals, charge only the delta.

    Guard: never silently re-charge an order that is already confirmed or fully
    paid — escalate to a human instead.
    """
    code = order.get("order_code")
    grand_now = float(order.get("grand_total") or 0)
    paid = float(order.get("amount_paid") or 0)
    if order.get("status") == "confirmed" or (grand_now and paid >= grand_now):
        return _escalate_to_human(
            phone, order, f"wants to add {add_items} to an already-completed order")

    new_items = {k: int(v) for k, v in (order.get("items") or {}).items()}
    for k, q in add_items.items():
        if k in bc.BOOKS:
            new_items[k] = new_items.get(k, 0) + int(q)

    terms = bc.divya_order_terms(phone, new_items, order.get("delivery_method") or "courier")
    _dbc.update_book_order(code, items=new_items,
                           books_total=terms["books_total"],
                           courier=terms["courier"],
                           grand_total=terms["grand_total"])
    _dbc.save_session(DB, phone, step="book_pay", needs_human=False)

    grand = float(terms["grand_total"])
    bal = grand - paid
    added = ", ".join(f"{bc.BOOKS[k]['label'].split(' (')[0]} ×{q}"
                      for k, q in add_items.items() if k in bc.BOOKS)
    return [
        f"➕ ചേർത്തു: {added}.\n"
        f"പുതിയ ആകെ ₹{grand:.0f} · അടച്ചത് ₹{paid:.0f} · ബാക്കി ₹{bal:.0f}.\n"
        f"ബാക്കി തുക അടച്ച് സ്ക്രീൻഷോട്ട് അയക്കൂ. 🙏\n\n"
        f"➕ Added {added}. New total ₹{grand:.0f} · paid ₹{paid:.0f} · balance ₹{bal:.0f}. "
        f"Pay the balance and send a screenshot."
    ]


# Stricter than _wants_more_books, which takes the bare word "book" as enough.
_MORE_COPIES_RE = re.compile(r"\b(more|another|add|extra|additional)\b|കൂടി", re.I)


def _is_an_addition(text: str, order: dict, items: dict) -> bool:
    """Whether naming `items` mid-order asks for more, or only mentions them.

    With one title on sale, "I paid for Aksharathelicham" names a book the
    customer already has. Adding a copy would raise what they owe, so a title
    already in the order needs the customer to actually ask for more.
    """
    have = order.get("items") or {}
    return any(not have.get(k) for k in items) or bool(_MORE_COPIES_RE.search(text or ""))


def resolve_stuck_message(phone: str, text: str, order: dict) -> list[str] | None:
    """Understand a mid-flow message before the caller falls back to its canned
    reply. Ladder: deterministic book parse → Haiku book parse → price question
    → vague add-a-book (ask which) → escalate. Returns replies when handled, or
    None to let the caller run its default (safe fall-through)."""
    if not order or not order.get("order_code"):
        return None

    # 1. Cheap deterministic book parse (no LLM).
    items, withdrawn = bc.split_on_sale(bc.parse_customer_order(text))
    if items and _is_an_addition(text, order, items):
        added = _add_books_to_order(phone, order, items)
        return [WITHDRAWN_TITLE_REPLY, *added] if withdrawn else added
    if withdrawn and bc.names_a_withdrawn_title(text):
        return [WITHDRAWN_TITLE_REPLY]

    # 2. Cheap keyword intents (no LLM).
    if _is_price_question(text):
        return [_balance_reply(order)]

    if _wants_more_books(text):
        return [
            "📚 ഏത് പുസ്തകം ചേർക്കണം? / Which book to add?\n"
            + "".join(f"• {bc.BOOKS[k]['label']} ₹{bc.BOOKS[k]['price']}\n"
                      for k in bc.BOOK_KEYS) +
            "പേര് ടൈപ്പ് ചെയ്യൂ / just type the name."
        ]

    # 3. Trivial ack / very short noise → let the default reply stand. Do this
    #    BEFORE the Haiku call so "ok"/"👍" never spend a model request.
    t = (text or "").strip()
    if len(t) < 6 or t.lower() in _AFFIRM:
        return None

    # 4. Haiku book extraction — last machine attempt before a human.
    items = _llm_parse_books(text)
    if items and _is_an_addition(text, order, items):
        return _add_books_to_order(phone, order, items)

    # 5. Both machine layers failed → escalate.
    return _escalate_to_human(phone, order, text)


def _handle_pay(phone: str, text: str, order: dict) -> list[str]:
    code = order["order_code"]
    t = (text or "").strip().lower()
    if t in _QR_WORDS:
        _resend_payment_qr(phone, order)
        return []
    # Once money has been sent, changing or cancelling the order is a person's job.
    money_sent = order.get("status") in ("payment_review", "partially_paid")
    if money_sent and (t in ("pay_edit", "ord_edit", "edit", "pay_cancel")
                       or "cancel" in t):
        want = "cancel" if "cancel" in t else "change"
        for r in _escalate_to_human(phone, order, f"wants to {want} the order after paying"):
            _send_text(phone, r)
        return []
    # Whole words only: "credited" contains "edit".
    if t in ("pay_edit", "ord_edit") or re.search(r"\bedit\b", t):
        # Re-open the order for editing before payment.
        _dbc.update_book_order(code, status="collecting")
        _dbc.save_session(DB, phone, step="book_edit")
        _send_edit_menu(phone)
        return []
    # Not "no": that answers "anything to change before you pay?".
    if t == "pay_cancel" or "cancel" in t or t in _NEGATE - {"no"}:
        _dbc.update_book_order(code, status="cancelled")
        try:
            _dbc.clear_session(DB, phone)
        except Exception:
            pass
        _send_text(phone, "❌ നിങ്ങളുടെ ഓർഡർ *റദ്ദാക്കി*. പുതിയ ഓർഡറിന് എപ്പോൾ വേണമെങ്കിലും "
                          "*books* എന്ന് റിപ്ലൈ ചെയ്യൂ. 🙏\n"
                          "Your order has been cancelled. Reply *books* anytime to start a new order.")
        return []
    pay = bc.parse_payment_text(text)
    if not pay and re.fullmatch(r"(?!91[6-9])\d{12}", t):
        pay = {"ref": t, "amount": None}    # just the transaction number, nothing else
    if pay:
        # Customer pasted their bank/UPI confirmation instead of a screenshot.
        # Record a pending payment row and route it to Anu to confirm, exactly
        # like a screenshot — never loop "send a screenshot" on a paid customer.
        payment = _dbc.add_book_payment(code, None)
        _dbc.update_book_order(code, status="payment_review",
                               payment_ref=pay.get("ref") or None)
        _dbc.save_session(DB, phone, step="book_pay", needs_human=True)
        try:
            import payment_capture
            fresh = _dbc.get_book_order(code) or order
            seen = payment_capture.capture_for_order(fresh, payment, "customer", text=text)
            _forward_payment_text_to_verifier(fresh, payment, text, pay, seen)
        except Exception as exc:
            logger.error("forward payment text to verifier failed for %s: %s", code, exc)
        _send_text(phone,
                   f"✅ *{code}* ന്റെ പേയ്മെന്റ് വിവരം ലഭിച്ചു.\n\n"
                   "ഇപ്പോൾ സ്ഥിരീകരിക്കുന്നു — ഉടൻ അപ്ഡേറ്റ് ലഭിക്കും. നന്ദി! 🙏\n"
                   f"We're confirming it now for *{code}* — you'll get an update during working hours.\n"
                   + CONTACT_LINE)
        return []
    if order.get("status") == "payment_review" and t in _AFFIRM | _THANKS | {"ord_yes"}:
        return []           # "ok" after "we're checking it" needs no answer
    if t == "ord_yes":      # the summary's button tapped a second time
        _send_pay_buttons(phone)
        return []
    # Before looping the screenshot prompt, try to understand what they said
    # (add a book, ask the balance, or escalate to a human).
    resolved = resolve_stuck_message(phone, text, order)
    if resolved is not None:
        for r in resolved:
            _send_text(phone, r)
        return resolved
    if order.get("status") == "payment_review":
        # They have sent their proof. Asking for it again is the loop customers
        # got stuck in.
        _send_text(phone, _under_review_text(order))
        return []
    _send_pay_buttons(phone)
    return []


# ── public entry points ───────────────────────────────────────────────────────

def _try_website_order(phone: str, text: str, name: str | None) -> list[str] | None:
    """Ingest a complete ORDER-template message from the website checkout.

    The website collects books, quantities and the delivery address, then sends a
    fixed ORDER template (book_catalog.parse_anu_order). We create/populate the
    order in one shot — no re-asking — and drop the customer at the summary step,
    where the existing Confirm / Edit / Cancel buttons take over (Confirm → QR).
    Returns [] when handled, or None when the message is not a website order.
    """
    parsed = bc.parse_anu_order(text)
    if parsed is None or not parsed.get("ok"):
        return None

    existing = _dbc.get_active_book_order(phone)
    if existing:
        code = existing["order_code"]
    else:
        code = _new_order_code()
        if not _dbc.create_book_order(code, phone, parsed["name"] or name, source="website"):
            code = _new_order_code()
            _dbc.create_book_order(code, phone, parsed["name"] or name, source="website")

    totals = bc.divya_order_terms(phone, parsed["items"], "courier")
    _dbc.update_book_order(
        code,
        items=parsed["items"],
        name=parsed["name"] or name,
        address=parsed["address"],
        contact_phone=parsed["phone"],
        books_total=totals["books_total"],
        courier=totals["courier"],
        grand_total=totals["grand_total"],
        flow_cursor={},
        status="collecting",
    )
    order = _dbc.get_book_order(code)
    _dbc.save_session(DB, phone, step="book_summary", needs_human=False)
    _send_summary(phone, order)
    return []


# ── Order tracking (re-share DTDC tracking on request) ────────────────────────
# After dispatch, customers ask "where's my order / what's the courier / when
# will I get it". The dispatch flow already stored tracking_no + courier_name and
# messaged it once; this re-shares it on demand instead of re-showing the catalog.
# DTDC's site has no verified auto-prefill URL param, so we give the number to
# paste. Override DTDC_TRACK_URL via env if a prefill link becomes available.
DTDC_TRACK_URL = os.environ.get("DTDC_TRACK_URL", "https://www.dtdc.com/track-your-shipment/")

_TRACKING_WORDS = {
    "track", "tracking", "status", "courier", "consignment", "shipped",
    "shipping", "dispatch", "dispatched", "parcel", "reference", "awb",
}
_TRACKING_PHRASES = (
    "when will i get", "when get", "when do i get", "where is my", "where's my",
    "where is the", "how do i get", "not received", "not delivered", "reached",
    "എന്ന് കിട്ടും", "എവിടെ", "എത്തി",   # Malayalam: when will I get / where / arrived
)


def is_tracking_question(text: str) -> bool:
    """Heuristic: does this message ask about an existing order's whereabouts?"""
    t = (text or "").strip().lower()
    if not t:
        return False
    if any(p in t for p in _TRACKING_PHRASES):
        return True
    return bool(set(re.findall(r"\w+", t)) & _TRACKING_WORDS)


def _get_courier_slug(courier_name: str) -> str:
    name = (courier_name or "").strip().lower()
    if "speed" in name:
        return "speedpost"
    if "india" in name:
        return "indiapost"
    if "dtdc" in name:
        return "dtdc"
    if "delhivery" in name:
        return "delhivery"
    return name


def _fetch_live_tracking(courier_name: str, tracking_no: str) -> dict | None:
    api_key = os.environ.get("TRACKCOURIER_API_KEY")
    if not api_key:
        return None
    slug = _get_courier_slug(courier_name)
    try:
        import requests
        url = "https://api.trackcourier.io/v1/track"
        headers = {"X-API-Key": api_key}
        params = {"courier": slug, "tracking_number": tracking_no}
        res = requests.get(url, headers=headers, params=params, timeout=3.0)
        if res.status_code == 200:
            body = res.json()
            if body.get("success") and body.get("data"):
                return body["data"]
    except Exception as e:
        logger.error("TrackCourier fetch error: %s", e)
    return None


def compose_tracking_reply(order: dict) -> str:
    """Build the tracking message for a dispatched order."""
    code = order.get("order_code", "")
    courier = order.get("courier_name") or "DTDC"
    tn = order.get("tracking_no")
    if not tn:
        return (f"📦 Your order *{code}* has been *dispatched* via {courier}. "
                "Your tracking number will be shared shortly — reply here if you "
                "need help.")

    slug = _get_courier_slug(courier)
    if slug == "speedpost" or slug == "indiapost":
        track_url = "https://trackcourier.io/speed-post-tracking/"
    elif slug == "dtdc":
        track_url = DTDC_TRACK_URL
    elif slug == "delhivery":
        track_url = "https://trackcourier.io/delhivery-tracking/"
    else:
        track_url = "https://trackcourier.io"

    live_data = _fetch_live_tracking(courier, tn)
    if live_data:
        status = (live_data.get("MostRecentStatus") or live_data.get("ShipmentState") or live_data.get("status") or "").replace("_", " ").title()
        checkpoints = live_data.get("Checkpoints") or live_data.get("checkpoints") or []
        latest_msg = ""
        if checkpoints:
            latest = checkpoints[0]
            latest_msg = f"📍 Update: _{latest.get('Activity') or latest.get('message') or ''}_"
            location = latest.get("Location") or latest.get("location")
            if location:
                latest_msg += f" ({location})"

        return (
            f"📦 *Order Status Update:* {code}\n"
            f"🚚 Carrier: *{courier}*\n"
            f"🔖 Tracking No: *{tn}*\n"
            f"⚡ Current Status: *{status}*\n"
            f"{latest_msg}\n\n"
            f"🔗 Track here: {track_url}"
        )

    return (
        f"📦 Your order *{code}* shipped via *{courier}*.\n"
        f"🔖 Tracking / Reference no: *{tn}*\n"
        f"🔗 Track here: {track_url}\n"
        f"On that page, paste *{tn}* and tap search."
    )


def _maybe_tracking_reply(phone: str, text: str) -> list[str] | None:
    """If `text` asks about an already-dispatched order, re-share its tracking."""
    if not is_tracking_question(text):
        return None
    order = _dbc.get_dispatched_book_order(phone)
    if not order:
        return None
    _send_text(phone, compose_tracking_reply(order))
    return []


def maybe_handle_location(phone: str) -> list[str] | None:
    """Handle a WhatsApp location share (a pin, not typed text).

    We have no reverse-geocoding — a lat/long pin can't be turned into the
    house-name/PO/district/PIN address DTDC needs — so mid-address-capture we
    ask the customer to type it instead rather than leaving them with no
    reply at all (the message previously matched no branch in the webhook
    dispatch and was silently dropped). Returns [] when handled (already
    sent), or None when the customer wasn't mid-address-entry (not ours to
    handle — the caller may still want to log/ignore the location).
    """
    session = _dbc.get_session(DB, phone) or {}
    step = session.get("step") or ""
    if step not in ("book_address", "book_edit_address"):
        return None
    _send_text(
        phone,
        "📍 ക്ഷമിക്കണം, ലൊക്കേഷൻ പിൻ വായിക്കാൻ കഴിയില്ല — ദയവായി നിങ്ങളുടെ "
        "*പൂർണ്ണ വിലാസം* ടൈപ്പ് ചെയ്യൂ (സ്ഥലം + PIN കോഡ് സഹിതം, അവസാനം PIN).\n"
        "Sorry, we can't read location pins yet — please *type* your full "
        "address instead (place name + PIN code, PIN last).\n"
        "_ഉദാ / e.g.: House name, Place, District - 680001_",
    )
    return []


def _ad_welcome_owed(phone: str) -> bool:
    """Is this the first message after a click-to-WhatsApp ad tap?

    Never raises, and False on any doubt: this decides whether the book flow
    stands down, so a broken lookup must leave the book flow exactly as it was
    rather than quietly switch it off.
    """
    try:
        from routing.intent import pending_ad_arrival
        return pending_ad_arrival(phone) is not None
    except Exception as exc:
        logger.warning("ad-arrival check failed for %s: %s", phone, exc)
        return False


def maybe_handle_book(phone: str, text: str, name: str | None = None) -> list[str] | None:
    session = _dbc.get_session(DB, phone) or {}
    step = session.get("step") or ""

    # Post-delivery review: customer replied to the feedback template.
    if step == "book_feedback":
        return _handle_feedback_reply(phone, text)

    if step not in _BOOK_STEPS:
        # A complete ORDER template is unambiguous — ingest it even when a
        # staff_hold is parked on the chat, so a stale hold never black-holes a
        # real order (e.g. customer re-sends after staff took over). A genuine
        # in-progress print job (job_id / non-book step) still takes precedence.
        if step == "staff_hold" or not _in_print_flow(session):
            web = _try_website_order(phone, text, name)
            if web is not None:
                return web
        if not _in_print_flow(session):
            # A customer asking about an already-shipped order → re-share tracking
            # (must come BEFORE is_book_trigger, since "how do I get the book" etc.
            # would otherwise re-open the catalog).
            track = _maybe_tracking_reply(phone, text)
            if track is not None:
                return track
        if (text or "").strip().lower() in _QR_WORDS and not _in_print_flow(session):
            owed = _dbc.get_active_book_order(phone)
            if owed and owed.get("status") in ("awaiting_payment", "partially_paid"):
                _resend_payment_qr(phone, owed)
                return []
        # Somebody who just tapped an ad belongs to the ad, not to us. This runs
        # above the front door in api/index._handle_text, and is_book_trigger
        # matches "book" anywhere in the sentence — so on 19 Sep 2026 a print-ad
        # click that opened with "Can I book an appointment?" was answered with
        # the Malayalam book catalogue, got a book_orders row, and was nudged
        # about it again three hours later. The check has to come BEFORE
        # _maybe_book_enquiry and _start, because both of those create that row
        # on the way to returning. It is gated on is_book_trigger so the common
        # message, which is not book-ish at all, costs no extra queries; from
        # the second message on, a real book enquiry lands here as usual.
        if is_book_trigger(text) and _ad_welcome_owed(phone):
            return None
        if not _in_print_flow(session):
            enquiry = _maybe_book_enquiry(phone, text, name)
            if enquiry is not None:
                return enquiry
        if is_book_trigger(text) and not _in_print_flow(session):
            return _start(phone, name)
        return None

    if step == "post_order":
        return _handle_post_order(phone, text)
    if step == "post_order_ask":
        return _handle_post_order_ask(phone, text, name)

    if (text or "").strip().lower() == "new":
        return _start(phone, name, force_new=True)

    order = _dbc.get_active_book_order(phone)
    if not order:
        _dbc.save_session(DB, phone, step="book_select")
        return _start(phone, name)

    handlers = {
        "book_select":       _handle_select,
        "book_qty":          _handle_qty,
        "book_name":         _handle_name,
        "book_address":      _handle_address,
        "book_dtdc":         _after_dtdc_question,
        "book_phone":        _handle_phone,
        "book_summary":      _handle_summary,
        "book_edit":         _handle_edit,
        "book_edit_name":    _handle_edit_name,
        "book_edit_address": _handle_edit_address,
        "book_edit_dtdc":    _after_edit_dtdc_question,
        "book_edit_phone":   _handle_edit_phone,
        "book_pay":          _handle_pay,
        "book_confirm_parsed": _handle_parsed_confirm,
    }
    handler = handlers.get(step)
    if not handler:
        _dbc.save_session(DB, phone, step="book_select")
        return _start(phone, name)
    return handler(phone, text, order)


def handle_payment_proof(phone: str, content: bytes, mime_type: str) -> list[str] | None:
    # Gate on the authoritative ORDER state, not the volatile session step.
    # An out-of-band QR resend (e.g. a manual broadcast) or session drift can
    # leave step != "book_pay" while the order is legitimately awaiting payment;
    # the screenshot must still be treated as a payment proof, otherwise it
    # falls through to print-job intake (the "considered it as a print" bug).
    order = _dbc.get_active_book_order(phone)
    if not order or order.get("status") not in (
            "awaiting_payment", "payment_review", "partially_paid"):
        # Nothing in the pre-payment states. A teacher's order ships on her word
        # and is often already dispatched when the customer pays, so look for
        # any order of theirs that still owes money before giving up — without
        # this the payment is lost to print-job intake and the balance is still
        # taken off Divya's commission at settlement.
        order = _dbc.get_unpaid_book_order(phone)
        if not order:
            return None

    code = order["order_code"]
    url = _dbc.upload_book_payment_proof(code, content, mime_type)
    # One ledger row per screenshot — earlier proofs are never overwritten.
    payment = _dbc.add_book_payment(code, url or None)
    # A dispatched or delivered order must not be walked back to payment_review:
    # the parcel has gone, and the board would re-open it as unshipped work. The
    # payment row is what Anu verifies; the order's own status only moves while
    # it is still waiting to ship.
    if (order.get("status") or "") in ("awaiting_payment", "payment_review",
                                       "partially_paid"):
        _dbc.update_book_order(code, status="payment_review",
                               payment_proof_url=url or None)
    else:
        _dbc.update_book_order(code, payment_proof_url=url or None)
    _dbc.save_session(DB, phone, step="book_pay", needs_human=True)
    # Forward THIS screenshot to Anu for full/part validation.
    try:
        fresh = _dbc.get_book_order(code)
        import payment_capture
        seen = payment_capture.capture_for_order(
            fresh or order, payment, "customer", content=content, mime=mime_type, url=url or None)
        _forward_to_verifier(fresh, payment, content, mime_type, seen)
    except Exception as exc:
        logger.error("forward to verifier failed for %s: %s", code, exc)
    return [
        f"✅ Got your payment screenshot for *{code}*.\n\n"
        "We're checking it now and will message you here during working hours. "
        "Thank you! 🙏\n" + CONTACT_LINE
    ]


def _abandoned_message(order: dict) -> str:
    items = order.get("items") or {}
    have = [(k, q) for k, q in items.items() if q and k in bc.BOOKS]

    # Segment 2: order confirmed, payment pending → ask them to finish paying.
    if order.get("status") == "awaiting_payment":
        total  = _order_totals(order)["grand_total"] if have else 0
        amt_ml = f" — ₹{total:.0f}" if total else ""
        amt_en = f" of ₹{total:.0f}" if total else ""
        return (
            "നമസ്കാരം 👋 നിങ്ങളുടെ പുസ്തക ഓർഡർ പേയ്മെന്റ് ബാക്കിയുണ്ട്" + amt_ml + ".\n"
            "പേയ്മെന്റ് QR വീണ്ടും വേണമെങ്കിൽ *PAY* എന്ന് റിപ്ലൈ ചെയ്യൂ. 🙏\n\n"
            "Your order has a pending payment" + amt_en + ". "
            "Reply *PAY* and we'll resend the payment QR to finish. 🙏"
        )

    # Segment 1 (default): cart started, never confirmed → invite them back.
    line = ""
    if have:
        cart = ", ".join(f"{bc.BOOKS[k]['label'].split(' (')[0]} × {q}" for k, q in have)
        line = f"\n\n🛒 In your cart: {cart}"
    return (
        "👋 *Did you still want the books?*\n"
        "നിങ്ങൾ ഓർഡർ തുടങ്ങിയിരുന്നു, പക്ഷേ പൂർത്തിയാക്കിയില്ല.\n"
        "You started an order but didn't finish it." + line +
        "\n\nReply *books* to continue — it only takes a minute! 🙏\n"
        f"_{' · '.join(_BOOK_TITLE[k] for k in bc.BOOK_KEYS)}_"
    )


def send_abandoned_reminders(idle_hours: int = 2) -> dict:
    """Nudge customers who started a book order but went quiet (within the 24h
    WhatsApp window). One reminder per cart. Returns {carts, reminded}."""
    carts = _dbc.find_abandoned_book_carts(idle_hours=idle_hours)
    reminded = 0
    for o in carts:
        try:
            _send_text(o["phone"], _abandoned_message(o))
            _dbc.mark_abandoned_reminded(o["order_code"])
            reminded += 1
        except Exception as exc:
            logger.error("abandoned reminder failed for %s: %s", o.get("order_code"), exc)
    return {"carts": len(carts), "reminded": reminded}


# Both templates are Meta-approved (ml) → default ON so the full stuck-cart
# backlog is nudged on deploy with no extra Vercel config (matches the
# hardcoded-template pattern of book_feedback). An env var still overrides
# either — set to "" to disable a segment.
#   xtraa_cart_continue   (collecting)       body {{1}}=name
#   xtraa_payment_pending (awaiting_payment) body {{1}}=name {{2}}=order {{3}}=amount
CART_CONTINUE_TEMPLATE = os.environ.get("CART_CONTINUE_TEMPLATE", "xtraa_cart_continue")
CART_PAYMENT_TEMPLATE  = os.environ.get("CART_PAYMENT_TEMPLATE", "xtraa_payment_pending")


def _cart_template_for(order: dict):
    """(template_name, body_params) for a stuck cart's segment, or (None, None)
    when that segment's template env var isn't configured.
      collecting       → CART_CONTINUE_TEMPLATE  [name]
      awaiting_payment → CART_PAYMENT_TEMPLATE   [name, order_code, amount]
    """
    name = order.get("name") or "Customer"
    if order.get("status") == "awaiting_payment":
        if not CART_PAYMENT_TEMPLATE:
            return None, None
        items = order.get("items") or {}
        total = _order_totals(order)["grand_total"] if items else 0
        return CART_PAYMENT_TEMPLATE, [name, order.get("order_code") or "", f"{total:.0f}"]
    if not CART_CONTINUE_TEMPLATE:
        return None, None
    return CART_CONTINUE_TEMPLATE, [name]


def send_template_reminders(idle_hours: int = 24, window_hours: int = 168) -> dict:
    """Nudge the >24h backlog (≤7 days) that a free-form message can't reach, via
    the Meta-approved templates. Shares ``abandoned_reminder_at`` with the
    free-form sweep, so each cart is nudged at most once overall. A segment whose
    template is not configured is skipped (left for a later sweep).
    Returns {carts, reminded}.
    """
    if not CART_CONTINUE_TEMPLATE and not CART_PAYMENT_TEMPLATE:
        return {"carts": 0, "reminded": 0}          # nothing approved yet
    carts = _dbc.find_abandoned_book_carts(idle_hours=idle_hours, window_hours=window_hours)
    import whatsapp_notify as _wn
    sender = getattr(_wn, "_send_meta_template", None)
    if sender is None:
        return {"carts": len(carts), "reminded": 0}
    reminded = 0
    for o in carts:
        template, params = _cart_template_for(o)
        if not template:
            continue                                 # segment template not set → skip
        try:
            if sender(o["phone"], template, params, "ml"):
                _dbc.mark_abandoned_reminded(o["order_code"])
                reminded += 1
        except Exception as exc:
            logger.error("template reminder failed for %s: %s", o.get("order_code"), exc)
    return {"carts": len(carts), "reminded": reminded}


def run_cart_reminders() -> dict:
    """Full stuck-cart sweep: free-form for carts still in the 24h window +
    templates for the >24h backlog. Returns combined counts plus each breakdown.
    """
    freeform = send_abandoned_reminders()
    template = send_template_reminders()
    return {
        "carts":    freeform["carts"] + template["carts"],
        "reminded": freeform["reminded"] + template["reminded"],
        "freeform": freeform,
        "template": template,
    }


def _remind_verifier(order: dict) -> bool:
    """Re-send ONE payment_review order's verification prompt to Anu.

    Mirrors _forward_to_verifier but without the screenshot bytes (the sweep only
    has the stored proof URL). Re-uses the SAME button ids (pf_/pp_/pr_<payid>)
    so a tap still routes through handle_verifier_reply unchanged. Returns False
    only when there is nothing actionable to send.
    """
    code = order.get("order_code")
    pays = _dbc.get_book_payments(code) or []
    pending = [p for p in pays if p.get("status") == "pending"]
    pay = pending[-1] if pending else (pays[-1] if pays else None)
    totals  = _order_totals(order)
    grand   = totals["grand_total"]
    paid    = _dbc.book_amount_paid(code)
    balance = grand - paid
    proof   = order.get("payment_proof_url") or ""
    caption = (
        "⏰ *Reminder — payment still awaiting your check*\n"
        f"Order: {code}\n"
        f"Total ₹{grand:.0f} · Paid ₹{paid:.0f} · *Balance ₹{balance:.0f}*\n"
        f"Customer: {order.get('name') or '—'} "
        f"+{re.sub(r'[^0-9]', '', order.get('phone', '') or '')}\n"
        f"Items: {_cart_line(order.get('items') or {})}\n"
        f"📍 {order.get('address', '') or ''}"
        + (f"\n🧾 {proof}" if proof else "")
    )
    _send_text(VERIFIER_PHONE, caption)
    if pay:
        payid = pay.get("id")
        _send_buttons(
            VERIFIER_PHONE, f"Full or part payment for *{code}*?",
            [(f"pf_{payid}", f"✅ Full ₹{balance:.0f}"),
             (f"pp_{payid}", "➗ Part payment"),
             (f"pr_{payid}", "❌ Not received")],
        )
    else:
        _send_buttons(
            VERIFIER_PHONE, f"Payment received for *{code}*?",
            [(f"vconf_{code}", "✅ Confirm"), (f"vrej_{code}", "❌ Reject")],
        )
    return True


def send_verifier_reminders(idle_minutes: int = 30, cooldown_hours: int = 3) -> dict:
    """Re-surface payment_review orders Anu hasn't actioned yet.

    The original "Payment to verify" prompt is fire-and-forget: if Anu misses it
    (it lands at night, or stacks behind another prompt) the order strands in
    payment_review forever — the customer was told "we're verifying" and nothing
    ever closes the loop. This sweep re-pings Anu and stamps verifier_reminder_at
    so it nudges at most once per `cooldown_hours`. Returns {found, reminded}.
    """
    stale = _dbc.find_stale_payment_reviews(idle_minutes=idle_minutes,
                                            cooldown_hours=cooldown_hours)
    reminded = 0
    for o in stale:
        try:
            if _remind_verifier(o):
                _dbc.mark_verifier_reminded(o["order_code"])
                reminded += 1
        except Exception as exc:
            logger.error("verifier reminder failed for %s: %s", o.get("order_code"), exc)
    return {"found": len(stale), "reminded": reminded}


_acting_staff: ContextVar[str | None] = ContextVar("acting_staff", default=None)


def _staff() -> str:
    """Who the staff-side replies below go to: whoever is acting, else Anu."""
    return _acting_staff.get() or VERIFIER_PHONE


def _is_shop() -> bool:
    return _staff() == SHOP_PHONE


@contextmanager
def _acting_as(phone: str):
    token = _acting_staff.set(phone)
    try:
        yield
    finally:
        _acting_staff.reset(token)


def _handle_anu_order(parsed: dict) -> None:
    """Create a Divya-forwarded order from a parsed ORDER template, reply to Anu.

    Divya's orders print on receipt — the books go out on her word, before any
    money arrives. That is a business decision and it stands; what changed is
    that the order no longer *claims* to be paid while it waits.

    * Payment: divya / oxygen — somebody has the cash. Created 'confirmed',
      exactly as before.
    * Payment: pending — nobody has the cash. Created 'awaiting_payment', and
      the customer is sent the amount-locked QR for the order. It still ships
      (see db_cloud.DIVYA_TRUST_STATUSES and list_fulfillable_book_orders), but
      an unpaid balance now shows on the settlement statement and comes off
      Divya's commission, instead of being silently written off as revenue.

    Anu gets a summary + a one-tap Cancel either way.
    """
    if not parsed.get("ok"):
        problems = "\n".join(f"• {e}" for e in (parsed.get("errors") or ["Couldn't read the order"]))
        _send_text(_staff(),
                   "⚠️ I couldn't save that order:\n" + problems +
                   "\n\nPlease resend using this template:\n\n" + ANU_TEMPLATE)
        return

    items   = parsed["items"]
    deliv   = parsed["delivery_method"]
    totals  = bc.divya_order_terms(parsed["phone"], items, deliv)
    courier = totals["courier"]
    grand   = totals["grand_total"]
    commission = totals["commission"]
    pradeep_commission = totals["pradeep_commission"]

    from datetime import datetime
    code = f"XTR-{datetime.now().strftime('%Y%m%d')}-{os.urandom(4).hex().upper()}"
    unpaid = parsed["payment_collected_by"] == "pending"
    row = _dbc.create_walk_in_order(
        code, parsed["name"], parsed["phone"], parsed["address"], items,
        totals["books_total"], courier, grand,
        payment_mode="", status="awaiting_payment" if unpaid else "confirmed",
        commission=commission, pradeep_commission=pradeep_commission,
        payment_collected_by=parsed["payment_collected_by"],
        delivery_method=deliv, via_divya=True, source="divya",
    )
    if not row:
        _send_text(_staff(), "⚠️ Something went wrong saving the order — please try again.")
        return

    # Ask the customer for the money. Nothing else in this flow ever did, which
    # is how an order could ship, be marked confirmed and never be paid.
    qr_sent = False
    if unpaid and grand > 0:
        qr_sent = _request_payment(code, parsed["phone"], row, grand,
                                   who=f"a teacher-forwarded order for "
                                       f"{parsed['name'] or 'this customer'}")

    summary = _divya_summary(code, parsed["name"], parsed["phone"], items, courier,
                             grand, commission, parsed["payment_collected_by"],
                             deliv, qr_sent=qr_sent)
    _send_buttons(_staff(), summary, [(f"acanc_{code}", "❌ Cancel order")])


def _cancel_divya_order(code: str) -> None:
    """Cancel a just-created Divya order at Anu's request."""
    order = _dbc.get_book_order(code)
    if not order:
        _send_text(_staff(), f"⚠️ Couldn't find order *{code}* to cancel.")
        return
    _dbc.update_book_order(code, status="cancelled")
    _send_text(_staff(), f"🗑️ Cancelled *{code}* — it won't be printed or couriered.")


def _divya_payment_tail(unpaid: bool, qr_sent: bool, grand: float) -> str:
    """What to tell Anu about the money on a teacher-forwarded order.

    She is the one carrying the risk on an unpaid one, so she is told at intake
    what happens to her commission — not at settlement, weeks later.
    """
    if not unpaid:
        return "Printing now. If anything's wrong, tap Cancel."
    head = "Printing now — no need to wait for payment.\n"
    if qr_sent:
        return (head +
                f"We've sent the customer a ₹{grand:.0f} payment QR for this order. "
                f"If it stays unpaid, ₹{grand:.0f} comes off your commission at "
                f"settlement.\nIf anything's wrong, tap Cancel.")
    return (head +
            f"⚠️ We could NOT reach the customer on WhatsApp to ask for ₹{grand:.0f} "
            f"— please collect it directly. If it stays unpaid, it comes off your "
            f"commission at settlement.\nIf anything's wrong, tap Cancel.")


def _divya_summary(code, name, phone, items, courier, grand, commission,
                   payment_collected_by, delivery_method, qr_sent=False) -> str:
    pay_label = {"divya": "Divya collected", "oxygen": "Oxygen collected",
                 "pending": "Pending (we collect)"}.get(payment_collected_by, payment_collected_by)
    deliv_label = "Office pickup" if delivery_method == "xtraa_office" else "Courier"
    books_total = grand - courier
    return (
        f"✅ *Order saved & queued:* {code}\n"
        f"{name} · +{phone}\n"
        f"{_cart_line(items)}\n"
        f"Books ₹{books_total:.0f}"
        + (f" + Courier ₹{courier:.0f}" if courier else "")
        + f" = *₹{grand:.0f}*\n"
        f"Delivery: {deliv_label}\n"
        f"Payment: {pay_label}\n"
        f"Divya commission: ₹{commission:.0f}\n\n"
        + _divya_payment_tail(payment_collected_by == "pending", qr_sent, grand)
    )


def _create_divya_confirmed(code, name, phone, address, items,
                            payment_collected_by="pending", delivery_method="courier") -> bool:
    """Create a teacher-forwarded order from a clear, complete parse, and ping Anu.

    Same money rule as _handle_anu_order: an order nobody has collected for is
    created 'awaiting_payment' and the customer is asked to pay. It still ships
    on Divya's word; what it no longer does is claim to be paid.
    """
    totals  = bc.divya_order_terms(phone, items, delivery_method)
    courier = totals["courier"]
    grand   = totals["grand_total"]
    commission = totals["commission"]
    pradeep_commission = totals["pradeep_commission"]
    unpaid  = payment_collected_by == "pending"
    row = _dbc.create_walk_in_order(
        code, name, phone, address, items, totals["books_total"], courier, grand,
        payment_mode="", status="awaiting_payment" if unpaid else "confirmed",
        commission=commission,
        pradeep_commission=pradeep_commission,
        payment_collected_by=payment_collected_by, delivery_method=delivery_method,
        via_divya=True, source="divya",
    )
    if not row:
        _send_text(_staff(), "⚠️ Something went wrong saving the order — please try again.")
        return False
    qr_sent = False
    if unpaid and grand > 0:
        qr_sent = _request_payment(code, phone, row, grand,
                                   who=f"a teacher-forwarded order for {name or 'this customer'}")
    _send_buttons(
        _staff(),
        _divya_summary(code, name, phone, items, courier, grand, commission,
                       payment_collected_by, delivery_method, qr_sent=qr_sent),
        [(f"acanc_{code}", "❌ Cancel order")],
    )
    return True


# Buttons offered when asking Anu which book a forwarded order is for.
# Only titles on sale: a button for a withdrawn one books a copy that cannot be
# supplied.
_BOOK_BUTTONS = [(f"abook_{k}", f"📕 {bc.BOOKS[k]['label'].split(' (')[0]}")
                 for k in bc.BOOK_KEYS]


# ── Free-form intake: auto-combine across messages, confirm before saving ─────
ANU_BUFFER_TTL_MIN = 20
_BOOK_TITLE = {k: bc.BOOKS[k]["label"].split(" (")[0] for k in bc.ITEM_KEYS}


def _anu_session() -> dict:
    return _dbc.get_session(DB, _staff()) or {}


def _anu_buffer(sess: dict) -> str:
    """Anu's fresh accumulated raw text, or '' if none / stale."""
    import json
    from datetime import datetime, timedelta, timezone
    try:
        blob = json.loads(sess.get("saved_json") or "{}")
        ts = blob.get("ts")
        if ts:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(ts)
            if age <= timedelta(minutes=ANU_BUFFER_TTL_MIN):
                return blob.get("raw") or ""
    except Exception:
        pass
    return ""


def _anu_save_buffer(raw: str, step: str, order: dict | None = None) -> None:
    import json
    from datetime import datetime, timezone
    blob = {"raw": raw, "ts": datetime.now(timezone.utc).isoformat()}
    if order is not None:
        blob["order"] = order
    _dbc.save_session(DB, _staff(), step=step,
                      saved_json=json.dumps(blob, ensure_ascii=True))


def _anu_clear_buffer() -> None:
    _dbc.save_session(DB, _staff(), step="", saved_json="")


# ── part-payment verification (per-screenshot) ────────────────────────────────

def _anu_set_pending_payment(payid, code: str, balance: float) -> None:
    """Remember that Anu owes a typed amount for one specific screenshot."""
    import json
    from datetime import datetime, timezone
    blob = {"pending_payment_id": payid, "code": code, "balance": balance,
            "ts": datetime.now(timezone.utc).isoformat()}
    _dbc.save_session(DB, _staff(), step="await_part_amount",
                      saved_json=json.dumps(blob, ensure_ascii=True))


def _anu_get_pending_payment() -> dict | None:
    """The screenshot awaiting a typed amount, or None if none / stale."""
    import json
    from datetime import datetime, timedelta, timezone
    sess = _anu_session()
    if sess.get("step") != "await_part_amount":
        return None
    try:
        blob = json.loads(sess.get("saved_json") or "{}")
        ts = blob.get("ts")
        if ts and datetime.now(timezone.utc) - datetime.fromisoformat(ts) <= timedelta(minutes=30):
            return blob
    except Exception:
        pass
    return None


def _after_payment_change(code: str, rejected: bool = False) -> None:
    """Recompute paid/balance from the ledger and drive the order's status.

    Fully paid -> confirm (notifies customer). Otherwise -> partially_paid (or
    awaiting_payment if nothing verified yet) and tell the customer the balance.
    """
    order = _dbc.get_book_order(code) or {}
    grand = _order_totals(order)["grand_total"]
    paid = _dbc.book_amount_paid(code)
    _dbc.update_book_order(code, amount_paid=paid)
    cust = order.get("phone")
    balance = grand - paid

    shipped = (order.get("status") or "") in ("dispatched", "delivered")

    if grand > 0 and paid >= grand:
        res = confirm_book_order(code)            # notifies the customer
        if not res.get("ok"):
            _send_text(_staff(),
                       f"⚠️ *{code}* is fully paid but the confirm did not save — "
                       "please tap Confirm again.")
            return
        over = paid - grand
        msg = (f"✅ *{code}* fully paid (₹{paid:.0f}) — "
               + ("already shipped; nothing left to do."
                  if res.get("already_shipped") else "confirmed, customer notified."))
        if over > 0:
            msg += f"\n⚠️ Overpaid by ₹{over:.0f}; refund manually."
        _send_text(_staff(), msg)
        return

    # Same reason as confirm_book_order: a part payment on a parcel that has
    # already gone out must not drag its status back to a pre-shipping one.
    if not shipped:
        _dbc.update_book_order(code, status="partially_paid" if paid > 0 else "awaiting_payment")
    if order.get("source") == "website":
        # Full payment only, so a pre-booking's balance is due now as well.
        if cust:
            _send_text(cust,
                       f"⚠️ We couldn't verify your payment for *{code}*.\n{CONTACT_LINE}"
                       if rejected else
                       f"✅ Received ₹{paid:.0f} for *{code}*. Balance ₹{balance:.0f}. "
                       "Please pay the rest by UPI to *9072034907* (GPay / PhonePe) "
                       "and send a screenshot here. 🙏")
    elif cust:
        _dbc.save_session(DB, cust, step="book_pay", needs_human=False)
        if rejected:
            tail = (f"You've paid ₹{paid:.0f} so far; balance ₹{balance:.0f}. "
                    "Please send a clear screenshot of the remaining payment. 🙏"
                    if paid > 0 else
                    "Please send a clear screenshot of the payment. 🙏")
            _send_text(cust, f"⚠️ We couldn't verify that payment for *{code}*. "
                       + tail + "\n" + CONTACT_LINE)
        else:
            _send_text(cust,
                       f"✅ Received ₹{paid:.0f} for *{code}*. Balance ₹{balance:.0f}. "
                       "Please pay the rest and send a screenshot. 🙏")
    if rejected:
        _send_text(_staff(),
                   f"❌ Marked not received for *{code}* — paid ₹{paid:.0f}, "
                   f"balance ₹{balance:.0f}. Customer asked to (re)send.")
    else:
        _send_text(_staff(),
                   f"➗ Recorded ₹{paid:.0f} for *{code}* — balance ₹{balance:.0f}.")


def _handle_payment_action(kind: str, payid: int) -> None:
    """Anu tapped Full / Part / Not-received on a specific screenshot."""
    pay = _dbc.get_book_payment(payid)
    if not pay:
        _send_text(_staff(), "⚠️ Couldn't find that screenshot.")
        return
    if pay.get("status") != "pending":
        _send_text(_staff(), f"That screenshot was already {pay.get('status')}.")
        return
    code = pay["order_code"]
    order = _dbc.get_book_order(code) or {}
    grand = _order_totals(order)["grand_total"]
    balance = grand - _dbc.book_amount_paid(code)

    if kind == "pr":                      # not received
        _dbc.reject_book_payment(payid)
        _after_payment_change(code, rejected=True)
    elif kind == "pf":                    # full: this screenshot clears the balance
        _dbc.verify_book_payment(payid, max(0.0, balance))
        _after_payment_change(code)
    else:                                 # pp → part: ask Anu for the amount
        _anu_set_pending_payment(payid, code, balance)
        _send_text(_staff(),
                   f"How much is this screenshot for *{code}*? "
                   f"Reply just the amount (e.g. 500). Balance is ₹{balance:.0f}.")


def verify_payment_from_admin(payid: int, kind: str, amount: float | None = None) -> dict:
    """Apply a payment verdict from the admin dashboard — the same effect as Anu
    tapping Full / Part / Not-received on WhatsApp, but with NO dependency on her
    24-hour window. `kind` is 'full' | 'part' | 'reject'; part takes the amount
    directly instead of a WhatsApp round-trip. Drives the order status and notifies
    the customer via _after_payment_change. Returns a result dict.
    """
    pay = _dbc.get_book_payment(payid)
    if not pay:
        return {"ok": False, "error": "Payment not found"}
    if pay.get("status") != "pending":
        return {"ok": False, "error": f"Already {pay.get('status')}"}
    code = pay["order_code"]
    order = _dbc.get_book_order(code) or {}
    balance = _order_totals(order)["grand_total"] - _dbc.book_amount_paid(code)
    if kind == "reject":
        _dbc.reject_book_payment(payid)
        _after_payment_change(code, rejected=True)
    elif kind == "full":
        _dbc.verify_book_payment(payid, max(0.0, balance))
        _after_payment_change(code)
    elif kind == "part":
        amt = float(amount or 0)
        if amt <= 0:
            return {"ok": False, "error": "Enter an amount for a part payment"}
        _dbc.verify_book_payment(payid, amt)
        _after_payment_change(code)
    else:
        return {"ok": False, "error": "kind must be full, part or reject"}
    fresh = _dbc.get_book_order(code) or {}
    return {"ok": True, "order_code": code, "status": fresh.get("status"),
            "amount_paid": _dbc.book_amount_paid(code)}


def _assemble(parsed: dict) -> dict:
    """Normalise an LLM parse into order fields."""
    copies = int(parsed.get("copies") or 1) or 1
    items: dict[str, int] = {}
    for b in (parsed.get("books") or []):
        if b.get("title"):
            items[b["title"]] = items.get(b["title"], 0) + int(b.get("qty") or copies or 1)
    address = ", ".join(p for p in [(parsed.get("address") or "").strip(),
                                    (parsed.get("pincode") or "").strip()] if p)
    return {
        "name":          (parsed.get("name") or "").strip(),
        "phone":         re.sub(r"\D", "", parsed.get("phone") or ""),
        "address":       address,
        "copies":        copies,
        "items":         items,
        "book_explicit": bool(parsed.get("book_explicit")),
    }


_PIN_RE = re.compile(r"\b\d{6}\b")
_LETTER_RE = re.compile(r"[A-Za-zഀ-ൿ]")   # a Latin or Malayalam letter


def _recover_order_from_raw(raw: str) -> dict:
    """Deterministic safety net for when the LLM misclassifies a clear
    name+postal-address forward as 'not an order' (leaving no name and dead-
    ending the intake). Only fires when the text carries a 6-digit PIN — a strong
    postal-address signal. Uses the first letter-bearing, digit-free line as the
    name and the remaining lines as the address. Returns {} when there's no PIN
    to anchor on or no usable name line."""
    if not raw or not _PIN_RE.search(raw):
        return {}
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    name = ""
    rest: list[str] = []
    for ln in lines:
        if (not name and not any(c.isdigit() for c in ln)
                and not ln.lower().startswith("book:") and _LETTER_RE.search(ln)):
            name = ln
        else:
            rest.append(ln)
    if not name:
        return {}
    return {"name": name, "address": ", ".join(rest)}


def _send_staged_confirm(o: dict, ok: str = "aok", no: str = "axx", note: str = "") -> None:
    """Show ONE 'Confirm this order?' prompt for the staged order `o`."""
    totals = bc.divya_order_terms(o["phone"], o["items"], "courier")
    body = (
        "📋 *Confirm this order?*\n"
        f"{o['name']} · +{o['phone']}\n"
        f"{o.get('address') or '—'}\n"
        f"{_cart_line(o['items'])}\n"
        f"Books ₹{totals['books_total']:.0f} + Courier ₹{totals['courier']:.0f} = "
        f"*₹{totals['grand_total']:.0f}*"
    )
    if not _is_shop():
        body += (f"\nDivya commission (ML): ₹{totals['commission']:.0f} | "
                 f"Pradeep (HI+EN): ₹{totals['pradeep_commission']:.0f}")
    _send_buttons(_staff(), body + (f"\n{note}" if note else ""),
                  [(ok, "✅ Save order" if _is_shop() else "✅ Confirm & print"),
                   (no, "❌ Cancel")])


def _anu_add_book_to_staged(key: str) -> None:
    """A 2nd+ book tap on an already-staged order: add the book to that same
    order and re-show one confirm prompt — never stage a parallel order."""
    import json
    sess = _anu_session()
    try:
        blob = json.loads(sess.get("saved_json") or "{}")
    except Exception:
        blob = {}
    o = blob.get("order") if isinstance(blob, dict) else None
    if not o:
        return
    items = dict(o.get("items") or {})
    items[key] = items.get(key, 0) + 1
    o["items"] = items
    o["book_explicit"] = True
    _anu_save_buffer(blob.get("raw", ""), "anu_staged", order=o)
    _send_staged_confirm(o)


def _handle_anu_freeform(text: str) -> None:
    """Auto-combine Anu's messages into one order; ask for gaps; confirm before save."""
    msg = (text or "").strip()
    # A book-button tap: if an order is already staged, ADD this book to it (one
    # order, one confirm) instead of re-staging a parallel single-book order.
    # Otherwise turn it into plain text the parser understands (the first book).
    bm = re.match(r"^abook_([a-z]+)$", msg)
    tapped = bm.group(1) if bm else None
    if bm:
        if tapped not in bc.BOOK_KEYS:      # a button sent before the title was withdrawn
            _send_buttons(_staff(),
                          f"⚠️ {_BOOK_TITLE.get(tapped, 'That book')} is no longer available. "
                          "Order the new edition instead?", _BOOK_BUTTONS)
            return
        if _anu_session().get("step") == "anu_staged":
            _anu_add_book_to_staged(bm.group(1))
            return
        msg = f"Book: {_BOOK_TITLE[bm.group(1)]}"

    sess = _anu_session()
    prev = _anu_buffer(sess)
    raw  = (prev + "\n" + msg).strip() if prev else msg

    # Cheap gate only with no buffer yet — don't drop a short continuation.
    if not prev and len(raw) < 12 and len(re.findall(r"\d", raw)) < 8:
        return

    o = _assemble(anu_parser.parse_order_message(raw))
    if tapped:
        # Her tap settles the book. Re-reading it out of the combined text could
        # find the withdrawn title she was just asked to replace, and loop.
        o["items"] = {tapped: o["copies"]}
        o["book_explicit"] = True

    # Deterministic safety net: the LLM occasionally misclassifies a clear
    # name+postal-address forward as "not an order", leaving no name and dead-
    # ending the intake (the Kumari Deepthy case). If the raw text carries a
    # 6-digit PIN, recover the name (and address) so the flow still progresses.
    if not o["name"]:
        rec = _recover_order_from_raw(raw)
        if rec:
            o["name"] = rec["name"]
            if not o["address"]:
                o["address"] = rec["address"]

    if not o["name"]:                                   # can't identify a customer yet
        _anu_save_buffer(raw, "anu_intake")
        _send_text(_staff(),
                   "👍 Got it — send the rest of the order (name + address + book).")
        return
    if len(o["phone"]) < 10:                            # missing phone → ask
        _anu_save_buffer(raw, "anu_intake")
        _send_text(_staff(), f"📞 What's the phone number for *{o['name']}*?")
        return
    gone = [k for k in o["items"] if k not in bc.BOOK_KEYS]
    if gone:                                            # withdrawn → say so, then ask
        _anu_save_buffer(raw, "anu_intake")
        names = " and ".join(_BOOK_TITLE.get(k, k) for k in gone)
        _send_buttons(_staff(),
                      f"⚠️ {names} no longer available. Order the new edition for "
                      f"*{o['name']}* ({o['copies']} copy/s)?", _BOOK_BUTTONS)
        return
    if not o["items"] or not o["book_explicit"]:        # book not named → ask
        _anu_save_buffer(raw, "anu_intake")
        _send_buttons(_staff(),
                      f"📕 Which book for *{o['name']}* ({o['copies']} copy/s)?",
                      _BOOK_BUTTONS)
        return

    # Complete → stage for confirmation (NOT created yet).
    _anu_save_buffer(raw, "anu_staged", order=o)
    _send_staged_confirm(o)


def _confirm_staged() -> None:
    """Anu tapped Confirm — create the staged order. Idempotent: a rapid second
    tap finds no staged order (buffer already cleared) and is a no-op, so a
    double-tap never creates two orders."""
    import json
    sess = _anu_session()
    if sess.get("step") != "anu_staged":
        _send_text(_staff(), "✅ That order was already saved.")
        return
    try:
        o = json.loads(sess.get("saved_json") or "{}").get("order")
    except Exception:
        o = None
    if not o or not o.get("items"):
        _anu_clear_buffer()
        _send_text(_staff(), "⚠️ That order expired — please forward it again.")
        return
    # Clear BEFORE creating so a second Confirm tap sees no staged order.
    _anu_clear_buffer()
    _create_staged(o)


def _create_staged(o: dict, ask_payment: bool = True) -> str:
    """Save a confirmed staged order. Returns its code, or "" (sender told).

    Anu forwards the teacher's orders, which print without waiting for payment.
    The shop forwards ordinary customers, who pay first.
    """
    code = _new_order_code()
    args = (o["name"], o["phone"], o.get("address") or "", o["items"])
    saved = (_create_shop_order(code, *args, ask_payment=ask_payment) if _is_shop()
             else _create_divya_confirmed(code, *args))
    return code if saved else ""


def _create_shop_order(code, name, phone, address, items, ask_payment: bool = True) -> bool:
    """An order the shop took itself: same terms as one typed into admin, unpaid."""
    totals = bc.compute_totals(items)
    row = _dbc.create_walk_in_order(
        code, name, "91" + re.sub(r"\D", "", phone)[-10:], address, items,
        totals["books_total"], totals["courier"],
        totals["books_total"] + totals["courier"],
        payment_mode="upi", status="awaiting_payment",
        commission=bc.commission_for(items),
        pradeep_commission=bc.pradeep_commission_for(items),
        payment_collected_by="pending",
    )
    if not row:
        _send_text(_staff(), "⚠️ Something went wrong saving the order — please try again.")
        return False
    msg = f"✅ *Order saved:* {code}\n{name} · ₹{_order_totals(row)['grand_total']:.0f}"
    if ask_payment:
        _send_buttons(_staff(), msg + "\n\nWaiting for payment. If they have paid, forward "
                                      "the payment message or screenshot here.",
                      [(f"aqr_{code}", "📲 Send them the QR")])
    else:
        _send_text(_staff(), msg)
    return True


def _discard_staged() -> None:
    _anu_clear_buffer()
    _send_text(_staff(), "❌ Discarded. Forward the order again when ready.")


def _handle_payment_verdict(action: str, code: str) -> None:
    """Apply Anu's Confirm/Reject on a customer payment screenshot."""
    if action == "vconf":
        res = confirm_book_order(code)
        if res.get("ok"):
            _send_text(_staff(), f"✅ Confirmed *{code}* — customer notified. Thanks Anu! 🙏")
        elif res.get("error") == "status_not_persisted":
            _send_text(_staff(), f"⚠️ Couldn't save the confirmation for *{code}* — "
                                       "it is still NOT confirmed. Please tap Confirm again.")
        else:
            _send_text(_staff(), f"⚠️ Couldn't find order *{code}*.")
        return
    order = _dbc.get_book_order(code)
    if not order:
        _send_text(_staff(), f"⚠️ Couldn't find order *{code}*.")
        return
    _dbc.update_book_order(code, status="awaiting_payment")
    cust = order.get("phone")
    if cust:
        _dbc.save_session(DB, cust, step="book_pay", needs_human=False)
        _send_text(cust, f"⚠️ We couldn't verify your payment for *{code}*. "
                         "Please *resend a clear screenshot* of the payment, "
                         "or contact us if you've already paid. 🙏\n" + CONTACT_LINE)
    _send_text(_staff(), f"❌ Rejected *{code}* — customer asked to resend.")


BOOK_FEEDBACK_TEMPLATE = os.environ.get("BOOK_FEEDBACK_TEMPLATE", "book_feedback_request")


def _request_book_feedback(order: dict) -> bool:
    """Ask the customer to review the book — via the Meta-approved template (the
    only way to reach them after delivery, when their 24h window is closed).

    Sent only when BOOK_FEEDBACK_TEMPLATE is set (template approved in Meta).
    On success, arm reply capture by parking the session at step 'book_feedback'.
    Returns True only if the request was actually sent.
    """
    phone = order.get("phone")
    if not BOOK_FEEDBACK_TEMPLATE or not phone:
        return False
    try:
        import whatsapp_notify as _wn
        sender = getattr(_wn, "_send_meta_template", None)
        if sender is None:
            return False
        ok = sender(phone, BOOK_FEEDBACK_TEMPLATE, [order.get("name") or "Customer"], "ml")
    except Exception as exc:
        logger.error("book feedback template send failed for %s: %s",
                     order.get("order_code"), exc)
        return False
    if ok:
        try:
            _dbc.save_session(DB, phone, step="book_feedback", needs_human=False)
        except Exception:
            pass
    return bool(ok)


def _handle_dtdc_delivered(t: str) -> bool:
    """Anu forwards a DTDC 'delivered' SMS → mark the matching order delivered and
    request a book review. Returns True when the message IS a DTDC delivery note
    (so it is consumed here, never falling through to the LLM order parser).

    Format: 'R5001087357 is delivered on 20/6/2026 to NAME Share feedback ...'.
    """
    m = re.search(r"\b(R\d{6,})\b", t or "")
    if not m or "deliver" not in (t or "").lower():
        return False
    ref = m.group(1)
    order = _dbc.find_dispatched_by_tracking(ref)
    if not order:
        _send_text(_staff(),
                   f"⚠️ DTDC {ref}: no dispatched order found with that tracking number. "
                   "If it's ours, mark it delivered manually.")
        return True
    code = order["order_code"]
    _dbc.mark_book_delivered(code)
    requested = False
    try:
        requested = _request_book_feedback(order)
    except Exception as exc:
        logger.error("feedback request failed for %s: %s", code, exc)
    tail = (" Review request sent to the customer."
            if requested else
            " (Customer review request pending — feedback template not live yet.)")
    _send_text(_staff(), f"✅ {code} marked *delivered* ({ref}).{tail}")
    return True


def _handle_feedback_reply(phone: str, text: str) -> list[str]:
    """A delivered customer replied to the review request: parse a 1-5 rating +
    optional comment, save it, forward to Anu, thank them. Their reply reopened
    the 24h window, so the thank-you sends fine."""
    t = (text or "").strip()
    order = _dbc.latest_delivered_order(phone) or {}
    code = order.get("order_code")
    m = re.match(r"^\s*([1-5])\b[\s.\-:)]*(.*)$", t, re.S)
    rating = int(m.group(1)) if m else None
    comment = ((m.group(2).strip() if m else t) or None)
    if code:
        _dbc.save_book_feedback(code, phone, rating=rating, comment=comment)
        stars = ("⭐" * rating) if rating else "—"
        _send_text(
            _staff(),
            f"📣 *Book feedback* — {order.get('name') or phone} ({code})\n"
            f"Rating: {rating if rating else '—'}/5 {stars}\n"
            f"Comment: {comment or '—'}")
    _dbc.save_session(DB, phone, step="post_order", needs_human=False)
    return ["നിങ്ങളുടെ വിലയേറിയ അഭിപ്രായത്തിന് നന്ദി! 📚✨"]


def handle_verifier_reply(sender: str, text: str) -> bool:
    """Route a message from Anu (payment verifier + Divya order forwarder).

    Precedence: payment Confirm/Reject, staged-order Confirm/Cancel, order Cancel,
    the rigid ORDER template, then a free-form teacher forward (auto-combined +
    LLM-parsed). Every message from Anu's number is consumed here (returns True)
    so it never falls into the customer flow.
    """
    who = re.sub(r"\D", "", sender or "")
    t = (text or "").strip()
    if who == SHOP_PHONE:
        with _acting_as(who):
            return _handle_shop_reply(t)
    if who != re.sub(r"\D", "", VERIFIER_PHONE):
        return False

    import payment_capture
    if payment_capture.handle_button(VERIFIER_PHONE, t):
        return True

    # 0. Per-screenshot part-payment validation (Full / Part / Not-received).
    pm = re.match(r"^(pf|pp|pr)_(\d+)$", t)
    if pm:
        _handle_payment_action(pm.group(1), int(pm.group(2)))
        return True
    pend = _anu_get_pending_payment()
    if pend:
        am = re.match(r"^\s*(?:₹|rs\.?\s*)?(\d+(?:\.\d+)?)\s*$", t, re.I)
        if am:
            payid = pend.get("pending_payment_id")
            pay = _dbc.get_book_payment(payid)
            _anu_clear_buffer()
            if not pay or pay.get("status") != "pending":
                _send_text(VERIFIER_PHONE, "That screenshot was already handled.")
                return True
            _dbc.verify_book_payment(payid, float(am.group(1)))
            _after_payment_change(pay["order_code"])
            return True
        _send_text(VERIFIER_PHONE,
                   "Please reply just the amount (e.g. 500), or tap a button on the screenshot.")
        return True

    # 1. Payment verification (buttons or "confirm/reject XTR-...").
    action = code = None
    m = re.match(r"^(vconf|vrej)_(\S+)$", t)
    if m:
        action, code = m.group(1), m.group(2)
    else:
        m = re.match(r"(?i)^(confirm|approve|reject|deny)\s+(XTR-\S+)", t)
        if m:
            action = "vconf" if m.group(1).lower() in ("confirm", "approve") else "vrej"
            code = m.group(2).upper()
    if action and code:
        _handle_payment_verdict(action, code)
        return True

    # 2. Confirm / Cancel a STAGED order (the auto-combine confirmation gate).
    if t == "aok":
        _confirm_staged()
        return True
    if t == "axx":
        _discard_staged()
        return True

    # 3. Cancel an already-created Divya order.
    cm = re.match(r"^acanc_(\S+)$", t) or re.match(r"(?i)^cancel\s+(XTR-\S+)", t)
    if cm:
        _cancel_divya_order(cm.group(1).upper())
        return True

    # 3.5 DTDC delivery confirmation forwarded by Anu → mark delivered + ask review.
    if _handle_dtdc_delivered(t):
        return True

    # 4. Rigid ORDER template (backward-compatible).
    parsed = bc.parse_anu_order(t)
    if parsed is not None:
        _handle_anu_order(parsed)
        return True

    # 4.5 A forwarded payment message (bank alert, UPI text).
    if payment_capture.handle_forward(VERIFIER_PHONE, "anu", text=t):
        return True

    # 5. Free-form teacher forward → auto-combine + confirm before save.
    _handle_anu_freeform(t)
    return True


def _handle_shop_reply(t: str) -> bool:
    """Texts from the shop's own number. Unlike Anu's, most of them are ordinary
    chat, so only buttons, payment messages and answers we asked for are taken."""
    import payment_capture
    if payment_capture.handle_button(SHOP_PHONE, t):
        return True
    m = re.match(r"^(pf|pp|pr)_(\d+)$", t)
    if m:
        _handle_payment_action(m.group(1), int(m.group(2)))
        return True
    m = re.match(r"^aqr_(XTR-\S+)$", t)
    if m:
        order = _dbc.get_book_order(m.group(1)) or {}
        if order.get("status") not in ("awaiting_payment", "partially_paid"):
            _send_text(SHOP_PHONE, "That order is not waiting for payment.")
            return True
        sent = _send_qr(order["phone"], order)
        _send_text(SHOP_PHONE, "✅ QR sent." if sent else
                   "⚠️ The QR could not be sent. The customer may not have messaged this "
                   "number in the last 24 hours. Please send them the QR yourself.")
        return True
    if t == "aok":
        _confirm_staged()
        return True
    if t == "axx":
        _discard_staged()
        return True
    if t.startswith("abook_"):
        _handle_anu_freeform(t)
        return True
    pend = _anu_get_pending_payment()
    am = re.match(r"^\s*(?:₹|rs\.?\s*)?(\d{1,6}(?:\.\d+)?)\s*$", t, re.I) if pend else None
    if am:
        _anu_clear_buffer()
        res = verify_payment_from_admin(pend["pending_payment_id"], "part", float(am.group(1)))
        if not res.get("ok"):
            _send_text(SHOP_PHONE, f"⚠️ {res.get('error')}")
        return True
    if payment_capture.handle_forward(SHOP_PHONE, "shop", text=t):
        return True
    sess = _anu_session()
    if sess.get("step") == "anu_intake":
        if _anu_buffer(sess):
            _handle_anu_freeform(t)
            return True
        _anu_clear_buffer()                 # gone stale: back to ordinary chat
    return False


def handle_staff_image(sender: str, content: bytes, mime: str, caption: str = "") -> bool:
    """A picture from Anu or the shop. False = not an order or payment: print it."""
    import payment_capture
    who = re.sub(r"\D", "", sender or "")
    with _acting_as(who):
        return payment_capture.handle_forward(
            who, "shop" if who == SHOP_PHONE else "anu",
            content=content, mime=mime, caption=caption)


def is_staff_forwarder(phone: str) -> bool:
    return re.sub(r"\D", "", phone or "") in (re.sub(r"\D", "", VERIFIER_PHONE), SHOP_PHONE)


def confirm_book_order(order_code: str) -> dict:
    order = _dbc.get_book_order(order_code)
    if not order:
        return {"ok": False, "error": "Order not found"}
    if order.get("status") == "confirmed":
        return {"ok": True, "already_confirmed": True, "order": order}
    # Already gone out — a teacher's order ships before it is paid, so a late
    # payment lands here on a dispatched or delivered parcel. Recording it must
    # not reset the status to 'confirmed': that would put a parcel already with
    # the courier back on the board as work still to do.
    if order.get("status") in ("dispatched", "delivered"):
        return {"ok": True, "already_confirmed": True, "already_shipped": True,
                "order": order}
    # A web order is not confirmed until the whole amount is in.
    if order.get("source") == "website" and (
            _dbc.book_amount_paid(order_code) < _order_totals(order)["grand_total"]):
        return {"ok": False, "error": "balance_due", "order": order}

    from datetime import datetime, timezone
    items = order.get("items") or {}
    confirm_fields = {
        "status":              "confirmed",
        "commission":          bc.commission_for(items),
        "pradeep_commission":  bc.pradeep_commission_for(items),
        "confirmed_at":        datetime.now(timezone.utc).isoformat(),
    }
    # Confirming a teacher's order IS the shop saying the money is in, so record
    # that it collected. Otherwise the order reads 'confirmed' (= paid) while the
    # settlement statement, which goes by who collected, still counts the whole
    # amount against Divya's commission — the order and her statement would
    # disagree about the same money.
    if (order.get("source") == "divya"
            and (order.get("payment_collected_by") or "") == "pending"):
        confirm_fields["payment_collected_by"] = "oxygen"
    # Hard rule: Divya's own order is courier-free + commission-free.
    if bc.is_divya_phone(order.get("phone")):
        confirm_fields.update(commission=0.0, pradeep_commission=0.0,
                              via_divya=False, courier=0.0,
                              grand_total=order.get("books_total") or 0.0)
    ok = _dbc.update_book_order(order_code, **confirm_fields)

    # Verify the status actually persisted BEFORE telling the customer it is
    # confirmed. A swallowed/transient DB write failure must NOT produce a false
    # "Order confirmed!" message while the row stays unpaid (the bug where a
    # manual accept "succeeded" but the order still read awaiting_payment).
    fresh = _dbc.get_book_order(order_code) or {}
    if not ok or fresh.get("status") != "confirmed":
        logger.error("confirm_book_order: status did not persist for %s "
                     "(ok=%s, status=%s)", order_code, ok, fresh.get("status"))
        return {"ok": False, "error": "status_not_persisted", "order": fresh or order}

    phone = order["phone"]
    # Move the customer into the post-order state: their next message triggers
    # the "anything else?" follow-up (instead of leaving them with no session).
    try:
        _dbc.save_session(DB, phone, step="post_order", needs_human=False)
    except Exception:
        pass

    totals = _order_totals(fresh)
    _send_text(
        phone,
        f"🎉 *Order confirmed!*\n\n"
        f"Order: *{order_code}*\n"
        f"Amount: ₹{totals['grand_total']:.0f}\n\n"
        "Your books will be couriered to the address you shared. "
        "Thank you for ordering from Printosky! 📚",
    )
    return {"ok": True, "order": fresh}

# ════════════════════════════════════════════════════════════════════════════════
# MA SOCIOLOGY FLOW (SNGU Sem 1)
# Mirrors the main book flow but uses the SOC_BOOKS catalog with no commission.
# Steps: soc_select → soc_qty → soc_address → soc_delivery → soc_summary → soc_pay
# ════════════════════════════════════════════════════════════════════════════════

_SOC_TRIGGER_WORDS = {
    "sociology", "sociological", "sngu", "soc",
    "m21so001dc", "m21so002dc", "m21so003dc", "m21so004dc", "m21so001ac",
}
_SOC_TRIGGER_PHRASES = [
    "ma sociology", "ma socio", "sociology book", "sociology books",
    "sngu book", "sngu books", "ma book", "semester 1", "sem 1",
    "social research", "sociological theory", "indian sociology",
    "economy polity", "project planning",
]
_SOC_STEPS = {
    "soc_select", "soc_qty", "soc_address", "soc_delivery",
    "soc_summary", "soc_pay", "post_soc_order",
}


def is_soc_trigger(text: str) -> bool:
    """True when the message should start the MA Sociology order flow."""
    if not text:
        return False
    t = text.strip().lower()
    words = set(re.split(r"[^\w]+", t))
    if words & _SOC_TRIGGER_WORDS:
        return True
    return any(phrase in t for phrase in _SOC_TRIGGER_PHRASES)


def _soc_send_catalog(phone: str) -> None:
    rows = []
    for i, k in enumerate(bc.SOC_BOOK_KEYS, 1):
        b = bc.SOC_BOOKS[k]
        rows.append((f"soc_{i}", f"{i}. {b['label']}", f"₹{b['price']} · {b['code']}"))
    body = (
        "📚 *MA Sociology — SNGU Sem 1*\n"
        "5 books available at ₹300 each.\n\n"
        "Reply the number(s) of the books you want\n"
        "(e.g. *1*, *1,3*, or *all* for all five).\n\n"
        "1. Foundations of Sociological Theory\n"
        "2. Fundamentals of Social Research\n"
        "3. Indian Sociology\n"
        "4. Economy, Polity and Society\n"
        "5. Project Planning and Management"
    )
    _send_text(phone, body)
    _dbc.save_session(DB, phone, step="soc_select", needs_human=False)


def _soc_cart(phone: str) -> dict:
    """Load the current sociology cart from session extra, or {}."""
    sess = _dbc.get_session(DB, phone) or {}
    try:
        import json
        return json.loads(sess.get("saved_json") or "{}").get("soc_cart") or {}
    except Exception:
        return {}


def _soc_save(phone: str, cart: dict, selected: list[str],
              cursor: int, **fields) -> None:
    import json
    sess = _dbc.get_session(DB, phone) or {}
    try:
        payload = json.loads(sess.get("saved_json") or "{}")
    except Exception:
        payload = {}
    payload["soc_cart"] = cart
    payload["soc_selected"] = selected
    payload["soc_cursor"] = cursor
    payload.update(fields)
    _dbc.save_session(DB, phone, saved_json=json.dumps(payload, ensure_ascii=False))


def _soc_data(phone: str) -> dict:
    import json
    sess = _dbc.get_session(DB, phone) or {}
    try:
        return json.loads(sess.get("saved_json") or "{}")
    except Exception:
        return {}


def _soc_summary_text(phone: str, data: dict) -> str:
    cart = data.get("soc_cart") or {}
    totals = bc.compute_soc_totals(cart)
    lines = bc.soc_line_items(cart)
    delivery = data.get("soc_delivery", "courier")
    courier = 0.0 if delivery == "xtraa_office" else totals["courier"]
    grand = totals["books_total"] + courier
    items_text = "\n".join(
        f"  {l['label']}: {l['qty']} × ₹{l['unit_price']:.0f} = ₹{l['line_total']:.0f}"
        for l in lines
    )
    deliv_label = "Office pickup" if delivery == "xtraa_office" else f"Courier ₹{courier:.0f}"
    return (
        f"📋 *Order Summary — MA Sociology*\n\n"
        f"{items_text}\n\n"
        f"Books: ₹{totals['books_total']:.0f}\n"
        f"Delivery: {deliv_label}\n"
        f"*Total: ₹{grand:.0f}*\n\n"
        f"Address: {data.get('soc_address') or '—'}"
    )


def maybe_handle_soc(phone: str, text: str, name: str | None = None) -> list[str] | None:
    """Handle MA Sociology order flow. Returns [] (already sent), a list of
    reply strings, or None (not our message to handle)."""
    sess = _dbc.get_session(DB, phone) or {}
    step = sess.get("step") or ""
    t = (text or "").strip()

    # Route into flow if triggered or already in soc steps
    if step not in _SOC_STEPS and not is_soc_trigger(t):
        return None

    # Sociology has its own flow and never passes through _start, so it needs
    # its own gate. A fresh enquiry during a pause is turned away; someone
    # already mid-flow is left to finish.
    if books_paused() and step not in _SOC_STEPS:
        return [BOOKS_PAUSED_REPLY]

    # Fresh trigger — show catalog
    if step not in _SOC_STEPS or is_soc_trigger(t):
        _soc_send_catalog(phone)
        return []

    # ── soc_select: parse which books they want ────────────────────────────
    if step == "soc_select":
        # handle list-row tap: soc_1 ... soc_5
        m = re.match(r"^soc_(\d)$", t)
        if m:
            t = m.group(1)
        selected = bc.parse_soc_selection(t)
        if not selected:
            return ["Please reply with numbers like *1*, *1,3* or *all* to pick your books."]
        _soc_save(phone, {}, selected, 0)
        # ask qty for first selected book
        first = selected[0]
        label = bc.SOC_BOOKS[first]["label"]
        _dbc.save_session(DB, phone, step="soc_qty", needs_human=False)
        _send_buttons(phone,
                      f"How many copies of *{label}*?",
                      [("sqty_1", "1"), ("sqty_2", "2"), ("sqty_3", "3")])
        return []

    # ── soc_qty: collect quantity for each selected book one at a time ─────
    if step == "soc_qty":
        data = _soc_data(phone)
        selected = data.get("soc_selected") or []
        cursor = int(data.get("soc_cursor") or 0)
        cart = data.get("soc_cart") or {}
        if not selected:
            _soc_send_catalog(phone)
            return []
        # parse qty
        raw = re.sub(r"^sqty_", "", t)
        qty = bc.parse_qty(raw)
        if qty is None:
            label = bc.SOC_BOOKS[selected[cursor]]["label"]
            return [f"Please reply with a number (1, 2, 3 …) for *{label}*."]
        cart[selected[cursor]] = qty
        cursor += 1
        if cursor < len(selected):
            # next book
            label = bc.SOC_BOOKS[selected[cursor]]["label"]
            _soc_save(phone, cart, selected, cursor)
            _send_buttons(phone,
                          f"How many copies of *{label}*?",
                          [("sqty_1", "1"), ("sqty_2", "2"), ("sqty_3", "3")])
            return []
        # all qtys collected — ask address
        _soc_save(phone, cart, selected, cursor)
        _dbc.save_session(DB, phone, step="soc_address", needs_human=False)
        return ["Please share your *full delivery address* (with PIN code):"]

    # ── soc_address: collect delivery address ─────────────────────────────
    if step == "soc_address":
        if len(t) < 10:
            return ["Please share your full address including PIN code."]
        data = _soc_data(phone)
        _soc_save(phone, data.get("soc_cart") or {},
                  data.get("soc_selected") or [], int(data.get("soc_cursor") or 0),
                  soc_address=t)
        _dbc.save_session(DB, phone, step="soc_delivery", needs_human=False)
        _send_buttons(phone,
                      "How would you like to receive the books?",
                      [("sdel_courier", "📦 Courier"), ("sdel_office", "🏫 Office pickup")])
        return []

    # ── soc_delivery: courier or office ───────────────────────────────────
    if step == "soc_delivery":
        if "office" in t or t == "sdel_office":
            delivery = "xtraa_office"
        else:
            delivery = "courier"
        data = _soc_data(phone)
        _soc_save(phone, data.get("soc_cart") or {},
                  data.get("soc_selected") or [], int(data.get("soc_cursor") or 0),
                  soc_address=data.get("soc_address"), soc_delivery=delivery)
        _dbc.save_session(DB, phone, step="soc_summary", needs_human=False)
        data["soc_delivery"] = delivery
        summary = _soc_summary_text(phone, data)
        _send_buttons(phone, summary,
                      [("sconf", "✅ Confirm"), ("scanc", "❌ Cancel")])
        return []

    # ── soc_summary: confirm or cancel ────────────────────────────────────
    if step == "soc_summary":
        if t in {"scanc", "cancel"} | _NEGATE:
            _dbc.save_session(DB, phone, step=None, needs_human=False)
            return ["Order cancelled. Reply *sociology* anytime to start again. 🙏"]
        if t not in {"sconf"} | _AFFIRM:
            data = _soc_data(phone)
            summary = _soc_summary_text(phone, data)
            _send_buttons(phone, summary,
                          [("sconf", "✅ Confirm"), ("scanc", "❌ Cancel")])
            return []
        # Confirmed — create order in DB
        data = _soc_data(phone)
        cart = data.get("soc_cart") or {}
        delivery = data.get("soc_delivery", "courier")
        totals = bc.compute_soc_totals(cart)
        courier = 0.0 if delivery == "xtraa_office" else totals["courier"]
        grand = totals["books_total"] + courier
        code = _new_order_code()
        try:
            _dbc.create_book_order(
                order_code=code,
                name=name or phone,
                phone=phone,
                address=data.get("soc_address") or "",
                items=cart,
                status="awaiting_payment",
                books_total=totals["books_total"],
                courier=courier,
                grand_total=grand,
                commission=0.0,
                delivery_method=delivery,
                source="whatsapp",
            )
        except Exception as exc:
            logger.error("create soc order failed for %s: %s", phone, exc)
            return ["Sorry, there was an error saving your order. Please try again. 🙏"]
        _dbc.save_session(DB, phone, step="soc_pay", needs_human=False)
        # Send payment QR
        try:
            import whatsapp_notify as _wn
            _wn._send_meta_media(phone, _QR_PATH, "image",
                                 caption=(
                                     f"📚 *MA Sociology Books — ₹{grand:.0f}*\n\n"
                                     f"Order *{code}*\n"
                                     "Please pay to *Oxygen Students Paradise* and send a *screenshot*."
                                 ))
        except Exception:
            _send_text(phone,
                       f"📚 *MA Sociology Books — ₹{grand:.0f}*\n\n"
                       f"Order: *{code}*\n"
                       "Please pay and send a *screenshot* of the payment. 🙏")
        return []

    # ── soc_pay: waiting for payment screenshot ────────────────────────────
    if step == "soc_pay":
        return ["Thanks! Please send a *screenshot* of your payment to confirm. 🙏"]

    return None
