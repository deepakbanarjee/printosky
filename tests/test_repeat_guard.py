"""A customer is never sent the same message twice, and is never left in
silence because of it: they get the Printosky number and staff are told."""
import os
import sys
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import repeat_guard as rg  # noqa: E402
import whatsapp_notify as wn  # noqa: E402
from customer_contact import CONTACT_LINE, HANDOFF_TEXT  # noqa: E402

CUST = "919812345678"
ANU = "919072034907"
MENU = "Hi! How can we help?"


class FakeDB:
    """conversation_log and processed_webhooks, with a real primary key."""

    def __init__(self):
        self.log, self.claims, self.clock = [], set(), None
        self.broken = False
        self.now = datetime.now(timezone.utc) - timedelta(minutes=50)

    def add(self, phone, direction, body, **_):
        self.now += timedelta(seconds=1)
        self.log.append({"id": len(self.log) + 1, "phone": phone, "body": body,
                         "direction": direction, "created_at": self.now.isoformat()})

    def wait(self, **kw):
        self.now += timedelta(**kw)

    def table(self, name):
        return _Query(self, name)


class _Query:
    def __init__(self, db, name):
        self.db, self.name, self.f, self.op, self.row = db, name, {}, "select", None

    def select(self, *_): return self
    def order(self, *_, **__): return self
    def limit(self, *_): return self
    def gte(self, *_): return self
    def eq(self, k, v): self.f[k] = v; return self
    def insert(self, row): self.op, self.row = "insert", row; return self
    def delete(self): self.op = "delete"; return self

    def execute(self):
        if self.db.broken:
            raise RuntimeError("supabase down")
        data = []
        if self.op == "insert":
            if self.row["event_id"] in self.db.claims:
                raise RuntimeError("23505 duplicate key value")
            self.db.claims.add(self.row["event_id"])
        elif self.op == "delete":
            self.db.claims.discard(self.f["event_id"])
        else:
            data = [r for r in reversed(self.db.log) if r["phone"] == self.f["phone"]]
        return type("R", (), {"data": data})()


@pytest.fixture
def world(monkeypatch):
    """Real _send / guard / handoff; only Meta and the database are fake."""
    import db_cloud
    from routing import handoff
    db = FakeDB()
    db.out, db.alerts, db.flags, db.meta_ok = [], [], [], True

    def meta(phone, message):
        if not db.meta_ok:
            return False
        db.out.append((phone, message))
        db.add(phone, "outbound", message)
        return True

    monkeypatch.setenv("SUPABASE_URL", "https://example.invalid")
    monkeypatch.setattr(db_cloud, "_client", lambda: db)
    monkeypatch.setattr(wn, "_send_meta", meta)
    monkeypatch.setattr(wn, "_post_interactive_raw", lambda p, i, t: meta(p, t))
    monkeypatch.setattr(wn, "send_staff_alert", lambda m: db.alerts.append(m) or True)
    monkeypatch.setattr(handoff, "mark_needs_human", db.flags.append)
    monkeypatch.setattr(rg, "_lookup_failed", False)
    return db


def says(db, text, *answers, tap=False):
    """One customer message, logged the way api/index.py logs it."""
    before = len(db.out)
    if tap:
        db.add(CUST, "inbound", text)
    with rg.customer_turn(CUST, None if tap else text):
        for a in answers:
            wn._send(CUST, a)
    if not tap:
        db.add(CUST, "inbound", text)
    db.wait(minutes=1)
    return [m for _, m in db.out[before:]]


