"""Pre-booking on the manual (walk-in) book-order endpoint.

Phone enquiries for the new edition are entered by hand in the admin Book
Orders page. Without `prebook` that path billed the full ₹250+courier and
stamped the order 'confirmed' — which everywhere else in this codebase means
the money is in (confirm_book_order refuses to confirm until paid in full), so
an unpaid enquiry would have overstated revenue the moment it was typed in.
"""
import json

import pytest

import api.index  # noqa: F401  (import first: handlers_admin <-> api.index is circular)
import api.handlers_admin as ha
import book_catalog as bc


class _FakeHandler:
    def __init__(self):
        self.status = None
        self.payload = None
        self.headers = {"X-Admin-Password": "secret123"}
        self.path = "/admin/book-orders"


BASE = {"items": {"aksharathelicham": 2}, "name": "Ajayan E", "phone": "9744851875",
        "address": "Thekkat House, Edappal, PIN 679576"}


@pytest.fixture
def patched(monkeypatch):
    monkeypatch.setattr(ha, "_auth_admin_pw", lambda pw: True)

    def fake_json(h, status, payload):
        h.status = status
        h.payload = payload
    monkeypatch.setattr(ha, "_json_response", fake_json)
    return monkeypatch


def _create(monkeypatch, body):
    captured, qr = {}, {}

    def fake_create(code, name, phone, address, items, books_total, courier,
                    grand, payment_mode, status, **kw):
        captured.update(code=code, name=name, phone=phone, items=items,
                        books_total=books_total, courier=courier, grand=grand,
                        payment_mode=payment_mode, status=status, **kw)
        return {"order_code": code, "items": items, "grand_total": grand}

    import db_cloud
    monkeypatch.setattr(db_cloud, "create_walk_in_order", fake_create)

    import book_bot
    monkeypatch.setattr(book_bot, "_send_qr",
                        lambda phone, order, caption=None, amount=None: qr.update(
                            phone=phone, caption=caption, amount=amount) or True)

    h = _FakeHandler()
    ha._handle_admin_book_order_create(h, json.dumps(body).encode())
    return h, captured, qr


def test_a_prebooking_is_not_claimed_as_confirmed_or_collected(patched):
    h, row, _ = _create(patched, {**BASE, "prebook": True})
    assert h.status == 200
    assert row["status"] == "awaiting_payment"          # not 'confirmed'
    assert row["payment_collected_by"] == "pending"     # not Oxygen or Divya
    assert h.payload["booking"] == 2 * bc.PREBOOK_AMOUNT


def test_the_full_amount_is_still_recorded_as_owed(patched):
    h, row, _ = _create(patched, {**BASE, "prebook": True})
    # 2 x 250 + courier 100 (900 g = 1 bracket at ₹75, plus ₹25 for the second
    # copy riding along) — the balance is due at purchase, so grand_total must
    # stay the whole amount.
    assert row["books_total"] == 500
    assert row["grand"] == 600
    assert h.payload["grand_total"] == 600
    assert h.payload["booking"] == 200


def test_the_customer_is_asked_for_the_booking_not_the_total(patched):
    _, _, qr = _create(patched, {**BASE, "prebook": True})
    assert qr["phone"] == "9744851875"
    assert "\u20b9200" in qr["caption"]
    assert "\u20b9600" not in qr["caption"]
    # The QR itself must be locked to the booking too. A caption saying \u20b9200
    # over a code that asks for \u20b9600 is worse than either alone.
    assert qr["amount"] == 200


def test_collected_by_is_overridden_even_if_staff_send_oxygen(patched):
    _, row, _ = _create(patched, {**BASE, "prebook": True,
                                  "payment_collected_by": "oxygen"})
    assert row["payment_collected_by"] == "pending"


def test_a_prebooking_cannot_also_be_handed_over(patched):
    h, row, _ = _create(patched, {**BASE, "prebook": True, "handed_over": True})
    assert h.status == 400 and not row


def test_prebooking_applies_to_the_new_edition_only(patched):
    h, row, _ = _create(patched, {**BASE, "items": {"malayalam": 3}, "prebook": True})
    assert h.status == 400 and not row
    assert "Aksharathelicham" in h.payload["error"]


def test_an_ordinary_walk_in_is_untouched(patched):
    h, row, qr = _create(patched, {**BASE, "handed_over": True})
    assert h.status == 200
    assert row["status"] == "delivered"
    assert "booking" not in h.payload
    assert not qr                      # handed over: no QR chased after them


def test_an_ordinary_courier_order_still_confirms(patched):
    h, row, _ = _create(patched, BASE)
    assert row["status"] == "confirmed"
    assert row["grand"] == 600
    assert "booking" not in h.payload


def test_a_pending_walk_in_still_gets_the_full_amount_caption(patched):
    _, _, qr = _create(patched, {**BASE, "payment_collected_by": "pending"})
    # Not a pre-booking: no caption or amount override, so book_bot quotes
    # and encodes grand_total.
    assert qr["caption"] is None
    assert qr["amount"] is None
