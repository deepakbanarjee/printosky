"""Payment and order details read from forwarded screenshots and messages."""
import json
import sys
import types
from datetime import date

import pytest

import anu_parser
import book_bot as bb
import db_cloud
import payment_capture as pc

ANU, SHOP, CUST = bb.VERIFIER_PHONE, bb.SHOP_PHONE, "919876543210"
TODAY = date(2027, 1, 2)
UTR = "700212345678"            # 2 Jan 2027
CODE = "XTR-20270101-0A1B2C3D"


def shot(**kw):
    return {"kind": "payment", "amount": 325.0, "utr": UTR, "app_txn_id": None,
            "paid_at": "2 Jan 2027", "payer_name": "Priya", "payer_id": None,
            "payee_name": "PRINTOSKY", "payee_id": "msqr.printosky@sib", "app": "GPay",
            "pay_status": "success", "order_code": None, "order_text": None, **kw}


class DB:
    def __init__(self):
        self.orders, self.pays, self.caps, self.sessions = {}, {}, {}, {}

    def order(self, code=CODE, **kw):
        self.orders[code] = {"order_code": code, "phone": CUST, "contact_phone": None,
                             "name": "Priya", "status": "awaiting_payment", "amount_paid": 0,
                             "items": {"aksharathelicham": 1}, "books_total": 250.0,
                             "courier": 75.0, "grand_total": 325.0, "source": "whatsapp", **kw}
        return self.orders[code]

    # orders
    def get_book_order(self, c): return dict(self.orders.get(c) or {})
    def update_book_order(self, c, **f): self.orders[c].update(f); return True
    def payable_book_orders(self, limit=100):
        return [dict(o) for o in self.orders.values() if pc._still_owed(o)]
    def book_orders_by_phone_tail(self, t):
        return [dict(o) for o in self.orders.values() if o["phone"].endswith(t)]
    def find_book_order_by_payment_ref(self, r):
        return next((c for c, o in self.orders.items() if o.get("payment_ref") == r), "")
    def create_walk_in_order(self, code, name, phone, address, items, bt, courier, grand,
                             payment_mode="", status="", **kw):
        return dict(self.order(code, name=name, phone=phone, address=address, items=items,
                               books_total=bt, courier=courier, grand_total=grand,
                               status=status, **kw))

    # payments
    def add_book_payment(self, code, url):
        i = len(self.pays) + 1
        self.pays[i] = {"id": i, "order_code": code, "proof_url": url, "status": "pending"}
        return dict(self.pays[i])
    def get_book_payment(self, i): return dict(self.pays.get(i) or {})
    def get_book_payments(self, c): return [p for p in self.pays.values() if p["order_code"] == c]
    def verify_book_payment(self, i, a): self.pays[i].update(status="verified", amount=a)
    def reject_book_payment(self, i): self.pays[i]["status"] = "rejected"
    def book_amount_paid(self, c):
        return sum(p.get("amount") or 0 for p in self.get_book_payments(c)
                   if p["status"] == "verified")
    def upload_book_payment_proof(self, code, content, mime): return f"https://x/{code}.jpg"

    # captures
    def add_payment_capture(self, row):
        i = len(self.caps) + 1
        self.caps[i] = {"id": i, "state": "unmatched", "order_code": None,
                        "payment_id": None, **json.loads(json.dumps(row))}
        return dict(self.caps[i])
    def update_payment_capture(self, i, **f): self.caps[i].update(f); return True
    def get_payment_capture(self, i): return dict(self.caps.get(i) or {})
    def claim_payment_capture(self, i, frm, to):
        if self.caps[i]["state"] not in frm:
            return False
        self.caps[i]["state"] = to
        return True
    def find_captures_by_txn(self, txns):
        return [dict(c) for c in self.caps.values() if c["state"] != "dismissed"
                and (c.get("utr") in txns or c.get("app_txn_id") in txns)]

    # sessions
    def get_session(self, db, p): return dict(self.sessions.get(p) or {})
    def save_session(self, db, p, **f): self.sessions.setdefault(p, {}).update(f)


