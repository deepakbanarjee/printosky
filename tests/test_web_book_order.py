import json

import api.handlers_webbook as wb
import api.index as api_mod
import book_catalog as bc

GOOD = {"name": "Asha", "phone": "+91 98470 00000", "address": "House 1, Thriprayar, Thrissur",
        "pincode": "680566", "copies": "3", "payment_ref": "412345678901"}


def _post(monkeypatch, data, existing=""):
    seen, row = {}, {}
    monkeypatch.setattr(api_mod, "_json_response", lambda h, s, p: seen.update(status=s, **p))
    monkeypatch.setattr(wb.db_cloud, "find_book_order_by_payment_ref", lambda r: existing)
    monkeypatch.setattr(wb.db_cloud, "create_book_order", lambda *a, **k: {"ok": 1})
    monkeypatch.setattr(wb.db_cloud, "update_book_order", lambda c, **f: row.update(f) or True)
    monkeypatch.setattr(wb, "_alert_staff", lambda *a: None)
    wb._hits.clear()
    wb._handle_web_book_order(type("H", (), {"headers": {}})(), json.dumps(data).encode())
    return seen, row


def test_order_is_saved_unpaid_with_server_side_prices(monkeypatch):
    seen, row = _post(monkeypatch, {**GOOD, "grand_total": 1})
    assert seen["status"] == 200
    assert seen["grand_total"] == 865  # 3 x 250 + 75 + 40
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


def test_new_title_shows_in_line_items():
    assert bc.line_items({"aksharathelicham": 1})[0]["line_total"] == 250.0
