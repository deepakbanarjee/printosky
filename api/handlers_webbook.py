"""The public web order flow for Aksharathelicham. No staff auth: anyone can submit.

Two steps, on purpose:

  1. POST /order/book          — details only. Saves the order as 'awaiting_payment'
                                 and hands back the code. The customer is a real,
                                 active order BEFORE any money is asked for, so a
                                 payer who stumbles later is never invisible.
  2. POST /order/book/payment  — the UPI reference for that code. Moves it to
                                 'payment_review' and alerts staff to check it.

Nothing here marks money as received. Prices are computed here, never taken from
the request. Every refusal is logged with the field that caused it, and a run of
refusals raises an ops alert — a customer bouncing off the form is a failure, and
this project does not do silent ones.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone

import book_catalog as bc
import db_cloud
from ops_watchdog import report

logger = logging.getLogger("printosky.webbook")

ITEM = "aksharathelicham"
MAX_COPIES = 20

# Where a new web order is announced. Deliberately NOT book_bot's
# VERIFIER_PHONE: that constant is also the authorisation gate in
# handle_verifier_reply(), so repointing it would hand Anu's Confirm/Reject,
# cancel-order and mark-delivered powers to whoever it names and strip them
# from her. This is an announcement only, and 919495706405 cannot be used —
# it is the WABA sender and cannot be sent a message from itself.
BOOK_ALERT_PHONE = os.environ.get("BOOK_ALERT_PHONE", "919446903907")
_WINDOW_SEC, _MAX_PER_WINDOW = 900, 5
_hits: dict[str, list[float]] = {}
_IST = timezone(timedelta(hours=5, minutes=30))

# A refusal means someone who wanted to order did not get one. Watch the recent
# mix: if they outnumber the orders that got through, staff are told.
_REJECT_WINDOW_SEC = 1800
_REJECT_MIN_RUN = 3
_recent: list[tuple[float, str]] = []   # (when, "ok" | field that was refused)


def _rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _hits.get(ip, []) if now - t < _WINDOW_SEC]
    _hits[ip] = recent + [now]
    return len(recent) >= _MAX_PER_WINDOW


def _trim(now: float) -> None:
    _recent[:] = [e for e in _recent if now - e[0] < _REJECT_WINDOW_SEC]


def note_outcome(field: str) -> None:
    """Record a form outcome ("ok" or the field refused) and alert on a bad run.

    The check is healthy whenever the last half hour holds more orders than
    refusals; it fails when refusals take over, which is what it looks like from
    here when a real customer cannot get through the form.
    """
    now = time.time()
    _recent.append((now, field))
    _trim(now)
    bad = [e for e in _recent if e[1] != "ok"]
    good = len(_recent) - len(bad)
    if len(bad) < _REJECT_MIN_RUN or len(bad) <= good:
        report("webbook.form", True, "the book form is taking orders")
        return
    fields = ", ".join(sorted({e[1] for e in bad}))
    report("webbook.form", False,
           f"{len(bad)} of {len(_recent)} book-form submissions refused in the last "
           f"{_REJECT_WINDOW_SEC // 60} min (on: {fields}) — customers may be stuck. "
           f"Try the form at printosky.com/books.")


def _refuse(h, status: int, message: str, field: str, code: str = "") -> None:
    """One exit for every refusal, so none of them can leave without a trace."""
    from api.index import _json_response
    logger.warning("web book order refused on %s: %s%s", field, message,
                   f" (order {code})" if code else "")
    note_outcome(field)
    _json_response(h, status, {"error": message})


def clean_payment_ref(raw: str) -> str:
    """Canonical form of whatever the customer pasted, or "" if it can't be one.

    UPI apps hand out references in every shape people then copy by hand: a bare
    12-digit UTR, hyphen- or space-grouped digits, a mixed-case alphanumeric like
    T2401151230456789012, or the whole label ("UPI Ref No. 412345678901").
    One token is the reference; several means grouping or a label, so the digits
    are rejoined and any words dropped. Rejecting a real payer costs far more
    than accepting a reference staff then verify by eye.
    """
    tokens = [t for t in re.split(r"[^A-Za-z0-9]+", str(raw or "")) if t]
    if not tokens:
        return ""
    if len(tokens) == 1:
        ref = tokens[0]
    else:
        digits = "".join(t for t in tokens if t.isdigit())
        ref = digits if 9 <= len(digits) <= 40 else max(tokens, key=len)
    return ref.upper() if 6 <= len(ref) <= 40 else ""


def validate(data: dict) -> tuple[dict, str, str]:
    """Return (clean fields, "", "") or ({}, message for the customer, field)."""
    name = str(data.get("name") or "").strip()[:80]
    phone = re.sub(r"\D", "", str(data.get("phone") or ""))
    if len(phone) == 12 and phone.startswith("91"):
        phone = phone[2:]
    address = str(data.get("address") or "").strip()[:400]
    pincode = str(data.get("pincode") or "").strip()
    try:
        copies = int(data.get("copies"))
    except (TypeError, ValueError):
        copies = 0
    if len(name) < 2:
        return {}, "Please enter your name.", "name"
    if len(phone) != 10:
        return {}, "Please enter a 10-digit phone number.", "phone"
    if len(address) < 10:
        return {}, "Please enter your full delivery address.", "address"
    if not re.fullmatch(r"[1-9]\d{5}", pincode):
        return {}, "Please enter a 6-digit PIN code.", "pincode"
    if not 1 <= copies <= MAX_COPIES:
        return {}, f"Copies must be between 1 and {MAX_COPIES}.", "copies"
    return {"name": name, "phone": phone,
            "address": f"{address}, PIN {pincode}", "copies": copies}, "", ""


def _alert_staff(code: str, order: dict, due: float, ref: str) -> None:
    try:
        from whatsapp_notify import send_ops_alert
        sent = send_ops_alert(
            BOOK_ALERT_PHONE,
            f"New book order {code}: {order.get('name')}, {order.get('copies')} copy, "
            f"Rs {due:.0f} due, "
            # A screenshot has no reference to quote, so say what arrived
            # instead of printing "UPI ref screenshot".
            + (f"payment screenshot attached. Check it in admin."
               if ref == "screenshot" else f"UPI ref {ref}. Check the payment in admin."),
            datetime.now(_IST).strftime("%d %b, %I:%M %p IST"))
        if not sent:
            report("webbook.staff_alert", False,
                   f"could not tell staff about book payment {code} (ref {ref}) — "
                   f"check it in admin by hand")
            return
        report("webbook.staff_alert", True, "staff alerts are going out")
    except Exception as exc:
        report("webbook.staff_alert", False,
               f"book payment alert for {code} failed: {type(exc).__name__}: {exc}")


def _due(order: dict) -> float:
    """What is still owed on an order. A pre-booking may have paid part of it."""
    return max(0.0, float(order.get("grand_total") or 0)
               - float(order.get("amount_paid") or 0))


def _body(h, body: bytes):
    """Parsed JSON object, or None once the refusal has been sent."""
    from api.index import _json_response
    try:
        data = json.loads(body or b"{}")
        assert isinstance(data, dict)
    except (ValueError, AssertionError):
        _json_response(h, 400, {"error": "Invalid request."})
        return None
    if data.get("website"):  # honeypot field, hidden from people
        logger.info("web book order: honeypot hit, dropped")
        _json_response(h, 400, {"error": "Invalid request."})
        return None
    return data


# Screenshots are downscaled in the browser before upload, so anything
# arriving near this ceiling is a client that did not run that code. Vercel
# caps a function request body around 4.5 MB; staying well under it means a
# customer sees a clear refusal instead of a platform-level failure.
_MAX_PROOF_BYTES = 3 * 1024 * 1024
_PROOF_MIME = {"image/jpeg": "image/jpeg", "image/jpg": "image/jpeg",
               "image/png": "image/png", "image/webp": "image/webp"}


def _pay_block(code: str, amount: float) -> dict:
    """The UPI intent and QR for one order, or {} if they cannot be built.

    Returns {} rather than raising: the order is already saved by the time this
    is called, and losing the order over a QR would be a far worse trade than
    falling back to the printed QR on the page. It alerts either way, because
    a customer on that fallback types the amount themselves and pays against a
    code that carries no order reference — which is what this replaced.
    """
    try:
        import upi_intent
        links = upi_intent.payment_links(code, amount)
        report("webbook.upi", True, "per-order payment intents are being built")
        return {"pay_link": links["intent"], "pay_qr": links["qr_data_uri"],
                "pay_vpa": links["vpa"]}
    except Exception as exc:
        report("webbook.upi", False,
               f"could not build the payment intent for {code} (\u20b9{amount:.0f}): "
               f"{exc}. The website is falling back to the static QR, so this "
               f"customer types the amount themselves and the payment arrives "
               f"with no order reference on it.")
        return {}


def _handle_web_book_proof(h, body: bytes) -> None:
    """A payment screenshot for an order that already exists.

    The alternative to typing a UPI reference. Plenty of customers cannot find
    the reference in their payment app but can screenshot the confirmation, and
    before this they simply abandoned the page with the money already sent.
    """
    import base64
    from api.index import _json_response
    data = _body(h, body)
    if data is None:
        return
    ip = (h.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if _rate_limited(ip):
        _refuse(h, 429, "Too many attempts from here. Please try again later.", "rate_limit")
        return
    code = str(data.get("order_code") or "").strip().upper()
    if not re.fullmatch(r"XTR-\d{8}-[0-9A-F]{8}", code):
        _refuse(h, 400, "We could not find that order. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).", "order_code")
        return
    mime = _PROOF_MIME.get(str(data.get("mime_type") or "").strip().lower())
    if not mime:
        _refuse(h, 400, "Please send the screenshot as a JPG or PNG image.",
                "proof_type", code)
        return
    raw = str(data.get("image_b64") or "")
    # Strip a data: prefix if the browser sent the whole URI.
    if "," in raw[:64] and raw.lstrip().startswith("data:"):
        raw = raw.split(",", 1)[1]
    try:
        content = base64.b64decode(raw, validate=True)
    except Exception:
        _refuse(h, 400, "We could not read that image. Please try again.", "proof", code)
        return
    if not content:
        _refuse(h, 400, "Please choose a screenshot to send.", "proof", code)
        return
    if len(content) > _MAX_PROOF_BYTES:
        _refuse(h, 413, "That image is too large. Please send a smaller screenshot.",
                "proof_size", code)
        return

    order = db_cloud.get_book_order(code) or {}
    if not order or order.get("source") != "website":
        _refuse(h, 404, "We could not find that order. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).",
                "order_code", code)
        return

    url = db_cloud.upload_book_payment_proof(code, content, mime)
    if not url:
        # The money may well be sent. Losing the screenshot silently would
        # leave the customer waiting on a confirmation nobody can make.
        report("webbook.proof", False,
               f"the payment screenshot for {code} could not be stored. The "
               f"customer believes we have it. Ask them to send it on WhatsApp.")
        _refuse(h, 500, "We could not save your screenshot. Please send it on "
                        "WhatsApp to 94469 03907.", "proof_save", code)
        return
    report("webbook.proof", True, "payment screenshots are being stored")
    # One ledger row per screenshot, so an earlier proof is never overwritten.
    payment = db_cloud.add_book_payment(code, url)
    db_cloud.update_book_order(code, status="payment_review",
                               payment_collected_by="pending",
                               payment_proof_url=url)
    note_outcome("ok")
    copies = int((order.get("items") or {}).get(ITEM) or 0)
    _alert_staff(code, {"name": order.get("name"), "copies": copies},
                 _due(order), "screenshot")
    _json_response(h, 200, {"ok": True, "order_code": code})
    # Answered first: reading the picture takes seconds the customer need not wait.
    import payment_capture
    payment_capture.capture_for_order(order, payment, "website",
                                      content=content, mime=mime, url=url)


def _handle_web_book_order(h, body: bytes) -> None:
    """Step 1 — the customer's details. No money asked for yet."""
    from api.index import _json_response
    data = _body(h, body)
    if data is None:
        return
    order, problem, field = validate(data)
    if problem:
        _refuse(h, 400, problem, field)
        return
    ip = (h.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if _rate_limited(ip):
        _refuse(h, 429, "Too many orders from here. Please try again later.", "rate_limit")
        return

    items = {ITEM: order["copies"]}
    terms = bc.divya_order_terms(order["phone"], items)
    code = f"XTR-{datetime.now(_IST):%Y%m%d}-{os.urandom(4).hex().upper()}"
    saved = bool(db_cloud.create_book_order(code, "91" + order["phone"], order["name"],
                                            source="website"))
    saved = saved and db_cloud.update_book_order(
        code, items=items, address=order["address"], contact_phone=order["phone"],
        status="awaiting_payment", payment_collected_by="pending",
        delivery_method="courier", **terms)
    if not saved:
        report("webbook.save", False,
               f"a book order from {order['name']} ({order['phone']}) could not be "
               f"saved — they are on the website with no order. Call them.")
        _refuse(h, 500, "We could not save your order. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).", "save", code)
        return
    report("webbook.save", True, "book orders are saving")
    note_outcome("ok")
    logger.info("web book order %s opened for %s copies, awaiting payment",
                code, order["copies"])
    amount = terms["grand_total"]
    # "booking" is what a page opened before the pre-sale ended still reads.
    _json_response(h, 200, {"ok": True, "order_code": code, "amount": amount,
                            "booking": amount, **_pay_block(code, amount)})


def _handle_web_book_payment(h, body: bytes) -> None:
    """Step 2 — the UPI reference for an order that already exists."""
    from api.index import _json_response
    data = _body(h, body)
    if data is None:
        return
    ip = (h.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if _rate_limited(ip):
        _refuse(h, 429, "Too many attempts from here. Please try again later.", "rate_limit")
        return
    code = str(data.get("order_code") or "").strip().upper()
    ref = clean_payment_ref(data.get("payment_ref"))
    if not re.fullmatch(r"XTR-\d{8}-[0-9A-F]{8}", code):
        _refuse(h, 400, "We could not find that order. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).", "order_code")
        return
    if not ref:
        _refuse(h, 400, "Please enter the UPI transaction ID from your payment.",
                "payment_ref", code)
        return

    order = db_cloud.get_book_order(code) or {}
    if not order or order.get("source") != "website":
        _refuse(h, 404, "We could not find that order. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).",
                "order_code", code)
        return
    if order.get("payment_ref"):
        _json_response(h, 200, {"ok": True, "order_code": code, "already": True})
        return
    existing = db_cloud.find_book_order_by_payment_ref(ref)
    if existing and existing != code:
        _refuse(h, 409, f"This payment is already on order {existing}.", "payment_ref", code)
        return

    copies = int((order.get("items") or {}).get(ITEM) or 0)
    if not db_cloud.update_book_order(code, status="payment_review", payment_mode="upi",
                                      payment_ref=ref, payment_collected_by="pending"):
        report("webbook.save", False,
               f"payment ref {ref} for {code} could not be saved — the customer has "
               f"paid and we have not recorded it. Fix it in admin.")
        _refuse(h, 500, "We could not save your payment reference. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).",
                "save", code)
        return
    # The pending ledger row puts it under "Payments to verify" in admin.
    payment = db_cloud.add_book_payment(code, None)
    if not payment:
        report("webbook.save", False,
               f"{code} has payment ref {ref} but no ledger row — it will not show "
               f"under Payments to verify. Check it in admin.")
        _refuse(h, 500, "We could not save your payment reference. Please WhatsApp or call 94469 03907 (calls 9 am to 5 pm).",
                "save", code)
        return
    report("webbook.save", True, "book orders are saving")
    note_outcome("ok")
    _alert_staff(code, {"name": order.get("name"), "copies": copies}, _due(order), ref)
    _json_response(h, 200, {"ok": True, "order_code": code})
    import payment_capture
    payment_capture.capture_for_order(order, payment, "website", text=ref)
