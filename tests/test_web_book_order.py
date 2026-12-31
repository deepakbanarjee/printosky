import json

import api.handlers_webbook as wb
import api.index as api_mod
import book_catalog as bc

GOOD = {"name": "Asha", "phone": "+91 98470 00000", "address": "House 1, Thriprayar, Thrissur",
        "pincode": "680566", "copies": "3", "ship_by": "courier", "payment_ref": "412345678901"}


def _post(monkeypatch, data, existing=""):
    seen, row = {}, {}
    monkeypatch.setattr(api_mod, "_json_response", lambda h, s, p: seen.update(status=s, **p))
    monkeypatch.setattr(wb.db_cloud, "find_book_order_by_payment_ref", lambda r: existing)
    monkeypatch.setattr(wb.db_cloud, "create_book_order", lambda *a, **k: {"ok": 1})
    monkeypatch.setattr(wb.db_cloud, "update_book_order", lambda c, **f: row.update(f) or True)
    monkeypatch.setattr(wb.db_cloud, "add_book_payment", lambda *a: {"id": 1})
    monkeypatch.setattr(wb, "_alert_staff", lambda *a: None)
    wb._hits.clear()
    wb._handle_web_book_order(type("H", (), {"headers": {}})(), json.dumps(data).encode())
    return seen, row


def test_order_is_saved_unpaid_with_server_side_prices(monkeypatch):
    seen, row = _post(monkeypatch, {**GOOD, "grand_total": 1})
    assert seen["status"] == 200
    assert seen["booking"] == 300
    assert row["grand_total"] == 865  # 3 x 250 + 75 + 40
    assert row["status"] == "payment_review"
    assert row["payment_collected_by"] == "pending"
    assert row["payment_ref"] == "412345678901"
    assert row["commission"] == 150


def test_bad_input_and_reused_payment_are_refused(monkeypatch):
    for change in ({"phone": "123"}, {"pincode": "1"}, {"copies": 0}, {"payment_ref": ""},
                   {"website": "spam"}):
        seen, row = _post(monkeypatch, {**GOOD, **change})
        assert seen["status"] == 400 and not row, change
    seen, row = _post(monkeypatch, GOOD, existing="XTR-1")
    assert seen["status"] == 409 and not row


def test_india_post_adds_15_and_is_not_counted_as_a_book(monkeypatch):
    seen, row = _post(monkeypatch, {**GOOD, "ship_by": "india_post"})
    assert row["items"] == {"aksharathelicham": 3, "india_post": 1}
    assert row["grand_total"] == 880
    # 2 copies are 900 g: still inside the first kg
    assert bc.courier_charge({"aksharathelicham": 2}) == 75


def test_prebooking_is_not_confirmed_until_paid_in_full(monkeypatch):
    import book_bot
    order = {"source": "website", "status": "partially_paid", "phone": "919847000000",
             "items": {"aksharathelicham": 1}, "delivery_method": "courier"}
    monkeypatch.setattr(book_bot._dbc, "get_book_order", lambda c: order)
    monkeypatch.setattr(book_bot._dbc, "book_amount_paid", lambda c: 100.0)
    assert book_bot.confirm_book_order("X")["error"] == "balance_due"


def test_new_title_shows_in_line_items():
    assert bc.line_items({"aksharathelicham": 1})[0]["line_total"] == 250.0
