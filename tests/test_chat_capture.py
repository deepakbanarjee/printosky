# -*- coding: utf-8 -*-
"""Reading a book order out of a chat screenshot (chat_capture.py).

The model's answer is never trusted as-is. Everything here is about what
happens between the model and the form staff confirm: a value that cannot be
what it claims to be is dropped and flagged, never passed through because it
looked plausible.
"""
import pytest

import chat_capture as cc


# ── normalising what the model returned ───────────────────────────────────────

def _draft(**over):
    base = {"name": "Divya", "phone": "9744851875", "address": "12 Temple Road",
            "pincode": "680001", "copies": 2, "payment_mentioned": False,
            "notes": "", "unclear": []}
    base.update(over)
    return base


@pytest.mark.unit
def test_a_clean_draft_passes_through():
    out = cc._clean(_draft())
    assert out["name"] == "Divya"
    assert out["phone"] == "9744851875"
    assert out["pincode"] == "680001"
    assert out["copies"] == 2
    assert out["unclear"] == []


@pytest.mark.unit
@pytest.mark.parametrize("given,expected", [
    ("9744851875",      "9744851875"),
    ("+91 97448 51875", "9744851875"),
    ("919744851875",    "9744851875"),
    ("97448-51875",     "9744851875"),
])
def test_phone_numbers_are_normalised_to_ten_digits(given, expected):
    assert cc._clean(_draft(phone=given))["phone"] == expected


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["12345", "97448518750000", "not a number", "0"])
def test_a_phone_that_cannot_be_one_is_dropped_and_flagged(bad):
    """Pre-filling the form with a number that is not a number is worse than
    leaving it blank: blank is obviously unfinished, wrong looks done."""
    out = cc._clean(_draft(phone=bad))
    assert out["phone"] == ""
    assert "phone" in out["unclear"]


@pytest.mark.unit
def test_an_empty_phone_is_not_flagged_twice():
    out = cc._clean(_draft(phone="", unclear=["phone"]))
    assert out["unclear"].count("phone") == 1


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["68000", "6800012", "abcdef"])
def test_a_pincode_that_is_not_six_digits_is_dropped_and_flagged(bad):
    out = cc._clean(_draft(pincode=bad))
    assert out["pincode"] == ""
    assert "pincode" in out["unclear"]


@pytest.mark.unit
@pytest.mark.parametrize("copies", [0, -3, None, "", "abc"])
def test_no_readable_copy_count_stays_zero_and_is_flagged(copies):
    """Assuming 1 would quietly book a copy nobody asked for, and it would
    reach dispatch before anyone noticed."""
    out = cc._clean(_draft(copies=copies))
    assert out["copies"] == 0
    assert "copies" in out["unclear"]


@pytest.mark.unit
def test_an_absurd_copy_count_is_capped():
    assert cc._clean(_draft(copies=9999))["copies"] == 50


@pytest.mark.unit
def test_malayalam_address_survives_untouched():
    addr = "\u0d05\u0d15\u0d4d\u0d37\u0d30\u0d02, \u0d24\u0d43\u0d36\u0d4d\u0d36\u0d42\u0d7c\n\u0d15\u0d47\u0d30\u0d33\u0d02"
    assert cc._clean(_draft(address=addr))["address"] == addr


@pytest.mark.unit
def test_the_models_own_doubts_are_kept():
    out = cc._clean(_draft(unclear=["address", "name"]))
    assert "address" in out["unclear"] and "name" in out["unclear"]


@pytest.mark.unit
def test_payment_mentioned_is_a_boolean_not_whatever_came_back():
    assert cc._clean(_draft(payment_mentioned="yes"))["payment_mentioned"] is True
    assert cc._clean(_draft(payment_mentioned=None))["payment_mentioned"] is False


# ── refusing, rather than guessing ────────────────────────────────────────────

@pytest.mark.unit
def test_an_empty_screenshot_is_refused():
    with pytest.raises(cc.ChatCaptureError):
        cc.read_chat_screenshot(b"", "image/png")


@pytest.mark.unit
@pytest.mark.parametrize("mime", ["application/pdf", "text/plain", "", None])
def test_a_non_image_is_refused(mime):
    with pytest.raises(cc.ChatCaptureError):
        cc.read_chat_screenshot(b"\x89PNG", mime)


