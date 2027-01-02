# -*- coding: utf-8 -*-
"""An unpaid teacher order is recovered from Divya's commission (db_cloud).

The books ship on her word before anyone pays. If the customer never pays, the
shop is out the whole amount, so the shortfall comes off what she earned — and
the statement shows the working (billed, paid, outstanding) rather than just
asserting a commission figure.
"""
import pytest

import db_cloud


class _Query:
    """Enough of the PostgREST builder for divya_ledger and book_amounts_paid."""

    def __init__(self, rows):
        self._rows = rows

    def select(self, *a, **k):
        return self

    def eq(self, field, value):
        return _Query([r for r in self._rows if r.get(field) == value])

    def in_(self, field, values):
        return _Query([r for r in self._rows if r.get(field) in values])

    @property
    def not_(self):
        """PostgREST spells negation `.not_.in_(...)` — an attribute, not a call."""
        outer = self

        class _Not:
            @staticmethod
            def in_(field, values):
                return _Query([r for r in outer._rows if r.get(field) not in values])
        return _Not

    def gte(self, field, value):
        return _Query([r for r in self._rows if str(r.get(field) or "") >= value])

    def lt(self, field, value):
        return _Query([r for r in self._rows if str(r.get(field) or "") < value])

    def order(self, *a, **k):
        return self

    def limit(self, n):
        return _Query(self._rows[:n])

    def range(self, start, end):
        return _Query(self._rows[start:end + 1])

    def execute(self):
        return type("R", (), {"data": list(self._rows)})()


def _db(monkeypatch, orders, payments=()):
    tables = {"book_orders": orders, "book_payments": list(payments)}
    client = type("C", (), {"table": staticmethod(lambda name: _Query(tables[name]))})()
    monkeypatch.setattr(db_cloud, "_client", lambda: client)


def _order(code, **kw):
    return {"order_code": code, "name": "Ajayan E", "phone": "919744851875",
            "items": {"aksharathelicham": 1}, "grand_total": 325.0,
            "commission": 50.0, "payment_collected_by": "pending",
            "delivery_method": "courier", "divya_settled": False,
            "status": "awaiting_payment", "source": "divya",
            "created_at": "2027-01-02T00:00:00+00:00", "via_divya": True, **kw}


def _paid(code, amount, status="verified"):
    return {"id": abs(hash(code + str(amount))) % 10**6, "order_code": code,
            "amount": amount, "status": status}


# ── the recovery itself ───────────────────────────────────────────────────────

@pytest.mark.unit
def test_an_unpaid_order_wipes_out_the_commission_on_it(monkeypatch):
    _db(monkeypatch, [_order("XTR-1")])
    d = db_cloud.divya_ledger()
    assert d["total_commission"] == 50.0      # she still earned it
    assert d["total_outstanding"] == 325.0    # and the customer never paid
    # ₹50 earned less ₹325 owed: she owes the ₹275 difference.
    assert d["divya_owes_oxygen"] == 275.0
    assert d["oxygen_owes_divya"] == 0.0
    assert d["net"] == 275.0                  # > 0 means Divya pays Oxygen


@pytest.mark.unit
def test_a_paid_order_leaves_the_commission_alone(monkeypatch):
    _db(monkeypatch, [_order("XTR-1")], [_paid("XTR-1", 325.0)])
    d = db_cloud.divya_ledger()
    assert d["total_outstanding"] == 0.0
    assert d["oxygen_owes_divya"] == 50.0     # the full commission
    assert d["net"] == -50.0                  # < 0 means Oxygen pays Divya


@pytest.mark.unit
def test_a_part_payment_only_recovers_the_shortfall(monkeypatch):
    _db(monkeypatch, [_order("XTR-1")], [_paid("XTR-1", 300.0)])
    d = db_cloud.divya_ledger()
    assert d["total_outstanding"] == 25.0
    assert d["oxygen_owes_divya"] == 25.0     # ₹50 commission less ₹25 short
    assert d["net"] == -25.0


@pytest.mark.unit
def test_an_unverified_screenshot_is_not_money(monkeypatch):
    """A payment Anu has not checked yet must not clear the balance."""
    _db(monkeypatch, [_order("XTR-1")], [_paid("XTR-1", 325.0, status="pending")])
    assert db_cloud.divya_ledger()["total_outstanding"] == 325.0


