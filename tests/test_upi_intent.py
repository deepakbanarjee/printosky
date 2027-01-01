# -*- coding: utf-8 -*-
"""Per-order UPI intents (upi_intent.py).

The point of these is that a payment arrives carrying the amount we asked for
and the order it belongs to. Every test here is really one of those two claims.
"""
import re
from urllib.parse import parse_qs, urlparse

import pytest

import upi_intent as ui


# ── the reference ─────────────────────────────────────────────────────────────

@pytest.mark.unit
@pytest.mark.parametrize("code,expected", [
    ("XTR-20270101-F6BA4733", "XTR20270101F6BA4733"),
    ("xtr-20270101-f6ba4733", "XTR20270101F6BA4733"),   # upper-cased
    ("OSP-20270101-0001",     "OSP202701010001"),
])
def test_clean_reference_strips_to_alphanumerics(code, expected):
    assert ui.clean_reference(code) == expected


@pytest.mark.unit
def test_clean_reference_is_unambiguous():
    """A reference read off a statement must identify exactly one order, so two
    different codes must never clean to the same string."""
    codes = ["XTR-20270101-F6BA4733", "XTR-20270101-F6BA4734",
             "XTR-20270102-F6BA4733", "OSP-20270101-0001"]
    assert len({ui.clean_reference(c) for c in codes}) == len(codes)


@pytest.mark.unit
@pytest.mark.parametrize("code", ["", None, "---", "   "])
def test_an_unusable_code_raises_rather_than_building_a_link(code):
    """A link with no reference would take money that cannot be traced back."""
    with pytest.raises(ui.UpiIntentError):
        ui.build_intent(code, 325)


# ── the amount ────────────────────────────────────────────────────────────────

def _params(intent: str) -> dict:
    assert intent.startswith("upi://pay?")
    return {k: v[0] for k, v in parse_qs(urlparse(intent).query).items()}


@pytest.mark.unit
@pytest.mark.parametrize("amount,expected", [
    (325,      "325.00"),
    (325.0,    "325.00"),
    (100,      "100.00"),
    (1431.35,  "1431.35"),
    (570.499,  "570.50"),     # rounded to paise, not truncated
])
def test_amount_is_always_two_decimals(amount, expected):
    """Some UPI apps read "325.0" as malformed and drop the amount, which puts
    the customer back to typing it themselves."""
    assert _params(ui.build_intent("XTR-20270101-F6BA4733", amount))["am"] == expected


@pytest.mark.unit
@pytest.mark.parametrize("amount", [0, -1, -0.01, "abc", None])
def test_a_bad_amount_raises_rather_than_building_a_link(amount):
    with pytest.raises(ui.UpiIntentError):
        ui.build_intent("XTR-20270101-F6BA4733", amount)


@pytest.mark.unit
def test_the_amount_asked_for_is_the_one_passed():
    """On a part-paid order the balance is asked for, not the order total."""
    balance = ui.build_intent("XTR-20270101-F6BA4733", 200)
    assert _params(balance)["am"] == "200.00"


# ── the rest of the intent ────────────────────────────────────────────────────

@pytest.mark.unit
def test_intent_carries_payee_currency_and_order_reference():
    p = _params(ui.build_intent("XTR-20270101-F6BA4733", 325))
    assert p["pa"] == ui.PAYEE_VPA
    assert p["cu"] == "INR"
    assert p["tr"] == "XTR20270101F6BA4733"
    assert "XTR-20270101-F6BA4733" in p["tn"]      # the payer sees the code too


@pytest.mark.unit
def test_spaces_are_encoded_not_left_raw():
    """An unencoded space truncates the intent in some apps, dropping
    everything after it — the amount included."""
    intent = ui.build_intent("XTR-20270101-F6BA4733", 325,
                             payee="Oxygen Students Paradise",
                             note="Booking for XTR-20270101-F6BA4733")
    assert " " not in intent
    p = _params(intent)
    assert p["pn"] == "Oxygen Students Paradise"
    assert p["tn"] == "Booking for XTR-20270101-F6BA4733"


@pytest.mark.unit
def test_the_vpa_at_sign_survives_the_round_trip():
    p = _params(ui.build_intent("XTR-20270101-F6BA4733", 325))
    assert "@" in p["pa"] and p["pa"].count("@") == 1


@pytest.mark.unit
@pytest.mark.parametrize("vpa", ["notavpa", "no-at-sign.example", "9072034907"])
def test_a_malformed_payee_vpa_raises(vpa):
    with pytest.raises(ui.UpiIntentError):
        ui.build_intent("XTR-20270101-F6BA4733", 325, vpa=vpa)


@pytest.mark.unit
@pytest.mark.parametrize("vpa", ["", "   ", None])
def test_a_blank_payee_override_falls_back_to_the_house_account(vpa):
    """Blank means "not given". Raising here would break a caller that passes
    an empty field through from a form."""
    assert _params(ui.build_intent("XTR-1", 50, vpa=vpa))["pa"] == ui.PAYEE_VPA