@pytest.fixture
def w(monkeypatch):
    db = DB()
    for n in dir(DB):
        if not n.startswith("_") and n != "order":
            monkeypatch.setattr(db_cloud, n, getattr(db, n))
    sent = []
    monkeypatch.setattr(bb, "_send_text", lambda p, m: sent.append((p, m, [])))
    monkeypatch.setattr(bb, "_send_buttons",
                        lambda p, m, b, header=None: sent.append((p, m, [x[0] for x in b])))
    monkeypatch.setattr(bb, "_send_list", lambda p, m, t, rows, header=None, section_title="":
                        sent.append((p, m, [r["id"] for r in rows])))
    qr = []
    # The teacher path now asks the customer to pay, so the suite must not let
    # a real QR reach Meta.
    monkeypatch.setattr(bb, "_send_qr",
                        lambda p, o, caption=None, amount=None:
                        qr.append((p, amount)) or True)
    monkeypatch.setattr(bb, "report", lambda *a, **k: None)
    monkeypatch.setattr(pc, "report", lambda *a, **k: None)
    monkeypatch.setattr(pc, "_odd_reference", lambda d, today=None: False)
    db.sent = sent
    db.qr = qr
    db.see = lambda d: monkeypatch.setattr(pc, "read_image", lambda c, m: dict(d))
    db.parse = lambda d: monkeypatch.setattr(anu_parser, "parse_order_message", lambda t: dict(d))
    return db


def send_image(who, caption=""):
    return bb.handle_staff_image(who, b"img", "image/jpeg", caption)


# ── text ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,amount,utr", [
    (f"Rs.325.00 credited to A/c XX1234 by priya@okaxis. UPI Ref No {UTR}", 325, UTR),
    (f"UPI Credit:INR 325.00 on 02-01-27 Info:UPI/SIB/{UTR}/Priya", 325, UTR),
    (UTR, None, UTR),
    ("9876543210 paid Rs 325", 325, None),
])
def test_payment_messages_are_read(text, amount, utr):
    d = pc.read_text(text)
    assert (d["amount"], d["utr"]) == (amount, utr)


@pytest.mark.parametrize("text", ["ok thanks", "9876543210", "919876543210",
                                  "9876543210 paid", "please call me at 5"])
def test_ordinary_chat_is_not_a_payment(text):
    assert pc.read_text(text) is None


# ── warnings ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("utr,odd", [
    (UTR, False), ("636512345678", False),              # 31 Dec 2026
    ("123456789101", True), ("233452378964", True), ("799912345678", True)])
def test_reference_date(utr, odd):
    assert pc._odd_reference({"utr": utr}, TODAY) is odd


def test_app_ids_and_made_up_words():
    assert not pc._odd_reference({"app_txn_id": "CICAGIT8WAXKAW"}, TODAY)
    assert not pc._odd_reference({"app_txn_id": "T2701021015123456789012"}, TODAY)
    assert pc._odd_reference({"app_txn_id": "HHHFGHJK"}, TODAY)


@pytest.mark.parametrize("change,says", [
    ({"payee_name": "OXYGEN STUDENTS", "payee_id": "bhqr.2323001A@sib"}, "Paid to OXYGEN"),
    ({"pay_status": "failed"}, "failed"),
    ({"amount": 100.0}, "₹100 but ₹325"),
    ({"utr": None}, "No transaction number"),
    ({"kind": "other"}, "not look like a payment"),
    ({"error": "x"}, "Could not read"),
])
def test_warnings(w, change, says):
    assert any(says in f for f in pc.check(shot(**change), 325, [], CODE))


def test_a_good_payment_has_no_warnings(w):
    assert pc.check(shot(), 325, [], CODE) == []
    assert pc.check(shot(payee_id="msqr.xxxxx@sib"), 325, [], CODE) == []


