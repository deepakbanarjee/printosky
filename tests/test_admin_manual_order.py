"""Orders typed in by staff (walk-in, phone) on the admin Book Orders page.

Every order is paid in full. One that is not paid yet must not read as
'confirmed', which everywhere else in this codebase means the money is in.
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


def test_an_unpaid_phone_order_waits_for_the_full_amount(patched):
    h, row, qr = _create(patched, {**BASE, "payment_collected_by": "pending"})
    assert h.status == 200 and h.payload["unpaid"] is True
    assert row["status"] == "awaiting_payment"          # not 'confirmed'
    assert row["payment_collected_by"] == "pending"     # not Oxygen or Divya
    assert row["grand"] == 600 and h.payload["grand_total"] == 600
    # The QR asks for the whole order total, named explicitly so the amount the
    # customer is shown cannot drift from the amount the order says it wants.
    assert qr["phone"] == "9744851875"
    assert qr["amount"] == row["grand"] == 600
    assert qr["caption"] is None        # the default payment caption


def test_a_console_left_open_cannot_still_prebook(patched):
    """Creating it anyway would either under-ask or call it paid."""
    h, row, qr = _create(patched, {**BASE, "prebook": True})
    assert h.status == 400 and not row and not qr
    assert "ended" in h.payload["error"]


def test_an_ordinary_walk_in_is_untouched(patched):
    h, row, qr = _create(patched, {**BASE, "handed_over": True})
    assert h.status == 200
    assert row["status"] == "delivered"
    assert h.payload["unpaid"] is False
    assert not qr                      # handed over: no QR chased after them


def test_an_ordinary_courier_order_still_confirms(patched):
    h, row, _ = _create(patched, BASE)
    assert row["status"] == "confirmed"
    assert row["grand"] == 600
    assert h.payload["unpaid"] is False
