# -*- coding: utf-8 -*-
"""One board across every stream (book_board.py), its endpoints and its digest."""
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

import api.index as idx
import api.handlers_admin as ha
import book_board as bb
import db_cloud

NOW = datetime(2027, 1, 2, 6, 0, tzinfo=timezone.utc)


def _ago(hours):
    return (NOW - timedelta(hours=hours)).isoformat()


def _order(status, hours=1, **kw):
    return {"order_code": kw.pop("code", "XTR-1"), "status": status, "source": "whatsapp",
            "created_at": _ago(hours), **kw}


def _reason(order, **kw):
    v = bb.classify(order, NOW, **kw)
    return v and v["reason"]


# ── what one order needs ──────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("order,expected", [
    (_order("payment_review"), bb.VERIFY),
    (_order("confirmed"), bb.PACK),
    (_order("confirmed", 50, packed_at=_ago(1)), None),
    (_order("confirmed", 50, packed_at=_ago(25)), bb.COURIER),
    (_order("awaiting_payment", 2), None),                       # let them pay first
    (_order("awaiting_payment", 30), bb.UNPAID),
    (_order("dispatched", 90, dispatched_at=_ago(30)), bb.TRACKING),
    (_order("dispatched", 90, dispatched_at=_ago(30), tracking_no="EZ1"), None),
    (_order("dispatched", 400, dispatched_at=_ago(300), tracking_no="EZ1"), bb.DELIVERY),
    (_order("dispatched", 90, dispatched_at=_ago(30), delivery_method="xtraa_office"), None),
    (_order("partially_paid", 500), None),                       # booked; balance due later
    (_order("collecting", 500), None),
    (_order("delivered"), None),
    (_order("cancelled"), None),
])
def test_classify(order, expected):
    assert _reason(order) == expected


@pytest.mark.unit
def test_a_second_payment_on_a_booked_order_needs_checking():
    v = bb.classify(_order("partially_paid", 500), NOW, pending_since=_ago(3))
    assert v["reason"] == bb.VERIFY
    assert v["age_hours"] == 3.0          # age of the payment, not of the order


@pytest.mark.unit
def test_a_status_nobody_planned_for_is_shown_not_skipped():
    v = bb.classify(_order("on_hold"), NOW)
    assert v["reason"] == bb.UNKNOWN and v["late"]


@pytest.mark.unit
def test_an_order_with_no_usable_date_is_shown_as_late():
    v = bb.classify({"status": "awaiting_payment", "created_at": "garbage"}, NOW)
    assert v["late"] and v["age_hours"] is None


@pytest.mark.unit
@pytest.mark.parametrize("order,old", [
    (_order("awaiting_payment", 24 * 200), True),
    (_order("dispatched", 24 * 200, dispatched_at=_ago(24 * 190), tracking_no="E"), True),
    (_order("payment_review", 24 * 200), False),      # shop work never ages out
    (_order("confirmed", 24 * 200), False),
    (_order("confirmed", 24 * 200, packed_at=_ago(24 * 190)), False),
])
def test_only_waiting_on_others_ages_out(order, old):
    v = bb.classify(order, NOW)
    assert v["old"] is old
    assert v["late"] is not old


# ── adding it up ──────────────────────────────────────────────────────────────

def _board():
    return bb.build([
        _order("confirmed", 60, code="PACK", source="walk_in"),
        _order("payment_review", 2, code="PAY", source="website"),
        _order("awaiting_payment", 24 * 200, code="OLD"),
        _order("awaiting_payment", 1, code="NEW", source="website"),
        _order("collecting", 90, code="CART"),
        _order("confirmed", 1, code="ODD", source="telegram"),
    ], {}, [{"return_code": "R1", "order_code": "X", "status": "open", "created_at": _ago(1)},
            {"return_code": "R2", "order_code": "Y", "status": "closed", "created_at": _ago(1)}], NOW)


@pytest.mark.unit
def test_the_counts_agree_with_the_rows():
    b = _board()
    assert [o["order_code"] for o in b["orders"]] == ["PAY", "PACK", "ODD"]   # money first
    assert [r["return_code"] for r in b["returns"]] == ["R1"]
    assert b["total"] == len(b["orders"]) + len(b["returns"]) == 4
    assert sum(r["count"] for r in b["by_reason"].values()) == b["total"]
    assert sum(s["attention"] for s in b["by_stream"].values()) == len(b["orders"])