@pytest.mark.unit
def test_several_orders_net_against_each_other(monkeypatch):
    _db(monkeypatch,
        [_order("XTR-1"), _order("XTR-2")],
        [_paid("XTR-2", 325.0)])
    d = db_cloud.divya_ledger()
    assert d["unpaid_orders"] == 1
    assert d["total_billed"] == 650.0
    assert d["total_paid"] == 325.0
    # XTR-1: -275 (she owes). XTR-2: +50 (we owe). Net: she pays 225.
    assert d["net"] == 225.0


# ── the statement shows its working ───────────────────────────────────────────

@pytest.mark.unit
def test_each_line_carries_what_was_billed_paid_and_owed(monkeypatch):
    _db(monkeypatch, [_order("XTR-1")], [_paid("XTR-1", 100.0)])
    line = db_cloud.divya_ledger()["unsettled"][0]
    assert line["grand_total"] == 325.0
    assert line["paid"] == 100.0
    assert line["outstanding"] == 225.0
    assert line["direction"] == "divya_owes_oxygen"
    assert line["amount"] == 175.0            # 225 short, less her 50


@pytest.mark.unit
def test_an_order_the_shop_collected_reports_as_fully_paid(monkeypatch):
    _db(monkeypatch, [_order("XTR-1", payment_collected_by="oxygen",
                             status="confirmed")])
    d = db_cloud.divya_ledger()
    assert d["total_outstanding"] == 0.0      # the shop has the cash
    assert d["unsettled"][0]["paid"] == 325.0
    assert d["oxygen_owes_divya"] == 50.0


@pytest.mark.unit
def test_a_teacher_order_is_on_the_statement_before_it_is_paid(monkeypatch):
    """Waiting for 'confirmed' would hide exactly what the statement chases."""
    _db(monkeypatch, [_order("XTR-1", status="awaiting_payment")])
    assert db_cloud.divya_ledger()["total_orders"] == 1


@pytest.mark.unit
def test_another_stream_waiting_to_pay_is_not_divyas_business(monkeypatch):
    """A website cart at awaiting_payment has sold nothing and owes her nothing."""
    _db(monkeypatch, [_order("XTR-W", source="website", via_divya=False,
                             commission=0.0, status="awaiting_payment")])
    assert db_cloud.divya_ledger()["total_orders"] == 0


# ── a late payment still finds its order ──────────────────────────────────────

@pytest.mark.unit
def test_a_payment_after_dispatch_still_finds_the_order(monkeypatch):
    _db(monkeypatch, [_order("XTR-1", status="dispatched")])
    found = db_cloud.get_unpaid_book_order("919744851875")
    assert found["order_code"] == "XTR-1"


@pytest.mark.unit
def test_a_settled_order_is_not_offered_for_payment(monkeypatch):
    _db(monkeypatch, [_order("XTR-1", status="delivered")],
        [_paid("XTR-1", 325.0)])
    assert db_cloud.get_unpaid_book_order("919744851875") == {}


@pytest.mark.unit
def test_an_order_divya_collected_for_is_not_chased_by_screenshot(monkeypatch):
    _db(monkeypatch, [_order("XTR-1", payment_collected_by="divya")])
    assert db_cloud.get_unpaid_book_order("919744851875") == {}


# ── a late bank payment still matches its shipped order ───────────────────────

@pytest.mark.unit
def test_a_shipped_unpaid_teacher_order_is_still_payable(monkeypatch):
    """#155's matcher went by status, which stopped meaning 'owes nothing'."""
    _db(monkeypatch, [_order("XTR-1", status="dispatched")])
    codes = [o["order_code"] for o in db_cloud.payable_book_orders()]
    assert codes == ["XTR-1"]


@pytest.mark.unit
def test_a_shipped_and_paid_order_is_not_payable(monkeypatch):
    _db(monkeypatch, [_order("XTR-1", status="delivered")], [_paid("XTR-1", 325.0)])
    assert db_cloud.payable_book_orders() == []


@pytest.mark.unit
def test_another_stream_that_shipped_is_not_reopened(monkeypatch):
    """Only the teacher stream ships before payment."""
    _db(monkeypatch, [_order("XTR-W", source="website", status="dispatched")])
    assert db_cloud.payable_book_orders() == []
