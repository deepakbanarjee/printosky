import json

import pytest

import api.handlers_webbook as wb
import api.index as api_mod
import book_catalog as bc

# Step 1 asks for details only — no payment reference.
GOOD = {"name": "Asha", "phone": "+91 98470 00000", "address": "House 1, Thriprayar, Thrissur",
        "pincode": "680566", "copies": "3"}
CODE = "XTR-20270101-ABCDEF01"


@pytest.fixture(autouse=True)
def _quiet_watchdog(monkeypatch):
    """Keep the alert plumbing out of the unit tests; it has its own below."""
    monkeypatch.setattr(wb, "report", lambda *a, **k: False)
    wb._hits.clear()
    wb._recent.clear()


def _post(monkeypatch, data, existing="", created={"ok": 1}):
    seen, row = {}, {}
    monkeypatch.setattr(api_mod, "_json_response", lambda h, s, p: seen.update(status=s, **p))
    monkeypatch.setattr(wb.db_cloud, "find_book_order_by_payment_ref", lambda r: existing)
    monkeypatch.setattr(wb.db_cloud, "create_book_order", lambda *a, **k: created)
    monkeypatch.setattr(wb.db_cloud, "update_book_order", lambda c, **f: row.update(f) or True)
    monkeypatch.setattr(wb.db_cloud, "add_book_payment", lambda *a: {"id": 1})
    monkeypatch.setattr(wb, "_alert_staff", lambda *a: None)
    wb._handle_web_book_order(type("H", (), {"headers": {}})(), json.dumps(data).encode())
    return seen, row


def _pay(monkeypatch, data, order=None, existing=""):
    seen, row = {}, {}
    stored = {"source": "website", "status": "awaiting_payment", "name": "Asha",
              "items": {"aksharathelicham": 3}} if order is None else order
    monkeypatch.setattr(api_mod, "_json_response", lambda h, s, p: seen.update(status=s, **p))
    monkeypatch.setattr(wb.db_cloud, "get_book_order", lambda c: stored)
    monkeypatch.setattr(wb.db_cloud, "find_book_order_by_payment_ref", lambda r: existing)
    monkeypatch.setattr(wb.db_cloud, "update_book_order", lambda c, **f: row.update(f) or True)
    monkeypatch.setattr(wb.db_cloud, "add_book_payment", lambda *a: {"id": 1})
    monkeypatch.setattr(wb, "_alert_staff", lambda *a: None)
    wb._handle_web_book_payment(type("H", (), {"headers": {}})(), json.dumps(data).encode())
    return seen, row


# ── Step 1: details ──────────────────────────────────────────────────────────

def test_order_is_active_before_any_payment_is_asked_for(monkeypatch):
    seen, row = _post(monkeypatch, {**GOOD, "grand_total": 1})
    assert seen["status"] == 200
    assert seen["order_code"].startswith("XTR-")
    assert seen["amount"] == 925       # the whole amount, not a booking
    assert seen["booking"] == 925      # pages opened before the change read this
    assert row["grand_total"] == 925  # 3 x 250 + 175 courier, computed here not sent
    assert row["status"] == "awaiting_payment"
    assert row["payment_collected_by"] == "pending"
    assert row["commission"] == 150
    assert "payment_ref" not in row


def test_details_are_checked_and_the_honeypot_is_dropped(monkeypatch):
    for change in ({"phone": "123"}, {"pincode": "1"}, {"copies": 0},
                   {"name": ""}, {"address": "x"}, {"website": "spam"}):
        seen, row = _post(monkeypatch, {**GOOD, **change})
        assert seen["status"] == 400 and not row, change


def test_there_is_no_choice_of_carrier_or_premium(monkeypatch):
    """Also covers a page opened before the change, which still sends ship_by."""
    for ship_by in ("india_post", "courier", None):
        seen, row = _post(monkeypatch, {**GOOD, "ship_by": ship_by})
        assert row["items"] == {"aksharathelicham": 3}
        assert row["grand_total"] == 925