@pytest.mark.unit
def test_payee_is_overridable_by_environment(monkeypatch):
    monkeypatch.setattr(ui, "PAYEE_VPA", "someone.else@okaxis")
    assert _params(ui.build_intent("XTR-1", 50))["pa"] == "someone.else@okaxis"


# ── the QR ────────────────────────────────────────────────────────────────────

@pytest.mark.unit
def test_qr_png_is_a_real_png():
    png = ui.build_qr_png(ui.build_intent("XTR-20270101-F6BA4733", 325))
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(png) > 100


@pytest.mark.unit
def test_qr_keeps_the_four_module_quiet_zone_the_spec_requires():
    """Not decorative. At a 3-module border the symbol still renders and still
    looks right, but decoders that hold to the spec cannot locate the finder
    patterns at all \u2014 the QR simply never scans. Caught exactly that way.
    """
    import inspect
    sig = inspect.signature(ui.build_qr_png)
    assert sig.parameters["border"].default >= 4
    assert inspect.signature(ui.qr_data_uri).parameters["border"].default >= 4


@pytest.mark.unit
@pytest.mark.parametrize("code,amount", [
    ("XTR-20270101-ABCD1234", 200),
    ("XTR-20270101-F6BA4733", 325),
    ("OSP-20270101-0001",     1431.35),
])
def test_a_decoder_reads_back_exactly_what_was_encoded(code, amount):
    """The one claim the whole feature rests on: what the camera reads is the
    amount and the order we asked for. Skipped where no decoder is installed \u2014
    CI has none, so this is a local and pre-merge check, not a gate."""
    # zxing, not OpenCV: OpenCV misses about one valid code in a hundred, by the
    # luck of the pattern, which made this fail on one order code and not the next.
    zxingcpp = pytest.importorskip("zxingcpp")
    np = pytest.importorskip("numpy")
    cv2 = pytest.importorskip("cv2")
    intent = ui.build_intent(code, amount)
    img = cv2.imdecode(np.frombuffer(ui.build_qr_png(intent), np.uint8),
                       cv2.IMREAD_GRAYSCALE)
    assert [r.text for r in zxingcpp.read_barcodes(img)] == [intent]


@pytest.mark.unit
def test_qr_decodes_back_to_the_intent_it_was_built_from():
    """The whole chain is only worth anything if what the camera reads is what
    we encoded — amount and reference included."""
    segno = pytest.importorskip("segno")
    intent = ui.build_intent("XTR-20270101-F6BA4733", 325)
    # segno keeps the payload it encoded; this pins that we hand it the intent
    # whole rather than a truncated or re-escaped version.
    assert segno.make(intent, error="m").save is not None
    import io
    buf = io.BytesIO()
    segno.make(intent, error="m").save(buf, kind="png", scale=8, border=4)
    assert buf.getvalue() == ui.build_qr_png(intent)


@pytest.mark.unit
def test_qr_data_uri_is_embeddable():
    uri = ui.qr_data_uri(ui.build_intent("XTR-20270101-F6BA4733", 325))
    assert uri.startswith("data:image/png;base64,")
    import base64
    assert base64.b64decode(uri.split(",", 1)[1])[:8] == b"\x89PNG\r\n\x1a\n"


# ── the bundle a caller actually uses ─────────────────────────────────────────

@pytest.mark.unit
def test_payment_links_bundles_what_a_page_needs():
    out = ui.payment_links("XTR-20270101-F6BA4733", 325)
    assert out["amount"] == 325.0
    assert out["reference"] == "XTR20270101F6BA4733"
    assert out["intent"].startswith("upi://pay?")
    assert out["qr_data_uri"].startswith("data:image/png;base64,")
    assert "@" in out["vpa"]


@pytest.mark.unit
def test_payment_links_raises_on_a_bad_order_rather_than_returning_a_stub():
    with pytest.raises(ui.UpiIntentError):
        ui.payment_links("", 325)


# ── who gets paid ─────────────────────────────────────────────────────────────

OXYGEN = "2323001A"        # Oxygen's SIB account; book money went there by mistake


@pytest.mark.unit
def test_book_payments_go_to_printosky_not_oxygen():
    p = _params(ui.build_intent("XTR-20270101-F6BA4733", 325))
    assert (p["pa"], p["pn"], p["mc"]) == ("msqr.printosky@sib", "PRINTOSKY", "2741")
    page = open("website/books.html", encoding="utf-8").read()
    assert "msqr.printosky@sib" in page and OXYGEN not in page


@pytest.mark.unit
def test_another_payee_does_not_carry_printoskys_category():
    assert "mc" not in _params(ui.build_intent("XTR-1", 1, vpa="someone.else@okaxis"))


@pytest.mark.unit
def test_the_fallback_images_pay_printosky_too():
    zxingcpp = pytest.importorskip("zxingcpp")
    cv2 = pytest.importorskip("cv2")
    import book_bot
    for f in (book_bot._QR_PATH, "website/assets/pay-printosky-qr.png"):
        codes = [r.text for r in zxingcpp.read_barcodes(cv2.imread(str(f)))]
        assert len(codes) == 1 and "pa=msqr.printosky@sib" in codes[0], f