class TestAnsweringACustomer:
    def test_a_second_hi_does_not_bring_a_second_menu(self, world):
        assert says(world, "hi", MENU) == [MENU]
        assert says(world, "hi", MENU) == []
        assert not world.alerts

    def test_not_understood_twice_gives_the_number_and_tells_staff_once(self, world):
        says(world, "hi", MENU)
        assert says(world, "is the shop near the temple", MENU) == [HANDOFF_TEXT]
        assert len(world.alerts) == 1 and world.flags == [CUST]
        # and it never starts alternating menu / number / menu / number
        for q in ("hello??", "please tell", "anyone there"):
            assert says(world, q, MENU) == []
        assert len(world.alerts) == 1

    def test_a_repeat_next_to_something_new_is_just_dropped(self, world):
        says(world, "a", "pick one")
        assert says(world, "b", "pick one", "that is ₹300") == ["that is ₹300"]
        assert not world.alerts

    def test_editing_an_order_twice_reopens_the_edit_menu(self, world):
        for name in ("Priya", "Priya K"):
            assert says(world, "Edit", "what to edit?", tap=True) == ["what to edit?"]
            assert says(world, "Name", "type the name", tap=True) == ["type the name"]
            assert says(world, name, f"summary {name}") == [f"summary {name}"]

    def test_next_day_the_menu_comes_again(self, world):
        says(world, "hi", MENU)
        for r in world.log:
            r["created_at"] = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        assert says(world, "hi", MENU) == [MENU]

    def test_the_handoff_text_goes_once_even_if_asked_for_again(self, world):
        assert says(world, "human", HANDOFF_TEXT) == [HANDOFF_TEXT]
        says(world, "books", "book list")
        assert says(world, "human", HANDOFF_TEXT) == []

    def test_a_second_screenshot_is_quiet(self, world):
        with rg.customer_turn(CUST):
            wn._send(CUST, "got it")
        world.add(CUST, "inbound", "[image]")
        with rg.customer_turn(CUST):
            wn._send(CUST, "got it")
        assert [m for _, m in world.out] == ["got it"] and not world.alerts

    def test_a_file_counts_as_an_answer(self, world):
        says(world, "qr", "pay buttons")
        with rg.customer_turn(CUST, "qr"):
            rg.mark_sent(CUST)                 # send_file delivered the QR
            wn._send(CUST, "pay buttons")
        assert len(world.out) == 1 and not world.alerts


class TestUnprompted:
    def test_not_sent_again_until_they_write(self, world):
        wn._send(CUST, "did you still want the books?")
        world.wait(hours=3)
        assert wn._send(CUST, "did you still want the books?") is True
        assert len(world.out) == 1

    def test_a_second_rejected_screenshot_is_still_told(self, world):
        """Anu's tap runs inside HER turn; the customer must hear each verdict."""
        for _ in range(2):
            with rg.customer_turn(ANU):
                wn._send(CUST, "could not verify")
            world.add(CUST, "inbound", "[image]")
        assert len(world.out) == 2


class TestSendLayer:
    def test_two_handlers_at_the_same_instant_send_one(self, world, monkeypatch):
        """Neither sees the other in the log. Over 50 real repeats were this."""
        monkeypatch.setattr(rg, "_recent", lambda p: [])
        first, second = rg.before_send(CUST, MENU), rg.before_send(CUST, MENU)
        assert first is not None and second is None

    def test_a_failed_send_can_be_tried_again(self, world):
        world.meta_ok = False
        assert wn._send(CUST, "hello") is False
        world.meta_ok = True
        assert wn._send(CUST, "hello") is True and len(world.out) == 1

    def test_buttons_are_guarded_too(self, world):
        for _ in range(2):
            wn.send_buttons(CUST, "ok?", [("y", "Yes")])
        assert len(world.out) == 1

    def test_staff_get_every_alert(self, world):
        wn._send(ANU, "x"); wn._send(ANU, "x")
        assert len(world.out) == 2

    def test_what_a_person_typed_always_goes(self, world):
        wn._send(CUST, "ok")
        with rg.repeats_ok():
            wn._send(CUST, "ok")
        assert len(world.out) == 2

    def test_long_messages_that_differ_at_the_end_are_different(self, world):
        wn._send(CUST, "a" * 900 + "1"); wn._send(CUST, "a" * 900 + "2")
        assert len(world.out) == 2

    def test_if_the_check_breaks_the_message_goes_and_it_is_reported(self, world, monkeypatch):
        import ops_watchdog
        told = []
        monkeypatch.setattr(ops_watchdog, "report", lambda c, ok, d="": told.append((c, ok)))
        world.broken = True
        assert wn._send(CUST, "hello") is True and len(world.out) == 1
        world.broken = False
        wn._send(CUST, "hello again")
        assert told == [("whatsapp.repeat_guard", False), ("whatsapp.repeat_guard", True)]


def test_the_contact_texts_say_what_the_shop_asked_for():
    for text in (CONTACT_LINE, HANDOFF_TEXT):
        assert "94469 03907" in text and "9 am to 5 pm" in text
        assert "WhatsApp" in text and "any time" in text and "working hours" in text


def test_the_audit_still_sees_a_customer_waiting_for_a_person():
    from db_cloud import _is_handoff_ack
    assert _is_handoff_ack(HANDOFF_TEXT)


def test_webhook_marks_each_kind_of_message_as_a_turn():
    """Without the turn every reply is judged by the unprompted rule."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "api", "index.py"),
               encoding="utf-8").read()
    assert src.count("with customer_turn(sender, text):") == 1
    assert src.count("with customer_turn(sender):") == 2