# ── customers ─────────────────────────────────────────────────────────────────

def test_customer_screenshot_details_reach_staff_and_are_stored(w):
    o = w.order()
    w.see(shot())
    lines = pc.capture_for_order(o, {"id": 9}, "customer", content=b"x", mime="image/jpeg")
    assert UTR in lines and "⚠️" not in lines
    c = w.caps[1]
    assert (c["utr"], c["payment_id"], c["state"]) == (UTR, 9, "matched")


def test_same_transaction_on_two_orders_is_flagged(w):
    w.see(shot())
    pc.capture_for_order(w.order(), {"id": 1}, "customer", content=b"x")
    other = w.order("XTR-20270102-FFFFFFFF", phone="918888888888")
    assert f"already on order {CODE}" in pc.capture_for_order(
        other, {"id": 2}, "customer", content=b"x")


def test_typed_reference_does_not_clash_with_itself(w):
    o = w.order(payment_ref=UTR)
    assert "⚠️" not in pc.capture_for_order(o, {"id": 1}, "website", text=UTR)


def test_capture_failure_never_stops_the_payment(w, monkeypatch):
    monkeypatch.setattr(pc, "read_image", lambda c, m: 1 / 0)
    assert pc.capture_for_order(w.order(), {"id": 1}, "customer", content=b"x") == ""


def test_bank_message_before_the_screenshot_is_joined_up(w):
    w.order()
    assert bb.handle_verifier_reply(SHOP, f"Rs.325.00 credited. UPI Ref No {UTR}")
    w.see(shot())
    lines = pc.capture_for_order(w.orders[CODE], {"id": 4}, "customer", content=b"x")
    assert "Printosky already forwarded" in lines
    assert (w.caps[1]["state"], w.caps[1]["payment_id"]) == ("matched", 4)


# ── forwarded payments ────────────────────────────────────────────────────────

@pytest.mark.parametrize("who", [ANU, SHOP])
def test_forward_with_order_code_goes_to_that_order(w, who):
    w.order()
    w.see(shot(order_code="XTR202701010A1B2C3D"))       # as it appears in a UPI note
    assert send_image(who)
    to, msg, ids = w.sent[-1]
    assert to == who and UTR in msg and ids == ["pf_1", "pp_1", "pr_1"]
    assert w.orders[CODE]["status"] == "payment_review"
    assert w.caps[1]["payment_id"] == 1


def test_shop_says_received_and_the_order_is_confirmed(w):
    w.order()
    w.see(shot(order_code=CODE))
    send_image(SHOP)
    assert bb.handle_verifier_reply(SHOP, "pf_1")
    assert w.orders[CODE]["status"] == "confirmed"
    assert any(p == CUST for p, *_ in w.sent)           # the customer is told
    assert not any(p == ANU for p, *_ in w.sent)        # replies go to whoever acted


def test_shop_part_payment(w):
    w.order()
    w.see(shot(order_code=CODE))
    send_image(SHOP)
    bb.handle_verifier_reply(SHOP, "pp_1")
    assert bb.handle_verifier_reply(SHOP, "100")
    assert w.orders[CODE]["status"] == "partially_paid" and w.pays[1]["amount"] == 100


def test_same_payment_from_customer_and_shop_counts_once(w):
    o = w.order()
    pay = w.add_book_payment(CODE, "u")
    w.see(shot())
    pc.capture_for_order(o, pay, "customer", content=b"x")
    send_image(SHOP)
    assert len(w.pays) == 1 and w.sent[-1][2][0] == "pf_1"
    bb.handle_verifier_reply(SHOP, "pf_1")
    send_image(ANU)
    assert len(w.pays) == 1 and "already counted" in w.sent[-1][1]