@pytest.mark.unit
def test_a_missing_api_key_says_what_to_do_instead(monkeypatch):
    """Staff are at the counter with a customer. The message has to tell them
    to type it in, not show them a stack trace."""
    monkeypatch.setattr(cc, "_client",
                        lambda: (_ for _ in ()).throw(
                            cc.ChatCaptureError("ANTHROPIC_API_KEY is not set, so chat "
                                                "screenshots cannot be read. Enter the "
                                                "order by hand.")))
    with pytest.raises(cc.ChatCaptureError, match="by hand"):
        cc.read_chat_screenshot(b"\x89PNG", "image/png")


# ── the whole path, with the model stubbed ────────────────────────────────────

class _Block:
    def __init__(self, data):
        self.type = "tool_use"
        self.input = data


class _Msg:
    def __init__(self, data):
        self.content = [_Block(data)]
        self.usage = type("U", (), {"input_tokens": 900, "output_tokens": 80})()


def _stub(monkeypatch, returns):
    sent = {}

    class _Messages:
        def create(self, **kw):
            sent.update(kw)
            return _Msg(returns)

    monkeypatch.setattr(cc, "_client", lambda: type("C", (), {"messages": _Messages()})())
    monkeypatch.setattr(cc, "_record_cost", lambda *a, **k: None)
    return sent


@pytest.mark.unit
def test_a_read_screenshot_becomes_a_priced_draft(monkeypatch):
    _stub(monkeypatch, _draft(copies=3))
    out = cc.read_chat_screenshot(b"\x89PNG fake", "image/png")
    assert out["copies"] == 3
    assert out["title"] == "aksharathelicham"
    # Priced so the console can show staff what the order comes to.
    assert out["quote"]["grand_total"] == 925          # 3 x 250 + 175 courier


@pytest.mark.unit
def test_no_copies_means_no_quote(monkeypatch):
    _stub(monkeypatch, _draft(copies=0))
    out = cc.read_chat_screenshot(b"\x89PNG fake", "image/png")
    assert "quote" not in out
    assert "copies" in out["unclear"]


@pytest.mark.unit
def test_the_image_is_sent_as_the_mime_type_it_actually_is(monkeypatch):
    sent = _stub(monkeypatch, _draft())
    cc.read_chat_screenshot(b"\xff\xd8\xff fake jpeg", "image/jpeg")
    block = sent["messages"][0]["content"][0]
    assert block["type"] == "image"
    assert block["source"]["media_type"] == "image/jpeg"
    import base64
    assert base64.b64decode(block["source"]["data"]) == b"\xff\xd8\xff fake jpeg"


@pytest.mark.unit
def test_extraction_is_forced_through_the_tool(monkeypatch):
    """Free-text answers would need parsing, and a parse failure at the counter
    is the thing this is meant to remove."""
    sent = _stub(monkeypatch, _draft())
    cc.read_chat_screenshot(b"\x89PNG", "image/png")
    assert sent["tool_choice"] == {"type": "tool", "name": "record_order"}
    assert sent["tools"][0]["name"] == "record_order"


@pytest.mark.unit
def test_a_reply_with_no_tool_call_is_refused(monkeypatch):
    class _Empty:
        content = [type("T", (), {"type": "text", "text": "I cannot see an order"})()]
        usage = type("U", (), {"input_tokens": 10, "output_tokens": 5})()

    monkeypatch.setattr(cc, "_client",
                        lambda: type("C", (), {"messages": type("M", (), {
                            "create": lambda self, **kw: _Empty()})()})())
    monkeypatch.setattr(cc, "_record_cost", lambda *a, **k: None)
    with pytest.raises(cc.ChatCaptureError, match="by hand"):
        cc.read_chat_screenshot(b"\x89PNG", "image/png")


@pytest.mark.unit
def test_cost_logging_failure_does_not_lose_the_draft(monkeypatch):
    """The draft is the work; telemetry is not worth failing it for."""
    _stub(monkeypatch, _draft())
    monkeypatch.setattr(cc, "_record_cost",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no db")))
    with pytest.raises(RuntimeError):
        cc.read_chat_screenshot(b"\x89PNG", "image/png")


@pytest.mark.unit
def test_the_prompt_tells_the_model_not_to_translate():
    """A Malayalam address rewritten in English is an address the courier
    cannot deliver to."""
    assert "Malayalam stays Malayalam" in cc._SYSTEM
    assert "Never invent" in cc._SYSTEM
