# -*- coding: utf-8 -*-
"""Typing a title must do what the menu does.

The three older titles left the menu on 2027-01-01, but the typed paths kept
their own lists: "Aksharamrutham 1 copy" still produced a confirmable order for
a book that cannot be supplied, and "Aksharathelicham" was not recognised at all.
"""
import json

import pytest

import anu_parser
import book_bot
import book_catalog as bc
from tests.test_book_bot import PHONE, _mk_pay_order, fake  # noqa: F401

ANU = book_bot.VERIFIER_PHONE
FORWARD = {"is_order": True, "name": "Sheeja", "phone": "9446708675",
           "address": "Anchal", "pincode": "691306", "copies": 2}


def _llm(monkeypatch, **extra):
    monkeypatch.setattr(book_bot.anu_parser, "parse_order_message",
                        lambda raw: {**FORWARD, **extra})


@pytest.fixture
def buttons(monkeypatch):
    sent = []
    monkeypatch.setattr(book_bot, "_send_buttons",
                        lambda p, body, b, header=None: sent.append((body, [i for i, _ in b])) or True)
    return sent


# ── customers ─────────────────────────────────────────────────────────────────

@pytest.mark.integration
@pytest.mark.parametrize("text", ["Aksharamrutham 1 copy", "easy english", "hindi book venam"])
def test_a_withdrawn_title_is_named_and_never_ordered(fake, text):
    db, sent = fake
    assert book_bot.maybe_handle_book("91700", text) is not None
    assert book_bot.WITHDRAWN_TITLE_REPLY in sent["text"]
    order = db.get_active_book_order("91700")
    assert not (order.get("items") or {})


@pytest.mark.integration
def test_a_print_message_naming_a_language_is_left_alone(fake):
    """The line is shared with printing: 'english notes' is not about a book."""
    _, sent = fake
    assert book_bot._maybe_book_enquiry("91701", "english notes print", None) is None
    assert sent["text"] == []


@pytest.mark.unit
@pytest.mark.parametrize("text", ["aksharathelicham", "അക്ഷരത്തെളിച്ചം വേണം"])
def test_the_title_on_sale_starts_the_book_flow(text):
    assert book_bot.is_book_trigger(text)


@pytest.mark.integration
@pytest.mark.parametrize("text,copies", [
    ("I paid for the aksharathelicham book", 1),    # names it; does not ask for more
    ("one more aksharathelicham", 2),
])
def test_naming_the_book_already_ordered_does_not_add_a_copy(fake, monkeypatch, text, copies):
    db, _ = fake
    monkeypatch.setattr(book_bot, "_llm_parse_books", lambda t: {"aksharathelicham": 1})
    order = _mk_pay_order(db, {"aksharathelicham": 1})
    book_bot.resolve_stuck_message(PHONE, text, order)
    assert db.orders["R1"]["items"] == {"aksharathelicham": copies}


# ── the teacher's forwards ────────────────────────────────────────────────────

@pytest.mark.unit
def test_every_list_anu_sees_offers_only_what_is_on_sale():
    assert [i for i, _ in book_bot._BOOK_BUTTONS] == [f"abook_{k}" for k in bc.BOOK_KEYS]
    assert "Aksharathelicham" in book_bot.ANU_TEMPLATE
    for old in ("Aksharamrutham", "Vidyamrut", "Easy English"):
        assert old not in book_bot.ANU_TEMPLATE


@pytest.mark.unit
def test_the_template_we_send_anu_parses():
    filled = (book_bot.ANU_TEMPLATE.replace("<customer name>", "Sheeja")
              .replace("<10-digit number>", "9446708675")
              .replace("<full address + PIN>", "Anchal 691306").replace("<qty>", "2"))
    parsed = bc.parse_anu_order(filled)
    assert parsed["ok"], parsed["errors"]
    assert parsed["items"] == {"aksharathelicham": 2}


@pytest.mark.unit
def test_the_model_can_name_every_title():
    enum = anu_parser._TOOL["input_schema"]["properties"]["books"]["items"]["properties"]["title"]["enum"]
    assert set(enum) == set(bc.ITEM_KEYS)
    for key in bc.ITEM_KEYS:
        assert f'"{key}"' in anu_parser._PROMPT


@pytest.mark.integration
def test_a_forward_with_no_book_named_can_be_saved_as_the_new_edition(fake, buttons, monkeypatch):
    db, _ = fake
    _llm(monkeypatch, books=[], book_explicit=False)
    book_bot._handle_anu_freeform("Sheeja, Anchal 691306, 9446708675, 2 copy")
    assert buttons[-1][1] == ["abook_aksharathelicham"]
    book_bot._handle_anu_freeform("abook_aksharathelicham")
    staged = json.loads(db.sessions[ANU]["saved_json"])["order"]
    assert staged["items"] == {"aksharathelicham": 2}


@pytest.mark.integration
def test_a_forward_naming_a_withdrawn_title_asks_then_settles_on_her_tap(fake, buttons, monkeypatch):
    """The raw text still names the old title after she taps, so the tap has to
    win or she is asked the same question for ever."""
    db, _ = fake
    _llm(monkeypatch, books=[{"title": "malayalam", "qty": 2}], book_explicit=True)
    book_bot._handle_anu_freeform("Sheeja, Anchal 691306, 9446708675, Aksharamrutham 2")
    assert "no longer available" in buttons[-1][0]
    assert db.sessions[ANU]["step"] == "anu_intake"
    book_bot._handle_anu_freeform("abook_aksharathelicham")
    staged = json.loads(db.sessions[ANU]["saved_json"])["order"]
    assert staged["items"] == {"aksharathelicham": 2}


@pytest.mark.integration
def test_an_old_button_still_on_her_phone_is_refused(fake, buttons):
    db, _ = fake
    book_bot._handle_anu_freeform("abook_malayalam")
    assert "no longer available" in buttons[-1][0]
    assert (db.sessions.get(ANU) or {}).get("step") != "anu_staged"