def test_amount_alone_never_picks_the_order(w):
    w.order()
    w.see(shot())
    send_image(ANU)
    assert not w.pays
    assert w.sent[-1][2] == [f"capm_1_{CODE}", "capn_1"]
    bb.handle_verifier_reply(ANU, f"capm_1_{CODE}")
    assert w.caps[1]["order_code"] == CODE and len(w.pays) == 1
    bb.handle_verifier_reply(ANU, f"capm_1_{CODE}")     # a second tap
    assert len(w.pays) == 1 and "already dealt with" in w.sent[-1][1]


def test_phone_in_the_caption_finds_the_order(w):
    w.order()
    w.see(shot())
    send_image(SHOP, caption="98765 43210")
    assert w.caps[1]["order_code"] == CODE


def test_payment_for_a_packed_order_changes_nothing(w):
    w.order(status="confirmed")
    w.see(shot(order_code=CODE))
    send_image(ANU)
    assert w.orders[CODE]["status"] == "confirmed" and not w.pays
    assert w.caps[1]["order_code"] == CODE


def test_no_order_waiting_keeps_it_for_admin(w):
    w.see(shot())
    send_image(ANU)
    assert w.caps[1]["state"] == "unmatched" and "Payments not matched" in w.sent[-1][1]


def test_unreadable_picture_is_kept_and_said_so(w):
    w.see({"error": "timeout"})
    assert send_image(SHOP)
    assert w.caps[1]["kind"] == "unreadable" and "could not read" in w.sent[-1][1]


def test_a_picture_to_print_is_left_alone(w):
    w.see(shot(kind="other"))
    assert send_image(SHOP) is False
    assert not w.caps and not w.sent


def test_shop_chat_is_left_alone(w):
    for t in ("hi", "what time do you open", "325"):
        assert bb.handle_verifier_reply(SHOP, t) is False


def test_anu_order_text_that_mentions_money_stays_an_order(w, monkeypatch):
    got = []
    monkeypatch.setattr(bb, "_handle_anu_freeform", got.append)
    bb.handle_verifier_reply(ANU, "Bincy 9876543210 1 copy paid Rs 325")
    bb.handle_verifier_reply(ANU, "Bincy, Anchal 691306, 9876543210, paid Rs 325")
    assert len(got) == 2 and not w.caps


# ── forwarded orders ──────────────────────────────────────────────────────────

ORDER = {"is_order": True, "name": "Sheeja", "phone": "9446708675", "address": "Anchal",
         "pincode": "691306", "copies": 2, "books": []}


def test_shop_order_waits_for_payment(w):
    w.see(shot(kind="order", order_text="Sheeja..."))
    w.parse(ORDER)
    send_image(SHOP)
    assert w.sent[-1][2] == ["capo_1", "capx_1"] and not w.orders
    assert "does not name the book" in w.sent[-1][1] and "commission" not in w.sent[-1][1]
    bb.handle_verifier_reply(SHOP, "capo_1")
    bb.handle_verifier_reply(SHOP, "capo_1")            # double tap
    (o,) = w.orders.values()
    assert (o["status"], o["phone"], o["items"]) == (
        "awaiting_payment", "919446708675", {"aksharathelicham": 2})


def test_anu_order_still_prints_but_asks_for_the_money(w):
    """It ships on Divya's word, and no longer reads as paid while it waits.

    'confirmed' means the money is in. Stamping it here wrote off the whole
    amount as revenue and nobody was ever asked to pay; an unpaid balance now
    comes off Divya's commission on the settlement statement instead.
    """
    w.see(shot(kind="order", order_text="Sheeja..."))
    w.parse(ORDER)
    send_image(ANU)
    bb.handle_verifier_reply(ANU, "capo_1")
    (o,) = w.orders.values()
    assert o["status"] == "awaiting_payment" and o["source"] == "divya"
    assert w.qr == [(o["phone"], o["grand_total"])]   # the customer was asked


def test_order_and_payment_in_one_picture(w):
    w.see(shot(kind="both", amount=650.0, order_text="Sheeja..."))
    w.parse(ORDER)
    send_image(SHOP)
    bb.handle_verifier_reply(SHOP, "capo_1")
    (o,) = w.orders.values()
    assert o["status"] == "payment_review"
    assert w.caps[1]["order_code"] == o["order_code"] and w.sent[-1][2][0] == "pf_1"


