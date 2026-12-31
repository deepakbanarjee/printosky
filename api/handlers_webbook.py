"""POST /order/book — the public web form for Aksharathelicham.

No staff auth: anyone can submit. Nothing here marks money as received; the order
lands in 'payment_review' with the customer's UPI reference for staff to check.
Prices are computed here, never taken from the request.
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

logger = logging.getLogger("printosky.webbook")

ITEM = "aksharathelicham"
MAX_COPIES = 20
_WINDOW_SEC, _MAX_PER_WINDOW = 900, 5
_hits: dict[str, list[float]] = {}
_IST = timezone(timedelta(hours=5, minutes=30))


def _rate_limited(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _hits.get(ip, []) if now - t < _WINDOW_SEC]
    _hits[ip] = recent + [now]
    return len(recent) >= _MAX_PER_WINDOW


def validate(data: dict) -> tuple[dict, str]:
    """Return (clean fields, "") or ({}, message for the customer)."""
    name = str(data.get("name") or "").strip()[:80]
    phone = re.sub(r"\D", "", str(data.get("phone") or ""))
    if len(phone) == 12 and phone.startswith("91"):
        phone = phone[2:]
    address = str(data.get("address") or "").strip()[:400]
    pincode = str(data.get("pincode") or "").strip()
    ref = re.sub(r"\s", "", str(data.get("payment_ref") or ""))
    try:
        copies = int(data.get("copies"))
    except (TypeError, ValueError):
        copies = 0
    if len(name) < 2:
        return {}, "Please enter your name."
    if len(phone) != 10:
        return {}, "Please enter a 10-digit phone number."
    if len(address) < 10:
        return {}, "Please enter your full delivery address."
    if not re.fullmatch(r"[1-9]\d{5}", pincode):
        return {}, "Please enter a 6-digit PIN code."
    if not 1 <= copies <= MAX_COPIES:
        return {}, f"Copies must be between 1 and {MAX_COPIES}."
    if not re.fullmatch(r"[A-Za-z0-9]{8,35}", ref):
        return {}, "Please enter the UPI transaction ID from your payment."
    return {"name": name, "phone": phone, "address": f"{address}, PIN {pincode}",
            "copies": copies, "payment_ref": ref.upper()}, ""


def _alert_staff(code: str, order: dict, total: float) -> None:
    try:
        from book_bot import VERIFIER_PHONE
        from whatsapp_notify import send_ops_alert
        sent = send_ops_alert(
            VERIFIER_PHONE,
            f"New web book order {code}: {order['name']}, {order['copies']} copy, "
            f"Rs {total:.0f}, UPI ref {order['payment_ref']}. Check the payment in admin.",
            datetime.now(_IST).strftime("%d %b, %I:%M %p IST"))
        if not sent:
            logger.error("web book order %s: staff alert not sent", code)
    except Exception as exc:
        logger.error("web book order %s: staff alert failed: %s", code, exc)


def _handle_web_book_order(h, body: bytes) -> None:
    from api.index import _json_response
    try:
        data = json.loads(body or b"{}")
        assert isinstance(data, dict)
    except (ValueError, AssertionError):
        _json_response(h, 400, {"error": "Invalid request."})
        return
    if data.get("website"):  # honeypot field, hidden from people
        _json_response(h, 400, {"error": "Invalid request."})
        return
    order, problem = validate(data)
    if problem:
        _json_response(h, 400, {"error": problem})
        return
    ip = (h.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if _rate_limited(ip):
        _json_response(h, 429, {"error": "Too many orders from here. Please try again later."})
        return

    failed = {"error": "We could not save your order. Please call 94957 06405 with your UPI transaction ID."}
    existing = db_cloud.find_book_order_by_payment_ref(order["payment_ref"])
    if existing:
        _json_response(h, 409, {"error": f"This payment is already on order {existing}."})
        return
    items = {ITEM: order["copies"]}
    terms = bc.divya_order_terms(order["phone"], items)
    code = f"XTR-{datetime.now(_IST):%Y%m%d}-{os.urandom(4).hex().upper()}"
    wa_phone = "91" + order["phone"]
    saved = bool(db_cloud.create_book_order(code, wa_phone, order["name"], source="website"))
    saved = saved and db_cloud.update_book_order(
        code, items=items, address=order["address"], contact_phone=order["phone"],
        status="payment_review", payment_mode="upi", payment_ref=order["payment_ref"],
        payment_collected_by="pending", delivery_method="courier", **terms)
    if not saved:
        logger.error("web book order %s not saved (ref %s)", code, order["payment_ref"])
        _json_response(h, 500, failed)
        return
    _alert_staff(code, order, terms["grand_total"])
    _json_response(h, 200, {"ok": True, "order_code": code, "grand_total": terms["grand_total"]})