def test_the_page_shows_the_total_the_server_will_ask_for():
    """books.html prices the order in the browser as the customer types."""
    import re
    page = open("website/books.html", encoding="utf-8").read()
    price = int(re.search(r"var PRICE = (\d+)", page).group(1))
    courier = json.loads(re.search(r"COURIER = (\[.*?\]);", page).group(1))
    assert len(courier) == wb.MAX_COPIES
    for n, c in enumerate(courier, 1):
        assert n * price + c == bc.compute_totals({"aksharathelicham": n})["grand_total"]


def test_no_page_still_offers_the_presale_or_india_post():
    for f in ("website/books.html", "website/drdivyam/books.html"):
        page = open(f, encoding="utf-8").read().lower()
        for gone in ("pre-book", "pre-publication", "₹100", "india post", "india_post", "ship_by"):
            assert gone not in page, (f, gone)


def test_staff_are_told_what_is_still_owed():
    assert wb._due({"grand_total": "325.00", "amount_paid": "0"}) == 325
    assert wb._due({"grand_total": "325.00", "amount_paid": "100.0"}) == 225   # a pre-booker


def test_a_prebooker_who_part_paid_is_asked_for_the_balance_now(monkeypatch):
    import book_bot
    sent = []
    order = {"source": "website", "status": "payment_review", "phone": "919847000000",
             "items": {"aksharathelicham": 1}, "delivery_method": "courier"}
    monkeypatch.setattr(book_bot._dbc, "get_book_order", lambda c: order)
    monkeypatch.setattr(book_bot._dbc, "book_amount_paid", lambda c: 100.0)
    monkeypatch.setattr(book_bot._dbc, "update_book_order", lambda *a, **k: True)
    monkeypatch.setattr(book_bot, "_send_text", lambda p, m: sent.append((p, m)))
    book_bot._after_payment_change("X")
    text = next(m for p, m in sent if p == "919847000000")
    assert "Balance ₹225" in text and "at purchase" not in text


def test_an_order_that_cannot_be_saved_alerts_instead_of_vanishing(monkeypatch):
    told = []
    monkeypatch.setattr(wb, "report", lambda check, ok, detail="", **k: told.append((check, ok, detail)))
    seen, row = _post(monkeypatch, GOOD, created=None)
    assert seen["status"] == 500 and not row
    saves = [t for t in told if t[0] == "webbook.save"]
    assert saves and saves[-1][1] is False
    # the alert has to carry enough to phone the customer back
    assert "Asha" in saves[-1][2] and "9847000000" in saves[-1][2]


# ── Step 2: the payment reference ────────────────────────────────────────────

def test_payment_ref_moves_the_order_to_review(monkeypatch):
    seen, row = _pay(monkeypatch, {"order_code": CODE, "payment_ref": "412345678901"})
    assert seen["status"] == 200
    assert row["status"] == "payment_review"
    assert row["payment_ref"] == "412345678901"
    assert row["payment_mode"] == "upi"


def test_a_payment_already_on_another_order_is_refused(monkeypatch):
    seen, row = _pay(monkeypatch, {"order_code": CODE, "payment_ref": "412345678901"},
                     existing="XTR-20261231-00000001")
    assert seen["status"] == 409 and not row


def test_unknown_or_non_web_orders_are_refused(monkeypatch):
    seen, row = _pay(monkeypatch, {"order_code": CODE, "payment_ref": "412345678901"}, order={})
    assert seen["status"] == 404 and not row
    seen, row = _pay(monkeypatch, {"order_code": "nonsense", "payment_ref": "412345678901"})
    assert seen["status"] == 400 and not row


def test_paying_twice_is_not_an_error_for_the_customer(monkeypatch):
    seen, row = _pay(monkeypatch, {"order_code": CODE, "payment_ref": "412345678901"},
                     order={"source": "website", "status": "payment_review",
                            "payment_ref": "412345678901", "items": {"aksharathelicham": 1}})
    assert seen["status"] == 200 and seen["already"] is True and not row