def test_two_order_pictures_stay_two_orders(w):
    w.see(shot(kind="order", order_text="a"))
    w.parse(ORDER)
    send_image(SHOP)
    w.parse({**ORDER, "name": "Bincy"})
    send_image(SHOP)
    bb.handle_verifier_reply(SHOP, "capo_1")
    bb.handle_verifier_reply(SHOP, "capo_2")
    assert sorted(o["name"] for o in w.orders.values()) == ["Bincy", "Sheeja"]


def test_missing_phone_is_asked_for_and_answered(w):
    w.see(shot(kind="order", order_text="Sheeja Anchal 691306"))
    w.parse({**ORDER, "phone": ""})
    send_image(SHOP)
    assert "phone number" in w.sent[-1][1]
    w.parse({**ORDER, "books": [{"title": "aksharathelicham", "qty": 2}], "book_explicit": True})
    assert bb.handle_verifier_reply(SHOP, "9446708675")
    bb.handle_verifier_reply(SHOP, "aok")
    (o,) = w.orders.values()
    assert o["status"] == "awaiting_payment"


# ── the reader ────────────────────────────────────────────────────────────────

def _fake_sdk(monkeypatch, stop="end_turn", text=None, seen=None):
    def create(**kw):
        (seen if seen is not None else {}).update(kw)
        return types.SimpleNamespace(
            stop_reason=stop, usage=types.SimpleNamespace(input_tokens=1, output_tokens=1),
            content=[types.SimpleNamespace(type="thinking"),
                     types.SimpleNamespace(type="text", text=text or json.dumps(
                         shot(utr="7002 1234 5678")))])
    client = types.SimpleNamespace(beta=types.SimpleNamespace(
        messages=types.SimpleNamespace(create=create)))
    monkeypatch.setitem(sys.modules, "anthropic",
                        types.SimpleNamespace(Anthropic=lambda **k: client))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setattr(db_cloud, "log_llm_cost", lambda *a, **k: None)
    monkeypatch.setattr(pc, "report", lambda *a, **k: None)


def test_reader_returns_clean_details(monkeypatch):
    seen = {}
    _fake_sdk(monkeypatch, seen=seen)
    assert pc.read_image(b"x", "image/jpg; codecs=x")["utr"] == UTR
    assert seen["messages"][0]["content"][0]["source"]["media_type"] == "image/jpeg"


@pytest.mark.parametrize("kw", [{"stop": "refusal"}, {"stop": "max_tokens"}, {"text": "{"}])
def test_reader_failures_are_said_not_guessed(monkeypatch, kw):
    _fake_sdk(monkeypatch, **kw)
    assert set(pc.read_image(b"x", "image/png")) == {"error"}


def test_a_late_payment_on_a_shipped_teacher_order_is_counted(w):
    """It shipped on Divya's word; paying late must still reach book_payments.

    Noted-but-not-counted was the old behaviour, and it left the balance to be
    recovered from her commission for money the customer had actually sent.
    """
    o = w.order(status="dispatched", source="divya", amount_paid=0)
    w.see(shot(order_code=CODE))
    send_image(ANU)
    assert w.caps[1]["order_code"] == CODE
    assert [p["order_code"] for p in w.pays.values()] == [CODE]   # a real payment row
    assert w.orders[CODE]["status"] == "dispatched"               # still shipped
    assert w.sent[-1][2][0] == "pf_1"                             # Anu asked Full/Part


def test_a_shipped_order_with_nothing_owing_is_only_noted(w):
    o = w.order(status="delivered", source="divya", amount_paid=325.0)
    w.see(shot(order_code=CODE))
    send_image(ANU)
    assert not w.pays                                    # nothing to add
    assert "nothing else changes" in w.sent[-1][1]
