# -*- coding: utf-8 -*-
"""The teacher stream: ships on trust, but asks for the money and accounts for it.

A teacher-forwarded order goes out on Divya's word, before anything is paid.
Until this was built it was created 'confirmed' — which everywhere else in this
codebase means the money is in — nobody was ever asked to pay, and the shortfall
was written off as revenue. Now: the order says 'awaiting_payment', the customer
is asked, and an unpaid balance comes off Divya's commission on the statement.
"""
from datetime import datetime, timedelta, timezone

import pytest

import book_board as bb
import book_bot
import book_catalog as bc
import db_cloud

NOW = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc)
PENDING = ("ORDER\nName: Ajayan E\nPhone: 9744851875\n"
           "Address: Thekkat House, Edappal, PIN 679576\n"
           "Aksharathelicham: 2\nPayment: pending\nDelivery: courier")
COLLECTED = PENDING.replace("Payment: pending", "Payment: divya")


@pytest.fixture
def anu(monkeypatch):
    """Capture what the teacher path saves, sends and asks for."""
    seen = {"rows": [], "texts": [], "buttons": [], "asked": [], "alerts": []}

    def fake_create(code, name, phone, address, items, books_total, courier,
                    grand, payment_mode, status, **kw):
        row = {"order_code": code, "name": name, "phone": phone, "items": items,
               "grand_total": grand, "status": status, **kw}
        seen["rows"].append(row)
        return row

    monkeypatch.setattr(book_bot._dbc, "create_walk_in_order", fake_create)
    monkeypatch.setattr(book_bot, "_send_text",
                        lambda phone, msg, **kw: seen["texts"].append(msg))
    monkeypatch.setattr(book_bot, "_send_buttons",
                        lambda phone, msg, btns, **kw: seen["buttons"].append(msg))
    monkeypatch.setattr(book_bot, "report",
                        lambda check, ok, detail="": seen["alerts"].append((check, ok, detail)))
    monkeypatch.setattr(book_bot, "_request_payment",
                        lambda code, phone, order, amount, who="": (
                            seen["asked"].append((code, phone, amount)) or True))
    return seen


# ── the order no longer claims to be paid ─────────────────────────────────────

@pytest.mark.unit
def test_an_unpaid_teacher_order_does_not_read_as_confirmed(anu):
    book_bot._handle_anu_order(bc.parse_anu_order(PENDING))
    row = anu["rows"][0]
    assert row["status"] == "awaiting_payment"       # not 'confirmed' = not paid
    assert row["source"] == "divya"
    assert row["payment_collected_by"] == "pending"


@pytest.mark.unit
def test_the_customer_is_asked_for_the_order_total(anu):
    book_bot._handle_anu_order(bc.parse_anu_order(PENDING))
    code, phone, amount = anu["asked"][0]
    assert (phone, amount) == ("9744851875", anu["rows"][0]["grand_total"])
    assert code == anu["rows"][0]["order_code"]


@pytest.mark.unit
def test_anu_is_told_the_balance_comes_off_her_commission(anu):
    book_bot._handle_anu_order(bc.parse_anu_order(PENDING))
    summary = anu["buttons"][0]
    assert "comes off your commission" in summary
    assert "Printing now" in summary                 # it still ships on her word


@pytest.mark.unit
def test_an_order_she_already_collected_for_is_confirmed_and_not_chased(anu):
    book_bot._handle_anu_order(bc.parse_anu_order(COLLECTED))
    assert anu["rows"][0]["status"] == "confirmed"   # she is holding the cash
    assert anu["asked"] == []                        # nothing to ask the customer
    assert "comes off your commission" not in anu["buttons"][0]


@pytest.mark.unit
def test_the_free_form_path_follows_the_same_rule(anu):
    """_create_divya_confirmed is the other door into this stream."""
    book_bot._create_divya_confirmed("XTR-FF-1", "Ajayan E", "9744851875",
                                     "Edappal 679576", {"aksharathelicham": 1})
    assert anu["rows"][0]["status"] == "awaiting_payment"
    assert anu["asked"][0][1] == "9744851875"


# ── a payment request that never lands is an alert, not a log line ────────────

@pytest.fixture
def asking(monkeypatch):
    alerts = []
    monkeypatch.setattr(book_bot, "report",
                        lambda check, ok, detail="": alerts.append((check, ok, detail)))
    monkeypatch.setattr(book_bot, "_payment_caption", lambda order, amount: "pay up")
    return alerts


ORDER = {"order_code": "XTR-1", "grand_total": 325.0, "items": {"aksharathelicham": 1}}