# ── The reference itself ─────────────────────────────────────────────────────

@pytest.mark.parametrize("pasted, want", [
    ("412345678901", "412345678901"),            # bare UTR
    (" 4123 4567 8901 ", "412345678901"),        # space-grouped, as GPay shows it
    ("4123-4567-8901", "412345678901"),          # hyphen-grouped
    ("UPI Ref No. 412345678901", "412345678901"),  # the whole label, pasted
    ("CICAGIT84PMJKQ", "CICAGIT84PMJKQ"),        # alphanumeric reference
    ("cicagit84pmjkq", "CICAGIT84PMJKQ"),        # lowercased by the keyboard
    ("T2401151230456789012", "T2401151230456789012"),
])
def test_references_people_actually_paste_are_accepted(pasted, want):
    assert wb.clean_payment_ref(pasted) == want


@pytest.mark.parametrize("junk", ["", "   ", "1234", "-", "n/a", "x" * 41])
def test_references_that_cannot_be_one_are_still_refused(junk):
    assert wb.clean_payment_ref(junk) == ""


# ── Refusals are never silent ────────────────────────────────────────────────

def test_a_run_of_refusals_raises_an_alert(monkeypatch):
    told = []
    monkeypatch.setattr(wb, "report", lambda check, ok, detail="", **k: told.append((ok, detail)))
    for _ in range(wb._REJECT_MIN_RUN):
        wb.note_outcome("payment_ref")
    assert told[-1][0] is False
    assert "refused" in told[-1][1]


def test_orders_getting_through_keep_the_check_healthy(monkeypatch):
    told = []
    monkeypatch.setattr(wb, "report", lambda check, ok, detail="", **k: told.append(ok))
    wb.note_outcome("payment_ref")
    for _ in range(4):
        wb.note_outcome("ok")
    assert told[-1] is True


def test_the_alert_does_not_borrow_anus_verifier_number(monkeypatch):
    """VERIFIER_PHONE is also the authorisation gate in
    book_bot.handle_verifier_reply: a message from that number is trusted to
    confirm payments, cancel orders and mark them delivered. The web-book alert
    must therefore have its own recipient, or repointing the alert would hand
    those powers over and strip them from Anu."""
    import book_bot
    assert wb.BOOK_ALERT_PHONE == "919446903907"
    assert wb.BOOK_ALERT_PHONE != book_bot.VERIFIER_PHONE
    # 919495706405 is the WABA sender and cannot be messaged from itself.
    assert wb.BOOK_ALERT_PHONE != "919495706405"


def test_the_alert_goes_to_the_book_alert_number(monkeypatch):
    sent = {}
    monkeypatch.setattr(wb, "report", lambda *a, **k: None)
    import whatsapp_notify
    monkeypatch.setattr(whatsapp_notify, "send_ops_alert",
                        lambda phone, summary, when, **k: sent.update(
                            phone=phone, summary=summary) or True)
    wb._alert_staff("XTR-20270101-AAAAAAAA",
                    {"name": "Asha", "copies": 2}, 600, "412345678901")
    assert sent["phone"] == wb.BOOK_ALERT_PHONE
    assert "412345678901" in sent["summary"] and "Rs 600 due" in sent["summary"]


def test_a_web_order_is_not_confirmed_until_paid_in_full(monkeypatch):
    import book_bot
    order = {"source": "website", "status": "partially_paid", "phone": "919847000000",
             "items": {"aksharathelicham": 1}, "delivery_method": "courier"}
    monkeypatch.setattr(book_bot._dbc, "get_book_order", lambda c: order)
    monkeypatch.setattr(book_bot._dbc, "book_amount_paid", lambda c: 100.0)
    assert book_bot.confirm_book_order("X")["error"] == "balance_due"


def test_new_title_shows_in_line_items():
    assert bc.line_items({"aksharathelicham": 1})[0]["line_total"] == 250.0