@pytest.mark.unit
def test_old_orders_are_reported_separately_not_dropped():
    b = _board()
    assert b["old"] == 1 and [o["order_code"] for o in b["old_orders"]] == ["OLD"]


@pytest.mark.unit
def test_streams_count_open_orders_and_an_unknown_source_shows_up():
    s = _board()["by_stream"]
    assert s["website"] == {"label": "Website", "open": 2, "attention": 1}
    assert s["whatsapp"]["open"] == 0             # a cart and a lapsed order are not open
    assert s["other"]["attention"] == 1
    assert "other" not in bb.build([], {}, [], NOW)["by_stream"]


@pytest.mark.unit
def test_digest_speaks_only_about_late_work_and_carries_no_customer_details():
    late = bb.build([_order("confirmed", 60, name="Sheeja", phone="9446708675")], {}, [], NOW)
    text = bb.digest(late)
    assert text == "1 book order running late (to pack: 1)"
    assert bb.digest(bb.build([_order("confirmed", 1)], {}, [], NOW)) is None


# ── endpoints ─────────────────────────────────────────────────────────────────

@pytest.fixture
def out(monkeypatch):
    got = {}
    def reply(h, status, data):
        got.update(status=status, data=json.loads(json.dumps(data)))
    monkeypatch.setattr(ha, "_json_response", reply)
    monkeypatch.setattr(idx, "_json_response", reply)
    monkeypatch.setattr(ha, "_auth_admin_pw", lambda pw: pw == "ok")
    monkeypatch.setattr(ha, "_admin_pw_from_request", lambda h: h.headers.get("X-Admin-Password", ""))
    monkeypatch.delenv("CRON_SECRET", raising=False)
    return got


def _h(pw="ok", path="/admin/book-orders/board"):
    h = MagicMock()
    h.headers, h.path = {"X-Admin-Password": pw}, path
    return h


def _db(monkeypatch, orders=()):
    monkeypatch.setattr(db_cloud, "book_board_orders", lambda closed: list(orders))
    monkeypatch.setattr(db_cloud, "pending_book_payments", lambda: {})
    monkeypatch.setattr(db_cloud, "book_board_returns", lambda: [])


def _boom(*a, **k):
    raise RuntimeError("egress blocked")


@pytest.mark.unit
def test_board_needs_the_admin_password(out):
    ha._handle_admin_book_board(_h("wrong"))
    assert out["status"] == 403
    ha._handle_admin_book_order_cancel(_h("wrong"), "XTR-1")
    assert out["status"] == 403


@pytest.mark.unit
@pytest.mark.parametrize("read", ["book_board_orders", "pending_book_payments", "book_board_returns"])
def test_a_failed_read_is_an_error_not_an_empty_board(out, monkeypatch, read):
    _db(monkeypatch)
    monkeypatch.setattr(db_cloud, read, _boom)
    ha._handle_admin_book_board(_h())
    assert out["status"] == 500
    idx._handle_cron_book_board(_h())
    assert out["status"] == 500


@pytest.mark.unit
def test_the_order_list_reports_a_failed_read_too(out, monkeypatch):
    monkeypatch.setattr(db_cloud, "_client", _boom)
    ha._handle_admin_book_orders_list(_h(path="/admin/book-orders?status=confirmed"))
    assert out["status"] == 500


@pytest.mark.unit
def test_the_list_filters_by_source(out, monkeypatch):
    seen = {}
    monkeypatch.setattr(db_cloud, "list_book_orders", lambda **k: seen.update(k) or [])
    ha._handle_admin_book_orders_list(_h(path="/admin/book-orders?status=confirmed&source=website"))
    assert (seen["status"], seen["source"]) == ("confirmed", "website")
    ha._handle_admin_book_orders_list(_h(path="/admin/book-orders?source=all"))
    assert (seen["status"], seen["source"]) == (None, None)


@pytest.mark.unit
def test_cron_alerts_only_when_something_is_late(out, monkeypatch):
    sent = []
    monkeypatch.setattr(idx, "_alert_ops", lambda s, f: sent.append(s) or True)
    now = datetime.now(timezone.utc)
    _db(monkeypatch, [{"order_code": "A", "status": "confirmed", "created_at": now.isoformat()}])
    idx._handle_cron_book_board(_h())
    assert out["status"] == 200 and not sent
    _db(monkeypatch, [{"order_code": "A", "status": "confirmed",
                       "created_at": (now - timedelta(days=3)).isoformat()}])
    idx._handle_cron_book_board(_h())
    assert out["data"]["alerted"] is True and len(sent) == 1