@pytest.mark.unit
def test_a_failed_payment_request_alerts(asking, monkeypatch):
    monkeypatch.setattr(book_bot._dbc, "hours_since_last_inbound", lambda p: 1.0)
    monkeypatch.setattr(book_bot, "_send_qr",
                        lambda phone, order, caption=None, amount=None: False)
    assert book_bot._request_payment("XTR-1", "9744851875", ORDER, 325.0) is False
    check, ok, detail = [a for a in asking if not a[1]][0]
    assert check == "books.payment_request"
    assert "Nobody has asked this customer for the money" in detail


@pytest.mark.unit
def test_a_request_outside_the_24h_window_is_not_counted_as_sent(asking, monkeypatch):
    """Meta accepts it, drops it, and reports success. That is not delivery."""
    monkeypatch.setattr(book_bot._dbc, "hours_since_last_inbound", lambda p: None)
    monkeypatch.setattr(book_bot, "_send_qr",
                        lambda phone, order, caption=None, amount=None: True)
    assert book_bot._request_payment("XTR-1", "9744851875", ORDER, 325.0) is False
    detail = [a for a in asking if not a[1]][0][2]
    assert "never written" in detail


@pytest.mark.unit
def test_a_delivered_request_reports_healthy(asking, monkeypatch):
    monkeypatch.setattr(book_bot._dbc, "hours_since_last_inbound", lambda p: 2.0)
    monkeypatch.setattr(book_bot, "_send_qr",
                        lambda phone, order, caption=None, amount=None: True)
    assert book_bot._request_payment("XTR-1", "9744851875", ORDER, 325.0) is True
    assert asking == [("books.payment_request", True,
                       "payment requests are reaching customers")]


# ── it still ships, and the board still calls it shop work ────────────────────

def _teacher(status, hours=1, **kw):
    return {"order_code": "XTR-T", "status": status, "source": "divya",
            "created_at": (NOW - timedelta(hours=hours)).isoformat(),
            "confirmed_at": (NOW - timedelta(hours=hours)).isoformat(), **kw}


@pytest.mark.unit
def test_an_unpaid_teacher_order_is_pack_work_not_a_chase():
    assert bb.classify(_teacher("awaiting_payment", 30), NOW)["reason"] == bb.PACK


@pytest.mark.unit
def test_every_other_stream_is_still_chased_for_payment():
    order = {**_teacher("awaiting_payment", 30), "source": "website"}
    assert bb.classify(order, NOW)["reason"] == bb.UNPAID


@pytest.mark.unit
def test_the_pick_list_still_sees_an_unpaid_teacher_order(monkeypatch):
    confirmed = {"order_code": "XTR-C", "status": "confirmed", "created_at": "2027-01-01"}
    trusted = {"order_code": "XTR-T", "status": "awaiting_payment",
               "source": "divya", "created_at": "2027-01-02"}

    def fake_list(status=None, limit=200, source=None, strict=False):
        if status == "confirmed":
            return [confirmed]
        if status == "awaiting_payment" and source == "divya":
            return [trusted]
        return []

    monkeypatch.setattr(db_cloud, "list_book_orders", fake_list)
    codes = [o["order_code"] for o in db_cloud.list_fulfillable_book_orders()]
    assert codes == ["XTR-T", "XTR-C"]          # newest first


# ── confirming is the shop saying it has the money ────────────────────────────

@pytest.mark.unit
def test_confirming_a_teacher_order_records_who_collected(monkeypatch):
    """Otherwise the order reads paid while the statement still docks her."""
    order = {"order_code": "XTR-1", "status": "awaiting_payment", "source": "divya",
             "phone": "9744851875", "items": {"aksharathelicham": 1},
             "grand_total": 325.0, "payment_collected_by": "pending"}
    saved = {}
    monkeypatch.setattr(book_bot._dbc, "get_book_order",
                        lambda code: {**order, **saved})
    monkeypatch.setattr(book_bot._dbc, "update_book_order",
                        lambda code, **kw: saved.update(kw) or True)
    monkeypatch.setattr(book_bot._dbc, "save_session", lambda *a, **k: None)
    monkeypatch.setattr(book_bot, "_send_text", lambda *a, **k: None)

    assert book_bot.confirm_book_order("XTR-1")["ok"] is True
    assert saved["status"] == "confirmed"
    assert saved["payment_collected_by"] == "oxygen"


@pytest.mark.unit
def test_a_late_payment_does_not_unship_a_dispatched_parcel(monkeypatch):
    order = {"order_code": "XTR-1", "status": "dispatched", "source": "divya",
             "phone": "9744851875", "grand_total": 325.0}
    monkeypatch.setattr(book_bot._dbc, "get_book_order", lambda code: dict(order))
    res = book_bot.confirm_book_order("XTR-1")
    assert res["ok"] and res["already_shipped"]
    assert res["order"]["status"] == "dispatched"     # still with the courier