@pytest.mark.unit
def test_cron_goes_red_when_the_alert_cannot_be_sent(out, monkeypatch):
    monkeypatch.setattr(idx, "_alert_ops", lambda s, f: False)
    _db(monkeypatch, [_order("confirmed", 24 * 400)])
    idx._handle_cron_book_board(_h())
    assert out["status"] == 500


@pytest.mark.unit
def test_cron_checks_its_secret(out, monkeypatch):
    monkeypatch.setenv("CRON_SECRET", "s3")
    idx._handle_cron_book_board(_h())
    assert out["status"] == 401


@pytest.mark.unit
@pytest.mark.parametrize("cancelled,status", [(True, 200), (False, 409)])
def test_cancel_reports_a_refusal(out, monkeypatch, cancelled, status):
    monkeypatch.setattr(db_cloud, "cancel_unpaid_book_order", lambda code: cancelled)
    ha._handle_admin_book_order_cancel(_h(), "XTR-1")
    assert out["status"] == status


# ── database ──────────────────────────────────────────────────────────────────

class _Query:
    """Records the filters, and serves `rows` through .range()."""
    def __init__(self, rows):
        self.rows, self.calls, self._slice = rows, [], rows
    def __getattr__(self, name):
        if name == "not_":
            return self
        def step(*a, **k):
            self.calls.append((name, a))
            return self
        return step
    def range(self, lo, hi):
        self._slice = self.rows[lo:hi + 1]
        return self
    def execute(self):
        return MagicMock(data=self._slice)


def _client(monkeypatch, **tables):
    c = MagicMock()
    c.table.side_effect = lambda name: tables[name]
    monkeypatch.setattr(db_cloud, "_client", lambda: c)


@pytest.mark.unit
def test_the_board_reads_past_the_1000_row_page(monkeypatch):
    _client(monkeypatch, book_orders=_Query([{"id": i} for i in range(2300)]))
    assert len(db_cloud.book_board_orders(("delivered",))) == 2300


@pytest.mark.unit
def test_cancel_is_refused_once_a_payment_exists(monkeypatch):
    orders = _Query([{"order_code": "A"}])
    _client(monkeypatch, book_payments=_Query([{"id": 1}]), book_orders=orders)
    assert db_cloud.cancel_unpaid_book_order("A") is False
    assert orders.calls == []                                   # never touched


@pytest.mark.unit
def test_cancel_guards_the_update_itself(monkeypatch):
    orders = _Query([{"order_code": "A"}])
    _client(monkeypatch, book_payments=_Query([]), book_orders=orders)
    assert db_cloud.cancel_unpaid_book_order("A") is True
    assert ("in_", ("status", ["collecting", "awaiting_payment"])) in orders.calls
    assert ("eq", ("amount_paid", 0)) in orders.calls


# ── routing ───────────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_routes_reach_their_handlers():
    src = open("api/index.py", encoding="utf-8").read()
    for needle, handler in (('"/admin/book-orders/board"', "_handle_admin_book_board(self)"),
                            ('"/cron/book-board"', "_handle_cron_book_board(self)"),
                            (r'([A-Za-z0-9\-]+)/cancel$"', "_handle_admin_book_order_cancel(self")):
        at = src.index(needle)
        assert handler in src[at:at + 300]
    wf = open(".github/workflows/book-board-cron.yml", encoding="utf-8").read()
    assert "/cron/book-board" in wf and "exit 1" in wf


@pytest.mark.unit
def test_every_tab_the_console_switches_to_exists():
    """switchTab threw on two tab buttons removed in June 2026, so each tab
    opened without loading its data and looked empty until Refresh."""
    import re
    src = open("website/admin.html", encoding="utf-8").read()
    body = src[src.index("async function switchTab("):]
    body = body[:body.index("\n}\n")]
    for el in re.findall(r'getElementById\("([^"]+)"\)', body):
        assert f'id="{el}"' in src, f"switchTab touches #{el}, which is not on the page"


@pytest.mark.unit
def test_the_console_offers_every_stream():
    src = open("website/admin.html", encoding="utf-8").read()
    select = src[src.index('id="book-source-filter"'):]
    select = select[:select.index("</select>")]
    for key, label in bb.STREAMS.items():
        assert f'value="{key}">{label}<' in select
